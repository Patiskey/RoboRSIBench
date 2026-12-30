"""Strictly four native L1 primitives (get_instruction, get_observation, step, reset)."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

import numpy as np

from .bridge import SyncBridge, TerminalStop
from .embodiment import (
    MAP_KEY,
    Embodiment,
    chassis_matrix,
    invert_transform,
    matrix_to_pose7,
    matrix_to_quat_wxyz,
    planar_pose_of,
    pose7_to_matrix,
)

CAMERA_CHANNELS = frozenset(
    {"rgb", "raw_rgb", "depth", "intrinsic_matrices", "pos_w", "quat_w_world"}
)
HOST_ERRORS = (RuntimeError, OSError, ValueError, TypeError, KeyError, IndexError)


class PrimitivesAdapter(Embodiment):
    """Bridge the 4 EmbodiedEvo L1 primitives onto RoboRSIBench ``api.read``/``api.action``/``api.robot.plan_ee``."""

    def __init__(
        self,
        bridge: SyncBridge,
        *,
        instruction: str,
        exam: bool,
        reset_callback: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.bridge = bridge
        self.api = bridge.api
        self.instruction = instruction
        self.exam = bool(exam)
        self.reset_callback = reset_callback

        keys = set(self.api.policy_available_keys)
        self.robot = self.api.robot_name
        self.prefix = f"robot/{self.robot}/"

        references = [instruction]
        for name in ("instruction", "sensors", "environments"):
            path = Path.cwd() / "prompts" / f"{name}.md"
            if path.is_file():
                references.append(path.read_text(encoding="utf-8"))
        mentioned = set(
            re.findall(r"(?<![\w/])sensor/[\w.-]+/[\w./-]+(?<!\.)", "\n".join(references))
        )
        for key in keys:
            if re.fullmatch(r"sensor/scanner/[\w./-]+", key):
                mentioned.add(key)
        self.special = sorted(
            k
            for k in keys.intersection(mentioned)
            if k != MAP_KEY and k.rsplit("/", 1)[1] not in CAMERA_CHANNELS
        )

        core_candidates = [
            "view/arms",
            "view/chassis",
            "exam/frame",
            "exam/simulation_time_s",
            "exam/step_budget",
            self.prefix + "qpos",
            self.prefix + "qvel",
            self.prefix + "target_qpos",
        ]
        self.core = [k for k in core_candidates if k in keys]
        self.env_from_odom = np.eye(4, dtype=np.float64)
        self.odom_from_env = np.eye(4, dtype=np.float64)
        self.last_frame: dict[str, Any] = {}
        self.last_obs: dict[str, Any] = {}
        self.native_steps_used = 0
        self.blocked = False

        self._refresh_embodiment()

    def _refresh_embodiment(self) -> None:
        init_keys = self.core + [
            k
            for k in ("view/description", "view/kinematics", "exam/seed", "exam/tools")
            if k in self.api.policy_available_keys
        ]
        info = self.read(init_keys)
        self.env_from_odom = chassis_matrix(info)
        self.odom_from_env = invert_transform(self.env_from_odom)
        self.configure(set(self.api.policy_available_keys), info)
        if self.navigation_available and MAP_KEY not in self.special:
            self.special.append(MAP_KEY)
        self.last_frame = info

    def read(self, keys: list[str], *, ref: str | None = None) -> dict[str, Any]:
        dedup = list(dict.fromkeys(keys))
        return self.bridge.call(self.api.read(dedup, ref=ref)).result

    def _qpos_vector(self, frame: dict[str, Any]) -> np.ndarray:
        return np.asarray(frame[self.prefix + "qpos"][0], dtype=np.float64)

    def _current_arm_joints(self, frame: dict[str, Any], arm: str) -> list[float]:
        q = self._qpos_vector(frame)
        return [float(q[i]) for i in self.arm_indices[arm]]

    def _current_gripper(self, frame: dict[str, Any], arm: str) -> float:
        measured = frame.get("view/arms", {}).get("robot", {}).get(arm, {})
        if "gripper" in measured:
            return float(np.clip(measured["gripper"], 0.0, 1.0))
        return 1.0

    def _ee_odom_to_env_target(
        self, arm: str, pose_spec: Any, opening: float
    ) -> list[float]:
        if isinstance(pose_spec, dict):
            pos = pose_spec["position_m"]
            quat = pose_spec["quaternion_wxyz"]
            pose7 = [*pos, *quat]
        else:
            pose7 = list(pose_spec)
        T_odom_tcp = pose7_to_matrix(pose7)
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

    # ------------------------------------------------------------------
    # The 4 native L1 primitives
    # ------------------------------------------------------------------

    def get_instruction(self) -> str:
        return self.instruction

    def get_observation(self, *, ref: str | None = None) -> dict[str, Any]:
        keys = self.state_keys + self.image_keys + self.special
        frame = self.read(keys, ref=ref)
        self.last_frame = frame

        q = self._qpos_vector(frame) if (self.prefix + "qpos") in frame else None
        raw_arms = frame.get("view/arms", {}).get("robot", {})
        arms_out: dict[str, Any] = {}
        for arm in self.arms:
            row: dict[str, Any] = {}
            if arm in raw_arms:
                ee_env = pose7_to_matrix(raw_arms[arm]["pose"])
                tcp_odom = self.odom_from_env @ ee_env @ invert_transform(self.tcp2ee[arm])
                row["tcp_pose_odom"] = matrix_to_pose7(tcp_odom)
                if "gripper" in raw_arms[arm]:
                    row["gripper"] = float(np.clip(raw_arms[arm]["gripper"], 0.0, 1.0))
            if q is not None and arm in self.arm_indices:
                row["joints"] = [float(q[i]) for i in self.arm_indices[arm]]
                row["joint_names"] = list(self.arm_joint_names[arm])
            arms_out[arm] = row

        robots_out: dict[str, Any] = {}
        other_desc = frame.get("view/description", {}).get("other_robots", {})
        for rname, prof in self.profiles.items():
            q_key = f"robot/{rname}/qpos"
            if q_key in frame:
                q_vals = [float(v) for v in frame[q_key][0].tolist()]
            elif rname in other_desc and "qpos" in other_desc[rname]:
                q_vals = [float(v) for v in other_desc[rname]["qpos"]]
            else:
                q_vals = []
            robots_out[rname] = {
                "embodiment": prof["embodiment"],
                "joint_names": list(prof["joint_names"]),
                "qpos": q_vals,
            }

        cameras_out: dict[str, Any] = {}
        for rgb_key in self.rgb_keys:
            cam = rgb_key.split("/")[1]
            cam_dict: dict[str, Any] = {
                "rgb": np.asarray(frame[rgb_key][0, ..., :3], dtype=np.uint8).copy(),
                "camera_axes": "opencv",
            }
            depth_key = f"sensor/{cam}/depth"
            if depth_key in frame:
                d = np.asarray(frame[depth_key][0], dtype=np.float32)
                if d.ndim == 3:
                    d = d[..., 0]
                cam_dict["depth"] = d.copy()
            calib_key = f"view/camera/{cam}"
            if calib_key in frame:
                calib = frame[calib_key]
                T_env_opt = np.eye(4, dtype=np.float64)
                T_env_opt[:3, :3] = np.asarray(calib["optical_rotation_env"], dtype=np.float64)
                T_env_opt[:3, 3] = np.asarray(calib["optical_position_env"], dtype=np.float64)
                cam_dict["intrinsics"] = np.asarray(calib["intrinsics"], dtype=np.float64).copy()
                cam_dict["camera_to_odom"] = (self.odom_from_env @ T_env_opt).copy()
            cameras_out[cam] = cam_dict

        base_pose = (
            list(planar_pose_of(self.odom_from_env @ chassis_matrix(frame)))
            if self.mobile
            else [0.0, 0.0, 0.0]
        )
        obs: dict[str, Any] = {
            "exam_frame": frame.get("exam/frame"),
            "simulation_time_s": frame.get("exam/simulation_time_s"),
            "step_budget": deepcopy(frame.get("exam/step_budget") or {}),
            "base_pose_odom": base_pose,
            "arms": arms_out,
            "robots": robots_out,
            "cameras": cameras_out,
            "sensors": {},
        }
        if MAP_KEY in frame:
            packet = frame[MAP_KEY]
            obs["navigation_map"] = {
                **{k: deepcopy(v) for k, v in packet.items() if k != "image_png"},
                "odom_from_env": self.odom_from_env.tolist(),
            }
            if isinstance(packet.get("image_png"), (bytes, bytearray)):
                obs["_navigation_map_png"] = bytes(packet["image_png"])

        for skey in self.special:
            if skey == MAP_KEY or skey not in frame:
                continue
            val = frame[skey]
            obs["sensors"][skey] = (
                np.asarray(val[0]).tolist() if hasattr(val, "shape") else deepcopy(val)
            )

        self.last_obs = obs
        return obs

    def step(
        self, action: dict[str, Any], *, steps: int = 1
    ) -> tuple[dict[str, Any], float, bool, bool, dict[str, Any]]:
        """Execute one native action dict for ``steps`` ticks via ``api.action``."""
        self.bridge.check_open()
        if self.blocked or self.bridge.seconds <= 0:
            return self.last_obs, 0.0, False, True, {"ok": False, "error": "No further actions allowed"}
        if not isinstance(action, dict) or not action:
            raise ValueError("action must be a non-empty dict")
        if type(steps) is not int or not 1 <= steps <= 150:
            raise ValueError("steps must be an integer in [1, 150]")

        frame = self.read(self.core)
        self.last_frame = frame
        budget = frame.get("exam/step_budget") or {}
        if steps > int(budget.get("remaining", 0)):
            return (
                self.last_obs,
                0.0,
                False,
                True,
                {
                    "ok": False,
                    "truncated": True,
                    "error": f"Insufficient remaining steps ({steps} > {budget.get('remaining', 0)})",
                },
            )

        n_main = len(self.names)
        main_vals = np.zeros(n_main, dtype=np.float64)
        main_mask = np.zeros(n_main, dtype=bool)
        groups: dict[str, Any] = {}
        ik_failed: list[str] = []

        # 1. Per-arm targets (joint vector or native EE/IK pose + normalized gripper)
        arms_action = action.get("arms") or {}
        if not isinstance(arms_action, dict):
            raise ValueError("action['arms'] must be a dict")
        ee_requests: dict[str, list[float]] = {}
        ee_seeds: dict[str, list[float]] = {}

        for arm, spec in arms_action.items():
            if arm not in self.arms:
                raise ValueError(f"Unknown arm {arm!r}; available: {self.arms}")
            if not isinstance(spec, dict):
                raise ValueError(f"action['arms'][{arm!r}] must be a dict")
            if "joints" in spec and "ee_pose_odom" in spec:
                raise ValueError(f"Specify either 'joints' or 'ee_pose_odom' for arm {arm!r}")
            if "joints" in spec:
                vec = [float(v) for v in spec["joints"]]
                idxs = self.arm_indices[arm]
                if len(vec) != len(idxs) or not all(math.isfinite(v) for v in vec):
                    raise ValueError(f"Expected {len(idxs)} finite joint values for {arm!r}")
                for idx, val in zip(idxs, vec):
                    main_vals[idx] = val
                    main_mask[idx] = True
            elif "ee_pose_odom" in spec:
                if not self.kinematics_available:
                    raise PermissionError("EE IK is unavailable for this embodiment")
                opening = (
                    float(spec["gripper"])
                    if "gripper" in spec
                    else self._current_gripper(frame, arm)
                )
                ee_requests[arm] = self._ee_odom_to_env_target(arm, spec["ee_pose_odom"], opening)
                ee_seeds[arm] = self._current_arm_joints(frame, arm)

            if "gripper" in spec:
                if not self.fingers.get(arm):
                    raise ValueError(f"Arm {arm!r} has no scalar gripper; use action['robots']")
                opening = float(spec["gripper"])
                if not math.isfinite(opening) or not 0.0 <= opening <= 1.0:
                    raise ValueError("gripper opening must be in [0.0, 1.0]")
                for jname, (closed, opened) in self.fingers[arm].items():
                    idx = self.names.index(jname)
                    main_vals[idx] = closed + (opened - closed) * opening
                    main_mask[idx] = True

        if ee_requests:
            try:
                ans = self.bridge.call(
                    self.api.robot.plan_ee(ee_requests, seed_joints=ee_seeds)
                ).result
                ik_failed = list(ans.get("ik_failed_arms") or [])
                if ans.get("joint"):
                    jvals = np.asarray(ans["joint"]["values"], dtype=np.float64)
                    jmask = np.asarray(ans["joint"]["mask"], dtype=bool)
                    for arm in ee_requests:
                        if arm in ik_failed:
                            continue  # leave unsolvable arm unchanged (faithful to primitives.md)
                        for idx in self.arm_indices[arm]:
                            if jmask[idx]:
                                main_vals[idx] = float(jvals[idx])
                                main_mask[idx] = True
            except HOST_ERRORS:
                ik_failed = list(ee_requests.keys())

        # 2. Direct joint dict for main robot or auxiliary robots (e.g. pipette/dexhand)
        robots_action = dict(action.get("robots") or {})
        if "joints" in action:
            robots_action[self.robot] = {
                **(robots_action.get(self.robot) or {}),
                **dict(action["joints"]),
            }
        for rname, joints_map in robots_action.items():
            if rname not in self.profiles:
                raise ValueError(f"Unknown robot {rname!r}; available: {sorted(self.profiles)}")
            jnames = self.profiles[rname]["joint_names"]
            if rname == self.robot:
                for jname, val in joints_map.items():
                    if jname not in jnames:
                        raise ValueError(f"Unknown joint {jname!r} for {rname!r}")
                    fval = float(val)
                    if not math.isfinite(fval):
                        raise ValueError(f"Non-finite target for {jname!r}")
                    idx = jnames.index(jname)
                    main_vals[idx] = fval
                    main_mask[idx] = True
            else:
                gname = f"{rname}/joint"
                row_v = [0.0] * len(jnames)
                row_m = [False] * len(jnames)
                for jname, val in joints_map.items():
                    if jname not in jnames:
                        raise ValueError(f"Unknown joint {jname!r} for {rname!r}")
                    fval = float(val)
                    if not math.isfinite(fval):
                        raise ValueError(f"Non-finite target for {jname!r}")
                    idx = jnames.index(jname)
                    row_v[idx] = fval
                    row_m[idx] = True
                if any(row_m):
                    groups[gname] = {
                        "action_type": "qpos",
                        "values": [row_v] * steps,
                        "mask": [row_m] * steps,
                    }

        if main_mask.any():
            groups["joint"] = {
                "action_type": "qpos",
                "values": [main_vals.tolist()] * steps,
                "mask": [main_mask.tolist()] * steps,
            }

        # 3. Mobile chassis velocity [vx, wz] (strictly vx == 0 or wz == 0)
        if "chassis" in action:
            if not self.mobile:
                raise PermissionError("Chassis control is unavailable on this embodiment")
            twist = list(action["chassis"])
            if len(twist) != 2:
                raise ValueError("action['chassis'] must be [vx, wz]")
            vx, wz = float(twist[0]), float(twist[1])
            if not (math.isfinite(vx) and math.isfinite(wz)):
                raise ValueError("Chassis twist must be finite")
            if vx != 0.0 and wz != 0.0:
                raise ValueError(
                    "Chassis twist forbids simultaneous linear and angular motion "
                    "(either vx == 0.0 or wz == 0.0)"
                )
            groups["chassis"] = {
                "action_type": "twist",
                "values": [[vx, wz]] * steps,
            }

        if not groups:
            # E.g. all requested EE arms failed IK -> hold current state cleanly without crashing.
            obs = self.get_observation()
            return (
                obs,
                0.0,
                False,
                False,
                {
                    "ok": not ik_failed,
                    "executed_steps": 0,
                    "ik_failed_arms": ik_failed,
                },
            )

        try:
            resp = self.bridge.call(
                self.api.action(groups=groups, steps=steps, capture_ref=True)
            )
            receipt = dict(resp.result)
        except HOST_ERRORS as exc:
            receipt = dict(getattr(exc, "reply", {}))
            receipt.setdefault("error", str(exc))
            self.bridge.record_terminal(receipt)

        executed = int(receipt.get("executed_steps") or receipt.get("confirmed_steps") or 0)
        self.native_steps_used += executed

        if self.bridge.terminal is not None:
            self.blocked = True
            raise TerminalStop(self.bridge.terminal)

        obs = self.get_observation(ref=receipt.get("observation_ref"))
        ok = receipt.get("execution_state") == "executed" and not receipt.get("error")
        return (
            obs,
            0.0,
            False,
            receipt.get("code") == "STEP_LIMIT",
            {
                "ok": ok,
                "executed_steps": executed,
                "end_frame": receipt.get("end_frame"),
                "ik_failed_arms": ik_failed,
                "error": receipt.get("error"),
            },
        )

    def reset(
        self,
        *,
        seed_mode: str = "same",
        status: str = "reset",
        reason: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Playground-only reset that settles the attempt and returns real ``settlement.score``."""
        if self.exam or self.reset_callback is None:
            raise PermissionError("reset() is forbidden in Exam mode")
        info = self.reset_callback(seed_mode=seed_mode, status=status, reason=reason)
        self.blocked = False
        self._refresh_embodiment()
        obs = self.get_observation()
        return obs, info
