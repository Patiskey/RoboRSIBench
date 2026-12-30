"""Dynamic per-embodiment introspection over RoboRSIBench's granted observations."""

from __future__ import annotations

import math
import re
from typing import Any

import numpy as np

MAP_KEY = "sensor/navigation/map"


def wrap_angle(angle: float) -> float:
    return (angle + math.pi) % (2.0 * math.pi) - math.pi


def planar_transform(x: float, y: float, yaw: float) -> np.ndarray:
    c, s = math.cos(yaw), math.sin(yaw)
    return np.array(
        [
            [c, -s, 0.0, float(x)],
            [s, c, 0.0, float(y)],
            [0.0, 0.0, 1.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )


def planar_pose_of(matrix: np.ndarray) -> tuple[float, float, float]:
    return (
        float(matrix[0, 3]),
        float(matrix[1, 3]),
        float(math.atan2(matrix[1, 0], matrix[0, 0])),
    )


def invert_transform(matrix: np.ndarray) -> np.ndarray:
    rot = matrix[:3, :3]
    trans = matrix[:3, 3]
    inv = np.eye(4, dtype=np.float64)
    inv[:3, :3] = rot.T
    inv[:3, 3] = -(rot.T @ trans)
    return inv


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
    """Convert RoboRSIBench [x, y, z, qw, qx, qy, qz] to a 4x4 SE(3) matrix."""
    arr = [float(v) for v in pose7]
    if len(arr) != 7 or not all(math.isfinite(v) for v in arr):
        raise ValueError("Expected finite 7-element pose [x, y, z, qw, qx, qy, qz]")
    mat = np.eye(4, dtype=np.float64)
    mat[:3, :3] = quat_wxyz_to_matrix(arr[3:])
    mat[:3, 3] = arr[:3]
    return mat


def matrix_to_pose_dict(matrix: np.ndarray, *, frame: str) -> dict[str, Any]:
    return {
        "position_m": [float(v) for v in matrix[:3, 3]],
        "quaternion_wxyz": [float(v) for v in matrix_to_quat_wxyz(matrix[:3, :3])],
        "frame": frame,
    }


def chassis_matrix(frame: dict[str, Any]) -> np.ndarray:
    value = frame.get("view/chassis", {}).get("chassis")
    if not value:
        return np.eye(4, dtype=np.float64)
    return planar_transform(value["x"], value["y"], value["yaw"])


class Embodiment:
    """Introspect granted robot descriptions, arms, cameras, sensors, and auxiliary robots."""

    api: Any
    robot: str
    prefix: str
    core: list[str]
    special: list[str]

    def configure(self, keys: set[str], info: dict[str, Any]) -> None:
        self.keys = set(keys)
        self.desc = info.get("view/description", {})
        self.tools = list(info.get("exam/tools", ()))
        self.seed = info.get("exam/seed")
        self.period = self.desc.get("control_dt_s")
        self.names: list[str] = list(self.desc.get("joint_names", ()))
        self.models: dict[str, Any] = info.get("view/kinematics", {}).get("models", {})
        self.mobile = "view/chassis" in info
        self.kinematics_available = bool(
            info.get("view/kinematics", {}).get("kinematics_available", bool(self.models))
            and "view/arms" in info
        )

        members = sorted(
            info.get("view/arms", {}).get("robot", {}),
            key=lambda name: (name != "left", name != "right", name),
        )
        options = (
            (getattr(self.api, "policy_config", {}) or {})
            .get("params", {})
            .get("embodiments", {})
        )

        def profile_for(desc: dict[str, Any]) -> dict[str, Any]:
            return {**options.get("*", {}), **options.get(desc.get("embodiment"), {})}

        settings = profile_for(self.desc)
        self.navigation_available = bool(
            self.mobile
            and MAP_KEY in keys
            and "navigation.map" in self.tools
            and settings.get("navigation", True)
        )

        # Preserve native arm names (left / right / main / etc.) as primary API keys.
        self.arms: list[str] = list(members)
        self.profiles: dict[str, dict[str, Any]] = {}
        self.state_keys: list[str] = list(self.core)
        if "view/description" in keys:
            self.state_keys.append("view/description")

        all_robots = {self.robot: self.desc, **self.desc.get("other_robots", {})}
        for name, desc in all_robots.items():
            cfg = profile_for(desc)
            joint_names = list(desc.get("joint_names", ()))
            prefix = "" if name == self.robot else name + "/"
            published = {
                **self.desc.get("action_types", {}),
                **self.desc.get("action_groups", {}),
            }
            groups = [k for k in published if k.rpartition("/")[0] == prefix.rstrip("/")]
            hand = list(
                cfg.get("hand_joints", [n for n in joint_names if n.startswith(("rh_", "lh_"))])
            )
            self.profiles[name] = {
                "embodiment": desc.get("embodiment"),
                "joint_names": joint_names,
                "hand_joints": [n for n in hand if n in joint_names],
                "action_groups": groups,
            }
            self.state_keys.extend(
                k
                for k in sorted(keys)
                if k.startswith(f"robot/{name}/")
                and (
                    k.rsplit("/", 1)[-1] in ("qpos", "qvel", "target_qpos")
                    or ("/link/" in k and k.endswith("/pose"))
                )
            )
        self.state_keys = list(dict.fromkeys(self.state_keys))

        self.groups: dict[str, list[str]] = {
            g["name"]: list(g.get("joint_names", ()))
            for g in self.desc.get("control_groups", ())
        }
        self.arm_indices: dict[str, list[int]] = {}
        self.arm_joint_names: dict[str, list[str]] = {}
        self.arm_limits: dict[str, tuple[list[float | None], list[float | None]]] = {}
        self.fingers: dict[str, dict[str, list[float]]] = {}
        self.tcp2ee: dict[str, np.ndarray] = {}

        for side in self.arms:
            model = self.models.get(side, {})
            override = settings.get("arm_groups", {}).get(side)
            joints = (
                self.groups[override]
                if override
                else list(model.get("joint_names", self.groups.get(side + "_arm", ())))
            )
            self.arm_joint_names[side] = joints
            self.arm_indices[side] = [self.names.index(n) for n in joints if n in self.names]
            lower = list(model.get("lower", [None] * len(joints)))
            upper = list(model.get("upper", [None] * len(joints)))
            self.arm_limits[side] = (lower, upper)
            fingers = settings.get("grippers", {}).get(side, model.get("gripper", {}))
            allowed = set(model.get("gripper", {})) | set(
                self.desc.get("arm_frames", {}).get(side, {}).get("gripper_joints", ())
            )
            self.fingers[side] = {
                k: list(v) for k, v in fingers.items() if k in allowed and k in self.names
            }
            calib = self.desc.get("arm_frames", {}).get(side, {}).get("tcp2ee")
            self.tcp2ee[side] = (
                np.asarray(calib, dtype=np.float64) if calib is not None else np.eye(4, dtype=np.float64)
            )

        self.rgb_keys: list[str] = sorted(
            k for k in keys if re.fullmatch(r"sensor/[^/]+/rgb", k)
        )
        self.camera_channels: dict[str, dict[str, bool]] = {}
        self.calibrated_rgbd_cameras: list[str] = []
        self.image_keys: list[str] = []

        for rgb_key in self.rgb_keys:
            cam = rgb_key.split("/")[1]
            depth_key = f"sensor/{cam}/depth"
            calib_key = f"view/camera/{cam}"
            has_depth = depth_key in keys
            has_calib = calib_key in keys
            self.camera_channels[cam] = {
                "rgb": True,
                "depth": has_depth,
                "calibration": has_calib,
            }
            self.image_keys.append(rgb_key)
            if has_depth:
                self.image_keys.append(depth_key)
            if has_calib:
                self.image_keys.append(calib_key)
            if has_depth and has_calib:
                self.calibrated_rgbd_cameras.append(cam)
        self.image_keys = list(dict.fromkeys(self.image_keys))

    @property
    def depth_localization_available(self) -> bool:
        return bool(self.calibrated_rgbd_cameras)

    @property
    def planner_available(self) -> bool:
        return bool(self.kinematics_available and self.arms)

    def embodiment_summary(self) -> dict[str, Any]:
        return {
            "main_robot": self.robot,
            "embodiment": self.desc.get("embodiment", self.robot),
            "control_dt_s": self.period,
            "control_frequency_hz": round(1.0 / self.period, 3) if self.period else None,
            "arms": self.arms,
            "arm_joint_names": self.arm_joint_names,
            "controllable_grippers": [a for a, f in self.fingers.items() if f],
            "planner_available": self.planner_available,
            "mobile": self.mobile,
            "navigation_available": self.navigation_available,
            "cameras": self.camera_channels,
            "calibrated_rgbd_cameras": self.calibrated_rgbd_cameras,
            "special_sensors": list(self.special),
            "other_robots": sorted(k for k in self.profiles if k != self.robot),
            "robots": self.profiles,
            "action_groups": self.desc.get("action_groups", {}),
            "action_types": self.desc.get("action_types", {}),
        }
