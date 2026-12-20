"""Linux filesystem boundary for the policy and its child roles."""

import ctypes
import errno
import os
import platform
import socket
import sys
from pathlib import Path


class Ruleset(ctypes.Structure):
    _fields_ = [(key, ctypes.c_uint64) for key in ("handled_access_fs", "handled_access_net", "scoped")]


class PathRule(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class Comparison(ctypes.Structure):
    _fields_ = [
        ("arg", ctypes.c_uint),
        ("op", ctypes.c_int),
        ("datum_a", ctypes.c_uint64),
        ("datum_b", ctypes.c_uint64),
    ]


def landlock_abi():
    if platform.system() != "Linux" or platform.machine() not in {"x86_64", "aarch64"}:
        raise RuntimeError("Policy filesystem isolation requires Linux Landlock")
    libc = ctypes.CDLL(None, use_errno=True)
    abi = libc.syscall(444, 0, 0, 1)
    if abi < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if abi < 1:
        raise RuntimeError("Policy isolation requires Linux Landlock")
    return abi


def restrict_process(worktree, scratch, sdk, *, read_paths=(), devices=()):
    abi = landlock_abi()
    devices = tuple(devices)
    has_nvidia = any(Path(d).name.startswith("nvidia") for d in devices)
    libc = ctypes.CDLL(None, use_errno=True)

    def checked(result):
        if result < 0:
            e = ctypes.get_errno()
            raise OSError(e, os.strerror(e))
        return result

    # Match the running kernel's Landlock ABI (1: bits 0..12, 2: +REFER, 3+: +TRUNCATE).
    if abi >= 3:
        handled = (1 << 15) - 1
    elif abi == 2:
        handled = (1 << 14) - 1
    else:
        handled = (1 << 13) - 1
    use_scope = has_nvidia and abi >= 6
    rule = Ruleset(handled, 0, int(use_scope))
    fd = checked(libc.syscall(444, ctypes.byref(rule), ctypes.sizeof(rule) if use_scope else 8, 0))
    read_file, read_dir, execute = 4, 8, 1
    file_mask = (read_file | execute | 2 | (1 << 14)) & handled
    try:

        def allow(path, rights):
            path = Path(path)
            if not path.exists():
                return
            rights &= handled
            if not path.is_dir():
                rights &= file_mask
            anchor = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                entry = PathRule(rights, anchor)
                checked(libc.syscall(445, fd, 1, ctypes.byref(entry), 0))
            finally:
                os.close(anchor)

        for path in (
            sdk,
            sys.executable,
            Path(sys.executable).resolve(),
            Path(sys.prefix) / "pyvenv.cfg",
            Path(sys.prefix) / "lib",
            Path(sys.prefix) / "lib64",
            Path(sys.base_prefix) / "lib",
            Path(sys.base_prefix) / "lib64",
            "/usr/bin",
            "/usr/lib",
            "/usr/lib64",
            "/lib",
            "/lib64",
            "/etc/ssl",
            "/etc/ssl/certs",
            "/usr/share/ca-certificates",
            "/usr/share/zoneinfo",
            "/etc/resolv.conf",
            "/etc/hosts",
            "/etc/nsswitch.conf",
            "/etc/gai.conf",
            "/etc/ld.so.cache",
            "/dev/urandom",
            "/dev/random",
        ):
            allow(path, read_file | read_dir | execute)
        for path in read_paths:
            allow(path, read_file | read_dir | execute)
            if has_nvidia and Path(path) == Path("/proc"):
                # Worker bootstrap mounted a private procfs. Limit writes to this process's tasks.
                allow("/proc/self/task", read_file | read_dir | 2 | (1 << 14))
                if abi < 6:
                    # On Linux 5.15 / ABI 1, newly spawned CUDA helper threads open
                    # /proc/self/task/<tid>/comm under the private procfs root.
                    allow("/proc", read_file | read_dir | 2 | (1 << 14))
        for path in devices:
            allow(path, read_file | 2 | (1 << 14))
        allow("/dev/null", read_file | 2)
        allow(worktree, handled)
        allow(scratch, handled)
        checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        checked(libc.syscall(446, fd, 0))
    finally:
        os.close(fd)

    # The exam socket is already connected. IP model connections and asyncio
    # socketpairs remain available. Keep role processes in the managed process group.
    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_release.argtypes = seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add_array.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.POINTER(Comparison),
    ]
    ctx = seccomp.seccomp_init(0x7FFF0000)
    if not ctx:
        raise OSError("Could not initialize the policy syscall filter")
    try:
        unix = Comparison(0, 4, socket.AF_UNIX, 0)  # SCMP_CMP_EQ
        for name in (
            b"socket",
            b"setsid",
            b"setpgid",
            b"ptrace",
            b"process_vm_readv",
            b"process_vm_writev",
            b"pidfd_getfd",
        ):
            domain = name == b"socket"
            if domain and has_nvidia:
                # libcuda binds an abstract SEQPACKET socket for UVM descriptors.
                # It cannot connect to the host's STREAM or DGRAM sockets. Mask
                # off flags so CLOEXEC/NONBLOCK cannot bypass the denied types.
                sock_type_mask = 0xF  # Linux SOCK_TYPE_MASK
                for sock_type in range(16):
                    if sock_type == socket.SOCK_SEQPACKET:
                        continue
                    comparisons = (Comparison * 2)(
                        unix, Comparison(1, 7, sock_type_mask, sock_type),  # SCMP_CMP_MASKED_EQ
                    )
                    result = seccomp.seccomp_rule_add_array(
                        ctx,
                        0x50000 | errno.EPERM,
                        seccomp.seccomp_syscall_resolve_name(name),
                        2,
                        comparisons,
                    )
                    if result:
                        raise OSError(-result, os.strerror(-result))
                continue
            result = seccomp.seccomp_rule_add_array(
                ctx,
                0x50000 | errno.EPERM,
                seccomp.seccomp_syscall_resolve_name(name),
                int(domain),
                ctypes.byref(unix) if domain else None,
            )
            if result:
                raise OSError(-result, os.strerror(-result))
        result = seccomp.seccomp_load(ctx)
        if result:
            raise OSError(-result, os.strerror(-result))
    finally:
        seccomp.seccomp_release(ctx)
