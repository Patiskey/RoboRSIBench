"""RoboRSIBench motion primitives emitting upstream Fast-RUA ``Move``, ``Grip``, ``Waited`` results."""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from rua_harness.benches.pose import angles_of, rotation_of, shown_angles, shown_near, turn_deg
from rua_harness.robot.results import Grip, Move, Waited

from .bridge import SyncBridge, TerminalStop

TRAJECTORY_TOLERANCE_RAD = 0.02
TRAJECTORY_SETTLE_STEPS = 12
HOST_ERRORS = (RuntimeError, OSError, ValueError, TypeError, KeyError, IndexError)


def quat_wxyz_to_matrix(quat_wxyz: Any) -> np.ndarray:
    w, x, y, z = (float(v) for v in quat_wxyz)
    norm = math.sqrt(w * w + x * x + y * y + z * z)
    if norm <= 0 or not math.isfinite(norm):
        raise ValueError("Invalid quaternion")
    w, x, y, z = w / norm, x / norm, y / norm, z / norm
    return np.array(
        [
            [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)],
            [2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)],
            [2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def matrix_to_quat_wxyz(rot: np.ndarray) -> np.ndarray:
    tr = float(rot[0, 0] + rot[1, 1] + rot[2, 2])
    if tr > 0.0:
        s = math.sqrt(tr + 1.0) * 2.0
        w = 0.25 * s
        x = (rot[2, 1] - rot[1, 2]) / s
        y = (rot[0, 2] - rot[2, 0]) / s
        z = (rot[1, 0] - rot[0, 1]) / s
    elif rot[0, 0] > rot[1, 1] and rot[0, 0] > rot[2, 2]:
        s = math.sqrt(1.0 + rot[0, 0] - rot[1, 1] - rot[2, 2]) * 2.0
        w = (rot[2, 1] - rot[1, 2]) / s
        x = 0.25 * s
        y = (rot[0, 1] + rot[1, 0]) / s
        z = (rot[0, 2] + rot[2, 0]) / s
    elif rot[1, 1] > rot[2, 2]:
        s = math.sqrt(1.0 + rot[1, 1] - rot[0, 0] - rot[2, 2]) * 2.0
        w = (rot[0, 2] - rot[2, 0]) / s
        x = (rot[0, 1] + rot[1, 0]) / s
        y = 0.25 * s
        z = (rot[1, 2] + rot[2, 1]) / s
    else:
        s = math.sqrt(1.0 + rot[2, 2] - rot[0, 0] - rot[1, 1]) * 2.0
        w = (rot[1, 0] - rot[0, 1]) / s
        x = (rot[0, 2] + rot[2, 0]) / s
        y = (rot[1, 2] + rot[2, 1]) / s
        z = 0.25 * s
    q = np.array([w, x, y, z], dtype=np.float64)
    q /= np.linalg.norm(q)
    return q


def pose7_to_matrix(pose7: Any) -> np.ndarray:
    arr = [float(v) for v in pose7]
    mat = np.eye(4, dtype=np.float64)
    mat[:3, :3] = quat_wxyz_to_matrix(arr[3:])
    mat[:3, 3] = arr[:3]
    return mat


def invert_transform(matrix: np.ndarray) -> np.ndarray:
    rot = matrix[:3, :3]
    trans = matrix[:3, 3]
    inv = np.eye(4, dtype=np.float64)
    inv[:3, :3] = rot.T
    inv[:3, 3] = -(rot.T @ trans)
    return inv


class MotionMixin:
    """Mixin adding ``goto``, ``open``/``close``/``gripper``, ``wait``, and ``move_aux_joints``."""

    bridge: SyncBridge
    api: Any
    robot_name: str
    prefix: str
    names: list[str]
    arms: list[str]
    arm_indices: dict[str, list[int]]
    fingers: dict[str, dict[str, list[float]]]
    tcp2ee: dict[str, np.ndarray]
    profiles: dict[str, dict[str, Any]]
    desc: dict[str, Any]
    env_from_odom: np.ndarray
    odom_from_env: np.ndarray
    core: list[str]
    state_keys: list[str]
    tools: list[str]
    period: float | None
    mobile: bool
    kinematics_available: bool
    last_frame: dict[str, Any]
    blocked: bool
    scene: Any

    def read(self, keys: list[str], *, ref: str | None = None) -> dict[str, Any]:
        dedup = list(dict.fromkeys(keys))
        return self.bridge.call(self.api.read(dedup, ref=ref)).result

    def _qpos(self, frame: dict[str, Any]) -> np.ndarray:
        return np.asarray(frame[self.prefix + "qpos"][0], dtype=np.float64)

    def _arm_tcp_odom(self, frame: dict[str, Any], arm: str) -> np.ndarray:
        measured = frame.get("view/arms", {}).get("robot", {}).get(arm, {})
        ee_env = pose7_to_matrix(measured["pose"])
        return self.odom_from_env @ ee_env @ invert_transform(self.tcp2ee[arm])

    def _arm_gripper_opening(self, frame: dict[str, Any], arm: str) -> float:
        measured = frame.get("view/arms", {}).get("robot", {}).get(arm, {})
        return float(np.clip(measured.get("gripper", 1.0), 0.0, 1.0))

    def _steps_left(self, frame: dict[str, Any]) -> int | None:
        b = frame.get("exam/step_budget")
        return int(b["remaining"]) if isinstance(b, dict) and "remaining" in b else None

    def send_action(self, groups: dict[str, Any], count: int) -> dict[str, Any]:
        self.bridge.check_open()
        if "action" not in self.tools:
            return {"ok": False, "executed_steps": 0, "error": "action tool unavailable"}
        if self.blocked or self.bridge.seconds <= 0:
            return {"ok": False, "executed_steps": 0, "error": "No further actions allowed"}
        if type(count) is not int or count < 1:
            raise ValueError("steps must be a positive integer")

        budget = self.read(["exam/step_budget"])["exam/step_budget"]
        if count > budget["remaining"]:
            return {
                "ok": False,
                "executed_steps": 0,
                "error": f"Insufficient steps ({count} > {budget['remaining']})",
                "remaining_steps": budget["remaining"],
            }

        try:
            resp = self.bridge.call(
                self.api.action(groups=groups, steps=count, capture_ref=True)
            )
            receipt = dict(resp.result)
        except HOST_ERRORS as exc:
            receipt = dict(getattr(exc, "reply", {}))
            receipt.setdefault("error", str(exc))
            self.bridge.record_terminal(receipt)

        if self.bridge.terminal is not None:
            self.blocked = True
            raise TerminalStop(self.bridge.terminal)

        steps = int(receipt.get("executed_steps") or receipt.get("confirmed_steps") or 0)
        self.last_frame = self.read(self.state_keys, ref=receipt.get("observation_ref"))
        ok = receipt.get("execution_state") == "executed" and not receipt.get("error")
        return {
            "ok": ok,
            "executed_steps": steps,
            "error": receipt.get("error"),
            "receipt": receipt,
        }

    def goto(
        self,
        arm: str,
        xyz: Any,
        *,
        pitch: float | None = None,
        yaw: float | None = None,
        roll: float | None = None,
        dry_run: bool = False,
    ) -> Move:
        """Move ``arm`` TCP to ``xyz`` in odom with pitch/yaw/roll (deg), or dry-run via planner."""
        if arm not in self.arms:
            raise ValueError(f"Unknown arm {arm!r}; available: {self.arms}")
        if not self.kinematics_available:
            raise PermissionError("Motion planning is unavailable for this embodiment")

        frame = self.read(self.core)
        self.last_frame = frame
        cur_tcp = self._arm_tcp_odom(frame, arm)
        cur_at = tuple(float(v) for v in cur_tcp[:3, 3])
        cur_ang = angles_of(cur_tcp[:3, :3])
        target_xyz = tuple(float(v) for v in xyz)
        if len(target_xyz) != 3 or not all(math.isfinite(v) for v in target_xyz):
            raise ValueError(f"Expected 3 finite coordinates for xyz, got {xyz!r}")

        t_pitch = cur_ang[0] if pitch is None else float(pitch)
        t_yaw = cur_ang[1] if yaw is None else float(yaw)
        t_roll = cur_ang[2] if roll is None else float(roll)
        target_ang = (t_pitch, t_yaw, t_roll)
        target_rot = rotation_of(t_pitch, t_yaw, t_roll)

        T_odom_tcp = np.eye(4, dtype=np.float64)
        T_odom_tcp[:3, :3] = target_rot
        T_odom_tcp[:3, 3] = target_xyz
        T_env_ee = self.env_from_odom @ T_odom_tcp @ self.tcp2ee[arm]
        q_wxyz = matrix_to_quat_wxyz(T_env_ee[:3, :3])
        opening = self._arm_gripper_opening(frame, arm)
        ee_target = [
            float(T_env_ee[0, 3]),
            float(T_env_ee[1, 3]),
            float(T_env_ee[2, 3]),
            float(q_wxyz[0]),
            float(q_wxyz[1]),
            float(q_wxyz[2]),
            float(q_wxyz[3]),
            opening,
        ]
        seed = [float(self._qpos(frame)[i]) for i in self.arm_indices[arm]]

        try:
            plan = self.bridge.call(
                self.api.robot.plan_motion(
                    targets={arm: ee_target}, start_joints={arm: seed}
                )
            ).result
        except HOST_ERRORS as exc:
            return Move(
                arm=arm,
                reached=False,
                moved=False,
                target=target_xyz,
                target_angles=target_ang,
                at=cur_at,
                angles=shown_angles(cur_tcp[:3, :3]),
                dry_run=dry_run,
                notes=[f"plan_motion failed: {exc}"],
                steps_left=self._steps_left(frame),
            )

        planned_steps = int(plan["steps"])
        if dry_run:
            return Move(
                arm=arm,
                reached=True,
                moved=False,
                target=target_xyz,
                target_angles=target_ang,
                at=cur_at,
                angles=shown_angles(cur_tcp[:3, :3]),
                steps=planned_steps,
                path="plan_motion",
                dry_run=True,
                steps_left=self._steps_left(frame),
            )

        res = self.send_action(plan["groups"], planned_steps)
        total_steps = res["executed_steps"]
        end_tcp = self._arm_tcp_odom(self.last_frame, arm)
        end_at = tuple(float(v) for v in end_tcp[:3, 3])
        err_mm = float(np.linalg.norm(np.subtract(end_at, target_xyz)) * 1000.0)
        err_deg = float(turn_deg(end_tcp[:3, :3], target_rot))
        reached = bool(res["ok"] and err_mm <= 40.0)
        return Move(
            arm=arm,
            reached=reached,
            moved=total_steps > 0,
            target=target_xyz,
            target_angles=target_ang,
            at=end_at,
            angles=shown_near(end_tcp[:3, :3], target_ang),
            err_mm=err_mm,
            err_deg=err_deg,
            steps=total_steps,
            path="plan_motion",
            blocked=not res["ok"],
            notes=[str(res["error"])] if res.get("error") else [],
            steps_left=self._steps_left(self.last_frame),
        )

    def gripper(self, arm: str, opening: float, *, steps: int = 15) -> Grip:
        """Set normalized gripper opening ``[0.0=closed, 1.0=open]`` (handles 2F-85 polarity)."""
        if arm not in self.arms:
            raise ValueError(f"Unknown arm {arm!r}; available: {self.arms}")
        if not self.fingers.get(arm):
            raise ValueError(
                f"Arm {arm!r} has no scalar gripper; use robot.move_aux_joints(...) instead"
            )
        goal = float(np.clip(float(opening), 0.0, 1.0))
        values = np.zeros((steps, len(self.names)), dtype=np.float64)
        mask = np.zeros((steps, len(self.names)), dtype=bool)
        for jname, (closed, opened) in self.fingers[arm].items():
            idx = self.names.index(jname)
            values[:, idx] = closed + (opened - closed) * goal
            mask[:, idx] = True
        res = self.send_action(
            {"joint": {"action_type": "qpos", "values": values.tolist(), "mask": mask.tolist()}},
            steps,
        )
        measured_open = self._arm_gripper_opening(self.last_frame, arm)
        holding: bool | None = None
        if goal <= 0.05:
            holding = measured_open > 0.08
            if holding and self.scene is not None:
                try:
                    self.scene.grasped(arm)
                except Exception:
                    pass
        elif goal >= 0.5 and self.scene is not None:
            try:
                self.scene.released(arm)
            except Exception:
                pass
        return Grip(
            arm=arm,
            opening=measured_open,
            width_m=round(measured_open * 0.08, 4),
            holding=holding,
            steps=res["executed_steps"],
            goal=goal,
            steps_left=self._steps_left(self.last_frame),
            notes=[str(res["error"])] if res.get("error") else [],
        )

    def open(self, arm: str, width: float = 1.0, *, steps: int = 15) -> Grip:
        return self.gripper(arm, width, steps=steps)

    def close(self, arm: str, width: float = 0.0, *, steps: int = 15) -> Grip:
        return self.gripper(arm, width, steps=steps)

    def wait(self, steps: int = 5) -> Waited:
        frame = self.read(self.core)
        q = self._qpos(frame)
        groups: dict[str, Any] = {
            "joint": {
                "action_type": "qpos",
                "values": [q.tolist()] * steps,
                "mask": [[True] * len(self.names)] * steps,
            }
        }
        if self.mobile:
            groups["chassis"] = {"action_type": "twist", "values": [[0.0, 0.0]] * steps}
        res = self.send_action(groups, steps)
        return Waited(
            steps=res["executed_steps"],
            steps_left=self._steps_left(self.last_frame),
            step_s=float(self.period or 0.04),
        )

    def move_aux_joints(
        self, targets: dict[str, dict[str, float]], *, steps: int = 10
    ) -> dict[str, Any]:
        """Direct joint actuation for Lab auxiliary robots (pipette/dexhand) or main joints."""
        if not isinstance(targets, dict) or not targets:
            raise ValueError("targets must map robot names to {joint_name: value}")
        groups: dict[str, Any] = {}
        for rname, joints in targets.items():
            if rname not in self.profiles:
                raise ValueError(f"Unknown robot {rname!r}; available: {sorted(self.profiles)}")
            jnames = self.profiles[rname]["joint_names"]
            gname = "joint" if rname == self.robot_name else f"{rname}/joint"
            row_v = [0.0] * len(jnames)
            row_m = [False] * len(jnames)
            for jname, val in joints.items():
                if jname not in jnames:
                    raise ValueError(f"Unknown joint {jname!r} for {rname!r}")
                idx = jnames.index(jname)
                row_v[idx] = float(val)
                row_m[idx] = True
            groups[gname] = {
                "action_type": "qpos",
                "values": [row_v] * steps,
                "mask": [row_m] * steps,
            }
        return self.send_action(groups, steps)
