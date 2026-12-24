# RoboRSIBench 迭代协议与策略接入指南

[English](policy.md) · [任务表](README_zh.md) · [评测协议](#评测协议) · [单任务测试](#单任务测试) · [接入 ASPIRE](#接入-aspire) · [评分规则](#评分规则) · [按协议批量启动](#按协议批量启动)

## 评测协议

评测协议决定每个考试任务的经验来源。练习（Playground）和盲考（Exam）是两个执行阶段。接口字段 `phase` 分别返回 `playground` 和 `exam`。三种协议采用相同的盲考成功条件。

| 协议 | 练习与考试的关系 | 考试输入版本 | 默认考试范围 |
| --- | --- | --- | --- |
| Zero-shot（`zero-shot`） | 跳过练习，直接执行盲考 | 初始策略版本 `baseline` | 三个场景的全部 30 个任务 |
| Direct（`direct`） | 每个任务从 `baseline` 独立练习，再对同一任务进行盲考 | 当前任务提交的练习版本 | 三个场景的全部 30 个任务 |
| Transfer（`transfer`） | 按场景任务图练习目标任务的前置任务，再对目标任务进行盲考 | 仅包含目标任务前置经验的版本 | 每个场景的 B1–B3 和 C1–C2，共 15 个任务 |

以超市 B1 为例，Zero-shot 直接考试，Direct 先练习 B1 再考 B1，Transfer 先练习 A1、A2 再考 B1。Direct 的练习种子和考试种子相互独立，各任务间不共享练习结果。Transfer 中，B 类任务可在完成自身盲考后作为 C 类任务的练习节点。该次练习仅用于后续任务，考试过程中产生的修改不参与继承。

**超市 B1 在三种协议下分别从哪个版本开始？**

```mermaid
flowchart TD
    A["初始策略版本"] --> Z["Zero-shot"]
    A --> D["Direct"]
    A --> T["Transfer"]
    Z --> Z1["使用初始版本"]
    D --> D1["练习 B1 并提交"]
    T --> T1["依次练 A1 和 A2<br/>每次提交工作区"]
    Z1 --> ZE["盲考 B1"]
    D1 --> DE["盲考 B1"]
    T1 --> TE["盲考 B1"]
    classDef exam fill:#e0f5ed,stroke:#489b82
    class ZE,DE,TE exam
```

## Transfer 前置关系

下表列出各目标的直接前置任务。调度器沿依赖关系递归展开全部祖先，并按输入版本组织练习。不同分支可能在不同输入版本上重复练习同一任务。

| 目标 | 超市 | 厨房 | 实验室 |
| --- | --- | --- | --- |
| B1 | A1、A2 | A2、A3、A4 | A1 |
| B2 | A3 | A4、A1 | A1、A2、A3 |
| B3 | A2、A3、A4、A5 | A2、A5 | A4、A5 |
| C1 | B1、B2 | B1、B2、B3 | B1、B2、B3 |
| C2 | B1、B3 | B1、B3 | B2、B3 |

默认每个目标有两个考试种子。三种协议分别产生 60、60 和 30 次计划内盲考。比较协议间的成功率时，应使用相同的目标任务与种子集合，并单独报告练习预算。

## 对照执行计划

本页的 `--protocol` 命令适用于支持批量评测的插件版本。请先运行 `roborsibench plan --help`。如果没有 `--protocol` 选项，请使用[单场景配置](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/tasks/)。基础配置和三种协议的任务图可能不同。

```bash
for protocol in zero-shot direct transfer; do
  roborsibench plan --protocol "$protocol" --scene supermarket --target B1
done
```

[启动单个协议或一次运行全部协议](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/runs/)

## 组件架构与交互时序

## 组件职责与隔离边界

`roborsibench run` 启动一次评测。各组件的职责和作用范围如下。

| 组件 | 作用范围 | 职责 |
| --- | --- | --- |
| 评测服务端（Exam Server） | 整次评测 | 调度任务节点、推进仿真、管理预算与经验版本、执行 Check 并汇总结果 |
| 评测客户端（Exam Client） | 一个练习会话或一个考试种子 | 建立通信通道、启用沙盒、加载 `agent.py` 或 `policy.py` 并运行策略 |
| 策略（Policy） | 当前客户端进程 | 通过 `self.api` 访问授权接口，执行决策循环并提交结果 |
| 外部模型服务 | 由操作者独立管理 | 加载模型权重，接收策略发出的推理请求并返回结果 |

**进程与沙盒边界**

```mermaid
flowchart TB
    S["Exam Server<br/>调度 · 仿真 · 评分 · 版本"]
    G["宿主 Codex 网关<br/>model.call · model.coding"]
    subgraph C["Exam Client · 策略沙盒"]
        API["PolicyClient · self.api"]
        P["agent.py / policy.py · Policy"]
        K["Codebase<br/>Policy · ports.json"]
        W["Workspace<br/>可写经验 · 只读题面"]
        API <--> P
        K --> P
        P <--> W
    end
    S <-->|观测 · 动作 · 回执 · 声明| API
    S -->|Codex 请求与 token 计量| G
    U["操作者"] -->|手动启动和停止| T["外部 SAM 服务<br/>独立 Python · CPU 或 GPU"]
    F["策略源目录<br/>ports.json"] -.->|启动时读取| T
    F -.->|随策略快照复制| K
    P <-->|HTTP 请求与响应| T
```

**使用 Codex 时必须通过评测宿主发起请求。** 绕过宿主的调用无法计入 Codex token 消耗。

**沙盒边界。** [客户端启动器](https://github.com/Scalelab-Evolve/RoboRSIBench/blob/main/policy/runner.py)在连接评测服务端后启用 Landlock 和 seccomp。策略入口的模块导入、顶层代码和策略执行均受沙盒限制。内置 `model.coding` 会话由宿主在独立环境中运行。

**端口配置。** 图中虚线表示 `ports.json` 的两条读取路径。操作者在评测前手动启动外部服务。服务读取策略源目录中的配置，策略读取同一文件在本次评测中的只读快照。

## 客户端生命周期

**客户端与服务端的调用时序**

```mermaid
sequenceDiagram
    participant S as Exam Server
    participant C as Exam Client
    participant P as Policy
    S->>S: 从任务图选节点，准备场景和输入版本
    S->>C: 启动 runner，指定目录
    C->>S: 连接请求与回执通道
    C->>C: 启用沙盒
    C->>P: 导入策略入口，创建 Policy
    P->>S: 自动握手
    S-->>P: 当前阶段、观测权限
    loop 直至决定重试或交卷
        P->>S: 读取题面与观测
        S-->>P: 状态、图像、剩余步数
        P->>P: 推理并复核证据
        P->>S: 需要时发送动作
        S-->>P: 动作回执
    end
    alt Playground
        opt 继续练习
            P->>S: done / give_up / reset
            S-->>P: 结算进度，重置场景，回到观测
        end
        P->>S: 保存经验并提交 finish
        S->>S: 冻结工作区版本
    else Exam
        P->>S: 声明 done 或 give_up
        S->>S: 按声明与 Check 计分
    end
    S->>C: 回收进程，归档记录
```

练习结束一次尝试后，原进程可继续读取新场景。动作耗尽步数时，策略根据错误回执[完成提交](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/submission/)。

[追踪工作区版本](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/inheritance/) · [了解独立服务的生命周期](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/services/)

## 评测生命周期

## 接入顺序

| 步骤 | 需要确认的结果 |
| --- | --- |
| [生命周期](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/architecture/) | 明确练习节点和独立盲考种子的边界 |
| [配置文件](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/observation-config/) | 选择任务与预算，确定观测权限和默认取帧内容 |
| [工作区运行初始化](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/workspace/) | 从只读代码启动，加载继承文件与[平台提示词](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/prompts/) |
| [启动第三方服务](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/services/) | 需要时启动服务并做健康检查，再运行策略 |
| [运行时访问键](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/observations/) | 按授权读取同帧数据，调用[动作接口](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/actions/)并核对回执 |
| [重置与提交](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/submission/) | 练习保存经验并交卷，盲考逐种子声明 |

首次运行可先用[无模型示例](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)验证环境。自定义主循环见[可运行示例](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/interaction/)。查签名、参数类型和返回值请用 [API Reference](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/client/)。

## 一次策略运行

每个练习节点或盲考种子启动一个策略实例。运行器完成握手，随后调用一次 `interact()`。策略在这个协程中控制循环，可以连续读取不同数据、请求模型、执行动作，再读取结果。调用次数由策略决定。只有动作消耗动作步数，推理与等待仍占用实际时间。

**从创建策略到结束本节点**

```mermaid
flowchart TD
    A["创建 Policy(api)"] --> H["自动 handshake()"]
    H --> I["进入 interact()"]
    I --> R["api.read 读取观测与预算"]
    R --> M["策略推理，可调用多个 API"]
    M --> D{"下一步"}
    D -->|再观察| R
    D -->|执行动作| X["api.action"]
    X -->|回执| R
    X -->|STEP_LIMIT| F["策略复核冻结帧"]
    D -->|结束尝试| T["api.done 或 api.give_up"]
    T -->|练习重试| R
    T -->|练习交卷| S["submit 保存经验并调用 api.finish"]
    T -->|盲考| E["种子结束"]
    F -->|练习| S
    F -->|盲考| T
```

## 从哪个类开始

- 继承 `BasePolicy`，实现 `interact()`。`self.api` 提供全部通信方法。需要继承经验时，在 `submit()` 中先写入工作区，再调用 `super().submit(...)`。
- 直接使用 `SimplePolicy` 可跑通 Codex 示例。它复用一个模型会话，逐轮读取观测，解析模型输出并调用动作接口。模型请求可能产生费用。

`interact()` 返回后运行器关闭连接。策略应在返回前完成[本阶段的提交](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/submission/)。服务断开会中断请求，由运行器报告错误。

使用 [ASPIRE](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/aspire/) 时，请先检出固定版本，再配置 SAM3 和 Contact-GraspNet 的共享端口。

## 运行首个策略

**Codex 必须通过评测宿主调用。** 使用 Codex 的策略须通过 `model.call` 请求推理，或通过 `model.open` 和 `model.coding` 使用编程会话。直接从策略或外部服务启动 Codex、直连其上游接口，都会绕过宿主的 token 计量，评测器无法核算这部分消耗。

## 运行环境

按照[安装指南](https://scalelab-evolve.github.io/docs/zh/docs/roboevolve/install/)配置仿真环境、评测插件和资产。所有命令均在 **RoboEvolve 主仓根目录**下的同一 Bash 会话中执行。最小示例使用 GPU 0 和默认 Linux Landlock 沙盒，无需模型凭据或 LeRobot。

## 策略目录

`--policy` 接收本地策略目录的路径。使用已有策略时，将 `policy_dir` 设为该目录的绝对路径，确认目录结构符合下列要求后执行[单任务测试](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)。自定义策略调用模型服务可能产生费用。

- 根目录的 `agent.py` 或 `policy.py` 必须导出继承 `BasePolicy` 的 `Policy` 类。随策略提交所需模块、配置和资源。
- 输出目录位于策略目录之外。提交内容应排除符号链接、缓存、密钥和历史运行文件。
- 服务端在评测启动时固定源码快照。修改策略源码后须新建运行。
- 命令行工具仅执行本地评测，不自动上传结果。交付策略时应附上启动命令、配置及依赖、代码和资产版本。

## 最小策略示例

下文统一使用 Playground（练习）和 Exam（盲考）。代码中的 `self.api.phase` 分别返回 `"playground"` 和 `"exam"`。

以下命令在 `runs/` 下创建策略目录并输出其路径。示例用于验证观测读取、动作执行和结果提交。预期结果为评测流程正常结束，任务未完成。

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

保持当前关节位置一个控制步，随后放弃尝试。练习在 `submit()` 中写入计数并交卷。盲考直接返回 `give_up()` 的结果。

## 单任务测试

**首次运行 A1 时，如何确认策略已接通？**

```mermaid
flowchart TD
    A["策略目录<br/>agent.py"] --> R["roborsibench run"]
    B["单种子配置<br/>policy-smoke.yml"] --> R
    R --> H["握手后读取关节位置"]
    H --> M["保持一个控制步<br/>再发 give_up"]
    M --> I["roborsibench inspect"]
    I --> V["运行结果<br/>completed · used = 1"]
    I --> S["任务结果<br/>success = false"]
```

**测试配置。** `runs/policy-smoke.yml` 继承超市任务配置，仅保留考试种子 `2234` 并关闭录制。以下命令会覆盖同名文件。若该路径已有自定义配置，请使用其他文件名并同步修改后续命令。

```bash
mkdir -p runs
cat > runs/policy-smoke.yml <<'YAML'
defaults: [../plugin/RoboRSIBench/config/supermarket.yml, _self_]
exam:
  seeds: [2234]

recording: {enabled: false}
YAML
```

**启动命令。** 超市任务 A1（`supermarket.A_get_drink`）无前置节点，可直接运行，无需单独预检。

```bash
roborsibench run --config runs/policy-smoke.yml --target A1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-a1"
```

每次新评测必须使用尚不存在的 `--output` 目录。切换终端后须重新设置 `policy_dir`。切换场景时，修改测试配置引用的场景 YAML，并从[任务表](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/tasks/)选取目标代号。服务端会自动展开前置节点。可通过 `roborsibench plan --config runs/policy-smoke.yml --target A1` 预览计划。

**结果检查**

```bash
roborsibench inspect runs/smoke-a1 --node exam-A1-0
```

`runs/smoke-a1/report.json` 中的 `nodes["exam-A1-0"]` 记录节点状态，`rows[0]` 记录首个种子的结果。

| 字段 | 示例值 | 含义 |
| --- | --- | --- |
| 节点 `status` | `completed` | 评测流程正常结束 |
| `valid`、`used` | `true`、`1` | 本次结果有效，执行了一帧动作 |
| `reason`、`success` | `give_up`、`false` | 策略主动放弃，未完成任务，符合示例预期 |
| `score` | 可能大于零 | 表示任务进度。完成状态由 `success` 标识 |

[扩展为自定义交互循环](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/interaction/) · [验证练习结果是否继承](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/inheritance/)

## 配置文件与观测权限

## 完整默认配置

以超市为例，以下是合并场景和策略默认值后的单文件配置。可保存为主仓的 `runs/supermarket-defaults.yml`。带 `#` 的行是可选写法，默认省略。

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

## 逐项说明

### 环境与配置继承

`environment.runtime.runtime_manager.device_capacity` 是运行时管理器的单设备容量，默认为 1。场景的控制频率、传感器和物理设置由注册任务提供。上例已经展开配置。编写短配置时，`defaults` 按顺序引入基础文件，`_self_` 指定当前文件的合并位置。

### 阶段与公共参数

| 配置项 | 作用 |
| --- | --- |
| `playground.steps_limit` | 每个练习节点的动作步数，多次尝试共用。 |
| `playground.coding_timeout_s` | 6000 步练习的交互式编程请求时限，单位秒，范围 1 到 28800。 |
| `exam.steps_limit` | 每个盲考种子独立的动作步数。 |
| `finalize_seconds` | 动作耗尽后的收尾秒数。盲考还受剩余实际时间限制。 |
| `wall_seconds` | 两个阶段的实际用时上限。null 表示不另设上限。盲考同时设置阶段时限时取较小值。 |
| `exam.wall_seconds` | 每个盲考种子的实际用时上限，含推理与等待。 |
| `tick_hz` | 后端未提供控制频率时的调度频率。默认跟随运行时。 |
| `playground.seeds` | 练习可用的非负整数种子，列表内不重复。 |
| `exam.seeds` | 盲考逐个计分的种子，彼此不同且与练习池互斥。 |
| `playground.only` | 只生成练习节点。 |
| `exam.separate_seeds` | 每个盲考种子独立启动 Runtime。内置协议开启此项。 |
| `tools` | 公开操作的候选列表，宿主按阶段与任务能力筛选。 |
| `model_env` | 允许传入策略进程的模型环境变量名列表。只填名称。 |
| `gpus` | 可用 GPU 编号或 UUID，不能重复。 |
| `runtimes_per_gpu` | 每张卡的并发 Runtime 上限。 |
| `gpu_runtime_slots` | 按 GPU 单独限制并发数，不能超过统一上限。 |
| `gpu_reserve_mib` | 每张卡预留的显存，单位 MiB。 |
| `planner_preflight` | 预检时同时检查规划器。 |
| `fail_fast` | 在支持快速失败的预检和调度路径上遇错提前停止。 |
| `full_trace` | 保存详细工具参数、回执与图像，增加磁盘用量。 |
| `recording.enabled` | 启用评测录像。 |
| `recording.live_preview` | 开启录像实时预览。 |
| `recording.every_n_steps` | 录像采样间隔，原生 Runtime 使用场景持久化预设的间隔。 |
| `recording.python` | 可选的 LeRobot 解释器路径。省略时自动查找。 |
| `experience_only` | 只传递经验，默认经验目录为 skills 和 lessons。 |
| `workspace_experience` | 将工作区作为经验来源。需要 experience_only，且与 compose_experience 互斥。 |
| `compose_experience` | 合并多条练习分支的经验，需要 experience_only。 |
| `playground.roots_first` | 先调度根任务练习。 |
| `playground.root_checkpoints` | 根任务代号到已有练习节点绝对路径的映射。 |
| `playground.sequences` | 仅练习模式的串行继承序列，填不重复的根任务列表组。 |
| `playground.order` | 合并经验时指定根任务的练习顺序。 |
| `playground.before_exams` | 合并经验时指定考试前须完成练习的根任务。 |

### 策略与权限 `policy`

| 配置项 | 作用 |
| --- | --- |
| `path` | 包含 `agent.py` 或 `policy.py` 的策略目录，相对声明它的 YAML 解析。命令行 --policy 优先。 |
| `params` | 提供给策略的自定义参数字典。 |
| `cuda` | 允许沙盒内的策略进程访问分配的 GPU。仿真设备由 gpus 选择。 |
| `read_paths` | 沙盒额外只读路径列表。 |
| `read_path_envs` | 提供只读路径的非敏感环境变量名称列表。 |
| `observation.fields` | 机器人字段白名单。省略时保留任务公开字段，空列表表示全部关闭。 |
| `observation.sensors` | 传感器名称或模式到通道列表的映射。默认允许相机 RGB、深度和标定、扫码器读数和导航地图。 |

### 机器人字段

| `policy.observation.fields` | 运行时读取的内容 |
| --- | --- |
| `description` | `view/description` 返回关节名与顺序、单位、控制周期、分组、动作类型和速度限制等本体说明。任务题面通过 `exam/instruction` 读取。 |
| `qpos`、`qvel` | `robot/<robot>/qpos`、`robot/<robot>/qvel` 是实测关节位置和速度。 |
| `target_qpos` | `robot/<robot>/target_qpos` 是当前执行器位置目标，与 `qpos` 顺序和维度相同。运动中实测位置可能滞后。 |
| `arms`、`chassis` | `view/arms`、`view/chassis` 返回机械臂与底盘状态。 |
| `kinematics` | `view/kinematics` 提供 `kinematics_available` 和按臂名索引的 `models`。用 `await self.read_kinematics(arm)` 取单臂模型。`api.robot.plan_ee` 还要求 `qpos` 与 `arms`。 |

`SimplePolicy` 通过 `api.read(keys)` 选择每轮输入。`policy.rollout_observation` 仅供采用 `ObservationPolicy` 的策略设置默认选项。

### 任务图 `tasks`

`A1` 等代号对应命令行的 `--target`。`id` 是场景内的注册名，`parents` 是前置任务代号列表。空列表表示根任务。切换场景时使用对应的[任务表](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/tasks/)。

### 拼接模板 `prompt_template`

从主仓根目录解析的模板路径。宿主根据当前任务与阶段填充内容。参见[模板示例、变量与工作区引用](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/prompts/)。

用 `roborsibench plan --config runs/supermarket-defaults.yml --target A1` 检查任务图。实际评测的 `--runtime-launcher` 和 `--output` 见[单任务教程](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)。

## 从授权到取帧

任务先公布可读数据。服务端根据 YAML 中的 `policy.observation` 筛选机器人字段和传感器键，握手时将结果交给 Policy。每次取帧只能在授权范围内选择。增加配置项无法公开任务隐藏的状态。

**哪些数据能读，哪些数据会在这一帧返回？**

```mermaid
flowchart TD
    A["任务公开的字段和传感器"] --> B["按配置筛选<br/>policy.observation"]
    B --> G["api.policy_available_keys"]
    M["当前阶段的 exam/* 键"] --> G
    G --> C{"请求的键<br/>全部可读？"}
    D["api.read(keys)"] --> C
    C -->|是| R["返回同一帧的数据"]
    C -->|否| X["整批拒绝<br/>PERMISSION_DENIED"]
    style R fill:#e0f5ed,stroke:#489b82
    style X fill:#fff1df,stroke:#c58a45
```

| 需要决定的内容 | 在哪里配置或查看 |
| --- | --- |
| 允许哪些机器人字段、传感器数据 | `policy.observation.fields` 和 `policy.observation.sensors` |
| 每轮请求哪些键 | `api.read(keys)` |
| 相机支持哪些通道 | 查看 `api.policy_available_keys` 中的 `sensor/<name>/…` 和 `view/camera/<name>` |
| 哪些完整路径可以传给 `read` | `self.api.policy_available_keys`，包括任务读数和 `exam/*` |
| 本次需要哪些视角或额外数据 | `(await self.api.read(...)).result` |

## 为超市 A1 编写配置

先完成[安装](https://scalelab-evolve.github.io/docs/zh/docs/roboevolve/install/)和[评测预检](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/install/)。在主仓根目录的同一 Bash 会话中执行。示例写入 `runs/observe-a1.yml`，保留机器人描述、当前关节位置和头部相机 RGB。`plan` 只检查计划，实际授权需要启动任务后查看。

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

重新声明 `policy.observation` 会整体替换继承的权限。仅写 `fields` 而省略 `sensors` 会关闭传感器访问。

## 用无模型策略核对授权

配置完成后，运行[无模型验证示例](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/verify-grants/)，检查实际授权键、关节位置和 RGB 图像的形状。

## 编写允许键规则

任务用 `policy_available_entity` 声明公开实体。评测配置用 `policy.observation` 选择键。启动器按请求为授权相机启用深度，最终授权只包含实际可读的键。头部和腕部相机都可请求 `[rgb, depth, calibration]`。用一次 `api.read` 读取同帧深度和 `view/camera/<name>`。手臂运动后需更新腕部相机外参。

- `fields` 可选 `description`、`qpos`、`target_qpos`、`qvel`、`arms`、`chassis` 和 `kinematics`。省略时保留任务公开的机器人字段。`fields: []` 清空这组字段。
- `actors` 按物体名称配置精确键，例如 `actors: {cup: [pose]}`。只有任务显式开放 `actor/cup` 时才可能读到 `actor/cup/pose`。默认关闭全部物体读数。
- `sensors` 的左侧写传感器名称或区分大小写的模式，右侧写精确键名列表。只有名称允许使用 `*` 和 `?`。以星号开头的模式必须加引号。
- 同时命中多个模式时取并集。精确名称优先于所有模式。空列表可以单独关闭某个传感器。
- 相机可选 `rgb`、`depth` 和 `calibration`。标定权限对应 `intrinsic_matrices`、`pos_w` 和 `quat_w_world`，需任务本身提供。扫码器的 `result` 对应 `sensor/scanner/result`。

例如，要让 A5 使用扫码器并限制相机，请替换上例的 `policy.observation.sensors`。

```yaml
sensors:
  "*_camera": [rgb]
  head_camera: [rgb, depth, calibration]
  right_camera: []
  scanner: [result]
```

切换到超市 A5 并使用新的输出目录。`self.api.policy_available_keys` 返回额外的任务键。先确认路径存在，再在 `interact` 中随本帧一起请求。

```python
key = "sensor/scanner/result"
if key in self.api.policy_available_keys:
    data = (await self.api.read(["exam/frame", key])).result
    print(data[key])
```

## 默认读取与排错

`SimplePolicy` 读取已授权的 RGB 和传感器结果。可在代码中[按帧选择通道](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/observations/)。

| 现象 | 检查项 |
| --- | --- |
| 配置加载失败 | 核对 `policy.observation.sensors` 中的名称和通道。 |
| `PERMISSION_DENIED` | 核对最终授权，移除未授权字段。批量读取中有一个键越权就会拒绝整次请求。 |
| 相机已授权但没有图像 | 确认 `include` 包含 `images` 并选择了已授权的 RGB 或深度通道。仅选择标定参数不会返回像素。 |
| 缺少 `exam/frame` | 核实宿主和 SDK 均使用统一接口。`exam/seed` 和 `exam/generation` 只在练习可用 |

正式评测使用指定配置。上面的自定义配置用于本地接入验证。

自定义策略在 `interact()` 中用 [api.read](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-read/#apiread) 选择每次读取的完整路径。

## 移动底盘的导航地图

移动场景中，`policy.observation.sensors.navigation: [map]` 申请 `sensor/navigation/map`。还需启用 `navigation.map` 工具，授予底盘和导航头相机 RGB 权限，并确认场景支持建图。`navigation: []` 会同时关闭地图观测和地图工具。先检查握手返回的键，再请求地图。

## 实例：验证观测权限

先按[配置文件与观测权限](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/observation-config/)创建 `runs/observe-a1.yml`，在主仓根目录运行下方命令。

策略在 A1 盲考中读取一帧，打印权限和数组形状，再以 `give_up` 结束。它不会调用模型或驱动机器人。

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

`KEYS` 包含以下 A1 盲考路径，实际机器人名称以运行结果为准。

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

`TASK_KEYS []` 表示没有公开的 `/result` 读数。`QPOS` 和 `RGB` 的首维均为 1。

## 工作区运行初始化

## 初始化一个节点

在策略目录准备 `policy.py` 或 `agent.py`，两者均可独立导出 `Policy`。同时存在时使用 `agent.py`。从 `__file__` 找只读代码，从当前目录读写可继承的经验。把依赖授权的初始化放在握手之后，例如 `interact` 入口。练习重置时只刷新与场景相关的缓存。

宿主编程会话将工作区挂载到 `/workspace`。策略进程通过 `Path.cwd()` 定位工作区。提示词里的 `@<workspace>/prompts/embodiments.md` 指向当前目录下的 `prompts/embodiments.md`，可以用 `Path("prompts/embodiments.md").read_text()` 直接读取。模型编程会话通过只读的 `/code` 访问策略源码，路径由 `ROBORSIBENCH_CODE_DIR` 提供。重置后重新读取当前任务文档。

**启动时读取哪些文件，重置后重新读取哪些？**

```mermaid
flowchart TD
    A["运行器启动节点"] --> C["只读源码快照<br/>code/agent.py | policy.py"]
    A --> W["输入版本或空目录<br/>workspace/"]
    C --> P["创建策略并握手"]
    W --> I
    I --> M["读取经验文件"]
    P --> I["进入 interact()"]
    I --> L["读取题面和资源"]
    M --> D["根据经验与现场决策"]
    L --> D
    D -->|练习重试，保留经验| L
    D -->|练习提交| S["冻结可继承文件"]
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

此片段沿用`SimplePolicy` 的 Codex 循环。无需模型时使用[自定义循环](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/interaction/)。准备好后，用[首次运行命令](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)指定策略目录和配置。如依赖外部服务，先完成[服务健康检查](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/services/)。

**沙盒边界。** [客户端启动器](https://github.com/Scalelab-Evolve/RoboRSIBench/blob/main/policy/runner.py)在连接评测服务端后启用 Landlock 和 seccomp。入口文件的模块导入、顶层代码和策略执行均受沙盒限制。内置 `model.coding` 会话由宿主在独立环境中运行。

策略进程的当前目录 `Path.cwd()` 指向可写工作区。提示词中的 `@<workspace>/` 表示相对于该目录的路径。宿主分配实际路径，逻辑目录结构如下。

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

| 位置 | 用途与访问权限 | 保留范围 |
| --- | --- | --- |
| `Path(__file__).resolve().parent` | 只读。存放随策略提交的模块、参数和资源 | 在同一次运行及其恢复过程中保持不变 |
| `Path("prompts")`、`Path("resources")` | 宿主提供的只读题面和资源。每次重置后重新读取 | 随当前任务更新，排除在经验版本之外 |
| `Path("playground-count.txt")` 等工作区文件 | 可读写。存放笔记、技能脚本和参数 | 练习重试时保留，交卷后沿 `source` 指定的路径传递 |
| 进程内变量、临时目录 | 暂存图像、计划和缓存 | 仅供当前进程使用，不用于跨节点传递经验 |

**经验持久化。** [单任务教程](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)的 `submit()` 将计数写入工作区。后续节点可在首次决策前检查文件是否存在，并通过 `Path("playground-count.txt").read_text()` 读取计数。技能参数、适用条件和验证结果也可采用相同方式保存。重要更新应在产生后及时写入，避免进程中断导致数据丢失。

**数据访问范围。** 策略仅可使用当前任务材料、获准观测和允许继承的经验。禁止访问隐藏位姿、判分实现、专家轨迹和其他运行的记录。

[检查工作区继承结果](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/inheritance/)

## 平台提示词与模型输入

以下示例中的 `api` 指 `Policy` 实例的 [`self.api`](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/client/)。

## 配置拼接模板

把以下评测配置保存为主仓的 `runs/my-lab.yml`。`defaults` 从该配置所在目录寻找基础文件。顶层 `prompt_template` 和模板内的阶段文件路径都从主仓根目录解析，与启动目录无关。文件须为仓库内可读的非空 UTF-8 文件，绝对路径和越界链接会被拒绝。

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

## 填充规则

宿主在加载配置时读取模板和阶段文件，将正文保存在运行计划中。启动和每次 Playground 重置时，宿主按当前尝试生成五份文档，再替换 `system` 与 `task` 中的占位符。这两个字段都必须是非空字符串。

| 模板变量 | 填入的内容 |
| --- | --- |
| `{protocol}` | 当前 `protocol.md` 全文，如配置了该阶段的角色文件，再空一行拼接角色正文 |
| `{instruction}` | 当前 `instruction.md`，含题面和公开资源引用 |
| `{environments}`、`{embodiments}`、`{sensors}` | 对应同名 Markdown 文件全文 |
| `{task_name}`、`{phase}` | 任务代号，如 `A1`，以及 `playground` 或 `exam` |
| `{max_steps}`、`{finalize_seconds}` | 当前阶段的 `steps_limit` 与全局收尾秒数 |

主模板只替换一遍，题面中的花括号会原样保留。模板内要输出字面花括号，用 `{{` 和 `}}`，例如 `{{"tool":"done"}}`。未知变量会在加载时报错。可选的 `phase_instructions` 按阶段独立选择 Markdown。角色正文只替换 `{task_name}`、`{max_steps}` 和 `{task_instruction}`，最后一项填成 `See @<workspace>/prompts/instruction.md`。其余代码和 JSON 无需转义。

`(await api.read("exam/prompts")).result` 返回拼接后的 `system`、`task`、`protocol`、`task_name` 和 `task_includes_instruction`。上例的 `system` 已含协议，`task_includes_instruction` 为真时 `task` 已含完整题面。单独读取题面用 `exam/instruction`。Playground 还提供 `finalize`，合并经验时可有 `experience_dirs`。

## 工作区引用与参考图

- `@<workspace>/prompts/instruction.md` 是告诉模型去哪里读文件的文本标记。它不会自动展开正文或附带图片。在策略工作目录可用 `Path("prompts/instruction.md")` 读取题面。
- `prompts/task.json` 保存 `instruction`、`resources`、`image_paths`、`generation` 和可选的 `scene`。`resources` 列出文件或目录的相对路径，如 `resources/item.png`。平台在题面文档中把已提到的相对路径、`./resources/…` 和带工作区前缀的路径统一写成 `<workspace>/resources/…`，未提到的文件列在 `Public references`。
- `image_paths` 逐张列出参考图路径，按附件顺序排列。策略可直接用 `Path(name).read_bytes()` 读取原图。使用 `api.model.coding` 时，每个句柄在新尝试的首次成功交互中会自动在调用方图片之后附上参考图。使用 `api.model.call` 时按需自行传图。
- `prompts/` 与 `resources/` 由宿主维护并只读。重置后重新读取，保存经验时只写工作区中自己的文件。

## 提示词文件与任务约束

宿主根据场景、机器人、传感器和评测阶段渲染[平台模板](https://github.com/Scalelab-Evolve/RoboRSIBench/tree/main/config/prompts/platform)，生成以下五份文件。预览命令使用示例配置，运行时以工作区内的文件为准。

```bash
python plugin/RoboRSIBench/core/prompts/compose.py plugin/RoboRSIBench/config/prompts/examples/supermarket.json
```

| 文件 | 内容 |
| --- | --- |
| `protocol.md` | 当前阶段、预算、证据使用范围和提交规则 |
| `environments.md` | 场景区域、设备和外观相似的物体 |
| `embodiments.md` | 机器人型号、关节顺序、单位、控制周期、坐标系和控制组维度 |
| `sensors.md` | 可用相机、传感器数据类型和获准读取的观测键 |
| `instruction.md` | 目标物、终止条件、全程约束和参考资源的相对路径 |

**超市 A1 的 `instruction.md` 节选**

> Take a bottle of HOPPERS ROCK IPA from the middle shelf of the freezer and hold it fully clear of the cabinet. Keep the bottle upright throughout and leave the other drinks upright on their shelves.

| 约束类型 | 判定依据 |
| --- | --- |
| 目标识别 | 指定商品名及所在货架层级 |
| 终止条件 | 瓶身完全离开冷柜，机器人仍持有目标瓶 |
| 全程约束 | 目标瓶始终直立，其他饮料在各自的货架上保持直立 |

全程约束需要过程证据。策略可在每轮观测后更新约束检查记录，供后续决策和最终复核使用。

## 模型输入构造

在 `interact()` 内按需收集平台文档、任务资料和现场观测。参考图和现场图分开标注，重置后重新读取。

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

## SimplePolicy 的决策提示词

[agent.py](https://github.com/Scalelab-Evolve/RoboRSIBench/blob/main/policy/base_policy/agent.py) 每轮读取 `exam/prompts` 中的 `system` 和 `task`。若 `task_includes_instruction` 为真，策略省去单独的 `exam/instruction`，避免重复发送题目。策略将当前观测、上一动作回执摘要或错误放入 JSON，图像作为附件传给同一个 Codex 会话。

模型每轮返回一个 `action` 或 `status`。动作执行后重新读取观测，冻结帧只接受 `done` 或 `give_up`。自定义策略可以在 `interact()` 中修改决策提示词，在 `submit()` 中保存经验。

## 启动第三方服务

**使用 Codex 时必须通过评测宿主发起请求。** 绕过宿主的调用无法计入 Codex token 消耗。 [查看模型调用与计量](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/models/)

额外的模型服务由操作者独立启动和停止。以 SAM 为例，启动脚本与策略共用策略目录中的 `ports.json`。操作者须在启动评测前完成端口配置、服务启动和健康检查。评测期间，策略直接向 SAM 发送推理请求。

**外部推理服务的启动与调用**

```mermaid
sequenceDiagram
    participant U as 操作者
    participant G as 外部 SAM 服务
    participant S as Exam Server
    participant P as Policy
    U->>U: 在 Policy 目录填写 ports.json
    U->>G: 手动启动脚本，传入 ports.json
    G->>G: 读取端口并加载权重
    U->>G: 检查服务就绪状态
    G-->>U: ready
    U->>S: 运行评测
    S->>P: 启动 Client，加载策略快照
    P->>P: 从源码目录读取 ports.json
    P->>G: 发送当前图像
    G-->>P: 推理结果
    P->>S: 执行动作或交卷
    S-->>U: 输出报告
    U->>G: 所有使用者结束后手动停止
```

| 组件 | 职责 |
| --- | --- |
| 操作者 | 在提交策略前配置端口，选择显卡、Python 环境和权重，启动脚本并检查服务，评测后回收进程 |
| 外部服务 | 按配置监听，独立持有模型与 CUDA 上下文，处理推理请求。跨种子只复用权重，不传递上个种子的观测或计划 |
| Policy | 用 `Path(__file__).with_name("ports.json")` 读取端口配置，按服务协议发送请求、处理超时并记录模型用量 |
| Exam Server | 启动和回收 Client，执行仿真、计量和评分。不会为策略启动、重启或关闭外部服务 |

`policy.cuda` 仅控制策略进程的直接 GPU 访问权限。外部服务使用的设备由服务启动脚本指定，因此即使 SAM 使用 GPU，策略仍可配置 `policy.cuda: false`。外部推理使用独立的 HTTP 接口，`model.open` 和 `model.coding` 用于内置编程会话。完整操作步骤见[外部模型服务配置与启动](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/service-setup/)。

## 端口变更与恢复

同一轮评测应保持 `ports.json` 不变。变更端口后，重启服务并从新输出目录启动评测。恢复旧评测时，服务仍需监听旧快照中的端口。

下一步先运行 [SAM 双终端示例](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/service-setup/) 或直接[检查运行时访问键](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/observations/)。每次外部推理请求用 [api.model.request](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-model/#apimodelrequest) 记录。

使用 [ASPIRE](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/aspire/) 时，请先检出固定版本，再配置 SAM3 和 Contact-GraspNet 的共享端口。

## 接入 ASPIRE

ASPIRE 是随 RoboRSIBench 提供的可选策略。它将一次尝试拆成多个程序片段，执行后根据观测和错误修正程序。在 Playground 阶段，协调会话审阅执行证据，整理可复用的技能。Exam 从指定的冻结版本开始，每个种子独立执行。

运行策略会使用 Codex，可能产生费用。必须由宿主端通过 `api.model.open` 和 `api.model.coding` 发起会话，确保 token 进入评测账单。只看调度时使用 `plan`。

## 检查版本与入口

完成[安装与预检](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/install/)后，从 RoboEvolve 根目录运行。仅初始化适配器引用的 ASPIRE 子模块。服务依赖由后面的脚本单独准备。

```bash
bench=plugin/RoboRSIBench
git submodule update --init -- "$bench"
git -C "$bench" submodule update --init -- policy/aspire/upstream
git -C "$bench/policy/aspire/upstream" rev-parse HEAD
python -m pip install -e "./$bench[aspire]"
roborsibench plan --protocol direct --scene supermarket --target A1
```

核对输出中的上游提交为 [fa00f0e](https://github.com/NVlabs/ASPIRE/tree/fa00f0ef2bc1d91d594b9aa502c22133c9f538f7)。`policy/aspire/policy.py` 导出 `Policy(BasePolicy)`。将目录传给 `--policy`，保留 `upstream`、`aspire_runtime`、`prompts` 和 `ports.json`。工作区、模型权重和服务环境均放在策略目录之外。

## 手动启动推理服务

服务和客户端读取同一份 `policy/aspire/ports.json`。默认 `sam3` 使用 8114，`contact_graspnet` 使用 8115。若端口被占用，在启动服务和创建评测快照前同时确认两个值可用且互不相同。评测服务端不会启动这些进程。

在已安装 GPU 依赖的 Python 3.12 环境中运行 `bootstrap.sh`。默认复用当前环境中的 CUDA、PyTorch、TorchVision、Open3D、NumPy、SciPy、OpenCV 和 FastAPI。脚本在 `.cache/aspire` 准备服务副本及依赖。若指定 `ASPIRE_HOME`，所有终端需使用同一个绝对路径。独立安装上游锁定环境时使用 `bootstrap.sh --frozen`，并在每个服务终端设置 `ASPIRE_FROZEN=1`。

```bash
bash plugin/RoboRSIBench/policy/aspire/services/bootstrap.sh
```

替换下方的权重路径，使用已获访问权限的 SAM3 权重。分别在两个前台终端执行启动命令。第三个终端执行检查命令。检查将请求真实分割与抓取推理，需要 GPU。验证返回的掩码和抓取候选，然后保持服务运行。

```bash
bash plugin/RoboRSIBench/policy/aspire/services/start.sh sam3 --gpu 0 --checkpoint /path/to/sam3.pt
```

```bash
bash plugin/RoboRSIBench/policy/aspire/services/start.sh contact_graspnet --gpu 0
```

```bash
python plugin/RoboRSIBench/policy/aspire/services/check.py --source "${ASPIRE_HOME:-.cache/aspire}/source"
```

## 从单题到迁移

准备好[录制环境](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/runs/)和宿主模型后，选择新的输出路径。以下命令对超市 A1 进行独立练习和盲考。切换到 Transfer B1 前先查看计划，确认依赖 A1 和 A2。使用新目录重新启动对应的协议。

```bash
roborsibench run --protocol direct --scene supermarket --target A1 \
  --policy plugin/RoboRSIBench/policy/aspire \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/aspire-a1"
roborsibench inspect "$PWD/runs/aspire-a1/direct/supermarket"
roborsibench plan --protocol transfer --scene supermarket --target B1
```

## 核对一次运行

- **输入与权限**　入口完成握手后读取 `api.policy_available_keys`。五份任务文档位于 `prompts/`，任务说明图位于 `resources/`。`/code/prompts/` 存放协调与执行会话的只读角色指令。不同场景的本体和传感器以本次授权为准。
- **规划与执行**　适配器通过 `api.robot.plan_ee` 和 `api.robot.plan_motion` 请求规划。规划只检查静态环境。轨迹和底盘指令需要另行调用 `api.action`，随后核对动作回执和最新观测。
- **经验与交卷**　检查 `plan.json` 中的来源和依赖、练习提交的技能目录及下游实际读取记录。仅有文件继承不能证明策略使用了技能。盲考仍需声明 `done` 并满足最终 Check。
- **计量**　检查场景输出目录下的 `model-usage.json`。宿主调用进入 `by_source.gateway`。外部推理通过 `api.model.request` 记录各次尝试，进入 `by_source.policy`。不要对网关调用重复申报。详见[计量接口](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-model/)。

服务故障时先检查端口、权重和依赖。修改端口后重启服务并新建评测，以刷新只读快照。完成评测后，在两个服务终端分别按 Ctrl+C 退出。

## 运行时访问键

## 从授权到实测

握手后，`api.policy_available_keys` 列出所有可读路径，包括机器人、传感器、任务读数和 `exam/*` 元数据。通过 `(await api.read("exam/tools")).result` 查询可调用的工具。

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

## 元数据

| 路径 | 返回值 |
| --- | --- |
| `exam/phase` | `"playground"` 或 `"exam"` |
| `exam/frame` | `int`，控制帧号 |
| `exam/simulation_time_s` | `float`，仿真秒数 |
| `exam/instruction`, `exam/prompts` | 任务文本 `str` 和提示词 `dict` |
| `exam/tools` | `list[str]`，随阶段变化 |
| `exam/step_budget` | `dict`，整型 `limit`、`used`、`remaining` |
| `exam/seed`, `exam/generation` | 仅练习，种子和尝试编号均为 `int` |

## 原生数据与派生视图

以下是常见路径。将占位符替换为当前名称，先确认授权。原生数组第一维为环境，当前策略只拿到一行。

| 路径 | 内容 |
| --- | --- |
| `robot/<robot>/qpos`, `qvel`, `target_qpos` | 关节位置、速度和位置目标，形状 `[1,D]` |
| `robot/<robot>/link/<link>/pose`, `robot/<robot>/chassis/pose` | 授权时可读取连杆和底盘的原生位姿。实际连杆名称以当前授权列表为准 |
| `view/description` | 关节名、动作组和控制周期。机器人原生描述见 `robot/<robot>/embodiment` |
| `view/arms`, `view/chassis`, `view/kinematics` | 已授权的机械臂、底盘和运动学视图，返回字典 |
| `sensor/<name>/rgb`, `sensor/<name>/depth` | RGB 为 `uint8 [1,H,W,3]`，深度按传感器形状返回。RGBD 同帧请求这两个键 |
| `view/camera/<name>` | 相机标定视图。原生标定键包括 `intrinsic_matrices`、`pos_w`、`quat_w_world` |
| `sensor/scanner/result` | 扫码任务公开的读数。用 `self.api.policy_available_keys` 发现其他任务键 |

## 使用原始附件

**先读同帧数据，再用引用获取该帧的附件**

```mermaid
sequenceDiagram
    participant P as Policy
    participant H as 评测宿主
    P->>H: read(keys, capture_ref=True)
    H->>H: 整批校验并固定字段
    H-->>P: 同帧数据与 ref
    Note over P,H: 仿真可以继续推进
    P->>H: read(keys, ref=ref, encoded=True)
    H-->>P: packet, blobs
    P->>P: 按每项的 index 取附件
```

```python
response = await api.read(keys, ref=ref, encoded=True)
packet, blobs = response.result, response.attachments
for key, item in packet["items"].items():
    if "index" in item:
        payload = blobs[item["index"]]
        print(key, item["format"], len(payload))
```

同一批请求对应同一帧。两次独立读取之间仿真可以推进。复用引用时只请求已固定字段。重置后重新读取工作区文件与新帧。详见 [read 的返回形式](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-read/#apiread)。

## 模型调用与计量

**Codex 必须通过评测宿主调用。** 使用 Codex 的策略须通过 `model.call` 请求推理，或通过 `model.open` 和 `model.coding` 使用编程会话。直接从策略或外部服务启动 Codex、直连其上游接口，都会绕过宿主的 token 计量，评测器无法核算这部分消耗。

**模型请求由谁发送、由谁计量？**

```mermaid
flowchart TD
    A{"调用哪类服务？"}
    A -->|宿主网关| H["model.call<br/>model.responses<br/>model.open + model.coding"]
    H --> G["宿主发送并计量"]
    A -->|外部服务| B["model.request 创建对象<br/>每次发送进入 request.attempt"]
    B --> R["策略调用外部服务"]
    R --> F["退出时上报结果"]
    G --> I["by_source.gateway"]
    F --> J["by_source.policy"]
    I --> U["model-usage.json"]
    J --> U
    style U fill:#e0f5ed,stroke:#489b82
```

无模型策略无需调用 Codex。SAM 等独立推理服务仍由操作者启动，策略通过 `request.attempt()` 记录请求。策略自行上报的用量不能替代宿主对 Codex 的计量。

以下示例中的 `api` 指 `Policy` 实例的 [`self.api`](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/client/)。

**模型调用可能产生费用。** `SimplePolicy` 通过宿主调用 Codex。无需模型时，可自行实现 `BasePolicy.interact()`。

| 用途 | 接口与行为 |
| --- | --- |
| 宿主推理 | `(await api.model.call(text="Review the image", images=images)).result` |
| 编程会话 | `handle = (await api.model.open(role="policy", agent="codex")).result` 对应 `model.open`。用 `await api.model.coding(handle=handle, prompt=prompt, images=())` 继续会话，对应 `model.coding`。需要宿主配置相应模型 |
| 外部模型服务 | 用 `request = api.model.request(role="vision", model="local-sam")` 创建对象。每次发送使用 `async with request.attempt() as report`。重试时复用对象，SDK 自动递增编号 |
| 记录程序和验证 | `await api.policy.record("program", details)` 或 `await api.policy.record("verification", details)` 调用 `policy.record`。这些事件供复盘使用，交卷与评分仍按[交卷与评分](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/submission/)执行 |

评测结束后，查看每组输出目录的 `model-usage.json`。`by_source.gateway` 汇总宿主网关计量，`by_source.policy` 汇总策略自行上报的请求。不要对宿主已计量的 Codex 请求重复调用 `request.attempt()`。

使用其他外部推理服务时，在退出计量上下文前填写 `report["provider_request_id"]` 和 `report["usage"]`，后者可包括 `input_tokens`、`output_tokens`。未知计数可以省略。不要在日志中写入密钥。

[独立部署自定义推理服务](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/services/)

[查阅模型方法的所有参数、返回值与计量示例](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-model/)

## 动作、回执与错误

## 先用一个控制步核对动作

在 `interact()` 中直接调用 `api.action`。下例保持关节位置一个控制步，回读执行终帧。

```python
api = self.api
key = f"robot/{api.robot_name}/qpos"
q = (await api.read(key)).result
receipt = (await api.action(qpos=q[0].tolist(), steps=1)).result
print(receipt["executed_steps"], receipt["budget_after"])
end = (await api.read(key, ref=receipt["observation_ref"])).result
```

## 控制机械臂和底盘

`qpos` 与 `groups` 二选一。用 `view/description` 核对关节顺序和动作组。需要一帧关节目标时用 [robot.plan_ee](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-action/#apirobotplan_ee)。需要考虑静态障碍时用 [robot.plan_motion](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-action/#apirobotplan_motion) 规划整段轨迹，先核对剩余步数，再将返回的 `groups` 交给 `api.action`。

**从控制目标到统一的动作入口**

```mermaid
flowchart TD
    Q["关节位置"] --> J["qpos"]
    E["末端位姿"] -->|先求解| K["api.robot.plan_ee"]
    E -->|原生末端组| G["groups"]
    K -->|求解成功| G
    E --> M["api.robot.plan_motion"]
    Q --> M
    M --> G
    B["底盘速度"] --> T["chassis / twist"]
    T --> G
    J --> A["api.action"]
    G --> A
    A --> R["核对已执行步数<br/>读取终帧引用"]
    style A fill:#e0f5ed,stroke:#489b82
```

移动底盘每帧只允许直行或原地转向。先查限速，显式停车，停车后重新读图。速度目标可能在推理和读图期间持续生效。

```python
if "navigation.map" in (await api.read("exam/tools")).result:
    info = (await api.navigation.map()).result
    w = min(0.1, info["velocity_limits"]["angular_rad_s"])
    await api.action(groups={"chassis": {"action_type": "twist", "values": [0, w]}}, steps=2)
    await api.action(groups={"chassis": {"action_type": "twist", "values": [0, 0]}})
    response = await api.navigation.map()
    info, maps = response.result, response.attachments
```

[动作参数与回执](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-action/) · [请求状态和错误](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-runtime/)

## 动作回执字段

| 字段 | 含义 |
| --- | --- |
| `requested_steps`、`admitted_steps`、`executed_steps` | 请求步数、预算允许的步数和实际执行步数 |
| `budget_before`、`budget_after` | 执行前后的动作预算 |
| `start_frame`、`end_frame` | 动作开始帧和结束帧 |
| `observation_ref` | 动作结束时的观测引用，可用于回读该帧 |

动作默认使用 `capture_ref=True`，在结束帧保存已授权的观测。回执只带帧引用，使用 `(await api.read(keys, ref=receipt["observation_ref"])).result` 读取所需字段。若无需回读，传 `capture_ref=False` 可省去普通动作的采集与存储开销。预算耗尽时仍会保存复核帧。

## 工具错误处理

从 `plugin.RoboRSIBench.policy.base_policy` 导入 `ToolError`，根据 `exc.reply["code"]` 在 `interact()` 中处理异常。

如果动作已发出且回执通道仍可用，先查询原请求。查询不会再次执行动作。

**动作发出后没有收到确定结果怎么办？**

```mermaid
flowchart TD
    S["保留原 request_id"] --> Q["api.request.status"]
    Q -->|pending| P["稍后再查，避免重发"]
    P --> Q
    Q -->|completed| C["核对错误码<br/>和已执行步数"]
    Q -->|unknown / expired| U["无法确认是否执行"]
    C --> V["场景可读时<br/>重新观测后决策"]
    U --> V
    style U fill:#fff1df,stroke:#c58a45
```

| 错误码或状态 | 处理方式 |
| --- | --- |
| `PERMISSION_DENIED` | 对照当前阶段、授权键和相机，缩小请求范围 |
| `FRAME_EXPIRED` | 重新取帧并核对目标，放弃过期引用 |
| `STEP_LIMIT` | 核对已执行步数，根据冻结帧收尾 |
| `SCENE_READ_ONLY` | 场景已冻结，只复核证据并作声明 |
| 动作已发送但未收到确定结果 | 通过 `await api.request.status(exc.response.id)`（`request.status`）查询。结果不明时先观察现场，避免重复执行 |

## 实例：自定义交互循环

先按[单任务教程](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)创建 `runs/policy-smoke.yml`。以下命令在主仓根目录执行，另建策略目录，保留原来的最小示例。

`interact()` 可以连续使用多个 API。下例保持关节位置一个控制步，核对动作和终帧，再提交放弃声明。

**一次控制步的决策帧、执行回执与终帧**

```mermaid
sequenceDiagram
    participant P as Policy
    participant H as 评测宿主
    P->>H: read(keys, capture_ref=True)
    H-->>P: 决策帧与引用 ref
    P->>H: action(qpos, steps=1, …)
    H-->>P: 回执与终帧引用 observation_ref
    P->>H: request.status(response.id)
    H-->>P: 原请求的执行摘要
    P->>H: read(q, ref=observation_ref)
    H-->>P: 终帧的关节位置
```

## 创建策略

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

## 运行与检查

```bash
roborsibench run --config runs/policy-smoke.yml --target A1 \
  --policy "$loop_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/loop-a1"
roborsibench inspect runs/loop-a1 --node exam-A1-0
```

**仅运行练习阶段。** 将[单任务教程](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)的配置复制为 `runs/playground-a1.yml`。在顶层添加 `playground: {only: true}`。运行 A1 时将 `--config` 指向新文件，并指定新的 `--output` 目录。

**A1 返回值示例**

| 阶段 | 返回值 | 含义 |
| --- | --- | --- |
| 练习 | `{"generation":0,"seed":100,"score":10.0}` | 场景已重置。`generation` 标识刚结算的第 0 次尝试 |
| 盲考 | `{"submitted":true}` | 声明已接收。该次报告记录了 `score=10.0` 和 `success=false` |

进度分随场景变化，以上数值仅用于说明返回格式。

## 重置与提交

## 选择本次尝试和节点的结束方式

**结算时仿真如何推进**

```mermaid
sequenceDiagram
    participant P as Policy
    participant H as 评测宿主
    P->>H: done() 或 give_up()
    alt 正常运行
        H->>H: 推进约 1 秒控制帧，检查稳定性
    else 盲考步数耗尽后的复核
        H->>H: 使用冻结帧
    end
    alt 练习
        H->>H: 记录本次结果并重置
        H-->>P: 返回分数，可附 generation 与 seed
        opt 决定交卷
            P->>P: submit() 保存经验
            P->>H: finish(status, generation)
            H-->>P: submitted = true
        end
    else 盲考
        H-->>P: submitted = true，种子结束
    end
```

运行中的 `done()`、`give_up()` 和练习 `reset()` 都推进约 1 秒仿真检查稳定性。控制帧数为 `max(1, round(control_hz or 30))`，例如 15 Hz 对应 15 帧。这些帧不消耗动作步数。盲考步数耗尽后在冻结帧上复核，直接结算。

练习时，`done` 声明完成，`give_up` 声明放弃，`reset` 可直接重试。三者均保留工作区和剩余预算，返回时已重置。若继续尝试，重新读取题面、资源和现场。若交卷，使用刚结算的 `generation`。`submit()` 只负责节点收尾，最终发出 `finish()`，此时不再推进仿真。

盲考每个种子只有一次机会，直接调用 `done()` 或 `give_up()` 后返回。以下示例依据公开证据选择声明。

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

## 动作预算耗尽

`api.action` 耗尽步数时抛出 `ToolError`。在 `interact()` 中检查 `exc.reply`。部分动作可能已经执行，请先核对 `executed_steps`、`budget_after` 和 `observation_ref`。`remaining_seconds` 是生成回执时剩余的收尾秒数，传输和推理会消耗这段时间。

练习收尾期直接调用 `submit()`。盲考可读取冻结帧，在窗口内选择 `done()` 或 `give_up()`。下面的示例在证据不足时放弃。盲考实际用时到期会直接关闭种子。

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

[查看结算参数](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-submit/) · [自定义 submit](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/api-policy/#selfsubmit)

## 评分规则

有效盲考尝试的成功判定取决于策略声明和最终 Check 结果。考试回执仅确认声明已被接收，不包含分数。

| Policy 的决定 | 最终 Check | 本种子的结果 |
| --- | --- | --- |
| 提交 `done` | 通过 | 成功 |
| 提交 `done` | 未通过 | 失败，可能有部分进度分 |
| 提交 `give_up` 或到期未声明完成 | 即使通过 | 未获得自主成功 |

**练习计分。** 取所有已结算尝试和最终场景中的最高进度分。有效练习会话中，任一判定点通过 Check 即记为练习成功。

**盲考计分。** `report.json` 中的 `exam_scoring.success_rate` 等于成功种子数除以已计分种子数。若两个有效种子中有一个成功，成功率为 50%。无有效结果时该字段为 `null`。`exam_scoring.pending` 表示待计分的种子数。

## 验证经验继承

## 练习、盲考与经验继承

**练习（Playground）**

同一练习会话内的多次尝试共享动作预算。每次结算返回本次尝试的进度分。策略可据此调整方案并将经验保存到工作区。`finish` 结束会话，服务端冻结工作区版本，供任务图指定的后续节点继承。

**盲考（Exam）**

每个种子仅允许一次尝试。策略可在尝试期间依据观测调整动作。同一考试节点的各个种子从相同的输入版本独立启动，彼此不继承运行期间的修改。

以默认超市配置中的 `--target B1` 为例，服务端依次执行 A1 和 A2 练习，再将 A2 提交的工作区版本分配给 B1 的两个考试种子。

**超市 B1 的输入版本**

```mermaid
flowchart LR
    A["A1 练习<br/>取饮料"] -->|版本 1| B["A2 练习<br/>整理饮料"]
    B --> F["冻结版本 2"]
    F --> C["B1 盲考<br/>种子 2234"]
    F --> D["B1 盲考<br/>种子 2235"]
```

图中版本号表示生成顺序。考试种子可按可用资源串行或并行执行，执行顺序不影响输入版本。

`roborsibench plan` 输出节点计划。`source` 指定输入版本，`depends_on` 列出必须先完成的节点。单独指定超市 A1 时仅执行 A1 盲考。单独使用厨房或实验室的基础配置时，各任务相互独立。`--protocol transfer` 会加载对应场景的前置关系。

## 经验继承验证

使用[单任务教程](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)的最小策略和单种子测试配置运行超市 B1。预期执行顺序为 A1 练习、A2 练习、B1 盲考。

```bash
roborsibench run --config runs/policy-smoke.yml --target B1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-b1"
```

**预期结果。** `runs/smoke-b1/plan.json` 中的 `source` 字段记录版本继承关系。A1 提交的 `playground-count.txt` 内容为 `1`，A2 提交时为 `2`。B1 的输入版本应与 A2 的提交版本一致。以下命令输出各版本的计数。

```bash
find runs/smoke-b1/versions -name playground-count.txt -exec grep -H . {} +
```

## 批量启动评测

**使用 Codex 时必须通过评测宿主发起请求。** 绕过宿主的调用无法计入 Codex token 消耗。 [查看模型调用与计量](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/models/)

本页的 `--protocol` 命令适用于支持批量评测的插件版本。请先运行 `roborsibench plan --help`。如果没有 `--protocol` 选项，请使用[单场景配置](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/tasks/)。基础配置和三种协议的任务图可能不同。

每个场景使用一份 YAML，协议通过 `config/protocol/` 下的独立文件组合。例如 `--scene lab --protocol direct` 使用 `lab.yml` 的任务和 `protocol/direct.yml` 的调度规则。

启动前，将 `policy_dir` 设为[策略目录](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)的绝对路径。在 RoboEvolve 主仓根目录的同一终端内执行以下命令。

## 录制环境与启动命令

正式评测使用发布配置，保留指定的种子、预算和录制设置。默认超市配置包含考试种子 `2234` 和 `2235`。录制依赖独立的 LeRobot 环境。首次安装时在主仓根目录执行以下命令。已有兼容环境时，将 `EVOLVE_LEROBOT_PYTHON` 指向对应的 Python 解释器。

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

## 按协议批量启动

`--protocol` 选择内置协议和场景配置。`all` 按 Zero-shot、Direct、Transfer 的顺序依次运行三个协议，每个协议依次运行超市、厨房和实验室。九组评测各自创建独立的策略快照、工作区和报告。评测期间应保持策略源码和配置不变。使用外部模型服务时，须在启动评测前[手动启动服务](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/service-setup/)。

**运行全部协议时，如何定位一组评测的结果？**

```mermaid
flowchart TD
    A["roborsibench run<br/>--protocol all"] --> S["依次运行三个协议<br/>Zero-shot → Direct → Transfer"]
    S --> B["每个协议按顺序运行<br/>supermarket → kitchen → lab"]
    B --> D["每组独立目录<br/>例如 direct/kitchen"]
    D --> P["plan.json<br/>任务与输入版本"]
    D --> R["report.json<br/>种子结果与得分"]
```

**计划预览。** 以下命令只解析配置和生成任务图，不启动仿真或模型。

```bash
roborsibench plan --protocol all --include-task-graph
```

**启动全部协议。** 在主仓根目录执行。`policy_dir` 指向[单任务教程](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)指定的策略目录。运行前须完成录制环境配置，确认三个场景的资产和运行依赖可用。正式运行使用默认种子和预算。使用付费模型的策略会产生费用。

```bash
roborsibench run --protocol all --policy "$policy_dir" \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/all-protocols"
```

| 运行范围 | 参数 |
| --- | --- |
| 单个协议，全部场景 | 将 `all` 替换为 `zero-shot`、`direct` 或 `transfer` |
| 单个场景 | 添加 `--scene supermarket`、`--scene kitchen` 或 `--scene lab` |
| 指定考试目标 | 在 `--scene` 后添加 `--target B1`。Transfer 要求目标具有前置任务，调度器会展开依赖 |
| 仅预检场景 | 将 `run` 替换为 `preflight`，移除 `--policy "$policy_dir"`，使用独立输出目录 |

每次启动使用新的输出目录。`--protocol` 与 `--config`、`--from-preflight` 分开使用。未指定 `--protocol` 时沿用单场景配置的调度规则。`playground.only` 仅生成练习节点，不能用于执行 Direct 的考试阶段。

**结果与恢复。** 每组评测的输出位于 `<输出目录>/<协议>/<场景>/`。`plan.json` 记录节点及输入版本，`report.json` 中的 `exam_scoring` 记录盲考结果。`inspect` 和 `resume` 接收具体场景目录，例如 `runs/all-protocols/direct/kitchen`。中断后，`resume` 只恢复该组评测，尚未启动的组可通过 `--protocol` 和 `--scene` 单独启动。

[排查运行错误并恢复评测](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/troubleshooting/)

## Direct 仅练习

将下列内容保存为主仓的 `runs/kitchen-direct.yml`。Direct 默认先练习再考试。启用 `playground.only` 后，各目标从 `baseline` 独立开始，只生成 Playground 节点。这类运行没有 Exam 结果。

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

## 故障排查与恢复

## 检查单任务报告

```bash
roborsibench inspect runs/smoke-a1
roborsibench inspect runs/smoke-a1 --node exam-A1-0
```

以上路径来自[单任务教程](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)。其他运行请从相应的 `plan.json` 中选择节点名。

## 故障排查

| 现象 | 检查项 |
| --- | --- |
| 节点未完成或未计分 | 检查 `report.json` 中节点的 `pending_seeds`、`error` 及各结果行的 `reason`。`pending_retest` 表示结果尚未有效计分 |
| 策略或仿真异常退出 | 根据 `attempt_directory` 定位 `agent-0.log`、`runner-0.jsonl` 和 `runtime.log` |
| 正式运行时无法导入 `lerobot` | 检查录制环境和 `EVOLVE_LEROBOT_PYTHON`。预检阶段不会启动录制器 |

以下命令输出指定节点的事件记录。

```bash
roborsibench inspect runs/smoke-a1 --node exam-A1-0 --events
```

## 中断恢复

**恢复原运行还是新建评测？**

```mermaid
flowchart TD
    A["检查 report.json<br/>和节点日志"] --> B{"运行中断？"}
    B -->|是| C{"沿用原快照？"}
    B -->|否| D["核对结果有效性<br/>与失败原因"]
    C -->|是| R["原输出目录<br/>roborsibench resume"]
    C -->|否| N["新策略与新目录<br/>roborsibench run"]
    D -->|需要重新评测| N
```

`resume` 仅适用于已中断的评测。恢复时须使用原输出目录，服务端将沿用原策略快照。

```bash
roborsibench resume --output "$PWD/runs/smoke-a1" \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh"
```

## 实例：接入 SAM

## 前置条件与进程分工

完成[单任务教程](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/quickstart/)的环境配置并创建 `runs/policy-smoke.yml`。两个终端的工作目录均为 **RoboEvolve 主仓根目录**。

| 终端 | 运行环境 | 操作 |
| --- | --- | --- |
| A | 独立模型环境 | 手动启动外部服务，评测期间保持进程运行，评测结束后手动停止 |
| B | RoboEvolve 评测环境 | 检查服务状态，启动评测并核对结果 |

`--policy` 仅指定 `runs/sam-policy/`。服务脚本与模型权重保存在策略目录之外。Exam Server 不管理外部服务进程。

**验证范围。** 示例使用 Transformers 的 `SamModel` 和 `SamProcessor`，以 A1 首帧 RGB 图像的中心点为提示执行一次分割。服务返回掩码形状，策略记录结果后提交 `give_up`。`/health` 和 `/segment` 为本示例定义的 HTTP 接口。接入已有 SAM3 服务时，应使用该服务规定的请求格式、提示和掩码解码方式。

## 共享端口配置

`runs/sam-policy/ports.json` 是服务脚本、健康检查和策略共用的端口配置文件。将 `sam` 设为本机空闲端口。多个服务使用不同的键和端口，例如 `{"sam": 18714, "detector": 18715}`。配置文件中不得包含凭据。以下命令会写入示例配置。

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

| 读取方 | 配置来源与读取方式 |
| --- | --- |
| 服务脚本 | 操作者通过 `--ports runs/sam-policy/ports.json` 指定源文件，服务读取 `sam` |
| 健康检查 | 从同一个源文件读取 `sam`，在启动评测前检查该端口 |
| 策略 | 通过 `Path(__file__).with_name("ports.json")` 读取源码快照中的文件。相对路径 `Path("ports.json")` 指向工作区 |

## 服务脚本与策略入口

示例仅监听 `127.0.0.1`，用于单机、单用户联调。服务串行处理请求。若将服务用于多人或远程环境，需要另行配置身份验证、访问控制和资源限制。

**服务脚本** `runs/sam-service.py` 支持 CPU 和 GPU 推理。模型权重加载完成后，服务开始响应健康检查。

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

**策略入口** `runs/sam-policy/agent.py` 从源码快照读取端口，发送 PNG 图像，检查 HTTP 响应并记录本次模型请求。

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

## 服务启动（终端 A）

`SAM_PYTHON` 指向已安装 PyTorch、Transformers 和 Pillow 的独立 Python 解释器。`SAM_WEIGHTS` 指向包含 SAM 权重及处理器配置的本地目录。将以下路径替换为实际路径。

GPU 模式需要支持 CUDA 的 PyTorch。示例使用 GPU 0，与仿真共享设备时需预留显存。CPU 模式使用 `--device cpu` 替换 `--device cuda:0`。

```bash
export SAM_PYTHON=/path/to/sam-env/bin/python
export SAM_WEIGHTS=/path/to/local-sam
```

```bash
CUDA_VISIBLE_DEVICES=0 "$SAM_PYTHON" runs/sam-service.py \
  --ports runs/sam-policy/ports.json --weights "$SAM_WEIGHTS" --device cuda:0
```

**就绪标志。** 终端 A 输出 `SAM ready` 后，保持服务进程在前台运行。若出现 `Address already in use`，修改 `ports.json` 中的端口并重新启动服务。

## 健康检查与评测启动（终端 B）

激活评测环境，执行以下健康检查。预期输出包括 `SAM ready`、共享配置中的端口和推理设备。连接被拒绝或超时时，检查终端 A 的服务日志和端口配置。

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

健康检查通过后启动 A1。若输出目录已存在，须同步更新 `--output` 和 `grep` 中的路径。

```bash
roborsibench run --config runs/policy-sam.yml --target A1 \
  --policy "$PWD/runs/sam-policy" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/sam-a1"
grep "SAM OK" runs/sam-a1/exam-A1-0/agent-0.log
```

**验证结果**

| 检查项 | 预期结果 |
| --- | --- |
| `agent-0.log` | `SAM OK` 后依次记录端口、推理设备、图像尺寸和掩码形状 |
| `report.json` | 对应结果行的 `policy_model_attempts` 包含 `local-sam`，`reason` 为 `give_up` |
| 评测退出后再次执行健康检查 | 仍返回 `SAM ready`，表明外部服务的生命周期独立于评测进程 |

## 服务停止与端口变更

- **停止服务。** 所有使用该服务的评测结束后，在终端 A 按 `Ctrl+C`。
- **变更端口。** 更新策略目录中的 `ports.json`，重启服务并重新执行健康检查，然后使用新的 `--output` 目录启动评测。
- **恢复评测。** `resume` 沿用原策略快照，服务须监听原快照中指定的端口。
