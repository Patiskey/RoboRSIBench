"""Schedule independent lineages and assign one worker GPU to each ready node."""

import asyncio
import fcntl
import json
import random
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections import Counter
from contextlib import AsyncExitStack
from graphlib import TopologicalSorter
from pathlib import Path

from ..config.environment import exam_batches, runtime_environment, seed_key, snapshot
from ..interface.action import compatible_moves
from ..interface.physics_failure import RolloutFailure, RolloutPhysicsFailure, runtime_failure
from ..interface.runtime import RuntimeSession
from ..logger.attempts import campaign_usage
from ..logger.journal import Journal
from ..logger.model_trace import write_model_calls
from ..workspace import Workspace
from ..workspace.versions import Versions, atomic_json
from . import checkpoint
from .exam import Exam
from .plan import build_plan

PUBLIC_SDK_FILES = (
    "core/interface/observation.py",
    "core/interface/wire.py",
    "core/interface/process.py",
    "policy/base_policy/__init__.py",
    "policy/base_policy/agent.py",
    "policy/observations.py",
    "policy/inputs.py",
    "policy/entrypoint.py",
    "policy/runner.py",
    "policy/sandbox.py",
)


def failure_message(error):
    if isinstance(error, BaseExceptionGroup):
        return " | ".join(failure_message(inner) for inner in error.exceptions)
    return str(error) or type(error).__name__


NODE_RETRIES = {"numeric": 3, "transient": 2}
RESOURCE_FAILURE = re.compile(r"out of memory|no space left|disk quota exceeded", re.IGNORECASE)


def retry_kind(message):
    message = message.lower()
    if RESOURCE_FAILURE.search(message):
        return None
    if re.search(r"non-finite observation|not json compliant:\s*(?:nan|-?inf)|"
                 r"(?:world batch failed|numerical pose):[^\n]*pose quaternion must be finite and nonzero|"
                 r"numerical solver limit:.*maxnumstepreached", message):
        return "numeric"
    if re.search(r"worker startup timed out|was not ready within|connection (?:refused|reset by peer)|"
                 r"native runtime crashed|broken pipe|resource temporarily unavailable|"
                 r"http(?: error| status)? (?:429|502|503|504)", message):
        return "transient"
    return None


def attempt_error(result, directory):
    errors = [result.get("error")] if result.get("status") == "infrastructure_failed" else []
    errors.extend(row.get("error") for row in result.get("rows", []) if row.get("failure_kind") == "infrastructure")
    message = " | ".join(error for error in dict.fromkeys(errors) if error)
    if "RuntimeCancelled: Runtime command loop is closed" in message:
        log = directory / "runtime.log"
        try:
            with log.open("rb") as stream:
                end = stream.seek(0, 2)
                stream.seek(max(0, end - 128 * 1024))
                recent = stream.read().decode("utf-8", errors="replace")
        except FileNotFoundError:
            return message
        if match := re.search(r"^pyo3_runtime\.PanicException: [^\n]*\bMaxNumStepReached\b[^\n]*",
                              recent, re.MULTILINE):
            return f"{message} | Numerical solver limit: {match.group()}"
        if "ValueError: Pose quaternion must be finite and nonzero." in recent:
            return f"{message} | Numerical pose: Pose quaternion must be finite and nonzero."
    return message


def exam_retry_seeds(seeds, past):
    """Keep one retry budget per unresolved seed, including after a resume."""
    if not seeds:
        return [], {}
    failures = {seed: Counter() for seed in seeds}
    details = {}
    for folder in past:
        saved = checkpoint.read(folder / "attempt-result.json")
        start = checkpoint.read(folder / "attempt-start.json")
        rows = {row["seed"]: row for row in saved["rows"]}
        for seed in start["seeds"]:
            if seed not in failures or rows.get(seed, {}).get("valid"):
                continue
            row = rows.get(seed, {})
            detail = attempt_error({**saved, "rows": [row]}, folder)
            error = detail or row.get("error") or saved.get("error") or "Missing seed result"
            if saved["status"] == "interrupted" or error == "CancelledError":
                continue
            if RESOURCE_FAILURE.search(error):
                details[seed] = {
                    "kind": "resource", "retry": 0, "limit": 0, "exhausted": True, "error": error,
                }
                continue
            kind = retry_kind(error) or "transient"
            failures[seed][kind] += 1
            count, limit = failures[seed][kind], NODE_RETRIES[kind]
            details[seed] = {
                "kind": kind, "retry": min(count, limit), "limit": limit,
                "exhausted": count > limit, "error": error,
            }
    return [seed for seed in seeds if not details.get(seed, {}).get("exhausted")], details


def public_sdk(directory):
    """Expose only the files needed to bootstrap a policy and use its socket."""
    root = Path(__file__).resolve().parents[2]
    package = directory / "plugin/RoboRSIBench"
    for name in PUBLIC_SDK_FILES:
        target = package / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)
    for package_dir in (
        directory / "plugin",
        package,
        package / "core",
        package / "core/interface",
        package / "policy",
    ):
        (package_dir / "__init__.py").touch()
    # The pure CPU solver is part of the policy SDK. Expose just this module.
    solver = Path("tool/planner/curobo_planner/waypoint.py")
    destination = directory / "plugin" / solver
    destination.parent.mkdir(parents=True)
    from importlib.resources import files
    destination.write_bytes(files("plugin.tool.planner.curobo_planner").joinpath("waypoint.py").read_bytes())
    return directory


class ExamManager:
    def __init__(
        self,
        runtime_manager,
        config,
        directory,
        gateway,
        *,
        session_factory=RuntimeSession,
        no_sandbox=False,
        planner_pool=None,
        isolate_node_failures=False,
        runtime_slots_per_gpu=None,
        session_timeout_s=None,
    ):
        self.runtime_manager, self.config = runtime_manager, config
        self.directory, self.gateway = Path(directory).resolve(), gateway
        self.versions = Versions(self.directory / "versions")
        self.session_factory = session_factory
        self.no_sandbox = no_sandbox
        self.planner_pool = planner_pool
        self.isolate_node_failures = isolate_node_failures
        self.runtime_slots_per_gpu = runtime_slots_per_gpu
        self.session_timeout_s = session_timeout_s
        self.environments = {}

    def _with_session_timeout(self, config):
        timeout = self.session_timeout_s
        if timeout is None:
            return config
        updated = {**config, "playground_coding_timeout_s": timeout, "exam_wall_seconds": timeout}
        policy = config.get("policy") or {}
        params = policy.get("params") or {}
        overrides = {
            name: timeout
            for name in ("session_timeout_s", "planner_timeout_s", "coding_timeout_s")
            if name in params
        }
        if overrides:
            updated["policy"] = {**policy, "params": {**params, **overrides}}
        return updated

    def backend(self, name, key, gpu, seeds, directory):
        task = self.config["tasks"][key]["id"]
        effective = runtime_environment(self.environments[key][seed_key(seeds)], gpu)
        atomic_json(directory / "effective-config.json", effective)
        backend = self.session_factory(self.runtime_manager, name, gpu, task)
        if isinstance(backend, RuntimeSession):
            from ..interface.observation import policy_permissions

            backend.policy_permissions = policy_permissions(self.config)
            backend.navigation = "navigation.map" in self.config["tools"]
            backend.planner_preflight = self.config.get("planner_preflight", False)
            if self.planner_pool is not None:
                backend.planner_pool = self.planner_pool.connection(gpu, client_id=name)
            backend.recording = dict(self.config.get("recording", {}))
            backend.variants, backend.directory = self.environments[key], directory
        return backend

    async def preflight(self, targets=None):
        nodes = build_plan(self.config, targets)
        self.environments = {}
        results, checked = {}, {}
        strict = self.config.get("planner_preflight", False)
        gpus = self.config["gpus"] if strict else self.config["gpus"][:1]
        capacity = self.config.get("runtimes_per_gpu", 1) if strict else 1
        gpu_capacity = self.config.get("gpu_runtime_slots", {})
        gpu_slots = {gpu: min(capacity, gpu_capacity.get(gpu, capacity)) for gpu in gpus}
        parallel = sum(gpu_slots.values()) > 1
        reserve = self.config.get("gpu_reserve_mib", 0)

        async def check_runtime(name, key, gpu, seeds, directory, barrier, headroom):
            backend = self.backend(name, key, gpu, seeds, directory)
            try:
                initial = await backend.start(seeds, preflight=not strict)
                if strict:
                    for env, seed in enumerate(seeds):
                        _, images = await backend.observe(env, images=True)
                        if not images:
                            raise RuntimeError(f"No public camera frames for {key}, env {env}")
                        if backend.recording.get("enabled"):
                            row = initial[env]
                            await backend.invoke(env, "datasets.save", force=True, metadata={"rows": [{
                                "world_id": row["world_id"], "env_id": env, "episode_id": 0, "seed": seed,
                                "frame": row["frame"], "simulation_time_s": row["simulation_time_s"],
                                "action_id": None, "used": 0,
                            }]})
                    if await barrier.wait() == 0 and reserve:
                        command = ["nvidia-smi", "-i", gpu, "--query-gpu=memory.free", "--format=csv,noheader,nounits"]
                        free = int(await asyncio.to_thread(subprocess.check_output, command, text=True))
                        headroom[gpu] = free
                        if free < reserve:
                            raise RuntimeError(f"GPU {gpu} has {free} MiB free with all slots loaded, requires {reserve} MiB")
                    await barrier.wait()
            finally:
                await backend.close()

        for name, node in nodes.items():
            key = node["task"]
            entry = self.directory / name
            entry.mkdir()
            seeds = (
                exam_batches(self.config)[0]
                if node["phase"] == "exam"
                else self.config["playground_seeds"][:1]
            )
            identity = (key if strict else name), tuple(seeds)
            if identity in checked:
                result = checked[identity]
            else:
                try:
                    if seed_key(seeds) not in self.environments.get(key, {}):
                        variants = snapshot(self.config, {name: node})
                        self.environments.setdefault(key, {}).update(variants[key])
                    headroom = {}
                    async with asyncio.TaskGroup() as group:
                        for index, (gpu, slots_per_gpu) in enumerate(gpu_slots.items()):
                            barrier = asyncio.Barrier(slots_per_gpu)
                            for slot in range(slots_per_gpu):
                                runtime_name = name
                                runtime_dir = entry
                                if parallel:
                                    suffix = f"-{index}-{slot}"
                                    runtime_name = name[:48-len(suffix)] + suffix
                                    runtime_dir = entry / f"gpu-{index}-slot-{slot}"
                                    runtime_dir.mkdir()
                                group.create_task(check_runtime(runtime_name, key, gpu, seeds, runtime_dir,
                                                                barrier, headroom))
                    result = {"loaded": True, **({"free_gpu_mib": headroom} if headroom else {})}
                except Exception as exc:  # noqa: BLE001 - record each task's load outcome
                    errors = exc.exceptions if isinstance(exc, ExceptionGroup) else (exc,)
                    result = {"loaded": False, "error": " | ".join(str(error) for error in errors)}
                checked[identity] = result
            results[name] = {**result, "task": key, "directory": name, "seeds": seeds}
            atomic_json(entry / "preflight.json", results[name])
            if not result["loaded"] and self.config.get("fail_fast"):
                break
        atomic_json(
            self.directory / "prepared.json",
            {"nodes": nodes, "config": self.config, "environments": self.environments},
        )
        atomic_json(self.directory / "preflight.json", results)
        return results

    @staticmethod
    async def drive(lanes, backend, hz=None):
        while True:
            fault = None
            try:
                await ExamManager._drive(lanes, backend, hz)
            except* RolloutFailure as failures:
                kind = RolloutPhysicsFailure if failures.subgroup(RolloutPhysicsFailure) else RolloutFailure
                fault = kind(failure_message(failures))
            if fault is None:
                return
            async with AsyncExitStack() as barrier:
                for lock in dict.fromkeys(lane.lock for lane in lanes):
                    await barrier.enter_async_context(lock)
                if len(lanes) == 1 and lanes[0].phase == "playground" and lanes[0].state in ("running", "settling"):
                    await lanes[0].recover_playground(fault)
                    hz = getattr(backend, "control_hz", hz)
                    continue
                for lane in lanes:
                    if lane.state != "closed":
                        lane.fail(fault.kind, str(fault))
                    await lane.seal_fault(lane.reason)
                return

    @staticmethod
    async def _drive(lanes, backend, hz=None):
        """Advance the shared World and dispatch queued agent control frames."""
        clock = lanes[0].clock
        due = clock()
        first_env = 0
        locks = tuple(dict.fromkeys(lane.lock for lane in lanes))
        step_with_final = getattr(backend, "step_with_final", None)
        while True:
            idle_submission_step = False
            async with AsyncExitStack() as barrier:
                for lock in locks:
                    await barrier.enter_async_context(lock)
                if (failure := getattr(backend, "runtime_failure", None)) is not None:
                    raise failure
                if (failure := getattr(backend, "physics_failure", None)) is not None:
                    raise RolloutPhysicsFailure(failure)
                for lane in lanes:
                    if lane.observation_error is not None:
                        raise lane.observation_error
                    if (
                        lane.state == "finalizing"
                        and lane.deadline is not None
                        and clock() >= lane.deadline
                    ):
                        lane.auto_frozen = True
                        lane.close(lane.reason)
                    elif (
                        lane.state == "running"
                        and lane.deadline is not None
                        and clock() >= lane.deadline
                    ):
                        await lane.complete_action(interrupted="wall_limit")
                        await lane.limit_reached("wall_limit")
                active = [lane for lane in lanes if lane.state in ("running", "settling")]
                settling = [lane for lane in active if lane.state == "settling"]
                if active:
                    moves = {}
                    for lane in active:
                        if lane.state == "settling":
                            continue
                        action = lane.active_action
                        if action is not None:
                            moves[lane.env] = {
                                "id": action["id"],
                                "groups": action["stream"].frame(action["executed"]),
                                "trace_decode": action["trace_decode"]
                                and (not action["executed"] or action["stream"].length > 1),
                                "velocity_receipt": action["velocity_receipt"],
                            }
                    moves = compatible_moves(moves, first_env)
                    if moves:
                        first_env = next(iter(moves)) + 1
                        for lane in active:
                            if lane.env in moves:
                                lane.active_action["awaiting_ack"] = True
                    idle_submission_step = len(settling) == len(active)
                    try:
                        if settling and step_with_final is not None:
                            update = await step_with_final(moves, tuple(lane.env for lane in settling))
                        else:
                            update = await backend.step(moves)
                    except RolloutFailure:
                        raise
                    except (OSError, EOFError, RuntimeError, MemoryError) as exc:
                        if fault := runtime_failure(exc):
                            raise fault from exc
                        raise
                    async with asyncio.TaskGroup() as completed:
                        for lane in active:
                            action = lane.active_action if lane.env in moves else None
                            completed.create_task(lane.accept_frame(
                                update[lane.env], action, control_tick=not idle_submission_step))
                    for lane in settling:
                        await lane.advance_submission()
                for lane in lanes:
                    if lane.recorded_frames and (lane.state == "closed"
                                                or (lane.phase == "playground" and lane.state == "finalizing")):
                        await lane.seal_recording(lane.reason)
            if all(lane.state == "closed" and not lane.recorded_frames for lane in lanes):
                break
            if hz is not None:
                due = clock() if idle_submission_step else max(due + 1 / hz, clock())
                await asyncio.sleep(max(0, due - clock()))
            elif active:
                await asyncio.sleep(0)
            else:
                # Only finalizers remain. Wake on submission or the next deadline.
                first = min((lane for lane in lanes if lane.state == "finalizing"),
                            key=lambda lane: lane.deadline)
                try:
                    await asyncio.wait_for(first.finished.wait(), max(0, first.deadline - clock()))
                except TimeoutError:
                    pass

    async def execute(
        self, name, node, version, gpu, *, parent=None, directory=None, seeds=None
    ):
        directory = directory or self.directory / name
        directory.mkdir(parents=True)
        config = self.config
        phase = node["phase"]
        continuation_file = self.directory / name / "playground-continuation.json"
        continuation = (
            checkpoint.read(continuation_file)
            if phase == "playground" and continuation_file.is_file()
            else None
        )
        workspace_revision = version
        if continuation:
            workspace_revision = continuation["workspace_version"]
            if (
                continuation["input_version"] != version
                or self.versions.info(workspace_revision)["parent"] != version
                or not 0 <= continuation["used"] < config["playground_steps"]
                or continuation["seed"] not in config["playground_seeds"]
            ):
                raise ValueError(f"Invalid playground continuation for {name}")
            seeds = [continuation["seed"]]
        wall_limits = [config.get("wall_seconds")]
        if phase == "exam":
            wall_limits.append(config.get("exam_wall_seconds"))
        wall_seconds = min(
            (limit for limit in wall_limits if limit is not None and limit > 0),
            default=None,
        )
        seeds = seeds or (
            config["playground_seeds"][:1]
            if phase == "playground"
            else config["exam_seeds"]
        )
        loaded_seeds = seeds
        if phase == "exam":
            if config.get("separate_exam_seeds"):
                if len(seeds) != 1:
                    raise ValueError("Each independent exam launch requires exactly one seed")
            else:
                loaded_seeds = config["exam_seeds"]
        if seed_key(loaded_seeds) not in self.environments.get(node["task"], {}):
            variants = snapshot(config, {name: node})
            self.environments.setdefault(node["task"], {}).update(
                variants[node["task"]]
            )
        attempt_id = uuid.uuid4().hex
        runtime_name = name
        if phase == "exam" and config.get("separate_exam_seeds"):
            runtime_name = f"{name[:36]}-{attempt_id[:10]}"
        atomic_json(
            directory / "attempt-start.json",
            {
                **node,
                "node": name,
                "attempt_id": attempt_id,
                "started_at": time.time(),
                "input_version": version,
                "gpu": gpu,
                "seeds": seeds,
                "loaded_seeds": loaded_seeds,
                "wall_limit_s": wall_seconds,
                **({"continuation": continuation} if continuation else {}),
            },
        )
        lanes = []
        node_started = time.monotonic()
        journal = Journal(directory, full_trace=config.get("full_trace", False))
        backend = None
        try:
            backend = self.backend(runtime_name, node["task"], gpu, loaded_seeds, directory)
            if continuation and isinstance(backend, RuntimeSession):
                backend.generation = continuation["generation"]
            if parent is None or continuation:
                # Direct single-node runs can still start from an archived version ID.
                parent = await asyncio.to_thread(
                    Workspace.create,
                    directory / "input",
                    versions=self.versions,
                    revision=workspace_revision,
                )
            with tempfile.TemporaryDirectory(prefix="exam-sock-") as sockets:
                sdk = public_sdk(Path(sockets) / "sdk")
                async with AsyncExitStack() as stack:
                    stack.push_async_callback(backend.close)
                    initial = await backend.start(loaded_seeds)
                    deadline = time.monotonic() + wall_seconds if wall_seconds is not None else None
                    for env, seed in enumerate(loaded_seeds):
                        if seed not in seeds:
                            continue
                        lane = Exam(
                            config,
                            phase,
                            env,
                            seed,
                            backend,
                            asyncio.Lock(),
                            journal,
                            self.gateway,
                            task=node["task"],
                        )
                        await lane.open_workspace(
                            parent, directory / f"workspace-{env}", workspace_revision,
                            resources=initial[env].pop("task_resources", None),
                        )
                        if continuation:
                            lane.resume_cache = continuation_file.parent.resolve() / ".cache" / f"coding-{env}"
                            lane.resume_threads = dict(continuation.get("coding_threads", {}))
                            lane.used = continuation["used"]
                            lane.generation = continuation["generation"]
                            lane.attempts = list(continuation["attempts"])
                            lane.max_score = continuation.get("max_score")
                            lane.random = random.Random(continuation["original_seed"])
                            for scene in lane.attempts:
                                if scene["seed_mode"] == "random":
                                    lane.random.choice([seed for seed in config["playground_seeds"] if seed != scene["seed"]])
                            lane._meter_episode = (lane.seed, lane.generation)
                            journal.emit("playground.continued", env=env, generation=lane.generation,
                                         seed=lane.seed, used=lane.used, previous=continuation["attempt_directory"])
                        lane.scope = f"{name}-{attempt_id}"
                        lane.feedback = initial[env]
                        lane.update_policy_access()
                        lane.has_simulation_clock = "simulation_time_s" in initial[env]
                        lane.state = "running"
                        lane.deadline = deadline
                        lane.wall_limit_s = wall_seconds
                        lanes.append(lane)
                        await lane.prepare_task_inputs()
                        await lane.record_frame(lane.feedback, None)
                        await lane.start_policy(
                            stack, sockets, sdk, gpu,
                            no_sandbox=self.no_sandbox,
                        )

                    async def ready(lane):
                        try:
                            await asyncio.wait_for(lane.connected.wait(), 60)
                        except TimeoutError:
                            lane.fail("unknown", "Runner startup handshake timed out")

                    try:
                        await asyncio.gather(*(ready(lane) for lane in lanes))
                        await self.drive(lanes, backend, getattr(backend, "control_hz", config.get("tick_hz")))
                        await asyncio.gather(
                            *(asyncio.shield(lane.worker.reaper) for lane in lanes)
                        )
                    except BaseException as exc:
                        # Attribute the shared host fault before worker teardown can generate EOF/exit events.
                        for lane in lanes:
                            lane.fail("infrastructure", failure_message(exc))
                        for lane in lanes:
                            if lane.recorded_frames:
                                try:
                                    await asyncio.wait_for(lane.seal_recording(lane.reason), timeout=30)
                                except Exception as recording_error:
                                    journal.emit("recording.seal_failed", env=lane.env, error=failure_message(recording_error))
                        raise
            rows = [lane.result() for lane in lanes]
            result = dict(
                **node,
                input_version=version,
                rows=rows,
                tools=dict(journal.calls),
                workspaces=[
                    str(lane.workspace.directory.relative_to(self.directory))
                    for lane in lanes
                ],
            )
            invalid = [row for row in rows if not row["valid"]]
            result["status"] = "completed"
            if invalid:
                if phase == "exam":
                    result["status"] = "pending_retest"
                else:
                    result["status"] = (
                        "policy_failed"
                        if invalid[0]["failure_kind"] == "policy"
                        else "infrastructure_failed"
                    )
            if phase == "playground" and not invalid:
                result["version"] = await lanes[0].freeze(node["task"], learning_parent=version)
                journal.emit(
                    "version.frozen",
                    version=result["version"],
                    input_version=version,
                    task=node["task"],
                    auto_frozen=lanes[0].auto_frozen,
                )
            result["node_wall_s"] = time.monotonic() - node_started
            journal.close()
            atomic_json(directory / "attempt-result.json", result)
            atomic_json(directory / "result.json", result)
            return result
        except (Exception, asyncio.CancelledError) as exc:
            failure = failure_message(exc)
            for lane in lanes:
                lane.fail("infrastructure", failure)
            journal.emit("node.failed", error=failure)
            failed = dict(
                **node,
                input_version=version,
                rows=[l.result() for l in lanes],
                tools=dict(journal.calls),
                error=failure,
                status="infrastructure_failed",
                node_wall_s=time.monotonic() - node_started,
            )
            journal.close()
            atomic_json(directory / "attempt-result.json", failed)
            atomic_json(directory / "result.json", failed)
            raise
        finally:
            journal.close()
            if isinstance(backend, RuntimeSession):
                source = Path(backend.manager.directory) / f"{runtime_name}.log"
                if source.is_file():
                    shutil.copyfile(source, directory / "runtime.log")

    async def reuse_playground(self, key, node, parent, baseline):
        source = Path(node["playground_checkpoint"])
        source_plan = checkpoint.read(source.parent / "plan.json")
        source_node = source_plan["nodes"].get(source.name, {})
        if (source_plan["baseline"] != baseline or source_node.get("task") != node["task"]
                or source_node.get("phase") != "playground" or source_node.get("source") != "baseline"):
            raise ValueError(f"{source} is not an independent checkpoint source for {node['task']}")
        root = self.directory / key
        marker = root / "complete.json"
        if marker.exists():
            result = checkpoint.read(marker)
            if result["input_version"] != parent:
                raise ValueError(f"Imported checkpoint parent changed for {key}")
            return result
        source_marker = source / "complete.json"
        source_status = source.parent.parent / "status.json"
        while not source_marker.is_file():
            if source_status.is_file() and checkpoint.read(source_status).get("stage") in {
                "failed", "interrupted", "completed", "completed_with_failures"
            } and not source_marker.is_file():
                raise RuntimeError(f"Playground source ended without a completed checkpoint: {source}")
            await asyncio.sleep(5)
        saved = checkpoint.read(source_marker)
        if saved["status"] != "completed" or saved["input_version"] != parent:
            raise ValueError(f"Invalid playground checkpoint at {source_marker}")
        donor = Versions(source.parent / "versions")
        revision = await asyncio.to_thread(
            self.versions.import_playground, parent, donor, saved["version"], node["task"]
        )
        workspace = root / "workspace-0"
        if workspace.is_dir() and Workspace.open(workspace).head != revision:
            # Preserve a stopped attempt's working tree alongside the imported result.
            workspace = root / "workspace-imported"
        if workspace.is_dir():
            if Workspace.open(workspace).head != revision:
                raise ValueError(f"Imported workspace version changed for {key}")
        else:
            await asyncio.to_thread(Workspace.create, workspace, versions=self.versions, revision=revision)
        result = {**node, "status": "completed", "input_version": parent, "version": revision,
                  "workspaces": [str(workspace.relative_to(self.directory))], "rows": saved["rows"],
                  "scoring": saved.get("scoring"), "source_version": saved["version"]}
        atomic_json(root / "result.json", result)
        atomic_json(marker, result)
        return result

    async def run(
        self, policy_directory=None, targets=None, *, resume=False, prepared=None
    ):
        with (self.directory / "campaign.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return await self._run(policy_directory, targets, resume, prepared)

    async def _run(self, policy_directory, targets, resume, prepared):
        path = self.directory / "plan.json"
        sandbox_mode = "none" if self.no_sandbox else "landlock"
        if resume:
            saved = checkpoint.read(path)
            if saved.get("policy_chroot"):
                raise ValueError("This campaign used the removed chroot mode; start a new campaign")
            saved_mode = saved.get(
                "sandbox_mode", "none" if saved.get("trusted_local_policy") else "landlock"
            )
            if saved_mode != sandbox_mode:
                raise ValueError("Resume requires the original --no-sandbox setting")
            if "baseline" not in saved or "environments" not in saved:
                raise ValueError(
                    "This campaign predates resumable configuration snapshots"
                )
            self.environments = saved["environments"]
            self.config, plan, baseline = (
                self._with_session_timeout(saved["config"]),
                saved["nodes"],
                saved["baseline"],
            )
        else:
            if path.exists():
                raise FileExistsError("Campaign already exists; use resume")
            if prepared is not None:
                self.config, plan, self.environments = (
                    prepared["config"],
                    prepared["nodes"],
                    prepared["environments"],
                )
            else:
                plan = build_plan(self.config, targets)
                self.environments = snapshot(self.config, plan)
            if policy_directory is None:
                configured_policy = (self.config.get("policy") or {}).get("path")
                if not configured_policy:
                    raise ValueError(
                        "Specify policy_directory or configure policy.path in config"
                    )
                policy_directory = Path(configured_policy)
            baseline = await asyncio.to_thread(self.versions.create_empty, policy_directory)
            self.config = self._with_session_timeout(self.config)
            atomic_json(
                path,
                {
                    "config": self.config,
                    "nodes": plan,
                    "baseline": baseline,
                    "policy_revision": self.versions.info(baseline)["policy_revision"],
                    "environments": self.environments,
                    "sandbox_mode": sandbox_mode,
                },
            )
        if resume:
            policy = await asyncio.to_thread(self.versions.policy_code, baseline)
            if policy is None or saved.get("policy_revision", policy.name) != policy.name:
                raise ValueError("Resume requires the original split policy snapshot")
        root = self.directory / "workspace"
        self.workspace = (
            Workspace.open(root)
            if root.exists()
            else Workspace.create(root, versions=self.versions, revision=baseline)
        )
        if self.workspace.head != baseline:
            raise ValueError("Campaign baseline does not match the saved plan")
        if resume and self.config != saved["config"]:
            atomic_json(path, {**saved, "config": self.config})
        branches = {"baseline": (self.workspace, self.workspace.head)}
        reports = {}
        dependencies = {key: node["depends_on"] for key, node in plan.items()}
        priority = {}
        if self.config.get("playground_roots_first"):
            weights = {key: self.config[f"{node['phase']}_steps"] for key, node in plan.items()}
            priority = weights.copy()
            for key in reversed(tuple(TopologicalSorter(dependencies).static_order())):
                for parent in dependencies[key]:
                    priority[parent] = max(priority[parent], weights[parent] + priority[key])
        graph = TopologicalSorter(dependencies)
        graph.prepare()
        capacity = self.runtime_slots_per_gpu or self.config.get("runtimes_per_gpu", 1)
        gpu_capacity = self.config.get("gpu_runtime_slots", {})
        slots = [gpu for index in range(capacity) for gpu in self.config["gpus"]
                 if index < gpu_capacity.get(gpu, capacity)]
        ready, running = [], {}
        complete = settled = False
        unavailable = set()
        failures = []
        workflow = self.directory.parent.parent if self.directory.name == "campaign" else self.directory.parent
        workflow_holds = workflow / "operator-task-holds.json"
        migration_file = self.directory / "backend-migration.json"
        migration = checkpoint.read(migration_file) if migration_file.is_file() else {}
        managed_holds = {"backend-drain", *migration.get("managed_holds", [])} if migration else set()

        def task_holds():
            holds = checkpoint.read(workflow_holds) if workflow_holds.is_file() else {}
            return {task: hold for task, hold in holds.items() if hold.get("gate") not in managed_holds}

        async def run_node(key, node, parent, revision, gpu, sources):
            if sources:
                revision = await asyncio.to_thread(
                    self.versions.compose_experience, revision, sources
                )
                parent = None
            root = self.directory / key
            marker = root / "complete.json"
            all_seeds = self.config["exam_seeds"]
            if (
                node.get("parallel_checkpoint")
                and not marker.exists()
                and not checkpoint.attempts(root)
                and not (root / "playground-continuation.json").is_file()
            ):
                source = Path(node["parallel_checkpoint"]).resolve()
                while not await asyncio.to_thread(
                    checkpoint.join_parallel, source, root, self.versions.root, node, revision
                ):
                    await asyncio.sleep(5)
            if marker.exists():
                result = checkpoint.read(marker)
                if result["input_version"] != revision:
                    raise ValueError(f"Checkpoint parent mismatch: {key}")
                if node["phase"] == "playground":
                    record = self.versions.info(result["version"])
                    if record["parent"] != revision:
                        raise ValueError(f"Checkpoint version mismatch: {key}")
                return result
            seeds = self.config["playground_seeds"][:1]
            past = checkpoint.attempts(root)
            for previous in past:
                if not (previous / "attempt-result.json").exists():
                    checkpoint.seal_interrupted(previous, all_seeds)
            if past and node["phase"] == "playground":
                last = checkpoint.read(past[-1] / "attempt-result.json")
                if last["input_version"] != revision:
                    raise ValueError(f"Playground input revision changed: {key}")
                if (
                    last["status"] == "completed"
                    and self.versions.info(last["version"])["parent"] == revision
                ):
                    return checkpoint.publish(self.directory, key, last, all_seeds)
            if node["phase"] == "exam":
                seeds = [
                    r["seed"]
                    for r in checkpoint.exam_rows(
                        self.directory, root, all_seeds, revision
                    )
                    if not r["valid"]
                ]
                seeds, retries = exam_retry_seeds(seeds, past)
                if retries:
                    latest = next(reversed(retries.values()))
                    atomic_json(root / "node-retry.json", {
                        **latest, "exhausted": not seeds, "seeds": retries,
                    })
                    if any(retries.get(seed, {}).get("kind") == "transient" for seed in seeds):
                        await asyncio.sleep(5)
                    stop = root / "operator-stop.json"
                    if (stop.is_file() and checkpoint.read(stop).get("hold")) or node["task"] in task_holds():
                        seeds = []
                if not seeds:
                    return checkpoint.publish(
                        self.directory,
                        key,
                        checkpoint.read(past[-1] / "attempt-result.json"),
                        all_seeds,
                    )
            batches = exam_batches(self.config, seeds) if node["phase"] == "exam" else [seeds]
            if len(batches) > 1 and slots:
                root.mkdir(exist_ok=True)
                first = checkpoint.next_attempt(root)
                pending_batches = iter(
                    (batch, first.with_name(str(index)))
                    for index, batch in enumerate(batches, int(first.name))
                )
                extra_gpus = [slots.pop(0) for _ in range(min(len(slots), len(batches) - 1))]
                errors = []

                async def run_batches(assigned_gpu):
                    for batch, folder in pending_batches:
                        try:
                            await self.execute(
                                key, node, revision, assigned_gpu, parent=parent, directory=folder, seeds=batch
                            )
                        except Exception as exc:
                            errors.append(exc)

                try:
                    async with asyncio.TaskGroup() as workers:
                        for assigned_gpu in (gpu, *extra_gpus):
                            workers.create_task(run_batches(assigned_gpu))
                finally:
                    slots.extend(extra_gpus)
                    results = [folder / "attempt-result.json" for folder in checkpoint.attempts(root)
                               if (folder / "attempt-result.json").is_file()]
                    if results:
                        published = checkpoint.publish(self.directory, key, checkpoint.read(results[-1]), all_seeds)
                if not results and not errors:
                    raise RuntimeError("Independent exam batches did not save results")
                if errors and (not results or published["status"] != "completed"):
                    raise errors[0]
                return published
            for batch in batches:
                folder = checkpoint.next_attempt(root)
                try:
                    raw = await self.execute(
                        key, node, revision, gpu, parent=parent, directory=folder, seeds=batch
                    )
                except (Exception, asyncio.CancelledError) as exc:
                    path = folder / "attempt-result.json"
                    if path.exists():
                        published = checkpoint.publish(
                            self.directory, key, checkpoint.read(path), all_seeds
                        )
                        if published["status"] == "completed" and not isinstance(exc, asyncio.CancelledError):
                            return published
                    raise
                published = checkpoint.publish(self.directory, key, raw, all_seeds)
            return published

        async def scheduled(key, node, parent, revision, gpu, sources):
            root = self.directory / key
            stop = root / "operator-stop.json"
            if stop.is_file() and (request := checkpoint.read(stop)).get("hold") is True:
                return {**node, "status": "operator_hold", "rows": [], "error": request.get("reason")}
            if node["phase"] == "exam":
                while True:
                    count = len(checkpoint.finished_attempts(root))
                    try:
                        result = await run_node(key, node, parent, revision, gpu, sources)
                    except Exception:
                        report = root / "result.json"
                        if len(checkpoint.finished_attempts(root)) <= count or not report.exists():
                            raise
                        result = checkpoint.read(report)
                    if result["status"] == "completed" or len(checkpoint.finished_attempts(root)) <= count:
                        return result
                    if (stop.is_file() and checkpoint.read(stop).get("hold")) or node["task"] in task_holds():
                        return result
            if not self.isolate_node_failures:
                return await run_node(key, node, parent, revision, gpu, sources)
            retry_file = root / "node-retry.json"
            while True:
                history = [attempt_error(checkpoint.read(path / "attempt-result.json"), path)
                           for path in checkpoint.attempts(root)
                           if (path / "attempt-result.json").is_file()]
                latest = history[-1] if history else ""
                kind = retry_kind(latest)
                if kind is not None:
                    failures = sum(retry_kind(error) == kind for error in history)
                    exhausted = failures > NODE_RETRIES[kind]
                    atomic_json(retry_file, {"kind": kind, "retry": min(failures, NODE_RETRIES[kind]),
                                             "limit": NODE_RETRIES[kind], "exhausted": exhausted, "error": latest})
                    if exhausted:
                        return checkpoint.read(root / "result.json")
                    if kind == "transient":
                        await asyncio.sleep(5)
                try:
                    result = await run_node(key, node, parent, revision, gpu, sources)
                except Exception:
                    result_path = root / "result.json"
                    finished = checkpoint.attempts(root)
                    if not result_path.exists() or len(finished) <= len(history):
                        raise
                    last = finished[-1]
                    last_result = last / "attempt-result.json"
                    if not last_result.exists() or not retry_kind(attempt_error(checkpoint.read(last_result), last)):
                        raise
                    result = checkpoint.read(result_path)
                finished = checkpoint.attempts(root)
                if result["status"] == "completed" or len(finished) <= len(history):
                    return result
                last_attempt = finished[-1] / "attempt-result.json"
                if not last_attempt.exists() or not retry_kind(attempt_error(checkpoint.read(last_attempt), finished[-1])):
                    return result

        try:
            while graph.is_active():
                if self.planner_pool is not None and self.config.get("fail_fast") and not self.isolate_node_failures:
                    await asyncio.to_thread(self.planner_pool.verify_running)
                ready.extend(graph.get_ready())
                if priority:
                    ready.sort(key=priority.__getitem__, reverse=True)
                held_tasks = task_holds()
                for key in tuple(ready):
                    node = plan[key]
                    hold = held_tasks.get(node["task"])
                    blocked = sorted(unavailable.intersection(node["depends_on"]))
                    if not slots and not hold and not blocked and not node.get("playground_checkpoint"):
                        continue
                    ready.remove(key)
                    if hold or blocked:
                        if hold:
                            reports[key] = dict(**node, status="operator_hold", error=hold["reason"], rows=[])
                        else:
                            reports[key] = dict(**node, status="blocked", blocked_by=blocked, rows=[])
                        (self.directory / key).mkdir(exist_ok=True)
                        result_path = self.directory / key / "result.json"
                        if not hold or not result_path.exists():
                            atomic_json(result_path, reports[key])
                        unavailable.add(key)
                        graph.done(key)
                        continue
                    parent, revision = branches[node["source"]]
                    if node.get("playground_checkpoint"):
                        future = asyncio.create_task(self.reuse_playground(key, node, revision, baseline))
                        running[future] = key, None
                        continue
                    gpu = max(slots, key=slots.count)
                    slots.remove(gpu)
                    sources = {
                        task: branches[donor][1]
                        for task, donor in node.get("experience_sources", {}).items()
                    }
                    future = asyncio.create_task(
                        scheduled(key, node, parent, revision, gpu, sources)
                    )
                    running[future] = key, gpu
                if not running:
                    continue
                done, _ = await asyncio.wait(
                    running, return_when=asyncio.FIRST_COMPLETED,
                    timeout=5 if self.planner_pool is not None and self.config.get("fail_fast") else None,
                )
                for future in done:
                    key, gpu = running.pop(future)
                    try:
                        result = future.result()
                    except Exception as exc:  # noqa: BLE001 - finish independent DAG branches
                        failures.append(exc)
                        unavailable.add(key)
                        path = self.directory / key / "result.json"
                        result = (
                            json.loads(path.read_text())
                            if path.exists()
                            else dict(
                                **plan[key],
                                status="infrastructure_failed",
                                error=str(exc),
                                rows=[],
                            )
                        )
                    if result["status"] != "completed":
                        unavailable.add(key)
                    reports[key] = result
                    if "version" in result:
                        workspace = Workspace.open(
                            self.directory / result["workspaces"][0]
                        )
                        branches[key] = workspace, result["version"]
                    if gpu is not None:
                        slots.append(gpu)
                    graph.done(key)
                if unavailable and self.config.get("fail_fast") and not self.isolate_node_failures:
                    if failures:
                        raise failures[0]
                    raise RuntimeError(f"Experiment stopped after incomplete nodes: {', '.join(sorted(unavailable))}")
            settled = True
            complete = not unavailable
            if failures and not self.isolate_node_failures:
                raise failures[0]
            return reports
        finally:
            for future in running:
                future.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            if not complete:
                # Include sibling nodes that completed or were cancelled while another failed.
                for key in plan.keys() - reports.keys():
                    path = self.directory / key / "result.json"
                    if path.exists():
                        reports[key] = json.loads(path.read_text())
            for key, node in plan.items():
                result = reports.setdefault(
                    key, {**node, "status": "interrupted", "rows": []}
                )
                if node["phase"] == "playground":
                    if not result["rows"]:
                        result["rows"] = [checkpoint.pending(
                            self.config["playground_seeds"][0], result.get("error", result["status"])
                        )]
                    result["scoring"] = checkpoint.score_with_points(checkpoint.playground_rows(result["rows"]))
                elif "scoring" not in result:
                    result["rows"] = [
                        checkpoint.pending(seed, result.get("error", result["status"]))
                        for seed in self.config["exam_seeds"]
                    ]
                    result["scoring"] = checkpoint.score(result["rows"])
            atomic_json(
                self.directory / "report.json",
                {
                    "nodes": reports,
                    "completed": complete,
                    "settled": settled,
                    "sandbox_mode": sandbox_mode,
                    **checkpoint.campaign_scoring(reports),
                },
            )
            raw = {
                str(p.relative_to(self.directory)): {
                    **checkpoint.read(p / "attempt-result.json"),
                    "node_id": key,
                }
                for key in plan
                for p in checkpoint.attempts(self.directory / key)
                if (p / "attempt-result.json").exists()
            }
            records = (
                self.gateway.records() if hasattr(self.gateway, "records") else None
            )
            write_model_calls(self.directory, raw, records or [])
            atomic_json(
                self.directory / "model-usage.json", campaign_usage(records, raw)
            )
