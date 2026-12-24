"""Operator-owned metering proxy for OpenAI-compatible model traffic.

The adapters use Codex with their own saved credentials.

* **Scopes by URL capability.** Each scope (an agent run, or one episode) gets a
  private base URL ``http://host:port/s/<token>/v1``. Attribution never depends
  on prompt contents or on a header the Agent could change.
* **Credential passthrough.** By default the caller's own ``Authorization`` is
  forwarded unchanged (Codex API-key or login credential); ``replace`` mode
  substitutes an operator key as in the original implementation.
* **Container reachability.** ``listen_host``/``advertise_host`` let a Docker
  bridge network reach the proxy; scope tokens keep it closed to others.

Invariants kept from the original: request acceptance is committed before any
upstream I/O, bodies are forwarded byte-for-byte, the proxy never retries, and a
request without terminal usage stays unknown instead of counting as zero.
"""

from __future__ import annotations

import copy
import hashlib
import http.client
import ipaddress
import json
import logging
import math
import os
import secrets
import socket
import threading
import time
import uuid
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

from .provider import EPISODE_HEADER, model_account_auth_error
from .usage import (
    UsageLedger,
    UsageReader,
    estimate_cost,
    normalize_usage,
    read_records,
    read_scopes,
    summarize,
)

DEFAULT_REQUEST_TIMEOUT_S = 900.0
BOUNDED_REQUEST_BODY_ERROR = "Expected one bounded, complete request body"
_LOG = logging.getLogger(__name__)

GENERATION_SUFFIXES = (
    "/responses",
    "/responses/compact",
    "/chat/completions",
    "/completions",
)
PASSTHROUGH_GET_SUFFIXES = ("/models",)

_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "accept-encoding",
}


@dataclass(frozen=True)
class MeterScope:
    """A private connection for one attribution scope."""

    scope_id: str
    base_url: str = field(repr=False)
    token: str = field(repr=False)


class MeteredModelProxy:
    """One instance per operator run; scopes may be opened serially or concurrently."""

    def __init__(
        self,
        *,
        log_dir: Path,
        upstream_base_url: str = "https://api.openai.com/v1",
        auth: str = "passthrough",
        upstream_api_key: str | None = None,
        listen_host: str = "127.0.0.1",
        advertise_host: str | None = None,
        port: int = 0,
        request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
        drain_timeout_s: float = 30,
        max_request_bytes: int = 64 * 1024 * 1024,
        max_response_bytes: int = 128 * 1024 * 1024,
        max_inflight: int = 16,
        prices: dict[str, dict[str, Any]] | None = None,
        store_bodies: bool = True,
        upstream_proxy: str | None = None,
    ) -> None:
        upstream = urlsplit(upstream_base_url)
        if (
            upstream.scheme not in {"http", "https"}
            or not upstream.hostname
            or upstream.username
            or upstream.password
            or upstream.query
            or upstream.fragment
        ):
            raise ValueError(
                "Expected an explicit upstream HTTP(S) base URL without credentials"
            )
        if upstream.scheme == "http" and not _is_loopback(upstream.hostname):
            raise ValueError("Unencrypted upstream HTTP is only supported on loopback")
        if auth not in {"passthrough", "replace"}:
            raise ValueError("auth must be passthrough or replace")
        if auth == "replace" and (
            not upstream_api_key or "\n" in upstream_api_key or "\r" in upstream_api_key
        ):
            raise ValueError("replace mode needs a single-line upstream API key")
        for value in (request_timeout_s, drain_timeout_s):
            if not math.isfinite(value) or value <= 0:
                raise ValueError("Timeouts must be finite and positive")
        if any(
            type(v) is not int or v <= 0
            for v in (max_request_bytes, max_response_bytes, max_inflight)
        ):
            raise ValueError("Byte and concurrency limits must be positive integers")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("port must be 0..65535")
        self.prices = copy.deepcopy(prices or {})
        for price in self.prices.values():
            if not price.get("version") or not price.get("service_tier"):
                raise ValueError("Prices require a version and explicit service_tier")
            for key in (
                "input_per_million",
                "cached_input_per_million",
                "output_per_million",
            ):
                rate = Decimal(str(price[key]))
                if not rate.is_finite() or rate < 0:
                    raise ValueError("Token prices must be finite and nonnegative")
        self.log_dir = Path(log_dir).resolve()
        self.upstream = upstream
        # Optional HTTP CONNECT proxy toward an HTTPS upstream (a host whose only route out is
        # a forward proxy). TLS still terminates at the upstream; bodies are unchanged.
        self.upstream_proxy = urlsplit(upstream_proxy) if upstream_proxy else None
        if self.upstream_proxy is not None and (
            self.upstream_proxy.scheme != "http"
            or not self.upstream_proxy.hostname
            or self.upstream_proxy.path not in {"", "/"}
            or upstream.scheme != "https"
        ):
            raise ValueError(
                "upstream_proxy must be http://host:port, for an https upstream"
            )
        self.auth = auth
        self._upstream_api_key = upstream_api_key
        self.listen_host, self.port = listen_host, port
        self.advertise_host = advertise_host or listen_host
        self.request_timeout_s, self.drain_timeout_s = (
            request_timeout_s,
            drain_timeout_s,
        )
        self.max_request_bytes, self.max_response_bytes = (
            max_request_bytes,
            max_response_bytes,
        )
        self.max_inflight = max_inflight
        self.store_bodies = store_bodies
        self._condition = threading.Condition()
        self._scopes: dict[str, dict[str, Any]] = {}  # token -> scope record
        self._seen: set[str] = set()
        self._active: dict[str, int] = {}
        self._sockets: dict[socket.socket, str] = {}
        self._aborting_scopes: set[str] = set()
        self._started = self._closed = False
        self._failure: str | None = None

    # ----------------------------------------------------------------- lifecycle
    def start(self) -> Self:
        if self._started or self._closed:
            raise RuntimeError("Meter lifecycle cannot be restarted")
        self.log_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
        self._ledger = UsageLedger(self.log_dir / "usage.sqlite3")
        meter = self

        class Handler(_Handler):
            owner = meter

        try:
            self._server = ThreadingHTTPServer((self.listen_host, self.port), Handler)
        except BaseException:
            self._ledger.close()
            raise
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()
        self._started = True
        _write_private(
            self.log_dir / "meter.json",
            json.dumps(
                {
                    "upstream_base_url": self.upstream.geturl(),
                    "auth": self.auth,
                    "listen": [self.listen_host, self.bound_port],
                    "advertise_host": self.advertise_host,
                    "started_at": time.time(),
                    "store_bodies": self.store_bodies,
                    "coverage_note": "Only traffic sent to a scope URL is metered (proxy_only).",
                },
                indent=2,
            ).encode(),
        )
        return self

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def bound_port(self) -> int:
        return self._server.server_port

    def open_scope(
        self, scope_id: str, *, upstream_headers=None,
        episode: Callable[[], tuple[int, int]] | None = None, **labels: Any
    ) -> MeterScope:
        """Register an attribution scope before the Agent process starts."""
        if not scope_id or "/" in scope_id:
            raise ValueError("scope_id must be a non-empty name without '/'")
        token = secrets.token_urlsafe(32)
        with self._condition:
            if not self._started or self._closed or self._failure:
                raise RuntimeError("Meter is not accepting scopes")
            if scope_id in self._seen:
                raise RuntimeError("Scope identifiers cannot be reused: " + scope_id)
            record = {
                "scope_id": scope_id,
                "labels": copy.deepcopy(labels),
                "status": "open",
                "opened_at": time.time(),
            }
            self._ledger.write_scope(record)
            self._seen.add(scope_id)
            self._scopes[token] = {
                **record,
                "_episode": episode, "_upstream_headers": upstream_headers,
            }
            self._active[scope_id] = 0
        host = self.advertise_host
        host = f"[{host}]" if ":" in host else host
        return MeterScope(
            scope_id, f"http://{host}:{self.bound_port}/s/{token}/v1", token
        )

    def close_scope(
        self, scope: MeterScope, *, outcome: str = "completed"
    ) -> dict[str, Any]:
        """Stop accepting new requests for the scope, drain it, and return its usage."""
        with self._condition:
            record = self._scopes.pop(scope.token, None)
            if record is None:
                raise RuntimeError("Scope is not open")
            record.pop("_episode", None)
            record.pop("_upstream_headers", None)
            if (outcome in {"interrupted", "timed_out", "cancelled", "failed"}
                    and self._active.get(scope.scope_id)):
                self._aborting_scopes.add(scope.scope_id)
                self.shutdown_inflight_sockets(scope.scope_id)
            deadline = time.monotonic() + self.drain_timeout_s
            while self._active.get(scope.scope_id) and time.monotonic() < deadline:
                self._condition.wait(max(0, deadline - time.monotonic()))
            check_late = bool(self._active.get(scope.scope_id))
        # A coding client can finish via a later request while the meter is
        # still reading an abandoned stream. Allow one bounded extra drain
        # only when that overlap has affirmative evidence. Never synthesize a
        # terminal event, close another scope's socket or retry a request.
        extra = 0.0
        if check_late and outcome == "completed" and record["labels"].get("handle"):
            rows = read_records(self.log_dir, scope.scope_id)
            if any(
                old.get("status") == "pending" and old.get("requested_stream")
                and new.get("response_status") == "completed" and new.get("usage_complete")
                and new.get("episode") == old.get("episode")
                and new.get("requested_model") == old.get("requested_model")
                and new["started_at"] > old["started_at"]
                for old in rows for new in rows
            ):
                extra = min(self.drain_timeout_s, 30.0)
        with self._condition:
            if extra and self._active.get(scope.scope_id):
                record["late_stream_grace_s"] = extra
                deadline = time.monotonic() + extra
                while self._active.get(scope.scope_id) and time.monotonic() < deadline:
                    self._condition.wait(max(0, deadline - time.monotonic()))
            drained = not self._active.get(scope.scope_id)
            record.update(
                status="closed" if drained else "closed_with_inflight",
                outcome=outcome,
                closed_at=time.time(),
            )
            self._ledger.write_scope(record)
            if drained:
                self._active.pop(scope.scope_id, None)
        if not drained:
            raise TimeoutError("Scope still has in-flight model requests")
        return self.usage(scope.scope_id)

    @contextmanager
    def scope(self, scope_id: str, **labels: Any) -> Iterator[MeterScope]:
        lease = self.open_scope(scope_id, **labels)
        outcome = "failed"
        try:
            yield lease
            outcome = "completed"
        finally:
            self.close_scope(lease, outcome=outcome)

    def usage(self, scope_id: str | None = None) -> dict[str, Any]:
        return summarize(read_records(self.log_dir, scope_id), coverage="proxy_only")

    def shutdown_inflight_sockets(self, scope_id: str | None = None) -> None:
        """Abort all active upstream sockets, or only those owned by one scope."""
        with self._condition:
            sockets = tuple(
                sock for sock, owner in self._sockets.items()
                if scope_id is None or owner == scope_id
            )
        for active in sockets:
            try:
                active.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._scopes.clear()
        if not self._started:
            return
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)
        if not self._drain_all(self.drain_timeout_s):
            self.shutdown_inflight_sockets()
            self._drain_all(2)
        try:
            self._save_summary()
        finally:
            self._ledger.close()
        if self._failure:
            raise RuntimeError("Meter evidence write failed: " + self._failure)

    def _drain_all(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._condition:
            while any(self._active.values()) and time.monotonic() < deadline:
                self._condition.wait(max(0, deadline - time.monotonic()))
            return not any(self._active.values())

    def _save_summary(self) -> None:
        rows = read_records(self.log_dir)
        by_scope = defaultdict(list)
        for row in rows:
            by_scope[row["scope_id"]].append(row)
        summary = {
            **summarize(rows, coverage="proxy_only"),
            "scopes": {
                s["scope_id"]: {
                    "labels": s.get("labels", {}),
                    "status": s.get("status"),
                    "usage": summarize(
                        by_scope[s["scope_id"]],
                        coverage="proxy_only",
                    ),
                    "declared_episodes": sorted(
                        {
                            r["declared_episode"]
                            for r in by_scope[s["scope_id"]]
                            if r.get("declared_episode")
                        }
                    ),
                }
                for s in read_scopes(self.log_dir)
            },
        }
        temporary = self.log_dir / "summary.tmp"
        _write_private(temporary, json.dumps(summary, indent=2).encode())
        temporary.replace(self.log_dir / "summary.json")

    # ----------------------------------------------------------------- requests
    def _resolve(self, path: str) -> tuple[dict[str, Any] | None, str | None]:
        """Return (scope, upstream suffix) for ``/s/<token>/v1<suffix>``."""
        parts = path.split("?", 1)[0].split("/", 3)
        if len(parts) < 4 or parts[0] or parts[1] != "s":
            return None, None
        token, rest = parts[2], "/" + parts[3]
        scope = self._scopes.get(token)
        if scope is None:
            return None, None
        rest = rest.removeprefix("/v1") or "/"
        return scope, rest


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _write_private(path: Path, body: bytes) -> None:
    with path.open("wb") as stream:
        path.chmod(0o600)
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())


def _fingerprint(authorization: str) -> str | None:
    """Distinguish accounts in the ledger without storing any credential."""
    if not authorization:
        return None
    return "sha256:" + hashlib.sha256(authorization.encode()).hexdigest()[:16]


class _Handler(BaseHTTPRequestHandler):
    owner: MeteredModelProxy
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _admit(self) -> tuple[dict[str, Any], str] | None:
        meter = self.owner
        with meter._condition:
            scope, suffix = meter._resolve(self.path)
            if scope is None or suffix is None:
                self.send_error(403, "Unknown or closed meter scope")
                return None
            if (
                meter._closed
                or meter._failure
                or sum(meter._active.values()) >= meter.max_inflight
            ):
                self.send_error(409, "Meter not accepting requests or at capacity")
                return None
            episode = scope.get("_episode")
            if episode is not None:
                seed, generation = episode()
                scope = {**scope, "episode": {"seed": seed, "generation": generation}}
            meter._active[scope["scope_id"]] += 1
            return dict(scope), suffix

    def _release(self, scope: dict[str, Any]) -> None:
        meter = self.owner
        with meter._condition:
            key = scope["scope_id"]
            meter._active[key] -= 1
            if meter._active[key] == 0:
                meter._aborting_scopes.discard(key)
            meter._condition.notify_all()

    def do_GET(self) -> None:
        self.close_connection = True
        admitted = self._admit()
        if admitted is None:
            return
        scope, suffix = admitted
        try:
            if not suffix.split("?", 1)[0].endswith(PASSTHROUGH_GET_SUFFIXES):
                self.send_error(404)
                return
            query = "?" + self.path.split("?", 1)[1] if "?" in self.path else ""
            self._forward(scope, suffix + query, "GET", None, None)
        finally:
            self._release(scope)

    def do_POST(self) -> None:
        self.close_connection = True
        admitted = self._admit()
        if admitted is None:
            return
        scope, suffix = admitted
        meter = self.owner
        try:
            endpoint = next((value for value in GENERATION_SUFFIXES if suffix.endswith(value)), None)
            if endpoint is None:
                self.send_error(404, "Only generation endpoints are proxied")
                return
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1:
                self._reject_body(scope, endpoint, "content_length_count")
                return
            try:
                length = int(lengths[0])
            except ValueError:
                self._reject_body(scope, endpoint, "invalid_content_length")
                return
            if not 0 < length <= meter.max_request_bytes:
                reason = "body_too_large" if length > meter.max_request_bytes else "nonpositive_content_length"
                self._reject_body(scope, endpoint, reason, declared=length)
                return
            if self.headers.get("Transfer-Encoding"):
                self._reject_body(scope, endpoint, "transfer_encoding", declared=length)
                return
            try:
                raw = self.rfile.read(length)
            except OSError:
                self._reject_body(scope, endpoint, "read_failed", declared=length)
                return
            if len(raw) != length:
                self._reject_body(scope, endpoint, "incomplete_body", declared=length, received=len(raw))
                return
            body = None
            if not self.headers.get("Content-Encoding"):
                try:
                    body = json.loads(raw)
                except ValueError:
                    self._reject_body(scope, endpoint, "invalid_json", declared=length)
                    return
                if not isinstance(body, dict):
                    self._reject_body(scope, endpoint, "json_not_object", declared=length)
                    return
            self._forward(scope, suffix, "POST", body, raw)
        finally:
            self._release(scope)

    def _reject_body(self, scope, endpoint, reason, *, declared=None, received=None):
        diagnostic = {
            "timestamp": time.time(), "scope_id": scope["scope_id"], "endpoint": endpoint,
            "status": 400, "reason": reason, "max_request_bytes": self.owner.max_request_bytes,
        }
        if declared is not None and -(1 << 63) <= declared < (1 << 63):
            diagnostic["declared_bytes"] = declared
        if received is not None:
            diagnostic["received_bytes"] = received
        _LOG.warning("model_meter_request_rejected %s", json.dumps(diagnostic))
        self.send_error(400, BOUNDED_REQUEST_BODY_ERROR)

    def _forward(
        self,
        scope: dict[str, Any],
        suffix: str,
        method: str,
        body: dict[str, Any] | None,
        raw: bytes | None,
    ) -> None:
        meter = self.owner
        authorization = self.headers.get("Authorization", "")
        billable = method == "POST"
        reasoning = (body or {}).get("reasoning")
        requested_effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
        record: dict[str, Any] = {
            "request_id": uuid.uuid4().hex,
            "scope_id": scope["scope_id"],
            "labels": scope.get("labels", {}),
            **({"episode": scope["episode"]} if "episode" in scope else {}),
            "declared_episode": self.headers.get(EPISODE_HEADER),
            "method": method,
            "endpoint": suffix.split("?", 1)[0],
            "billable": billable,
            "requested_model": (body or {}).get("model"),
            "requested_reasoning_effort": requested_effort if isinstance(requested_effort, str) else None,
            "requested_stream": bool((body or {}).get("stream")),
            "credential_fingerprint": _fingerprint(
                authorization if meter.auth == "passthrough" and not scope.get("_upstream_headers") else "operator"
            ),
            "started_at": time.time(),
            "status": "pending",
            "usage_complete": not billable,
            "usage": {},
        }
        directory = meter.log_dir / record["request_id"]
        connection = response = upstream_socket = None
        reader = UsageReader(False)
        headers_sent = False
        evidence_stage = True
        started = time.monotonic()
        try:
            if billable:
                directory.mkdir(mode=0o700)
                if meter.store_bodies:
                    _write_private(directory / "request.body", raw or b"")
                    record["request_body_ref"] = directory.name + "/request.body"
                if self.headers.get("Content-Encoding"):
                    record["request_encoding"] = self.headers.get("Content-Encoding")
            meter._ledger.write(record)  # Persist acceptance before upstream I/O.
            evidence_stage = False
            cls = (
                http.client.HTTPSConnection
                if meter.upstream.scheme == "https"
                else http.client.HTTPConnection
            )
            if meter.upstream_proxy is not None:
                connection = cls(
                    meter.upstream_proxy.hostname,
                    meter.upstream_proxy.port or 80,
                    timeout=meter.request_timeout_s,
                )
                connection.set_tunnel(
                    meter.upstream.hostname, meter.upstream.port or 443
                )
            else:
                connection = cls(
                    meter.upstream.hostname,
                    meter.upstream.port,
                    timeout=meter.request_timeout_s,
                )
            connection.connect()
            upstream_socket = connection.sock
            with meter._condition:
                if scope["scope_id"] in meter._aborting_scopes:
                    raise ConnectionError("Model scope closed before upstream request")
                meter._sockets[upstream_socket] = scope["scope_id"]
            hop = set(_HOP_HEADERS)
            hop.update(
                h.strip().lower() for h in self.headers.get("Connection", "").split(",")
            )
            hop.add(EPISODE_HEADER.lower())
            upstream_headers = scope.get("_upstream_headers")
            if upstream_headers is not None:
                hop.update(("authorization", "chatgpt-account-id"))
            headers = {k: v for k, v in self.headers.items() if k.lower() not in hop}
            if upstream_headers is not None:
                headers.update(upstream_headers())
            # Narrow to encodings the meter can decode (gzip only if the caller accepts it),
            # so usage stays observable; the caller never receives an encoding it did not ask for.
            accepted = self.headers.get("Accept-Encoding", "")
            headers["Accept-Encoding"] = (
                "gzip" if "gzip" in accepted.lower() else "identity"
            )
            if meter.auth == "replace":
                headers["Authorization"] = "Bearer " + str(meter._upstream_api_key)
            path = meter.upstream.path.rstrip("/") + suffix
            connection.request(method, path, body=raw, headers=headers)
            response = connection.getresponse()
            content_type = response.getheader("Content-Type", "application/json")
            reader = UsageReader("text/event-stream" in content_type)
            encoding = response.getheader("Content-Encoding", "identity").lower()
            decoder = (
                zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
            )
            parse_enabled = billable and encoding in {"identity", "gzip"}
            decoded = 0
            record.update(
                http_status=response.status,
                upstream_request_id=response.getheader("x-request-id"),
            )
            self.send_response(response.status)
            response_hop = hop | {"server", "date"}
            response_hop.update(
                h.strip().lower()
                for h in response.getheader("Connection", "").split(",")
            )
            for name, value in response.getheaders():
                if name.lower() not in response_hop:
                    self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            headers_sent = True
            size = 0
            output = (
                (directory / "response.body").open("wb")
                if billable and meter.store_bodies
                else None
            )
            try:
                if output is not None:
                    os.chmod(output.name, 0o600)
                    record["response_body_ref"] = directory.name + "/response.body"
                while not (response.isclosed() or response.length == 0):
                    remaining = meter.request_timeout_s - (time.monotonic() - started)
                    if remaining <= 0:
                        raise TimeoutError
                    upstream_socket.settimeout(remaining)
                    chunk = response.read1(16384)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > meter.max_response_bytes:
                        raise ValueError("Response byte limit exceeded")
                    if output is not None:
                        evidence_stage = True
                        output.write(chunk)
                        output.flush()
                        evidence_stage = False
                    if parse_enabled:
                        try:
                            observed = (
                                decoder.decompress(
                                    chunk, meter.max_response_bytes - decoded + 1
                                )
                                if decoder is not None
                                else chunk
                            )
                            decoded += len(observed)
                            if decoded > meter.max_response_bytes:
                                raise ValueError(
                                    "Decoded usage observation exceeded limit"
                                )
                            reader.feed(observed)
                        except (ValueError, zlib.error):
                            parse_enabled = False
                            reader = UsageReader(False)
                            record["usage_parse_error"] = True
                    # Forward the original bytes immediately (SSE is not buffered).
                    self.wfile.write(chunk)
                    self.wfile.flush()
                if output is not None:
                    evidence_stage = True
                    output.flush()
                    os.fsync(output.fileno())
                    evidence_stage = False
            finally:
                if output is not None:
                    output.close()
            if response.length not in (None, 0):
                raise ConnectionError("Truncated upstream response")
            if decoder is not None and not decoder.eof:
                parse_enabled = False
                reader = UsageReader(False)
            if parse_enabled:
                reader.finish()
            record["status"] = (
                "upstream_error"
                if response.status >= 400
                else (reader.response_status or "completed")
                if (reader.terminal or not billable)
                else "incomplete"
            )
        except Exception as exc:  # noqa: BLE001 - preserve incomplete evidence on any upstream failure
            record.update(status="unknown", error_type=type(exc).__name__)
            if evidence_stage:
                meter._failure = type(exc).__name__
            if not headers_sent:
                try:
                    self.send_error(502, "Upstream request unavailable; no proxy retry")
                except OSError:
                    pass
        finally:
            if response is not None:
                response.close()
            if connection is not None:
                connection.close()
            if upstream_socket is not None:
                with meter._condition:
                    meter._sockets.pop(upstream_socket, None)
            if billable:
                usage = normalize_usage(reader.raw_usage)
                price = meter.prices.get(reader.model or "")
                if price and reader.service_tier != price["service_tier"]:
                    price = None
                complete = reader.terminal and all(
                    usage[k] is not None for k in ("input_tokens", "output_tokens")
                )
                record.update(
                    response_id=reader.response_id,
                    returned_model=reader.model,
                    response_status=reader.response_status,
                    service_tier=reader.service_tier,
                    raw_usage=reader.raw_usage,
                    usage=usage,
                    usage_complete=complete,
                    pricing=price,
                    estimated_cost_usd=estimate_cost(usage, price)
                    if complete
                    else None,
                )
                if reader.account_quota_error is not None:
                    record["account_quota_error"] = reader.account_quota_error
                auth_error = reader.account_auth_error or model_account_auth_error(
                    record.get("http_status"), None
                )
                if auth_error is not None:
                    record["account_auth_error"] = auth_error
            record.update(finished_at=time.time(), elapsed_s=time.monotonic() - started)
            try:
                meter._ledger.write(record)
            except Exception as exc:  # noqa: BLE001 - invalidate the meter when evidence cannot be written
                meter._failure = type(exc).__name__
