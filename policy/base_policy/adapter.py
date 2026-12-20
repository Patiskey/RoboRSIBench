"""Policy-side Cartesian decisions. The exam socket receives native Action targets."""

import asyncio
import math

from .prompts import policy_templates


def _finite(values, n):
    return (
        isinstance(values, list)
        and len(values) == n
        and all(type(x) in (float, int) and math.isfinite(x) for x in values)
    )


def _transform(pose):
    import numpy as np
    from scipy.spatial.transform import Rotation

    transform = np.eye(4)
    transform[:3, :3] = Rotation.from_quat([*pose[4:], pose[3]]).as_matrix()
    transform[:3, 3] = pose[:3]
    return transform


def plan_qpos(model, observation, arm, pose, opening):
    import numpy as np

    from plugin.tool.planner.curobo_planner.waypoint import KinematicChain

    names = observation["joint_names"]
    indices = [names.index(joint) for joint in model["joint_names"]]
    qpos = list(observation["qpos"])
    segments = [
        (np.asarray(origin), kind, None if axis is None else np.asarray(axis), i)
        for origin, kind, axis, i in model["segments"]
    ]
    chain = KinematicChain(
        segments,
        model["joint_names"],
        [v if v is not None else -np.inf for v in model["lower"]],
        [v if v is not None else np.inf for v in model["upper"]],
    )
    base = _transform(observation["robot"][arm]["base_pose"])
    target = np.linalg.solve(base, _transform(pose))
    joints = chain.solve(target, [qpos[i] for i in indices], tolerance=1e-4)
    mask = [False] * len(qpos)
    for i, value in zip(indices, joints):
        qpos[i], mask[i] = float(value), True
    for name, (lo, hi) in model["gripper"].items():
        i = names.index(name)
        qpos[i], mask[i] = lo + opening * (hi - lo), True
    return {"qpos": qpos, "valid_mask": mask}


class CartesianAdapter:
    def decision_view(self, observation):
        """Advertise local helpers only when the underlying Action tool is available."""
        tools = list(observation["tools"])
        if "action" not in tools:
            return observation
        help_text = []
        if (
            observation.get("robot")
            and (any(name.endswith("_ee") for name in observation.get("action_groups", {}))
                 or ("qpos" in observation and "joint_names" in observation
                     and observation.get("kinematics_available", True)))
        ):
            tools.append("move_ee")
            help_text.append(policy_templates()["move_ee"])
        for name in ("navigation.map", "navigation.velocity"):
            if name in tools:
                help_text.append(policy_templates()[name])
        prompts = observation["prompts"]
        return {
            **observation,
            "tools": tools,
            "prompts": {**prompts, "system": " ".join([prompts["system"], *help_text])},
        }

    def __init__(self, interface):
        self.interface = interface
        self.models = {}

    async def translate(self, tool, args, observation):
        if tool != "move_ee":
            return tool, args
        if "action" not in observation["tools"]:
            raise ValueError("Action is unavailable")
        arm, pose, opening = args.get("arm"), args.get("pose"), args.get("gripper")
        if (
            not isinstance(arm, str)
            or arm not in observation["robot"]
            or not _finite(pose, 7)
            or not math.hypot(*pose[3:])
        ):
            raise ValueError("Expected a known arm and a finite xyz+wxyz EE pose")
        if type(opening) not in (int, float) or not 0 <= opening <= 1:
            raise ValueError("Expected a gripper opening in [0, 1]")
        target = await self.plan_arm(observation, arm, pose, opening)
        if "steps" in args:
            target["steps"] = args["steps"]
        return "action", target

    async def plan_arm(self, observation, arm, pose, opening):
        """Return native qpos arguments. Custom planners can override this method."""
        group = f"{arm}_ee"
        if group in observation.get("action_groups", {}):
            return {"groups": {group: {"action_type": "pose", "values": [*pose, opening]}}}
        if arm not in self.models:
            self.models[arm], _ = await self.interface.call(
                "robot.kinematics",
                {"arm": arm},
            )
        return await asyncio.to_thread(
            plan_qpos, self.models[arm], observation, arm, pose, opening
        )
