"""Closed-loop differential-drive navigation over RoboRSIBench's public occupancy grid."""

from __future__ import annotations

import heapq
import math
from typing import Any

import numpy as np

from .embodiment import MAP_KEY, planar_pose_of, planar_transform, wrap_angle
from .motion import MotionController


class OccupancyGrid:
    """Four-connected A* with line-of-sight pruning on RoboRSIBench's footprint-inflated map."""

    def __init__(self, info: dict[str, Any]):
        self.origin = np.asarray(info["origin_m"], dtype=np.float64)
        self.spacing = float(info["resolution_m"])
        self.pose = tuple(float(v) for v in info["base_pose"])
        self.limits = dict(info["velocity_limits"])
        h, w = int(info["shape"][0]), int(info["shape"][1])
        rows = info["cells"]
        if len(rows) != h or any(len(row) != w for row in rows):
            raise ValueError("Navigation map shape does not match its cells")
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


class RobotAdapter(MotionController):
    """Complete RoboRSIBench robot backend combining perception, motion, and navigation."""

    def _grid(self) -> OccupancyGrid | None:
        if not self.navigation_available:
            return None
        return OccupancyGrid(self.read([MAP_KEY])[MAP_KEY])

    def base_pose_is_free(self, x: float, y: float) -> dict[str, Any]:
        """Check whether an odom-frame base ``(x, y)`` lies in a traversable map cell."""
        if not self.navigation_available:
            raise PermissionError("Navigation is unavailable for this embodiment")
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("x and y must be finite numbers")
        grid = self._grid()
        assert grid is not None
        xy_env = (self.env_from_odom @ np.array([float(x), float(y), 0.0, 1.0]))[:2]
        free = grid.clear(grid.cell(xy_env))
        return {"x": float(x), "y": float(y), "frame": "odom", "free": free}

    def drive_base(
        self,
        *,
        linear_m_s: float = 0.0,
        angular_rad_s: float = 0.0,
        steps: int = 10,
    ) -> dict[str, Any]:
        """Send a bounded single-axis chassis twist (``vx == 0`` OR ``wz == 0``) + stop verify."""
        if not self.navigation_available:
            raise PermissionError("Navigation is unavailable for this embodiment")
        vx = float(linear_m_s)
        wz = float(angular_rad_s)
        if not (math.isfinite(vx) and math.isfinite(wz)):
            raise ValueError("Velocities must be finite")
        if vx != 0.0 and wz != 0.0:
            raise ValueError(
                "RoboRSIBench chassis twist forbids simultaneous linear and angular motion "
                "(either linear_m_s == 0 or angular_rad_s == 0)"
            )
        if type(steps) is not int or not 1 <= steps <= 120:
            raise ValueError("steps must be an integer in [1, 120]")

        grid = self._grid()
        if grid is not None:
            vx = float(np.clip(vx, -grid.limits["linear_m_s"], grid.limits["linear_m_s"]))
            wz = float(np.clip(wz, -grid.limits["angular_rad_s"], grid.limits["angular_rad_s"]))
        rows = [[vx, wz]] * steps + [[0.0, 0.0]] * 4
        res = self.send_action({"chassis": {"action_type": "twist", "values": rows}}, len(rows))
        nav = (res.get("receipt") or {}).get("navigation", {})
        velocity = nav.get("measured_velocity_world", [])
        stopped = (
            nav.get("status") == "executed"
            and len(velocity) == 6
            and math.hypot(velocity[0], velocity[1]) < 0.02
            and abs(velocity[5]) < 0.04
        )
        return {
            "ok": bool(res["ok"]),
            "executed_steps": res["executed_steps"],
            "stopped_verified": stopped,
            "final_base_pose_odom": list(self.base_pose_odom()),
            "remaining_steps": res.get("remaining_steps"),
            "error": res.get("error"),
        }

    def navigate_to(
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
        """Drive the mobile base to ``(x, y, yaw)`` in odom with verified zero-velocity stop."""
        if not self.navigation_available:
            raise PermissionError("Navigation is unavailable for this embodiment")
        if mode not in ("planned", "servo"):
            raise ValueError("mode must be 'planned' or 'servo'")
        if not all(
            math.isfinite(v) for v in (x, y, yaw, position_tolerance_m, yaw_tolerance_rad)
        ):
            raise ValueError("Navigation parameters must be finite")
        if type(max_steps) is not int or not 1 <= max_steps <= 1200:
            raise ValueError("max_steps must be an integer in [1, 1200]")

        direct = mode == "servo"
        gx, gy, gyaw = planar_pose_of(self.env_from_odom @ planar_transform(x, y, yaw))
        steps_used = 0
        stopped = True
        period = float(self.period or (1.0 / 30.0))

        while steps_used < max_steps:
            grid = self._grid()
            if grid is None:
                return {
                    "ok": False,
                    "reached": False,
                    "executed_steps": steps_used,
                    "error": "navigation.map is unavailable",
                }
            bx, by, theta = grid.pose
            at_xy = math.hypot(gx - bx, gy - by) <= position_tolerance_m
            delta = wrap_angle(gyaw - theta)
            if stopped and at_xy and abs(delta) <= yaw_tolerance_rad:
                return {
                    "ok": True,
                    "reached": True,
                    "executed_steps": steps_used,
                    "stopped_verified": True,
                    "final_base_pose_odom": list(self.base_pose_odom()),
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
                            "executed_steps": steps_used,
                            "stopped_verified": True,
                            "final_base_pose_odom": list(self.base_pose_odom()),
                            "error": "Navigation goal is blocked on the traversability map",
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
                # RoboRSIBench chassis rule: each twist row must have vx == 0 or wz == 0.
                rows = [[0.0, vel] if turning else [vel, 0.0]] * n

            stop_rows = min(4, max_steps - steps_used - len(rows))
            rows += [[0.0, 0.0]] * max(1, stop_rows)
            res = self.send_action(
                {"chassis": {"action_type": "twist", "values": rows}}, len(rows)
            )
            steps_used += res["executed_steps"]
            if not res["ok"]:
                return {
                    "ok": False,
                    "reached": False,
                    "executed_steps": steps_used,
                    "stopped_verified": False,
                    "final_base_pose_odom": list(self.base_pose_odom()),
                    "error": res.get("error"),
                }
            nav = (res.get("receipt") or {}).get("navigation", {})
            velocity = nav.get("measured_velocity_world", [])
            if nav.get("status") != "executed" or len(velocity) != 6:
                return {
                    "ok": False,
                    "reached": False,
                    "executed_steps": steps_used,
                    "stopped_verified": False,
                    "final_base_pose_odom": list(self.base_pose_odom()),
                    "error": "Cannot verify chassis stop from receipt",
                }
            stopped = math.hypot(velocity[0], velocity[1]) < 0.02 and abs(velocity[5]) < 0.04

        return {
            "ok": False,
            "reached": False,
            "executed_steps": steps_used,
            "stopped_verified": stopped,
            "final_base_pose_odom": list(self.base_pose_odom()),
            "error": "Navigation exceeded max_steps before reaching goal",
        }
