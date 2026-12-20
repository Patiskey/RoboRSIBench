"""Static USD sampling adapted from RobotAgentBench, revision fa207f52, Apache-2.0.

Traversal uses RoboEvolve's per-environment static actor roots and env-local frame.
The private floor is built once at world setup. Only revealed cells reach the PNG.
"""
from dataclasses import dataclass

import numpy as np


def chassis_radius(root, mobile):
    """Radius of chassis and running gear about the commanded base frame, in metres."""
    from pxr import Usd, UsdGeom, UsdPhysics

    base = mobile["base_link"]
    defaults = {
        "footprint": ("base_link", "left_wheel_link", "right_wheel_link",
                      *(f"{side}_{part}_link" for side in ("fl", "fr", "rl", "rr")
                        for part in ("wheel", "castor"))),
        "chassis_base_link": ("chassis_base_link", "left_wheel_link", "right_wheel_link",
                              *(f"{side}_caster_wheel{suffix}_link"
                                for side in ("front_right", "front_left", "back")
                                for suffix in ("", "_base"))),
    }
    links = mobile.get("navigation", {}).get("footprint_links", defaults.get(base, (base,)))
    bodies = {p.GetName(): p for p in Usd.PrimRange(root, Usd.TraverseInstanceProxies())
              if p.HasAPI(UsdPhysics.RigidBodyAPI)}
    missing = {base, *links}.difference(bodies)
    if missing:
        raise ValueError(f"Chassis footprint links missing in {root.GetPath()}: {sorted(missing)}")
    cache = UsdGeom.XformCache()
    inverse = cache.GetLocalToWorldTransform(bodies[base]).GetInverse()
    radius = 0.
    for name in links:
        body = bodies[name]
        iterator = iter(Usd.PrimRange(body, Usd.TraverseInstanceProxies()))
        for prim in iterator:
            if prim != body and prim.HasAPI(UsdPhysics.RigidBodyAPI):
                iterator.PruneChildren()
                continue
            if not prim.IsA(UsdGeom.Mesh):
                continue
            image = UsdGeom.Imageable(prim)
            if image.ComputePurpose() not in ("default", "render") or image.ComputeVisibility() == "invisible":
                continue
            points = UsdGeom.Mesh(prim).GetPointsAttr().Get()
            if points:
                transform = np.asarray(cache.GetLocalToWorldTransform(prim) * inverse)
                xy = np.asarray(points) @ transform[:3, :2] + transform[3, :2]
                radius = max(radius, float(np.linalg.norm(xy, axis=1).max()))
    if not radius:
        raise ValueError(f"No visible chassis mesh on footprint links {links}")
    return radius


def _matrix(m):
    return np.array([[m[i][j] for j in range(4)] for i in range(4)], dtype=float).T


def _triangles(counts, indices):
    counts = np.asarray(counts, dtype=np.int64)
    indices = np.asarray(indices, dtype=np.int64)
    if len(counts) == 0:
        return np.zeros((0, 3), dtype=np.int64)
    if (counts == 3).all():
        return indices.reshape(-1, 3)
    starts = np.concatenate([[0], np.cumsum(counts)[:-1]])
    tris = []
    for n in np.unique(counts):
        if n < 3:
            continue
        s = starts[counts == n]
        for k in range(1, n - 1):
            tris.append(np.stack([indices[s], indices[s + k], indices[s + k + 1]], axis=1))
    return np.concatenate(tris) if tris else np.zeros((0, 3), dtype=np.int64)


def _sample(points, tris, step):
    """Points covering every triangle with spacing <= step (vertices, plus interior samples for large ones)."""
    a, b, c = points[tris[:, 0]], points[tris[:, 1]], points[tris[:, 2]]
    edge = np.maximum.reduce([np.linalg.norm(b - a, axis=1), np.linalg.norm(c - b, axis=1),
                              np.linalg.norm(a - c, axis=1)])
    out = [points[np.unique(tris)]]
    large = edge > step
    if large.any():
        a, b, c, edge = a[large], b[large], c[large], edge[large]
        divisions = np.minimum(np.ceil(edge / step).astype(int), 2000)
        for n in np.unique(divisions):
            sel = divisions == n
            i, j = np.meshgrid(np.arange(n + 1), np.arange(n + 1), indexing='ij')
            keep = i + j <= n
            u, v = i[keep] / n, j[keep] / n
            w = 1 - u - v
            pts = (a[sel][:, None, :] * w[None, :, None] + b[sel][:, None, :] * u[None, :, None]
                   + c[sel][:, None, :] * v[None, :, None])
            out.append(pts.reshape(-1, 3))
    return np.concatenate(out)


def _surfaces(root, env_root, cache, bbox, env_inverse, step=0.02, z_max=2.2):
    from pxr import Usd, UsdGeom, UsdPhysics

    iterator = iter(Usd.PrimRange(root, Usd.TraverseInstanceProxies(Usd.PrimDefaultPredicate)))
    for prim in iterator:
        if prim.HasAPI(UsdPhysics.RigidBodyAPI):
            iterator.PruneChildren()
            continue
        if not prim.IsA(UsdGeom.Gprim):
            continue
        image = UsdGeom.Imageable(prim)
        if image.ComputeVisibility() == UsdGeom.Tokens.invisible:
            continue
        if image.ComputePurpose() not in (UsdGeom.Tokens.default_, UsdGeom.Tokens.render):
            continue
        if prim.IsA(UsdGeom.Mesh):
            mesh = UsdGeom.Mesh(prim)
            pts = mesh.GetPointsAttr().Get()
            counts = mesh.GetFaceVertexCountsAttr().Get()
            indices = mesh.GetFaceVertexIndicesAttr().Get()
            if not pts or not counts:
                continue
            world = _matrix(cache.GetLocalToWorldTransform(prim) * env_inverse)
            points = np.asarray(pts, dtype=float) @ world[:3, :3].T + world[:3, 3]
            tris = _triangles(counts, indices)
            tris = tris[(tris < len(points)).all(axis=1)]
            if len(tris) == 0:
                continue
            z = points[tris][:, :, 2]
            tris = tris[z.min(axis=1) < z_max]
            if len(tris):
                yield _sample(points, tris, step)
        else:  # analytic shapes: sample the faces of the world-aligned bound
            box = bbox.ComputeRelativeBound(prim, env_root).ComputeAlignedRange()
            if box.IsEmpty():
                continue
            lo, hi = np.array(box.GetMin()), np.array(box.GetMax())
            if lo[2] >= z_max or not np.isfinite(lo).all() or not np.isfinite(hi).all():
                continue
            n = np.maximum(np.ceil((hi - lo) / step).astype(int), 1)
            n = np.minimum(n, 600)
            gx, gy = np.linspace(lo[0], hi[0], n[0] + 1), np.linspace(lo[1], hi[1], n[1] + 1)
            x, y = np.meshgrid(gx, gy)
            for z in (lo[2], hi[2]):
                yield np.stack([x.ravel(), y.ravel(), np.full(x.size, z)], axis=1)


@dataclass(frozen=True)
class StaticFloor:
    origin: tuple
    resolution: float
    obstacle: np.ndarray
    height: np.ndarray

    @classmethod
    def from_points(cls, chunks, resolution=0.04):
        chunks = [points[points[:, 2] < 2.2] for points in chunks if len(points)]
        chunks = [points for points in chunks if len(points)]
        if not chunks:
            return None
        low = np.min([p[:, :2].min(axis=0) for p in chunks], axis=0) - .3
        high = np.max([p[:, :2].max(axis=0) for p in chunks], axis=0) + .3
        cols, rows = np.ceil((high - low) / resolution).astype(int)
        height = np.full((rows, cols), -1., dtype=np.float32)
        obstacle = np.zeros((rows, cols), dtype=bool)
        for points in chunks:
            x, y = ((points[:, :2] - low) / resolution).astype(int).T
            z = points[:, 2]
            np.maximum.at(height, (y, x), z.astype(np.float32))
            body = (z > .04) & (z < 1.30)
            obstacle[y[body], x[body]] = True
        return cls(tuple(low.tolist()), resolution, obstacle, height)


def scene_maps(world, robot_name):
    from isaaclab.sim.utils.stage import get_current_stage
    from pxr import Usd, UsdGeom

    stage = get_current_stage()
    cache = UsdGeom.XformCache()
    bbox = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
    actors = [world.actor_manager.get(cfg.name) for cfg in world.actor_manager.configs()
              if cfg.actor_type in ("prim", "static")]
    robot = world.robot_manager.get(robot_name)
    mobile = robot.cfg.metadata.get("mobile_base")
    if not mobile:
        return {}
    maps = {}
    for env, path in enumerate(world.scene.env_prim_paths):
        env_root = stage.GetPrimAtPath(path)
        inverse = cache.GetLocalToWorldTransform(env_root).GetInverse()
        chunks = (points for actor in actors if env in actor.present_env_ids
                  for points in _surfaces(stage.GetPrimAtPath(actor.prim_paths[env]),
                                          env_root, cache, bbox, inverse))
        floor = StaticFloor.from_points(chunks)
        if floor is not None:
            root = stage.GetPrimAtPath(robot.prim_paths[env])
            maps[env] = floor, chassis_radius(root, mobile)
    return maps
