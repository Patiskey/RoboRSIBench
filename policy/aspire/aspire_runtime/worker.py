"""One model handle and disposable program per assigned seed."""

import asyncio
import inspect
import re
import time
from pathlib import Path

from cap_harness import contracts
from cap_harness.runtime import _SAFE_BUILTINS, _SAFE_CONSTRUCTORS

from plugin.RoboRSIBench.policy.base_policy import ToolError

from . import ROOT
from .bridge import Bridge
from .motion import registry_for
from .navigation import Adapter
from .program import Executor, Program, encode, parse, public, snapshot


def template(name):
    return (ROOT / "prompts" / name).read_text(encoding="utf-8")


async def inputs(api):
    workspace = Path.cwd()
    docs = {
        name: (workspace / "prompts" / f"{name}.md").read_text(encoding="utf-8")
        for name in (
            "protocol",
            "instruction",
            "environments",
            "embodiments",
            "sensors",
        )
    }
    resources = [
        str(path.relative_to(workspace))
        for path in sorted((workspace / "resources").rglob("*"))
        if path.is_file()
    ]
    keys = [
        k
        for k in (
            "exam/prompts",
            "exam/instruction",
            "exam/seed",
            "exam/generation",
            "exam/step_budget",
            "exam/tools",
        )
        if k in api.policy_available_keys
    ]
    data = (await api.read(keys)).result
    return {
        "docs": docs,
        "language": data.get("exam/instruction", docs["instruction"]),
        "resources": resources,
        "prompts": data.get("exam/prompts", {}),
        "seed": data.get("exam/seed"),
        "generation": data.get("exam/generation"),
        "tools": data["exam/tools"],
        "budget": data["exam/step_budget"],
    }


def deadline(context, started, params):
    wall = re.search(
        r"wall time limit is ([\d.]+) seconds",
        context["docs"]["protocol"],
        re.IGNORECASE,
    )
    limits = [float(wall[1])] if wall else []
    if params.get("wall_seconds"):
        limits.append(float(params["wall_seconds"]))
    return started + min(limits, default=float("inf"))


async def coding(api, handle, system, prompt, seconds, images=()):
    timeout = min(1800, seconds)
    result = (
        await api.model.coding(
            handle=handle,
            system=system,
            prompt=prompt,
            timeout_s=timeout,
            images=images,
        )
    ).result
    if result.get("timed_out"):
        raise ValueError(f"Model turn timed out after {timeout:g}s")
    if result.get("returncode") not in (None, 0):
        raise ValueError(
            f"Model turn failed: {result.get('failure_kind') or result.get('stderr', '')[-500:]}"
        )
    return parse(result["output"])


def api_docs(registry):
    signatures = [
        spec.documented_signature for spec in registry.all_specs(public_only=True)
    ]
    signatures.append(
        "behavior.get_controller_metadata(): base_pose is (x, y, yaw). "
        "arm_base_poses maps each available arm name to a Pose in odom. "
        "Use metadata['arm_base_poses'][arm].position for xyz, even when displayed as JSON."
    )
    signatures.extend(
        name + str(inspect.signature(cls)) for name, cls in _SAFE_CONSTRUCTORS.items()
    )
    for name in (
        "TaskContext",
        "Observation",
        "CameraObservation",
        "RobotState",
        "SegmentationSet",
        "Segmentation",
        "PointCloud",
        "ObjectGeometry",
        "LocalizationResult",
        "GraspSet",
        "GraspCandidate",
        "IKResult",
        "PlanResult",
        "ExecutionResult",
        "StepResult",
    ):
        signatures.append(
            name + " fields " + ", ".join(getattr(contracts, name).__annotations__)
        )
    signatures.append(
        "Builtins " + ", ".join(k for k in _SAFE_BUILTINS if not k.startswith("_"))
    )
    return "\n".join(signatures)


class Worker:
    def __init__(self, api, context, library, params, end):
        self.api, self.context, self.library = api, context, library
        self.params, self.end = params, end
        self.exam = api.phase == "exam"
        self.reserve = 3 if self.exam else float(params.get("summary_seconds", 90))
        if self.end != float("inf"):
            self.reserve = min(
                self.reserve, max(1, (self.end - time.monotonic()) * 0.2)
            )
        self.task = context["prompts"].get("task_name", "current task")
        self.seed = context["seed"]
        self.program = Program()
        self.runs = []
        self.feedback = "Start from an empty program."
        self.terminal = None
        self.declared = False
        self.fresh_scene = False

    def restore(self, saved):
        """Restore the submitted program and public evidence, never a live executor."""
        from .program import HEADER, FOOTER

        runs = saved["runs"]
        latest = runs[-1]
        program = Program()
        body = latest["source"].removeprefix(HEADER).removesuffix(FOOTER)
        for block in re.split(r"\n(?=# Code block \d+: )", body):
            program.change({"action": "append", "code": block}, False)
        if program.digest != latest["sha256"]:
            raise ValueError("ASPIRE program checkpoint does not match its digest")
        # An interrupted program may have no verification event. It cannot
        # supply evidence for a verified skill snippet.
        for run in runs:
            run.setdefault("ok", False)
            run.setdefault("frame", None)
            run.setdefault("lines", [])
            run.setdefault("calls", [])
            run.setdefault("steps", 0)
        self.program = program
        self.runs = runs
        self.feedback = {
            "continuation": "The simulator restarted at the same seed. The step budget is cumulative. "
                            "Use the restored program and feedback to continue. The scene is at its initial pose.",
            "last": {k: v for k, v in latest.items() if k != "source"},
            "history": [{k: r.get(k) for k in ("attempt", "diagnosis", "error", "steps")} for r in runs[:-1]],
        }
        self.fresh_scene = True

    @property
    def seconds(self):
        return self.end - time.monotonic() - self.reserve

    async def setup(self):
        self.bridge = Bridge(self.api, self.end - self.reserve)
        self.adapter = await asyncio.to_thread(
            Adapter, self.bridge, self.task, self.context["language"]
        )
        registry = await asyncio.to_thread(registry_for, self.adapter)
        self.executor = Executor(registry)
        self.docs = api_docs(registry)
        self.controller = await asyncio.to_thread(self.adapter.get_controller_metadata)

    async def execute(self, code, reply):
        if self.runs and not self.exam and not self.fresh_scene:
            previous = (
                await self.api.reset(seed_mode="same", include_settled_attempt=True)
            ).result
            self.runs[-1]["settlement"] = previous
            self.context = await inputs(self.api)
            if self.context["seed"] != self.seed:
                raise RuntimeError("Unexpected seed change during same-seed replay")
            if self.seconds <= 0 or self.context["budget"]["remaining"] <= 0:
                return
            await self.setup()
        self.fresh_scene = False
        run = {
            "attempt": len(self.runs) + 1,
            "generation": self.context["generation"],
            "action": reply["action"],
            "source": self.program.source,
            "sha256": self.program.digest,
            "diagnosis": reply.get("diagnosis", ""),
            "skills": reply.get("skills", []),
        }
        await self.api.policy.record("program", run)
        self.adapter.receipts.clear()
        start = time.monotonic()
        result, lines = await asyncio.to_thread(
            self.executor.run,
            code,
            self.exam,
            min(self.seconds, float(self.params.get("program_seconds", 600))),
        )
        receipts = self.adapter.receipts
        self.terminal = self.bridge.terminal
        run.update(
            ok=result.ok,
            lines=lines,
            stdout=result.stdout[-4000:],
            result=public(result.result),
            error=public(result.error),
            calls=public(result.calls[-40:]),
            receipts=public(receipts[-10:]),
            steps=sum(
                r.get("executed_steps") or r.get("confirmed_steps") or 0
                for r in receipts
            ),
            frame=self.adapter.last.get("exam/frame"),
            elapsed_s=round(time.monotonic() - start, 3),
        )
        self.runs.append(run)
        self.feedback = {k: v for k, v in run.items() if k != "source"}
        if self.terminal:
            self.feedback["terminal"] = public(self.terminal)
        await self.api.policy.record("verification", self.feedback)

    def fallback(self, reason):
        return {
            "action": "give_up",
            "reason": reason,
            "summary": str(self.feedback)[-1500:],
        }

    async def run(self):
        self.handle = (
            await self.api.model.open(
                role="aspire-worker", agent="codex", sandbox="read-only"
            )
        ).result
        await self.setup()
        limit = int(self.params.get("max_attempts", 12 if self.exam else 15))
        errors = 0
        while self.seconds > 0 and errors < 3:
            if self.terminal:
                if not self.exam or self.terminal.get("code") != "STEP_LIMIT":
                    break
                self.end = min(
                    self.end,
                    time.monotonic() + self.terminal.get("remaining_seconds", 0),
                )
                if self.seconds <= 0:
                    break
            current, images = await asyncio.to_thread(snapshot, self.adapter)
            remaining = current["exam/step_budget"]["remaining"]
            final = (
                remaining <= 0
                or len(self.runs) >= limit
                or self.adapter.blocked
                or self.terminal is not None
            )
            library = self.library.read()
            prompt = "\n\n".join(
                [
                    "Phase " + self.api.phase,
                    *(
                        f"@<workspace>/prompts/{name}.md\n{text}"
                        for name, text in self.context["docs"].items()
                    ),
                    "Public resources " + str(self.context["resources"]),
                    "API\n" + self.docs,
                    "Controller " + encode(self.controller),
                    *(
                        [
                            "Use obs = get_observation() then obs.read(path) for "
                            "these paths only: " + str(self.adapter.special)
                            + ". Readings are frozen at that frame. Get a new observation to refresh."
                            " Other paths raise KeyError."
                        ]
                        if self.adapter.special
                        else []
                    ),
                    *(
                        [
                            "The last image is the explored map (env metres, right +x, up +y). "
                            "Red marks the base and heading, blue the travelled path. "
                            "Use RGB to identify landmarks. Read m = get_observation().read('sensor/navigation/map'). "
                            "m['cells'][row][col] is . free, + insufficient clearance, # obstacle, ? unknown. "
                            "Rows start at the bottom. A cell center in env is origin_m + "
                            "(col + 0.5, row + 0.5) * resolution_m. Transform [x, y, 0, 1] with "
                            "m['odom_from_env'] before calling behavior.base_pose_is_free or "
                            "behavior.navigate_to_pose in odom. Only use free cells for waypoints."
                        ]
                        if self.adapter.navigation_available
                        else []
                    ),
                    "Inherited library\n"
                    + "\n".join(f"{k}\n{v}" for k, v in library.items()),
                    "Complete current program\n" + self.program.source,
                    "Previous execution / repair feedback " + encode(self.feedback),
                    "Current public evidence " + encode(current),
                    f"Remaining steps {remaining}, wall seconds {self.seconds:.1f}, attempts left {limit - len(self.runs)}.",
                    "Declare done or give_up now. No further movement."
                    if final
                    else "Choose one next block, repair or final declaration.",
                ]
            )
            if self.seconds <= 0:
                break
            try:
                reply = await coding(
                    self.api,
                    self.handle,
                    template("subagent-prompt.md"),
                    prompt,
                    self.seconds,
                    images,
                )
                if reply.get("action") in ("done", "give_up"):
                    if not str(reply.get("reason", "")).strip():
                        raise ValueError(
                            "Give a specific reason based on the current evidence"
                        )
                    self.declared = True
                    return reply
                if final:
                    raise ValueError("Declaration required")
                if not self.exam and self.runs:
                    if "reset" not in self.context["tools"]:
                        raise ValueError("Same-seed reset is unavailable")
                    if (
                        reply.get("action") != "revise"
                        and self.runs[-1]["steps"] > remaining
                    ):
                        raise ValueError(
                            "Insufficient steps for replay. Shorten the program or declare."
                        )
                    if (
                        reply.get("action") == "repeat"
                        and sum(
                            r["action"] == "repeat"
                            and r["sha256"] == self.program.digest
                            for r in self.runs
                        )
                        >= 2
                    ):
                        raise ValueError("Repeat limit reached")
                code = self.program.change(reply, self.exam)
            except (
                KeyError,
                ValueError,
                TypeError,
                AttributeError,
                SyntaxError,
            ) as exc:
                self.feedback = (
                    f"Turn rejected without execution. Repair the response. {exc}"
                )
                errors += 1
                continue
            errors = 0
            await self.execute(code, reply)
        return self.fallback("Worker exhausted its time or repair budget")

    async def curate(self, handle, decision, settlement):
        if self.exam:
            raise RuntimeError("Exam skills are frozen")
        payload = {
            "task": self.task,
            "seed": self.seed,
            "decision": decision,
            "settlement": settlement,
        }
        # Keep full source for snippet verification locally, compact the model transcript.
        transcript = []
        for run in self.runs:
            transcript.append(
                {
                    k: v
                    for k, v in run.items()
                    if k not in ("source", "calls", "receipts", "lines")
                }
            )
            transcript[-1]["calls"] = [
                (c["tool"], c["ok"], c["failure_code"]) for c in run["calls"]
            ]
        prompt = (
            encode(payload)
            + "\n"
            + encode(transcript)
            + "\nLast complete source\n"
            + self.program.source
            + "\nCurrent library\n"
            + "\n".join(self.library.read().values())
        )
        # The worker leaves time for curation, but the coordinator can use
        # any remaining wall time under the same turn limit as the worker.
        seconds = self.end - time.monotonic() - 1
        updates = {}
        if seconds > 0:
            try:
                updates = await coding(
                    self.api, handle, template("main-agent-prompt.md"), prompt, seconds
                )
            except (ToolError, ValueError, KeyError, TypeError) as exc:
                updates = {"summary": f"Coordinator unavailable: {exc}"}
        entries = updates.get("entries") or []
        added = self.library.save(
            self.task,
            self.seed,
            self.runs,
            entries if isinstance(entries, list) else [],
        )
        await self.api.policy.record(
            "verification",
            dict(
                **payload,
                added=added,
                summary=updates.get("summary", "No coordinator time remaining"),
            ),
        )
