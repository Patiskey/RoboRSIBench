"""Compose RoboRSIBench system & user prompts atop upstream ``rpent.prompt`` builders."""

from __future__ import annotations

import json
from typing import Any

from rpent.prompt import evaluate as upstream_evaluate
from rpent.prompt import explore as upstream_explore
from rpent.prompt.utils import format_prompt

from . import ROOT


def _template(name: str) -> str:
    return (ROOT / "prompts" / name).read_text(encoding="utf-8").strip()


def build_explorer_system_prompt(*, has_sam3: bool) -> str:
    """Build Playground explorer prompt reusing upstream ``rpent.prompt.explore``."""
    sections = upstream_explore.system_prompt(
        runtime=(
            "You operate inside RoboRSIBench via MCP server `rpent`. "
            "Do NOT attempt to write durable memory files directly; focus on solving "
            "the task cleanly and accurately. A dedicated curator updates 3-layer memory "
            "after RoboRSIBench settles this attempt and reveals its true score."
        ),
        perception=(
            "All 3D coordinates returned by `sample_world_xyz`, `query_world_map`, "
            "`back_project`, and robot state live in the `odom` metric frame (metres, "
            "OpenCV optical camera convention)."
            + (
                " Optional SAM3 `segment` is active and metered; confirm every mask "
                "overlay visually before trusting its 3D median."
                if has_sam3
                else " Pure calibrated RGB-D mode is active (no SAM3): inspect RGB frames "
                "and query 3D surface points via `sample_world_xyz`, `query_world_map`, "
                "or `back_project`."
            )
        ),
        # Override upstream's native solved() section with RoboRSIBench autonomous protocol.
        success=None,
    )
    sections["SUCCESS AND REPORTING (ROBORSIBENCH)"] = _template("explorer.md")
    return format_prompt(sections)


def build_exam_system_prompt(*, has_sam3: bool) -> str:
    """Build Exam prompt reusing upstream ``rpent.prompt.evaluate``."""
    sections = upstream_evaluate.system_prompt(
        runtime=(
            "You operate inside a frozen RoboRSIBench Exam episode via MCP server `rpent`. "
            "All inherited memory under `lessons/**/rpent/` is strictly read-only. "
            "Never restart or reset."
        ),
        perception=(
            "All 3D coordinates from `sample_world_xyz`, `query_world_map`, and "
            "`back_project` live in `odom` metres (OpenCV optical cameras)."
            + (
                " Optional SAM3 `segment` is active; verify mask overlays visually."
                if has_sam3
                else " Pure calibrated RGB-D mode is active; use `sample_world_xyz`, "
                "`query_world_map`, and `back_project` directly on fresh observations."
            )
        ),
        success=None,
    )
    sections["SUCCESS AND REPORTING (ROBORSIBENCH EXAM)"] = _template("exam.md")
    return format_prompt(sections)


def build_curator_system_prompt(
    *, suite: str, regime: str, task_id: str, cell: str, seed: str
) -> str:
    """Build post-settlement Playground curator prompt embedding upstream proposal YAML."""
    frontmatter = upstream_explore.proposal_frontmatter(
        suite=suite,
        regime=regime,
        task_id=task_id,
        cell=cell,
        seed=seed,
    )
    return _template("curator.md") + "\n\n## Upstream RPent YAML Frontmatter Specification\n\n" + frontmatter


def build_episode_user_prompt(
    *,
    phase: str,
    context: dict[str, Any],
    embodiment_summary: dict[str, Any],
    memory_overview: str,
    initial_state: dict[str, Any],
    continuation_note: dict[str, Any] | None = None,
) -> str:
    """Assemble the initial user prompt carrying all 5 platform docs, memory index, and step-0 state."""
    task_section = [
        f"Phase: `{phase}` | Task: `{context['task_id']}` | Seed: `{context['seed']}` | "
        f"Generation: `{context['generation']}`",
        f"Step budget: `{json.dumps(context['budget'], ensure_ascii=False)}`",
        *(
            f"@<workspace>/prompts/{name}.md\n{text}"
            for name, text in context["docs"].items()
        ),
        "### Public Resources\n" + json.dumps(context["resources"], ensure_ascii=False),
        "### Embodiment Capabilities\n"
        + json.dumps(embodiment_summary, ensure_ascii=False, indent=2),
        "### Inherited & Local 3-Layer RPent Memory (Read-Only)\n" + memory_overview,
        "### Step-0 Observation Metadata\n"
        + json.dumps(initial_state, ensure_ascii=False, indent=2),
    ]
    if continuation_note is not None:
        task_section.append(
            "### Resumed Continuation State\n"
            + json.dumps(continuation_note, ensure_ascii=False, indent=2)
        )

    begin = (
        "Inspect the attached step-0 camera images and any relevant memory leaves via "
        "`read_text_file`, verify object locations in the current scene using `odom` 3D "
        "queries, execute guarded actions toward the first unmet subgoal, and call "
        "`finish(status='done'|'give_up', summary=...)` once you have verified the final "
        "outcome."
    )
    return format_prompt({"TASK": "\n\n".join(task_section), "BEGIN": begin})
