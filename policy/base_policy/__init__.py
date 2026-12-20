"""所有评测策略继承 BasePolicy。"""

import asyncio
import json
from contextlib import suppress

from ...core.interface.observation import (
    assemble_observation,
    task_readings,
    rollout_selection,
)
from ...core.interface.wire import PolicyClient, ToolError
from .adapter import CartesianAdapter
from .prompts import PromptAdapter


class InfrastructureError(RuntimeError):
    """A required platform input, runtime, or service prevented the policy from proceeding."""


class BasePolicy:
    """Override decide() for a new strategy and finalize() to persist learned code."""

    adapter_type = CartesianAdapter
    prompt_adapter_type = PromptAdapter
    observation_spec = None
    rollout_observation = None

    def __init__(self, interface):
        self.interface = interface
        self.policy_config = dict(getattr(interface, "policy_config", None) or {})
        self.granted_observation = None
        self.adapter = self.adapter_type(interface)
        self.prompt_adapter = self.prompt_adapter_type()
        self.last_result = None
        self.navigation_images = []
        self._finalizer = None
        self._practice_judgment = None

    def default_rollout_request(self):
        """Return default per-rollout observe arguments for selective delivery."""
        cfg_rollout = self.policy_config.get("rollout_observation")
        grant = self.granted_observation or {}
        cameras = {name: spec for name, spec in grant.get("cameras", {}).items() if spec.get("rgb")}
        head = next((name for name, spec in cameras.items() if spec.get("role") == "head"), next(iter(cameras), None))
        preferred = self.observation_spec or {}
        defaults = {
            "fields": [field for field in grant.get("fields", [])
                       if field in preferred.get("fields", ("description", "qpos", "arms", "chassis", "kinematics"))],
            "cameras": {head: ["rgb"]} if head else {},
            "include": ["step_budget", "images"],
        }
        return {**defaults, **(cfg_rollout or self.rollout_observation or {})}

    async def handshake(self):
        """Discover the task's available fields immediately on connect."""
        if self.granted_observation is None:
            self.granted_observation = await self.interface.configure_observation({})
        return self.granted_observation

    def task_observation_keys(self):
        """Discover the current task's authorized data beyond robot and camera views."""
        available = getattr(self.interface, "policy_available_keys", ())
        if not isinstance(available, (list, tuple, set, frozenset)):
            return []
        cameras = (self.granted_observation or {}).get("cameras", {})
        return task_readings(available, cameras)

    async def observe(
        self,
        *,
        fields=None,
        cameras=None,
        include=None,
        task_keys=None,
        ref=None,
        capture_ref=False,
        request_id=None,
    ):
        """Selectively request observations within this policy's granted permissions."""
        options = {} if task_keys is None else {"task_keys": task_keys}
        selection, keys = self.observation_keys(fields=fields, cameras=cameras, include=include, **options)
        packet, blobs = await self.interface.read(keys, ref=ref, capture_ref=capture_ref,
                                                  encoded=True, request_id=request_id)
        return assemble_observation(selection, packet, blobs)

    def observation_keys(self, *, fields=None, cameras=None, include=None, task_keys=None):
        options = {k: v for k, v in {"fields": fields, "cameras": cameras, "include": include}.items()
                   if v is not None}
        try:
            selection, keys = rollout_selection(options or self.default_rollout_request(), self.granted_observation,
                                                robot=self.interface.robot, practice=self.interface.phase == "practice")
        except ValueError as exc:
            raise ToolError({"code": "PERMISSION_DENIED", "error": str(exc)}) from exc
        if task_keys is not None:
            requested = [task_keys] if isinstance(task_keys, str) else task_keys
            if not isinstance(requested, (list, tuple)) or any(not isinstance(key, str) for key in requested):
                raise ToolError({"code": "INVALID_REQUEST", "error": "Expected task observation paths"})
            allowed = set(self.task_observation_keys())
            for key in requested:
                if key not in allowed:
                    raise ToolError({"code": "PERMISSION_DENIED", "error": f"Task observation is not authorized: {key}"})
            selection["task_keys"] = list(dict.fromkeys(requested))
            keys.extend(selection["task_keys"])
        return selection, keys

    async def decide(self, observation, images):
        return await self.ask_model(
            observation, images, previous_result=self.last_result
        )

    async def ask_model(self, observation, images=(), *, purpose="decision", **context):
        """Use the policy's prompt adapter with the metered Codex gateway."""
        system, user = self.prompt_adapter.messages(
            observation, purpose=purpose, **context
        )
        if images and "attachments" in observation:
            images = [
                image
                for image, info in zip(images, observation["attachments"], strict=True)
                if info["field"] == "rgb"
            ]
        result, _ = await self.interface.call(
            "model.call",
            {
                "prompts": {"system": system["content"]},
                "text": user["content"],
                "response_format": "json" if purpose == "decision" else "text",
            },
            images=[*images, *self.navigation_images] if purpose == "decision" else images,
        )
        return result

    async def finalize(self):
        """Save learned code in the working directory before submitting."""

    async def on_finalizing(self, notice):
        """Handle the host's practice grace period after the interaction has stopped."""
        await self.submit()

    async def on_exam_finalizing(self, notice):
        """Make one explicit declaration from the frozen public scene."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + notice["remaining_seconds"]
        if notice["remaining_seconds"] <= 0:
            return
        try:
            async with asyncio.timeout_at(deadline):
                grant = self.granted_observation
                cameras = {name: ["rgb"] for name, profile in grant["cameras"].items() if profile.get("rgb")}
                task_keys = self.task_observation_keys()
                observation, images = await self.observe(
                    fields=grant["fields"], cameras=cameras, ref=notice["observation_ref"],
                    **({"task_keys": task_keys} if task_keys else {}),
                )
                observation.pop("prompts", None)
                manifest, references = await self.interface.call("resource.images")
                if references:
                    observation["task_reference_images"] = manifest["images"]
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return
                decision, _ = await self.interface.call("model.call", {
                    "role": "exam_final_review",
                    "prompts": {"system": (
                        "Review the frozen public evidence against the task instruction. "
                        "Return a JSON object with status done if the evidence supports all requirements, "
                        "or give_up otherwise, and a brief reason. Frozen camera views follow attachment "
                        "order. Any task reference images follow in their listed order."
                    )},
                    "text": json.dumps(observation),
                    "response_format": "json",
                    "timeout_s": min(3600, remaining),
                    "no_retry": True,
                }, images=[*images, *references])
                if isinstance(decision, dict) and decision.get("status") in ("done", "give_up"):
                    args = {"seed_mode": "same"}
                    if isinstance(decision.get("reason"), str):
                        args["reason"] = decision["reason"]
                    await self.interface.call(decision["status"], args)
        except TimeoutError:
            # The host closes the seed and records an unsubmitted review.
            return

    def on_tool_result(self, observation, tool, args, result):
        """Handle a successful tool reply before the next observation or submission."""

    def remember_practice_judgment(self, status, generation, reason=None):
        """Carry a native attempt declaration through reset to the eventual finish."""
        if status not in ("done", "give_up"):
            return
        previous = self._practice_judgment or {}
        if status == "give_up" and previous.get("status") == "done":
            return
        judgment = {"status": status}
        if generation is not None:
            judgment["generation"] = generation
        if isinstance(reason, str) and reason:
            judgment["reason"] = reason
        self._practice_judgment = judgment

    async def submit(self, declaration=None, *, fallback_source=None):
        if self._finalizer is None:
            self._finalizer = asyncio.create_task(self.finalize())
        await asyncio.shield(self._finalizer)
        declaration = declaration or self._practice_judgment
        if not declaration and fallback_source:
            declaration = {"declaration_source": fallback_source}
        if declaration:
            return await self.interface.call("finish", declaration)
        return await self.interface.call("finish")

    async def interact(self):
        while True:
            observation, images = await self.observe()
            try:
                view = self.prompt_adapter.decision_view(
                    self.adapter.decision_view(observation)
                )
                decision = await self.decide(view, images)
                if (
                    not isinstance(decision, dict)
                    or not isinstance(decision.get("tool"), str)
                    or not isinstance(decision.get("args"), dict)
                ):
                    self.last_result = {
                        "error": "Expected a tool name and argument object"
                    }
                    continue
                if decision["tool"] == "finish" and observation["phase"] == "practice":
                    await self.submit(decision["args"])
                    return
                try:
                    tool, args = await self.adapter.translate(
                        decision["tool"], decision["args"], observation
                    )
                except ValueError as exc:
                    self.last_result = {"error": str(exc)}
                    continue
                self.navigation_images = []
                self.last_result, media = await self.interface.call(
                    tool,
                    args,
                )
                if tool == "navigation.map":
                    self.navigation_images = media
                if observation["phase"] == "practice" and tool in ("done", "give_up"):
                    self.remember_practice_judgment(tool, observation.get("generation"))
                self.on_tool_result(observation, tool, args, self.last_result)
            except ToolError as exc:
                self.last_result = exc.reply
                if exc.reply.get("code") == "STEP_LIMIT":
                    await asyncio.Future()  # The host also pushes the phase transition.
                continue
            if observation["phase"] == "exam" and decision["tool"] in {
                "done",
                "give_up",
            }:
                return

    async def run(self):
        interaction = asyncio.create_task(self.interact())
        event = asyncio.create_task(self.interface.events.get())
        try:
            done, _ = await asyncio.wait(
                (event, interaction), return_when=asyncio.FIRST_COMPLETED
            )
            if interaction in done and (event not in done or event.result()["event"] != "finalizing"):
                return await interaction
            notice = event.result()
            received = asyncio.get_running_loop().time()
            interaction.cancel()
            with suppress(asyncio.CancelledError, ToolError):
                await interaction
            if notice["event"] == "finalizing":
                if self.interface.phase == "exam":
                    remaining = notice["remaining_seconds"] - (asyncio.get_running_loop().time() - received)
                    await self.on_exam_finalizing({**notice, "remaining_seconds": max(0, remaining)})
                else:
                    await self.on_finalizing(notice)
            elif notice["event"] == "disconnected":
                raise InfrastructureError("Exam host disconnected")
        finally:
            tasks = [interaction, event]
            if self._finalizer is not None:
                tasks.append(self._finalizer)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def run_policy(
    policy_type, socket_path=None, *, connection=None, receipt_connection=None, policy_config=None
):
    if not issubclass(policy_type, BasePolicy):
        raise TypeError("A RoboRSIBench policy must inherit BasePolicy")
    reader, writer = await asyncio.open_unix_connection(socket_path, sock=connection)
    client = PolicyClient(reader, writer, policy_config=policy_config)
    try:
        if receipt_connection is not None:
            receipt_reader, receipt_writer = await asyncio.open_unix_connection(sock=receipt_connection)
            client.receipt_client = PolicyClient(receipt_reader, receipt_writer)
        policy = policy_type(client)
        await policy.handshake()
        await policy.run()
    finally:
        await client.close()
