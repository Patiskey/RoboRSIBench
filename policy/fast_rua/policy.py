"""Fast-RUA policy entry point for RoboRSIBench.

Supports two explicit modes via ``policy.params.mode``:
- ``"zero_shot"`` (default — 100% faithful native Fast-RUA baseline): frozen
  open-weight vLLM + SAM3 evaluation with zero Playground curation.
- ``"self_curate"`` (optional Direct / Transfer RSI extension): after each
  Playground settlement reveals real ``settlement.score``, invokes the SAME
  local vLLM with ``enable_thinking=True`` to distill Markdown task skills into
  ``lessons/<scoped>/fast_rua/skills/*.md`` and seals ``frozen-manifest.sha256``.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

from plugin.RoboRSIBench.policy.base_policy import BasePolicy, ToolError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fastrua_runtime.skills import SkillStore  # noqa: E402
from fastrua_runtime.worker import FastRuaWorker, deadline, inputs  # noqa: E402


def _update_chosen(
    chosen: dict[str, Any] | None,
    *,
    status: str,
    settlement: dict[str, Any],
    reason: str,
    source: str,
) -> dict[str, Any]:
    score = float(settlement.get("score", 0.0))
    candidate = {
        "status": status,
        "generation": settlement["generation"],
        "reason": reason,
        "declaration_source": source,
        "score": score,
    }
    if chosen is None:
        return candidate
    if status == "done" and (chosen["status"] != "done" or score > chosen["score"]):
        return candidate
    if status == chosen["status"] and score > chosen["score"]:
        return candidate
    return chosen


class Policy(BasePolicy):
    """Fast-RUA open-weight policy adapter for RoboRSIBench."""

    skills: SkillStore

    async def submit(self, *args: Any, **kwargs: Any):
        self.skills.seal_manifest()
        return await super().submit(*args, **kwargs)

    async def interact(self):
        api = self.api
        started = time.monotonic()
        context = await inputs(api)
        exam = api.phase == "exam"
        params = dict(self.policy_config.get("params") or {})
        mode = str(params.get("mode", "zero_shot")).strip().lower()
        if mode not in ("zero_shot", "self_curate"):
            raise ValueError(f"Invalid Fast-RUA mode {mode!r}; expected 'zero_shot' or 'self_curate'")

        end = deadline(context, started, params)
        self.skills = SkillStore(context["prompts"], exam)
        ports_override = Path(params["ports_path"]) if params.get("ports_path") else None

        if not exam:
            pg_deadline = self.policy_config.get("playground_deadline_monotonic")
            if pg_deadline is not None:
                end = min(end, float(pg_deadline))
            if mode == "zero_shot":
                # Native Fast-RUA performs zero test-time Playground curation.
                await api.policy.record(
                    "verification",
                    {"phase": "playground", "mode": "zero_shot", "curated": False},
                )
                return await self.submit(reason="Fast-RUA zero_shot mode skips Playground curation")
            if end <= time.monotonic() or context["budget"].get("remaining", 0) <= 0:
                return await self.submit(reason="No remaining Playground budget")

        max_seeds = 1 if exam else int(params.get("max_seeds", 4))
        chosen: dict[str, Any] | None = None
        reason = "Fast-RUA ended without a settled attempt"

        for seed_idx in range(max_seeds):
            worker = FastRuaWorker(
                api, context, self.skills, params, end, ports_path=ports_override
            )
            try:
                decision = await worker.run()
            except ToolError as exc:
                worker.terminal = dict(exc.reply)
                decision = {"action": "give_up", "reason": str(exc)}
            except (RuntimeError, ValueError, KeyError) as exc:
                decision = {"action": "give_up", "reason": f"{type(exc).__name__}: {exc}"}

            status = decision["action"]
            reason = str(decision["reason"])
            source = "agent" if worker.declared else "adapter"
            settle = api.done if status == "done" else api.give_up
            terminal = worker.terminal or {}
            code = terminal.get("code")

            if exam:
                worker.close()
                digest = self.skills.verify_frozen()
                if code in {"WALL_LIMIT", "REVIEW_EXPIRED", "SCENE_CLOSED"}:
                    return
                if code == "STEP_LIMIT" and not worker.declared:
                    return  # Host review forbids fabricated declarations after STEP_LIMIT
                await api.policy.record(
                    "verification",
                    {
                        "phase": "exam",
                        "mode": mode,
                        "decision": decision,
                        "declaration_source": source,
                        "skills_digest": digest,
                    },
                )
                return await settle(reason=reason, declaration_source=source)

            # Playground self_curate loop
            another = False
            settlement: dict[str, Any] | None = None
            if code in {"STEP_LIMIT", "WALL_LIMIT", "SCENE_READ_ONLY", "SUBMISSION_PENDING"}:
                worker.end = time.monotonic() + float(terminal.get("remaining_seconds", 0.0))
            elif code not in {"AUTO_RESET", "SCENE_CLOSED", "REVIEW_EXPIRED"}:
                budget = (await api.read("exam/step_budget")).result
                another = (
                    worker.declared
                    and budget.get("remaining", 0) > 0
                    and worker.seconds > 10.0
                    and (seed_idx + 1) < max_seeds
                )
                args = {
                    "reason": reason,
                    "declaration_source": source,
                    "include_settled_attempt": True,
                }
                try:
                    if another:
                        try:
                            settlement = (await settle(seed_mode="random", **args)).result
                        except ToolError as exc:
                            if exc.reply.get("code") != "INVALID_REQUEST":
                                raise
                            another = False
                    if not another:
                        settlement = (await settle(seed_mode="same", **args)).result
                except ToolError as exc:
                    code = exc.reply.get("code")
                    if code in {"SCENE_CLOSED", "REVIEW_EXPIRED"}:
                        worker.close()
                        return
                    another = False

                if isinstance(settlement, dict):
                    context = await inputs(api)
                    chosen = _update_chosen(
                        chosen,
                        status=status,
                        settlement=settlement,
                        reason=reason,
                        source=source,
                    )

            try:
                if code not in {"SCENE_CLOSED", "REVIEW_EXPIRED"}:
                    await worker.self_curate(decision, settlement)
            finally:
                worker.close()

            if not another or end - time.monotonic() <= 5.0:
                break

        if chosen is None:
            return await self.submit(reason=reason)
        submit_args = {k: v for k, v in chosen.items() if k != "score"}
        return await self.submit(**submit_args)
