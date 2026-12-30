"""Fast-RUA two-tool episode loop (``python`` + ``finish``), frozen review, and ``self_curate``."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from rua_harness.runtime.conversation import Conversation

from . import ROOT
from .adapter import RoboRSIBenchRobot
from .bridge import SyncBridge
from .cell_kernel import InProcessCellKernel
from .clients import MeteredSam3Client, MeteredVllmClient, load_ports
from .skills import SkillStore, sanitize_slug

TOOL_TEXT_MAX = 16_000
IMAGES_MAX = 20
IMAGES_LOW = 14

PYTHON_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "python",
        "description": (
            "Run Python code in your persistent session (`robot`, `np` and `math` are defined; "
            "variables stay between calls). Returns what the code printed, the value of a final "
            "expression, and any error. Pictures from robot.look() follow the result."
        ),
        "parameters": {
            "type": "object",
            "properties": {"code": {"type": "string", "description": "Python code to run."}},
            "required": ["code"],
        },
    },
}

FINISH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "finish",
        "description": (
            "End the episode now and declare the final verdict based on direct visual and sensor "
            "evidence from the current scene."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["done", "give_up", "no_budget", "stuck", "keep_partial"],
                    "description": (
                        "done: all task requirements are visually/sensorially verified complete; "
                        "give_up / no_budget / stuck / keep_partial: task is incomplete or unachievable."
                    ),
                },
                "summary": {
                    "type": "string",
                    "description": "Concise evidence-backed summary of the final scene state.",
                },
            },
            "required": ["status", "summary"],
        },
    },
}

ALL_TOOLS = [PYTHON_TOOL, FINISH_TOOL]
REVIEW_ONLY_TOOLS = [FINISH_TOOL]


def _template(name: str) -> str:
    return (ROOT / "prompts" / name).read_text(encoding="utf-8").strip()


def _truncate_tool_text(text: str, limit: int = TOOL_TEXT_MAX) -> str:
    if len(text) <= limit:
        return text
    half = (limit - 40) // 2
    return text[:half] + "\n... [middle truncated] ...\n" + text[-half:]


def _parse_tool_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        parsed = json.loads(raw_args)
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"Expected JSON object tool arguments, got {raw_args!r}")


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


def _load_resource_images(workspace: Path, resources: list[str]) -> list[tuple[np.ndarray, str]]:
    loaded: list[tuple[np.ndarray, str]] = []
    for rel in resources:
        path = workspace / rel
        if path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
            continue
        try:
            with Image.open(path) as img:
                loaded.append((np.asarray(img.convert("RGB"), dtype=np.uint8), f"reference {rel}"))
        except OSError:
            continue
    return loaded


class FastRuaWorker:
    """Execute one Fast-RUA episode against local vLLM + SAM3 and optional ``self_curate``."""

    def __init__(
        self,
        api: Any,
        context: dict[str, Any],
        skills: SkillStore,
        params: dict[str, Any],
        end: float,
        *,
        ports_path: Path | None = None,
    ) -> None:
        self.api = api
        self.context = context
        self.skills = skills
        self.params = dict(params or {})
        self.end = float(end)
        self.exam = api.phase == "exam"
        self.ports_path = ports_path

        self.terminal: dict[str, Any] | None = None
        self.declared = False
        self.trace: list[dict[str, Any]] = []
        self.bridge: SyncBridge | None = None
        self.vllm: MeteredVllmClient | None = None
        self.sam3: MeteredSam3Client | None = None
        self.robot: RoboRSIBenchRobot | None = None
        self.kernel: InProcessCellKernel | None = None

    @property
    def seconds(self) -> float:
        if self.end == float("inf"):
            return float("inf")
        return max(0.0, self.end - time.monotonic())

    def _build_task_card(self) -> str:
        assert self.robot is not None
        skill_slot = self.skills.render_task_skill_slot()
        parts = [
            f"# Task Card\n- Task: `{self.context['task_id']}` | Seed: `{self.context['seed']}`",
            f"- Instruction: {self.context['language']}",
            f"- Step budget: `{json.dumps(self.context['budget'])}`",
            f"- Arms: `{self.robot.arms}` | Cameras: `{self.robot.cameras}` | Mobile: `{self.robot.mobile}`",
            *(
                f"@<workspace>/prompts/{name}.md\n{text}"
                for name, text in self.context["docs"].items()
            ),
            f"## Initial Status\n{self.robot.status()}",
        ]
        if skill_slot:
            parts.append("## Task-specific skill\n" + skill_slot)
        return "\n\n".join(parts)

    async def _setup(self) -> None:
        ports = load_ports(self.ports_path)
        if "vllm" not in ports:
            raise ValueError("policy/fast_rua/ports.json must configure 'vllm' port")
        self.bridge = SyncBridge(self.api, self.end)
        model_name = str(self.params.get("model", "fast-rua-qwen27b"))
        self.vllm = MeteredVllmClient(
            ports["vllm"],
            self.api,
            model=model_name,
            max_tokens=int(self.params.get("max_tokens", 4096)),
            temperature=float(self.params.get("temperature", 0.0)),
            timeout_s=float(self.params.get("request_timeout_s", 120.0)),
        )
        if "sam3" in ports:
            self.sam3 = MeteredSam3Client(ports["sam3"], self.bridge)
        self.robot = await asyncio.to_thread(
            RoboRSIBenchRobot,
            self.bridge,
            task_name=self.context["task_id"],
            instruction=self.context["language"],
            sam3_client=self.sam3,
        )
        self.kernel = InProcessCellKernel(self.robot)

    def close(self) -> None:
        if self.robot is not None:
            self.robot.shutdown()
            self.robot = None
        if self.vllm is not None:
            self.vllm.close()
            self.vllm = None
        self.sam3 = None

    async def run(self) -> dict[str, Any]:
        """Run Fast-RUA's non-thinking two-tool loop until ``finish``, ``STEP_LIMIT``, or turn cap."""
        await self._setup()
        assert (
            self.bridge is not None
            and self.vllm is not None
            and self.robot is not None
            and self.kernel is not None
        )

        system = _template("system.md")
        images_max = int(self.params.get("images_max", IMAGES_MAX))
        images_low = int(self.params.get("images_low", IMAGES_LOW))
        conv = Conversation(system, images_max=images_max, images_low=images_low)

        # Pin initial RGB camera frames + public resources/ reference images (KV-cache friendly!)
        init_rgbs = await asyncio.to_thread(self.robot.capture_rgb_views)
        pinned_pics = [
            conv.picture(rgb, f"initial {cam}", pinned=True, kind="initial")
            for cam, rgb in init_rgbs.items()
        ]
        for ref_rgb, caption in _load_resource_images(Path.cwd(), self.context["resources"]):
            pinned_pics.append(conv.picture(ref_rgb, caption, pinned=True, kind="resource"))
        task_card = await asyncio.to_thread(self._build_task_card)
        conv.user(task_card, pinned_pics)

        max_turns = int(self.params.get("max_turns", 60))
        cell_timeout_s = float(self.params.get("cell_timeout_s", 120.0))
        verdict: dict[str, Any] | None = None

        for _turn in range(max_turns):
            if self.seconds <= 2.0:
                break
            conv.trim()
            reply = await self.vllm.chat(
                conv.wire(),
                tools=ALL_TOOLS,
                enable_thinking=False,
                role="policy",
                timeout_s=min(120.0, max(5.0, self.seconds)),
            )
            conv.assistant(reply.text, reply.calls, reasoning=reply.reasoning)

            if not reply.calls:
                conv.user(
                    "Continue with the `python` tool to act/verify, or call `finish` with "
                    "`status='done'|'give_up'` once you have verified the scene."
                )
                continue

            new_pictures: list[Any] = []
            for call in reply.calls:
                call_id = str(call.get("id") or "call_0")
                fn = call.get("function") or {}
                name = str(fn.get("name") or "")
                try:
                    args = _parse_tool_args(fn.get("arguments"))
                except ValueError as exc:
                    conv.tool(call_id, f"Invalid tool arguments: {exc}")
                    continue

                if name == "finish":
                    raw_status = str(args.get("status") or "give_up").strip().lower()
                    summary = str(args.get("summary") or "").strip()
                    if not summary:
                        conv.tool(call_id, "Error: finish requires a non-empty summary.")
                        continue
                    action = "done" if raw_status == "done" else "give_up"
                    verdict = {"action": action, "reason": summary, "raw_status": raw_status}
                    self.declared = True
                    conv.tool(call_id, f"Recorded verdict: {action} ({summary})")
                    break

                if name == "python":
                    code = str(args.get("code") or "")
                    self.robot.pending_pictures.clear()
                    res = await asyncio.to_thread(
                        self.kernel.run_cell, code, timeout_s=cell_timeout_s
                    )
                    self.trace.append(
                        {"code": code[:500], "ok": res.ok, "output": res.output[:500]}
                    )
                    conv.tool(call_id, _truncate_tool_text(res.output))
                    for img_rgb, caption in self.robot.pending_pictures[:8]:
                        new_pictures.append(conv.picture(img_rgb, caption, pinned=False))
                    self.robot.pending_pictures.clear()
                    if res.terminal is not None:
                        self.terminal = dict(res.terminal)
                        break
                    continue

                conv.tool(call_id, f"Unknown tool: {name!r}")

            if verdict is not None:
                return verdict

            if self.terminal is not None:
                break

            if new_pictures:
                conv.user("Pictures from robot.look():", new_pictures)

        # Exam STEP_LIMIT frozen-frame review: attach terminal observation_ref RGBs and expose ONLY finish
        if (
            self.exam
            and not self.declared
            and self.terminal is not None
            and self.terminal.get("code") == "STEP_LIMIT"
        ):
            rem_s = float(self.terminal.get("remaining_seconds", 60.0))
            if rem_s > 2.0:
                obs_ref = self.terminal.get("observation_ref")
                try:
                    frozen_rgbs = await asyncio.to_thread(
                        self.robot.capture_rgb_views, ref=obs_ref
                    )
                    frozen_pics = [
                        conv.picture(rgb, f"frozen final {cam}", pinned=False)
                        for cam, rgb in frozen_rgbs.items()
                    ]
                except Exception:
                    frozen_pics = []
                conv.user(
                    "STEP_LIMIT reached! The scene is frozen at the final frame shown above. "
                    "Inspect the final pictures against the task instruction and call ONLY "
                    "`finish(status='done'|'give_up', summary=...)`.",
                    frozen_pics,
                )
                conv.trim()
                rev_reply = await self.vllm.chat(
                    conv.wire(),
                    tools=REVIEW_ONLY_TOOLS,
                    enable_thinking=False,
                    role="policy",
                    timeout_s=min(60.0, max(5.0, rem_s - 2.0)),
                )
                for call in rev_reply.calls:
                    fn = call.get("function") or {}
                    if fn.get("name") == "finish":
                        try:
                            args = _parse_tool_args(fn.get("arguments"))
                        except ValueError:
                            continue
                        summary = str(args.get("summary") or "").strip()
                        raw_status = str(args.get("status") or "give_up").strip().lower()
                        if summary:
                            self.declared = True
                            return {
                                "action": "done" if raw_status == "done" else "give_up",
                                "reason": summary,
                                "raw_status": raw_status,
                            }

        return {"action": "give_up", "reason": "Fast-RUA ended without calling finish"}

    async def self_curate(
        self, decision: dict[str, Any], settlement: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Optional ``self_curate`` Playground turn reusing the SAME local vLLM with ``enable_thinking=True``."""
        if self.exam:
            raise RuntimeError("Fast-RUA skills are frozen during Exam")
        assert self.vllm is not None

        score = float((settlement or {}).get("score") or 0.0)
        solved = bool(settlement is not None and score >= 100.0)
        prompt = json.dumps(
            {
                "task_id": self.context["task_id"],
                "instruction": self.context["language"],
                "seed": self.context.get("seed"),
                "generation": self.context.get("generation"),
                "decision": decision,
                "settlement": settlement,
                "solved": solved,
                "trace": self.trace[-30:],
                "existing_skills": self.skills.render_task_skill_slot(),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        messages = [
            {"role": "system", "content": _template("self_curate.md")},
            {"role": "user", "content": prompt},
        ]
        reply = await self.vllm.chat(
            messages,
            tools=None,
            enable_thinking=True,
            role="curate",
            timeout_s=min(180.0, max(10.0, self.seconds)),
        )
        saved_path: str | None = None
        if reply.text.strip():
            slug = sanitize_slug(self.context["task_id"])
            dest = self.skills.save_skill(slug, reply.text.strip())
            saved_path = dest.relative_to(self.skills.workspace).as_posix()
        record = {
            "phase": "playground_self_curate",
            "mode": "self_curate",
            "task_id": self.context["task_id"],
            "settlement": settlement,
            "solved": solved,
            "saved_skill": saved_path,
            "usage": reply.usage,
        }
        await self.api.policy.record("verification", record)
        return record
