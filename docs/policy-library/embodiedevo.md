# Connect EmbodiedEvo to RoboRSIBench

[Policy Library](README.md) · [简体中文](embodiedevo_zh.md)

> **Status**: Implemented and verified (`v1.0`). The `policy/embodiedevo/` runtime, pinned `Einsia/EmbodiedEvo` submodule (`2c0c1a1`), `.roborsibench_ipc/` protocol, packaging metadata, and CPU unit test suite (`tests/policy_embodiedevo`) are complete.

> **Upstream License Notice**: As of commit [`2c0c1a1`](https://github.com/Einsia/EmbodiedEvo/tree/2c0c1a17a684744b5ea8f97022151e8cfba80230), `Einsia/EmbodiedEvo` has not selected a project-wide open-source license (`README.md`: *"A project-wide license has not yet been selected"*). This integration pins `Einsia/EmbodiedEvo` only as an external Git submodule pointer (`policy/embodiedevo/upstream`) without copying upstream code into this repository's history. Before publicly redistributing builds that bundle or invoke upstream files, verify or obtain an explicit upstream license.

EmbodiedEvo ([`Einsia/EmbodiedEvo`](https://github.com/Einsia/EmbodiedEvo), arXiv:2610.18867v2) is an optional pure-coding-agent policy integration for RoboRSIBench. It requires **zero external GPU vision services, zero grasp models, and zero VLA checkpoints**. A single persistent Codex session inspects lossless PNG observations offline in its workspace shell (`PIL` / `numpy`), submits incremental Python control segments via `python3 scripts/env.py exec submission/solution.py [--include ...]`, executes them against strictly four native L1 primitives (`get_instruction`, `get_observation`, `step`, `reset`) inside a persistent restricted Python namespace, and continuously curates reusable `skills/` and `lessons/` across Playground attempts before freezing them read-only for Exam.

> Running the policy uses Codex through the evaluation host and may incur charges. The single persistent coding session opens via `api.model.open` and runs via `api.model.coding` (without `mcp_url`, preserving Codex's native `shell_tool` and `bwrap --ro-bind` `readonly_paths`), so 100% of token usage appears under `by_source.gateway`. Use `plan` to inspect the schedule without a model.

## Verify the revision and entry point

Complete [installation and preflight](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/install/), then start at the RoboEvolve root. Initialize the pinned EmbodiedEvo submodule and install the minimal CPU-only extra (`numpy`, `pillow`). **No external GPU service, local checkpoint weights, Docker-in-Docker, or `ports.json` is required.**

```bash
bench=plugin/RoboRSIBench
git submodule update --init -- "$bench"
git -C "$bench" submodule update --init -- policy/embodiedevo/upstream
git -C "$bench/policy/embodiedevo/upstream" rev-parse HEAD
python -m pip install -e "./$bench[embodiedevo]"
roborsibench plan --protocol direct --scene supermarket --target A1
```

Check that the revision matches [2c0c1a1](https://github.com/Einsia/EmbodiedEvo/tree/2c0c1a17a684744b5ea8f97022151e8cfba80230) (`main`). The entry point `policy/embodiedevo/policy.py` exports `Policy(BasePolicy)`. Pass `plugin/RoboRSIBench/policy/embodiedevo` to `--policy` and keep `upstream/`, `embodiedevo_runtime/`, and `prompts/` together.

Verify the adapter without a simulator or API key using the CPU unit test suite:

```bash
pytest "$bench/tests/policy_embodiedevo"
```

## Run Zero-shot, Direct, and Transfer

Prepare the [recorder](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/runs/) and host gateway, then choose a fresh output directory:

```bash
# Direct: Playground (6000 steps, single continuous session + reset settlements) -> Exam (2000 steps)
roborsibench run --protocol direct --scene supermarket --target A1 \
  --policy plugin/RoboRSIBench/policy/embodiedevo \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/embodiedevo-direct-a1"
roborsibench inspect "$PWD/runs/embodiedevo-direct-a1/direct/supermarket"

# Transfer preview and run (aggregates inherited A1 + A2 skills/ & lessons/ read-only via bwrap)
roborsibench plan --protocol transfer --scene supermarket --target B1
roborsibench run --protocol transfer --scene supermarket --target B1 \
  --policy plugin/RoboRSIBench/policy/embodiedevo \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/embodiedevo-transfer-b1"
```

## From the upstream workflow to an evaluation node

Upstream EmbodiedEvo relies on a Docker container (`--cap-drop ALL`, `:readonly` bind mounts on `skills/` and `lessons/`) talking to a host Python session over an `AF_UNIX` socket (`session.sock`).

RoboRSIBench natively supports this exact workspace paradigm **without Docker-in-Docker and without `AF_UNIX` sockets**:
1. **`core/workspace/versions.py` (`EXPERIENCE_DIRS` & `_EXPERIENCE_LOCAL`)**: RoboRSIBench already defines `EXPERIENCE_DIRS = ("skills", "lessons")` and ignores EmbodiedEvo's exact ephemeral workspace layout (`instruction.md`, `primitives`, `scripts`, `observations`, `submission`, `scratch`, `.roborsibench_ipc`) during experience snapshots.
2. **`core/workspace/coding.py` (`readonly_paths`)**: Calling `api.model.coding(handle=..., sandbox="workspace-write", readonly_paths=..., stop_on_finalizing=True)` **without `mcp_url`** keeps Codex's full `shell_tool`, `apply_patch`, `ripgrep`, and local `PIL` / `numpy` analysis while enforcing kernel-level `bwrap --ro-bind` read-only mounts on `/workspace/skills`, `/workspace/lessons`, `/workspace/instruction.md`, `/workspace/primitives`, `/workspace/scripts`, and `/workspace/observations` in Exam!
3. **Atomic file IPC via `.roborsibench_ipc/`**: Because `bwrap --bind <worktree> /workspace` shares the live workspace directory between Codex and the Policy process, `scripts/env.py` atomically writes `.roborsibench_ipc/req-<id>.json` (`os.replace`) and awaits `res-<id>.json` from the Policy's `asyncio` IPC watcher — preserving the exact `python3 scripts/env.py exec submission/solution.py [--include ...]` CLI and ~97.6% prompt-cache reuse across a single continuous session.

```mermaid
flowchart TD
    P["Policy.interact() reads 5 docs + introspects api.policy_available_keys"] --> W["Generate read-only primitives/primitives.md, scripts/env.py, observations/000000/"]
    W --> O["Open persistent Codex handle (sandbox=workspace-write)"]
    O --> I["Start asyncio FileIpcServer over .roborsibench_ipc/"]
    I --> C["api.model.coding(handle, readonly_paths=..., stop_on_finalizing=True)"]
    C --> A["Codex inspects observations/*/current_*.png offline + edits submission/solution.py"]
    A --> E["python3 scripts/env.py exec submission/solution.py [--include skills/foo.py]"]
    E --> X["InProcessExecutor: upstream interactive.py AST guard + persistent _exec_globals + 4 L1 primitives"]
    X --> S["SyncBridge -> api.action / api.read -> export lossless PNG + arrays.npz"]
    S -->|Continue| A
    A -->|Playground: reset| R["api.done / give_up (include_settled_attempt=True) -> return real settlement.score (keep _exec_globals!)"]
    R --> A
    A -->|Playground: finish or budget done| F["Native gate-free SHA-256 hashes() -> frozen-manifest.sha256 -> clean local dirs -> submit(**chosen)"]
    A -->|Exam: finish| D["Re-verify SHA-256 -> api.done / give_up(declaration_source='agent')"]
    S -->|Exam: STEP_LIMIT| FR["Export terminal observation_ref PNG -> 1-turn review on same handle -> api.done / give_up"]
```

### Strictly four native L1 primitives (faithful to upstream `primitives.md`)

Upstream `tasks/RoboDojo/Workspace/primitives/primitives.md` explicitly restricts submitted Python code to **only four primitives** (`get_instruction()`, `get_observation()`, `step(action)`, and Playground-only `reset()`) and explicitly states: *"There is no automatic planner or grasp primitive exposed to you."* EE pose targets in `step(action)` are handled transparently by native IK (leaving an arm unchanged if unsolvable).

This adapter preserves that exact contract across all RoboRSIBench embodiments:
- **Zero extra primitives**: No SAM3, no Contact-GraspNet, no VLA, and no `plan_motion` planner primitive exposed to submitted snippets.
- **Dynamic `api.policy_available_keys` surface**: At startup, `embodiment.py` inspects `api.policy_available_keys` and writes the exact schema into read-only `primitives/primitives.md`:
  - **Kitchen (`aloha-agilex`)**: Dual-arm Joint or world EE Pose `step(action)` (EE targets resolved transparently through native RoboRSIBench EE/IK) with normalized `0=closed, 1=open` grippers.
  - **Supermarket (`aloha-agilex-mobile`)**: Dual-arm + differential chassis velocity `[vx, 0]` / `[0, wz]`, exposing `sensor/navigation/map` and `sensor/scanner/result` inside `get_observation()` when granted.
  - **Laboratory (`autobio-ur5e-2f85` + auxiliary pipette)**: Primary arm Joint or EE Pose (automatically normalizing 2F-85 command polarity `0=open, 0.8=closed` vs. measured `0=closed, 1=open`) plus `other_robots` joint targets.

### Workspace layout and native gate-free freeze

| Path | Playground / Exam | Snapshotted? | Role |
| --- | --- | --- | --- |
| `skills/<scoped>/`, `lessons/<scoped>/` | Writable / **`bwrap --ro-bind` + SHA-256 verified** | **Yes** (`EXPERIENCE_DIRS`) | Reusable closed-loop `.py` skills, `.md` contracts, diagnostic lessons, and `frozen-manifest.sha256` |
| `instruction.md`, `primitives/primitives.md`, `scripts/env.py`, `observations/` | `bwrap --ro-bind` read-only (host writes observations) | No (`_EXPERIENCE_LOCAL` + cleaned on `submit()`) | Phase rules, dynamic embodiment manual, stdlib file-IPC client, lossless RGB PNGs + `arrays.npz` (no MP4/replay overhead) |
| `submission/solution.py`, `scratch/`, `.roborsibench_ipc/` | Writable / Writable | No (`_EXPERIENCE_LOCAL` + cleaned on `submit()`) | Incremental control snippet, offline analysis scripts, atomic request/response queue |
| `.cache/embodiedevo-continuation.json` | Writable / N/A | No (`SOURCE_IGNORED`) | Continuation state (`chosen`, `generation`, `seed`) for `roborsibench resume` |

Faithful to upstream `orchestrator/session_runner.py`, Playground freeze performs **no extra synthetic AST/side-effect rejection gate**: `submit()` rejects any symlink, hashes `skills/<scoped>/` and `lessons/<scoped>/` with upstream `orchestrator.files.hashes()`, writes `frozen-manifest.sha256`, defensively cleans `_EXPERIENCE_LOCAL` temporary directories, and calls `submit(**chosen)`.

## Adaptation record and source references

Local paths below start at `policy/embodiedevo/`. `embodiedevo_runtime/__init__.py` inserts `upstream/` onto `sys.path` and verifies `simulators/interactive.py` origin.

| Upstream reference | What RoboRSIBench changes and why | Local implementation |
| --- | --- | --- |
| [`simulators/interactive.py`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/simulators/interactive.py) | Imported verbatim (`NUMPY`, `SAFE_BUILTINS`, `numerical_import`, `validate_snippet`) inside an in-process persistent executor (`_exec_globals` preserved across submissions and Playground resets), replacing main-thread `SIGALRM` with `sys.settrace` wall-clock timeout | `embodiedevo_runtime/executor.py` |
| [`orchestrator/files.py`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/orchestrator/files.py) | Reuses `hashes()` (rejecting symlinks and computing full SHA-256 digests), `write_json()`, and `capture_writable_changes()` for native gate-free freezing and Exam integrity checks | `embodiedevo_runtime/workspace_mgr.py` |
| [`orchestrator/session_client.py`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/orchestrator/session_client.py) | Preserves the exact CLI (`exec [--include ...]`, `status`, `observe`, `instruction`, `reset`, `finish`), `source_snapshot()` path checks, and non-idempotent no-retry guard; swaps `AF_UNIX` transport for atomic `.roborsibench_ipc/` file exchange and adds `--status done\|give_up --reason` on `finish` | `embodiedevo_runtime/env_client_src.py`, `embodiedevo_runtime/ipc_server.py` |
| [`simulators/robodojo_api.py`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/simulators/robodojo_api.py) & [`primitives.md`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/tasks/RoboDojo/Workspace/primitives/primitives.md) | Keeps strictly the 4 native L1 primitives (`get_instruction`, `get_observation`, `step`, `reset`) while dynamically adapting observations, EE/Joint/Chassis/Aux actuation, and `primitives/primitives.md` to RoboRSIBench's 4 embodiments via `api.policy_available_keys` | `embodiedevo_runtime/embodiment.py`, `embodiedevo_runtime/primitives.py`, `embodiedevo_runtime/bridge.py` |
| [`playground.md`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/tasks/RoboDojo/Workspace/playground.md) & [`test.md`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/tasks/RoboDojo/Workspace/test.md) | Retains incremental segment discipline, ASCII rationale comments, `--include` reuse, and live skill/lesson authoring; adapts budget reporting, Exam zero-truth visual verification (`finish --status done`), Transfer multi-parent paths, and removes `replay.py` MP4 overhead | `prompts/playground.md`, `prompts/exam.md`, `embodiedevo_runtime/observations.py`, `policy.py` |

## Audit a run

- **Metering**: Inspect `model-usage.json`. Every Codex request runs through `by_source.gateway`; `by_source.policy` must be empty.
- **Kernel-Level Read-Only Freeze & Clean Snapshots**: Confirm that `skills/<scoped>/frozen-manifest.sha256` and `lessons/<scoped>/frozen-manifest.sha256` exist after Playground `submit()`, that no `_EXPERIENCE_LOCAL` directory (`observations/`, `.roborsibench_ipc/`, `submission/`, `scratch/`) or symlink leaks into `Versions.freeze()`, and that Exam enforces both `bwrap --ro-bind` (`readonly_paths`) and pre/post SHA-256 checks.
- **Autonomous Exam Declaration**: Confirm `declaration_source == "agent"` in `report.json`, including `STEP_LIMIT` frozen-frame review endings.

**Verification record, 2026-12-30** — Upstream pinned at `2c0c1a17a684744b5ea8f97022151e8cfba80230` (`Einsia/EmbodiedEvo@main`; verify upstream license before public redistribution). All 5 CPU unit tests in `tests/policy_embodiedevo` pass without a simulator or API key. Re-verify at the RoboRSIBench plugin root:

```bash
git rev-parse HEAD:policy/embodiedevo/upstream
git -C policy/embodiedevo/upstream rev-parse HEAD
python -c "import policy.embodiedevo.embodiedevo_runtime as e; print(e.UPSTREAM_INTERACTIVE)"
pytest tests/policy_embodiedevo
```
