"""Bootstrap upstream RLinf/RPent submodule with provenance checks and Landlock-safe paths.

Importing ``policy.rpent.rpent_runtime``:
1. Configures ``TMPDIR`` inside ``$HOME/rpent_ephemeral/tmp`` (Landlock forbids ``/tmp``).
2. Disables Hugging Face remote memory sync (``HF_HUB_OFFLINE=1``).
3. Prepends ``policy/rpent/upstream`` onto ``sys.path`` and verifies that ``rpent``
   resolves strictly inside the pinned submodule checkout.
4. Redirects RPent's package logger output directory to ``$HOME/rpent_ephemeral/logs``
   so ``get_output_dir()`` never writes into read-only ``upstream/``.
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
    override = os.environ.get("RPENT_EPHEMERAL_DIR")
    base = Path(override).expanduser() if override else (Path.home() / "rpent_ephemeral")
    base = base.resolve()
    tmp_dir = base / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(tmp_dir)
    os.environ["TEMP"] = str(tmp_dir)
    os.environ["TMP"] = str(tmp_dir)
    return base


def _install_windows_fcntl_shim() -> None:
    """Provide an in-process flock shim only on Windows for CPU unit testing.

    Production RoboRSIBench runs on Linux where Python's native ``fcntl`` module
    is always present; this helper is a complete no-op on non-Windows hosts.
    """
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
    """Add ``policy/rpent/upstream`` to ``sys.path`` and verify ``rpent`` provenance."""
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    eph = ephemeral_root()
    _install_windows_fcntl_shim()

    if not (SOURCE / "rpent" / "__init__.py").is_file():
        raise ImportError(
            f"Pinned RPent submodule not initialized at {SOURCE}. "
            "Run: git submodule update --init -- policy/rpent/upstream"
        )

    source_str = str(SOURCE)
    if source_str not in sys.path:
        sys.path.insert(0, source_str)

    import rpent  # noqa: E402

    actual_pkg = Path(rpent.__file__).resolve().parent
    expected_pkg = (SOURCE / "rpent").resolve()
    if actual_pkg != expected_pkg:
        raise ImportError(
            f"RPent provenance check failed: imported rpent from {actual_pkg}, "
            f"expected pinned submodule at {expected_pkg}"
        )

    from rpent.utils import logging as rpent_logging  # noqa: E402

    logs_dir = eph / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    if rpent_logging._output_dir is None:
        rpent_logging.init_output_dir(logs_dir)

    return expected_pkg


UPSTREAM_RPENT_PKG = ensure_upstream_loaded()

__all__ = ["ROOT", "SOURCE", "UPSTREAM_RPENT_PKG", "ephemeral_root", "ensure_upstream_loaded"]
