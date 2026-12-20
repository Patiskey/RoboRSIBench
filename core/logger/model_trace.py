"""Join upstream attempts and policy reports to their lane without exporting credentials."""

import json
import os
import tempfile
from pathlib import Path

from .usage import COUNTERS


def cache_status(usage):
    cached = usage.get("cached_input_tokens")
    if cached is None:
        return "unknown"
    return "hit" if cached > 0 else "miss"


def model_calls(nodes, records):
    scopes = {}
    for node_id, node in nodes.items():
        for lane in node.get("rows", []):
            context = {
                "node": node.get("node_id", node_id),
                "attempt_directory": node_id,
                "phase": node["phase"],
                "env": lane["env"],
            }
            for scope in [*lane.get("model_scopes", []), *lane.get("model_usage", [])]:
                scopes[scope["scope"]] = {
                    **context,
                    "seed": scope["seed"],
                    "generation": scope["generation"],
                    "tool_request_id": scope.get("tool_request_id")
                    or scope["scope"].removeprefix(f"{node_id}-env{lane['env']}-"),
                }
            for attempt in lane.get("policy_model_attempts", []):
                yield {
                    **context,
                    **attempt,
                    "source": "policy_reported",
                    "cache_status": cache_status(attempt["usage"]),
                }

    counts = {}
    for row in records:
        if not row.get("billable", True):
            continue
        scope = row["scope_id"]
        counts[scope] = counts.get(scope, 0) + 1
        usage = {k: row.get("usage", {}).get(k) for k in COUNTERS}
        yield {
            **scopes.get(scope, {}),
            **row.get("episode", {}),
            "scope": scope,
            **{k: v for k, v in row.get("labels", {}).items() if k in ("agent", "effort", "role", "handle")},
            "source": "gateway",
            "request_id": row["request_id"],
            "upstream_call_index": counts[scope],
            "provider_request_id": row.get("response_id"),
            "model": row.get("returned_model") or row.get("requested_model"),
            "requested_model": row.get("requested_model"),
            "returned_model": row.get("returned_model"),
            "requested_reasoning_effort": row.get("requested_reasoning_effort"),
            "status": row["status"],
            "http_status": row.get("http_status"),
            "response_status": row.get("response_status"),
            "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
            "duration_s": row.get("elapsed_s"),
            "usage": usage,
            "usage_complete": row.get("usage_complete", False),
            "cache_status": cache_status(usage),
        }


def write_model_calls(directory, nodes, records):
    path = Path(directory) / "model-calls.jsonl"
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            for row in model_calls(nodes, records):
                stream.write(
                    json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n"
                )
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
    return path
