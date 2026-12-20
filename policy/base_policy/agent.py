"""Practice scores candidate procedures. Each exam seed plans from inherited experience."""

import json
from pathlib import Path

import yaml

from plugin.RoboRSIBench.policy.base_policy import BasePolicy

STAGES = yaml.safe_load(Path(__file__).with_name("stages.yml").read_text(encoding="utf-8"))


def save(path, text):
    pending = path.with_suffix(".tmp")
    pending.write_text(text)
    pending.replace(path)


class Policy(BasePolicy):
    def __init__(self, interface):
        super().__init__(interface)
        self.memory = Path("experience.json")
        self.experience = (
            json.loads(self.memory.read_text()) if self.memory.exists() else []
        )
        self.notes_file = Path("practice-notes.txt")
        self.notes = self.notes_file.read_text() if self.notes_file.exists() else ""
        self.plan = None

    async def decide(self, observation, images):
        if observation["phase"] == "practice":
            return await self.practice(observation, images)
        return await self.exam(observation, images)

    async def practice(self, observation, images):
        if self.plan is None:
            proposal = await self.ask_model(
                observation,
                images,
                purpose="role",
                role_instructions=STAGES["practice"]["propose"],
                experience=self.experience,
                notes=self.notes,
            )
            if proposal.strip() == "FINISH":
                return {"tool": "finish", "args": {}}
            self.plan = proposal
        decision = await self.act(observation, images)
        if isinstance(decision, dict) and isinstance(decision.get("notes"), str):
            self.notes = decision["notes"]
            save(self.notes_file, self.notes)
        return decision

    def on_tool_result(self, observation, tool, args, result):
        if observation["phase"] == "practice" and tool in ("done", "give_up", "reset"):
            self.experience.append(
                {"procedure": self.plan, "closed_by": tool, "score": result}
            )
            save(
                self.memory,
                json.dumps(self.experience, ensure_ascii=False, indent=2) + "\n",
            )
            self.plan = None

    async def exam(self, observation, images):
        if self.plan is None:
            self.plan = await self.ask_model(
                observation,
                images,
                purpose="role",
                role_instructions=STAGES["exam"]["plan"],
                experience=self.experience,
                notes=self.notes,
            )
        return await self.act(observation, images)

    async def act(self, observation, images):
        return await self.ask_model(
            observation,
            images,
            role_instructions=STAGES[observation["phase"]]["act"],
            plan=self.plan,
            previous_result=self.last_result,
            notes=self.notes,
        )

    async def finalize(self):
        # The fixed policy loads these files on the next node. Never rewrite its entrypoint.
        if self.notes:
            save(self.notes_file, self.notes)
        if self.experience:
            save(self.memory, json.dumps(self.experience, ensure_ascii=False, indent=2) + "\n")
