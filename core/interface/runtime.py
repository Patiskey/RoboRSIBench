"""Manage one native world through the operator's ProcessRuntimeManager."""

import asyncio
import base64
import logging
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path

from .observation import ObservationFieldUnavailable, ObservationFrameExpired, image_key
from .physics_failure import RolloutPhysicsFailure, runtime_failure


class RuntimeSession:
    def __init__(self, manager, name, gpu, task):
        self.manager, self.name, self.gpu, self.task = manager, name, gpu, task
        self.address = Path(manager.directory) / f"{name}.sock"
        self.created = self.loaded = False
        self.broken = False
        self.variants = self.directory = None
        self.loaded_once = False
        self.log_link = None
        self.recording = {}
        self.recording_path = None
        self.policy_permissions = {}
        self.navigation = False
        self.planner_preflight = False
        self.planner_pool = None
        self.recording_error = False
        self.physics_failure = self.runtime_failure = None
        self.generation = 0
        self.seeds = ()

    async def rpc(self, op, **fields):
        if self.runtime_failure is not None:
            raise self.runtime_failure
        if self.physics_failure is not None and op not in ("unload", "close"):
            if fields.get("tool") != "datasets.finish_episodes":
                raise RolloutPhysicsFailure(self.physics_failure)
        # Let the writer's 600-second watchdog report before its outer RPC expires.
        timeout = 630 if op in ("unload", "close") or fields.get("tool") == "datasets.finish_episodes" else 600
        try:
            result = await asyncio.to_thread(
                self.manager.request_runtime, self.name, {"op": op, **fields}, timeout=timeout
            )
        except (Exception, asyncio.CancelledError) as exc:
            if op in ("unload", "close") and self.recording.get("enabled"):
                self.recording_error = True
            self.broken = True
            if self.loaded and op in ("step", "plugin", "reset") and isinstance(exc, Exception):
                self.runtime_failure = runtime_failure(exc)
                if self.runtime_failure is not None:
                    raise self.runtime_failure from exc
            raise
        if isinstance(result, dict) and "physics_failure" in result:
            self.physics_failure = result["physics_failure"]
            raise RolloutPhysicsFailure(self.physics_failure)
        return result

    async def load(self, seeds, *, preflight=False):
        from ..config import load
        from ..config.environment import (
            bind_environment,
            runtime_environment,
            seed_key,
            task_environment,
        )
        from ..workspace.versions import atomic_json

        if self.variants is None:
            config = load()
            key = next(
                k for k, spec in config["tasks"].items() if spec["id"] == self.task
            )
            effective = bind_environment(
                task_environment(config, key), self.task, self.gpu, seeds
            )
        else:
            effective = runtime_environment(self.variants[seed_key(seeds)], self.gpu)
        world = effective["world"]
        self.physics_steps_per_frame = world.get("decimation") or 1
        dt = world.get("sim", {}).get("dt")
        self.control_hz = 1 / (dt * self.physics_steps_per_frame) if dt else None
        self.recording["every_n_steps"] = world.get("persistence", {}).get("every_n_steps", 1)
        if self.directory is not None and self.loaded_once:
            path = self.directory / "effective-config.json"
            if path.exists():
                path = self.directory / f"reset-config-{seeds[0]}.json"
            atomic_json(path, effective)
        planner_preflight = self.planner_preflight and not self.loaded_once
        self.loaded_once = True
        recording = None
        if not preflight and self.recording.get("enabled"):
            continuous = len(seeds) == 1
            relative = Path("recordings") / f"generation-{self.generation}"
            if continuous and self.recording_path is not None:
                relative = Path(self.recording_path).parent
            recording = {**self.recording, "path": str(self.directory / relative), "continuous": continuous}
        result = await self.rpc("load", effective=effective, preflight=preflight,
                                recording=recording, navigation=self.navigation,
                                policy_permissions=self.policy_permissions,
                                planner_preflight=planner_preflight, planner_pool=self.planner_pool)
        if not preflight:
            self.policy_access = result[0].pop("policy_access")
            # The launched task can override the template's timestep.
            self.control_hz = result[0].pop("control_hz", self.control_hz)
            self.seeds = tuple(seeds)
            self.recording_path = (relative / "frames").as_posix() if recording else None
        return result

    async def start(self, seeds, *, preflight=False):
        if self.directory:
            log = Path(self.manager.directory) / f"{self.name}.log"
            if not log.exists() and not log.is_symlink():
                log.symlink_to(self.directory / "runtime.log")
                self.log_link = log
        creation = asyncio.create_task(
            asyncio.to_thread(
                self.manager.create_runtime,
                self.name,
                gpu=self.gpu,
                environment=self.worker_environment(),
            )
        )
        try:
            await asyncio.shield(creation)
        except asyncio.CancelledError:
            await creation
            self.created = self.broken = True
            raise
        self.created = True
        rows = await self.load(seeds, preflight=preflight)
        self.loaded = True
        return rows

    def worker_environment(self):
        env = {"ROBORSIBENCH_HOST_PID": str(os.getpid())}
        if not self.task.startswith("lab."):
            return env
        packages = Path(__file__).resolve().parents[4] / ".cache/mujoco-autobio/packages"
        lab_path = os.environ.get("ROBORSIBENCH_LAB_PYTHONPATH", str(packages) if packages.is_dir() else "")
        if lab_path:
            env["PYTHONPATH"] = os.pathsep.join(filter(None, (lab_path, os.environ.get("PYTHONPATH"))))
        if self.planner_pool is not None:
            env["ROBOEVOLVE_LAB_PLANNER_CACHE"] = str(Path(self.planner_pool["directory"]) / "autobio")
        return env

    async def rebuild(self, seed, generation):
        """Retire the faulted process, including its helpers, before acquiring the same GPU."""
        await self.close()
        self.broken = self.recording_error = False
        self.physics_failure = self.runtime_failure = None
        self.generation = generation
        self.recording_path = None
        return (await self.start([seed]))[0]

    async def reset(self, env, seed):
        if env != 0 or not self.loaded or len(self.seeds) != 1:
            raise ValueError("Only single-lane practice may reset")
        if self.seeds == (seed,):
            row = await self.rpc("reset")
            self.generation += 1
            return row
        await self.rpc("unload")
        self.loaded = False
        self.generation += 1
        rows = await self.load([seed])
        self.loaded = True
        return rows[0]

    async def observe(self, env, *, images=True, spec=None):
        fields = {"images": images}
        if spec is not None:
            fields["spec"] = spec
        reply = await self.invoke(env, "exam.observe", **fields)
        if reply.get("code") == "PERMISSION_DENIED":
            raise PermissionError(reply["error"])
        return reply["observation"], [
            base64.b64decode(i, validate=True) for i in reply["images"]
        ]

    async def read_fields(self, env, keys, *, frame):
        with ExitStack() as files:
            fields = {"keys": keys, "frame": frame}
            if any(map(image_key, keys)):
                folder = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None
                buffer = files.enter_context(tempfile.NamedTemporaryFile(dir=folder))
                fields["buffer"] = buffer.name
            reply = await self.invoke(env, "exam.read", **fields)
            if reply.get("code") == "PERMISSION_DENIED":
                raise PermissionError(reply["error"])
            if reply.get("code") == "FRAME_EXPIRED":
                raise ObservationFrameExpired(reply["error"])
            if reply.get("code") == "FIELD_UNAVAILABLE":
                raise ObservationFieldUnavailable(reply["error"])
            if "error" in reply:
                raise ValueError(reply["error"])
            blobs = []
            for item in reply["items"].values():
                if "offset" in item:
                    buffer.seek(item.pop("offset"))
                    size = item.pop("size")
                    if buffer.tell() + size > 32 * 1024 * 1024:
                        raise ValueError("Requested binary fields exceed the policy socket limit")
                    blob = buffer.read(size)
                    if len(blob) != size:
                        raise OSError("Incomplete native observation payload")
                    item["index"] = len(blobs)
                    blobs.append(blob)
            return reply, blobs

    async def plan_ee(self, env, targets):
        return await self.invoke(env, "exam.plan_ee", targets=targets)

    async def kinematics(self, arm):
        return await self.invoke(0, "exam.kinematics", arm=arm)

    async def invoke(self, env, tool, **arguments):
        """Host-only access to native plugins through this env's Session selection."""
        return await self.rpc("plugin", env=env, tool=tool, arguments=arguments)

    async def step(self, moves):
        return await self.rpc("step", moves=moves)

    async def step_with_final(self, moves, final_env_ids):
        return await self.rpc("step", moves=moves, final_env_ids=final_env_ids)

    async def close(self):
        try:
            if self.created:
                try:
                    if self.loaded and not self.broken:
                        await self.rpc("unload")
                    if not self.broken:
                        await self.rpc("close")
                except Exception:
                    if self.physics_failure is None:
                        raise
                    logging.getLogger(__name__).warning(
                        "Cleanup of physics-failed runtime %s failed", self.name, exc_info=True
                    )
                finally:
                    await asyncio.to_thread(self.manager.destroy_runtime, self.name)
                    self.created = self.loaded = False
        finally:
            if self.log_link:
                self.log_link.unlink(missing_ok=True)
                self.log_link = None
