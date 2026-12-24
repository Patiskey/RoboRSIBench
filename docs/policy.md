# RoboRSIBench iteration protocol and policy integration

[简体中文](policy_zh.md) · [Task IDs](../README.md) · [Evaluation protocols](#evaluation-protocols) · [Single-task test](#single-task-test) · [Connect ASPIRE](#connect-aspire) · [Scoring rules](#scoring-rules) · [Batch runs](#running-evaluation-protocols)

## Evaluation protocols

The protocol determines which experience is available at the start of each exam. The two phases are Playground and Exam. The `phase` field returns `playground` and `exam` respectively. All three protocols use the same exam success criteria.

| Protocol | Playground schedule | Exam input version | Default exam coverage |
| --- | --- | --- | --- |
| Zero-shot (`zero-shot`) | Skip the Playground and evaluate immediately | Initial policy version, `baseline` | All 30 tasks across three scenes |
| Direct (`direct`) | Start each task in a separate Playground session from `baseline`, then evaluate that same task | The version submitted by that task's Playground session | All 30 tasks across three scenes |
| Transfer (`transfer`) | Run the graph prerequisites in the Playground before evaluating the target | A version containing only prerequisite experience for that target | B1–B3 and C1–C2 in each scene, 15 tasks total |

For supermarket B1, Zero-shot evaluates B1 immediately, Direct runs B1 in the Playground before evaluating B1, and Transfer runs A1 and A2 in the Playground before evaluating B1. Direct uses separate Playground and exam seeds and isolates experience by task.

In Transfer, a B task may become a Playground node for a C task after its own exam. That session benefits downstream tasks only. Changes made during an exam are never inherited.

**Which version starts supermarket B1 under each protocol?**

```mermaid
flowchart TD
    A["Baseline policy"] --> Z["Zero-shot"]
    A --> D["Direct"]
    A --> T["Transfer"]
    Z --> Z1["Use the baseline"]
    D --> D1["Playground B1 and submit"]
    T --> T1["Playground A1, then A2<br/>Submit after each"]
    Z1 --> ZE["B1 exam"]
    D1 --> DE["B1 exam"]
    T1 --> TE["B1 exam"]
    classDef exam fill:#e0f5ed,stroke:#489b82
    class ZE,DE,TE exam
```

## Transfer prerequisites

The table lists immediate prerequisites. The scheduler expands transitive dependencies and groups Playground sessions by input version. Separate branches may run the same Playground task on different input versions.

| Target | Supermarket | Kitchen | Laboratory |
| --- | --- | --- | --- |
| B1 | A1, A2 | A2, A3, A4 | A1 |
| B2 | A3 | A4, A1 | A1, A2, A3 |
| B3 | A2, A3, A4, A5 | A2, A5 | A4, A5 |
| C1 | B1, B2 | B1, B2, B3 | B1, B2, B3 |
| C2 | B1, B3 | B1, B3 | B2, B3 |

With two exam seeds per target, the protocols schedule 60, 60 and 30 exam attempts respectively. For comparisons across protocols, use matching sets of target tasks and seeds and report Playground budgets separately.

## Compare execution plans

These `--protocol` commands require a build with batch evaluation support. Check `roborsibench plan --help` first. If the option is absent, use [a single-scene configuration](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/tasks/). The base graph may differ from a protocol graph.

```bash
for protocol in zero-shot direct transfer; do
  roborsibench plan --protocol "$protocol" --scene supermarket --target B1
done
```

[Run one protocol or all three](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/runs/)

## Components and interaction sequence

## Components and isolation boundaries

The `roborsibench run` command starts an evaluation with the following components.

| Component | Scope | Responsibilities |
| --- | --- | --- |
| Exam Server | Evaluation run | Schedule task nodes, advance simulation, manage budgets and experience versions, run Check and aggregate results |
| Exam Client | One Playground session or exam seed | Connect to the server, apply the sandbox, load `agent.py` or `policy.py` and run the policy |
| Policy | Current client process | Access authorized operations through `self.api`, run the decision loop and submit results |
| External model service | Independent operator-managed process | Load model weights, handle policy inference requests and return results |

**Processes and sandbox boundaries**

```mermaid
flowchart TB
    S["Exam Server<br/>Schedule · Simulate<br/>Score · Version"]
    G["Host Codex gateway<br/>model.call · model.coding"]
    subgraph C["Exam Client · Policy sandbox"]
        API["PolicyClient · self.api"]
        P["agent.py / policy.py · Policy"]
        K["Codebase<br/>Policy · ports.json"]
        W["Workspace<br/>Memory + task inputs"]
        API <--> P
        K --> P
        P <--> W
    end
    S <-->|Observations · Actions · Receipts| API
    S -->|Codex requests and token metering| G
    U["Operator"] -->|Manual start and stop| T["External SAM service<br/>Separate Python"]
    F["Policy source<br/>ports.json"] -.->|Read at startup| T
    F -.->|Snapshot| K
    P <-->|HTTP| T
```

**All Codex calls must go through the evaluation host.** The benchmark cannot meter tokens for calls that bypass the host.

**Sandbox boundary.** The [client runner](https://github.com/Scalelab-Evolve/RoboRSIBench/blob/main/policy/runner.py) connects to the server and applies Landlock and seccomp before importing the policy entry point. The restrictions cover module imports, top-level code and policy execution. The host runs built-in `model.coding` sessions in a separate environment.

**Port configuration.** The dotted lines indicate two uses of `ports.json`. The operator starts the external service before evaluation. The service reads the file from the policy source directory. The policy reads the copy in the run's read-only snapshot.

## Client lifecycle

**Exam Client and Exam Server**

```mermaid
sequenceDiagram
    participant S as Exam Server
    participant C as Exam Client
    participant P as Policy
    S->>S: Select node, scene and input version
    S->>C: Start runner in workspace
    C->>S: Connect request and receipt channels
    C->>C: Apply sandbox
    C->>P: Import the policy entry point and create Policy
    P->>S: Automatic handshake
    S-->>P: Phase and observation grants
    loop Until retry or submission
        P->>S: Read task and observations
        S-->>P: State, images and budget
        P->>P: Infer and check evidence
        P->>S: Act if necessary
        S-->>P: Action receipt
    end
    alt Playground
        opt Retry
            P->>S: done / give_up / reset
            S-->>P: Score and restart the observation loop
        end
        P->>S: Save experience and submit finish
        S->>S: Freeze workspace version
    else Exam
        P->>S: Declare done or give_up
        S->>S: Score declaration and terminal Check
    end
    S->>C: Reap processes and archive records
```

After a playground attempt the same process can read the new scene. At the step limit, use the error receipt to [submit](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/submission/).

[Trace workspace versions](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/inheritance/) · [Explore external service lifecycles](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/services/)

## Evaluation lifecycle

## Integration steps

| Step | Expected result |
| --- | --- |
| [Lifecycle](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/architecture/) | Identify playground nodes and isolated exam seeds |
| [Configuration](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/observation-config/) | Select tasks, budgets, permissions and default frame contents |
| [Workspace initialization](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/workspace/) | Start from read-only code and load inherited files and [platform prompts](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/prompts/) |
| [Start third-party services](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/services/) | Start and probe any services before launching the policy |
| [Runtime keys](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/observations/) | Read authorized data from one frame, [act](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/actions/) and check receipts |
| [Reset and submit](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/submission/) | Submit playground files and declare an outcome per exam seed |

Use the [model-free example](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/) to test setup, then try the [custom loop](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/interaction/). See the [API Reference](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/client/) for signatures, argument types and results.

## One policy invocation

Each playground node or exam seed starts a policy instance. The runner handles the handshake and calls `interact()` once. The policy controls the loop and may read multiple times, run a model, send an action and read again. Only actions spend action steps. Inference and waiting still cost wall time.

**From construction to submission**

```mermaid
flowchart TD
    A["Create Policy(api)"] --> H["Automatic handshake()"]
    H --> I["Enter interact()"]
    I --> R["api.read observations and budget"]
    R --> M["Policy reasoning and API calls"]
    M --> D{"Next step"}
    D -->|Observe again| R
    D -->|Act| X["api.action"]
    X -->|Receipt| R
    X -->|STEP_LIMIT| F["Policy reviews frozen evidence"]
    D -->|End attempt| T["api.done or api.give_up"]
    T -->|Playground retry| R
    T -->|Submit playground| S["submit saves experience and calls api.finish"]
    T -->|Exam| E["End seed"]
    F -->|Playground| S
    F -->|Exam| T
```

## Choose a policy

- Subclass `BasePolicy` and implement `interact()`. Use `self.api` for communication. To persist experience, write files in `submit()` before calling `super().submit(...)`.
- Try `SimplePolicy` for a working Codex example. It reuses a session, reads observations and translates model replies into actions. Model calls may incur charges.

The runner closes the connection after `interact()` returns. Complete [submission](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/submission/) before returning. Disconnection interrupts requests and the runner reports the error.

For [ASPIRE](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/aspire/), check out the pinned revision and configure the shared SAM3 and Contact-GraspNet ports.

## Run your first policy

**Route every Codex request through the evaluation host.** Use `model.call` for inference or `model.open` and `model.coding` for coding sessions. Launching Codex independently or contacting its upstream API directly bypasses the benchmark’s token meter.

## Prerequisites

Follow the [installation guide](https://scalelab-evolve.github.io/docs/en/docs/roboevolve/install/) to configure the simulator, evaluation plugin and assets. Run all commands in one Bash session from the **RoboEvolve repository root**.

The minimal example uses GPU 0 and the default Linux Landlock sandbox. It requires neither model credentials nor LeRobot.

## Policy directory

`--policy` accepts a local directory path. For an existing policy, set `policy_dir` to its absolute path, verify the directory requirements below and run the [single-task test](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/). Model calls from a custom policy may incur charges.

- The top-level `agent.py` or `policy.py` must export a `Policy` class derived from `BasePolicy`. Include required modules, configuration and resources.
- Keep the output directory outside the policy directory. Exclude symbolic links, caches, credentials and previous runs.
- The server snapshots the source at startup. Source changes require a new run.
- The CLI runs locally without uploading results. For reproducibility, include the launch command, configuration and dependency, code and asset versions with the submission.

## Minimal policy

The stages are Playground and Exam. The API returns `"playground"` and `"exam"` respectively in `self.api.phase`.

The commands create a policy directory under `runs/` and print its path. The example verifies observation delivery, action execution and submission. The expected outcome is a completed evaluation with an unsuccessful task attempt.

```bash
mkdir -p runs
policy_dir=$(mktemp -d "$PWD/runs/my-policy.XXXXXX")
cat > "$policy_dir/agent.py" <<'PY'
from pathlib import Path
from plugin.RoboRSIBench.policy.base_policy import BasePolicy

from plugin.RoboRSIBench.policy.base_policy import ToolError

class Policy(BasePolicy):
    async def interact(self):
        api = self.api
        q = f"robot/{api.robot_name}/qpos"
        data = (await api.read([q, "exam/step_budget"])).result
        try:
            await api.action(qpos=data[q][0].tolist(), steps=1)
        except ToolError as exc:
            if exc.reply["code"] != "STEP_LIMIT":
                raise
            if api.phase == "playground":
                return await self.submit("give_up")
        if api.phase == "exam":
            return await api.give_up()
        result = (await api.give_up(include_settled_attempt=True)).result
        return await self.submit("give_up", generation=result["generation"])

    async def submit(self, *args, **kwargs):
        path = Path("playground-count.txt")
        count = int(path.read_text()) if path.exists() else 0
        path.write_text(str(count + 1))
        return await super().submit(*args, **kwargs)
PY
echo "$policy_dir"
```

Hold the current joint positions for one control step, then give up. Playground writes a counter in `submit()` before finishing. An exam returns the `give_up()` result directly.

## Single-task test

**How to verify the first A1 run**

```mermaid
flowchart TD
    A["Policy directory<br/>agent.py"] --> R["roborsibench run"]
    B["One exam seed<br/>policy-smoke.yml"] --> R
    R --> H["Read joint positions after handshake"]
    H --> M["Hold for one step<br/>Then call give_up"]
    M --> I["roborsibench inspect"]
    I --> V["Run result<br/>completed · used = 1"]
    I --> S["Task result<br/>success = false"]
```

**Test configuration.** `runs/policy-smoke.yml` inherits the supermarket tasks, selects exam seed `2234` and disables recording. The command overwrites an existing file at that path. To preserve a custom configuration, choose another filename and update subsequent commands.

```bash
mkdir -p runs
cat > runs/policy-smoke.yml <<'YAML'
defaults: [../plugin/RoboRSIBench/config/supermarket.yml, _self_]
exam:
  seeds: [2234]

recording: {enabled: false}
YAML
```

**Launch command.** Supermarket A1 (`supermarket.A_get_drink`) has no prerequisites and can run without a separate preflight.

```bash
roborsibench run --config runs/policy-smoke.yml --target A1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-a1"
```

Each new run requires a previously unused `--output` path. Set `policy_dir` again in a new shell.

To change scenes, update the scene YAML referenced by the test configuration and select a [task key](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/tasks/). The server resolves prerequisites automatically. Preview the plan with `roborsibench plan --config runs/policy-smoke.yml --target A1`.

**Result inspection**

```bash
roborsibench inspect runs/smoke-a1 --node exam-A1-0
```

In `runs/smoke-a1/report.json`, `nodes["exam-A1-0"]` contains the node status. Its `rows[0]` entry contains the first seed's result.

| Field | Expected value | Interpretation |
| --- | --- | --- |
| Node `status` | `completed` | Evaluation finished normally |
| `valid` and `used` | `true` and `1` | The host scored the attempt and executed one control frame |
| `reason` and `success` | `give_up` and `false` | The example deliberately stopped short of solving the task |
| `score` | May exceed zero | Measures task progress. The `success` field records completion |

[Build a custom interaction loop](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/interaction/) · [Verify experience transfer](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/inheritance/)

## Configuration and grants

## Complete default configuration

This single file expands the supermarket and policy defaults. Save it as `runs/supermarket-defaults.yml` in the repository root. Lines starting with `#` show optional settings omitted by default.

```yaml
environment:
  runtime:
    runtime_manager:
      device_capacity: 1

playground:
  steps_limit: 6000
  coding_timeout_s: 18000
  seeds: [100, 101, 102, 103, 104, 105]
  only: false
  roots_first: false
  root_checkpoints: {}
  # sequences: [[A1, A2]]
  # order: [A1, A2]
  # before_exams: [A1]

exam:
  steps_limit: 2000
  wall_seconds: 18000
  seeds: [2234, 2235]
  separate_seeds: false

finalize_seconds: 300
wall_seconds: null
tick_hz: null
tools: [action, navigation.map, done, give_up, reset, finish]
model_env: []
gpus: ["0"]
runtimes_per_gpu: 1
gpu_runtime_slots: {}
gpu_reserve_mib: 0
planner_preflight: false
fail_fast: false
full_trace: false
recording:
  enabled: true
  live_preview: false
  every_n_steps: 1
  # python: /path/to/lerobot/bin/python
experience_only: false
workspace_experience: false
compose_experience: false

policy:
  path: ../plugin/RoboRSIBench/policy/base_policy
  params: {}
  cuda: false
  read_paths: []
  read_path_envs: []
  observation:
    # fields: [description, qpos, target_qpos, qvel, arms, chassis, kinematics]
    sensors:
      "*_camera": [rgb, depth, calibration]
      scanner: [result]
      navigation: [map]

tasks:
  A1: {id: supermarket.A_get_drink, parents: []}
  A2: {id: supermarket.A_sort_drinks, parents: []}
  A3: {id: supermarket.A_restock_shelf, parents: []}
  A4: {id: supermarket.A_transfer_crate, parents: []}
  A5: {id: supermarket.A_scan_checkout, parents: []}
  B1: {id: supermarket.B_get_drink, parents: [A1, A2]}
  B2: {id: supermarket.B_rotate_shelf_stock, parents: [A3]}
  B3: {id: supermarket.B_scan_inventory, parents: [A2, A3, A4, A5]}
  C1: {id: supermarket.C_get_dated_product, parents: [B1, B2]}
  C2: {id: supermarket.C_open_freezer_get_drink, parents: [B1, B3]}

prompt_template: plugin/RoboRSIBench/config/prompts/templates/base.yml
```

## Configuration fields

### Environment and inheritance

`environment.runtime.runtime_manager.device_capacity` sets runtime manager capacity per device, default 1. Registered tasks supply control rate, sensors and physics settings. To shorten the expanded file, list presets in `defaults` and position local overrides with `_self_`.

### Phases and shared settings

| Setting | Meaning |
| --- | --- |
| `playground.steps_limit` | Action steps shared across attempts in one playground node. |
| `playground.coding_timeout_s` | Interactive coding timeout in a 6000-step playground node, 1 to 28800 seconds. |
| `exam.steps_limit` | Action budget per exam seed. |
| `finalize_seconds` | Review seconds after step exhaustion, capped by the remaining exam wall time. |
| `wall_seconds` | Shared wall limit. Use null for no shared limit. The shorter applicable limit wins in Exam. |
| `exam.wall_seconds` | Wall time per exam seed in seconds, including inference and waiting. |
| `tick_hz` | Fallback scheduler frequency in Hz when the backend supplies no control rate. |
| `playground.seeds` | Distinct nonnegative seeds available for playground. |
| `exam.seeds` | Individually scored seeds, distinct and disjoint from playground. |
| `playground.only` | Schedule playground only. |
| `exam.separate_seeds` | Start a separate runtime per exam seed. Enabled by the built-in protocols. |
| `tools` | Candidate tools filtered by phase and task capabilities. |
| `model_env` | Model environment variable names passed to the policy. Supply names only. |
| `gpus` | Distinct GPU indices or UUIDs. |
| `runtimes_per_gpu` | Maximum concurrent runtimes per GPU. |
| `gpu_runtime_slots` | Per-GPU caps within the global per-GPU limit. |
| `gpu_reserve_mib` | Memory reserved on each GPU in MiB. |
| `planner_preflight` | Include the planner in preflight. |
| `fail_fast` | Stop early on errors in supported preflight and scheduling paths. |
| `full_trace` | Store detailed tool arguments, receipts and images at additional disk cost. |
| `recording.enabled` | Record evaluation video. |
| `recording.live_preview` | Enable live recording preview. |
| `recording.every_n_steps` | Sampling interval. The native runtime applies the scene persistence interval. |
| `recording.python` | Optional LeRobot interpreter path. Omit for automatic discovery. |
| `experience_only` | Transfer experience only, using skills and lessons by default. |
| `workspace_experience` | Use workspace experience. Requires experience_only and excludes compose_experience. |
| `compose_experience` | Combine playground branches. Requires experience_only. |
| `playground.roots_first` | Schedule root playground tasks first. |
| `playground.root_checkpoints` | Map root task codes to absolute playground node paths. |
| `playground.sequences` | Lists of distinct root tasks for serial inheritance in playground-only mode. |
| `playground.order` | Root playground order when composing experience. |
| `playground.before_exams` | Required root playground tasks before exams when composing experience. |

### Policy and permissions `policy`

| Setting | Meaning |
| --- | --- |
| `path` | Directory containing `agent.py` or `policy.py`, relative to its declaring YAML. CLI --policy takes precedence. |
| `params` | Custom parameter mapping passed to the policy. |
| `cuda` | Allow the sandboxed policy to access its assigned GPU. Simulation uses gpus. |
| `read_paths` | Additional read-only sandbox paths. |
| `read_path_envs` | Non-secret environment variable names supplying read-only paths. |
| `observation.fields` | Robot field allowlist. Omit to retain published fields or use an empty list to disable them. |
| `observation.sensors` | Map sensor names or patterns to channels. Defaults permit camera RGB, depth and calibration as well as scanner results and the navigation map. |

### Robot fields

| `policy.observation.fields` | Runtime data |
| --- | --- |
| `description` | `view/description` gives joint order, units, control period, groups, action types and velocity limits. Read `exam/instruction` for the task. |
| `qpos`, `qvel` | `robot/<robot>/qpos` and `robot/<robot>/qvel` give measured positions and velocities. |
| `target_qpos` | `robot/<robot>/target_qpos` holds actuator position targets in the same order and shape as `qpos`. Actual positions may lag. |
| `arms`, `chassis` | `view/arms` and `view/chassis` return arm and base state. |
| `kinematics` | `view/kinematics` returns `kinematics_available` and `models` indexed by arm name. Use `await self.read_kinematics(arm)` to select one model. `api.robot.plan_ee` also requires `qpos` and `arms`. |

`SimplePolicy` selects inputs with `api.read(keys)`. Only policies using `ObservationPolicy` use `policy.rollout_observation` for defaults.

### Task graph `tasks`

Codes such as `A1` match the CLI `--target` argument. Each `id` is a registered task name. The `parents` list contains prerequisite codes and is empty for roots. See the [task list](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/tasks/) when changing scenes.

### Message template `prompt_template`

A file path relative to the main repository root. The host fills it for the current task and phase. See [templates, variables and workspace references](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/prompts/).

Check the graph with `roborsibench plan --config runs/supermarket-defaults.yml --target A1`. See the [single-task tutorial](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/) for `--runtime-launcher` and `--output`.

## From permissions to a frame

Each task publishes a set of readable data. The server filters robot fields and sensor keys through `policy.observation` and returns the grant during the handshake. Each read must stay within this grant. Configuration cannot expose hidden task state.

**Which keys are authorized and which are returned?**

```mermaid
flowchart TD
    A["Fields and sensors exposed by the task"] --> B["Filter by<br/>policy.observation"]
    B --> G["api.policy_available_keys"]
    M["Phase-specific exam/* keys"] --> G
    G --> C{"Every requested<br/>key allowed?"}
    D["api.read(keys)"] --> C
    C -->|Yes| R["Return one frame"]
    C -->|No| X["Reject the batch<br/>PERMISSION_DENIED"]
    style R fill:#e0f5ed,stroke:#489b82
    style X fill:#fff1df,stroke:#c58a45
```

| Decision | Setting or API |
| --- | --- |
| Permit robot fields and sensor keys | `policy.observation.fields` and `policy.observation.sensors` |
| Select keys per turn | `api.read(keys)` |
| Which camera channels can I read? | Check `sensor/<name>/…` and `view/camera/<name>` in `api.policy_available_keys` |
| Which paths can I pass to `read`? | `self.api.policy_available_keys` includes task readings and `exam/*` |
| Select views or extra data for one frame | `(await self.api.read(...)).result` |

## Configure supermarket A1

Complete [installation](https://scalelab-evolve.github.io/docs/en/docs/roboevolve/install/) and [preflight](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/install/). Use one Bash session at the RoboEvolve root. The commands write `runs/observe-a1.yml` with the robot description, current joint positions and head RGB. Run the task to verify the grant after checking the plan.

```bash
mkdir -p runs
cat > runs/observe-a1.yml <<'YAML'
defaults: [../plugin/RoboRSIBench/config/supermarket.yml, _self_]
exam:
  seeds: [2234]

recording: {enabled: false}

policy:
  observation:
    fields: [description, qpos]
    sensors:
      head_camera: [rgb]
YAML
roborsibench plan --config runs/observe-a1.yml --target A1
```

A new `policy.observation` block replaces inherited permissions in full. Setting only `fields` removes sensor access.

## Verify the grant without a model

Run the [model-free example](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/verify-grants/) to check actual grants and the shapes of joint positions and RGB images.

## Write permission rules

Tasks declare public entities in `policy_available_entity`. The evaluation config selects fields via `policy.observation`. The launcher enables requested depth for authorized cameras. Only available keys enter the final grant. Request `[rgb, depth, calibration]` for head and wrist cameras. Read depth and `view/camera/<name>` in one `api.read` call and refresh the wrist extrinsics after arm motion.

- `fields` accepts `description`, `qpos`, `target_qpos`, `qvel`, `arms`, `chassis` and `kinematics`. Omit it to retain published robot fields. Set `fields: []` to clear this group.
- `actors` selects fields by actor name, for example `actors: {cup: [pose]}`. Reading `actor/cup/pose` also requires the task to publish `actor/cup`. Actor readings default to disabled.
- Each entry under `sensors` maps a case-sensitive name or pattern to a list of exact keys. Only entity names support `*` and `?`. Quote patterns starting with an asterisk.
- Matching patterns contribute a union of keys. An exact name overrides every pattern. An empty list disables that sensor.
- Camera channels include `rgb`, `depth` and `calibration`. Calibration covers `intrinsic_matrices`, `pos_w` and `quat_w_world` when available. The scanner’s `result` maps to `sensor/scanner/result`.

To use the scanner in A5 and restrict camera access, replace the `sensors` mapping inside `policy.observation` with the following.

```yaml
sensors:
  "*_camera": [rgb]
  head_camera: [rgb, depth, calibration]
  right_camera: []
  scanner: [result]
```

Switch to supermarket A5 and use a fresh output directory. Check `self.api.policy_available_keys` for extra task keys. Request the scanner reading in the same frame inside `interact` when the key is available.

```python
key = "sensor/scanner/result"
if key in self.api.policy_available_keys:
    data = (await self.api.read(["exam/frame", key])).result
    print(data[key])
```

## Defaults and troubleshooting

`SimplePolicy` reads granted RGB and sensor results. You can [select channels per frame](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/observations/).

| Symptom | What to check |
| --- | --- |
| Configuration rejected | Check names and channels in `policy.observation.sensors`. |
| `PERMISSION_DENIED` | Compare the request with the grant. A single unauthorized key rejects the entire batch. |
| Camera granted but no image | Include `images` and select an authorized RGB or depth channel. Calibration alone returns no pixels. |
| Missing `exam/frame` | Check host and SDK versions. Only playground exposes `exam/seed` and `exam/generation` |

Use this custom configuration for local integration checks. Keep the prescribed configuration for official evaluations.

In `interact()` use [api.read](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-read/#apiread) to select the paths to read.

## Navigation maps for mobile bases

Request `sensor/navigation/map` with `policy.observation.sensors.navigation: [map]`. Enable the `navigation.map` tool and grant chassis fields and navigation head camera RGB. The scene must support mapping. Setting `navigation: []` disables both the map observation and the map tool. Check the handshake keys before requesting a map.

## Example · Verify grants

Create `runs/observe-a1.yml` using [Configuration and grants](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/observation-config/), then run the commands below from the repository root.

This policy reads one frame during the A1 exam, prints permissions and array shapes, then submits `give_up`. It makes no model calls and sends no robot actions.

```bash
probe=$(mktemp -d "$PWD/runs/observe-policy.XXXXXX")
cat > "$probe/agent.py" <<'PY'
from plugin.RoboRSIBench.policy.base_policy import BasePolicy


class Policy(BasePolicy):
    async def interact(self):
        api = self.api
        print("KEYS", sorted(api.policy_available_keys), flush=True)
        print("TASK_KEYS", [k for k in api.policy_available_keys if k.endswith("/result")], flush=True)

        q = f"robot/{api.robot_name}/qpos"
        rgb = "sensor/head_camera/rgb"
        data = (await api.read(["exam/frame", q, rgb])).result
        print("FRAME", data["exam/frame"], "QPOS", data[q].shape,
              "RGB", data[rgb].shape, flush=True)
        await api.give_up()
PY

trial=$(mktemp -d "$PWD/runs/observe.XXXXXX")
roborsibench run --config runs/observe-a1.yml --target A1 \
  --policy "$probe" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$trial/eval"
cat "$trial/eval/exam-A1-0/agent-0.log"
```

`KEYS` includes these A1 exam paths. Use the robot name from your run.

```text
exam/frame
exam/instruction
exam/phase
exam/prompts
exam/simulation_time_s
exam/step_budget
exam/tools
robot/robot/embodiment
robot/robot/qpos
sensor/head_camera/rgb
view/description
```

`TASK_KEYS []` means no `/result` keys were published. `QPOS` and `RGB` have a leading dimension of 1.

## Workspace initialization

## Initialize a node

Export `Policy` from either `policy.py` or `agent.py` in the policy directory. When both exist, the runner loads `agent.py`. Resolve read-only code from `__file__` and inherited experience from the current directory. Initialize grant-dependent state after handshake at the start of `interact`. Refresh scene-specific caches on playground reset.

In a hosted coding session the workspace is mounted at `/workspace`. In the policy process use `Path.cwd()`. A reference such as `@<workspace>/prompts/embodiments.md` resolves to `prompts/embodiments.md`. Read it with `Path("prompts/embodiments.md").read_text()`. A coding session can read the policy snapshot at `/code` via `ROBORSIBENCH_CODE_DIR`. Reload assignment documents after a reset.

**Which files are loaded at startup or refreshed on reset?**

```mermaid
flowchart TD
    A["Runner starts a node"] --> C["Read-only code<br/>code/agent.py | policy.py"]
    A --> W["Input version or empty state<br/>workspace/"]
    C --> P["Construct policy and handshake"]
    W --> I
    I --> M["Load saved experience"]
    P --> I["Enter interact()"]
    I --> L["Read current prompts and resources"]
    M --> D["Decide using memory and observations"]
    L --> D
    D -->|Playground retry keeps memory| L
    D -->|Submit playground| S["Freeze inheritable files"]
    style S fill:#e0f5ed,stroke:#489b82
```

```python
from pathlib import Path
from plugin.RoboRSIBench.policy.base_policy.agent import SimplePolicy

class Policy(SimplePolicy):
    async def interact(self):
        self.code = Path(__file__).resolve().parent
        self.workspace = Path.cwd()
        self.params = self.policy_config.get("params") or {}
        memory = self.workspace / "strategy.txt"
        self.strategy = memory.read_text(encoding="utf-8") if memory.exists() else ""
        self.instruction = (self.workspace / "prompts/instruction.md").read_text(encoding="utf-8")
        await super().interact()
```

This snippet keeps the model-backed default loop. For a model-free example use the [custom loop](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/interaction/). Launch with the policy directory and config from [quickstart](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/) after any required [service checks](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/services/).

**Sandbox boundary.** The [client runner](https://github.com/Scalelab-Evolve/RoboRSIBench/blob/main/policy/runner.py) connects to the server and applies Landlock and seccomp before importing the entry module. The restrictions cover module imports, top-level code and policy execution. The host runs built-in `model.coding` sessions in a separate environment.

The policy's working directory, `Path.cwd()`, is the writable workspace. The prefix `@<workspace>/` in prompts denotes a path relative to this directory. The host assigns the physical paths at runtime. The following tree shows the logical layout.

```text
code/
  policy.py
workspace/
  prompts/
    protocol.md
    environments.md
    embodiments.md
    sensors.md
    instruction.md
  resources/
  playground-count.txt
```

| Location | Access and purpose | Lifetime |
| --- | --- | --- |
| `Path(__file__).resolve().parent` | Read-only modules, parameters and resources submitted with the policy | Fixed for the run, including resumes |
| `Path("prompts")` and `Path("resources")` | Read host-provided documents and resources again at the start of each attempt | Refreshed for the current task and excluded from experience versions |
| Workspace files such as `Path("playground-count.txt")` | Read and write notes, skill scripts and parameters | Preserved across Playground retries and passed along the `source` chain after submission |
| Process variables and temporary directories | Transient images, plans and caches | Local to the current process and unsuitable for cross-node transfer |

**Experience persistence.** The `submit()` method in [the single-task tutorial](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/) writes a counter to the workspace. A downstream node can check for the file and read it with `Path("playground-count.txt").read_text()` before its first decision.

The same mechanism supports skill parameters, preconditions and verification results. Save important changes promptly to prevent data loss on interruption.

**Data access.** The policy may use only current task materials, authorized observations and permitted experience. Hidden poses, evaluator code, expert trajectories and records from other runs are excluded.

[Inspect inherited files](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/inheritance/)

## Prompts and model inputs

In these examples, `api` refers to [`self.api`](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/client/) inside `Policy`.

## Configure a message template

Save this evaluation file as `runs/my-lab.yml` in the main repository. `defaults` resolves from the declaring file. The top-level `prompt_template` and the phase files inside the template resolve from the main repository root regardless of the launch directory. Use nonempty UTF-8 files inside the repository. Absolute paths and symlinks escaping the repository are rejected.

```yaml
defaults: [../plugin/RoboRSIBench/config/lab.yml, _self_]
prompt_template: runs/my-template.yml
```

`runs/my-template.yml`

```yaml
system: |-
  Use only the listed tools.

  {protocol}
task: |-
  {instruction}

  {environments}

  {embodiments}

  {sensors}
# phase_instructions:
#   playground: runs/playground.md
#   exam: runs/exam.md
```

## Substitution rules

The host snapshots the template and phase files in the run plan. At startup and after each Playground reset, it generates five documents for the current attempt and fills `system` and `task`. Both fields must be nonempty strings.

| Placeholder | Value |
| --- | --- |
| `{protocol}` | Current `protocol.md` followed by a blank line and the optional role text for this phase |
| `{instruction}` | Current `instruction.md` with public resource references |
| `{environments}`, `{embodiments}`, `{sensors}` | Full contents of each corresponding Markdown file |
| `{task_name}`, `{phase}` | Task code such as `A1` and either `playground` or `exam` |
| `{max_steps}`, `{finalize_seconds}` | Current phase's `steps_limit` and the shared review time in seconds |

Substitution runs once. Braces inside the task text stay intact. Escape literal braces in the main template with `{{` and `}}`, as in `{{"tool":"done"}}`. Unknown variables fail on load. Optional `phase_instructions` select a Markdown file per phase. Role text expands only `{task_name}`, `{max_steps}` and `{task_instruction}`. The last becomes `See @<workspace>/prompts/instruction.md`. Leave other JSON and code unescaped.

`(await api.read("exam/prompts")).result` returns the composed `system`, `task`, `protocol`, `task_name` and `task_includes_instruction`. This example embeds the protocol in `system`. When the flag is true, `task` already contains the instruction document. Read `exam/instruction` for the task text alone. Playground also returns `finalize` and may include `experience_dirs` for composed experience.

## Workspace references and images

- `@<workspace>/prompts/instruction.md` tells a model where to read a file. It does not inline text or attach an image. From the policy working directory, use `Path("prompts/instruction.md")`.
- `prompts/task.json` contains `instruction`, `resources`, `image_paths`, `generation` and optionally `scene`. The `resources` list contains relative paths to files or directories such as `resources/item.png`. The instruction document normalizes these paths, `./resources/…` and already qualified references to `<workspace>/resources/…`. Unmentioned files appear under `Public references`.
- `image_paths` lists every reference image in attachment order. Use `Path(name).read_bytes()` to read the original files. For each handle and generation, `api.model.coding` automatically appends references after caller images on the first successful turn. Pass images explicitly to `api.model.call` as needed.
- The host maintains read-only `prompts/` and `resources/`. Read them again after a reset. Save experience in your own workspace files.

## Prompt files and task constraints

The host renders five documents from [platform templates](https://github.com/Scalelab-Evolve/RoboRSIBench/tree/main/config/prompts/platform) using the current scene, robot, sensors and evaluation phase. The preview command uses a sample configuration. The workspace files are authoritative at runtime.

```bash
python plugin/RoboRSIBench/core/prompts/compose.py plugin/RoboRSIBench/config/prompts/examples/supermarket.json
```

| File | Contents |
| --- | --- |
| `protocol.md` | Current phase, budgets, evidence restrictions and submission rules |
| `environments.md` | Scene areas, equipment and visually similar objects |
| `embodiments.md` | Robot model, joint order, units, control period, coordinate frames and control group dimensions |
| `sensors.md` | Available cameras, sensor data types and authorized observation keys |
| `instruction.md` | Target object, terminal conditions, continuous constraints and relative paths to reference resources |

**Example instruction from supermarket A1**

> Take a bottle of HOPPERS ROCK IPA from the middle shelf of the freezer and hold it fully clear of the cabinet. Keep the bottle upright throughout and leave the other drinks upright on their shelves.

| Constraint | Evidence |
| --- | --- |
| Target identity | Product name and shelf level |
| Terminal condition | The bottle is fully clear of the cooler and remains held by the robot |
| Continuous constraints | The target stays upright and the other drinks remain upright on their shelves |

Continuous constraints require evidence over time. The policy can update its record after each observation and use it in subsequent decisions and final review.

## Model input construction

In `interact()` collect platform documents, task resources and current observations as needed. Label reference and live images separately and refresh them after a reset.

```python
api = self.api
import json
from pathlib import Path

docs = {p.name: p.read_text(encoding="utf-8") for p in Path("prompts").glob("*.md")}
info = json.loads(Path("prompts/task.json").read_text(encoding="utf-8"))
references = [Path(name).read_bytes() for name in info["image_paths"]]
state = (await api.read(["exam/prompts", "exam/step_budget", "exam/frame"])).result
print(info["instruction"], state["exam/step_budget"])
```

## Decision prompts in SimplePolicy

[agent.py](https://github.com/Scalelab-Evolve/RoboRSIBench/blob/main/policy/base_policy/agent.py) reads `system` and `task` from `exam/prompts` each turn. When `task_includes_instruction` is true, it omits the separate `exam/instruction` to avoid repeating the task. It sends observations and a summary of the last action or error as JSON, with images attached to the same Codex session.

Each turn returns one `action` or `status`. The policy reads again after acting. On a frozen frame it accepts only `done` or `give_up`. Custom policies can change decision prompts in `interact()` and save experience in `submit()`.

## Start third-party services

**All Codex calls must go through the evaluation host.** The benchmark cannot meter tokens for calls that bypass the host. [Model calls and usage](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/models/)

The operator manages the lifecycle of external model services. In the SAM example, the service script and policy share `ports.json` in the policy directory.

Port configuration, service startup and the health check precede evaluation. During evaluation the policy sends inference requests directly to SAM.

**Starting and calling an external service**

```mermaid
sequenceDiagram
    participant U as Operator
    participant G as External SAM service
    participant S as Exam Server
    participant P as Policy
    U->>U: Set ports.json in the policy directory
    U->>G: Start script manually with ports.json
    G->>G: Read port and load weights
    U->>G: Check readiness
    G-->>U: ready
    U->>S: Run evaluation
    S->>P: Start client with policy snapshot
    P->>P: Read ports.json beside agent.py
    P->>G: Send live image
    G-->>P: Inference result
    P->>S: Act or submit
    S-->>U: Produce report
    U->>G: Stop manually after all users finish
```

| Component | Responsibility |
| --- | --- |
| Operator | Configure ports before submission, choose the GPU, Python environment and weights, launch the script, check readiness and stop the process after evaluation |
| External service | Listen on the configured port, own model weights and CUDA context, and process inference requests. Across seeds reuse weights only and discard past observations and plans |
| Policy | Read the submitted port configuration via `Path(__file__).with_name("ports.json")`. Send requests using the service protocol, handle timeouts, meter requests and act on results |
| Exam Server | Launch and reap clients, simulate, account and score. It does not launch, restart or stop external services for the policy |

`policy.cuda` controls direct GPU access by the policy process. The service script selects its own device, so the policy may use `policy.cuda: false` when SAM runs on a GPU.

External inference uses a separate HTTP interface. The built-in `model.open` and `model.coding` tools manage coding sessions. See [External model service setup](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/service-setup/) for the full procedure.

## Changing ports and resuming

Keep `ports.json` unchanged during a run. Restart the service and use a fresh output directory after changing a port. A resumed run still expects the port in the original snapshot.

Try the [two-terminal SAM example](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/service-setup/) or continue to [runtime keys](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/observations/). Record each external inference attempt with [api.model.request](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-model/#apimodelrequest).

For [ASPIRE](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/aspire/), check out the pinned revision and configure the shared SAM3 and Contact-GraspNet ports.

## Connect ASPIRE

ASPIRE is an optional policy distributed with RoboRSIBench. Its worker builds a program in blocks, executes them and uses observations and errors to revise the program. During Playground a coordinator reviews the evidence and records reusable skills. Each Exam seed receives an independent copy of its assigned frozen version.

Running the policy uses Codex and may incur charges. Open sessions through the host with `api.model.open` and continue them with `api.model.coding` so the benchmark can count tokens. Use `plan` to inspect the schedule without a model.

## Verify the revision and entry point

Complete [installation and preflight](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/install/), then start at the RoboEvolve root. Initialize the pinned ASPIRE checkout. The service bootstrap handles provider dependencies separately.

```bash
bench=plugin/RoboRSIBench
git submodule update --init -- "$bench"
git -C "$bench" submodule update --init -- policy/aspire/upstream
git -C "$bench/policy/aspire/upstream" rev-parse HEAD
python -m pip install -e "./$bench[aspire]"
roborsibench plan --protocol direct --scene supermarket --target A1
```

Check that the revision matches [fa00f0e](https://github.com/NVlabs/ASPIRE/tree/fa00f0ef2bc1d91d594b9aa502c22133c9f538f7). The entry point `policy/aspire/policy.py` exports `Policy(BasePolicy)`. Pass its directory to `--policy`. Keep `upstream`, `aspire_runtime`, `prompts` and `ports.json` together. Store service environments, weights and run directories outside the policy.

## Start the providers manually

Both clients and services read `policy/aspire/ports.json`. The defaults are `8114` for `sam3` and `8115` for `contact_graspnet`. Choose two different available ports before starting the services and creating the evaluation snapshot. The operator owns both processes.

Run `bootstrap.sh` in a Python 3.12 GPU environment. By default it reuses CUDA, PyTorch, TorchVision, Open3D, NumPy, SciPy, OpenCV and FastAPI from that environment. It prepares a separate checkout and dependencies under `.cache/aspire`. If you set `ASPIRE_HOME`, use the same absolute path in all terminals. To use the upstream locked environments, run `bootstrap.sh --frozen` and export `ASPIRE_FROZEN=1` in both service terminals.

```bash
bash plugin/RoboRSIBench/policy/aspire/services/bootstrap.sh
```

Replace the checkpoint path with your authorized local SAM3 weights. Run each server in its own foreground terminal. Run the check in a third terminal. It performs real GPU inference for segmentation and grasp detection. Verify that it returns masks and grasp candidates. Leave both servers running.

```bash
bash plugin/RoboRSIBench/policy/aspire/services/start.sh sam3 --gpu 0 --checkpoint /path/to/sam3.pt
```

```bash
bash plugin/RoboRSIBench/policy/aspire/services/start.sh contact_graspnet --gpu 0
```

```bash
python plugin/RoboRSIBench/policy/aspire/services/check.py --source "${ASPIRE_HOME:-.cache/aspire}/source"
```

## Run a single task and inspect transfer

Prepare the [recorder](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/runs/) and host gateway. Choose a new output directory. The commands below run Direct on supermarket A1, then preview Transfer for B1. Confirm that A1 and A2 precede the B1 exam. Use a fresh output directory when launching that protocol.

```bash
roborsibench run --protocol direct --scene supermarket --target A1 \
  --policy plugin/RoboRSIBench/policy/aspire \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/aspire-a1"
roborsibench inspect "$PWD/runs/aspire-a1/direct/supermarket"
roborsibench plan --protocol transfer --scene supermarket --target B1
```

## Audit a run

- **Inputs and permissions**. After handshake, inspect `api.policy_available_keys`. The five task documents live in `prompts/` and reference images in `resources/`. The read-only `/code/prompts/` contains coordinator and worker instructions. Use the current grant to discover robots and sensors.
- **Planning and execution**. The adapter requests `api.robot.plan_ee` and `api.robot.plan_motion` from the host. Planning considers static geometry. Send trajectories and chassis commands separately with `api.action`, then check the receipt and the next observation.
- **Experience and submission**. Inspect the sources and dependencies in `plan.json`. Verify the skills submitted during Playground and check which ones the downstream program actually used. In Exam, the policy must declare `done` and satisfy the final Check.
- **Metering**. Inspect `model-usage.json` under the scene output directory. Host calls appear in `by_source.gateway`. External attempts reported through `api.model.request` appear in `by_source.policy`. Avoid counting gateway calls twice. See [the metering API](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-model/).

If a provider fails, check the port, weights and dependencies. After changing ports, restart both services and create a new evaluation snapshot. Press Ctrl+C in each server terminal when finished.

## Runtime keys

## Inspect the grant

After the handshake, `api.policy_available_keys` lists all readable robot, sensor, task and `exam/*` metadata paths. Use `(await api.read("exam/tools")).result` to list available tools.

```python
api = self.api
print(api.policy_available_keys)
q = f"robot/{api.robot_name}/qpos"
keys = ["exam/frame", "exam/tools", "exam/step_budget"]
keys.extend(k for k in (q, "sensor/head_camera/rgb", "sensor/head_camera/depth",
                       "sensor/scanner/result") if k in api.policy_available_keys)
frame, ref = (await api.read(keys, capture_ref=True)).result
for k in keys:
    v = frame[k]
    print(k, (v.shape, v.dtype) if hasattr(v, "shape") else v)
```

## Metadata

| Path | Return value |
| --- | --- |
| `exam/phase` | `"playground"` or `"exam"` |
| `exam/frame` | `int` control frame |
| `exam/simulation_time_s` | `float` simulation seconds |
| `exam/instruction`, `exam/prompts` | Instruction `str` and prompts `dict` |
| `exam/tools` | `list[str]` varying by phase |
| `exam/step_budget` | `dict` with integer `limit`, `used` and `remaining` |
| `exam/seed`, `exam/generation` | Playground-only seed and attempt number, both `int` |

## Native values and derived views

These are common paths. Substitute current names and check grants first. Native arrays include a leading environment dimension with one row for this policy.

| Path | Contents |
| --- | --- |
| `robot/<robot>/qpos`, `qvel`, `target_qpos` | Joint positions, velocities and targets of shape `[1,D]` |
| `robot/<robot>/link/<link>/pose`, `robot/<robot>/chassis/pose` | Native link and base poses when granted. Use the actual link names in the grant |
| `view/description` | Joint names, action groups and control period. See `robot/<robot>/embodiment` for the native description |
| `view/arms`, `view/chassis`, `view/kinematics` | Authorized arm, chassis and kinematic views as dictionaries |
| `sensor/<name>/rgb`, `sensor/<name>/depth` | RGB is `uint8 [1,H,W,3]`. Depth follows sensor shape. Request both keys together for RGBD |
| `view/camera/<name>` | Calibration view. Native calibration keys include `intrinsic_matrices`, `pos_w` and `quat_w_world` |
| `sensor/scanner/result` | Scanner readings. Find task-specific keys with `self.api.policy_available_keys` |

## Use encoded attachments

**Read a single frame and retrieve its encoded attachments**

```mermaid
sequenceDiagram
    participant P as Policy
    participant H as Host
    P->>H: read(keys, capture_ref=True)
    H->>H: Authorize all keys and pin selected fields
    H-->>P: Frame values and ref
    Note over P,H: Simulation may advance
    P->>H: read(keys, ref=ref, encoded=True)
    H-->>P: packet, blobs
    P->>P: Look up blobs by item index
```

```python
response = await api.read(keys, ref=ref, encoded=True)
packet, blobs = response.result, response.attachments
for key, item in packet["items"].items():
    if "index" in item:
        payload = blobs[item["index"]]
        print(key, item["format"], len(payload))
```

A batch reads one frame. Simulation can advance between separate calls. Reuse a reference only for pinned fields. Refresh the workspace inputs and frame after a reset. See [read return forms](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-read/#apiread).

## Model calls and usage

**Route every Codex request through the evaluation host.** Use `model.call` for inference or `model.open` and `model.coding` for coding sessions. Launching Codex independently or contacting its upstream API directly bypasses the benchmark’s token meter.

**Who sends and meters a model request?**

```mermaid
flowchart TD
    A{"Which service?"}
    A -->|Host gateway| H["model.call<br/>model.responses<br/>model.open + model.coding"]
    H --> G["Host sends and meters the request"]
    A -->|External service| B["Create with model.request<br/>Enter request.attempt per send"]
    B --> R["Policy calls the running service"]
    R --> F["Report the outcome on exit"]
    G --> I["by_source.gateway"]
    F --> J["by_source.policy"]
    I --> U["model-usage.json"]
    J --> U
    style U fill:#e0f5ed,stroke:#489b82
```

Policies can run without Codex. Operators still start independent services such as SAM. Wrap those requests in `request.attempt()`. Self-reported usage cannot replace host metering for Codex.

In these examples, `api` refers to [`self.api`](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/client/) inside `Policy`.

**Model calls may incur charges.** `SimplePolicy` uses hosted Codex. Implement `BasePolicy.interact()` for a model-free loop.

| Purpose | Interface and behavior |
| --- | --- |
| Hosted inference | `(await api.model.call(text="Review the image", images=images)).result` |
| Coding session | `handle = (await api.model.open(role="policy", agent="codex")).result` uses `model.open`. Continue with `await api.model.coding(handle=handle, prompt=prompt, images=())` via `model.coding`. The host must have the corresponding model configured |
| External model service | Create `request = api.model.request(role="vision", model="local-sam")`. Use `async with request.attempt() as report` per send. Reuse the object for retries and the SDK increments the counter |
| Program and verification log | `await api.policy.record("program", details)` or `await api.policy.record("verification", details)` calls `policy.record`. These events support review. Submission and scoring follow [submission and scoring](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/submission/) |

Inspect `model-usage.json` in each campaign directory. `by_source.gateway` contains host-metered usage. `by_source.policy` contains self-reported usage. Omit `request.attempt()` for Codex calls already metered by the host to avoid counting them twice.

For an external service, populate `report["provider_request_id"]` and `report["usage"]` before leaving the context. Usage can include `input_tokens` and `output_tokens`. Omit unknown counts. Keep secrets out of logs.

[Set up an external inference service](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/services/)

[See all model options, return types and metering examples](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-model/)

## Actions and receipts

## Verify one control step

Call `api.action` inside `interact()`. Hold for one step and read the terminal frame.

```python
api = self.api
key = f"robot/{api.robot_name}/qpos"
q = (await api.read(key)).result
receipt = (await api.action(qpos=q[0].tolist(), steps=1)).result
print(receipt["executed_steps"], receipt["budget_after"])
end = (await api.read(key, ref=receipt["observation_ref"])).result
```

## Arm and base control

Choose exactly one of `qpos` and `groups`. Check `view/description` for joint order and groups. Use [robot.plan_ee](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-action/#apirobotplan_ee) for a single joint target. To account for static obstacles, plan a trajectory with [robot.plan_motion](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-action/#apirobotplan_motion), check the remaining step budget and pass the returned `groups` to `api.action`.

**From control targets to one action interface**

```mermaid
flowchart TD
    Q["Joint positions"] --> J["qpos"]
    E["EE pose"] -->|Plan first| K["api.robot.plan_ee"]
    E -->|Native EE group| G["groups"]
    K -->|Solved| G
    E --> M["api.robot.plan_motion"]
    Q --> M
    M --> G
    B["Base velocity"] --> T["chassis / twist"]
    T --> G
    J --> A["api.action"]
    G --> A
    A --> R["Check executed steps<br/>Read end-frame ref"]
    style A fill:#e0f5ed,stroke:#489b82
```

Drive straight or turn in place on each mobile base frame. Check limits, stop explicitly and read the map again. Velocity can persist during reasoning and reads.

```python
if "navigation.map" in (await api.read("exam/tools")).result:
    info = (await api.navigation.map()).result
    w = min(0.1, info["velocity_limits"]["angular_rad_s"])
    await api.action(groups={"chassis": {"action_type": "twist", "values": [0, w]}}, steps=2)
    await api.action(groups={"chassis": {"action_type": "twist", "values": [0, 0]}})
    response = await api.navigation.map()
    info, maps = response.result, response.attachments
```

[Action parameters and receipts](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-action/) · [Request status and errors](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-runtime/)

## Action receipt fields

| Field | Meaning |
| --- | --- |
| `requested_steps`, `admitted_steps`, `executed_steps` | Requested, budget-admitted and executed control steps |
| `budget_before`, `budget_after` | Action budget before and after execution |
| `start_frame`, `end_frame` | First and last frame of the action interval |
| `observation_ref` | Reference for reading the observation at action completion |

By default, `capture_ref=True` saves the authorized observations at action completion. Use `(await api.read(keys, ref=receipt["observation_ref"])).result` to retrieve specific fields. Set `capture_ref=False` to skip the capture and storage cost on ordinary actions. Budget exhaustion still freezes a review frame.

## Tool errors

Import `ToolError` from `plugin.RoboRSIBench.policy.base_policy` and handle `exc.reply["code"]` inside `interact()`.

When an action was sent and the receipt channel is available, look up the original request. The lookup does not repeat the action.

**What if the action outcome is uncertain?**

```mermaid
flowchart TD
    S["Keep the original request_id"] --> Q["api.request.status"]
    Q -->|pending| P["Wait and query again"]
    P --> Q
    Q -->|completed| C["Check errors and executed steps"]
    Q -->|unknown / expired| U["Execution is uncertain"]
    C --> V["If still readable, inspect<br/>the scene before deciding"]
    U --> V
    style U fill:#fff1df,stroke:#c58a45
```

| Error code or condition | Handling |
| --- | --- |
| `PERMISSION_DENIED` | Narrow the request to the current phase, authorized keys and cameras |
| `FRAME_EXPIRED` | Read a fresh frame and verify the target again. Discard the old reference |
| `STEP_LIMIT` | Check executed steps and finish using the frozen frame |
| `SCENE_READ_ONLY` | The scene is frozen. Review the evidence and declare an outcome |
| Action sent with uncertain outcome | Check `await api.request.status(exc.response.id)` (`request.status`). Observe again if still uncertain to avoid repeating the action |

## Example: custom interaction loop

Follow [the single-task tutorial](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/) to create `runs/policy-smoke.yml`. Run these commands from the RoboEvolve root. They create a separate policy directory.

One `interact()` may call several APIs. Hold for one step, inspect the receipt and terminal frame, then give up.

**Decision frame, receipt and end frame for a control step**

```mermaid
sequenceDiagram
    participant P as Policy
    participant H as Host
    P->>H: read(keys, capture_ref=True)
    H-->>P: Decision frame and ref
    P->>H: action(qpos, steps=1, …)
    H-->>P: Receipt with end-frame observation_ref
    P->>H: request.status(response.id)
    H-->>P: Original request summary
    P->>H: read(q, ref=observation_ref)
    H-->>P: Joint positions at the end frame
```

## Create the policy

```bash
mkdir -p runs
loop_dir=$(mktemp -d "$PWD/runs/loop-policy.XXXXXX")
cat > "$loop_dir/agent.py" <<'PY'
from plugin.RoboRSIBench.policy.base_policy import BasePolicy


class Policy(BasePolicy):
    async def interact(self):
        api = self.api
        import json
        from pathlib import Path

        info = json.loads(Path("prompts/task.json").read_text(encoding="utf-8"))
        references = [Path(name).read_bytes() for name in info["image_paths"]]
        print(info["instruction"], len(references), flush=True)
        q = f"robot/{api.robot_name}/qpos"
        keys = ["exam/frame", "exam/step_budget", "exam/tools", q]
        keys += [k for k in api.policy_available_keys if k.endswith("/rgb")][:1]
        frame, ref = (await api.read(keys, capture_ref=True)).result
        if "action" in frame["exam/tools"] and frame["exam/step_budget"]["remaining"] > 1:
            response = await api.action(
                qpos=frame[q][0].tolist(), steps=1,
                decision_basis={"ref": ref, "source": "explicit"},
            )
            receipt = response.result
            status = (await api.request.status(response.id)).result
            end = (await api.read(q, ref=receipt["observation_ref"])).result
            print("ACTION", status["status"], receipt["executed_steps"], end.shape, flush=True)
        if api.phase == "playground":
            result = (await api.give_up(include_settled_attempt=True)).result
            print("PLAYGROUND", result, flush=True)
            await self.submit("give_up", generation=result["generation"])
        else:
            print("EXAM", (await api.give_up()).result, flush=True)
PY
echo "$loop_dir"
```

## Run and verify

```bash
roborsibench run --config runs/policy-smoke.yml --target A1 \
  --policy "$loop_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/loop-a1"
roborsibench inspect runs/loop-a1 --node exam-A1-0
```

**Playground-only run.** Copy the configuration from [the single-task tutorial](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/) to `runs/playground-a1.yml`. Add `playground: {only: true}` at the top level. For A1, set `--config` to the new file and specify a new `--output` directory.

**Sample A1 responses**

| Phase | Response | Interpretation |
| --- | --- | --- |
| Playground | `{"generation":0,"seed":100,"score":10.0}` | A new attempt has started. `generation` identifies the settled attempt, generation 0 |
| Exam | `{"submitted":true}` | The declaration was accepted. The report for this run recorded `score=10.0` and `success=false` |

Scores depend on the scene. The values illustrate the response format.

## Reset and submit

## End an attempt or a node

**How settlement advances simulation**

```mermaid
sequenceDiagram
    participant P as Policy
    participant H as Host
    P->>H: done() or give_up()
    alt Running
        H->>H: Advance about 1 simulated second for stability
    else Exam review after step exhaustion
        H->>H: Use the frozen frame
    end
    alt Playground
        H->>H: Record attempt and reset
        H-->>P: Score with optional generation and seed
        opt Submit node
            P->>P: submit() persists experience
            P->>H: finish(status, generation)
            H-->>P: submitted = true
        end
    else Exam
        H-->>P: submitted = true, seed ends
    end
```

During normal execution, `done()`, `give_up()` and playground `reset()` advance about one simulated second for stability. The host counts `max(1, round(control_hz or 30))` control frames, for example 15 at 15 Hz. These frames cost no action steps. Exam review after step exhaustion settles on the frozen frame.

In playground, `done` claims completion, `give_up` abandons the attempt and `reset` retries. All three preserve workspace and remaining budget, and reset before returning. Read fresh task data, resources and observations to retry. To submit, retain the settled `generation`. `submit()` wraps up the node by calling `finish()`, which advances no further frames.

An exam seed allows one attempt. Return after `done()` or `give_up()`. This example selects a declaration from public evidence.

```python
async def end_attempt(self, verified: bool):
    api = self.api
    settle = api.done if verified else api.give_up
    if api.phase == "exam":
        return await settle()
    attempt = await settle(include_settled_attempt=True)
    status = "done" if verified else "give_up"
    return await self.submit(status, generation=attempt["generation"])
```

## Exhausted action budget

When an action consumes the remaining steps, `api.action` raises `ToolError`. Inspect `exc.reply` inside `interact()`. Some steps may have executed. Check `executed_steps`, `budget_after` and `observation_ref`. `remaining_seconds` is the review time at receipt creation. Transport and inference consume part of it.

During playground review, call `submit()` directly. In an exam, use the frozen frame to choose `done()` or `give_up()` within the window. This example gives up without sufficient evidence. Exam wall timeout closes the seed immediately.

```python
from plugin.RoboRSIBench.policy.base_policy import ToolError

async def act(self, qpos):
    try:
        return await self.api.action(qpos=qpos, steps=1)
    except ToolError as exc:
        if exc.reply["code"] != "STEP_LIMIT":
            raise
        if exc.reply["remaining_seconds"] <= 0:
            return
        if self.api.phase == "playground":
            return await self.submit("give_up")
        frame = (await self.api.read("exam/frame", ref=exc.reply["observation_ref"])).result
        return await self.api.give_up(reason=f"Unverified at frame {frame}")
```

[Settlement parameters](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-submit/) · [Customize submit](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/api-policy/#selfsubmit)

## Scoring rules

The policy declaration and terminal Check determine success for each valid exam attempt. The exam receipt acknowledges the declaration without disclosing a score.

| Policy decision | Final Check | Seed outcome |
| --- | --- | --- |
| Declare `done` | Pass | Success |
| Declare `done` | Fail | Failure, possibly with partial credit |
| Declare `give_up` or time out without declaring completion | Even if it passes | No autonomous success |

**Playground scoring.** The session score is the highest progress score across settled attempts and the final scene. A valid session succeeds if Check passes at any of those points.

**Exam scoring.** In `report.json`, `exam_scoring.success_rate` is the number of successful seeds divided by the number of scored seeds.

One success across two valid seeds yields 50%. The rate is `null` when there are no valid results. `exam_scoring.pending` counts seeds awaiting a score.

## Verify experience transfer

## Playground, Exam and experience transfer

**Playground.** Attempts within a session share one action budget. Each settlement returns a progress score.

The policy can revise its approach and save experience in the workspace. On `finish`, the server freezes the workspace version for downstream nodes specified by the task graph.

**Exam.** Each seed permits one attempt. The policy can adapt its actions to observations throughout the attempt.

All seeds of an exam node start independently from the same input version. Changes made during one attempt do not propagate to other seeds.

For `--target B1` in the default supermarket configuration, the server schedules the A1 and A2 Playground sessions in sequence. Both B1 exam seeds receive the workspace version submitted at the end of A2.

**Input versions for supermarket B1**

```mermaid
flowchart LR
    A["Playground A1<br/>Retrieve drink"] -->|Version 1| B["Playground A2<br/>Sort drinks"]
    B --> F["Freeze version 2"]
    F --> C["B1 exam<br/>Seed 2234"]
    F --> D["B1 exam<br/>Seed 2235"]
```

Version numbers indicate creation order. Resource availability determines whether seeds run sequentially or concurrently. Scheduling does not affect the input version.

The `roborsibench plan` output identifies each node's input version in `source` and its prerequisites in `depends_on`. Targeting supermarket A1 alone schedules only its exam.

The base kitchen and laboratory configurations schedule independent tasks. The `--protocol transfer` preset loads their prerequisite graphs.

## Experience transfer verification

Run supermarket B1 with the minimal policy and single-seed configuration from [the single-task tutorial](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/). The expected sequence is A1 Playground, A2 Playground and B1 Exam.

```bash
roborsibench run --config runs/policy-smoke.yml --target B1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-b1"
```

**Expected result.** The `source` fields in `runs/smoke-b1/plan.json` identify the input versions. The value of `playground-count.txt` is `1` after A1 and `2` after A2.

The B1 input version should match the version submitted by A2. The following command prints the saved counters.

```bash
find runs/smoke-b1/versions -name playground-count.txt -exec grep -H . {} +
```

## Batch evaluation

**All Codex calls must go through the evaluation host.** The benchmark cannot meter tokens for calls that bypass the host. [Model calls and usage](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/models/)

These `--protocol` commands require a build with batch evaluation support. Check `roborsibench plan --help` first. If the option is absent, use [a single-scene configuration](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/tasks/). The base graph may differ from a protocol graph.

Each scene has one YAML file. Compose it with a protocol in `config/protocol/`. For example, `--scene lab --protocol direct` uses the tasks in `lab.yml` and the schedule in `protocol/direct.yml`.

Before launching, set `policy_dir` to the absolute path of your [policy directory](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/). Run the commands in the same shell from the RoboEvolve root.

## Recording environment and launch command

Formal evaluations use the published seeds, budgets and recording settings. The default supermarket configuration includes exam seeds `2234` and `2235`.

Recording requires a separate LeRobot environment. Run the installation commands from the repository root, or set `EVOLVE_LEROBOT_PYTHON` to the interpreter of an existing compatible environment.

```bash
python -m venv .cache/lerobot-env
.cache/lerobot-env/bin/python -m pip install -e '.[datasets-lerobot]'
export EVOLVE_LEROBOT_PYTHON="$PWD/.cache/lerobot-env/bin/python"
```

```bash
roborsibench run --config plugin/RoboRSIBench/config/supermarket.yml --target A1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/recorded-a1"
```

## Running evaluation protocols

`--protocol` selects the built-in protocol and scene configurations. `all` runs Zero-shot, Direct and Transfer in sequence. Each protocol evaluates the supermarket, kitchen and laboratory in that order.

**Where are results stored when running all protocols?**

```mermaid
flowchart TD
    A["roborsibench run<br/>--protocol all"] --> S["Run protocols in order<br/>Zero-shot → Direct → Transfer"]
    S --> B["For each protocol, run the scenes in order<br/>supermarket → kitchen → lab"]
    B --> D["One directory per group<br/>e.g. direct/kitchen"]
    D --> P["plan.json<br/>Tasks and input versions"]
    D --> R["report.json<br/>Seed results and scores"]
```

Each of the nine campaigns has its own policy snapshot, workspace and report. Keep the source and configuration unchanged throughout the batch. If the policy uses external models, [start the services manually](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/service-setup/) before evaluation.

**Plan preview.** This command resolves configuration and builds task graphs without starting simulation or invoking models.

```bash
roborsibench plan --protocol all --include-task-graph
```

**Run all protocols.** Execute from the RoboEvolve root with `policy_dir` set to the policy directory from [the single-task tutorial](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/).

Configure the recording environment and verify assets and runtime dependencies for all three scenes first. The run uses the default seeds and budgets. Policies that use paid models may incur charges.

```bash
roborsibench run --protocol all --policy "$policy_dir" \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/all-protocols"
```

| Scope | Arguments |
| --- | --- |
| One protocol across scenes | Replace `all` with `zero-shot`, `direct` or `transfer` |
| One scene | Add `--scene supermarket`, `--scene kitchen` or `--scene lab` |
| Specific exam target | Add `--target B1` with `--scene`. Transfer requires a target with prerequisites. The scheduler expands its dependencies |
| Scene preflight only | Replace `run` with `preflight`, omit `--policy "$policy_dir"` and select a separate output directory |

Use a fresh output directory for each invocation. Use `--protocol` separately from `--config` and `--from-preflight`. Omitting `--protocol` preserves the single-scene configuration's scheduling rules. `playground.only` schedules Playground nodes only and cannot run the exam phase of Direct.

**Results and recovery.** Each campaign writes to `<output>/<protocol>/<scene>/`. The `plan.json` file records nodes and input versions. The `exam_scoring` field in `report.json` contains exam outcomes.

Pass a specific campaign directory, such as `runs/all-protocols/direct/kitchen`, to `inspect` or `resume`. Resuming an interrupted campaign restores that campaign only. Start any remaining campaigns individually with `--protocol` and `--scene`.

[Troubleshoot and resume](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/troubleshooting/)

## Playground-only Direct

Save this as `runs/kitchen-direct.yml` in the RoboEvolve root. Direct normally evaluates each task after Playground. With `playground.only`, every selected task starts independently from `baseline` and creates only a Playground node. These runs produce no Exam result.

```yaml
defaults:
  - ../plugin/RoboRSIBench/config/kitchen.yml
  - ../plugin/RoboRSIBench/config/protocol/direct.yml
  - _self_
playground:
  only: true
  steps_limit: 6000
```

```bash
roborsibench plan --config runs/kitchen-direct.yml --target B1
```

## Troubleshooting

## Inspect a single-task report

```bash
roborsibench inspect runs/smoke-a1
roborsibench inspect runs/smoke-a1 --node exam-A1-0
```

The paths follow [the A1 tutorial](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/) Other runs list their node names in `plan.json`.

## Troubleshooting

| Symptom | Diagnostic steps |
| --- | --- |
| Incomplete or unscored node | Check the node's `pending_seeds` and `error` in `report.json` and each row's `reason`. A `pending_retest` row has no valid score yet |
| Unexpected policy or simulation exit | Locate `agent-0.log`, `runner-0.jsonl` and `runtime.log` under `attempt_directory` |
| Failure to import `lerobot` during evaluation | Verify the recording environment and `EVOLVE_LEROBOT_PYTHON`. Preflight skips the recorder |

The following command lists events for the specified node.

```bash
roborsibench inspect runs/smoke-a1 --node exam-A1-0 --events
```

## Resuming an interrupted run

**Resume the original run or start a new one?**

```mermaid
flowchart TD
    A["Inspect report.json and node logs"] --> B{"Interrupted run?"}
    B -->|Yes| C{"Reuse original snapshot?"}
    B -->|No| D["Check validity and failure reason"]
    C -->|Yes| R["Original output directory<br/>roborsibench resume"]
    C -->|No| N["New policy and output directory<br/>roborsibench run"]
    D -->|Rerun needed| N
```

Use `resume` with the original output directory only after an interruption. The server reuses the original policy snapshot.

```bash
roborsibench resume --output "$PWD/runs/smoke-a1" \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh"
```

## Example: connect SAM

## Prerequisites and process ownership

Complete [the single-task tutorial](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/quickstart/) and create `runs/policy-smoke.yml`. Use the **RoboEvolve repository root** as the working directory in both terminals.

| Terminal | Environment | Operations |
| --- | --- | --- |
| A | Independent model environment | Start the service manually, keep it running throughout evaluation and stop it manually afterward |
| B | RoboEvolve evaluation environment | Check service readiness, launch evaluation and verify results |

Pass only `runs/sam-policy/` to `--policy`. Keep the service script and weights outside the policy directory. The Exam Server does not manage the external process.

**Test scope.** The example uses `SamModel` and `SamProcessor` from Transformers to segment the first A1 RGB image with a center point prompt. The service returns the mask shape.

The policy logs the result and submits `give_up`. The example defines its own `/health` and `/segment` HTTP endpoints. Existing SAM3 services require their respective request formats, prompts and mask decoders.

## Shared port configuration

The service script, health check and policy share the port configuration in `runs/sam-policy/ports.json`. Set `sam` to an available local port.

Assign a distinct key and port to each service, for example `{"sam": 18714, "detector": 18715}`. Keep credentials out of this file. The commands below write the example configuration.

```bash
mkdir -p runs/sam-policy
cat > runs/sam-policy/ports.json <<'JSON'
{"sam": 18714}
JSON

cat > runs/policy-sam.yml <<'YAML'
defaults: [policy-smoke.yml, _self_]
policy:
  cuda: false
YAML
```

| Reader | Configuration source and access method |
| --- | --- |
| Service script | The operator passes `--ports runs/sam-policy/ports.json`. The script reads `sam` |
| Health check | Reads `sam` from the same source file and checks the port before evaluation |
| Policy | Read the source snapshot with `Path(__file__).with_name("ports.json")`. The relative path `Path("ports.json")` resolves in the workspace |

## Service script and policy entry point

This single-user example listens on `127.0.0.1` and handles requests sequentially. Shared or remote deployments need separate authentication, access controls and resource limits.

**Service script.** `runs/sam-service.py` supports CPU and GPU inference. The service responds to health checks after loading the weights.

```bash
cat > runs/sam-service.py <<'PY'
import argparse
import io
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import torch
from PIL import Image
from transformers import SamModel, SamProcessor

parser = argparse.ArgumentParser()
parser.add_argument("--ports", type=Path, required=True)
parser.add_argument("--weights", required=True)
parser.add_argument("--device", choices=["cpu", "cuda:0"], default="cpu")
args = parser.parse_args()
port = json.loads(args.ports.read_text())["sam"]
if type(port) is not int or not 1024 <= port <= 65535:
    raise ValueError("Invalid SAM port")

class Handler(BaseHTTPRequestHandler):
    def send_json(self, result):
        data = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path != "/health":
            return self.send_error(404)
        self.send_json({"service": "sam-demo", "ready": True, "device": args.device})

    def do_POST(self):
        if self.path != "/segment":
            return self.send_error(404)
        n = int(self.headers.get("Content-Length", 0))
        if not 0 < n <= 4194304:
            return self.send_error(400)
        image = Image.open(io.BytesIO(self.rfile.read(n)), formats=["PNG"]).convert("RGB")
        point = [image.width // 2, image.height // 2]
        inputs = processor(images=image, input_points=[[point]], return_tensors="pt")
        with torch.inference_mode():
            masks = model(pixel_values=inputs["pixel_values"].to(args.device),
                          input_points=inputs["input_points"].to(args.device)).pred_masks
        if not torch.isfinite(masks).all():
            return self.send_error(500)
        self.send_json({"device": str(masks.device), "image": image.size,
                        "shape": list(masks.shape)})

with HTTPServer(("127.0.0.1", port), Handler) as server:
    processor = SamProcessor.from_pretrained(args.weights, local_files_only=True)
    model = SamModel.from_pretrained(args.weights, local_files_only=True).eval().to(args.device)
    print("SAM ready", server.server_address, args.device, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
PY
```

**Policy entry point.** `runs/sam-policy/agent.py` reads the port from the source snapshot, sends a PNG image, checks the HTTP response and records the model request.

```bash
cat > runs/sam-policy/agent.py <<'PY'
import asyncio
import http.client
import json
from pathlib import Path
from plugin.RoboRSIBench.policy.base_policy import BasePolicy

PORT = json.loads(Path(__file__).with_name("ports.json").read_text())["sam"]

def segment(png):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=90)
    try:
        conn.request("POST", "/segment", png, {"Content-Type": "image/png"})
        reply = conn.getresponse()
        if reply.status != 200:
            raise RuntimeError(f"SAM returned HTTP {reply.status}")
        return json.loads(reply.read())
    finally:
        conn.close()

class Policy(BasePolicy):
    async def interact(self):
        api = self.api
        key = next(k for k in api.policy_available_keys if k.startswith("sensor/") and k.endswith("/rgb"))
        response = await api.read(key, encoded=True)
        packet, images = response.result, response.attachments
        png = images[packet["items"][key]["index"]]
        request = api.model.request(role="vision", model="local-sam")
        async with request.attempt():
            result = await asyncio.to_thread(segment, png)
        print("SAM OK", PORT, result, flush=True)
        if api.phase == "playground":
            attempt = (await api.give_up(include_settled_attempt=True)).result
            await self.submit("give_up", generation=attempt["generation"])
        else:
            await self.api.give_up()
PY
```

## Service startup in terminal A

Set `SAM_PYTHON` to an independent Python interpreter with PyTorch, Transformers and Pillow installed. Set `SAM_WEIGHTS` to the local directory containing the SAM weights and processor configuration. Replace the example paths below.

GPU inference requires a CUDA build of PyTorch. The example uses GPU 0. Reserve memory for simulation when sharing the device. For CPU inference, replace `--device cuda:0` with `--device cpu`.

```bash
export SAM_PYTHON=/path/to/sam-env/bin/python
export SAM_WEIGHTS=/path/to/local-sam
```

```bash
CUDA_VISIBLE_DEVICES=0 "$SAM_PYTHON" runs/sam-service.py \
  --ports runs/sam-policy/ports.json --weights "$SAM_WEIGHTS" --device cuda:0
```

**Readiness signal.** Keep the service in the foreground after terminal A prints `SAM ready`. If startup reports `Address already in use`, select another port in `ports.json` and restart the service.

## Health check and evaluation in terminal B

Activate the evaluation environment and run the health check. The expected output includes `SAM ready`, the configured port and the inference device. For connection refusals or timeouts, inspect the service log in terminal A and verify the port configuration.

```bash
python - <<'PY'
import http.client
import json
from pathlib import Path

port = json.loads(Path("runs/sam-policy/ports.json").read_text())["sam"]
conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
conn.request("GET", "/health")
reply = conn.getresponse()
info = json.loads(reply.read())
conn.close()
if reply.status != 200 or info.get("service") != "sam-demo" or not info.get("ready"):
    raise SystemExit("SAM is not ready")
print("SAM ready", port, info["device"])
PY
```

Launch A1 after the health check passes. If the output directory already exists, update both the `--output` path and the log path in `grep`.

```bash
roborsibench run --config runs/policy-sam.yml --target A1 \
  --policy "$PWD/runs/sam-policy" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/sam-a1"
grep "SAM OK" runs/sam-a1/exam-A1-0/agent-0.log
```

**Verification**

| Check | Expected result |
| --- | --- |
| `agent-0.log` | `SAM OK` followed by port, inference device, image dimensions and mask shape |
| `report.json` | The result row includes `local-sam` in `policy_model_attempts` and `give_up` in `reason` |
| Health check after evaluation exits | `SAM ready` confirms that the external service runs independently of the evaluation process |

## Shutdown and port changes

- **Shutdown.** Press `Ctrl+C` in terminal A after all evaluations using the service have finished.
- **Port change.** Update `ports.json` in the policy directory, restart the service, repeat the health check and start a new run with a fresh `--output` path.
- **Resume.** The `resume` command reuses the original policy snapshot. The service must listen on the port specified in that snapshot.
