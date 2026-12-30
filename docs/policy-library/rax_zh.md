# RAX 接入 RoboRSIBench

[Policy Library](README.md) · [English](rax.md)

RAX（[Robot Agent Exploration](https://github.com/robot-agent-exploration/rax)）是随 RoboRSIBench 提供的可选策略。与依赖外部 GPU 分割/抓取服务的策略不同，RAX 让编程智能体（Coding Agent）直接基于标定 RGB-D、OpenCV 光学反投影、零步数离线 Python 几何分析（`numpy` / `scipy` / `cv2` / `PIL`）以及宿主计费的多模态 VLM 感知，在 Playground 中自主探索、离线精修、编译确定性控制器 `controller.py:main(ctx)`、无人值守排练并沉淀可验证的跨任务技能库 `skill-library/`。

> 运行策略会使用 Codex 与宿主计费的 VLM 调用，可能产生费用。所有编程回合均经 `api.model.open` / `api.model.coding` 发起，所有 `vlm_generate` 与 Exam 终局核验均优先经 `api.model.responses`（并自动回退 `api.model.call`）路由，确保在官方 Codex 与自定义 loopback `--upstream` 网关下 100% 用量计入 `by_source.gateway`。只看调度计划时使用 `plan`。

## 检查版本与入口

完成[安装与预检](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/install/)后，从 RoboEvolve 根目录运行。初始化锁定的 RAX 上游子模块并安装纯 CPU 轻量依赖。**本策略无需启动任何外部 GPU 推理服务、无需下载本地视觉模型权重、无需 `ports.json`。**

```bash
bench=plugin/RoboRSIBench
git submodule update --init -- "$bench"
git -C "$bench" submodule update --init -- policy/rax/upstream
git -C "$bench/policy/rax/upstream" rev-parse HEAD
python -m pip install -e "./$bench[rax]"
roborsibench plan --protocol direct --scene supermarket --target A1
```

核对输出中的上游提交为 [db744f5](https://github.com/robot-agent-exploration/rax/tree/db744f5950582c7c301f249192c0ed3c76517dd8)（`main` 分支，Apache-2.0）。入口 `policy/rax/policy.py` 导出 `Policy(BasePolicy)`。将 `plugin/RoboRSIBench/policy/rax` 传给 `--policy`，并保持 `upstream/`、`rax_runtime/` 与 `prompts/` 同目录共存。

无需仿真器或 API 密钥，即可直接运行 CPU 单元测试套验证适配器完整链路：

```bash
pytest "$bench/tests/policy_rax"
```

## 运行 Zero-shot、Direct 与 Transfer

准备好[录制环境](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/runs/)和宿主网关后，选择新的输出路径：

```bash
# Direct：Playground（6000 步）-> 封存技能库与排练合格控制器 -> Exam（2000 步）
roborsibench run --protocol direct --scene supermarket --target A1 \
  --policy plugin/RoboRSIBench/policy/rax \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/rax-direct-a1"
roborsibench inspect "$PWD/runs/rax-direct-a1/direct/supermarket"

# Transfer 预览与运行（自动聚合 A1 + A2 的 skill-library/，绝不误跑前置单任务控制器）
roborsibench plan --protocol transfer --scene supermarket --target B1
roborsibench run --protocol transfer --scene supermarket --target B1 \
  --policy plugin/RoboRSIBench/policy/rax \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/rax-transfer-b1"
```

可通过 `policy.params.exam_mode` 一键切换 Exam 执行模式（便于消融对比）：
- `"hybrid"` *（默认）*：若当前 `task_id` 命中已通过排练（`rehearsal_qualified == true`）的控制器，先进程内无人值守运行 `controller.py:main(ctx)`，随后发起 1 次轻量 `api.model.call` 看图核验；若核验不通过或控制器中途失败，保留当前物理进度（不重置）无缝唤醒 Live Codex 接管收尾。
- `"frozen"`：仅运行编译控制器 + 1 次看图核验，永不唤醒 Live Codex。
- `"live"`：跳过编译控制器，直接以 Live Codex 读取继承技能库与记忆完成盲考。

## 从上游流程到评测节点

上游 RAX 按职责拆分了多个分支：[`main`](https://github.com/robot-agent-exploration/rax/tree/db744f5950582c7c301f249192c0ed3c76517dd8) 保存 12 份机器人无关的官方通用技能规范；[`robodojo-behavior/native`](https://github.com/robot-agent-exploration/rax/tree/16e75db0c849f834e8fb8fc13c637192c0ed3c76517dd8) 实现仿真控制器 `Context` 与排练编排；[`real/rainbow`](https://github.com/robot-agent-exploration/rax/tree/36c926cac11c8cb6563b899f180b9b05f412fb3a) 实现跨会话技能库静态校验。

在 RoboRSIBench 沙盒中，`policy/sandbox.py` 禁止新建 `AF_UNIX` 套接字、`setsid`、`ptrace`、嵌套 `bwrap` 与写入 `/tmp`；宿主在启用 `api.model.coding(mcp_url=...)` 时会禁用 Codex 的 `shell_tool`；`Versions.freeze()` 禁止任何符号链接且在 `experience_only`/`compose_experience` 模式下只继承 `skills/` 与 `lessons/`。本适配在不改动上游规范的前提下，通过进程内 Loopback Streamable-HTTP MCP、双轨经验存储与 `InProcessContext` 完整保留了 RAX 的闭环机制：

```mermaid
flowchart TD
    P["Policy.interact() 读取 5 份平台文档并自省本体"] --> Q{"评测阶段"}
    Q -->|Playground| M["启动进程内 Loopback MCP (127.0.0.1:<port>/mcp/)"]
    M --> C["托管 Codex 长会话 (stop_on_finalizing=True)"]
    C --> E["robot_* 交互探索 + 零步数 run_offline_python 离线几何调试"]
    E --> S["双轨沉淀资产：<br/>skills/.../rax/skill-library + controllers/<task_id><br/>lessons/.../rax/memory + handoff"]
    S --> R["skill_library_merge + register_controller + rehearse_controller"]
    R -->|继续优化| E
    R -->|排练达标或触顶| F["submit() 写 frozen-manifest.sha256 并以历史最佳 chosen 交卷"]

    Q -->|Exam| V["启动强校验全部 frozen-manifest.sha256"]
    V --> H{"是否命中当前 task_id 的合格控制器？"}
    H -->|是（Direct hybrid/frozen）| K["InProcessContext 无人值守运行 controller.py:main(ctx)"]
    K -->|ok=True| TV["1 次轻量 api.model.call 看图终局核验"]
    TV -->|verified=True| D1["api.done(declaration_source='agent')"]
    TV -->|verified=False（hybrid）| L["启动 MCP + Live Codex 现场接管（不重置）"]
    K -->|失败或 Unsure（hybrid）| L
    H -->|否（Transfer / Zero-shot / live）| L
    L --> D2["Live Codex 组合调用子技能 + declare_finish -> api.done / give_up"]
    L -->|STEP_LIMIT| FR["读取冻结 observation_ref -> 仅开放 declare_finish 复核"]
```

### 双轨资产与三大磁盘隔离区

为同时满足 Direct（单任务编译提速）与 Transfer（多父任务 `compose_experience`，如 A1 + A2 -> B1）并 100% 兼容 `Versions.freeze()`：

| 区域 | 磁盘路径 | Playground / Exam 权限 | 进快照？ | 存放内容 |
| --- | --- | --- | --- | --- |
| 持久可执行资产 | `<workspace>/<scoped_skills>/rax/` | 可写 / **只读 + SHA-256 校验** | 是（`skills/`） | `skill-library/{INDEX.md, skills/<slug>/...}`、`controllers/<task_id>/{controller.py, manifest.json}`、`frozen-manifest.sha256` |
| 持久记忆文档 | `<workspace>/<scoped_lessons>/rax/` | 可写 / **只读 + SHA-256 校验** | 是（`lessons/`） | `memory/{PROGRESS.md, TIPS.md, INDEX.md}`、`handoff/README.md` |
| 单局临时运行区 | `$HOME/rax_ephemeral/`（`TMPDIR`） | 可写 / 可写 | **否** | 全分辨率 RGB PNG、uint16 毫米深度 PNG、`meta.json`、`offline_out/`、控制器 `output/`、`scratch/` |

断点续传文件（供 `roborsibench resume` 使用）原子写入 `.cache/rax-continuation.json`（由 `SOURCE_IGNORED` 自动排除在快照外）。工作区内严格保持**零符号链接、零 `.git` 目录**。

### 阶段权限与可调参数

| 阶段 | 开放的 MCP 工具类 | 达到预算边界时 |
| --- | --- | --- |
| Playground | A 类机器人/VLM 工具（按本体动态门控）、B 类 `fs_*` + `run_offline_python`、C 类 `status`、`run_controller`、`settle_and_reset`、`register_controller`、`rehearse_controller`、`skill_library_merge` | `STEP_LIMIT` 触发 `stop_on_finalizing=True` 中断当前编码回合；随后进入一次短暂收尾回合（禁止机器人动作），允许保存笔记、合并技能与注册控制器；最终 `submit()` 封存 `frozen-manifest.sha256` 并提交历史最高分 `chosen` |
| Exam | A 类机器人/VLM 工具、B 类 `fs_*`（**硬拒绝写 `skills`/`lessons`**，仅允许写 `scratch`）+ `run_offline_python`、C 类 `status`、`run_controller`、`declare_finish` | `STEP_LIMIT` 时拉取冻结的 `observation_ref` 末帧，将 MCP 收窄为仅开放 `declare_finish` 供 Agent 复核声明；若 Agent 未主动声明，适配器直接退出，绝不伪造 `done` |

支持的 `policy.params` 参数：`exam_mode`（`"hybrid"` | `"frozen"` | `"live"`，默认 `"hybrid"`）、`mcp_tool_timeout_s`（默认 Playground `600` / Exam `300`）、`controller_timeout_s`（默认 `300`）、`wrapup_reserve_seconds`（默认 `45`）、`max_playground_turns`（默认 `6`）、`max_exam_turns`（默认 `3`）、`wall_seconds`。

## 适配记录与源码对照

以下路径相对于 `policy/rax/`。`upstream/` 子模块原样锁定 `robot-agent-exploration/rax@main`（`db744f59`）；`rax_runtime/__init__.py` 在导入时强校验上游技能文件完整，运行时通过 `fs_read("upstream_skills", ...)` 直接只读加载。

| 上游依据 | RoboRSIBench 的改动与原因 | 本地实现 |
| --- | --- | --- |
| [`main/skills/`](https://github.com/robot-agent-exploration/rax/tree/db744f5950582c7c301f249192c0ed3c76517dd8/skills)（12 份通用技能） | 零修改锁在 `upstream/skills/` 中，启动校验后供 Codex 按需只读查阅；基于 `templates/robot-interface/SKILL.md` 适配出 RoboRSIBench 多本体接口说明 | `upstream/skills/`、`rax_runtime/__init__.py`、`prompts/robot-interface.md` |
| [`robodojo-behavior/native:auto_research_agent/api/runtime.py`](https://github.com/robot-agent-exploration/rax/blob/16e75db0c849f834e8fb8fc13c637192c0ed3c76517dd8/auto_research_agent/api/runtime.py) | 用进程内 `InProcessContext`（保留 `ctx.call(...)` 同签名、一次性能力令牌、A 类白名单）与受限线程执行器（AST/导入白名单、路径围栏 `open()`、`sys.modules` 快照回滚、`sys.settrace` 行超时、不可吞没 `TerminalStop`）替代 `AF_UNIX` 套接字与嵌套 `bwrap` | `rax_runtime/context.py`、`rax_runtime/executor.py` |
| [`robodojo-behavior/native:services/controller/{frontend,gateway}.py`](https://github.com/robot-agent-exploration/rax/tree/16e75db0c849f834e8fb8fc13c637192c0ed3c76517dd8/services/controller) | 去除 `AF_UNIX`、`owner.lock`、`SIGSTOP` 与外部 CLI 启动器；改为进程内 Loopback Streamable-HTTP MCP（同时兼容 `mcp` 1.x 与 2.x + `uvicorn` 监听 `127.0.0.1:<free_port>/mcp/`），补充 `fs_*` 与 `run_offline_python` 弥补被禁的 `shell_tool` | `policy.py`、`rax_runtime/mcp_server.py`、`rax_runtime/workspace_tools.py`、`rax_runtime/bridge.py` |
| [`robodojo-behavior/native:services/controller/gemini.py`](https://github.com/robot-agent-exploration/rax/blob/16e75db0c849f834e8fb8fc13c637192c0ed3c76517dd8/services/controller/gemini.py) | 移除 OpenRouter 直连与外部 API Key；将 `vlm_generate` 与 Exam 终局核验全部路由至宿主计费的 `api.model.call` | `rax_runtime/vlm.py` |
| [`docs/REAL_ROBOT_ADAPTATION.md`](https://github.com/robot-agent-exploration/rax/blob/db744f5950582c7c301f249192c0ed3c76517dd8/docs/REAL_ROBOT_ADAPTATION.md) 与 `services/behavior/tools.py` | 运行时自省 `api.policy_available_keys`、`view/{description,arms,chassis,kinematics}` 与 `other_robots`，动态覆盖超市/厨房/实验室全部本体；严格采用 RoboRSIBench 的 **OpenCV 光学系**（`+X` 右、`+Y` 下、`+Z` 前，绝不做 OmniGibson USD 的 `-Y/-Z` 翻转）并落实纯 `[vx, 0]`/`[0, wz]` A* 导航与停车校验 | `rax_runtime/embodiment.py`、`rax_runtime/scene.py`、`rax_runtime/motion.py`、`rax_runtime/navigation.py` |
| [`real/rainbow:services/skill_library.py`](https://github.com/robot-agent-exploration/rax/blob/36c926cac11c8cb6563b899f180b9b05f412fb3a/services/skill_library.py) | 完整移植 7 节 `SKILL.md` + `### Perception checkpoints` + `def main(ctx)` + `evidence/runs.jsonl`（8 字段、`verified` 需 >=2 次无人值守成功、单图 <=400 kB）静态校验，去除嵌套 `.git` 依赖，并结合作用域相对路径 `frozen-manifest.sha256` 与多父目录 Transfer 技能聚合 | `rax_runtime/skills.py`、`rax_runtime/memory.py` |

### 智能体如何感知与控制本体

- **相机与深度**：`robot_observe` 同帧读取全部授权相机、米制深度、光学位姿与机器人状态，将全分辨率 `<cam>.png`、uint16 毫米 `<cam>_depth.png` 与 `meta.json`（含内参 `K` 与 `T_odom_opt`）落盘到 `$HOME/rax_ephemeral/frames/<frame_id>/`，并向 Codex 内联返回长边 <=640 px 的缩略图及 `preview_scale`。当场景无标定 RGB-D 相机（如纯 RGB 任务）时，`robot_pixel_to_position` 自动从工具列表隐藏且拒绝伪造调用。
- **特殊传感器与导航地图**：题面文档提及且获授权的特殊路径（如超市 A5 的 `sensor/scanner/result` 或 `sensor/navigation/map`）通过 `robot_read_sensor` 读取。仅当 `view/chassis`、`sensor/navigation/map` 与 `navigation.map` 同时可用时，才开放 `robot_base_is_free` 与 `robot_base_navigate`。
- **机械臂、夹爪与副本体**：`robot_plan_ee` 与 `robot_plan_motion` 委托给 `api.robot.plan_ee` / `api.robot.plan_motion`（静态场景避障），对外统一使用 `odom` 帧 TCP 位姿（内部自动换算 `tcp2ee` 与 `env_from_odom`）。`robot_execute_plan` 执行前核验起点漂移（`<= 0.08 rad`），执行后检查收敛误差（`<= 0.02 rad`）。`robot_step_joints` 支持局部微调及 `other_robots` 副本体（如实验室灵巧手/移液枪）控制。

## 核对一次运行

- **计量核验**：查看场景输出目录下的 `model-usage.json`。Codex 编码回合、`vlm_generate` 与终局看图核验全部计入 `by_source.gateway`；`by_source.policy` 应为空（零绕过网关的外部请求）。
- **冻结防篡改与 Transfer 溯源**：核对 Playground 交卷后已生成 `skills/<scoped>/rax/frozen-manifest.sha256`（采用作用域相对路径同时覆盖 `skills/.../rax/` 与成对的 `lessons/.../rax/`，确保 Transfer `compose_experience` 组合后依然有效）。Exam 下篡改任意 1 字节都会触发 `RuntimeError("Frozen RAX experience changed ...")`。Transfer B1 运行后，通过 `verification` 与 `coding.tool` 事件确认未误跑前置控制器且通过 `run_controller(skill_slug=...)` 实际调用了继承技能。
- **洁净快照核验**：确认快照中零符号链接、零 `.git` 目录。

**2026-12-30 接入记录**　上游子模块锁定 `db744f5`（`robot-agent-exploration/rax@main`），协议参考 `robodojo-behavior/native@16e75db` 与 `real/rainbow@36c926c`。在 RoboRSIBench 插件根目录执行下列只读复核命令：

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
