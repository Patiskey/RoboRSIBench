"""Plan-only bridge to the platform planner. No simulator objects cross the socket."""

import hashlib

import numpy as np

from .kinematics import _arm_model, _effective_limits


def _static_cells(stage, roots, env_root, centre, radius, resolution):
    """Voxelize enabled colliders in the arm workspace, including fixed articulation bases."""
    from pxr import Usd, UsdGeom, UsdPhysics

    from ..navigation.geometry import _sample, _triangles

    cache = UsdGeom.XformCache()
    inverse = cache.GetLocalToWorldTransform(env_root).GetInverse()
    cells = set()
    for root in roots:
        fixed = set()
        prims = Usd.PrimRange(root, Usd.TraverseInstanceProxies())
        for prim in prims:
            if prim.IsA(UsdPhysics.FixedJoint):
                joint = UsdPhysics.FixedJoint(prim)
                a, b = joint.GetBody0Rel().GetTargets(), joint.GetBody1Rel().GetTargets()
                if joint.GetJointEnabledAttr().Get() and (not a or not b):
                    fixed.update(a or b)
        it = iter(Usd.PrimRange(root, Usd.TraverseInstanceProxies()))
        for prim in it:
            if (prim.HasAPI(UsdPhysics.RigidBodyAPI) and prim.GetPath() not in fixed
                    and UsdPhysics.RigidBodyAPI(prim).GetRigidBodyEnabledAttr().Get()):
                it.PruneChildren()
                continue
            if not prim.HasAPI(UsdPhysics.CollisionAPI) or not UsdPhysics.CollisionAPI(prim).GetCollisionEnabledAttr().Get():
                continue
            transform = np.asarray(cache.GetLocalToWorldTransform(prim) * inverse)
            if prim.IsA(UsdGeom.Mesh):
                mesh = UsdGeom.Mesh(prim)
                vertices = np.asarray(mesh.GetPointsAttr().Get())
                points = vertices @ transform[:3, :3] + transform[3, :3]
                if np.any(points.min(0) > centre + radius) or np.any(points.max(0) < centre - radius):
                    continue
                triangles = _triangles(mesh.GetFaceVertexCountsAttr().Get(), mesh.GetFaceVertexIndicesAttr().Get())
                if UsdPhysics.MeshCollisionAPI(prim).GetApproximationAttr().Get() == "convexHull":
                    from scipy.spatial import ConvexHull
                    triangles = ConvexHull(points).simplices
            elif prim.IsA(UsdGeom.Boundable):
                from itertools import product

                from scipy.spatial import ConvexHull
                extent = UsdGeom.Boundable(prim).ComputeExtent(Usd.TimeCode.Default())
                corners = np.array(list(product(*zip(*extent))))
                points = corners @ transform[:3, :3] + transform[3, :3]
                triangles = ConvexHull(points).simplices
            else:
                raise ValueError(f"Unsupported static collider {prim.GetTypeName()}")
            verts = points[triangles]
            nearby = ((verts.max(1) >= centre - radius) & (verts.min(1) <= centre + radius)).all(1)
            # Large surfaces (e.g. floors) can span the entire room.
            for batch in np.array_split(triangles[nearby], 1 + int(nearby.sum()) // 256):
                if not len(batch):
                    continue
                samples = _sample(points, batch, resolution * .75)
                samples = samples[(np.abs(samples - centre) <= radius).all(1)]
                cells.update(map(tuple, np.floor(samples / resolution).astype(np.int32)))
    return cells


class StaticScene:
    """Per-session cache, invalidated on reset and when the mobile base leaves a grid cell."""

    def __init__(self, world):
        self.world = world
        self.cache = {}

    def for_arm(self, obs, env, robot, chain, arm):
        from plugin.tool.planner.curobo_planner.protocol import (
            CollisionWorld,
            TargetFrame,
        )
        from roboevolve.utils.pose import Pose

        base = Pose(obs.read(f"robot/{robot}/link/{arm['base_link']}/pose", env_ids=(env,)))
        frame = TargetFrame.from_value(base.inv())
        cell = np.floor(base.p[0].cpu().numpy() / .25).astype(int)
        # Upper bound on reach, plus fingers, collision spheres and cache cell margin.
        reach = sum(np.linalg.norm(origin[:3, 3]) for origin, *_ in chain.segments)
        reach += sum(max(abs(chain.lower[i]), abs(chain.upper[i]))
                     for _, kind, _, i in chain.segments if kind == "prismatic")
        radius = max(1.2, reach + .55)
        stamp = int(obs.read("background/collision/timestamp", env_ids=(env,))[0]) if obs.metadata.get("collision") else None
        key = (tuple(cell), radius, stamp)
        slot = (env, arm["base_link"])
        if slot not in self.cache or self.cache[slot][0] != key:
            stage = self.world.sim.stage
            root = stage.GetPrimAtPath(self.world.scene.env_prim_paths[env])
            manager = self.world.actor_manager
            roots = []
            for cfg in manager.configs():
                actor = manager.get(cfg.name)
                if env in actor.present_env_ids:
                    roots.append(stage.GetPrimAtPath(actor.prim_paths[env]))
            centre = (cell + .5) * .25
            resolution = .02
            if stamp is not None:
                background = obs.read("background/collision/points", env_ids=(env,))[0].cpu().numpy()
                if len(background):
                    resolution = float(obs.read("background/collision/resolution", env_ids=(env,))[0])
            cells = _static_cells(stage, roots, root, centre, radius, resolution)
            if stamp is not None and len(background):
                nearby = background[(np.abs(background - centre) <= radius).all(1)]
                cells.update(map(tuple, np.floor(nearby / resolution).astype(np.int32)))
            indices = np.array(sorted(cells), dtype=np.int32).reshape(-1, 3)
            timestamp = int.from_bytes(hashlib.sha256(indices.tobytes()).digest()[:7], 'big')
            scene = CollisionWorld.from_value(dict(
                id="exam-static", timestamp=timestamp, resolution=resolution,
                points=((indices + .5) * resolution).tolist(), pose=[*frame.position, *frame.quaternion],
            ))
            print(f"Motion planning static scene: env={env} base={arm['base_link']} "
                  f"voxels={len(indices)} resolution={resolution:g}m", flush=True)
            self.cache[slot] = key, scene
        return self.cache[slot][1].with_pose([*frame.position, *frame.quaternion])


def plan_motion(plugins, obs, scene, env, robot, *, targets=None, target_joints=None, start_joints=None):
    """Plan independent arm groups, then pad shorter trajectories with their final target."""
    import torch

    from plugin.tool.planner.common.frames import ee_to_tcp
    from roboevolve.runtime.session import PlanningFailure

    desc = obs.metadata["robots"][robot]
    names = desc["joint_names"]
    qpos = obs.read(f"robot/{robot}/qpos", env_ids=(env,)).clone()
    dt = float(obs.read("world/control_dt", env_ids=(env,))[0])
    arms = targets or target_joints
    models = {}
    for side in arms:
        chain, gripper = _arm_model(desc, side)
        indices = [names.index(n) for n in chain.joint_names]
        lower, upper = _effective_limits(obs, robot, chain, env)
        for vectors in (start_joints, target_joints):
            if vectors and side in vectors and any(not lo <= v <= hi for v, lo, hi in zip(vectors[side], lower, upper, strict=True)):
                return {"code": "INVALID_REQUEST", "error": f"{side} joints outside position limits"}
        if start_joints and side in start_joints:
            qpos[0, indices] = qpos.new_tensor(start_joints[side])
        models[side] = chain, gripper

    plans = []
    for side, (chain, gripper) in models.items():
        arm = desc["arms"][side]
        collision = scene.for_arm(obs, env, robot, chain, arm)
        args = dict(robot_name=robot, env_ids=(env,), groups=(f"{side}_arm",), dt=dt,
                    qpos=qpos, qpos_joint_names=names, collision_world=collision,
                    metadata={"require_collision_world": True})
        if targets:
            pose = targets[side]
            ee = qpos.new_tensor([*pose[:3], *pose[4:7], pose[3]])
            ee[3:] /= torch.linalg.vector_norm(ee[3:])
            args["target_frame"] = ee_to_tcp(ee, arm)
        else:
            args["target_joints"] = qpos.new_tensor([target_joints[side]])
        command, = plugins.invoke("planner.plan", args, obs).results
        if isinstance(command, PlanningFailure):
            failure = command.failures[0]
            status = failure["status"]
            if status in ("backend_error", "closed", "dt_mismatch"):
                raise RuntimeError(failure["error"])
            return {"code": "PLAN_FAILED", "error": f"Planning failed for {side}: {status}"}
        joint = command.groups["joint"]
        values, mask = joint.values[:, 0].clone(), joint.mask[:, 0].clone()
        if targets:
            for name, (closed, opened) in gripper.items():
                i = names.index(name)
                values[:, i] = torch.linspace(qpos[0, i], closed + (opened - closed) * pose[7],
                                              len(values) + 1, device=qpos.device)[1:]
                mask[:, i] = True
        plans.append((values, mask))
    steps = max(len(v) for v, _ in plans)
    values = qpos.expand(steps, -1).clone()
    mask = torch.zeros_like(values, dtype=torch.bool)
    for v, m in plans:
        rows = torch.arange(steps, device=v.device).clamp(max=len(v)-1)
        selected = m[rows]
        if (mask & selected).any():
            raise ValueError("Overlapping arm controls")
        values[selected] = v[rows][selected]
        mask |= selected
    return {"groups": {"joint": {"action_type": "qpos", "values": values.tolist(), "mask": mask.tolist()}},
            "steps": steps, "control_dt_s": dt}
