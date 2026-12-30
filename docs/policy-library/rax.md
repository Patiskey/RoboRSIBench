# Connect RAX to RoboRSIBench

[Policy Library](README.md) · [简体中文](rax_zh.md)

RAX ([Robot Agent Exploration](https://github.com/robot-agent-exploration/rax)) is an optional policy distributed with RoboRSIBench. Rather than depending on external GPU vision servers, RAX equips a coding agent with calibrated RGB-D observations, OpenCV optical back-projection, zero-step offline Python analysis (`numpy` / `scipy` / `cv2` / `PIL`), and metered multimodal VLM perception to iteratively explore, compile deterministic Python controllers (`controller.py:main(ctx)`), rehearse them unattended, and build a verified cross-task skill library (`skill-library/`).

> Running the policy uses Codex and host-metered VLM calls and may incur charges. All coding turns go through `api.model.open` / `api.model.coding`, and all `vlm_generate` / terminal verification calls prefer `api.model.responses` (with `api.model.call` fallback), so 100% of token usage appears in `by_source.gateway` across both official Codex and custom loopback `--upstream` gateways. Use `plan` to inspect the schedule without a model.

## Verify the revision and entry point

Complete [installation and preflight](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/install/), then start at the RoboEvolve root. Initialize the pinned RAX submodule and install the lightweight CPU-only optional dependencies. **No external GPU service, local checkpoint weights, or `ports.json` is required.**

```bash
bench=plugin/RoboRSIBench
git submodule update --init -- "$bench"
git -C "$bench" submodule update --init -- policy/rax/upstream
git -C "$bench/policy/rax/upstream" rev-parse HEAD
python -m pip install -e "./$bench[rax]"
roborsibench plan --protocol direct --scene supermarket --target A1
```

Check that the revision matches [db744f5](https://github.com/robot-agent-exploration/rax/tree/db744f5950582c7c301f249192c0ed3c76517dd8) (`main`, Apache-2.0). The entry point `policy/rax/policy.py` exports `Policy(BasePolicy)`. Pass `plugin/RoboRSIBench/policy/rax` to `--policy` and keep `upstream/`, `rax_runtime/`, and `prompts/` together.

You can verify the adapter without a simulator or API key by running the CPU unit test suite:

```bash
pytest "$bench/tests/policy_rax"
```

## Run Zero-shot, Direct, and Transfer

Prepare the [recorder](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/runs/) and host gateway, then choose a fresh output directory.

```bash
# Direct: Playground (6000 steps) -> sealed skills + rehearsed controller -> Exam (2000 steps)
roborsibench run --protocol direct --scene supermarket --target A1 \
  --policy plugin/RoboRSIBench/policy/rax \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/rax-direct-a1"
roborsibench inspect "$PWD/runs/rax-direct-a1/direct/supermarket"

# Transfer preview and run (aggregates A1 + A2 skill-library/ without running parent controllers)
roborsibench plan --protocol transfer --scene supermarket --target B1
roborsibench run --protocol transfer --scene supermarket --target B1 \
  --policy plugin/RoboRSIBench/policy/rax \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/rax-transfer-b1"
```

To ablate Exam execution modes, set `policy.params.exam_mode` to:
- `"hybrid"` *(default)*: Compiled-First unattended `controller.py:main(ctx)` if a rehearsal-qualified controller matches the current `task_id`, followed by 1-shot lightweight visual verification (`api.model.call`), seamlessly waking Live Codex on the live scene (no reset) if verification fails or the controller errors.
- `"frozen"`: Compiled-First + 1-shot visual verification only; never wakes Live Codex.
- `"live"`: Skip compiled controllers and run Live Codex directly using inherited skills and notes.

## From the upstream workflow to an evaluation node

Upstream RAX separates its universal robot-agnostic skill specifications onto [`main`](https://github.com/robot-agent-exploration/rax/tree/db744f5950582c7c301f249192c0ed3c76517dd8) (12 skills covering exploration, localization, VLM checkpoints, autonomous control, continual learning, and memory), its simulation harness onto [`robodojo-behavior/native`](https://github.com/robot-agent-exploration/rax/tree/16e75db0c849f834e8fb8fc13c637192c0ed3c76517dd8), and its cross-session skill-library validator onto [`real/rainbow`](https://github.com/robot-agent-exploration/rax/tree/36c926cac11c8cb6563b899f180b9b05f412fb3a).

In RoboRSIBench, `policy/sandbox.py` blocks creating new `AF_UNIX` sockets, `setsid`, `ptrace`, nested `bwrap`, and writes to `/tmp`; `api.model.coding(mcp_url=...)` disables Codex's `shell_tool`; and `Versions.freeze()` forbids symlinks and only inherits `skills/` and `lessons/`. This adapter resolves all six constraints while preserving RAX's exact workflow:

```mermaid
flowchart TD
    P["Policy.interact() reads 5 docs + introspects embodiment"] --> Q{"Phase"}
    Q -->|Playground| M["Start loopback Streamable-HTTP MCP (127.0.0.1:<port>/mcp/)"]
    M --> C["Hosted Codex turn (stop_on_finalizing=True)"]
    C --> E["Explore via robot_* tools + 0-step run_offline_python"]
    E --> S["Persist dual-track assets:<br/>skills/.../rax/skill-library + controllers/<task_id><br/>lessons/.../rax/memory + handoff"]
    S --> R["skill_library_merge + register_controller + rehearse_controller"]
    R -->|Continue| E
    R -->|Budget done / qualified| F["submit() seals frozen-manifest.sha256 & submits best chosen"]

    Q -->|Exam| V["Verify every frozen-manifest.sha256"]
    V --> H{"Qualified controller for current task_id?"}
    H -->|Yes, Direct hybrid/frozen| K["Run controller.py:main(ctx) in-process via InProcessContext"]
    K -->|ok=True| TV["1-shot api.model.call visual terminal verification"]
    TV -->|verified=True| D1["api.done(declaration_source='agent')"]
    TV -->|verified=False, hybrid| L["Start MCP + Live Codex takeover (no reset!)"]
    K -->|failed/Unsure, hybrid| L
    H -->|No, Transfer / Zero-shot / live| L
    L --> D2["Live Codex invokes skills + declare_finish -> api.done / give_up"]
    L -->|STEP_LIMIT| FR["Read frozen observation_ref -> review-only declare_finish"]
```

### Dual-track experience and three disk zones

To satisfy both Direct (single-task speed/reliability) and Transfer (`compose_experience` across multiple parent tasks such as A1 + A2 -> B1) without violating `Versions.freeze()`:

| Zone | Path | Playground / Exam | Snapshotted? | Purpose |
| --- | --- | --- | --- | --- |
| Durable executable assets | `<workspace>/<scoped_skills>/rax/` | Writable / **Read-only + SHA-256 verified** | Yes (`skills/`) | `skill-library/{INDEX.md, skills/<slug>/...}`, `controllers/<task_id>/{controller.py, manifest.json}`, `frozen-manifest.sha256` |
| Durable memory notes | `<workspace>/<scoped_lessons>/rax/` | Writable / **Read-only + SHA-256 verified** | Yes (`lessons/`) | `memory/{PROGRESS.md, TIPS.md, INDEX.md}`, `handoff/README.md` |
| Ephemeral run cache | `$HOME/rax_ephemeral/` (`TMPDIR`) | Writable / Writable | **No** | Full-resolution RGB PNGs, uint16 mm depth PNGs, `meta.json`, `offline_out/`, controller `output/`, `scratch/` |

Continuation metadata for `roborsibench resume` is stored atomically at `.cache/rax-continuation.json` (excluded from snapshots by `SOURCE_IGNORED`). Neither symlinks nor `.git` directories are ever created inside the workspace.

### Phase permissions and configurable parameters

| Phase | Exposed MCP tool classes | At the budget boundary |
| --- | --- | --- |
| Playground | A-class robot/VLM tools (embodiment-gated), B-class `fs_*` + `run_offline_python`, C-class `status`, `run_controller`, `settle_and_reset`, `register_controller`, `rehearse_controller`, `skill_library_merge` | `stop_on_finalizing=True` interrupts the active coding turn on `STEP_LIMIT`; one brief wrap-up turn persists notes/skills/manifests without moving the robot, then `submit()` writes `frozen-manifest.sha256` and submits the highest-scoring settled attempt |
| Exam | A-class robot/VLM tools, B-class `fs_*` (**`skills` and `lessons` hard read-only**; `scratch` writable) + `run_offline_python`, C-class `status`, `run_controller`, `declare_finish` | On `STEP_LIMIT`, the adapter reads the frozen `observation_ref`, restricts the MCP server to `declare_finish` only, and runs a final review turn. If the agent does not declare, the adapter exits without fabricating `done` |

Supported `policy.params` keys: `exam_mode` (`"hybrid"` | `"frozen"` | `"live"`, default `"hybrid"`), `mcp_tool_timeout_s` (default `600` Playground / `300` Exam), `controller_timeout_s` (default `300`), `wrapup_reserve_seconds` (default `45`), `max_playground_turns` (default `6`), `max_exam_turns` (default `3`), and `wall_seconds`.

## Adaptation record and source references

Local paths below start at `policy/rax/`. The `upstream/` submodule pins `robot-agent-exploration/rax@main` (`db744f59`) unchanged; `rax_runtime/__init__.py` verifies required upstream skill files on import and serves them read-only via `fs_read("upstream_skills", ...)`.

| Upstream reference | What RoboRSIBench changes and why | Local implementation |
| --- | --- | --- |
| [`main/skills/`](https://github.com/robot-agent-exploration/rax/tree/db744f5950582c7c301f249192c0ed3c76517dd8/skills) (12 universal skills) | Kept unmodified inside `upstream/skills/`; verified at startup and read directly by Codex via `fs_read("upstream_skills", ...)`. `templates/robot-interface/SKILL.md` is adapted for RoboRSIBench's multi-embodiment tools | `upstream/skills/`, `rax_runtime/__init__.py`, `prompts/robot-interface.md` |
| [`robodojo-behavior/native:auto_research_agent/api/runtime.py`](https://github.com/robot-agent-exploration/rax/blob/16e75db0c849f834e8fb8fc13c637192c0ed3c76517dd8/auto_research_agent/api/runtime.py) | Replaces `AF_UNIX` `ROBODOJO_MCP_SOCKET` and nested `bwrap` (`BundleSandbox`) with an in-process `InProcessContext` (identical `ctx.call(...)` signature, disposable capability token, A-class allowlist) and guarded worker-thread executor (AST + import whitelist + path-fenced `open()` + `sys.modules` restore + `sys.settrace` timeout + `TerminalStop`) | `rax_runtime/context.py`, `rax_runtime/executor.py` |
| [`robodojo-behavior/native:services/controller/{frontend,gateway}.py`](https://github.com/robot-agent-exploration/rax/tree/16e75db0c849f834e8fb8fc13c637192c0ed3c76517dd8/services/controller) | Replaces `AF_UNIX` / `owner.lock` / `SIGSTOP` / external CLI launcher with an in-process loopback Streamable-HTTP MCP server (`mcp` 1.x & 2.x compatible + `uvicorn` on `127.0.0.1:<free_port>/mcp/`) adding `fs_*` and `run_offline_python` to replace disabled `shell_tool` | `policy.py`, `rax_runtime/mcp_server.py`, `rax_runtime/workspace_tools.py`, `rax_runtime/bridge.py` |
| [`robodojo-behavior/native:services/controller/gemini.py`](https://github.com/robot-agent-exploration/rax/blob/16e75db0c849f834e8fb8fc13c637192c0ed3c76517dd8/services/controller/gemini.py) | Removes direct OpenRouter HTTP calls and external API keys; reroutes `vlm_generate` and Exam visual verification to host-metered `api.model.call` | `rax_runtime/vlm.py` |
| [`docs/REAL_ROBOT_ADAPTATION.md`](https://github.com/robot-agent-exploration/rax/blob/db744f5950582c7c301f249192c0ed3c76517dd8/docs/REAL_ROBOT_ADAPTATION.md) & `services/behavior/tools.py` | Introspects `api.policy_available_keys`, `view/{description,arms,chassis,kinematics}`, and `other_robots` dynamically across Supermarket, Kitchen, and Lab; uses RoboRSIBench's **OpenCV optical convention** (`+X` right, `+Y` down, `+Z` forward — no OmniGibson USD `-Y/-Z` flip) and pure `[vx, 0]` / `[0, wz]` A* navigation | `rax_runtime/embodiment.py`, `rax_runtime/scene.py`, `rax_runtime/motion.py`, `rax_runtime/navigation.py` |
| [`real/rainbow:services/skill_library.py`](https://github.com/robot-agent-exploration/rax/blob/36c926cac11c8cb6563b899f180b9b05f412fb3a/services/skill_library.py) | Ports the full 7-section `SKILL.md` + `### Perception checkpoints` + `def main(ctx)` + `evidence/runs.jsonl` (8 keys, >=2 unattended runs for `verified`, <=400 kB images) validator without nested `.git` repos, combined with scope-relative `frozen-manifest.sha256` and multi-parent Transfer aggregation | `rax_runtime/skills.py`, `rax_runtime/memory.py` |

### What the agent can read and how it controls the robot

- **Cameras & Depth**: `robot_observe` reads all authorized cameras, depth arrays, optical poses, and robot states from one coherent frame, writes full-resolution `<cam>.png`, uint16 mm `<cam>_depth.png`, and `meta.json` (`K`, `T_odom_opt`) to `$HOME/rax_ephemeral/frames/<frame_id>/`, and returns inline <=640 px previews with `preview_scale`. `robot_pixel_to_position` is automatically hidden when no calibrated RGB-D camera is authorized (e.g., RGB-only scenes).
- **Special Sensors & Maps**: Authorized task sensors named in the prompt docs (such as `sensor/scanner/result` in Supermarket A5 or `sensor/navigation/map`) are exposed via `robot_read_sensor`. Mobile navigation tools (`robot_base_is_free`, `robot_base_navigate`) appear only when `view/chassis`, `sensor/navigation/map`, and `navigation.map` are all granted.
- **Arms, Grippers & Auxiliary Robots**: `robot_plan_ee` and `robot_plan_motion` delegate to `api.robot.plan_ee` / `api.robot.plan_motion` (static collision geometry) using `odom` TCP poses (`tcp2ee` applied internally). `robot_execute_plan` checks start-joint drift (`<= 0.08 rad`) and convergence (`<= 0.02 rad`). `robot_step_joints` supports direct joint stepping for micro-approaches and auxiliary robots listed in `other_robots` (such as Lab dexterous hands / pipettes).

## Audit a run

- **Metering**: Inspect `model-usage.json` under the scene output directory. Both Codex sessions and `vlm_generate` / terminal verifier calls flow through the host gateway (`by_source.gateway`); `by_source.policy` should be empty (zero un-metered external HTTP calls).
- **Experience Freeze & Transfer Provenance**: Confirm that `skills/<scoped>/rax/frozen-manifest.sha256` exists after Playground `submit()`. Its scope-relative paths cover both `skills/.../rax/` and the paired `lessons/.../rax/` tree, so parent manifests remain intact under `compose_experience`. In Exam, any 1-byte modification raises `RuntimeError("Frozen RAX experience changed ...")`. In Transfer (e.g., B1), verify in `verification` / `coding.tool` events that parent controllers were **not** executed and inherited skills were invoked via `run_controller(skill_slug=...)`.
- **Clean Workspace Invariant**: Verify zero symlinks and zero `.git` directories exist inside workspace snapshots.

**Integration record, 2026-12-30** — Upstream pinned at `db744f5` (`robot-agent-exploration/rax@main`); protocol references `robodojo-behavior/native@16e75db` and `real/rainbow@36c926c`. Run these read-only audit commands at the RoboRSIBench plugin root:

```bash
git rev-parse HEAD:policy/rax/upstream
git -C policy/rax/upstream rev-parse HEAD
(
cd policy/rax
git diff --no-index -- "upstream/skills/templates/robot-interface/SKILL.md" "prompts/robot-interface.md" || test "$?" -eq 1
git log -5 --oneline -- policy.py rax_runtime prompts upstream
)
pytest tests/policy_rax
```
