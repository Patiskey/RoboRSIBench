"""RoboRSIBench Toolkit subclassing upstream ``rpent.tools.toolkit.Toolkit``.

Faithful to upstream RPent's ``tools`` mode with zero VLA dependencies
(``action_model_available=False``):
- Reuses upstream ``CommonTools`` (``read_text_file``, ``list_dir``, ``finish``;
  removes ``write_text_file`` so Explorer & Exam expose zero write tools).
- Reuses upstream ``WorldMapQueries`` (``sample_world_xyz``, ``query_world_map``),
  ``components.tools.rgbd.back_project``, and optional ``SegmentTool.segment``
  when ``ports.json["sam3"]`` is configured.
- Dynamically registers embodiment-gated manipulation, gripper, auxiliary joint,
  mobile navigation, and special sensor tools from ``api.policy_available_keys``.
- Intercepts ``TerminalStop`` before upstream ``Toolkit._invoke_handler`` can
  swallow it or trigger a live ``get_env_state()`` read against a frozen scene.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from components.tools.rgbd.back_project import back_project as upstream_back_project
from components.tools.rgbd.segment import SegmentTool
from rpent.tools.base import Tool, ToolResult, tool, tool_error
from rpent.tools.toolkit import Toolkit
from rpent.tools.world_coordinates import WorldMapQueries

from .bridge import SyncBridge, TerminalStop
from .memory import RoboRSIBenchMemoryManager, sanitize_token
from .navigation import RobotAdapter
from .sam3 import RoboRSIBenchSam3Segmenter

_STATUS_MAP = {
    "done": "done",
    "success": "done",
    "give_up": "give_up",
    "failure": "give_up",
    "stuck": "give_up",
}


class RoboRSIBenchToolkit(Toolkit):
    """Pure MCP tool-calling RPent Toolkit adapted dynamically to RoboRSIBench."""

    def __init__(
        self,
        *,
        adapter: RobotAdapter,
        memory: RoboRSIBenchMemoryManager,
        bridge: SyncBridge,
        sam3: RoboRSIBenchSam3Segmenter | None = None,
        review_only: bool = False,
    ) -> None:
        self.adapter = adapter
        self.bridge = bridge
        self.sam3 = sam3
        self.review_only = bool(review_only)
        self.declared: dict[str, Any] | None = None
        self.trace: list[dict[str, Any]] = []
        self._trace_lock = threading.Lock()
        self._segment_tool: SegmentTool | None = None

        super().__init__(
            state=adapter.env_state,
            memory=memory,
            action_model_available=False,
            include_common_tools=True,
        )

        # Neither Explorer nor Exam writes durable memory directly:
        # Playground curates after real settlement via rpent-curator; Exam is strictly frozen.
        self._tools.pop("write_text_file", None)

        # Replace upstream finish with validated autonomous declaration latch.
        self.add_tool(self.finish, replace=True)

        # Perception & recorded-state queries (zero simulation steps).
        self.add_tool(self.observe)
        self.add_tool(self.view_env_state)

        if self.adapter.depth_localization_available:
            queries = WorldMapQueries()
            self.add_tool(
                queries.sample_world_xyz.with_handler(
                    lambda **kw: queries.sample_world_xyz(self.adapter.env_state, **kw)
                )
            )
            self.add_tool(
                queries.query_world_map.with_handler(
                    lambda **kw: queries.query_world_map(self.adapter.env_state, **kw)
                )
            )
            self.add_tool(
                upstream_back_project.with_handler(
                    lambda **kw: upstream_back_project(observations=self.adapter, **kw)
                )
            )
            if self.sam3 is not None:
                self._segment_tool = SegmentTool(
                    observations=self.adapter,
                    segmenter=self.sam3,
                    state=self.adapter.env_state,
                    render_overlay=True,
                )
                self.add_tool(self._segment_tool.segment)

        # Embodiment-gated manipulation tools.
        if self.adapter.planner_available:
            self.add_tool(self.plan_ee)
            self.add_tool(self.plan_motion)
            self.add_tool(self.execute_plan)
        if self.adapter.has_controllable_gripper:
            self.add_tool(self.move_gripper)
        if self.adapter.has_aux_joints:
            self.add_tool(self.move_aux_joints)
        self.add_tool(self.hold)

        # Embodiment-gated mobile navigation tools (Supermarket).
        if self.adapter.navigation_available:
            self.add_tool(self.base_pose_is_free)
            self.add_tool(self.navigate_to)
            self.add_tool(self.drive_base)

        # Embodiment-gated special sensor tools (e.g. Supermarket barcode scanner).
        if self.adapter.has_scanner:
            self.add_tool(self.read_scanner)

    def set_review_only(self, enabled: bool) -> None:
        self.review_only = bool(enabled)

    def list_tools(self) -> tuple[Tool, ...]:
        tools = super().list_tools()
        if self.review_only:
            return tuple(t for t in tools if t.name == "finish")
        return tools

    def solved(self) -> bool:
        raise NotImplementedError(
            "RoboRSIBench does not expose live solved() truth mid-episode; "
            "verify completion from observations and call finish()."
        )

    def get_env_state(
        self,
        *,
        command: dict[str, Any],
        result: dict[str, Any],
        elapsed_s: float,
    ) -> ToolResult:
        self.bridge.check_open()
        observed = self.adapter.capture_observation(
            command=command, result=result, elapsed_s=elapsed_s
        )
        # Preserve the action's own receipt/status alongside the fresh observation.
        if result:
            observed.data["action_result"] = {
                k: v for k, v in result.items() if k != "measured_state"
            }
        return observed

    def _record_trace(
        self, name: str, arguments: dict[str, Any], result: ToolResult
    ) -> None:
        compact_args = {
            k: (v if len(str(v)) <= 240 else str(v)[:240] + "...")
            for k, v in (arguments or {}).items()
        }
        entry = {
            "tool": name,
            "args": compact_args,
            "is_error": result.is_error,
            "error": result.data.get("error") if result.is_error else None,
            "step_idx": result.recorded_step,
            "executed_steps": (result.data.get("action_result") or {}).get("executed_steps")
            or result.data.get("executed_steps"),
            "remaining_steps": (result.data.get("step_budget") or {}).get("remaining")
            or result.data.get("remaining_steps"),
        }
        with self._trace_lock:
            self.trace.append(entry)

    def _execute_tool(
        self, name: str, input_dict: dict[str, Any], *, count_tool_call: bool = True
    ) -> ToolResult:
        if self.review_only and name != "finish":
            return tool_error(
                "review_only",
                "STEP_LIMIT reached: the scene is frozen. Call finish(status='done'|'give_up', summary=...) only.",
            )
        if self.bridge.terminal is not None and name != "finish":
            code = self.bridge.terminal.get("code", "TERMINAL")
            return tool_error(
                str(code),
                f"Episode reached terminal state ({code}); no further simulator actions or reads are allowed.",
                terminal=True,
                interrupted=True,
            )

        try:
            result = super()._execute_tool(
                name, input_dict, count_tool_call=count_tool_call
            )
        except TerminalStop as exc:
            code = str(exc.reply.get("code", "TERMINAL"))
            result = ToolResult(
                data={
                    "error": str(exc),
                    "code": code,
                    "terminal": True,
                    "interrupted": True,
                    "reply": exc.reply,
                }
            )
        self._record_trace(name, input_dict, result)
        return result

    def write_recipe_and_audit(
        self,
        cell_tag: str,
        *,
        task_id: str,
        seed: Any,
        generation: Any,
        decision: dict[str, Any],
        settlement: dict[str, Any] | None,
    ) -> tuple[Path, Path]:
        """Persist RPent-format ``<cell_tag>.json`` audit and ``<cell_tag>_recipe.jsonl``."""
        safe_tag = sanitize_token(cell_tag, fallback="cell")
        out_dir = self.adapter.session_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        audit_path = out_dir / f"{safe_tag}.json"
        recipe_path = out_dir / f"{safe_tag}_recipe.jsonl"

        with self._trace_lock:
            trace_copy = list(self.trace)

        audit = {
            "cell": safe_tag,
            "task_id": task_id,
            "seed": seed,
            "generation": generation,
            "decision": decision,
            "settlement": settlement,
            "tool_calls": len(trace_copy),
            "executed_steps": sum(
                int(item.get("executed_steps") or 0) for item in trace_copy
            ),
        }
        audit_path.write_text(
            json.dumps(audit, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        recipe_lines = [
            json.dumps(
                {"tool": item["tool"], "args": item["args"], "is_error": item["is_error"]},
                ensure_ascii=False,
                default=str,
            )
            for item in trace_copy
            if item["tool"] not in ("read_text_file", "list_dir")
        ]
        recipe_path.write_text(
            "\n".join(recipe_lines) + ("\n" if recipe_lines else ""), encoding="utf-8"
        )
        return audit_path, recipe_path

    # ------------------------------------------------------------------
    # Registered RPent @tool primitives
    # ------------------------------------------------------------------

    @tool(readonly=True)
    def finish(self, status: str, summary: str) -> ToolResult:
        """Declare the episode outcome and halt the agent loop.

        Call ONLY after visually and sensorially verifying every task requirement
        against the current scene.

        Args:
            status: Final verdict — 'done' (or 'success') if all task goals are
                verified complete, or 'give_up' (or 'failure'/'stuck') otherwise.
            summary: Concise evidence-backed summary justifying the verdict.
        """
        norm = _STATUS_MAP.get(status.strip().lower())
        if norm is None:
            return tool_error(
                "invalid_status",
                f"status must be 'done' or 'give_up' (got {status!r})",
            )
        reason = summary.strip()
        if not reason:
            return tool_error(
                "empty_summary",
                "summary must provide specific visual/sensor evidence for the verdict",
            )
        if self.declared is None:
            self.declared = {
                "action": norm,
                "reason": reason,
                "raw_status": status.strip(),
            }
        return ToolResult(
            data={"_finish": True, "status": norm, "summary": reason}
        )

    @tool(readonly=True)
    def observe(self) -> ToolResult:
        """Capture a fresh multi-camera RGB-D observation and robot state without moving.

        Persists aligned ``world_xyz.npy`` and camera calibration under the
        ephemeral session directory so ``sample_world_xyz``, ``query_world_map``,
        ``back_project``, and optional ``segment`` can query 3D odom coordinates
        with zero simulation steps.
        """
        return self.adapter.capture_observation(command={"action": "observe"})

    @tool(readonly=True)
    def view_env_state(self, step: Annotated[int, Field(ge=-1)] = -1) -> ToolResult:
        """Inspect a previously recorded observation step's JSON metadata without re-reading the simulator.

        Args:
            step: Recorded step index (default -1 for the latest recorded step).
        """
        if self.adapter.env_state.latest_step is None:
            return self.adapter.capture_observation(command={"action": "view_env_state"})
        try:
            record = self.adapter.env_state.get(step)
        except Exception as exc:
            return tool_error("state_not_found", str(exc), step=step)
        return ToolResult(data=record.state, _recorded_step=record.step_idx)

    @tool(readonly=True)
    def plan_ee(
        self,
        arm: str,
        position_odom_m: Annotated[list[float], Field(min_length=3, max_length=3)],
        quaternion_wxyz: Annotated[list[float], Field(min_length=4, max_length=4)],
        gripper_opening: Annotated[float, Field(ge=0.0, le=1.0)] | None = None,
    ) -> ToolResult:
        """Check single-frame inverse kinematics (IK) in odom frame without moving the robot.

        Args:
            arm: Authorized arm name (e.g. 'left', 'right', or 'main').
            position_odom_m: Target TCP [x, y, z] in odom metres.
            quaternion_wxyz: Target TCP orientation [qw, qx, qy, qz] in odom.
            gripper_opening: Optional normalized gripper opening in [0.0=closed, 1.0=open].
        """
        res = self.adapter.plan_ee(
            arm, position_odom_m, quaternion_wxyz, gripper_opening=gripper_opening
        )
        return ToolResult(data=res)

    @tool(readonly=True)
    def plan_motion(
        self,
        targets: dict[str, dict[str, Any]] | None = None,
        target_joints: dict[str, list[float]] | None = None,
    ) -> ToolResult:
        """Dry-run a static collision-aware trajectory without moving and cache its ``plan_id``.

        Provide exactly one of ``targets`` (mapping arm name to
        ``{"position_odom_m": [x,y,z], "quaternion_wxyz": [qw,qx,qy,qz], "gripper_opening": ...}``)
        or ``target_joints`` (mapping arm name to joint-angle list). Then call
        ``execute_plan(plan_id=...)`` to run the trajectory.

        Args:
            targets: Optional dict mapping arm name to odom TCP pose dict.
            target_joints: Optional dict mapping arm name to target joint positions.
        """
        res = self.adapter.plan_motion(targets=targets, target_joints=target_joints)
        return ToolResult(data=res)

    @tool(readonly=False)
    def execute_plan(self, plan_id: str) -> ToolResult:
        """Execute a cached trajectory from ``plan_motion`` and return a fresh post-motion observation.

        Args:
            plan_id: Plan identifier returned by ``plan_motion``.
        """
        res = self.adapter.execute_plan(plan_id)
        return ToolResult(data=res)

    @tool(readonly=False)
    def move_gripper(
        self,
        arm: str,
        opening: Annotated[float, Field(ge=0.0, le=1.0)],
        steps: Annotated[int, Field(ge=1, le=120)] = 15,
    ) -> ToolResult:
        """Open or close a calibrated parallel gripper using normalized opening ``[0.0=closed, 1.0=open]``.

        Handles embodiment polarity differences automatically (including Lab UR5e
        Robotiq 2F-85 where hardware command 0.0 is open and 0.8 is closed).

        Args:
            arm: Authorized arm name.
            opening: Normalized target width from 0.0 (fully closed) to 1.0 (fully open).
            steps: Control steps to apply (default 15).
        """
        res = self.adapter.move_gripper(arm, opening, steps=steps)
        return ToolResult(data=res)

    @tool(readonly=False)
    def move_aux_joints(
        self,
        targets: dict[str, dict[str, float]],
        steps: Annotated[int, Field(ge=1, le=150)] = 10,
    ) -> ToolResult:
        """Send direct joint targets for auxiliary robots (e.g. Lab pipette), dexhand joints, or main joints.

        Args:
            targets: Mapping ``{robot_name: {joint_name: target_value}}`` using names from embodiment summary.
            steps: Number of control steps to hold/move toward targets (default 10).
        """
        res = self.adapter.move_aux_joints(targets, steps=steps)
        return ToolResult(data=res)

    @tool(readonly=False)
    def hold(self, steps: Annotated[int, Field(ge=1, le=60)] = 5) -> ToolResult:
        """Hold current robot joint positions (and zero chassis velocity if mobile) to let objects settle.

        Args:
            steps: Number of control steps to hold (1..60, default 5).
        """
        res = self.adapter.hold(steps=steps)
        return ToolResult(data=res)

    @tool(readonly=True)
    def base_pose_is_free(self, x: float, y: float) -> ToolResult:
        """Check whether a candidate mobile-base ``(x, y)`` position in odom is free on the occupancy map.

        Args:
            x: Candidate base x coordinate in odom metres.
            y: Candidate base y coordinate in odom metres.
        """
        res = self.adapter.base_pose_is_free(x, y)
        return ToolResult(data=res)

    @tool(readonly=False)
    def navigate_to(
        self,
        x: float,
        y: float,
        yaw: float,
        mode: str = "planned",
        position_tolerance_m: Annotated[float, Field(gt=0.0, le=0.5)] = 0.05,
        yaw_tolerance_rad: Annotated[float, Field(gt=0.0, le=0.5)] = 0.08,
        max_steps: Annotated[int, Field(ge=10, le=1200)] = 300,
    ) -> ToolResult:
        """Navigate the mobile base to ``(x, y, yaw)`` in odom using A* pure-axis twists with stop verification.

        Args:
            x: Goal base x in odom metres.
            y: Goal base y in odom metres.
            yaw: Goal base heading in odom radians.
            mode: 'planned' (A* around obstacles) or 'servo' (straight-line only).
            position_tolerance_m: XY arrival tolerance in metres (default 0.05).
            yaw_tolerance_rad: Heading arrival tolerance in radians (default 0.08).
            max_steps: Maximum chassis control steps (default 300).
        """
        res = self.adapter.navigate_to(
            x,
            y,
            yaw,
            mode=mode,
            position_tolerance_m=position_tolerance_m,
            yaw_tolerance_rad=yaw_tolerance_rad,
            max_steps=max_steps,
        )
        return ToolResult(data=res)

    @tool(readonly=False)
    def drive_base(
        self,
        linear_m_s: float = 0.0,
        angular_rad_s: float = 0.0,
        steps: Annotated[int, Field(ge=1, le=120)] = 10,
    ) -> ToolResult:
        """Apply a short single-axis base twist (``linear_m_s == 0`` OR ``angular_rad_s == 0``) and stop cleanly.

        Args:
            linear_m_s: Forward/backward velocity in m/s (must be 0 when turning).
            angular_rad_s: Yaw angular velocity in rad/s (must be 0 when driving straight).
            steps: Active twist steps before automatic zero-velocity stop (default 10).
        """
        res = self.adapter.drive_base(
            linear_m_s=linear_m_s, angular_rad_s=angular_rad_s, steps=steps
        )
        return ToolResult(data=res)

    @tool(readonly=True)
    def read_scanner(
        self, path: str | None = None, refresh: bool = True
    ) -> ToolResult:
        """Read an authorized special sensor (e.g. Supermarket barcode scanner result).

        Args:
            path: Optional exact sensor key (defaults to the first authorized special sensor).
            refresh: If True (default), capture a fresh coherent frame before reading.
        """
        res = self.adapter.read_special_sensor(path=path, refresh=refresh)
        return ToolResult(data=res)
