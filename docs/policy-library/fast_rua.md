# Connect Fast-RUA to RoboRSIBench

[Policy Library](README.md) · [简体中文](fast_rua_zh.md)

> **Status**: Implemented and verified (`v1.0`). The `policy/fast_rua/` runtime, pinned `roboterax/Fast-RUA` submodule (`5c2f02c`), service launchers, packaging metadata, and CPU unit test suite (`tests/policy_fast_rua`) are complete.

Fast-RUA ([`roboterax/Fast-RUA`](https://github.com/roboterax/Fast-RUA), arXiv:2612.06021v3) is an optional open-weight real-time Robot-Use Agent policy integration for RoboRSIBench. Unlike test-time coding policies powered by hosted frontier APIs, Fast-RUA serves a dedicated post-trained open checkpoint (`Fast-RUA-27B-Real` / `Fast-RUA-27B-RL` / `Fast-RUA-Qwen4-35B-A3B-SFT`) locally over vLLM (+ optional DFlash2 speculative decoding for sub-second non-thinking turns) paired with its 3D-perception persistent Python REPL harness (`rua_harness`) and shared SAM3 segmentation server (`sam3_server.py`).

> **Scientific reporting scope (native Zero-shot vs. optional RSI extension)**: Native Fast-RUA **does not perform test-time recursive self-improvement (RSI)** — its adaptation happens offline via concise non-thinking SFT (co-trained 50:50 with thinking VQA) and online simulation GRPO RL, with frozen weights and no cross-episode memory at deployment. Accordingly, `policy/fast_rua/` separates two explicit modes via `policy.params.mode`:
> - `"zero_shot"` *(default — 100% faithful native baseline)*: Pure frozen open-weight evaluation with zero Playground curation.
> - `"self_curate"` *(optional Direct / Transfer RSI extension)*: Exploits Fast-RUA's preserved `enable_thinking=True` reasoning capability (from 50:50 VQA co-training) after each Playground settlement to distill Markdown skills into Fast-RUA's native `## Task-specific skill` prompt slot (zero closed-source API calls). Always label results from this mode explicitly as `Fast-RUA (self_curate)`.

> **Naming disambiguation (`roboterax/Fast-RUA` vs. `fast-rua/ORA`)**: This integration targets **`roboterax/Fast-RUA`** (RobotEra / Tsinghua IIIS, post-trained `<1 s` weights + `rua_harness`, arXiv:2612.06021v3). It is distinct from **`fast-rua/ORA`** (UCSD Hao AI Lab, training-free modular TypeScript + Python harness, arXiv:2612.45193), which belongs in a separate future `policy/ora/` integration.

> Both local `vllm` and `sam3` services run outside the host Codex gateway and are metered strictly through `api.model.request(...).attempt()` so every call and all four token counters (`input_tokens`, `output_tokens`, `cached_input_tokens`, `reasoning_tokens`) appear under `by_source.policy`. Use `plan` to inspect the schedule without starting GPU servers.

## Verify the revision and entry point

Complete [installation and preflight](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/install/), then start at the RoboEvolve root. Initialize the pinned Fast-RUA submodule and install the lightweight CPU-only policy dependencies (only 5 pure-CPU packages from `harness/requirements.txt`: `numpy`, `opencv-python-headless`, `pillow`, `httpx`, `pyyaml` — **no `torch`, `vllm`, or `verl` inside the Policy process**).

```bash
bench=plugin/RoboRSIBench
git submodule update --init -- "$bench"
git -C "$bench" submodule update --init -- policy/fast_rua/upstream
git -C "$bench/policy/fast_rua/upstream" rev-parse HEAD
python -m pip install -e "./$bench[fast_rua]"
roborsibench plan --protocol zero-shot --scene kitchen --target A1
```

Check that the revision matches [5c2f02c](https://github.com/roboterax/Fast-RUA/tree/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc) (`main`, Apache-2.0). The entry point `policy/fast_rua/policy.py` exports `Policy(BasePolicy)`. Keep `upstream/`, `fastrua_runtime/`, `prompts/`, `services/`, and `ports.json` together. Store model checkpoints and GPU virtual environments outside the policy directory.

Verify the adapter without GPU servers or a simulator using the CPU unit test suite:

```bash
pytest "$bench/tests/policy_fast_rua"
```

## Start the local vLLM and SAM3 providers manually

Both clients and operator service scripts read `policy/fast_rua/ports.json`. The defaults are `18080` for `vllm` and `18300` for `sam3`:

```json
{
  "vllm": 18080,
  "sam3": 18300
}
```

The operator starts two foreground GPU services in separate terminals before launching evaluation:

1. **vLLM server** (`Fast-RUA-27B-Real` recommended for RoboRSIBench Exam because its real-robot training aligns with autonomous `finish(status="done")` verification; `Fast-RUA-27B-RL` and `Fast-RUA-Qwen4-35B-A3B-SFT` are supported via environment variables). Must enable `--enable-auto-tool-choice --tool-call-parser qwen3_xml --reasoning-parser qwen3`, `--default-chat-template-kwargs '{"enable_thinking":false}'`, and `--max-images 48`. Use `--spec-method dflash` (`z-lab/Qwen3.8-27B-DFlash2`) for `<1 s` turns or `none` for standard batched serving (note: public 27B checkpoints omit MTP heads, so do not use `mtp`).
2. **Upstream SAM3 server** (`upstream/harness/services/sam3_server.py`): Keeps ViT trunk features in pinned CPU memory (flat GPU VRAM footprint) and supports text, point, and box prompts with SHA-256 image deduplication.

```bash
# Terminal 1: Start local vLLM (Fast-RUA-27B-Real + optional DFlash2)
bash plugin/RoboRSIBench/policy/fast_rua/services/start_vllm.sh \
  --model Haodong082399/Fast-RUA-27B-Real --spec-method dflash --gpu 0

# Terminal 2: Start upstream Fast-RUA SAM3 server
bash plugin/RoboRSIBench/policy/fast_rua/services/start_sam3.sh \
  --checkpoint /path/to/sam3.pt --gpu 1

# Terminal 3: Preflight both services (verifies non-thinking + thinking modes, qwen3_xml parsing, and SAM3 /health)
python plugin/RoboRSIBench/policy/fast_rua/services/check.py
```

## Run Zero-shot, Direct, and Transfer

Prepare the [recorder](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/runs/) and leave both local servers running:

```bash
# Zero-shot (default, 100% native Fast-RUA baseline)
roborsibench run --protocol zero-shot --scene kitchen --target A1 \
  --policy plugin/RoboRSIBench/policy/fast_rua \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/fastrua-zs-kitchen-a1"
roborsibench inspect "$PWD/runs/fastrua-zs-kitchen-a1/zero-shot/kitchen"

# Direct / Transfer (optional self_curate RSI extension; configure policy.params.mode="self_curate")
roborsibench plan --protocol transfer --scene kitchen --target B1
```

## From the upstream workflow to an evaluation node

Upstream `rua_harness` runs a two-tool loop (`python(code)` in a persistent REPL + `finish(status, summary)`) inside a forked worker subprocess (`kernel/host.py`, `Popen(..., start_new_session=True)` + `AF_UNIX` `socketpair`) against simulators that auto-terminate the instant a task succeeds.

In RoboRSIBench, `policy/sandbox.py` blocks `setsid`, `setpgid`, and `AF_UNIX` sockets (which would immediately crash `kernel/host.py` with `EPERM`), Exam never auto-terminates on success (requiring autonomous `api.done`), and `view/camera/*` uses OpenCV optical frames without ground-truth `robot_mask`. This adapter preserves Fast-RUA's exact `robot.*` API, `Camera.from_cv`, `DepthScene`, `Conversation`, and `Move`/`Thing` formatting while resolving every platform clash:

```mermaid
flowchart TD
    P["Policy.interact() verifies frozen-manifest.sha256 + reads 5 docs & resources/"] --> S["Pin initial RGB-D views + resources/ reference images into Conversation (images_max=20, images_low=14)"]
    S --> L["MeteredVllmClient POST /v1/chat/completions (enable_thinking=False, tools=[python, finish])"]
    L -->|python(code)| K["InProcessCellKernel (persistent ns + AST tail eval + cell_builtins + sys.settrace)"]
    K -->|robot.find / measure| M["MeteredSam3Client (:18300) + upstream DepthScene (Camera.from_cv + approx robot_mask)"]
    K -->|robot.goto / drive / gripper| A["SyncBridge -> api.robot.plan_ee / plan_motion / api.action"]
    A -->|Continue| L
    L -->|finish(status=done or give_up)| E{"Phase"}
    A -->|STEP_LIMIT in Exam| FR["Read frozen observation_ref -> 1-turn finish-only review on vLLM"]
    FR --> E
    E -->|Exam| X["api.done / api.give_up(declaration_source='agent')"]
    E -->|Playground zero_shot| Z["submit() without external curation"]
    E -->|Playground self_curate| SC["Settle for real score -> 1-turn vLLM (enable_thinking=True) -> update lessons/.../fast_rua/ -> next seed or seal & submit"]
```

### Three disk zones and KV-cache picture alignment

- **Durable experience (`self_curate` only)**: `<workspace>/<scoped_lessons>/fast_rua/` holds compact Markdown task skills (`skills/*.md`, mirroring upstream `harness/skills/franka/*.md`) and `frozen-manifest.sha256`. Zero symlinks; natively aggregates multi-parent skills under Transfer `compose_experience`.
- **Ephemeral scratch**: `$HOME/fastrua_ephemeral/` (`TMPDIR` and `cell_scratch/`, the sole path allowed by `guarded_open`), never captured by `Versions.freeze()`.
- **Picture window**: Forced to `images_max=20, images_low=14` (matching Fast-RUA's SFT/RL training window and staying safely inside vLLM's `--max-images 48`), with initial views and `resources/` reference images marked `pinned=True`.

## Adaptation record and source references

Local paths below start at `policy/fast_rua/`. `fastrua_runtime/__init__.py` inserts `upstream/harness/src` onto `sys.path` and checks `Path(rua_harness.__file__).resolve().parent == SOURCE / "rua_harness"`.

| Upstream reference | What RoboRSIBench changes and why | Local implementation |
| --- | --- | --- |
| [`kernel/host.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/kernel/host.py) & [`kernel/sandbox.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/kernel/sandbox.py) | Replaces subprocess `Popen(start_new_session=True)` (blocked by RoboRSIBench seccomp `setsid` ban) with an in-process `InProcessCellKernel` that directly imports upstream `cell_builtins` (29 allowed modules) and replicates AST tail-expression evaluation with `sys.settrace` timeouts | `fastrua_runtime/cell_kernel.py` |
| [`vision/cameras.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/vision/cameras.py) & [`vision/rgbd.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/vision/rgbd.py) | Imported verbatim. Calls native `Camera.from_cv(name, K, T_world_cam, W, H)` to convert RoboRSIBench OpenCV extrinsics to `rua_harness` OpenGL coordinates, and synthesizes a lightweight approximate `robot_mask` from wrist TCP / `view/kinematics` link capsules while keeping upstream MAD depth filtering and carry tracking | `fastrua_runtime/adapter.py` |
| [`vision/sam3_client.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/vision/sam3_client.py) & [`services/sam3_server.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/services/sam3_server.py) | Reuses upstream `sam3_server.py` unchanged via `services/start_sam3.sh`; subclasses `Sam3Client` as `MeteredSam3Client` to report every `/image` and `/segment` attempt through `api.model.request` | `fastrua_runtime/clients.py`, `services/start_sam3.sh` |
| [`runtime/conversation.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/runtime/conversation.py) & [`real/franka/session.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/real/franka/session.py) | Imported verbatim (`Conversation`, `Picture`). Adopts `FrankaSession`'s `finish(status="done")` extension and native `## Task-specific skill` Task Card slot, plus RoboRSIBench `STEP_LIMIT` frozen-frame review | `fastrua_runtime/worker.py`, `fastrua_runtime/skills.py`, `prompts/` |
| [`benches/pose.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/benches/pose.py) & `robot/{results,proxy}.py` | Imported verbatim (`+X` forward, `+Y` left, `+Z` up matching RoboRSIBench `odom`, plus exact `Move`/`Grip`/`Thing`/`Blocked`/`Dropped` formatting). Maps `goto(dry_run=...)` to `api.robot.plan_ee`/`plan_motion`, Supermarket `drive()` to pure `[vx, 0]`/`[0, wz]` A* navigation + `nav_map()` + `read_scanner()`, and Lab auxiliary pipettes to `move_aux_joints()` | `fastrua_runtime/motion.py`, `fastrua_runtime/navigation.py`, `fastrua_runtime/bridge.py` |
| [`serving/serve_vllm.sh`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/serving/serve_vllm.sh) | Launches local vLLM directly on `ports.json["vllm"]`; removes the extra `local_gateway.py` hop by enforcing `chat_template_kwargs={"enable_thinking": ...}`, `stream=False`, and 4-counter `api.model.request` metering inside `MeteredVllmClient` | `services/start_vllm.sh`, `services/check.py`, `fastrua_runtime/clients.py` |

## Audit a run

- **Dual-service Metering**: Inspect `model-usage.json`. Because Fast-RUA calls local vLLM and SAM3 directly, `by_source.gateway` should be empty, while `by_source.policy` must contain every vLLM inference turn (with complete `input_tokens`, `output_tokens`, `cached_input_tokens`, `reasoning_tokens` counters and `usage_complete == true`) and every SAM3 segmentation call.
- **Mode & Autonomous Declaration Check**: Confirm whether `mode` was `"zero_shot"` or `"self_curate"` before comparing scores across policies. In Exam, confirm `declaration_source == "agent"` and (in `self_curate` mode) verify `lessons/<scoped>/fast_rua/frozen-manifest.sha256` remained untouched.

**Verification record, 2026-12-30** — Upstream pinned at `5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc` (`roboterax/Fast-RUA@main`, Apache-2.0). All 3 end-to-end CPU unit tests in `tests/policy_fast_rua` (covering loopback vLLM + SAM3 metering, `Camera.from_cv`/`DepthScene`, `zero_shot`, `self_curate`, Transfer, and `STEP_LIMIT` review) pass without GPUs or a simulator. Re-verify at the RoboRSIBench plugin root:

```bash
git rev-parse HEAD:policy/fast_rua/upstream
git -C policy/fast_rua/upstream rev-parse HEAD
python -c "import policy.fast_rua.fastrua_runtime as fr; print(fr.UPSTREAM_RUA_HARNESS_PKG)"
pytest tests/policy_fast_rua
```
