"""Persistent in-process Python snippet executor reusing upstream ``simulators/interactive.py``.

Replaces main-thread ``SIGALRM`` with a thread-local ``sys.settrace`` wall-clock
watchdog so snippets run safely in worker threads inside RoboRSIBench's asyncio
host while preserving persistent ``_exec_globals`` across submissions and resets.
"""

from __future__ import annotations

import io
import math
import sys
import threading
import time
import traceback
from typing import Any

from simulators.interactive import NUMPY, SAFE_BUILTINS, validate_snippet

from .bridge import TerminalStop
from .primitives import PrimitivesAdapter


class SnippetTimeout(BaseException):
    """Raised via ``sys.settrace`` when a submitted snippet exceeds its wall-clock budget."""


class InProcessExecutor:
    """Execute validated incremental snippets inside one persistent restricted namespace."""

    def __init__(self, adapter: PrimitivesAdapter, *, exam: bool) -> None:
        self.adapter = adapter
        self.exam = bool(exam)
        self._lock = threading.Lock()
        self._exec_globals: dict[str, Any] = self._initial_globals()

    def _initial_globals(self) -> dict[str, Any]:
        ns: dict[str, Any] = {
            "__builtins__": dict(SAFE_BUILTINS),
            "np": NUMPY,
            "numpy": NUMPY,
            "math": math,
            "get_instruction": self.adapter.get_instruction,
            "get_observation": self.adapter.get_observation,
            "step": self.adapter.step,
        }
        if not self.exam:
            ns["reset"] = self.adapter.reset
        return ns

    def run_snippet(
        self, code: str, *, filename: str = "<submission>", timeout_s: float = 120.0
    ) -> dict[str, Any]:
        """Validate and execute ``code`` in the persistent namespace (keeps ``_exec_globals``)."""
        with self._lock:
            try:
                validate_snippet(code)
            except (SyntaxError, ValueError) as exc:
                return {
                    "ok": False,
                    "stdout": "",
                    "stderr": f"Validation error: {exc}\n",
                    "error": str(exc),
                    "terminal": None,
                }

            out_buf = io.StringIO()
            err_buf = io.StringIO()
            builtins_copy = dict(SAFE_BUILTINS)

            def _safe_print(*args: Any, sep: str = " ", end: str = "\n", **_kw: Any) -> None:
                out_buf.write(sep.join(str(a) for a in args) + end)

            builtins_copy["print"] = _safe_print
            self._exec_globals["__builtins__"] = builtins_copy
            # Re-bind live primitives in case user shadowed or after reset (keep user vars!)
            self._exec_globals["get_instruction"] = self.adapter.get_instruction
            self._exec_globals["get_observation"] = self.adapter.get_observation
            self._exec_globals["step"] = self.adapter.step
            if not self.exam:
                self._exec_globals["reset"] = self.adapter.reset
            else:
                self._exec_globals.pop("reset", None)

            deadline = time.monotonic() + max(0.5, float(timeout_s))

            def _trace(frame: Any, event: str, arg: Any) -> Any:
                if time.monotonic() > deadline:
                    raise SnippetTimeout(f"Snippet timed out after {timeout_s:g}s")
                return _trace

            ok = True
            error_msg: str | None = None
            terminal_reply: dict[str, Any] | None = None

            compiled = compile(code, filename, "exec")
            prev_trace = sys.gettrace()
            sys.settrace(_trace)
            try:
                exec(compiled, self._exec_globals, self._exec_globals)
            except TerminalStop as exc:
                ok = False
                error_msg = str(exc)
                terminal_reply = dict(exc.reply)
                err_buf.write(error_msg + "\n")
            except SnippetTimeout as exc:
                ok = False
                error_msg = str(exc)
                err_buf.write(error_msg + "\n")
            except Exception as exc:
                ok = False
                error_msg = f"{type(exc).__name__}: {exc}"
                err_buf.write(traceback.format_exc())
            finally:
                sys.settrace(prev_trace)

            return {
                "ok": ok,
                "stdout": out_buf.getvalue(),
                "stderr": err_buf.getvalue(),
                "error": error_msg,
                "terminal": terminal_reply,
            }
