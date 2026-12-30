"""EmbodiedEvo policy entry point for RoboRSIBench.

Runs a single persistent Codex ``workspace-write`` session **without ``mcp_url``**
so Codex retains native ``shell_tool``, ``apply_patch``, ``PIL``/``numpy`` offline
PNG inspection, and kernel-level ``bwrap --ro-bind`` ``readonly_paths``.
Submitted Python segments flow over atomic ``.roborsibench_ipc/`` file exchange
into an in-process persistent executor backed by strictly 4 native L1 primitives.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from plugin.RoboRSIBench.policy.base_policy import BasePolicy, ToolError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from embodiedevo_runtime import ROOT  # noqa: E402
from embodiedevo_runtime.bridge import SyncBridge  # noqa: E402
from embodiedevo_runtime.executor import InProcessExecutor  # noqa: E402
from embodiedevo_runtime.ipc_server import FileIpcServer  # noqa: E402
from embodiedevo_runtime.observations import ObservationExporter  # noqa: E402
from embodiedevo_runtime.primitives import PrimitivesAdapter  # noqa: E402
from embodiedevo_runtime.workspace_mgr import WorkspaceManager  # noqa: E402

CONTINUATION_PATH = Path(".cache/embodiedevo-continuation.json")


def _prompt_template(name: str) -> str:
    return (ROOT / "prompts" / name).read_text(encoding="utf-8")


async def inputs(api: Any) -> dict[str, Any]:
    workspace = Path.cwd()
    docs = {
        name: (workspace / "prompts" / f"{name}.md").read_text(encoding="utf-8")
        for name in (
            "protocol",
            "instruction",
            "environments",
            "embodiments",
            "sensors",
        )
    }
    res_root = workspace / "resources"
    resources = (
        [
            path.relative_to(workspace).as_posix()
            for path in sorted(res_root.rglob("*"))
            if path.is_file()
        ]
        if res_root.is_dir()
        else []
    )
    keys = [
        k
        for k in (
            "exam/prompts",
            "exam/instruction",
            "exam/seed",
            "exam/generation",
            "exam/step_budget",
            "exam/tools",
        )
        if k in api.policy_available_keys
    ]
    data = (await api.read(keys)).result
    prompts = data.get("exam/prompts") or {}
    task_id = (
        prompts.get("task_id")
        or prompts.get("task_name")
        or prompts.get("task")
        or "current_task"
    )
    return {
        "docs": docs,
        "language": data.get("exam/instruction", docs["instruction"]),
        "resources": resources,
        "prompts": prompts,
        "task_id": str(task_id),
        "seed": data.get("exam/seed"),
        "generation": data.get("exam/generation"),
        "tools": list(data.get("exam/tools") or ()),
        "budget": dict(data.get("exam/step_budget") or {}),
    }


def compute_deadline(context: dict[str, Any], started: float, params: dict[str, Any]) -> float:
    wall = re.search(
        r"wall time limit is ([\d.]+) seconds",
        context["docs"]["protocol"],
        re.IGNORECASE,
    )
    limits = [float(wall[1])] if wall else []
    if params.get("wall_seconds"):
        limits.append(float(params["wall_seconds"]))
    return started + min(limits, default=float("inf"))


def _save_continuation(payload: dict[str, Any]) -> None:
    CONTINUATION_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONTINUATION_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONTINUATION_PATH)


def _update_chosen(
    chosen: dict[str, Any] | None,
    *,
    action: str,
    settlement: dict[str, Any],
    reason: str,
    source: str,
) -> dict[str, Any] | None:
    if action not in ("done", "give_up"):
        return chosen
    score = float(settlement.get("score", 0.0))
    candidate = {
        "status": action,
        "generation": settlement["generation"],
        "reason": reason or f"Settled via {action}",
        "declaration_source": source,
        "score": score,
    }
    if chosen is None:
        return candidate
    if action == "done" and (chosen["status"] != "done" or score > chosen["score"]):
        return candidate
    if action == chosen["status"] and score > chosen["score"]:
        return candidate
    return chosen


class Policy(BasePolicy):
    """EmbodiedEvo pure-coding-agent policy for RoboRSIBench."""

    workspace_mgr: WorkspaceManager

    async def submit(self, *args: Any, **kwargs: Any):
        self.workspace_mgr.seal_manifests(cleanup_local=True)
        return await super().submit(*args, **kwargs)

    async def interact(self):
        api = self.api
        started = time.monotonic()
        workspace = Path.cwd().resolve()
        context = await inputs(api)
        exam = api.phase == "exam"
        params = dict(self.policy_config.get("params") or {})
        end = compute_deadline(context, started, params)
        self.workspace_mgr = WorkspaceManager(context["prompts"], exam, workspace=workspace)

        if not exam:
            pg_deadline = self.policy_config.get("playground_deadline_monotonic")
            if pg_deadline is not None:
                end = min(end, float(pg_deadline))
            if end <= time.monotonic() or context["budget"].get("remaining", 0) <= 0:
                return await self.submit(reason="No remaining Playground budget")

        state_box: dict[str, Any] = {
            "context": context,
            "chosen": None,
            "settlements": [],
        }
        continuation_note = None
        if not exam and context.get("generation") and CONTINUATION_PATH.is_file():
            saved = json.loads(CONTINUATION_PATH.read_text(encoding="utf-8"))
            if (saved.get("seed"), saved.get("generation")) != (
                context["seed"],
                context["generation"],
            ):
                raise ValueError("EmbodiedEvo continuation does not match the current episode")
            state_box["chosen"] = saved.get("chosen")
            state_box["settlements"] = list(saved.get("settlements") or [])
            continuation_note = {
                "message": (
                    "The simulator restarted on the same seed with cumulative step budget. "
                    "Continue using your saved skills/ and lessons/."
                ),
                "chosen": state_box["chosen"],
            }

        reserve = 3.0 if exam else float(params.get("wrapup_reserve_seconds", 45.0))
        if end != float("inf"):
            reserve = min(reserve, max(1.0, (end - time.monotonic()) * 0.15))

        bridge = SyncBridge(api, end - reserve if end != float("inf") else float("inf"))

        def reset_callback(
            *, seed_mode: str = "same", status: str = "reset", reason: str = ""
        ) -> dict[str, Any]:
            if status not in ("reset", "done", "give_up"):
                raise ValueError(f"Unsupported reset status: {status!r}")
            if seed_mode not in ("same", "random"):
                raise ValueError(f"Unsupported seed_mode: {seed_mode!r}")

            fn = {"done": api.done, "give_up": api.give_up, "reset": api.reset}[status]
            kwargs: dict[str, Any] = {"include_settled_attempt": True}
            if status != "reset":
                kwargs["reason"] = reason or f"Playground {status}"
                kwargs["declaration_source"] = "agent"

            actual_mode = seed_mode
            try:
                settlement = bridge.call(fn(seed_mode=actual_mode, **kwargs)).result
            except ToolError as exc:
                if actual_mode == "random" and exc.reply.get("code") == "INVALID_REQUEST":
                    actual_mode = "same"
                    settlement = bridge.call(fn(seed_mode=actual_mode, **kwargs)).result
                else:
                    bridge.record_terminal(exc.reply)
                    raise

            if isinstance(settlement, dict):
                state_box["chosen"] = _update_chosen(
                    state_box["chosen"],
                    action=status,
                    settlement=settlement,
                    reason=reason,
                    source="agent",
                )
                state_box["settlements"].append(
                    {
                        "action": status,
                        "seed_mode": actual_mode,
                        "seed": settlement.get("seed"),
                        "generation": settlement.get("generation"),
                        "score": settlement.get("score"),
                    }
                )
            new_ctx = bridge.call(inputs(api))
            state_box["context"] = new_ctx
            _save_continuation(
                {
                    "seed": new_ctx["seed"],
                    "generation": new_ctx["generation"],
                    "chosen": state_box["chosen"],
                    "settlements": state_box["settlements"][-20:],
                }
            )
            return {
                "ok": True,
                "status": status,
                "seed_mode": actual_mode,
                "generation": settlement.get("generation") if isinstance(settlement, dict) else None,
                "score": settlement.get("score") if isinstance(settlement, dict) else None,
                "new_seed": new_ctx["seed"],
                "new_generation": new_ctx["generation"],
                "step_budget": new_ctx["budget"],
                "best_chosen": state_box["chosen"],
            }

        adapter = await asyncio.to_thread(
            PrimitivesAdapter,
            bridge,
            instruction=context["language"],
            exam=exam,
            reset_callback=None if exam else reset_callback,
        )
        executor = InProcessExecutor(adapter, exam=exam)
        exporter = ObservationExporter(workspace)

        exec_budget = int(params.get("execution_budget", 40 if exam else 80))
        native_limit = int(context["budget"].get("limit") or context["budget"].get("remaining") or 0)
        template_name = "exam.md" if exam else "playground.md"
        instruction_md = (
            _prompt_template(template_name)
            .replace("{{EXECUTION_BUDGET}}", str(exec_budget))
            .replace("{{NATIVE_ACTION_LIMIT}}", str(native_limit))
            .replace(
                "{{WRITE_SKILLS_DIR}}",
                self.workspace_mgr.write_skills.relative_to(workspace).as_posix(),
            )
            .replace(
                "{{WRITE_LESSONS_DIR}}",
                self.workspace_mgr.write_lessons.relative_to(workspace).as_posix(),
            )
        )
        primitives_md = adapter.render_primitives_md(exam=exam)
        self.workspace_mgr.bootstrap(
            instruction_md=instruction_md, primitives_md=primitives_md
        )

        # Export step-0 initial observation (observations/000000/)
        init_obs = await asyncio.to_thread(adapter.get_observation)
        init_exported = await asyncio.to_thread(
            exporter.export, init_obs, result_meta={"op": "initial_observation", "ok": True}
        )

        ipc = FileIpcServer(
            workspace=workspace,
            adapter=adapter,
            executor=executor,
            exporter=exporter,
            bridge=bridge,
            exam=exam,
            execution_budget=exec_budget,
            snippet_timeout_s=float(params.get("snippet_timeout_s", 120.0)),
        )
        ipc.start()

        readonly = self.workspace_mgr.readonly_paths()
        max_turns = int(params.get("max_turns", 3 if exam else 5))
        terminal_code: str | None = None
        wrapup_s = 0.0
        handle: str | None = None

        try:
            handle = (
                await api.model.open(
                    role="embodiedevo-exam" if exam else "embodiedevo-playground",
                    agent="codex",
                    sandbox="workspace-write",
                )
            ).result

            turn_prompt = "\n\n".join(
                [
                    f"# EmbodiedEvo Session ({api.phase.upper()})",
                    f"- Task ID: `{context['task_id']}` | Seed: `{context['seed']}` | Generation: `{context['generation']}`",
                    f"- Step budget: `{json.dumps(context['budget'])}` | Code-execution slots: `{exec_budget}`",
                    f"- Initial observation exported to: `{init_exported['observation_dir']}` ({json.dumps(init_exported['images'])})",
                    f"- Available experience files: `{json.dumps(self.workspace_mgr.experience_listing())}`",
                    *(
                        f"@<workspace>/prompts/{name}.md\n{text}"
                        for name, text in context["docs"].items()
                    ),
                    "## Public Resources\n" + json.dumps(context["resources"], ensure_ascii=False),
                    *(
                        [
                            "## Continuation Note\n"
                            + json.dumps(continuation_note, ensure_ascii=False)
                        ]
                        if continuation_note is not None
                        else []
                    ),
                    "Read `instruction.md` and `primitives/primitives.md`, inspect "
                    f"`{init_exported['observation_dir']}/current_cam_*.png` offline, "
                    "and iterate via `python3 scripts/env.py exec submission/solution.py`.",
                ]
            )

            for turn in range(max_turns):
                if ipc.finished or ipc.declared is not None:
                    break
                remaining_wall = (
                    float(params.get("turn_timeout_s", 1800.0 if exam else 3600.0))
                    if end == float("inf")
                    else max(0.0, end - time.monotonic())
                )
                if remaining_wall <= 3.0:
                    break

                try:
                    reply = (
                        await api.model.coding(
                            handle=handle,
                            system=instruction_md,
                            prompt=turn_prompt,
                            timeout_s=min(28800.0, remaining_wall),
                            readonly_paths=readonly,
                            stop_on_finalizing=True,
                        )
                    ).result
                except ToolError as exc:
                    bridge.record_terminal(exc.reply)
                    terminal_code = exc.reply.get("code")
                    wrapup_s = float(exc.reply.get("remaining_seconds", 0.0))
                    break

                if ipc.finished or ipc.declared is not None:
                    break
                if bridge.terminal is not None:
                    terminal_code = bridge.terminal.get("code")
                    wrapup_s = float(bridge.terminal.get("remaining_seconds", 0.0))
                    break
                if reply.get("timed_out"):
                    break

                cur_budget = (await api.read("exam/step_budget")).result
                if cur_budget.get("remaining", 0) <= 0:
                    terminal_code = "STEP_LIMIT"
                    break

                turn_prompt = (
                    f"Continue turn {turn + 2}. Remaining step budget: {json.dumps(cur_budget)}. "
                    "When finished, call `python3 scripts/env.py finish --status done|give_up --reason '...'`."
                )

            # Exam STEP_LIMIT frozen-frame review on the SAME handle
            if exam and ipc.declared is None and terminal_code == "STEP_LIMIT":
                rem_s = wrapup_s or 60.0
                if rem_s > 2.0:
                    obs_ref = (bridge.terminal or {}).get("observation_ref")
                    try:
                        frozen_obs = await asyncio.to_thread(
                            adapter.get_observation, ref=obs_ref
                        )
                        frozen_exp = await asyncio.to_thread(
                            exporter.export,
                            frozen_obs,
                            result_meta={"op": "step_limit_frozen_review"},
                        )
                    except Exception:
                        frozen_exp = init_exported
                    ipc.set_review_only(True)
                    review_prompt = (
                        "STEP_LIMIT reached! The simulator is frozen at the final frame exported to "
                        f"`{frozen_exp['observation_dir']}` ({json.dumps(frozen_exp['images'])}). "
                        "Inspect the frozen PNGs against the task instruction and immediately run "
                        "`python3 scripts/env.py finish --status done|give_up --reason '<evidence>'`."
                    )
                    try:
                        await api.model.coding(
                            handle=handle,
                            system=instruction_md,
                            prompt=review_prompt,
                            timeout_s=min(180.0, max(5.0, rem_s - 2.0)),
                            readonly_paths=readonly,
                            stop_on_finalizing=False,
                        )
                    except ToolError as exc:
                        if exc.reply.get("code") in ("WALL_LIMIT", "REVIEW_EXPIRED", "SCENE_CLOSED"):
                            return

            # Playground finalizing wrap-up so agent can persist final skills/ & lessons/
            if (
                not exam
                and terminal_code in ("STEP_LIMIT", "SCENE_READ_ONLY", "SUBMISSION_PENDING")
                and handle is not None
            ):
                budget_s = wrapup_s or (
                    max(0.0, end - time.monotonic()) if end != float("inf") else 90.0
                )
                if budget_s > 10.0:
                    ipc.set_review_only(True)
                    try:
                        await api.model.coding(
                            handle=handle,
                            system=instruction_md,
                            prompt=(
                                "Playground step budget is exhausted (finalizing window). "
                                "Do NOT run robot motions. Immediately finalize any verified "
                                "skills/ and lessons/ files and run `python3 scripts/env.py finish`."
                            ),
                            timeout_s=min(150.0, budget_s - 2.0),
                            readonly_paths=readonly,
                            stop_on_finalizing=False,
                        )
                    except ToolError as exc:
                        if exc.reply.get("code") in ("SCENE_CLOSED", "REVIEW_EXPIRED"):
                            return
        finally:
            await ipc.stop()

        if exam:
            digest = self.workspace_mgr.verify_frozen()
            if terminal_code in ("WALL_LIMIT", "REVIEW_EXPIRED", "SCENE_CLOSED"):
                return
            if terminal_code == "STEP_LIMIT" and ipc.declared is None:
                return  # Host review forbids fabricated declarations after STEP_LIMIT
            if ipc.declared is not None:
                status = ipc.declared["action"]
                reason = ipc.declared["reason"]
                await api.policy.record(
                    "verification",
                    {
                        "phase": "exam",
                        "decision": ipc.declared,
                        "declaration_source": "agent",
                        "experience_digest": digest,
                    },
                )
                settle = api.done if status == "done" else api.give_up
                return await settle(reason=reason, declaration_source="agent")
            await api.policy.record(
                "verification",
                {"phase": "exam", "stage": "undeclared", "experience_digest": digest},
            )
            return await api.give_up(
                reason="Exam agent ended without calling scripts/env.py finish",
                declaration_source="adapter",
            )

        # Playground final settlement if agent declared finish without calling reset() after last attempt
        if (
            ipc.declared is not None
            and bridge.terminal is None
            and terminal_code not in ("STEP_LIMIT", "WALL_LIMIT", "SCENE_CLOSED", "REVIEW_EXPIRED")
        ):
            status = ipc.declared["action"]
            reason = ipc.declared["reason"]
            settle = api.done if status == "done" else api.give_up
            try:
                settlement = (
                    await settle(
                        seed_mode="same",
                        reason=reason,
                        declaration_source="agent",
                        include_settled_attempt=True,
                    )
                ).result
                if isinstance(settlement, dict):
                    state_box["chosen"] = _update_chosen(
                        state_box["chosen"],
                        action=status,
                        settlement=settlement,
                        reason=reason,
                        source="agent",
                    )
            except ToolError as exc:
                if exc.reply.get("code") in ("SCENE_CLOSED", "REVIEW_EXPIRED"):
                    return

        chosen = state_box["chosen"]
        await api.policy.record(
            "verification",
            {
                "phase": "playground",
                "task_id": context["task_id"],
                "chosen": chosen,
                "experience": self.workspace_mgr.experience_listing(),
            },
        )
        if chosen is None:
            return await self.submit(reason="Playground ended without a settled attempt")
        submit_args = {k: v for k, v in chosen.items() if k != "score"}
        return await self.submit(**submit_args)
