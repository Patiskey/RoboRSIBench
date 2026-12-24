"""Read the current host-published workspace inputs without contacting the server."""

import hashlib
import io
import json
import os
import re
from pathlib import Path

from ..core.interface.wire import public_input_path


def _snapshot(read, workspace):
    root = Path(workspace or os.environ.get("ROBORSIBENCH_WORKSPACE", "."))
    mount = public_input_path(root, "prompts")
    while True:
        prompts = mount.resolve(strict=True)
        try:
            return read(prompts)
        except FileNotFoundError:
            # A reset can retire the previous bundle while its files are being read.
            if mount.resolve(strict=True) == prompts:
                raise


def platform_prompts(workspace=None):
    names = ("protocol.md", "environments.md", "embodiments.md", "sensors.md", "instruction.md")
    return _snapshot(lambda p: {name: (p / name).read_text(encoding="utf-8") for name in names}, workspace)


def _info(prompts):
    return json.loads((prompts / "task.json").read_text(encoding="utf-8"))


def task_info(workspace=None):
    return _snapshot(_info, workspace)


def png_bytes(path):
    if path.suffix.lower() == ".png":
        return path.read_bytes()
    from PIL import Image

    normalized = io.BytesIO()
    with Image.open(path) as image:
        image.convert("RGB").save(normalized, format="PNG")
    return normalized.getvalue()


def reference_images(workspace=None):
    """Read images from the same bundle as the manifest, in host attachment order."""
    def read(prompts):
        info = _info(prompts)
        images, entries = [], []
        for name in info["image_paths"]:
            path = public_input_path(prompts.parent, name)
            image = png_bytes(path)
            images.append(image)
            entries.append({"path": name, "sha256": hashlib.sha256(image).hexdigest()})
        return {"generation": info["generation"], "images": entries}, images

    return _snapshot(read, workspace)


def is_platform_task(task: str) -> bool:
    """Recognize the five-document host's task block in the legacy string field."""
    return task.startswith("# Task ") and "\n# Embodiments\n" in task


def _relative_paths(text: str) -> str:
    return re.sub(r"(?<![\w/])(?:<workspace>/|\./)resources/", "resources/", text)


def supplemental_instruction(instruction: str | None, task: str) -> str:
    """Keep live instructions missing from the task, including updates after a reset."""
    if not instruction:
        return ""
    # Compare public path spellings without rewriting either document.
    rendered = _relative_paths(task)
    platform = is_platform_task(task)
    if platform:
        rendered = rendered.partition("\n\n")[2].split("\n\n# Environment", 1)[0]
    goal = _relative_paths(instruction)
    if not platform and rendered.startswith("Mode: "):
        # Legacy templates put the entire live instruction before the budget.
        assignment = rendered.partition(". Task: ")[2]
        covered = assignment.startswith((goal + " Control-frame budget:", goal + " Action-step budget:"))
        return "" if covered else instruction
    body, marker, paths = goal.rpartition(" Task reference files are in ")
    if marker and paths.endswith(".") and all(
        path.startswith("resources/") and re.search(r"(?<![\w/])" + re.escape(path) + r"(?![\w/-]|\.\w)", rendered)
        for path in paths[:-1].split(", ")
    ):
        goal = body
    if platform:
        # A shorter instruction after reset can be a substring of an older one.
        return "" if goal == rendered.partition("\n\n## Public references\n")[0] else instruction
    return "" if goal and goal in rendered else instruction


def without_assignment_line(protocol: str, instruction: str) -> str:
    """Older phase templates repeat the inline assignment in a dedicated bullet."""
    return protocol.replace(f"- **Task Instruction**: `{instruction}`\n", "", 1)


def inline_protocol(protocol: str) -> str:
    """Tool-only prompts carry the documents inline and cannot open workspace files."""
    return protocol.replace(
        "Read the five current task documents in @<workspace>/prompts.",
        "Use the current documents from @<workspace>/prompts included in this message.",
    ).replace("See @<workspace>/prompts/instruction.md", "See the task in this message")
