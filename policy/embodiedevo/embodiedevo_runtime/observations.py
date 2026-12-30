"""Lossless PNG + ``arrays.npz`` + ``observation.json`` exporter (zero MP4/replay overhead)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from orchestrator.files import capture_writable_changes, write_json


def _json_safe(value: Any) -> Any:
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items() if not str(k).startswith("_")}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


class ObservationExporter:
    """Write numbered ``observations/000000/`` history directories for Codex offline inspection."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.resolve()
        self.obs_root = self.workspace / "observations"
        self.obs_root.mkdir(parents=True, exist_ok=True)
        self.seq = 0
        self.previous_writable: dict[str, str] = {}

    def export(
        self,
        obs: dict[str, Any],
        *,
        code: str | None = None,
        sources: list[dict[str, Any]] | None = None,
        stdout: str = "",
        stderr: str = "",
        result_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dest = self.obs_root / f"{self.seq:06d}"
        dest.mkdir(parents=True, exist_ok=True)
        rel_dir = dest.relative_to(self.workspace).as_posix()
        self.seq += 1

        image_paths: dict[str, str] = {}
        arrays: dict[str, np.ndarray] = {}
        cameras_meta: dict[str, Any] = {}

        for cam, cdata in (obs.get("cameras") or {}).items():
            rgb = cdata.get("rgb")
            if isinstance(rgb, np.ndarray):
                png_path = dest / f"current_cam_{cam}.png"
                Image.fromarray(np.asarray(rgb, dtype=np.uint8)).save(png_path, format="PNG")
                rel_png = png_path.relative_to(self.workspace).as_posix()
                image_paths[cam] = rel_png
                cameras_meta[cam] = {
                    "rgb_png": rel_png,
                    "shape_hw": [int(rgb.shape[0]), int(rgb.shape[1])],
                    "camera_axes": cdata.get("camera_axes", "opencv"),
                    "has_depth": "depth" in cdata,
                    "has_calibration": "intrinsics" in cdata and "camera_to_odom" in cdata,
                }
            if isinstance(cdata.get("depth"), np.ndarray):
                arrays[f"depth_{cam}"] = np.asarray(cdata["depth"], dtype=np.float32)
            if isinstance(cdata.get("intrinsics"), np.ndarray):
                arrays[f"intrinsics_{cam}"] = np.asarray(cdata["intrinsics"], dtype=np.float64)
                cameras_meta.setdefault(cam, {})["intrinsics"] = cdata["intrinsics"].tolist()
            if isinstance(cdata.get("camera_to_odom"), np.ndarray):
                arrays[f"camera_to_odom_{cam}"] = np.asarray(
                    cdata["camera_to_odom"], dtype=np.float64
                )
                cameras_meta.setdefault(cam, {})["camera_to_odom"] = cdata[
                    "camera_to_odom"
                ].tolist()

        if isinstance(obs.get("_navigation_map_png"), (bytes, bytearray)):
            map_png = dest / "current_navigation_map.png"
            map_png.write_bytes(bytes(obs["_navigation_map_png"]))
            image_paths["navigation_map"] = map_png.relative_to(self.workspace).as_posix()

        for rname, rinfo in (obs.get("robots") or {}).items():
            if rinfo.get("qpos"):
                arrays[f"qpos_{rname}"] = np.asarray(rinfo["qpos"], dtype=np.float64)

        if arrays:
            np.savez_compressed(dest / "arrays.npz", **arrays)

        obs_json = {
            "exam_frame": obs.get("exam_frame"),
            "simulation_time_s": obs.get("simulation_time_s"),
            "step_budget": obs.get("step_budget"),
            "base_pose_odom": obs.get("base_pose_odom"),
            "arms": _json_safe(obs.get("arms") or {}),
            "robots": _json_safe(obs.get("robots") or {}),
            "cameras": cameras_meta,
            "sensors": _json_safe(obs.get("sensors") or {}),
            "navigation_map": _json_safe(obs.get("navigation_map"))
            if "navigation_map" in obs
            else None,
        }
        write_json(dest / "observation.json", obs_json)

        if code is not None:
            (dest / "code.py").write_text(code, encoding="utf-8")
        if sources is not None:
            write_json(dest / "sources.json", sources)
        if stdout or code is not None:
            (dest / "stdout.txt").write_text(stdout, encoding="utf-8")
        if stderr or code is not None:
            (dest / "stderr.txt").write_text(stderr, encoding="utf-8")
        if result_meta is not None:
            write_json(dest / "result.json", _json_safe(result_meta))

        self.previous_writable = capture_writable_changes(
            self.workspace, dest, self.previous_writable
        )
        return {
            "observation_dir": rel_dir,
            "images": image_paths,
            "arrays_npz": f"{rel_dir}/arrays.npz" if arrays else None,
        }
