# Connect RPent to RoboRSIBench

[Policy Library](README.md) · [简体中文](rpent_zh.md)

> **Status**: Implemented and verified (`v1.0`). The `policy/rpent/` runtime, pinned `RLinf/RPent` submodule (`c288907`), packaging metadata, and CPU unit test suite (`tests/policy_rpent`) are complete.

RPent ([Recursive Physical Agent](https://github.com/RLinf/RPent)) is an optional policy integration for RoboRSIBench. Faithful to upstream RPent's default `tools` mode (`--policy-mode tools`), it exposes a pure MCP tool-calling loop backed directly by upstream `rpent`'s `HttpMcpServer`, `Toolkit`, `WorldMapQueries`, OpenCV RGB-D geometry (`components.tools.rgbd`), and three-layer structured Markdown memory (`MEMORY.md`, `global/`, `task-family/`, `task-specific/`).

> Running the policy uses Codex through the evaluation host and may incur charges. Exploration and curation sessions open via `api.model.open` and run through `api.model.coding`, so Codex usage is recorded under `by_source.gateway`. When an optional operator-managed SAM3 service is configured in `ports.json`, every segmentation request is metered through `api.model.request` under `by_source.policy`. Use `plan` to inspect the schedule without a model.

## Verify the revision and entry point

Complete [installation and preflight](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/install/), then start at the RoboEvolve root. Initialize the pinned RPent submodule and install the lightweight CPU-only optional dependencies. Because upstream `rpent/planner/base.py` guards `pydantic_ai` behind `TYPE_CHECKING`, the Policy process imports `rpent.*` and `components.tools.rgbd.*` directly without installing `rpent[planner]` (`pydantic-ai`, `openai-codex`, `claude-agent-sdk`, `torch`, or any VLA runtime).

```bash
bench=plugin/RoboRSIBench
git submodule update --init -- "$bench"
git -C "$bench" submodule update --init -- policy/rpent/upstream
git -C "$bench/policy/rpent/upstream" rev-parse HEAD
python -m pip install -e "./$bench[rpent]"
roborsibench plan --protocol direct --scene supermarket --target A1
```

Check that the revision matches [c288907](https://github.com/RLinf/RPent/tree/c2889077e36d47714245a81f04c0f5759c155001) (`main`, Apache-2.0). The entry point `policy/rpent/policy.py` exports `Policy(BasePolicy)`. Pass `plugin/RoboRSIBench/policy/rpent` to `--policy` and keep `upstream/`, `rpent_runtime/`, `prompts/`, and optional `ports.json` together.

Verify the adapter without a simulator or API key using the CPU unit test suite:

```bash
pytest "$bench/tests/policy_rpent"
```

## Optional SAM3 provider (faithful to native RPent)

Upstream RPent includes a native RGB-D toolkit (`components/tools/rgbd/`) with both pure calibrated RGB-D `back_project` (used by `robots/metaworld`) and SAM3-backed `segment` (used by `robots/{libero,robodojo,dual_franka}` via the `Segmenter` protocol).

- **Default (zero external GPU services)**: If `policy/rpent/ports.json` is absent or omits `sam3`, the adapter automatically hides `segment` and runs pure calibrated RGB-D (`back_project`, `sample_world_xyz`, `query_world_map`).
- **With SAM3 enabled**: Reuse an operator-managed SAM3 service (for example the same `services/start.sh sam3` server documented in [ASPIRE](aspire.md)) and record its port in `policy/rpent/ports.json`:

```json
{
  "sam3": 8114
}
```

When `sam3` is present, `RoboRSIBenchSam3Segmenter` implements upstream RPent's `Segmenter` protocol, registers native `components.tools.rgbd.segment`, and wraps every HTTP inference call in `api.model.request(role="vision", model="sam3").attempt()`.

## Run Zero-shot, Direct, and Transfer

Prepare the [recorder](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/runs/) and host gateway, then choose a fresh output directory:

```bash
# Direct: Playground (6000 steps, per-seed explore + post-settlement curation) -> Exam (2000 steps)
roborsibench run --protocol direct --scene supermarket --target A1 \
  --policy plugin/RoboRSIBench/policy/rpent \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/rpent-direct-a1"
roborsibench inspect "$PWD/runs/rpent-direct-a1/direct/supermarket"

# Transfer preview and run (aggregates inherited A1 + A2 lessons/*/rpent/ read-only)
roborsibench plan --protocol transfer --scene supermarket --target B1
roborsibench run --protocol transfer --scene supermarket --target B1 \
  --policy plugin/RoboRSIBench/policy/rpent \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/rpent-transfer-b1"
```

## From the upstream workflow to an evaluation node

RoboRSIBench's hosted coding channel (`core/interface/model.py`) natively defaults `mcp_name="rpent"` when `mcp_url` is supplied, matching upstream `HttpMcpServer` (`SERVER_NAME = "rpent"`, stateless Streamable-HTTP on `127.0.0.1:<free_port>/mcp/`, zero `AF_UNIX` sockets or subprocesses).

Faithful to upstream `rpent/cli/main.py` and `rpent/cli/policy.py` (which restrict `--explore` and memory evolution to `--policy-mode tools` and disable memory under `--policy-mode code`), this integration focuses exclusively on native `tools` mode with zero VLA dependencies (`action_model_available=False`).

```mermaid
flowchart TD
    P["Policy.interact() reads 5 docs + introspects embodiment"] --> Q{"Phase"}
    Q -->|Playground| C["Open persistent read-only rpent-curator handle"]
    C --> W["Per-seed exploration: open rpent-explorer handle + fresh HttpMcpServer"]
    W --> R["api.model.coding(handle, mcp_url, mcp_name=rpent, stop_on_finalizing=True)"]
    R -->|Agent calls finish| D["Settle via api.done / give_up (seed_mode=random, include_settled_attempt=True)"]
    R -->|STEP_LIMIT / WALL_LIMIT| T["Capture terminal code and enter finalizing window"]
    D --> U["Update best chosen generation + .cache/rpent-continuation.json"]
    U --> M["1-turn rpent-curator with real settlement.score -> write memory_inbox -> memory.merge_memory()"]
    T --> M
    M -->|Budget left and under max_seeds| W
    M -->|Done| F["seal_manifest() writes frozen-manifest.sha256 -> submit(**chosen)"]

    Q -->|Exam| V["Verify every lessons/**/rpent/frozen-manifest.sha256 + aggregate parent MEMORY.md"]
    V --> E["Open read-only rpent-exam handle + fresh HttpMcpServer (no write tools)"]
    E --> X["api.model.coding(handle, mcp_url, mcp_name=rpent, stop_on_finalizing=True)"]
    X -->|Agent calls finish| S["Re-verify manifests -> api.done / give_up(declaration_source='agent')"]
    X -->|STEP_LIMIT without finish| FR["Read frozen observation_ref -> 1-turn review on same handle -> api.done / give_up"]
```

### Why Playground splits exploration and post-settlement curation

1. **Ground-truth score attribution**: Unlike upstream RPent environments that expose live `solved()` checks mid-episode, RoboRSIBench Playground reveals real `settlement["score"]` only after `api.done`/`api.give_up` settles. Separating a lightweight read-only `rpent-curator` turn immediately after settlement (and also inside `finalizing` if `STEP_LIMIT` triggers) prevents unverified false-positive lessons from entering the 3-layer memory store.
2. **Avoiding the `HttpMcpServer` finish latch**: Upstream `build_mcp_server` flips a closure-scoped `finished = True` permanently after the first `finish` tool call. Launching one fresh `HttpMcpServer` per Playground seed avoids cross-seed lockout while keeping the latch as an ideal post-declaration guard in Exam.
3. **Mandatory handle for `stop_on_finalizing=True`**: RoboRSIBench requires `stop_on_finalizing=True` to pair with an explicit handle from `api.model.open()`. Opening `rpent-explorer` / `rpent-exam` handles ensures clean interruption on `STEP_LIMIT` and seamless same-handle frozen-frame review.

### Three disk zones and strict memory isolation

Upstream `MemoryManager` resolves relative paths against `get_repo_root()` (read-only `upstream/`), permits writes outside `self._root`, and stores `_internal/{merge.lock, inbox/, merged/, conflicts/}` directly inside `self._root`. `RoboRSIBenchMemoryManager` subclasses `MemoryManager` to fix all three issues while preserving 100% of upstream's YAML frontmatter schema, canonical-ID deduplication, evidence counting, `merge_memory()`, and `rebuild_index()`:

| Zone | Path | Playground / Exam | Snapshotted? | Purpose |
| --- | --- | --- | --- | --- |
| Durable 3-layer memory | `<workspace>/<scoped_lessons>/rpent/` | Published via `merge_memory()` only / **Read-only + SHA-256 verified** | Yes (`lessons/`) | `MEMORY.md`, `global/*.md`, `task-family/*.md`, `task-specific/*.md`, `frozen-manifest.sha256` |
| Host platform inputs | `<workspace>/prompts/`, `<workspace>/resources/` | Read-only / Read-only | No | Five platform docs (`protocol`, `instruction`, `environments`, `embodiments`, `sensors`), `task.json`, reference images |
| Ephemeral session store | `$HOME/rpent_ephemeral/` (`TMPDIR`) | Writable / Writable | **No** | `session_<gen>/` (`EnvState` PNGs + pruned `world_xyz.npy`), `memory_internal/` (`merge.lock`, `inbox/`, `merged/`, `conflicts/`), `notes/` |

Continuation metadata for `roborsibench resume` is stored at `.cache/rpent-continuation.json` (excluded from snapshots by `SOURCE_IGNORED`). Zero symlinks are ever created. In Transfer (`A1 + A2 -> B1`), `RoboRSIBenchMemoryManager` discovers every inherited `lessons/**/rpent/` directory under `compose_experience`, verifies every parent `frozen-manifest.sha256`, and builds a unified read-only overview for `read_text_file`.

### Phase permissions and configurable parameters

| Phase | Exposed MCP tools | At the budget boundary |
| --- | --- | --- |
| Playground | `read_text_file`, `list_dir`, `finish`, `observe`, `sample_world_xyz`, `query_world_map`, `back_project`, optional `segment`, embodiment-gated motion/navigation/scanner tools | `stop_on_finalizing=True` interrupts the explorer turn on `STEP_LIMIT`/`WALL_LIMIT`; the persistent read-only `rpent-curator` runs one final curation turn during `finalizing`, merges drafts into `lessons/<scoped>/rpent/`, writes `frozen-manifest.sha256`, and calls `submit(**chosen)` |
| Exam | Same read-only memory, perception, and embodiment tools + `finish` (**zero write tools**; `MemoryManager` refuses all writes) | On `STEP_LIMIT`, the adapter reads `observation_ref` and runs a 1-turn review on the same `rpent-exam` handle so the model autonomously declares `done` or `give_up` (`declaration_source="agent"`) |

Supported `policy.params` keys: `max_seeds` (default `6`), `mcp_tool_timeout_s` (default `600` Playground / `300` Exam), `keep_last_depth_steps` (default `4` for `EnvState.prune_artifacts`), `summary_seconds` (default `60`), and `wall_seconds`.

## Adaptation record and source references

Local paths below start at `policy/rpent/`. `rpent_runtime/__init__.py` inserts `upstream/` onto `sys.path` and verifies `Path(rpent.__file__).resolve().parent == SOURCE / "rpent"`.

| Upstream reference | What RoboRSIBench changes and why | Local implementation |
| --- | --- | --- |
| [`rpent/planner/utils/http_mcp_server.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/planner/utils/http_mcp_server.py) | Imported verbatim (`SERVER_NAME = "rpent"`, stateless Streamable-HTTP on `127.0.0.1`) on `mcp 1.x`, with a transparent `mcp>=2.0` compatibility wrapper reusing upstream `mcp_result` and `finish_payload`. One fresh server is started per seed to avoid the single-session `finished = True` latch across Playground seeds | `rpent_runtime/worker.py` |
| [`rpent/tools/toolkit.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/tools/toolkit.py) & `common.py` | Subclassed as `RoboRSIBenchToolkit(Toolkit)` with `action_model_available=False` (zero VLA). Intercepts all 7 terminal `ToolError` codes in `SyncBridge` before `Toolkit._invoke_handler` can swallow them or invoke live `get_env_state()` on a frozen scene | `rpent_runtime/toolkit.py`, `rpent_runtime/bridge.py` |
| [`rpent/tools/world_coordinates.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/tools/world_coordinates.py) & [`rpent/spatial/projection.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/spatial/projection.py) | Imported verbatim. Computes `world_xyz.npy` using native `world_from_depth(..., camera_axes="opencv")` matching RoboRSIBench's OpenCV optical cameras, exposing batch `sample_world_xyz` (up to 256 pixels) and `query_world_map` | `rpent_runtime/scene.py`, `rpent_runtime/toolkit.py` |
| [`components/tools/rgbd/`](https://github.com/RLinf/RPent/tree/c2889077e36d47714245a81f04c0f5759c155001/components/tools/rgbd) | Imported verbatim (`back_project`, `segment`, `ObservationProvider`). Registers native `segment` automatically when `ports.json["sam3"]` is configured via a metered `RoboRSIBenchSam3Segmenter` | `rpent_runtime/scene.py`, `rpent_runtime/sam3.py`, `rpent_runtime/toolkit.py` |
| [`rpent/memory/manager.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/memory/manager.py) | Subclassed as `RoboRSIBenchMemoryManager` to enforce strict read/write whitelists, redirect `_internal/` into `$HOME/rpent_ephemeral/memory_internal/`, aggregate multi-parent Transfer memories under `lessons/**/rpent/`, and seal/verify `frozen-manifest.sha256` | `rpent_runtime/memory.py` |
| [`rpent/session/base.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/session/base.py) | Imported verbatim with `output_dir` redirected to `$HOME/rpent_ephemeral/session_<gen>` and `prune_artifacts` rolling cleanup | `rpent_runtime/scene.py` |
| [`rpent/prompt/`](https://github.com/RLinf/RPent/tree/c2889077e36d47714245a81f04c0f5759c155001/rpent/prompt) | Reuses prompt builders while overriding `workflow.success` and `explore` sections to remove native `solved()` ground-truth assumptions and inject RoboRSIBench budgets and platform docs | `prompts/`, `rpent_runtime/prompts.py` |
| `robots/*` (replaced) | Introspects `api.policy_available_keys` dynamically across Supermarket, Kitchen, and Lab, handling UR5e 2F-85 gripper polarity inversion (`0=open, 0.8=closed` command vs `0=closed, 1=open` state), auxiliary `other_robots` pipettes, A* `[vx, 0]` / `[0, wz]` base navigation, and Supermarket barcode scanners | `rpent_runtime/embodiment.py`, `rpent_runtime/motion.py`, `rpent_runtime/navigation.py` |

### What the agent can read and how it controls the robot

- **RGB-D & 3D Queries**: `observe` captures coherent multi-camera RGB-D frames and persists `world_xyz.npy` under `$HOME/rpent_ephemeral/`. Zero-step read-only tools `sample_world_xyz`, `query_world_map`, and `back_project` operate on recorded frames without spending simulation steps. When `ports.json["sam3"]` is configured, native `segment` returns masked 3D object coordinates and annotated previews.
- **Embodiment-Gated Actuation**: `plan_ee` and `plan_motion` dry-run and cache `plan_id` via `api.robot.plan_ee` / `api.robot.plan_motion` before `execute_plan(plan_id)` consumes control steps. `move_gripper` normalizes open/close semantics across ALOHA and Lab UR5e 2F-85. `move_aux_joints`, `navigate_to` / `drive_base`, and `read_scanner` appear only when the current scene grants `other_robots`, `sensor/navigation/map`, or `sensor/scanner/result`.

## Audit a run

- **Metering**: Inspect `model-usage.json`. All Codex explorer and curator turns appear in `by_source.gateway`. Without SAM3, `by_source.policy` must be empty; with SAM3 configured in `ports.json`, every segmentation request appears under `by_source.policy`.
- **Memory Integrity & Clean Snapshots**: Confirm that `lessons/<scoped>/rpent/frozen-manifest.sha256` exists after Playground `submit()`, that no `_internal/` directory or symlink exists under `lessons/`, and that Exam raises `RuntimeError` if any inherited memory file is altered.
- **Autonomous Exam Verification**: Confirm `declaration_source == "agent"` in `report.json`, including episodes that reach `STEP_LIMIT` and enter frozen-frame review.

**Verification record, 2026-12-30** — Upstream pinned at `c2889077e36d47714245a81f04c0f5759c155001` (`RLinf/RPent@main`, Apache-2.0). All 11 CPU unit tests in `tests/policy_rpent` pass without a simulator or API key. Re-verify at the RoboRSIBench plugin root:

```bash
git rev-parse HEAD:policy/rpent/upstream
git -C policy/rpent/upstream rev-parse HEAD
python -c "import policy.rpent.rpent_runtime as r; print(r.UPSTREAM_RPENT_PKG)"
pytest tests/policy_rpent
```
