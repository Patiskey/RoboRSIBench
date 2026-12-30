"""In-process persistent Python REPL kernel replacing subprocess ``Popen(start_new_session=True)``.

RoboRSIBench's seccomp filter forbids ``setsid`` / ``setpgid`` and ``AF_UNIX``
sockets, which breaks upstream ``rua_harness/kernel/host.py``. This module runs
cells directly in-process using upstream ``rua_harness.kernel.sandbox.cell_builtins``
(29 allowed modules + ``guarded_open`` restricted to ``$HOME/fastrua_ephemeral/cell_scratch/``),
AST tail-expression evaluation, persistent namespace, and a ``sys.settrace``
wall-clock watchdog.
"""

from __future__ import annotations

import ast
import io
import math
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from rua_harness.kernel.sandbox import cell_builtins

from . import cell_scratch_root
from .bridge import TerminalStop


class CellTimeout(BaseException):
    """Raised via ``sys.settrace`` when a REPL cell exceeds its wall-clock budget."""


@dataclass
class CellResult:
    ok: bool
    output: str
    error: str | None = None
    terminal: dict[str, Any] | None = None
    elapsed_s: float = 0.0


class InProcessCellKernel:
    """Persistent in-process Python REPL matching upstream ``rua_harness`` cell semantics."""

    def __init__(self, robot: Any, *, scratch_dir: Path | None = None) -> None:
        self.robot = robot
        self.scratch_dir = (scratch_dir or cell_scratch_root()).resolve()
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._base_builtins = cell_builtins(self.scratch_dir)
        self.ns: dict[str, Any] = {
            "__builtins__": dict(self._base_builtins),
            "robot": robot,
            "np": np,
            "math": math,
        }

    def run_cell(self, code: str, *, timeout_s: float = 120.0) -> CellResult:
        """Execute one REPL cell with AST tail-expression printing and persistent ``ns``."""
        started = time.perf_counter()
        with self._lock:
            try:
                tree = ast.parse(code, filename="<cell>", mode="exec")
            except SyntaxError as exc:
                return CellResult(
                    ok=False,
                    output=f"SyntaxError: {exc}",
                    error=str(exc),
                    elapsed_s=round(time.perf_counter() - started, 3),
                )

            tail_expr: ast.Expression | None = None
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                last_stmt = tree.body.pop()
                assert isinstance(last_stmt, ast.Expr)
                tail_expr = ast.Expression(body=last_stmt.value)
                ast.fix_missing_locations(tail_expr)

            out_buf = io.StringIO()
            builtins_now = dict(self._base_builtins)

            def _cell_print(*args: Any, sep: str = " ", end: str = "\n", **_kw: Any) -> None:
                out_buf.write(sep.join(str(a) for a in args) + end)

            builtins_now["print"] = _cell_print
            self.ns["__builtins__"] = builtins_now
            self.ns["robot"] = self.robot

            deadline = time.monotonic() + max(0.5, float(timeout_s))

            def _trace(frame: Any, event: str, arg: Any) -> Any:
                if time.monotonic() > deadline:
                    raise CellTimeout(f"Cell timed out after {timeout_s:g}s")
                return _trace

            ok = True
            err_msg: str | None = None
            terminal_reply: dict[str, Any] | None = None
            prev_trace = sys.gettrace()
            sys.settrace(_trace)
            try:
                if tree.body:
                    exec(compile(tree, "<cell>", "exec"), self.ns, self.ns)
                if tail_expr is not None:
                    val = eval(compile(tail_expr, "<cell>", "eval"), self.ns, self.ns)
                    if val is not None:
                        out_buf.write(repr(val) + "\n")
            except TerminalStop as exc:
                ok = False
                err_msg = str(exc)
                terminal_reply = dict(exc.reply)
                out_buf.write(f"\n[TERMINAL] {err_msg}\n")
            except CellTimeout as exc:
                ok = False
                err_msg = str(exc)
                out_buf.write(f"\n[TIMEOUT] {err_msg}\n")
            except Exception as exc:
                ok = False
                err_msg = f"{type(exc).__name__}: {exc}"
                out_buf.write("\n" + traceback.format_exc())
            finally:
                sys.settrace(prev_trace)

            return CellResult(
                ok=ok,
                output=out_buf.getvalue().strip() or "(no output)",
                error=err_msg,
                terminal=terminal_reply,
                elapsed_s=round(time.perf_counter() - started, 3),
            )
