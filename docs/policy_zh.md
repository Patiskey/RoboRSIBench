# RoboRSIBench 策略接入与提交指南

[English](policy.md) · [评测教程与任务表](README_zh.md) · [协议速查](#协议速查)

从一个最小策略开始，验证它能读到观测、发送一次动作、主动结束并拿到结果。接入自己的模型时，可以保留这条运行命令，替换决策逻辑。

## 1. 准备策略入口

先按[安装教程](https://github.com/Scalelab-Evolve/RoboEvolve/blob/main/docs/README_zh.md)配置仿真环境、评测插件和资产。下文使用同一个 Bash 终端，工作目录始终是 **RoboEvolve 主仓根目录**。示例使用 GPU 0 和默认 Linux Landlock 沙箱，无需模型凭据或 LeRobot。

**已有策略？** 将 `policy_dir` 设为策略目录的绝对路径，确认其根目录有 `agent.py`，然后跳到第 2 节。自有策略的模型调用可能产生费用。

第一次接入可以直接运行下面的代码块。它会在 `runs/` 下新建策略目录并打印路径。入口文件必须导出继承 `BasePolicy` 的 `Policy` 类。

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

收到第一帧时，策略把当前关节位置作为目标保持一步。下一轮结束本次尝试。练习时它会将计数器写入工作区并交卷，考试时主动放弃。示例重写了考试收尾回调，避免触发基类默认的模型复核。

## 2. 用一条命令测试单个任务

先创建一次本地测试配置。它继承超市配置，只保留考试种子 `2234` 并关闭录制。下面的命令会写入 `runs/policy-smoke.yml`。已有同名自定义配置时，请另取文件名并同步修改后续命令。

```bash
mkdir -p runs
cat > runs/policy-smoke.yml <<'YAML'
defaults: [../plugin/RoboRSIBench/config/supermarket.yml, _self_]
exam:
  recording: {enabled: false}
  exam_seeds: [2234]
YAML
```

**测试超市 A1**。它对应 `supermarket.A_get_drink`，没有前置任务。此命令直接运行策略，无需另跑预检。

```bash
roborsibench run --config runs/policy-smoke.yml --target A1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-a1"
```

每次新运行都要使用尚不存在的 `--output` 目录。换终端后可用 `policy_dir=/你的策略目录绝对路径` 重新指定入口。切换到厨房或实验室时，修改测试配置引用的场景 YAML，并在[任务表](README_zh.md)中选择相应代号。带有前置任务的目标会自动展开依赖，可先运行 `roborsibench plan --config runs/policy-smoke.yml --target A1` 查看节点。

```bash
roborsibench inspect runs/smoke-a1 --node exam-A1-0
```

打开 `runs/smoke-a1/report.json`，找到 `nodes["exam-A1-0"].rows[0]`。示例的验收标准如下。

| 字段 | 示例值 | 含义 |
| --- | --- | --- |
| 节点 `status` | `completed` | 评测流程正常结束 |
| `valid`、`used` | `true`、`1` | 本次结果有效，执行了一帧动作 |
| `reason`、`success` | `give_up`、`false` | 策略主动放弃，未完成任务，符合示例预期 |
| `score` | 可能大于零 | Check 可以给出部分分数，成功与否看 `success` |

## 协议速查

### 观测和决策

每一轮，`BasePolicy` 调用 `await self.decide(observation, images)`。返回一个含 `tool` 和 `args` 的字典。基类发送请求，下一轮在 `self.last_result` 中提供回执或错误。第一轮该值为 `None`。

| 输入 | 使用方法 |
| --- | --- |
| `phase`、`instruction`、`tools` | 读取当前阶段、目标和可用工具。只使用当前公开的工具与观测。 |
| `joint_names`、`qpos`、`action_types` | 按公开关节顺序构造目标，先确认当前机器人提供哪些控制组、类型和维度。 |
| `step_budget` | 检查 `limit`、`used`、`remaining`。执行一个控制帧扣一步。读观测和推理期间仿真仍可推进，实际用时仍计入时限。 |
| `attachments`、`images` | 按相同下标配对，依据 `camera`、`field`、`format` 解码。默认优先读取头部 RGB。可用 `self.granted_observation` 查看授权范围。 |

将自己的推理逻辑放进 `decide`。下面的片段演示如何取图并组织输入。`predict` 由你实现，返回当前关节顺序下的一帧位置目标。实际策略还需要根据公开证据选择何时结束。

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

- 用 `self.interface.load_platform_prompts()` 读取 `protocol.md`、`environments.md`、`embodiments.md`、`sensors.md` 和 `instruction.md`。当前题目的参考资源位于 `resources/`。重置后重新读取，旧帧和提示可能已失效。
- 在场景配置的本地副本中，`policy.params` 可传入自定义参数，策略通过 `self.policy_config.get("params", {})` 读取。`policy.rollout_observation` 用于从已授权的字段和相机中选择每轮所需数据。请勿把凭据写进配置或策略目录。

### 动作与回执

单帧关节目标使用 `{"tool": "action", "args": {"qpos": q, "steps": 1}}`。`q` 是按 `joint_names` 排列的数值列表，旋转关节用弧度，移动关节用米。部分关节控制可传同形布尔 `valid_mask`。一段轨迹可用 `[T, D]` 的目标数组，长度决定动作步数。

原生控制组通过 `args.groups` 提交，与顶层 `args.qpos` 二选一。仅在任务开放移动底盘时使用 `chassis/twist`，速度单位为米每秒和弧度每秒。速度目标可能持续生效，停车时显式发送零速度。

```json
{"tool":"action","args":{"groups":{"chassis":{"action_type":"twist","values":[0,0]}},"steps":1}}
```

已有多步控制器可以重写 `async interact(self)`，保留基类 `run()` 处理宿主的结束通知。`await self.observe()` 返回观测与附件，`await self.interface.action(qpos=q, steps=1)` 返回回执与附件。用 `executed_steps` 统计实际执行量。请求超过剩余预算时，部分动作可能已执行，捕获 `ToolError` 后检查 `exc.reply`。如使用自定义 `request_id`，回执不确定时先调用 `await self.interface.request_status(request_id)` 查询，避免重复动作。

## 3. 提交策略和评测结果

**把策略交给评测器。** `--policy` 接收本机策略目录。把 `agent.py`、辅助模块、配置和必要资源放在目录中，避免符号链接、缓存、私钥和历史运行文件。输出目录放在策略目录之外。启动时宿主固定源码快照，随包文件用 `Path(__file__).resolve().parent` 读取，学习成果写入 `Path.cwd()`。修改策略源码后请新开运行。向其他人交付时，附上依赖版本、启动命令、配置、代码和资产版本。此 CLI 在本地运行，不会自动上传到排行榜。

**向宿主交卷。** 下表中的内容是 `decide` 返回值。只在有公开证据支持时声明 `done`。

| 场景 | 返回值 | 效果 |
| --- | --- | --- |
| 练习，重试当前种子 | `{"tool":"reset","args":{"seed_mode":"same"}}` | 重新开始，保留工作区和剩余预算 |
| 练习，提交整项任务 | `{"tool":"finish","args":{"status":"done"}}` | 先执行 `finalize()`，再冻结工作区供后续任务继承。未成功时用 `give_up` 作为状态 |
| 考试，声明完成 | `{"tool":"done","args":{"seed_mode":"same"}}` | 结束当前种子。自主成功还要求最终场景通过宿主 Check |
| 考试，主动放弃 | `{"tool":"give_up","args":{"seed_mode":"same"}}` | 结束当前种子，本次不记为成功 |

练习中 `done` 或 `give_up` 只结算一次尝试，随后重新开始。`seed_mode` 可选 `same` 或 `random`。如需提交先前尝试的判断，可在 `finish` 的参数中加入对应的 `generation` 和可选的 `reason`。自定义循环中使用 `await self.submit({"status": "done"})` 后返回。考试每个种子只有一次机会，不能使用 `reset` 或 `finish`。不同考试种子从同一输入版本独立启动。

**何时收尾。** [默认预算](../config/exam_base.yml)为每个练习任务 6,000 步，每个考试种子 2,000 步。达到动作上限时，宿主停止接受动作并发送 `finalizing` 通知。练习阶段在 `finalize()` 中保存经验。考试阶段可在 `on_exam_finalizing(notice)` 中根据冻结的观测提交 `done` 或 `give_up`。收尾最多 300 秒，以 `notice["remaining_seconds"]` 为准。考试实际用时达到上限会立即关闭本次尝试。工具调用成功只说明请求已被处理，最终分数以报告为准。

### 验证练习成果继承

用同一个最小策略运行超市 B1。这个例子会依次练习 A1、A2，再考 B1。

```bash
roborsibench run --config runs/policy-smoke.yml --target B1 \
  --policy "$policy_dir" --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/smoke-b1"
```

检查 `runs/smoke-b1/plan.json` 中的 `source` 链。示例的 `practice-count.txt` 在 A1 交卷时为 `1`，A2 交卷时为 `2`。B1 从 A2 提交的版本开始。可在评测结束后用下列命令查看各版本的计数。

```bash
find runs/smoke-b1/versions -name practice-count.txt -exec grep -H . {} +
```

## 4. 正式运行与排错

正式评测请使用发布配置，保留规定的种子、预算和录制要求。默认超市配置有两个考试种子 `2234` 和 `2235`。录制需要独立的 LeRobot 环境。首次安装时在主仓根目录执行以下命令。若已有兼容环境，只需将 `EVOLVE_LEROBOT_PYTHON` 指向其 Python 解释器。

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

**模型计量。** 自带策略默认通过宿主调用模型，可能产生费用。自定义策略如果不调用模型，请保留示例的考试收尾回调，或自行实现无需模型的复核。使用自己的外部模型服务时，每次实际请求都应使用 `async with self.interface.model_attempt(request_id=..., role=..., model=..., attempt=...) as report` 包裹，重试时递增 `attempt`。将服务返回的请求 ID 和用量分别写入 `report["provider_request_id"]` 和 `report["usage"]`，未知计数可省略。记录程序或验证事件可用 `await self.interface.record("program", details)` 或 `await self.interface.record("verification", details)`，这不会提交任务成绩。

**排查问题。** 先看 `report.json` 中对应节点的 `pending_seeds`、`error` 和每行的 `reason`。`pending_retest` 表示结果尚未有效计分。按 `attempt_directory` 查找 `agent-0.log`、`runner-0.jsonl` 和 `runtime.log`。预检不会启动录制器，若正式运行缺少 `lerobot`，请检查上面的独立环境。可使用下面的命令查看事件。

```bash
roborsibench inspect runs/smoke-a1 --node exam-A1-0 --events
```

仅在评测中断后，使用原输出目录恢复。恢复时会沿用已固定的策略快照。

```bash
roborsibench resume --output "$PWD/runs/smoke-a1" \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh"
```

[策略基类](../policy/base_policy/__init__.py) · [客户端接口](../core/interface/wire.py) · [自带策略](../policy/base_policy/agent.py)
