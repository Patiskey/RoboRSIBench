"""Delegate IK and motion planning to RoboRSIBench. Plans never advance the scene."""

from dataclasses import replace
from functools import wraps

import numpy as np
from cap_harness.api import CapApi
from cap_harness.behavior.adapter import (
    GRIPPER_STEPS,
    TRAJECTORY_MAX_STEPS_PER_WAYPOINT,
    TRAJECTORY_TOLERANCE_RAD,
    BehaviorAdapter,
)
from cap_harness.behavior.planning import OmniGibsonCuroboPlanner
from cap_harness.contracts import (
    ExecutionResult,
    IKResult,
    MotionStrategy,
    PlanResult,
    Pose,
    StepResult,
    SynchronizedPlanResult,
    SynchronizedTrajectory,
    Trajectory,
)
from cap_harness.errors import ApiError, ErrorCode
from cap_harness.geometry import matrix_to_pose
from cap_harness.registry import BEHAVIOR_PUBLIC_TOOL_NAMES, ToolRegistry

from .bridge import providers

HOST_ERRORS = (RuntimeError, OSError, ValueError, TypeError, KeyError, IndexError)


ROBOT_TOOLS = ("robot.get_state", "robot.move_joints")


class Registry(ToolRegistry):
    def _validate_public_name(self, name):
        if name not in ROBOT_TOOLS:
            super()._validate_public_name(name)

    def register(self, function=None, *, name=None, **kwargs):
        # Six-axis arms need the upstream six-axis shape tag, but the tools are BEHAVIOR's.
        if name and name.startswith("yam_real."):
            name = "behavior." + name.split(".", 1)[1]
        return super().register(function, name=name, **kwargs)


class PlatformApi(CapApi):
    @wraps(CapApi.get_observation)
    def get_observation(self, camera_names=None):
        if camera_names is None or not self._adapter.special:
            return super().get_observation(camera_names)
        # CapApi rebuilds a plain Observation when filtering cameras. Preserve
        # the sensor snapshot while applying the same camera selection checks.
        obs = super().get_observation()
        names = (camera_names,) if isinstance(camera_names, str) else tuple(camera_names)
        if not names or any(name not in obs.cameras for name in names):
            raise ValueError("camera_names must name cameras present in the observation")
        return type(obs)(
            {name: obs.cameras[name] for name in names},
            obs.robot_state, obs.task_context, obs.timestamp_s, obs._readings,
        )

    def _planning_scene(self, **kwargs):
        # The host owns the static collision scene. No client collision world is accepted.
        return None

    def _planning_scene_request(self, arm, **kwargs):
        return None

    @wraps(CapApi.plan_motion)
    def plan_motion(
        self,
        goal,
        start_joints=None,
        *,
        arm="primary",
        strategy=None,
        target_point_cloud=None,
    ):
        if (
            isinstance(strategy, MotionStrategy)
            and strategy.trajectory_planner == "interpolation"
        ):
            # Even an explicit interpolation request must go through the platform planner.
            strategy = replace(strategy, trajectory_planner="curobo")
        result = super().plan_motion(
            goal,
            start_joints,
            arm=arm,
            strategy=strategy,
            target_point_cloud=target_point_cloud,
        )
        # Integrated plans are rebound to the public *measured* start by CapApi.
        # An explicit platform start, however, must be reached before execution.
        if result.ok and start_joints is not None:
            traj = result.trajectory
            start = self._state_with_arm_joints(
                traj.expected_start, traj.arm, np.asarray(start_joints)
            )
            result = replace(result, trajectory=replace(traj, expected_start=start))
        return result


def registry_for(adapter):
    sam, grasp = providers(adapter.bridge)
    planner = Planner(adapter)
    api = PlatformApi(
        adapter,
        segmentation_provider=sam,
        grasp_providers={"contact-graspnet": grasp},
        ik_providers={"curobo": planner},
        trajectory_planning_providers={"curobo": planner},
        integrated_pose_planning_providers={"curobo-integrated": planner},
        default_camera="head"
        if "head" in adapter.cameras
        else next(iter(adapter.cameras), "head"),
        default_motion_strategy=MotionStrategy("curobo", "curobo", "curobo-integrated"),
    )
    registry = api.register_tools(
        Registry(public_extension_allowlist=BEHAVIOR_PUBLIC_TOOL_NAMES)
    )

    for name in ROBOT_TOOLS:
        registry.register(
            getattr(adapter, name.split(".")[1]),
            name=name,
            layer="extension",
            capability="native",
            public=True,
        )
    return registry


def failure(code, message, steps=0, **details):
    return ExecutionResult(False, steps, error=ApiError(code, message, details=details))


class Planner:
    def __init__(self, adapter):
        self.adapter = adapter

    def target(self, pose, arm, opening):
        a = self.adapter
        ee = matrix_to_pose(
            a.env_from_odom @ pose.as_matrix() @ a.tcp2ee[arm], frame="env"
        )
        return [*ee.position.tolist(), *ee.quaternion_wxyz.tolist(), float(opening)]

    def solve_ik(self, target_pose, robot_state, *, arm):
        a = self.adapter
        side = a.native[arm]
        identity = {"arm": arm, "embodiment": a.embodiment}
        error = OmniGibsonCuroboPlanner._validate(robot_state, target_pose, arm)
        if error is not None:
            return IKResult(False, **identity, error=error)
        target = self.target(target_pose, arm, robot_state.gripper_positions[arm])
        try:
            answer = a.bridge.call(
                a.api.robot.plan_ee(
                    {side: target},
                    seed_joints={side: robot_state.joint_positions[arm].tolist()},
                )
            ).result
            if answer.get("ik_failed_arms"):
                raise ValueError("IK failed")
            joint = answer["joint"]
            if not np.asarray(joint["mask"])[a.indices[arm]].all():
                raise ValueError("IK returned incomplete joint targets")
            return IKResult(
                True,
                np.asarray(joint["values"])[a.indices[arm]],
                **identity,
                diagnostics={"provider": "robot.plan_ee", "collision_aware": False},
            )
        except HOST_ERRORS as exc:
            return IKResult(
                False,
                **identity,
                error=ApiError(
                    ErrorCode.IK_FAILED,
                    "IK failed",
                    details={
                        "provider": "robot.plan_ee",
                        "reply": getattr(exc, "reply", {}),
                        "cause": str(exc),
                    },
                ),
            )

    def plan_to_joints(
        self, robot_state, target_joints, *, arm, gripper_position, **kwargs
    ):
        return self.plan(
            robot_state, {arm: target_joints}, {arm: gripper_position}, False
        )

    def plan_to_pose(
        self, robot_state, target_pose, *, arm, gripper_position, **kwargs
    ):
        return self.plan(
            robot_state, {arm: target_pose}, {arm: gripper_position}, False
        )

    def plan_synchronized_motion(
        self, robot_state, targets, *, gripper_positions, **kwargs
    ):
        if any(not isinstance(t, Pose) for t in targets.values()):
            return SynchronizedPlanResult(
                False,
                error=ApiError(
                    ErrorCode.UNSUPPORTED, "synchronized planning requires pose targets"
                ),
            )
        return self.plan(robot_state, targets, gripper_positions, True)

    def plan(self, state, targets, openings, sync):
        a = self.adapter
        result_type = SynchronizedPlanResult if sync else PlanResult
        poses = isinstance(next(iter(targets.values())), Pose)
        if poses and any(t.frame != state.base_frame for t in targets.values()):
            return result_type(
                False,
                error=ApiError(
                    ErrorCode.INVALID_REQUEST,
                    "target pose and robot state frames do not match",
                ),
            )
        kwargs = {
            "start_joints": {
                a.native[k]: state.joint_positions[k].tolist() for k in targets
            }
        }
        if poses:
            kwargs["targets"] = {
                a.native[k]: self.target(t, k, openings[k]) for k, t in targets.items()
            }
        else:
            kwargs["target_joints"] = {
                a.native[k]: t.tolist() for k, t in targets.items()
            }
        try:
            reply = a.bridge.call(a.api.robot.plan_motion(**kwargs)).result
            group = reply["groups"]["joint"]
            values, mask = np.asarray(group["values"]), np.asarray(group["mask"])
            if (
                group["action_type"] != "qpos"
                or values.shape != (reply["steps"], len(a.names))
                or mask.shape != values.shape
                or mask.dtype != bool
                or not np.isclose(reply["control_dt_s"], a.period)
            ):
                raise ValueError("Invalid platform joint trajectory")
            positions, names, grippers = {}, {}, {}
            selected = set()
            for arm in targets:
                indices = a.indices[arm]
                if not mask[:, indices].all():
                    raise ValueError("Incomplete platform arm trajectory")
                selected.update(indices)
                positions[arm] = values[:, indices]
                names[arm] = state.joint_names[arm]
                ratios = []
                for finger, (closed, opened) in a.fingers[arm].items():
                    i = a.names.index(finger)
                    if mask[:, i].all() and closed != opened:
                        selected.add(i)
                        ratios.append((values[:, i] - closed) / (opened - closed))
                if ratios:
                    grippers[arm] = np.clip(np.mean(ratios, axis=0), 0, 1)
            if set(np.where(mask.any(axis=0))[0]) != selected:
                raise ValueError("Unexpected platform trajectory mask")
            common = {
                "expected_start": state,
                "planner": "robot.plan_motion",
                "collision_aware": True,
                "dt_s": reply["control_dt_s"],
                "embodiment": a.embodiment,
            }
            if sync:
                trajectory = SynchronizedTrajectory(
                    positions,
                    joint_names=names,
                    gripper_positions=grippers or None,
                    **common,
                )
            else:
                arm = next(iter(targets))
                trajectory = Trajectory(
                    positions[arm],
                    joint_names=names[arm],
                    arm=arm,
                    gripper_positions=grippers.get(arm),
                    **common,
                )
            return result_type(
                True,
                trajectory,
                diagnostics={
                    "provider": "robot.plan_motion",
                    "waypoints": reply["steps"],
                    "collision_scope": "static",
                },
            )
        except HOST_ERRORS as exc:
            return result_type(
                False,
                error=ApiError(
                    ErrorCode.PLANNING_FAILED,
                    "planning failed",
                    details={
                        "provider": "robot.plan_motion",
                        "reply": getattr(exc, "reply", {}),
                        "cause": str(exc),
                    },
                ),
            )


class Control:
    def send(self, groups, count):
        if self.blocked or self.bridge.terminal or self.bridge.seconds <= 0:
            return failure(ErrorCode.TRUNCATED, "No further actions allowed")
        budget = self.read(["exam/step_budget"])["exam/step_budget"]
        if count > budget["remaining"]:
            return failure(
                ErrorCode.TRUNCATED,
                "Insufficient remaining action steps",
                requested=count,
                remaining=budget["remaining"],
            )
        try:
            response = self.bridge.call(
                self.api.action(groups=groups, steps=count, capture_ref=True)
            )
            receipt = dict(response.result)
            receipt.setdefault("request_id", response.id)
        except HOST_ERRORS as exc:
            receipt = dict(getattr(exc, "reply", {}))
            receipt.setdefault("error", str(exc))
            receipt.setdefault(
                "request_id", getattr(getattr(exc, "response", None), "id", None)
            )
        self.receipts.append(receipt)
        ok = (
            receipt.get("execution_state") == "executed"
            and receipt.get("executed_steps") == count
            and receipt.get("end_frame") is not None
            and not any(
                receipt.get(k)
                for k in (
                    "error",
                    "code",
                    "interrupted",
                    "rejected",
                    "auto_reset",
                    "ik_failed_arms",
                )
            )
        )
        if not ok:
            self.blocked = True
            if receipt.get("request_id"):
                try:
                    status = self.bridge.call(
                        self.api.request.status(receipt["request_id"])
                    ).result
                    receipt["lookup"] = status
                    if status.get("receipt"):
                        for key, value in status["receipt"].items():
                            if receipt.get(key) is None:
                                receipt[key] = value
                except HOST_ERRORS as exc:
                    receipt["lookup_error"] = str(exc)
        steps = receipt.get("executed_steps") or receipt.get("confirmed_steps") or 0
        final = None
        try:
            self.last = self.read(
                self.state_keys + self.image_keys + self.special,
                ref=receipt.get("observation_ref"),
            )
            if (
                self.cameras
                and self.dimension in (6, 7)
                and all(
                    "gripper" in self.last["view/arms"]["robot"][side]
                    for side in self.native.values()
                )
                and self.prefix + "qvel" in self.last
            ):
                final = self.observation(self.last)
            if self.last.get("exam/frame") != receipt.get("end_frame"):
                ok = False
                receipt["frame_mismatch"] = self.last.get("exam/frame")
        except HOST_ERRORS as exc:
            ok = False
            receipt["observation_error"] = str(exc)
        if not ok:
            self.blocked = True
            return ExecutionResult(
                False,
                steps,
                final_observation=final,
                truncated=receipt.get("code") == "STEP_LIMIT",
                diagnostics={"receipt": receipt},
                error=ApiError(
                    ErrorCode.EXECUTION_FAILED,
                    receipt.get("error")
                    or "Action receipt or end frame could not be verified",
                    details={"receipt": receipt},
                ),
            )
        return ExecutionResult(
            True, steps, final_observation=final, diagnostics={"receipt": receipt}
        )

    def joint(self, positions, grippers, count, torso=None):
        values = np.zeros((count, len(self.names)))
        mask = np.zeros_like(values, dtype=bool)
        for arm, q in positions.items():
            if arm not in self.indices:
                return failure(ErrorCode.NOT_FOUND, f"unknown arm {arm!r}")
            values[:, self.indices[arm]] = q
            mask[:, self.indices[arm]] = True
        for arm, width in grippers.items():
            if arm not in self.native:
                return failure(ErrorCode.NOT_FOUND, f"unknown arm {arm!r}")
            if not self.fingers[arm]:
                return failure(
                    ErrorCode.UNSUPPORTED, f"No gripper calibration for {arm!r}"
                )
            for name, (closed, opened) in self.fingers[arm].items():
                index = self.names.index(name)
                values[:, index] = closed + (opened - closed) * np.asarray(width)
                mask[:, index] = True
        if torso is not None:
            values[:, self.torso], mask[:, self.torso] = torso, True
        return self.send(
            {
                "joint": {
                    "action_type": "qpos",
                    "values": values.tolist(),
                    "mask": mask.tolist(),
                }
            },
            count,
        )

    def step(self, action):
        unknown = set(action.arms) - set(self.native)
        if unknown:
            return StepResult(
                False,
                error=ApiError(
                    ErrorCode.NOT_FOUND, f"unknown BEHAVIOR arms: {sorted(unknown)}"
                ),
            )
        if not self.cameras:
            return StepResult(
                False,
                error=ApiError(ErrorCode.UNSUPPORTED, "No calibrated RGB-D camera"),
            )
        executed = self.joint(
            {arm: c.target for arm, c in action.arms.items()},
            {
                arm: c.gripper_position
                for arm, c in action.arms.items()
                if c.gripper_position is not None
            },
            1,
        )
        return StepResult(
            executed.ok,
            executed.final_observation,
            truncated=executed.truncated,
            error=executed.error,
            diagnostics=executed.diagnostics,
        )

    def set_gripper(self, position, *, arm="primary"):
        return self.joint({}, {arm: position}, GRIPPER_STEPS)

    def set_grippers(self, positions):
        return self.joint({}, positions, 1)

    close_gripper = BehaviorAdapter.close_gripper

    def execute_trajectory(self, trajectory):
        if not np.isclose(trajectory.dt_s, self.period, atol=1e-9, rtol=0):
            raise ValueError(
                "trajectory dt_s must equal the BEHAVIOR control period (1/30 s)"
                if np.isclose(self.period, 1 / 30)
                else "trajectory dt_s must equal the published control period"
            )
        state = self.get_robot_state()
        if isinstance(trajectory, Trajectory):
            positions = {trajectory.arm: trajectory.joint_positions}
            names = {trajectory.arm: trajectory.joint_names}
            grips = (
                {}
                if trajectory.gripper_positions is None
                else {trajectory.arm: trajectory.gripper_positions}
            )
        else:
            positions, names = trajectory.joint_positions, trajectory.joint_names
            grips = trajectory.gripper_positions or {}
            if set(positions) != set(self.native):
                raise ValueError("synchronized trajectory must name every BEHAVIOR arm")
        if not set(positions).issubset(self.native):
            raise ValueError("trajectory contains an unavailable arm")
        stale = BehaviorAdapter._stale_trajectory_result(trajectory, state)
        if stale is not None:
            return stale
        for arm, name in names.items():
            if tuple(name) != tuple(state.joint_names[arm]):
                raise ValueError(f"trajectory joint_names do not match arm {arm!r}")
        count = len(next(iter(positions.values())))
        result = self.joint(positions, grips, count)
        total = result.steps_executed
        for extra in range(TRAJECTORY_MAX_STEPS_PER_WAYPOINT):
            if not result.ok:
                return replace(result, steps_executed=total)
            actual = self.state(self.last)
            errors = {
                a: float(np.max(np.abs(actual.joint_positions[a] - q[-1])))
                for a, q in positions.items()
            }
            details = {"joint_error_rad": errors, "torso_error_rad": 0.0}
            if max(errors.values()) <= TRAJECTORY_TOLERANCE_RAD:
                return ExecutionResult(
                    True,
                    total,
                    final_observation=result.final_observation,
                    final_errors=errors,
                    diagnostics={**details, "torso_planned": False},
                )
            if extra + 1 < TRAJECTORY_MAX_STEPS_PER_WAYPOINT:
                result = self.joint(
                    {a: q[-1] for a, q in positions.items()},
                    {a: g[-1] for a, g in grips.items()},
                    1,
                )
                total += result.steps_executed
        return ExecutionResult(
            False,
            total,
            final_observation=result.final_observation,
            final_errors=errors,
            error=ApiError(
                ErrorCode.TIMEOUT,
                "final trajectory waypoint did not converge",
                details=details,
            ),
        )
