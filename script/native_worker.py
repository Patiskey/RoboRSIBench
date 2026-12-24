"""ProcessRuntimeManager worker. The Session owns native execution on the Kit thread."""

import argparse
import os
import sys
import time
import traceback
from concurrent.futures import Future
from contextlib import ExitStack, nullcontext
from functools import partial
from pathlib import Path
from queue import Queue

from roboevolve.runtime.process_control import Server

from ..core.interface.observation import public_from_observation_spec, validate_observation_subset
from ..core.interface.physics_failure import physics_failure
from ..core.interface.process import watch_host


def open_recorder(robot, task, control_dt, keys, settings):
    """Open a collection using the native episodic or rollout video writer."""
    from plugin.dataset.common.collection import DatasetCollection

    stride = settings["every_n_steps"]
    project_python = Path(__file__).resolve().parents[3] / ".cache/lerobot-env/bin/python"
    python = settings.get("python") or os.environ.get("EVOLVE_LEROBOT_PYTHON") or (
        str(project_python) if project_python.is_file() else sys.executable
    )
    if settings["continuous"]:
        os.environ["ROBORSIBENCH_ROLLOUT_LEROBOT_PYTHON"] = python
        python = str(Path(__file__).with_name("rollout_lerobot_python.sh"))
    state_key, target_key = f"robot/{robot}/qpos", f"robot/{robot}/target_qpos"
    spec = {
        "type": "lerobot",
        "keys": keys,
        "options": {
            "python": python,
            "fps": round(1 / (control_dt * stride)),
            "task": task,
            "feature_map": {state_key: "observation.state", target_key: "action"},
        },
    }
    config = {
        "source_control_dt": control_dt,
        "data": {
            "path": settings["path"],
            "every_n_steps": stride,
            "max_pending": 2,
            "robot": True,
            "datasets": {"frames": spec},
        },
    }
    return DatasetCollection(config, available_keys=keys)


def episode_inputs(task, env_id):
    instruction = task.instruction(env_id)
    paths = task.resource(env_id)
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise ValueError(f"{type(task).__name__}.resource must return a list of paths")
    if not paths:
        return instruction, None
    declaration = {
        "root": str(Path(task.resource_root).resolve()), "paths": paths,
    }
    workspace_directory = getattr(task, "resource_workspace_directory", None)
    if workspace_directory is not None:
        declaration["workspace_directory"] = workspace_directory
    return instruction, declaration


def run_program(env, *, task, session, access, inbox, load, preflight, plugins, recording, recorder, faulted):
    from ..core.interface.action import native_action_types

    public = access["public"]
    cfg = next(r for r in task.env_builder.robot_cfgs if r.name == public["robot"])
    types = native_action_types(len(cfg.joint_names), cfg.metadata.get("mobile_base"))
    others = [r for r in task.env_builder.robot_cfgs if r.name != cfg.name
              and f"robot/{r.name}/qpos" in access["keys"]]
    for robot_cfg in others:
        types[f"{robot_cfg.name}/joint"] = {"qpos": len(robot_cfg.joint_names)}
    other_robots = [robot_cfg.name for robot_cfg in others]
    if cfg.embodiment in ("autobio-ur5e-2f85", "autobio-ur5e-dexhand-pipette"):
        # AutoBio's position actuators reject velocity targets.
        types["joint"].pop("qvel", None)
    for group in cfg.control_groups:
        if group.name == "chassis" and cfg.metadata.get("mobile_base"):
            continue
        if group.name in ("chassis", "end_effector"):
            if group.joint_names:
                types.setdefault(group.name, {}).update(dict.fromkeys(("qpos", "qvel"), len(group.joint_names)))
            if group.action_type == "pose":
                types.setdefault(group.name, {})["pose"] = 7
    port = env.tools("exam")
    world_tools = plugins.extension("exam")
    from ..core.interface.motion import StaticScene, plan_motion
    scene = StaticScene(task.env_builder.world)
    instructions = []
    preview_keys = ()
    if recording and recording.get("live_preview"):
        preview_keys = tuple(key for key in recorder.keys if key.startswith("sensor/"))
        recordings_dir = Path(recording["path"]).parent
    preview_periods = {}

    def step(moves, *, final_env_ids=()):
        rows = port.step(moves=moves, check=task.check.name, robot=public["robot"],
                         action_types=types, final_env_ids=final_env_ids,
                         score_from_progress=getattr(task, "exam_score_from_progress", False))
        for row, instruction in zip(rows, instructions, strict=True):
            row["instruction"] = instruction
        return rows

    def initial_rows():
        # One uncharged control tick establishes a fresh observation and score.
        inputs = [episode_inputs(task, i) for i in env.env_ids]
        instructions[:] = [instruction for instruction, _ in inputs]
        initial = step({})
        for row, (_, resources) in zip(initial, inputs, strict=True):
            if resources:
                row["task_resources"] = resources
        return initial

    if preflight:
        load.set_result({"loaded": True})
    else:
        initial = initial_rows()
        initial[0]["policy_access"] = access
        initial[0]["control_hz"] = 1 / float(world_tools.observation.read("world/control_dt", env_ids=(0,))[0])
        load.set_result(initial)
    while True:
        job, reply = inbox.get()
        try:
            if job["op"] == "unload":
                if recorder is not None and not recording["continuous"]:
                    recorder.close()
                reply.set_result(True)
                return
            if job["op"] == "reset":
                if preflight or len(env.env_ids) != 1:
                    raise ValueError("In-place reset requires a live single-lane Session")
                preview_periods.clear()
                scene.cache.clear()
                world_tools.reset_episode()
                task.execute_reset_session(session)
                result, = initial_rows()
            elif job["op"] == "step":
                result = step(job["moves"], final_env_ids=job.get("final_env_ids", ()))
            elif job["op"] == "plugin":
                row, tool, arguments = job["env"], job["tool"], job["arguments"]
                if type(row) is not int or row not in env.env_ids:
                    raise ValueError("Env outside Runtime Session")
                if tool == "exam.observe":
                    requested = arguments.pop("spec", None)
                    try:
                        spec = public if requested is None else public_from_observation_spec(
                            public["robot"], validate_observation_subset(requested, public)
                        )
                    except ValueError as exc:
                        reply.set_result({"code": "PERMISSION_DENIED", "error": str(exc)})
                        continue
                    arguments.update(
                        row=row,
                        public=spec,
                        action_types=types,
                        other_robots=other_robots,
                        instruction=instructions[row],
                    )
                elif tool == "exam.read":
                    # Recording subscriptions may be wider than the policy view.
                    if not set(arguments["keys"]).issubset(access["keys"]):
                        reply.set_result({"code": "PERMISSION_DENIED", "error": "Field outside policy selection"})
                        continue
                    if arguments.pop("frame") != world_tools.frame:
                        reply.set_result({"code": "FRAME_EXPIRED", "error": "Observation frame has expired"})
                        continue
                    arguments.update(
                        row=row,
                        robot=public["robot"],
                        action_types=types,
                        other_robots=other_robots,
                        instruction=instructions[row],
                    )
                elif tool == "navigation.map":
                    arguments = {"frame": world_tools.frame}
                elif tool == "exam.plan_motion":
                    result = plan_motion(plugins, world_tools.observation, scene, row, public["robot"], **arguments)
                    reply.set_result(result)
                    continue
                elif tool == "exam.plan_ee":
                    arguments.update(env=row, robot=public["robot"])
                elif tool == "datasets.save":
                    metadata = arguments["metadata"]["rows"][0]
                    metadata["instruction"] = task.instruction(row)
                    preview = None
                    now = time.monotonic()
                    if preview_keys and now >= preview_periods.get(row, 0):
                        generation_dir = recordings_dir / f"generation-{metadata['episode_id']}"
                        preview = partial(save_preview, row, preview_keys, generation_dir, dict(metadata))
                        preview_periods[row] = now + 0.25
                    recorder.save(world_tools.observation, env_ids=(row,), on_frame=preview, **arguments)
                    reply.set_result(True)  # Finish drains the local writer Future.
                    continue
                elif tool == "datasets.finish_episodes":
                    reply.set_result(recorder.finish_episodes(arguments["outcomes"]))
                    continue
                else:
                    raise ValueError(f"Tool is unavailable through an Exam selection: {tool}")
                # Read the latest pinned native frame without retaining it in interpreter.results.
                result = plugins.invoke(tool, {**arguments, "env_ids": (row,)}, world_tools.observation)
            else:
                raise ValueError("Unknown native operation")
            reply.set_result(result)
        except BaseException as exc:
            tool = job.get("tool")
            if not preflight and (job["op"] in ("step", "reset") or tool in (
                    "exam.read", "exam.observe", "navigation.map", "datasets.save", "exam.plan_ee", "exam.plan_motion")):
                if diagnosis := physics_failure(exc):
                    traceback.print_exc()
                    faulted.set_result(diagnosis)
                    reply.set_result({"physics_failure": diagnosis})
                    return
            if tool == "exam.plan_motion" and isinstance(exc, Exception):
                traceback.print_exc()
                reply.set_result({"code": "BACKEND_ERROR", "error": "Motion planner failed on the host"})
                continue
            if tool == "navigation.map" and isinstance(exc, (KeyError, ValueError)):
                reply.set_result({"error": str(exc)})
                continue
            if tool == "exam.read" and isinstance(exc, (KeyError, PermissionError)):
                code = "PERMISSION_DENIED" if isinstance(exc, PermissionError) else "FIELD_UNAVAILABLE"
                reply.set_result({"code": code, "error": str(exc)})
                continue
            reply.set_exception(exc)
            raise


def finish_faulted_world(inbox, recorder, diagnosis):
    """Drain the recording on its original worker without touching native scene state."""
    while True:
        job, reply = inbox.get()
        if job["op"] == "unload":
            reply.set_result(True)
            return
        if (recorder is not None and job["op"] == "plugin"
                and job.get("tool") == "datasets.finish_episodes"):
            try:
                reply.set_result(recorder.finish_episodes(job["arguments"]["outcomes"]))
            except Exception as exc:
                reply.set_exception(exc)
        else:
            reply.set_result({"physics_failure": diagnosis})


def save_preview(row, keys, directory, metadata, values):
    from PIL import Image

    from ..core.workspace.versions import atomic_json

    path = directory / "preview" / str(row)
    path.mkdir(parents=True, exist_ok=True)
    for key in keys:
        rgb = values[key]
        name = key.split("/")[1]
        target = path / f"{name}.jpg"
        temporary = target.with_suffix(".tmp")
        Image.fromarray(rgb[0].detach().numpy()[..., :3]).save(temporary, format="JPEG", quality=76)
        temporary.replace(target)
    atomic_json(path / "frame.json", {key: metadata[key] for key in ("seed", "episode_id", "frame", "used")})


def configure_task(task, scene, *, effective, permissions):
    """Extend the task's component declaration inside the native scene recipe."""
    render = getattr(scene, "render", {})
    if render.get("backend") == "ovrtx" and render.get("pipeline", True):
        scene.render_on_step = False
    embodiment = effective.get("embodiment")
    if embodiment is not None and not hasattr(task, "robot_name"):
        raise ValueError("Task does not support an embodiment override")
    architecture = task.architecture

    def declare():
        # The scene recipe reapplies constructor defaults before calling architecture.
        if embodiment is not None:
            task.robot_name = embodiment
        architecture()
        from ..core.interface.observation import requested_keys

        rules = permissions.get("sensors", {})
        for sensor in task.env_builder.sensor_cfgs:
            cfg = sensor.native_cfg
            key = f"sensor/{sensor.name}/depth"
            channels = getattr(cfg, "data_types", ())
            public = getattr(sensor.wrapper, "public_fields", None)
            if (channels and "rgb" in channels and "depth" not in channels
                    and (public is None or "depth" in public)
                    and task.resolve_policy_keys([key])
                    and "depth" in requested_keys(rules, sensor.name)):
                cfg.data_types = [*cfg.data_types, "depth"]

    task.architecture = declare


def main():
    watch_host()
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    args = parser.parse_args()
    inbox = Queue()

    def dispatch(msg):
        if msg["op"] == "status":
            return {"ready": True}
        future = Future()
        inbox.put((msg, future))
        return future.result()

    server = Server(args.socket, dispatch)
    server.start()
    from plugin.perception.perception_manager import PerceptionManager
    from roboevolve.runtime import RuntimeManager
    from roboevolve.runtime.runtime.runtime_manager import RuntimeCfg
    from task.base_task import TaskCfg

    owner = None
    rollout = ExitStack()
    rollout_recorder = rollout_schema = None
    try:
        while True:
            msg, load = inbox.get()
            if msg["op"] == "close":
                try:
                    rollout.close()
                except BaseException as exc:
                    load.set_exception(exc)
                    raise
                load.set_result(True)
                break
            try:
                if msg["op"] != "load":
                    raise ValueError("Expected load")
                effective = msg["effective"]
                if owner is None:
                    runtime_cfg = RuntimeCfg.from_config(effective["runtime"])
                    plugin_manager = None
                    if planner_pool := msg.get("planner_pool"):
                        from plugin.tool.planner.pool import PlannerPoolClient
                        from roboevolve.plugin.plugin_manager import PluginManager

                        runtime_cfg.runtime_manager.share_world_services = True
                        plugin_manager = PluginManager(runtime_cfg.plugin_manager,
                                                       service_manager=PlannerPoolClient(**planner_pool))
                    owner = RuntimeManager(
                        cfg=runtime_cfg,
                        perception_manager=PerceptionManager(),
                        plugin_manager=plugin_manager,
                    )
                cfg = TaskCfg.from_config(effective["world"])

                run = owner.launch_world(
                    cfg,
                    configure_task=partial(configure_task, effective=effective, permissions=msg.get("policy_permissions", {})),
                    reuse_runtime="exam" in owner.runtimes,
                )
                run.load_plugins("RoboRSIBench")
                run.load_plugins("tool.planner")
                session = run.sessions[run.instance_id]
                task = session.task
                run.plugin_manager.get("check.step").get(task.check.name).recheck_success(world_id=session.world_id)
                from ..core.interface.native import policy_access, step_subscriptions

                world = run.runtimes[run.instance_id].world
                builder = task.env_builder
                if msg.get("planner_preflight"):
                    from plugin.tool.planner import PlannerManager

                    control_dt = effective["world"]["sim"]["dt"] * (effective["world"].get("decimation") or 1)
                    PlannerManager.load(run.plugin_manager).preflight(session.world_id, builder.robot_cfgs, control_dt)
                robots = tuple(r.name for r in builder.robot_cfgs)
                robot = effective.get("public", {}).get("robot") or ("robot" if "robot" in robots else robots[0])
                if robot not in robots:
                    raise ValueError(f"Exam robot was not declared by the task: {robot}")
                available = world.observation_manager.available_keys(world_ids=(world.world_id,))
                from ..core.interface.observation import restrict_access

                access = restrict_access(policy_access(task, available, robot), msg.get("policy_permissions", {}))
                public = access["public"]
                recording = msg.get("recording")
                recording_keys = []
                if recording:
                    recording_keys = [f"robot/{robot}/qpos", f"robot/{robot}/target_qpos"]
                    recording_keys.extend(key for key in available
                                          if key.startswith("sensor/") and key.endswith("/rgb"))

                nav_required = []
                camera = next((name for name, spec in public["cameras"].items()
                               if spec.get("role") == "head" and spec.get("rgb")), None)
                if msg.get("navigation") and camera and "chassis" in public["fields"]:
                    from ..core.navigation.geometry import scene_maps

                    head = next(s.native_cfg for s in builder.sensor_cfgs if s.name == camera)
                    run.plugin_manager.extension("explored_navigation").setup(
                        robot, camera, maps=scene_maps(world, robot),
                        camera_size=(head.width, head.height),
                    )
                    nav_required.extend(f"sensor/{camera}/{k}" for k in ("pos_w", "quat_w_world", "intrinsic_matrices"))

                required = [*(k for k in available if k.startswith("background/collision/")),
                            *step_subscriptions(public), *nav_required, *recording_keys,
                            *(key for key in access["keys"] if not key.startswith("view/"))]
                if "description" in public["fields"]:
                    required.extend(f"robot/{name}/embodiment" for name in robots
                                    if f"robot/{name}/qpos" in access["keys"])
                session.observation_patterns = tuple(dict.fromkeys((*session.observation_patterns, *required)))
                recording_scope = nullcontext()
                if recording:
                    control_dt = float(world.cfg.sim.dt) * int(world.cfg.decimation)
                    if recording["continuous"]:
                        schema = (robot, cfg.task, control_dt, tuple(recording_keys), recording)
                        if rollout_recorder is None:
                            rollout_recorder = rollout.enter_context(
                                open_recorder(robot, cfg.task, control_dt, recording_keys, recording))
                            rollout_schema = schema
                        elif schema != rollout_schema:
                            raise ValueError("Recording schema or cadence changed during the rollout")
                        recording_scope = nullcontext(rollout_recorder)
                    else:
                        recording_scope = open_recorder(robot, cfg.task, control_dt, recording_keys, recording)
                # Render the current revision in parallel with the policy and dataset writers.
                # Policy access remains restricted to the public camera keys.
                cameras = [key.split("/")[1] for key in recording_keys if key.endswith("/rgb")]
                cameras.extend(public["cameras"])
                # Include scanners even in a result-only experiment with no recorder.
                cameras.extend(name for name, sensor in world.sensor_manager.items()
                               if getattr(sensor, "prefetch_native_rgb", False))
                world.sensor_manager.stream_rgb(cameras)
                with recording_scope as recorder:
                    if recorder is not None:
                        recorder.camera_source = world.sensor_manager
                    from plugin.check import Check
                    from script.collect_data import check_step_callback

                    # Tasks with no separate final component keep sampling their
                    # normal state machine during the same one-second hold.
                    tools = run.plugin_manager.extension("exam")
                    check = task.check
                    has_final = check.final_check is not None or type(check).finish_step is not Check.finish_step
                    on_state = check_step_callback(
                        run.manager, run.instance_id, plugin_manager=run.plugin_manager,
                        final_env_ids=(lambda: tools.final_env_ids) if has_final else None,
                    )
                    faulted = Future()
                    try:
                        run.execute(
                            on_state=on_state,
                            program=partial(
                                run_program,
                                task=task,
                                session=session,
                                access=access,
                                plugins=run.plugin_manager,
                                recording=recording,
                                recorder=recorder,
                                inbox=inbox,
                                load=load,
                                preflight=msg.get("preflight", False),
                                faulted=faulted,
                            ),
                            batch=True,
                            scheduled=False,
                            lazy_observations=True,
                        )
                    except BaseException:
                        if not faulted.done():
                            raise
                    if faulted.done():
                        finish_faulted_world(inbox, recorder, faulted.result())
                owner.unload_world("exam")
            except BaseException as exc:
                if not load.done():
                    load.set_exception(exc)
                traceback.print_exc()
                raise
    finally:
        with ExitStack() as cleanup:
            if owner is not None:
                cleanup.callback(owner.close)
            cleanup.callback(server.server_close)
            cleanup.callback(server.shutdown)
            cleanup.callback(rollout.close)


if __name__ == "__main__":
    main()
