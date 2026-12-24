"""Length-framed JSON and optional binary camera payloads on an asyncio stream."""

import asyncio
import json
import struct
import time
import uuid
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal


def public_input_path(root, relative):
    """Allow the host's input mount, rejecting nested links and workspace escapes."""
    relative = Path(relative)
    if not relative.parts or relative.parts[0] not in ("resources", "prompts", "resource") or ".." in relative.parts:
        raise ValueError("Expected a relative public input path")
    directory, *rest = relative.parts
    mount = root / directory
    if mount.is_symlink() and mount.readlink() != Path("../inputs/current") / directory:
        raise ValueError("Unexpected public input mount")
    target = mount.resolve().joinpath(*rest)
    if target.resolve() != target:
        raise ValueError("Public inputs cannot contain symlinks")
    return root / relative


def write_frame(writer, message, images=()):
    header = json.dumps(
        {**message, "image_sizes": [len(data) for data in images]},
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    writer.write(struct.pack("!I", len(header)))
    writer.write(header)
    for data in images:
        writer.write(data)


async def send(writer, message, images=()):
    write_frame(writer, message, images)
    await writer.drain()


async def receive(reader, *, timed=False):
    (size,) = struct.unpack("!I", await reader.readexactly(4))
    if not 0 < size <= 8 * 1024 * 1024:
        raise ValueError("Invalid message size")
    header = await reader.readexactly(size)
    started = time.monotonic()
    msg = json.loads(header)
    decode_s = time.monotonic() - started
    if not isinstance(msg, dict) or not isinstance(msg.get("image_sizes"), list):
        raise ValueError("Expected a framed message with image_sizes")  # noqa: TRY004 - malformed wire data
    sizes = msg.pop("image_sizes")
    if any(type(s) is not int or s < 0 for s in sizes) or sum(sizes) > 32 * 1024 * 1024:
        raise ValueError("Invalid image sizes")
    images = [await reader.readexactly(n) for n in sizes]
    return (msg, images, decode_s) if timed else (msg, images)


@dataclass(frozen=True, slots=True)
class Response:
    """One host RPC. The payload keeps its native type and attachment order."""

    id: str
    result: Any
    status: Literal["completed", "failed", "unknown"] = "completed"
    attachments: list[bytes] = field(default_factory=list)


class ToolError(RuntimeError):
    def __init__(self, reply, images=()):
        super().__init__(reply["error"])
        self.reply = reply
        self.images = images
        self.response = Response(reply.get("request_id", reply.get("id", "")), reply, "failed", list(images))


class RequestDisconnected(ConnectionError):
    def __init__(self, request_id, message, *, sent):
        super().__init__(message)
        self.reply = {
            "request_id": request_id,
            "code": "CONNECTION_LOST",
            "error": message,
            "source": "transport",
            "execution_state": "unknown" if sent else "not_executed",
            "executed_steps": None if sent else 0,
        }

        self.response = Response(request_id, self.reply, "unknown" if sent else "failed")


# Native tool servers can attach the last dispatched host ID to a local wait timeout.
request_tracker = ContextVar("request_tracker", default=None)
_TRACKED_TOOLS = frozenset(("action", "reset", "done", "give_up", "finish"))


def public_receipt(reply):
    """Project recovery metadata without forwarding the observation or its media."""
    return {
        key: reply[key]
        for key in (
            "request_id", "code", "source", "error", "execution_state",
            "session_state", "session_reason", "interrupted", "timeout_scope", "remaining_seconds",
            "requested_steps", "admitted_steps", "executed_steps", "confirmed_steps", "start_frame",
            "end_frame", "budget_before", "budget_after", "observation_ref",
            "ik_failed_arms", "submitted", "auto_reset",
        )
        if key in reply
    }


class _Namespace:
    def __init__(self, client):
        self._client = client


class Robot(_Namespace):
    async def plan_ee(self, targets, *, seed_joints=None) -> Response:
        """Solve one frame without moving. Optional per-arm seeds follow kinematics joint_names."""
        args = {"targets": targets}
        if seed_joints is not None:
            args["seed_joints"] = seed_joints
        return await self._client._rpc("robot.plan_ee", args)

    async def plan_motion(self, *, targets=None, target_joints=None, start_joints=None) -> Response:
        """Plan one synchronized trajectory from measured or supplied arm joints. Does not execute it."""
        if (targets is None) == (target_joints is None):
            raise ValueError("Specify exactly one of targets and target_joints")
        args = {"targets": targets} if targets is not None else {"target_joints": target_joints}
        if start_joints is not None:
            args["start_joints"] = start_joints
        return await self._client._rpc("robot.plan_motion", args)


class Navigation(_Namespace):
    async def map(self) -> Response:
        """Return explored-map metadata and a single PNG attachment."""
        return await self._client._rpc("navigation.map")


class Request(_Namespace):
    async def status(self, request_id) -> Response:
        """Look up the original request without resubmitting its operation."""
        client = self._client.receipt_client or self._client
        return await client._rpc("request.status", {"request_id": request_id})


class PolicyEvents(_Namespace):
    async def record(self, kind, details) -> Response:
        return await self._client._rpc(
            "policy.record", {"kind": kind, "details": details}
        )


class ModelRequest:
    """One logical external inference, including its provider retries."""

    def __init__(self, meter, role, model):
        self._meter = meter
        self._identity = {"request_id": uuid.uuid4().hex, "role": role, "model": model}
        self._attempt = 0

    @asynccontextmanager
    async def attempt(self):
        """Meter one actual send. Allocate its number only when entering the context."""
        self._attempt += 1
        async with self._meter._attempt(**self._identity, attempt=self._attempt) as report:
            yield report


class Model(_Namespace):
    def request(self, *, role: str, model: str) -> ModelRequest:
        """Create a fresh metering scope. Reuse it only for retries of this inference."""
        return ModelRequest(self, role, model)

    async def _invoke(self, tool, options, *, images=()):
        if "request_id" in options:
            raise TypeError("request_id is assigned by the policy client")
        return await self._client._rpc(tool, options, images=images)

    async def open(self, *, role="policy", agent="codex", **settings) -> Response:
        response = await self._invoke(
            "model.open", {"agent": agent, "role": role, **settings}
        )
        return replace(response, result=response.result["handle"])

    async def call(self, *, images=(), **options):
        return await self._invoke("model.call", options, images=images)

    async def coding(self, *, prompt, handle=None, images=(), **options):
        if handle is not None:
            options["handle"] = handle
        return await self._invoke(
            "model.coding", {"prompt": prompt, **options}, images=images
        )

    async def responses(self, *, images=(), **options):
        return await self._invoke("model.responses", options, images=images)

    async def begin(self, *, request_id, role, model, attempt=1) -> Response:
        return await self._client._rpc("model.begin", {
            "request_id": request_id, "role": role, "model": model, "attempt": attempt,
        })

    async def report(self, *, request_id, role, model, status, attempt=1, **details) -> Response:
        return await self._client._rpc("model.report", {
            **details, "request_id": request_id, "role": role, "model": model,
            "attempt": attempt, "status": status,
        })

    @asynccontextmanager
    async def _attempt(self, *, request_id, role, model, attempt):
        """Wrap one actual provider attempt. Fill usage and provider_request_id if known."""
        identity = {
            "request_id": request_id,
            "role": role,
            "model": model,
            "attempt": attempt,
        }
        await self.begin(**identity)
        report = {}
        status = "failed"
        try:
            yield report
            status = "completed"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            await self.report(**{**report, **identity, "status": status})


class PolicyClient:
    """Public methods mirror server routes. Every host RPC returns a Response."""

    def __init__(self, reader, writer, *, policy_config=None):
        self._bind_namespaces()
        self.writer = writer
        self.policy_config = dict(policy_config or {})
        self._ready = asyncio.Event()
        self.pending = {}
        self.receipt_client = None
        self.reader_task = asyncio.create_task(self._receive_replies(reader))

    def _bind_namespaces(self):
        self.robot = Robot(self)
        self.navigation = Navigation(self)
        self.request = Request(self)
        self.policy = PolicyEvents(self)
        self.model = Model(self)

    async def _receive_replies(self, reader):
        try:
            while True:
                msg, images = await receive(reader)
                if "session" in msg:
                    session = msg["session"]
                    self.phase, self.robot_name = session["phase"], session["robot"]
                    self.policy_available_keys = tuple(session["policy_available_keys"])
                    self._ready.set()
                    if "id" not in msg:
                        continue
                if msg.get("event") == "heartbeat":
                    continue
                future = self.pending.get(msg["id"])
                if future is not None and not future.done():
                    future.set_result((msg, images))
        except (
            EOFError,
            OSError,
            ValueError,
            KeyError,
            asyncio.CancelledError,
        ) as error:
            self._ready.set()
            for key, future in self.pending.items():
                if not future.done():
                    future.set_exception(RequestDisconnected(
                        key, str(error) or "Exam host disconnected", sent=True
                    ))

    async def _rpc(
        self, tool, args=None, *, images=(), request_id=None
    ):
        key = request_id or uuid.uuid4().hex
        result, attachments = await self._exchange(tool, args, images=images, request_id=key)
        return Response(key, result, attachments=attachments)

    async def _exchange(self, tool, args=None, *, images=(), request_id):
        key = request_id
        if self.reader_task.done():
            raise RequestDisconnected(key, "Exam host disconnected", sent=False)
        future = asyncio.get_running_loop().create_future()
        if key in self.pending:
            raise ValueError("Request already pending")
        self.pending[key] = future
        if tool in _TRACKED_TOOLS and (tracker := request_tracker.get()) is not None:
            tracker["request_id"] = key
        try:
            try:
                await send(self.writer, {"id": key, "tool": tool, "args": args or {}}, images)
            except OSError as exc:
                raise RequestDisconnected(key, str(exc) or "Exam host disconnected", sent=True) from exc
            reply, media = await future
            if "error" in reply:
                raise ToolError({**reply, "request_id": key}, media)
            return reply["result"], media
        finally:
            self.pending.pop(key, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def done(self, *, seed_mode="same", include_settled_attempt=False, reason=None,
                   declaration_source=None) -> Response:
        return await self._settle("done", seed_mode, include_settled_attempt, reason, declaration_source)

    async def give_up(self, *, seed_mode="same", include_settled_attempt=False, reason=None,
                      declaration_source=None) -> Response:
        return await self._settle("give_up", seed_mode, include_settled_attempt, reason, declaration_source)

    async def reset(self, *, seed_mode="same", include_settled_attempt=False) -> Response:
        return await self._settle("reset", seed_mode, include_settled_attempt, None, None)

    async def _settle(self, tool, seed_mode, include_attempt, reason, source) -> Response:
        args = {"seed_mode": seed_mode}
        if include_attempt:
            args["include_settled_attempt"] = include_attempt
        if reason is not None:
            args["reason"] = reason
        if source is not None:
            args["declaration_source"] = source
        return await self._rpc(tool, args)

    async def finish(self, *, status=None, generation=None, reason=None, declaration_source=None) -> Response:
        args = {"status": status, "generation": generation, "reason": reason, "declaration_source": declaration_source}
        return await self._rpc("finish", {k: v for k, v in args.items() if v is not None})

    async def action(
        self,
        qpos=None,
        *,
        valid_mask=None,
        groups=None,
        steps=None,
        decision_basis=None,
        capture_ref: bool = True,
    ) -> Response:
        """Submit joint or native controls. Each chassis twist must have vx=0 or wz=0."""
        if (qpos is None) == (groups is None) or (
            groups is not None and valid_mask is not None
        ):
            raise ValueError("Specify qpos with optional valid_mask, or groups")
        args = {"qpos": qpos} if groups is None else {"groups": groups}
        if capture_ref is not True:
            args["capture_ref"] = capture_ref
        if decision_basis is not None:
            args["decision_basis"] = decision_basis
        if valid_mask is not None:
            args["valid_mask"] = valid_mask
        if steps is not None:
            args["steps"] = steps
        return await self._rpc("action", args)

    async def read(self, keys, *, ref=None, capture_ref=False, encoded=False) -> Response:
        """The result holds a single value or a mapping from one frame."""
        args = {"keys": keys}
        if capture_ref:
            args["capture_ref"] = True
        if ref is not None:
            args["ref"] = ref
        response = await self._rpc("read", args)
        if encoded:
            return response
        reply, media = response.result, response.attachments
        import io

        import numpy as np

        values = {}
        for key, item in reply["items"].items():
            if key.startswith(("exam/", "view/")):
                values[key] = item["value"]
                continue
            if item.get("format") == "navigation_map":
                values[key] = {**item["value"], "image_png": media[item["index"]]}
                continue
            if "index" not in item:
                value = np.asarray(item["value"], dtype=item.get("dtype"))
            elif item["format"] == "png":
                from PIL import Image
                with Image.open(io.BytesIO(media[item["index"]])) as image:
                    value = np.array(image)
            else:
                value = np.load(io.BytesIO(media[item["index"]]), allow_pickle=False)
            values[key] = value[None]
        value = values[keys] if isinstance(keys, str) else values
        if capture_ref:
            value = value, reply["observation_ref"]
        return replace(response, result=value, attachments=[])

    async def close(self):
        if self.receipt_client is not None:
            await self.receipt_client.close()
        self.reader_task.cancel()
        await asyncio.gather(self.reader_task, return_exceptions=True)
        self.writer.close()
        with suppress(ConnectionError):
            await self.writer.wait_closed()
