"""Supermarket A* differential-drive navigation (pure ``[vx, 0]`` / ``[0, wz]``) for Fast-RUA."""

from __future__ import annotations

import heapq
import math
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


class OccupancyGrid:
    """Four-connected A* with line-of-sight pruning on RoboRSIBench's occupancy map."""

    def __init__(self, info: dict[str, Any]):
        self.origin = np.asarray(info["origin_m"], dtype=np.float64)
        self.spacing = float(info["resolution_m"])
        self.pose = tuple(float(v) for v in info["base_pose"])
        self.limits = dict(info["velocity_limits"])
        h, w = int(info["shape"][0]), int(info["shape"][1])
        rows = info["cells"]
        self.free = (
            np.frombuffer("".join(rows).encode("ascii"), dtype="S1").reshape(h, w) == b"."
        )

    def cell(self, xy: Any) -> tuple[int, int]:
        x, y = np.floor(
            (np.asarray(xy[:2], dtype=np.float64) - self.origin) / self.spacing
        ).astype(int)
        return int(y), int(x)

    def center(self, cell: tuple[int, int]) -> np.ndarray:
        return (
            self.origin
            + (np.asarray([cell[1], cell[0]], dtype=np.float64) + 0.5) * self.spacing
        )

    def clear(self, cell: tuple[int, int]) -> bool:
        i, j = cell
        return (
            0 <= i < self.free.shape[0]
            and 0 <= j < self.free.shape[1]
            and bool(self.free[i, j])
        )

    def visible(self, start: Any, end: Any) -> bool:
        dist = float(np.linalg.norm(np.subtract(start, end)))
        steps = int(dist / self.spacing * 4.0) + 1
        prev = self.cell(start)
        for point in np.linspace(start, end, steps + 1)[1:]:
            c = self.cell(point)
            if c != prev:
                if not all(self.clear(p) for p in (c, (prev[0], c[1]), (c[0], prev[1]))):
                    return False
                prev = c
        return True

    def waypoint(
        self, target: tuple[float, float], *, direct: bool = False
    ) -> np.ndarray | None:
        start = self.pose[:2]
        source, goal = self.cell(start), self.cell(target)
        if not self.clear(goal):
            return None
        if self.visible(start, target):
            return np.asarray(target, dtype=np.float64)
        if direct:
            return None
        queue: list[tuple[float, int, tuple[int, int]]] = [(0.0, 0, source)]
        cost: dict[tuple[int, int], int] = {source: 0}
        parent: dict[tuple[int, int], tuple[int, int]] = {}
        while queue:
            _, d, cell = heapq.heappop(queue)
            if d != cost[cell]:
                continue
            if cell == goal:
                while cell != source:
                    pt = self.center(cell)
                    if self.visible(start, pt):
                        return pt
                    cell = parent[cell]
                return None
            i, j = cell
            for nxt in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1)):
                if self.clear(nxt) and d + 1 < cost.get(nxt, 10**9):
                    cost[nxt] = d + 1
                    parent[nxt] = cell
                    heapq.heappush(queue, (d + 1 + math.dist(nxt, goal), d + 1, nxt))
        return None


class NavigationMixin:
    """Mixin exposing ``base_pose_is_free``, ``drive``, and ``nav_map`` on mobile embodiments."""

    navigation_available: bool
    env_from_odom: np.ndarray
    odom_from_env: np.ndarray
    period: float | None

    def read(self, keys: list[str], *, ref: str | None = None) -> dict[str, Any]: ...
    def send_action(self, groups: dict[str, Any], count: int) -> dict[str, Any]: ...
    def base_pose_odom(self) -> tuple[float, float, float]: ...

    def _grid(self) -> OccupancyGrid:
        if not self.navigation_available:
            raise PermissionError("Navigation is unavailable for this embodiment")
        return OccupancyGrid(self.read([MAP_KEY])[MAP_KEY])

    def nav_map(self) -> dict[str, Any]:
        if not self.navigation_available:
            raise PermissionError("Navigation is unavailable for this embodiment")
        packet = self.read([MAP_KEY])[MAP_KEY]
        return {
            **{k: v for k, v in packet.items() if k != "image_png"},
            "odom_from_env": self.odom_from_env.tolist(),
        }

    def base_pose_is_free(self, x: float, y: float) -> bool:
        grid = self._grid()
        xy_env = (self.env_from_odom @ np.array([float(x), float(y), 0.0, 1.0]))[:2]
        return grid.clear(grid.cell(xy_env))

    def drive(
        self,
        x: float,
        y: float,
        yaw: float,
        *,
        mode: str = "planned",
        position_tolerance_m: float = 0.05,
        yaw_tolerance_rad: float = 0.08,
        max_steps: int = 300,
    ) -> dict[str, Any]:
        """Navigate mobile base to ``(x, y, yaw)`` in odom via pure single-axis twists."""
        if not self.navigation_available:
            raise PermissionError("Navigation is unavailable for this embodiment")
        direct = mode == "servo"
        gx, gy, gyaw = planar_pose_of(self.env_from_odom @ planar_transform(x, y, yaw))
        steps_used = 0
        stopped = True
        period = float(self.period or (1.0 / 30.0))

        while steps_used < max_steps:
            grid = self._grid()
            bx, by, theta = grid.pose
            at_xy = math.hypot(gx - bx, gy - by) <= position_tolerance_m
            delta = wrap_angle(gyaw - theta)
            if stopped and at_xy and abs(delta) <= yaw_tolerance_rad:
                return {
                    "ok": True,
                    "reached": True,
                    "steps": steps_used,
                    "base_pose_odom": list(self.base_pose_odom()),
                }

            rows: list[list[float]] = []
            if stopped:
                turning = True
                dx = dy = 0.0
                if not at_xy:
                    pt = grid.waypoint((gx, gy), direct=direct)
                    if pt is None:
                        return {
                            "ok": False,
                            "reached": False,
                            "steps": steps_used,
                            "error": "Goal blocked on occupancy map",
                        }
                    dx, dy = float(pt[0] - bx), float(pt[1] - by)
                    delta = wrap_angle(math.atan2(dy, dx) - theta)
                    turning = abs(delta) > 0.045
                amount = delta if turning else math.hypot(dx, dy)
                speed = float(grid.limits["angular_rad_s" if turning else "linear_m_s"])
                amount = float(np.clip(amount, -0.7, 0.7) if turning else min(amount, 0.28))
                n = max(1, math.ceil(abs(amount) / max(speed * period, 1e-6)))
                n = min(n, max_steps - steps_used - 1)
                if n <= 0:
                    break
                vel = float(np.clip(amount / (n * period), -speed, speed))
                rows = [[0.0, vel] if turning else [vel, 0.0]] * n

            stop_rows = min(4, max_steps - steps_used - len(rows))
            rows += [[0.0, 0.0]] * max(1, stop_rows)
            res = self.send_action(
                {"chassis": {"action_type": "twist", "values": rows}}, len(rows)
            )
            steps_used += res["executed_steps"]
            if not res["ok"]:
                return {"ok": False, "reached": False, "steps": steps_used, "error": res.get("error")}
            nav = (res.get("receipt") or {}).get("navigation", {})
            velocity = nav.get("measured_velocity_world", [])
            stopped = (
                nav.get("status") == "executed"
                and len(velocity) == 6
                and math.hypot(velocity[0], velocity[1]) < 0.02
                and abs(velocity[5]) < 0.04
            )

        return {
            "ok": False,
            "reached": False,
            "steps": steps_used,
            "error": "Exceeded max_steps before reaching goal",
        }
