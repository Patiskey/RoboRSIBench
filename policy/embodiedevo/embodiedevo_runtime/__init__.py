"""Bootstrap pinned Einsia/EmbodiedEvo submodule with provenance checks and Landlock-safe paths.

Importing ``policy.embodiedevo.embodiedevo_runtime``:
1. Configures ``TMPDIR`` inside ``$HOME/embodiedevo_ephemeral/tmp`` (Landlock forbids ``/tmp``).
2. Prepends ``policy/embodiedevo/upstream`` onto ``sys.path`` and verifies that
   ``simulators.interactive`` and ``orchestrator.files`` resolve strictly inside
   the pinned submodule checkout.
"""

from __future__ import annotations

import os
import sys
import threading
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = (ROOT / "upstream").resolve()


def ephemeral_root() -> Path:
    """Return a writable per-run scratch directory outside ``worktree`` and ``/tmp``."""
    override = os.environ.get("EMBODIEDEVO_EPHEMERAL_DIR")
    base = (
        Path(override).expanduser()
        if override
        else (Path.home() / "embodiedevo_ephemeral")
    )
    base = base.resolve()
    tmp_dir = base / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(tmp_dir)
    os.environ["TEMP"] = str(tmp_dir)
    os.environ["TMP"] = str(tmp_dir)
    return base


def _install_windows_fcntl_shim() -> None:
    """Provide an in-process flock shim only on Windows for CPU unit tests."""
    if sys.platform != "win32" or "fcntl" in sys.modules:
        return
    shim = types.ModuleType("fcntl")
    shim.LOCK_SH = 1  # type: ignore[attr-defined]
    shim.LOCK_EX = 2  # type: ignore[attr-defined]
    shim.LOCK_NB = 4  # type: ignore[attr-defined]
    shim.LOCK_UN = 8  # type: ignore[attr-defined]
    _lock = threading.RLock()

    def _flock(_fd: object, _operation: int) -> None:
        with _lock:
            return None

    shim.flock = _flock  # type: ignore[attr-defined]
    sys.modules["fcntl"] = shim


def ensure_upstream_loaded() -> Path:
    """Add ``policy/embodiedevo/upstream`` to ``sys.path`` and assert module provenance."""
    ephemeral_root()
    _install_windows_fcntl_shim()

    expected_interactive = (SOURCE / "simulators" / "interactive.py").resolve()
    if not expected_interactive.is_file():
        raise ImportError(
            f"Pinned EmbodiedEvo submodule not initialized at {SOURCE}. "
            "Run: git submodule update --init -- policy/embodiedevo/upstream"
        )

    source_str = str(SOURCE)
    if source_str not in sys.path:
        sys.path.insert(0, source_str)

    from simulators import interactive as upstream_interactive  # noqa: E402
    from orchestrator import files as upstream_files  # noqa: E402

    actual_interactive = Path(upstream_interactive.__file__).resolve()
    if actual_interactive != expected_interactive:
        raise ImportError(
            f"EmbodiedEvo provenance check failed: imported interactive.py from "
            f"{actual_interactive}, expected {expected_interactive}"
        )

    expected_files = (SOURCE / "orchestrator" / "files.py").resolve()
    actual_files = Path(upstream_files.__file__).resolve()
    if actual_files != expected_files:
        raise ImportError(
            f"EmbodiedEvo provenance check failed: imported orchestrator/files.py from "
            f"{actual_files}, expected {expected_files}"
        )
    return expected_interactive


UPSTREAM_INTERACTIVE = ensure_upstream_loaded()

__all__ = [
    "ROOT",
    "SOURCE",
    "UPSTREAM_INTERACTIVE",
    "ephemeral_root",
    "ensure_upstream_loaded",
]
