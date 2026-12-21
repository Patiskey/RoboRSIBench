# RoboRSIBench 迭代协议与策略接入指南

[English](policy.md) · [评测协议](#评测协议) · [批量启动](#按协议批量启动) · [任务表](README_zh.md) · [架构与生命周期](#架构与生命周期) · [单任务测试](#单任务测试) · [策略接口](#策略接口与回调) · [评分规则](#评分规则) · [外部服务配置](#附录-外部模型服务配置与启动)

## 迭代协议

RoboRSIBench 评测策略在练习中积累经验、在新任务中应用经验以及自主判断任务完成状态的能力。评测分为练习（Playground）和盲考（Exam）两个阶段。任务图决定目标任务所需的前置练习及其执行顺序。

**策略（Policy）是评测的提交单元。** 策略负责选择观测、生成动作、判断是否重试、保存经验并提交结果。策略可组合模型、规划器、控制器和记忆模块，也可协调多个智能体（Agent）。练习阶段允许通过更新工作区内的技能、参数或记录实现迭代，无需更新模型权重。

**盲考成功条件**

一次有效的盲考尝试须同时满足以下条件才计为成功。

1. 策略根据公开观测主动提交 `done`。
2. 提交时的最终场景通过任务判定函数（Check）。

场景达到目标状态不会自动触发交卷。

## 评测协议

评测协议决定每个考试任务的经验来源。练习（Playground）和盲考（Exam）是两个执行阶段。接口字段 `phase` 仍分别返回 `practice` 和 `exam`。三种协议采用相同的盲考成功条件。

| 协议 | 练习与考试的关系 | 考试输入版本 | 默认考试范围 |
| --- | --- | --- | --- |
| Zero-shot（`zero-shot`） | 跳过练习，直接执行盲考 | 初始策略版本 `baseline` | 三个场景的全部 30 个任务 |
| Direct（`direct`） | 每个任务从 `baseline` 独立练习，再对同一任务进行盲考 | 当前任务提交的练习版本 | 三个场景的全部 30 个任务 |
| Transfer（`transfer`） | 按场景任务图练习目标任务的前置任务，再对目标任务进行盲考 | 仅包含目标任务前置经验的版本 | 每个场景的 B1–B3 和 C1–C2，共 15 个任务 |

以超市 B1 为例，Zero-shot 直接考试，Direct 先练习 B1 再考 B1，Transfer 先练习 A1、A2 再考 B1。Direct 的练习种子和考试种子相互独立，各任务间不共享练习结果。Transfer 中，B 类任务可在完成自身盲考后作为 C 类任务的练习节点。该次练习仅用于后续任务，考试过程中产生的修改不参与继承。

### Transfer 前置关系

下表列出各目标的直接前置任务。调度器沿依赖关系递归展开全部祖先，并按输入版本组织练习。不同分支可能在不同输入版本上重复练习同一任务。

| 目标 | [超市](../config/supermarket_base.yml) | [厨房](../config/transfer/kitchen.yml) | [实验室](../config/transfer/lab.yml) |
| --- | --- | --- | --- |
| B1 | A1、A2 | A2、A3、A4 | A1 |
| B2 | A3 | A4、A1 | A1、A2、A3 |
| B3 | A2、A3、A4、A5 | A2、A5 | A4、A5 |
| C1 | B1、B2 | B1、B2、B3 | B1、B2、B3 |
| C2 | B1、B3 | B1、B3 | B2、B3 |

默认每个目标有两个考试种子。三种协议分别产生 60、60 和 30 次计划内盲考。比较协议间的成功率时，应使用相同的目标任务与种子集合，并单独报告练习预算。

## 架构与生命周期

### 组件职责与隔离边界

`roborsibench run` 启动一次评测。各组件的职责和作用范围如下。

| 组件 | 作用范围 | 职责 |
| --- | --- | --- |
| 评测服务端（Exam Server） | 整次评测 | 调度任务节点、推进仿真、管理预算与经验版本、执行 Check 并汇总结果 |
| 评测客户端（Exam Client） | 一个练习会话或一个考试种子 | 建立通信通道、启用沙盒、加载 `agent.py` 并运行策略 |
| 策略（Policy） | 当前客户端进程 | 通过 `self.interface` 访问授权接口，执行决策循环并提交结果 |
| 外部模型服务 | 由操作者独立管理 | 加载模型权重，接收策略发出的推理请求并返回结果 |

```mermaid
flowchart TB
    S["Exam Server<br/>调度 · 仿真 · 评分 · 版本"]
    G["宿主 Codex 网关<br/>model.call · model.coding"]
    subgraph C["Exam Client · 策略沙盒"]
        API["PolicyClient · self.interface"]
        P["agent.py · Policy"]
        K["Codebase<br/>agent.py · ports.json"]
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

**沙盒边界。** [客户端启动器](../policy/runner.py)在连接评测服务端后启用 Landlock 和 seccomp。`agent.py` 的模块导入、顶层代码和策略执行均受沙盒限制。内置 `model.coding` 会话由宿主在独立环境中运行。

**端口配置。** 图中虚线表示 `ports.json` 的两条读取路径。操作者在评测前手动启动外部服务。服务读取策略源目录中的配置，策略读取同一文件在本次评测中的只读快照。

### 客户端生命周期

```mermaid
sequenceDiagram
    participant S as Exam Server
    participant C as Exam Client
    participant P as Policy
    S->>S: 从任务图选节点，准备场景和输入版本
    S->>C: 启动 runner，设置工作目录
    C->>S: 连接请求与回执通道
    C->>C: 启用沙盒
    C->>P: 导入 agent.py，创建 Policy
    P->>S: handshake / observe.configure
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
            P->>S: done / give_up
            S-->>P: 结算进度，重置场景，回到观测
        end
        P->>S: 保存经验并提交 finish
        S->>S: 冻结工作区版本
    else Exam
        P->>S: 声明 done 或 give_up
        S->>S: 结合声明与最终 Check 计分
    end
    S->>C: 回收进程，归档记录
```

策略主动交卷时，客户端按图示流程退出。练习阶段调用 `done` 或 `give_up` 后，场景自动重置，当前进程继续执行观测循环，`agent.py` 不会重新加载。若动作步数耗尽，服务端发送 `finalizing` 事件，客户端转入[收尾流程](#尝试结算与阶段收尾)。

### 练习、盲考与经验继承

**练习（Playground）**

同一练习会话内的多次尝试共享动作预算。每次结算返回本次尝试的进度分。策略可据此调整方案并将经验保存到工作区。`finish` 结束会话，服务端冻结工作区版本，供任务图指定的后续节点继承。

**盲考（Exam）**

每个种子仅允许一次尝试。策略可在尝试期间依据观测调整动作。同一考试节点的各个种子从相同的输入版本独立启动，彼此不继承运行期间的修改。

以默认超市配置中的 `--target B1` 为例，服务端依次执行 A1 和 A2 练习，再将 A2 提交的工作区版本分配给 B1 的两个考试种子。

```mermaid
flowchart LR
    A["A1 练习<br/>取饮料"] -->|版本 1| B["A2 练习<br/>整理饮料"]
    B --> F["冻结版本 2"]
    F --> C["B1 盲考<br/>种子 2234"]
    F --> D["B1 盲考<br/>种子 2235"]
```

图中版本号表示生成顺序。考试种子可按可用资源串行或并行执行，执行顺序不影响输入版本。

`roborsibench plan` 输出节点计划。`source` 指定输入版本，`depends_on` 列出必须先完成的节点。单独指定超市 A1 时仅执行 A1 盲考。单独使用厨房或实验室的基础配置时，各任务相互独立。`--protocol transfer` 会加载对应场景的前置关系。

## 1. 策略提交与评测启动

### 运行环境

按照[安装指南](https://github.com/Scalelab-Evolve/RoboEvolve/blob/main/docs/README_zh.md)配置仿真环境、评测插件和资产。除附录明确区分终端的步骤外，所有命令均在 **RoboEvolve 主仓根目录**下的同一 Bash 会话中执行。最小示例使用 GPU 0 和默认 Linux Landlock 沙盒，无需模型凭据或 LeRobot。

**Codex 必须通过评测宿主调用。** 使用 Codex 的策略须通过 `model.call` 请求推理，或通过 `model.open` 和 `model.coding` 使用编程会话。直接从策略或外部服务启动 Codex、直连其上游接口，都会绕过宿主的 token 计量，评测器无法核算这部分消耗。

### 策略目录

`--policy` 接收本地策略目录的路径。使用已有策略时，将 `policy_dir` 设为该目录的绝对路径，确认目录结构符合下列要求后执行[单任务测试](#单任务测试)。自定义策略调用模型服务可能产生费用。

- 根目录的 `agent.py` 必须导出继承 `BasePolicy` 的 `Policy` 类。随策略提交所需模块、配置和资源。
- 输出目录位于策略目录之外。提交内容应排除符号链接、缓存、密钥和历史运行文件。
- 服务端在评测启动时固定源码快照。修改策略源码后须新建运行。
- 命令行工具仅执行本地评测，不自动上传结果。交付策略时应附上启动命令、配置及依赖、代码和资产版本。

### 最小策略示例

以下命令在 `runs/` 下创建策略目录并输出其路径。示例用于验证观测读取、动作执行和结果提交。预期结果为评测流程正常结束，任务未完成。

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

策略在首帧将当前关节位置保持一个控制步，下一轮结束尝试。练习阶段将计数写入工作区，调用 `finish` 并明确传入 `status="give_up"`，考试阶段提交 `give_up`。示例重写了考试收尾回调，以避免触发基类的默认模型复核。

### 单任务测试

**测试配置。** `runs/policy-smoke.yml` 继承超市任务配置，仅保留考试种子 `2234` 并关闭录制。以下命令会覆盖同名文件。若该路径已有自定义配置，请使用其他文件名并同步修改后续命令。

```bash
mkdir -p runs
cat > runs/policy-smoke.yml <<'YAML'
defaults: [../plugin/RoboRSIBench/config/supermarket.yml, _self_]
exam:
  recording: {enabled: false}
  exam_seeds: [2234]
YAML
```

**启动命令。** 超市任务 A1（`supermarket.A_get_drink`）无前置节点，可直接运行，无需单独预检。

```bash
roborsibench run --config runs/policy-smoke.yml --target A1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-a1"
```

每次新评测必须使用尚不存在的 `--output` 目录。切换终端后须重新设置 `policy_dir`。切换场景时，修改测试配置引用的场景 YAML，并从[任务表](README_zh.md)选取目标代号。服务端会自动展开前置节点。可通过 `roborsibench plan --config runs/policy-smoke.yml --target A1` 预览计划。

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

## 2. 客户端启动与策略迭代

### 初始化与握手

| 阶段 | 运行行为 | 接入要求 |
| --- | --- | --- |
| 服务端调度 | [PolicyWorker](../core/exam/worker.py) 根据节点输入版本准备工作区，执行 `python -P -m plugin.RoboRSIBench.policy.runner` | `--runtime-launcher` 指定仿真运行时启动器。客户端启动器负责加载策略入口 |
| 客户端初始化 | 连接服务端，启用沙盒，导入 `agent.py` 并实例化 `Policy(client)` | 重写 `__init__` 时先调用 `super().__init__(interface)`。观测权限在握手完成后可用 |
| 握手完成 | [run_policy](../policy/base_policy/__init__.py) 调用 `policy.run()`，由其并发执行 `interact()` 和事件监听 | 通过 `self.interface.phase` 或 `observation["phase"]` 识别练习（Playground，`practice`）和盲考（Exam，`exam`） |
| 首次观察 | 默认循环执行 `observe → decide → 工具调用` | 先读题、确认权限和剩余步数，再决定是否请求外部模型 |

### 源码快照与工作区

策略进程的当前目录 `Path.cwd()` 指向可写工作区。提示词中的 `@<workspace>/` 表示相对于该目录的路径。宿主分配实际路径，逻辑目录结构如下。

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

| 位置 | 用途与访问权限 | 保留范围 |
| --- | --- | --- |
| `Path(__file__).resolve().parent` | 只读。存放随策略提交的模块、参数和资源 | 在同一次运行及其恢复过程中保持不变 |
| `Path("prompts")`、`Path("resources")` | 宿主提供的只读题面和资源。每次重置后重新读取 | 随当前任务更新，排除在经验版本之外 |
| `Path("playground-count.txt")` 等工作区文件 | 可读写。存放笔记、技能脚本和参数 | 练习重试时保留，交卷后沿 `source` 指定的路径传递 |
| 进程内变量、临时目录 | 暂存图像、计划和缓存 | 仅供当前进程使用，不用于跨节点传递经验 |

**经验持久化。** 第 1 节的 `finalize()` 将计数写入工作区。后续节点可在首次决策前检查文件是否存在，并通过 `Path("playground-count.txt").read_text()` 读取计数。技能参数、适用条件和验证结果也可采用相同方式保存。重要更新应在产生后及时写入，避免进程中断导致数据丢失。

**数据访问范围。** 策略仅可使用当前任务材料、获准观测和允许继承的经验。禁止访问隐藏位姿、判分实现、专家轨迹和其他运行的记录。

### 提示词文件与任务约束

宿主根据场景、机器人、传感器和评测阶段渲染[平台模板](../config/prompts/platform)，生成以下五份文件。预览命令使用示例配置，运行时以工作区内的文件为准。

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

### 外部模型服务的生命周期

额外的模型服务由操作者独立启动和停止。以 SAM 为例，启动脚本与策略共用策略目录中的 `ports.json`。操作者须在启动评测前完成端口配置、服务启动和健康检查。评测期间，策略直接向 SAM 发送推理请求。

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

`policy.cuda` 仅控制策略进程的直接 GPU 访问权限。外部服务使用的设备由服务启动脚本指定，因此即使 SAM 使用 GPU，策略仍可配置 `policy.cuda: false`。外部推理使用独立的 HTTP 接口，`model.open` 和 `model.coding` 用于内置编程会话。完整操作步骤见[外部模型服务配置与启动](#附录-外部模型服务配置与启动)。

### 策略接口与回调

| 接入需求 | 接口与行为 |
| --- | --- |
| 每轮根据观测返回一个决定 | 重写 `async decide(self, observation, images)`，由基类负责循环、翻译和发送 |
| 记录工具执行结果 | 重写同步回调 `on_tool_result(self, observation, tool, args, result)`，处理默认循环中成功返回的工具结果 |
| 自定义观测、动作和重试顺序 | 重写 `async interact(self)` 并直接调用 `self.interface`。保留 `BasePolicy.run()` 以接收阶段切换通知 |
| 保存练习成果或在考试结束前复核 | 分别实现 `async finalize(self)` 和 `async on_exam_finalizing(self, notice)`，见第 3 节 |

初始化期间，`handshake()` 通过 `configure_observation({})`（`observe.configure`）获取观测授权。后续请求只能选择 `self.granted_observation` 中 `fields` 和 `cameras` 的子集，无需逐轮协商。下文以 `api` 表示 `self.interface`，其类型为 [PolicyClient](../core/interface/wire.py)。

### 单次尝试的决策循环

1. **观测。** 解析目标、终止条件和全程约束，读取可用相机、关节状态及工具列表。
2. **执行。** 提交单帧动作或控制序列，通过回执确认实际执行帧数。动作执行及模型推理期间，仿真均可能推进。
3. **复核。** 重新观测并对照任务约束，决定继续执行、在练习中重试或提交结果。尝试进行期间无法查询隐藏的 Check、实时分数或成功标记。

超市 B1 的复核项包括饮料身份、目标瓶是否完全离开冷柜、抓持稳定性以及其余饮料的直立状态。仅凭夹爪闭合无法确认上述条件。

### 观测和决策

每一轮，`BasePolicy` 调用 `await self.decide(observation, images)`。返回一个含 `tool` 和 `args` 的字典。基类发送请求，下一轮在 `self.last_result` 中提供回执或错误。第一轮该值为 `None`。

| 输入 | 使用方法 |
| --- | --- |
| `phase`、`instruction`、`tools` | 读取当前阶段、目标和可用工具。只使用当前公开的工具与观测。 |
| `joint_names`、`qpos`、`action_types` | 按公开关节顺序构造目标，先确认当前机器人提供哪些控制组、类型和维度。 |
| `step_budget` | 检查 `limit`、`used`、`remaining`。执行一个控制帧扣一步。读观测和推理期间仿真仍可推进，实际用时仍计入时限。 |
| `attachments`、`images` | 按相同下标配对，依据 `camera`、`field`、`format` 解码。默认优先读取头部 RGB。可用 `self.granted_observation` 查看授权范围。 |

**位置控制示例。** `predict` 由策略实现，输入为当前观测和按相机名称索引的 RGB 数据，输出为按 `joint_names` 排列的单帧位置目标。该片段仅演示动作生成，完整策略还需实现终止判定。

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

### 相机选择与同帧读取

在本地配置中用 `policy.params` 传入自定义参数，通过 `self.policy_config.get("params", {})` 读取。`policy.rollout_observation` 配置默认循环的 `fields` 和 `include`。在 `policy.observation.sensors` 授予相机通道，调用 `self.observe(cameras=...)` 时再选择本帧的视角。配置和策略目录中都不要存放凭据。

`read_view` 优先读取头部相机的 RGB 图像。若该视角不可用，则选择首个可用的 RGB 视角。没有可用图像时仅读取状态。`task_keys` 选择任务额外公开的数据，可从结果的 `task_observations` 中读取。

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

本地 A1 示例收到的附件描述为 `{"camera":"head_camera","field":"rgb","shape":[480,640,3],"format":"png"}`。实际尺寸与相机名由当前任务决定。按 `format` 解码，RGB 的 PNG 可用 `PIL.Image.open(io.BytesIO(data))`，深度的 NPY 可用 `numpy.load(io.BytesIO(data), allow_pickle=False)`。使用相机参数时匹配同一帧、同一相机的 `camera_info`。

| 调用 | 结果与用途 |
| --- | --- |
| `obs, images = await self.observe(...)` | 基类通过 `observation.read` 组装一帧，可传 `task_keys`。不传选择参数时使用默认配置 |
| `obs, media = await api.observe(include=["step_budget"])` | 直接请求 `observe`。需要额外任务键时使用上一行或按键读取 |
| `budget = await api.read("exam/step_budget")` | 读一个键直接得到值。先从 `api.policy_available_keys` 确认可读范围 |
| `data, ref = await api.read(["exam/frame", "exam/step_budget"], capture_ref=True)` | 按键列表一次取得同帧字典及引用，后续用 `await api.read("exam/frame", ref=ref)` 回读该帧 |
| `packet, blobs = await api.read(keys, encoded=True)` | 保留原始响应和二进制附件，适合自行解码 |

### 模型输入构造

`Policy.build_inputs` 整理任务材料、观测和上次工具回执，不发送模型请求。可在 `decide` 中通过 `await self.build_inputs(observation)` 调用。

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

- `api.load_platform_prompts()` 同步返回按文件名索引的五份文本。`await api.task_info()` 对应 `task.info`，返回当前 `instruction`、`resources`、`policy_available_keys` 等信息。
- `resource.images` 返回参考图清单和二进制附件。按顺序配对 `manifest["images"]` 与 `references`。没有参考图时列表为空。实况图来自本轮 `images`，按 `observation["attachments"]` 配对。向多模态模型分别标注题目参考图和现场图。
- `observation["prompts"]` 含平台给出的 `system`、`task` 等文本。默认决策视图还会加入 `decision` 提示。`messages` 生成两条文本消息。`system` 说明规则和工具，`user` 的 JSON 包含题面、当前观测和传入的上一次结果。图像通过模型的图像通道单独传输。
- 需要分工时可用 `purpose="role", role_instructions="..."` 指定子角色，例如让复核者逐项列出证据和未知项。`purpose="finalize"` 仅在练习收尾时可用。可查看[消息组装](../policy/base_policy/prompts.py)和[策略提示词](../policy/base_policy/prompts.yml)。
- 用 `generation` 区分尝试。同一代可缓存题面和参考图。重置后丢弃旧帧引用、目标位置和计划，重新加载题面、资源和观测。同一 `seed` 也可能对应不同的 `generation`。

### 内置策略的角色提示词

[内置策略](../policy/base_policy/agent.py)通过[四组角色提示词](../policy/base_policy/stages.yml)分别实现练习规划、练习执行、考试规划和考试执行。以下角色划分和文件名属于示例实现。自定义策略可采用其他学习方法和存储格式。

| 阶段 | 提示词与输入 | 输出和去向 |
| --- | --- | --- |
| 练习提出方法 | `practice.propose` 读取当前观测、已评分的方法和笔记 | 提出一个包含观察线索、动作和验证方式的短方案。模型返回文本 `FINISH` 时，策略将它转换为 `finish` 工具调用 |
| 练习执行 | `practice.act` 读取方案、最新观测、上次回执和笔记 | 每轮选择一个工具。可选的 `notes` 写入 `practice-notes.txt`。结算后，`on_tool_result` 把 `procedure`、`closed_by`、`score` 追加到 `experience.json`，清空当前方案，回到提出方法这一步 |
| 考试规划 | `exam.plan` 读取本种子的第一帧、继承的方法和笔记 | 选择适用经验并调整方案。没有适用经验时，直接根据当前观测制定计划 |
| 考试执行 | `exam.act` 使用计划、笔记、当前观测和上次回执 | 每轮返回一个 `{"tool": "...", "args": {}}`。根据证据调整动作，最终声明 `done` 或 `give_up` |

**复核角色提示词示例**

> 对照题面逐项检查目标身份、结束状态和全程约束。每项列出可见证据和仍不确定之处。若证据不足，说明下一次观察需要确认什么。

复核结果供策略决策使用。策略负责选择已开放的工具，并在判定任务完成后发出 `done`。最终判定由宿主独立执行 Check。

### 模型接口与计量

无模型策略无需调用 Codex。SAM 等独立推理服务仍由操作者启动，策略通过 `api.model_attempt(...)` 记录请求。策略自行上报的用量不能替代宿主对 Codex 的计量。

**模型调用可能产生费用。** 基类的默认决策和考试收尾均可触发模型请求。无模型运行需要同时重写 `decide` 和 `on_exam_finalizing`，或使用不调用模型的自定义交互循环和收尾回调。

| 用途 | 接口与行为 |
| --- | --- |
| 宿主 Codex 推理 | `await self.ask_model(observation, images, purpose="decision", previous_result=self.last_result)` 经 `model.call` 发送消息和 RGB 图像，决策模式请求 JSON |
| 编程会话 | `handle = await api.open_coding_session(role="policy", agent="codex")` 对应 `model.open`。用 `await api.coding_turn(handle, prompt, images=())` 继续会话，对应 `model.coding`。需要宿主配置相应模型 |
| 外部模型服务 | 每次实际请求用 `async with api.model_attempt(request_id=..., role=..., model=..., attempt=...) as report` 包裹。上下文管理器调用 `model.begin` 和 `model.report`。同一请求重试时递增 `attempt` |
| 记录程序和验证 | `await api.record("program", details)` 或 `await api.record("verification", details)` 调用 `policy.record`。这些事件供复盘使用，交卷与评分仍按第 3 节执行 |

评测结束后，查看每组输出目录的 `model-usage.json`。`by_source.gateway` 汇总宿主网关计量，`by_source.policy` 汇总策略自行上报的请求。不要对宿主已计量的 Codex 请求重复调用 `api.model_attempt(...)`。

使用其他外部推理服务时，在退出计量上下文前填写 `report["provider_request_id"]` 和 `report["usage"]`，后者可包括 `input_tokens`、`output_tokens`。未知计数可以省略。不要在日志中写入密钥。

### 动作与回执

单帧关节目标使用 `{"tool": "action", "args": {"qpos": q, "steps": 1}}`。`q` 是按 `joint_names` 排列的数值列表，旋转关节用弧度，移动关节用米。部分关节控制可传同形布尔 `valid_mask`。一段轨迹可用 `[T, D]` 的目标数组，长度决定动作步数。

原生控制组通过 `args.groups` 提交，与顶层 `args.qpos` 二选一。仅在任务开放移动底盘时使用 `chassis/twist`，速度单位为米每秒和弧度每秒。速度目标可能持续生效，停车时显式发送零速度。

```json
{"tool":"action","args":{"groups":{"chassis":{"action_type":"twist","values":[0,0]}},"steps":1}}
```

| 名称 | 参数和使用条件 |
| --- | --- |
| `move_ee` | 仅当 `decide` 收到的 `tools` 包含它时可返回。`arm` 选机械臂，`pose` 是环境坐标系中的绝对位姿 `[x,y,z,w,qx,qy,qz]`，位置用米，`gripper` 从 0 闭合到 1 张开，可指定 `steps`。[适配器](../policy/base_policy/adapter.py)将它转换为 `action`。直接调用 `api.call` 时使用原生工具 |
| `navigation.map` | 传 `{}` 获取已探索区域的元数据和地图 PNG。默认循环将地图附件保存在 `self.navigation_images`，与实况相机图分开 |
| `navigation.velocity` | 传 `vx`、`wz` 和正整数 `steps`。按车体坐标系直行时令 `wz=0`，原地转向时令 `vx=0`。检查 `velocity_limits`，停车后再次观察 |
| `await api.call(tool, args)` | 返回 `(result, media)`。`result` 的类型取决于工具，练习结算默认返回数值型进度分 |

### 自定义交互循环示例

**集成步骤**

1. 在第 1 节的 `Policy` 类中添加 `build_inputs`、`read_view` 和以下 `interact` 方法，保留 `finalize` 与 `on_exam_finalizing`。
2. 使用第 1 节的单任务命令启动评测，并指定新的 `--output` 目录。

自定义 `interact` 替代默认决策循环，基类不再自动调用 `decide`。示例在保持当前关节位置一个控制步后提交放弃声明。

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

**仅运行练习阶段。** 将第 1 节的配置复制为 `runs/playground-a1.yml`。在 `exam` 下添加与 `recording` 同级的 `practice_only: true`。运行 A1 时将 `--config` 指向新文件，并指定新的 `--output` 目录。

**A1 返回值示例**

| 阶段 | 返回值 | 含义 |
| --- | --- | --- |
| 练习 | `{"generation":0,"seed":100,"score":10.0}` | 场景已重置。`generation` 标识刚结算的第 0 次尝试 |
| 盲考 | `{"submitted":true}` | 声明已接收。该次报告记录了 `score=10.0` 和 `success=false` |

进度分随场景变化，以上数值仅用于说明返回格式。

### 动作回执字段

| 字段 | 含义 |
| --- | --- |
| `requested_steps`、`admitted_steps`、`executed_steps` | 请求步数、预算允许的步数和实际执行步数 |
| `budget_before`、`budget_after` | 执行前后的动作预算 |
| `start_frame`、`end_frame` | 动作开始帧和结束帧 |
| `observation_ref` | 动作结束时的观测引用，可用于回读该帧 |

请求参数 `read_keys` 指定动作结束时附带返回的观测项。推理期间仿真可能继续推进，后续决策应基于有效观测。

### 工具错误处理

默认循环将工具错误写入 `self.last_result`。自定义循环可从 `plugin.RoboRSIBench.core.interface.wire` 导入 `ToolError`，根据 `exc.reply["code"]` 处理异常。

| 错误码或状态 | 处理方式 |
| --- | --- |
| `PERMISSION_DENIED` | 对照当前阶段、授权键和相机，缩小请求范围 |
| `FRAME_EXPIRED` | 重新取帧并核对目标，放弃过期引用 |
| `STEP_LIMIT` | 部分动作可能已执行。核对回执，等待收尾通知，避免重发 |
| `SCENE_READ_ONLY` | 场景已冻结，只复核证据并作声明 |
| 动作已发送但未收到确定结果 | 保留原 `request_id`，通过 `await api.request_status(req)`（`request.status`）查询。结果不明时先观察现场，避免重复执行 |

## 3. 交卷、评分与经验继承

### 提交接口

**Playground 建议使用 `done` 或 `give_up` 结束一次尝试。** 公开观测支持任务已完成时用 `done`，决定放弃本次尝试时用 `give_up`。两者都会结算并自动开始下一次尝试。

统计时按尝试记录的 `tool` 区分完成声明与主动放弃，按 `success` 查看 Check 的实际判定。

| 场景 | 返回值 | 效果 |
| --- | --- | --- |
| 练习，判断已完成 | `{"tool":"done","args":{"seed_mode":"same"}}` | 记录完成声明，返回进度分并重开当前种子 |
| 练习，放弃本次尝试 | `{"tool":"give_up","args":{"seed_mode":"same"}}` | 记录主动放弃，返回进度分并重开当前种子 |
| 练习，提交整项任务 | `{"tool":"finish","args":{"status":"done"}}` | 先执行 `finalize()`，再冻结工作区供后续任务继承。未成功时用 `give_up` 作为状态 |
| 考试，声明完成 | `{"tool":"done","args":{"seed_mode":"same"}}` | 结束当前种子。自主成功还要求最终场景通过宿主 Check |
| 考试，主动放弃 | `{"tool":"give_up","args":{"seed_mode":"same"}}` | 结束当前种子，本次不记为成功 |

> Playground 仍支持 `reset`，但它不区分完成和放弃，不建议用于常规重试。

### 尝试结算与阶段收尾

- **练习尝试结算。** 再次尝试时保留工作区和剩余预算。`seed_mode="same"` 重试当前种子，`"random"` 重新抽取。默认返回 0 到 100 的进度分。练习请求中指定 `"include_settled_attempt": true` 时，返回包含 `generation`、`seed`、`score` 的对象。
- **练习交卷。** `finish` 结束整个练习节点。正式策略应给出 `status`，可附 `reason`。若依据先前尝试作判断，传入对应的 `generation`。自定义循环调用 `await self.submit({"status":"done","generation":n})` 后返回。`submit` 会先运行一次 `finalize()`，直接调用原生 `finish` 会跳过这一步。
- **考试交卷。** 每个种子只能尝试一次。发送 `done` 或 `give_up` 后返回。盲考不支持重试、`finish` 或练习结算信息。

[默认配置](../config/exam_base.yml)给每个练习任务 6,000 个动作步，每个考试种子 2,000 步。达到步数上限后，宿主发出 `finalizing` 通知，`BasePolicy.run()` 取消正在执行的 `interact()`。自定义循环应允许取消。

| 阶段 | 收尾回调 | 允许的操作 |
| --- | --- | --- |
| 练习 | `on_finalizing(notice)` | 默认调用 `submit()`，通过 `finalize()` 保存经验后发出 `finish` |
| 考试 | `on_exam_finalizing(notice)` | 用 `obs, images = await self.observe(ref=notice["observation_ref"])` 读取冻结帧，结合先前证据选择 `done` 或 `give_up`，不能再行动 |

收尾最多 300 秒，以 `notice["remaining_seconds"]` 为准。考试每个种子的默认实际用时上限为 18,000 秒，包含推理与工具调用。达到该时限会立即关闭本次尝试。

### 评分规则

有效盲考尝试的成功判定取决于策略声明和最终 Check 结果。考试回执仅确认声明已被接收，不包含分数。

| Policy 的决定 | 最终 Check | 本种子的结果 |
| --- | --- | --- |
| 提交 `done` | 通过 | 成功 |
| 提交 `done` | 未通过 | 失败，可能有部分进度分 |
| 提交 `give_up` 或到期未声明完成 | 即使通过 | 未获得自主成功 |

**练习计分。** 取所有已结算尝试和最终场景中的最高进度分。有效练习会话中，任一判定点通过 Check 即记为练习成功。

**盲考计分。** `report.json` 中的 `exam_scoring.success_rate` 等于成功种子数除以已计分种子数。若两个有效种子中有一个成功，成功率为 50%。无有效结果时该字段为 `null`。`exam_scoring.pending` 表示待计分的种子数。

### 经验继承验证

使用第 1 节的最小策略和单种子测试配置运行超市 B1。预期执行顺序为 A1 练习、A2 练习、B1 盲考。

```bash
roborsibench run --config runs/policy-smoke.yml --target B1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-b1"
```

**预期结果。** `runs/smoke-b1/plan.json` 中的 `source` 字段记录版本继承关系。A1 提交的 `playground-count.txt` 内容为 `1`，A2 提交时为 `2`。B1 的输入版本应与 A2 的提交版本一致。以下命令输出各版本的计数。

```bash
find runs/smoke-b1/versions -name playground-count.txt -exec grep -H . {} +
```

## 4. 正式运行与排错

### 录制环境与启动命令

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

### 按协议批量启动

`--protocol` 选择内置协议和场景配置。`all` 按 Zero-shot、Direct、Transfer 的顺序依次运行三个协议，每个协议依次运行超市、厨房和实验室。九组评测各自创建独立的策略快照、工作区和报告。评测期间应保持策略源码和配置不变。使用外部模型服务时，须在启动评测前[手动启动服务](#附录-外部模型服务配置与启动)。

**计划预览。** 以下命令只解析配置和生成任务图，不启动仿真或模型。

```bash
roborsibench plan --protocol all --include-task-graph
```

**启动全部协议。** 在主仓根目录执行。`policy_dir` 指向第 1 节指定的策略目录。运行前须完成录制环境配置，确认三个场景的资产和运行依赖可用。正式运行使用默认种子和预算。使用付费模型的策略会产生费用。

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

每次启动使用新的输出目录。`--protocol` 与 `--config`、`--from-preflight` 分开使用。未指定 `--protocol` 时沿用单场景配置的调度规则。`practice_only` 仅生成练习节点，不能用于执行 Direct 的考试阶段。

**结果与恢复。** 每组评测的输出位于 `<输出目录>/<协议>/<场景>/`。`plan.json` 记录节点及输入版本，`report.json` 中的 `exam_scoring` 记录盲考结果。`inspect` 和 `resume` 接收具体场景目录，例如 `runs/all-protocols/direct/kitchen`。中断后，`resume` 只恢复该组评测，尚未启动的组可通过 `--protocol` 和 `--scene` 单独启动。

### 故障排查

| 现象 | 检查项 |
| --- | --- |
| 节点未完成或未计分 | 检查 `report.json` 中节点的 `pending_seeds`、`error` 及各结果行的 `reason`。`pending_retest` 表示结果尚未有效计分 |
| 策略或仿真异常退出 | 根据 `attempt_directory` 定位 `agent-0.log`、`runner-0.jsonl` 和 `runtime.log` |
| 正式运行时无法导入 `lerobot` | 检查录制环境和 `EVOLVE_LEROBOT_PYTHON`。预检阶段不会启动录制器 |

以下命令输出指定节点的事件记录。

```bash
roborsibench inspect runs/smoke-a1 --node exam-A1-0 --events
```

### 中断恢复

`resume` 仅适用于已中断的评测。恢复时须使用原输出目录，服务端将沿用原策略快照。

```bash
roborsibench resume --output "$PWD/runs/smoke-a1" \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh"
```

[策略基类](../policy/base_policy/__init__.py) · [客户端接口](../core/interface/wire.py) · [自带策略](../policy/base_policy/agent.py)

## 附录 外部模型服务配置与启动

### 前置条件与进程分工

完成第 1 节的环境配置并创建 `runs/policy-smoke.yml`。两个终端的工作目录均为 **RoboEvolve 主仓根目录**。

| 终端 | 运行环境 | 操作 |
| --- | --- | --- |
| A | 独立模型环境 | 手动启动外部服务，评测期间保持进程运行，评测结束后手动停止 |
| B | RoboEvolve 评测环境 | 检查服务状态，启动评测并核对结果 |

`--policy` 仅指定 `runs/sam-policy/`。服务脚本与模型权重保存在策略目录之外。Exam Server 不管理外部服务进程。

**验证范围。** 示例使用 Transformers 的 `SamModel` 和 `SamProcessor`，以 A1 首帧 RGB 图像的中心点为提示执行一次分割。服务返回掩码形状，策略记录结果后提交 `give_up`。`/health` 和 `/segment` 为本示例定义的 HTTP 接口。接入已有 SAM3 服务时，应使用该服务规定的请求格式、提示和掩码解码方式。

### A.1 共享端口配置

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

### A.2 服务脚本与策略入口

示例仅监听 `127.0.0.1`，用于单机、单用户联调。服务串行处理请求。若将服务用于多人或远程环境，需要另行配置身份验证、访问控制和资源限制。

<details>
<summary>服务脚本与策略入口的创建命令</summary>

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

### A.3 服务启动（终端 A）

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

### A.4 健康检查与评测启动（终端 B）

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

### A.5 服务停止与端口变更

- **停止服务。** 所有使用该服务的评测结束后，在终端 A 按 `Ctrl+C`。
- **变更端口。** 更新策略目录中的 `ports.json`，重启服务并重新执行健康检查，然后使用新的 `--output` 目录启动评测。
- **恢复评测。** `resume` 沿用原策略快照，服务须监听原快照中指定的端口。
