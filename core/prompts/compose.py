"""Compose platform documents and policy messages from public task and observation data."""

import json
import re
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
ROOT = PLUGIN_ROOT / "config/prompts"
SCENES = ("supermarket", "kitchen", "lab")


def _text(name, **fields):
    return (ROOT / name).read_text(encoding="utf-8").strip().format(**fields)


def _protocol(obs, config):
    phase = obs["phase"]
    practice = phase == "practice"
    if phase not in ("practice", "exam"):
        raise ValueError(f"Unknown phase: {phase}")
    limits = [config.get("wall_seconds")]
    if not practice:
        limits.append(config.get("exam_wall_seconds"))
    wall = min((limit for limit in limits if limit and limit > 0), default=None)
    common = _text(
        "platform/protocol/common.md",
        phase="Playground" if practice else "Exam",
        limit=obs["step_budget"]["limit"],
        scope="across all attempts on this task" if practice else "for this seed",
        wall=(f"The wall time limit is {wall} seconds, including inference and tool execution."
              if wall else "No task wall limit is configured. Individual calls can still time out."),
    )
    fields = {"finalize_seconds": config["finalize_seconds"]}
    tools = config.get("tools", ("done", "give_up", "reset", "finish"))
    if practice:
        fields["abandon"] = (
            " Use `give_up` when abandoning the attempt." if "give_up" in tools else ""
        )
        fields["seed_rule"] = (
            "Set `seed_mode` to `same` to retry this seed or `random` to draw a different seed."
            if len(set(config["practice_seeds"])) > 1 else
            "Set `seed_mode` to `same` to retry this seed."
        )
    else:
        fields["abandon"] = ", or `give_up` to abandon the seed" if "give_up" in tools else ""
    return common + "\n\n" + _text(f"platform/protocol/{phase}.md", **fields)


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
        notes.append("Each auxiliary robot retains its joint targets while another robot is controlled.")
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
    """Compose documents for the current attempt. Use task.info for the scene, unadorned instruction and paths."""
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
        # Keep machine-readable task.info paths relative. Qualify references in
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


def compose_prompts(config, phase, instruction, *, task=None, platform=None):
    """Combine platform documents with the selected policy and phase instructions."""
    template = config["prompts"]
    scope = "task" if phase == "practice" else "seed"
    docs = config.get("prompt_documents", {})
    spec = config["tasks"].get(task, {})
    scene_files = dict.fromkeys(
        [*template.get("scene_files", []), *spec.get("scene_files", [])]
    )
    protocol_files = dict.fromkeys(template.get(f"{phase}_files", []))
    rules = template[f"{phase}_rules"].replace(
        "{finalize_seconds}", str(config["finalize_seconds"])
    )
    experience_dirs = {}
    if phase == "practice" and task is not None and config.get("compose_experience"):
        # Retain the workspace metadata expected by archived composed policies.
        from ..workspace.resources import task_directory

        scope_name = task_directory(task).name
        experience_dirs = {name: f"{name}/{scope_name}" for name in ("skills", "lessons")}
    phase_text = "\n\n".join(docs[name] for name in protocol_files)
    render_fields = template.get("render_phase_fields", False)
    if render_fields or platform is not None:
        fields = {
            "task_name": task or "current task",
            "task_instruction": "See @<workspace>/prompts/instruction.md" if platform is not None else instruction,
            "max_steps": config[f"{phase}_steps"],
        }
        if phase == "practice":
            phase_text = phase_text.replace("6000 步", "{max_steps} 步")
        phase_text = re.sub(r"\{(task_name|task_instruction|max_steps)\}",
                            lambda match: str(fields[match[1]]), phase_text)
    if platform is not None:
        # Keep role and tool instructions outside the five platform files.
        protocol = "\n\n".join(filter(None, [platform["protocol.md"], phase_text]))
        task_parts = [platform[name] for name in (
            "instruction.md", "environments.md", "embodiments.md", "sensors.md",
        )]
        # Platform documents supersede the bundled robot guides. Preserve
        # operator-supplied extensions for the selected task only.
        task_parts.extend(docs[name] for name in scene_files
                          if Path(name).parent != PLUGIN_ROOT / "config/guides"
                          and not (Path(name).is_relative_to(PLUGIN_ROOT / "policy")
                                   and Path(name).name == "supermarket_robot.md"))
        return {
            "task_name": task,
            "task_includes_instruction": True,
            "system": template["system"] + "\n\n" + protocol,
            "protocol": protocol,
            "task": "\n\n".join(task_parts),
            **({"experience_dirs": experience_dirs} if experience_dirs else {}),
            **({"finalize": template["finalize"]} if phase == "practice" else {}),
        }
    task_text = template["task"].format(
        mode=template[phase],
        instruction=instruction,
        limit=config[f"{phase}_steps"],
        scope=scope,
        rules=rules,
        finalize_seconds=config["finalize_seconds"],
    )
    return {
        "system": "\n\n".join(
            [template["system"], *([phase_text] if protocol_files else [])]
        ),
        **({"task_name": task} if task is not None else {}),
        **({"experience_dirs": experience_dirs} if experience_dirs else {}),
        **({"protocol": phase_text} if render_fields else {}),
        **({"finalize": template["finalize"]} if phase == "practice" else {}),
        "task": "\n\n".join([task_text, *(docs[name] for name in scene_files)]),
    }


def preview(data, agent):
    """A Markdown review copy. Deliver instruction.md in the user channel in production."""
    parts = compose_platform(**data)
    sections = [f"**{name}**\n\n{text}" for name, text in parts.items()]
    if agent:
        if agent not in {p.stem for p in (ROOT / "agent").glob("*.md")}:
            raise ValueError(f"Unknown agent: {agent}")
        sections.insert(-1, f"**agent/{agent}.md**\n\n" + _text(f"agent/{agent}.md"))
    return "\n\n---\n\n".join(sections)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Preview RoboRSIBench prompts using public inputs.")
    parser.add_argument("input", type=Path)
    parser.add_argument("--agent", choices=sorted(p.stem for p in (ROOT / "agent").glob("*.md")))
    args = parser.parse_args()
    print(preview(json.loads(args.input.read_text(encoding="utf-8")), args.agent))
