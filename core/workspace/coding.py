"""Build the operator-owned per-turn filesystem and network namespace."""

import asyncio
import os
import shutil
from functools import partial
from pathlib import Path

from .coding_relay import serve_bridge
from .resources import INPUT_DIRS


def runtime_files(executable):
    binary = Path(shutil.which(executable) or executable).resolve(strict=True)
    files = {binary}
    if binary.name == "codex.js":
        package = binary.parent.parent
        files.add(package)
        # npm installs only the optional binary matching the deployment architecture.
        import platform
        platform_name = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine())
        for modules in (package.parent, package / "node_modules/@openai"):
            companion = modules / f"codex-linux-{platform_name}"
            if companion.is_dir():
                files.add(companion)
        node = shutil.which("node")
        if node:
            files.add(Path(node).resolve(strict=True))
    for directory in (binary.parent, binary.parent.parent):
        for name in ("codex-code-mode-host", "codex-exec-server", "codex-package.json",
                     "codex-path", "codex-resources", "rg"):
            child = directory / name
            if child.exists():
                files.add(child)
    return binary, sorted(files)


def coding_command(command, *, worktree, cwd, private, home, port, writable, extra_bridges=(),
                   readonly_paths=()):
    wrapper = shutil.which("bwrap")
    if wrapper is None:
        raise RuntimeError("Hosted coding requires bubblewrap on this worker")
    binary, files = runtime_files(command[0])
    args = [wrapper, "--die-with-parent", "--new-session", "--unshare-all",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for name in ("/usr", "/bin", "/lib", "/lib64", "/etc/ld.so.cache",
                 "/etc/ssl/certs", "/usr/share/ca-certificates"):
        if Path(name).exists():
            args.extend(("--ro-bind", name, name))
    for path in files:
        if not path.is_relative_to("/usr"):
            args.extend(("--ro-bind", str(path), str(path)))
    relay = Path(__file__).with_name("coding_relay.py")
    bridge_args = []
    for bridge_port, sock_name in extra_bridges:
        bridge_args.extend(("--bridge", f"{int(bridge_port)}:/turn/{sock_name}"))
    args += ["--ro-bind", str(relay), "/relay.py",
             "--bind" if writable else "--ro-bind", str(worktree), "/workspace"]
    if not isinstance(readonly_paths, (tuple, list)):
        raise ValueError("Expected a list of read-only workspace paths")
    # Bind the stable parent. Pinning the individual directories would hide the
    # next generation from a coding turn that stays open across a reset.
    inputs = worktree.parent / "inputs"
    managed = worktree.name == "workspace" and inputs.is_dir() and not inputs.is_symlink()
    if managed:
        for name in INPUT_DIRS:
            path = worktree / name
            if not path.is_symlink() or path.readlink() != Path("../inputs/current") / name:
                raise ValueError(f"Platform input link changed: {name}")
        args += ["--ro-bind", str(inputs), "/inputs", "--setenv", "ROBORSIBENCH_WORKSPACE", "/workspace"]
        # The host creates this sibling link to the verified policy revision.
        # Keep it outside the writable tree and never accept a path from a model request.
        code = worktree.parent / "code"
        if code.is_symlink():
            args += ["--ro-bind", str(code.resolve(strict=True)), "/code",
                     "--setenv", "ROBORSIBENCH_CODE_DIR", "/code"]
    for name in readonly_paths:
        if not isinstance(name, str) or Path(name).parts != (name,) or name == "..":
            raise ValueError("Expected a top-level read-only workspace path")
        if managed and name in INPUT_DIRS:
            continue
        source = worktree / name
        if source.is_symlink() or not (source.is_file() or source.is_dir()):
            raise ValueError(f"Read-only workspace path must be a regular file or directory: {name}")
        args += ["--ro-bind", str(source), f"/workspace/{name}"]
    args += ["--bind", str(private), "/turn", "--bind", str(home), "/session",
             "--remount-ro", "/", "--chdir", str(Path("/workspace") / cwd.relative_to(worktree)),
             "--setenv", "HOME", "/session", "--setenv", "CODEX_HOME", "/session/.codex",
             "--setenv", "TMPDIR", "/tmp", "--", "/usr/bin/python3", "-I", "/relay.py",
             *bridge_args, str(port), str(binary), *command[1:]]
    node = shutil.which("node") if binary.name == "codex.js" else None
    env = {"PATH": os.pathsep.join(filter(None, [str(Path(node).resolve().parent) if node else None,
                                                   str(binary.parent), os.defpath])),
           "LANG": "C.UTF-8", "NO_PROXY": "localhost,127.0.0.1"}
    return args, env


def serve_meter(socket_path, port):
    return serve_bridge(
        partial(asyncio.start_unix_server, path=socket_path),
        partial(asyncio.open_connection, "127.0.0.1", port),
    )
