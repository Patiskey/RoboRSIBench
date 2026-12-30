"""Persistent RAX experience layout, multi-parent aggregation, and SHA-256 freezing.

RoboRSIBench inherits only ``skills/`` and ``lessons/`` under ``experience_only`` and
``compose_experience`` modes, and rejects any symlink anywhere in the workspace during
``Versions.freeze()``. This module keeps all durable RAX state under:

- ``<workspace>/<scoped_skills>/rax/``:
  - ``skill-library/INDEX.md`` and ``skill-library/skills/<slug>/...``
  - ``controllers/<task_id>/{controller.py, manifest.json, ...}``
  - ``frozen-manifest.sha256``
- ``<workspace>/<scoped_lessons>/rax/``:
  - ``memory/{PROGRESS.md, TIPS.md, INDEX.md}``
  - ``handoff/README.md``
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

SAFE_TASK_RE = re.compile(r"[^A-Za-z0-9._-]+")

DEFAULT_SKILL_INDEX = """# Skill index

| Skill | Status | What it does | When to use |
|---|---|---|---|
"""

DEFAULT_PROGRESS = """# Progress

Record explored attempts, observations, verified measurements, and open issues here.
"""

DEFAULT_TIPS = """# Tips

Record verified robot-specific measurements, grasp offsets, camera caveats, and failure avoidances here.
"""

DEFAULT_MEMORY_INDEX = """# Memory index

- `PROGRESS.md`: attempt-by-attempt exploration log and remaining blockers
- `TIPS.md`: verified measurements and reusable control/perception lessons
- `../handoff/README.md`: concise summary for transfer or future exam attempts
"""

DEFAULT_HANDOFF = """# Handoff

Summarize proven subskills, verified coordinates/offsets, and unresolved edge cases for future runs.
"""


def sanitize_task_id(task_id: str) -> str:
    """Convert an arbitrary RoboRSIBench task identifier into a safe single directory name."""
    cleaned = SAFE_TASK_RE.sub("_", str(task_id or "default_task")).strip("._")
    if not cleaned or cleaned in (".", ".."):
        return "default_task"
    return cleaned[:96]


def _assert_clean_tree(directory: Path) -> None:
    """Reject symlinks and nested .git directories anywhere inside a durable experience tree."""
    if not directory.exists():
        return
    if directory.is_symlink():
        raise RuntimeError(f"Symlink is forbidden in RAX experience: {directory}")
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"Symlink is forbidden in RAX experience: {path}")
        if path.name == ".git":
            raise RuntimeError(f"Nested .git directory is forbidden in RAX experience: {path}")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_frontmatter(text: str) -> dict[str, str]:
    match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", text, re.S)
    if not match:
        return {}
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            value = re.sub(r"\s+#.*$", "", value)
            fields[key.strip()] = value.strip().strip("\"'")
    return fields


class RaxMemory:
    """Manage RAX skills, controllers, notes, Transfer aggregation, and Exam freeze checks."""

    def __init__(self, prompts: dict[str, Any], exam: bool, *, root: Path | None = None):
        self.root = (root or Path.cwd()).resolve()
        self.exam = bool(exam)
        self.skills_root = (self.root / "skills").resolve()
        self.lessons_root = (self.root / "lessons").resolve()

        exp_dirs = prompts.get("experience_dirs") or {}
        skills_rel = Path(exp_dirs.get("skills", "skills"))
        lessons_rel = Path(exp_dirs.get("lessons", "lessons"))
        if skills_rel.is_absolute() or lessons_rel.is_absolute():
            raise ValueError("experience_dirs entries must be relative paths")

        self.write_skills = (self.root / skills_rel / "rax").resolve()
        self.write_lessons = (self.root / lessons_rel / "rax").resolve()
        if not self.write_skills.is_relative_to(self.skills_root):
            raise ValueError(f"Invalid skills experience directory: {self.write_skills}")
        if not self.write_lessons.is_relative_to(self.lessons_root):
            raise ValueError(f"Invalid lessons experience directory: {self.write_lessons}")

        self.skill_library_dir = self.write_skills / "skill-library"
        self.controllers_dir = self.write_skills / "controllers"
        self.memory_dir = self.write_lessons / "memory"
        self.handoff_dir = self.write_lessons / "handoff"

        if not self.exam:
            self._bootstrap_playground_dirs()
        else:
            self.verify_manifests()

        self._check_all_clean()
        self.frozen_snapshot = self.snapshot_hashes()
        self.digest = hashlib.sha256(
            json.dumps(self.frozen_snapshot, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def _bootstrap_playground_dirs(self) -> None:
        (self.skill_library_dir / "skills").mkdir(parents=True, exist_ok=True)
        self.controllers_dir.mkdir(parents=True, exist_ok=True)
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.handoff_dir.mkdir(parents=True, exist_ok=True)
        defaults = [
            (self.skill_library_dir / "INDEX.md", DEFAULT_SKILL_INDEX),
            (self.memory_dir / "PROGRESS.md", DEFAULT_PROGRESS),
            (self.memory_dir / "TIPS.md", DEFAULT_TIPS),
            (self.memory_dir / "INDEX.md", DEFAULT_MEMORY_INDEX),
            (self.handoff_dir / "README.md", DEFAULT_HANDOFF),
        ]
        for path, content in defaults:
            if not path.exists():
                path.write_text(content, encoding="utf-8")

    def _discover_rax_roots(self, base: Path) -> list[Path]:
        if not base.is_dir():
            return []
        roots: list[Path] = []
        for candidate in sorted(base.rglob("rax")):
            if candidate.is_dir() and not candidate.is_symlink():
                resolved = candidate.resolve()
                if resolved.is_relative_to(base):
                    roots.append(resolved)
        return roots

    def all_skill_rax_roots(self) -> list[Path]:
        roots = self._discover_rax_roots(self.skills_root)
        # Put the current task's write scope last so it wins on slug collisions.
        if self.write_skills in roots:
            roots = [r for r in roots if r != self.write_skills] + [self.write_skills]
        return roots

    def all_lesson_rax_roots(self) -> list[Path]:
        roots = self._discover_rax_roots(self.lessons_root)
        if self.write_lessons in roots:
            roots = [r for r in roots if r != self.write_lessons] + [self.write_lessons]
        return roots

    def _check_all_clean(self) -> None:
        for base in self.all_skill_rax_roots():
            _assert_clean_tree(base)
        for base in self.all_lesson_rax_roots():
            _assert_clean_tree(base)

    def _paired_lessons_dir(self, skill_rax_dir: Path) -> Path:
        rel = skill_rax_dir.resolve().relative_to(self.skills_root)
        return (self.lessons_root / rel).resolve()

    def build_manifest(self, skill_rax_dir: Path, lessons_rax_dir: Path | None = None) -> str:
        """Build scope-relative SHA-256 manifest covering both skills/.../rax and lessons/.../rax.

        Scope-relative entries remain valid even when RoboRSIBench composes parent
        experience directories into subdirectories during Transfer.
        """
        skill_rax_dir = skill_rax_dir.resolve()
        lessons_dir = (
            lessons_rax_dir.resolve()
            if lessons_rax_dir is not None
            else self._paired_lessons_dir(skill_rax_dir)
        )
        _assert_clean_tree(skill_rax_dir)
        _assert_clean_tree(lessons_dir)

        entries: list[tuple[str, str]] = []
        if skill_rax_dir.is_dir():
            for path in sorted(skill_rax_dir.rglob("*")):
                if path.is_file() and path.name != "frozen-manifest.sha256":
                    rel = "skills/" + path.relative_to(skill_rax_dir).as_posix()
                    entries.append((rel, _sha256_file(path)))
        if lessons_dir.is_dir():
            for path in sorted(lessons_dir.rglob("*")):
                if path.is_file():
                    rel = "lessons/" + path.relative_to(lessons_dir).as_posix()
                    entries.append((rel, _sha256_file(path)))
        entries.sort(key=lambda row: row[0])
        return "".join(f"{digest}  {rel}\n" for rel, digest in entries)

    def seal(self) -> Path:
        """Write frozen-manifest.sha256 for the current Playground node before submission."""
        if self.exam:
            raise RuntimeError("Cannot seal frozen RAX experience during Exam")
        self._check_all_clean()
        manifest_text = self.build_manifest(self.write_skills, self.write_lessons)
        target = self.write_skills / "frozen-manifest.sha256"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(manifest_text, encoding="utf-8")
        return target

    def verify_manifests(self) -> None:
        """Verify every inherited frozen-manifest.sha256 in Exam mode."""
        if not self.skills_root.is_dir():
            return
        for manifest_path in sorted(self.skills_root.glob("**/rax/frozen-manifest.sha256")):
            if manifest_path.is_symlink():
                raise RuntimeError(f"Symlink manifest forbidden: {manifest_path}")
            skill_rax_dir = manifest_path.parent.resolve()
            if not skill_rax_dir.is_relative_to(self.skills_root):
                raise RuntimeError(f"Manifest outside skills root: {manifest_path}")
            expected = manifest_path.read_text(encoding="utf-8")
            actual = self.build_manifest(skill_rax_dir)
            if expected != actual:
                raise RuntimeError(
                    f"Frozen RAX experience changed under {skill_rax_dir.relative_to(self.root)}"
                )

    def snapshot_hashes(self) -> dict[str, str]:
        """Return a map of workspace-relative paths to SHA-256 digests across all RAX trees."""
        result: dict[str, str] = {}
        for tree in (*self.all_skill_rax_roots(), *self.all_lesson_rax_roots()):
            if not tree.is_dir():
                continue
            for path in sorted(tree.rglob("*")):
                if path.is_symlink():
                    raise RuntimeError(f"Symlink is forbidden in RAX experience: {path}")
                if path.is_file():
                    result[path.relative_to(self.root).as_posix()] = _sha256_file(path)
        return result

    def verify_frozen(self) -> str:
        """Verify during Exam that no inherited RAX skill, controller, or lesson changed."""
        if not self.exam:
            return self.digest
        self.verify_manifests()
        current = self.snapshot_hashes()
        if current != self.frozen_snapshot:
            raise RuntimeError("Frozen RAX experience changed during Exam")
        return self.digest

    def aggregated_skills(self) -> dict[str, dict[str, Any]]:
        """Discover all skills across inherited and local RAX skill libraries."""
        discovered: dict[str, dict[str, Any]] = {}
        for rax_root in self.all_skill_rax_roots():
            skills_dir = rax_root / "skill-library" / "skills"
            if not skills_dir.is_dir():
                continue
            for folder in sorted(skills_dir.iterdir()):
                if not folder.is_dir() or folder.is_symlink():
                    continue
                skill_md = folder / "SKILL.md"
                if not skill_md.is_file():
                    continue
                meta = _parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
                entry_rel = meta.get("entry", "code/run.py")
                entry_path = (folder / entry_rel).resolve()
                code_dir = (folder / "code").resolve()
                discovered[folder.name] = {
                    "slug": folder.name,
                    "folder": folder.resolve(),
                    "scope_rel": folder.resolve().relative_to(self.root).as_posix(),
                    "skill_md": skill_md.resolve(),
                    "entry_rel": entry_rel,
                    "entry_path": entry_path if entry_path.is_file() else None,
                    "code_dir": code_dir if code_dir.is_dir() else None,
                    "status": meta.get("status", "draft"),
                    "description": meta.get("description", ""),
                    "robot": meta.get("robot", ""),
                    "frontmatter": meta,
                }
        return discovered

    def skill_code_dirs(self) -> list[Path]:
        """Return all discovered skill ``code/`` directories for safe cross-skill imports."""
        dirs: list[Path] = []
        for info in self.aggregated_skills().values():
            code_dir = info.get("code_dir")
            if isinstance(code_dir, Path) and code_dir.is_dir():
                dirs.append(code_dir)
        return dirs

    def find_controller(
        self, task_id: str, *, require_qualified: bool = True
    ) -> dict[str, Any] | None:
        """Find a task-specific compiled controller strictly matching ``task_id``.

        Never returns a prerequisite task's controller during Transfer.
        """
        safe_id = sanitize_task_id(task_id)
        candidates: list[dict[str, Any]] = []
        for rax_root in self.all_skill_rax_roots():
            ctrl_dir = (rax_root / "controllers" / safe_id).resolve()
            manifest_path = ctrl_dir / "manifest.json"
            if not manifest_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if manifest.get("safe_task_id") != safe_id and manifest.get("task_id") != task_id:
                continue
            entry_rel = manifest.get("entry", "controller.py")
            entry_path = (ctrl_dir / entry_rel).resolve()
            if not entry_path.is_relative_to(ctrl_dir) or not entry_path.is_file():
                continue
            files_map = manifest.get("files") or {}
            integrity_ok = True
            for rel, expected_sha in files_map.items():
                fpath = (ctrl_dir / rel).resolve()
                if (
                    not fpath.is_relative_to(ctrl_dir)
                    or not fpath.is_file()
                    or _sha256_file(fpath) != expected_sha
                ):
                    integrity_ok = False
                    break
            if not integrity_ok:
                if self.exam:
                    raise RuntimeError(
                        f"Controller manifest integrity check failed for {safe_id}"
                    )
                continue
            qualified = bool(manifest.get("rehearsal_qualified", False))
            if require_qualified and not qualified:
                continue
            candidates.append(
                {
                    "task_id": task_id,
                    "safe_task_id": safe_id,
                    "dir": ctrl_dir,
                    "scope_rel": ctrl_dir.relative_to(self.root).as_posix(),
                    "entry_path": entry_path,
                    "manifest": manifest,
                    "rehearsal_qualified": qualified,
                }
            )
        return candidates[-1] if candidates else None

    def summary(self, task_id: str) -> dict[str, Any]:
        skills = self.aggregated_skills()
        ctrl = self.find_controller(task_id, require_qualified=False)
        return {
            "exam_frozen": self.exam,
            "write_skills_rel": self.write_skills.relative_to(self.root).as_posix(),
            "write_lessons_rel": self.write_lessons.relative_to(self.root).as_posix(),
            "discovered_skills": [
                {
                    "slug": s["slug"],
                    "status": s["status"],
                    "description": s["description"],
                    "scope_rel": s["scope_rel"],
                    "entry_rel": s["entry_rel"],
                }
                for s in skills.values()
            ],
            "matched_controller": (
                {
                    "scope_rel": ctrl["scope_rel"],
                    "rehearsal_qualified": ctrl["rehearsal_qualified"],
                    "rehearsals": ctrl["manifest"].get("rehearsals", [])[-3:],
                }
                if ctrl is not None
                else None
            ),
            "lesson_scopes": [
                p.relative_to(self.root).as_posix() for p in self.all_lesson_rax_roots()
            ],
        }

    def inherited_prompt_bundle(self, task_id: str, *, max_chars: int = 16000) -> str:
        """Render a concise digest of inherited skills, tips, progress, and handoff notes."""
        parts: list[str] = []
        skills = self.aggregated_skills()
        if skills:
            lines = ["## Inherited & Local Skills (via RAX Skill Library)"]
            for s in skills.values():
                lines.append(
                    f"- `{s['slug']}` [{s['status']}] ({s['scope_rel']}/{s['entry_rel']}): {s['description']}"
                )
            parts.append("\n".join(lines))
        else:
            parts.append("## Inherited & Local Skills\n(None yet)")

        ctrl = self.find_controller(task_id, require_qualified=False)
        if ctrl is not None:
            parts.append(
                f"## Task Controller for `{task_id}`\n"
                f"- Path: `{ctrl['scope_rel']}/controller.py`\n"
                f"- Rehearsal qualified: `{ctrl['rehearsal_qualified']}`"
            )

        for lesson_root in self.all_lesson_rax_roots():
            rel_scope = lesson_root.relative_to(self.root).as_posix()
            for rel_file in ("handoff/README.md", "memory/TIPS.md", "memory/PROGRESS.md"):
                path = lesson_root / rel_file
                if not path.is_file():
                    continue
                content = path.read_text(encoding="utf-8", errors="replace").strip()
                if not content:
                    continue
                parts.append(f"### {rel_scope}/{rel_file}\n{content[:3000]}")

        combined = "\n\n".join(parts)
        return combined[:max_chars]
