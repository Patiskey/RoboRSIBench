"""Tie a locally launched worker process group to the lifetime of its host."""

import ctypes
import errno
import os
import select
import signal
import threading


def watch_host():
    parent = os.environ.pop("ROBORSIBENCH_HOST_PID", None)
    if parent is None:
        return
    if os.getpid() != os.getpgrp():
        raise RuntimeError("Managed workers require a dedicated process group")
    # Our Linux conda Python may be built against headers without os.pidfd_open.
    libc = ctypes.CDLL(None, use_errno=True)
    descriptor = libc.syscall(434, int(parent), 0)  # pidfd_open on x86_64 and aarch64
    if descriptor < 0:
        error = ctypes.get_errno()
        if error == errno.ESRCH:
            os.killpg(os.getpgrp(), signal.SIGKILL)
        raise OSError(error, os.strerror(error))
    poll = select.poll()
    poll.register(descriptor, select.POLLIN)

    def watch():
        try:
            poll.poll()
            os.killpg(os.getpgrp(), signal.SIGKILL)
        finally:
            os.close(descriptor)

    threading.Thread(target=watch, daemon=True).start()
