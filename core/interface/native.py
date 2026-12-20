"""World-local Session tools. Only explicit public fields cross the policy socket."""

import base64
import io
import time
from contextlib import nullcontext

from .action import native_action_types
from .kinematics import ee_arms
from .observation import PUBLIC_FIELDS, image_key


def step_subscriptions(public):
    """Robot state and world clocks snapshotted on each physics step."""
    robot = public["robot"]
    # qpos, qlimits and chassis are also needed privately to apply native controls.
    keys = [
        f"robot/{robot}/{key}"
        for key in (
            "qpos",
            "qlimits",
            "chassis/*",
            "link/*/pose",
            "origin/env",
            "target_qpos",
            "qvel",
        )
    ]
    keys.extend(("world/simulation_time", "world/control_dt"))
    if "description" in public["fields"]:
        keys.append(f"robot/{robot}/embodiment")
    return keys


def policy_access(task, available, robot):
    """Project a task's available keys onto the legacy convenience views."""
    views = [f"view/{name}" for name in ("description", "arms", "kinematics")]
    keys = set(task.resolve_policy_keys((*available, *views)))
    roles = {"head_camera": "head", "left_camera": "left_wrist", "right_camera": "right_wrist"}
    cameras = {}
    for key in sorted(keys):
        parts = key.split("/")
        if len(parts) != 3 or parts[0] != "sensor" or parts[2] not in (
            "rgb", "depth", "intrinsic_matrices", "pos_w", "quat_w_world"
        ):
            continue
        _, name, _ = parts
        prefix = f"sensor/{name}"
        channels = {field: True for field in ("rgb", "depth") if f"{prefix}/{field}" in keys}
        if all(f"{prefix}/{field}" in keys for field in ("intrinsic_matrices", "pos_w", "quat_w_world")):
            channels["calibration"] = True
            keys.add(f"view/camera/{name}")
        if channels:
            cameras[name] = {"role": roles.get(name, name), **channels}
    if f"robot/{robot}/chassis/pose" in keys:
        keys.add("view/chassis")
    fields = [
        field for field in PUBLIC_FIELDS
        if f"view/{field}" in keys or f"robot/{robot}/{field}" in keys
    ]
    return {"keys": sorted(keys), "public": {"robot": robot, "fields": fields, "cameras": cameras}}


def projection_keys(public, robot):
    """Native fields needed to assemble the requested derived views."""
    prefix = f"robot/{public['robot']}"
    fields = public["fields"]
    keys = [f"{prefix}/{field}" for field in ("qpos", "qvel", "target_qpos") if field in fields]
    if "arms" in fields and robot.get("arms"):
        keys.append(f"{prefix}/qpos")
        keys.extend(f"{prefix}/link/{arm[link]}/pose" for arm in robot["arms"].values()
                    for link in ("ee_link", "base_link"))
    if "chassis" in fields and robot.get("mobile_base"):
        keys.append(f"{prefix}/chassis/pose")
    if public["cameras"]:
        keys.append(f"{prefix}/origin/env")
        keys.extend(f"sensor/{camera}/{field}" for camera in public["cameras"]
                    for field in ("intrinsic_matrices", "pos_w", "quat_w_world"))
    return keys


def camera_data(obs, env, public, images, *, sensor_reader=None):
    import numpy as np
    from PIL import Image

    from roboevolve.scene.sensor.sensors.utils.composite import optical_rotation

    cameras, attachments, media = {}, [], []
    sensor_keys = []
    needs_origin = False
    for name, settings in public["cameras"].items():
        if settings.get("calibration"):
            needs_origin = True
            sensor_keys.extend(
                f"sensor/{name}/{key}"
                for key in ("intrinsic_matrices", "pos_w", "quat_w_world")
            )
        if images:
            for field in ("rgb", "depth"):
                if settings.get(field):
                    sensor_keys.append(f"sensor/{name}/{field}")
    batched = {}
    if sensor_keys:
        if sensor_reader is not None:
            batched = sensor_reader(tuple(sensor_keys), (env,))
        elif hasattr(obs, "read_many"):
            batched = obs.read_many(sensor_keys, env_ids=(env,))
    origin = (
        obs.read(f"robot/{public['robot']}/origin/env", env_ids=(env,))[0]
        if needs_origin
        else None
    )
    if origin is not None and hasattr(origin, "detach"):
        origin = origin.detach().cpu()
    for name, settings in public["cameras"].items():
        camera = cameras[name] = dict(settings)

        def read(field, camera=name):
            key = f"sensor/{camera}/{field}"
            if key in batched:
                value = batched[key][0]
            else:
                value = obs.read(key, env_ids=(env,))[0]
            return value.detach().cpu() if hasattr(value, "detach") else value

        if settings.get("calibration"):
            position, rotation = read("pos_w"), read("quat_w_world")
            camera.update(
                pos_w=position.tolist(), quat_w_world=rotation.tolist(),
                intrinsics=read("intrinsic_matrices").tolist(),
                optical_position_env=(position - origin).tolist(),
                optical_rotation_env=optical_rotation(rotation).tolist(),
            )
        for field in ("rgb", "depth") if images else ():
            if not settings.get(field):
                continue
            value = read(field).detach().cpu().numpy()
            buffer = io.BytesIO()
            if field == "rgb":
                value = value[..., :3]
                Image.fromarray(value).save(buffer, format="PNG")
            else:
                np.save(buffer, value.astype("<f4", copy=False), allow_pickle=False)
            attachments.append(
                {
                    "camera": name,
                    "field": field,
                    "format": "png" if field == "rgb" else "npy",
                    "shape": list(value.shape),
                }
            )
            media.append(base64.b64encode(buffer.getvalue()).decode())
    return cameras, attachments, media


def full_batch(commands, envs):
    """Complete the Session selection with masked rows for idle or rejected actions."""
    import torch

    from roboevolve.interface import ActionCommand, ControlGroup, Wait
    from roboevolve.interface.action import compose_actions

    if not commands:
        return Wait(1)
    active = {env for command in commands for env in command.envs}
    missing = tuple(env for env in envs if env not in active)
    if missing:
        template = commands[0]
        group = next(iter(template.control_groups))
        stream = template.group(group)
        values = stream.values.new_zeros((1, len(missing), stream.values.shape[-1]))
        hold = ControlGroup(
            values, torch.zeros_like(values, dtype=torch.bool), stream.action_type
        )
        commands = [
            *commands,
            ActionCommand(template.world, missing, template.robot_name, {group: hold}),
        ]
    return compose_actions(commands)


class ExamTools:
    def __init__(self, manager, navigation=None):
        self.manager = manager
        self.navigation = navigation
        self.frame = 0
        self.final_env_ids = ()
        self.episode_start = 0.0
        self.observation = None

    def close(self):
        self.observation = None

    def reset_episode(self):
        self.episode_start = float(self.observation.read("world/simulation_time", env_ids=(0,))[0])
        self.frame = 0
        self.observation = None
        if self.navigation is not None:
            self.navigation.reset_episode()

    def result(self, obs, args):
        check = self.manager.invoke(
            "check.result", {"name": args["check"], "env_ids": args["env_ids"]}, obs
        )
        robot = obs.metadata["robots"][args["robot"]]
        times = obs.read("world/simulation_time", env_ids=tuple(args["env_ids"])).tolist()
        scores = ([100 * value for value in check.progress] if args.get("score_from_progress")
                  else check.metadata["scores"])
        return [
            {
                "joint_count": len(robot["joint_names"]),
                "mobile_base": bool(robot.get("mobile_base")),
                "ee_arms": ee_arms(robot),
                "action_types": args.get("action_types") or native_action_types(len(robot["joint_names"]), robot.get("mobile_base")),
                "score": float(s) if s is not None else None,
                "success": bool(ok),
                "frame": self.frame,
                "world_id": obs.metadata["world_id"],
                "simulation_time_s": timestamp - self.episode_start,
            }
            for s, ok, timestamp in zip(scores, check.success, times, strict=True)
        ]

    def observe(self, obs, args):
        from plugin.perception.read import gripper_opening
        from roboevolve.observation.utils.values import decode_label

        env = args["row"]
        spec = args["public"]
        robot, fields = spec["robot"], spec["fields"]
        desc = obs.metadata["robots"][robot]

        def read(key):
            return obs.read(f"robot/{robot}/{key}", env_ids=(env,))[0]

        cameras, attachments, media = camera_data(
            obs, env, spec, args["images"], sensor_reader=args.get("sensor_reader")
        )
        public = {
            "frame": self.frame,
            "simulation_time_s": float(obs.read("world/simulation_time", env_ids=(env,))[0]) - self.episode_start,
            "instruction": args["instruction"],
            "cameras": list(cameras),
            "camera_info": cameras,
            "attachments": attachments,
            "kinematics_available": "kinematics" in fields,
        }
        if "description" in fields:
            others = args.get("other_robots", ())
            public["embodiment"] = decode_label(read("embodiment"))
            action_types = args.get("action_types") or native_action_types(len(desc["joint_names"]), desc.get("mobile_base"))
            public.update(
                joint_names=list(desc["joint_names"]),
                control_dt_s=float(obs.read("world/control_dt", env_ids=(env,))[0]),
                robot_name=robot,
                control_groups=[
                    {k: g[k] for k in ("name", "joint_names", "tool_frame") if k in g}
                    for g in desc["control_groups"]
                ],
                arm_frames={
                    side: {
                        k: arm[k]
                        for k in ("ee_link", "base_link", "tcp2ee", "gripper_joints")
                        if k in arm
                    }
                    for side, arm in desc["arms"].items()
                },
                joint_position_units="radians for revolute joints, meters for prismatic joints",
                action_types=action_types,
                action_groups={
                    "joint": "qpos",
                    **{f"{arm}_ee": "pose" for arm in ee_arms(desc)},
                    **({"chassis": "twist"} if desc.get("mobile_base") else {}),
                    **{f"{name}/joint": "qpos" for name in others},
                },
            )
            if mobile := obs.metadata["robots"][robot].get("mobile_base"):
                from ..navigation.service import Navigation

                public["velocity_limits"] = Navigation.limits(mobile)
            if others:
                public["other_robots"] = {
                    name: {"embodiment": decode_label(obs.read(f"robot/{name}/embodiment", env_ids=(env,))[0]),
                           "joint_names": list(obs.metadata["robots"][name]["joint_names"]),
                           "qpos": obs.read(f"robot/{name}/qpos", env_ids=(env,))[0].tolist()}
                    for name in others
                }
        for field in ("qpos", "qvel", "target_qpos"):
            if field in fields:
                public[field] = read(field).tolist()
        if "arms" in fields:
            public["pose_format"] = "arm link poses: env xyz+wxyz, meters"
            public["robot"] = {
                side: {
                    "pose": read(f"link/{arm['ee_link']}/pose")[
                        [0, 1, 2, 6, 3, 4, 5]
                    ].tolist(),
                    "base_pose": read(f"link/{arm['base_link']}/pose")[
                        [0, 1, 2, 6, 3, 4, 5]
                    ].tolist(),
                    **({"gripper": float(gripper_opening(obs, robot, side, env_ids=(env,))[0].mean())}
                       if arm.get("gripper_joints") else {}),
                }
                for side, arm in desc["arms"].items()
            }
        if "chassis" in fields and desc.get("mobile_base"):
            from roboevolve.scene.robot.controller.mobile import yaw

            chassis = read("chassis/pose")
            public["chassis"] = {
                "pose": chassis.cpu().tolist(),
                "pose_format": "env xyz+xyzw, meters",
                "x": float(chassis[0]),
                "y": float(chassis[1]),
                "yaw": float(yaw(chassis)),
            }
        return {"observation": public, "images": media}

    def read(self, obs, args):
        """Read one env's authorized keys from the same native Observation revision."""
        import numpy as np
        from PIL import Image

        from roboevolve.observation import Observation

        from .observation import project_key

        env, robot = args["row"], args["robot"]
        keys = args["keys"]
        derived = [k for k in keys if k.startswith("view/")]
        native = [k for k in keys if not k.startswith("view/")]
        description = obs.metadata["robots"][robot]
        public = {
            "robot": robot,
            "fields": [k[5:] for k in derived if not k.startswith("view/camera/")],
            "cameras": {k[12:]: {"calibration": True} for k in derived if k.startswith("view/camera/")},
        }
        source_keys = list(dict.fromkeys([*native, *projection_keys(public, description)]))
        if derived:
            source_keys.append("world/simulation_time")
        if "description" in public["fields"]:
            source_keys.append("world/control_dt")
            others = args.get("other_robots", ())
            source_keys.extend(key for name in (robot, *others)
                               if (key := f"robot/{name}/embodiment") not in source_keys)
            source_keys.extend(key for name in others if (key := f"robot/{name}/qpos") not in source_keys)
        sensor_reader = args.get("sensor_reader")
        if sensor_reader is not None:
            sensor_keys = [k for k in source_keys if k.startswith("sensor/")]
            non_sensor_keys = [k for k in source_keys if not k.startswith("sensor/")]
            values = {}
            if non_sensor_keys:
                values.update(obs.read_many(non_sensor_keys, env_ids=(env,), target_device="cpu"))
            if sensor_keys:
                values.update(sensor_reader(tuple(sensor_keys), (env,)))
        else:
            values = obs.read_many(source_keys, env_ids=(env,), target_device="cpu") if source_keys else {}
        items = {}
        if derived:
            # The fetched batch contains only the requested env, at local row 0.
            fetched = Observation(values, metadata=obs.metadata)
            projection = self.observe(
                fetched, {**args, "row": 0, "public": public, "images": False, "sensor_reader": None}
            )["observation"]
            for path in derived:
                items[path], _ = project_key(path, projection, [])
        # The control socket carries descriptors. The host owns this private temporary file.
        with open(args["buffer"], "r+b") if args.get("buffer") else nullcontext() as sink:
            for path in native:
                array = values[path][0].detach().cpu().numpy()
                if image_key(path):
                    offset = sink.tell()
                    if path.endswith(("/rgb", "/raw_rgb")):
                        array = array[..., :3]
                        Image.fromarray(array).save(sink, format="PNG")
                        fmt = "png"
                    else:
                        np.save(sink, array, allow_pickle=False)
                        fmt = "npy"
                    items[path] = {"format": fmt, "shape": list(array.shape), "offset": offset,
                                   "size": sink.tell() - offset}
                else:
                    items[path] = {"value": array.tolist(), "dtype": str(array.dtype)}
        return {"frame": self.frame, "items": items}

    def step(self, obs, args):
        import torch

        from roboevolve.interface import ActionCommand, ControlGroup

        robot = args["robot"]
        commands, rejected, decoded, ik_failed = [], {}, {}, {}
        navigation = self.navigation
        velocity_receipts = {int(env) for env, move in args["moves"].items() if move.get("velocity_receipt")}
        for key, request in args["moves"].items():
            env = int(key)
            started = time.monotonic()
            try:
                groups = {}
                target_robot = next(iter(request["groups"]), "").rpartition("/")[0] or robot
                qpos = obs.read(f"robot/{target_robot}/qpos", env_ids=(env,))
                device = qpos.device
                frame, targets = {}, {}
                for name, group in request["groups"].items():
                    name = name.rpartition("/")[2]
                    if name.endswith("_ee"):
                        targets[name.removesuffix("_ee")] = group["values"]
                    else:
                        frame[name] = group
                if targets:
                    frame["joint"], ik_failed[env] = self.manager.invoke(
                        "exam.plan_ee", {"robot": target_robot, "env": env, "targets": targets}, obs
                    )
                    if ik_failed[env]:
                        raise ValueError(f"EE planning failed for {', '.join(ik_failed[env])}")
                for name, group in frame.items():
                    values = torch.tensor(
                        group["values"], device=device, dtype=torch.float32
                    )[None, None]
                    mask = group.get("mask")
                    if mask is not None:
                        mask = torch.tensor(mask, device=device, dtype=torch.bool)[
                            None, None
                        ]
                    if name == "chassis" and (mobile := obs.metadata["robots"][target_robot].get("mobile_base")):
                        if group["action_type"] != "twist":
                            raise ValueError("Mobile chassis actions require a body-frame twist")
                        if mask is None or mask.any():
                            from ..navigation.service import Navigation
                            Navigation.validate_velocity(mobile, group["values"])
                    groups[name] = ControlGroup(values, mask, group["action_type"])
                command = ActionCommand(obs.metadata["world_id"], (env,), target_robot, groups)
                commands.append(command)
                if request.get("trace_decode"):
                    decoded[env] = {
                        "seconds": time.monotonic() - started,
                        "groups": {
                            name: {
                                "values": group.values.tolist(),
                                "mask": group.mask.tolist()
                                if group.mask is not None
                                else None,
                                "action_type": group.action_type.value,
                            }
                            for name, group in groups.items()
                        },
                    }
            except (ValueError, TypeError) as exc:
                rejected[env] = str(exc)
                if request.get("trace_decode"):
                    decoded[env] = {
                        "seconds": time.monotonic() - started,
                        "error": str(exc),
                    }
        self.final_env_ids = tuple(args.get("final_env_ids", ()))
        try:
            obs = yield full_batch(commands, args["env_ids"])
        finally:
            self.final_env_ids = ()
        self.observation = obs
        self.frame += 1
        results = self.result(obs, args)
        for row, env in zip(results, args["env_ids"]):
            if navigation is not None and env in navigation.maps and row["mobile_base"]:
                navigation.update(obs, env, self.frame)
                row["navigation_camera"] = navigation.camera
            if env in velocity_receipts:
                from ..navigation.service import planar
                def chassis_value(field):
                    return obs.read(f"robot/{robot}/chassis/{field}", env_ids=(env,))[0].tolist()
                row["navigation"] = {"base_pose": planar(chassis_value("pose")),
                                     "measured_velocity_world": chassis_value("velocity")}
            if env in decoded:
                row["decoded_action"] = decoded[env]
            if ik_failed.get(env):
                row["ik_failed_arms"] = ik_failed[env]
            if env in rejected:
                row["rejected"] = rejected[env]
        return results
