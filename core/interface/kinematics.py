"""Read serial arm calibration and convert end-effector targets to joint commands."""

import math
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=32)
def _chain(config, base, tip, names):
    import yaml

    from plugin.tool.planner.curobo_planner.waypoint import KinematicChain

    path = Path(config)
    kin = yaml.safe_load(path.read_text())["robot_cfg"]["kinematics"]
    return KinematicChain.from_urdf(path.parent / kin["urdf_path"], base, tip, names)


def ee_arms(desc):
    groups = {
        g["name"] for g in desc.get("control_groups", ()) if g.get("planner_config")
    }
    return [side for side in desc.get("arms", {}) if f"{side}_arm" in groups]


def _arm_model(desc, side):
    arm = desc["arms"].get(side)
    group = next(
        (g for g in desc["control_groups"] if g["name"] == f"{side}_arm"), None
    )
    if arm is None or not group or not group.get("planner_config"):
        raise ValueError("No serial arm model configured for this arm")
    chain = _chain(
        group["planner_config"],
        arm["base_link"],
        arm["ee_link"],
        tuple(group["joint_names"]),
    )
    bounds = arm.get("gripper_joint_positions")
    if not bounds:
        lo, hi = arm["gripper_scale"]
        bounds = dict.fromkeys(
            arm["gripper_joints"], (max(arm.get("gripper_min", 0), lo), hi)
        )
    return chain, {j: bounds[j] for j in arm["gripper_joints"]}


def _effective_limits(observation, robot, chain, env=0):
    """Intersect URDF joint limits with real PhysX articulation qlimits when published."""
    lower = [float(x) for x in chain.lower]
    upper = [float(x) for x in chain.upper]
    try:
        raw = observation.read(f"robot/{robot}/qlimits", env_ids=(env,))[0]
        qlimits = raw.detach().cpu().tolist() if hasattr(raw, "detach") else list(raw)
    except Exception:
        return lower, upper
    joint_names = observation.metadata["robots"][robot]["joint_names"]
    index_by_name = {name: i for i, name in enumerate(joint_names)}
    for i, name in enumerate(chain.joint_names):
        j = index_by_name.get(name)
        if j is None or j >= len(qlimits):
            continue
        pair = qlimits[j]
        if len(pair) != 2:
            continue
        phys_lo, phys_hi = float(pair[0]), float(pair[1])
        if not (math.isfinite(phys_lo) and math.isfinite(phys_hi) and phys_lo < phys_hi):
            continue
        eff_lo = max(lower[i], phys_lo) if math.isfinite(lower[i]) else phys_lo
        eff_hi = min(upper[i], phys_hi) if math.isfinite(upper[i]) else phys_hi
        if eff_lo < eff_hi:
            lower[i], upper[i] = eff_lo, eff_hi
    return lower, upper


def describe_arm(observation, robot, arm, env):
    desc = observation.metadata["robots"][robot]
    try:
        chain, gripper = _arm_model(desc, arm)
    except (KeyError, OSError, ValueError) as exc:
        return {
            "error": f"Unable to read this arm's kinematic model ({type(exc).__name__})"
        }
    lower, upper = _effective_limits(observation, robot, chain, env=env)
    return {
        "joint_names": chain.joint_names,
        "segments": [
            [origin.tolist(), kind, None if axis is None else axis.tolist(), index]
            for origin, kind, axis, index in chain.segments
        ],
        "lower": [x if math.isfinite(x) else None for x in lower],
        "upper": [x if math.isfinite(x) else None for x in upper],
        "gripper": gripper,
    }


def ee_joint_frame(obs, args):
    """Decode one simultaneous EE frame using only robot calibration and measured state."""
    import numpy as np
    from scipy.spatial.transform import Rotation

    from plugin.tool.planner.curobo_planner.waypoint import KinematicChain

    robot, env, targets = args["robot"], args["env"], args["targets"]
    measured = obs.read(f"robot/{robot}/qpos", env_ids=(env,))[0].tolist()
    desc = obs.metadata["robots"][robot]
    names = desc["joint_names"]
    values, mask, failed = measured.copy(), [False] * len(names), []
    seeds = args.get("seed_joints") or {}
    for side, row in targets.items():
        try:
            chain, gripper = _arm_model(desc, side)
        except (KeyError, OSError, ValueError) as exc:
            raise ValueError(f"Unable to load kinematic calibration for {side} arm") from exc
        lower, upper = _effective_limits(obs, robot, chain, env=env)
        bounded_chain = KinematicChain(chain.segments, chain.joint_names, lower, upper)
        indices = [names.index(name) for name in chain.joint_names]
        base_link = desc["arms"][side]["base_link"]
        base = obs.read(f"robot/{robot}/link/{base_link}/pose", env_ids=(env,))[
            0
        ].tolist()
        to_base = Rotation.from_quat(base[3:]).inv()
        target = np.eye(4)
        target[:3, 3] = to_base.apply(np.subtract(row[:3], base[:3]))
        target[:3, :3] = (to_base * Rotation.from_quat([*row[4:7], row[3]])).as_matrix()
        try:
            seed = seeds[side] if side in seeds else [measured[i] for i in indices]
            joints = bounded_chain.solve(target, seed, tolerance=1e-4)
        except ValueError:
            failed.append(side)
            continue
        for i, joint in zip(indices, joints, strict=True):
            values[i], mask[i] = float(joint), True
        for name, (closed, opened) in gripper.items():
            i = names.index(name)
            values[i], mask[i] = closed + row[7] * (opened - closed), True
    if failed:
        return None, failed
    return {"action_type": "qpos", "values": values, "mask": mask}, []
