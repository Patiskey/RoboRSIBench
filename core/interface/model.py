"""Host-only Codex binding. Each actual upstream generation passes the RoboRSIBench meter."""

import asyncio
import http.client
import itertools
import json
import math
import os
import random
import re
import signal
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections import defaultdict
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from urllib.parse import urlsplit

_FENCED_JSON = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)
_MCP_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

_RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
_RETRYABLE_RESPONSE_ERRORS = frozenset(
    {
        "service_unavailable_error",
        "server_is_overloaded",
        "rate_limit_exceeded",
        "server_error",
        "internal_server_error",
        "overloaded",
        "overloaded_error",
        "bad_gateway",
        "gateway_timeout",
        "timeout",
    }
)
_RETRYABLE_STDERR_TOKENS = (
    "429",
    "500",
    "502",
    "503",
    "504",
    "overloaded",
    "rate_limit",
    "rate limit",
    "service_unavailable",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "stream disconnected",
    "connection reset",
    "temporarily unavailable",
    "try again",
)


def _extract_json(text: str):
    value = text.strip()
    if value.startswith("```") and value.endswith("```"):
        value = value.split("\n", 1)[1][:-3].strip()
    try:
        return json.loads(value)
    except ValueError:
        for match in reversed(_FENCED_JSON.findall(text)):
            try:
                return json.loads(match.strip())
            except ValueError:
                continue
        start = value.find("{")
        end = value.rfind("}")
        if 0 <= start < end:
            return json.loads(value[start : end + 1])
        raise


def _codex_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("NO_PROXY") or env.get("no_proxy") or ""
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    for host in ("127.0.0.1", "localhost", "::1"):
        if host not in parts:
            parts.append(host)
    joined = ",".join(parts)
    env["NO_PROXY"] = joined
    env["no_proxy"] = joined
    return env


def _resolve_effort(args: dict, options: dict | None = None) -> str | None:
    raw = (
        (options or {}).get("effort")
        or args.get("effort")
        or os.environ.get("ROBORSIBENCH_MODEL_EFFORT")
    )
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("effort must be a non-empty string")
    return raw.strip()


def _apply_min_timeout(timeout_s: float) -> float:
    raw = os.environ.get("ROBORSIBENCH_MODEL_MIN_TIMEOUT_S")
    if raw:
        try:
            floor = float(raw)
        except ValueError:
            floor = 0.0
        if 0 < floor <= 3600:
            return max(float(timeout_s), floor)
    return float(timeout_s)


def validate_mcp_url(value) -> tuple[str, int]:
    """Accept only the policy's literal IPv4 loopback Streamable-HTTP endpoint."""
    if not isinstance(value, str):
        raise ValueError("mcp_url must be http://127.0.0.1:<port>/mcp/")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid mcp_url") from exc
    if (
        port is None
        or not 1 <= port <= 65535
        or value != f"http://127.0.0.1:{port}/mcp/"
    ):
        raise ValueError("mcp_url must be http://127.0.0.1:<port>/mcp/")
    return value, port


def _is_retryable_failed_response(response: dict) -> bool:
    err = response.get("error") if isinstance(response, dict) else None
    if not isinstance(err, dict):
        return False
    code = str(err.get("code") or "").lower()
    etype = str(err.get("type") or "").lower()
    return (
        code in _RETRYABLE_RESPONSE_ERRORS
        or etype in _RETRYABLE_RESPONSE_ERRORS
        or "overloaded" in code
        or "unavailable" in etype
        or "rate_limit" in code
    )


def final_response(stream) -> tuple[int, dict]:
    """(status, body) from an SSE stream of Responses events."""
    data_lines, last_error = [], None
    for raw in itertools.chain(stream, (b"\n",)):
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
            continue
        if line or not data_lines:
            continue
        payload, data_lines = "\n".join(data_lines), []
        if payload == "[DONE]":
            break
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "response.completed":
            return 200, event["response"]
        if kind in ("response.failed", "response.incomplete"):
            response = event.get("response") or {}
            if kind == "response.failed" and _is_retryable_failed_response(response):
                return 503, response
            return 200, response
        if kind == "error":
            last_error = event
    return 502, {
        "error": {
            "type": "relay_error",
            "message": "stream ended without response.completed",
            "detail": last_error,
        }
    }


def _retry_delay(attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            parsed = float(retry_after)
            if 0 < parsed <= 120:
                return parsed
        except ValueError:
            pass
    return min(30.0, float(2 ** (attempt + 1))) + random.uniform(0.0, 1.0)


class CodexGateway:
    def __init__(self, directory, upstream, model=None, *, resume=False):
        from ..logger.proxy import MeteredModelProxy

        self.directory = Path(directory)
        log_dir = (
            self.directory / "resumptions" / uuid.uuid4().hex
            if resume
            else self.directory
        )
        upstream_proxy = (
            os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
            if upstream.startswith("https:")
            else None
        )
        self.proxy = MeteredModelProxy(
            log_dir=log_dir,
            upstream_base_url=upstream,
            upstream_proxy=upstream_proxy,
            store_bodies=False,
        ).start()
        self.model = model
        self.codex_bin = os.environ.get("ROBORSIBENCH_CODEX_BIN", "codex")

    def _upstream_auth_headers(self):
        from ..logger.provider import host_auth_headers

        official = self.proxy.upstream.hostname in {"api.openai.com", "chatgpt.com"}

        def headers():
            if official:
                return host_auth_headers()
            token = os.environ.get("ROBORSIBENCH_UPSTREAM_API_KEY")
            return {"Authorization": "Bearer " + token} if token else {}

        return headers

    async def responses(self, scope_id, args, images=(), *, episode=None):
        """Host-metered Responses API call with SSE normalization and transient retry."""
        body = args.get("body")
        if args.get("body_json_attachment") is True:
            if body is not None or len(images) != 1 or len(images[0]) > 32 * 1024 * 1024:
                raise ValueError("Expected one Responses JSON attachment, at most 32 MiB")
            body = json.loads(images[0])
        if not isinstance(body, dict) or not isinstance(body.get("input"), (str, list)):
            raise ValueError("model.responses requires a Responses body with input")
        timeout = args.get("timeout_s", 900)
        if type(timeout) not in (int, float) or not 0 < timeout <= 3600:
            raise ValueError("timeout_s must be in (0, 3600]")
        timeout = _apply_min_timeout(timeout)
        body = dict(body, stream=True)
        model_name = args.get("model") or self.model
        if model_name:
            body["model"] = model_name
        effort = _resolve_effort(args)
        if effort and not (isinstance(body.get("reasoning"), dict) and body["reasoning"].get("effort")):
            reasoning = dict(body.get("reasoning") or {})
            reasoning["effort"] = effort
            body["reasoning"] = reasoning
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        raw_headers = args.get("headers")
        if raw_headers is not None and not isinstance(raw_headers, dict):
            raise ValueError("headers must be a mapping")
        for name in ("session_id", "conversation_id"):
            value = (raw_headers or {}).get(name)
            if isinstance(value, str) and "\r" not in value and "\n" not in value:
                headers[name] = value
        max_attempts = 1 if args.get("no_retry") else int(args.get("max_retries", 8))
        max_attempts = max(1, min(max_attempts, 10))
        opening = asyncio.create_task(
            asyncio.to_thread(
                self.proxy.open_scope,
                scope_id,
                episode=episode,
                upstream_headers=self._upstream_auth_headers(),
                role=args.get("role", "native"),
            )
        )
        outcome = "failed"
        sending = None
        try:
            scope = await asyncio.shield(opening)
            started = time.monotonic()

            def send_once(remaining_timeout: float):
                request = urllib.request.Request(
                    scope.base_url + "/responses",
                    data=json.dumps(body).encode(),
                    headers=headers,
                )
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                retry_after = None
                try:
                    with opener.open(request, timeout=max(5.0, remaining_timeout)) as response:
                        content_type = response.headers.get("Content-Type", "").lower()
                        if "text/event-stream" in content_type or not content_type:
                            status, result = final_response(response)
                        else:
                            raw = response.read()
                            try:
                                status, result = response.status, json.loads(raw)
                            except json.JSONDecodeError:
                                status, result = final_response(raw.splitlines(keepends=True))
                        if status in _RETRYABLE_HTTP_CODES and isinstance(result, dict):
                            err_obj = result.get("error")
                            if isinstance(err_obj, dict) and isinstance(err_obj.get("headers"), dict):
                                retry_after = err_obj["headers"].get("retry-after")
                except urllib.error.HTTPError as error:
                    status = error.code
                    retry_after = error.headers.get("Retry-After") if error.headers else None
                    error.close()
                    result = {"error": {"message": f"Responses request failed (HTTP {status})"}}
                except TimeoutError:
                    status = 504
                    result = {"error": {"message": "Responses request timed out"}}
                except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
                    status = 502
                    result = {
                        "error": {"message": f"Responses transport error ({type(error).__name__})"}
                    }
                return {"status": status, "body": result}, retry_after

            result = {"status": 502, "body": {"error": {"message": "No response attempt ran"}}}
            for attempt in range(max_attempts):
                elapsed = time.monotonic() - started
                remaining = timeout - elapsed
                if remaining <= 0 and attempt > 0:
                    break
                sending = asyncio.create_task(
                    asyncio.to_thread(send_once, remaining if remaining > 0 else timeout)
                )
                result, retry_after = await asyncio.shield(sending)
                sending = None
                if result["status"] not in _RETRYABLE_HTTP_CODES or attempt + 1 >= max_attempts:
                    break
                delay = _retry_delay(attempt, retry_after)
                if (time.monotonic() - started) + delay >= timeout:
                    break
                await asyncio.sleep(delay)
            outcome = "completed" if result["status"] == 200 else "failed"
            return result
        finally:
            scope = await opening
            if sending is not None:
                await asyncio.gather(sending, return_exceptions=True)
            await asyncio.to_thread(self.proxy.close_scope, scope, outcome=outcome)

    async def generate(self, scope_id, args, images, *, episode=None, no_sandbox=False):
        from ..logger.provider import config_overrides

        response_format = args.get(
            "response_format", "text" if "text" in args else "json"
        )
        if response_format not in ("text", "json"):
            raise ValueError("Expected response_format text or json")
        timeout_s = args.get("timeout_s", 600.0)
        if type(timeout_s) not in (int, float) or not 0 < timeout_s <= 3600:
            raise ValueError("timeout_s must be in (0, 3600]")
        timeout_s = _apply_min_timeout(timeout_s)
        effort = _resolve_effort(args)
        max_attempts = 1 if args.get("no_retry") else 4
        opening = asyncio.create_task(
            asyncio.to_thread(
                self.proxy.open_scope,
                scope_id,
                episode=episode,
                role=args.get("role", "native"),
            )
        )
        outcome = "failed"
        try:
            scope = await asyncio.shield(opening)
            started = time.monotonic()
            last_error = None
            for attempt in range(max_attempts):
                remaining = timeout_s - (time.monotonic() - started)
                if remaining <= 0 and attempt > 0:
                    break
                with tempfile.TemporaryDirectory(prefix="exam-model-") as tmp:
                    root = Path(tmp)
                    output = root / "output.json"
                    command = [
                        self.codex_bin,
                        "exec",
                        "--ephemeral",
                        "--skip-git-repo-check",
                        "--sandbox",
                        "danger-full-access" if no_sandbox else "read-only",
                        "--disable",
                        "shell_tool",
                        "-c",
                        'web_search="disabled"',
                        "-c",
                        "features.code_mode.enabled=false",
                        "-c",
                        "features.code_mode_only=false",
                        "-c",
                        "features.plugins=false",
                        "-c",
                        "features.remote_plugin=false",
                        "-c",
                        "features.apps=false",
                        "-c",
                        "project_doc_max_bytes=0",
                        "--ignore-user-config",
                        "-C",
                        tmp,
                        *config_overrides(scope.base_url),
                        "-o",
                        str(output),
                    ]
                    system = args.get("prompts", {}).get("system") or args.get("system")
                    if system:
                        command.extend(
                            ["-c", "developer_instructions=" + json.dumps(system)]
                        )
                    model_name = args.get("model") or self.model
                    if model_name:
                        command.extend(["--model", model_name])
                    if effort:
                        command.extend(["-c", "model_reasoning_effort=" + json.dumps(effort)])
                    for i, image in enumerate(images):
                        path = root / f"camera-{i}.png"
                        path.write_bytes(image)
                        command.extend(["--image", str(path)])
                    prompt = json.dumps(args, ensure_ascii=False)
                    if "text" in args:
                        prompt = str(args["text"])
                    process = await asyncio.create_subprocess_exec(
                        *command,
                        "-",
                        cwd=tmp,
                        env=_codex_env(),
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE,
                        start_new_session=True,
                    )
                    try:
                        async with asyncio.timeout(max(5.0, remaining)):
                            _, stderr = await process.communicate(prompt.encode())
                    except TimeoutError:
                        last_error = RuntimeError(f"Codex timed out after {timeout_s:.0f}s")
                        stderr = b"timed out"
                    finally:
                        if process.returncode is None:
                            with suppress(ProcessLookupError):
                                os.killpg(process.pid, signal.SIGKILL)
                            await process.wait()
                    if process.returncode == 0:
                        value = output.read_text().strip()
                        result = value if response_format == "text" else _extract_json(value)
                        outcome = "completed"
                        return result
                    detail = stderr.decode(errors="replace").replace(
                        scope.base_url, "<meter>"
                    )
                    last_error = RuntimeError(
                        f"Codex exited {process.returncode}: {detail[-400:]}"
                    )
                    lower = detail.lower()
                    retryable = any(tok in lower for tok in _RETRYABLE_STDERR_TOKENS)
                    if not retryable or attempt + 1 >= max_attempts:
                        raise last_error
                    delay = _retry_delay(attempt)
                    if (time.monotonic() - started) + delay >= timeout_s:
                        raise last_error
                    await asyncio.sleep(delay)
            raise last_error or RuntimeError("Codex generation failed")
        finally:
            scope = await opening
            await asyncio.to_thread(self.proxy.close_scope, scope, outcome=outcome)

    async def run_coding(
        self, scope_id, args, images, *, worktree, session=None, episode=None,
        emit=None, no_sandbox=False,
    ):
        from ..logger.provider import config_overrides
        from ..logger.proxy import BOUNDED_REQUEST_BODY_ERROR
        from ..workspace.coding import coding_command, serve_meter

        prompt = args.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("model.coding requires a non-empty prompt")
        sandbox = args.get("sandbox", "workspace-write")
        if sandbox not in ("read-only", "workspace-write"):
            raise ValueError("Unknown coding permissions")
        subdir = args.get("subdir", "")
        if not isinstance(subdir, str) or Path(subdir).is_absolute():
            raise ValueError("Expected a relative coding directory")
        root = Path(worktree).resolve(strict=True)
        cwd = (root / subdir).resolve()
        if not cwd.is_relative_to(root) or not cwd.is_dir():
            raise ValueError("Coding directory is outside the worktree or missing")
        timeout = args.get("timeout_s", 1800)
        if type(timeout) not in (float, int) or not 0 < timeout <= 28800:
            raise ValueError("Invalid coding timeout")
        mcp_url = args.get("mcp_url")
        mcp_port = None
        mcp_name = "local"
        mcp_tool_timeout = 240
        if mcp_url is not None:
            mcp_url, mcp_port = validate_mcp_url(mcp_url)
            raw_mcp_name = args.get("mcp_name", "rpent")
            if not isinstance(raw_mcp_name, str) or not _MCP_NAME_RE.fullmatch(raw_mcp_name):
                raise ValueError("Invalid mcp_name")
            mcp_name = raw_mcp_name
            raw_tool_timeout = args.get("mcp_tool_timeout_s", 240)
            if (
                type(raw_tool_timeout) not in (int, float)
                or not math.isfinite(raw_tool_timeout)
                or not 0 < raw_tool_timeout <= 28800
            ):
                raise ValueError("mcp_tool_timeout_s must be in (0, 28800]")
            mcp_tool_timeout = int(math.ceil(raw_tool_timeout))
        options = session["options"] if session is not None else args
        effort = _resolve_effort(args, options)
        labels = {
            key: options[key]
            for key in ("agent", "model", "effort", "role")
            if key in options
        }
        if effort and "effort" not in labels:
            labels["effort"] = effort
        if session is not None:
            labels["handle"] = session["handle"]
        opening = asyncio.create_task(
            asyncio.to_thread(
                self.proxy.open_scope,
                scope_id,
                episode=episode,
                upstream_headers=self._upstream_auth_headers(),
                **labels,
            )
        )
        outcome = "failed"
        try:
            scope = await asyncio.shield(opening)
            with tempfile.TemporaryDirectory(prefix="exam-coding-") as tmp:
                private = Path(tmp)
                home = session["home"] if session is not None else private / "home"
                home.mkdir(mode=0o700, exist_ok=True)
                (home / ".codex").mkdir(mode=0o700, exist_ok=True)
                command = [
                    self.codex_bin,
                    "exec",
                    "--sandbox",
                    "danger-full-access",
                    "--skip-git-repo-check",
                    "--ignore-user-config",
                    "--json",
                    "-c",
                    'web_search="disabled"',
                    "-c",
                    "project_doc_max_bytes=0",
                    *config_overrides(scope.base_url, host_authenticated=True),
                ]
                if no_sandbox:
                    command += ["-c", 'approval_policy="never"']
                if session is None:
                    command.append("--ephemeral")
                if model := options.get("model") or self.model:
                    command += ["--model", model]
                if effort:
                    command += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
                if mcp_url is not None:
                    command += [
                        "--disable",
                        "shell_tool",
                        "-c",
                        "features.code_mode.enabled=false",
                        "-c",
                        "features.code_mode_only=false",
                        "-c",
                        "features.plugins=false",
                        "-c",
                        "features.remote_plugin=false",
                        "-c",
                        "features.apps=false",
                        "-c",
                        f"mcp_servers.{mcp_name}.url=" + json.dumps(mcp_url),
                        "-c",
                        f"mcp_servers.{mcp_name}.required=true",
                        "-c",
                        f'mcp_servers.{mcp_name}.default_tools_approval_mode="approve"',
                        "-c",
                        f"mcp_servers.{mcp_name}.tool_timeout_sec={mcp_tool_timeout}",
                    ]
                if system := args.get("system"):
                    command += ["-c", "developer_instructions=" + json.dumps(system)]
                if session is not None and session["thread"]:
                    command += ["resume", session["thread"]]
                for i, image in enumerate(images):
                    name = f"image-{i}.png"
                    (private / name).write_bytes(image)
                    command += ["--image", str(private / name) if no_sandbox else "/turn/" + name]
                command.append("-")
                async with AsyncExitStack() as bridges:
                    if no_sandbox:
                        env = {
                            "PATH": os.environ.get("PATH", os.defpath),
                            "HOME": str(home),
                            "CODEX_HOME": str(home / ".codex"),
                            "LANG": "C.UTF-8",
                            "NO_PROXY": "localhost,127.0.0.1",
                        }
                        env["ROBORSIBENCH_WORKSPACE"] = str(root)
                        code = root.parent / "code"
                        if root.name == "workspace" and code.is_symlink():
                            env["ROBORSIBENCH_CODE_DIR"] = str(code.resolve(strict=True))
                        run_directory = cwd
                    else:
                        port = urlsplit(scope.base_url).port
                        extra_bridges = ((mcp_port, "mcp.sock"),) if mcp_port is not None else ()
                        command, env = coding_command(
                            command,
                            worktree=root,
                            cwd=cwd,
                            private=private,
                            home=home,
                            port=port,
                            writable=sandbox == "workspace-write",
                            extra_bridges=extra_bridges,
                            readonly_paths=args.get("readonly_paths", ()),
                        )
                        await bridges.enter_async_context(serve_meter(private / "meter.sock", port))
                        if mcp_port is not None:
                            await bridges.enter_async_context(serve_meter(private / "mcp.sock", mcp_port))
                        run_directory = "/"
                    process = await asyncio.create_subprocess_exec(
                        *command,
                        env=env,
                        cwd=run_directory,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        start_new_session=True,
                        limit=16 * 1024 * 1024,
                    )
                    output = ""
                    ready = no_sandbox
                    turn_completed = False
                    failure_kind = None
                    stdout_tail = bytearray()
                    stderr_tail = bytearray()

                    def diagnostic_tail(data):
                        return data.decode(errors="replace").replace(scope.base_url, "<meter>")[-4000:]

                    async def read_events():
                        nonlocal ready, output, failure_kind, turn_completed
                        if not no_sandbox:
                            ready = await process.stdout.readline() == b"ROBORSIBENCH_CODER_READY\n"
                        async for line in process.stdout:
                            stdout_tail.extend(line[-8192:])
                            del stdout_tail[:-8192]
                            try:
                                event = json.loads(line)
                            except (ValueError, UnicodeDecodeError):
                                continue
                            if not isinstance(event, dict):
                                continue
                            stage, item = event.get("type"), event.get("item")
                            if stage == "turn.started":
                                turn_completed = False
                                output = ""
                            if stage == "turn.completed":
                                turn_completed = bool(output)
                            if stage == "turn.failed":
                                turn_completed = False
                                error = event.get("error")
                                message = error.get("message") if isinstance(error, dict) else None
                                if isinstance(message, str):
                                    if BOUNDED_REQUEST_BODY_ERROR in message:
                                        failure_kind = "model_request_rejected"
                                    elif message.startswith(
                                        "stream disconnected before completion: error sending request"
                                    ):
                                        failure_kind = "model_transport"
                            if stage == "thread.started" and session is not None:
                                session["thread"] = str(uuid.UUID(event["thread_id"]))
                            if isinstance(item, dict) and stage in ("item.started", "item.completed"):
                                if item.get("type") == "agent_message":
                                    if stage == "item.completed":
                                        output = item.get("text", "")
                                else:
                                    if emit:
                                        emit(stage, item)
                                    message = item.get("message")
                                    if (
                                        item.get("type") == "error"
                                        and isinstance(message, str)
                                        and message.startswith("Code Mode is unavailable")
                                    ):
                                        raise RuntimeError(message.replace(scope.base_url, "<meter>"))

                    async def drain_stderr():
                        while chunk := await process.stderr.read(8192):
                            stderr_tail.extend(chunk)
                            del stderr_tail[:-8192]

                    async def write_prompt():
                        try:
                            process.stdin.write(prompt.encode())
                            await process.stdin.drain()
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                        finally:
                            process.stdin.close()

                    tasks = [
                        asyncio.create_task(fn())
                        for fn in (read_events, drain_stderr, write_prompt)
                    ]
                    try:
                        async with asyncio.timeout(timeout):
                            await asyncio.gather(*tasks)
                            await process.wait()
                    except TimeoutError:
                        # The CLI can linger after emitting its terminal event.
                        # A message or a completed HTTP response alone is insufficient.
                        if ready and turn_completed and process.returncode in (None, 0):
                            outcome = "completed"
                            return {
                                "returncode": process.returncode,
                                "timed_out": False,
                                "output": output,
                                "stdout": diagnostic_tail(stdout_tail),
                                "stderr": diagnostic_tail(stderr_tail),
                            }
                        outcome = "timed_out"
                        return {
                            "returncode": None,
                            "timed_out": True,
                            "output": output,
                            "stdout": diagnostic_tail(stdout_tail),
                            "stderr": diagnostic_tail(stderr_tail),
                        }
                    finally:
                        if process.returncode is None:
                            with suppress(ProcessLookupError):
                                os.killpg(process.pid, signal.SIGKILL)
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        await process.wait()
                detail = diagnostic_tail(stderr_tail)
                if not ready:
                    raise RuntimeError(f"Coding namespace failed to start: {detail[-400:]}")
                if process.returncode and any(
                    r.get("account_auth_error") or r.get("account_quota_error")
                    for r in self.records()
                    if r.get("scope_id") == scope_id
                ):
                    raise RuntimeError("Coding provider rejected the operator credential or quota")
                outcome = "completed" if process.returncode == 0 else "failed"
                return {
                    "returncode": process.returncode,
                    "timed_out": False,
                    "output": output,
                    "stdout": diagnostic_tail(stdout_tail),
                    "stderr": detail,
                    **({"failure_kind": failure_kind} if process.returncode and failure_kind else {}),
                }
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            scope = await opening
            await asyncio.to_thread(self.proxy.close_scope, scope, outcome=outcome)

    def close(self):
        self.proxy.close()

    def usage_by_episode(self, scope_id, starting_episode):
        from ..logger.usage import read_records, summarize

        groups = defaultdict(list)
        for row in read_records(self.proxy.log_dir, scope_id):
            if row.get("billable", True):
                episode = row.get("episode")
                key = (episode["seed"], episode["generation"]) if episode else starting_episode
                groups[key].append(row)
        if not groups:
            groups[starting_episode] = []
        return {key: summarize(rows, coverage="proxy_only") for key, rows in groups.items()}

    def usage(self, scope_id):
        return self.proxy.usage(scope_id)

    def records(self):
        from ..logger.usage import read_records

        databases = [
            self.directory / "usage.sqlite3",
            *sorted(self.directory.glob("resumptions/*/usage.sqlite3")),
        ]
        return [
            row for db in databases if db.is_file() for row in read_records(db.parent)
        ]
