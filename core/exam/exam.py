"""Policy, workspace and step receipts for one scored environment."""

import asyncio
import base64
import hashlib
import inspect
import json
import math
import os
import random
import time
import uuid
from collections import deque
from pathlib import Path

from roboevolve.configs.task_runtime import task_runtime_profile
from roboevolve.utils.routing import PathRouter

from ..config import DEFAULT_PRACTICE_CODING_TIMEOUT_S, NAVIGATION_TOOLS
from ..prompts import compose_platform, compose_prompts
from ..interface.action import ActionStream, requested_steps
from ..navigation import velocity_action
from ..interface.model import CodexGateway
from ..interface.physics_failure import RolloutFailure, RolloutPhysicsFailure
from ..interface.observation import (
    EXAM_KEYS,
    ObservationFieldUnavailable,
    ObservationFrameExpired,
    assemble_observation,
    compact_observation_spec,
    filter_observation,
    native_read_request,
    normalize_observation_spec,
    policy_permissions,
    restrict_access,
    task_readings,
    observation_spec_from_public,
    project_key,
    read_selection,
    rollout_selection,
    select_items,
)
from ..interface.wire import public_receipt, receive, send, write_frame
from ..logger.attempts import PolicyAttempts
from ..workspace.resources import resolve_resource_instruction, resource_hint, resource_paths
from ..workspace.versions import atomic_json
from .worker import PolicyWorker

LIMIT_MESSAGE = "Action 步数已达上限，请迅速整理最终代码，并调用 finish"
HEARTBEAT_INTERVAL_S = 30
ACTION_TOOLS = ("action", "navigation.velocity")


class RequestRejected(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class NonFiniteObservation(RolloutPhysicsFailure):
    """A live JSON observation contains NaN or infinity."""


def _finite_observation(value):
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_finite_observation(nested) for nested in value.values())
    if isinstance(value, (list, tuple)):
        return all(_finite_observation(nested) for nested in value)
    return True


class Exam:
    def __init__(
        self,
        config,
        phase,
        env,
        seed,
        backend,
        lock,
        journal,
        model,
        clock=time.monotonic,
        *,
        task=None,
    ):
        self.config, self.phase, self.env, self.seed = config, phase, env, seed
        self.task = task
        self.backend, self.lock, self.journal, self.model = (
            backend,
            lock,
            journal,
            model,
        )
        self.public_robot = "robot"
        self.policy_available_keys = frozenset()
        self.effective_observation_spec = {"fields": [], "cameras": {}}
        self.update_policy_access()
        self.observation_negotiated = False
        self._observation_locked = False
        self._backend_accepts_spec = self._probe_backend_observe_spec()
        self.clock = clock
        self.started = clock()
        self.closed_at = None
        self.simulation_s = self.action_simulation_s = 0.0
        self.has_simulation_clock = False
        self.limit = config[f"{phase}_steps"]
        self.state = "opening"
        self.used = self.generation = 0
        self.random = random.Random(seed)
        self.feedback = {"score": 0, "success": False}
        self.max_score = None
        self.peak = self.auto_reset = None
        self.fault_handled = asyncio.Event()
        self.task_resources = None
        self.reference_images = ()
        self.actions = deque()
        self.submission = None
        self.recorded_frames = self.episode_ticks = 0
        self.recordings = []
        self.attempts = []
        self.declaration = None
        self.declaration_source = None
        self.policy_events = {"program": 0, "verification": 0}
        self.model_usage = []
        self.external = PolicyAttempts()
        self.model_requests = {}
        self.coding_sessions = {}
        self.limit_ref = None
        self.observation_error = None
        self._meter_episode = (seed, 0)
        self.prompt_generation = None
        self.attempt_prompts = {}
        self.writer = self.terminal_frame = self.deadline = None
        self.wall_limit_s = None
        self.scope = "exam"
        self.receipts = {}
        self.inflight = {}
        self.tasks = set()
        self.finished = asyncio.Event()
        self.connected = asyncio.Event()
        self.error = self.reason = self.failure_kind = None
        self.auto_frozen = False
        self.worker = self.connection_task = None
        self.router = PathRouter()
        self.router.register("request.status", self._request_status)
        self.router.register("action", self.step, needs_id=True)
        self.router.register("observation.read", self._read_observation)
        self.router.register("task.info", self._task_info)
        self.router.register("resource.images", self._read_reference_images)
        self.router.register("observe", self._observe)
        self.router.register("observe.configure", self._configure_observation)
        self.router.register("navigation.map", self._navigation_map)
        self.router.register("navigation.velocity", self.step, needs_id=True, velocity=True)
        self.router.register("robot.plan_ee", self._plan_ee)
        self.router.register("robot.kinematics", self._kinematics)
        self.router.register("policy.record", self._record_policy, needs_id=True)
        self.router.register("model.open", self._open_model)
        self.router.register("model.call", self._call_model, needs_id=True, attachments=True)
        self.router.register("model.coding", self._coding_model, needs_id=True, attachments=True)
        self.router.register("model.responses", self._responses_model, needs_id=True, attachments=True)
        self.router.register("model.begin", self._meter_model, tool="model.begin", needs_id=True)
        self.router.register("model.report", self._meter_model, tool="model.report", needs_id=True)
        self.router.register("done", self._settle, tool="done")
        self.router.register("give_up", self._settle, tool="give_up")
        self.router.register("reset", self._settle, tool="reset")
        self.router.register("finish", self._finish)

    async def open_workspace(self, parent, directory, revision, *, resources=None):
        try:
            self.workspace = await asyncio.to_thread(parent.fork, directory, revision)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Opening workspace for {self.task}: {exc}") from exc
        self.task_resources = resources
        self.input_version = revision
        return self.workspace

    def public_task_info(self):
        task_id = self.config.get("tasks", {}).get(self.task, {}).get("id")
        scene = task_runtime_profile(task_id) if task_id else None
        return {
            "instruction": self._instruction_with_resources(self.feedback.get("instruction", "")),
            "resources": resource_paths(self.task, self.task_resources),
            "policy_available_keys": sorted(self.policy_available_keys),
            **({"auto_reset": self.auto_reset} if self.auto_reset else {}),
            **({"scene": scene} if scene else {}),
        }

    async def prepare_task_inputs(self):
        """Publish only this attempt's granted facts, before startup or the reset receipt."""
        grant = self.effective_observation_spec
        # Calibration is captured once for the initial frame. No image data or
        # private check information goes into the rendering context.
        spec = {
            "fields": ["description"] if "description" in grant["fields"] else [],
            "cameras": {name: {"calibration": True} for name, camera in grant["cameras"].items()
                        if camera.get("calibration")},
        }
        raw, _ = await self._backend_observe(images=False, spec=spec, initial=True)
        info = self.public_task_info()
        observation = {"robot_name": self.public_robot, **raw, "phase": self.phase, "step_budget": self.budget}
        documents = compose_platform(
            config=self.config, task=self.task, info=info, observation=observation, grant=grant,
            task_keys=task_readings(self.policy_available_keys, grant["cameras"]),
        )
        context = compose_prompts(self.config, self.phase, info["instruction"], task=self.task, platform=documents)
        if "scene" in info:
            context["scene"] = info["scene"]
        self.reference_images = await asyncio.to_thread(
            self.workspace.publish_task_inputs, documents, self.task_resources,
        )
        self.attempt_prompts[self.generation] = context

    def _frame_prompts(self, header):
        if header["generation"] in self.attempt_prompts:
            return self.attempt_prompts[header["generation"]]
        # Embedded sessions and frame references from older journals.
        return compose_prompts(self.config, header["phase"], header["instruction"], task=self.task)

    async def start_policy(self, stack, sockets, sdk, gpu, *, no_sandbox=False):
        """Own this env's socket, diagnostics and policy process lifetime."""
        env = self.env
        self.coding_directory = Path(sockets) / f"coding-{env}"
        self.coding_directory.mkdir(mode=0o700)
        policy_section = self.config.get("policy") or {}
        policy_runtime_cfg = {
            key: policy_section[key]
            for key in ("observation", "rollout_observation", "params")
            if key in policy_section and policy_section[key] is not None
        }
        if self.config.get("workspace_experience"):
            policy_runtime_cfg["inherited_experience"] = self.workspace.versions.workspace_experience_files(
                self.input_version
            )
        if self.phase == "practice" and self.deadline is not None:
            policy_runtime_cfg["practice_deadline_monotonic"] = (
                time.monotonic() + max(0.0, self.deadline - self.clock())
            )
        path = str(Path(sockets) / f"{env}.sock")
        server = await asyncio.start_unix_server(self.serve, path=path)
        await stack.enter_async_context(server)
        # Give the worker its own scratch area and session socket.
        scratch = self.policy_scratch = Path(sockets) / f"scratch-{env}"
        scratch.mkdir(mode=0o700)
        self.policy_initial_seed = self.seed
        self.policy_session_id = uuid.uuid4().hex
        policy_cfg_env = {}
        if policy_runtime_cfg:
            policy_cfg_path = scratch / "policy-config.json"
            policy_cfg_path.write_text(
                json.dumps(policy_runtime_cfg, ensure_ascii=False),
                encoding="utf-8",
            )
            policy_cfg_path.chmod(0o600)
            policy_cfg_env["ROBORSIBENCH_POLICY_CONFIG"] = str(
                policy_cfg_path
            )
        extra_read_paths = []
        extra_env = {}
        broad_roots = {"/", "/home", "/etc", "/root", "/var", "/tmp", str(Path.home()), str(Path.home().resolve())}
        for raw_path in policy_section.get("read_paths", ()):
            p = Path(raw_path).expanduser().resolve()
            if str(p) not in broad_roots and p.exists():
                extra_read_paths.append(str(p))
        for env_key in policy_section.get("read_path_envs", ()):
            raw_val = os.environ.get(env_key)
            if not raw_val:
                continue
            extra_env[env_key] = raw_val
            p = Path(raw_val).expanduser()
            if p.exists():
                resolved = p.resolve()
                candidates = [p.absolute(), resolved]
                if p.is_file() and p.parent.name == "bin":
                    candidates.extend((p.parent.parent.absolute(), resolved.parent.parent))
                for cand in candidates:
                    if str(cand) not in broad_roots and cand.exists():
                        extra_read_paths.append(str(cand))
        child_env = {
            "PATH": os.defpath,
            "PYTHONPATH": str(sdk),
            "ROBORSIBENCH_SOCKET": path,
            "ROBORSIBENCH_HOST_PID": str(os.getpid()),
            "ROBORSIBENCH_SESSION_ID": self.policy_session_id,
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
            "ROBORSIBENCH_SCRATCH": str(scratch),
            **policy_cfg_env,
            **extra_env,
            **{
                key: os.environ[key]
                for key in self.config.get("model_env", [])
                if key in os.environ
            },
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
        }
        if extra_read_paths:
            child_env["ROBORSIBENCH_RUNTIME_READ_PATHS"] = json.dumps(sorted(set(extra_read_paths)))
        if not no_sandbox and gpu is not None and gpu != "":
            child_env["CUDA_VISIBLE_DEVICES"] = str(gpu)
        output = stack.enter_context(
            (self.journal.directory / f"agent-{env}.log").open("xb")
        )
        worker = self.worker = PolicyWorker(self, child_env, output, no_sandbox=no_sandbox)
        stack.push_async_callback(worker.close)
        await worker.start()

    async def freeze(self, task, *, learning_parent=None):
        reason = "auto_frozen" if self.auto_frozen else "finish"
        if self.failure_kind in ("physics", "runtime"):
            reason = self.reason
        return await asyncio.to_thread(
            self.workspace.commit,
            f"练习 {task}",
            task=task,
            reason=reason,
            learning_parent=learning_parent or self.input_version,
            experience_only=self.config.get("experience_only", False),
            workspace_experience=self.config.get("workspace_experience", False),
            compose_experience=self.config.get("compose_experience", False),
        )

    @property
    def budget(self):
        return {
            "limit": self.limit,
            "used": self.used,
            "remaining": self.limit - self.used,
        }

    @property
    def active_action(self):
        return self.actions[0] if self.actions else None

    def admit_next_action(self):
        action = self.actions[0]
        budget = self.budget
        admitted = min(action["stream"].steps, budget["remaining"])
        action.update(admitted=admitted, remaining=admitted, budget_before=budget,
                      start_frame=self.feedback.get("frame", 0))

    @property
    def limit_message(self):
        if self.phase == "practice":
            return LIMIT_MESSAGE
        if self.state in ("running", "finalizing"):
            return "当前考试 seed 的 Action 步数已达上限，请复核末帧并调用 done 或 give_up"
        return "当前考试 seed 的 Action 步数已达上限，已自动收卷"

    def finalizes_at(self, reason):
        return self.phase == "practice" or reason == "step_limit"

    def exam_metadata(self, state=None):
        state = state or self.state
        final_tools = ("finish", "navigation.map") if self.phase == "practice" else ("done", "give_up")
        return {
            "phase": self.phase,
            **({"seed": self.seed} if self.phase == "practice" else {}),
            "generation": self.generation,
            "step_budget": self.budget,
            "tools": [t for t in self.config["tools"]
                      if (state == "running" or (state == "finalizing" and t in final_tools))
                      and (t not in NAVIGATION_TOOLS or self.navigation_available(t))
                      and (self.phase == "practice" or t not in ("reset", "finish"))],
        }

    def _probe_backend_observe_spec(self):
        observe = getattr(self.backend, "observe", None)
        if observe is None:
            return False
        try:
            params = inspect.signature(observe).parameters
        except (TypeError, ValueError):
            return False
        return "spec" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

    async def _backend_observe(self, *, images=True, spec=None, initial=False):
        target_spec = self.effective_observation_spec if spec is None else spec
        if self._backend_accepts_spec and target_spec is not None:
            raw, media = await self.backend.observe(
                self.env, images=images, spec=target_spec
            )
        else:
            raw, media = await self.backend.observe(self.env, images=images)
        raw = {k: v for k, v in raw.items() if k not in EXAM_KEYS - {"frame", "simulation_time_s", "instruction"}}
        # Keep the assignment supplied by start/reset when sampling the initial
        # calibration. Subsequent live observations can update the instruction.
        if "instruction" in raw and (not initial or "instruction" not in self.feedback):
            self.feedback["instruction"] = raw["instruction"]
        if target_spec is not None:
            raw, media = filter_observation(raw, media, target_spec, images=images)
        return raw, media

    def frame_header(self, state=None):
        raw = {k: self.feedback[k] for k in ("frame", "simulation_time_s", "instruction") if k in self.feedback}
        raw.setdefault("simulation_time_s", None)
        raw.setdefault("frame", 0)
        raw["instruction"] = self._instruction_with_resources(raw.get("instruction", ""), include_hint=True)
        return {**raw, **self.exam_metadata(state)}

    def _instruction_with_resources(self, instruction, *, include_hint=False):
        resolved = resolve_resource_instruction(self.task, self.task_resources, instruction)
        if include_hint:
            resolved += resource_hint(self.task, self.task_resources, resolved)
        return resolved

    def update_policy_access(self):
        access = getattr(self.backend, "policy_access", None)
        if access is not None:
            access = restrict_access(access, policy_permissions(self.config))
            self.policy_available_keys = frozenset(access["keys"])
            public = access["public"]
            self.public_robot = public["robot"]
            self.effective_observation_spec = compact_observation_spec(observation_spec_from_public(public))

    def authorize(self, paths):
        return read_selection(paths, self.policy_available_keys, practice=self.phase == "practice")

    def _closed_request(self, message):
        if self.state == "settling":
            return RequestRejected("SUBMISSION_PENDING", "Submission is being settled")
        if self.state == "finalizing":
            return RequestRejected("SCENE_READ_ONLY", "The scene is in read-only review")
        if self.reason == "wall_limit":
            return RequestRejected("WALL_LIMIT", "Exam wall deadline has expired")
        if self.auto_frozen and self.reason == "step_limit":
            return RequestRejected("REVIEW_EXPIRED", "Review deadline has expired")
        if self.reason == "infrastructure_error":
            return RequestRejected("BACKEND_ERROR", "Simulation backend failed")
        return RequestRejected("SCENE_CLOSED", message)

    def _request_context(self):
        return {"session_state": self.state, "session_reason": self.reason}

    async def _request_status(self, args):
        request_id = args.get("request_id")
        if set(args) != {"request_id"} or not isinstance(request_id, str) or not request_id:
            raise ValueError("Expected a request_id")
        info = {"request_id": request_id, **self._request_context()}
        saved = self.receipts.get(request_id)
        if saved is not None and saved[1] is not None:
            response, _ = saved[1]
            value = response.get("result", response)
            receipt = public_receipt(value) if isinstance(value, dict) else {}
            return {**info, "status": "completed",
                    "receipt": {"request_id": request_id, "source": "host", **receipt}}, []
        if request_id in self.inflight:
            action = next((item for item in self.actions if item["id"] == request_id), None)
            return {**info, "status": "pending", "execution_state": "pending",
                    **({"confirmed_steps": action["executed"]} if action is not None else {})}, []
        status = "expired" if saved is not None else "unknown"
        return {**info, "status": status, "execution_state": "unknown", "executed_steps": None}, []

    async def live_fields(self, keys, header):
        native = [key for key in keys if not key.startswith("exam/")]
        items, blobs = {}, []
        if hasattr(self.backend, "read_fields"):
            if native:
                result, blobs = await self.backend.read_fields(self.env, native, frame=header["frame"])
                items.update(result["items"])
        else:
            # Compatibility with embedded Session adapters that expose only observe(spec).
            fields, cameras = [], {}
            for path in native:
                if path.startswith("view/camera/"):
                    want = {"fields": [], "cameras": {path[12:]: {"calibration": True}}}
                elif path.startswith("view/"):
                    want = {"fields": [path[5:]], "cameras": {}}
                else:
                    want = native_read_request(path, self.public_robot)
                fields.extend(want["fields"])
                for cam, channels in want["cameras"].items():
                    cameras.setdefault(cam, {}).update(channels)
            if native or {"exam/prompts", "exam/instruction"}.intersection(keys):
                images = any(c.get("rgb") or c.get("depth") for c in cameras.values())
                raw, media = await self._backend_observe(images=images, spec={
                    "fields": list(dict.fromkeys(fields)), "cameras": cameras})
                if raw["frame"] != header["frame"]:
                    raise ObservationFrameExpired("Observation frame has expired")
                header["instruction"] = self._instruction_with_resources(raw["instruction"], include_hint=True)
                for path in native:
                    item, data = project_key(path, raw, media)
                    if data:
                        item["index"] = len(blobs)
                        blobs.extend(data)
                    items[path] = item
        if "exam/prompts" in keys:
            header["prompts"] = self._frame_prompts(header)
        for key in keys:
            if key.startswith("exam/"):
                if key[5:] not in header:
                    raise ObservationFieldUnavailable(key)
                items[key] = {"value": header[key[5:]]}
        invalid = [key for key, item in items.items() if not _finite_observation(item)]
        if invalid:
            message = f"Non-finite observation at frame {header['frame']}: {', '.join(invalid)}"
            if self.observation_error is None:
                self.observation_error = NonFiniteObservation(message)
                self.journal.emit("observation.invalid", env=self.env, frame=header["frame"],
                                  generation=self.generation, keys=invalid, error=message)
            raise self.observation_error
        return items, blobs

    async def read(self, args):
        if set(args) - {"keys", "path", "ref", "capture_ref"} or ("keys" in args) == ("path" in args):
            raise ValueError("Specify observation keys and optionally a frame reference")
        keys = self.authorize(args.get("keys", args.get("path")))
        if "ref" in args and not isinstance(args["ref"], str):
            raise ValueError("Invalid observation reference")
        capture = args.get("capture_ref", False)
        if type(capture) is not bool:
            raise ValueError("capture_ref must be boolean")
        self._observation_locked = True
        ref = args.get("ref", self.limit_ref if self.state != "running" else None)
        items, media = {}, []
        if ref is not None:
            header, saved, media = await asyncio.to_thread(self.journal.read_fields, self.env, ref, keys)
            if saved is None:
                # Prior workspaces stored already-selected public projections.
                channels = {tuple(key.split("/")[1:]) for key in keys
                            if key.startswith("sensor/") and key.endswith(("/rgb", "/depth"))}
                raw, legacy_media = header, []
                if channels:
                    raw, legacy_media = await asyncio.to_thread(
                        self.journal.read_frame, self.env, ref, channels=channels)
                for path in keys:
                    item, data = project_key(path, raw, legacy_media)
                    if data:
                        item["index"] = len(media)
                        media.extend(data)
                    items[path] = item
            else:
                items.update(saved)
                if "exam/prompts" in keys and "instruction" in header:
                    header["prompts"] = self._frame_prompts(header)
                for path in keys:
                    if path.startswith("exam/") and path[5:] in header:
                        items[path] = {"value": header[path[5:]]}
        else:
            if self.state != "running":
                raise self._closed_request("Scene is closed")
            header = self.frame_header()
        missing = [key for key in keys if key not in items]
        if missing:
            if ref and (header["generation"] != self.generation or header["frame"] != self.feedback.get("frame")):
                raise ObservationFrameExpired("Observation frame has expired; requested keys were not captured")
            other, blobs = await self.live_fields(missing, header)
            for item in other.values():
                if "index" in item:
                    item["index"] += len(media)
            items.update(other)
            media.extend(blobs)
        if capture:
            ref = await asyncio.to_thread(self.journal.save_fields, self.env, header, items, media)
        if "exam/prompts" in keys and header["generation"] == self.generation and self.prompt_generation != self.generation:
            self.journal.emit("prompts", env=self.env, generation=header["generation"], seed=self.seed,
                              prompts=items["exam/prompts"]["value"])
            self.prompt_generation = header["generation"]
        return {"frame": header["frame"], "items": {k: items[k] for k in keys},
                **({"auto_reset": self.auto_reset} if self.auto_reset and not ref else {}),
                **({"observation_ref": ref} if ref else {})}, media

    async def capture_frame(self, *, state=None, keys=()):
        header = self.frame_header(state)
        items, media = await self.live_fields(keys, header) if keys else ({}, [])
        ref = await asyncio.to_thread(self.journal.save_fields, self.env, header, items, media)
        observation = {k: header[k] for k in ("frame", "phase", "step_budget")}
        return observation, ref, items, media

    def review_keys(self):
        spec = self.effective_observation_spec or {"fields": [], "cameras": {}}
        _, keys = rollout_selection(spec, spec, robot=self.public_robot, practice=False)
        return list(dict.fromkeys((*keys, *sorted(self.policy_available_keys))))

    async def complete_action(self, *, interrupted=None, rejected=None):
        """Called while the World lock holds the last acknowledged frame in place."""
        action = self.active_action
        if action is None:
            return
        terminal = interrupted in ("step_limit", "wall_limit")
        state = ("finalizing" if self.finalizes_at(interrupted) else "closed") if terminal else None
        keys = action["read_keys"]
        snapshot_keys = keys
        if interrupted == "step_limit" and self.phase == "exam":
            # Preserve the full granted view while the world lock holds this frame.
            snapshot_keys = list(dict.fromkeys([*keys, *self.review_keys()]))
        observation, ref, items, media = await self.capture_frame(state=state, keys=snapshot_keys)
        if snapshot_keys != keys:
            items, media = select_items(items, keys, media.__getitem__)
        if terminal:
            self.terminal_frame, self.limit_ref = observation, ref
        self.actions.popleft()
        receipt_state = state or {"attempt_closed": "settling", "scene_closed": "closed"}.get(
            interrupted, self.state)
        self.resolve_action(action, observation, ref, items, media, interrupted=interrupted,
                            rejected=rejected, state=receipt_state)
        if not interrupted:
            if self.actions:
                self.admit_next_action()
            return

        completed = []
        while True:
            if request := self.inflight.get(action["id"]):
                completed.append(request[1])
            if not self.actions:
                break
            action = self.actions.popleft()
            self.resolve_action(action, observation, ref, {}, [], interrupted=interrupted, state=receipt_state)
        if completed:
            # Complete the interrupted requests before reporting the phase change.
            await asyncio.wait(completed)

    def resolve_action(self, action, observation, ref, items, media, *, interrupted, rejected=None, state=None):
        budget = self.budget
        receipt = {
            "request_id": action["id"],
            **({"seed": self.seed} if self.phase == "practice" else {}),
            "requested_steps": action["stream"].steps,
            "admitted_steps": action.get("admitted", 0),
            "executed_steps": action["executed"],
            "start_frame": action.get("start_frame", observation["frame"]),
            "end_frame": observation["frame"],
            "first_control_frame": action.get("first_control_frame"),
            "budget_before": action.get("budget_before", budget),
            "budget_after": budget,
            "observation_ref": ref,
            "observation": {**observation, "items": items} if items else observation,
            "session_state": state or self.state,
            "session_reason": interrupted if interrupted in ("step_limit", "wall_limit") else self.reason,
        }
        count = receipt["executed_steps"]
        receipt["execution_state"] = (
            "not_executed" if count == 0 else
            "executed" if count == receipt["requested_steps"] else "partially_executed"
        )
        if "navigation" in action:
            nav = action["navigation"]
            status = "rejected" if rejected else interrupted or "executed"
            receipt["navigation"] = {**nav, "status": status}
        receipt.update(action.get("decision", {}))
        if action.get("ik_failed_arms"):
            receipt["ik_failed_arms"] = sorted(action["ik_failed_arms"])
        if interrupted:
            receipt["interrupted"] = interrupted
        if rejected:
            receipt["rejected"] = rejected
        if interrupted == "auto_reset":
            receipt["auto_reset"] = self.auto_reset
            receipt["confirmed_steps"] = count
            receipt["end_frame"] = self.auto_reset["last_frame"]
            if action.get("awaiting_ack") and self.auto_reset["reason"] == "runtime_failure":
                receipt.update(execution_state="unknown", executed_steps=None)
        action["future"].set_result((receipt, media))

    def fail(self, kind, message):
        if self.state == "closed":
            if (kind == "infrastructure" and self.failure_kind not in ("physics", "runtime")
                    and (self.recorded_frames or getattr(self.backend, "recording_error", False))):
                self.failure_kind, self.error, self.reason = kind, message, "infrastructure_error"
                self.save_seed()
            return
        self.failure_kind, self.error = kind, message
        if kind in ("physics", "runtime"):
            self.remember_score(self.feedback)
            if self.peak is None:
                self.failure_kind = kind = "infrastructure"
            else:
                self.max_score = max(self.peak["score"], self.max_score or 0)
                self.feedback = {**self.feedback, "score": self.peak["score"], "success": self.peak["check_success"]}
        if kind == "physics" and self.active_action is not None:
            self.active_action["awaiting_ack"] = False
        self.close(
            {
                "policy": "agent_exit",
                "physics": "physics_failure",
                "runtime": "runtime_failure",
                "infrastructure": "infrastructure_error",
                "unknown": "unattributed",
            }[kind]
        )

    def close(self, reason, *, keep_coder=False):
        if self.state == "closed":
            return
        code = "BACKEND_ERROR" if reason == "infrastructure_error" else "SCENE_CLOSED"
        message = {
            "physics_failure": "Simulation physics failed",
            "runtime_failure": "Simulation runtime failed",
            "infrastructure_error": "Simulation backend failed",
        }.get(reason, "Scene closed during action")
        budget = self.budget
        for action in self.actions:
            uncertain = action.get("awaiting_ack", False)
            count = action["executed"]
            requested = action["stream"].steps
            execution_state = (
                "unknown" if uncertain else "not_executed" if count == 0 else
                "executed" if count == requested else "partially_executed"
            )
            receipt = {
                "code": code,
                "error": message,
                "request_id": action["id"], "session_state": "closed", "session_reason": reason,
                "execution_state": execution_state,
                "requested_steps": requested, "admitted_steps": action.get("admitted", 0),
                "executed_steps": None if uncertain else count, "confirmed_steps": count,
                "start_frame": action.get("start_frame"), "budget_before": action.get("budget_before", budget),
                "budget_after": budget,
                **({"end_frame": self.feedback.get("frame")} if not uncertain else {}),
            }
            action["future"].set_result((receipt, []))
        self.actions.clear()
        if self.submission is not None:
            self.submission["future"].set_exception(RequestRejected(code, "Submission interrupted"))
            self.submission = None
        self.reason = reason
        self.closed_at = self.clock()
        self.journal.emit(
            "lane.closed",
            env=self.env,
            seed=self.seed,
            reason=reason,
            used=self.used,
            auto_frozen=self.auto_frozen,
            declaration=self.declaration,
            declaration_source=self.declaration_source,
            **(self.peak if self.failure_kind in ("physics", "runtime") else {}),
        )
        self.state = "closed"
        if not self.recorded_frames or self.failure_kind in ("physics", "runtime"):
            self.save_seed()
        self.coding_sessions.clear()
        for request, tool in self.model_requests.items():
            if keep_coder and self.worker is not None and tool == "model.coding":
                # The worker reaper gives the CLI time to receive the terminal reply.
                continue
            if request is not asyncio.current_task():
                request.cancel()
        self.finished.set()
        self.fault_handled.set()

    def save_seed(self):
        if self.phase == "exam":
            atomic_json(self.journal.directory / f"seed-{self.env}.json", self.result())

    async def limit_reached(self, reason, *, keep_coder=False):
        if self.state != "running":
            return
        finalizing = self.finalizes_at(reason)
        state = "finalizing" if finalizing else "closed"
        if self.terminal_frame is None:
            keys = self.review_keys() if self.phase == "exam" and finalizing else ()
            self.terminal_frame, self.limit_ref, _, _ = await self.capture_frame(state=state, keys=keys)
        if not finalizing:
            self.close(reason, keep_coder=keep_coder)
        else:
            self.reason = reason
            self.state = "finalizing"
            review_deadline = self.clock() + self.config["finalize_seconds"]
            if self.phase == "exam" and self.deadline is not None:
                review_deadline = min(self.deadline, review_deadline)
            self.deadline = review_deadline
            for session in self.coding_sessions.values():
                if turn := session.get("interactive_turn"):
                    turn.cancel()
        event = "closed" if self.state == "closed" else "finalizing"
        self.journal.emit(event, env=self.env, reason=reason, budget=self.budget,
                          observation_ref=self.limit_ref)
        if finalizing or not keep_coder:
            self.notify_limit(event)

    def notify_limit(self, event):
        if self.writer and not self.writer.is_closing():
            write_frame(
                self.writer,
                {
                    "event": event,
                    "reason": self.reason,
                    "budget": self.budget,
                    "observation_ref": self.limit_ref,
                    **({"remaining_seconds": max(0, self.deadline - self.clock())}
                       if event == "finalizing" and self.deadline is not None else {}),
                    "message": self.limit_message
                    if self.reason == "step_limit"
                    else "Wall time expired",
                },
            )

    async def _read_observation(self, args):
        async with self.lock:
            packet, media = await self.read(args)
            if "path" in args:
                item = packet["items"][args["path"]]
                return {"frame": packet["frame"], **{k: v for k, v in item.items() if k != "index"}}, media
            return packet, media

    def _reference_payload(self):
        manifest, media = [], []
        for path, image in self.reference_images:
            manifest.append({"path": path, "sha256": hashlib.sha256(image).hexdigest()})
            media.append(image)
        return manifest, media

    async def _read_reference_images(self, args):
        if args:
            raise ValueError("Task reference images take no arguments")
        async with self.lock:
            if self.state not in ("running", "finalizing"):
                raise self._closed_request("Scene is closed")
            manifest, media = self._reference_payload()
            return {"generation": self.generation, "images": manifest}, media

    async def _task_info(self, args):
        if args:
            raise ValueError("Task information takes no arguments")
        async with self.lock:
            if self.state not in ("running", "finalizing"):
                raise self._closed_request("Scene is closed")
            if "instruction" not in self.feedback and hasattr(self.backend, "observe"):
                await self._backend_observe(images=False, spec={"fields": [], "cameras": {}})
            return self.public_task_info(), []

    async def _open_model(self, args):
        if self.state not in ("running", "finalizing"):
            raise self._closed_request("Model scope is closed")
        if set(args) - {"agent", "model", "effort", "role", "sandbox"} or args.get("agent", "codex") != "codex":
            raise ValueError("Expected a supported hosted coding agent (codex)")
        if any(not isinstance(value, str) or not value.strip() for value in args.values()):
            raise ValueError("Session settings must be nonempty strings")
        if args.get("sandbox", "workspace-write") not in ("workspace-write", "read-only"):
            raise ValueError("Invalid workspace permission")
        handle = uuid.uuid4().hex
        options = {"agent": "codex", "role": "policy", **args}
        self.coding_sessions[handle] = {"options": options, "handle": handle, "thread": None,
                                        "home": self.coding_directory / handle, "busy": False}
        self.journal.emit("model.opened", env=self.env, handle=handle, settings=options)
        return {"handle": handle, **options}, []

    async def _call_model(self, args, *, key, images):
        return await self._run_model("model.call", args, key, images)

    async def _coding_model(self, args, *, key, images):
        return await self._run_model("model.coding", args, key, images)

    async def _responses_model(self, args, *, key, images):
        return await self._run_model("model.responses", args, key, images)

    async def _run_model(self, tool, args, key, images):
        if self.state not in ("running", "finalizing"):
            raise self._closed_request("Model scope is closed")
        scope = f"{self.scope}-env{self.env}-{key}"
        model_seed, model_generation = self.seed, self.generation
        session = None
        if tool == "model.coding" and "handle" in args:
            handle = args["handle"]
            session = self.coding_sessions.get(handle) if isinstance(handle, str) else None
            # A review resumes the same handle after the interactive turn releases it.
            if session and self.state == "finalizing" and session.get("interactive_request"):
                await asyncio.wait((session["interactive_request"],))
                if self.state == "closed":
                    raise self._closed_request("Model scope is closed")
            if session is None or session["busy"]:
                raise ValueError("Unknown or busy coding handle for this lane")
            if set(args) & {"agent", "role", "model", "effort", "sandbox"}:
                raise ValueError("Set coder and permissions when opening the handle")
            args = {**session["options"], **args}
        extra_event = {"handle": session["handle"]} if session else {}
        if tool == "model.coding":
            extra_event["kind"] = "coding"
        if isinstance(args.get("role"), str):
            extra_event["role"] = args["role"]
        self.journal.emit(
            "model.started",
            env=self.env,
            id=key,
            scope=scope,
            seed=model_seed,
            generation=model_generation,
            **extra_event,
        )
        request = asyncio.current_task()
        self.model_requests[request] = tool
        if session:
            session["busy"] = True
        meter_options = {}
        if isinstance(self.model, CodexGateway):
            meter_options["episode"] = lambda: self._meter_episode
            if tool != "model.responses" and self.worker and self.worker.no_sandbox:
                meter_options["no_sandbox"] = True
        try:
            if tool == "model.coding":
                if not hasattr(self.model, "run_coding"):
                    raise ValueError("Configured model gateway does not support model.coding")
                call_args = dict(args)
                stop_on_finalizing = call_args.pop("stop_on_finalizing", False)
                if type(stop_on_finalizing) is not bool or (stop_on_finalizing and not session):
                    raise ValueError("stop_on_finalizing requires a coding handle")
                if stop_on_finalizing and self.state == "finalizing":
                    return {"interrupted": self.reason}, []
                timeout = call_args.get("timeout_s", 1800)
                if type(timeout) not in (int, float) or not 0 < timeout <= 28800:
                    raise ValueError("Invalid coding timeout")
                if self.phase == "practice" and self.limit == 6000 and self.state == "running":
                    practice_timeout = self.config.get("practice_coding_timeout_s", DEFAULT_PRACTICE_CODING_TIMEOUT_S)
                    timeout = practice_timeout if stop_on_finalizing else min(timeout, practice_timeout)
                deadline = self.deadline
                remaining = deadline - self.clock() if deadline is not None else timeout
                call_args["timeout_s"] = min(timeout, remaining)
                if isinstance(self.model, CodexGateway):
                    def emit(stage, item):
                        self.journal.emit("coding.tool", scope=scope, env=self.env, handle=args.get("handle"),
                                          seed=self.seed, generation=self.generation, stage=stage, item=item)
                    meter_options.update(session=session, emit=emit)
                value = {"timed_out": True}
                if remaining > 0:
                    attached_references = self.reference_images and (
                        session is None or session.get("reference_generation") != model_generation
                    )
                    if attached_references and isinstance(call_args.get("prompt"), str):
                        manifest, references = self._reference_payload()
                        first = len(images) + 1
                        labels = "\n".join(
                            f"- Image {number}: {entry['path']}"
                            for number, entry in enumerate(manifest, first)
                        )
                        call_args["prompt"] += (
                            "\n\nThe following attached images are the current task's public "
                            f"references, in attachment order.\n{labels}"
                        )
                        images = [*images, *references]
                        self.journal.emit(
                            "model.reference_images", env=self.env, id=key, scope=scope,
                            generation=model_generation, seed=model_seed, images=manifest,
                        )
                    else:
                        attached_references = False
                    coding = self.model.run_coding(scope, call_args, images, worktree=self.workspace.worktree,
                                                   **meter_options)
                    if stop_on_finalizing:
                        turn = session["interactive_turn"] = asyncio.create_task(coding)
                        session["interactive_request"] = request
                        try:
                            value = await turn
                        except asyncio.CancelledError:
                            if self.state != "finalizing" or request.cancelling():
                                raise
                            return {"interrupted": self.reason}, []
                        finally:
                            session.pop("interactive_turn")
                    else:
                        value = await coding
                    if (
                        attached_references and session is not None
                        and value.get("returncode") == 0 and not value.get("timed_out")
                    ):
                        session["reference_generation"] = model_generation
                if value.get("timed_out") and deadline is not None and self.clock() >= deadline:
                    async with self.lock:
                        if self.state == "running" and self.deadline == deadline:
                            await self.complete_action(interrupted="wall_limit")
                            await self.limit_reached("wall_limit")
                    if self.reason == "wall_limit":
                        return {**value, "interrupted": "wall_limit"}, []
                if value.get("timed_out"):
                    value = {**value, "code": "TIMEOUT", "source": "host", "timeout_scope": "model_turn"}
                return value, []
            if tool == "model.responses":
                if not hasattr(self.model, "responses"):
                    raise ValueError("Configured model gateway does not support model.responses")
                return await self.model.responses(scope, args, images, **meter_options), []
            return await self.model.generate(scope, args, images, **meter_options), []
        finally:
            if session:
                session.pop("interactive_request", None)
                session["busy"] = False
            self.model_requests.pop(request, None)
            if isinstance(self.model, CodexGateway):
                grouped = await asyncio.to_thread(self.model.usage_by_episode, scope, (model_seed, model_generation))
            elif hasattr(self.model, "usage"):
                grouped = {(model_seed, model_generation): await asyncio.to_thread(self.model.usage, scope)}
            else:
                grouped = {}
            for (seed, attempt), usage in grouped.items():
                self.model_usage.append({"scope": scope, "tool_request_id": key, "generation": attempt,
                                         "seed": seed, **extra_event, **usage})
                self.journal.emit("model.usage", env=self.env, id=key, scope=scope, seed=seed,
                                  generation=attempt, usage=usage)

    async def _meter_model(self, args, *, key, tool):
        async with self.lock:
            row, changed = self.external.record(
                tool,
                args,
                seed=self.seed,
                generation=self.generation,
                running=self.state in ("running", "finalizing"),
            )
            if changed:
                self.journal.emit("model.attempt", env=self.env, id=key, **row)
            return {"recorded": True, "status": row["status"]}, []

    async def _record_policy(self, args, *, key):
        async with self.lock:
            if self.state not in ("running", "finalizing"):
                raise self._closed_request("Scene is closed")
            if args.get("kind") not in (
                "program",
                "verification",
            ) or not isinstance(args.get("details"), dict):
                raise ValueError(
                    "Expected program or verification and a details object"
                )
            self.journal.emit(
                "policy." + args["kind"],
                env=self.env,
                seed=self.seed,
                generation=self.generation,
                id=key,
                details=args["details"],
            )
            self.policy_events[args["kind"]] += 1
            return {"recorded": True}, []

    async def _configure_observation(self, args):
        async with self.lock:
            if self.state not in ("running", "finalizing"):
                raise ValueError("Observation negotiation requires an active session")
            if self._observation_locked:
                raise ValueError(
                    "Observation specification is already locked for this session"
                )
            if not isinstance(args, dict):
                raise ValueError("Expected observation specification object")
            normalize_observation_spec(args, allow_partial=True)
            self.observation_negotiated = True
            self._observation_locked = True
            self.journal.emit(
                "observation.negotiated",
                env=self.env,
                seed=self.seed,
                requested=args,
                effective=self.effective_observation_spec,
                policy_available_keys=sorted(self.policy_available_keys),
            )
            return {"observation_spec": self.effective_observation_spec, "robot": self.public_robot,
                    "phase": self.phase, "policy_available_keys": sorted(self.policy_available_keys)}, []

    def navigation_available(self, tool):
        spec = self.effective_observation_spec or {}
        head = self.feedback.get("navigation_camera")
        if tool not in self.config["tools"] or "chassis" not in spec.get("fields", ()):
            return False
        if tool == "navigation.velocity":
            return self.feedback.get("mobile_base", False) and "action" in self.config["tools"]
        return bool(head and spec.get("cameras", {}).get(head, {}).get("rgb"))

    async def _navigation_map(self, args):
        async with self.lock:
            if args:
                raise ValueError("navigation.map takes no arguments")
            available_phase = self.state == "running" or (self.phase == "practice" and self.state == "finalizing")
            if not available_phase:
                raise self._closed_request("Scene is closed")
            if not self.navigation_available("navigation.map"):
                raise PermissionError("Navigation map is unavailable in this session")
            self._observation_locked = True
            reply = await self.backend.invoke(self.env, "navigation.map")
            if "error" in reply:
                raise RequestRejected("BACKEND_ERROR", reply["error"])
            png = base64.b64decode(reply.pop("image_png"), validate=True)
            return reply, [png]

    async def _plan_ee(self, args):
        async with self.lock:
            self._observation_locked = True
            if self.state != "running":
                raise self._closed_request("EE planning requires a current running scene")
            if not {"qpos", "arms", "kinematics"}.issubset(
                self.effective_observation_spec["fields"]
            ):
                raise RequestRejected("TOOL_UNAVAILABLE", "EE planning is not published for this session")
            targets = args.get("targets")
            if set(args) != {"targets"} or not isinstance(targets, dict) or not targets:
                raise ValueError("Expected EE targets by arm")
            groups = {f"{arm}_ee": {"action_type": "pose", "values": row} for arm, row in targets.items()}
            stream = ActionStream.parse({"groups": groups}, joints=self.feedback.get("joint_count"),
                                        mobile=False, ee_arms=self.feedback.get("ee_arms", ()))
            if any(not isinstance(row, list) or len(row) != 8 or isinstance(row[0], list)
                   for row in targets.values()) or stream.length != 1:
                raise ValueError("EE planning accepts one simultaneous frame")
            joint, failed = await self.backend.plan_ee(self.env, targets)
            return {"joint": None if failed else joint, "ik_failed_arms": failed}, []

    async def _kinematics(self, args):
        async with self.lock:
            self._observation_locked = True
            if self.state != "running":
                raise self._closed_request("Kinematics request requires a current running scene")
            if "kinematics" not in self.effective_observation_spec["fields"]:
                raise RequestRejected("TOOL_UNAVAILABLE", "Kinematics is not published for this session")
            if set(args) != {"arm"} or not isinstance(args["arm"], str):
                raise ValueError("Expected an arm name")
            model = await self.backend.kinematics(args["arm"])
            if "error" in model:
                raise ValueError(model["error"])
            return model, []

    async def _observe(self, args):
        async with self.lock:
            spec, keys = rollout_selection(args, self.effective_observation_spec or {"fields": [], "cameras": {}},
                                           robot=self.public_robot, practice=self.phase == "practice")
            packet, blobs = await self.read({"keys": keys, **{k: args[k] for k in ("ref", "capture_ref") if k in args}})
            return assemble_observation(spec, packet, blobs)

    def _terminal_declaration(self, args, status):
        """Bind an explicit judgment to a scene this lane has actually run."""
        source = args.get("declaration_source", "agent" if status is not None else None)
        if source not in (None, "agent", "adapter"):
            raise ValueError("Expected declaration_source agent or adapter")
        if status is None:
            if "generation" in args or source == "agent":
                raise ValueError("A declaration needs status done or give_up")
            return None, source
        if status not in ("done", "give_up"):
            raise ValueError("Expected status done or give_up")
        explanation = args.get("reason")
        if explanation is not None and not isinstance(explanation, str):
            raise ValueError("Declaration reason must be text")
        generation = args.get("generation", self.generation)
        if type(generation) is not int or not 0 <= generation <= self.generation:
            raise ValueError("Declaration generation must identify an attempt in this session")
        if self.phase == "exam" and generation != self.generation:
            raise ValueError("Exam declarations apply to the current attempt")
        evidence = self.feedback
        seed = self.seed
        if generation != self.generation:
            evidence = next((row for row in self.attempts if row["generation"] == generation), None)
            if evidence is None:
                raise ValueError("Declaration generation has no recorded attempt")
            seed = evidence["seed"]
        if source != "agent":
            return None, source
        return {
            "status": status, "generation": generation, "seed": seed,
            "score": evidence["score"], "check_success": evidence["success"],
            **({"reason": explanation} if explanation else {}),
        }, source

    async def _finish(self, args):
        async with self.lock:
            if "finish" not in self.config["tools"]:
                raise RequestRejected("TOOL_UNAVAILABLE", "Tool is not published")
            if self.phase != "practice":
                raise PermissionError("finish is unavailable in exam; use done or give_up to end this seed")
            if self.state not in ("running", "finalizing"):
                raise self._closed_request("Scene is closed")
            if self.state == "finalizing" and self.deadline is not None and self.clock() >= self.deadline:
                self.auto_frozen = True
                self.close(self.reason)
                raise RequestRejected("REVIEW_EXPIRED", "Practice review deadline has expired")
            declaration, source = self._terminal_declaration(args, args.get("status"))
            await self.complete_action(interrupted="scene_closed")
            self.declaration, self.declaration_source = declaration, source
            self.close("finish" if self.state == "running" else self.reason)
            return {"submitted": True}, []

    async def _settle(self, args, *, tool):
        """Settle one attempt, optionally returning its Playground identity with the score."""
        async with self.lock:
            if tool not in self.config["tools"]:
                raise RequestRejected("TOOL_UNAVAILABLE", "Tool is not published")
            include_attempt = args.get("include_settled_attempt", False)
            if type(include_attempt) is not bool:
                raise ValueError("include_settled_attempt must be boolean")
            if include_attempt and self.phase != "practice":
                raise PermissionError("Settled attempt details are available only in Playground")
            if tool == "reset" and self.phase == "exam":
                raise PermissionError("reset is unavailable in exam; use done or give_up to end this seed")
            reviewing = self.phase == "exam" and self.state == "finalizing"
            if self.phase == "exam" and self.deadline is not None and self.clock() >= self.deadline:
                if reviewing:
                    self.auto_frozen = True
                    self.close(self.reason, keep_coder=True)
                    raise RequestRejected("REVIEW_EXPIRED", "Exam review deadline has expired")
                if self.state == "running":
                    await self.complete_action(interrupted="wall_limit")
                    await self.limit_reached("wall_limit", keep_coder=True)
                    raise RequestRejected("WALL_LIMIT", "Exam wall deadline has expired")
            if self.state != "running" and not reviewing:
                raise self._closed_request("Scene is read-only")
            if reviewing and args.get("declaration_source", "agent") != "agent":
                raise ValueError(self.limit_message)
            if self.phase == "exam" and tool == "done" and args.get("declaration_source", "agent") != "agent":
                raise PermissionError("Only the agent can declare a task complete")
            mode = args.get("seed_mode")
            if mode not in ("same", "random"):
                raise ValueError("Expected seed_mode same or random")
            choices = [s for s in self.config["practice_seeds"] if s != self.seed]
            if self.phase == "practice" and mode == "random" and not choices:
                raise ValueError("Random reset requires another practice seed")
            declaration, source = self._terminal_declaration(args, tool) if self.phase == "exam" else (None, None)
            await self.complete_action(interrupted="attempt_closed")
            if reviewing:
                await self.complete_submission(tool, mode, choices, declaration, source, reviewing=True)
                return {"submitted": True}, []
            future = asyncio.get_running_loop().create_future()
            self.submission = {
                "args": (tool, mode, choices, declaration, source),
                "remaining": max(1, round(getattr(self.backend, "control_hz", None) or 30)),
                "future": future,
                "include_attempt": include_attempt,
            }
            self.state = "settling"
        return await asyncio.shield(future)

    async def advance_submission(self):
        """Count one acknowledged control frame and then settle the attempt."""
        submission = self.submission
        submission["remaining"] -= 1
        if submission["remaining"]:
            return
        self.submission = None
        try:
            attempt = await self.complete_submission(*submission["args"])
        except RolloutFailure:
            self.submission = submission
            raise
        except BaseException as exc:
            submission["future"].set_exception(exc)
            raise
        self.resolve_submission(submission, attempt)

    def resolve_submission(self, submission, attempt):
        if self.phase == "exam":
            result = {"submitted": True}
        elif submission["include_attempt"]:
            result = {key: attempt[key] for key in ("generation", "seed", "score")}
        else:
            result = attempt["score"]
        submission["future"].set_result((result, []))

    async def complete_submission(self, tool, mode, choices, declaration, source, *, reviewing=False):
        score = self.feedback["score"]
        row = {
            "tool": tool,
            "seed": self.seed,
            "seed_mode": mode,
            "generation": self.generation,
            "score": score,
            "success": self.feedback["success"],
            "used": self.used,
        }
        if self.phase == "exam":
            self.save_attempt(row)
            if not reviewing:
                self.terminal_frame, self.limit_ref, _, _ = await self.capture_frame(state="closed")
            if declaration is not None:
                declaration = {**declaration, "score": score, "check_success": self.feedback["success"]}
            self.declaration, self.declaration_source = declaration, source
            self.close(tool, keep_coder=True)
        else:
            seed = (
                self.random.choice(choices) if mode == "random" else self.seed
            )
            await self.seal_recording(tool)
            initial = await self.backend.reset(self.env, seed)
            self.save_attempt(row)
            await self.begin_attempt(initial, seed)
        return row

    def save_attempt(self, row):
        self.attempts.append(row)
        self.journal.emit("attempt.closed", env=self.env, **row)

    async def begin_attempt(self, initial, seed):
        self.episode_ticks = 0
        self.feedback = initial
        self.peak = self.auto_reset = self.observation_error = None
        self.update_policy_access()
        self.task_resources = initial.pop("task_resources", None)
        self.seed = seed
        self.generation += 1
        self._meter_episode = (seed, self.generation)
        if hasattr(self, "workspace"):
            await self.prepare_task_inputs()
        elif "instruction" not in self.feedback:
            await self._backend_observe(images=False, spec={"fields": [], "cameras": {}})
        await self.record_frame(initial, None)
        self.state = "running"

    def remember_score(self, row):
        score = row.get("score")
        if "frame" not in row or score is None or not math.isfinite(score):
            return
        if self.peak is None or score > self.peak["score"]:
            self.peak = {"score": score, "frame": row["frame"], "check_success": row["success"]}

    async def seal_fault(self, reason):
        if not self.recorded_frames:
            return
        try:
            await self.seal_recording(reason)
        except Exception as exc:
            self.journal.emit("recording.seal_failed", env=self.env, generation=self.generation,
                              frames=self.recorded_frames, error=str(exc))
            self.recorded_frames = 0

    async def recover_practice(self, failure):
        """Continue the same policy and budget in a new process, never replay a move."""
        self.remember_score(self.feedback)
        if self.peak is None:
            raise RuntimeError("No verified Check frame before runtime failure") from failure
        if self.auto_reset and self.attempts[-1]["used"] == self.used and not self.actions and not self.submission:
            raise RuntimeError("Rebuilt runtime failed again before policy progress") from failure
        reason = failure.kind + "_failure"
        row = dict(tool="reset", seed=self.seed, seed_mode="same", generation=self.generation,
                   score=self.peak["score"], score_frame=self.peak["frame"], success=False,
                   used=self.used, reason=reason, error=str(failure))
        row["last_frame"] = self.feedback["frame"]
        self.save_attempt(row)
        self.state = "recovering"
        self.max_score = max(row["score"], self.max_score or 0)
        self.feedback = {**self.feedback, "score": row["score"], "success": False}
        await self.seal_fault(reason)
        submission, self.submission = self.submission, None
        try:
            initial = await self.backend.rebuild(self.seed, self.generation + 1)
            await self.begin_attempt(initial, self.seed)
            self.auto_reset = {k: row[k] for k in ("seed", "generation", "score", "score_frame", "last_frame", "reason")}
            self.journal.emit("runtime.rebuilt", env=self.env, generation=self.generation,
                              seed=self.seed, used=self.used)
            if self.actions:
                observation, ref, _, _ = await self.capture_frame()
                while self.actions:
                    action = self.actions.popleft()
                    self.resolve_action(action, observation, ref, {}, [], interrupted="auto_reset")
            if submission:
                self.resolve_submission(submission, row)
        except BaseException:
            self.submission = submission
            raise
        self.fault_handled.set()
        self.fault_handled = asyncio.Event()
        if self.used >= self.limit:
            await self.limit_reached("step_limit")

    async def step(self, args, *, key, velocity=False):
        """Queue one action under the frame lock, then await its own receipt."""
        async with self.lock:
            if velocity and not self.navigation_available("navigation.velocity"):
                raise PermissionError("Navigation control is unavailable in this session")
            if "action" not in self.config["tools"]:
                raise RequestRejected("TOOL_UNAVAILABLE", "Tool is not published")
            if (
                self.state != "running"
                and self.reason in ("step_limit", "wall_limit")
                and self.terminal_frame is not None
            ):
                observation = self.terminal_frame
                return {
                    "interrupted": self.reason,
                    **({"seed": self.seed} if self.phase == "practice" else {}),
                    "request_id": key,
                    "requested_steps": requested_steps(args),
                    "admitted_steps": 0,
                    "executed_steps": 0,
                    "execution_state": "not_executed",
                    "first_control_frame": None,
                    "start_frame": observation["frame"],
                    "end_frame": observation["frame"],
                    "budget_before": self.budget,
                    "budget_after": self.budget,
                    "observation_ref": self.limit_ref,
                    "observation": observation,
                }, []
            if self.state != "running":
                raise self._closed_request("Scene is read-only")
            self._observation_locked = True
            args = dict(args)
            read_keys = self.authorize(args.pop("read_keys")) if "read_keys" in args else []
            decision = {}
            if "decision_basis" in args:
                basis = args.pop("decision_basis")
                if (not isinstance(basis, dict) or set(basis) != {"ref", "source"}
                        or basis["source"] not in ("explicit", "last_delivered")):
                    raise ValueError("Expected decision_basis with a reference and its source")
                observed, _ = await asyncio.to_thread(
                    self.journal.read_frame, self.env, basis["ref"], images=False
                )
                if (observed.get("generation") != self.generation
                        or observed.get("seed", self.seed) != self.seed):
                    raise ValueError("Decision observation belongs to another attempt")
                decision = {"decision_ref": basis["ref"], "decision_frame": observed["frame"],
                            "decision_source": basis["source"]}
            stream = ActionStream.parse(
                velocity_action(args) if velocity else args,
                joints=self.feedback.get("joint_count"),
                mobile=self.feedback.get("mobile_base", False),
                action_types=self.feedback.get("action_types"),
                ee_arms=self.feedback.get("ee_arms", ()),
            )
            future = asyncio.get_running_loop().create_future()
            self.actions.append({
                "id": key, "stream": stream, "decision": decision, "executed": 0, "read_keys": read_keys,
                "trace_decode": self.journal.full_trace, "future": future, "velocity_receipt": velocity,
            })
            if len(self.actions) == 1:
                self.admit_next_action()
        return await asyncio.shield(future)

    async def request(self, msg, images, *, json_decode_s=None):
        started = time.monotonic()
        key, tool, args = msg["id"], msg["tool"], msg["args"]
        fingerprint = hashlib.sha256(json.dumps(msg, sort_keys=True).encode())
        for image in images:
            fingerprint.update(hashlib.sha256(image).digest())
        identity = fingerprint.digest()
        previous = self.receipts.get(key) or self.inflight.get(key)
        if previous:
            item = previous[1]
            if previous[0] != identity:
                reply, media = (
                    {"id": key, "request_id": key, **self._request_context(),
                     "code": "REQUEST_ID_CONFLICT", "source": "host",
                     "error": "Request ID reused with different contents"},
                    [],
                )
            elif item is None:
                reply, media = (
                    {"id": key, "request_id": key, **self._request_context(),
                     "code": "FRAME_EXPIRED", "source": "host",
                     "error": "Read response expired; request a new frame"},
                    [],
                )
            else:
                reply, media = (
                    await asyncio.shield(item)
                    if isinstance(item, asyncio.Future)
                    else item
                )
                if media is None:
                    action = reply.get("result", reply)
                    items = action["observation"]["items"]
                    keys = sorted(
                        (name for name, item in items.items() if "index" in item),
                        key=lambda name: items[name]["index"],
                    )
                    _, _, media = await asyncio.to_thread(
                        self.journal.read_fields, self.env, action["observation_ref"], keys
                    )
            self.journal.emit(
                "tool.replay",
                env=self.env,
                id=key,
                tool=tool,
                seed=self.seed,
                matching=previous[0] == identity,
                duration_s=time.monotonic() - started,
                **(
                    {
                        "args": args,
                        "json_decode_s": json_decode_s,
                        "response": reply,
                        "_media": {
                            "input_images": tuple(images),
                            "output_images": tuple(media),
                        },
                    }
                    if self.journal.full_trace
                    else {}
                ),
            )
            return reply, media
        future = asyncio.get_running_loop().create_future()
        self.inflight[key] = identity, future
        request_generation = self.generation
        self.journal.emit(
            "tool.request",
            env=self.env,
            id=key,
            tool=tool,
            generation=request_generation,
            seed=self.seed,
            **(
                {"args": args}
                if self.journal.full_trace or tool in self.config["tools"]
                else {}
            ),
            **(
                {
                    "_media": {"input_images": tuple(images)},
                    "json_decode_s": json_decode_s,
                }
                if self.journal.full_trace
                else {}
            ),
        )
        try:
            try:
                try:
                    handler, options = self.router.match(tool)
                except KeyError:
                    raise RequestRejected("TOOL_UNAVAILABLE", "Tool is not published") from None
                if options.pop("attachments", False):
                    options["images"] = images
                if options.pop("needs_id", False):
                    options["key"] = key
                value, media = await handler(args, **options)
                reply = {"id": key, "result": value}
                if tool in ACTION_TOOLS and value.get("error"):
                    reply = {"id": key, **value}
                elif tool in (*ACTION_TOOLS, "model.coding") and value.get("interrupted") and not value.get("auto_reset"):
                    reason = value["interrupted"]
                    if reason == "step_limit":
                        code, message = "STEP_LIMIT", self.limit_message
                    elif reason == "wall_limit":
                        code, message = "WALL_LIMIT", "Wall time expired"
                    else:
                        code, message = (
                            "SCENE_CLOSED",
                            "The attempt ended during this action",
                        )
                    reply = {"id": key, **value, "error": message, "code": code}
                elif tool in ("action", "robot.plan_ee") and value.get("ik_failed_arms"):
                    reply = {"id": key, **value, "code": "PLAN_FAILED",
                             "error": f"EE planning failed for {', '.join(value['ik_failed_arms'])}"}
                elif tool in ACTION_TOOLS and value.get("rejected"):
                    reply = {"id": key, **value, "code": "ACTION_REJECTED", "error": value["rejected"]}
            except RequestRejected as exc:
                reply, media = {"id": key, "error": str(exc), "code": exc.code}, []
            except RolloutFailure as exc:
                # Let the driver handle the whole shared world exactly once.
                self.observation_error = exc
                await self.fault_handled.wait()
                if self.state == "running" and tool in ("observe", "observation.read") and not args.get("ref"):
                    value, media = await handler(args, **options)
                    reply = {"id": key, "result": value}
                elif self.state == "running":
                    reply, media = {"id": key, "error": "Simulation restarted", "code": "AUTO_RESET",
                                    "auto_reset": self.auto_reset}, []
                else:
                    reply, media = {"id": key, "error": "Simulation failed", "code": "SCENE_CLOSED"}, []
            except PermissionError as exc:
                reply, media = {"id": key, "error": str(exc), "code": "PERMISSION_DENIED"}, []
            except ObservationFieldUnavailable as exc:
                reply, media = {"id": key, "error": str(exc), "code": "FIELD_UNAVAILABLE"}, []
            except ObservationFrameExpired as exc:
                reply, media = {"id": key, "error": str(exc), "code": "FRAME_EXPIRED"}, []
            except ValueError as exc:
                code = "STEP_LIMIT" if str(exc) == self.limit_message else "INVALID_REQUEST"
                reply, media = {"id": key, "error": str(exc), "code": code}, []
            if "error" in reply:
                reply.update(source="host")
                reply.setdefault("session_state", self.state)
                reply.setdefault("session_reason", self.reason)
                reply.setdefault("request_id", key)
                if tool in ACTION_TOOLS and "executed_steps" not in reply:
                    reply.update(execution_state="not_executed", admitted_steps=0, executed_steps=0,
                                 budget_before=self.budget, budget_after=self.budget)
            elif tool in ACTION_TOOLS:
                value.setdefault("source", "host")
                value.setdefault("request_id", key)
                value.setdefault("session_state", self.state)
                value.setdefault("session_reason", self.reason)
            detail = reply.get("result", reply)
            action = detail if tool in ("action", "navigation.velocity") and isinstance(detail, dict) else {}
            fields = (
                "requested_steps",
                "admitted_steps",
                "executed_steps",
                "decision_ref",
                "decision_frame",
                "decision_source",
                "start_frame",
                "first_control_frame",
                "end_frame",
                "budget_before",
                "budget_after",
                "observation_ref",
                "rejected",
                "ik_failed_arms",
            )
            self.journal.emit(
                "tool.reply",
                env=self.env,
                id=key,
                tool=tool,
                error=reply.get("error"),
                duration_s=time.monotonic() - started,
                **(
                    {
                        "response": reply,
                        "_media": {"output_images": tuple(media)},
                    }
                    if self.journal.full_trace
                    else {}
                ),
                generation=request_generation,
                **{name: detail[name] for name in (
                    "code", "source", "session_state", "session_reason",
                    "execution_state", "timeout_scope", "confirmed_steps",
                ) if isinstance(detail, dict) and name in detail},
                **{name: action[name] for name in fields if name in action},
            )
            result = reply, media
            saved = result
            if tool in ("observe", "observation.read"):
                saved = None
            elif "observation_ref" in action and media:
                saved = (reply, None)  # Camera bytes remain available on disk.
            self.receipts[key] = identity, saved
            future.set_result(result)
            return result
        except BaseException as exc:
            self.journal.emit(
                "tool.aborted",
                env=self.env,
                id=key,
                tool=tool,
                error=str(exc) or type(exc).__name__,
                duration_s=time.monotonic() - started,
            )
            raise
        finally:
            if not future.done():
                future.cancel()
            self.inflight.pop(key, None)

    async def serve_receipts(self, reader, writer):
        """The runner opens this read-only transport before sandboxing."""
        while True:
            msg, media = await receive(reader)
            key = msg.get("id")
            if not isinstance(key, str) or not key or len(key) > 128:
                return
            try:
                if msg.get("tool") != "request.status" or media or not isinstance(msg.get("args"), dict):
                    raise ValueError("Receipt transport accepts only request.status")
                result, _ = await self._request_status(msg["args"])
                reply = {"id": key, "result": result}
            except ValueError as exc:
                reply = {"id": key, "code": "INVALID_REQUEST", "source": "host", "error": str(exc)}
            await send(writer, reply)

    async def serve(self, reader, writer):
        if self.worker:
            try:
                hello, _ = await asyncio.wait_for(receive(reader), 60)
            except (EOFError, OSError, ValueError, TimeoutError):
                writer.close()
                return
            if hello.get("runner") == "receipts":
                try:
                    if hello.get("session_id") == self.policy_session_id:
                        await self.serve_receipts(reader, writer)
                except (EOFError, OSError, ValueError):
                    pass
                finally:
                    writer.close()
                return
        else:
            hello = None
        if self.writer is not None:
            writer.close()
            return
        self.writer = writer
        self.connection_task = asyncio.current_task()

        async def handle(msg, media, json_decode_s):
            try:
                reply, images = await self.request(
                    msg, media, json_decode_s=json_decode_s
                )
            except asyncio.CancelledError:
                if self.state == "closed" and not writer.is_closing() and msg.get("id") is not None:
                    code = "BACKEND_ERROR" if self.reason == "infrastructure_error" else "SCENE_CLOSED"
                    message = {
                        "physics_failure": "Simulation physics failed",
                        "runtime_failure": "Simulation runtime failed",
                        "infrastructure_error": "Simulation backend failed",
                    }.get(self.reason, "Scene is closed")
                    try:
                        await send(writer, {"id": msg["id"], "error": message, "code": code}, [])
                    except ConnectionError:
                        pass
                return
            except Exception as exc:  # noqa: BLE001 - record infrastructure failure before cleanup
                self.fail("infrastructure", str(exc) or type(exc).__name__)
                return
            try:
                await send(writer, reply, images)
            except ConnectionError:
                return  # The socket reader or process watcher owns policy exits.

        async def send_heartbeats():
            while not writer.is_closing():
                await asyncio.sleep(HEARTBEAT_INTERVAL_S)
                if self.actions:
                    try:
                        await send(writer, {"event": "heartbeat"})
                    except ConnectionError:
                        return

        heartbeat = asyncio.create_task(send_heartbeats())
        try:
            if hello is not None:
                if hello.get("runner") != "ready" or hello.get("error"):
                    self.fail(
                        "infrastructure",
                        hello.get("error") or "Invalid runner startup handshake",
                    )
                    self.connected.set()
                    return
            self.connected.set()
            if self.state == "finalizing":
                self.notify_limit("finalizing")
            while True:
                msg, media, json_decode_s = await receive(reader, timed=True)
                if (
                    not isinstance(msg.get("id"), str)
                    or not msg["id"]
                    or len(msg["id"]) > 128
                    or "/" in msg["id"]
                ):
                    raise ValueError("Invalid request ID")
                if not isinstance(msg.get("tool"), str) or not isinstance(
                    msg.get("args"), dict
                ):
                    reply = {
                        "id": msg["id"],
                        "code": "INVALID_REQUEST",
                        "source": "host",
                        "error": "Expected tool name and argument object",
                    }
                    self.journal.emit(
                        "protocol.rejected",
                        env=self.env,
                        id=msg["id"],
                        error=reply["error"],
                        **(
                            {
                                "request": msg,
                                "response": reply,
                                "json_decode_s": json_decode_s,
                            }
                            if self.journal.full_trace
                            else {}
                        ),
                    )
                    await send(writer, reply)
                    continue
                task = asyncio.create_task(handle(msg, media, json_decode_s))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
        except (EOFError, ValueError, ConnectionError) as exc:
            if isinstance(exc, ValueError):
                self.journal.emit("protocol.rejected", env=self.env, error=str(exc))
            if (
                self.worker
                and self.worker.monitor
                and not self.worker.stopping
                and self.state == "running"
            ):
                try:
                    await asyncio.wait_for(
                        asyncio.shield(self.worker.monitor), timeout=2
                    )
                except TimeoutError:
                    async with self.lock:
                        self.fail(
                            "unknown",
                            "Policy socket disconnected while the process remained alive",
                        )
            elif self.worker is None and self.state == "running":
                self.fail("unknown", "Policy socket disconnected")
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            writer.close()
            self.writer = None

    def result(self):
        has_feedback = "frame" in self.feedback or not self.error
        check_success = self.feedback["success"] if has_feedback else None
        success = check_success
        if self.phase == "exam":
            success = bool(check_success and self.declaration and self.declaration["status"] == "done")
        if self.error:
            success = False if self.failure_kind in ("policy", "physics", "runtime") else None
        return {
            "env": self.env,
            "seed": self.seed,
            "phase": self.phase,
            "reason": self.reason,
            "error": self.error,
            "valid": self.failure_kind in (None, "physics", "runtime")
            or (self.phase == "exam" and self.failure_kind == "policy"),
            "failure_kind": self.failure_kind,
            "runner": self.worker.diagnostics() if self.worker else [],
            "exit_code": self.worker.returncode if self.worker else None,
            "tools": dict(self.journal.by_env[self.env]),
            "used": self.used,
            "limit": self.limit,
            "wall_limit_s": self.wall_limit_s,
            "wall_s": (self.closed_at if self.closed_at is not None else self.clock())
            - self.started,
            "simulation_s": self.simulation_s if self.has_simulation_clock else None,
            "action_simulation_s": self.action_simulation_s
            if self.has_simulation_clock
            else None,
            "score": self.feedback["score"] if has_feedback else None,
            "max_score": self.max_score,
            "check_success": check_success,
            "success": success,
            **({"score_frame": self.peak["frame"]} if self.failure_kind in ("physics", "runtime") else {}),
            "declaration": self.declaration,
            "declaration_source": self.declaration_source,
            "terminal_observation_ref": self.limit_ref,
            "recordings": self.recordings,
            "attempts": self.attempts,
            "auto_frozen": self.auto_frozen,
            "model_usage": self.model_usage,
            "policy_events": self.policy_events,
            "policy_model_attempts": list(self.external.records.values()),
            "observation_spec": self.effective_observation_spec,
            "observation_negotiated": self.observation_negotiated,
        }

    def episode_row(self):
        return {
            "world_id": self.feedback["world_id"],
            "env_id": self.env,
            "episode_id": self.generation,
            "seed": self.seed,
        }

    async def record_frame(self, row, executed_action):
        settings = getattr(self.backend, "recording", {})
        if not settings.get("enabled"):
            return
        if self.submission and not settings.get("live_preview"):
            return
        terminal = bool(self.submission and self.submission["remaining"] == 1)
        sample = terminal or self.episode_ticks % settings.get("every_n_steps", 1) == 0
        self.episode_ticks += 1
        if sample:
            metadata = {
                **self.episode_row(),
                "frame": row["frame"],
                "simulation_time_s": row["simulation_time_s"],
                "action_id": executed_action["id"] if executed_action else None,
                "used": self.used,
            }
            await self.backend.invoke(self.env, "datasets.save", metadata={"rows": [metadata]}, force=True)
            self.recorded_frames += 1

    async def seal_recording(self, reason):
        if self.recorded_frames:
            outcome = {
                **self.episode_row(),
                "reason": reason,
                "score": self.feedback["score"],
                "success": self.result()["success"] if self.state == "closed" else self.feedback["success"],
                "frames": self.recorded_frames,
            }
            await self.backend.invoke(self.env, "datasets.finish_episodes", outcomes=[outcome])
            generation_dir = self.journal.directory / "recordings" / f"generation-{self.generation}"
            path = getattr(self.backend, "recording_path", None)
            if path is None:
                path = (generation_dir / "frames").relative_to(self.journal.directory).as_posix()
            segment = {**outcome, "path": path}
            generation_dir.mkdir(parents=True, exist_ok=True)
            atomic_json(generation_dir / f"sealed-{self.env}.json", segment)
            self.recordings.append(segment)
            self.journal.emit("recording.sealed", env=self.env, **segment)
            self.recorded_frames = 0
            if self.state == "closed":
                self.save_seed()

    async def accept_frame(self, row, action, *, control_tick=True):
        previous_time = self.feedback.get("simulation_time_s")
        current_time = row.get("simulation_time_s")
        delta = None
        if previous_time is not None and current_time is not None:
            delta = current_time - previous_time
            if delta < 0:
                raise RuntimeError(
                    "Native simulation clock regressed during a step"
                )
            self.has_simulation_clock = True
            self.simulation_s += delta
        if "instruction" not in row and "instruction" in self.feedback:
            row = {**row, "instruction": self.feedback["instruction"]}
        self.remember_score(self.feedback)
        if row.get("score") is not None and not math.isfinite(row["score"]):
            raise RolloutPhysicsFailure("Non-finite Check score")
        self.remember_score(row)
        self.feedback = row
        rejected = row.get("rejected")
        failed_arms = row.get("ik_failed_arms")
        executed = action if action and not (rejected or failed_arms) else None
        if action:
            if "decoded_action" in row and self.journal.full_trace:
                self.journal.emit("action.decoded", env=self.env, id=action["id"],
                                  generation=self.generation, **row["decoded_action"])
            if row.get("navigation"):
                action["navigation"] = row["navigation"]
            if failed_arms:
                action["ik_failed_arms"] = failed_arms
        check = {}
        if executed:
            self.used += 1
            score = row["score"]
            if score is not None and (self.max_score is None or score > self.max_score):
                self.max_score = score
            check = {"seed": self.seed, "score": score, "check_success": row["success"]}
            if not action["executed"]:
                action["first_control_frame"] = row["frame"]
            action["executed"] += 1
            action["remaining"] -= 1
            if delta is not None:
                self.action_simulation_s += delta
        if control_tick and self.state == "running":
            self.journal.emit(
                "action.step" if executed else "control.idle",
                env=self.env,
                **({"id": action["id"]} if action else {}),
                generation=self.generation,
                used=self.used,
                frame=row["frame"],
                simulation_time_s=current_time,
                simulated_dt_s=delta,
                **check,
            )
        if action is not None:
            action["awaiting_ack"] = False
        await self.record_frame(row, executed)
        if executed and self.used == self.limit:
            expired = self.phase == "exam" and self.deadline is not None and self.clock() >= self.deadline
            reason = "wall_limit" if expired else "step_limit"
            await self.complete_action(interrupted=reason, rejected=rejected)
            await self.limit_reached(reason)
        elif action and (rejected or failed_arms or action["remaining"] == 0):
            await self.complete_action(rejected=rejected)


async def drive(lanes, backend, lock, hz=None):
    """Compatibility entry point for callers supplying the shared lane lock."""
    from .exam_manager import ExamManager
    await ExamManager.drive(lanes, backend, hz)
