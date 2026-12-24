"""Build the dependencies for one policy lineage from a configured task graph."""

import re
from graphlib import TopologicalSorter


def build_plan(config, targets=None):
    if targets is None:
        targets = config.get("targets")
    graph = {key: row["parents"] for key, row in config["tasks"].items()}
    order = tuple(TopologicalSorter(graph).static_order())
    roots_or_exams = (key for key in order if bool(graph[key]) != config.get("playground_only", False))
    selected = set(roots_or_exams if targets is None else targets)
    if targets is None and not selected:
        selected = set(order)
    if not selected or selected - graph.keys():
        raise ValueError("Select existing task keys")
    seen = {}
    for key in order:
        seen[key] = set(graph[key]).union(*(seen[parent] for parent in graph[key]))
    needed = selected.union(*(seen[key] for key in selected))
    versions = {"baseline": frozenset()}
    nodes, exams = {}, {}

    def add(phase, key, source, deps):
        # Runtime IDs and socket paths have native length/character constraints.
        # Preserve the configured task key in the plan even for non-ASCII names.
        label = re.sub(r"[^A-Za-z0-9_-]+", "-", key).strip("-") or "task"
        suffix = f"-{len(nodes)}"
        name = f"{phase}-{label}"[: 48 - len(suffix)] + suffix
        nodes[name] = {
            "phase": phase,
            "task": key,
            "source": source,
            "depends_on": sorted(set(deps) - {"baseline"}),
        }
        if phase == "playground":
            versions[name] = versions[source] | {key}
            if source == "baseline":
                if checkpoint := config.get("root_playground_checkpoints", {}).get(key):
                    nodes[name]["playground_checkpoint"] = checkpoint
        return name

    if config.get("protocol") == "direct":
        # A playground version belongs only to its own task, even in a full suite.
        for key in order:
            if key in selected:
                playground = add("playground", key, "baseline", [])
                if not config.get("playground_only"):
                    add("exam", key, playground, [playground])
        return nodes

    if config.get("playground_only"):
        # Playground sequences add lineage edges without changing the task DAG.
        for sequence in config.get("playground_sequences") or ():
            active = [key for key in sequence if key in needed]
            graph.update({following: [prior] for prior, following in zip(active, active[1:])})
        order = tuple(TopologicalSorter(graph).static_order())
        playgrounds = {}
        for key in order:
            if key in needed:
                sources = {ancestor: playgrounds[ancestor] for ancestor in order if ancestor in seen[key]}
                if config.get("compose_experience"):
                    node = add("playground", key, "baseline", list(sources.values()))
                    nodes[node]["experience_sources"] = sources
                else:
                    parents = [playgrounds[parent] for parent in graph[key]]
                    if len(parents) > 1:
                        raise ValueError("Playground tasks with multiple parents require compose_experience")
                    node = add("playground", key, parents[0] if parents else "baseline", parents)
                playgrounds[key] = node
        return nodes

    if config.get("compose_experience"):
        playground, target_exams = {}, {}
        playground_order = config.get("playground_order", [])
        before_exams = set(config.get("playground_before_exams", []))
        required_playground = before_exams.union(playground_order)
        needed.update(required_playground)
        for key in order:
            if key not in needed:
                continue
            sources = {ancestor: playground[ancestor] for ancestor in order if ancestor in seen[key]}
            deps = list(sources.values())
            if key in selected or graph[key]:
                exam = add("exam", key, "baseline", deps)
                nodes[exam]["experience_sources"] = sources
                target_exams[key] = exam
                deps.append(exam)
            if key in required_playground or any(key in seen[target] for target in selected):
                node = playground[key] = add("playground", key, "baseline", deps)
                nodes[node]["experience_sources"] = sources
        for prior, following in zip(playground_order, playground_order[1:]):
            nodes[playground[following]]["depends_on"].append(playground[prior])
        if playground_order:
            before_exams.add(playground_order[-1])
        required_nodes = {playground[key] for key in before_exams}
        for task, exam in target_exams.items():
            if graph[task]:
                nodes[exam]["depends_on"] = sorted(required_nodes.union(nodes[exam]["depends_on"]))
        return nodes

    for key in order:
        if key not in needed:
            continue
        required = seen[key]
        roots = {task for task in required if not graph[task]}
        # A downstream chain can extend a blind test's training prefix. Any
        # reusable advanced playground must already cover this chain's roots.
        source = max(
            (v for v, covered in versions.items() if covered <= required
             and (not config.get("playground_roots_first") or covered <= roots or roots <= covered)),
            key=lambda v: len(versions[v]),
        )
        for missing in order:
            if missing in required - versions[source]:
                deps = [source]
                if missing in exams:
                    deps.append(exams[missing])
                source = add("playground", missing, source, deps)
        if key in selected or graph[key]:
            exams[key] = add("exam", key, source, [source])
        if any(key in seen[target] for target in selected):
            add("playground", key, source, [source, exams.get(key, "baseline")])
    # Keep only the requested target exams and their actual prerequisites.
    live = set()

    def visit(name):
        if name not in live:
            live.add(name)
            for parent in nodes[name]["depends_on"]:
                visit(parent)

    for key in selected:
        visit(exams[key])
    return {k: v for k, v in nodes.items() if k in live}
