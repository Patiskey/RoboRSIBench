"""Per-seed RPent worker, upstream HttpMcpServer bridge, Exam review, and post-settlement curator."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from plugin.RoboRSIBench.policy.base_policy import ToolError
from rpent.planner.base import execute_tool
from rpent.planner.utils.http_mcp_server import (
    SERVER_NAME,
    HttpMcpServer,
    _strip_mcp_prefix,
    mcp_result,
)
from rpent.tools.base import ToolResult, finish_payload
from rpent.utils.daemon import pick_free_port
from rpent.utils.templates import substitute

from . import ephemeral_root
from .bridge import SyncBridge
from .memory import RoboRSIBenchMemoryManager, sanitize_token
from .navigation import RobotAdapter
from .prompts import (
    build_curator_system_prompt,
    build_episode_user_prompt,
    build_exam_system_prompt,
    build_explorer_system_prompt,
)
from .sam3 import load_optional_sam3
from .toolkit import RoboRSIBenchToolkit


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
    scene = prompts.get("scene") or prompts.get("environment") or "roborsibench"
    protocol = prompts.get("protocol") or api.phase or "direct"
    return {
        "docs": docs,
        "language": data.get("exam/instruction", docs["instruction"]),
        "resources": resources,
        "prompts": prompts,
        "task_id": str(task_id),
        "scene": str(scene),
        "protocol": str(protocol),
        "seed": data.get("exam/seed"),
        "generation": data.get("exam/generation"),
        "tools": list(data.get("exam/tools") or ()),
        "budget": dict(data.get("exam/step_budget") or {}),
    }


def deadline(context: dict[str, Any], started: float, params: dict[str, Any]) -> float:
    wall = re.search(
        r"wall time limit is ([\d.]+) seconds",
        context["docs"]["protocol"],
        re.IGNORECASE,
    )
    limits = [float(wall[1])] if wall else []
    if params.get("wall_seconds"):
        limits.append(float(params["wall_seconds"]))
    return started + min(limits, default=float("inf"))


def _to_mcp_call_result(raw: dict[str, Any]) -> types.CallToolResult:
    blocks: list[types.TextContent | types.ImageContent] = []
    for item in raw.get("content", ()):
        if item.get("type") == "image":
            blocks.append(
                types.ImageContent(
                    type="image",
                    data=str(item["data"]),
                    mimeType=str(item.get("mimeType", "image/png")),
                )
            )
        else:
            blocks.append(types.TextContent(type="text", text=str(item.get("text", ""))))
    return types.CallToolResult(content=blocks, isError=bool(raw.get("isError", False)))


class _CompatHttpMcpServer:
    """Fallback Streamable-HTTP MCP server for ``mcp>=2.0`` environments (e.g. CPU tests).

    On ``mcp 1.x`` (production RoboRSIBench Linux environments),
    :func:`create_mcp_server` returns upstream
    ``rpent.planner.utils.http_mcp_server.HttpMcpServer`` verbatim.
    """

    def __init__(
        self,
        toolkit: RoboRSIBenchToolkit,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        path: str = "/mcp",
        on_tool_result: Callable[[str, dict[str, Any], ToolResult], None] | None = None,
    ) -> None:
        self._toolkit = toolkit
        self._on_tool_result = on_tool_result
        self._host = host
        self._port = port or pick_free_port(host)
        self._path = path if path.startswith("/") else f"/{path}"
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self._host}:{self._port}{self._path}/"

    def _build_asgi(self) -> Any:
        finished = False

        async def _on_list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
            tools = [
                types.Tool(
                    name=decl.name,
                    description=str(decl.description),
                    inputSchema=substitute(decl.input_schema),
                )
                for decl in self._toolkit.list_tools()
            ]
            return types.ListToolsResult(tools=tools)

        async def _on_call_tool(
            ctx: Any, params: types.CallToolRequestParams
        ) -> types.CallToolResult:
            nonlocal finished
            lookup = _strip_mcp_prefix(params.name)
            args = dict(params.arguments or {})
            if finished:
                tr = ToolResult(data={"error": "The agent session has already finished."})
            else:
                tr = await execute_tool(self._toolkit, lookup, args)
            if finish_payload(lookup, tr.data, is_error=tr.is_error) is not None:
                finished = True
            if self._on_tool_result is not None:
                self._on_tool_result(lookup, args, tr)
            return _to_mcp_call_result(mcp_result(tr))

        mcp_app = Server(
            SERVER_NAME,
            version="0.1.0",
            on_list_tools=_on_list_tools,
            on_call_tool=_on_call_tool,
        )
        session_manager = StreamableHTTPSessionManager(
            app=mcp_app, stateless=True, json_response=True
        )

        async def asgi_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope["type"] == "lifespan":
                while True:
                    event = await receive()
                    if event["type"] == "lifespan.startup":
                        async with session_manager.run():
                            await send({"type": "lifespan.startup.complete"})
                            shutdown = await receive()
                            if shutdown["type"] != "lifespan.shutdown":
                                break
                            await send({"type": "lifespan.shutdown.complete"})
                        break
                    if event["type"] == "lifespan.shutdown":
                        await send({"type": "lifespan.shutdown.complete"})
                        break
                return
            if scope["type"] == "http":
                await session_manager.handle_request(scope, receive, send)

        return asgi_app

    def start(self, *, ready_timeout_s: float = 30.0) -> str:
        if self._thread is not None:
            return self.url
        config = uvicorn.Config(
            self._build_asgi(),
            host=self._host,
            port=self._port,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, name="rpent-mcp-compat", daemon=True
        )
        self._thread.start()

        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "rpent-hc", "version": "0.1.0"},
            },
        }
        transport = httpx.HTTPTransport(retries=10)
        with httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(ready_timeout_s, connect=2.0),
            trust_env=False,
        ) as client:
            resp = client.post(
                self.url,
                json=body,
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
            )
            if not (resp.is_success and "result" in resp.json()):
                raise RuntimeError(
                    f"CompatHttpMcpServer not ready: HTTP {resp.status_code}: {resp.text[:200]}"
                )
        return self.url

    def stop(self, *, timeout_s: float = 5.0) -> bool:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            if self._thread.is_alive():
                return False
        self._server = None
        self._thread = None
        return True


def create_mcp_server(
    toolkit: RoboRSIBenchToolkit,
    *,
    on_tool_result: Callable[[str, dict[str, Any], ToolResult], None] | None = None,
) -> HttpMcpServer | _CompatHttpMcpServer:
    """Return upstream ``HttpMcpServer`` on ``mcp 1.x`` or a protocol-identical ``mcp 2.x`` server."""
    if hasattr(Server, "list_tools"):
        return HttpMcpServer(toolkit, on_tool_result=on_tool_result)
    return _CompatHttpMcpServer(toolkit, on_tool_result=on_tool_result)


def _extract_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object from curator output (allowing fenced ```json blocks)."""
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.S)
    if fence:
        cleaned = fence.group(1)
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start >= 0 and end > start:
            cleaned = cleaned[start : end + 1]
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Curator response must be a JSON object")
    return parsed


class Worker:
    """Execute one per-seed RPent MCP episode (and optional post-settlement curation)."""

    def __init__(
        self,
        api: Any,
        context: dict[str, Any],
        memory: RoboRSIBenchMemoryManager,
        params: dict[str, Any],
        end: float,
        *,
        ephemeral_dir: Path | None = None,
        ports_path: Path | None = None,
        continuation_note: dict[str, Any] | None = None,
    ) -> None:
        self.api = api
        self.context = context
        self.memory = memory
        self.params = dict(params or {})
        self.end = float(end)
        self.exam = api.phase == "exam"
        self.ephemeral_dir = (ephemeral_dir or ephemeral_root()).resolve()
        self.ports_path = ports_path
        self.continuation_note = continuation_note

        self.reserve = 3.0 if self.exam else float(self.params.get("summary_seconds", 60.0))
        if self.end != float("inf"):
            self.reserve = min(self.reserve, max(1.0, (self.end - time.monotonic()) * 0.2))

        self.terminal: dict[str, Any] | None = None
        self.declared = False
        self.handle: str | None = None
        self.bridge: SyncBridge | None = None
        self.adapter: RobotAdapter | None = None
        self.toolkit: RoboRSIBenchToolkit | None = None
        self._sam3: Any = None

    @property
    def seconds(self) -> float:
        if self.end == float("inf"):
            return float("inf")
        return max(0.0, self.end - time.monotonic() - self.reserve)

    def fallback(self, reason: str) -> dict[str, Any]:
        return {"action": "give_up", "reason": reason}

    async def _setup(self) -> None:
        budget_end = self.end - self.reserve if self.end != float("inf") else float("inf")
        self.bridge = SyncBridge(self.api, budget_end)
        keep_depth = int(self.params.get("keep_last_depth_steps", 4))
        gen = self.context.get("generation")
        gen_tag = gen if gen is not None else f"seed_{self.context.get('seed', 0)}"
        self.adapter = await asyncio.to_thread(
            RobotAdapter,
            self.bridge,
            self.context["task_id"],
            self.context["language"],
            generation=gen_tag,
            ephemeral_dir=self.ephemeral_dir,
            keep_last_depth_steps=keep_depth,
        )
        self._sam3 = load_optional_sam3(self.bridge, ports_path=self.ports_path)
        self.toolkit = RoboRSIBenchToolkit(
            adapter=self.adapter,
            memory=self.memory,
            bridge=self.bridge,
            sam3=self._sam3,
        )

    async def run(self) -> dict[str, Any]:
        """Run one fresh ``HttpMcpServer`` + Codex handle session for this seed."""
        await self._setup()
        assert self.bridge is not None and self.adapter is not None and self.toolkit is not None

        role = "rpent-exam" if self.exam else "rpent-explorer"
        self.handle = (
            await self.api.model.open(role=role, agent="codex", sandbox="read-only")
        ).result

        server = create_mcp_server(self.toolkit)
        mcp_url = await asyncio.to_thread(server.start)
        default_tool_timeout = 300 if self.exam else 600
        mcp_tool_timeout_s = int(self.params.get("mcp_tool_timeout_s", default_tool_timeout))
        max_turns = int(self.params.get("max_turns", 3 if self.exam else 4))
        system_prompt = (
            build_exam_system_prompt(has_sam3=self._sam3 is not None)
            if self.exam
            else build_explorer_system_prompt(has_sam3=self._sam3 is not None)
        )

        try:
            init_obs = await asyncio.to_thread(
                self.adapter.capture_observation, command={"action": "initial_observation"}
            )
            turn_prompt = build_episode_user_prompt(
                phase=self.api.phase,
                context=self.context,
                embodiment_summary=self.adapter.embodiment_summary(),
                memory_overview=self.memory.aggregated_overview(
                    current_task_id=self.context["task_id"]
                ),
                initial_state=init_obs.data,
                continuation_note=self.continuation_note,
            )
            turn_images = list(init_obs.images[:6])

            for turn in range(max_turns):
                if self.toolkit.declared is not None:
                    self.declared = True
                    return dict(self.toolkit.declared)
                rem_wall = (
                    float(self.params.get("turn_timeout_s", 1800.0 if self.exam else 3600.0))
                    if self.end == float("inf")
                    else max(0.0, self.seconds)
                )
                if rem_wall <= 3.0:
                    break

                try:
                    reply = (
                        await self.api.model.coding(
                            handle=self.handle,
                            system=system_prompt,
                            prompt=turn_prompt,
                            timeout_s=min(28800.0, rem_wall),
                            images=turn_images,
                            mcp_url=mcp_url,
                            mcp_name=SERVER_NAME,
                            mcp_tool_timeout_s=mcp_tool_timeout_s,
                            stop_on_finalizing=True,
                        )
                    ).result
                except ToolError as exc:
                    self.bridge.record_terminal(exc.reply)
                    self.terminal = dict(exc.reply)
                    break

                if self.toolkit.declared is not None:
                    self.declared = True
                    return dict(self.toolkit.declared)

                if self.bridge.terminal is not None:
                    self.terminal = dict(self.bridge.terminal)
                    break

                if reply.get("timed_out"):
                    break

                cur_budget = (await self.api.read("exam/step_budget")).result
                if cur_budget.get("remaining", 0) <= 0:
                    self.terminal = {"code": "STEP_LIMIT", "error": "Step budget exhausted"}
                    break

                turn_prompt = (
                    f"Turn {turn + 2}: You ended the previous turn without calling `finish`. "
                    f"Remaining step budget: {json.dumps(cur_budget)}. "
                    "Continue executing toward the remaining unmet subgoals, or verify the "
                    "current scene and call `finish(status='done'|'give_up', summary=...)`."
                )
                turn_images = []

            # Exam STEP_LIMIT frozen-frame review on the SAME handle (exposing only `finish`).
            if (
                self.exam
                and not self.declared
                and self.terminal is not None
                and self.terminal.get("code") == "STEP_LIMIT"
            ):
                decision = await self._exam_frozen_review(
                    system_prompt=system_prompt,
                    mcp_url=mcp_url,
                )
                if decision is not None:
                    return decision

        finally:
            await asyncio.to_thread(server.stop)
            if self._sam3 is not None:
                self._sam3.close()
                self._sam3 = None

        if self.toolkit.declared is not None:
            self.declared = True
            return dict(self.toolkit.declared)
        return self.fallback("Agent ended without calling finish")

    async def _exam_frozen_review(
        self, *, system_prompt: str, mcp_url: str
    ) -> dict[str, Any] | None:
        assert self.adapter is not None and self.toolkit is not None and self.handle is not None
        terminal = self.terminal or {}
        remaining_s = float(terminal.get("remaining_seconds", 60.0))
        if remaining_s <= 2.0:
            return None

        obs_ref = terminal.get("observation_ref")
        try:
            frozen_obs = await asyncio.to_thread(
                self.adapter.capture_observation,
                command={"action": "step_limit_review"},
                ref=obs_ref,
            )
            frame_meta = frozen_obs.data
            images = list(frozen_obs.images[:6])
        except Exception:
            frame_meta = {"step_idx": self.adapter.env_state.latest_step}
            images = []

        self.toolkit.set_review_only(True)
        review_prompt = (
            "STEP_LIMIT reached! The simulator is frozen at the final frame shown in the "
            "attached images. No further movement is possible. Inspect the final frame "
            "against the task instruction below and immediately call ONLY "
            "`finish(status='done'|'give_up', summary=...)`.\n\n"
            f"## Task Instruction\n{self.context['language']}\n\n"
            f"## Frozen Final Frame Metadata\n{json.dumps(frame_meta, ensure_ascii=False)}"
        )
        try:
            await self.api.model.coding(
                handle=self.handle,
                system=system_prompt,
                prompt=review_prompt,
                timeout_s=min(180.0, max(5.0, remaining_s - 2.0)),
                images=images,
                mcp_url=mcp_url,
                mcp_name=SERVER_NAME,
                mcp_tool_timeout_s=60,
                stop_on_finalizing=False,
            )
        except ToolError as exc:
            self.terminal = dict(exc.reply)
            return None

        if self.toolkit.declared is not None:
            self.declared = True
            return dict(self.toolkit.declared)
        return None

    async def curate(
        self,
        curator_handle: str,
        decision: dict[str, Any],
        settlement: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Run 1 read-only curator turn with real ``settlement.score`` and merge into 3-layer memory."""
        if self.exam:
            raise RuntimeError("Exam memory is strictly frozen")
        assert self.adapter is not None and self.toolkit is not None

        task_id = self.context["task_id"]
        seed = self.context.get("seed")
        gen = self.context.get("generation")
        cell_tag = sanitize_token(
            f"{task_id}_s{seed}_g{gen}", fallback=f"cell_{int(time.time())}"
        )
        self.toolkit.write_recipe_and_audit(
            cell_tag,
            task_id=task_id,
            seed=seed,
            generation=gen,
            decision=decision,
            settlement=settlement,
        )

        score = float((settlement or {}).get("score") or 0.0)
        solved = bool(settlement is not None and score >= 100.0)
        curator_system = build_curator_system_prompt(
            suite=sanitize_token(self.context.get("scene", "roborsibench")),
            regime=sanitize_token(self.context.get("protocol", "direct")),
            task_id=sanitize_token(task_id),
            cell=cell_tag,
            seed=str(seed if seed is not None else 0),
        )
        curator_prompt = json.dumps(
            {
                "task_id": task_id,
                "scene": self.context.get("scene"),
                "protocol": self.context.get("protocol"),
                "instruction": self.context["language"],
                "seed": seed,
                "generation": gen,
                "cell_tag": cell_tag,
                "decision": decision,
                "settlement": settlement,
                "solved": solved,
                "tool_trace": self.toolkit.trace[-60:],
                "current_memory_overview": self.memory.aggregated_overview(
                    current_task_id=task_id
                ),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )

        rem_s = (
            180.0
            if self.end == float("inf")
            else max(0.0, self.end - time.monotonic() - 1.5)
        )
        parsed: dict[str, Any] = {}
        curator_error: str | None = None
        if rem_s > 5.0:
            try:
                reply = (
                    await self.api.model.coding(
                        handle=curator_handle,
                        system=curator_system,
                        prompt=curator_prompt,
                        timeout_s=min(180.0, rem_s),
                        stop_on_finalizing=False,
                    )
                ).result
                if not reply.get("timed_out") and reply.get("output"):
                    parsed = _extract_json_object(str(reply["output"]))
            except (ToolError, ValueError, KeyError, TypeError) as exc:
                if isinstance(exc, ToolError) and exc.reply.get("code") in (
                    "REVIEW_EXPIRED",
                    "SCENE_CLOSED",
                ):
                    raise
                curator_error = f"{type(exc).__name__}: {exc}"

        drafts = parsed.get("drafts") if isinstance(parsed.get("drafts"), list) else []
        staged = 0
        for item in drafts:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("filename") or "").strip()
            content = str(item.get("content") or "")
            if fname and content.strip():
                self.memory.write_inbox_draft(cell_tag, fname, content)
                staged += 1

        task_note = parsed.get("task_specific_note")
        if not isinstance(task_note, str):
            task_note = None

        merged = self.memory.merge_memory(
            cell_tag=cell_tag,
            run_state_dir=self.adapter.session_dir,
            solved=solved,
            task_specific_note=task_note,
        )
        report = {
            "phase": "playground_curation",
            "cell_tag": cell_tag,
            "decision": decision,
            "settlement": settlement,
            "solved": solved,
            "staged_drafts": staged,
            "merged": merged,
            "summary": parsed.get("summary") or curator_error or "Curated episode memory",
            "memory": self.memory.summary(),
        }
        await self.api.policy.record("verification", report)
        return report
