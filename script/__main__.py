"""Operator entry point for planning, running and inspecting a campaign."""

import argparse
import asyncio
import json
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

from ..core.config import DEFAULT, load
from ..core.exam.exam_manager import ExamManager
from ..core.exam.plan import build_plan
from ..core.interface.model import CodexGateway
from ..core.workspace.versions import atomic_json


PROTOCOLS = ("zero-shot", "direct", "transfer")
SCENES = ("supermarket", "kitchen", "lab")


def protocol_config(protocol, scene):
    path = DEFAULT.parent / f"{scene}.yml"
    if protocol == "transfer" and scene != "supermarket":
        path = path.parent / "transfer" / path.name
    config = load(path)
    config["protocol"] = protocol
    if protocol != "transfer":
        for task in config["tasks"].values():
            task["parents"] = []
    return config


def plan_info(config, args):
    plan = {"gpu_slots": config["gpus"], "nodes": build_plan(config, args.target)}
    if args.include_task_graph:
        plan["task_graph"] = {
            key: {"id": spec["id"], "label": spec.get("label", key), "parents": spec["parents"]}
            for key, spec in config["tasks"].items()
        }
    return plan


def run_protocols(args, parser):
    if args.config or getattr(args, "from_preflight", None):
        parser.error("--protocol uses built-in scenes and cannot override a config or preflight")
    if args.target and not args.scene:
        parser.error("Select --scene with --target because task keys repeat across scenes")
    protocols = PROTOCOLS if args.protocol == "all" else (args.protocol,)
    scenes = (args.scene,) if args.scene else SCENES
    jobs = {}
    for protocol in protocols:
        for scene in scenes:
            config = protocol_config(protocol, scene)
            if args.target:
                for key in args.target:
                    if key not in config["tasks"]:
                        parser.error(f"Unknown task {scene}/{key}")
                    if protocol == "transfer" and not config["tasks"][key]["parents"]:
                        parser.error(f"Transfer requires a target with prerequisites: {scene}/{key}")
            jobs[f"{protocol}/{scene}"] = config
    if args.op == "plan":
        print(json.dumps({name: plan_info(cfg, args) for name, cfg in jobs.items()}, indent=2))
        return

    # Keep snapshots, reports and experience versions isolated between campaigns.
    args.output.mkdir(parents=True, exist_ok=False)
    for name, config in jobs.items():
        job = argparse.Namespace(**vars(args))
        job.output = args.output / name
        if getattr(args, "startup_preflight_output", None):
            job.startup_preflight_output = args.startup_preflight_output / name
        execute(job, parser, config)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="op", required=True)
    for op in ("plan", "run", "preflight", "resume"):
        p = sub.add_parser(op)
        if op != "resume":
            p.add_argument("--config", type=Path)
            p.add_argument("--protocol", choices=(*PROTOCOLS, "all"),
                           help="Evaluate a preset protocol across scenes or run all three sequentially")
            p.add_argument("--scene", choices=SCENES, help="Restrict --protocol to one scene")
            p.add_argument("--target", action="append")
        if op != "plan":
            p.add_argument("--output", type=Path, required=True)
            p.add_argument("--runtime-launcher", type=Path)
        else:
            p.add_argument("--include-task-graph", action="store_true")
        if op == "run":
            p.add_argument(
                "--from-preflight",
                type=Path,
                help="Use this preflight directory’s saved config and graph",
            )
            p.add_argument(
                "--policy",
                type=Path,
                default=None,
                help="Override policy directory (defaults to config policy.path or base_policy)",
            )
        if op in ("run", "resume"):
            p.add_argument("--upstream")
            p.add_argument("--model")
            p.add_argument("--startup-preflight-output", type=Path)
            p.add_argument("--isolate-node-failures", action="store_true",
                           help="Retry isolated failures per node and continue independent work.")
            p.add_argument("--runtime-slots-per-gpu", type=int,
                           help="Override Runtime concurrency while keeping the task plan and checkpoints.")
            p.add_argument("--session-timeout-s", type=int,
                           help="Override coding session and per-seed Unseen wall limits in seconds.")
            p.add_argument(
                "--no-sandbox",
                action="store_true",
                help="Run policy and hosted coding with the caller's OS permissions (default: Landlock)",
            )
    inspector = sub.add_parser("inspect")
    inspector.add_argument("output", type=Path)
    inspector.add_argument("--node", help="Inspect the result for this plan node")
    inspector.add_argument(
        "--events", action="store_true", help="Read this node's event journal"
    )
    inspector.add_argument(
        "--request", help="Select events associated with a request ID"
    )
    args = parser.parse_args()
    if getattr(args, "protocol", None):
        return run_protocols(args, parser)
    if getattr(args, "scene", None):
        parser.error("--scene requires --protocol")
    return execute(args, parser)


def execute(args, parser, config=None):
    if args.op == "inspect":
        if not args.node:
            if args.events or args.request:
                parser.error("--events and --request require --node")
            print((args.output / "report.json").read_text())
        else:
            plan = json.loads((args.output / "plan.json").read_text())
            if args.node not in plan["nodes"]:
                parser.error("Unknown plan node")
            node = args.output / args.node
            if args.events or args.request:
                with (node / "events.jsonl").open() as events:
                    for line in events:
                        if (
                            not args.request
                            or json.loads(line).get("id") == args.request
                        ):
                            print(line, end="")
            else:
                print((node / "result.json").read_text())
        return
    prepared = None
    if getattr(args, "from_preflight", None):
        if args.target or args.config not in (None, DEFAULT):
            parser.error("--from-preflight supplies both config and targets")
        prepared = json.loads((args.from_preflight / "prepared.json").read_text())
        checked = json.loads((args.from_preflight / "preflight.json").read_text())
        if checked.keys() != prepared["nodes"].keys() or not all(
            row["loaded"] for row in checked.values()
        ):
            parser.error("Preflight did not load every requested node")
    if args.op == "resume":
        config = json.loads((args.output / "plan.json").read_text())["config"]
    elif config is None:
        config = prepared["config"] if prepared else load(args.config or DEFAULT)
    if args.op == "plan":
        print(json.dumps(plan_info(config, args), indent=2))
        return
    if args.op in ("run", "resume") and not args.no_sandbox:
        from ..policy.sandbox import landlock_abi

        try:
            abi = landlock_abi()
        except (OSError, RuntimeError) as exc:
            parser.error(f"Landlock is unavailable ({exc}); use --no-sandbox on a trusted run")
        if (config.get("policy") or {}).get("cuda") and abi < 6:
            parser.error(f"CUDA policies in Landlock mode require ABI 6 or newer (found {abi})")
    from roboevolve.runtime import ProcessRuntimeManager

    runtime_slots = getattr(args, "runtime_slots_per_gpu", None)
    if runtime_slots is not None and runtime_slots < 1:
        parser.error("--runtime-slots-per-gpu must be positive")
    session_timeout = getattr(args, "session_timeout_s", None)
    if session_timeout is not None and not 0 < session_timeout <= 28800:
        parser.error("--session-timeout-s must be in (0, 28800]")
    output = args.output.resolve()
    if args.op != "resume":
        output.mkdir(parents=True, exist_ok=False)
    with ExitStack() as stack:
        tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="exam-runtime-"))
        launcher = [
            str(args.runtime_launcher.resolve())
            if args.runtime_launcher
            else sys.executable,
            "-m",
            "plugin.RoboRSIBench.script.native_worker",
        ]
        pool = ProcessRuntimeManager(tmp, device_capacity=runtime_slots or config.get("runtimes_per_gpu", 1), launcher=launcher)
        planner_pool = None
        if config.get("planner_preflight"):
            from plugin.tool.planner.pool import PlannerPool
            from roboevolve.runtime.service.service_manager import ServiceManager

            services = ServiceManager()
            stack.callback(services.close)
            planner_pool = PlannerPool(services, config["gpus"])
            stack.callback(planner_pool.close)
        stack.callback(pool.close)
        if args.op == "preflight":
            results = asyncio.run(
                ExamManager(pool, config, output, None, planner_pool=planner_pool).preflight(args.target)
            )
            print(output / "preflight.json")
            if not all(task["loaded"] for task in results.values()):
                raise SystemExit(1)
            return
        settings_file = output / "model-settings.json"
        if args.op == "resume" and settings_file.exists():
            settings = json.loads(settings_file.read_text())
            if any(
                value and value != settings[key]
                for key, value in (("upstream", args.upstream), ("model", args.model))
            ):
                parser.error("Resume uses the original campaign model settings")
        else:
            settings = {
                "upstream": args.upstream or "https://chatgpt.com/backend-api/codex",
                "model": args.model,
            }
        model = CodexGateway(
            output / "model-meter", **settings, resume=args.op == "resume"
        )
        if not settings_file.exists():
            atomic_json(settings_file, settings)
        stack.callback(model.close)
        if args.startup_preflight_output:
            check_dir = args.startup_preflight_output.resolve()
            check_dir.mkdir(parents=True, exist_ok=False)
            checks = ExamManager(pool, config, check_dir, None, planner_pool=planner_pool)
            results = asyncio.run(checks.preflight(getattr(args, "target", None)))
            if not all(task["loaded"] for task in results.values()):
                parser.error(f"Startup preflight failed. See {check_dir / 'preflight.json'}")
            if prepared is None and args.op == "run":
                prepared = json.loads((check_dir / "prepared.json").read_text())
        exam = ExamManager(pool, config, output, model, no_sandbox=args.no_sandbox, planner_pool=planner_pool,
                           isolate_node_failures=args.isolate_node_failures, runtime_slots_per_gpu=runtime_slots,
                           session_timeout_s=session_timeout)
        policy_dir = getattr(args, "policy", None)
        if args.op == "run" and policy_dir is None:
            configured = (config.get("policy") or {}).get("path")
            policy_dir = (
                Path(configured)
                if configured
                else DEFAULT.parents[1] / "policy/base_policy"
            )
        reports = asyncio.run(
            exam.run(
                policy_dir,
                getattr(args, "target", None),
                resume=args.op == "resume",
                prepared=prepared,
            )
        )
        print(output / "report.json")
        if not args.isolate_node_failures and any(node["status"] != "completed" for node in reports.values()):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
