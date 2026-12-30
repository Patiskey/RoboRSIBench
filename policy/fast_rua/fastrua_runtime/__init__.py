"""Bootstrap pinned roboterax/Fast-RUA submodule with provenance checks and Landlock-safe paths.

Importing ``policy.fast_rua.fastrua_runtime``:
1. Configures ``TMPDIR`` inside ``$HOME/fastrua_ephemeral/tmp`` and creates
   ``$HOME/fastrua_ephemeral/cell_scratch/`` for ``guarded_open``.
2. Prepends ``policy/fast_rua/upstream/harness/src`` onto ``sys.path`` and
   verifies that ``rua_harness`` resolves strictly inside the pinned submodule.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = (ROOT / "upstream" / "harness" / "src").resolve()


def ephemeral_root() -> Path:
    """Return a writable per-run scratch directory outside ``worktree`` and ``/tmp``."""
    override = os.environ.get("FASTRUA_EPHEMERAL_DIR")
    base = (
        Path(override).expanduser()
        if override
        else (Path.home() / "fastrua_ephemeral")
    )
    base = base.resolve()
    tmp_dir = base / "tmp"
    scratch_dir = base / "cell_scratch"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    scratch_dir.mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(tmp_dir)
    os.environ["TEMP"] = str(tmp_dir)
    os.environ["TMP"] = str(tmp_dir)
    return base


def cell_scratch_root() -> Path:
    return ephemeral_root() / "cell_scratch"


def ensure_upstream_loaded() -> Path:
    """Add ``policy/fast_rua/upstream/harness/src`` to ``sys.path`` and verify provenance."""
    ephemeral_root()
    expected_pkg = (SOURCE / "rua_harness").resolve()
    if not (expected_pkg / "__init__.py").is_file():
        raise ImportError(
            f"Pinned Fast-RUA submodule not initialized at {SOURCE}. "
            "Run: git submodule update --init -- policy/fast_rua/upstream"
        )

    source_str = str(SOURCE)
    if source_str not in sys.path:
        sys.path.insert(0, source_str)

    import rua_harness  # noqa: E402

    actual_pkg = Path(rua_harness.__file__).resolve().parent
    if actual_pkg != expected_pkg:
        raise ImportError(
            f"Fast-RUA provenance check failed: imported rua_harness from {actual_pkg}, "
            f"expected pinned submodule at {expected_pkg}"
        )
    return expected_pkg


UPSTREAM_RUA_HARNESS_PKG = ensure_upstream_loaded()

__all__ = [
    "ROOT",
    "SOURCE",
    "UPSTREAM_RUA_HARNESS_PKG",
    "cell_scratch_root",
    "ephemeral_root",
    "ensure_upstream_loaded",
]
