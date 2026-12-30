"""RoboRSIBench robot proxy exposing Fast-RUA's ``robot.*`` REPL API atop upstream ``DepthScene``."""

from __future__ import annotations

import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from rua_harness.benches.pose import shown_angles, turn_deg
from rua_harness.errors import Refused
from rua_harness.robot.results import (
    ArmStatus,
    CameraInfo,
    MaskList,
    Picture,
    Spot,
    Status,
    TaskInfo,
    Thing,
    mask_items,
)
from rua_harness.vision.cameras import Camera
from rua_harness.vision.overlay import render as render_overlay
from rua_harness.vision.rgbd import DepthScene, DepthView

from .bridge import SyncBridge
from .clients import MeteredSam3Client
from .motion import MotionMixin, invert_transform, pose7_to_matrix
from .navigation import MAP_KEY, NavigationMixin, planar_pose_of, planar_transform

CAMERA_CHANNELS = frozenset(
    {"rgb", "raw_rgb", "depth", "intrinsic_matrices", "pos_w", "quat_w_world"}
)


def _chassis_matrix(frame: dict[str, Any]) -> np.ndarray:
    value = frame.get("view/chassis", {}).get("chassis")
    if not value:
        return np.eye(4, dtype=np.float64)
    return planar_transform(value["x"], value["y"], value["yaw"])


class RoboRSIBenchRobot(MotionMixin, NavigationMixin):
    """Unified Fast-RUA ``robot`` object supporting Supermarket, Kitchen, and Lab embodiments."""

    def __init__(
        self,
        bridge: SyncBridge,
        *,
        task_name: str,
        instruction: str,
        sam3_client: MeteredSam3Client | None = None,
    ) -> None:
        self.bridge = bridge
        self.api = bridge.api
        self.task_name = task_name
        self.instruction = instruction
        self.robot_name = self.api.robot_name
        self.prefix = f"robot/{self.robot_name}/"
        self.blocked = False
        self.pending_pictures: list[tuple[np.ndarray, str]] = []
        self._start_poses: dict[str, tuple[tuple[float, float, float], np.ndarray]] = {}
        self.scene: DepthScene | None = None

        keys = set(self.api.policy_available_keys)
        references = [instruction]
        for name in ("instruction", "sensors", "environments"):
            path = Path.cwd() / "prompts" / f"{name}.md"
            if path.is_file():
                references.append(path.read_text(encoding="utf-8"))
        mentioned = set(
            re.findall(r"(?<![\w/])sensor/[\w.-]+/[\w./-]+(?<!\.)", "\n".join(references))
        )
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
        self.keys = keys

        self._configure_from_sim()

        if sam3_client is not None and self.calibrated_rgbd_cameras:
            self.scene = DepthScene(
                sam3_client.url,
                cams=list(self.calibrated_rgbd_cameras),
                check_cam=self._check_cam,
                client=sam3_client,
            )
            hands = {
                arm: (lambda a=arm: self._arm_tcp_odom(self.read(self.core), a))
                for arm in self.arms
            }
            self.scene.bind(self._depth_views, hands=hands)

    def _configure_from_sim(self) -> None:
        init_keys = self.core + [
            k
            for k in ("view/description", "view/kinematics", "exam/seed", "exam/tools")
            if k in self.keys
        ]
        info = self.read(init_keys)
        self.last_frame = info
        self.env_from_odom = _chassis_matrix(info)
        self.odom_from_env = invert_transform(self.env_from_odom)

        self.desc = info.get("view/description", {})
        self.tools = list(info.get("exam/tools", ()))
        self.period = self.desc.get("control_dt_s")
        self.names = list(self.desc.get("joint_names", ()))
        self.models = info.get("view/kinematics", {}).get("models", {})
        self.mobile = "view/chassis" in info
        self.kinematics_available = bool(
            info.get("view/kinematics", {}).get("kinematics_available", bool(self.models))
            and "view/arms" in info
        )
        self.navigation_available = bool(
            self.mobile and MAP_KEY in self.keys and "navigation.map" in self.tools
        )
        if self.navigation_available and MAP_KEY not in self.special:
            self.special.append(MAP_KEY)

        self.arms = sorted(
            info.get("view/arms", {}).get("robot", {}),
            key=lambda name: (name != "left", name != "right", name),
        )
        self.profiles = {}
        self.state_keys = list(self.core)
        if "view/description" in self.keys:
            self.state_keys.append("view/description")

        all_robots = {self.robot_name: self.desc, **self.desc.get("other_robots", {})}
        for rname, rdesc in all_robots.items():
            jnames = list(rdesc.get("joint_names", ()))
            self.profiles[rname] = {
                "embodiment": rdesc.get("embodiment"),
                "joint_names": jnames,
            }
            self.state_keys.extend(
                k
                for k in sorted(self.keys)
                if k.startswith(f"robot/{rname}/")
                and (
                    k.rsplit("/", 1)[-1] in ("qpos", "qvel", "target_qpos")
                    or ("/link/" in k and k.endswith("/pose"))
                )
            )
        self.state_keys = list(dict.fromkeys(self.state_keys))

        groups = {
            g["name"]: list(g.get("joint_names", ()))
            for g in self.desc.get("control_groups", ())
        }
        self.arm_indices = {}
        self.fingers = {}
        self.tcp2ee = {}
        for side in self.arms:
            model = self.models.get(side, {})
            joints = list(model.get("joint_names", groups.get(side + "_arm", ())))
            self.arm_indices[side] = [self.names.index(n) for n in joints if n in self.names]
            fingers = model.get("gripper", {})
            allowed = set(fingers) | set(
                self.desc.get("arm_frames", {}).get(side, {}).get("gripper_joints", ())
            )
            self.fingers[side] = {
                k: list(v) for k, v in fingers.items() if k in allowed and k in self.names
            }
            calib = self.desc.get("arm_frames", {}).get(side, {}).get("tcp2ee")
            self.tcp2ee[side] = (
                np.asarray(calib, dtype=np.float64)
                if calib is not None
                else np.eye(4, dtype=np.float64)
            )

        self.rgb_keys = sorted(
            k for k in self.keys if re.fullmatch(r"sensor/[^/]+/rgb", k)
        )
        self.cameras: list[str] = []
        self.calibrated_rgbd_cameras: list[str] = []
        self.image_keys: list[str] = []
        for rgb_key in self.rgb_keys:
            cam = rgb_key.split("/")[1]
            self.cameras.append(cam)
            self.image_keys.append(rgb_key)
            dkey = f"sensor/{cam}/depth"
            ckey = f"view/camera/{cam}"
            if dkey in self.keys:
                self.image_keys.append(dkey)
            if ckey in self.keys:
                self.image_keys.append(ckey)
            if dkey in self.keys and ckey in self.keys:
                self.calibrated_rgbd_cameras.append(cam)
        self.image_keys = list(dict.fromkeys(self.image_keys))

        for arm in self.arms:
            tcp = self._arm_tcp_odom(info, arm)
            self._start_poses[arm] = (
                tuple(float(v) for v in tcp[:3, 3]),
                tcp[:3, :3].copy(),
            )

    def reset_cache(self) -> None:
        self.blocked = False
        self.pending_pictures.clear()
        self._configure_from_sim()

    def shutdown(self) -> None:
        if self.scene is not None:
            self.scene.close()
            self.scene = None

    def base_pose_odom(self) -> tuple[float, float, float]:
        if not self.mobile:
            return (0.0, 0.0, 0.0)
        frame = self.read(["view/chassis"])
        return planar_pose_of(self.odom_from_env @ _chassis_matrix(frame))

    def _check_cam(self, cam: str) -> str:
        if cam in self.cameras:
            return cam
        stripped = cam.removeprefix("cam_")
        if stripped in self.cameras:
            return stripped
        raise Refused(f"camera must be one of {', '.join(self.cameras)}, not {cam!r}")

    def _approx_robot_mask(self, camera: Camera, frame: dict[str, Any]) -> np.ndarray:
        """Synthesize a lightweight approximate robot mask from wrist TCP & link poses."""
        mask = np.zeros((camera.height, camera.width), dtype=bool)
        points: list[np.ndarray] = []
        raw_arms = frame.get("view/arms", {}).get("robot", {})
        for arm in self.arms:
            if arm in raw_arms:
                tcp = self._arm_tcp_odom(frame, arm)
                points.append(tcp[:3, 3])
        for key, val in frame.items():
            if "/link/" in key and key.endswith("/pose") and hasattr(val, "__len__"):
                try:
                    arr = np.asarray(val, dtype=np.float64).reshape(-1)
                    if arr.size >= 3:
                        p_odom = (self.odom_from_env @ np.array([arr[0], arr[1], arr[2], 1.0]))[:3]
                        points.append(p_odom)
                except Exception:
                    continue
        if not points:
            return mask
        pxs, depths = camera.project(np.stack(points, axis=0))
        mask_u8 = np.zeros((camera.height, camera.width), dtype=np.uint8)
        for (u, v), d in zip(pxs, depths):
            if d > 0.05 and 0 <= u < camera.width and 0 <= v < camera.height:
                radius = max(8, min(28, int(round(12.0 / max(d, 0.25)))))
                cv2.circle(mask_u8, (int(round(u)), int(round(v))), radius, 255, -1)
        return mask_u8 > 0

    def _camera_from_frame(self, cam: str, frame: dict[str, Any], h: int, w: int) -> Camera:
        calib = frame[f"view/camera/{cam}"]
        K = np.asarray(calib["intrinsics"], dtype=np.float64)
        T_env_opt = np.eye(4, dtype=np.float64)
        T_env_opt[:3, :3] = np.asarray(calib["optical_rotation_env"], dtype=np.float64)
        T_env_opt[:3, 3] = np.asarray(calib["optical_position_env"], dtype=np.float64)
        T_odom_opt = self.odom_from_env @ T_env_opt
        # Native upstream Camera.from_cv converts OpenCV (+X right, +Y down, +Z forward)
        # to rua_harness OpenGL (+X right, +Y up, -Z forward).
        return Camera.from_cv(cam, K, T_odom_opt, w, h)

    def _depth_views(
        self, cams: list[str], *, ref: str | None = None
    ) -> dict[str, DepthView]:
        req_keys = list(self.core)
        for cam in cams:
            req_keys.append(f"sensor/{cam}/rgb")
            if f"sensor/{cam}/depth" in self.keys:
                req_keys.append(f"sensor/{cam}/depth")
            if f"view/camera/{cam}" in self.keys:
                req_keys.append(f"view/camera/{cam}")
        frame = self.read(req_keys, ref=ref)
        self.last_frame = frame
        step = int(frame.get("exam/frame") or 0)

        out: dict[str, DepthView] = {}
        for cam in cams:
            rgb = np.asarray(frame[f"sensor/{cam}/rgb"][0, ..., :3], dtype=np.uint8)
            h, w = int(rgb.shape[0]), int(rgb.shape[1])
            dkey = f"sensor/{cam}/depth"
            ckey = f"view/camera/{cam}"
            if dkey in frame and ckey in frame:
                depth = np.asarray(frame[dkey][0], dtype=np.float32)
                if depth.ndim == 3:
                    depth = depth[..., 0]
                cam_model = self._camera_from_frame(cam, frame, h, w)
                rmask = self._approx_robot_mask(cam_model, frame)
                out[cam] = DepthView(
                    cam=cam,
                    image=rgb,
                    depth=depth,
                    camera=cam_model,
                    robot=rmask,
                    step=step,
                    frame_id=f"{cam}_f{step}",
                )
        return out

    def capture_rgb_views(self, *, ref: str | None = None) -> dict[str, np.ndarray]:
        req = [f"sensor/{cam}/rgb" for cam in self.cameras]
        frame = self.read(req, ref=ref)
        return {
            cam: np.asarray(frame[f"sensor/{cam}/rgb"][0, ..., :3], dtype=np.uint8)
            for cam in self.cameras
        }

    # ------------------------------------------------------------------
    # Public Fast-RUA REPL API (``robot.*``)
    # ------------------------------------------------------------------

    def status(self) -> Status:
        frame = self.read(self.core)
        self.last_frame = frame
        budget = frame.get("exam/step_budget") or {}
        q = self._qpos(frame)
        arms_status: dict[str, ArmStatus] = {}
        for arm in self.arms:
            tcp = self._arm_tcp_odom(frame, arm)
            at = tuple(float(v) for v in tcp[:3, 3])
            opening = self._arm_gripper_opening(frame, arm)
            s_xyz, s_rot = self._start_poses.get(arm, (at, tcp[:3, :3]))
            arms_status[arm] = ArmStatus(
                arm=arm,
                at=at,
                angles=shown_angles(tcp[:3, :3]),
                gripper=opening,
                goal=opening,
                holding=None,
                joints=tuple(float(q[i]) for i in self.arm_indices[arm]),
                home_dist_m=float(np.linalg.norm(np.subtract(at, s_xyz))),
                home_turn_deg=float(turn_deg(tcp[:3, :3], s_rot)),
                point="TCP",
            )
        return Status(
            step=budget.get("used"),
            step_limit=budget.get("limit"),
            arms=arms_status,
        )

    def task(self) -> TaskInfo:
        frame = self.read(self.core)
        budget = frame.get("exam/step_budget") or {}
        start = {
            arm: (xyz, shown_angles(rot)) for arm, (xyz, rot) in self._start_poses.items()
        }
        return TaskInfo(
            instruction=self.instruction,
            step=budget.get("used"),
            step_limit=budget.get("limit"),
            start=start,
            task_name=self.task_name,
            point="TCP",
        )

    def camera(self, cam: str) -> CameraInfo:
        name = self._check_cam(cam)
        views = self._depth_views([name])
        if name not in views:
            raise Refused(f"camera {name!r} has no calibration/depth")
        return views[name].camera.info()

    def look(
        self,
        cams: str | list[str] | None = None,
        *,
        crop: tuple[float, float, float, float] | None = None,
        zoom: float | None = None,
        grid: bool = False,
        marks: list[tuple[float, float]] | None = None,
        masks: Any = None,
    ) -> Picture:
        """Capture one or more camera RGB pictures (with optional grid/marks/masks) for the next turn."""
        if cams is None:
            chosen = list(self.cameras)
        elif isinstance(cams, str):
            chosen = [self._check_cam(cams)]
        else:
            chosen = [self._check_cam(c) for c in cams]

        rgbs = self.capture_rgb_views()
        items = mask_items(masks)
        all_notes: list[str] = []
        for cam in chosen:
            outlines = [
                (m.pixels, f"#{m.id} {m.label}".strip())
                for m in items
                if getattr(m, "cam", None) == cam and hasattr(m, "pixels")
            ]
            rendered, notes = render_overlay(
                rgbs[cam],
                cam=cam,
                grid=grid,
                marks=marks,
                outlines=outlines or None,
                crop=crop,
                zoom=zoom,
            )
            all_notes.extend(notes)
            self.pending_pictures.append((rendered, f"{cam} camera"))
        return Picture(cams=chosen, what=", ".join(chosen), notes=all_notes)

    def find(
        self,
        cam: str,
        text: str | None = None,
        *,
        at: tuple[float, float] | None = None,
        points: Any = None,
        labels: Any = None,
        box: Any = None,
    ) -> MaskList:
        """Segment objects in ``cam`` via metered upstream ``DepthScene`` + SAM3."""
        if self.scene is None:
            raise Refused("SAM3 segmentation is unavailable (no calibrated RGB-D or SAM3 server)")
        return self.scene.find(
            self._check_cam(cam), text=text, at=at, points=points, labels=labels, box=box
        )

    def measure(self, target: Any, *, cams: str | list[str] = "auto") -> Thing:
        """Measure 3D ``Thing`` coordinates in odom via upstream ``DepthScene.measure``."""
        if self.scene is None:
            raise Refused("3D SAM3 measurement is unavailable")
        return self.scene.measure(target, cams=cams)

    def point(self, cam: str, xy: tuple[float, float]) -> Spot:
        """Back-project one pixel ``(x, y)`` (col, row) to 3D odom via upstream ``DepthView``."""
        name = self._check_cam(cam)
        views = self._depth_views([name])
        if name not in views:
            return Spot(None, name, (float(xy[0]), float(xy[1])), "depth", warning="no calibrated depth")
        v = views[name]
        x, y = float(xy[0]), float(xy[1])
        d = v.depth_at((x, y))
        if d is None:
            return Spot(None, name, (x, y), "depth", warning="invalid depth at pixel")
        pt = v.back_project(np.array([x]), np.array([y]), np.array([d]))[0]
        return Spot(
            tuple(float(c) for c in pt),
            name,
            (x, y),
            "depth",
            mm_per_px=round(1000.0 * d / v.camera.fx, 2),
        )

    def read_scanner(self, path: str | None = None) -> dict[str, Any]:
        """Read authorized Supermarket barcode scanner (or other special non-map sensor)."""
        available = [k for k in self.special if k != MAP_KEY]
        if not available:
            raise Refused("No authorized scanner sensor in this scene")
        target = path or available[0]
        if target not in available:
            raise Refused(f"Sensor {target!r} is not authorized; available: {available}")
        frame = self.read([target])
        raw = frame[target]
        val = np.asarray(raw[0]).tolist() if hasattr(raw, "shape") else deepcopy(raw)
        return {"sensor": target, "value": val}
