"""RPent policy entry point for RoboRSIBench.

The runner has already completed ``handshake()``. This module orchestrates:
- Playground: per-seed ``rpent-explorer`` handle + fresh upstream ``HttpMcpServer``
  (``mcp_name="rpent"``, ``stop_on_finalizing=True``), real settlement via
  ``api.done``/``api.give_up`` (``seed_mode="random"`` with singleton fallback),
  post-settlement 1-turn ``rpent-curator`` merging into 3-layer Markdown memory
  under ``lessons/<scoped>/rpent/``, ``.cache/rpent-continuation.json`` resume,
  and ``frozen-manifest.sha256`` sealing before ``submit(**chosen)``.
- Exam: manifest verification across all inherited ``lessons/**/rpent/`` corpora,
  read-only ``rpent-exam`` handle + fresh ``HttpMcpServer`` (zero write tools),
  re-verification before autonomous ``api.done``/``api.give_up``, and same-handle
  frozen-frame review on ``STEP_LIMIT``.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from plugin.RoboRSIBench.policy.base_policy import BasePolicy, ToolError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rpent_runtime.memory import RoboRSIBenchMemoryManager  # noqa: E402
from rpent_runtime.worker import Worker, deadline, inputs  # noqa: E402

CONTINUATION_PATH = Path(".cache/rpent-continuation.json")


def _save_continuation(payload: dict[str, Any]) -> None:
    CONTINUATION_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONTINUATION_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONTINUATION_PATH)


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
    """RPent policy adapter for RoboRSIBench (Zero-shot, Direct, and Transfer)."""

    memory: RoboRSIBenchMemoryManager

    async def submit(self, *args: Any, **kwargs: Any):
        self.memory.seal_manifest()
        return await super().submit(*args, **kwargs)

    async def interact(self):
        api = self.api
        started = time.monotonic()
        context = await inputs(api)
        exam = api.phase == "exam"
        params = dict(self.policy_config.get("params") or {})
        end = deadline(context, started, params)
        self.memory = RoboRSIBenchMemoryManager(context["prompts"], exam)

        curator: str | None = None
        if not exam:
            pg_deadline = self.policy_config.get("playground_deadline_monotonic")
            if pg_deadline is not None:
                end = min(end, float(pg_deadline))
            if end <= time.monotonic() or context["budget"].get("remaining", 0) <= 0:
                return await self.submit(reason="No remaining Playground budget")
            curator = (
                await api.model.open(
                    role="rpent-curator", agent="codex", sandbox="read-only"
                )
            ).result

        saved: dict[str, Any] | None = None
        if not exam and context.get("generation") and CONTINUATION_PATH.is_file():
            saved = json.loads(CONTINUATION_PATH.read_text(encoding="utf-8"))
            if (saved.get("seed"), saved.get("generation")) != (
                context["seed"],
                context["generation"],
            ):
                raise ValueError("RPent continuation does not match the current episode")

        chosen: dict[str, Any] | None = saved.get("chosen") if saved else None
        assignments = int(saved.get("assignments", 0)) if saved else 0
        max_seeds = int(params.get("max_seeds", 6))
        reason = "Playground ended without a settled attempt"

        while True:
            assignments += 1
            cont_note = (
                {
                    "message": (
                        "The simulator restarted at the same seed with cumulative step budget. "
                        "Use your published memory under lessons/ to continue."
                    ),
                    "chosen": chosen,
                    "assignments": assignments,
                }
                if saved is not None
                else None
            )
            saved = None

            worker = Worker(
                api,
                context,
                self.memory,
                params,
                end,
                continuation_note=cont_note,
            )
            try:
                decision = await worker.run()
            except ToolError as exc:
                worker.terminal = dict(exc.reply)
                decision = worker.fallback(str(exc))
            except (RuntimeError, ValueError, KeyError) as exc:
                decision = worker.fallback(f"{type(exc).__name__}: {exc}")

            status = decision["action"]
            reason = str(decision["reason"])
            source = "agent" if worker.declared else "adapter"
            settle = api.done if status == "done" else api.give_up
            terminal = worker.terminal or {}
            code = terminal.get("code")

            if exam:
                digest = self.memory.verify_frozen()
                if code in {"WALL_LIMIT", "REVIEW_EXPIRED", "SCENE_CLOSED"}:
                    return
                if code == "STEP_LIMIT" and not worker.declared:
                    return  # host review forbids fabricated declarations after STEP_LIMIT
                await api.policy.record(
                    "verification",
                    {
                        "phase": "exam",
                        "decision": decision,
                        "declaration_source": source,
                        "memory_digest": digest,
                    },
                )
                return await settle(reason=reason, declaration_source=source)

            another = False
            settlement: dict[str, Any] | None = None
            if code is None and time.monotonic() >= end:
                code = "WALL_LIMIT"
            if code in {
                "STEP_LIMIT",
                "WALL_LIMIT",
                "SCENE_READ_ONLY",
                "SUBMISSION_PENDING",
            }:
                worker.end = time.monotonic() + float(terminal.get("remaining_seconds", 0.0))
            elif code not in {"AUTO_RESET", "SCENE_CLOSED", "REVIEW_EXPIRED"}:
                budget = (await api.read("exam/step_budget")).result
                another = (
                    worker.declared
                    and budget.get("remaining", 0) > 0
                    and worker.seconds > 0
                    and assignments < max_seeds
                )
                settle_args = {
                    "reason": reason,
                    "declaration_source": source,
                    "include_settled_attempt": True,
                }
                try:
                    if another:
                        try:
                            settlement = (
                                await settle(seed_mode="random", **settle_args)
                            ).result
                        except ToolError as exc:
                            # Singleton seed pools reject random before settling.
                            if exc.reply.get("code") != "INVALID_REQUEST":
                                raise
                            cur_gen = (await api.read("exam/generation")).result
                            if cur_gen != worker.context["generation"]:
                                raise
                            another = False
                    if not another:
                        settlement = (
                            await settle(seed_mode="same", **settle_args)
                        ).result
                except ToolError as exc:
                    code = exc.reply.get("code")
                    if code in {"SCENE_CLOSED", "REVIEW_EXPIRED"}:
                        return
                    if code not in {"WALL_LIMIT", "STEP_LIMIT", "SCENE_READ_ONLY"}:
                        raise
                    worker.end = time.monotonic() + float(
                        exc.reply.get("remaining_seconds", 0.0)
                    )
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
                    _save_continuation(
                        {
                            "seed": context["seed"],
                            "generation": context["generation"],
                            "assignments": assignments,
                            "chosen": chosen,
                        }
                    )

            if code in {"SCENE_CLOSED", "REVIEW_EXPIRED"}:
                return

            if curator is not None:
                try:
                    await worker.curate(curator, decision, settlement)
                except ToolError as exc:
                    if exc.reply.get("code") in {"REVIEW_EXPIRED", "SCENE_CLOSED"}:
                        return

            if not another or worker.seconds <= 0:
                break

        if chosen is None:
            return await self.submit(reason=reason)
        submit_args = {k: v for k, v in chosen.items() if k != "score"}
        return await self.submit(**submit_args)
