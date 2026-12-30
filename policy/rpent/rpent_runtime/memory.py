"""Sandboxed, multi-parent RPent 3-layer memory manager with SHA-256 freezing.

Subclasses upstream ``rpent.memory.manager.MemoryManager`` to preserve 100% of
RPent's YAML frontmatter validation, canonical-ID deduplication, evidence
merging, confidence promotion (``single-shot -> probable -> verified``), and
``MEMORY.md`` index generation while fixing three sandbox/Transfer constraints:

1. Relative paths resolve against RoboRSIBench's workspace (never read-only
   ``upstream/``) under a strict read/write whitelist.
2. Transient ``_internal/`` state (``merge.lock``, ``inbox/``, ``merged/``,
   ``conflicts/``) lives strictly under ``$HOME/rpent_ephemeral/memory_internal/``
   — never inside ``lessons/`` so workspace snapshots stay clean.
3. Supports multi-parent Transfer aggregation across ``lessons/**/rpent/`` and
   scope-relative ``frozen-manifest.sha256`` sealing & Exam tamper checks.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from rpent.memory.manager import (
    MemoryManager,
    _canonical_id,
    _merge_evidence,
    _render,
    _split_frontmatter,
    _validate,
)

from . import ephemeral_root

SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
MANIFEST_NAME = "frozen-manifest.sha256"


def sanitize_token(raw: str, *, fallback: str = "task") -> str:
    cleaned = SAFE_NAME_RE.sub("_", str(raw or fallback)).strip("._")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:96]


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _assert_clean_durable_tree(directory: Path) -> None:
    """Reject symlinks, nested ``.git``, and ``_internal`` inside durable ``lessons/``."""
    if not directory.exists():
        return
    if directory.is_symlink():
        raise RuntimeError(f"Symlink is forbidden in RPent memory: {directory}")
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"Symlink is forbidden in RPent memory: {path}")
        if path.name == ".git":
            raise RuntimeError(f"Nested .git directory is forbidden in RPent memory: {path}")
        if path.name == "_internal":
            raise RuntimeError(
                f"Transient _internal directory must not exist inside durable memory: {path}"
            )


class RoboRSIBenchMemoryManager(MemoryManager):
    """RoboRSIBench-isolated 3-layer RPent memory corpus with Transfer & Exam sealing."""

    file_tool_description = (
        " Paths resolve relative to the evaluation workspace. Published durable memory "
        "under lessons/**/rpent/ is strictly read-only."
    )

    def __init__(
        self,
        prompts: dict[str, Any],
        exam: bool,
        *,
        workspace: Path | None = None,
        ephemeral_dir: Path | None = None,
        inbox_cell_tag: str | None = None,
    ) -> None:
        self.workspace = (workspace or Path.cwd()).resolve()
        self.exam = bool(exam)
        self.lessons_root = (self.workspace / "lessons").resolve()
        self.prompts_root = (self.workspace / "prompts").resolve()
        self.resources_root = (self.workspace / "resources").resolve()
        self.ephemeral_dir = (ephemeral_dir or ephemeral_root()).resolve()
        self._internal_root = (self.ephemeral_dir / "memory_internal").resolve()
        self._notes_root = (self.ephemeral_dir / "notes").resolve()

        exp_dirs = prompts.get("experience_dirs") or {}
        lessons_rel = Path(exp_dirs.get("lessons", "lessons"))
        if lessons_rel.is_absolute():
            raise ValueError("experience_dirs.lessons must be a relative path")
        write_root = (self.workspace / lessons_rel / "rpent").resolve()
        if not write_root.is_relative_to(self.lessons_root):
            raise ValueError(f"Invalid RPent lessons experience directory: {write_root}")

        super().__init__(
            write_root,
            memory_access="read_only" if self.exam else "inbox_write",
            inbox_cell_tag=inbox_cell_tag,
        )

        self._notes_root.mkdir(parents=True, exist_ok=True)
        if not self.exam:
            self._bootstrap_playground_dirs()
        else:
            self.verify_manifests()

        self._check_all_clean()
        self._frozen_snapshot = self.snapshot_hashes()
        self.digest = hashlib.sha256(
            json.dumps(self._frozen_snapshot, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def _bootstrap_playground_dirs(self) -> None:
        for sub in ("global", "task-family", "task-specific"):
            (self._root / sub).mkdir(parents=True, exist_ok=True)
        for sub in ("inbox", "merged", "conflicts"):
            (self._internal_root / sub).mkdir(parents=True, exist_ok=True)

    def sync(
        self,
        *,
        remote_repo: str = "",
        allow_patterns: tuple[str, ...] | None = None,
    ) -> Path:
        """Remote Hugging Face sync is permanently disabled inside RoboRSIBench."""
        return self._root

    def all_memory_roots(self) -> list[Path]:
        """Discover all durable ``lessons/**/rpent/`` directories (current write scope last)."""
        if not self.lessons_root.is_dir():
            return []
        roots: list[Path] = []
        for candidate in sorted(self.lessons_root.rglob("rpent")):
            if candidate.is_symlink():
                raise RuntimeError(f"Symlink is forbidden in RPent memory: {candidate}")
            if candidate.is_dir():
                resolved = candidate.resolve()
                if resolved.is_relative_to(self.lessons_root):
                    roots.append(resolved)
        if self._root in roots:
            roots = [r for r in roots if r != self._root] + [self._root]
        return roots

    def _check_all_clean(self) -> None:
        for mem_root in self.all_memory_roots():
            _assert_clean_durable_tree(mem_root)

    def _resolve_input_path(self, path: str | Path) -> Path:
        raw = Path(path)
        candidate = raw if raw.is_absolute() else (self.workspace / raw)
        if candidate.is_symlink():
            raise PermissionError(f"Symlink access is denied: {path}")
        return candidate.resolve()

    def _authorize(self, path: str | Path, *, write: bool) -> Path:
        resolved = self._resolve_input_path(path)
        if write:
            if self.exam or self._memory_access != "inbox_write":
                raise PermissionError(f"writing to memory is denied in this mode: {path}")
            if self._inbox_cell_tag:
                inbox_dir = (self._internal_root / "inbox" / self._inbox_cell_tag).resolve()
                if resolved.is_relative_to(inbox_dir):
                    return resolved
            if resolved.is_relative_to(self._notes_root):
                return resolved
            raise PermissionError(f"writing outside memory inbox/notes is denied: {path}")

        # Read whitelist:
        # 1. Any durable lessons/**/rpent/ tree (public tiers + root *.md only).
        if resolved == self.lessons_root:
            return resolved
        for mem_root in self.all_memory_roots():
            if resolved == mem_root or resolved.is_relative_to(mem_root):
                parts = resolved.relative_to(mem_root).parts
                if not parts:
                    return resolved
                if parts[0] in {"global", "task-family", "task-specific", "results"}:
                    return resolved
                if len(parts) == 1 and parts[0].endswith(".md"):
                    return resolved
                raise PermissionError(f"reading this memory path is denied: {path}")
        # Allow listing parent scope directories inside lessons/ so the agent can discover Transfer roots.
        if resolved.is_relative_to(self.lessons_root) and resolved.is_dir():
            return resolved

        # 2. Host platform inputs: <workspace>/prompts/ and <workspace>/resources/.
        if resolved.is_relative_to(self.prompts_root) or resolved.is_relative_to(
            self.resources_root
        ):
            return resolved

        # 3. Active ephemeral directory (notes/, session_*/, and Playground active inbox).
        if resolved.is_relative_to(self.ephemeral_dir):
            if resolved.is_relative_to(self._internal_root):
                if not self.exam and self._inbox_cell_tag:
                    inbox_dir = (
                        self._internal_root / "inbox" / self._inbox_cell_tag
                    ).resolve()
                    if resolved.is_relative_to(inbox_dir):
                        return resolved
                raise PermissionError(f"reading internal memory staging is denied: {path}")
            return resolved

        raise PermissionError(f"reading outside authorized RoboRSIBench roots is denied: {path}")

    def list_directory(self, path: str | Path) -> tuple[Path, list[str] | None]:
        resolved = self.authorize_read(path)
        if not resolved.exists() or not resolved.is_dir():
            return resolved, None
        entries = sorted(os.listdir(resolved))
        # Hide manifest and any internal staging files from model-facing directory listings.
        hidden = {MANIFEST_NAME, "_internal", ".git"}
        if any(resolved == r for r in self.all_memory_roots()):
            entries = [e for e in entries if e not in hidden]
        elif resolved == self.ephemeral_dir:
            entries = [e for e in entries if e != "memory_internal"]
        return resolved, entries

    def inbox_dir(self, cell_tag: str) -> Path:
        safe_tag = sanitize_token(cell_tag, fallback="cell")
        target = (self._internal_root / "inbox" / safe_tag).resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target

    def write_inbox_draft(self, cell_tag: str, filename: str, content: str) -> Path:
        """Write a single sanitized Markdown draft into ephemeral ``memory_internal/inbox/``."""
        if self.exam:
            raise PermissionError("Cannot stage memory drafts during Exam")
        stem = sanitize_token(Path(filename).stem, fallback="draft")
        inbox = self.inbox_dir(cell_tag)
        dest = (inbox / f"{stem}.md").resolve()
        if not dest.is_relative_to(inbox):
            raise ValueError(f"Invalid draft filename: {filename!r}")
        dest.write_text(str(content), encoding="utf-8")
        return dest

    def merge_memory(
        self,
        *,
        cell_tag: str,
        run_state_dir: str | Path,
        solved: bool,
        task_specific_note: str | None = None,
    ) -> dict[str, Any]:
        """Publish one cell's ephemeral inbox drafts into durable ``lessons/<scoped>/rpent/``.

        Reuses upstream RPent's frontmatter parsing, schema validation, canonical
        ID normalization, evidence merging, confidence promotion, and
        ``rebuild_index()`` while keeping ``_internal/`` outside ``lessons/``.
        """
        if self.exam:
            raise RuntimeError("Cannot merge memory during Exam")
        self.check_layout()
        safe_tag = sanitize_token(cell_tag, fallback="cell")
        root = self._root
        run_dir = Path(run_state_dir).resolve()
        internal = self._internal_root
        inbox = internal / "inbox" / safe_tag
        conflicts = internal / "conflicts"
        merged = internal / "merged"
        tiers = {
            "global": root / "global",
            "task-family": root / "task-family",
            "task": root / "task-specific",
        }
        for directory in (*tiers.values(), conflicts, merged, inbox.parent):
            directory.mkdir(parents=True, exist_ok=True)

        result: dict[str, Any] = {
            "cell": safe_tag,
            "global": 0,
            "task-family": 0,
            "task": 0,
            "evidence": 0,
            "conflicts": 0,
            "skipped": [],
        }
        lock_path = internal / "merge.lock"
        lock_path.touch(exist_ok=True)
        with lock_path.open("r+") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            published_draft = False
            if inbox.is_dir():
                for source in sorted(inbox.glob("*.md")):
                    try:
                        metadata, body = _split_frontmatter(source)
                        _validate(metadata)
                    except ValueError as exc:
                        result["skipped"].append(f"{source.name}: {exc}")
                        continue
                    memory_id = sanitize_token(
                        _canonical_id(source, metadata), fallback="lesson"
                    )
                    metadata["id"] = memory_id
                    destination = tiers[metadata["scope"]] / f"{memory_id}.md"
                    published_draft = True
                    if not destination.exists():
                        destination.write_text(_render(metadata, body), encoding="utf-8")
                        result[metadata["scope"]] += 1
                        continue
                    try:
                        old_metadata, old_body = _split_frontmatter(destination)
                    except ValueError:
                        conflict = conflicts / f"{memory_id}__from_{safe_tag}.md"
                        conflict.write_text(_render(metadata, body), encoding="utf-8")
                        result["conflicts"] += 1
                        result["skipped"].append(
                            f"{source.name}: existing non-mergeable note "
                            f"{destination.name} left untouched"
                        )
                        continue
                    credited = safe_tag in (
                        (old_metadata.get("evidence") or {}).get("cells") or []
                    )
                    if credited:
                        continue
                    merged_metadata = _merge_evidence(old_metadata, metadata)
                    destination.write_text(
                        _render(merged_metadata, old_body), encoding="utf-8"
                    )
                    result["evidence"] += 1
                    if body.strip() != old_body.strip():
                        conflict = conflicts / f"{memory_id}__from_{safe_tag}.md"
                        conflict.write_text(_render(metadata, body), encoding="utf-8")
                        result["conflicts"] += 1

            if published_draft and inbox.exists():
                archive = merged / safe_tag
                if archive.exists():
                    shutil.rmtree(archive)
                shutil.move(str(inbox), str(archive))

            audit = run_dir / f"{safe_tag}.json"
            recipe = run_dir / f"{safe_tag}_recipe.jsonl"
            if solved and audit.exists() and recipe.exists():
                audit_target = tiers["task"] / audit.name
                recipe_target = tiers["task"] / recipe.name
                if not audit_target.exists() and not recipe_target.exists():
                    shutil.copy2(audit, audit_target)
                    shutil.copy2(recipe, recipe_target)
                    result["task"] = 1
                elif audit_target.exists() != recipe_target.exists():
                    result["skipped"].append("incomplete existing task audit/recipe pair")

            if task_specific_note and task_specific_note.strip():
                note_path = tiers["task"] / f"{safe_tag}.md"
                note_path.write_text(
                    task_specific_note.strip() + "\n", encoding="utf-8"
                )
                result["task_note"] = note_path.name

            self.rebuild_index()

        self._check_all_clean()
        return result

    def build_manifest(self, rpent_dir: Path) -> str:
        """Compute scope-relative SHA-256 manifest for one ``lessons/**/rpent/`` directory."""
        rpent_dir = rpent_dir.resolve()
        _assert_clean_durable_tree(rpent_dir)
        entries: list[tuple[str, str]] = []
        if rpent_dir.is_dir():
            for path in sorted(rpent_dir.rglob("*")):
                if path.is_file() and path.name != MANIFEST_NAME:
                    rel = path.relative_to(rpent_dir).as_posix()
                    entries.append((rel, _sha256_file(path)))
        entries.sort(key=lambda row: row[0])
        return "".join(f"{digest}  {rel}\n" for rel, digest in entries)

    def seal_manifest(self) -> Path:
        """Write ``frozen-manifest.sha256`` inside ``lessons/<scoped>/rpent/`` before submit."""
        if self.exam:
            raise RuntimeError("Cannot seal frozen RPent memory during Exam")
        self._check_all_clean()
        manifest_text = self.build_manifest(self._root)
        target = self._root / MANIFEST_NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(manifest_text, encoding="utf-8")
        return target

    def verify_manifests(self) -> None:
        """Verify every inherited ``lessons/**/rpent/frozen-manifest.sha256`` manifest."""
        if not self.lessons_root.is_dir():
            return
        for manifest_path in sorted(self.lessons_root.glob(f"**/rpent/{MANIFEST_NAME}")):
            if manifest_path.is_symlink():
                raise RuntimeError(f"Symlink manifest is forbidden: {manifest_path}")
            rpent_dir = manifest_path.parent.resolve()
            if not rpent_dir.is_relative_to(self.lessons_root):
                raise RuntimeError(f"Manifest outside lessons root: {manifest_path}")
            expected = manifest_path.read_text(encoding="utf-8")
            actual = self.build_manifest(rpent_dir)
            if expected != actual:
                raise RuntimeError(
                    f"Frozen RPent memory changed under {rpent_dir.relative_to(self.workspace)}"
                )

    def snapshot_hashes(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for mem_root in self.all_memory_roots():
            _assert_clean_durable_tree(mem_root)
            for path in sorted(mem_root.rglob("*")):
                if path.is_file():
                    result[path.relative_to(self.workspace).as_posix()] = _sha256_file(path)
        return result

    def verify_frozen(self) -> str:
        """Verify during Exam that no inherited RPent memory file was altered."""
        if not self.exam:
            return self.digest
        self.verify_manifests()
        current = self.snapshot_hashes()
        if current != self._frozen_snapshot:
            raise RuntimeError("Frozen RPent memory changed during Exam")
        return self.digest

    def aggregated_overview(
        self,
        *,
        current_task_id: str | None = None,
        max_chars: int = 16000,
    ) -> str:
        """Build a unified read-only overview of all inherited & local 3-layer RPent memories."""
        roots = self.all_memory_roots()
        if not roots:
            return "(No durable RPent memory entries yet.)"

        parts: list[str] = []
        for mem_root in roots:
            rel_root = mem_root.relative_to(self.workspace).as_posix()
            section: list[str] = [f"### Memory Corpus: `{rel_root}`"]
            index_file = mem_root / "MEMORY.md"
            if index_file.is_file():
                section.append(
                    f"#### `{rel_root}/MEMORY.md`\n"
                    + index_file.read_text(encoding="utf-8", errors="replace").strip()[:3000]
                )
            for tier in ("global", "task-family", "task-specific"):
                tier_dir = mem_root / tier
                if not tier_dir.is_dir():
                    continue
                files = sorted(p for p in tier_dir.iterdir() if p.is_file())
                if not files:
                    continue
                listing = ", ".join(
                    f"`{rel_root}/{tier}/{p.name}`" for p in files[:25]
                )
                suffix = (
                    " (verify task match before using; treat parent-task recipes as priors only)"
                    if tier == "task-specific" and current_task_id
                    else ""
                )
                section.append(f"- **{tier}**{suffix}: {listing}")
            if len(section) > 1:
                parts.append("\n".join(section))

        if not parts:
            return "(No durable RPent memory entries yet.)"
        combined = "\n\n".join(parts)
        return combined[:max_chars]

    def summary(self) -> dict[str, Any]:
        counts = {"global": 0, "task-family": 0, "task-specific": 0}
        scopes: list[str] = []
        for mem_root in self.all_memory_roots():
            scopes.append(mem_root.relative_to(self.workspace).as_posix())
            for tier in counts:
                tier_dir = mem_root / tier
                if tier_dir.is_dir():
                    counts[tier] += sum(1 for p in tier_dir.iterdir() if p.is_file())
        return {
            "exam_frozen": self.exam,
            "write_root_rel": self._root.relative_to(self.workspace).as_posix(),
            "discovered_scopes": scopes,
            "counts": counts,
            "digest": self.digest,
        }
