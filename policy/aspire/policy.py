"""ASPIRE policy entry point. The runner has already completed handshake()."""

import json
import sys
import time
from pathlib import Path

from plugin.RoboRSIBench.policy.base_policy import BasePolicy, ToolError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from aspire_runtime.memory import Library
from aspire_runtime.worker import Worker, deadline, inputs


class Policy(BasePolicy):
    async def submit(self, *args, **kwargs):
        self.library.seal()
        return await super().submit(*args, **kwargs)

    async def interact(self):
        api = self.api
        started = time.monotonic()
        context = await inputs(api)
        exam = api.phase == "exam"
        params = self.policy_config.get("params") or {}
        end = deadline(context, started, params)
        self.library = Library(context["prompts"], exam)
        if not exam:
            end = min(end, self.policy_config.get("playground_deadline_monotonic", end))
            if end <= time.monotonic() or context["budget"]["remaining"] <= 0:
                return await self.submit(reason="No remaining Playground budget")
            coordinator = (
                await api.model.open(
                    role="aspire-coordinator", agent="codex", sandbox="read-only"
                )
            ).result
        checkpoint = Path(".cache/aspire-continuation.json")
        saved = None
        if not exam and context["generation"] and checkpoint.is_file():
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            if (saved["seed"], saved["generation"]) != (context["seed"], context["generation"]):
                raise ValueError("ASPIRE continuation does not match the current episode")
        chosen = saved["chosen"] if saved else None
        assignments = saved["assignments"] if saved else 0
        while True:
            assignments += 1
            worker = Worker(api, context, self.library, params, end)
            if saved:
                worker.restore(saved)
                saved = None
            try:
                decision = await worker.run()
            except ToolError as exc:
                worker.terminal = exc.reply
                decision = worker.fallback(str(exc))
            except (RuntimeError, ValueError, KeyError) as exc:
                decision = worker.fallback(f"{type(exc).__name__}: {exc}")
            status, reason = decision["action"], str(decision["reason"])
            source = "agent" if worker.declared else "adapter"
            settle = api.done if status == "done" else api.give_up
            terminal = worker.terminal or {}
            code = terminal.get("code")
            if exam:
                self.library.read()
                if code in {"WALL_LIMIT", "REVIEW_EXPIRED", "SCENE_CLOSED"}:
                    return
                if code == "STEP_LIMIT" and not worker.declared:
                    return  # host review requires an autonomous declaration
                await api.policy.record(
                    "verification",
                    {"decision": decision, "library": self.library.digest},
                )
                return await settle(reason=reason, declaration_source=source)
            another = False
            settlement = None
            if code is None and time.monotonic() >= end:
                code = "WALL_LIMIT"
            if code in {
                "STEP_LIMIT",
                "WALL_LIMIT",
                "SCENE_READ_ONLY",
                "SUBMISSION_PENDING",
            }:
                worker.end = time.monotonic() + terminal.get("remaining_seconds", 0)
            elif code not in {"AUTO_RESET", "SCENE_CLOSED", "REVIEW_EXPIRED"}:
                budget = (await api.read("exam/step_budget")).result
                another = (
                    worker.declared
                    and budget["remaining"] > 0
                    and worker.seconds > 0
                    and assignments < int(params.get("max_seeds", 6))
                )
                args = {
                    "reason": reason,
                    "declaration_source": source,
                    "include_settled_attempt": True,
                }
                try:
                    if another:
                        try:
                            settlement = (
                                await settle(seed_mode="random", **args)
                            ).result
                        except ToolError as exc:
                            # Singleton pools reject random before enqueuing a settlement.
                            if exc.reply.get("code") != "INVALID_REQUEST":
                                raise
                            generation = (await api.read("exam/generation")).result
                            if generation != worker.context["generation"]:
                                raise
                            another = False
                    if not another:
                        settlement = (await settle(seed_mode="same", **args)).result
                except ToolError as exc:
                    code = exc.reply.get("code")
                    if code in {"SCENE_CLOSED", "REVIEW_EXPIRED"}:
                        return
                    if code not in {"WALL_LIMIT", "STEP_LIMIT", "SCENE_READ_ONLY"}:
                        raise
                    worker.end = time.monotonic() + exc.reply.get(
                        "remaining_seconds", 0
                    )
                    another = False
                if settlement is not None:
                    context = await inputs(api)
                    if chosen is None or (
                        status == "done"
                        and (
                            chosen["status"] != "done"
                            or settlement["score"] > chosen["score"]
                        )
                    ):
                        chosen = {
                            "status": status,
                            "generation": settlement["generation"],
                            "reason": reason,
                            "declaration_source": source,
                            "score": settlement["score"],
                        }
            if code in {"SCENE_CLOSED", "REVIEW_EXPIRED"}:
                return
            try:
                await worker.curate(coordinator, decision, settlement)
            except ToolError as exc:
                if exc.reply.get("code") == "REVIEW_EXPIRED":
                    return
            if not another or worker.seconds <= 0:
                break
        if chosen is None:
            return await self.submit(reason=reason)
        chosen.pop("score")
        return await self.submit(**chosen)
