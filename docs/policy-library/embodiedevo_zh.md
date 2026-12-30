# EmbodiedEvo 接入 RoboRSIBench

[Policy Library](README.md) · [English](embodiedevo.md)

> **状态**：已实现并完成验证（`v1.0`）。`policy/embodiedevo/` 运行时、锁定的 `Einsia/EmbodiedEvo` 子模块（`2c0c1a1`）、`.roborsibench_ipc/` 协议、打包元数据与 CPU 单元测试套（`tests/policy_embodiedevo`）已全部落地。

> **上游开源协议提示**：截至提交 [`2c0c1a1`](https://github.com/Einsia/EmbodiedEvo/tree/2c0c1a17a684744b5ea8f97022151e8cfba80230)，`Einsia/EmbodiedEvo` 仓库尚未选定项目级开源许可证（上游 `README.md` 注明：*"A project-wide license has not yet been selected"*）。本接入仅以 Git 子模块指针（`policy/embodiedevo/upstream`）引用上游提交，不将上游源码拷贝进本仓库历史；在对外公开发行或商业分发包含该适配器的版本前，请务必确认或取得上游正式开源授权。

EmbodiedEvo（[`Einsia/EmbodiedEvo`](https://github.com/Einsia/EmbodiedEvo)，arXiv:2610.18867v2）是 RoboRSIBench 的纯编程智能体（Agent-as-Policy）策略适配。本策略**无需任何外部 GPU 视觉服务、无需抓取检测模型、无需 VLA 权重**。单个持久 Codex 会话在工作区 Shell 中用 `PIL` / `numpy` 离线分析无损 PNG 观测图像，通过 `python3 scripts/env.py exec submission/solution.py [--include ...]` 提交增量分段控制脚本，在持久化受限 Python 命名空间内严格调用 4 个原生 L1 原语（`get_instruction`、`get_observation`、`step`、`reset`），并在 Playground 中边探索边沉淀可复用 `skills/` 与 `lessons/`，随后冻结为只读供 Exam 复用。

> 运行策略会通过评测宿主调用 Codex，可能产生费用。单个持久编程会话经 `api.model.open` 与 `api.model.coding` 发起（**不传 `mcp_url`**，从而完整保留 Codex 原生 `shell_tool` 与 `bwrap --ro-bind` `readonly_paths`），100% 用量计入 `by_source.gateway`。只看调度计划时使用 `plan`。

## 检查版本与入口

完成[安装与预检](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/install/)后，从 RoboEvolve 根目录运行。初始化锁定的 EmbodiedEvo 子模块并安装极简纯 CPU 依赖（`numpy`、`pillow`）。**无需启动外部 GPU 服务、无需 Docker-in-Docker、无需 `ports.json`。**

```bash
bench=plugin/RoboRSIBench
git submodule update --init -- "$bench"
git -C "$bench" submodule update --init -- policy/embodiedevo/upstream
git -C "$bench/policy/embodiedevo/upstream" rev-parse HEAD
python -m pip install -e "./$bench[embodiedevo]"
roborsibench plan --protocol direct --scene supermarket --target A1
```

核对输出中的上游提交为 [2c0c1a1](https://github.com/Einsia/EmbodiedEvo/tree/2c0c1a17a684744b5ea8f97022151e8cfba80230)（`main` 分支）。入口 `policy/embodiedevo/policy.py` 导出 `Policy(BasePolicy)`。将 `plugin/RoboRSIBench/policy/embodiedevo` 传给 `--policy`，并保留 `upstream/`、`embodiedevo_runtime/` 与 `prompts/` 同目录共存。

无需仿真器或 API 密钥，即可运行 CPU 单元测试套验证适配器：

```bash
pytest "$bench/tests/policy_embodiedevo"
```

## 运行 Zero-shot、Direct 与 Transfer

准备好[录制环境](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/runs/)和宿主网关后，选择新的输出路径：

```bash
# Direct：Playground（6000 步，单次连续会话 + reset 真实得分结算）-> Exam（2000 步）
roborsibench run --protocol direct --scene supermarket --target A1 \
  --policy plugin/RoboRSIBench/policy/embodiedevo \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/embodiedevo-direct-a1"
roborsibench inspect "$PWD/runs/embodiedevo-direct-a1/direct/supermarket"

# Transfer 预览与运行（经 bwrap --ro-bind 只读挂载继承的 A1 + A2 skills/ 与 lessons/）
roborsibench plan --protocol transfer --scene supermarket --target B1
roborsibench run --protocol transfer --scene supermarket --target B1 \
  --policy plugin/RoboRSIBench/policy/embodiedevo \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/embodiedevo-transfer-b1"
```

## 从上游流程到评测节点

上游 EmbodiedEvo 依赖 Docker 容器（`--cap-drop ALL`，对 `skills/` 与 `lessons/` 做 `:readonly` bind mount）并通过 `AF_UNIX` 套接字（`session.sock`）与宿主机 Python 执行器通信。

RoboRSIBench 底层已原生支持这一整套工作区范式，**无需 Docker-in-Docker，也无需 `AF_UNIX` 套接字**：
1. **`core/workspace/versions.py`（`EXPERIENCE_DIRS` 与 `_EXPERIENCE_LOCAL`）**：宿主已原生定义 `EXPERIENCE_DIRS = ("skills", "lessons")`，并将 EmbodiedEvo 的全部临时工作区目录（`instruction.md`、`primitives`、`scripts`、`observations`、`submission`、`scratch`、`.roborsibench_ipc`）列入经验快照忽略白名单。
2. **`core/workspace/coding.py`（`readonly_paths`）**：在**不传 `mcp_url`** 的前提下调用 `api.model.coding(handle=..., sandbox="workspace-write", readonly_paths=..., stop_on_finalizing=True)`，既可完整保留 Codex 原生 `shell_tool`、`apply_patch`、`ripgrep` 与离线 `PIL` / `numpy` 看图能力，又能在 Exam 阶段通过 Linux `bwrap --ro-bind` 对 `/workspace/skills`、`/workspace/lessons`、`/workspace/instruction.md`、`/workspace/primitives`、`/workspace/scripts` 和 `/workspace/observations` 施加内核级强制只读保护。
3. **基于 `.roborsibench_ipc/` 的原子文件 IPC**：`bwrap --bind <worktree> /workspace` 让容器内外共享同一实时工作区目录；`scripts/env.py` 通过 `os.replace` 原子写入 `.roborsibench_ipc/req-<id>.json` 并等待 Policy 的 `asyncio` 监听协程原子写回 `res-<id>.json`，100% 复现 `python3 scripts/env.py exec submission/solution.py [--include ...]` 的原生体验与单会话 ~97.6% Prompt Cache 命中率。

```mermaid
flowchart TD
    P["Policy.interact() 读取 5 份平台文档并自省 api.policy_available_keys"] --> W["生成只读 primitives/primitives.md、scripts/env.py 与首帧 observations/000000/"]
    W --> O["打开持久 Codex 句柄 (sandbox=workspace-write)"]
    O --> I["启动 asyncio FileIpcServer 监听 .roborsibench_ipc/"]
    I --> C["api.model.coding(handle, readonly_paths=..., stop_on_finalizing=True)"]
    C --> A["Codex Shell 离线分析 observations/*/current_*.png + 覆写 submission/solution.py"]
    A --> E["python3 scripts/env.py exec submission/solution.py [--include skills/foo.py]"]
    E --> X["InProcessExecutor：上游 interactive.py AST 沙箱 + 持久 _exec_globals + 4 个 L1 原语"]
    X --> S["SyncBridge -> api.action / api.read -> 导出无损 PNG + arrays.npz"]
    S -->|继续迭代| A
    A -->|Playground 调用 reset| R["api.done / give_up (include_settled_attempt=True) -> 回传真实 settlement.score（保留 _exec_globals）"]
    R --> A
    A -->|Playground finish 或触顶| F["原生无门控 SHA-256 hashes() -> frozen-manifest.sha256 -> 清理临时目录 -> submit(**chosen)"]
    A -->|Exam 调用 finish| D["二次校验 SHA-256 -> api.done / give_up(declaration_source='agent')"]
    S -->|Exam 触发 STEP_LIMIT| FR["导出冻结 observation_ref PNG -> 同句柄 1 轮末帧复核 -> api.done / give_up"]
```

### 严格 4 个原生 L1 原语（忠实于上游 `primitives.md`）

上游 `tasks/RoboDojo/Workspace/primitives/primitives.md` 明确将提交代码限制为 **仅 4 个环境原语**（`get_instruction()`、`get_observation()`、`step(action)` 以及仅 Playground 可用的 `reset()`），并明文规定：*"There is no automatic planner or grasp primitive exposed to you."*（不暴露自动规划器或抓取原语；`step(action)` 中的世界系绝对 EE 位姿由底层原生 IK 透明解算，不可解时手臂保持不动）。

本适配在 RoboRSIBench 全部本体上严格守住该原语边界：
- **零额外原语**：不接入 SAM3、不接入 Contact-GraspNet、不接入 VLA，也不向提交代码暴露额外的 `plan_motion` 规划器原语。
- **由 `api.policy_available_keys` 驱动的动态原语面**：启动时由 `embodiment.py` 自省授权键，自动生成只读 `primitives/primitives.md`：
  - **厨房（`aloha-agilex`）**：双臂 Joint 或世界系 EE Pose `step(action)`（EE 目标内部透明经 RoboRSIBench 原生 EE/IK 解算），夹爪统一归一化为 `0=闭合、1=张开`。
  - **超市（`aloha-agilex-mobile`）**：双臂 + 差速底盘速度 `[vx, 0]` / `[0, wz]`，并在获授权时于 `get_observation()` 如实暴露 `sensor/navigation/map` 与 `sensor/scanner/result`。
  - **实验室（`autobio-ur5e-2f85` + 辅助移液枪）**：主臂 Joint 或 EE Pose（内部自动归一化 2F-85 驱动 `0=open, 0.8=closed` 与实测 `0=closed, 1=open` 的方向反转）+ `other_robots` 副本体关节目标。

### 工作区布局与原生无门控冻结

| 路径 | Playground / Exam 权限 | 进快照？ | 职责 |
| --- | --- | --- | --- |
| `skills/<scoped>/`、`lessons/<scoped>/` | 可写 / **`bwrap --ro-bind` + SHA-256 校验** | **是**（`EXPERIENCE_DIRS`） | 可复用闭环 `.py` 技能、`.md` 契约、诊断教训与 `frozen-manifest.sha256` |
| `instruction.md`、`primitives/primitives.md`、`scripts/env.py`、`observations/` | `bwrap --ro-bind` 只读（由宿主写观测） | 否（`_EXPERIENCE_LOCAL` + `submit()` 清理） | 阶段规则、动态本体手册、纯 stdlib 文件 IPC 客户端、无损 RGB PNG + `arrays.npz`（移除 MP4/重放开销） |
| `submission/solution.py`、`scratch/`、`.roborsibench_ipc/` | 可写 / 可写 | 否（`_EXPERIENCE_LOCAL` + `submit()` 清理） | 增量控制脚本、离线分析草稿、原子请求/应答队列 |
| `.cache/embodiedevo-continuation.json` | 可写 / 无 | 否（`SOURCE_IGNORED`） | 断点续传状态（`chosen`、`generation`、`seed`），供 `roborsibench resume` 使用 |

严格复刻上游 `orchestrator/session_runner.py` 的**原生无门控冻结**：Playground 结束时不加额外的人为 AST/副作用阻断筛选器，`submit()` 拒绝任何符号链接，调用上游 `orchestrator.files.hashes()` 计算 `skills/<scoped>/` 与 `lessons/<scoped>/` 全量 SHA-256 写入 `frozen-manifest.sha256`，防御性清理 `_EXPERIENCE_LOCAL` 临时目录后提交 `submit(**chosen)`。

## 适配记录与源码对照

以下路径相对于 `policy/embodiedevo/`。`embodiedevo_runtime/__init__.py` 将 `upstream/` 加入 `sys.path` 并断言 `simulators/interactive.py` 来源一致。

| 上游依据 | RoboRSIBench 的改动与原因 | 本地实现 |
| --- | --- | --- |
| [`simulators/interactive.py`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/simulators/interactive.py) | 原样 `import`（`NUMPY`、`SAFE_BUILTINS`、`numerical_import`、`validate_snippet`），运行于进程内持久执行器（跨提交与 Playground reset 均保留 `_exec_globals`），并以 `sys.settrace` 壁钟超时替代主线程 `SIGALRM` | `embodiedevo_runtime/executor.py` |
| [`orchestrator/files.py`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/orchestrator/files.py) | 复用 `hashes()`（拒绝软链接并算全量 SHA-256）、`write_json()` 与 `capture_writable_changes()` 实现原生无门控冻结与 Exam 防篡改校验 | `embodiedevo_runtime/workspace_mgr.py` |
| [`orchestrator/session_client.py`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/orchestrator/session_client.py) | 保留完全一致的 CLI 命令集（`exec [--include ...]`、`status`、`observe`、`instruction`、`reset`、`finish`）、`source_snapshot()` 路径白名单与非幂等防重试机制；将 `AF_UNIX` 传输层替换为 `.roborsibench_ipc/` 原子文件交换，并为 `finish` 补充 `--status done\|give_up --reason` | `embodiedevo_runtime/env_client_src.py`、`embodiedevo_runtime/ipc_server.py` |
| [`simulators/robodojo_api.py`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/simulators/robodojo_api.py) 与 [`primitives.md`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/tasks/RoboDojo/Workspace/primitives/primitives.md) | 严格保持 4 个原生 L1 原语不变，按 `api.policy_available_keys` 动态适配 4 本体观测、EE/Joint/Chassis/Aux 动作与 `primitives/primitives.md` | `embodiedevo_runtime/embodiment.py`、`embodiedevo_runtime/primitives.py`、`embodiedevo_runtime/bridge.py` |
| [`playground.md`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/tasks/RoboDojo/Workspace/playground.md) 与 [`test.md`](https://github.com/Einsia/EmbodiedEvo/blob/2c0c1a17a684744b5ea8f97022151e8cfba80230/tasks/RoboDojo/Workspace/test.md) | 保留增量分段执行、ASCII 原因注释、`--include` 复用与即时写 `skills/`/`lessons/` 纪律；适配步数预算、Exam 零真值视觉核验（`finish --status done`）、Transfer 多父目录路径，并移除 `replay.py` 压制 MP4 开销 | `prompts/playground.md`、`prompts/exam.md`、`embodiedevo_runtime/observations.py`、`policy.py` |

## 核对一次运行

- **计量核验**：查看场景输出目录的 `model-usage.json`。全部 Codex 调用计入 `by_source.gateway`，`by_source.policy` 应为空。
- **内核级只读冻结与洁净快照**：确认 Playground `submit()` 后已生成 `skills/<scoped>/frozen-manifest.sha256` 与 `lessons/<scoped>/frozen-manifest.sha256`，快照中零 `_EXPERIENCE_LOCAL` 临时目录残留、零符号链接；Exam 下同时由 `bwrap --ro-bind`（`readonly_paths`）与前后 SHA-256 校验保证不可篡改。
- **自主交卷核验**：确认 `report.json` 中 `declaration_source == "agent"`，包含触发 `STEP_LIMIT` 后走末帧冻结复核的局次。

**2026-12-30 验证记录**　上游子模块锁定 `2c0c1a17a684744b5ea8f97022151e8cfba80230`（`Einsia/EmbodiedEvo@main`；对外公开发布前请核实上游许可证），`tests/policy_embodiedevo` 全部 5 项 CPU 单元测试在无仿真器与无 API 密钥环境下通过。可在 RoboRSIBench 插件根目录执行下列只读复核命令：

```bash
git rev-parse HEAD:policy/embodiedevo/upstream
git -C policy/embodiedevo/upstream rev-parse HEAD
python -c "import policy.embodiedevo.embodiedevo_runtime as e; print(e.UPSTREAM_INTERACTIVE)"
pytest tests/policy_embodiedevo
```
