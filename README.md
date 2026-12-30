# RoboRSIBench

English · [简体中文](docs/README_zh.md) · [Documentation](https://scalelab-evolve.github.io/docs/en/docs/roborsibench/)

Evaluate a robot policy on 30 tasks across a supermarket, kitchen and laboratory. Select a scene, preview the task plan and confirm that the simulator can load it before spending a model budget.

**Bring your own policy** · [Learn the protocol, submit a policy and test one task](docs/policy.md) with a model-free example.

[Evaluation protocols](docs/policy.md#evaluation-protocols) · [Batch runs](docs/policy.md#running-evaluation-protocols). Zero-shot evaluates all 30 tasks immediately. Direct runs a separate Playground session and Exam for each of the 30 tasks. Transfer evaluates 15 B/C targets using prerequisite experience. Preview all three with `roborsibench plan --protocol all`.

## 1. Start from RoboEvolve

Follow the [RoboEvolve setup guide](https://github.com/Scalelab-Evolve/RoboEvolve#readme) to prepare Python 3.12, Isaac Sim, Isaac Lab, the renderer and [scene assets](https://www.modelscope.cn/datasets/byml2024/RoboRSIBenchAssets). For laboratory tasks, complete the additional physics setup there.

Run all commands below from the **RoboEvolve root**, in one Bash session. The submodule pins the matching benchmark version. If you started with a standalone copy of this repository, use the checkout under RoboEvolve for this tutorial.

```bash
git submodule update --init -- plugin/RoboRSIBench
python -m pip install -e '.[benchmark,datasets-hdf5]' -e ./plugin/RoboRSIBench
roborsibench --help
```

The [Policy Library](docs/policy-library/README.md) covers setup, upstream references, and platform changes for each policy: [ASPIRE](docs/policy-library/aspire.md), [RAX](docs/policy-library/rax.md), [RPent](docs/policy-library/rpent.md), [EmbodiedEvo](docs/policy-library/embodiedevo.md), and [Fast-RUA](docs/policy-library/fast_rua.md). Initialize each policy's pinned upstream submodule (and start any required local GPU providers) before running.

## 2. Pick a task and preview the plan

Each column uses its own configuration. For example, `--target A1` with `kitchen.yml` selects `kitchen.A_place_ingredient`. To run it directly in the simulator, use the full task ID.

| Key | [Supermarket](config/supermarket.yml) | [Kitchen](config/kitchen.yml) | [Laboratory](config/lab.yml) |
| --- | --- | --- | --- |
| A1 | `supermarket.A_get_drink` | `kitchen.A_place_ingredient` | `lab.A_pick_designated_tube` |
| A2 | `supermarket.A_sort_drinks` | `kitchen.A_hang_mug` | `lab.A_turn_tube_cap` |
| A3 | `supermarket.A_restock_shelf` | `kitchen.A_retrieve_spice` | `lab.A_single_aspiration` |
| A4 | `supermarket.A_transfer_crate` | `kitchen.A_carry_pot` | `lab.A_close_thermal_cycler` |
| A5 | `supermarket.A_scan_checkout` | `kitchen.A_pour_potato` | `lab.A_set_thermal_mixer` |
| B1 | `supermarket.B_get_drink` | `kitchen.B_search_drawers` | `lab.B_rearrange_tubes` |
| B2 | `supermarket.B_rotate_shelf_stock` | `kitchen.B_swap_pots` | `lab.B_sample_tubes` |
| B3 | `supermarket.B_scan_inventory` | `kitchen.B_make_coffee` | `lab.B_load_balanced_centrifuge` |
| C1 | `supermarket.C_get_dated_product` | `kitchen.C_fry_meat` | `lab.C_process_and_balance` |
| C2 | `supermarket.C_open_freezer_get_drink` | `kitchen.C_clear_dishes` | `lab.C_transfer_cycler_to_centrifuge` |

```bash
bench=plugin/RoboRSIBench
roborsibench plan --config "$bench/config/supermarket.yml" --target C2 --include-task-graph
```

Each scene defines its own graph. Transfer follows its prerequisites. Direct and Zero-shot schedule each task independently. Repeat `--target` to select several tasks and inspect `nodes` for the actual order.

To see the instructions a policy receives, render a sample prompt locally.

```bash
python "$bench/core/prompts/compose.py" "$bench/config/prompts/examples/kitchen.json"
```

## 3. Check the simulator without calling a model

Start with supermarket A1. This command launches a GPU simulation and writes a reusable plan. It leaves the robot's ability to solve the task untested.

```bash
bench=plugin/RoboRSIBench
mkdir -p runs
trial=$(mktemp -d "$PWD/runs/bench.XXXXXX")
launcher="$PWD/script/launch/roboevolve-python.sh"
roborsibench preflight --config "$bench/config/supermarket.yml" --target A1 \
  --runtime-launcher "$launcher" --output "$trial/check"
cat "$trial/check/preflight.json"
```

Look for `"loaded": true` on every node. For a failed node, open `$trial/check/<node>/runtime.log` and check the asset mount, GPU memory and simulator dependencies. To retry or change the target, run the whole block again with a fresh directory.

## 4. Run a policy

**Route every Codex request through the evaluation host.** Use `model.call` for inference or `model.open` and `model.coding` for coding sessions. Launching Codex independently or contacting its upstream API directly bypasses the benchmark’s token meter.

The default configuration records LeRobot data. Preflight skips recording, so [prepare the separate recorder environment](docs/policy.md#recording-environment-and-launch-command) before the first evaluation.

**Model usage may incur charges.** The bundled policy uses an authenticated Codex CLI on the host. Check your model access and budget first. The default policy sandbox requires Linux Landlock. Keep credentials outside your policy directory.

Reuse the checked plan in the same shell. The output directory must be new. The saved plan supplies the configuration and targets.

```bash
roborsibench run --from-preflight "$trial/check" \
  --runtime-launcher "$launcher" --output "$trial/evaluation"
```

For a custom policy, use the `--policy` command in the [policy integration guide](docs/policy.md). Repeat the preflight if you change tasks.

## 5. Read the results

```bash
roborsibench inspect "$trial/evaluation"
roborsibench inspect "$trial/evaluation" --node exam-A1-0
```

Open `report.json` for overall completion and scores. For other plans, choose a node ID from `plan.json`. Look at the node's `status`, per-seed `rows` and `scoring` together. A completed evaluation can still contain unsuccessful attempts.

- **Playground** attempts restart automatically after `done` or `give_up`. Prefer these explicit judgments so completion claims and abandonments can be counted separately. Saved experience can pass to later tasks along the selected branch.
- **Exam** gives one attempt per seed. The policy must declare `done` and pass the final Check for autonomous success. The default exam seeds are 2234 and 2235.

If an evaluation was interrupted, resume it with its existing output directory. Resuming can also use paid model calls.

```bash
roborsibench resume --output "$trial/evaluation" --runtime-launcher "$launcher"
```

[Apache 2.0 license](LICENSE) · [Navigation attribution](core/navigation/LICENSE-RobotAgentBench.txt)

[NVlabs ASPIRE](https://github.com/NVlabs/ASPIRE) · [RAX](https://github.com/robot-agent-exploration/rax) · [RPent](https://github.com/RLinf/RPent) · [EmbodiedEvo](https://github.com/Einsia/EmbodiedEvo) · [Fast-RUA](https://github.com/roboterax/Fast-RUA) · [NOTICE](NOTICE) · [LICENSE-ASPIRE](LICENSE-ASPIRE.txt) · [LICENSE-RAX](LICENSE-RAX.txt) · [LICENSE-RPENT](LICENSE-RPENT.txt) · [LICENSE-FAST-RUA](LICENSE-FAST-RUA.txt)
