"""Guarded in-process Python executor for RAX controllers, skills, and offline analysis.

Replaces RAX's nested ``bwrap`` ``BundleSandbox`` (disallowed under RoboRSIBench's
``PR_SET_NO_NEW_PRIVS`` + seccomp sandbox) with:
1. Static AST validation rejecting forbidden modules, dunder escapes, and exec/eval.
2. User-frame restricted ``__import__`` whitelist (scientific stack + skill/controller code).
3. Path-fenced ``open()`` inside user globals (read-only frames/skills/resources; write-only output).
4. ``sys.modules`` and ``sys.path`` snapshot/restore around every run.
5. Per-line ``sys.settrace`` timeout + immediate ``TerminalStop`` abort on host terminal codes.
"""

from __future__ import annotations

import ast
import builtins
import contextlib
import importlib.util
import io
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from .bridge import SyncBridge, TerminalStop
from .context import InProcessContext, build_api_runtime_shim

ALLOWED_IMPORT_ROOTS = frozenset(
    {
        "api",
        "math",
        "cmath",
        "statistics",
        "random",
        "json",
        "re",
        "time",
        "datetime",
        "dataclasses",
        "collections",
        "itertools",
        "functools",
        "operator",
        "typing",
        "enum",
        "heapq",
        "bisect",
        "copy",
        "decimal",
        "fractions",
        "pathlib",
        "struct",
        "base64",
        "hashlib",
        "csv",
        "io",
        "string",
        "textwrap",
        "numpy",
        "scipy",
        "cv2",
        "PIL",
    }
)

FORBIDDEN_IMPORT_ROOTS = frozenset(
    {
        "os",
        "sys",
        "subprocess",
        "socket",
        "http",
        "urllib",
        "requests",
        "httpx",
        "ctypes",
        "cffi",
        "multiprocessing",
        "concurrent",
        "threading",
        "asyncio",
        "signal",
        "pty",
        "fcntl",
        "termios",
        "resource",
        "shutil",
        "tempfile",
        "importlib",
        "builtins",
        "inspect",
        "gc",
        "pickle",
        "marshal",
        "shelve",
        "webbrowser",
        "plugin",
        "core",
        "rax_runtime",
        "aspire_runtime",
        "mcp",
        "uvicorn",
    }
)

FORBIDDEN_ATTRS = frozenset(
    {
        "__subclasses__",
        "__globals__",
        "__code__",
        "__closure__",
        "__builtins__",
        "__import__",
        "__loader__",
        "__spec__",
        "__dict__",
        "__class__",
        "__bases__",
        "__mro__",
        "gi_frame",
        "cr_frame",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_back",
        "tb_frame",
        "system",
        "popen",
    }
)

FORBIDDEN_CALLS = frozenset({"eval", "exec", "compile", "__import__", "breakpoint", "input"})
MAX_STDOUT_CHARS = 16_000


def check_ast_safety(source: str, filename: str = "<script>") -> list[str]:
    """Static AST check applied before compiling/running any controller, skill, or offline snippet."""
    problems: list[str] = []
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"SyntaxError at line {exc.lineno}: {exc.msg}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in FORBIDDEN_IMPORT_ROOTS:
                    problems.append(f"Line {node.lineno}: forbidden import {alias.name!r}")
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                root = node.module.split(".", 1)[0]
                if root in FORBIDDEN_IMPORT_ROOTS:
                    problems.append(f"Line {node.lineno}: forbidden import from {node.module!r}")
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRS:
                problems.append(f"Line {node.lineno}: forbidden attribute access {node.attr!r}")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in FORBIDDEN_CALLS:
                problems.append(f"Line {node.lineno}: forbidden builtin call {node.func.id!r}")
    return problems


def _is_path_under(target: Path, roots: tuple[Path, ...]) -> bool:
    for root in roots:
        if target.is_relative_to(root):
            return True
    return False


def _make_safe_open(read_roots: tuple[Path, ...], write_root: Path):
    real_open = builtins.open

    def safe_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any):
        if isinstance(file, int):
            raise PermissionError("Opening raw file descriptors is forbidden")
        raw_path = Path(file)
        if not raw_path.is_absolute():
            raw_path = write_root / raw_path
        resolved = raw_path.resolve()
        if resolved.is_symlink():
            raise PermissionError(f"Symlink access forbidden: {resolved}")
        writing = any(ch in mode for ch in ("w", "a", "x", "+"))
        if writing:
            if not resolved.is_relative_to(write_root):
                raise PermissionError(
                    f"Write access outside permitted output directory {write_root}: {resolved}"
                )
            resolved.parent.mkdir(parents=True, exist_ok=True)
        else:
            if not _is_path_under(resolved, (*read_roots, write_root)):
                raise PermissionError(f"Read access outside permitted directories: {resolved}")
        return real_open(resolved, mode, *args, **kwargs)

    return safe_open


def _make_safe_import(
    local_import_roots: tuple[Path, ...],
    user_roots: tuple[Path, ...],
):
    real_import = builtins.__import__

    def _local_module_exists(root_name: str) -> bool:
        for base in local_import_roots:
            if (base / f"{root_name}.py").is_file() or (base / root_name / "__init__.py").is_file():
                return True
        return False

    def safe_import(
        name: str,
        globals_: Any = None,
        locals_: Any = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ):
        if level > 0:
            return real_import(name, globals_, locals_, fromlist, level)
        root = name.split(".", 1)[0]
        if root in FORBIDDEN_IMPORT_ROOTS:
            raise ImportError(f"Import of {name!r} is forbidden in RAX executor")
        if root in ALLOWED_IMPORT_ROOTS or _local_module_exists(root):
            return real_import(name, globals_, locals_, fromlist, level)
        # Allow stdlib/third-party internal imports when invoked from library frames.
        caller_file = None
        if isinstance(globals_, dict):
            caller_file = globals_.get("__file__")
        if caller_file and not str(caller_file).startswith("<"):
            try:
                cpath = Path(str(caller_file)).resolve()
                if not _is_path_under(cpath, user_roots):
                    return real_import(name, globals_, locals_, fromlist, level)
            except OSError:
                pass
        raise ImportError(
            f"Import of {name!r} is not in the RAX executor whitelist. "
            f"Allowed roots: {sorted(ALLOWED_IMPORT_ROOTS)} plus controller/skill local modules."
        )

    return safe_import


def _safe_builtins(
    *,
    read_roots: tuple[Path, ...],
    write_root: Path,
    local_import_roots: tuple[Path, ...],
) -> dict[str, Any]:
    allowed = {
        k: getattr(builtins, k)
        for k in dir(builtins)
        if not k.startswith("_") and k not in FORBIDDEN_CALLS and k not in ("open", "exit", "quit", "help")
    }
    allowed["__build_class__"] = builtins.__build_class__
    allowed["__import__"] = _make_safe_import(local_import_roots, (*read_roots, write_root))
    allowed["open"] = _make_safe_open(read_roots, write_root)
    return allowed


class ControllerExecutor:
    """Serialized, guarded worker-thread executor for controllers, skills, and offline Python."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def _run_guarded(
        self,
        *,
        fn: Any,
        extra_sys_paths: list[Path],
        timeout_s: float,
        bridge: SyncBridge,
    ) -> dict[str, Any]:
        started = time.monotonic()
        deadline = started + max(0.5, float(timeout_s))
        stdout_buf = io.StringIO()
        outcome: dict[str, Any] = {
            "ok": False,
            "return_value": None,
            "stdout": "",
            "error": None,
            "error_type": None,
            "traceback": None,
            "timed_out": False,
            "terminal": None,
        }

        def tracer(frame: Any, event: str, arg: Any):
            if event in ("line", "call"):
                if bridge.terminal is not None:
                    raise TerminalStop(bridge.terminal)
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Execution exceeded timeout ({timeout_s:g}s)")
            return tracer

        with self._lock:
            saved_sys_path = list(sys.path)
            saved_modules = set(sys.modules.keys())
            saved_api = sys.modules.get("api")
            saved_api_runtime = sys.modules.get("api.runtime")
            api_pkg, runtime_mod = build_api_runtime_shim()
            sys.modules["api"] = api_pkg
            sys.modules["api.runtime"] = runtime_mod
            for p in reversed(extra_sys_paths):
                sp = str(p.resolve())
                if sp not in sys.path:
                    sys.path.insert(0, sp)

            def target() -> None:
                sys.settrace(tracer)
                try:
                    with contextlib.redirect_stdout(stdout_buf):
                        ret = fn()
                    outcome["return_value"] = ret
                    if isinstance(ret, dict) and ret.get("ok") is False:
                        outcome["ok"] = False
                        outcome["error"] = str(ret.get("why") or ret.get("error") or "Returned ok=False")
                    else:
                        outcome["ok"] = True
                except TerminalStop as exc:
                    outcome["ok"] = False
                    outcome["error_type"] = "TerminalStop"
                    outcome["error"] = str(exc)
                    outcome["terminal"] = dict(exc.reply)
                except TimeoutError as exc:
                    outcome["ok"] = False
                    outcome["timed_out"] = True
                    outcome["error_type"] = "TimeoutError"
                    outcome["error"] = str(exc)
                except Exception as exc:
                    outcome["ok"] = False
                    outcome["error_type"] = type(exc).__name__
                    outcome["error"] = str(exc)
                    outcome["traceback"] = traceback.format_exc()[-3000:]
                finally:
                    sys.settrace(None)

            try:
                worker = threading.Thread(target=target, name="rax-executor", daemon=True)
                worker.start()
                # Allow slight grace above tracer deadline for blocking C/RPC calls to unwind.
                worker.join(timeout=max(1.0, float(timeout_s) + 5.0))
                if worker.is_alive():
                    outcome["ok"] = False
                    outcome["timed_out"] = True
                    outcome["error_type"] = "TimeoutError"
                    outcome["error"] = f"Worker thread still busy after {timeout_s:g}s"
            finally:
                # Restore sys.path and unload transient user modules so runs never leak state.
                sys.path[:] = saved_sys_path
                for mod_name in list(sys.modules.keys()):
                    if mod_name not in saved_modules:
                        sys.modules.pop(mod_name, None)
                if saved_api is not None:
                    sys.modules["api"] = saved_api
                else:
                    sys.modules.pop("api", None)
                if saved_api_runtime is not None:
                    sys.modules["api.runtime"] = saved_api_runtime
                else:
                    sys.modules.pop("api.runtime", None)

        outcome["stdout"] = stdout_buf.getvalue()[-MAX_STDOUT_CHARS:]
        outcome["elapsed_s"] = round(time.monotonic() - started, 3)
        return outcome

    def run_module(
        self,
        module_path: Path,
        *,
        entrypoint: str = "main",
        ctx: InProcessContext,
        kwargs: dict[str, Any] | None = None,
        extra_sys_paths: list[Path] | None = None,
        read_roots: list[Path] | None = None,
        write_root: Path,
        timeout_s: float = 300.0,
        bridge: SyncBridge,
    ) -> dict[str, Any]:
        """Load and run a compiled controller or skill module ``<entry>:main(ctx, **kwargs)``."""
        path = module_path.resolve()
        if not path.is_file() or path.suffix != ".py":
            raise FileNotFoundError(f"Python entry file not found: {path}")
        source = path.read_text(encoding="utf-8")
        problems = check_ast_safety(source, str(path))
        if problems:
            return {
                "ok": False,
                "return_value": None,
                "stdout": "",
                "error": "Static safety check rejected module: " + "; ".join(problems[:5]),
                "error_type": "SafetyError",
                "traceback": None,
                "timed_out": False,
                "terminal": None,
                "elapsed_s": 0.0,
            }

        import_roots = [path.parent, *(extra_sys_paths or [])]
        # Validate sibling .py modules inside the controller/skill directory too.
        for sibling in sorted(path.parent.rglob("*.py")):
            if sibling.resolve() == path or sibling.is_symlink():
                continue
            sib_problems = check_ast_safety(sibling.read_text(encoding="utf-8"), str(sibling))
            if sib_problems:
                return {
                    "ok": False,
                    "return_value": None,
                    "stdout": "",
                    "error": f"Static safety check rejected {sibling.name}: " + "; ".join(sib_problems[:5]),
                    "error_type": "SafetyError",
                    "traceback": None,
                    "timed_out": False,
                    "terminal": None,
                    "elapsed_s": 0.0,
                }

        resolved_read = tuple(p.resolve() for p in (path.parent, *(read_roots or [])))
        resolved_write = write_root.resolve()
        resolved_write.mkdir(parents=True, exist_ok=True)
        local_roots = tuple(p.resolve() for p in import_roots)
        call_kwargs = dict(kwargs or {})

        def invoke() -> Any:
            mod_name = f"_rax_user_{path.stem}"
            spec = importlib.util.spec_from_file_location(mod_name, str(path))
            if spec is None or spec.loader is None:
                raise ImportError(f"Cannot load module from {path}")
            module = importlib.util.module_from_spec(spec)
            module.__dict__["__builtins__"] = _safe_builtins(
                read_roots=resolved_read,
                write_root=resolved_write,
                local_import_roots=local_roots,
            )
            sys.modules[mod_name] = module
            code_obj = compile(source, str(path), "exec")
            exec(code_obj, module.__dict__)
            entry = getattr(module, entrypoint, None)
            if not callable(entry):
                raise AttributeError(f"Entrypoint {entrypoint!r} not found or not callable in {path.name}")
            return entry(ctx, **call_kwargs)

        try:
            return self._run_guarded(
                fn=invoke,
                extra_sys_paths=import_roots,
                timeout_s=timeout_s,
                bridge=bridge,
            )
        finally:
            ctx.revoke()

    def run_offline_code(
        self,
        code: str,
        *,
        read_roots: list[Path],
        write_root: Path,
        extra_sys_paths: list[Path] | None = None,
        bindings: dict[str, Any] | None = None,
        timeout_s: float = 30.0,
        bridge: SyncBridge,
    ) -> dict[str, Any]:
        """Run an offline scientific Python snippet (zero simulator steps, no robot ctx)."""
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code must be a non-empty string")
        problems = check_ast_safety(code, "<offline_python>")
        if problems:
            return {
                "ok": False,
                "return_value": None,
                "stdout": "",
                "error": "Static safety check rejected script: " + "; ".join(problems[:5]),
                "error_type": "SafetyError",
                "traceback": None,
                "timed_out": False,
                "terminal": None,
                "elapsed_s": 0.0,
            }

        resolved_read = tuple(p.resolve() for p in read_roots)
        resolved_write = write_root.resolve()
        resolved_write.mkdir(parents=True, exist_ok=True)
        import_roots = list(extra_sys_paths or [])
        local_roots = tuple(p.resolve() for p in import_roots)

        def invoke() -> Any:
            ns: dict[str, Any] = {
                "__name__": "__main__",
                "__file__": str(resolved_write / "<offline_python>"),
                "__builtins__": _safe_builtins(
                    read_roots=resolved_read,
                    write_root=resolved_write,
                    local_import_roots=local_roots,
                ),
            }
            if bindings:
                ns.update(bindings)
            code_obj = compile(code, "<offline_python>", "exec")
            exec(code_obj, ns)
            return ns.get("RESULT")

        return self._run_guarded(
            fn=invoke,
            extra_sys_paths=import_roots,
            timeout_s=timeout_s,
            bridge=bridge,
        )
