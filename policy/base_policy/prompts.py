"""Render only the bench material delivered for the current lane."""

import json
import re
from functools import cache
from pathlib import Path

import yaml


@cache
def policy_templates():
    return yaml.safe_load(Path(__file__).with_name("prompts.yml").read_text(encoding="utf-8"))


def is_platform_task(task: str) -> bool:
    """Recognize the five-document host's task block in the legacy string field."""
    return task.startswith("# Task ") and "\n# Embodiments\n" in task


def _relative_paths(text: str) -> str:
    return re.sub(r"(?<![\w/])(?:<workspace>/|\./)resources/", "resources/", text)


def supplemental_instruction(instruction: str | None, task: str) -> str:
    """Keep live instructions missing from the task, including updates after a reset."""
    if not instruction:
        return ""
    # Compare public path spellings without rewriting either document.
    rendered = _relative_paths(task)
    platform = is_platform_task(task)
    if platform:
        rendered = rendered.partition("\n\n")[2].split("\n\n# Environment", 1)[0]
    goal = _relative_paths(instruction)
    if not platform and rendered.startswith("Mode: "):
        # Legacy templates put the entire live instruction before the budget.
        assignment = rendered.partition(". Task: ")[2]
        covered = assignment.startswith((goal + " Control-frame budget:", goal + " Action-step budget:"))
        return "" if covered else instruction
    body, marker, paths = goal.rpartition(" Task reference files are in ")
    if marker and paths.endswith(".") and all(
        path.startswith("resources/") and re.search(r"(?<![\w/])" + re.escape(path) + r"(?![\w/-]|\.\w)", rendered)
        for path in paths[:-1].split(", ")
    ):
        goal = body
    if platform:
        # A shorter instruction after reset can be a substring of an older one.
        return "" if goal == rendered.partition("\n\n## Public references\n")[0] else instruction
    return "" if goal and goal in rendered else instruction


def without_assignment_line(protocol: str, instruction: str) -> str:
    """Older phase templates repeat the inline assignment in a dedicated bullet."""
    return protocol.replace(f"- **Task Instruction**: `{instruction}`\n", "", 1)


def inline_protocol(protocol: str) -> str:
    """Tool-only prompts carry the documents inline and cannot open workspace files."""
    return protocol.replace(
        "Read the five current task documents in @<workspace>/prompts.",
        "Use the current documents from @<workspace>/prompts included in this message.",
    ).replace("See @<workspace>/prompts/instruction.md", "See the task in this message")


def _model_observation(observation, task):
    """The current task text is already in the user message."""
    state = {k: v for k, v in observation.items() if k != "prompts"}
    instruction = state.get("instruction")
    if instruction and not supplemental_instruction(instruction, task):
        del state["instruction"]
    return state


class PromptAdapter:
    def decision_view(self, observation):
        hints = policy_templates()["decision"]
        if observation["phase"] == "practice":
            hints += " " + policy_templates()["practice_notes"]
        return {**observation, "prompts": {**observation["prompts"], "decision": hints}}

    def messages(
        self, observation, *, purpose="decision", role_instructions="", **context
    ):
        """Provider-neutral text messages; pass camera images through the provider's image channel."""
        prompts = observation["prompts"]
        system = [inline_protocol(prompts["system"]) if is_platform_task(prompts["task"]) else prompts["system"]]
        if purpose == "decision":
            if "decision" not in prompts:
                prompts = self.decision_view(observation)["prompts"]
            system.append(prompts["decision"])
        elif purpose == "finalize":
            if observation["phase"] != "practice":
                raise ValueError(
                    "Finalization prompts are only available during practice"
                )
            system.extend([prompts["finalize"], policy_templates()["finalize"]])
        elif purpose != "role":
            raise ValueError("Expected decision, finalize or role")
        if role_instructions:
            system.append(role_instructions)
        previous = context.get("previous_result")
        if isinstance(previous, dict) and isinstance(previous.get("observation"), dict):
            # Keep the receipt frame, budget and reference. Its prompts were delivered earlier.
            context["previous_result"] = {
                **previous,
                "observation": _model_observation(
                    previous["observation"], prompts["task"]
                ),
            }
        user = {
            **context,
            "task": prompts["task"],
            "observation": _model_observation(observation, prompts["task"]),
        }
        return [
            {"role": "system", "content": "\n\n".join(system)},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
        ]
