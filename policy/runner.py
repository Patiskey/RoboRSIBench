"""Start a workspace policy with a connected exam socket and a private filesystem view."""

import argparse
import asyncio
import importlib.util
import json
import os
import socket
import struct
import sys
import time
import traceback
from pathlib import Path

from ..core.interface.process import watch_host
from .base_policy import InfrastructureError, run_policy
from .entrypoint import policy_entrypoint
from .sandbox import restrict_process


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-sandbox", action="store_true")
    args = parser.parse_args()
    diag_path = os.environ.pop("ROBORSIBENCH_CUDA_DIAG", None)
    if diag_path:
        diag = open(diag_path, "a", buffering=1)
    else:
        diag = os.fdopen(int(os.environ.pop("ROBORSIBENCH_RUNNER_FD")), "w", buffering=1)
    os.set_inheritable(diag.fileno(), False)

    def stage(name, **detail):
        print(json.dumps({"stage": name, "time": time.time(), **detail}), file=diag)

    stage("bootstrap")
    path = os.environ.pop("ROBORSIBENCH_SOCKET")
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.connect(path)
    receipts = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    receipts.connect(path)

    def announce(sock, **message):
        body = json.dumps({**message, "image_sizes": []}).encode()
        sock.sendall(struct.pack("!I", len(body)) + body)

    policy_config_path = os.environ.pop("ROBORSIBENCH_POLICY_CONFIG", None)
    extra_read_paths = json.loads(os.environ.pop("ROBORSIBENCH_RUNTIME_READ_PATHS", "[]"))
    read_paths = list(extra_read_paths)
    if diag_path:
        for proc_sys in ("/proc", "/sys"):
            if proc_sys not in read_paths:
                read_paths.append(proc_sys)
    try:
        if not args.no_sandbox:
            restrict_process(
                Path.cwd(),
                Path.home(),
                os.environ["PYTHONPATH"],
                read_paths=tuple(read_paths),
                devices=json.loads(os.environ.pop("ROBORSIBENCH_RUNTIME_DEVICES", "[]")),
            )
    except (OSError, RuntimeError) as exc:
        announce(connection, runner="ready", error=str(exc))
        raise
    watch_host()
    announce(connection, runner="ready")
    announce(receipts, runner="receipts", session_id=os.environ["ROBORSIBENCH_SESSION_ID"])
    connection.setblocking(False)
    receipts.setblocking(False)
    policy_config = None
    if policy_config_path:
        policy_config = json.loads(Path(policy_config_path).read_text(encoding="utf-8"))
    source = policy_entrypoint(Path(os.environ["ROBORSIBENCH_CODE_DIR"]))
    # Workspace Python files must not shadow the trusted policy or its helpers.
    sys.path.insert(0, str(source.parent))
    try:
        stage("policy_import")
        # Give the entrypoint normal script semantics after applying the
        # sandbox and connecting the SDK. Keep cwd on the writable workspace.
        sys.argv = [str(source)]
        spec = importlib.util.spec_from_file_location("__main__", source)
        module = importlib.util.module_from_spec(spec)
        sys.modules["__main__"] = module
        spec.loader.exec_module(module)
        stage("policy_run")
        asyncio.run(
            run_policy(
                module.Policy,
                connection=connection,
                receipt_connection=receipts,
                policy_config=policy_config,
            )
        )
    except BaseException as exc:
        stage(
            "infrastructure_exception" if isinstance(exc, InfrastructureError) else "policy_exception",
            error=str(exc) or type(exc).__name__,
            traceback=traceback.format_exc(),
        )
        raise
    finally:
        diag.close()


if __name__ == "__main__":
    main()
