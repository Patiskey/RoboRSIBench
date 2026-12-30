"""Frame-coherent observations, OpenCV optical depth back-projection, and frame cache."""

from __future__ import annotations

import base64
import io
import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from . import ephemeral_root
from .bridge import SyncBridge
from .embodiment import (
    MAP_KEY,
    Embodiment,
    chassis_matrix,
    invert_transform,
    matrix_to_pose_dict,
    planar_pose_of,
    pose7_to_matrix,
)

CAMERA_CHANNELS = frozenset(
    {"rgb", "raw_rgb", "depth", "intrinsic_matrices", "pos_w", "quat_w_world"}
)
PREVIEW_MAX_EDGE = 640


def _encode_png(rgb_uint8: np.ndarray, *, max_edge: int | None = None) -> tuple[bytes, float]:
    image = Image.fromarray(rgb_uint8[..., :3])
    scale = 1.0
    if max_edge is not None and max(image.width, image.height) > max_edge:
        orig_max = max(image.width, image.height)
        image.thumbnail((max_edge, max_edge))
        scale = max(image.width, image.height) / float(orig_max)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue(), scale


def _save_depth_mm_png(depth_m: np.ndarray, path: Path) -> None:
    arr = np.asarray(depth_m, dtype=np.float64)
    if arr.ndim == 3:
        arr = arr[..., 0]
    valid = np.isfinite(arr) & (arr > 0.0)
    mm = np.zeros(arr.shape, dtype=np.uint16)
    mm[valid] = np.clip(np.rint(arr[valid] * 1000.0), 1.0, 65535.0).astype(np.uint16)
    Image.fromarray(mm).save(path, format="PNG")


class Scene(Embodiment):
    """Manage frame-coherent reads, odom transforms, saved frames, and OpenCV back-projection."""

    def __init__(self, bridge: SyncBridge, task: str, language: str, *, ephemeral_dir: Path | None = None):
        self.bridge = bridge
        self.api = bridge.api
        self.task = task
        self.language = language
        self.ephemeral_dir = (ephemeral_dir or ephemeral_root()).resolve()
        self.frames_dir = self.ephemeral_dir / "frames"
        self.frames_dir.mkdir(parents=True, exist_ok=True)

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
        self._frame_seq = 0
        self._frame_cache: dict[str, dict[str, Any]] = {}
        self.latest_frame_id: str | None = None

    def reset_scene_cache(self) -> None:
        """Clear stale frame caches after a Playground reset and re-anchor odom."""
        self._frame_cache.clear()
        self.latest_frame_id = None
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
                entry["tcp_pose_odom"] = matrix_to_pose_dict(tcp_odom, frame="odom")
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

    def observe(self, *, ref: str | None = None, preview_max_edge: int = PREVIEW_MAX_EDGE) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Capture one coherent frame, save full-res files to ephemeral storage, return JSON + previews."""
        keys = self.state_keys + self.image_keys + self.special
        frame = self.read(keys, ref=ref)
        self.last = frame

        self._frame_seq += 1
        exam_frame = frame.get("exam/frame", 0)
        frame_id = f"f{self._frame_seq:04d}_step{exam_frame}"
        folder = self.frames_dir / frame_id
        folder.mkdir(parents=True, exist_ok=True)

        cameras_meta: dict[str, Any] = {}
        depths_mem: dict[str, np.ndarray] = {}
        images_blocks: list[dict[str, Any]] = []
        attachments: list[dict[str, Any]] = []

        for rgb_key in self.rgb_keys:
            cam = rgb_key.split("/")[1]
            rgb = np.asarray(frame[rgb_key][0, ..., :3], dtype=np.uint8)
            full_png, _ = _encode_png(rgb, max_edge=None)
            rgb_path = folder / f"{cam}.png"
            rgb_path.write_bytes(full_png)

            preview_png, scale = _encode_png(rgb, max_edge=preview_max_edge)
            images_blocks.append(
                {
                    "type": "image",
                    "mimeType": "image/png",
                    "data": base64.b64encode(preview_png).decode("ascii"),
                    "camera": cam,
                    "raw_bytes": preview_png,
                }
            )
            attachments.append(
                {
                    "camera": cam,
                    "content_index": len(images_blocks),  # 1-based after text block at index 0
                    "full_resolution": [int(rgb.shape[1]), int(rgb.shape[0])],
                    "preview_scale": round(scale, 4),
                    "saved_rgb_rel": f"{frame_id}/{cam}.png",
                }
            )

            cam_info: dict[str, Any] = {
                "width": int(rgb.shape[1]),
                "height": int(rgb.shape[0]),
                "saved_rgb_rel": f"{frame_id}/{cam}.png",
                "has_depth": False,
                "has_calibration": False,
            }
            depth_key = f"sensor/{cam}/depth"
            if depth_key in frame:
                depth = np.asarray(frame[depth_key][0], dtype=np.float64)
                if depth.ndim == 3:
                    depth = depth[..., 0]
                depths_mem[cam] = depth
                _save_depth_mm_png(depth, folder / f"{cam}_depth.png")
                cam_info["has_depth"] = True
                cam_info["saved_depth_mm_rel"] = f"{frame_id}/{cam}_depth.png"

            calib_key = f"view/camera/{cam}"
            if calib_key in frame:
                calib = frame[calib_key]
                T_env_opt = np.eye(4, dtype=np.float64)
                T_env_opt[:3, :3] = np.asarray(calib["optical_rotation_env"], dtype=np.float64)
                T_env_opt[:3, 3] = np.asarray(calib["optical_position_env"], dtype=np.float64)
                T_odom_opt = self.odom_from_env @ T_env_opt
                cam_info["has_calibration"] = True
                cam_info["intrinsics"] = np.asarray(calib["intrinsics"], dtype=np.float64).tolist()
                cam_info["T_odom_opt"] = T_odom_opt.tolist()
                cam_info["T_env_opt"] = T_env_opt.tolist()
                cam_info["camera_convention"] = "opencv_optical_x_right_y_down_z_forward"
            cameras_meta[cam] = cam_info

        special_readings: dict[str, Any] = {}
        for skey in self.special:
            if skey not in frame:
                continue
            if skey == MAP_KEY:
                map_png = frame[MAP_KEY].get("image_png")
                reading = self.map_reading(frame)
                special_readings[skey] = reading
                if isinstance(map_png, (bytes, bytearray)):
                    (folder / "navigation_map.png").write_bytes(bytes(map_png))
                    images_blocks.append(
                        {
                            "type": "image",
                            "mimeType": "image/png",
                            "data": base64.b64encode(bytes(map_png)).decode("ascii"),
                            "camera": "navigation_map",
                            "raw_bytes": bytes(map_png),
                        }
                    )
                    attachments.append(
                        {
                            "camera": "navigation_map",
                            "content_index": len(images_blocks),
                            "saved_rgb_rel": f"{frame_id}/navigation_map.png",
                        }
                    )
            else:
                val = frame[skey]
                special_readings[skey] = (
                    np.asarray(val[0]).tolist() if hasattr(val, "shape") else deepcopy(val)
                )

        state = self.measured_state(frame)
        meta = {
            "frame_id": frame_id,
            "state": state,
            "cameras": cameras_meta,
            "attachments": attachments,
            "special_sensor_keys": sorted(special_readings),
            "frames_root_hint": f"frames/{frame_id}",
        }
        (folder / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        self._frame_cache[frame_id] = {
            "meta": meta,
            "depths": depths_mem,
            "special": special_readings,
        }
        # Keep the last 16 frames in RAM; older frames remain on disk under ephemeral_dir/frames.
        if len(self._frame_cache) > 16:
            oldest = next(iter(self._frame_cache))
            if oldest != frame_id:
                self._frame_cache.pop(oldest, None)
        self.latest_frame_id = frame_id
        return meta, images_blocks

    def read_sensor(self, path: str) -> dict[str, Any]:
        if path not in self.special:
            raise KeyError(
                f"Sensor path {path!r} is not authorized or advertised; available: {self.special}"
            )
        if self.latest_frame_id is None or self.latest_frame_id not in self._frame_cache:
            self.observe()
        assert self.latest_frame_id is not None
        cached = self._frame_cache[self.latest_frame_id]["special"]
        if path not in cached:
            raise KeyError(f"Sensor path {path!r} missing from frame {self.latest_frame_id}")
        return {
            "frame_id": self.latest_frame_id,
            "path": path,
            "value": deepcopy(cached[path]),
        }

    def _load_frame_depth_and_cam(self, frame_id: str, camera: str) -> tuple[np.ndarray, dict[str, Any]]:
        if frame_id in self._frame_cache:
            entry = self._frame_cache[frame_id]
            cam_info = entry["meta"]["cameras"].get(camera)
            if cam_info is None:
                raise ValueError(f"Unknown camera {camera!r} in frame {frame_id!r}")
            if camera not in entry["depths"] or not cam_info.get("has_calibration"):
                raise ValueError(f"Camera {camera!r} lacks calibrated depth in frame {frame_id!r}")
            return entry["depths"][camera], cam_info

        folder = self.frames_dir / frame_id
        meta_path = folder / "meta.json"
        if not meta_path.is_file():
            raise ValueError(f"Unknown frame_id {frame_id!r}; call robot_observe first")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        cam_info = meta["cameras"].get(camera)
        if cam_info is None or not cam_info.get("has_depth") or not cam_info.get("has_calibration"):
            raise ValueError(f"Camera {camera!r} lacks calibrated depth in frame {frame_id!r}")
        with Image.open(folder / f"{camera}_depth.png") as img:
            depth_m = np.asarray(img, dtype=np.float64) / 1000.0
        return depth_m, cam_info

    def pixel_to_position(
        self,
        frame_id: str,
        selections: list[dict[str, Any]],
        *,
        depth_window_radius: int = 1,
    ) -> dict[str, Any]:
        """Back-project full-resolution pixels into odom using OpenCV optical geometry.

        RoboRSIBench publishes camera poses in OpenCV optical convention (+X right,
        +Y down, +Z forward), so p_opt = [(u - cx)/fx * z, (v - cy)/fy * z, z] with
        NO sign flips on Y or Z.
        """
        if not self.depth_localization_available:
            raise PermissionError("Depth localization is unavailable (no calibrated RGB-D camera)")
        if type(depth_window_radius) is not int or not 0 <= depth_window_radius <= 5:
            raise ValueError("depth_window_radius must be an integer in [0, 5]")
        if not isinstance(selections, list) or not 1 <= len(selections) <= 32:
            raise ValueError("selections must be a list of 1..32 {camera, u, v} objects")

        points: list[dict[str, Any]] = []
        for item in selections:
            if not isinstance(item, dict) or set(item) != {"camera", "u", "v"}:
                raise ValueError("Each selection must have exact keys camera, u, v")
            camera = str(item["camera"])
            u, v = float(item["u"]), float(item["v"])
            depth, cam_info = self._load_frame_depth_and_cam(frame_id, camera)
            height, width = depth.shape[:2]
            if not (0.0 <= u < width and 0.0 <= v < height):
                raise ValueError(f"Pixel ({u}, {v}) outside {width}x{height} for camera {camera!r}")
            iu, iv = int(round(u)), int(round(v))
            iu = min(max(iu, 0), width - 1)
            iv = min(max(iv, 0), height - 1)
            r = depth_window_radius
            window = depth[max(0, iv - r) : iv + r + 1, max(0, iu - r) : iu + r + 1]
            valid = window[np.isfinite(window) & (window > 0.0)]
            if valid.size == 0:
                points.append(
                    {
                        "camera": camera,
                        "u": u,
                        "v": v,
                        "valid": False,
                        "reason": "no valid depth near pixel",
                    }
                )
                continue
            z = float(np.median(valid))
            K = np.asarray(cam_info["intrinsics"], dtype=np.float64)
            p_opt = np.array(
                [
                    (u - K[0, 2]) / K[0, 0] * z,
                    (v - K[1, 2]) / K[1, 1] * z,
                    z,
                ],
                dtype=np.float64,
            )
            T_odom_opt = np.asarray(cam_info["T_odom_opt"], dtype=np.float64)
            p_odom = T_odom_opt[:3, :3] @ p_opt + T_odom_opt[:3, 3]
            points.append(
                {
                    "camera": camera,
                    "u": u,
                    "v": v,
                    "valid": True,
                    "position_odom_m": [float(c) for c in p_odom],
                    "depth_m": z,
                    "depth_spread_m": float(valid.max() - valid.min()),
                    "frame": "odom",
                }
            )
        return {"frame_id": frame_id, "points": points}

    def project_odom_to_pixel(
        self, frame_id: str, camera: str, position_odom_m: list[float] | np.ndarray
    ) -> dict[str, Any] | None:
        """Inverse of pixel_to_position in OpenCV optical convention (useful for verification)."""
        _, cam_info = self._load_frame_depth_and_cam(frame_id, camera)
        T_odom_opt = np.asarray(cam_info["T_odom_opt"], dtype=np.float64)
        T_opt_odom = invert_transform(T_odom_opt)
        p_odom = np.asarray(position_odom_m, dtype=np.float64)
        p_opt = T_opt_odom[:3, :3] @ p_odom + T_opt_odom[:3, 3]
        if p_opt[2] <= 1e-6:
            return None
        K = np.asarray(cam_info["intrinsics"], dtype=np.float64)
        u = float(K[0, 0] * p_opt[0] / p_opt[2] + K[0, 2])
        v = float(K[1, 1] * p_opt[1] / p_opt[2] + K[1, 2])
        return {"u": u, "v": v, "depth_m": float(p_opt[2])}
