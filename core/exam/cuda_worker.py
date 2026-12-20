"""Build the policy worker's device view from its scheduler allocation."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree


def assigned_device(allocation):
    if allocation in ("", None):
        raise ValueError("A CUDA policy requires a scheduler GPU allocation")
    probe = subprocess.run(
        ["nvidia-smi", "-i", str(allocation), "-q", "-x"], check=True,
        capture_output=True, timeout=15, text=True,
    )
    gpu, = ElementTree.fromstring(probe.stdout).findall("gpu")
    minor, uuid = gpu.findtext("minor_number"), gpu.findtext("uuid")
    if not minor or not minor.isdecimal() or not uuid or not uuid.startswith("GPU-"):
        raise RuntimeError("Could not resolve the allocated GPU device")
    selected = Path("/dev") / f"nvidia{minor}"
    control = [Path("/dev/nvidiactl"), Path("/dev/nvidia-uvm")]
    if not all(path.is_char_device() for path in [selected, *control]):
        raise RuntimeError("Allocated GPU or NVIDIA control device is unavailable")
    extra = [
        p
        for pattern in ("nvidia-uvm-tools", "nvidia-caps/*")
        for p in sorted(Path("/dev").glob(pattern))
        if p.is_char_device()
    ]
    return uuid, [str(path) for path in [selected, *control, *extra]]


def _collect_mounts(paths):
    """Collect real directories/files to ro-bind plus any intermediate symlinks needed by bwrap."""
    binds = set()
    symlinks = {}

    def record(raw):
        p = Path(raw)
        if not p.exists() and not p.is_symlink():
            return
        # Record ancestor symlinks
        cur = Path("/")
        for part in p.parts[1:]:
            cur = cur / part
            if cur.is_symlink():
                symlinks[str(cur)] = os.readlink(cur)
        # If the target itself is a symlink (e.g., venv/bin/python -> .../cpython-3.12-.../bin/python3.12),
        # follow one hop at a time so every intermediate symlinked prefix is also recreated.
        hop = p
        seen = set()
        while hop.is_symlink() and str(hop) not in seen:
            seen.add(str(hop))
            target = os.readlink(hop)
            target_path = Path(target) if os.path.isabs(target) else (hop.parent / target)
            # Check symlink components along target_path too
            tcur = Path("/")
            for part in target_path.parts[1:]:
                tcur = tcur / part
                if tcur.is_symlink():
                    symlinks[str(tcur)] = os.readlink(tcur)
            if target_path.parent.name == "bin":
                prefix = target_path.parent.parent
                if prefix.is_symlink():
                    symlinks[str(prefix)] = os.readlink(prefix)
                if prefix.exists():
                    binds.add(str(prefix.resolve()))
            hop = target_path
        if p.exists():
            resolved = p.resolve()
            binds.add(str(resolved))
            if resolved.is_file() and resolved.parent.name == "bin":
                binds.add(str(resolved.parent.parent))

    for item in paths:
        if item:
            record(item)
    return binds, symlinks


def cuda_command(command, *, allocation, cwd, env, diagnostics, read_paths=()):
    wrapper = shutil.which("bwrap")
    if not wrapper:
        raise RuntimeError("CUDA policy workers require bubblewrap")
    uuid, devices = assigned_device(allocation)
    # Limit visible Unix endpoints and devices. IP networking remains available.
    args = [wrapper, "--die-with-parent", "--unshare-pid", "--unshare-ipc",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm",
            "--tmpfs", "/tmp"]
    readonly = {"/usr", "/bin", "/lib", "/lib64", "/sys", sys.prefix, sys.base_prefix,
                "/etc/ssl/certs", "/etc/ld.so.cache", "/etc/localtime", "/etc/passwd",
                "/etc/hosts", "/etc/resolv.conf", "/etc/nsswitch.conf",
                env["PYTHONPATH"], env["ROBORSIBENCH_SOCKET"]}
    extra_inputs = [sys.executable, sys.prefix, sys.base_prefix, *read_paths]
    for cuda_dir in sorted(Path("/usr/local").glob("cuda*")):
        if cuda_dir.is_dir():
            extra_inputs.append(str(cuda_dir))
    extra_binds, extra_symlinks = _collect_mounts(extra_inputs)
    readonly.update(extra_binds)
    bound_roots = set()
    for name in sorted(readonly, key=lambda path: (len(Path(path).parts), path)):
        if os.path.exists(name):
            args += ["--ro-bind", name, name]
            bound_roots.add(name)
    for link, target in sorted(extra_symlinks.items(), key=lambda kv: (len(Path(kv[0]).parts), kv[0])):
        lp = Path(link)
        if not any(lp == Path(r) or lp.is_relative_to(Path(r)) for r in bound_roots):
            args += ["--symlink", target, link]
    for device in devices:
        args += ["--dev-bind", device, device]
    diag = "/run/roborsibench-diagnostic"
    args += ["--bind", str(cwd), str(cwd), "--bind", env["HOME"], env["HOME"],
             "--bind", str(diagnostics), diag, "--remount-ro", "/", "--chdir", str(cwd),
             "--", *command]
    existing_reads = json.loads(env.get("ROBORSIBENCH_RUNTIME_READ_PATHS", "[]"))
    merged_reads = sorted({*existing_reads, "/proc", "/sys", "/usr/include", *extra_binds})
    env = {**env, "ROBORSIBENCH_CUDA_DIAG": diag, "CUDA_VISIBLE_DEVICES": uuid,
           "ROBORSIBENCH_RUNTIME_DEVICES": json.dumps(devices),
           "ROBORSIBENCH_RUNTIME_READ_PATHS": json.dumps(merged_reads)}
    # The host PID is outside this PID namespace. bubblewrap monitors its parent.
    env.pop("ROBORSIBENCH_HOST_PID", None)
    return args, env
