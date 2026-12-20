"""Length-framed JSON and optional binary camera payloads on an asyncio stream."""

import asyncio
import json
import struct
import time
import uuid
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from pathlib import Path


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


class ToolError(RuntimeError):
    def __init__(self, reply, images=()):
        super().__init__(reply["error"])
        self.reply = reply
        self.images = images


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


# Native tool servers can attach the last dispatched host ID to a local wait timeout.
request_tracker = ContextVar("request_tracker", default=None)
_TRACKED_TOOLS = frozenset(("action", "navigation.velocity", "reset", "done", "give_up", "finish"))


def public_receipt(reply):
    """Project recovery metadata without forwarding the observation or its media."""
    return {
        key: reply[key]
        for key in (
            "request_id", "code", "source", "error", "execution_state",
            "session_state", "session_reason", "interrupted", "timeout_scope",
            "requested_steps", "admitted_steps", "executed_steps", "confirmed_steps", "start_frame",
            "end_frame", "budget_before", "budget_after", "observation_ref",
            "ik_failed_arms", "submitted", "auto_reset",
        )
        if key in reply
    }


class PolicyClient:
    def __init__(self, reader, writer, *, policy_config=None):
        self.writer = writer
        self.policy_config = dict(policy_config or {})
        self.pending = {}
        self.receipt_client = None
        self.events = asyncio.Queue()
        self.reader_task = asyncio.create_task(self._receive_replies(reader))

    async def _receive_replies(self, reader):
        try:
            while True:
                msg, images = await receive(reader)
                event = msg.get("event")
                if event == "heartbeat":
                    continue
                if event is not None:
                    self.events.put_nowait(msg)
                else:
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
            for key, future in self.pending.items():
                if not future.done():
                    future.set_exception(RequestDisconnected(
                        key, str(error) or "Exam host disconnected", sent=True
                    ))
            self.events.put_nowait({"event": "disconnected"})

    async def call(
        self, tool, args=None, *, images=(), request_id=None
    ):
        key = request_id or uuid.uuid4().hex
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
                raise ToolError(reply, media)
            return reply["result"], media
        finally:
            self.pending.pop(key, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def request_status(self, request_id):
        """Look up the original request without submitting its operation again."""
        client = self.receipt_client or self
        result, _ = await client.call("request.status", {"request_id": request_id})
        return result

    async def action(
        self,
        qpos=None,
        *,
        valid_mask=None,
        groups=None,
        steps=None,
        decision_basis=None,
        read_keys=None,
        request_id=None,
    ):
        """Submit joint/qpos or native control groups for this lane."""
        if (qpos is None) == (groups is None) or (
            groups is not None and valid_mask is not None
        ):
            raise ValueError("Specify qpos with optional valid_mask, or groups")
        args = {"qpos": qpos} if groups is None else {"groups": groups}
        if read_keys is not None:
            args["read_keys"] = read_keys
        if decision_basis is not None:
            args["decision_basis"] = decision_basis
        if valid_mask is not None:
            args["valid_mask"] = valid_mask
        if steps is not None:
            args["steps"] = steps
        return await self.call(
            "action", args, request_id=request_id
        )

    async def configure_observation(self, spec=None, *, request_id=None):
        """Discover the current task's available keys and convenience views."""
        reply, _ = await self.call(
            "observe.configure", spec or {}, request_id=request_id
        )
        self.robot, self.phase = reply["robot"], reply["phase"]
        self.policy_available_keys = tuple(reply.get("policy_available_keys", ()))
        return reply.get("observation_spec")

    @staticmethod
    def load_platform_prompts():
        """Read all five current files. Resolve the generation once per call."""
        import os

        mount = public_input_path(Path(os.environ["ROBORSIBENCH_WORKSPACE"]), "prompts")
        names = ("protocol.md", "environments.md", "embodiments.md", "sensors.md", "instruction.md")
        while True:
            root = mount.resolve(strict=True)
            try:
                return {name: (root / name).read_text(encoding="utf-8") for name in names}
            except FileNotFoundError:
                # A concurrent reset may have retired this generation.
                if mount.resolve(strict=True) == root:
                    raise

    async def task_info(self, *, request_id=None):
        """Read the current instruction, resource paths, and task observation keys."""
        info, _ = await self.call("task.info", request_id=request_id)
        self.policy_available_keys = tuple(info["policy_available_keys"])
        return info

    async def observe(
        self,
        *,
        fields=None,
        cameras=None,
        include=None,
        ref=None,
        capture_ref=False,
        request_id=None,
    ):
        """Request a live or saved observation with optional field/camera selection."""
        args = {}
        if include is not None:
            args["include"] = list(include)
        if fields is not None:
            args["fields"] = list(fields)
        if cameras is not None:
            args["cameras"] = cameras
        if capture_ref:
            args["capture_ref"] = True
        if ref is not None:
            args["ref"] = ref
        return await self.call("observe", args, request_id=request_id)

    async def read(self, keys, *, ref=None, capture_ref=False, encoded=False, request_id=None):
        """One key returns its value, a key list returns a mapping from one frame."""
        args = {"keys": keys}
        if capture_ref:
            args["capture_ref"] = True
        if ref is not None:
            args["ref"] = ref
        reply, media = await self.call("observation.read", args, request_id=request_id)
        if encoded:
            return reply, media
        import io

        import numpy as np

        values = {}
        for key, item in reply["items"].items():
            if key.startswith(("exam/", "view/")):
                values[key] = item["value"]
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
        return (value, reply["observation_ref"]) if capture_ref else value

    async def open_coding_session(self, *, role="policy", agent="codex", **settings):
        session, _ = await self.call("model.open", {"agent": agent, "role": role, **settings})
        return session["handle"]

    async def coding_turn(self, handle, prompt, *, images=(), **options):
        result, _ = await self.call("model.coding", {"handle": handle, "prompt": prompt, **options}, images=images)
        return result

    async def record(self, kind, details, *, request_id=None):
        """Log one program submission or policy verification; independent of host scoring."""
        result, _ = await self.call(
            "policy.record",
            {"kind": kind, "details": details},
            request_id=request_id,
        )
        return result

    @asynccontextmanager
    async def model_attempt(self, *, request_id, role, model, attempt=1):
        """Wrap one actual provider attempt. Fill usage and provider_request_id if known."""
        identity = {
            "request_id": request_id,
            "role": role,
            "model": model,
            "attempt": attempt,
        }
        await self.call("model.begin", identity)
        report = {}
        status = "failed"
        try:
            yield report
            status = "completed"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            await self.call("model.report", {**report, **identity, "status": status})

    async def close(self):
        if self.receipt_client is not None:
            await self.receipt_client.close()
        self.reader_task.cancel()
        await asyncio.gather(self.reader_task, return_exceptions=True)
        self.writer.close()
        with suppress(ConnectionError):
            await self.writer.wait_closed()
