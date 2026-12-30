"""Optional ``self_curate`` Markdown task skills under ``lessons/<scoped>/fast_rua/``.

In default ``zero_shot`` mode, no files are written and no curation occurs.
In optional ``self_curate`` mode, Playground distills concise Markdown task
skills into ``lessons/<scoped>/fast_rua/skills/*.md``, seals them with
``frozen-manifest.sha256``, and aggregates inherited Transfer parents into
Fast-RUA's native ``## Task-specific skill`` Task Card prompt slot.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

MANIFEST_NAME = "frozen-manifest.sha256"
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_slug(raw: str, *, fallback: str = "task_skill") -> str:
    cleaned = SAFE_NAME_RE.sub("_", str(raw or fallback)).strip("._")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:96]


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _assert_clean_tree(directory: Path) -> None:
    if not directory.exists():
        return
    if directory.is_symlink():
        raise RuntimeError(f"Symlink is forbidden in Fast-RUA skills: {directory}")
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"Symlink is forbidden in Fast-RUA skills: {path}")
        if path.name == ".git":
            raise RuntimeError(f"Nested .git is forbidden in Fast-RUA skills: {path}")


class SkillStore:
    """Manage Fast-RUA's optional ``self_curate`` task skills and Exam SHA-256 verification."""

    def __init__(
        self, prompts: dict[str, Any], exam: bool, *, workspace: Path | None = None
    ) -> None:
        self.workspace = (workspace or Path.cwd()).resolve()
        self.exam = bool(exam)
        self.lessons_root = (self.workspace / "lessons").resolve()

        exp_dirs = prompts.get("experience_dirs") or {}
        lessons_rel = Path(exp_dirs.get("lessons", "lessons"))
        if lessons_rel.is_absolute():
            raise ValueError("experience_dirs.lessons must be a relative path")
        self.write_root = (self.workspace / lessons_rel / "fast_rua").resolve()
        if not self.write_root.is_relative_to(self.lessons_root):
            raise ValueError(f"Invalid Fast-RUA lessons directory: {self.write_root}")
        self.skills_dir = self.write_root / "skills"

        if self.exam:
            self.verify_manifests()
        self._check_all_clean()
        self._frozen_snapshot = self.snapshot_hashes()
        self.digest = hashlib.sha256(
            json.dumps(self._frozen_snapshot, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def all_fastrua_roots(self) -> list[Path]:
        if not self.lessons_root.is_dir():
            return []
        roots: list[Path] = []
        for candidate in sorted(self.lessons_root.rglob("fast_rua")):
            if candidate.is_symlink():
                raise RuntimeError(f"Symlink is forbidden in Fast-RUA skills: {candidate}")
            if candidate.is_dir():
                resolved = candidate.resolve()
                if resolved.is_relative_to(self.lessons_root):
                    roots.append(resolved)
        if self.write_root in roots:
            roots = [r for r in roots if r != self.write_root] + [self.write_root]
        return roots

    def _check_all_clean(self) -> None:
        for root in self.all_fastrua_roots():
            _assert_clean_tree(root)

    def save_skill(self, slug: str, markdown: str) -> Path:
        if self.exam:
            raise PermissionError("Fast-RUA skills are frozen during Exam")
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        safe = sanitize_slug(slug)
        dest = (self.skills_dir / f"{safe}.md").resolve()
        if not dest.is_relative_to(self.skills_dir.resolve()):
            raise ValueError(f"Invalid skill slug: {slug!r}")
        dest.write_text(markdown.strip() + "\n", encoding="utf-8")
        return dest

    def render_task_skill_slot(self, *, max_chars: int = 8000) -> str:
        """Render inherited & local Markdown skills for Fast-RUA's ``## Task-specific skill`` slot."""
        chunks: list[str] = []
        for root in self.all_fastrua_roots():
            sdir = root / "skills"
            if not sdir.is_dir():
                continue
            for md in sorted(sdir.glob("*.md")):
                rel = md.relative_to(self.workspace).as_posix()
                body = md.read_text(encoding="utf-8", errors="replace").strip()
                if body:
                    chunks.append(f"### {rel}\n{body}")
        if not chunks:
            return ""
        return "\n\n".join(chunks)[:max_chars]

    def build_manifest(self, root: Path) -> str:
        root = root.resolve()
        _assert_clean_tree(root)
        rows: list[tuple[str, str]] = []
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_file() and path.name != MANIFEST_NAME:
                    rows.append((path.relative_to(root).as_posix(), _sha256_file(path)))
        rows.sort(key=lambda item: item[0])
        return "".join(f"{sha}  {rel}\n" for rel, sha in rows)

    def seal_manifest(self) -> Path | None:
        if self.exam:
            raise RuntimeError("Cannot seal Fast-RUA skills during Exam")
        if not self.write_root.is_dir():
            return None
        self._check_all_clean()
        manifest_path = self.write_root / MANIFEST_NAME
        manifest_path.write_text(self.build_manifest(self.write_root), encoding="utf-8")
        return manifest_path

    def verify_manifests(self) -> None:
        if not self.lessons_root.is_dir():
            return
        for manifest_path in sorted(self.lessons_root.glob(f"**/fast_rua/{MANIFEST_NAME}")):
            if manifest_path.is_symlink():
                raise RuntimeError(f"Symlink manifest forbidden: {manifest_path}")
            root = manifest_path.parent.resolve()
            if not root.is_relative_to(self.lessons_root):
                raise RuntimeError(f"Manifest outside lessons root: {manifest_path}")
            expected = manifest_path.read_text(encoding="utf-8")
            actual = self.build_manifest(root)
            if expected != actual:
                raise RuntimeError(
                    f"Frozen Fast-RUA skills changed under {root.relative_to(self.workspace)}"
                )

    def snapshot_hashes(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for root in self.all_fastrua_roots():
            _assert_clean_tree(root)
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    result[path.relative_to(self.workspace).as_posix()] = _sha256_file(path)
        return result

    def verify_frozen(self) -> str:
        if not self.exam:
            return self.digest
        self.verify_manifests()
        current = self.snapshot_hashes()
        if current != self._frozen_snapshot:
            raise RuntimeError("Frozen Fast-RUA skills changed during Exam")
        return self.digest
