---
name: robot-interface
description: RoboRSIBench multi-embodiment tools, frames, units, limits, measured motion, grippers, cameras, navigation, and failure handling. Read before composing any robot action or writing robot code.
---

# RoboRSIBench robot interface

This interface adapts RAX to any RoboRSIBench embodiment discovered dynamically at
handshake (for example, mobile bimanual Aloha-Agilex in Supermarket, stationary
bimanual Aloha-Agilex in Kitchen, and UR5e with an optional auxiliary dexterous
hand/pipette robot in Lab). Every physical action goes solely through the MCP tools
below (or identically through `ctx.call(...)` inside compiled controllers and skills).
Tools whose underlying capability is absent for the current embodiment or phase are
automatically omitted from the tool list.

## Frames and units

- Robot frame `odom`: anchored at the robot's initial chassis pose at the start of the
  current attempt (`+x` forward, `+y` left, `+z` up; stationary robots coincide with
  `env`). Units: metres, radians; quaternion order `[w, x, y, z]`.
- End effector / tool point `TCP`: every end-effector pose reported by `robot_status` /
  `robot_observe` and accepted by `robot_plan_ee` / `robot_plan_motion` is the arm's
  `TCP` pose in `odom`. The runtime applies `tcp2ee` and `env_from_odom` internally.
- Mobile base motion moves the robot inside `odom`, so 3D object coordinates previously
  measured in `odom` remain valid after driving the base; camera poses `T_odom_opt` are
  recomputed on every fresh `robot_observe`.
- Special sensor `sensor/navigation/map` uses `env` metres (`origin_m`, `resolution_m`);
  its packet includes `odom_from_env` so any `env` waypoint `[x, y, 0, 1]` can be
  transformed cleanly into `odom` before calling `robot_base_is_free` or
  `robot_base_navigate`.
- Reference heights: never assume fixed table or shelf heights across scenes; measure
  support surfaces from calibrated RGB-D frames or read `environments.md`.

## Tools by level

| Level | Tool | Use it for | Consumes steps |
|---|---|---|---|
| Sense | `robot_status` | Embodiment summary, joint names/limits, TCP poses in `odom`, step budget | no |
| | `robot_observe` | Frame-coherent RGB, depth (uint16 mm PNG), OpenCV calibration, state, special sensors; saves full-res files to `frames/<frame_id>/` | no |
| | `robot_pixel_to_position` | Back-project full-resolution pixels `(u, v)` from a saved `frame_id` into `odom` `[x, y, z]` (hidden if no calibrated RGB-D) | no |
| | `robot_read_sensor` | Read cached authorized special sensors (e.g. `sensor/scanner/result`, `sensor/navigation/map`) | no |
| | `vlm_generate` | Host-metered multimodal VLM perception over saved `{frame_id, camera}` or inline images | no |
| Plan / dry run | `robot_plan_ee` | Single-frame IK check in `odom` for one arm | no |
| | `robot_plan_motion` | Static collision-aware trajectory plan returning `motion_plan_id` (`targets` or `target_joints`) | no |
| Task space | `robot_execute_plan` | Execute a cached `motion_plan_id` after verifying zero start-joint drift and checking end-frame convergence | yes |
| Joint space | `robot_step_joints` | Direct `qpos` joint stepping (no collision planning) for main arm micro-approaches or auxiliary robots (`other_robots`) | yes |
| Gripper | `robot_set_gripper` | Normalized gripper opening in `[0.0=closed, 1.0=open]` | yes |
| Base | `robot_base_is_free` | Check whether an `odom` `(x, y)` base coordinate is free on the occupancy grid | no |
| | `robot_base_navigate` | Closed-loop A* (`planned`) or line-of-sight (`servo`) base navigation with verified zero-velocity stop | yes |
| Always allowed | `robot_hold` | Hold current measured joints (and zero chassis twist if mobile) to settle dynamics | yes |

Choose the highest level that expresses the intent: plan free-space arm moves with
`robot_plan_motion` + `robot_execute_plan` (collision-aware against static geometry),
use `robot_step_joints` for short final contact insertions or auxiliary robots/hands,
and use `robot_base_navigate` for all chassis motion.

## Which tool for which motion (measured)

| Motion | Tool and arguments | Precision / check | Step cost | Avoid when |
|---|---|---|---|---|
| Free-space arm transit | `robot_plan_motion` -> `robot_execute_plan` | Converges within `0.02 rad` (+ up to 12 settle steps) | Planned steps | Inside tight object contact where static planner rejects clearance |
| Final contact / descent / aux hand | `robot_step_joints` | Direct measured `qpos` readback | Exact `steps` arg | Long unverified sweeps through obstacles |
| Gripper open / close | `robot_set_gripper(arm, opening, steps=15)` | Measured gripper scalar in `[0, 1]` | `steps` (default 15) | Embodiments whose hand lacks scalar gripper calibration (use `robot_step_joints`) |
| Mobile base move | `robot_base_navigate(x, y, yaw, mode="planned"\|"servo")` | Default `0.05 m`, `0.08 rad` + verified stop | Up to `max_steps` | Target cell is occupied (`robot_base_is_free` returns `false`) |

All chassis twists obey RoboRSIBench's hardware rule: every frame commands either pure
translation `[vx, 0]` or pure rotation `[0, wz]`, followed by explicit `[0, 0]` stop
frames verified via `measured_velocity_world`.

## Neutral pose and recovery

- Record the initial `qpos` from the first `robot_status` call as a known-safe posture
  for retracting arms before mobile base travel.
- Before driving a mobile base, tuck extended arms away from shelves/obstacles using
  `robot_plan_motion` (`target_joints`) and confirm clearance with `robot_observe`.

## Gripper

- Normalized opening `0.0` is fully closed and `1.0` is fully open on standard parallel
  grippers. For dexterous hands or auxiliary pipettes listed under `other_robots` /
  `hand_joints`, command the named joints directly with `robot_step_joints`.
- Always confirm a grasp visually (`robot_observe` after lifting 3-5 cm) and via
  measured gripper opening rather than assuming a close command succeeded.

## Cameras and calibration

- Inspect `robot_status()["embodiment"]["cameras"]` for exact camera names, depth
  availability, and calibration status on the current scene.
- Every `robot_observe` saves full-resolution RGB (`<cam>.png`), lossless depth in
  uint16 millimetres (`<cam>_depth.png`, `0` = invalid), and `meta.json` (intrinsics
  `K` and `T_odom_opt`) under `FRAMES_DIR/<frame_id>/`.
- **OpenCV optical convention**: `T_odom_opt` uses `+X` right, `+Y` down, `+Z` forward
  (no `-Y/-Z` sign flip). `robot_pixel_to_position` expects **full-resolution** pixel
  coordinates `(u, v)`. If you read a pixel from an inline preview image, divide by
  `attachments[i].preview_scale` first!

## Limits the backend enforces

| Limit | Rule | Behavior |
|---|---|---|
| Action step budget | Shared `exam/step_budget` (`remaining` steps) | Rejected if `steps > remaining`; `STEP_LIMIT` freezes the scene |
| Start-joint drift | `0.08 rad` max delta between `plan_motion` and `execute_plan` | Refused before moving; replan from current state |
| Chassis twist | Pure `[vx, 0]` or `[0, wz]` per control frame | Enforced automatically inside `robot_base_navigate` |
| Static collision scope | `robot_plan_motion` checks static world geometry only | Moving/grasped objects are your responsibility — keep clearance and check images |

A refusal is a wall, not a fault: inspect the returned error and measured state, adjust
the target or posture, and never blindly resend an identical failing command.

## Safety and terminal rules

- Motion is always armed while the episode is running and halts immediately when
  `STEP_LIMIT`, `WALL_LIMIT`, or `SCENE_CLOSED` triggers.
- In Exam, there is no `reset` and no ground-truth success signal. Inspect a fresh
  observation before calling `declare_finish`.
- Before any long sweep or grasp, inspect a fresh image of the workspace.

## From code

Python controllers (`controllers/<task_id>/controller.py`) and skill entries
(`skill-library/skills/<slug>/code/run.py`) reach the exact same robot and VLM tools
through `api.runtime.Context`:

```python
import json
from api.runtime import Context


def main(ctx: Context):
    obs = json.loads(ctx.call("robot_observe")["content"][0]["text"])
    return {"ok": True, "measured": {"frame_id": obs["frame_id"]}, "why": "observed"}
```

Only A-class robot and `vlm_generate` tools are permitted on `ctx`; check every reply
and return `{"ok": False, "why": ..., "measured": ...}` cleanly on unexpected state.
