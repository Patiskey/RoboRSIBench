"""Host-delegated IK, static collision-aware motion planning, gripper normalization, and aux joints."""

from __future__ import annotations

import math
import uuid
from typing import Any

import numpy as np

from .bridge import TerminalStop
from .embodiment import matrix_to_quat_wxyz, pose7_to_matrix
from .scene import Scene

TRAJECTORY_TOLERANCE_RAD = 0.02
TRAJECTORY_SETTLE_STEPS = 12
START_DRIFT_TOLERANCE_RAD = 0.08
GRIPPER_DEFAULT_STEPS = 15
HOST_ERRORS = (RuntimeError, OSError, ValueError, TypeError, KeyError, IndexError)


class MotionController(Scene):
    """Wrap RoboRSIBench's ``robot.plan_ee``, ``robot.plan_motion``, and ``api.action``."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._plans: dict[str, dict[str, Any]] = {}
        self.blocked = False

    def reset_scene_cache(self, *, generation: int | str | None = None) -> None:
        super().reset_scene_cache(generation=generation)
        self._plans.clear()
        self.blocked = False

    def _tcp_odom_to_ee_env_target(
        self,
        arm: str,
        position_odom_m: list[float],
        quaternion_wxyz: list[float],
        opening: float,
    ) -> list[float]:
        if arm not in self.arms:
            raise ValueError(f"Unknown arm {arm!r}; available arms: {self.arms}")
        T_odom_tcp = pose7_to_matrix([*position_odom_m, *quaternion_wxyz])
        T_env_ee = self.env_from_odom @ T_odom_tcp @ self.tcp2ee[arm]
        q_wxyz = matrix_to_quat_wxyz(T_env_ee[:3, :3])
        return [
            float(T_env_ee[0, 3]),
            float(T_env_ee[1, 3]),
            float(T_env_ee[2, 3]),
            float(q_wxyz[0]),
            float(q_wxyz[1]),
            float(q_wxyz[2]),
            float(q_wxyz[3]),
            float(np.clip(opening, 0.0, 1.0)),
        ]

    def _current_arm_joints(self, frame: dict[str, Any], arm: str) -> list[float]:
        q = self.vector(frame, "qpos")
        return [float(q[i]) for i in self.arm_indices[arm]]

    def _current_gripper_opening(self, frame: dict[str, Any], arm: str) -> float:
        measured = frame.get("view/arms", {}).get("robot", {}).get(arm, {})
        if "gripper" in measured:
            return float(np.clip(measured["gripper"], 0.0, 1.0))
        return 1.0

    def plan_ee(
        self,
        arm: str,
        position_odom_m: list[float],
        quaternion_wxyz: list[float],
        *,
        gripper_opening: float | None = None,
    ) -> dict[str, Any]:
        """Solve single-frame IK via ``api.robot.plan_ee`` without moving the robot."""
        if not self.planner_available:
            raise PermissionError("IK planning is unavailable for this embodiment")
        frame = self.read(self.core)
        self.last = frame
        opening = (
            self._current_gripper_opening(frame, arm)
            if gripper_opening is None
            else float(gripper_opening)
        )
        target = self._tcp_odom_to_ee_env_target(
            arm, position_odom_m, quaternion_wxyz, opening
        )
        seed = self._current_arm_joints(frame, arm)
        try:
            answer = self.bridge.call(
                self.api.robot.plan_ee({arm: target}, seed_joints={arm: seed})
            ).result
            if answer.get("ik_failed_arms"):
                return {
                    "ok": False,
                    "arm": arm,
                    "error": f"IK failed for arms: {answer['ik_failed_arms']}",
                }
            joint = answer["joint"]
            mask = np.asarray(joint["mask"], dtype=bool)
            values = np.asarray(joint["values"], dtype=np.float64)
            indices = self.arm_indices[arm]
            if not mask[indices].all():
                return {"ok": False, "arm": arm, "error": "IK returned incomplete joint mask"}
            return {
                "ok": True,
                "arm": arm,
                "joint_names": list(self.arm_joint_names[arm]),
                "joint_targets": [float(values[i]) for i in indices],
                "collision_aware": False,
            }
        except HOST_ERRORS as exc:
            return {
                "ok": False,
                "arm": arm,
                "error": str(exc),
                "reply": getattr(exc, "reply", {}),
            }

    def plan_motion(
        self,
        *,
        targets: dict[str, dict[str, Any]] | None = None,
        target_joints: dict[str, list[float]] | None = None,
        start_joints: dict[str, list[float]] | None = None,
    ) -> dict[str, Any]:
        """Dry-run a static collision-aware trajectory via ``api.robot.plan_motion``."""
        if not self.planner_available:
            raise PermissionError("Motion planning is unavailable for this embodiment")
        if (targets is None) == (target_joints is None):
            raise ValueError("Specify exactly one of targets or target_joints")

        frame = self.read(self.core)
        self.last = frame
        arms = list(targets.keys()) if targets is not None else list(target_joints.keys())
        if not arms or any(a not in self.arms for a in arms):
            raise ValueError(f"Unknown arm in {arms}; available: {self.arms}")

        starts = {
            a: (
                [float(v) for v in start_joints[a]]
                if start_joints and a in start_joints
                else self._current_arm_joints(frame, a)
            )
            for a in arms
        }
        kwargs: dict[str, Any] = {"start_joints": starts}
        if targets is not None:
            ee_targets = {}
            for arm, spec in targets.items():
                if not isinstance(spec, dict):
                    raise ValueError(f"Target for {arm!r} must be an object")
                opening = (
                    self._current_gripper_opening(frame, arm)
                    if spec.get("gripper_opening") is None
                    else float(spec["gripper_opening"])
                )
                ee_targets[arm] = self._tcp_odom_to_ee_env_target(
                    arm, spec["position_odom_m"], spec["quaternion_wxyz"], opening
                )
            kwargs["targets"] = ee_targets
        else:
            kwargs["target_joints"] = {
                a: [float(v) for v in target_joints[a]] for a in arms
            }

        try:
            reply = self.bridge.call(self.api.robot.plan_motion(**kwargs)).result
            group = reply["groups"]["joint"]
            values = np.asarray(group["values"], dtype=np.float64)
            mask = np.asarray(group["mask"], dtype=bool)
            steps = int(reply["steps"])
            if (
                group.get("action_type") != "qpos"
                or values.shape != (steps, len(self.names))
                or mask.shape != values.shape
            ):
                raise ValueError("Invalid platform joint trajectory shape")
            plan_id = "plan_" + uuid.uuid4().hex[:10]
            if len(self._plans) >= 6:
                self._plans.pop(next(iter(self._plans)))
            self._plans[plan_id] = {
                "arms": arms,
                "start_joints": starts,
                "groups": reply["groups"],
                "values": values,
                "mask": mask,
                "steps": steps,
                "control_dt_s": float(reply["control_dt_s"]),
                "planned_at_frame": frame.get("exam/frame"),
            }
            return {
                "ok": True,
                "plan_id": plan_id,
                "arms": arms,
                "planned_steps": steps,
                "control_dt_s": float(reply["control_dt_s"]),
                "collision_scope": "static",
                "remaining_steps": frame.get("exam/step_budget", {}).get("remaining"),
            }
        except HOST_ERRORS as exc:
            return {
                "ok": False,
                "error": str(exc),
                "reply": getattr(exc, "reply", {}),
            }

    def send_action(self, groups: dict[str, Any], count: int) -> dict[str, Any]:
        """Execute a group action stream via ``api.action`` and verify receipt + end frame."""
        self.bridge.check_open()
        if "action" not in self.tools:
            return {"ok": False, "executed_steps": 0, "error": "action tool is unavailable"}
        if self.blocked or self.bridge.seconds <= 0:
            return {"ok": False, "executed_steps": 0, "error": "No further actions allowed"}
        if type(count) is not int or count < 1:
            raise ValueError("steps must be a positive integer")

        budget = self.read(["exam/step_budget"])["exam/step_budget"]
        if count > budget["remaining"]:
            return {
                "ok": False,
                "executed_steps": 0,
                "truncated": True,
                "error": f"Insufficient remaining action steps ({count} > {budget['remaining']})",
                "remaining_steps": budget["remaining"],
            }

        try:
            response = self.bridge.call(
                self.api.action(groups=groups, steps=count, capture_ref=True)
            )
            receipt = dict(response.result)
            receipt.setdefault("request_id", response.id)
        except HOST_ERRORS as exc:
            receipt = dict(getattr(exc, "reply", {}))
            receipt.setdefault("error", str(exc))
            receipt.setdefault(
                "request_id", getattr(getattr(exc, "response", None), "id", None)
            )
            self.bridge.record_terminal(receipt)

        self.receipts.append(receipt)
        ok = (
            receipt.get("execution_state") == "executed"
            and receipt.get("executed_steps") == count
            and receipt.get("end_frame") is not None
            and not any(
                receipt.get(k)
                for k in (
                    "error",
                    "code",
                    "interrupted",
                    "rejected",
                    "auto_reset",
                    "ik_failed_arms",
                )
            )
        )
        if not ok and receipt.get("request_id") and self.bridge.terminal is None:
            try:
                status = self.bridge.call(
                    self.api.request.status(receipt["request_id"])
                ).result
                receipt["lookup"] = status
                if isinstance(status.get("receipt"), dict):
                    for k, v in status["receipt"].items():
                        receipt.setdefault(k, v)
            except HOST_ERRORS as exc:
                receipt["lookup_error"] = str(exc)

        steps = int(receipt.get("executed_steps") or receipt.get("confirmed_steps") or 0)
        state = None
        if self.bridge.terminal is None:
            try:
                self.last = self.read(self.state_keys, ref=receipt.get("observation_ref"))
                state = self.measured_state(self.last)
                if (
                    receipt.get("end_frame") is not None
                    and self.last.get("exam/frame") != receipt.get("end_frame")
                ):
                    ok = False
                    receipt["frame_mismatch"] = self.last.get("exam/frame")
            except HOST_ERRORS as exc:
                ok = False
                receipt["observation_error"] = str(exc)

        if self.bridge.terminal is not None:
            self.blocked = True
            raise TerminalStop(self.bridge.terminal)

        return {
            "ok": ok,
            "executed_steps": steps,
            "truncated": receipt.get("code") == "STEP_LIMIT",
            "end_frame": receipt.get("end_frame"),
            "remaining_steps": (receipt.get("budget_after") or {}).get("remaining")
            if isinstance(receipt.get("budget_after"), dict)
            else (state or {}).get("step_budget", {}).get("remaining"),
            "error": None if ok else (receipt.get("error") or "Action could not be verified"),
            "measured_state": state,
            "receipt": receipt,
        }

    def execute_plan(self, plan_id: str) -> dict[str, Any]:
        """Execute a cached ``plan_id`` after confirming the arms have not drifted."""
        plan = self._plans.get(plan_id)
        if plan is None:
            raise ValueError(f"Unknown or expired plan_id: {plan_id!r}")
        frame = self.read(self.core)
        self.last = frame
        for arm in plan["arms"]:
            current = np.asarray(self._current_arm_joints(frame, arm), dtype=np.float64)
            expected = np.asarray(plan["start_joints"][arm], dtype=np.float64)
            drift = float(np.max(np.abs(current - expected)))
            if drift > START_DRIFT_TOLERANCE_RAD:
                return {
                    "ok": False,
                    "executed_steps": 0,
                    "error": (
                        f"Stale plan {plan_id}: arm {arm!r} moved by {drift:.4f} rad "
                        "since planning; replan before executing"
                    ),
                }

        self._plans.pop(plan_id, None)
        result = self.send_action(plan["groups"], plan["steps"])
        total = result["executed_steps"]
        values = plan["values"]
        mask = plan["mask"]

        final_errors: dict[str, float] = {}
        converged = False
        for extra in range(TRAJECTORY_SETTLE_STEPS):
            if not result["ok"]:
                break
            q_now = self.vector(self.last, "qpos")
            final_errors = {
                arm: float(
                    np.max(
                        np.abs(
                            q_now[self.arm_indices[arm]] - values[-1, self.arm_indices[arm]]
                        )
                    )
                )
                for arm in plan["arms"]
            }
            if max(final_errors.values(), default=0.0) <= TRAJECTORY_TOLERANCE_RAD:
                converged = True
                break
            if extra + 1 < TRAJECTORY_SETTLE_STEPS:
                hold_group = {
                    "joint": {
                        "action_type": "qpos",
                        "values": [values[-1].tolist()],
                        "mask": [mask[-1].tolist()],
                    }
                }
                step_res = self.send_action(hold_group, 1)
                total += step_res["executed_steps"]
                result = step_res
                if not step_res["ok"]:
                    break

        return {
            "ok": bool(result["ok"] and converged),
            "executed_steps": total,
            "converged": converged,
            "final_joint_error_rad": final_errors,
            "end_frame": result.get("end_frame"),
            "remaining_steps": result.get("remaining_steps"),
            "error": result.get("error")
            or (
                None
                if converged
                else "Final trajectory waypoint did not converge within tolerance"
            ),
            "measured_state": result.get("measured_state"),
        }

    def move_gripper(
        self, arm: str, opening: float, *, steps: int = GRIPPER_DEFAULT_STEPS
    ) -> dict[str, Any]:
        """Set normalized gripper opening in ``[0.0=closed, 1.0=open]``.

        Automatically honors per-joint ``[closed_qpos, opened_qpos]`` calibration from
        ``view/kinematics`` — including Lab UR5e Robotiq 2F-85 polarity inversion
        (command ``0.0 = open, 0.8 = closed`` vs state ``0.0 = closed, 1.0 = open``).
        """
        if arm not in self.arms:
            raise ValueError(f"Unknown arm {arm!r}; available: {self.arms}")
        if not self.fingers.get(arm):
            raise ValueError(
                f"Arm {arm!r} has no scalar gripper calibration; use move_aux_joints instead"
            )
        if (
            not isinstance(opening, (int, float))
            or isinstance(opening, bool)
            or not 0.0 <= float(opening) <= 1.0
        ):
            raise ValueError("opening must be a finite number in [0.0, 1.0]")
        if type(steps) is not int or not 1 <= steps <= 120:
            raise ValueError("steps must be an integer in [1, 120]")

        width = float(opening)
        values = np.zeros((steps, len(self.names)), dtype=np.float64)
        mask = np.zeros((steps, len(self.names)), dtype=bool)
        for jname, (closed, opened) in self.fingers[arm].items():
            idx = self.names.index(jname)
            values[:, idx] = closed + (opened - closed) * width
            mask[:, idx] = True
        return self.send_action(
            {"joint": {"action_type": "qpos", "values": values.tolist(), "mask": mask.tolist()}},
            steps,
        )

    def move_aux_joints(
        self, targets: dict[str, dict[str, float]], *, steps: int = 1
    ) -> dict[str, Any]:
        """Send direct joint targets for auxiliary robots (e.g. pipette), dexhand, or main joints."""
        if type(steps) is not int or not 1 <= steps <= 150:
            raise ValueError("steps must be an integer in [1, 150]")
        if not isinstance(targets, dict) or not targets:
            raise ValueError("targets must map robot names to non-empty {joint_name: value} dicts")

        groups: dict[str, Any] = {}
        for rname, joints in targets.items():
            if rname not in self.profiles or not isinstance(joints, dict) or not joints:
                raise ValueError(
                    f"Unknown robot {rname!r} or empty joint targets; available: {sorted(self.profiles)}"
                )
            prof = self.profiles[rname]
            jnames = prof["joint_names"]
            group_name = "joint" if rname == self.robot else f"{rname}/joint"
            width = self.desc.get("action_types", {}).get(group_name, {}).get("qpos")
            if group_name not in prof["action_groups"] or width != len(jnames):
                raise ValueError(
                    f"No matching qpos action group {group_name!r} for robot {rname!r}"
                )
            unknown = set(joints) - set(jnames)
            if unknown:
                raise ValueError(f"Unknown joints for {rname!r}: {sorted(unknown)}")
            row_vals = [0.0] * width
            row_mask = [False] * width
            for jname, val in joints.items():
                if isinstance(val, bool) or not isinstance(
                    val, (int, float, np.integer, np.floating)
                ):
                    raise ValueError(f"Non-numeric target for {jname!r}")
                fval = float(val)
                if not math.isfinite(fval):
                    raise ValueError(f"Non-finite target for {jname!r}")
                idx = jnames.index(jname)
                row_vals[idx] = fval
                row_mask[idx] = True
            groups[group_name] = {
                "action_type": "qpos",
                "values": [row_vals] * steps,
                "mask": [row_mask] * steps,
            }
        return self.send_action(groups, steps)

    def hold(self, *, steps: int = 1) -> dict[str, Any]:
        """Hold current measured main-robot joints (and zero chassis velocity if mobile)."""
        if type(steps) is not int or not 1 <= steps <= 60:
            raise ValueError("steps must be an integer in [1, 60]")
        frame = self.read(self.core)
        q = self.vector(frame, "qpos")
        groups: dict[str, Any] = {
            "joint": {
                "action_type": "qpos",
                "values": [q.tolist()] * steps,
                "mask": [[True] * len(self.names)] * steps,
            }
        }
        if self.mobile:
            groups["chassis"] = {"action_type": "twist", "values": [[0.0, 0.0]] * steps}
        return self.send_action(groups, steps)
