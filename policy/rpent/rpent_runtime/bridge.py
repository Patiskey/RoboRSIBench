"""Thread-safe sync-to-async bridge and metered loopback HTTP session for RoboRSIBench."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import requests

TERMINAL_CODES = frozenset(
    {
        "STEP_LIMIT",
        "WALL_LIMIT",
        "SCENE_CLOSED",
        "SCENE_READ_ONLY",
        "SUBMISSION_PENDING",
        "REVIEW_EXPIRED",
        "AUTO_RESET",
    }
)

TRANSIENT_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})


class TerminalStop(BaseException):
    """Unignorable stop signal raised when RoboRSIBench returns a terminal code.

    Inherits from ``BaseException`` (not ``Exception``) so upstream
    ``rpent.tools.toolkit.Toolkit._invoke_handler`` cannot accidentally swallow it
    and subsequently trigger a live ``get_env_state()`` read against a frozen scene.
    """

    def __init__(self, reply: dict[str, Any]):
        self.reply = dict(reply)
        code = reply.get("code", "TERMINAL")
        message = reply.get("error", code)
        super().__init__(f"Episode stopped ({code}): {message}")


class SyncBridge:
    """Bridge blocking MCP tool worker threads onto the main asyncio PolicyClient."""

    def __init__(self, api: Any, deadline: float = float("inf")):
        self.api = api
        self.loop = asyncio.get_running_loop()
        self.deadline = float(deadline)
        self.terminal: dict[str, Any] | None = None
        self._lock = threading.RLock()

    def call(self, coroutine: Any) -> Any:
        try:
            return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()
        except Exception as exc:
            reply = getattr(exc, "reply", None)
            if isinstance(reply, dict) and reply.get("code") in TERMINAL_CODES:
                with self._lock:
                    if self.terminal is None:
                        self.terminal = dict(reply)
            raise

    def record_terminal(self, reply: dict[str, Any]) -> None:
        if isinstance(reply, dict) and reply.get("code") in TERMINAL_CODES:
            with self._lock:
                if self.terminal is None:
                    self.terminal = dict(reply)

    def clear_terminal(self) -> None:
        with self._lock:
            self.terminal = None

    def check_open(self) -> None:
        with self._lock:
            if self.terminal is not None:
                raise TerminalStop(self.terminal)

    @property
    def seconds(self) -> float:
        if self.deadline == float("inf"):
            return float("inf")
        return max(0.0, self.deadline - time.monotonic())


class MeteredHttpSession(requests.Session):
    """Loopback-only HTTP session metering POST inference via ``api.model.request``."""

    def __init__(self, bridge: SyncBridge, model_name: str, *, role: str = "vision"):
        super().__init__()
        self.trust_env = False  # loopback only, never pick up host HTTP proxies
        self.bridge = bridge
        self.model_name = model_name
        self.role = role
        self._logical: Any = None
        self._failures = 0

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        if method.upper() == "GET":
            kwargs.setdefault("allow_redirects", False)
            return super().request(method, url, **kwargs)
        return self.bridge.call(self._send_metered(method, url, kwargs))

    async def _send_metered(
        self, method: str, url: str, kwargs: dict[str, Any]
    ) -> requests.Response:
        if self._logical is None:
            self._logical = self.bridge.api.model.request(
                role=self.role, model=self.model_name
            )
        retryable = False
        try:
            async with self._logical.attempt():
                kwargs["allow_redirects"] = False
                req_timeout = float(kwargs.get("timeout", 60.0))
                remaining = self.bridge.seconds
                if remaining != float("inf"):
                    kwargs["timeout"] = min(req_timeout, max(0.1, remaining))
                else:
                    kwargs["timeout"] = req_timeout
                try:
                    response = await asyncio.to_thread(
                        super().request, method, url, **kwargs
                    )
                except (requests.ConnectionError, requests.Timeout):
                    retryable = True
                    raise
                retryable = response.status_code in TRANSIENT_HTTP_STATUS
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(response=response)
                return response
        except requests.HTTPError as exc:
            if exc.response is not None:
                return exc.response
            raise
        finally:
            self._failures += 1
            if not retryable or self._failures > 2:
                self._logical = None
                self._failures = 0
