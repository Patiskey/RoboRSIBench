"""Per-embodiment configuration over the currently granted robot descriptions."""

from __future__ import annotations

import re

import numpy as np
from cap_harness.contracts import ExecutionResult
from cap_harness.errors import ApiError, ErrorCode


MAP_KEY = "sensor/navigation/map"


class Embodiment:
    def configure(self, keys, info):
        self.desc = info.get("view/description", {})
        self.tools = info.get("exam/tools", [])
        self.seed = info.get("exam/seed")
        self.period = self.desc.get("control_dt_s")
        self.names = self.desc.get("joint_names", [])
        self.models = info.get("view/kinematics", {}).get("models", {})
        self.mobile = "view/chassis" in info
        members = sorted(
            info.get("view/arms", {}).get("robot", {}),
            key=lambda name: (name != "left", name != "right", name),
        )
        options = (
            (getattr(self.api, "policy_config", {}) or {})
            .get("params", {})
            .get("embodiments", {})
        )

        def profile(desc):
            return {**options.get("*", {}), **options.get(desc.get("embodiment"), {})}

        settings = profile(self.desc)
        self.navigation_available = bool(
            self.mobile
            and MAP_KEY in keys
            and "navigation.map" in self.tools
            and settings.get("navigation", True)
        )
        self.native = {}
        for alias in ("primary", "secondary"):
            if alias in settings:
                side = settings[alias]
                if side is not None:
                    if side not in members:
                        raise ValueError(f"Unpublished or duplicate arm {side!r}")
                    members.remove(side)
                    self.native[alias] = side
        for alias in ("primary", "secondary"):
            if alias not in settings and members:
                self.native[alias] = members.pop(0)
        self.profiles = {}
        self.state_keys = list(self.core)
        if "view/description" in keys:
            self.state_keys.append("view/description")
        for name, desc in {
            self.robot: self.desc,
            **self.desc.get("other_robots", {}),
        }.items():
            cfg = profile(desc)
            names = desc.get("joint_names", [])
            prefix = "" if name == self.robot else name + "/"
            published = {
                **self.desc.get("action_types", {}),
                **self.desc.get("action_groups", {}),
            }
            groups = [
                k for k in published if k.rpartition("/")[0] == prefix.rstrip("/")
            ]
            hand = cfg.get(
                "hand_joints", [n for n in names if n.startswith(("rh_", "lh_"))]
            )
            if not set(hand) <= set(names):
                raise ValueError(f"Unpublished hand joints for {name}")
            self.profiles[name] = {
                "embodiment": desc.get("embodiment"),
                "joint_names": names,
                "hand_joints": hand,
                "action_groups": groups,
            }
            self.state_keys.extend(
                k
                for k in sorted(keys)
                if k.startswith(f"robot/{name}/")
                and (
                    k.rsplit("/", 1)[-1] in ("qpos", "qvel", "target_qpos")
                    or "/link/" in k
                    and k.endswith("/pose")
                )
            )
        self.state_keys = list(dict.fromkeys(self.state_keys))
        self.indices, self.tcp2ee, self.fingers = {}, {}, {}
        self.groups = {
            g["name"]: g.get("joint_names", [])
            for g in self.desc.get("control_groups", [])
        }
        for arm, side in self.native.items():
            model = self.models.get(side, {})
            override = settings.get("arm_groups", {}).get(side)
            joints = (
                self.groups[override]
                if override
                else model.get("joint_names", self.groups.get(side + "_arm", []))
            )
            if model.get("joint_names") and list(joints) != list(model["joint_names"]):
                raise ValueError(
                    "Control group order differs from published kinematics"
                )
            self.indices[arm] = [self.names.index(n) for n in joints]
            fingers = settings.get("grippers", {}).get(side, model.get("gripper", {}))
            allowed = set(model.get("gripper", {})) | set(
                self.desc.get("arm_frames", {}).get(side, {}).get("gripper_joints", [])
            )
            if not set(fingers) <= allowed.intersection(self.names):
                raise ValueError("Unpublished gripper joint")
            self.fingers[arm] = fingers
            calibration = self.desc.get("arm_frames", {}).get(side, {}).get("tcp2ee")
            self.tcp2ee[arm] = (
                np.asarray(calibration) if calibration is not None else np.eye(4)
            )
        dimensions = {len(indices) for indices in self.indices.values()}
        self.dimension = next(iter(dimensions)) if len(dimensions) == 1 else None
        self.embodiment = "yam_real" if self.dimension == 6 else "behavior"
        torso = self.groups.get("torso", self.groups.get("trunk", []))
        if "torso_group" in settings:
            torso = self.groups[settings["torso_group"]]
        self.torso = [self.names.index(n) for n in torso]
        # Configuration may narrow the native hand, never reclassify ordinary actuators.
        reserved = set(torso)
        for model in self.models.values():
            reserved.update(model.get("joint_names", ()))
            reserved.update(model.get("gripper", ()))
        for side, frame in self.desc.get("arm_frames", {}).items():
            reserved.update(frame.get("gripper_joints", ()))
            reserved.update(self.groups.get(side + "_arm", ()))
        for indices in self.indices.values():
            reserved.update(self.names[i] for i in indices)
        main = self.profiles[self.robot]
        main["hand_joints"] = [n for n in main["hand_joints"] if n not in reserved]
        self._reset_trunk = (
            self.vector(info, "qpos")[self.torso] if self.torso else None
        )
        self.rgb_keys = sorted(
            key for key in keys if re.fullmatch(r"sensor/[^/]+/rgb", key)
        )
        self.channels = {
            k.split("/")[1]: {
                "depth": k.removesuffix("rgb") + "depth" in keys,
                "calibration": "view/camera/" + k.split("/")[1] in keys,
            }
            for k in self.rgb_keys
        }
        self.aliases = {
            v: k for k, v in settings.get("cameras", {}).items() if v in self.channels
        }
        self.cameras = {}
        self.image_keys = []
        for key in sorted(keys):
            if not key.startswith("view/camera/"):
                continue
            name = key.split("/")[-1]
            pair = [f"sensor/{name}/{k}" for k in ("rgb", "depth")]
            if keys.issuperset(pair):
                alias = name.removesuffix("_camera")
                alias = {"left": "left_wrist", "right": "right_wrist"}.get(alias, alias)
                alias = self.aliases.get(name, alias)
                self.cameras[alias if alias not in self.cameras else name] = name
                self.image_keys += [key, *pair]

    def get_state(self) -> dict:
        """Return a single frame of granted state. Each robot has independent joint order."""
        frame = self.read(self.state_keys)
        robots = {}
        for name, profile in self.profiles.items():
            row = dict(profile)
            for field, label in (
                ("qpos", "joint_positions"),
                ("qvel", "joint_velocities"),
                ("target_qpos", "target_joint_positions"),
            ):
                key = f"robot/{name}/{field}"
                if key in frame:
                    row[label] = frame[key][0].tolist()
            auxiliary = (
                frame.get("view/description", {}).get("other_robots", {}).get(name, {})
            )
            if "qpos" in auxiliary:
                row.setdefault("joint_positions", auxiliary["qpos"])
            robots[name] = row
        return {
            **frame,
            "robots": robots,
            "main_robot": self.robot,
            "navigation_available": self.navigation_available,
        }

    def move_joints(
        self, targets: dict[str, dict[str, float]], *, steps: int = 1
    ) -> ExecutionResult:
        """Move auxiliary robots, dexterous fingers or several robots in one frame."""
        if "action" not in self.tools:
            return ExecutionResult(
                False, 0, error=ApiError(ErrorCode.UNSUPPORTED, "action is unavailable")
            )
        groups = {}
        try:
            if type(steps) is not int or steps < 1:
                raise ValueError("steps must be a positive integer")
            if not isinstance(targets, dict) or not targets:
                raise ValueError("Expected non-empty robot targets")
            for name, joints in targets.items():
                if (
                    name not in self.profiles
                    or not isinstance(joints, dict)
                    or not joints
                ):
                    raise ValueError(
                        "Expected a known robot and non-empty joint targets"
                    )
                profile = self.profiles[name]
                names = profile["joint_names"]
                group = "joint" if name == self.robot else name + "/joint"
                width = self.desc.get("action_types", {}).get(group, {}).get("qpos")
                if group not in profile["action_groups"] or width != len(names):
                    raise ValueError(f"No matching qpos group for {name!r}")
                if not joints.keys() <= set(names):
                    raise ValueError(f"Unknown joint for {name!r}")
                if (
                    name == self.robot
                    and len(targets) == 1
                    and not joints.keys() <= set(profile["hand_joints"])
                ):
                    raise ValueError(
                        "Use ASPIRE primitives for the main robot. Only dexterous fingers may move independently"
                    )
                values = [0.0] * width
                mask = [False] * width
                for joint, value in joints.items():
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float, np.integer, np.floating))
                        or not np.isfinite(float(value))
                    ):
                        raise ValueError(f"Expected a finite position for {joint!r}")
                    i = names.index(joint)
                    values[i], mask[i] = float(value), True
                groups[group] = {"action_type": "qpos", "values": values, "mask": mask}
        except (TypeError, ValueError, OverflowError) as exc:
            return ExecutionResult(
                False, 0, error=ApiError(ErrorCode.INVALID_REQUEST, str(exc))
            )
        return self.send(groups, steps)
