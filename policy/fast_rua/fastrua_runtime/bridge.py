"""Thread-safe sync-to-async bridge onto RoboRSIBench's PolicyClient."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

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


class TerminalStop(BaseException):
    """Unignorable stop signal raised inside REPL cells on RoboRSIBench terminal codes."""

    def __init__(self, reply: dict[str, Any]):
        self.reply = dict(reply)
        code = reply.get("code", "TERMINAL")
        message = reply.get("error", code)
        super().__init__(f"Episode stopped ({code}): {message}")


class SyncBridge:
    """Bridge blocking REPL cell & SAM3 worker threads onto the main asyncio PolicyClient."""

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
