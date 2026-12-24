"""Only reviewed skills and short evidence notes belong to workspace experience."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

TOPICS = {
    "search.md": "Search: finding the object before anything else",
    "navigation.md": "Navigation: the odom frame, standoff and approach poses",
    "mobile-grasp.md": "Mobile grasping",
    "time-budget.md": "Time budget",
    "isaac-operations.md": "Simulator operations",
}


class Library:
    def __init__(self, prompts, exam):
        self.root = Path.cwd()
        self.exam = exam
        scoped = prompts.get("experience_dirs", {}).get("skills", "skills")
        self.directory = self.root / scoped / "behavior/skill-library"
        if not self.directory.resolve().is_relative_to(self.root / "skills"):
            raise ValueError("Invalid experience directory")
        if not exam:
            self.directory.mkdir(parents=True, exist_ok=True)
            for name, title in TOPICS.items():
                path = self.directory / name
                if not path.exists():
                    path.write_text(f"# {title}\n", encoding="utf-8")
        if exam:
            for path in (self.root / "skills").glob(
                "**/behavior/frozen-manifest.sha256"
            ):
                if path.read_text(encoding="utf-8") != self.manifest(
                    path.parent / "skill-library"
                ):
                    raise RuntimeError("Frozen skill library changed")
        self.frozen = self.contents()
        self.digest = hashlib.sha256(
            json.dumps(self.frozen, sort_keys=True).encode()
        ).hexdigest()

    def contents(self):
        data = {}
        for path in sorted(
            (self.root / "skills").glob("**/behavior/skill-library/*.md")
        ):
            if path.name in TOPICS and path.resolve().is_relative_to(
                self.root / "skills"
            ):
                data[str(path.relative_to(self.root))] = path.read_text(
                    encoding="utf-8"
                )
        return data

    def read(self):
        current = self.contents()
        if self.exam and current != self.frozen:
            raise RuntimeError("Frozen skill library changed")
        return current

    def save(self, task, seed, evidence, updates):
        if self.exam:
            raise RuntimeError("Frozen skill library")
        existing = "\n".join(self.read().values())
        added = []
        for item in updates:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("topic"), str)
                or item["topic"] not in TOPICS
            ):
                continue
            index = item.get("attempt")
            if type(index) != int or not 1 <= index <= len(evidence):
                continue
            run = evidence[index - 1]
            trigger, snippet, note = (
                str(item.get(k, "")).strip() for k in ("trigger", "snippet", "evidence")
            )
            if not trigger or not note or trigger in existing:
                continue
            source = run["source"]
            if snippet:
                start = source.find(snippet)
                if start < 0 or not run["ok"] or snippet in existing:
                    continue
                line = source.count("\n", 0, start) + 1
                if not any(
                    line <= n <= line + snippet.count("\n") for n in run["lines"]
                ):
                    continue
            date = datetime.now(UTC).date()
            label = "Trigger" if snippet else "Note"
            block = f"\n## {label} — {trigger}\n\n"
            if snippet:
                block += f"```python\n{snippet}\n```\n\n"
            block += (
                f"Evidence — {note}\n\nSource — {task}, seed {seed}, attempt {index}, "
                f"generation {run['generation']}, {date}, program {run['sha256']}, "
                f"frame {run['frame']}, executed steps {run['steps']}.\n"
            )
            path = self.directory / item["topic"]
            with path.open("a", encoding="utf-8") as stream:
                stream.write(block)
            existing += block
            added.append(trigger)
        return added

    @staticmethod
    def manifest(directory):
        return "".join(
            f"{hashlib.sha256((directory / name).read_bytes()).hexdigest()}  {name}\n"
            for name in TOPICS
        )

    def seal(self):
        if self.exam:
            raise RuntimeError("Frozen skill library")
        (self.directory.parent / "frozen-manifest.sha256").write_text(
            self.manifest(self.directory), encoding="utf-8"
        )
