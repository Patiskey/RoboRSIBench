"""In-process Streamable-HTTP MCP server and single-source-of-truth RAX tool contract.

Serves Codex inside RoboRSIBench's ``bwrap --unshare-all`` coding sandbox over
``http://127.0.0.1:<free_port>/mcp/`` (routed by the host's ``coding_relay.py``),
supporting both ``mcp`` 1.x and ``mcp`` 2.x SDKs transparently.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from .bridge import SyncBridge, TerminalStop
from .context import ROBOT_CONTEXT_TOOLS, InProcessContext
from .executor import ControllerExecutor
from .memory import RaxMemory, sanitize_task_id
from .navigation import RobotAdapter
from .skills import merge_skill, record_rehearsal_result, register_controller
from .vlm import VlmService
from .workspace_tools import WorkspaceTools


def _pick_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _json_text(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _ok_result(payload: Any, images: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": _json_text(payload)}]
    for img in images or ():
        content.append(
            {
                "type": "image",
                "mimeType": img.get("mimeType", "image/png"),
                "data": img["data"],
            }
        )
    return {"content": content, "isError": False}


def _err_result(message: str, **extra: Any) -> dict[str, Any]:
    payload = {"ok": False, "error": str(message), **extra}
    return {
        "content": [{"type": "text", "text": _json_text(payload)}],
        "isError": True,
    }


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


class RaxToolkit:
    """Single source of truth for RAX MCP tool declarations, validation, and dispatch.

    Both Codex MCP calls and compiled ``controller.py:main(ctx)`` calls flow through
    the exact same validation and robot adapter methods.
    """

    def __init__(
        self,
        *,
        adapter: RobotAdapter,
        vlm: VlmService,
        workspace: WorkspaceTools,
        memory: RaxMemory,
        executor: ControllerExecutor,
        bridge: SyncBridge,
        task_id: str,
        phase: str,
        settle_callback: Callable[..., dict[str, Any]] | None = None,
        review_only: bool = False,
        mcp_name: str = "rax",
    ):
        self.adapter = adapter
        self.vlm = vlm
        self.workspace = workspace
        self.memory = memory
        self.executor = executor
        self.bridge = bridge
        self.task_id = task_id
        self.phase = phase
        self.settle_callback = settle_callback
        self.review_only = bool(review_only)
        self.mcp_name = mcp_name

        self._lock = threading.RLock()
        self._active_tokens: dict[str, frozenset[str]] = {}
        self.declared: dict[str, Any] | None = None
        self.finished: bool = False
        self.tool_call_count: int = 0

    def set_review_only(self, enabled: bool) -> None:
        with self._lock:
            self.review_only = bool(enabled)
            if enabled:
                self.finished = False

    def reset_finish_latch(self) -> None:
        with self._lock:
            self.finished = False
            self.declared = None

    def available_robot_context_tools(self) -> frozenset[str]:
        """Return the subset of A-class robot/VLM tools currently available on this embodiment."""
        names = {
            "robot_status",
            "robot_observe",
            "robot_step_joints",
            "robot_hold",
            "vlm_generate",
        }
        if self.adapter.depth_localization_available:
            names.add("robot_pixel_to_position")
        if self.adapter.special:
            names.add("robot_read_sensor")
        if self.adapter.planner_available:
            names.update({"robot_plan_ee", "robot_plan_motion", "robot_execute_plan"})
        if any(self.adapter.fingers.get(a) for a in self.adapter.arms):
            names.add("robot_set_gripper")
        if self.adapter.navigation_available:
            names.update({"robot_base_is_free", "robot_base_navigate"})
        return frozenset(names) & ROBOT_CONTEXT_TOOLS

    def create_controller_context(self) -> tuple[InProcessContext, str]:
        """Mint a disposable capability token + InProcessContext restricted to A-class tools."""
        token = uuid.uuid4().hex
        allowed = self.available_robot_context_tools()
        with self._lock:
            self._active_tokens[token] = allowed
        return (
            InProcessContext(self.call_from_context, token=token, allowed_tools=allowed),
            token,
        )

    def revoke_token(self, token: str) -> None:
        with self._lock:
            self._active_tokens.pop(token, None)

    def _tool_specs(self) -> list[dict[str, Any]]:
        """Dynamically build active tool specs gated by phase, embodiment, and review state."""
        if self.review_only:
            return [self._spec_declare_finish()]

        specs: list[dict[str, Any]] = [
            {
                "name": "status",
                "description": (
                    "Inspect session phase, task_id, remaining step budget, remaining wall seconds, "
                    "registered controller status, discovered skill library summary, and terminal state. "
                    "Consumes zero physics steps."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
            {
                "name": "robot_status",
                "description": (
                    "Inspect embodiment capabilities (arms, joints, limits, cameras, calibrated depth, "
                    "navigation, special sensors, auxiliary robots) and current measured robot state in odom. "
                    "Consumes zero physics steps."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
            {
                "name": "robot_observe",
                "description": (
                    "Capture one frame-coherent observation across all authorized cameras, depth maps, "
                    "camera calibrations (OpenCV optical frame), robot joints/TCP poses in odom, and "
                    "authorized special sensors. Saves full-resolution PNGs, uint16 mm depth PNGs, and "
                    "meta.json to frames/<frame_id>/ and returns inline preview images. Zero physics steps."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "preview_max_edge": {
                            "type": "integer",
                            "minimum": 160,
                            "maximum": 1024,
                            "description": "Max edge pixels for inline preview PNGs (default 640).",
                        }
                    },
                    "additionalProperties": False,
                },
            },
        ]

        if self.adapter.depth_localization_available:
            specs.append(
                {
                    "name": "robot_pixel_to_position",
                    "description": (
                        "Back-project full-resolution pixel coordinates (u, v) from a saved frame_id "
                        "into 3D odom coordinates [x, y, z] in metres using OpenCV optical intrinsics "
                        "and median depth over a (2r+1)x(2r+1) window. Zero physics steps."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "frame_id": {"type": "string"},
                            "selections": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 32,
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "camera": {"type": "string"},
                                        "u": {"type": "number"},
                                        "v": {"type": "number"},
                                    },
                                    "required": ["camera", "u", "v"],
                                    "additionalProperties": False,
                                },
                            },
                            "depth_window_radius": {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": 5,
                            },
                        },
                        "required": ["frame_id", "selections"],
                        "additionalProperties": False,
                    },
                }
            )

        if self.adapter.special:
            specs.append(
                {
                    "name": "robot_read_sensor",
                    "description": (
                        f"Read a cached special sensor value from the latest observation frame. "
                        f"Authorized paths: {self.adapter.special}. Zero physics steps."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "enum": list(self.adapter.special)}
                        },
                        "required": ["path"],
                        "additionalProperties": False,
                    },
                }
            )

        if self.adapter.planner_available:
            specs.extend(
                [
                    {
                        "name": "robot_plan_ee",
                        "description": (
                            f"Dry-run single-frame inverse kinematics in odom for one arm ({self.adapter.arms}) "
                            "without moving the robot. Position in metres, quaternion as [w, x, y, z]. Zero steps."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "arm": {"type": "string", "enum": list(self.adapter.arms)},
                                "position_odom_m": {
                                    "type": "array",
                                    "items": {"type": "number"},
                                    "minItems": 3,
                                    "maxItems": 3,
                                },
                                "quaternion_wxyz": {
                                    "type": "array",
                                    "items": {"type": "number"},
                                    "minItems": 4,
                                    "maxItems": 4,
                                },
                                "gripper_opening": {
                                    "type": "number",
                                    "minimum": 0.0,
                                    "maximum": 1.0,
                                },
                            },
                            "required": ["arm", "position_odom_m", "quaternion_wxyz"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "robot_plan_motion",
                        "description": (
                            f"Plan a static collision-aware trajectory for one or more arms ({self.adapter.arms}) "
                            "without moving the robot (dry-run). Pass either `targets` (TCP odom poses) or "
                            "`target_joints`. Returns a `motion_plan_id` for `robot_execute_plan`. Zero steps."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "targets": {
                                    "type": "object",
                                    "description": "Map arm -> {position_odom_m: [x,y,z], quaternion_wxyz: [w,x,y,z], gripper_opening?: float}",
                                },
                                "target_joints": {
                                    "type": "object",
                                    "description": "Map arm -> list[float] arm joint targets in radians",
                                },
                                "start_joints": {
                                    "type": "object",
                                    "description": "Optional start joint override map arm -> list[float]",
                                },
                            },
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "robot_execute_plan",
                        "description": (
                            "Execute a cached `motion_plan_id` returned by `robot_plan_motion`. "
                            "Verifies no start-joint drift before moving and checks end-frame convergence."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {"motion_plan_id": {"type": "string"}},
                            "required": ["motion_plan_id"],
                            "additionalProperties": False,
                        },
                    },
                ]
            )

        grippers = [a for a in self.adapter.arms if self.adapter.fingers.get(a)]
        if grippers:
            specs.append(
                {
                    "name": "robot_set_gripper",
                    "description": (
                        f"Set normalized gripper opening in [0.0=closed, 1.0=open] for arm in {grippers}."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "arm": {"type": "string", "enum": grippers},
                            "opening": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                            "steps": {"type": "integer", "minimum": 1, "maximum": 120},
                        },
                        "required": ["arm", "opening"],
                        "additionalProperties": False,
                    },
                }
            )

        specs.extend(
            [
                {
                    "name": "robot_step_joints",
                    "description": (
                        "Directly command joint positions (no collision planning) for any authorized robot "
                        f"({sorted(self.adapter.profiles)}), including auxiliary robots / dexterous hands. "
                        "Use for short contact approaches, posture nudges, or auxiliary actuators."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "targets": {
                                "type": "object",
                                "description": "Map robot_name -> {joint_name: target_value_rad}",
                            },
                            "steps": {"type": "integer", "minimum": 1, "maximum": 150},
                        },
                        "required": ["targets"],
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "robot_hold",
                    "description": "Hold current joint positions (and zero chassis velocity if mobile) for N steps.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "steps": {"type": "integer", "minimum": 1, "maximum": 60}
                        },
                        "additionalProperties": False,
                    },
                },
            ]
        )

        if self.adapter.navigation_available:
            specs.extend(
                [
                    {
                        "name": "robot_base_is_free",
                        "description": "Check whether odom coordinates (x, y) lie in a free navigation map cell.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "x": {"type": "number"},
                                "y": {"type": "number"},
                            },
                            "required": ["x", "y"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "robot_base_navigate",
                        "description": (
                            "Navigate mobile base to (x, y, yaw) in odom using A* over the occupancy grid "
                            "('planned') or direct line-of-sight ('servo'), enforcing pure linear/angular "
                            "segments and explicit verified stop."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "x": {"type": "number"},
                                "y": {"type": "number"},
                                "yaw": {"type": "number"},
                                "mode": {"type": "string", "enum": ["planned", "servo"]},
                                "position_tolerance_m": {
                                    "type": "number",
                                    "minimum": 0.01,
                                    "maximum": 0.5,
                                },
                                "yaw_tolerance_rad": {
                                    "type": "number",
                                    "minimum": 0.01,
                                    "maximum": 0.5,
                                },
                                "max_steps": {"type": "integer", "minimum": 1, "maximum": 1200},
                            },
                            "required": ["x", "y", "yaw"],
                            "additionalProperties": False,
                        },
                    },
                ]
            )

        specs.extend(
            [
                {
                    "name": "vlm_generate",
                    "description": (
                        "Metered multimodal VLM perception call routed through RoboRSIBench's host "
                        "api.model.call gateway. Accepts saved frame references {frame_id, camera} "
                        "or inline base64 images and optional JSON Schema."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "prompt": {"type": "string"},
                            "images": {
                                "type": "array",
                                "maxItems": 6,
                                "items": {"type": "object"},
                            },
                            "response_schema": {"type": "object"},
                            "system": {"type": "string"},
                            "max_tokens": {"type": "integer", "minimum": 16, "maximum": 8192},
                        },
                        "required": ["prompt"],
                        "additionalProperties": False,
                    },
                },
                # B-class workspace & offline Python tools
                {
                    "name": "fs_list",
                    "description": (
                        "List files inside a workspace area (prompts, resources, upstream_skills, "
                        "skills, lessons, frames, offline_out, scratch)."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "area": {
                                "type": "string",
                                "enum": [
                                    "prompts",
                                    "resources",
                                    "upstream_skills",
                                    "skills",
                                    "lessons",
                                    "frames",
                                    "offline_out",
                                    "scratch",
                                ],
                            },
                            "rel_path": {"type": "string"},
                            "max_entries": {"type": "integer", "minimum": 1, "maximum": 500},
                        },
                        "required": ["area"],
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "fs_read",
                    "description": "Read numbered lines from a text file in an allowed workspace area.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "area": {
                                "type": "string",
                                "enum": [
                                    "prompts",
                                    "resources",
                                    "upstream_skills",
                                    "skills",
                                    "lessons",
                                    "frames",
                                    "offline_out",
                                    "scratch",
                                ],
                            },
                            "rel_path": {"type": "string"},
                            "start_line": {"type": "integer", "minimum": 1},
                            "end_line": {"type": "integer", "minimum": 1},
                        },
                        "required": ["area", "rel_path"],
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "fs_write",
                    "description": (
                        "Write a UTF-8 file. In Playground: allowed in skills, lessons, scratch. "
                        "In Exam: ONLY scratch is writable (skills and lessons are frozen read-only)."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "area": {"type": "string", "enum": ["skills", "lessons", "scratch"]},
                            "rel_path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["area", "rel_path", "content"],
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "fs_edit",
                    "description": (
                        "Exact search-and-replace edit on a UTF-8 file in a writable area "
                        "(skills/lessons/scratch in Playground; scratch only in Exam)."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "area": {"type": "string", "enum": ["skills", "lessons", "scratch"]},
                            "rel_path": {"type": "string"},
                            "old_str": {"type": "string"},
                            "new_str": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                        },
                        "required": ["area", "rel_path", "old_str", "new_str"],
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "run_offline_python",
                    "description": (
                        "Execute offline scientific Python (numpy, scipy, cv2, PIL, json, math) on saved "
                        "frames with ZERO simulator steps. Pre-bound paths: FRAMES_DIR, OUT_DIR, SKILLS_DIR, "
                        "LESSONS_DIR, RESOURCES_DIR, SCRATCH_DIR, LATEST_FRAME_ID. Assign RESULT for structured "
                        "output, save debug overlays to OUT_DIR and list them in `return_images` to view."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string"},
                            "timeout_s": {"type": "number", "minimum": 0.5, "maximum": 120.0},
                            "return_images": {
                                "type": "array",
                                "maxItems": 6,
                                "items": {"type": "string"},
                            },
                        },
                        "required": ["code"],
                        "additionalProperties": False,
                    },
                },
                # C-class shared execution tool
                {
                    "name": "run_controller",
                    "description": (
                        "Run a compiled controller or a skill library entry `main(ctx, **kwargs)` in-process "
                        "on the current live scene without resetting. Specify either `skill_slug` (e.g. "
                        "'pick-freezer-drink') or `module_path` relative to skills/ (e.g. "
                        "'controllers/<task_id>/controller.py')."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "skill_slug": {"type": "string"},
                            "module_path": {"type": "string"},
                            "entrypoint": {"type": "string"},
                            "kwargs": {"type": "object"},
                            "timeout_s": {"type": "number", "minimum": 1.0, "maximum": 600.0},
                        },
                        "additionalProperties": False,
                    },
                },
            ]
        )

        if self.phase == "playground":
            specs.extend(
                [
                    {
                        "name": "settle_and_reset",
                        "description": (
                            "Playground only: settle the current episode (`done`, `give_up`, or `reset`) "
                            "and start a new episode on `same` or `random` seed. Returns ground-truth score "
                            "and generation."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "action": {"type": "string", "enum": ["done", "give_up", "reset"]},
                                "seed_mode": {"type": "string", "enum": ["same", "random"]},
                                "reason": {"type": "string"},
                            },
                            "required": ["action"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "register_controller",
                        "description": (
                            "Playground only: statically validate and register "
                            "`controllers/<task_id>/controller.py:main(ctx)` with SHA-256 manifest."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "project_rel_dir": {"type": "string"},
                                "entry": {"type": "string"},
                            },
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "rehearse_controller",
                        "description": (
                            "Playground only: reset onto a fresh episode (`random` or `same`), run the "
                            "registered task controller unattended via InProcessContext, settle to obtain "
                            "score, and set `rehearsal_qualified=true` in manifest.json on clean completion."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "seed_mode": {"type": "string", "enum": ["random", "same"]},
                                "timeout_s": {"type": "number", "minimum": 5.0, "maximum": 600.0},
                            },
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "skill_library_merge",
                        "description": (
                            "Playground only: run RAX continual-learning static validation on "
                            "`skill-library/skills/<slug>/` (frontmatter, 7 required sections, Perception "
                            "checkpoints, main(ctx) syntax/safety, evidence images <=400kB, >=2 unattended "
                            "runs for verified) and update `skill-library/INDEX.md`."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {"slug": {"type": "string"}},
                            "required": ["slug"],
                            "additionalProperties": False,
                        },
                    },
                ]
            )
        else:
            specs.append(self._spec_declare_finish())

        return specs

    @staticmethod
    def _spec_declare_finish() -> dict[str, Any]:
        return {
            "name": "declare_finish",
            "description": (
                "Exam only: declare final task completion (`done`) or inability to complete (`give_up`) "
                "with a concrete evidence-based reason. Immediately ends further actions for this turn."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["done", "give_up"]},
                    "reason": {"type": "string"},
                },
                "required": ["status", "reason"],
                "additionalProperties": False,
            },
        }

    def list_tools(self) -> list[types.Tool]:
        return [
            types.Tool(
                name=s["name"],
                description=s["description"],
                inputSchema=s["inputSchema"],
            )
            for s in self._tool_specs()
        ]

    def _validate_args_against_spec(
        self, spec: dict[str, Any], arguments: dict[str, Any]
    ) -> None:
        if not isinstance(arguments, dict):
            raise ValueError("Tool arguments must be a JSON object")
        schema = spec["inputSchema"]
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            unknown = set(arguments) - set(props)
            if unknown:
                raise ValueError(f"Unknown argument(s) for {spec['name']}: {sorted(unknown)}")
        for req in schema.get("required", ()):
            if req not in arguments:
                raise ValueError(f"Missing required argument {req!r} for {spec['name']}")

    def _resolve_controller_module(
        self, *, skill_slug: str | None, module_path: str | None
    ) -> Path:
        if (skill_slug is None) == (module_path is None):
            raise ValueError("Specify exactly one of skill_slug or module_path")
        if skill_slug is not None:
            skills = self.memory.aggregated_skills()
            info = skills.get(str(skill_slug))
            if info is None or info.get("entry_path") is None:
                raise FileNotFoundError(
                    f"Skill {skill_slug!r} not found or missing entry file; known: {sorted(skills)}"
                )
            return Path(info["entry_path"]).resolve()

        rel = Path(str(module_path).strip().replace("\\", "/"))
        if rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts:
            raise ValueError(f"Invalid module_path: {module_path!r}")
        # Check current write_skills first, then top-level skills/ root.
        for base in (self.memory.write_skills, self.memory.skills_root):
            cand = (base / rel).resolve()
            if cand.is_relative_to(base) and cand.is_file() and not cand.is_symlink():
                return cand
        raise FileNotFoundError(f"Controller/module not found under skills/: {module_path!r}")

    def execute_module_in_process(
        self,
        module_path: Path,
        *,
        entrypoint: str = "main",
        kwargs: dict[str, Any] | None = None,
        timeout_s: float = 300.0,
    ) -> dict[str, Any]:
        """Run a Python module via InProcessContext and report executed steps + return data."""
        before_receipts = len(self.adapter.receipts)
        ctx, token = self.create_controller_context()
        try:
            read_roots = [
                module_path.parent.resolve(),
                self.memory.skills_root,
                self.memory.lessons_root,
                self.adapter.frames_dir.resolve(),
                (self.memory.root / "resources").resolve(),
            ]
            extra_paths = [module_path.parent.resolve(), *self.memory.skill_code_dirs()]
            result = self.executor.run_module(
                module_path,
                entrypoint=entrypoint,
                ctx=ctx,
                kwargs=kwargs,
                extra_sys_paths=extra_paths,
                read_roots=read_roots,
                write_root=(self.adapter.ephemeral_dir / "output").resolve(),
                timeout_s=min(float(timeout_s), max(5.0, self.bridge.seconds)),
                bridge=self.bridge,
            )
        finally:
            self.revoke_token(token)
            ctx.revoke()

        new_receipts = self.adapter.receipts[before_receipts:]
        result["steps_used"] = sum(
            int(r.get("executed_steps") or r.get("confirmed_steps") or 0)
            for r in new_receipts
        )
        result["latest_frame_id"] = self.adapter.latest_frame_id
        return result

    def call_from_context(self, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Entrypoint for ``InProcessContext.call()`` — enforces token & A-class allowlist."""
        with self._lock:
            allowed = self._active_tokens.get(token)
        if allowed is None:
            return _err_result("Invalid or expired controller capability token")
        if tool not in allowed:
            return _err_result(f"Tool {tool!r} is not allowed inside controller/skill context")
        return self._dispatch(tool, arguments, from_context=True)

    def call_mcp_tool(self, raw_name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        """Entrypoint for Codex MCP HTTP ``tools/call``."""
        prefix = f"mcp__{self.mcp_name}__"
        name = raw_name[len(prefix) :] if raw_name.startswith(prefix) else raw_name
        args = dict(arguments or {})
        with self._lock:
            if self.finished:
                return _err_result(
                    "Exam finish has already been declared; stop calling tools and conclude your response."
                )
        return self._dispatch(name, args, from_context=False)

    def _dispatch(self, name: str, args: dict[str, Any], *, from_context: bool) -> dict[str, Any]:
        specs = {s["name"]: s for s in self._tool_specs()}
        spec = specs.get(name)
        if spec is None:
            return _err_result(
                f"Tool {name!r} is unavailable in the current phase/embodiment/review state"
            )
        try:
            self._validate_args_against_spec(spec, args)
            self.tool_call_count += 1

            # --- A-class robot & VLM tools ---
            if name == "robot_status":
                frame = self.adapter.read(self.adapter.state_keys)
                self.adapter.last = frame
                return _ok_result(
                    {
                        "embodiment": self.adapter.embodiment_summary(),
                        "state": self.adapter.measured_state(frame),
                        "remaining_wall_s": (
                            None
                            if self.bridge.seconds == float("inf")
                            else round(self.bridge.seconds, 2)
                        ),
                    }
                )

            if name == "robot_observe":
                max_edge = int(args.get("preview_max_edge", 640))
                meta, images = self.adapter.observe(preview_max_edge=max_edge)
                return _ok_result(meta, images=images)

            if name == "robot_pixel_to_position":
                res = self.adapter.pixel_to_position(
                    args["frame_id"],
                    args["selections"],
                    depth_window_radius=int(args.get("depth_window_radius", 1)),
                )
                return _ok_result(res)

            if name == "robot_read_sensor":
                return _ok_result(self.adapter.read_sensor(args["path"]))

            if name == "robot_plan_ee":
                res = self.adapter.plan_ee(
                    args["arm"],
                    args["position_odom_m"],
                    args["quaternion_wxyz"],
                    gripper_opening=args.get("gripper_opening"),
                )
                return _ok_result(res)

            if name == "robot_plan_motion":
                res = self.adapter.plan_motion(
                    targets=args.get("targets"),
                    target_joints=args.get("target_joints"),
                    start_joints=args.get("start_joints"),
                )
                return _ok_result(res)

            if name == "robot_execute_plan":
                return _ok_result(self.adapter.execute_plan(args["motion_plan_id"]))

            if name == "robot_set_gripper":
                res = self.adapter.set_gripper(
                    args["arm"],
                    float(args["opening"]),
                    steps=int(args.get("steps", 15)),
                )
                return _ok_result(res)

            if name == "robot_step_joints":
                res = self.adapter.step_joints(
                    args["targets"],
                    steps=int(args.get("steps", 1)),
                )
                return _ok_result(res)

            if name == "robot_hold":
                return _ok_result(self.adapter.hold(steps=int(args.get("steps", 1))))

            if name == "robot_base_is_free":
                return _ok_result(
                    self.adapter.base_pose_is_free(float(args["x"]), float(args["y"]))
                )

            if name == "robot_base_navigate":
                res = self.adapter.navigate_to_pose(
                    float(args["x"]),
                    float(args["y"]),
                    float(args["yaw"]),
                    mode=str(args.get("mode", "planned")),
                    position_tolerance_m=float(args.get("position_tolerance_m", 0.05)),
                    yaw_tolerance_rad=float(args.get("yaw_tolerance_rad", 0.08)),
                    max_steps=int(args.get("max_steps", 300)),
                )
                return _ok_result(res)

            if name == "vlm_generate":
                res = self.vlm.generate(
                    args["prompt"],
                    images=args.get("images"),
                    response_schema=args.get("response_schema"),
                    system=args.get("system"),
                    max_tokens=int(args.get("max_tokens", 1024)),
                )
                return _ok_result(res)

            # Non-robot tools cannot be called from controller/skill context.
            if from_context:
                return _err_result(f"Tool {name!r} is forbidden inside controller context")

            # --- B-class workspace & offline tools ---
            if name == "fs_list":
                return _ok_result(
                    self.workspace.fs_list(
                        args["area"],
                        str(args.get("rel_path", "")),
                        max_entries=int(args.get("max_entries", 200)),
                    )
                )

            if name == "fs_read":
                return _ok_result(
                    self.workspace.fs_read(
                        args["area"],
                        args["rel_path"],
                        start_line=int(args.get("start_line", 1)),
                        end_line=int(args.get("end_line", 200)),
                    )
                )

            if name == "fs_write":
                return _ok_result(
                    self.workspace.fs_write(args["area"], args["rel_path"], args["content"])
                )

            if name == "fs_edit":
                return _ok_result(
                    self.workspace.fs_edit(
                        args["area"],
                        args["rel_path"],
                        args["old_str"],
                        args["new_str"],
                        replace_all=bool(args.get("replace_all", False)),
                    )
                )

            if name == "run_offline_python":
                outcome, images = self.workspace.run_offline_python(
                    args["code"],
                    timeout_s=float(args.get("timeout_s", 30.0)),
                    return_images=args.get("return_images"),
                )
                return _ok_result(outcome, images=images)

            # --- C-class RAX lifecycle & library tools ---
            if name == "status":
                budget = None
                try:
                    budget = self.adapter.read(["exam/step_budget"]).get("exam/step_budget")
                except Exception:
                    budget = self.adapter.last.get("exam/step_budget")
                return _ok_result(
                    {
                        "phase": self.phase,
                        "task_id": self.task_id,
                        "safe_task_id": sanitize_task_id(self.task_id),
                        "step_budget": budget,
                        "remaining_wall_s": (
                            None
                            if self.bridge.seconds == float("inf")
                            else round(self.bridge.seconds, 2)
                        ),
                        "terminal": self.bridge.terminal,
                        "latest_frame_id": self.adapter.latest_frame_id,
                        "memory": self.memory.summary(self.task_id),
                    }
                )

            if name == "run_controller":
                mod_path = self._resolve_controller_module(
                    skill_slug=args.get("skill_slug"),
                    module_path=args.get("module_path"),
                )
                res = self.execute_module_in_process(
                    mod_path,
                    entrypoint=str(args.get("entrypoint", "main")),
                    kwargs=args.get("kwargs"),
                    timeout_s=float(args.get("timeout_s", 300.0)),
                )
                return _ok_result(res)

            if name == "settle_and_reset":
                if self.settle_callback is None:
                    return _err_result("settle_and_reset is unavailable")
                res = self.settle_callback(
                    action=args["action"],
                    seed_mode=str(args.get("seed_mode", "random")),
                    reason=str(args.get("reason", "")),
                )
                return _ok_result(res)

            if name == "register_controller":
                res = register_controller(
                    self.memory,
                    self.task_id,
                    args.get("project_rel_dir"),
                    entry=str(args.get("entry", "controller.py")),
                )
                return _ok_result(res)

            if name == "rehearse_controller":
                return _ok_result(
                    self._rehearse_controller(
                        seed_mode=str(args.get("seed_mode", "random")),
                        timeout_s=float(args.get("timeout_s", 300.0)),
                    )
                )

            if name == "skill_library_merge":
                return _ok_result(merge_skill(self.memory, args["slug"]))

            if name == "declare_finish":
                status = str(args["status"])
                reason = str(args["reason"]).strip()
                if status not in ("done", "give_up"):
                    raise ValueError("status must be 'done' or 'give_up'")
                if not reason:
                    raise ValueError("Provide a concrete evidence-based reason")
                self.memory.verify_frozen()
                with self._lock:
                    self.declared = {"status": status, "reason": reason}
                    self.finished = True
                return _ok_result(
                    {
                        "declared": True,
                        "status": status,
                        "reason": reason,
                        "next": "Finish your turn now without further tool calls.",
                    }
                )

            return _err_result(f"Unhandled tool: {name}")
        except TerminalStop as exc:
            if from_context:
                raise
            return _err_result(
                f"Episode reached terminal state ({exc.reply.get('code')}): {exc}",
                terminal=exc.reply,
            )
        except Exception as exc:
            return _err_result(f"{type(exc).__name__}: {exc}")

    def _rehearse_controller(self, *, seed_mode: str, timeout_s: float) -> dict[str, Any]:
        if self.phase != "playground" or self.settle_callback is None:
            raise PermissionError("rehearse_controller is only available in Playground")
        ctrl = self.memory.find_controller(self.task_id, require_qualified=False)
        if ctrl is None:
            return {
                "ok": False,
                "qualified": False,
                "error": (
                    f"No valid registered controller for {self.task_id!r}. "
                    "Call register_controller first (or re-register after editing files)."
                ),
            }

        # Step 1: reset into a fresh scene for an honest unattended rehearsal.
        reset_info = self.settle_callback(
            action="reset",
            seed_mode=seed_mode,
            reason="Begin unattended controller rehearsal",
        )
        if not reset_info.get("ok", True):
            return {
                "ok": False,
                "qualified": False,
                "stage": "reset",
                "reset": reset_info,
                "error": reset_info.get("error", "Reset failed before rehearsal"),
            }

        # Step 2: run controller.py:main(ctx) unattended via InProcessContext.
        exec_res = self.execute_module_in_process(
            ctrl["entry_path"],
            entrypoint="main",
            timeout_s=timeout_s,
        )
        clean_run = bool(
            exec_res.get("ok")
            and not exec_res.get("timed_out")
            and exec_res.get("terminal") is None
            and exec_res.get("error") is None
        )

        # Step 3: settle the rehearsed episode to obtain real score & update chosen.
        settle_info: dict[str, Any] = {}
        if exec_res.get("terminal") is None:
            settle_info = self.settle_callback(
                action="done" if clean_run else "give_up",
                seed_mode="same",
                reason=(
                    f"Unattended rehearsal completed cleanly ({exec_res.get('steps_used', 0)} steps)"
                    if clean_run
                    else f"Unattended rehearsal failed: {exec_res.get('error')}"
                ),
            )

        score = settle_info.get("score")
        qualified = bool(clean_run)
        manifest = record_rehearsal_result(
            self.memory,
            self.task_id,
            qualified=qualified,
            score=score,
            steps_used=int(exec_res.get("steps_used", 0)),
            seed=settle_info.get("settled_seed", reset_info.get("seed")),
            generation=settle_info.get("generation"),
            error=exec_res.get("error"),
        )
        return {
            "ok": clean_run,
            "qualified": bool(manifest.get("rehearsal_qualified")),
            "execution": exec_res,
            "settlement": settle_info,
        }


def _build_lowlevel_server(toolkit: RaxToolkit) -> Server:
    """Build an MCP ``Server`` compatible with both ``mcp`` 1.x and ``mcp`` 2.x."""
    if hasattr(Server, "list_tools"):
        # mcp 1.x decorator API
        server: Server = Server(toolkit.mcp_name, version="0.1.0")

        @server.list_tools()
        async def _list_tools() -> list[types.Tool]:
            return toolkit.list_tools()

        @server.call_tool(validate_input=False)
        async def _call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
            raw = await asyncio.to_thread(toolkit.call_mcp_tool, name, arguments)
            return _to_mcp_call_result(raw)

        return server

    # mcp 2.x callback constructor API
    async def _on_list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=toolkit.list_tools())

    async def _on_call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        raw = await asyncio.to_thread(
            toolkit.call_mcp_tool, params.name, params.arguments or {}
        )
        return _to_mcp_call_result(raw)

    return Server(
        toolkit.mcp_name,
        version="0.1.0",
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
    )


def _build_asgi_app(toolkit: RaxToolkit) -> Any:
    session_manager = StreamableHTTPSessionManager(
        app=_build_lowlevel_server(toolkit),
        stateless=True,
        json_response=True,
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


def _wait_for_ready(url: str, *, timeout_s: float) -> None:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "rax-hc", "version": "0.1.0"},
        },
    }
    transport = httpx.HTTPTransport(retries=10)
    with httpx.Client(
        transport=transport,
        timeout=httpx.Timeout(timeout_s, connect=2.0),
        trust_env=False,
    ) as client:
        resp = client.post(
            url,
            json=body,
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
        if not (resp.is_success and "result" in resp.json()):
            raise RuntimeError(
                f"RaxMcpServer failed readiness check: HTTP {resp.status_code}: {resp.text[:300]}"
            )


class RaxMcpServer:
    """Loopback Streamable-HTTP MCP server running in a daemon thread on ``127.0.0.1``."""

    def __init__(
        self,
        toolkit: RaxToolkit,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        path: str = "/mcp",
    ):
        self.toolkit = toolkit
        self._host = host
        self._port = int(port) if port else _pick_free_port(host)
        self._path = path if path.startswith("/") else f"/{path}"
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self._host}:{self._port}{self._path}/"

    def start(self, *, ready_timeout_s: float = 30.0) -> str:
        if self._thread is not None:
            return self.url
        app = _build_asgi_app(self.toolkit)
        config = uvicorn.Config(
            app,
            host=self._host,
            port=self._port,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run,
            name="rax-mcp-http-server",
            daemon=True,
        )
        self._thread.start()
        _wait_for_ready(self.url, timeout_s=ready_timeout_s)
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
