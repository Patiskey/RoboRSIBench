# Connect and submit a policy to RoboRSIBench

[简体中文](policy_zh.md) · [Evaluation tutorial and task list](../README.md) · [Protocol reference](#protocol-reference)

Start with a policy that reads a public observation, sends one action, ends the attempt and produces a score. Once that works, keep the launch command and replace the decision logic with your controller.

## 1. Create a policy

Complete the [RoboEvolve setup](https://github.com/Scalelab-Evolve/RoboEvolve#readme), including the simulator, plugin and assets. Use one Bash session in the **RoboEvolve root** throughout this guide. The example uses GPU 0 and the default Linux Landlock sandbox. It needs neither model credentials nor LeRobot.

**Already have a policy?** Set `policy_dir` to its absolute directory path, check that `agent.py` is at its root and skip to step 2. Your own policy may incur model charges.

Run the block below to create a new policy directory under `runs/` and print its location. The entry point must export a class named `Policy` that inherits from `BasePolicy`.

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
            return {"tool": "finish", "args": {}}
        return {"tool": "give_up", "args": {"seed_mode": "same"}}

    async def finalize(self):
        path = Path("practice-count.txt")
        count = int(path.read_text()) if path.exists() else 0
        path.write_text(str(count + 1))

    async def on_exam_finalizing(self, notice):
        await self.interface.call("give_up", {"seed_mode": "same"})
PY
echo "$policy_dir"
```

On the first observation, the policy holds the current joint positions for one step. On the next turn it ends the attempt. In practice it saves a counter and submits the workspace. In the exam it gives up. It also overrides the exam finalization callback to avoid the base class's default model review.

## 2. Test a single task with one command

Create this local test configuration once. It inherits the supermarket tasks, selects one exam seed (`2234`) and disables recording. The block writes `runs/policy-smoke.yml`. If you already use that filename, pick another and update the commands below.

```bash
mkdir -p runs
cat > runs/policy-smoke.yml <<'YAML'
defaults: [../plugin/RoboRSIBench/config/supermarket.yml, _self_]
exam:
  recording: {enabled: false}
  exam_seeds: [2234]
YAML
```

**Single-task command.** Supermarket A1 is `supermarket.A_get_drink` and has no prerequisites. This command runs the policy directly. No separate preflight is required.

```bash
roborsibench run --config runs/policy-smoke.yml --target A1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-a1"
```

Use a new, nonexistent `--output` directory for every fresh run. In a new shell, set `policy_dir=/absolute/path/to/policy` again. To switch to the kitchen or laboratory, change the scene YAML in the test configuration and choose the corresponding [task key](../README.md). Targets with parents automatically include their prerequisites. Preview the schedule with `roborsibench plan --config runs/policy-smoke.yml --target A1`.

```bash
roborsibench inspect runs/smoke-a1 --node exam-A1-0
```

In `runs/smoke-a1/report.json`, look under `nodes["exam-A1-0"].rows[0]`. Here is what to expect from the example.

| Field | Expected value | Interpretation |
| --- | --- | --- |
| Node `status` | `completed` | Evaluation finished normally |
| `valid` and `used` | `true` and `1` | The host scored the attempt and executed one control frame |
| `reason` and `success` | `give_up` and `false` | The example deliberately stopped short of solving the task |
| `score` | May be positive | Check can award partial credit. Use `success` to determine completion |

## Protocol reference

### Observations and decisions

On each turn, `BasePolicy` calls `await self.decide(observation, images)`. Return a dictionary with `tool` and `args`. The base class sends the request. The next turn receives the reply or error through `self.last_result`, initially `None`.

| Input | How to use it |
| --- | --- |
| `phase`, `instruction`, `tools` | Read the current phase, goal and available tools. Use only the advertised tools and public observations. |
| `joint_names`, `qpos`, `action_types` | Construct targets in the advertised joint order. Check available control groups, action types and widths for this robot. |
| `step_budget` | Check `limit`, `used` and `remaining`. Each executed control frame costs one step. Simulation and wall time can advance while you observe or plan. |
| `attachments`, `images` | Pair them by index and decode by `camera`, `field` and `format`. The default request prefers head-camera RGB. Check `self.granted_observation` for permissions. |

Put your inference logic in `decide`. This fragment shows how to collect images and issue a position target. Implement the asynchronous `predict` method to return one vector in the current joint order. Also decide when to end the attempt based on public evidence.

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

- `self.interface.load_platform_prompts()` reads `protocol.md`, `environments.md`, `embodiments.md`, `sensors.md` and `instruction.md`. Task references live in `resources/`. Refresh these inputs and observations after a reset.
- In a local configuration, use `policy.params` for custom settings and read them via `self.policy_config.get("params", {})`. Use `policy.rollout_observation` to select which granted fields and cameras to read each turn. Keep credentials outside the configuration and policy directory.

### Actions and receipts

Send a joint target as `{"tool": "action", "args": {"qpos": q, "steps": 1}}`. Supply `q` as a list ordered by `joint_names`, in radians for revolute joints and metres for prismatic joints. A matching boolean `valid_mask` selects a subset of joints. A sequence of shape `[T, D]` supplies T control frames.

For native control groups, use `args.groups` instead of top-level `args.qpos`. Use `chassis/twist` only when advertised by the mobile robot. Velocities are in metres per second and radians per second. Velocity targets can persist. Send zero velocity to stop.

```json
{"tool":"action","args":{"groups":{"chassis":{"action_type":"twist","values":[0,0]}},"steps":1}}
```

For a controller that issues multiple actions per decision, override `async interact(self)` and retain the base `run()` to handle shutdown events. `await self.observe()` returns observations and attachments. `await self.interface.action(qpos=q, steps=1)` returns a receipt and attachments. Count actual frames with `executed_steps`. When a request exceeds the remaining budget, some frames may have executed before `ToolError`. Inspect `exc.reply`. If you supplied a `request_id` and the outcome is unclear, query `await self.interface.request_status(request_id)` before sending another action.

## 3. Submit your policy and declare results

**Hand the policy to the evaluator.** Pass a local directory to `--policy`. Include `agent.py`, helper modules, configuration and required resources. Exclude symlinks, caches, credentials and past runs. Keep outputs outside the policy directory. The host snapshots your source at launch. Read bundled files relative to `Path(__file__).resolve().parent` and write learned material under `Path.cwd()`. Start a new run after editing the source. When sharing a submission, include dependency versions, launch command, configuration, code revision and asset revision. The CLI runs locally and does not upload to a leaderboard.

**Declare results to the host.** The table shows values returned by `decide`. Declare `done` only when public evidence supports completion.

| Situation | Return value | Effect |
| --- | --- | --- |
| Practice, retry the same seed | `{"tool":"reset","args":{"seed_mode":"same"}}` | Restart with the current workspace and remaining budget |
| Practice, submit the whole task | `{"tool":"finish","args":{"status":"done"}}` | Run `finalize()` and freeze the workspace for later tasks. Set status to `give_up` if unsuccessful |
| Exam, declare completion | `{"tool":"done","args":{"seed_mode":"same"}}` | End the seed. Autonomous success also requires the final host Check to pass |
| Exam, abandon the attempt | `{"tool":"give_up","args":{"seed_mode":"same"}}` | End the seed without claiming success |

In practice, `done` or `give_up` settles one attempt and restarts. Choose `same` or `random` for `seed_mode`. To cite a previous attempt at submission, include its `generation` and an optional `reason` in the `finish` arguments. In a custom loop, use `await self.submit({"status": "done"})` and return. Each exam seed gets one attempt with no `reset` or `finish`. Exam seeds start independently from the same input version.

**Finalization.** The [default budgets](../config/exam_base.yml) allow 6,000 steps per practice task and 2,000 per exam seed. At the action limit, the host stops accepting actions and sends a `finalizing` notice. In practice, save learned files in `finalize()`. In the exam, use `on_exam_finalizing(notice)` to declare `done` or `give_up` based on the frozen observation. Check `notice["remaining_seconds"]` for the available review time, up to 300 seconds. A wall timeout closes the exam attempt immediately. A tool receipt confirms the request was handled. Read the final score in the report.

### Check practice handoff

Run supermarket B1 with the same minimal policy. The plan schedules practice on A1, then A2, then the B1 exam.

```bash
roborsibench run --config runs/policy-smoke.yml --target B1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-b1"
```

Follow the `source` chain in `runs/smoke-b1/plan.json`. The example writes `1` to `practice-count.txt` when submitting A1 and updates it to `2` when submitting A2. B1 starts from the version submitted by A2. After the run, check the counters in the saved versions.

```bash
find runs/smoke-b1/versions -name practice-count.txt -exec grep -H . {} +
```

## 4. Run the benchmark and diagnose problems

Use the published configuration for benchmark results. Keep the prescribed seeds, budgets and recording settings. The default supermarket exam uses seeds `2234` and `2235`. Recording requires a separate LeRobot environment. Run these installation commands once from the RoboEvolve root. If you already have a compatible environment, just set `EVOLVE_LEROBOT_PYTHON` to its interpreter.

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

**Model accounting.** The bundled policy uses the host model gateway and may incur charges. For a model-free policy, keep the example’s exam finalization hook or implement your own offline review. For your own external model service, wrap each actual request in `async with self.interface.model_attempt(request_id=..., role=..., model=..., attempt=...) as report`. Increment `attempt` on retries. Populate `report["provider_request_id"]` and `report["usage"]` when available. Omit unknown counts. Log programs or verification with `await self.interface.record("program", details)` or `await self.interface.record("verification", details)`. These events do not submit scores.

**Troubleshooting.** In `report.json`, check the node's `pending_seeds` and `error` and each row's `reason`. A `pending_retest` row lacks a valid score. Follow `attempt_directory` to `agent-0.log`, `runner-0.jsonl` and `runtime.log`. Preflight skips recording. If a run fails to import `lerobot`, check the separate environment above. Inspect events with the following command.

```bash
roborsibench inspect runs/smoke-a1 --node exam-A1-0 --events
```

Only for an interrupted run, resume with the existing output directory. This reuses the original policy snapshot.

```bash
roborsibench resume --output "$PWD/runs/smoke-a1" \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh"
```

[Base policy](../policy/base_policy/__init__.py) · [Client interface](../core/interface/wire.py) · [Bundled policy](../policy/base_policy/agent.py)
