"""Metered loopback clients for local vLLM (4-counter usage) and upstream SAM3 server."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from rua_harness.runtime.llm import read_usage
from rua_harness.vision.sam3_client import Sam3Client, Sam3Unavailable

from . import ROOT
from .bridge import SyncBridge

TRANSIENT_HTTP = frozenset({408, 429, 500, 502, 503, 504})


def load_ports(ports_path: Path | None = None) -> dict[str, int]:
    """Read and validate loopback TCP ports from ``policy/fast_rua/ports.json``."""
    path = ports_path or (ROOT / "ports.json")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}")
    ports: dict[str, int] = {}
    for key in ("vllm", "sam3"):
        val = raw.get(key)
        if val is None:
            continue
        if type(val) is not int or not 1 <= val <= 65535:
            raise ValueError(f"Invalid TCP port for {key!r} in {path}: {val!r}")
        ports[key] = val
    return ports


class MeteredSam3Client(Sam3Client):
    """Subclass upstream ``Sam3Client`` to meter every POST ``/image`` & ``/segment`` call."""

    def __init__(
        self,
        port: int,
        bridge: SyncBridge,
        *,
        host: str = "127.0.0.1",
        timeout_s: float = 30.0,
        model_name: str = "sam3",
    ) -> None:
        super().__init__(f"http://{host}:{port}", timeout_s=timeout_s)
        self._bridge = bridge
        self._model_name = model_name

    def _request(self, method: str, path: str, body: dict | None) -> tuple[int, dict]:
        if method.upper() == "GET":
            return super()._request(method, path, body)
        return self._bridge.call(self._metered_post(method, path, body))

    async def _metered_post(
        self, method: str, path: str, body: dict | None
    ) -> tuple[int, dict]:
        logical = self._bridge.api.model.request(role="vision", model=self._model_name)
        for attempt_idx in (1, 2):
            async with logical.attempt() as report:
                try:
                    resp = await asyncio.to_thread(
                        self._http.request, method, path, json=body
                    )
                except httpx.TimeoutException as exc:
                    raise Sam3Unavailable(
                        f"SAM3 service at {self.url} timed out after {self._timeout:g}s"
                    ) from exc
                except httpx.TransportError as exc:
                    if attempt_idx == 2:
                        raise Sam3Unavailable(
                            f"SAM3 service at {self.url} is unreachable: {exc}"
                        ) from exc
                    self._count("retries")
                    await asyncio.sleep(0.2)
                    continue
                report["http_status"] = resp.status_code
                try:
                    data = resp.json()
                except ValueError:
                    data = {"error": resp.text[:300]}
                if not isinstance(data, dict):
                    data = {"error": repr(data)[:300]}
                if not 200 <= resp.status_code < 300:
                    if resp.status_code in TRANSIENT_HTTP and attempt_idx == 1:
                        self._count("retries")
                        await asyncio.sleep(0.2)
                        continue
                return resp.status_code, data
        raise Sam3Unavailable(f"SAM3 service at {self.url} failed after retries")


@dataclass
class VllmReply:
    text: str
    calls: list[dict[str, Any]]
    finish_reason: str | None
    usage: dict[str, int]
    reasoning: str | None = None
    provider_request_id: str | None = None
    seconds: float = 0.0
    raw_message: dict[str, Any] = field(default_factory=dict)


class MeteredVllmClient:
    """Direct loopback OpenAI-compatible vLLM client metered via ``api.model.request``.

    Eliminates upstream's extra ``local_gateway.py`` hop while enforcing
    ``stream=False``, explicit ``chat_template_kwargs={"enable_thinking": ...}``,
    and all four token counters (``input_tokens``, ``output_tokens``,
    ``cached_input_tokens``, ``reasoning_tokens``) + ``usage_complete=True``.
    """

    def __init__(
        self,
        port: int,
        api: Any,
        *,
        model: str = "fast-rua-qwen27b",
        host: str = "127.0.0.1",
        max_tokens: int = 4096,
        temperature: float = 0.0,
        top_p: float = 1.0,
        timeout_s: float = 120.0,
    ) -> None:
        self.base_url = f"http://{host}:{port}/v1"
        self.url = f"{self.base_url}/chat/completions"
        self.api = api
        self.model = model
        self.max_tokens = int(max_tokens)
        self.temperature = float(temperature)
        self.top_p = float(top_p)
        self.timeout_s = float(timeout_s)
        self._http = httpx.Client(
            timeout=httpx.Timeout(timeout_s, connect=5.0),
            trust_env=False,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        enable_thinking: bool = False,
        role: str = "policy",
        max_tokens: int | None = None,
        timeout_s: float | None = None,
    ) -> VllmReply:
        """Send one non-streaming ``/v1/chat/completions`` turn and report 4-counter usage."""
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "max_tokens": int(max_tokens or self.max_tokens),
            "chat_template_kwargs": {"enable_thinking": bool(enable_thinking)},
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        logical = self.api.model.request(role=role, model=self.model)
        eff_timeout = float(timeout_s or self.timeout_s)
        last_exc: Exception | None = None

        for attempt_idx in range(3):
            started = time.perf_counter()
            async with logical.attempt() as report:
                try:
                    resp = await asyncio.to_thread(
                        self._http.post, self.url, json=body, timeout=eff_timeout
                    )
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_exc = exc
                    if attempt_idx < 2:
                        await asyncio.sleep(0.5 * (attempt_idx + 1))
                        continue
                    raise RuntimeError(f"vLLM request failed: {exc}") from exc

                if resp.status_code in TRANSIENT_HTTP and attempt_idx < 2:
                    last_exc = RuntimeError(
                        f"vLLM transient HTTP {resp.status_code}: {resp.text[:200]}"
                    )
                    await asyncio.sleep(0.5 * (attempt_idx + 1))
                    continue

                if not 200 <= resp.status_code < 300:
                    raise RuntimeError(
                        f"vLLM error HTTP {resp.status_code}: {resp.text[:400]}"
                    )

                payload = resp.json()
                raw_usage = payload.get("usage")
                parsed_usage = read_usage(raw_usage)
                usage_complete = isinstance(raw_usage, dict) and (
                    "prompt_tokens" in raw_usage and "completion_tokens" in raw_usage
                )
                req_id = payload.get("id")
                report["input_tokens"] = parsed_usage["prompt"]
                report["output_tokens"] = parsed_usage["completion"]
                report["cached_input_tokens"] = parsed_usage["cached"]
                report["reasoning_tokens"] = parsed_usage["reasoning"]
                report["usage_complete"] = bool(usage_complete)
                if isinstance(req_id, str) and req_id:
                    report["provider_request_id"] = req_id

                choices = payload.get("choices") or []
                if not choices:
                    raise RuntimeError(f"vLLM returned empty choices: {payload}")
                choice = choices[0]
                msg = choice.get("message") or {}
                text = msg.get("content") or ""
                reasoning = msg.get("reasoning_content") or msg.get("reasoning")
                calls = list(msg.get("tool_calls") or ())
                return VllmReply(
                    text=str(text),
                    calls=calls,
                    finish_reason=choice.get("finish_reason"),
                    usage={
                        "input_tokens": parsed_usage["prompt"],
                        "output_tokens": parsed_usage["completion"],
                        "cached_input_tokens": parsed_usage["cached"],
                        "reasoning_tokens": parsed_usage["reasoning"],
                    },
                    reasoning=str(reasoning) if reasoning else None,
                    provider_request_id=str(req_id) if req_id else None,
                    seconds=round(time.perf_counter() - started, 3),
                    raw_message=dict(msg),
                )

        raise RuntimeError(f"vLLM request failed after retries: {last_exc}")
