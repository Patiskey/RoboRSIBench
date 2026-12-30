"""Frame-coherent observations backed by upstream RPent EnvState, OpenCV projection, and RGB-D provider."""

from __future__ import annotations

import io
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from components.tools.rgbd.observation import GeometryObservation
from rpent.session import EnvState
from rpent.spatial.projection import world_from_depth
from rpent.tools.base import ToolResult
from rpent.tools.observation import CameraMetadata, recorded_image
from rpent.tools.world_coordinates import (
    artifact_name,
    prepare_view_artifacts,
    view_images,
)

from . import ephemeral_root
from .bridge import SyncBridge
from .embodiment import (
    MAP_KEY,
    Embodiment,
    chassis_matrix,
    invert_transform,
    matrix_to_pose_dict,
    orthonormalize_transform,
    planar_pose_of,
    pose7_to_matrix,
)

CAMERA_CHANNELS = frozenset(
    {"rgb", "raw_rgb", "depth", "intrinsic_matrices", "pos_w", "quat_w_world"}
)
DEFAULT_KEEP_LAST_DEPTH_STEPS = 4
WORLD_FRAME_ID = "odom"
UP_DIRECTION = np.array([0.0, 0.0, 1.0], dtype=np.float64)


class Scene(Embodiment):
    """Bridge RoboRSIBench observations onto upstream ``EnvState`` and ``ObservationProvider``."""

    def __init__(
        self,
        bridge: SyncBridge,
        task: str,
        language: str,
        *,
        generation: int | str = 0,
        ephemeral_dir: Path | None = None,
        keep_last_depth_steps: int = DEFAULT_KEEP_LAST_DEPTH_STEPS,
    ):
        self.bridge = bridge
        self.api = bridge.api
        self.task = task
        self.language = language
        self.keep_last_depth_steps = max(1, int(keep_last_depth_steps))
        self.ephemeral_dir = (ephemeral_dir or ephemeral_root()).resolve()
        self.session_dir = self.ephemeral_dir / f"session_{generation}"
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.env_state = EnvState(self.session_dir)

        keys = set(self.api.policy_available_keys)
        self.robot = self.api.robot_name
        self.prefix = f"robot/{self.robot}/"

        references = [language]
        for name in ("instruction", "sensors", "environments"):
            path = Path.cwd() / "prompts" / f"{name}.md"
            if path.is_file():
                references.append(path.read_text(encoding="utf-8"))
        mentioned = set(
            re.findall(r"(?<![\w/])sensor/[\w.-]+/[\w./-]+(?<!\.)", "\n".join(references))
        )
        # Also include any authorized scanner sensor even if phrased generically.
        for key in keys:
            if re.fullmatch(r"sensor/scanner/[\w./-]+", key):
                mentioned.add(key)
        self.special = sorted(
            k
            for k in keys.intersection(mentioned)
            if k != MAP_KEY and k.rsplit("/", 1)[1] not in CAMERA_CHANNELS
        )

        core_candidates = [
            "view/arms",
            "view/chassis",
            "exam/frame",
            "exam/simulation_time_s",
            "exam/step_budget",
            self.prefix + "qpos",
            self.prefix + "qvel",
            self.prefix + "target_qpos",
        ]
        self.core = [k for k in core_candidates if k in keys]
        init_keys = self.core + [
            k
            for k in ("view/description", "view/kinematics", "exam/seed", "exam/tools")
            if k in keys
        ]
        info = self.read(init_keys)
        self.env_from_odom = chassis_matrix(info)
        self.odom_from_env = invert_transform(self.env_from_odom)
        self.configure(keys, info)
        if self.navigation_available and MAP_KEY not in self.special:
            self.special.append(MAP_KEY)

        self.last: dict[str, Any] = info
        self.receipts: list[dict[str, Any]] = []
        self._geom_cache: dict[tuple[int, str], GeometryObservation] = {}
        self._special_cache: dict[int, dict[str, Any]] = {}

    def reset_scene_cache(self, *, generation: int | str | None = None) -> None:
        """Re-anchor odom and start a clean EnvState after a Playground seed transition."""
        self._geom_cache.clear()
        self._special_cache.clear()
        if generation is not None:
            self.session_dir = self.ephemeral_dir / f"session_{generation}"
            self.session_dir.mkdir(parents=True, exist_ok=True)
            self.env_state = EnvState(self.session_dir)
        else:
            self.env_state.reset()
        init_keys = self.core + [
            k
            for k in ("view/description", "view/kinematics", "exam/seed", "exam/tools")
            if k in self.keys
        ]
        info = self.read(init_keys)
        self.env_from_odom = chassis_matrix(info)
        self.odom_from_env = invert_transform(self.env_from_odom)
        self.configure(self.keys, info)
        if self.navigation_available and MAP_KEY not in self.special:
            self.special.append(MAP_KEY)
        self.last = info

    def read(self, keys: list[str], *, ref: str | None = None) -> dict[str, Any]:
        dedup = list(dict.fromkeys(keys))
        if not dedup:
            raise RuntimeError("No authorized observation keys requested")
        return self.bridge.call(self.api.read(dedup, ref=ref)).result

    def vector(self, frame: dict[str, Any], field: str) -> np.ndarray:
        key = self.prefix + field
        if key not in frame:
            raise RuntimeError(f"No authorized {field} for {self.robot}")
        return np.asarray(frame[key][0], dtype=np.float64)

    def base_pose_odom(self, frame: dict[str, Any] | None = None) -> tuple[float, float, float]:
        if not self.mobile:
            return (0.0, 0.0, 0.0)
        data = frame if frame is not None and "view/chassis" in frame else self.read(["view/chassis"])
        return planar_pose_of(self.odom_from_env @ chassis_matrix(data))

    def measured_state(self, frame: dict[str, Any]) -> dict[str, Any]:
        """Extract frame-coherent robot state in odom frame."""
        arms_state: dict[str, Any] = {}
        raw_arms = frame.get("view/arms", {}).get("robot", {})
        q = self.vector(frame, "qpos") if (self.prefix + "qpos") in frame else None
        for side in self.arms:
            entry: dict[str, Any] = {}
            if side in raw_arms:
                measured = raw_arms[side]
                ee_env = pose7_to_matrix(measured["pose"])
                tcp_odom = self.odom_from_env @ ee_env @ invert_transform(self.tcp2ee[side])
                entry["tcp_pose_odom"] = matrix_to_pose_dict(tcp_odom, frame=WORLD_FRAME_ID)
                if "gripper" in measured:
                    entry["gripper_opening"] = float(np.clip(measured["gripper"], 0.0, 1.0))
            if q is not None and side in self.arm_indices:
                entry["joint_positions"] = [float(q[i]) for i in self.arm_indices[side]]
                entry["joint_names"] = list(self.arm_joint_names[side])
            arms_state[side] = entry

        robots_state: dict[str, Any] = {}
        other_desc = frame.get("view/description", {}).get("other_robots", {})
        for rname, prof in self.profiles.items():
            row: dict[str, Any] = {
                "embodiment": prof["embodiment"],
                "joint_names": prof["joint_names"],
                "hand_joints": prof["hand_joints"],
            }
            q_key = f"robot/{rname}/qpos"
            if q_key in frame:
                row["joint_positions"] = [float(v) for v in frame[q_key][0].tolist()]
            elif rname in other_desc and "qpos" in other_desc[rname]:
                row["joint_positions"] = [float(v) for v in other_desc[rname]["qpos"]]
            robots_state[rname] = row

        return {
            "exam_frame": frame.get("exam/frame"),
            "simulation_time_s": frame.get("exam/simulation_time_s"),
            "step_budget": frame.get("exam/step_budget"),
            "base_pose_odom": list(self.base_pose_odom(frame)),
            "arms": arms_state,
            "robots": robots_state,
        }

    def map_reading(self, frame: dict[str, Any]) -> dict[str, Any]:
        packet = frame[MAP_KEY]
        return {
            **{k: v for k, v in packet.items() if k != "image_png"},
            "odom_from_env": self.odom_from_env.tolist(),
        }

    def capture_observation(
        self,
        *,
        command: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        elapsed_s: float = 0.0,
        ref: str | None = None,
    ) -> ToolResult:
        """Capture one coherent observation, persist via upstream EnvState, and return ToolResult."""
        keys = self.state_keys + self.image_keys + self.special
        frame = self.read(keys, ref=ref)
        self.last = frame

        next_step = 0 if self.env_state.latest_step is None else self.env_state.latest_step + 1
        views: dict[str, dict[str, Any]] = {}
        pending_geoms: dict[str, GeometryObservation] = {}
        heavy_artifact_names: list[str] = []

        for rgb_key in self.rgb_keys:
            cam = rgb_key.split("/")[1]
            rgb = np.asarray(frame[rgb_key][0, ..., :3], dtype=np.uint8)
            view_entry: dict[str, Any] = {"rgb": rgb}

            depth_key = f"sensor/{cam}/depth"
            calib_key = f"view/camera/{cam}"
            if depth_key in frame and calib_key in frame:
                depth_m = np.asarray(frame[depth_key][0], dtype=np.float64)
                if depth_m.ndim == 3:
                    depth_m = depth_m[..., 0]
                calib = frame[calib_key]
                intrinsics = np.asarray(calib["intrinsics"], dtype=np.float64)
                T_env_opt = np.eye(4, dtype=np.float64)
                T_env_opt[:3, :3] = np.asarray(calib["optical_rotation_env"], dtype=np.float64)
                T_env_opt[:3, 3] = np.asarray(calib["optical_position_env"], dtype=np.float64)
                T_odom_opt = orthonormalize_transform(self.odom_from_env @ T_env_opt)

                world_xyz = world_from_depth(
                    depth_m,
                    intrinsics,
                    T_odom_opt,
                    camera_axes="opencv",
                    mask_invalid=True,
                )
                view_entry["depth"] = depth_m
                view_entry["world_xyz"] = world_xyz
                view_entry["camera_meta"] = {
                    "camera": cam,
                    "image_shape": [int(rgb.shape[0]), int(rgb.shape[1])],
                    "intrinsics": intrinsics.tolist(),
                    "camera_to_world": T_odom_opt.tolist(),
                    "camera_to_env": T_env_opt.tolist(),
                    "camera_axes": "opencv",
                    "world_frame_id": WORLD_FRAME_ID,
                }
                heavy_artifact_names.append(artifact_name(cam, "depth"))
                heavy_artifact_names.append(artifact_name(cam, "world_xyz"))
                pending_geoms[cam] = GeometryObservation(
                    camera=cam,
                    step=next_step,
                    world_frame_id=WORLD_FRAME_ID,
                    rgb=rgb,
                    world_xyz=world_xyz,
                    depth_m=depth_m,
                    intrinsics=intrinsics,
                    camera_to_world=T_odom_opt,
                    up_direction=UP_DIRECTION,
                    camera_axes="opencv",
                )
            views[cam] = view_entry

        special_readings: dict[str, Any] = {}
        map_rgb: np.ndarray | None = None
        for skey in self.special:
            if skey not in frame:
                continue
            if skey == MAP_KEY:
                special_readings[skey] = self.map_reading(frame)
                raw_png = frame[MAP_KEY].get("image_png")
                if isinstance(raw_png, (bytes, bytearray)):
                    with Image.open(io.BytesIO(bytes(raw_png))) as img:
                        map_rgb = np.asarray(img.convert("RGB"), dtype=np.uint8)
            else:
                val = frame[skey]
                special_readings[skey] = (
                    np.asarray(val[0]).tolist() if hasattr(val, "shape") else deepcopy(val)
                )

        paths, view_specs, files = prepare_view_artifacts(self.env_state, views, step=next_step)
        measured = self.measured_state(frame)
        state_payload: dict[str, Any] = {
            "step_idx": next_step,
            "world_frame_id": WORLD_FRAME_ID,
            "exam_frame": measured["exam_frame"],
            "simulation_time_s": measured["simulation_time_s"],
            "step_budget": measured["step_budget"],
            "base_pose_odom": measured["base_pose_odom"],
            "arms": measured["arms"],
            "robots": measured["robots"],
            "artifacts": paths,
            "view_specs": view_specs,
            "special_sensors": {
                k: ("<navigation_map_available>" if k == MAP_KEY else v)
                for k, v in special_readings.items()
            },
        }

        with self.env_state.record_step(
            state=state_payload,
            command=command,
            result=result,
            elapsed_s=elapsed_s,
        ) as recorded_step:
            for artifact_filename, value in files:
                saved = self.env_state.save(artifact_filename, value, step=recorded_step)
                if saved is None:
                    raise RuntimeError(f"Failed to persist artifact {artifact_filename!r}")
            if map_rgb is not None:
                self.env_state.save("navigation_map.png", map_rgb, step=recorded_step)

        for cam, geom in pending_geoms.items():
            self._geom_cache[(recorded_step, cam)] = geom
        self._special_cache[recorded_step] = special_readings

        if heavy_artifact_names:
            self.env_state.prune_artifacts(
                tuple(heavy_artifact_names),
                step=recorded_step,
                keep_last=self.keep_last_depth_steps,
            )
            cutoff = recorded_step - self.keep_last_depth_steps
            for key in [k for k in self._geom_cache if k[0] <= cutoff]:
                self._geom_cache.pop(key, None)
            for step_k in [k for k in self._special_cache if k <= cutoff]:
                self._special_cache.pop(step_k, None)

        record = self.env_state.get(recorded_step)
        images: list[tuple[bytes, CameraMetadata]] = list(
            view_images(self.env_state, record, self.camera_order)
        )
        if "navigation_map.png" in record.artifacts:
            try:
                raw_map = self.env_state.load_bytes("navigation_map.png", step=recorded_step)
                images.append(
                    recorded_image(
                        raw_map,
                        record,
                        "navigation_map",
                        "navigation_map.png",
                        role="navigation_map",
                    )
                )
            except FileNotFoundError:
                pass

        return ToolResult.from_images(
            data=state_payload,
            images=images,
            recorded_step=recorded_step,
        )

    def get_observation(self, *, camera: str, step: int) -> GeometryObservation:
        """Implement upstream ``components.tools.rgbd.observation.ObservationProvider``."""
        record = self.env_state.get(step)
        resolved_step = record.step_idx
        cached = self._geom_cache.get((resolved_step, camera))
        if cached is not None:
            return cached

        if camera not in self.calibrated_rgbd_cameras:
            raise LookupError(
                f"Camera {camera!r} has no calibrated RGB-D stream; "
                f"available calibrated cameras: {self.calibrated_rgbd_cameras}"
            )

        rgb_name = artifact_name(camera, "rgb")
        depth_name = artifact_name(camera, "depth")
        world_name = artifact_name(camera, "world_xyz")
        meta_name = artifact_name(camera, "camera_meta")

        if not self.env_state.exists(rgb_name, step=resolved_step) or not self.env_state.exists(
            meta_name, step=resolved_step
        ):
            raise LookupError(
                f"Recorded observation for camera {camera!r} at step {resolved_step} is unavailable"
            )
        if not self.env_state.exists(depth_name, step=resolved_step) and not self.env_state.exists(
            world_name, step=resolved_step
        ):
            raise LookupError(
                f"Depth/world_xyz artifacts for step {resolved_step} were pruned; "
                "call observe() or query a recent step"
            )

        rgb = np.asarray(self.env_state.load(rgb_name, step=resolved_step), dtype=np.uint8)
        meta = self.env_state.load(meta_name, step=resolved_step)
        depth_m = (
            np.asarray(self.env_state.load(depth_name, step=resolved_step), dtype=np.float64)
            if self.env_state.exists(depth_name, step=resolved_step)
            else None
        )
        world_xyz = (
            np.asarray(self.env_state.load(world_name, step=resolved_step), dtype=np.float64)
            if self.env_state.exists(world_name, step=resolved_step)
            else None
        )
        intrinsics = np.asarray(meta["intrinsics"], dtype=np.float64)
        cam2world = orthonormalize_transform(np.asarray(meta["camera_to_world"], dtype=np.float64))

        obs = GeometryObservation(
            camera=camera,
            step=resolved_step,
            world_frame_id=str(meta.get("world_frame_id", WORLD_FRAME_ID)),
            rgb=rgb,
            world_xyz=world_xyz,
            depth_m=depth_m,
            intrinsics=intrinsics,
            camera_to_world=cam2world,
            up_direction=UP_DIRECTION,
            camera_axes="opencv",
        )
        self._geom_cache[(resolved_step, camera)] = obs
        return obs

    def read_special_sensor(
        self, path: str | None = None, *, refresh: bool = False
    ) -> dict[str, Any]:
        """Read an authorized non-camera sensor (such as Supermarket barcode scanner)."""
        available = self.non_map_special_sensors
        if not available:
            raise KeyError("No authorized special non-map sensors exist in this scene")
        target = path or available[0]
        if target not in available:
            raise KeyError(
                f"Sensor {target!r} is not authorized; available: {available}"
            )
        if refresh or self.env_state.latest_step is None:
            self.capture_observation(command={"action": "read_scanner", "path": target})
        step = self.env_state.latest_step
        assert step is not None
        readings = self._special_cache.get(step, {})
        if target not in readings:
            frame = self.read([target])
            raw = frame[target]
            value = np.asarray(raw[0]).tolist() if hasattr(raw, "shape") else deepcopy(raw)
        else:
            value = deepcopy(readings[target])
        return {"step_idx": step, "sensor": target, "value": value}
