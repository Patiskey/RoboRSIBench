# RoboRSIBench

[English](../README.md) · 简体中文 · [使用文档](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/)

用超市、厨房、实验室三个场景的 30 个任务评测机器人策略。建议先选任务、预览执行计划，再用 GPU 检查场景能否加载，确认无误后再使用模型预算。

**接入自己的策略** · [策略协议、提交与单任务测试](policy_zh.md)，含无需模型的最小示例。

[评测协议](policy_zh.md#评测协议) · [批量启动](policy_zh.md#按协议批量启动)。Zero-shot 直接评测 30 个任务，Direct 对 30 个任务分别练习并在同一任务上评测，Transfer 按前置关系评测 15 个 B/C 目标。`roborsibench plan --protocol all` 可预览三个协议的全部计划。

## 1. 从 RoboEvolve 开始

按照 [RoboEvolve 安装教程](https://github.com/Scalelab-Evolve/RoboEvolve/blob/main/docs/README_zh.md)准备 Python 3.12、Isaac Sim、Isaac Lab、渲染器和[场景资产](https://www.modelscope.cn/datasets/byml2024/RoboRSIBenchAssets)。评测实验室任务前，请完成其中的物理引擎配置。

下面的命令都在 **RoboEvolve 主仓根目录**的同一个 Bash 终端执行。主仓通过子模块固定配套的评测版本。如果你先单独下载了评测仓，请切换到主仓，使用下列命令安装配套版本。

```bash
git submodule update --init -- plugin/RoboRSIBench
python -m pip install -e '.[benchmark,datasets-hdf5]' -e ./plugin/RoboRSIBench
roborsibench --help
```

[Policy Library](policy-library/README.md) 收录各策略的接入、上游出处与适配记录：[ASPIRE](policy-library/aspire_zh.md)、[RAX](policy-library/rax_zh.md)、[RPent](policy-library/rpent_zh.md)、[EmbodiedEvo](policy-library/embodiedevo_zh.md) 与 [Fast-RUA](policy-library/fast_rua_zh.md)。运行前请先初始化对应策略锁定的上游子模块，并按需启动本地推理服务。

## 2. 选择任务并预览计划

表格每列对应一个场景配置。以厨房为例，选择 `kitchen.yml` 和 `--target A1` 就会评测 `kitchen.A_place_ingredient`。直接使用仿真命令时，请填写完整的任务 ID。

| 代号 | [超市](../config/supermarket.yml) | [厨房](../config/kitchen.yml) | [实验室](../config/lab.yml) |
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

三个场景各自定义完整任务图。`--protocol transfer` 沿依赖图练习，Direct 和 Zero-shot 独立调度每题。可重复传入 `--target`。在 `nodes` 中核对顺序。

如果想了解策略会看到哪些指令，可以先在本地预览一份示例提示。

```bash
python "$bench/core/prompts/compose.py" "$bench/config/prompts/examples/kitchen.json"
```

## 3. 不调用模型，先预检仿真

从超市 A1 开始。下面的命令会启动 GPU 仿真，确认场景可加载，并保存可复用的计划。预检阶段不会测量策略的解题能力。

```bash
bench=plugin/RoboRSIBench
mkdir -p runs
trial=$(mktemp -d "$PWD/runs/bench.XXXXXX")
launcher="$PWD/script/launch/roboevolve-python.sh"
roborsibench preflight --config "$bench/config/supermarket.yml" --target A1 \
  --runtime-launcher "$launcher" --output "$trial/check"
cat "$trial/check/preflight.json"
```

确认每个节点都有 `"loaded": true`。若预检失败，请打开 `$trial/check/<节点名>/runtime.log`，检查资产路径、显存和仿真依赖。重试或更换目标时，请重新执行整个命令块，使用新目录。

## 4. 运行策略

**Codex 必须通过评测宿主调用。** 使用 Codex 的策略须通过 `model.call` 请求推理，或通过 `model.open` 和 `model.coding` 使用编程会话。直接从策略或外部服务启动 Codex、直连其上游接口，都会绕过宿主的 token 计量，评测器无法核算这部分消耗。

默认配置启用 LeRobot 录制。预检会跳过录制，所以在第一次实际评测前，请按[录制环境说明](policy_zh.md#录制环境与启动命令)安装独立依赖。

**调用模型可能产生费用。** 自带策略使用主机上已登录的 Codex CLI。请先检查模型权限和预算。默认策略沙箱需要 Linux Landlock 支持。请把凭据保存在策略目录之外。

在同一个终端中复用通过预检的计划。计划已经包含配置和目标，评测输出目录必须是新目录。

```bash
roborsibench run --from-preflight "$trial/check" \
  --runtime-launcher "$launcher" --output "$trial/evaluation"
```

自定义策略请使用 [Policy 接入与提交指南](policy_zh.md)中的 `--policy` 命令。更换任务后请重新预检。

## 5. 查看评测结果

```bash
roborsibench inspect "$trial/evaluation"
roborsibench inspect "$trial/evaluation" --node exam-A1-0
```

打开 `report.json` 查看整体完成情况与分数。使用其他计划时，可以从 `plan.json` 选取节点名。结合节点的 `status`、各个种子的 `rows` 和评分汇总 `scoring` 判断表现。即使评测正常结束，也可能有未成功的尝试。

- **练习阶段（Playground）** 建议用 `done` 声明完成，或用 `give_up` 声明放弃。两者都会自动重开场景。保存的经验可以沿当前分支传给后续任务。
- **考试阶段**每个种子只有一次尝试。策略需要主动声明 `done`，且最终状态通过 Check，才能计为自主成功。默认考试种子是 2234 和 2235。

如果评测中断，可用原输出目录恢复。恢复执行也可能产生模型费用。

```bash
roborsibench resume --output "$trial/evaluation" --runtime-launcher "$launcher"
```

[Apache 2.0 许可](../LICENSE) · [导航组件署名](../core/navigation/LICENSE-RobotAgentBench.txt)

[NVlabs ASPIRE](https://github.com/NVlabs/ASPIRE) · [RAX](https://github.com/robot-agent-exploration/rax) · [RPent](https://github.com/RLinf/RPent) · [EmbodiedEvo](https://github.com/Einsia/EmbodiedEvo) · [Fast-RUA](https://github.com/roboterax/Fast-RUA) · [NOTICE](../NOTICE) · [LICENSE-ASPIRE](../LICENSE-ASPIRE.txt) · [LICENSE-RAX](../LICENSE-RAX.txt) · [LICENSE-RPENT](../LICENSE-RPENT.txt) · [LICENSE-FAST-RUA](../LICENSE-FAST-RUA.txt)
