"""Closed-loop differential drive on the public, already footprint-inflated map."""

from __future__ import annotations

import heapq
import math
from collections.abc import Sequence
from functools import wraps
from types import SimpleNamespace

import numpy as np
from cap_harness.behavior.adapter import (
    BehaviorAdapter,
    _BaseDrive,
    _planar_pose_of,
    _planar_transform,
    _wrap_angle,
)
from cap_harness.behavior.codec import BehaviorActionCodec
from cap_harness.contracts import ExecutionResult
from cap_harness.errors import ApiError, ErrorCode

from .embodiment import MAP_KEY
from .motion import Control, failure
from .scene import Scene


class Grid:
    def __init__(self, info):
        self.origin = np.asarray(info["origin_m"])
        self.spacing = info["resolution_m"]
        self.pose = info["base_pose"]
        self.limits = info["velocity_limits"]
        h, w = info["shape"]
        # Rows run from low to high env Y. Only explicitly free cells are traversable.
        rows = info["cells"]
        if len(rows) != h or any(len(row) != w for row in rows):
            raise ValueError("Navigation map shape does not match its cells")
        self.free = np.frombuffer("".join(rows).encode("ascii"), dtype="S1").reshape(h, w) == b"."

    def cell(self, xy):
        x, y = np.floor((np.asarray(xy[:2]) - self.origin) / self.spacing).astype(int)
        return int(y), int(x)

    def center(self, cell):
        return self.origin + (np.asarray(cell[::-1]) + 0.5) * self.spacing

    def clear(self, cell):
        i, j = cell
        return (
            0 <= i < self.free.shape[0]
            and 0 <= j < self.free.shape[1]
            and bool(self.free[cell])
        )

    def visible(self, start, end):
        steps = int(np.linalg.norm(np.subtract(start, end)) / self.spacing * 4) + 1
        prev = self.cell(start)
        for point in np.linspace(start, end, steps + 1)[1:]:
            cell = self.cell(point)
            if cell != prev:
                if not all(
                    self.clear(p)
                    for p in (cell, (prev[0], cell[1]), (cell[0], prev[1]))
                ):
                    return False
                prev = cell
        return True

    def waypoint(self, target, direct=False):
        start = self.pose[:2]
        source, goal = self.cell(start), self.cell(target)
        if not self.clear(goal):
            return None
        if self.visible(start, target):
            return target
        if direct:
            return None
        # Four-connected A*, then take the furthest visible point on the path.
        queue = [(0, 0, source)]
        cost, parent = {source: 0}, {}
        while queue:
            _, distance, cell = heapq.heappop(queue)
            if distance != cost[cell]:
                continue
            if cell == goal:
                while cell != source:
                    point = self.center(cell)
                    if self.visible(start, point):
                        return point
                    cell = parent[cell]
                return None
            i, j = cell
            for nxt in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1)):
                if self.clear(nxt) and distance + 1 < cost.get(nxt, math.inf):
                    cost[nxt], parent[nxt] = distance + 1, cell
                    heapq.heappush(
                        queue, (distance + 1 + math.dist(nxt, goal), distance + 1, nxt)
                    )
        return None


class Adapter(Control, Scene):
    # Use upstream validation, diagnostics, tolerance checks and odom geometry verbatim.
    get_base_pose = BehaviorAdapter.get_base_pose
    navigate_to_pose = BehaviorAdapter.navigate_to_pose
    _motion_report = BehaviorAdapter._motion_report
    _base_errors = BehaviorAdapter._base_errors
    plan_standoff_pose = staticmethod(BehaviorAdapter.plan_standoff_pose)
    plan_approach_pose = BehaviorAdapter.plan_approach_pose
    reset_torso = BehaviorAdapter.reset_torso

    @wraps(BehaviorAdapter.move_torso)
    def move_torso(
        self, target: Sequence[float], *, tolerance: float = 0.01, max_steps: int = 300
    ) -> ExecutionResult:
        try:
            codec = BehaviorActionCodec(
                SimpleNamespace(trunk=np.asarray(self.torso, dtype=int))
            )
            q = codec.apply_trunk(self.vector(self.last, "qpos"), target)
            values = q[self.torso]
        except (TypeError, ValueError) as exc:
            return failure(ErrorCode.INVALID_REQUEST, str(exc))
        if tolerance <= 0 or max_steps <= 0:
            return failure(
                ErrorCode.INVALID_REQUEST, "tolerance and max_steps must be positive"
            )
        if not self.torso:
            return failure(ErrorCode.UNSUPPORTED, "No controllable torso joints")
        for i in range(int(max_steps)):
            result = self.joint({}, {}, 1, torso=values)
            if not result.ok:
                return ExecutionResult(
                    False,
                    i + result.steps_executed,
                    error=result.error,
                    final_observation=result.final_observation,
                    truncated=result.truncated,
                )
            error = float(
                np.max(abs(self.vector(self.last, "qpos")[self.torso] - values))
            )
            if error <= tolerance:
                return ExecutionResult(
                    True,
                    i + 1,
                    final_observation=result.final_observation,
                    final_errors={"torso_rad": error},
                )
        return ExecutionResult(
            False,
            int(max_steps),
            final_observation=result.final_observation,
            error=ApiError(
                ErrorCode.TIMEOUT,
                "torso did not converge",
                details={"torso_rad": error},
            ),
            final_errors={"torso_rad": error},
        )

    def grid(self):
        if not self.navigation_available:
            return None
        return Grid(self.read([MAP_KEY])[MAP_KEY])

    @wraps(BehaviorAdapter.base_pose_is_free)
    def base_pose_is_free(self, x: float, y: float) -> bool:
        grid = self.grid()
        if grid is None or not np.isfinite([x, y]).all():
            return False
        xy = (self.env_from_odom @ [x, y, 0, 1])[:2]
        return grid.clear(grid.cell(xy))

    def _drive_planned(self, goal, tolerance_m, tolerance_rad, max_steps):
        return self.drive(goal, tolerance_m, tolerance_rad, max_steps, direct=False)

    def _servo_base(self, goal, tolerance_m, tolerance_rad, max_steps):
        return self.drive(goal, tolerance_m, tolerance_rad, max_steps, direct=True)

    def drive(self, goal, tolerance_m, tolerance_rad, max_steps, direct):
        x, y, yaw = _planar_pose_of(self.env_from_odom @ _planar_transform(*goal))
        steps, final, stopped = 0, None, True
        while steps < max_steps:
            grid = self.grid()
            if grid is None:
                return _BaseDrive(
                    False,
                    steps,
                    final,
                    ApiError(ErrorCode.UNSUPPORTED, "navigation.map is unavailable"),
                )
            bx, by, theta = grid.pose
            at_xy = math.hypot(x - bx, y - by) <= tolerance_m
            delta = _wrap_angle(yaw - theta)
            if stopped and at_xy and abs(delta) <= tolerance_rad:
                break
            rows = []
            if stopped:
                turning = True
                if not at_xy:
                    point = grid.waypoint((x, y), direct)
                    if point is None:
                        return _BaseDrive(
                            False,
                            steps,
                            final,
                            ApiError(
                                ErrorCode.PLANNING_FAILED,
                                "navigation goal is not traversable for the base footprint "
                                "(scene traversability map); choose another goal",
                                details={"route": "goal_blocked"},
                            ),
                            diagnostics={"route": "goal_blocked"},
                        )
                    dx, dy = point[0] - bx, point[1] - by
                    delta = _wrap_angle(math.atan2(dy, dx) - theta)
                    turning = abs(delta) > 0.045
                amount = delta if turning else math.hypot(dx, dy)
                speed = grid.limits["angular_rad_s" if turning else "linear_m_s"]
                amount = float(
                    np.clip(amount, -0.7, 0.7) if turning else min(amount, 0.28)
                )
                n = max(1, math.ceil(abs(amount) / (speed * self.period)))
                n = min(n, max_steps - steps - 1)
                if n <= 0:
                    break
                v = float(np.clip(amount / (n * self.period), -speed, speed))
                rows = [[0.0, v] if turning else [v, 0.0]] * n
            # Include the stop in the same stream. No model turn with a live velocity target.
            rows += [[0.0, 0.0]] * min(4, max_steps - steps - len(rows))
            result = self.send(
                {"chassis": {"action_type": "twist", "values": rows}}, len(rows)
            )
            steps += result.steps_executed
            final = result.final_observation
            if not result.ok:
                return _BaseDrive(
                    False, steps, final, result.error, truncated=result.truncated
                )
            nav = self.receipts[-1].get("navigation", {})
            velocity = nav.get("measured_velocity_world", [])
            if nav.get("status") != "executed" or len(velocity) != 6:
                return _BaseDrive(
                    False,
                    steps,
                    final,
                    ApiError(ErrorCode.CONTROLLER_FAILED, "Cannot verify chassis stop"),
                )
            stopped = math.hypot(*velocity[:2]) < 0.02 and abs(velocity[5]) < 0.04
        if not stopped:
            return _BaseDrive(
                False, steps, final, ApiError(ErrorCode.TIMEOUT, "Base did not stop")
            )
        return _BaseDrive(True, steps, final)
