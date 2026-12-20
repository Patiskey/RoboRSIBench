"""Token usage normalization, ledger and summaries shared by proxy and native readers.

Missing counters stay ``None``; a
summary never turns an unknown request into zero tokens.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any

from .provider import (
    ACCOUNT_QUOTA_ERRORS,
    model_account_auth_error,
)

COUNTERS = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens")


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def normalize_usage(raw: dict[str, Any] | None) -> dict[str, int | None]:
    """Map OpenAI Chat, Responses and Codex usage objects to one counter set.

    ``input_tokens`` includes cached input; ``output_tokens`` includes reasoning.
    Cached and reasoning counts are breakdowns and are never added to totals.
    """
    raw = raw if isinstance(raw, dict) else {}
    incoming = raw.get("input_tokens_details") or raw.get("prompt_tokens_details") or {}
    outgoing = (
        raw.get("output_tokens_details") or raw.get("completion_tokens_details") or {}
    )
    incoming = incoming if isinstance(incoming, dict) else {}
    outgoing = outgoing if isinstance(outgoing, dict) else {}
    cached = incoming.get("cached_tokens", raw.get("cached_input_tokens"))
    reasoning = outgoing.get("reasoning_tokens", raw.get("reasoning_output_tokens"))
    return {
        "input_tokens": _count(raw.get("input_tokens", raw.get("prompt_tokens"))),
        "output_tokens": _count(raw.get("output_tokens", raw.get("completion_tokens"))),
        "cached_input_tokens": _count(cached),
        "reasoning_tokens": _count(reasoning),
    }


class UsageReader:
    """Observe complete JSON or SSE events; never rewrite upstream output."""

    def __init__(self, streaming: bool) -> None:
        self.streaming = streaming
        self.buffer = bytearray()
        self.lines: list[bytes] = []
        self.raw_usage: dict[str, Any] | None = None
        self.response_id: str | None = None
        self.model: str | None = None
        self.service_tier: str | None = None
        self.terminal = False
        self.response_status: str | None = None
        self.account_quota_error: str | None = None
        self.account_auth_error: str | None = None

    def observe(self, value: Any) -> None:
        if not isinstance(value, dict):
            return
        response = value.get("response", value)
        if not isinstance(response, dict):
            return
        for name, target in (
            ("id", "response_id"),
            ("model", "model"),
            ("service_tier", "service_tier"),
        ):
            if isinstance(response.get(name), str):
                setattr(self, target, response[name])
        if isinstance(response.get("usage"), dict):
            # Each event reports a snapshot, not a delta.
            self.raw_usage = response["usage"]
        kind = value.get("type", "")
        if kind in ("error", "response.failed") or isinstance(
            response.get("error"), dict
        ):
            detail = response.get("error") or value.get("error") or value
            self.account_auth_error = (
                model_account_auth_error(None, detail)
                or model_account_auth_error(None, response)
                or model_account_auth_error(None, value)
                or self.account_auth_error
            )
            if isinstance(detail, dict):
                for field in ("code", "type"):
                    code = detail.get(field)
                    if isinstance(code, str) and code in ACCOUNT_QUOTA_ERRORS:
                        self.account_quota_error = code
                        break
            if self.account_auth_error or self.account_quota_error:
                self.terminal = True
                self.response_status = "failed"
        if kind in {"response.completed", "response.incomplete", "response.failed"}:
            self.terminal = True
            self.response_status = kind.removeprefix("response.")
            usage = response.get("usage")
            self.raw_usage = usage if isinstance(usage, dict) else None

    def _event(self) -> None:
        payload = b"\n".join(
            line[5:].lstrip(b" ") for line in self.lines if line.startswith(b"data:")
        )
        self.lines.clear()
        if payload == b"[DONE]":
            self.terminal = True
        elif payload:
            try:
                self.observe(json.loads(payload))
            except (ValueError, UnicodeError):
                pass  # Raw bytes remain in response.body.

    def feed(self, chunk: bytes) -> None:
        self.buffer.extend(chunk)
        if not self.streaming:
            return
        while b"\n" in self.buffer:
            line, _, tail = self.buffer.partition(b"\n")
            self.buffer = bytearray(tail)
            line = line.rstrip(b"\r")
            if line:
                self.lines.append(bytes(line))
            else:
                self._event()

    def finish(self) -> None:
        if self.streaming:
            if self.lines:
                self._event()
            return
        try:
            value = json.loads(self.buffer)
        except (ValueError, UnicodeError):
            # The ChatGPT Codex backend streams SSE without a text/event-stream
            # Content-Type; read the same bytes as events instead of losing usage.
            if bytes(self.buffer[:16]).lstrip().startswith((b"event:", b"data:")):
                body, self.buffer = bytes(self.buffer), bytearray()
                self.streaming = True
                self.feed(body + b"\n\n")
                self.finish()
            return
        self.observe(value)
        if isinstance(value, dict):
            self.terminal = True
            if isinstance(value.get("status"), str):
                self.response_status = value["status"]


def estimate_cost(
    usage: dict[str, int | None], price: dict[str, Any] | None
) -> str | None:
    """USD estimate from operator-configured per-million text-token rates."""
    if price is None or any(usage[k] is None for k in COUNTERS[:3]):
        return None
    incoming, outgoing, cached = (usage[k] for k in COUNTERS[:3])
    assert incoming is not None and outgoing is not None and cached is not None
    if cached > incoming:
        return None
    cost = (
        Decimal(incoming - cached) * Decimal(str(price["input_per_million"]))
        + Decimal(cached) * Decimal(str(price["cached_input_per_million"]))
        + Decimal(outgoing) * Decimal(str(price["output_per_million"]))
    ) / Decimal(1_000_000)
    return str(cost)


def summarize(rows: list[dict[str, Any]], *, coverage: str = "proxy") -> dict[str, Any]:
    """Totals are exact only when every request has complete usage."""
    billable = [row for row in rows if row.get("billable", True)]
    unknown = sum(not row.get("usage_complete", False) for row in billable)
    costs = [row.get("estimated_cost_usd") for row in billable]
    result: dict[str, Any] = {
        "coverage": coverage,
        "requests": len(billable),
        "unknown_usage_requests": unknown,
        "usage_complete": unknown == 0,
        "known_estimated_cost_usd": str(
            sum((Decimal(c) for c in costs if c is not None), Decimal(0))
        ),
        "estimated_cost_complete": all(c is not None for c in costs),
        "actual_cost_usd": None,
    }
    for key in COUNTERS:
        values = [row.get("usage", {}).get(key) for row in billable]
        result["known_" + key] = sum(v for v in values if v is not None)
        result[key] = sum(values) if all(v is not None for v in values) else None
    return result


class UsageLedger:
    """SQLite ledger; acceptance is committed before any upstream I/O."""

    def __init__(self, path: Path) -> None:
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        path.chmod(0o600)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(
            "CREATE TABLE requests (id TEXT PRIMARY KEY, record TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE scopes (id TEXT PRIMARY KEY, record TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE INDEX requests_by_scope ON requests(json_extract(record, '$.scope_id'))"
        )
        self.db.commit()

    def _upsert(self, table: str, key: str, record: dict[str, Any]) -> None:
        with self.lock, self.db:
            self.db.execute(
                f"INSERT INTO {table} VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET record=excluded.record",
                (key, json.dumps(record, allow_nan=False)),
            )

    def write(self, record: dict[str, Any]) -> None:
        self._upsert("requests", record["request_id"], record)

    def write_scope(self, record: dict[str, Any]) -> None:
        self._upsert("scopes", record["scope_id"], record)

    def close(self) -> None:
        with self.lock:
            self.db.close()


def _read(
    log_dir: Path, table: str, scope_id: str | None = None
) -> list[dict[str, Any]]:
    path = (Path(log_dir) / "usage.sqlite3").resolve()
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        clause = (
            " WHERE json_extract(record, '$.scope_id') = ?"
            if scope_id is not None
            else ""
        )
        params = (scope_id,) if scope_id is not None else ()
        return [
            json.loads(r[0])
            for r in db.execute(
                f"SELECT record FROM {table}{clause} ORDER BY rowid", params
            )
        ]
    finally:
        db.close()


def read_records(log_dir: Path, scope_id: str | None = None) -> list[dict[str, Any]]:
    """Readable after shutdown or crash; pending records keep unknown usage."""
    return _read(log_dir, "requests", scope_id)


def read_scopes(log_dir: Path) -> list[dict[str, Any]]:
    return _read(log_dir, "scopes")
