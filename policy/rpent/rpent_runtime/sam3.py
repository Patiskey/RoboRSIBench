"""Optional operator-managed SAM3 Segmenter metered through ``api.model.request``.

Default operation requires zero external GPU services: if ``ports.json`` is
absent or does not configure ``"sam3"``, ``load_optional_sam3`` returns ``None``
and the toolkit runs pure calibrated RGB-D (``back_project``,
``sample_world_xyz``, ``query_world_map``).

When ``ports.json`` specifies ``{"sam3": <port>}``, ``RoboRSIBenchSam3Segmenter``
implements upstream RPent's ``Segmenter`` and ``BatchSegmenter`` protocols,
automatically activating native ``components.tools.rgbd.segment`` while metering
every POST inference call through ``api.model.request(role="vision", model="sam3")``.
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from components.models.sam3.client import Sam3Client, Sam3Result

from . import ROOT
from .bridge import MeteredHttpSession, SyncBridge


def _decode_png_mask(mask_b64: str) -> np.ndarray:
    raw = base64.b64decode(mask_b64, validate=True)
    with Image.open(io.BytesIO(raw)) as img:
        arr = np.asarray(img)
    if arr.ndim == 3:
        arr = arr[..., 0]
    return arr > 0


class RoboRSIBenchSam3Segmenter:
    """Metered loopback SAM3 client implementing RPent's ``Segmenter`` & ``BatchSegmenter``.

    Supports both:
    - Upstream RPent SAM3 HTTP RPC (``POST /call`` with ``sam3.segment`` / ``sam3.segment_texts``)
    - ASPIRE ``cap_harness`` SAM3 HTTP service (``POST /segment``) when ``protocol="aspire"``
      or when ``/call`` returns HTTP 404.
    """

    def __init__(
        self,
        port: int,
        bridge: SyncBridge,
        *,
        host: str = "127.0.0.1",
        timeout_s: float = 120.0,
        protocol: str = "auto",
    ):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError(f"Invalid SAM3 TCP port: {port!r}")
        if protocol not in ("auto", "rpent_rpc", "aspire"):
            raise ValueError(f"Invalid sam3 protocol: {protocol!r}")
        self._base_url = f"http://{host}:{port}"
        self._timeout_s = float(timeout_s)
        self._protocol = protocol
        self._session = MeteredHttpSession(bridge, "sam3", role="vision")

    def close(self) -> None:
        self._session.close()

    def _call_rpent_rpc(self, method: str, kwargs: dict[str, Any]) -> Any:
        resp = self._session.post(
            f"{self._base_url}/call",
            json={"method": method, "args": [], "kwargs": kwargs, "session_id": None},
            timeout=self._timeout_s,
        )
        if resp.status_code == 404:
            raise FileNotFoundError("SAM3 endpoint does not serve RPent /call RPC")
        if not 200 <= resp.status_code < 300:
            raise RuntimeError(
                f"SAM3 RPC failed with HTTP {resp.status_code}: {resp.text[:200]}"
            )
        payload = resp.json()
        if not isinstance(payload, dict) or not payload.get("ok"):
            raise RuntimeError(f"SAM3 RPC error: {payload}")
        return payload.get("result")

    def _call_aspire_rest(
        self,
        image: bytes,
        *,
        text_prompt: str | None,
        point: list[int] | None,
        min_score: float,
    ) -> Sam3Result:
        body: dict[str, Any] = {
            "image_png_b64": base64.b64encode(image).decode("ascii"),
            "min_score": float(min_score),
        }
        if text_prompt:
            body["prompt"] = text_prompt
            endpoint = "/segment_text"
        elif point is not None:
            # ASPIRE /segment_point takes (u, v) or [row, col]; pass standard point payload.
            body["point_rc"] = [int(point[0]), int(point[1])]
            endpoint = "/segment_point"
        else:
            raise ValueError("segment requires text_prompt or point")

        resp = self._session.post(
            f"{self._base_url}{endpoint}",
            json=body,
            timeout=self._timeout_s,
        )
        if resp.status_code == 404:
            resp = self._session.post(
                f"{self._base_url}/segment",
                json=body,
                timeout=self._timeout_s,
            )
        if not 200 <= resp.status_code < 300:
            raise RuntimeError(
                f"SAM3 HTTP failed with HTTP {resp.status_code}: {resp.text[:200]}"
            )
        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError(f"Invalid SAM3 HTTP payload: {type(data).__name__}")
        if "found" in data:
            return Sam3Client._decode_result(data)

        candidates = data.get("segmentations") or data.get("masks") or []
        if not candidates:
            return Sam3Result(found=False, reason=str(data.get("error") or "no mask found"))
        best = max(candidates, key=lambda c: float(c.get("score", 0.0)))
        score = float(best.get("score", 0.0))
        if score < min_score:
            return Sam3Result(found=False, score=score, reason="below min_score")
        mask_b64 = best.get("mask_png_base64") or best.get("mask_png_b64")
        if not isinstance(mask_b64, str) or not mask_b64:
            raise RuntimeError("SAM3 candidate omitted PNG mask")
        mask = _decode_png_mask(mask_b64)
        box = best.get("box") or best.get("bbox")
        return Sam3Result(
            found=True,
            score=score,
            box=[float(v) for v in box] if isinstance(box, list) and len(box) == 4 else None,
            mask=mask,
            mask_shape=(int(mask.shape[0]), int(mask.shape[1])),
        )

    def segment(
        self,
        image: bytes,
        *,
        text_prompt: str | None = None,
        point: list[int] | None = None,
        min_score: float = 0.2,
    ) -> Sam3Result:
        """Segment one RGB PNG frame via text prompt or positive ``[row, col]`` point."""
        prompt = text_prompt.strip() if isinstance(text_prompt, str) else None
        if bool(prompt) == (point is not None):
            raise ValueError("segment requires exactly one of text_prompt or point")
        if self._protocol == "aspire":
            return self._call_aspire_rest(
                image, text_prompt=prompt, point=point, min_score=min_score
            )

        kwargs: dict[str, Any] = {
            "image_base64": base64.b64encode(image).decode("ascii"),
            "min_score": float(min_score),
        }
        if prompt:
            kwargs["text_prompt"] = prompt
        else:
            assert point is not None
            kwargs["point"] = [int(point[0]), int(point[1])]
        try:
            payload = self._call_rpent_rpc("sam3.segment", kwargs)
            return Sam3Client._decode_result(payload)
        except FileNotFoundError:
            if self._protocol == "rpent_rpc":
                raise
            self._protocol = "aspire"
            return self._call_aspire_rest(
                image, text_prompt=prompt, point=point, min_score=min_score
            )

    def segment_texts(
        self,
        image: bytes,
        prompts: list[str],
        *,
        min_score: float = 0.2,
    ) -> list[Sam3Result]:
        """Batch-segment multiple text prompts on a single PNG frame."""
        cleaned = [p.strip() for p in prompts if isinstance(p, str) and p.strip()]
        if not cleaned:
            raise ValueError("prompts must be a non-empty list of strings")
        if self._protocol == "aspire":
            return [
                self.segment(image, text_prompt=p, min_score=min_score) for p in cleaned
            ]
        try:
            payload = self._call_rpent_rpc(
                "sam3.segment_texts",
                {
                    "image_base64": base64.b64encode(image).decode("ascii"),
                    "prompts": cleaned,
                    "min_score": float(min_score),
                },
            )
            if not isinstance(payload, list) or len(payload) != len(cleaned):
                raise RuntimeError("SAM3 batch response length mismatch")
            return [Sam3Client._decode_result(item) for item in payload]
        except (FileNotFoundError, RuntimeError):
            return [
                self.segment(image, text_prompt=p, min_score=min_score) for p in cleaned
            ]


def load_optional_sam3(
    bridge: SyncBridge, *, ports_path: Path | None = None
) -> RoboRSIBenchSam3Segmenter | None:
    """Return a metered SAM3 segmenter if ``ports.json`` configures ``sam3``, else ``None``."""
    path = ports_path or (ROOT / "ports.json")
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}")
    port = raw.get("sam3")
    if port is None:
        return None
    protocol = str(raw.get("sam3_protocol", "auto"))
    return RoboRSIBenchSam3Segmenter(port, bridge, protocol=protocol)
