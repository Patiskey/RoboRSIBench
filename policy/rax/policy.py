"""RAX policy entry point for RoboRSIBench.

The runner has already completed ``handshake()``. This module orchestrates:
- Playground: loopback Streamable-HTTP MCP server + hosted Codex long-horizon
  exploration, zero-step offline Python prototyping, skill library validation,
  controller compilation/rehearsal, continuation checkpointing, and SHA-256 sealing.
- Exam: manifest tamper verification + Compiled-First / 1-shot VLM Terminal
  Verification / seamless Live Codex Fallback (ADR-003), plus ``STEP_LIMIT``
  frozen-frame review.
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
from rax_runtime import ROOT, ephemeral_root  # noqa: E402
from rax_runtime.bridge import TERMINAL_CODES, SyncBridge  # noqa: E402
from rax_runtime.executor import ControllerExecutor  # noqa: E402
from rax_runtime.mcp_server import RaxMcpServer, RaxToolkit  # noqa: E402
from rax_runtime.memory import RaxMemory, sanitize_task_id  # noqa: E402
from rax_runtime.navigation import RobotAdapter  # noqa: E402
from rax_runtime.vlm import VlmService  # noqa: E402
from rax_runtime.workspace_tools import WorkspaceTools  # noqa: E402

CONTINUATION_PATH = Path(".cache/rax-continuation.json")


def _prompt_template(name: str) -> str:
    return (ROOT / "prompts" / name).read_text(encoding="utf-8")


async def inputs(api: Any) -> dict[str, Any]:
    """Read the 5 host-authored platform docs, public resources, and exam state keys."""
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


def _image_bytes(image_blocks: list[dict[str, Any]], *, limit: int = 6) -> list[bytes]:
    blobs: list[bytes] = []
    for blk in image_blocks[:limit]:
        raw = blk.get("raw_bytes")
        if isinstance(raw, (bytes, bytearray)):
            blobs.append(bytes(raw))
    return blobs


class Policy(BasePolicy):
    """RAX policy for RoboRSIBench (Zero-shot, Direct, and Transfer)."""

    memory: RaxMemory

    async def submit(self, *args: Any, **kwargs: Any):
        self.memory.seal()
        return await super().submit(*args, **kwargs)

    async def interact(self):
        api = self.api
        started = time.monotonic()
        eph_dir = ephemeral_root()
        context = await inputs(api)
        exam = api.phase == "exam"
        params = dict(self.policy_config.get("params") or {})
        end = compute_deadline(context, started, params)
        self.memory = RaxMemory(context["prompts"], exam)

        if not exam:
            pg_deadline = self.policy_config.get("playground_deadline_monotonic")
            if pg_deadline is not None:
                end = min(end, float(pg_deadline))
            if end <= time.monotonic() or context["budget"].get("remaining", 0) <= 0:
                return await self.submit(reason="No remaining Playground budget")

        reserve = 3.0 if exam else float(params.get("wrapup_reserve_seconds", 45.0))
        if end != float("inf"):
            reserve = min(reserve, max(1.0, (end - time.monotonic()) * 0.15))

        bridge = SyncBridge(api, end - reserve if end != float("inf") else float("inf"))
        adapter = await asyncio.to_thread(
            RobotAdapter, bridge, context["task_id"], context["language"], ephemeral_dir=eph_dir
        )
        vlm = VlmService(bridge, adapter)
        executor = ControllerExecutor()
        workspace = WorkspaceTools(self.memory, adapter, executor, bridge)

        if exam:
            return await self._run_exam(
                context=context,
                params=params,
                end=end,
                bridge=bridge,
                adapter=adapter,
                vlm=vlm,
                executor=executor,
                workspace=workspace,
            )
        return await self._run_playground(
            context=context,
            params=params,
            end=end,
            bridge=bridge,
            adapter=adapter,
            vlm=vlm,
            executor=executor,
            workspace=workspace,
        )

    def _build_initial_prompt(
        self,
        *,
        phase: str,
        context: dict[str, Any],
        adapter: RobotAdapter,
        frame_meta: dict[str, Any],
        handoff_context: dict[str, Any] | None = None,
        continuation_note: dict[str, Any] | None = None,
    ) -> str:
        task_id = context["task_id"]
        safe_id = sanitize_task_id(task_id)
        parts = [
            f"# Session Context\n- Phase: `{phase}`\n- Task ID: `{task_id}` (safe dir: `{safe_id}`)\n"
            f"- Seed: `{context['seed']}` | Generation: `{context['generation']}`\n"
            f"- Step budget: `{json.dumps(context['budget'])}`",
            *(
                f"@<workspace>/prompts/{name}.md\n{text}"
                for name, text in context["docs"].items()
            ),
            "## Public Resources\n" + json.dumps(context["resources"], ensure_ascii=False),
            "## RoboRSIBench Robot Interface\n" + _prompt_template("robot-interface.md"),
            "## Embodiment Capabilities\n"
            + json.dumps(adapter.embodiment_summary(), ensure_ascii=False, indent=2),
            "## Initial Frame Metadata\n"
            + json.dumps(frame_meta, ensure_ascii=False, indent=2),
            "## Inherited & Local RAX Experience\n"
            + self.memory.inherited_prompt_bundle(task_id),
        ]
        if continuation_note is not None:
            parts.append(
                "## Resumed Session Continuation\n"
                + json.dumps(continuation_note, ensure_ascii=False, indent=2)
            )
        if handoff_context is not None:
            parts.append(
                "## Compiled Controller Handoff (Live Takeover — Scene Was NOT Reset)\n"
                "The compiled task controller already ran on this live episode. Inspect the "
                "outcome below and the attached post-execution frames, verify current scene state, "
                "complete any remaining work, and call `declare_finish`.\n"
                + json.dumps(handoff_context, ensure_ascii=False, indent=2)
            )
        return "\n\n".join(parts)

    async def _run_playground(
        self,
        *,
        context: dict[str, Any],
        params: dict[str, Any],
        end: float,
        bridge: SyncBridge,
        adapter: RobotAdapter,
        vlm: VlmService,
        executor: ControllerExecutor,
        workspace: WorkspaceTools,
    ):
        api = self.api
        task_id = context["task_id"]
        state_box: dict[str, Any] = {
            "context": context,
            "chosen": None,
            "settlements": [],
        }

        continuation_note = None
        if context.get("generation") and CONTINUATION_PATH.is_file():
            saved = json.loads(CONTINUATION_PATH.read_text(encoding="utf-8"))
            if (saved.get("seed"), saved.get("generation")) != (
                context["seed"],
                context["generation"],
            ):
                raise ValueError("RAX continuation does not match the current episode")
            state_box["chosen"] = saved.get("chosen")
            state_box["settlements"] = list(saved.get("settlements") or [])
            continuation_note = {
                "message": (
                    "The simulator restarted on the same seed with cumulative step budget. "
                    "Use your saved files under skills/ and lessons/ to continue."
                ),
                "chosen": state_box["chosen"],
                "prior_settlements": len(state_box["settlements"]),
            }

        def settle_callback(
            *, action: str, seed_mode: str = "random", reason: str = ""
        ) -> dict[str, Any]:
            if action not in ("done", "give_up", "reset"):
                raise ValueError(f"Unsupported settle action: {action!r}")
            if seed_mode not in ("same", "random"):
                raise ValueError(f"Unsupported seed_mode: {seed_mode!r}")

            fn = {"done": api.done, "give_up": api.give_up, "reset": api.reset}[action]
            kwargs: dict[str, Any] = {"include_settled_attempt": True}
            if action != "reset":
                kwargs["reason"] = reason or f"Playground {action}"
                kwargs["declaration_source"] = "agent"

            actual_mode = seed_mode
            try:
                settlement = bridge.call(fn(seed_mode=actual_mode, **kwargs)).result
            except ToolError as exc:
                if actual_mode == "random" and exc.reply.get("code") == "INVALID_REQUEST":
                    # Singleton seed pool rejects random; retry on the same seed.
                    actual_mode = "same"
                    try:
                        settlement = bridge.call(fn(seed_mode=actual_mode, **kwargs)).result
                    except ToolError as exc2:
                        bridge.record_terminal(exc2.reply)
                        return {"ok": False, "error": str(exc2), "terminal": exc2.reply}
                else:
                    bridge.record_terminal(exc.reply)
                    return {"ok": False, "error": str(exc), "terminal": exc.reply}

            if isinstance(settlement, dict):
                state_box["chosen"] = _update_chosen(
                    state_box["chosen"],
                    action=action,
                    settlement=settlement,
                    reason=reason,
                    source="agent",
                )
                state_box["settlements"].append(
                    {
                        "action": action,
                        "seed_mode": actual_mode,
                        "seed": settlement.get("seed"),
                        "generation": settlement.get("generation"),
                        "score": settlement.get("score"),
                    }
                )

            new_ctx = bridge.call(inputs(api))
            state_box["context"] = new_ctx
            adapter.reset_scene_cache()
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
                "action": action,
                "seed_mode": actual_mode,
                "generation": settlement.get("generation") if isinstance(settlement, dict) else None,
                "settled_seed": settlement.get("seed") if isinstance(settlement, dict) else None,
                "score": settlement.get("score") if isinstance(settlement, dict) else None,
                "new_seed": new_ctx["seed"],
                "new_generation": new_ctx["generation"],
                "step_budget": new_ctx["budget"],
                "best_chosen": state_box["chosen"],
            }

        toolkit = RaxToolkit(
            adapter=adapter,
            vlm=vlm,
            workspace=workspace,
            memory=self.memory,
            executor=executor,
            bridge=bridge,
            task_id=task_id,
            phase="playground",
            settle_callback=settle_callback,
            mcp_name="rax",
        )
        server = RaxMcpServer(toolkit)
        mcp_url = await asyncio.to_thread(server.start)
        mcp_tool_timeout_s = int(params.get("mcp_tool_timeout_s", 600))
        max_turns = int(params.get("max_playground_turns", 6))
        system_prompt = _prompt_template("playground-agent.md")

        try:
            handle = (
                await api.model.open(
                    role="rax-explorer", agent="codex", sandbox="read-only"
                )
            ).result

            frame_meta, images = await asyncio.to_thread(adapter.observe)
            turn_prompt = self._build_initial_prompt(
                phase="playground",
                context=state_box["context"],
                adapter=adapter,
                frame_meta=frame_meta,
                continuation_note=continuation_note,
            )
            turn_images = _image_bytes(images)
            terminal_code: str | None = None
            wrapup_seconds = 0.0

            for turn in range(max_turns):
                remaining_wall = (
                    float(params.get("playground_turn_timeout_s", 3600.0))
                    if end == float("inf")
                    else max(0.0, end - time.monotonic())
                )
                if remaining_wall <= 5.0:
                    break
                cur_budget = (await api.read("exam/step_budget")).result
                if cur_budget.get("remaining", 0) <= 0:
                    terminal_code = "STEP_LIMIT"
                    break

                try:
                    reply = (
                        await api.model.coding(
                            handle=handle,
                            system=system_prompt,
                            prompt=turn_prompt,
                            timeout_s=min(28800.0, remaining_wall),
                            images=turn_images,
                            mcp_url=mcp_url,
                            mcp_name="rax",
                            mcp_tool_timeout_s=mcp_tool_timeout_s,
                            stop_on_finalizing=True,
                        )
                    ).result
                except ToolError as exc:
                    bridge.record_terminal(exc.reply)
                    terminal_code = exc.reply.get("code")
                    wrapup_seconds = float(exc.reply.get("remaining_seconds", 0.0))
                    if terminal_code in ("SCENE_CLOSED", "REVIEW_EXPIRED"):
                        return
                    break

                if bridge.terminal is not None:
                    terminal_code = bridge.terminal.get("code")
                    wrapup_seconds = float(bridge.terminal.get("remaining_seconds", 0.0))
                    if terminal_code in ("SCENE_CLOSED", "REVIEW_EXPIRED"):
                        return
                    break

                if reply.get("timed_out"):
                    break

                # Check if agent has already qualified a controller AND settled at least one
                # positive run; if so, finish Playground cleanly rather than looping idly.
                ctrl = self.memory.find_controller(task_id, require_qualified=True)
                if ctrl is not None and state_box["chosen"] is not None:
                    break

                cur_budget = (await api.read("exam/step_budget")).result
                if cur_budget.get("remaining", 0) <= 0:
                    terminal_code = "STEP_LIMIT"
                    break

                turn_prompt = (
                    f"Continue Playground turn {turn + 2}. Remaining step budget: "
                    f"{json.dumps(cur_budget)}. Current best chosen: "
                    f"{json.dumps(state_box['chosen'])}. "
                    "If you have not yet compiled, registered, and rehearsed `controllers/"
                    f"{sanitize_task_id(task_id)}/controller.py` and merged reusable skills via "
                    "`skill_library_merge`, do so now and update `lessons` (`memory/TIPS.md`, "
                    "`handoff/README.md`)."
                )
                turn_images = []

            # On STEP_LIMIT (or finalizing window), run one brief wrap-up turn (no robot moves)
            # so the agent can persist any unmerged skills, controller manifest, or TIPS/handoff.
            if terminal_code in ("STEP_LIMIT", "SCENE_READ_ONLY", "SUBMISSION_PENDING"):
                budget_s = wrapup_seconds or (
                    max(0.0, end - time.monotonic()) if end != float("inf") else 120.0
                )
                if budget_s > 12.0:
                    wrapup_prompt = (
                        "Playground step budget is exhausted (finalizing window). "
                        "Do NOT call any robot motion or reset tools. Immediately save your "
                        "verified findings to `lessons` (`memory/TIPS.md`, `handoff/README.md`), "
                        "run `skill_library_merge` for any ready skill, and call `register_controller` "
                        "if your controller is ready, then stop."
                    )
                    try:
                        await api.model.coding(
                            handle=handle,
                            system=system_prompt,
                            prompt=wrapup_prompt,
                            timeout_s=min(180.0, budget_s - 3.0),
                            mcp_url=mcp_url,
                            mcp_name="rax",
                            mcp_tool_timeout_s=min(120, mcp_tool_timeout_s),
                            stop_on_finalizing=False,
                        )
                    except ToolError as exc:
                        if exc.reply.get("code") in ("SCENE_CLOSED", "REVIEW_EXPIRED"):
                            return
        finally:
            await asyncio.to_thread(server.stop)

        chosen = state_box["chosen"]
        await api.policy.record(
            "verification",
            {
                "phase": "playground",
                "task_id": task_id,
                "chosen": chosen,
                "memory": self.memory.summary(task_id),
            },
        )
        if chosen is None:
            return await self.submit(
                reason="Playground ended without a settled attempt"
            )
        submit_args = {k: v for k, v in chosen.items() if k != "score"}
        return await self.submit(**submit_args)

    async def _run_exam(
        self,
        *,
        context: dict[str, Any],
        params: dict[str, Any],
        end: float,
        bridge: SyncBridge,
        adapter: RobotAdapter,
        vlm: VlmService,
        executor: ControllerExecutor,
        workspace: WorkspaceTools,
    ):
        api = self.api
        task_id = context["task_id"]
        exam_mode = str(params.get("exam_mode", "hybrid")).strip().lower()
        if exam_mode not in ("hybrid", "frozen", "live"):
            raise ValueError(f"Invalid exam_mode {exam_mode!r}; expected hybrid, frozen, or live")

        toolkit = RaxToolkit(
            adapter=adapter,
            vlm=vlm,
            workspace=workspace,
            memory=self.memory,
            executor=executor,
            bridge=bridge,
            task_id=task_id,
            phase="exam",
            mcp_name="rax",
        )

        handoff_context: dict[str, Any] | None = None
        handle: str | None = None

        # --- Phase 1: Compiled-First (Direct Exam fast path, ADR-003) ---
        if exam_mode in ("hybrid", "frozen"):
            ctrl = self.memory.find_controller(task_id, require_qualified=True)
            if ctrl is not None:
                await api.policy.record(
                    "program",
                    {
                        "phase": "exam",
                        "exam_mode": exam_mode,
                        "task_id": task_id,
                        "controller": ctrl["scope_rel"],
                        "digest": ctrl["manifest"].get("digest"),
                    },
                )
                ctrl_timeout = float(params.get("controller_timeout_s", 300.0))
                ctrl_res = await asyncio.to_thread(
                    toolkit.execute_module_in_process,
                    ctrl["entry_path"],
                    entrypoint="main",
                    timeout_s=ctrl_timeout,
                )

                # If the host interrupted the controller with a terminal code, handle below.
                if bridge.terminal is not None:
                    code = bridge.terminal.get("code")
                    if code in ("WALL_LIMIT", "REVIEW_EXPIRED", "SCENE_CLOSED"):
                        return
                    if code == "STEP_LIMIT":
                        return await self._exam_step_limit_review(
                            context=context,
                            params=params,
                            bridge=bridge,
                            adapter=adapter,
                            toolkit=toolkit,
                            handle=None,
                            extra_summary={"controller_result": ctrl_res},
                        )

                if ctrl_res.get("ok"):
                    frame_meta, images = await asyncio.to_thread(adapter.observe)
                    verdict = await asyncio.to_thread(
                        vlm.verify_terminal,
                        context["language"],
                        frame_meta,
                        images,
                        controller_summary={
                            "return_value": ctrl_res.get("return_value"),
                            "steps_used": ctrl_res.get("steps_used"),
                            "stdout_tail": str(ctrl_res.get("stdout", ""))[-1000:],
                        },
                    )
                    digest = self.memory.verify_frozen()
                    await api.policy.record(
                        "verification",
                        {
                            "phase": "exam",
                            "stage": "compiled_first_verifier",
                            "exam_mode": exam_mode,
                            "controller": ctrl["scope_rel"],
                            "steps_used": ctrl_res.get("steps_used", 0),
                            "verdict": verdict,
                            "memory_digest": digest,
                        },
                    )
                    if verdict.get("verified") is True:
                        return await api.done(
                            reason=verdict["reason"],
                            declaration_source="agent",
                        )
                    if exam_mode == "frozen":
                        return await api.give_up(
                            reason=(
                                f"Compiled controller did not pass visual verification: "
                                f"{verdict.get('missing') or verdict.get('reason')}"
                            ),
                            declaration_source="agent",
                        )
                    handoff_context = {
                        "controller": ctrl["scope_rel"],
                        "controller_result": ctrl_res,
                        "terminal_verdict": verdict,
                    }
                else:
                    digest = self.memory.verify_frozen()
                    await api.policy.record(
                        "verification",
                        {
                            "phase": "exam",
                            "stage": "compiled_first_failed",
                            "exam_mode": exam_mode,
                            "controller": ctrl["scope_rel"],
                            "error": ctrl_res.get("error"),
                            "steps_used": ctrl_res.get("steps_used", 0),
                            "memory_digest": digest,
                        },
                    )
                    if exam_mode == "frozen":
                        return await api.give_up(
                            reason=f"Compiled controller failed: {ctrl_res.get('error')}",
                            declaration_source="adapter",
                        )
                    handoff_context = {
                        "controller": ctrl["scope_rel"],
                        "controller_result": ctrl_res,
                    }
            elif exam_mode == "frozen":
                digest = self.memory.verify_frozen()
                await api.policy.record(
                    "verification",
                    {
                        "phase": "exam",
                        "stage": "frozen_no_controller",
                        "task_id": task_id,
                        "memory_digest": digest,
                    },
                )
                return await api.give_up(
                    reason=f"No rehearsal-qualified controller found for {task_id!r} in frozen mode",
                    declaration_source="adapter",
                )

        # --- Phase 2: Live Codex Exam (Zero-shot / Transfer / Hybrid Fallback) ---
        server = RaxMcpServer(toolkit)
        mcp_url = await asyncio.to_thread(server.start)
        mcp_tool_timeout_s = int(params.get("mcp_tool_timeout_s", 300))
        max_exam_turns = int(params.get("max_exam_turns", 3))
        system_prompt = _prompt_template("exam-agent.md")

        try:
            handle = (
                await api.model.open(
                    role="rax-exam", agent="codex", sandbox="read-only"
                )
            ).result

            frame_meta, images = await asyncio.to_thread(adapter.observe)
            turn_prompt = self._build_initial_prompt(
                phase="exam",
                context=context,
                adapter=adapter,
                frame_meta=frame_meta,
                handoff_context=handoff_context,
            )
            turn_images = _image_bytes(images)

            for turn in range(max_exam_turns):
                if toolkit.declared is not None:
                    break
                remaining_wall = (
                    float(params.get("exam_turn_timeout_s", 1800.0))
                    if end == float("inf")
                    else max(0.0, end - time.monotonic())
                )
                if remaining_wall <= 3.0:
                    break

                try:
                    reply = (
                        await api.model.coding(
                            handle=handle,
                            system=system_prompt,
                            prompt=turn_prompt,
                            timeout_s=min(1800.0, remaining_wall),
                            images=turn_images,
                            mcp_url=mcp_url,
                            mcp_name="rax",
                            mcp_tool_timeout_s=mcp_tool_timeout_s,
                            stop_on_finalizing=True,
                        )
                    ).result
                except ToolError as exc:
                    bridge.record_terminal(exc.reply)
                    code = exc.reply.get("code")
                    if code in ("WALL_LIMIT", "REVIEW_EXPIRED", "SCENE_CLOSED"):
                        return
                    if code == "STEP_LIMIT":
                        return await self._exam_step_limit_review(
                            context=context,
                            params=params,
                            bridge=bridge,
                            adapter=adapter,
                            toolkit=toolkit,
                            handle=handle,
                            server_url=mcp_url,
                        )
                    raise

                if toolkit.declared is not None:
                    break
                if bridge.terminal is not None:
                    code = bridge.terminal.get("code")
                    if code in ("WALL_LIMIT", "REVIEW_EXPIRED", "SCENE_CLOSED"):
                        return
                    if code == "STEP_LIMIT":
                        return await self._exam_step_limit_review(
                            context=context,
                            params=params,
                            bridge=bridge,
                            adapter=adapter,
                            toolkit=toolkit,
                            handle=handle,
                            server_url=mcp_url,
                        )
                    break
                if reply.get("timed_out"):
                    break

                turn_prompt = (
                    f"Exam turn {turn + 2}: You ended the previous turn without calling "
                    "`declare_finish`. Either complete the remaining steps and verify visually, "
                    "or call `declare_finish(status='done'|'give_up', reason=...)` right now."
                )
                turn_images = []
        finally:
            await asyncio.to_thread(server.stop)

        digest = self.memory.verify_frozen()
        if toolkit.declared is not None:
            status = toolkit.declared["status"]
            reason = toolkit.declared["reason"]
            await api.policy.record(
                "verification",
                {
                    "phase": "exam",
                    "stage": "live_exam_declared",
                    "decision": toolkit.declared,
                    "memory_digest": digest,
                },
            )
            settle = api.done if status == "done" else api.give_up
            return await settle(reason=reason, declaration_source="agent")

        # Never fabricate an autonomous `done` when the agent did not declare.
        await api.policy.record(
            "verification",
            {
                "phase": "exam",
                "stage": "live_exam_undeclared",
                "memory_digest": digest,
            },
        )
        return await api.give_up(
            reason="Exam agent ended without calling declare_finish",
            declaration_source="adapter",
        )

    async def _exam_step_limit_review(
        self,
        *,
        context: dict[str, Any],
        params: dict[str, Any],
        bridge: SyncBridge,
        adapter: RobotAdapter,
        toolkit: RaxToolkit,
        handle: str | None,
        server_url: str | None = None,
        extra_summary: dict[str, Any] | None = None,
    ):
        """Handle Exam STEP_LIMIT frozen-frame review using ``observation_ref``."""
        api = self.api
        terminal = bridge.terminal or {}
        remaining_s = float(terminal.get("remaining_seconds", 60.0))
        if remaining_s <= 2.0:
            return

        obs_ref = terminal.get("observation_ref")
        try:
            frame_meta, images = await asyncio.to_thread(adapter.observe, ref=obs_ref)
        except Exception:
            frame_meta, images = {"frame_id": adapter.latest_frame_id}, []

        toolkit.set_review_only(True)
        owned_server: RaxMcpServer | None = None
        if server_url is None:
            owned_server = RaxMcpServer(toolkit)
            server_url = await asyncio.to_thread(owned_server.start)

        try:
            if handle is None:
                handle = (
                    await api.model.open(
                        role="rax-exam-review", agent="codex", sandbox="read-only"
                    )
                ).result
            review_prompt = (
                "STEP_LIMIT reached! The simulator is frozen at the final frame shown in the "
                "attached images. No further movement is possible. Inspect the final frame "
                "against the task instruction below and immediately call ONLY "
                "`declare_finish(status='done'|'give_up', reason=...)`.\n\n"
                f"## Task Instruction\n{context['language']}\n\n"
                f"## Frozen Final Frame Metadata\n{json.dumps(frame_meta, ensure_ascii=False)}\n"
                + (
                    f"\n## Prior Controller Summary\n{json.dumps(extra_summary, ensure_ascii=False)[:1500]}\n"
                    if extra_summary
                    else ""
                )
            )
            try:
                await api.model.coding(
                    handle=handle,
                    system=_prompt_template("exam-agent.md"),
                    prompt=review_prompt,
                    timeout_s=min(180.0, max(5.0, remaining_s - 2.0)),
                    images=_image_bytes(images),
                    mcp_url=server_url,
                    mcp_name="rax",
                    mcp_tool_timeout_s=60,
                    stop_on_finalizing=False,
                )
            except ToolError as exc:
                if exc.reply.get("code") in ("WALL_LIMIT", "REVIEW_EXPIRED", "SCENE_CLOSED"):
                    return
        finally:
            if owned_server is not None:
                await asyncio.to_thread(owned_server.stop)

        digest = self.memory.verify_frozen()
        if toolkit.declared is None:
            # RoboRSIBench host review strictly forbids fabricated declarations after STEP_LIMIT.
            return
        status = toolkit.declared["status"]
        reason = toolkit.declared["reason"]
        await api.policy.record(
            "verification",
            {
                "phase": "exam",
                "stage": "step_limit_review",
                "decision": toolkit.declared,
                "memory_digest": digest,
            },
        )
        settle = api.done if status == "done" else api.give_up
        return await settle(reason=reason, declaration_source="agent")
