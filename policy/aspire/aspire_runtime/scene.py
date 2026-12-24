"""Read only granted, frame-coherent data. All public Cartesian tool poses are TCP in odom."""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from functools import wraps
from pathlib import Path
from types import MappingProxyType

import numpy as np
from cap_harness.behavior.adapter import BehaviorAdapter, _planar_pose_of, _planar_transform
from cap_harness.contracts import (
    CameraObservation,
    Observation,
    Pose,
    RobotState,
    TaskContext,
)
from cap_harness.geometry import invert_transform, matrix_to_pose

from .embodiment import MAP_KEY, Embodiment


def transform(pose):
    return Pose(pose[:3], pose[3:], "env").as_matrix()


def chassis(data):
    value = data.get("view/chassis", {}).get("chassis")
    return (
        _planar_transform(value["x"], value["y"], value["yaw"]) if value else np.eye(4)
    )


class _SensorObservation(Observation):
    """A snapshot of the extra task sensors captured with this observation."""

    __slots__ = ("_readings",)

    def __init__(self, cameras, robot_state, task_context, timestamp_s, readings):
        super().__init__(cameras, robot_state, task_context, timestamp_s)
        object.__setattr__(self, "_readings", MappingProxyType(readings))

    def read(self, path: str) -> object:
        """Return this frame's sensor value without another host request."""
        value = self._readings[path]
        if path == MAP_KEY:
            return deepcopy(value)
        return value.tolist()


class Scene(Embodiment):
    def __init__(self, bridge, task, language):
        self.bridge, self.api = bridge, bridge.api
        self.task, self.language = task, language
        keys = set(self.api.policy_available_keys)
        self.robot = self.api.robot_name
        self.prefix = f"robot/{self.robot}/"
        references = [language]
        for name in ("instruction", "sensors", "environments"):
            path = Path.cwd() / "prompts" / f"{name}.md"
            if path.is_file():
                references.append(path.read_text(encoding="utf-8"))
        paths = re.findall(
            r"(?<![\w/])sensor/[\w.-]+/[\w./-]+(?<!\.)", "\n".join(references)
        )
        channels = {
            "rgb",
            "raw_rgb",
            "depth",
            "intrinsic_matrices",
            "pos_w",
            "quat_w_world",
        }
        self.special = sorted(
            k for k in keys.intersection(paths) if k != MAP_KEY and k.rsplit("/", 1)[1] not in channels
        )
        core = [
            "view/arms",
            "view/chassis",
            "exam/frame",
            "exam/simulation_time_s",
            "exam/step_budget",
            self.prefix + "qpos",
            self.prefix + "qvel",
        ]
        self.core = [key for key in core if key in keys]
        info = self.read(
            self.core
            + [
                key
                for key in (
                    "view/description",
                    "view/kinematics",
                    "exam/seed",
                    "exam/tools",
                )
                if key in keys
            ]
        )
        self.env_from_odom = chassis(info)
        self.odom_from_env = invert_transform(self.env_from_odom)
        self.configure(keys, info)
        if self.navigation_available:
            self.special.append(MAP_KEY)
        self.last = info
        self.receipts = []
        self.blocked = False

    def read(self, keys, ref=None):
        if not keys:
            raise RuntimeError("No authorized observation keys")
        return self.bridge.call(
            self.api.read(list(dict.fromkeys(keys)), ref=ref)
        ).result

    def resolve_arm(self, arm):
        return next((a for a, side in self.native.items() if side == arm), arm)

    def vector(self, frame, field):
        if self.prefix + field not in frame:
            raise RuntimeError(f"No authorized {field} for {self.robot}")
        return np.asarray(frame[self.prefix + field][0], dtype=float)

    def state(self, frame):
        if self.dimension not in (6, 7):
            raise RuntimeError("No compatible six- or seven-joint arm model")
        q, v = self.vector(frame, "qpos"), self.vector(frame, "qvel")
        poses, grippers = {}, {}
        for arm, side in self.native.items():
            measured = frame["view/arms"]["robot"][side]
            ee = self.odom_from_env @ transform(measured["pose"])
            poses[arm] = matrix_to_pose(
                ee @ invert_transform(self.tcp2ee[arm]), frame="odom"
            )
            if "gripper" not in measured:
                raise RuntimeError(f"No measured gripper for {side!r}")
            grippers[arm] = float(np.clip(measured["gripper"], 0, 1))
        return RobotState(
            {a: q[i] for a, i in self.indices.items()},
            {a: v[i] for a, i in self.indices.items()},
            poses,
            grippers,
            "odom",
            {a: tuple(self.names[j] for j in i) for a, i in self.indices.items()},
            frame.get("exam/simulation_time_s"),
            self.embodiment,
        )

    def get_robot_state(self) -> RobotState:
        return self.state(self.read(self.core))

    def base_pose_odom(self):
        if not self.mobile:
            return (0.0, 0.0, 0.0)
        return _planar_pose_of(
            self.odom_from_env @ chassis(self.read(["view/chassis"]))
        )

    def context(self, frame):
        meta = dict(self.get_task_metadata())
        budget = frame["exam/step_budget"]
        meta.update(
            episode_max_steps=budget["limit"],
            episode_steps_used=budget["used"],
            episode_steps_remaining=budget["remaining"],
        )
        return TaskContext(self.task, 0, self.task, self.language, "behavior", meta)

    def get_task_context(self) -> TaskContext:
        return self.context(self.read(["exam/step_budget"]))

    def map_reading(self, frame):
        packet = frame[MAP_KEY]
        return {
            **{k: v for k, v in packet.items() if k != "image_png"},
            "odom_from_env": self.odom_from_env.tolist(),
        }

    def observation(self, frame):
        cameras = {}
        stamp = frame.get("exam/simulation_time_s")
        for alias, name in self.cameras.items():
            calib = frame[f"view/camera/{name}"]
            optical = np.eye(4)
            optical[:3, :3] = calib["optical_rotation_env"]
            optical[:3, 3] = calib["optical_position_env"]
            depth = frame[f"sensor/{name}/depth"][0]
            if depth.ndim == 3:
                depth = depth[..., 0]
            cameras[alias] = CameraObservation(
                frame[f"sensor/{name}/rgb"][0, ..., :3],
                np.where(np.isfinite(depth) & (depth > 0), depth, 0),
                calib["intrinsics"],
                f"camera/{alias}",
                matrix_to_pose(self.odom_from_env @ optical, frame="odom"),
                stamp,
            )
        state, context = self.state(frame), self.context(frame)
        if self.special:
            readings = {
                k: self.map_reading(frame) if k == MAP_KEY else np.array(frame[k][0], copy=True)
                for k in self.special
            }
            return _SensorObservation(cameras, state, context, stamp, readings)
        return Observation(cameras, state, context, stamp)

    def get_observation(self) -> Observation:
        if not self.cameras:
            raise RuntimeError("No calibrated RGB-D camera")
        return self.observation(self.read(self.core + self.image_keys + self.special))

    @wraps(BehaviorAdapter.get_task_metadata)
    def get_task_metadata(self) -> Mapping[str, object]:
        return MappingProxyType(
            {
                "activity_name": self.task,
                "arms": tuple(self.native),
                "camera_names": tuple(self.cameras),
                "family": "behavior",
                "instance_mode": self.api.phase,
                "language": self.language,
                "robots": (self.robot,),
                "scene_model": "",
                "suite_name": self.task,
                "support_prompt": "",
                "target_prompt": "",
                "task_id": 0,
                "task_name": self.task,
                "task_ref": f"{self.task}:0",
                "instance_id": self.seed,
            }
        )

    @wraps(BehaviorAdapter.get_controller_metadata)
    def get_controller_metadata(self) -> Mapping[str, object]:
        data = self.read(self.core)
        lower, upper = [None] * len(self.names), [None] * len(self.names)
        bases = {}
        for arm, side in self.native.items():
            model = self.models.get(side, {})
            for i, lo, hi in zip(
                self.indices[arm], model.get("lower", []), model.get("upper", [])
            ):
                lower[i], upper[i] = lo, hi
            for name, bounds in self.fingers[arm].items():
                i = self.names.index(name)
                lower[i], upper[i] = sorted(bounds)
            value = data["view/arms"]["robot"][side].get("base_pose")
            if value is not None:
                bases[arm] = matrix_to_pose(
                    self.odom_from_env @ transform(value), frame="odom"
                )
        return MappingProxyType(
            {
                "action_dimension": len(self.names),
                "action_lower_bounds": tuple(lower),
                "action_upper_bounds": tuple(upper),
                "arm_names": tuple(self.native),
                "base_frame": "odom",
                "base_pose": _planar_pose_of(self.odom_from_env @ chassis(data)),
                "camera_names": tuple(self.cameras),
                "control_frequency_hz": 1 / self.period if self.period else None,
                "control_period_s": self.period,
                "controller": "qpos",
                "controllable_gripper_arms": tuple(
                    a for a, v in self.fingers.items() if v
                ),
                "gripper_semantics": {
                    "normalized": "0=closed, 1=open",
                    "native": "published gripper endpoints",
                },
                "supported_action_modes": ("joint_position",),
                "torso_positions": tuple(self.vector(data, "qpos")[self.torso])
                if self.torso
                else (),
                "torso_lower_bounds": tuple(lower[i] for i in self.torso),
                "torso_upper_bounds": tuple(upper[i] for i in self.torso),
                "arm_base_poses": bases,
                "native_arms": self.native.copy(),
                "camera_sources": self.cameras.copy(),
                "robot_name": self.robot,
                "embodiment": self.desc.get("embodiment", self.robot),
                "contract_shape_tag": self.embodiment
                if self.dimension in (6, 7)
                else None,
                "camera_channels": self.channels,
                "navigation_available": self.navigation_available,
                "action_groups": self.desc.get("action_groups", {}),
                "action_types": self.desc.get("action_types", {}),
                "robots": self.profiles,
                "other_robots": self.desc.get("other_robots", {}),
                "unmapped_joint_names": tuple(
                    n
                    for i, n in enumerate(self.names)
                    if i not in self.torso
                    and not any(i in indices for indices in self.indices.values())
                    and not any(n in fingers for fingers in self.fingers.values())
                ),
                "arm_frames": self.desc.get("arm_frames", {}),
                "env_from_odom": self.env_from_odom.tolist(),
            }
        )
