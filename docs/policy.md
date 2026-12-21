# RoboRSIBench iteration protocol and policy integration

[中文](policy_zh.md) · [Protocols](#evaluation-protocols) · [Batch runs](#running-evaluation-protocols) · [Task list](../README.md) · [Architecture](#architecture-and-lifecycle) · [Single-task test](#single-task-test) · [Policy API](#policy-api-and-hooks) · [Scoring](#scoring-rules) · [External services](#appendix-external-model-service-setup)

## Iteration protocol

RoboRSIBench evaluates how a policy acquires experience during the Playground phase, applies it to new tasks and determines when a task is complete. The task graph defines which Playground sessions precede each blind evaluation (Exam) and in what order.

**A policy is the unit of submission.** It selects observations, generates actions, decides when to retry, records experience and declares outcomes. A policy may combine models, planners, controllers and memory or coordinate multiple agents. During the Playground phase, a policy can update skills, parameters or notes in its workspace while keeping model weights fixed.

**Exam success criteria**

A valid exam attempt counts as a success when both conditions hold.

1. The policy explicitly submits `done` based on public observations.
2. The terminal scene passes the task evaluator (Check) at submission time.

Reaching the physical goal does not trigger automatic submission.

## Evaluation protocols

The protocol determines which experience is available at the start of each exam. The two phases are Playground and Exam. The `phase` field returns `practice` and `exam` respectively. All three protocols use the same exam success criteria.

| Protocol | Playground schedule | Exam input version | Default exam coverage |
| --- | --- | --- | --- |
| Zero-shot (`zero-shot`) | Skip the Playground and evaluate immediately | Initial policy version, `baseline` | All 30 tasks across three scenes |
| Direct (`direct`) | Start each task in a separate Playground session from `baseline`, then evaluate that same task | The version submitted by that task's Playground session | All 30 tasks across three scenes |
| Transfer (`transfer`) | Run the graph prerequisites in the Playground before evaluating the target | A version containing only prerequisite experience for that target | B1–B3 and C1–C2 in each scene, 15 tasks total |

For supermarket B1, Zero-shot evaluates B1 immediately, Direct runs B1 in the Playground before evaluating B1, and Transfer runs A1 and A2 in the Playground before evaluating B1. Direct uses separate Playground and exam seeds and isolates experience by task. In Transfer, a B task may become a Playground node for a C task after its own exam. That session benefits downstream tasks only. Changes made during an exam are never inherited.

### Transfer prerequisites

The table lists immediate prerequisites. The scheduler expands transitive dependencies and groups Playground sessions by input version. Separate branches may run the same Playground task on different input versions.

| Target | [Supermarket](../config/supermarket_base.yml) | [Kitchen](../config/transfer/kitchen.yml) | [Laboratory](../config/transfer/lab.yml) |
| --- | --- | --- | --- |
| B1 | A1, A2 | A2, A3, A4 | A1 |
| B2 | A3 | A4, A1 | A1, A2, A3 |
| B3 | A2, A3, A4, A5 | A2, A5 | A4, A5 |
| C1 | B1, B2 | B1, B2, B3 | B1, B2, B3 |
| C2 | B1, B3 | B1, B3 | B2, B3 |

With two exam seeds per target, the protocols schedule 60, 60 and 30 exam attempts respectively. For comparisons across protocols, use matching sets of target tasks and seeds and report Playground budgets separately.

## Architecture and lifecycle

### Components and isolation boundaries

The `roborsibench run` command starts an evaluation with the following components.

| Component | Scope | Responsibilities |
| --- | --- | --- |
| Exam Server | Evaluation run | Schedule task nodes, advance simulation, manage budgets and experience versions, run Check and aggregate results |
| Exam Client | One Playground session or exam seed | Connect to the server, apply the sandbox, load `agent.py` and run the policy |
| Policy | Current client process | Access authorized operations through `self.interface`, run the decision loop and submit results |
| External model service | Independent operator-managed process | Load model weights, handle policy inference requests and return results |

```mermaid
flowchart TB
    S["Exam Server<br/>Schedule · Simulate<br/>Score · Version"]
    G["Host Codex gateway<br/>model.call · model.coding"]
    subgraph C["Exam Client · Policy sandbox"]
        API["PolicyClient · self.interface"]
        P["agent.py · Policy"]
        K["Codebase<br/>agent.py · ports.json"]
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

**Sandbox boundary.** The [client runner](../policy/runner.py) connects to the server and applies Landlock and seccomp before importing `agent.py`. The restrictions cover module imports, top-level code and policy execution. The host runs built-in `model.coding` sessions in a separate environment.

**Port configuration.** The dotted lines indicate two uses of `ports.json`. The operator starts the external service before evaluation. The service reads the file from the policy source directory. The policy reads the copy in the run's read-only snapshot.

### Client lifecycle

```mermaid
sequenceDiagram
    participant S as Exam Server
    participant C as Exam Client
    participant P as Policy
    S->>S: Select node, scene and input version
    S->>C: Start runner in workspace
    C->>S: Connect request and receipt channels
    C->>C: Apply sandbox
    C->>P: Import agent.py and create Policy
    P->>S: handshake / observe.configure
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
            P->>S: done / give_up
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

The diagram shows voluntary submission. In the Playground, `done` or `give_up` restarts the scene and resumes the observation loop in the same process without reloading `agent.py`. When the action budget is exhausted, the server sends a `finalizing` event and the client enters [finalization](#attempt-settlement-and-finalization).

### Playground, Exam and experience transfer

**Playground.** Attempts within a session share one action budget. Each settlement returns a progress score. The policy can revise its approach and save experience in the workspace. On `finish`, the server freezes the workspace version for downstream nodes specified by the task graph.

**Exam.** Each seed permits one attempt. The policy can adapt its actions to observations throughout the attempt. All seeds of an exam node start independently from the same input version. Changes made during one attempt do not propagate to other seeds.

For `--target B1` in the default supermarket configuration, the server schedules the A1 and A2 Playground sessions in sequence. Both B1 exam seeds receive the workspace version submitted at the end of A2.

```mermaid
flowchart LR
    A["Playground A1<br/>Retrieve drink"] -->|Version 1| B["Playground A2<br/>Sort drinks"]
    B --> F["Freeze version 2"]
    F --> C["B1 exam<br/>Seed 2234"]
    F --> D["B1 exam<br/>Seed 2235"]
```

Version numbers indicate creation order. Resource availability determines whether seeds run sequentially or concurrently. Scheduling does not affect the input version.

The `roborsibench plan` output identifies each node's input version in `source` and its prerequisites in `depends_on`. Targeting supermarket A1 alone schedules only its exam. The base kitchen and laboratory configurations schedule independent tasks. The `--protocol transfer` preset loads their prerequisite graphs.

## 1. Policy submission and evaluation startup

### Prerequisites

Follow the [installation guide](https://github.com/Scalelab-Evolve/RoboEvolve#readme) to configure the simulator, evaluation plugin and assets. Run all commands in one Bash session from the **RoboEvolve repository root** unless the appendix specifies separate terminals. The minimal example uses GPU 0 and the default Linux Landlock sandbox. It requires neither model credentials nor LeRobot.

**Route every Codex request through the evaluation host.** Use `model.call` for inference or `model.open` and `model.coding` for coding sessions. Launching Codex independently or contacting its upstream API directly bypasses the benchmark’s token meter.

### Policy directory

`--policy` accepts a local directory path. For an existing policy, set `policy_dir` to its absolute path, verify the directory requirements below and run the [single-task test](#single-task-test). Model calls from a custom policy may incur charges.

- The top-level `agent.py` must export a `Policy` class derived from `BasePolicy`. Include required modules, configuration and resources.
- Keep the output directory outside the policy directory. Exclude symbolic links, caches, credentials and previous runs.
- The server snapshots the source at startup. Source changes require a new run.
- The CLI runs locally without uploading results. For reproducibility, include the launch command, configuration and dependency, code and asset versions with the submission.

### Minimal policy

The commands create a policy directory under `runs/` and print its path. The example verifies observation delivery, action execution and submission. The expected outcome is a completed evaluation with an unsuccessful task attempt.

```bash
mkdir -p runs
policy_dir=$(mktemp -d "$PWD/runs/my-policy.XXXXXX")
cat > "$policy_dir/agent.py" <<'PY'
from pathlib import Path
from plugin.RoboRSIBench.policy.base_policy import BasePolicy


class Policy(BasePolicy):
    async def decide(self, observation, images):
        if self.last_result is None and "action" in observation["tools"] and observation.get("qpos"):
            return {"tool": "action", "args": {"qpos": observation["qpos"], "steps": 1}}
        if observation["phase"] == "practice":
            return {"tool": "finish", "args": {"status": "give_up"}}
        return {"tool": "give_up", "args": {"seed_mode": "same"}}

    async def finalize(self):
        path = Path("playground-count.txt")
        count = int(path.read_text()) if path.exists() else 0
        path.write_text(str(count + 1))

    async def on_exam_finalizing(self, notice):
        await self.interface.call("give_up", {"seed_mode": "same"})
PY
echo "$policy_dir"
```

The policy holds the initial joint positions for one control step and ends the attempt on the next turn. In the Playground it saves a counter and submits `finish` with `status="give_up"`. In an exam it submits `give_up`. The exam finalization hook overrides the default model review.

### Single-task test

**Test configuration.** `runs/policy-smoke.yml` inherits the supermarket tasks, selects exam seed `2234` and disables recording. The command overwrites an existing file at that path. To preserve a custom configuration, choose another filename and update subsequent commands.

```bash
mkdir -p runs
cat > runs/policy-smoke.yml <<'YAML'
defaults: [../plugin/RoboRSIBench/config/supermarket.yml, _self_]
exam:
  recording: {enabled: false}
  exam_seeds: [2234]
YAML
```

**Launch command.** Supermarket A1 (`supermarket.A_get_drink`) has no prerequisites and can run without a separate preflight.

```bash
roborsibench run --config runs/policy-smoke.yml --target A1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-a1"
```

Each new run requires a previously unused `--output` path. Set `policy_dir` again in a new shell. To change scenes, update the scene YAML referenced by the test configuration and select a [task key](../README.md). The server resolves prerequisites automatically. Preview the plan with `roborsibench plan --config runs/policy-smoke.yml --target A1`.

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

## 2. Client startup and policy iteration

### Initialization and handshake

| Stage | Runtime behavior | Integration requirements |
| --- | --- | --- |
| Scheduling | [PolicyWorker](../core/exam/worker.py) prepares the workspace from the node's input version and runs `python -P -m plugin.RoboRSIBench.policy.runner` | `--runtime-launcher` selects the simulation launcher. The client runner loads the policy entry point |
| Client initialization | Connect to the server, apply the sandbox, import `agent.py` and instantiate `Policy(client)` | Overrides of `__init__` must call `super().__init__(interface)` first. Observation grants are available after the handshake |
| Handshake complete | [run_policy](../policy/base_policy/__init__.py) calls `policy.run()`, which runs `interact()` while listening for host events | Read `self.interface.phase` or `observation["phase"]` to identify the Playground (`practice`) and Exam (`exam`) phases |
| First observation | The default loop follows `observe → decide → tool call` | Read the task, check permissions and remaining steps, then decide whether to request inference |

### Source snapshot and workspace

The policy's working directory, `Path.cwd()`, is the writable workspace. The prefix `@<workspace>/` in prompts denotes a path relative to this directory. The host assigns the physical paths at runtime. The following tree shows the logical layout.

```text
code/
  agent.py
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

**Experience persistence.** The `finalize()` method in section 1 writes a counter to the workspace. A downstream node can check for the file and read it with `Path("playground-count.txt").read_text()` before its first decision. The same mechanism supports skill parameters, preconditions and verification results. Save important changes promptly to prevent data loss on interruption.

**Data access.** The policy may use only current task materials, authorized observations and permitted experience. Hidden poses, evaluator code, expert trajectories and records from other runs are excluded.

### Prompt files and task constraints

The host renders five documents from [platform templates](../config/prompts/platform) using the current scene, robot, sensors and evaluation phase. The preview command uses a sample configuration. The workspace files are authoritative at runtime.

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

### External model service lifecycle

The operator manages the lifecycle of external model services. In the SAM example, the service script and policy share `ports.json` in the policy directory. Port configuration, service startup and the health check precede evaluation. During evaluation the policy sends inference requests directly to SAM.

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

`policy.cuda` controls direct GPU access by the policy process. The service script selects its own device, so the policy may use `policy.cuda: false` when SAM runs on a GPU. External inference uses a separate HTTP interface. The built-in `model.open` and `model.coding` tools manage coding sessions. See [External model service setup](#appendix-external-model-service-setup) for the full procedure.

### Policy API and hooks

| Integration requirement | Interface and behavior |
| --- | --- |
| Return one decision per observation | Override `async decide(self, observation, images)`. The base class loops, translates and dispatches decisions |
| Record tool results | Implement the synchronous `on_tool_result(self, observation, tool, args, result)` callback for successful tool calls in the default loop |
| Custom observation, action and retry scheduling | Override `async interact(self)` and call `self.interface` directly. Retain `BasePolicy.run()` to receive phase changes |
| Save Playground experience or review evidence at the exam limit | Implement `async finalize(self)` and `async on_exam_finalizing(self, notice)` respectively, as described in section 3 |

During initialization, `handshake()` calls `configure_observation({})` (`observe.configure`) to obtain observation grants. Subsequent requests select subsets of the `fields` and `cameras` in `self.granted_observation` without renegotiating access. In the examples, `api` denotes `self.interface`, an instance of [PolicyClient](../core/interface/wire.py).

### Decision loop within an attempt

1. **Observe.** Identify the target, terminal conditions and continuous constraints. Read the available views, joint state and tool list.
2. **Act.** Submit one target or a control sequence. Check the executed frame count in the receipt. Simulation can advance during both execution and inference.
3. **Verify.** Compare a fresh observation with the task constraints. Continue, retry during the Playground phase or submit a result. The hidden Check, live score and success flag are unavailable during the attempt.

For supermarket B1, verification covers the drink's identity, clearance from the cooler, grasp stability and the upright position of the remaining drinks. Gripper closure alone cannot establish these conditions.

### Observations and decisions

On each turn, `BasePolicy` calls `await self.decide(observation, images)`. Return a dictionary with `tool` and `args`. The base class sends the request. The next turn receives the reply or error through `self.last_result`, initially `None`.

| Input | How to use it |
| --- | --- |
| `phase`, `instruction`, `tools` | Read the current phase, goal and available tools. Use only the advertised tools and public observations. |
| `joint_names`, `qpos`, `action_types` | Construct targets in the advertised joint order. Check available control groups, action types and widths for this robot. |
| `step_budget` | Check `limit`, `used` and `remaining`. Each executed control frame costs one step. Simulation can advance during observation and inference. Both count toward the wall time limit. |
| `attachments`, `images` | Pair them by index and decode by `camera`, `field` and `format`. The default request prefers head-camera RGB. Check `self.granted_observation` for permissions. |

**Position control example.** The policy implements `predict` to accept the current observation and RGB data indexed by camera name and return a single position target in `joint_names` order. The snippet covers action generation only. A complete policy also implements termination logic.

```python
async def decide(self, observation, images):
    rgb = {
        meta["camera"]: data
        for meta, data in zip(observation.get("attachments", []), images, strict=True)
        if meta["field"] == "rgb"
    }
    q = await self.predict(observation, rgb)
    return {"tool": "action", "args": {"qpos": q, "steps": 1}}
```

### Camera selection and same-frame reads

Set custom parameters under `policy.params` in a local configuration and read them via `self.policy_config.get("params", {})`. Use `policy.rollout_observation` for the default `fields` and `include`. Grant camera channels in `policy.observation.sensors` and select views per frame with `self.observe(cameras=...)`. Keep credentials outside the configuration and policy directory.

In a custom loop, select views as needed. This helper prefers the head camera and falls back to the first available RGB view. If no view is available it still reads state. Use `task_keys` for additional authorized data returned in `task_observations`.

```python
async def read_view(self):
    grant = self.granted_observation
    rgb = [name for name, spec in grant["cameras"].items() if spec.get("rgb")]
    head = next((name for name in rgb if grant["cameras"][name].get("role") == "head"), None)
    camera = head or next(iter(rgb), None)
    return await self.observe(
        fields=[key for key in ("description", "qpos") if key in grant["fields"]],
        cameras={camera: ["rgb"]} if camera else {},
        include=["images", "step_budget"],
        task_keys=self.task_observation_keys(),
    )
```

One local A1 run returned `{"camera":"head_camera","field":"rgb","shape":[480,640,3],"format":"png"}` as an attachment descriptor. Camera names and dimensions depend on the task. Decode by `format`, using `PIL.Image.open(io.BytesIO(data))` for RGB PNGs or `numpy.load(io.BytesIO(data), allow_pickle=False)` for depth NPYs. Match `camera_info` to the same camera and frame when using calibration.

| Call | Result and use |
| --- | --- |
| `obs, images = await self.observe(...)` | The base class assembles one frame via `observation.read` and accepts `task_keys`. Omit selection arguments for the default configuration |
| `obs, media = await api.observe(include=["step_budget"])` | Calls `observe` directly. For extra task keys use the previous method or read by key |
| `budget = await api.read("exam/step_budget")` | A single key returns its value. Check `api.policy_available_keys` first |
| `data, ref = await api.read(["exam/frame", "exam/step_budget"], capture_ref=True)` | A key list yields a same-frame dictionary and a reference. Read that frame again with `await api.read("exam/frame", ref=ref)` |
| `packet, blobs = await api.read(keys, encoded=True)` | Keep the original packet and binary attachments for custom decoding |

### Model input construction

`Policy.build_inputs` assembles task materials, observations and the previous tool result without making a model request. Call it from `decide` with `await self.build_inputs(observation)`.

```python
async def build_inputs(self, observation):
    api = self.interface
    docs = api.load_platform_prompts()
    info = await api.task_info()
    manifest, references = await api.call("resource.images")
    messages = self.prompt_adapter.messages(
        observation, purpose="decision", previous_result=self.last_result
    )
    return docs, info, messages, manifest, references
```

- `api.load_platform_prompts()` synchronously returns the five texts keyed by filename. `await api.task_info()` calls `task.info` for the current `instruction`, `resources`, `policy_available_keys` and other metadata.
- `resource.images` returns a reference manifest and binary attachments. Pair `manifest["images"]` with `references` in order. Tasks without reference images return empty lists. Live views arrive in `images` paired with `observation["attachments"]`. Label reference and live images separately for a multimodal model.
- `observation["prompts"]` includes platform text such as `system` and `task`. The default decision view adds `decision` guidance. `messages` produces two text messages. The `system` message describes rules and tools. The `user` JSON contains task materials, current observations and the previous tool result. Send images through the model's image channel.
- Use `purpose="role", role_instructions="..."` to give a subrole specific instructions, such as asking a reviewer to list evidence and unknowns for each constraint. `purpose="finalize"` is for Playground wrap-up only. See the [message builder](../policy/base_policy/prompts.py) and [policy prompts](../policy/base_policy/prompts.yml).
- Use `generation` to distinguish attempts. Cache documents and reference images within one generation. When a new attempt starts, discard old frame references, target locations and plans, and reload task materials, resources and observations. The same `seed` can occur in multiple generations.

### Role prompts in the bundled policy

The [bundled policy](../policy/base_policy/agent.py) defines [four role prompts](../policy/base_policy/stages.yml) for planning and execution in the Playground and Exam phases. The roles and filenames below are specific to this implementation. Custom policies may use different learning methods and storage formats.

| Stage | Prompt and inputs | Output and destination |
| --- | --- | --- |
| Propose in the Playground | `practice.propose` receives observations, scored procedures and notes | Suggest a short procedure with observable cues, actions and a verification step. The policy converts the model's text `FINISH` into a `finish` tool call |
| Act in the Playground | `practice.act` receives the procedure, latest observation, previous result and notes | Select one tool per turn. Save optional `notes` to `practice-notes.txt`. On settlement, `on_tool_result` appends `procedure`, `closed_by` and `score` to `experience.json`, clears the current plan and returns to the proposal stage |
| Plan in the exam | `exam.plan` receives the seed's initial observation, inherited procedures and notes | Select and adapt relevant experience. Plan directly from the current observation when none applies |
| Act in the exam | `exam.act` receives the plan, notes, current observation and previous result | Return one `{"tool": "...", "args": {}}` per turn. Adjust actions to the evidence and eventually declare `done` or `give_up` |

**Example reviewer prompt**

> Check target identity, end state and continuous constraints against the instruction. For each, list visible evidence and remaining uncertainties. If evidence is missing, state what the next observation should establish.

The policy uses the review as input, selects an advertised tool and submits `done` when it judges the task complete. The host independently evaluates the terminal scene with Check.

### Model interfaces and accounting

Policies can run without Codex. Operators still start independent services such as SAM. Wrap those requests in `api.model_attempt(...)`. Self-reported usage cannot replace host metering for Codex.

**Model calls may incur charges.** Both default decisions and exam finalization can trigger model requests. Model-free operation requires overriding `decide` and `on_exam_finalizing` or providing a model-free interaction loop and finalization hook.

| Purpose | Interface and behavior |
| --- | --- |
| Hosted Codex inference | `await self.ask_model(observation, images, purpose="decision", previous_result=self.last_result)` sends messages and RGB images via `model.call`. Decision mode requests JSON |
| Coding session | `handle = await api.open_coding_session(role="policy", agent="codex")` uses `model.open`. Continue with `await api.coding_turn(handle, prompt, images=())` via `model.coding`. The host must have the corresponding model configured |
| External model service | Wrap each actual request in `async with api.model_attempt(request_id=..., role=..., model=..., attempt=...) as report`. The context manager calls `model.begin` and `model.report`. Increment `attempt` for retries of the same request |
| Program and verification log | `await api.record("program", details)` or `await api.record("verification", details)` calls `policy.record`. These events support review. Submission and scoring follow section 3 |

Inspect `model-usage.json` in each campaign directory. `by_source.gateway` contains host-metered usage. `by_source.policy` contains self-reported usage. Omit `api.model_attempt(...)` for Codex calls already metered by the host to avoid counting them twice.

For an external service, populate `report["provider_request_id"]` and `report["usage"]` before leaving the context. Usage can include `input_tokens` and `output_tokens`. Omit unknown counts. Keep secrets out of logs.

### Actions and receipts

Send a joint target as `{"tool": "action", "args": {"qpos": q, "steps": 1}}`. Supply `q` as a list ordered by `joint_names`, in radians for revolute joints and metres for prismatic joints. A matching boolean `valid_mask` selects a subset of joints. A sequence of shape `[T, D]` supplies T control frames.

For native control groups, use `args.groups` instead of top-level `args.qpos`. Use `chassis/twist` only when advertised by the mobile robot. Velocities are in metres per second and radians per second. Velocity targets can persist. Send zero velocity to stop.

```json
{"tool":"action","args":{"groups":{"chassis":{"action_type":"twist","values":[0,0]}},"steps":1}}
```

| Name | Arguments and availability |
| --- | --- |
| `move_ee` | Return it only if listed in the `tools` passed to `decide`. Choose an `arm`, an absolute environment-frame `pose` as `[x,y,z,w,qx,qy,qz]` with position in meters, `gripper` from 0 closed to 1 open, and optional `steps`. The [adapter](../policy/base_policy/adapter.py) converts it to `action`. Use native tools when calling `api.call` directly |
| `navigation.map` | Send `{}` to get metadata and a PNG of the explored area. The default loop stores map attachments in `self.navigation_images` separately from live camera images |
| `navigation.velocity` | Supply body-frame `vx`, `wz` and a positive integer `steps`. Set `wz=0` to drive straight or `vx=0` to turn in place. Check `velocity_limits` and observe again after stopping |
| `await api.call(tool, args)` | Returns `(result, media)`. The type of `result` depends on the tool. Playground settlement returns a numeric progress score by default |

### Custom interaction loop

**Integration steps**

1. Add `build_inputs`, `read_view` and the following `interact` method to the `Policy` class from section 1. Retain `finalize` and `on_exam_finalizing`.
2. Run the single-task command from section 1 with a new `--output` directory.

The custom `interact` replaces the default loop and bypasses automatic calls to `decide`. The example holds the current joint positions for one control step before declaring `give_up`.

```python
async def interact(self):
    from uuid import uuid4

    api = self.interface
    obs, images = await self.read_view()
    docs, info, messages, manifest, refs = await self.build_inputs(obs)
    print(list(docs), info["instruction"], len(images), len(refs))
    if "action" in obs["tools"] and obs.get("qpos") and obs["step_budget"]["remaining"]:
        req = uuid4().hex
        receipt, _ = await api.action(
            qpos=obs["qpos"], steps=1, request_id=req, read_keys=["exam/frame"]
        )
        frame = await api.read("exam/frame", ref=receipt["observation_ref"])
        print(receipt["executed_steps"], frame, (await api.request_status(req))["status"])

    if obs["phase"] == "practice":
        settled, _ = await api.call(
            "give_up", {"seed_mode": "same", "include_settled_attempt": True}
        )
        print(settled)
        await self.submit({"status": "give_up", "generation": settled["generation"]})
        return

    reply, _ = await api.call("give_up", {"seed_mode": "same"})
    print(reply)
```

**Playground-only run.** Copy the configuration from section 1 to `runs/playground-a1.yml`. Add `practice_only: true` under `exam` at the same level as `recording`. For A1, set `--config` to the new file and specify a new `--output` directory.

**Sample A1 responses**

| Phase | Response | Interpretation |
| --- | --- | --- |
| Playground | `{"generation":0,"seed":100,"score":10.0}` | A new attempt has started. `generation` identifies the settled attempt, generation 0 |
| Exam | `{"submitted":true}` | The declaration was accepted. The report for this run recorded `score=10.0` and `success=false` |

Scores depend on the scene. The values illustrate the response format.

### Action receipt fields

| Field | Meaning |
| --- | --- |
| `requested_steps`, `admitted_steps`, `executed_steps` | Requested, budget-admitted and executed control steps |
| `budget_before`, `budget_after` | Action budget before and after execution |
| `start_frame`, `end_frame` | First and last frame of the action interval |
| `observation_ref` | Reference for reading the observation at action completion |

The `read_keys` argument selects additional observations at action completion. Simulation may advance during inference. Use current evidence for subsequent decisions.

### Tool errors

The default loop stores tool errors in `self.last_result`. In a custom loop, import `ToolError` from `plugin.RoboRSIBench.core.interface.wire` and handle errors according to `exc.reply["code"]`.

| Error code or condition | Handling |
| --- | --- |
| `PERMISSION_DENIED` | Narrow the request to the current phase, authorized keys and cameras |
| `FRAME_EXPIRED` | Read a fresh frame and verify the target again. Discard the old reference |
| `STEP_LIMIT` | Some frames may have executed. Check the receipt and wait for finalization without resending |
| `SCENE_READ_ONLY` | The scene is frozen. Review the evidence and declare an outcome |
| Action sent with uncertain outcome | Keep the original `request_id` and check `await api.request_status(req)` (`request.status`). Observe again if still uncertain to avoid repeating the action |

## 3. Submit, score and transfer experience

### Submission interface

**End each Playground attempt with `done` or `give_up`.** Use `done` when public observations support completion and `give_up` when abandoning the attempt. Both settle the attempt and start the next one automatically.

Group attempts by `tool` to count completion claims and abandonments. The `success` field records whether Check passed.

| Situation | Return value | Effect |
| --- | --- | --- |
| Playground, claim completion | `{"tool":"done","args":{"seed_mode":"same"}}` | Record a completion claim, return progress and retry the same seed |
| Playground, abandon this attempt | `{"tool":"give_up","args":{"seed_mode":"same"}}` | Record abandonment, return progress and retry the same seed |
| Playground, submit the whole task | `{"tool":"finish","args":{"status":"done"}}` | Run `finalize()` and freeze the workspace for later tasks. Set status to `give_up` if unsuccessful |
| Exam, declare completion | `{"tool":"done","args":{"seed_mode":"same"}}` | End the seed. Autonomous success also requires the final host Check to pass |
| Exam, abandon the attempt | `{"tool":"give_up","args":{"seed_mode":"same"}}` | End the seed without claiming success |

> Playground still supports `reset`, but it does not distinguish completion from abandonment, so avoid it for routine retries.

### Attempt settlement and finalization

- **Settle a Playground attempt.** The next attempt retains the workspace and remaining budget. Set `seed_mode="same"` to retry the current seed or `"random"` to resample. The default result is a progress score from 0 to 100. In the Playground add `"include_settled_attempt": true` to get an object with `generation`, `seed` and `score`.
- **Submit the Playground task.** `finish` ends the entire Playground node. Provide `status` for a real policy and optionally a `reason`. When citing an earlier attempt, use its `generation`. In a custom loop call `await self.submit({"status":"done","generation":n})` and return. `submit` runs `finalize()` once before sending `finish`. Calling the native `finish` directly skips that hook.
- **Submit an exam attempt.** Each seed allows a single attempt. Send `done` or `give_up` and return. Exam allows no retries, `finish` or Playground settlement details.

The [defaults](../config/exam_base.yml) allow 6,000 action steps per Playground task and 2,000 per exam seed. At the step limit the host sends a `finalizing` notice and `BasePolicy.run()` cancels the active `interact()`. Allow cancellation in a custom loop.

| Phase | Callback | Available operations |
| --- | --- | --- |
| Playground | `on_finalizing(notice)` | By default calls `submit()`, which runs `finalize()` to save experience before sending `finish` |
| Exam | `on_exam_finalizing(notice)` | Read the frozen frame with `obs, images = await self.observe(ref=notice["observation_ref"])`. Combine it with earlier evidence to choose `done` or `give_up`. Actions are disabled |

Finalization lasts up to 300 seconds. Use `notice["remaining_seconds"]` for the remaining time. The default wall deadline is 18,000 seconds per exam seed including inference and tool calls. Reaching it closes the attempt immediately.

### Scoring rules

The policy declaration and terminal Check determine success for each valid exam attempt. The exam receipt acknowledges the declaration without disclosing a score.

| Policy decision | Final Check | Seed outcome |
| --- | --- | --- |
| Declare `done` | Pass | Success |
| Declare `done` | Fail | Failure, possibly with partial credit |
| Declare `give_up` or time out without declaring completion | Even if it passes | No autonomous success |

**Playground scoring.** The session score is the highest progress score across settled attempts and the final scene. A valid session succeeds if Check passes at any of those points.

**Exam scoring.** In `report.json`, `exam_scoring.success_rate` is the number of successful seeds divided by the number of scored seeds. One success across two valid seeds yields 50%. The rate is `null` when there are no valid results. `exam_scoring.pending` counts seeds awaiting a score.

### Experience transfer verification

Run supermarket B1 with the minimal policy and single-seed configuration from section 1. The expected sequence is A1 Playground, A2 Playground and B1 Exam.

```bash
roborsibench run --config runs/policy-smoke.yml --target B1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-b1"
```

**Expected result.** The `source` fields in `runs/smoke-b1/plan.json` identify the input versions. The value of `playground-count.txt` is `1` after A1 and `2` after A2. The B1 input version should match the version submitted by A2. The following command prints the saved counters.

```bash
find runs/smoke-b1/versions -name playground-count.txt -exec grep -H . {} +
```

## 4. Run the benchmark and diagnose problems

### Recording environment and launch command

Formal evaluations use the published seeds, budgets and recording settings. The default supermarket configuration includes exam seeds `2234` and `2235`. Recording requires a separate LeRobot environment. Run the installation commands from the repository root, or set `EVOLVE_LEROBOT_PYTHON` to the interpreter of an existing compatible environment.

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

### Running evaluation protocols

`--protocol` selects the built-in protocol and scene configurations. `all` runs Zero-shot, Direct and Transfer in sequence. Each protocol evaluates the supermarket, kitchen and laboratory in that order. Each of the nine campaigns has its own policy snapshot, workspace and report. Keep the source and configuration unchanged throughout the batch. If the policy uses external models, [start the services manually](#appendix-external-model-service-setup) before evaluation.

**Plan preview.** This command resolves configuration and builds task graphs without starting simulation or invoking models.

```bash
roborsibench plan --protocol all --include-task-graph
```

**Run all protocols.** Execute from the RoboEvolve root with `policy_dir` set to the policy directory from section 1. Configure the recording environment and verify assets and runtime dependencies for all three scenes first. The run uses the default seeds and budgets. Policies that use paid models may incur charges.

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

Use a fresh output directory for each invocation. Use `--protocol` separately from `--config` and `--from-preflight`. Omitting `--protocol` preserves the single-scene configuration's scheduling rules. `practice_only` schedules Playground nodes only and cannot run the exam phase of Direct.

**Results and recovery.** Each campaign writes to `<output>/<protocol>/<scene>/`. The `plan.json` file records nodes and input versions. The `exam_scoring` field in `report.json` contains exam outcomes. Pass a specific campaign directory, such as `runs/all-protocols/direct/kitchen`, to `inspect` or `resume`. Resuming an interrupted campaign restores that campaign only. Start any remaining campaigns individually with `--protocol` and `--scene`.

### Troubleshooting

| Symptom | Diagnostic steps |
| --- | --- |
| Incomplete or unscored node | Check the node's `pending_seeds` and `error` in `report.json` and each row's `reason`. A `pending_retest` row has no valid score yet |
| Unexpected policy or simulation exit | Locate `agent-0.log`, `runner-0.jsonl` and `runtime.log` under `attempt_directory` |
| Failure to import `lerobot` during evaluation | Verify the recording environment and `EVOLVE_LEROBOT_PYTHON`. Preflight skips the recorder |

The following command lists events for the specified node.

```bash
roborsibench inspect runs/smoke-a1 --node exam-A1-0 --events
```

### Resuming an interrupted run

Use `resume` with the original output directory only after an interruption. The server reuses the original policy snapshot.

```bash
roborsibench resume --output "$PWD/runs/smoke-a1" \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh"
```

[Base policy](../policy/base_policy/__init__.py) · [Client interface](../core/interface/wire.py) · [Bundled policy](../policy/base_policy/agent.py)

## Appendix External model service setup

### Prerequisites and process ownership

Complete section 1 and create `runs/policy-smoke.yml`. Use the **RoboEvolve repository root** as the working directory in both terminals.

| Terminal | Environment | Operations |
| --- | --- | --- |
| A | Independent model environment | Start the service manually, keep it running throughout evaluation and stop it manually afterward |
| B | RoboEvolve evaluation environment | Check service readiness, launch evaluation and verify results |

Pass only `runs/sam-policy/` to `--policy`. Keep the service script and weights outside the policy directory. The Exam Server does not manage the external process.

**Test scope.** The example uses `SamModel` and `SamProcessor` from Transformers to segment the first A1 RGB image with a center point prompt. The service returns the mask shape. The policy logs the result and submits `give_up`. The example defines its own `/health` and `/segment` HTTP endpoints. Existing SAM3 services require their respective request formats, prompts and mask decoders.

### A.1 Shared port configuration

The service script, health check and policy share the port configuration in `runs/sam-policy/ports.json`. Set `sam` to an available local port. Assign a distinct key and port to each service, for example `{"sam": 18714, "detector": 18715}`. Keep credentials out of this file. The commands below write the example configuration.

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

### A.2 Service script and policy entry point

This single-user example listens on `127.0.0.1` and handles requests sequentially. Shared or remote deployments need separate authentication, access controls and resource limits.

<details>
<summary>Commands to create the service and policy entry point</summary>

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
from uuid import uuid4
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
        obs, images = await self.observe()
        png = next(data for meta, data in zip(obs["attachments"], images, strict=True)
                   if meta["field"] == "rgb" and meta["format"] == "png")
        async with self.interface.model_attempt(
            request_id=uuid4().hex, role="vision", model="local-sam"
        ):
            result = await asyncio.to_thread(segment, png)
        print("SAM OK", PORT, result, flush=True)
        if obs["phase"] == "practice":
            await self.submit({"status": "give_up"})
        else:
            await self.interface.call("give_up", {"seed_mode": "same"})

    async def on_exam_finalizing(self, notice):
        await self.interface.call("give_up", {"seed_mode": "same"})
PY
```

</details>

### A.3 Service startup in terminal A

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

### A.4 Health check and evaluation in terminal B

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

### A.5 Shutdown and port changes

- **Shutdown.** Press `Ctrl+C` in terminal A after all evaluations using the service have finished.
- **Port change.** Update `ports.json` in the policy directory, restart the service, repeat the health check and start a new run with a fresh `--output` path.
- **Resume.** The `resume` command reuses the original policy snapshot. The service must listen on the port specified in that snapshot.
