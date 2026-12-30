"""Dynamic embodiment introspection and ``primitives/primitives.md`` manual generator."""

from __future__ import annotations

import math
import re
from typing import Any

import numpy as np

MAP_KEY = "sensor/navigation/map"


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
    arr = [float(v) for v in pose7]
    if len(arr) != 7 or not all(math.isfinite(v) for v in arr):
        raise ValueError("Expected finite 7-element pose [x, y, z, qw, qx, qy, qz]")
    mat = np.eye(4, dtype=np.float64)
    mat[:3, :3] = quat_wxyz_to_matrix(arr[3:])
    mat[:3, 3] = arr[:3]
    return mat


def matrix_to_pose7(matrix: np.ndarray) -> list[float]:
    q = matrix_to_quat_wxyz(matrix[:3, :3])
    return [
        float(matrix[0, 3]),
        float(matrix[1, 3]),
        float(matrix[2, 3]),
        float(q[0]),
        float(q[1]),
        float(q[2]),
        float(q[3]),
    ]


def chassis_matrix(frame: dict[str, Any]) -> np.ndarray:
    value = frame.get("view/chassis", {}).get("chassis")
    if not value:
        return np.eye(4, dtype=np.float64)
    return planar_transform(value["x"], value["y"], value["yaw"])


class Embodiment:
    """Introspect granted RoboRSIBench observation keys, kinematics, cameras, and sensors."""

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
        self.navigation_available = bool(
            self.mobile and MAP_KEY in keys and "navigation.map" in self.tools
        )

        self.arms: list[str] = sorted(
            info.get("view/arms", {}).get("robot", {}),
            key=lambda name: (name != "left", name != "right", name),
        )
        self.profiles: dict[str, dict[str, Any]] = {}
        self.state_keys: list[str] = list(self.core)
        if "view/description" in keys:
            self.state_keys.append("view/description")

        all_robots = {self.robot: self.desc, **self.desc.get("other_robots", {})}
        for name, desc in all_robots.items():
            joint_names = list(desc.get("joint_names", ()))
            prefix = "" if name == self.robot else name + "/"
            published = {
                **self.desc.get("action_types", {}),
                **self.desc.get("action_groups", {}),
            }
            groups = [k for k in published if k.rpartition("/")[0] == prefix.rstrip("/")]
            self.profiles[name] = {
                "embodiment": desc.get("embodiment"),
                "joint_names": joint_names,
                "hand_joints": [n for n in joint_names if n.startswith(("rh_", "lh_"))],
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
        self.fingers: dict[str, dict[str, list[float]]] = {}
        self.tcp2ee: dict[str, np.ndarray] = {}

        for side in self.arms:
            model = self.models.get(side, {})
            joints = list(model.get("joint_names", self.groups.get(side + "_arm", ())))
            self.arm_joint_names[side] = joints
            self.arm_indices[side] = [self.names.index(n) for n in joints if n in self.names]
            fingers = model.get("gripper", {})
            allowed = set(fingers) | set(
                self.desc.get("arm_frames", {}).get(side, {}).get("gripper_joints", ())
            )
            self.fingers[side] = {
                k: list(v) for k, v in fingers.items() if k in allowed and k in self.names
            }
            calib = self.desc.get("arm_frames", {}).get(side, {}).get("tcp2ee")
            self.tcp2ee[side] = (
                np.asarray(calib, dtype=np.float64)
                if calib is not None
                else np.eye(4, dtype=np.float64)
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

    def render_primitives_md(self, *, exam: bool) -> str:
        """Render the read-only ``primitives/primitives.md`` interface manual for this embodiment."""
        lines = [
            "# Environment Primitives (RoboRSIBench L1 Interface)",
            "",
            "You have strictly **four** native environment primitives in Playground"
            + (" (**three** in Exam — `reset()` is forbidden in Exam)." if exam else ":"),
            "",
            "- `get_instruction() -> str`: Return the current task instruction.",
            "- `get_observation() -> dict`: Return the latest frame-coherent observation dict.",
            "- `step(action: dict, steps: int = 1) -> tuple[obs, reward, terminated, truncated, info]`: "
            "Execute one native control action for `steps` control ticks.",
        ]
        if not exam:
            lines.append(
                "- `reset(seed_mode: str = 'same') -> tuple[obs, info]`: Settle the current Playground attempt "
                "(returning real `info['settlement']['score']`) and reset the scene."
            )
        lines.extend(
            [
                "",
                "**There is no automatic planner or grasp primitive exposed to you.** "
                "Compute geometry, back-projection, and trajectories in pure Python + `numpy` + `math`. "
                "When an arm target specifies `ee_pose_odom`, native single-frame IK solves it transparently "
                "(leaving that arm unchanged if IK fails).",
                "",
                "## Current Embodiment Surface",
                "",
                f"- **Main robot**: `{self.robot}` (`{self.desc.get('embodiment', self.robot)}`)",
                f"- **Control dt**: `{self.period}` s",
                f"- **Arms**: `{self.arms}`",
            ]
        )
        for arm in self.arms:
            g_note = (
                "normalized scalar gripper `0.0=closed .. 1.0=open` (polarity auto-normalized)"
                if self.fingers.get(arm)
                else "no scalar gripper (use `robots` joint dict)"
            )
            lines.append(f"  - `{arm}` joints `{self.arm_joint_names[arm]}` — {g_note}")
        if self.mobile:
            lines.append(
                "- **Mobile chassis**: `action['chassis'] = [vx, wz]` (m/s, rad/s). "
                "**Strict constraint**: `vx == 0.0` OR `wz == 0.0` (never move and turn simultaneously)."
            )
        other = sorted(r for r in self.profiles if r != self.robot)
        if other:
            lines.append("- **Auxiliary robots (`other_robots`)**:")
            for rname in other:
                lines.append(f"  - `{rname}` joints: `{self.profiles[rname]['joint_names']}`")
        lines.append("- **Cameras (OpenCV optical axes: +X right, +Y down, +Z forward, no sign flips)**:")
        for cam, ch in self.camera_channels.items():
            lines.append(
                f"  - `{cam}`: rgb={ch['rgb']}, depth={ch['depth']}, calibration={ch['calibration']}"
            )
        if self.special:
            lines.append(f"- **Authorized special sensors**: `{self.special}`")

        lines.extend(
            [
                "",
                "## `get_observation()` Schema",
                "",
                "```python",
                "{",
                "  'exam_frame': int,",
                "  'simulation_time_s': float,",
                "  'step_budget': {'used': int, 'limit': int, 'remaining': int},",
                "  'base_pose_odom': [x, y, yaw],",
                "  'arms': {",
                "    '<arm>': {'joints': [...], 'joint_names': [...], 'tcp_pose_odom': [x,y,z,qw,qx,qy,qz], 'gripper': float},",
                "  },",
                "  'robots': {'<robot_name>': {'joint_names': [...], 'qpos': [...]}},",
                "  'cameras': {",
                "    '<cam>': {",
                "      'rgb': np.ndarray(H,W,3, uint8),",
                "      'depth': np.ndarray(H,W, float32),       # if depth authorized",
                "      'intrinsics': np.ndarray(3,3, float64),  # if calibration authorized",
                "      'camera_to_odom': np.ndarray(4,4, float64),",
                "      'camera_axes': 'opencv',",
                "    },",
                "  },",
                "  'navigation_map': {...},  # if mobile navigation.map authorized (includes odom_from_env)",
                "  'sensors': {...},         # authorized special sensors (e.g. sensor/scanner/result)",
                "}",
                "```",
                "",
                "## `step(action, steps=1)` Schema",
                "",
                "```python",
                "action = {",
                "  # Option A: per-arm targets (provide EITHER 'joints' OR 'ee_pose_odom', plus optional 'gripper' in [0,1])",
                "  'arms': {",
                "    '<arm>': {'ee_pose_odom': [x, y, z, qw, qx, qy, qz], 'gripper': 1.0},",
                "    # or: '<arm>': {'joints': [...], 'gripper': 0.0},",
                "  },",
                "  # Option B: direct joint dict for main robot or auxiliary robots (e.g. pipette/dexhand)",
                "  'robots': {'<robot_name>': {'<joint_name>': float}},",
                "  # Option C (mobile base only): pure single-axis twist [vx, 0.0] or [0.0, wz]",
                "  'chassis': [0.2, 0.0],",
                "}",
                "obs, reward, terminated, truncated, info = step(action, steps=5)",
                "```",
            ]
        )
        return "\n".join(lines) + "\n"
