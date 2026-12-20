"""Load and validate RoboRSIBench experiment configuration."""

import math
import re
from graphlib import TopologicalSorter
from pathlib import Path

from ..interface.observation import observation_limit
from ..prompts import compose_prompts

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
DEFAULT = CONFIG_DIR / "supermarket.yml"
DEFAULT_PRACTICE_CODING_TIMEOUT_S = 18000
NAVIGATION_TOOLS = {"navigation.map", "navigation.velocity"}
TOOLS = NAVIGATION_TOOLS | {"action", "done", "give_up", "reset", "finish"}
EXAM_SECTION_TOP_KEYS = (
    "practice_steps",
    "practice_coding_timeout_s",
    "practice_only",
    "exam_steps",
    "finalize_seconds",
    "exam_final_review",
    "separate_exam_seeds",
    "experience_only",
    "workspace_experience",
    "compose_experience",
    "practice_sequences",
    "practice_roots_first",
    "root_practice_checkpoints",
    "planner_preflight",
    "fail_fast",
    "practice_order",
    "practice_before_exams",
    "wall_seconds",
    "exam_wall_seconds",
    "tick_hz",
    "full_trace",
    "recording",
    "gpus",
    "runtimes_per_gpu",
    "gpu_runtime_slots",
    "gpu_reserve_mib",
    "practice_seeds",
    "exam_seeds",
    "tools",
    "model_env",
)
POLICY_SECTION_KEYS = frozenset(
    {"path", "observation", "rollout_observation", "params", "cuda", "read_paths", "read_path_envs"}
)
_BLOCKED_ASSET_ENV_PARTS = ("KEY", "TOKEN", "SECRET", "AUTH", "PASS", "COOKIE", "CRED")
_BROAD_ROOTS = frozenset({"/", "/home", "/etc", "/root", "/var", "/tmp"})


def _read_raw_config(path: Path) -> dict:
    from omegaconf import OmegaConf

    from roboevolve.configs import compose_config

    if path.suffix.lower() not in (".yml", ".yaml"):
        raise ValueError(f"Exam configuration must be YAML (.yml or .yaml): {path}")
    raw = OmegaConf.to_container(compose_config(path), resolve=False)
    if not isinstance(raw, dict):
        raise ValueError(f"Configuration must resolve to a mapping: {path}")
    origins = _yaml_origins(path)
    _resolve_yaml_paths(raw, origins)
    # OmegaConf recursively merges mappings. A new permission declaration must
    # replace inherited rules, including when the new mapping is empty.
    policy = raw.get("policy")
    if isinstance(policy, dict) and "observation" in policy:
        source = origins["policy"]["observation"]
        if isinstance(source, str):
            declared = OmegaConf.load(source).policy.observation
            policy["observation"] = (OmegaConf.to_container(declared, resolve=False)
                                     if OmegaConf.is_config(declared) else declared)
    return raw


def _yaml_origins(path: Path):
    """Mirror validated defaults order and group replacement to find each value's declaring directory."""
    from omegaconf import OmegaConf

    local = OmegaConf.to_container(OmegaConf.load(path), resolve=False)
    entries = local.pop("defaults", [])
    if "_self_" not in entries:
        entries.append("_self_")

    def declared_in(value):
        if isinstance(value, dict):
            return {key: declared_in(child) for key, child in value.items()}
        # OmegaConf replaces a list as a unit. Its entries have the same origin.
        return str(path.parent)

    origins = OmegaConf.create({})
    for entry in entries:
        if isinstance(entry, str):
            source = declared_in(local) if entry == "_self_" else _yaml_origins(path.parent / entry)
            if entry == "_self_" and isinstance(local.get("policy"), dict) and "observation" in local["policy"]:
                source["policy"]["observation"] = str(path)
            origins = OmegaConf.merge(origins, source)
        else:
            mount, variant = next(iter(entry.items()))
            group, _, package = mount.partition("@")
            filename = Path(variant)
            if not filename.suffix:
                filename = filename.with_suffix(".yml")
            source = _yaml_origins(path.parent / group / filename)
            OmegaConf.update(origins, package, source, merge=False)
    return origins


def _resolve_yaml_paths(config, origins):
    """Resolve paths after group mounting, using the declaration that won each override."""
    policy = config.get("policy")
    if isinstance(policy, dict) and isinstance(policy.get("path"), str) and policy["path"].strip():
        directory = Path(origins["policy"]["path"])
        policy["path"] = str((directory / Path(policy["path"]).expanduser()).resolve())

    def resolve_files(section, source, keys):
        if not isinstance(section, dict):
            return
        for key in keys:
            names = section.get(key)
            if isinstance(names, list):
                directory = Path(source[key])
                section[key] = [
                    str((directory / name).resolve()) if isinstance(name, str) and name.strip() else name
                    for name in names
                ]

    resolve_files(config.get("prompts"), origins.get("prompts"), ("scene_files", "practice_files", "exam_files"))
    for task, spec in config.get("tasks", {}).items():
        resolve_files(spec, origins["tasks"][task], ("scene_files",))


def _normalize_sections(config: dict, directory: Path) -> None:
    if "allowed_observation" in config:
        raise ValueError("Move sensor permissions to policy.observation.sensors")
    if "exam" in config:
        exam = config["exam"]
        if not isinstance(exam, dict):
            raise ValueError("exam section must be a mapping")
        extra = set(exam) - set(EXAM_SECTION_TOP_KEYS)
        if extra:
            raise ValueError(f"Unknown exam configuration keys: {sorted(extra)}")
        for key in EXAM_SECTION_TOP_KEYS:
            if key in exam and key not in config:
                config[key] = exam[key]
        config.pop("exam")

    if "policy" in config and config["policy"] is not None:
        policy = config["policy"]
        if not isinstance(policy, dict):
            raise ValueError("policy section must be a mapping")
        extra = set(policy) - POLICY_SECTION_KEYS
        if extra:
            raise ValueError(f"Unknown policy configuration keys: {sorted(extra)}")
        normalized = {}
        if policy.get("observation") is not None:
            normalized["observation"] = observation_limit(policy["observation"])
        if "cuda" in policy:
            if type(policy["cuda"]) is not bool:
                raise ValueError("policy.cuda must be boolean")
            normalized["cuda"] = policy["cuda"]
        if "path" in policy and policy["path"] is not None:
            raw_path = policy["path"]
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise ValueError("policy.path must be a non-empty path string")
            resolved = (
                Path(raw_path).expanduser().resolve()
                if Path(raw_path).is_absolute()
                else (directory / raw_path).resolve()
            )
            if not (resolved / "agent.py").is_file():
                raise ValueError(f"Policy entry point not found: {resolved / 'agent.py'}")
            normalized["path"] = str(resolved)
        if "rollout_observation" in policy and policy["rollout_observation"] is not None:
            rollout = policy["rollout_observation"]
            if not isinstance(rollout, dict):
                raise ValueError("policy.rollout_observation must be a mapping")
            if "cameras" in rollout:
                raise ValueError("Camera access is configured in policy.observation.sensors")
            if "ref" in rollout:
                raise ValueError("policy.rollout_observation cannot specify 'ref'")
            normalized["rollout_observation"] = dict(rollout)
        if "params" in policy and policy["params"] is not None:
            if not isinstance(policy["params"], dict):
                raise ValueError("policy.params must be a mapping")
            normalized["params"] = dict(policy["params"])
        if "read_paths" in policy and policy["read_paths"] is not None:
            raw_paths = policy["read_paths"]
            if not isinstance(raw_paths, list) or any(
                not isinstance(p, str) or not p.strip() for p in raw_paths
            ):
                raise ValueError("policy.read_paths must be a list of non-empty path strings")
            cleaned = []
            home_roots = {Path.home(), Path.home().resolve()}
            for p in raw_paths:
                rp = Path(p).expanduser().resolve()
                if str(rp) in _BROAD_ROOTS or rp in home_roots:
                    raise ValueError(f"policy.read_paths cannot expose broad root: {p}")
                cleaned.append(str(rp))
            normalized["read_paths"] = cleaned
        if "read_path_envs" in policy and policy["read_path_envs"] is not None:
            raw_envs = policy["read_path_envs"]
            if not isinstance(raw_envs, list) or any(
                not isinstance(k, str)
                or not re.fullmatch(r"[A-Z][A-Z0-9_]*", k)
                or any(part in k for part in _BLOCKED_ASSET_ENV_PARTS)
                for k in raw_envs
            ):
                raise ValueError(
                    "policy.read_path_envs must be a list of non-secret uppercase env var names"
                )
            normalized["read_path_envs"] = list(raw_envs)
        config["policy"] = normalized


def load(path=DEFAULT):
    path = Path(path).resolve()
    config = _read_raw_config(path)
    _normalize_sections(config, path.parent)
    for name in ("practice_steps", "exam_steps", "finalize_seconds"):
        if type(config[name]) is not int or config[name] < 1:
            raise ValueError(f"{name} must be a positive integer")
    practice_timeout = config.get("practice_coding_timeout_s", DEFAULT_PRACTICE_CODING_TIMEOUT_S)
    if type(practice_timeout) is not int or not 0 < practice_timeout <= 28800:
        raise ValueError("practice_coding_timeout_s must be an integer in (0, 28800]")
    for name in ("exam_final_review", "separate_exam_seeds", "experience_only",
                 "workspace_experience", "compose_experience", "practice_roots_first", "planner_preflight",
                 "fail_fast"):
        if type(config.get(name, False)) is not bool:
            raise ValueError(f"{name} must be a boolean")
    # Older runs may carry this flag. Formal review now applies to every policy.
    config.pop("exam_final_review", None)
    if config.get("compose_experience") and not config.get("experience_only"):
        raise ValueError("compose_experience requires experience_only")
    if config.get("workspace_experience") and (
        not config.get("experience_only") or config.get("compose_experience")
    ):
        raise ValueError("workspace_experience requires experience_only and a single practice lineage")
    for name in ("wall_seconds", "exam_wall_seconds"):
        seconds = config.get(name)
        if seconds is None or (type(seconds) is int and seconds == 0):
            config[name] = None
        elif type(seconds) is not int or seconds < 1:
            raise ValueError(f"{name} must be a positive integer, 0, or null")
    tick_hz = config.get("tick_hz")
    if tick_hz is not None and (
        type(tick_hz) not in (int, float)
        or not math.isfinite(tick_hz)
        or tick_hz <= 0
    ):
        raise ValueError("tick_hz must be null or a finite positive rate")
    if type(config.get("full_trace", False)) is not bool:
        raise ValueError("full_trace must be a boolean")
    if type(config.get("practice_only", False)) is not bool:
        raise ValueError("practice_only must be a boolean")
    recording = config.get("recording", {})
    if not isinstance(recording, dict) or set(recording) - {"enabled", "every_n_steps", "python", "live_preview"}:
        raise ValueError("recording accepts enabled, every_n_steps, python and live_preview")
    if type(recording.get("live_preview", False)) is not bool:
        raise ValueError("recording.live_preview must be boolean")
    if type(recording.get("enabled", False)) is not bool:
        raise ValueError("recording.enabled must be boolean")
    if type(recording.get("every_n_steps", 1)) is not int or recording.get("every_n_steps", 1) < 1:
        raise ValueError("recording.every_n_steps must be a positive integer")
    if "python" in recording:
        if not isinstance(recording["python"], str) or not recording["python"].strip():
            raise ValueError("recording.python must be a path to the LeRobot interpreter")
        recording["python"] = str((path.parent / Path(recording["python"]).expanduser()).absolute())
    model_env = config.get("model_env", [])
    if not isinstance(model_env, list) or any(
        not isinstance(key, str) or not re.fullmatch(r"ROBORSIBENCH_MODEL_[A-Z0-9_]+", key)
        for key in model_env
    ):
        raise ValueError(
            "model_env expects a list of ROBORSIBENCH_MODEL_* environment names"
        )
    for key in ("practice_seeds", "exam_seeds"):
        seeds = config[key]
        if (
            not seeds
            or len(set(seeds)) != len(seeds)
            or any(type(s) is not int or s < 0 for s in seeds)
        ):
            raise ValueError(f"Invalid {key}")
    if set(config["practice_seeds"]) & set(config["exam_seeds"]):
        raise ValueError("Practice and exam seed pools overlap")
    gpus = [str(gpu) for gpu in config["gpus"]]
    if (
        not gpus
        or len(set(gpus)) != len(gpus)
        or any(not re.fullmatch(r"\d+|GPU-[a-fA-F0-9-]+", gpu) for gpu in gpus)
    ):
        raise ValueError("Specify one unique GPU for each concurrent slot")
    config["gpus"] = gpus
    runtimes_per_gpu = config.get("runtimes_per_gpu", 1)
    if type(runtimes_per_gpu) is not int or runtimes_per_gpu < 1:
        raise ValueError("runtimes_per_gpu must be a positive integer")
    gpu_runtime_slots = config.get("gpu_runtime_slots", {})
    if not isinstance(gpu_runtime_slots, dict) or any(
        gpu not in gpus or type(slots) is not int or not 1 <= slots <= runtimes_per_gpu
        for gpu, slots in gpu_runtime_slots.items()
    ):
        raise ValueError("gpu_runtime_slots must map configured GPUs to positive capacities within runtimes_per_gpu")
    reserve = config.get("gpu_reserve_mib", 0)
    if type(reserve) is not int or reserve < 0:
        raise ValueError("gpu_reserve_mib must be a nonnegative integer")
    tools = set(config["tools"])
    if tools - TOOLS or not {"finish", "done"} <= tools:
        raise ValueError("Invalid public tools")
    for task, spec in config["tasks"].items():
        if not isinstance(spec.get("id"), str) or not spec["id"]:
            raise ValueError(f"Missing registered task ID for {task}")
        parents = spec.get("parents")
        if (
            not isinstance(parents, list)
            or any(not isinstance(parent, str) for parent in parents)
            or len(set(parents)) != len(parents)
        ):
            raise ValueError(f"Expected a list of distinct parents for {task}")
    graph = {k: v["parents"] for k, v in config["tasks"].items()}
    imported = config.get("root_practice_checkpoints", {})
    if not isinstance(imported, dict) or any(
        task not in graph or graph[task] or not isinstance(source, str) or not Path(source).is_absolute()
        for task, source in imported.items()
    ):
        raise ValueError("root_practice_checkpoints must map root tasks to absolute practice node paths")
    if imported and config.get("compose_experience"):
        raise ValueError("root_practice_checkpoints requires a linear practice lineage")
    if not graph or any(set(parents) - graph.keys() for parents in graph.values()):
        raise ValueError("Empty graph or unknown prerequisite")
    tuple(TopologicalSorter(graph).static_order())
    if (sequences := config.get("practice_sequences")) is not None:
        if (
            not config.get("practice_only") or config.get("compose_experience")
            or not isinstance(sequences, list) or not sequences
            or any(not isinstance(sequence, list) or not sequence for sequence in sequences)
        ):
            raise ValueError("practice_sequences requires serial inheritance in practice_only mode")
        tasks = [task for sequence in sequences for task in sequence]
        if (any(not isinstance(task, str) or task not in graph or graph[task] for task in tasks)
                or len(set(tasks)) != len(tasks)):
            raise ValueError("practice_sequences must contain distinct root tasks")
    for name in ("practice_order", "practice_before_exams"):
        if name not in config:
            continue
        roots = config[name]
        if (
            not config.get("compose_experience")
            or not isinstance(roots, list)
            or not roots
            or any(not isinstance(task, str) or task not in graph or graph[task] for task in roots)
            or len(set(roots)) != len(roots)
        ):
            raise ValueError(f"{name} requires compose_experience and a list of distinct root tasks")
    documents = {}
    entries = [
        (config["prompts"], key)
        for key in ("scene_files", "practice_files", "exam_files")
    ]
    entries.extend((spec, "scene_files") for spec in config["tasks"].values())
    for spec, key in entries:
        names = spec.get(key, [])
        if not isinstance(names, list) or any(
            not isinstance(n, str) or not n.strip() for n in names
        ):
            raise ValueError(f"{key} expects a list of prompt file paths")
        for name in names:
            if name not in documents:
                documents[name] = (
                    (path.parent / name).read_text(encoding="utf-8").strip()
                )
                if not documents[name]:
                    raise ValueError(f"Empty prompt file: {name}")
    config["prompt_documents"] = documents
    from .environment import environment_templates

    config["environments"] = environment_templates(config, path.parent)
    for phase in ("practice", "exam"):
        compose_prompts(config, phase, "Task instruction")
    return config
