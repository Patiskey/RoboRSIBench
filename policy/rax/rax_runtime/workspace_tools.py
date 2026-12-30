"""Restricted workspace file tools and offline Python execution for RAX.

When RoboRSIBench runs ``api.model.coding(mcp_url=...)``, the host disables Codex's
``shell_tool`` and ``code_mode``. This module restores safe, phase-aware file inspection,
editing, and zero-step offline geometry/CV prototyping directly inside the Policy process.
"""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Any

from PIL import Image

from . import UPSTREAM_SKILLS
from .bridge import SyncBridge
from .executor import ControllerExecutor
from .memory import RaxMemory
from .navigation import RobotAdapter

MAX_READ_LINES = 400
MAX_WRITE_BYTES = 2 * 1024 * 1024
MAX_RETURN_IMAGES = 6
MAX_RETURN_IMAGE_BYTES = 2 * 1024 * 1024

READ_AREAS = frozenset(
    {
        "prompts",
        "resources",
        "upstream_skills",
        "skills",
        "lessons",
        "frames",
        "offline_out",
        "scratch",
    }
)
WRITE_AREAS = frozenset({"skills", "lessons", "scratch"})


def _validate_rel_path(rel_path: str) -> Path:
    if not isinstance(rel_path, str):
        raise ValueError("rel_path must be a string")
    cleaned = rel_path.strip().replace("\\", "/")
    if cleaned in ("", "."):
        return Path(".")
    p = Path(cleaned)
    if p.is_absolute():
        raise ValueError(f"Absolute paths are forbidden: {rel_path!r}")
    for part in p.parts:
        if part in ("..", ".git"):
            raise ValueError(f"Forbidden path component {part!r} in {rel_path!r}")
    return p


def _ensure_no_symlink_components(base: Path, target: Path) -> None:
    cur = base
    if cur.is_symlink():
        raise PermissionError(f"Symlink forbidden: {cur}")
    try:
        rel = target.relative_to(base)
    except ValueError as exc:
        raise PermissionError(f"Path escapes area root: {target}") from exc
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise PermissionError(f"Symlink forbidden: {cur}")


class WorkspaceTools:
    """Expose phase-gated ``fs_*`` and ``run_offline_python`` tools to Codex."""

    def __init__(
        self,
        memory: RaxMemory,
        adapter: RobotAdapter,
        executor: ControllerExecutor,
        bridge: SyncBridge,
    ):
        self.memory = memory
        self.adapter = adapter
        self.executor = executor
        self.bridge = bridge
        self.workspace = memory.root
        self.offline_out_dir = (adapter.ephemeral_dir / "offline_out").resolve()
        self.scratch_dir = (adapter.ephemeral_dir / "scratch").resolve()
        self.offline_out_dir.mkdir(parents=True, exist_ok=True)
        self.scratch_dir.mkdir(parents=True, exist_ok=True)

    def _read_root_for(self, area: str) -> Path:
        if area not in READ_AREAS:
            raise ValueError(f"Unknown area {area!r}; allowed: {sorted(READ_AREAS)}")
        mapping = {
            "prompts": (self.workspace / "prompts").resolve(),
            "resources": (self.workspace / "resources").resolve(),
            "upstream_skills": UPSTREAM_SKILLS.resolve(),
            "skills": self.memory.skills_root,
            "lessons": self.memory.lessons_root,
            "frames": self.adapter.frames_dir.resolve(),
            "offline_out": self.offline_out_dir,
            "scratch": self.scratch_dir,
        }
        return mapping[area]

    def _write_root_for(self, area: str) -> Path:
        if area not in WRITE_AREAS:
            raise PermissionError(
                f"Area {area!r} is read-only; writable areas: {sorted(WRITE_AREAS)}"
            )
        if self.memory.exam and area in ("skills", "lessons"):
            raise PermissionError(
                f"Frozen experience area {area!r} is strictly read-only in Exam"
            )
        if area == "skills":
            return self.memory.write_skills
        if area == "lessons":
            return self.memory.write_lessons
        return self.scratch_dir

    def _resolve_read_target(self, area: str, rel_path: str) -> tuple[Path, Path]:
        rel = _validate_rel_path(rel_path)
        # For skills/lessons, first check the current writable RAX scope so short paths
        # like "skill-library/INDEX.md" or "memory/TIPS.md" resolve seamlessly, then fall
        # back to the top-level skills/ or lessons/ root (for inherited Transfer scopes).
        if area == "skills":
            cand = (self.memory.write_skills / rel).resolve()
            if cand.is_relative_to(self.memory.write_skills) and cand.exists():
                _ensure_no_symlink_components(self.memory.write_skills, cand)
                return self.memory.write_skills, cand
        elif area == "lessons":
            cand = (self.memory.write_lessons / rel).resolve()
            if cand.is_relative_to(self.memory.write_lessons) and cand.exists():
                _ensure_no_symlink_components(self.memory.write_lessons, cand)
                return self.memory.write_lessons, cand

        base = self._read_root_for(area)
        target = (base / rel).resolve()
        if not target.is_relative_to(base):
            raise PermissionError(f"Path {rel_path!r} escapes {area!r}")
        _ensure_no_symlink_components(base, target)
        return base, target

    def fs_list(self, area: str, rel_path: str = "", *, max_entries: int = 200) -> dict[str, Any]:
        if type(max_entries) is not int or not 1 <= max_entries <= 500:
            raise ValueError("max_entries must be an integer in [1, 500]")
        base, target = self._resolve_read_target(area, rel_path)
        # When listing the root of skills or lessons, list from top-level root so Transfer
        # parents are always visible alongside the current scope.
        if area in ("skills", "lessons") and rel_path.strip() in ("", "."):
            base = self._read_root_for(area)
            target = base
        if not target.exists():
            return {"area": area, "rel_path": rel_path, "exists": False, "entries": []}
        if target.is_file():
            return {
                "area": area,
                "rel_path": target.relative_to(base).as_posix(),
                "exists": True,
                "entries": [
                    {
                        "path": target.relative_to(base).as_posix(),
                        "type": "file",
                        "size_bytes": target.stat().st_size,
                    }
                ],
            }
        entries: list[dict[str, Any]] = []
        for item in sorted(target.rglob("*")):
            if item.is_symlink() or ".git" in item.parts:
                continue
            entries.append(
                {
                    "path": item.relative_to(base).as_posix(),
                    "type": "dir" if item.is_dir() else "file",
                    **(
                        {"size_bytes": item.stat().st_size}
                        if item.is_file()
                        else {}
                    ),
                }
            )
            if len(entries) >= max_entries:
                break
        extra: dict[str, Any] = {}
        if area == "skills":
            extra["write_scope_hint"] = self.memory.write_skills.relative_to(
                self.memory.skills_root
            ).as_posix()
        elif area == "lessons":
            extra["write_scope_hint"] = self.memory.write_lessons.relative_to(
                self.memory.lessons_root
            ).as_posix()
        return {
            "area": area,
            "rel_path": rel_path,
            "exists": True,
            "truncated": len(entries) >= max_entries,
            "entries": entries,
            **extra,
        }

    def fs_read(
        self,
        area: str,
        rel_path: str,
        *,
        start_line: int = 1,
        end_line: int = 200,
    ) -> dict[str, Any]:
        if type(start_line) is not int or start_line < 1:
            raise ValueError("start_line must be an integer >= 1")
        if type(end_line) is not int or end_line < start_line:
            raise ValueError("end_line must be an integer >= start_line")
        if end_line - start_line + 1 > MAX_READ_LINES:
            end_line = start_line + MAX_READ_LINES - 1

        base, target = self._resolve_read_target(area, rel_path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found in {area!r}: {rel_path!r}")
        if target.stat().st_size > MAX_WRITE_BYTES:
            raise ValueError(f"File exceeds {MAX_WRITE_BYTES} bytes; inspect via run_offline_python")
        text = target.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        window = lines[start_line - 1 : end_line]
        numbered = "\n".join(
            f"{idx}: {line}" for idx, line in enumerate(window, start=start_line)
        )
        return {
            "area": area,
            "rel_path": target.relative_to(base).as_posix(),
            "total_lines": total,
            "start_line": start_line,
            "end_line": min(end_line, total),
            "content": numbered,
        }

    def fs_write(self, area: str, rel_path: str, content: str) -> dict[str, Any]:
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_WRITE_BYTES:
            raise ValueError(f"File exceeds {MAX_WRITE_BYTES} byte limit")
        base = self._write_root_for(area)
        rel = _validate_rel_path(rel_path)
        if rel == Path("."):
            raise ValueError("rel_path must identify a file, not a directory")
        target = (base / rel).resolve()
        if not target.is_relative_to(base):
            raise PermissionError(f"Write path {rel_path!r} escapes {area!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        _ensure_no_symlink_components(base, target)
        if target.exists() and target.is_dir():
            raise IsADirectoryError(f"Target is a directory: {rel_path!r}")
        target.write_bytes(encoded)
        return {
            "ok": True,
            "area": area,
            "rel_path": target.relative_to(base).as_posix(),
            "bytes_written": len(encoded),
            "lines": len(content.splitlines()),
        }

    def fs_edit(
        self,
        area: str,
        rel_path: str,
        old_str: str,
        new_str: str,
        *,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(old_str, str) or not old_str:
            raise ValueError("old_str must be a non-empty string")
        if not isinstance(new_str, str):
            raise ValueError("new_str must be a string")
        if type(replace_all) is not bool:
            raise ValueError("replace_all must be boolean")
        base = self._write_root_for(area)
        rel = _validate_rel_path(rel_path)
        target = (base / rel).resolve()
        if not target.is_relative_to(base):
            raise PermissionError(f"Edit path {rel_path!r} escapes {area!r}")
        _ensure_no_symlink_components(base, target)
        if not target.is_file():
            raise FileNotFoundError(f"File not found for edit in {area!r}: {rel_path!r}")
        original = target.read_text(encoding="utf-8")
        count = original.count(old_str)
        if count == 0:
            raise ValueError("old_str not found in file")
        if count > 1 and not replace_all:
            raise ValueError(
                f"old_str appears {count} times; provide more surrounding context or set replace_all=true"
            )
        updated = original.replace(old_str, new_str) if replace_all else original.replace(old_str, new_str, 1)
        encoded = updated.encode("utf-8")
        if len(encoded) > MAX_WRITE_BYTES:
            raise ValueError(f"Edited file exceeds {MAX_WRITE_BYTES} byte limit")
        target.write_bytes(encoded)
        return {
            "ok": True,
            "area": area,
            "rel_path": target.relative_to(base).as_posix(),
            "replacements": count if replace_all else 1,
            "bytes_written": len(encoded),
        }

    def run_offline_python(
        self,
        code: str,
        *,
        timeout_s: float = 30.0,
        return_images: list[str] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Run offline analysis Python over saved frames with zero simulator step cost."""
        if type(timeout_s) not in (int, float) or not 0.5 <= float(timeout_s) <= 120.0:
            raise ValueError("timeout_s must be in [0.5, 120.0]")
        if return_images is not None:
            if not isinstance(return_images, list) or len(return_images) > MAX_RETURN_IMAGES:
                raise ValueError(f"return_images must list at most {MAX_RETURN_IMAGES} relative paths")

        read_roots = [
            self.adapter.frames_dir.resolve(),
            self.memory.skills_root,
            self.memory.lessons_root,
            (self.workspace / "resources").resolve(),
            (self.workspace / "prompts").resolve(),
            self.scratch_dir,
        ]
        extra_sys_paths = [
            *self.memory.skill_code_dirs(),
            self.memory.controllers_dir,
        ]
        bindings = {
            "FRAMES_DIR": self.adapter.frames_dir.resolve(),
            "OUT_DIR": self.offline_out_dir,
            "SKILLS_DIR": self.memory.write_skills,
            "LESSONS_DIR": self.memory.write_lessons,
            "RESOURCES_DIR": (self.workspace / "resources").resolve(),
            "SCRATCH_DIR": self.scratch_dir,
            "LATEST_FRAME_ID": self.adapter.latest_frame_id,
        }
        outcome = self.executor.run_offline_code(
            code,
            read_roots=read_roots,
            write_root=self.offline_out_dir,
            extra_sys_paths=extra_sys_paths,
            bindings=bindings,
            timeout_s=float(timeout_s),
            bridge=self.bridge,
        )

        image_blocks: list[dict[str, Any]] = []
        image_warnings: list[str] = []
        for rel_img in return_images or ():
            try:
                rel = _validate_rel_path(str(rel_img))
                img_path = (self.offline_out_dir / rel).resolve()
                if not img_path.is_relative_to(self.offline_out_dir) or not img_path.is_file():
                    image_warnings.append(f"Image not found under offline_out/: {rel_img}")
                    continue
                _ensure_no_symlink_components(self.offline_out_dir, img_path)
                raw = img_path.read_bytes()
                with Image.open(io.BytesIO(raw)) as img:
                    fmt = (img.format or "PNG").upper()
                    mime = "image/jpeg" if fmt == "JPEG" else "image/png"
                    if len(raw) > MAX_RETURN_IMAGE_BYTES:
                        rgb = img.convert("RGB")
                        rgb.thumbnail((1024, 1024))
                        buf = io.BytesIO()
                        rgb.save(buf, format="PNG")
                        raw = buf.getvalue()
                        mime = "image/png"
                image_blocks.append(
                    {
                        "type": "image",
                        "mimeType": mime,
                        "data": base64.b64encode(raw).decode("ascii"),
                        "camera": str(rel_img),
                    }
                )
            except Exception as exc:
                image_warnings.append(f"Failed loading {rel_img!r}: {exc}")

        if image_warnings:
            outcome["image_warnings"] = image_warnings
        outcome["returned_images"] = [blk["camera"] for blk in image_blocks]
        return outcome, image_blocks
