"""Stage and switch the two platform-owned directories together on each attempt."""

import io
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote


INPUT_DIRS = frozenset({"prompts", "resources"})
PROMPT_NAMES = frozenset({
    "protocol.md", "environments.md", "embodiments.md", "sensors.md", "instruction.md",
})
_PUBLIC_DIRECTORIES = ("resource", "resources")


def task_directory(task, declaration=None):
    if not isinstance(task, str) or not task:
        raise ValueError("Task resources require a task name")
    directory = (declaration or {}).get("workspace_directory", "resource")
    if directory not in _PUBLIC_DIRECTORIES:
        raise ValueError(f"Unsupported task resource directory: {directory!r}")
    name = quote(task, safe="")
    if name in (".", "..", ".git"):
        name = name.replace(".", "%2E")
    return Path(directory) / name


def resource_paths(task, declaration):
    """Public paths are always relative to the policy workspace."""
    if not declaration:
        return []
    return [(Path("resources") / path).as_posix() for path in _relative_paths(declaration)]


def resolve_resource_instruction(task, declaration, instruction):
    if not declaration:
        return instruction
    for prefix in _PUBLIC_DIRECTORIES:
        instruction = instruction.replace(f"{prefix}/<task_name>/", "resources/")
    return instruction


def resource_hint(task, declaration, instruction=""):
    paths = [path for path in resource_paths(task, declaration)
             if not re.search(r"(?<![\w/])(?:<workspace>/|\./)?" + re.escape(path)
                              + r"(?![\w-]|\.\w)", instruction)]
    locations = ", ".join(f"./{path}" for path in paths)
    return f" Task reference files are in {locations}." if paths else ""


def _relative_paths(declaration):
    paths = declaration["paths"]
    if not isinstance(paths, list) or not paths:
        raise ValueError("Expected a nonempty list of task resource paths")
    for name in paths:
        if not isinstance(name, str):
            raise ValueError("Expected a task resource path")
        relative = Path(name)
        if not relative.parts or relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"Invalid task resource path: {name!r}")
        yield relative


def _declared_resources(declaration):
    root = Path(declaration["root"]).resolve(strict=True)
    for relative in _relative_paths(declaration):
        source = root / relative
        if source.resolve() != source:
            raise ValueError(f"Task resource cannot cross a symlink: {relative}")
        yield relative, source


def reference_images(task, declaration):
    """Snapshot the task-declared images from the host's resource source."""
    if not declaration:
        return ()
    prefix = Path("resources")
    frames = {}
    for relative, source in _declared_resources(declaration):
        paths = sorted(source.rglob("*")) if source.is_dir() else (source,)
        for path in paths:
            if path.is_symlink():
                raise ValueError(f"Task resource cannot be a symlink: {path}")
            suffix = path.suffix.lower()
            if suffix not in {".png", ".jpg", ".jpeg", ".webp"} or not path.is_file():
                continue
            name = (prefix / relative / path.relative_to(source)).as_posix()
            if name in frames:
                continue
            if suffix == ".png":
                frames[name] = path.read_bytes()
            else:
                from PIL import Image

                normalized = io.BytesIO()
                with Image.open(path) as image:
                    image.convert("RGB").save(normalized, format="PNG")
                frames[name] = normalized.getvalue()
    return tuple(sorted(frames.items()))


def _copy(source, target):
    if source.is_symlink():
        raise ValueError(f"Task resource cannot be a symlink: {source}")
    if source.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            _copy(child, target / child.name)
    elif source.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    else:
        raise ValueError(f"Task resource is missing or is not a regular file: {source}")


def initialize_inputs(tree):
    """Stable links are relative so they also work inside the hosted coding mount."""
    (tree / "inputs").mkdir()
    for name in INPUT_DIRS:
        (tree / "workspace" / name).symlink_to(Path("../inputs/current") / name, target_is_directory=True)


def publish_inputs(tree, documents, declaration):
    """Publish one complete generation. Only the host can modify the inputs parent."""
    inputs = tree / "inputs"
    live = inputs / "current"
    previous = live.resolve(strict=True) if live.is_symlink() else None
    if documents is not None and set(documents) != PROMPT_NAMES:
        raise ValueError("Expected exactly the five platform prompt files")
    for name in INPUT_DIRS:
        link = tree / "workspace" / name
        if not link.is_symlink() or link.readlink() != Path("../inputs/current") / name:
            raise ValueError(f"Platform input link changed: {name}")
    with tempfile.TemporaryDirectory(dir=tree) as tmp:
        stage = Path(tmp) / "bundle"
        prompts, resources = stage / "prompts", stage / "resources"
        if documents is None and previous is not None:
            shutil.copytree(previous / "prompts", prompts)
        else:
            prompts.mkdir(parents=True)
            for name, text in (documents or {}).items():
                (prompts / name).write_text(text, encoding="utf-8")
        resources.mkdir()
        if declaration:
            for relative, source in _declared_resources(declaration):
                _copy(source, resources / relative)
        # Build image attachments from the exact bytes being published. A changed
        # host file cannot make the coding-session attachment differ from the file.
        images = ()
        if declaration and documents is not None:
            images = reference_images(None, {**declaration, "root": resources})
        for path in stage.rglob("*"):
            if path.is_file():
                path.chmod(0o444)
        target = inputs / Path(tmp).name
        stage.rename(target)
        try:
            link = Path(tmp) / "next"
            link.symlink_to(target.name, target_is_directory=True)
            link.replace(live)
        except BaseException:
            shutil.rmtree(target)
            raise
    if previous is not None:
        shutil.rmtree(previous)
    return images
