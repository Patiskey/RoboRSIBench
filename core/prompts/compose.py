"""Compose platform documents and policy messages from public task and observation data."""

import json
import re
from pathlib import Path
from string import Formatter

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
ROOT = PLUGIN_ROOT / "config/prompts"
SCENES = ("supermarket", "kitchen", "lab")


def _text(name, **fields):
    return (ROOT / name).read_text(encoding="utf-8").strip().format(**fields)


def _protocol(obs, config):
    phase = obs["phase"]
    playground = phase == "playground"
    if phase not in ("playground", "exam"):
        raise ValueError(f"Unknown phase: {phase}")
    limits = [config.get("wall_seconds")]
    if not playground:
        limits.append(config.get("exam_wall_seconds"))
    wall = min((limit for limit in limits if limit and limit > 0), default=None)
    common = _text(
        "platform/protocol/common.md",
        phase="Playground" if playground else "Exam",
        limit=obs["step_budget"]["limit"],
        scope="across all attempts on this task" if playground else "for this seed",
        wall=(f"The wall time limit is {wall} seconds, including inference and tool execution."
              if wall else "No task wall limit is configured. Individual calls can still time out."),
    )
    fields = {"finalize_seconds": config["finalize_seconds"]}
    tools = config.get("tools", ("done", "give_up", "reset", "finish"))
    if playground:
        fields["abandon"] = (
            " Use `give_up` when abandoning the attempt." if "give_up" in tools else ""
        )
        fields["seed_rule"] = (
            "Set `seed_mode` to `same` to retry this seed or `random` to draw a different seed."
            if len(set(config["playground_seeds"])) > 1 else
            "Set `seed_mode` to `same` to retry this seed."
        )
    else:
        fields["abandon"] = ", or `give_up` to abandon the seed" if "give_up" in tools else ""
    parts = [common, _text(f"platform/protocol/{phase}.md", **fields)]
    if playground:
        parts.append(_text("platform/protocol/finalize.md", **fields))
    return "\n\n".join(parts)


def _embodiments(obs, grant, embodiment):
    if "description" not in grant["fields"]:
        return "# Embodiments\n\nNo robot description is published for this session."
    if "joint_names" not in obs:
        return "# Embodiments\n\nNo joint description was supplied for this attempt."
    keys = ("robot_name", "embodiment", "joint_names", "joint_position_units", "control_dt_s",
            "control_groups", "arm_frames", "action_groups", "action_types", "velocity_limits")
    body = {key: obs[key] for key in keys if key in obs}
    robots = {f"robot/{obs.get('robot_name', 'robot')}": body}
    notes = []
    if obs.get("other_robots"):
        robots.update({
            f"robot/{name}": {k: robot[k] for k in ("joint_names", "embodiment") if k in robot}
            for name, robot in obs["other_robots"].items()
        })
        notes.append(
            "Use joint for the main robot and the advertised <robot_name>/joint for each auxiliary robot. "
            "One action can target several robots together. Use each robot's own joint order and mask. "
            "Omitted joints retain their previous targets. One shared control frame costs one step."
        )
    # Explicit embodiment is retained for old offline preview inputs only.
    guides = {
        "aloha_agilex": "aloha", "aloha-agilex": "aloha", "aloha-agilex-mobile": "aloha",
        "autobio-ur5e-2f85": "ur5e",
        "autobio-ur5e-dexhand-pipette": "ur5e-dexhand-pipette",
    }
    sections = {}
    for name, robot in robots.items():
        model = robot.get("embodiment", embodiment if robot is body else None)
        if guide := guides.get(model):
            sections.setdefault(guide, []).append(f"`{name}`")
    for guide, names in sections.items():
        notes.append(_text(f"platform/embodiments/{guide}.md", robots=", ".join(names)))
    if (body.get("action_groups", {}).get("chassis") == "twist"
            or "twist" in body.get("action_types", {}).get("chassis", {})):
        speeds = "Use the speed limits in the current navigation map when available."
        if limits := body.get("velocity_limits"):
            linear, angular = limits["linear_m_s"], limits["angular_rad_s"]
            speeds = (
                f"Limits are ±{linear:g} m/s and ±{angular:g} rad/s. "
                f"In clear space, start with {min(1.5, 0.75 * linear):g} m/s straight "
                f"or {min(0.8, 0.8 * angular):g} rad/s turning in place. Slow down near obstacles."
            )
        notes.append(_text("platform/embodiments/mobile.md", speeds=speeds))
    return _text(
        "platform/embodiments.md",
        description=json.dumps(robots, ensure_ascii=False, sort_keys=True, indent=2),
        conventions="\n\n".join(notes),
    ).rstrip()


def _sensors(obs, grant, task_keys):
    formats = {"rgb": "RGB (PNG)", "depth": "depth (float32 NPY)", "calibration": "calibration"}
    cameras = []
    initial = {}
    for name, profile in sorted(grant.get("cameras", {}).items()):
        channels = [label for key, label in formats.items() if profile.get(key)]
        if channels:
            role = profile.get("role") or obs.get("camera_info", {}).get(name, {}).get("role")
            keys = [field for field in ("rgb", "depth") if profile.get(field)]
            if profile.get("calibration"):
                keys.extend(("intrinsic_matrices", "pos_w", "quat_w_world"))
                info = obs.get("camera_info", {}).get(name, {})
                values = {key: info[key] for key in ("intrinsics", "optical_position_env", "optical_rotation_env")
                          if key in info}
                if values:
                    initial[f"sensor/{name}"] = values
            paths = ", ".join(f"`sensor/{name}/{key}`" for key in keys)
            if profile.get("calibration"):
                paths += f", `view/camera/{name}`"
            cameras.append(f"| `sensor/{name}` | {role or 'unspecified'} | {', '.join(channels)} | {paths} |")
    views = "No camera channels are granted."
    if cameras:
        views = (
            "A frame may contain only a subset of the granted views. Match each live attachment "
            "to its camera and field by index in `attachments`.\n\n"
            "| Camera | Role | Granted data | Accessible keys |\n| --- | --- | --- | --- |\n" + "\n".join(cameras)
        )
        if any(c.get("calibration") for c in grant["cameras"].values()):
            views += ("\n\nCalibration includes intrinsics and optical pose (+X right, +Y down, +Z forward) in the environment "
                      "frame. Read `view/camera/<name>` for the matching frame as cameras can move.")
            if initial:
                views += "\n\nInitial calibration\n\n```json\n" + json.dumps(initial, indent=2) + "\n```"
    descriptions = {
        "qpos": "measured joint positions",
        "target_qpos": "commanded joint positions",
        "qvel": "joint velocities in rad/s or m/s",
        "arms": "arm link poses in env coordinates (meters, xyz + wxyz) and measured gripper opening where available",
        "chassis": "base pose in env coordinates (meters, xyz + xyzw)",
        "kinematics": "published kinematic model",
    }
    state = [f"- `{key}` — {label}" for key, label in descriptions.items() if key in grant["fields"]]
    if "description" in grant["fields"] and obs.get("other_robots"):
        state.append("- `other_robots` — auxiliary joint positions in each robot's own joint order")
    return _text(
        "platform/sensors.md",
        views=views,
        state="\n".join(state) or "No robot state fields are granted.",
        task_fields=", ".join(f"`{key}`" for key in sorted(task_keys)) or "No additional task readings.",
    )


def compose_platform(*, config, task, info, observation, grant, task_keys=(), embodiment=None):
    """Compose documents for the current attempt. Use workspace task metadata for the scene, unadorned instruction and paths."""
    scene = info.get("scene")
    if scene is not None and scene not in SCENES:
        raise ValueError(f"Unknown runtime scene: {scene}")
    if not info["instruction"].strip():
        raise ValueError("Missing public task instruction")
    # A task sensor can publish raw frames without the standard camera projection.
    task_keys = set(task_keys)
    task_keys.update(key for key in info.get("policy_available_keys", ())
                     if key.startswith("sensor/") and key.endswith("/raw_rgb"))
    instruction = info["instruction"]
    paths = []
    for path in dict.fromkeys(info.get("resources", [])):
        # Keep machine-readable resource paths relative. Qualify references in
        # the document even when the task has already embedded them in prose.
        match = r"(?<![\w/])(?:<workspace>/|\./)?" + re.escape(path) + r"(?![\w-]|\.\w)"
        instruction, count = re.subn(match, lambda _: f"<workspace>/{path}", instruction)
        if not count:
            paths.append(path)
    refs = "\n\n## Public references\n\n" + "\n".join(f"- `<workspace>/{p}`" for p in paths) if paths else ""
    return {
        "protocol.md": _protocol(observation, config),
        "environments.md": (_text(f"platform/environments/{scene}.md") if scene else
                            "# Environment\n\nUse the current public observations to inspect the scene."),
        "embodiments.md": _embodiments(observation, grant, embodiment),
        "sensors.md": _sensors(observation, grant, task_keys),
        "instruction.md": _text("platform/instruction.md", task=task,
                                instruction=instruction, references=refs),
    }


REPO_ROOT = PLUGIN_ROOT.parents[1]
_TEMPLATE_FIELDS = {"protocol", "instruction", "environments", "embodiments", "sensors",
                    "task_name", "phase", "max_steps", "finalize_seconds"}


def _read_repo_text(name):
    if not isinstance(name, str) or not name.strip() or Path(name).is_absolute():
        raise ValueError(f"Expected a repository-relative prompt_template path, got {name!r}")
    # Resolve bundled prompts in an installed package as well as a source tree.
    prefix = "plugin/RoboRSIBench/config/prompts/"
    if name.startswith(prefix):
        path = (ROOT / name[len(prefix):]).resolve()
        if not path.is_relative_to(ROOT):
            raise ValueError(f"Expected a bundled prompt inside {ROOT}")
    else:
        path = (REPO_ROOT / name).resolve()
    if not path.is_relative_to(REPO_ROOT) or not path.is_file():
        raise ValueError(f"Expected a prompt file inside the repository: {name}")
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"Empty prompt file: {name}")
    return text


def load_prompt_template(name):
    """Freeze the selected template and optional role instructions in the run plan."""
    import yaml

    template = yaml.safe_load(_read_repo_text(name))
    if not isinstance(template, dict) or set(template) - {"system", "task", "phase_instructions"}:
        raise ValueError(f"{name}: expected system, task and optional phase_instructions")
    for key in ("system", "task"):
        text = template.get(key)
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{name}: expected non-empty {key} template")
        for _, field, spec, conversion in Formatter().parse(text):
            if field is not None and (field not in _TEMPLATE_FIELDS or spec or conversion):
                raise ValueError(f"{name}: invalid {key} placeholder {field!r}")
    files = template.get("phase_instructions", {})
    if not isinstance(files, dict) or set(files) - {"playground", "exam"}:
        raise ValueError(f"{name}: phase_instructions accepts playground and exam paths")
    template["phase_instructions"] = {phase: _read_repo_text(path) for phase, path in files.items()}
    return template


def compose_prompts(config, phase, instruction, *, task=None, platform=None):
    """Render the same document-based template in hosted and embedded sessions."""
    if phase not in ("playground", "exam"):
        raise ValueError(f"Unknown phase: {phase}")
    template = config["_prompt_template"]
    limit = config[f"{phase}_steps"]
    task_name = task or "current task"
    if platform is None:
        platform = compose_platform(
            config=config, task=task_name, info={"instruction": instruction},
            observation={"phase": phase, "step_budget": {"limit": limit}},
            grant={"fields": [], "cameras": {}},
        )
    fields = {key.removesuffix(".md"): value for key, value in platform.items()}
    fields.update(task_name=task_name, phase=phase, max_steps=limit, finalize_seconds=config["finalize_seconds"])
    role = template["phase_instructions"].get(phase)
    if role:
        # Role files may contain literal JSON and code. Expand only these three tokens.
        values = {**fields, "task_instruction": "See @<workspace>/prompts/instruction.md"}
        role = re.sub(r"\{(task_name|task_instruction|max_steps)\}", lambda m: str(values[m[1]]), role)
        fields["protocol"] += "\n\n" + role

    result = {
        "task_name": task_name,
        "system": template["system"].format_map(fields),
        "protocol": fields["protocol"],
        "task": template["task"].format_map(fields),
    }
    result["task_includes_instruction"] = platform["instruction.md"] in result["task"]
    if phase == "playground":
        result["finalize"] = _text("platform/protocol/finalize.md", finalize_seconds=config["finalize_seconds"])
        if task is not None and config.get("compose_experience"):
            from ..workspace.resources import task_directory
            result["experience_dirs"] = {k: f"{k}/{task_directory(task).name}" for k in ("skills", "lessons")}
    return result



def preview(data):
    """A Markdown review copy. Deliver instruction.md in the user channel in production."""
    parts = compose_platform(**data)
    sections = [f"**{name}**\n\n{text}" for name, text in parts.items()]
    return "\n\n---\n\n".join(sections)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Preview RoboRSIBench prompts using public inputs.")
    parser.add_argument("input", type=Path)
    args = parser.parse_args()
    print(preview(json.loads(args.input.read_text(encoding="utf-8"))))
