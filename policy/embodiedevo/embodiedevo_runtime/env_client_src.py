"""Source template for standalone stdlib ``scripts/env.py`` using atomic ``.roborsibench_ipc/``."""

from __future__ import annotations

ENV_CLIENT_PY = r'''#!/usr/bin/env python3
"""Standalone EmbodiedEvo workspace CLI for RoboRSIBench (stdlib only, atomic file IPC)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
import uuid
from pathlib import Path

IPC_DIR_NAME = ".roborsibench_ipc"
MAX_MESSAGE = 16 * 1024 * 1024
DEFAULT_TIMEOUT_S = 600.0


def _workspace_root() -> Path:
    env_ws = os.environ.get("ROBORSIBENCH_WORKSPACE") or os.environ.get("EMBODIEDEVO_WORKSPACE")
    if env_ws:
        return Path(env_ws).resolve()
    return Path(__file__).resolve().parents[1]


def source_snapshot(workspace: Path, entry: str, includes: list[str]) -> list[dict[str, str]]:
    workspace = Path(workspace).resolve()
    files: list[dict[str, str]] = []
    for name in [*includes, entry]:
        candidate = workspace / name
        if candidate.is_symlink():
            raise ValueError(f"Symlink submission is forbidden: {name}")
        path = candidate.resolve()
        try:
            relative = path.relative_to(workspace)
        except ValueError as exc:
            raise ValueError(f"Path escapes workspace: {name}") from exc
        if not relative.parts or relative.parts[0] not in {"submission", "skills"} or path.suffix != ".py":
            raise ValueError("Submit .py files inside submission/ or skills/ only")
        if not path.is_file():
            raise FileNotFoundError(f"Source file not found: {relative.as_posix()}")
        text = path.read_text(encoding="utf-8")
        files.append(
            {
                "path": relative.as_posix(),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "code": text,
            }
        )
    return files


def request(payload: dict, *, workspace: Path, timeout_s: float = DEFAULT_TIMEOUT_S) -> dict:
    ipc_dir = workspace / IPC_DIR_NAME
    ipc_dir.mkdir(parents=True, exist_ok=True)
    req_id = uuid.uuid4().hex
    payload_with_id = {**payload, "id": req_id}
    raw = json.dumps(payload_with_id, ensure_ascii=True).encode("utf-8")
    if len(raw) > MAX_MESSAGE:
        raise ValueError("IPC request exceeds 16 MiB limit")

    tmp_req = ipc_dir / f".req-{req_id}.json.tmp"
    req_path = ipc_dir / f"req-{req_id}.json"
    res_path = ipc_dir / f"res-{req_id}.json"

    tmp_req.write_bytes(raw)
    os.replace(tmp_req, req_path)

    # Never retry a request automatically: execution may already have occurred.
    deadline = time.monotonic() + float(timeout_s)
    while time.monotonic() < deadline:
        if res_path.is_file():
            try:
                data = json.loads(res_path.read_text(encoding="utf-8"))
            finally:
                try:
                    res_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if not isinstance(data, dict):
                raise ValueError("Expected JSON object response from policy IPC server")
            return data
        time.sleep(0.02)

    raise TimeoutError(
        "Timed out waiting for session IPC response; execution may have happened. "
        "Query `status` before submitting again — do not retry automatically."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    execute = sub.add_parser("exec", help="execute a snapshot in the existing simulator session")
    execute.add_argument("file", nargs="?", default="submission/solution.py")
    execute.add_argument(
        "--include", action="append", default=[], help="prepend helper code, in order"
    )

    sub.add_parser("status", help="check execution and step budgets without advancing physics")
    sub.add_parser("observe", help="capture and export a fresh observation")
    sub.add_parser("instruction", help="print the current task instruction")

    reset_p = sub.add_parser("reset", help="settle and reset the Playground scene (Playground only)")
    reset_p.add_argument("--seed-mode", choices=("same", "random"), default="same")
    reset_p.add_argument("--status", choices=("reset", "done", "give_up"), default="reset")
    reset_p.add_argument("--reason", default="")

    fin_p = sub.add_parser("finish", help="declare the final task verdict and end the session")
    fin_p.add_argument("--status", choices=("done", "give_up"), default="done")
    fin_p.add_argument("--reason", default="")
    fin_p.add_argument("--summary", default="")

    args = parser.parse_args(argv)
    workspace = _workspace_root()
    payload: dict = {"op": args.command}
    try:
        if args.command == "exec":
            payload["files"] = source_snapshot(workspace, args.file, args.include)
        elif args.command == "reset":
            payload["seed_mode"] = args.seed_mode
            payload["status"] = args.status
            payload["reason"] = args.reason
        elif args.command == "finish":
            payload["status"] = args.status
            payload["reason"] = (args.reason or args.summary or "").strip()
        result = request(payload, workspace=workspace)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok", False) else 1
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
'''


def render_env_client_py() -> str:
    return ENV_CLIENT_PY
