"""Workspace bootstrap, ``bwrap`` ``readonly_paths``, and native gate-free SHA-256 freezing.

Directly reuses upstream ``orchestrator.files.hashes`` (which rejects symlinks
and computes full SHA-256 digests) for Playground sealing and Exam integrity
verification across Direct and multi-parent Transfer runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from typing import Any

from orchestrator.files import hashes as upstream_hashes

from .env_client_src import render_env_client_py

MANIFEST_NAME = "frozen-manifest.sha256"
EXPERIENCE_LOCAL_ENTRIES = (
    "instruction.md",
    "primitives",
    "scripts",
    "observations",
    "submission",
    "scratch",
    ".roborsibench_ipc",
)

STARTER_SOLUTION_PY = """# Task understanding and next-step rationale:
# Inspect the live instruction and step-0 observation before moving the robot.

print(get_instruction())
obs = get_observation()
print("Step budget:", obs.get("step_budget"))
"""


def _format_manifest(digest_map: dict[str, str]) -> str:
    rows = sorted(
        (Path(rel).as_posix(), sha)
        for rel, sha in digest_map.items()
        if Path(rel).name != MANIFEST_NAME
    )
    return "".join(f"{sha}  {rel}\n" for rel, sha in rows)


class WorkspaceManager:
    """Manage EmbodiedEvo's workspace files, ``readonly_paths``, and SHA-256 manifests."""

    def __init__(
        self, prompts: dict[str, Any], exam: bool, *, workspace: Path | None = None
    ) -> None:
        self.workspace = (workspace or Path.cwd()).resolve()
        self.exam = bool(exam)
        self.skills_root = (self.workspace / "skills").resolve()
        self.lessons_root = (self.workspace / "lessons").resolve()

        exp_dirs = prompts.get("experience_dirs") or {}
        skills_rel = Path(exp_dirs.get("skills", "skills"))
        lessons_rel = Path(exp_dirs.get("lessons", "lessons"))
        if skills_rel.is_absolute() or lessons_rel.is_absolute():
            raise ValueError("experience_dirs entries must be relative paths")

        self.write_skills = (self.workspace / skills_rel).resolve()
        self.write_lessons = (self.workspace / lessons_rel).resolve()
        if not self.write_skills.is_relative_to(self.skills_root):
            raise ValueError(f"Invalid skills experience directory: {self.write_skills}")
        if not self.write_lessons.is_relative_to(self.lessons_root):
            raise ValueError(f"Invalid lessons experience directory: {self.write_lessons}")

        self.skills_root.mkdir(parents=True, exist_ok=True)
        self.lessons_root.mkdir(parents=True, exist_ok=True)
        if not self.exam:
            self.write_skills.mkdir(parents=True, exist_ok=True)
            self.write_lessons.mkdir(parents=True, exist_ok=True)
        else:
            self.verify_manifests()

        self._frozen_snapshot = self.snapshot_hashes()
        self.digest = hashlib.sha256(
            json.dumps(self._frozen_snapshot, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def bootstrap(self, *, instruction_md: str, primitives_md: str) -> None:
        """Create all workspace directories and read-only host files prior to ``api.model.coding``."""
        for sub in (
            "primitives",
            "scripts",
            "observations",
            "submission",
            "scratch",
            ".roborsibench_ipc",
        ):
            (self.workspace / sub).mkdir(parents=True, exist_ok=True)

        (self.workspace / "instruction.md").write_text(instruction_md, encoding="utf-8")
        (self.workspace / "primitives" / "primitives.md").write_text(
            primitives_md, encoding="utf-8"
        )
        env_py = self.workspace / "scripts" / "env.py"
        env_py.write_text(render_env_client_py(), encoding="utf-8")
        try:
            env_py.chmod(env_py.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass

        solution_py = self.workspace / "submission" / "solution.py"
        if not solution_py.exists():
            solution_py.write_text(STARTER_SOLUTION_PY, encoding="utf-8")

    def readonly_paths(self) -> list[str]:
        """Return top-level ``bwrap --ro-bind`` paths valid for ``core/workspace/coding.py``."""
        base = ["instruction.md", "primitives", "scripts", "observations"]
        if self.exam:
            base.extend(["skills", "lessons"])
        return base

    def snapshot_hashes(self) -> dict[str, str]:
        """Hash all regular files under ``skills/`` and ``lessons/`` via upstream ``hashes()``."""
        combined: dict[str, str] = {}
        for root_name, root_dir in (("skills", self.skills_root), ("lessons", self.lessons_root)):
            if not root_dir.is_dir():
                continue
            for rel, sha in upstream_hashes(root_dir).items():
                combined[f"{root_name}/{Path(rel).as_posix()}"] = sha
        return combined

    def seal_manifests(self, *, cleanup_local: bool = True) -> tuple[Path, Path]:
        """Native gate-free freeze: write SHA-256 manifests for skills & lessons and clean local dirs."""
        if self.exam:
            raise RuntimeError("Cannot seal frozen EmbodiedEvo experience during Exam")

        written: list[Path] = []
        for target_dir in (self.write_skills, self.write_lessons):
            target_dir.mkdir(parents=True, exist_ok=True)
            digest_map = upstream_hashes(target_dir)
            manifest_path = target_dir / MANIFEST_NAME
            manifest_path.write_text(_format_manifest(digest_map), encoding="utf-8")
            written.append(manifest_path)

        if cleanup_local:
            self.cleanup_local_dirs()
        return written[0], written[1]

    def cleanup_local_dirs(self) -> None:
        """Defensively remove ``_EXPERIENCE_LOCAL`` files/directories before Playground submit."""
        for name in EXPERIENCE_LOCAL_ENTRIES:
            target = self.workspace / name
            if target.is_symlink() or target.is_file():
                target.unlink(missing_ok=True)
            elif target.is_dir():
                shutil.rmtree(target, ignore_errors=True)

    def verify_manifests(self) -> None:
        """Verify every inherited ``frozen-manifest.sha256`` under ``skills/`` and ``lessons/``."""
        for base in (self.skills_root, self.lessons_root):
            if not base.is_dir():
                continue
            for manifest_path in sorted(base.rglob(MANIFEST_NAME)):
                if manifest_path.is_symlink():
                    raise RuntimeError(f"Symlink manifest forbidden: {manifest_path}")
                scope_dir = manifest_path.parent.resolve()
                if not scope_dir.is_relative_to(base):
                    raise RuntimeError(f"Manifest outside experience root: {manifest_path}")
                expected = manifest_path.read_text(encoding="utf-8")
                actual = _format_manifest(upstream_hashes(scope_dir))
                if expected != actual:
                    raise RuntimeError(
                        f"Frozen EmbodiedEvo experience changed under {scope_dir.relative_to(self.workspace)}"
                    )

    def verify_frozen(self) -> str:
        """Verify in Exam that no file under ``skills/`` or ``lessons/`` was modified."""
        if not self.exam:
            return self.digest
        self.verify_manifests()
        current = self.snapshot_hashes()
        if current != self._frozen_snapshot:
            raise RuntimeError("Frozen EmbodiedEvo experience changed during Exam")
        return self.digest

    def experience_listing(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {"skills": [], "lessons": []}
        for name, base in (("skills", self.skills_root), ("lessons", self.lessons_root)):
            if not base.is_dir():
                continue
            result[name] = sorted(
                p.relative_to(self.workspace).as_posix()
                for p in base.rglob("*")
                if p.is_file() and p.name != MANIFEST_NAME
            )
        return result
