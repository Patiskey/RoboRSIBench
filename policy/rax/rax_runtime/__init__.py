"""Load and verify the pinned RAX upstream skills from the read-only policy snapshot."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = ROOT / "upstream"
UPSTREAM_SKILLS = UPSTREAM / "skills"

REQUIRED_UPSTREAM_SKILLS = (
    "autonomous-control/SKILL.md",
    "autonomous-control/references/checkpoints.md",
    "continual-learning/SKILL.md",
    "continual-learning/references/library-format.md",
    "experience-memory/SKILL.md",
    "manual-robot-control/SKILL.md",
    "object-localization/SKILL.md",
    "vlm-perception/SKILL.md",
    "templates/robot-interface/SKILL.md",
)


def verify_upstream() -> Path:
    """Ensure the pinned RAX upstream submodule is present inside the policy snapshot."""
    missing = [
        rel for rel in REQUIRED_UPSTREAM_SKILLS if not (UPSTREAM_SKILLS / rel).is_file()
    ]
    if missing:
        raise ImportError(
            "Missing pinned RAX upstream files under policy/rax/upstream/skills: "
            + ", ".join(missing)
        )
    return UPSTREAM_SKILLS


def load_upstream_skill(rel_path: str) -> str:
    """Read one verified upstream skill markdown document from the read-only snapshot."""
    base = verify_upstream().resolve()
    target = (base / rel_path).resolve()
    if not target.is_relative_to(base) or not target.is_file():
        raise FileNotFoundError(f"Unknown upstream RAX skill: {rel_path!r}")
    return target.read_text(encoding="utf-8")


def ephemeral_root() -> Path:
    """Return a writable per-run scratch root outside the inherited worktree.

    Under RoboRSIBench's Linux Landlock sandbox, ``/tmp`` is not writable whereas
    ``Path.home()`` (``scratch``) is writable and excluded from workspace snapshots.
    """
    override = os.environ.get("RAX_EPHEMERAL_DIR")
    root = Path(override).expanduser() if override else Path.home() / "rax_ephemeral"
    for child in ("tmp", "frames", "offline_out", "output", "scratch"):
        (root / child).mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(root / "tmp")
    return root.resolve()


verify_upstream()
