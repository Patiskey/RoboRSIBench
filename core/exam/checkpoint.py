"""Attempt history and campaign scoring across playground and exam nodes."""

import fcntl
import json
import os
import shutil
import tempfile
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

from ..workspace.versions import atomic_json


def read(path):
    return json.loads(path.read_text())


def retry_folders(root):
    retries = root / "retries"
    if not retries.exists():
        return []
    return sorted(
        (p for p in retries.iterdir() if p.is_dir() and p.name.isdecimal()),
        key=lambda p: int(p.name),
    )


def attempts(root):
    return [
        p for p in [root, *retry_folders(root)] if (p / "attempt-start.json").is_file()
    ]


def finished_attempts(root):
    return [folder for folder in attempts(root) if (folder / "attempt-result.json").is_file()]


def join_parallel(source, destination, versions, node, revision):
    """Import available parallel work, returning False while the donor can still write it."""
    if source.parent == destination.parent:
        raise ValueError(f"Parallel checkpoint must come from another campaign: {source}")

    completed = source / "complete.json"
    with ExitStack() as locks:
        if not completed.is_file():
            # The launcher status can outlive its process. Its dispatch lock also
            # covers startup before the campaign process acquires its own lock.
            campaign = source.parent
            launch = campaign.parent
            try:
                if campaign.name == "campaign":
                    dispatch = launch.with_name(f".{launch.name}.dispatch.lock")
                    try:
                        guard = locks.enter_context(dispatch.open("rb"))
                    except FileNotFoundError:
                        pass
                    else:
                        fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
                guard = locks.enter_context((campaign / "campaign.lock").open("a"))
                fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            except FileNotFoundError:
                return True

        samples = [completed] if completed.is_file() else [
            folder / "attempt-start.json" for folder in attempts(source)
        ]
        for path in samples:
            saved = read(path)
            if (saved["input_version"], saved["task"], saved["phase"]) != (
                revision, node["task"], node["phase"]
            ):
                raise ValueError(f"Parallel checkpoint parent or task changed: {source}")
        continuation = source / "playground-continuation.json"
        has_continuation = node["phase"] == "playground" and continuation.is_file()
        if has_continuation and read(continuation)["input_version"] != revision:
            raise ValueError(f"Parallel continuation parent changed: {source}")
        if samples or has_continuation:
            import_node(source, destination, versions)
        return True


def import_node(source, destination, versions):
    """Link a settled parallel node into its canonical campaign."""
    if (source.parent / "versions").resolve() != versions.resolve():
        raise ValueError(f"Parallel node uses a different version store: {source}")
    if destination.exists() and any(p.name not in {"result.json", "operator-stop.json"} for p in destination.iterdir()):
        raise ValueError(f"Parallel result cannot overwrite existing node data: {destination}")
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        copy = Path(temporary) / "node"
        shutil.copytree(source, copy, symlinks=True, copy_function=os.link)
        for path in copy.glob("**/workspace.json"):
            metadata = read(path)
            workspace = destination / path.parent.relative_to(copy)
            new_store = os.path.relpath(versions.resolve(), workspace)
            if metadata.get("format") == 2:
                # A parallel run can live at a different depth. Retarget only
                # the managed code links, keeping the original policy digest.
                for link in path.parent.glob("trees/*/code"):
                    if link.is_symlink():
                        target = versions.resolve() / "policies" / link.readlink().name
                        final_parent = destination / link.parent.relative_to(copy)
                        link.unlink()
                        link.symlink_to(os.path.relpath(target, final_parent), target_is_directory=True)
            atomic_json(path, {**metadata, "versions": new_store})
        if destination.exists():
            for path in destination.iterdir():
                path.unlink()
            destination.rmdir()
        copy.rename(destination)


def next_attempt(root):
    if not root.exists():
        return root
    retries = retry_folders(root)
    return root / "retries" / str(int(retries[-1].name) + 1 if retries else 1)


def pending(seed, error="Node has not completed", kind="unknown"):
    return {
        "seed": seed,
        "valid": False,
        "success": None,
        "score": None,
        "failure_kind": kind,
        "reason": "pending_retest",
        "error": error,
    }


def seal_interrupted(folder, exam_seeds):
    """Recover only durable evidence after a host process exited without unwinding."""
    start = read(folder / "attempt-start.json")
    error = "Host stopped before publishing the attempt result"
    rows = {}
    external = {}
    scopes = {}
    tools = Counter()
    last_time = start.get("started_at")
    for seed in start["seeds"]:
        loaded_seeds = start.get("loaded_seeds", exam_seeds)
        env = loaded_seeds.index(seed) if start["phase"] == "exam" else 0
        record = folder / f"seed-{env}.json"
        row = (
            read(record)
            if record.exists()
            else {**pending(seed, error), "env": env, "used": 0}
        )
        for value in row.get("model_usage", []):
            scopes[env, value["scope"], value["generation"]] = value
        for value in row.get("policy_model_attempts", []):
            external[env, value["role"], value["request_id"], value["attempt"]] = value
        rows[env] = {
            **row,
            "model_usage": [],
            "model_scopes": [],
            "policy_model_attempts": [],
        }
    journal = folder / "events.jsonl"
    if journal.is_file():
        with journal.open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break  # SIGKILL may leave a partial final write.
                event = json.loads(line)
                last_time = event["time"]
                row = rows.get(event.get("env"))
                if row is None:
                    continue
                kind = event["event"]
                if kind == "tool.request":
                    tools[event["tool"]] += 1
                elif kind in ("action.step", "control.idle"):
                    row["used"] = max(row["used"], event["used"])
                    if kind == "action.step" and (score := event.get("score")) is not None:
                        best = row.get("max_score")
                        if best is None or score > best:
                            row["max_score"] = score
                elif kind in ("model.started", "model.usage"):
                    ref = {
                        "scope": event["scope"],
                        "seed": event["seed"],
                        "generation": event["generation"],
                        "tool_request_id": event["id"],
                    }
                    if kind == "model.started":
                        row["model_scopes"].append(ref)
                    else:
                        scopes[event["env"], event["scope"], event["generation"]] = {**ref, **event["usage"]}
                elif kind == "model.attempt":
                    identity = (
                        event["env"],
                        event["role"],
                        event["request_id"],
                        event["attempt"],
                    )
                    if identity in external and event["status"] == "pending":
                        continue
                    external[identity] = {
                        k: v
                        for k, v in event.items()
                        if k not in ("id", "event", "env", "time")
                    }
    for (env, _scope, _generation), usage in scopes.items():
        rows[env]["model_usage"].append(usage)
    for (env, *_), attempt in external.items():
        rows[env]["policy_model_attempts"].append(attempt)
    node_wall = (
        max(0, last_time - start["started_at"])
        if last_time and start.get("started_at")
        else None
    )
    atomic_json(
        folder / "attempt-result.json",
        {
            **start,
            "rows": list(rows.values()),
            "tools": dict(tools),
            "status": "interrupted",
            "error": error,
            "node_wall_s": node_wall,
            "wall_time_is_lower_bound": True,
        },
    )


def score(rows):
    counted = [r for r in rows if r["valid"]]
    successes = sum(r["success"] is True for r in counted)
    failures = Counter(
        (r.get("failure_kind") or r["reason"]) for r in counted if not r["success"]
    )
    return {
        "planned": len(rows),
        "scored": len(counted),
        "pending": len(rows) - len(counted),
        "succeeded": successes,
        "success_rate": successes / len(counted) if counted else None,
        "failure_reasons": dict(failures),
    }


def score_with_points(rows):
    points = [row["score"] for row in rows if row["valid"] and row["score"] is not None]
    return {**score(rows), "mean_score": sum(points) / len(points) if points else None}


def playground_rows(rows):
    """One counted result per training session, across its settled attempts and last scene."""
    outcomes = []
    for row in rows:
        scenes = [*row.get("attempts", []), row]
        points = [scene["score"] for scene in scenes if scene["score"] is not None]
        reached = any(scene.get("check_success", scene["success"]) is True for scene in scenes)
        valid = row["valid"] or row.get("failure_kind") == "policy"
        outcomes.append({
            **row,
            "valid": valid,
            "score": max(points, default=None),
            "success": (row["valid"] and reached) if valid else None,
        })
    return outcomes


def campaign_scoring(nodes):
    exam_by_task = {}
    playground_by_task = {}
    for node in nodes.values():
        if node.get("playground_checkpoint"):
            continue
        task = node["task"]
        if node["phase"] == "exam":
            exam_by_task.setdefault(task, []).extend(node["rows"])
        else:
            playground_by_task.setdefault(task, []).extend(playground_rows(node["rows"]))

    # Exam tasks contribute only their blind seeds to the overall rate. Their
    # later training cycles are still included in the playground report.
    by_task = {**playground_by_task, **exam_by_task}
    return {
        "scoring": score([row for rows in by_task.values() for row in rows]),
        "exam_scoring": score([row for rows in exam_by_task.values() for row in rows]),
        "playground_scoring": score_with_points([row for rows in playground_by_task.values() for row in rows]),
        "scoring_by_task": {task: score_with_points(rows) for task, rows in sorted(by_task.items())},
    }


def exam_rows(directory, root, seeds, revision):
    rows = {seed: pending(seed) for seed in seeds}
    for folder in attempts(root):
        start = read(folder / "attempt-start.json")
        if start["input_version"] != revision:
            raise ValueError(f"Exam input revision changed in {folder}")
        source = folder / "attempt-result.json"
        result = (
            read(source)
            if source.exists()
            else {"rows": [], "error": "Interrupted attempt"}
        )
        observed = {r["seed"]: r for r in result["rows"]}
        for seed in start["seeds"]:
            if not rows[seed]["valid"]:
                row = observed.get(seed) or pending(
                    seed,
                    result.get("error", "Missing seed result"),
                    "infrastructure" if source.exists() else "unknown",
                )
                env = start.get("loaded_seeds", seeds).index(seed)
                work = folder / f"workspace-{env}"
                rows[seed] = {
                    **row,
                    "attempt_directory": str(folder.relative_to(directory)),
                    "workspace": str(work.relative_to(directory))
                    if work.is_dir()
                    else None,
                }
    return list(rows.values())


def publish(directory, key, result, seeds):
    root = directory / key
    if result["phase"] == "exam":
        rows = exam_rows(directory, root, seeds, result["input_version"])
        summary = score(rows)
        result = {
            **result,
            "rows": rows,
            "scoring": summary,
            "workspaces": [r.get("workspace") for r in rows],
            "pending_seeds": [r["seed"] for r in rows if not r["valid"]],
        }
        result["status"] = "pending_retest" if summary["pending"] else "completed"
    elif result["rows"]:
        result = {**result, "scoring": score_with_points(playground_rows(result["rows"]))}
    raw = [
        read(folder / "attempt-result.json")
        for folder in attempts(root)
        if (folder / "attempt-result.json").is_file()
    ]
    calls = Counter()
    for attempt in raw:
        calls.update(attempt["tools"])
    result = {
        **result,
        "tools": dict(calls),
        "attempt_count": len(raw),
        "node_wall_s": sum(r.get("node_wall_s") or 0 for r in raw),
        "wall_time_is_lower_bound": any(r.get("wall_time_is_lower_bound") for r in raw),
    }
    atomic_json(root / "result.json", result)
    if result["status"] == "completed":
        atomic_json(root / "complete.json", result)
    return result
