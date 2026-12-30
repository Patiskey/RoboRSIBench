"""Git-free RAX skill-library validator and controller registration / rehearsal manager.

Adapted directly from ``robot-agent-exploration/rax@real/rainbow:services/skill_library.py``
(commit ``36c926ca``), removing nested ``.git`` clones so the workspace stays 100% compliant
with RoboRSIBench's ``Versions.freeze()`` (no symlinks, no nested git repositories).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .executor import check_ast_safety
from .memory import DEFAULT_SKILL_INDEX, RaxMemory, sanitize_task_id

STATUSES = ("draft", "verified", "deprecated")
SECTIONS = (
    "When to use",
    "Preconditions",
    "Procedure",
    "Code",
    "Checks",
    "Failure modes",
    "Evidence",
)
RUN_KEYS = (
    "session",
    "date",
    "commit",
    "outcome",
    "unattended",
    "conditions",
    "checks",
    "images",
)
VERIFIED_MIN_RUNS = 2
MAX_IMAGE_BYTES = 400_000
MAX_FILE_BYTES = 2_000_000
MAX_SKILL_BYTES = 25_000_000
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,60}$")


def parse_frontmatter(text: str) -> dict[str, str] | None:
    match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", text, re.S)
    if not match:
        return None
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            value = re.sub(r"\s+#.*$", "", value)
            fields[key.strip()] = value.strip().strip("\"'")
    return fields


def parse_list_field(value: str) -> list[str]:
    return [
        item.strip().strip("\"'")
        for item in value.strip().strip("[]").split(",")
        if item.strip()
    ]


def validate_skill(folder: Path) -> list[str]:
    """Validate one skill folder against the RAX ``continual-learning`` format."""
    folder = Path(folder)
    slug = folder.name
    problems: list[str] = []

    def bad(message: str) -> None:
        problems.append(f"skills/{slug}: {message}")

    links = [p for p in [folder, *folder.rglob("*")] if p.is_symlink()]
    if links:
        bad(f"symlinks are not allowed: {[p.name for p in links][:5]}")
        return problems
    git_dirs = [p for p in folder.rglob(".git")]
    if git_dirs:
        bad("nested .git directories are not allowed")
        return problems
    if not SLUG_RE.match(slug):
        bad("folder name must be lower-case letters, digits and hyphens (length 2..61)")

    files = [p for p in folder.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p in files)
    if total > MAX_SKILL_BYTES:
        bad(f"{total / 1e6:.1f} MB is over the {MAX_SKILL_BYTES / 1e6:g} MB per skill limit")
    for p in files:
        if p.stat().st_size > MAX_FILE_BYTES:
            bad(f"{p.relative_to(folder).as_posix()} is over {MAX_FILE_BYTES / 1e6:g} MB")

    skill_md = folder / "SKILL.md"
    if not skill_md.is_file():
        bad("SKILL.md missing")
        return problems

    text = skill_md.read_text(encoding="utf-8", errors="replace")
    meta = parse_frontmatter(text)
    if meta is None:
        bad("SKILL.md must begin with --- frontmatter ---")
        return problems
    for key in ("name", "description", "status", "robot", "entry"):
        if not meta.get(key):
            bad(f"frontmatter needs {key}")
    if meta.get("name") and meta["name"] != slug:
        bad(f"frontmatter name {meta['name']!r} must equal the folder name {slug!r}")
    status = meta.get("status")
    if status and status not in STATUSES:
        bad(f"status must be one of {', '.join(STATUSES)}")

    headings = set(re.findall(r"^##\s+(.+?)\s*$", text, re.M))
    for section in SECTIONS:
        if section not in headings:
            bad(f'SKILL.md needs a "## {section}" section')
    if not re.search(r"^###\s+Perception checkpoints\s*$", text, re.M):
        bad(
            'SKILL.md needs a "### Perception checkpoints" table under "## Checks" '
            '(or explicitly state "None")'
        )

    entry = meta.get("entry")
    if entry:
        code = (folder / entry).resolve()
        if not code.is_relative_to(folder.resolve()) or not code.is_file() or code.suffix != ".py":
            bad(f"entry {entry} must be a .py file inside the skill folder")
        else:
            code_text = code.read_text(encoding="utf-8", errors="replace")
            try:
                compile(code_text, entry, "exec")
            except (SyntaxError, ValueError) as exc:
                bad(f"entry {entry} does not compile: {str(exc)[:200]}")
            if not re.search(r"^def main\(\s*ctx\b", code_text, re.M):
                bad(f"entry {entry} must define main(ctx, ...)")
            ast_issues = check_ast_safety(code_text, entry)
            for issue in ast_issues[:3]:
                bad(f"entry {entry} failed safety check: {issue}")

    for py_file in sorted(folder.rglob("*.py")):
        if py_file.is_symlink():
            continue
        py_text = py_file.read_text(encoding="utf-8", errors="replace")
        ast_issues = check_ast_safety(py_text, py_file.relative_to(folder).as_posix())
        for issue in ast_issues[:2]:
            bad(f"{py_file.relative_to(folder).as_posix()} safety issue: {issue}")

    images_dir = folder / "evidence" / "images"
    image_files = (
        [p for p in images_dir.glob("*") if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png")]
        if images_dir.is_dir()
        else []
    )
    if not image_files:
        bad("evidence/images/ needs at least one jpg/png image (visual reference of start or result)")
    for p in image_files:
        if p.stat().st_size > MAX_IMAGE_BYTES:
            bad(
                f"{p.relative_to(folder).as_posix()} is {p.stat().st_size // 1000} kB "
                f"(at most {MAX_IMAGE_BYTES // 1000} kB)"
            )

    runs_file = folder / "evidence" / "runs.jsonl"
    runs: list[dict[str, Any]] = []
    if runs_file.is_file():
        for lineno, line in enumerate(
            runs_file.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
        ):
            if not line.strip():
                continue
            try:
                run = json.loads(line)
            except json.JSONDecodeError:
                bad(f"evidence/runs.jsonl line {lineno} is not valid JSON")
                continue
            if not isinstance(run, dict):
                bad(f"evidence/runs.jsonl line {lineno} must be a JSON object")
                continue
            missing = [k for k in RUN_KEYS if k not in run]
            if missing:
                bad(f"evidence/runs.jsonl line {lineno} lacks {missing}")
                continue
            if run["outcome"] not in ("success", "failure"):
                bad(f"evidence/runs.jsonl line {lineno}: outcome must be 'success' or 'failure'")
            if isinstance(run["images"], list):
                for img_rel in run["images"]:
                    path = (folder / str(img_rel)).resolve()
                    if not images_dir.is_dir() or not path.is_relative_to(images_dir.resolve()) or not path.is_file():
                        bad(
                            f"evidence/runs.jsonl line {lineno}: image {img_rel} is not a file under evidence/images/"
                        )
            runs.append(run)
    elif status == "verified":
        bad("verified status requires evidence/runs.jsonl")

    if status == "verified":
        good = [
            r
            for r in runs
            if r.get("outcome") == "success" and r.get("unattended") is True and r.get("images")
        ]
        if len(good) < VERIFIED_MIN_RUNS:
            bad(
                f"verified needs at least {VERIFIED_MIN_RUNS} unattended successful runs with images "
                f"in evidence/runs.jsonl (has {len(good)}); keep status as 'draft' until then"
            )
    return problems


def _upsert_skill_index(index_path: Path, slug: str, meta: dict[str, str], when_to_use: str) -> None:
    text = index_path.read_text(encoding="utf-8") if index_path.is_file() else DEFAULT_SKILL_INDEX
    status = meta.get("status", "draft")
    desc = meta.get("description", "").replace("|", "/").replace("\n", " ").strip()[:160]
    when = when_to_use.replace("|", "/").replace("\n", " ").strip()[:160] or desc
    row = f"| [{slug}](skills/{slug}/SKILL.md) | {status} | {desc} | {when} |"
    marker = f"(skills/{slug}/SKILL.md)"
    lines = text.splitlines()
    replaced = False
    for idx, line in enumerate(lines):
        if marker in line:
            lines[idx] = row
            replaced = True
            break
    if not replaced:
        lines.append(row)
    index_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def _extract_when_to_use(skill_md_text: str) -> str:
    match = re.search(r"^##\s+When to use\s*\r?\n(.*?)(?:^##\s+|\Z)", skill_md_text, re.M | re.S)
    if not match:
        return ""
    for line in match.group(1).splitlines():
        cleaned = line.strip().lstrip("-* ").strip()
        if cleaned:
            return cleaned[:160]
    return ""


def merge_skill(memory: RaxMemory, slug: str) -> dict[str, Any]:
    """Validate one skill under ``write_skills/skill-library/skills/<slug>`` and update ``INDEX.md``."""
    if memory.exam:
        raise PermissionError("skill_library_merge is unavailable in Exam")
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        return {
            "merged": False,
            "slug": slug,
            "problems": [f"Invalid skill slug {slug!r}; expected lower-case letters, digits, hyphens"],
        }

    lib_dir = memory.skill_library_dir
    folder = (lib_dir / "skills" / slug).resolve()
    if not folder.is_relative_to((lib_dir / "skills").resolve()) or not folder.is_dir():
        return {
            "merged": False,
            "slug": slug,
            "problems": [f"skills/{slug} directory does not exist under current write scope"],
        }

    problems = validate_skill(folder)
    skill_text = (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace") if (folder / "SKILL.md").is_file() else ""
    meta = parse_frontmatter(skill_text) or {}

    # Check `uses:` dependencies across ALL inherited + local skills (Transfer-safe!).
    all_known = memory.aggregated_skills()
    for used in parse_list_field(meta.get("uses", "")):
        if used not in all_known:
            problems.append(
                f"skills/{slug}: uses {used!r}, which is not found in local or inherited skill libraries"
            )

    if problems:
        return {
            "merged": False,
            "slug": slug,
            "problems": problems,
            "next": "Fix the listed problems in skill-library/skills/<slug>/ and call skill_library_merge again.",
        }

    index_path = lib_dir / "INDEX.md"
    if index_path.is_symlink():
        return {"merged": False, "slug": slug, "problems": ["INDEX.md must not be a symlink"]}
    _upsert_skill_index(index_path, slug, meta, _extract_when_to_use(skill_text))
    return {
        "merged": True,
        "slug": slug,
        "status": meta.get("status", "draft"),
        "entry": meta.get("entry"),
        "index_path": index_path.relative_to(memory.root).as_posix(),
    }


def register_controller(
    memory: RaxMemory,
    task_id: str,
    project_rel_dir: str | None = None,
    *,
    entry: str = "controller.py",
) -> dict[str, Any]:
    """Validate and register a task-specific ``controller.py:main(ctx)`` with SHA-256 manifest."""
    if memory.exam:
        raise PermissionError("register_controller is unavailable in Exam")
    safe_id = sanitize_task_id(task_id)
    rel_dir = project_rel_dir or f"controllers/{safe_id}"
    rel_path = Path(rel_dir.strip().replace("\\", "/"))
    if rel_path.is_absolute() or ".." in rel_path.parts or ".git" in rel_path.parts:
        raise ValueError(f"Invalid controller directory: {project_rel_dir!r}")

    ctrl_dir = (memory.write_skills / rel_path).resolve()
    expected_dir = (memory.controllers_dir / safe_id).resolve()
    if ctrl_dir != expected_dir:
        raise ValueError(
            f"Task controller must live under controllers/{safe_id}/ "
            f"(got {rel_dir!r})"
        )
    if not ctrl_dir.is_dir():
        return {
            "registered": False,
            "problems": [f"Controller directory does not exist: controllers/{safe_id}/"],
        }

    problems: list[str] = []
    for item in [ctrl_dir, *ctrl_dir.rglob("*")]:
        if item.is_symlink():
            problems.append(f"Symlink forbidden: {item.name}")
        if item.name == ".git":
            problems.append("Nested .git directory forbidden")
    if problems:
        return {"registered": False, "problems": problems}

    entry_path = (ctrl_dir / entry).resolve()
    if not entry_path.is_relative_to(ctrl_dir) or not entry_path.is_file() or entry_path.suffix != ".py":
        return {"registered": False, "problems": [f"Missing entry file {entry!r} inside controllers/{safe_id}/"]}

    entry_text = entry_path.read_text(encoding="utf-8", errors="replace")
    try:
        compile(entry_text, entry, "exec")
    except (SyntaxError, ValueError) as exc:
        problems.append(f"{entry} does not compile: {exc}")
    if not re.search(r"^def main\(\s*ctx\b", entry_text, re.M):
        problems.append(f"{entry} must define def main(ctx)")

    for py_file in sorted(ctrl_dir.rglob("*.py")):
        py_text = py_file.read_text(encoding="utf-8", errors="replace")
        for issue in check_ast_safety(py_text, py_file.relative_to(ctrl_dir).as_posix()):
            problems.append(f"{py_file.relative_to(ctrl_dir).as_posix()}: {issue}")

    if problems:
        return {"registered": False, "problems": problems[:15]}

    files_map: dict[str, str] = {}
    for fpath in sorted(ctrl_dir.rglob("*")):
        if fpath.is_file() and fpath.name != "manifest.json":
            rel = fpath.relative_to(ctrl_dir).as_posix()
            files_map[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()

    digest = hashlib.sha256(
        json.dumps(files_map, sort_keys=True).encode("utf-8")
    ).hexdigest()
    manifest = {
        "task_id": task_id,
        "safe_task_id": safe_id,
        "entry": entry,
        "files": files_map,
        "digest": digest,
        "registered_at": datetime.now(UTC).isoformat(),
        "rehearsal_qualified": False,
        "rehearsals": [],
    }
    (ctrl_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "registered": True,
        "task_id": task_id,
        "safe_task_id": safe_id,
        "scope_rel": ctrl_dir.relative_to(memory.root).as_posix(),
        "digest": digest,
        "file_count": len(files_map),
        "rehearsal_qualified": False,
        "next": "Call rehearse_controller to qualify this controller on an unattended reset episode.",
    }


def record_rehearsal_result(
    memory: RaxMemory,
    task_id: str,
    *,
    qualified: bool,
    score: float | None,
    steps_used: int,
    seed: Any,
    generation: Any,
    error: str | None = None,
) -> dict[str, Any]:
    """Update ``manifest.json`` after an unattended Playground rehearsal."""
    ctrl = memory.find_controller(task_id, require_qualified=False)
    if ctrl is None:
        raise FileNotFoundError(f"No registered controller for {task_id!r}")
    manifest_path = ctrl["dir"] / "manifest.json"
    manifest = dict(ctrl["manifest"])
    history = list(manifest.get("rehearsals") or [])
    history.append(
        {
            "timestamp": datetime.now(UTC).isoformat(),
            "qualified": bool(qualified),
            "score": score,
            "steps_used": int(steps_used),
            "seed": seed,
            "generation": generation,
            "error": error,
        }
    )
    manifest["rehearsals"] = history[-10:]
    if qualified:
        manifest["rehearsal_qualified"] = True
        manifest["rehearsal_score"] = score
        manifest["rehearsal_steps"] = int(steps_used)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest
