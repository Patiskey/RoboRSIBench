"""Compose native declarations once and bind only a scheduled job's resources."""

from omegaconf import OmegaConf

from roboevolve.configs import compose_config, resolve_config
from roboevolve.configs.task_runtime import task_runtime_world

from . import CONFIG_DIR


def environment_templates(config, directory):
    result = {}
    default_env = config.get("environment", "builtin:task_env")
    if isinstance(default_env, dict):
        result["inline:default"] = dict(default_env)
        config["environment"] = "inline:default"
        default_env = "inline:default"
    for key, task in config["tasks"].items():
        name = task.get("environment", default_env)
        if isinstance(name, dict):
            inline_key = f"inline:{key}"
            result[inline_key] = dict(name)
            task["environment"] = inline_key
            continue
        if name not in result:
            path = (
                CONFIG_DIR / (name.removeprefix("builtin:") + ".yml")
                if name.startswith("builtin:")
                else directory / name
            )
            result[name] = OmegaConf.to_container(compose_config(path), resolve=False)
    return result


def runtime_environment(values, gpu):
    world = dict(values["world"])
    preset = task_runtime_world(world.get("task"))
    if preset:
        world["sim"] = {**world.get("sim", {}), **preset["sim"]}
        world["decimation"] = preset["decimation"]
        world["render_on_step"] = preset["render_on_step"]
        world["persistence"] = {**world.get("persistence", {}),
                                "every_n_steps": preset["persistence"]["every_n_steps"]}
        if world["task"].startswith("lab."):
            world["launch"] = {**world.get("launch", {}), "physics": preset["launch"]["physics"]}
    return {**values, "world": world, "gpu": str(gpu)}


def bind_environment(template, task, gpu, seeds):
    values = resolve_config(
        OmegaConf.merge({"world": task_runtime_world(task)}, template),
        {
            "world": {
                "task": task,
                "device": "cuda:0",
                "instance_id": "exam",
                "seed": seeds[0],
                "scene": {"num_envs": len(seeds)},
                "extras": {"episode_seeds": list(seeds)},
            }
        },
    )
    values.setdefault("runtime", {})
    from roboevolve.runtime.runtime.runtime_manager import RuntimeCfg
    from task.base_task import TaskCfg

    for key, schema in (("world", TaskCfg), ("runtime", RuntimeCfg)):
        values[key] = OmegaConf.to_container(
            schema.from_config(values[key]), resolve=True, enum_to_str=True
        )
    return runtime_environment({**values, "seeds": list(seeds)}, gpu)


def task_environment(config, key):
    name = config["tasks"][key].get(
        "environment", config.get("environment", "builtin:task_env")
    )
    return config["environments"][name]


def seed_key(seeds):
    return ",".join(map(str, seeds))


def exam_batches(config, seeds=None):
    seeds = config["exam_seeds"] if seeds is None else seeds
    return [[seed] for seed in seeds] if config.get("separate_exam_seeds") else [seeds]


def snapshot(config, plan):
    """Resolve defaults and interpolation before any node or reset runs."""
    jobs = {}
    for node in plan.values():
        key = node["task"]
        variants = jobs.setdefault(key, {})
        batches = (
            exam_batches(config)
            if node["phase"] == "exam"
            else [[s] for s in config["practice_seeds"]]
        )
        for seeds in batches:
            if seed_key(seeds) not in variants:
                variants[seed_key(seeds)] = bind_environment(
                    task_environment(config, key),
                    config["tasks"][key]["id"],
                    config["gpus"][0],
                    seeds,
                )
    return jobs
