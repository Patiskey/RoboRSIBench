"""Supervise one policy process group and retain its runner diagnostics."""

import asyncio
import json
import os
import signal
import sys
from contextlib import ExitStack


class PolicyWorker:
    def __init__(self, lane, child_env, output, *, no_sandbox=False):
        self.lane = lane
        self.env = child_env
        self.output = output
        self.no_sandbox = no_sandbox
        self.process = self.monitor = self.reaper = None
        self.resources = ExitStack()
        self.diagnostic_file = lane.journal.directory / f"runner-{lane.env}.jsonl"
        self.stopping = False
        self.returncode = None

    async def start(self):
        lane = self.lane
        self.stopping = False
        cwd = self.resources.enter_context(lane.workspace.worker())
        diag = self.resources.enter_context(self.diagnostic_file.open("xb"))
        try:
            command = [sys.executable, "-P", "-m", "plugin.RoboRSIBench.policy.runner"]
            env = self.env.copy()
            # Pass the logical path for CUDA namespaces and its resolved target for imports.
            code = cwd.parent / "code"
            env["ROBORSIBENCH_CODE_DIR"] = str(code.resolve(strict=True))
            env["ROBORSIBENCH_WORKSPACE"] = str(cwd)
            read_paths = json.loads(env.get("ROBORSIBENCH_RUNTIME_READ_PATHS", "[]"))
            read_paths.extend([str(code), str(cwd.parent / "inputs")])
            env["ROBORSIBENCH_RUNTIME_READ_PATHS"] = json.dumps(read_paths)
            fds = ()
            if not self.no_sandbox and (lane.config.get("policy") or {}).get("cuda"):
                from .cuda_worker import cuda_command
                command, env = await asyncio.to_thread(
                    cuda_command, command, allocation=env.get("CUDA_VISIBLE_DEVICES"),
                    cwd=cwd, env=env, diagnostics=self.diagnostic_file,
                    read_paths=read_paths,
                )
            else:
                fds = (diag.fileno(),)
                env["ROBORSIBENCH_RUNNER_FD"] = str(diag.fileno())
                if self.no_sandbox:
                    command.append("--no-sandbox")
            self.process = await asyncio.create_subprocess_exec(
                *command,
                cwd=cwd,
                env=env,
                pass_fds=fds,
                stdout=self.output,
                stderr=self.output,
                start_new_session=True,
            )
        except BaseException:
            self.resources.close()
            raise
        self.monitor = asyncio.create_task(self.watch(self.process))
        self.reaper = asyncio.create_task(self.reap_after_submission())

    async def watch(self, process):
        code = await process.wait()
        async with self.lane.lock:
            self.returncode = code
            if not self.stopping:
                if self.lane.state in ("running", "finalizing"):
                    records = self.diagnostics()
                    last = records[-1] if records else {}
                    source = last.get("stage")
                    error = last.get(
                        "error", f"Policy process exited with status {code}"
                    )
                    if getattr(self.lane.backend, "broken", False):
                        self.lane.fail("infrastructure", "Runtime connection failed")
                    elif source == "infrastructure_exception":
                        self.lane.fail("infrastructure", error)
                    elif self.lane.state == "finalizing":
                        if self.lane.phase == "exam":
                            self.lane.close(self.lane.reason)
                    elif (
                        not records and not self.no_sandbox
                        and (self.lane.config.get("policy") or {}).get("cuda")
                    ):
                        self.lane.fail("infrastructure", f"CUDA namespace startup failed with exit {code}")
                    elif (
                        source in ("policy_import", "policy_run", "policy_exception")
                        and code >= 0
                    ):
                        self.lane.fail("policy", error)
                    else:
                        self.lane.fail("unknown", error)
                self.lane.connected.set()

    def diagnostics(self):
        if not self.diagnostic_file.is_file():
            return []
        rows = []
        for line in self.diagnostic_file.read_bytes().splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        return rows

    async def stop(self):
        self.stopping = True
        if self.process is not None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await self.process.wait()
            await self.monitor
            self.process = None
        lane = self.lane
        if lane.writer:
            lane.writer.close()
        if lane.connection_task:
            await asyncio.gather(lane.connection_task, return_exceptions=True)
        tasks = tuple(lane.tasks)
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.resources.close()

    async def reap_after_submission(self):
        """Release this lane's process group while other seeds keep running."""
        await self.lane.finished.wait()
        try:
            await asyncio.wait_for(self.process.wait(), timeout=3)
        except TimeoutError:
            pass
        await self.stop()

    async def close(self):
        if self.reaper is None:
            self.resources.close()
            return
        if not self.lane.finished.is_set():
            self.lane.fail(
                "infrastructure", "Host stopped this worker during setup or teardown"
            )
        await self.reaper
