# RPent 接入 RoboRSIBench

[Policy Library](README.md) · [English](rpent.md)

> **状态**：已实现并完成验证（`v1.0`）。`policy/rpent/` 运行时、锁定的 `RLinf/RPent` 上游子模块（`c288907`）、打包元数据与 CPU 单元测试套（`tests/policy_rpent`）已全部落地。

RPent（[Recursive Physical Agent](https://github.com/RLinf/RPent)）是 RoboRSIBench 的可选策略适配。本接入严格忠实于上游 RPent 默认的 `tools` 模式（`--policy-mode tools`），直接复用上游 `rpent` 的进程内 `HttpMcpServer`、`Toolkit`、`WorldMapQueries`、OpenCV 光学系 RGB-D 几何套件（`components.tools.rgbd`）以及三层结构化 Markdown 记忆库（`MEMORY.md`、`global/`、`task-family/`、`task-specific/`）。

> 运行策略会通过评测宿主调用 Codex，可能产生费用。探索与记忆整理会话均经 `api.model.open` 与 `api.model.coding` 发起，Codex 用量完整计入 `by_source.gateway`。若在 `ports.json` 中启用了可选的运维托管 SAM3 服务，每次分割推理都会通过 `api.model.request` 计入 `by_source.policy`。只看调度计划时使用 `plan`。

## 检查版本与入口

完成[安装与预检](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/install/)后，从 RoboEvolve 根目录运行。初始化锁定的 RPent 子模块并安装纯 CPU 轻量依赖。由于上游 `rpent/planner/base.py` 将 `pydantic_ai` 保护在 `if TYPE_CHECKING:` 中，策略进程可直接 `import rpent.*` 与 `components.tools.rgbd.*`，**无需安装 `rpent[planner]` 中的重型外部依赖（如 `pydantic-ai`、`openai-codex`、`claude-agent-sdk`、`torch` 或任何 VLA 服务）**。

```bash
bench=plugin/RoboRSIBench
git submodule update --init -- "$bench"
git -C "$bench" submodule update --init -- policy/rpent/upstream
git -C "$bench/policy/rpent/upstream" rev-parse HEAD
python -m pip install -e "./$bench[rpent]"
roborsibench plan --protocol direct --scene supermarket --target A1
```

核对输出中的上游提交为 [c288907](https://github.com/RLinf/RPent/tree/c2889077e36d47714245a81f04c0f5759c155001)（`main` 分支，Apache-2.0）。入口 `policy/rpent/policy.py` 导出 `Policy(BasePolicy)`。将 `plugin/RoboRSIBench/policy/rpent` 传给 `--policy`，并保留 `upstream/`、`rpent_runtime/`、`prompts/` 与可选的 `ports.json`。

无需仿真器或 API 密钥，即可运行 CPU 单元测试套验证适配器链路：

```bash
pytest "$bench/tests/policy_rpent"
```

## 可选 SAM3 视觉服务（忠实于原生 RPent）

上游 RPent 原生内置了 RGB-D 工具套件（`components/tools/rgbd/`），同时包含纯标定 RGB-D 的 `back_project`（`robots/metaworld` 使用）以及基于 `Segmenter` 协议的 SAM3 `segment`（`robots/{libero,robodojo,dual_franka}` 使用）：

- **默认模式（零外部 GPU 服务）**：若 `policy/rpent/ports.json` 不存在或未配置 `sam3`，适配器自动隐藏 `segment`，仅使用纯标定 RGB-D 反投影（`back_project`、`sample_world_xyz`、`query_world_map`）开箱即跑。
- **启用 SAM3 模式**：由操作员手动启动 SAM3 服务（可直接复用 [ASPIRE](aspire_zh.md) 中的 `services/start.sh sam3`），并在 `policy/rpent/ports.json` 登记端口：

```json
{
  "sam3": 8114
}
```

检测到 `sam3` 后，`RoboRSIBenchSam3Segmenter` 按上游 `Segmenter` 协议自动激活原生 `components.tools.rgbd.segment`，并通过 `api.model.request(role="vision", model="sam3").attempt()` 将每次分割请求记入 `by_source.policy`。

## 运行 Zero-shot、Direct 与 Transfer

准备好[录制环境](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/runs/)和宿主网关后，选择新的输出路径：

```bash
# Direct：Playground（6000 步，按 Seed 探索 + 结算后整理记忆）-> Exam（2000 步）
roborsibench run --protocol direct --scene supermarket --target A1 \
  --policy plugin/RoboRSIBench/policy/rpent \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/rpent-direct-a1"
roborsibench inspect "$PWD/runs/rpent-direct-a1/direct/supermarket"

# Transfer 预览与运行（自动只读聚合 A1 + A2 继承的 lessons/*/rpent/ 记忆）
roborsibench plan --protocol transfer --scene supermarket --target B1
roborsibench run --protocol transfer --scene supermarket --target B1 \
  --policy plugin/RoboRSIBench/policy/rpent \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/rpent-transfer-b1"
```

## 从上游流程到评测节点

RoboRSIBench 宿主模型网关（`core/interface/model.py`）在传入 `mcp_url` 时默认 `mcp_name="rpent"`，与上游 `HttpMcpServer`（`SERVER_NAME = "rpent"`，监听 `127.0.0.1:<free_port>/mcp/` 的无状态 Streamable-HTTP，零 `AF_UNIX`、零子进程）天然对接。

忠实于上游 `rpent/cli/main.py` 与 `rpent/cli/policy.py`（明文规定仅 `--policy-mode tools` 支持 `--explore` 与三层记忆库，`--policy-mode code` 禁用记忆与探索），本适配聚焦原生 `tools` 模式并设置 `action_model_available=False`（零 VLA）。

```mermaid
flowchart TD
    P["Policy.interact() 读取 5 份平台文档并自省本体"] --> Q{"评测阶段"}
    Q -->|Playground| C["打开常驻只读 rpent-curator 会话句柄"]
    C --> W["按 Seed 探索：打开 rpent-explorer 句柄 + fresh HttpMcpServer"]
    W --> R["api.model.coding(handle, mcp_url, mcp_name=rpent, stop_on_finalizing=True)"]
    R -->|Agent 调用 finish| D["结算 api.done / give_up (seed_mode=random, include_settled_attempt=True)"]
    R -->|STEP_LIMIT / WALL_LIMIT| T["截获终局码并进入 finalizing 收尾窗口"]
    D --> U["更新历史最佳 chosen 代数 + .cache/rpent-continuation.json"]
    U --> M["1 轮 rpent-curator 输入真实 settlement.score -> 写 memory_inbox -> memory.merge_memory()"]
    T --> M
    M -->|仍有预算且未达 max_seeds| W
    M -->|结束练习| F["seal_manifest() 写 frozen-manifest.sha256 -> submit(**chosen)"]

    Q -->|Exam| V["校验全部 lessons/**/rpent/frozen-manifest.sha256 + 聚合父任务 MEMORY.md"]
    V --> E["打开只读 rpent-exam 句柄 + fresh HttpMcpServer（无任何写工具）"]
    E --> X["api.model.coding(handle, mcp_url, mcp_name=rpent, stop_on_finalizing=True)"]
    X -->|Agent 调用 finish| S["二次校验冻结清单 -> api.done / give_up(declaration_source='agent')"]
    X -->|STEP_LIMIT 未声明| FR["读取冻结 observation_ref -> 同句柄 1 轮复核 -> api.done / give_up"]
```

### 为什么要把 Playground 拆成「按 Seed 探索 + 结算后整理」？

1. **真实分数归因，防止盲写假经验**：原生 RPent 环境在中途随时返回 `solved()` 真值；而 RoboRSIBench Playground 只有在调用 `api.done`/`api.give_up` 结算后才返回真实 `settlement["score"]`。每次结算后把真实得分喂给 1 轮轻量只读 `rpent-curator`（`STEP_LIMIT` 后亦可在 `finalizing` 窗口内运行），再由宿主调 `memory.merge_memory()` 入库，彻底杜绝把 `score=0` 的假成功写进记忆库。
2. **天然规避 `HttpMcpServer` 锁死闭包**：上游 `build_mcp_server` 在收到一次 `finish` 返回后会将局部闭包 `finished` 永久置为 `True`。每个 Playground seed 启停独立的 fresh `HttpMcpServer`，既避免跨 seed 拒接，又在 Exam 保留了宣布完结后禁止再动机械臂的天然护栏。
3. **满足 `stop_on_finalizing=True` 的宿主硬约束**：`core/exam/exam.py` 要求 `stop_on_finalizing=True` 必须搭配先经 `api.model.open()` 拿到的显式 `handle`，才能在 `STEP_LIMIT` 触发时安全中断探索回合或切入同句柄末帧复核。

### 三大磁盘隔离区与记忆权限加固

上游 `MemoryManager` 存在三处与沙盒/多父节点不兼容的问题：相对路径解析指向只读的 `get_repo_root()`、`_authorize(..., write=True)` 对记忆目录外路径无条件放行，以及把 `_internal/{merge.lock, inbox/, merged/, conflicts/}` 直接写在记忆根目录内。`RoboRSIBenchMemoryManager` 继承上游 `MemoryManager`，100% 保留其 YAML frontmatter 校验、规范 ID 去重、证据计数、`merge_memory()` 与 `rebuild_index()`，同时根治全部三处隐患：

| 区域 | 磁盘路径 | Playground / Exam 权限 | 进快照？ | 存放内容 |
| --- | --- | --- | --- | --- |
| 持久 3 层记忆库 | `<workspace>/<scoped_lessons>/rpent/` | 仅经 `merge_memory()` 发布 / **只读 + SHA-256 校验** | 是（`lessons/`） | `MEMORY.md`、`global/*.md`、`task-family/*.md`、`task-specific/*.md`、`frozen-manifest.sha256` |
| 宿主平台输入 | `<workspace>/prompts/`、`<workspace>/resources/` | 只读 / 只读 | 否 | 五份平台文档（`protocol`、`instruction`、`environments`、`embodiments`、`sensors`）、`task.json`、公开参考图 |
| 单局临时运行区 | `$HOME/rpent_ephemeral/`（`TMPDIR`） | 可写 / 可写 | **否** | `session_<gen>/`（`EnvState` PNG 与滚动清理的 `world_xyz.npy`）、`memory_internal/`（`merge.lock`、`inbox/`、`merged/`、`conflicts/`）、`notes/` |

断点续传元数据存于 `.cache/rpent-continuation.json`（由 `SOURCE_IGNORED` 排除在快照外）。工作区严禁任何符号链接。在 Transfer（`A1 + A2 -> B1`）中，`RoboRSIBenchMemoryManager` 自动发现 `compose_experience` 下的全部继承目录 `lessons/**/rpent/`，逐一校验 `frozen-manifest.sha256`，并合成统一只读记忆索引供 `read_text_file` 检索。

### 阶段权限与可调参数

| 阶段 | 开放的 MCP 工具 | 达到预算边界时 |
| --- | --- | --- |
| Playground | `read_text_file`、`list_dir`、`finish`、`observe`、`sample_world_xyz`、`query_world_map`、`back_project`、可选 `segment`、按本体动态门控的运动/导航/扫码工具 | `STEP_LIMIT`/`WALL_LIMIT` 借 `stop_on_finalizing=True` 中断探索回合；常驻只读 `rpent-curator` 在 `finalizing` 窗口完成最后一轮记忆整理与 `merge_memory()`，写入 `frozen-manifest.sha256` 后以历史最高分 `submit(**chosen)` |
| Exam | 上述只读记忆、感知与本体控制工具 + `finish`（**零写工具**；`MemoryManager` 拒绝一切写入） | 撞上 `STEP_LIMIT` 时拉取冻结 `observation_ref`，在同一 `rpent-exam` 句柄发起 1 轮末帧复核，确保模型自主声明 `done` 或 `give_up`（`declaration_source="agent"`） |

支持的 `policy.params` 参数：`max_seeds`（默认 `6`）、`mcp_tool_timeout_s`（默认 Playground `600` / Exam `300`）、`keep_last_depth_steps`（默认 `4`，供 `EnvState.prune_artifacts` 裁剪）、`summary_seconds`（默认 `60`）、`wall_seconds`。

## 适配记录与源码对照

以下路径相对于 `policy/rpent/`。`rpent_runtime/__init__.py` 将 `upstream/` 加入 `sys.path` 并断言 `Path(rpent.__file__).resolve().parent == SOURCE / "rpent"`。

| 上游依据 | RoboRSIBench 的改动与原因 | 本地实现 |
| --- | --- | --- |
| [`rpent/planner/utils/http_mcp_server.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/planner/utils/http_mcp_server.py) | 在 `mcp 1.x` 上原样复用 `HttpMcpServer`（`SERVER_NAME = "rpent"`，`127.0.0.1` 无状态 Streamable-HTTP），在 `mcp>=2.0` 上提供复用上游 `mcp_result` 与 `finish_payload` 的透明兼容层；Playground 每个 seed 启停新实例以规避单次 `finished = True` 锁死闭包 | `rpent_runtime/worker.py` |
| [`rpent/tools/toolkit.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/tools/toolkit.py) 与 `common.py` | 子类化 `RoboRSIBenchToolkit(Toolkit)` 并设 `action_model_available=False`（零 VLA）；在 `SyncBridge` 拦截 7 类终局 `ToolError`，防止上游 `except Exception` 吞掉终局码或在冻结场景二次调 `get_env_state()` | `rpent_runtime/toolkit.py`、`rpent_runtime/bridge.py` |
| [`rpent/tools/world_coordinates.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/tools/world_coordinates.py) 与 [`rpent/spatial/projection.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/spatial/projection.py) | 原样 `import`。直接用原生 `world_from_depth(..., camera_axes="opencv")` 对齐 RoboRSIBench OpenCV 相机，免费获得批量 256 像素 `sample_world_xyz` 与包围盒 `query_world_map` | `rpent_runtime/scene.py`、`rpent_runtime/toolkit.py` |
| [`components/tools/rgbd/`](https://github.com/RLinf/RPent/tree/c2889077e36d47714245a81f04c0f5759c155001/components/tools/rgbd) | 原样 `import`（`back_project`、`segment`、`ObservationProvider`）；当 `ports.json["sam3"]` 存在时通过带计量的 `RoboRSIBenchSam3Segmenter` 自动激活原生 `segment` | `rpent_runtime/scene.py`、`rpent_runtime/sam3.py`、`rpent_runtime/toolkit.py` |
| [`rpent/memory/manager.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/memory/manager.py) | 子类化 `RoboRSIBenchMemoryManager`：读写严格白名单、`_internal/` 迁至 `$HOME/rpent_ephemeral/memory_internal/`、支持 Transfer `lessons/**/rpent/` 多父节点聚合与 `frozen-manifest.sha256` 封存校验 | `rpent_runtime/memory.py` |
| [`rpent/session/base.py`](https://github.com/RLinf/RPent/blob/c2889077e36d47714245a81f04c0f5759c155001/rpent/session/base.py) | 原样 `import`，`output_dir` 重定向到 `$HOME/rpent_ephemeral/session_<gen>` 并通过 `prune_artifacts` 滚动清理旧深度数组 | `rpent_runtime/scene.py` |
| [`rpent/prompt/`](https://github.com/RLinf/RPent/tree/c2889077e36d47714245a81f04c0f5759c155001/rpent/prompt) | 复用上游提示词构建器，仅覆写 `workflow.success` 与 `explore` 段落以移除原生 `solved()` 真值假设并注入步数/时间预算与平台文档 | `prompts/`、`rpent_runtime/prompts.py` |
| `robots/*`（替换） | 握手后自省 `api.policy_available_keys` 统一适配超市/厨房/实验室 4 本体：处理 Lab UR5e 2F-85 夹爪极性反转（驱动 `0=open, 0.8=closed` vs 实测 `0=closed, 1=open`）、辅助臂 `other_robots` 移液枪、A* 纯 `[vx, 0]`/`[0, wz]` 导航与超市扫码枪 | `rpent_runtime/embodiment.py`、`rpent_runtime/motion.py`、`rpent_runtime/navigation.py` |

### 智能体如何感知与控制本体

- **RGB-D 与 3D 查询**：`observe` 同帧采集全部授权相机与状态，将对齐的 `world_xyz.npy` 落盘到 `$HOME/rpent_ephemeral/`。`sample_world_xyz`、`query_world_map` 与 `back_project` 均为零步数只读查询。若 `ports.json` 配有 `sam3`，原生 `segment` 工具自动激活并返回掩码对应的 3D 坐标与标注图。
- **按本体门控的运动控制**：`plan_ee` 与 `plan_motion` 先零步数预检并缓存 `plan_id`，再由 `execute_plan(plan_id)` 经 `api.action` 执行。`move_gripper` 统一归一化 ALOHA 与 UR5e 2F-85 的开合方向。`move_aux_joints`、`navigate_to`/`drive_base` 与 `read_scanner` 仅在当前场景授予对应能力时动态注册。

## 核对一次运行

- **计量核验**：查看场景输出目录下的 `model-usage.json`。Codex 探索与整理会话均计入 `by_source.gateway`；未配 SAM3 时 `by_source.policy` 应为空，启用 SAM3 时每次分割调用均准确记入 `by_source.policy`。
- **记忆完整性与洁净快照**：确认 Playground `submit()` 后已生成 `lessons/<scoped>/rpent/frozen-manifest.sha256`，`lessons/` 下零 `_internal/` 残留、零符号链接，且 Exam 中修改任意继承记忆文件会触发 `RuntimeError`。
- **自主交卷核验**：确认 `report.json` 中 `declaration_source == "agent"`，包括触发 `STEP_LIMIT` 后经末帧冻结复核提交的局次。

**2026-12-30 验证记录**　上游子模块锁定 `c2889077e36d47714245a81f04c0f5759c155001`（`RLinf/RPent@main`，Apache-2.0），`tests/policy_rpent` 全部 11 项 CPU 单元测试均在无仿真器与无 API 密钥环境下通过。可在 RoboRSIBench 插件根目录运行以下只读复核命令：

```bash
git rev-parse HEAD:policy/rpent/upstream
git -C policy/rpent/upstream rev-parse HEAD
python -c "import policy.rpent.rpent_runtime as r; print(r.UPSTREAM_RPENT_PKG)"
pytest tests/policy_rpent
```
