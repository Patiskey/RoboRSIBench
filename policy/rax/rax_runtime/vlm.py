"""Host-metered VLM perception and Exam terminal verification.

Prefers ``api.model.responses`` (OpenAI Responses API via RoboRSIBench's metered
gateway, supporting both official Codex credentials and custom loopback ``--upstream``
gateways without spawning a ``codex exec`` subprocess), with automatic fallback to
``api.model.call`` when ``api.model.responses`` is unavailable.
"""

from __future__ import annotations

import base64
import io
import json
import re
from typing import Any

from PIL import Image

from .bridge import SyncBridge
from .scene import Scene

MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 8 * 1024 * 1024
MAX_VLM_IMAGES = 6
_FENCED_JSON = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


def _extract_json(text: str) -> Any:
    value = text.strip()
    if value.startswith("```") and value.endswith("```"):
        value = value.split("\n", 1)[1][:-3].strip()
    try:
        return json.loads(value)
    except ValueError:
        for match in reversed(_FENCED_JSON.findall(text)):
            try:
                return json.loads(match.strip())
            except ValueError:
                continue
        start = value.find("{")
        end = value.rfind("}")
        if 0 <= start < end:
            return json.loads(value[start : end + 1])
        raise


def _extract_responses_text(body: dict[str, Any]) -> str:
    if isinstance(body.get("output_text"), str) and body["output_text"].strip():
        return body["output_text"].strip()
    chunks: list[str] = []
    for item in body.get("output") or ():
        if not isinstance(item, dict):
            continue
        if item.get("type") == "output_text" and isinstance(item.get("text"), str):
            chunks.append(item["text"])
            continue
        for part in item.get("content") or ():
            if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                txt = part.get("text")
                if isinstance(txt, str):
                    chunks.append(txt)
    return "\n".join(chunks).strip()


def _validate_and_normalize_image(raw: bytes, *, max_edge: int = 1024) -> tuple[bytes, str]:
    if not raw:
        raise ValueError("Empty image payload")
    with Image.open(io.BytesIO(raw)) as img:
        fmt = (img.format or "").upper()
        if fmt not in ("PNG", "JPEG"):
            raise ValueError(f"Unsupported image format {fmt!r}; expected PNG or JPEG")
        if len(raw) <= MAX_IMAGE_BYTES and max(img.width, img.height) <= max_edge:
            mime = "image/jpeg" if fmt == "JPEG" else "image/png"
            return raw, mime
        rgb = img.convert("RGB")
        rgb.thumbnail((max_edge, max_edge))
        buf = io.BytesIO()
        rgb.save(buf, format="PNG")
        data = buf.getvalue()
        mime = "image/png"
        if len(data) > MAX_IMAGE_BYTES:
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=85)
            data = buf.getvalue()
            mime = "image/jpeg"
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError(f"Image exceeds {MAX_IMAGE_BYTES} byte cap even after downscaling")
        return data, mime


class VlmService:
    """Route RAX ``vlm_generate`` calls and Exam visual verification through the host gateway."""

    def __init__(self, bridge: SyncBridge, scene: Scene):
        self.bridge = bridge
        self.scene = scene

    def _resolve_images(self, images: list[dict[str, Any]] | None) -> list[tuple[bytes, str]]:
        if not images:
            return []
        if not isinstance(images, list) or len(images) > MAX_VLM_IMAGES:
            raise ValueError(f"images must be a list of at most {MAX_VLM_IMAGES} entries")
        blobs: list[tuple[bytes, str]] = []
        total = 0
        for item in images:
            if not isinstance(item, dict):
                raise ValueError("Each image entry must be an object")
            if "frame_id" in item and "camera" in item:
                frame_id = str(item["frame_id"])
                camera = str(item["camera"])
                if "/" in frame_id or "\\" in frame_id or ".." in frame_id:
                    raise ValueError(f"Invalid frame_id: {frame_id!r}")
                if "/" in camera or "\\" in camera or ".." in camera:
                    raise ValueError(f"Invalid camera name: {camera!r}")
                path = (self.scene.frames_dir / frame_id / f"{camera}.png").resolve()
                if not path.is_relative_to(self.scene.frames_dir) or not path.is_file():
                    raise FileNotFoundError(
                        f"Saved frame image not found: {frame_id}/{camera}.png"
                    )
                raw = path.read_bytes()
            elif "data" in item:
                mime = str(item.get("mimeType") or "image/png").lower()
                if mime not in ("image/png", "image/jpeg", "image/jpg"):
                    raise ValueError(f"Unsupported mimeType: {mime!r}")
                raw = base64.b64decode(str(item["data"]), validate=True)
            else:
                raise ValueError(
                    "Each image entry must specify either {frame_id, camera} or {mimeType, data}"
                )
            norm, norm_mime = _validate_and_normalize_image(raw)
            total += len(norm)
            if total > MAX_TOTAL_IMAGE_BYTES:
                raise ValueError(f"Total image payload exceeds {MAX_TOTAL_IMAGE_BYTES} bytes")
            blobs.append((norm, norm_mime))
        return blobs

    def _invoke_gateway(
        self,
        *,
        prompt: str,
        system_text: str,
        blobs: list[tuple[bytes, str]],
        response_format: str,
        role: str,
        timeout_s: float,
    ) -> tuple[Any, str]:
        """Call ``api.model.responses`` if available, else fall back to ``api.model.call``."""
        model_ns = self.bridge.api.model
        if hasattr(model_ns, "responses"):
            content: list[dict[str, Any]] = [{"type": "input_text", "text": prompt}]
            for raw, mime in blobs:
                b64 = base64.b64encode(raw).decode("ascii")
                content.append(
                    {
                        "type": "input_image",
                        "image_url": f"data:{mime};base64,{b64}",
                    }
                )
            req_body: dict[str, Any] = {
                "instructions": system_text,
                "input": [{"role": "user", "content": content}],
                "store": False,
            }
            payload_bytes = json.dumps(req_body, ensure_ascii=False).encode("utf-8")
            reply = self.bridge.call(
                model_ns.responses(
                    body_json_attachment=True,
                    images=[payload_bytes],
                    role=role,
                    timeout_s=timeout_s,
                )
            ).result
            if not isinstance(reply, dict) or reply.get("status") != 200:
                err = (reply or {}).get("body", {}).get("error") if isinstance(reply, dict) else reply
                raise RuntimeError(f"Host Responses API failed: {err}")
            text = _extract_responses_text(reply.get("body") or {})
            parsed = _extract_json(text) if response_format == "json" else text
            return parsed, "api.model.responses"

        raw_reply = self.bridge.call(
            model_ns.call(
                text=prompt,
                system=system_text,
                response_format=response_format,
                role=role,
                timeout_s=timeout_s,
                images=[raw for raw, _ in blobs],
            )
        ).result
        return raw_reply, "api.model.call"

    def generate(
        self,
        prompt: str,
        *,
        images: list[dict[str, Any]] | None = None,
        response_schema: dict[str, Any] | None = None,
        system: str | None = None,
        max_tokens: int = 1024,
        timeout_s: float = 120.0,
        role: str = "rax-vlm",
    ) -> dict[str, Any]:
        """Run one host-metered multimodal VLM call via the RoboRSIBench model gateway."""
        self.bridge.check_open()
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        if type(max_tokens) is not int or not 16 <= max_tokens <= 8192:
            raise ValueError("max_tokens must be an integer in [16, 8192]")

        blobs = self._resolve_images(images)
        eff_timeout = min(float(timeout_s), max(10.0, self.bridge.seconds))
        sys_parts = [
            system.strip()
            if isinstance(system, str) and system.strip()
            else (
                "You are a precise robotic vision verifier and perception assistant. "
                "Answer strictly from the provided images and prompt without guessing."
            )
        ]
        response_format = "text"
        if response_schema is not None:
            if not isinstance(response_schema, dict):
                raise ValueError("response_schema must be a JSON Schema object")
            response_format = "json"
            sys_parts.append(
                "Return ONLY a valid JSON object strictly matching this JSON Schema:\n"
                + json.dumps(response_schema, ensure_ascii=False)
            )
        sys_parts.append(f"Keep the reply concise (target <= {max_tokens} tokens).")

        raw, via = self._invoke_gateway(
            prompt=prompt,
            system_text="\n\n".join(sys_parts),
            blobs=blobs,
            response_format=response_format,
            role=role,
            timeout_s=eff_timeout,
        )

        if response_format == "json":
            return {
                "ok": True,
                "text": json.dumps(raw, ensure_ascii=False),
                "parsed_json": raw,
                "finish_reason": "stop",
                "metered_via": via,
            }
        return {
            "ok": True,
            "text": str(raw),
            "parsed_json": None,
            "finish_reason": "stop",
            "metered_via": via,
        }

    def verify_terminal(
        self,
        instruction: str,
        frame_meta: dict[str, Any],
        image_blocks: list[dict[str, Any]],
        *,
        controller_summary: dict[str, Any] | None = None,
        timeout_s: float = 90.0,
    ) -> dict[str, Any]:
        """Lightweight 1-shot post-controller visual verification (ADR-003).

        Returns ``{"verified": bool, "reason": str, "missing": str, "confidence": str}``.
        Any error or ambiguity conservatively returns ``verified=False`` so Exam seamlessly
        hands off to Live Codex instead of falsely declaring ``done``.
        """
        schema = {
            "type": "object",
            "properties": {
                "verified": {"type": "boolean"},
                "reason": {"type": "string"},
                "missing": {"type": "string"},
                "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            },
            "required": ["verified", "reason", "missing", "confidence"],
            "additionalProperties": False,
        }
        blobs: list[tuple[bytes, str]] = []
        camera_labels: list[str] = []
        for blk in image_blocks[:MAX_VLM_IMAGES]:
            raw = blk.get("raw_bytes")
            if isinstance(raw, (bytes, bytearray)):
                blobs.append(_validate_and_normalize_image(bytes(raw)))
                camera_labels.append(str(blk.get("camera", f"image-{len(blobs)}")))
        if not blobs:
            return {
                "verified": False,
                "reason": "No post-execution camera images available for verification",
                "missing": "camera_images",
                "confidence": "low",
            }

        prompt = (
            "Verify whether the robot has COMPLETELY satisfied the task instruction below.\n\n"
            f"## Task Instruction\n{instruction.strip()}\n\n"
            f"## Attached Images (in order)\n{json.dumps(camera_labels)}\n\n"
            f"## Measured Robot State (frame {frame_meta.get('frame_id')})\n"
            f"{json.dumps(frame_meta.get('state', {}), ensure_ascii=False)}\n\n"
            f"## Compiled Controller Return Summary\n"
            f"{json.dumps(controller_summary or {}, ensure_ascii=False)[:2000]}\n\n"
            "Be strict and conservative: set verified=true ONLY if the images and measured state "
            "unambiguously confirm EVERY task requirement (object identity, placement, support, "
            "released gripper if required, doors/lids/scanners if required). If anything looks "
            "uncertain, misaligned, still held unexpectedly, or incomplete, set verified=false "
            "and describe concretely what remains in `missing`."
        )
        try:
            eff_timeout = min(float(timeout_s), max(10.0, self.bridge.seconds))
            parsed, _ = self._invoke_gateway(
                prompt=prompt,
                system_text=(
                    "You are an impartial robotics exam verifier. "
                    "Return ONLY JSON matching the schema: "
                    + json.dumps(schema, ensure_ascii=False)
                ),
                blobs=blobs,
                response_format="json",
                role="rax-terminal-verifier",
                timeout_s=eff_timeout,
            )
            if not isinstance(parsed, dict) or not isinstance(parsed.get("verified"), bool):
                return {
                    "verified": False,
                    "reason": f"Malformed verifier response: {parsed!r}"[:300],
                    "missing": "valid_verifier_json",
                    "confidence": "low",
                }
            return {
                "verified": bool(parsed["verified"]),
                "reason": str(parsed.get("reason", "")).strip() or "Visual verification complete",
                "missing": str(parsed.get("missing", "")).strip(),
                "confidence": str(parsed.get("confidence", "low")),
            }
        except Exception as exc:
            return {
                "verified": False,
                "reason": f"Terminal verifier error: {type(exc).__name__}: {exc}",
                "missing": "verifier_unavailable",
                "confidence": "low",
            }
