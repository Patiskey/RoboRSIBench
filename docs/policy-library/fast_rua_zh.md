# Fast-RUA 接入 RoboRSIBench

[Policy Library](README.md) · [English](fast_rua.md)

> **状态**：已实现并完成验证（`v1.0`）。`policy/fast_rua/` 运行时、锁定的 `roboterax/Fast-RUA` 子模块（`5c2f02c`）、本地服务启动脚本、打包元数据与 CPU 单元测试套（`tests/policy_fast_rua`）已全部落地。

Fast-RUA（[`roboterax/Fast-RUA`](https://github.com/roboterax/Fast-RUA)，arXiv:2612.06021v3）是 RoboRSIBench 的开源实时后训练 Robot-Use Agent（RUA）策略适配。与依赖前沿闭源 API 做测试时进化的策略不同，Fast-RUA 在本地通过 vLLM（配合可选 DFlash2 投机解码实现 `<1 s` 非思考响应）托管专用开源后训练权重（`Fast-RUA-27B-Real` / `Fast-RUA-27B-RL` / `Fast-RUA-Qwen4-35B-A3B-SFT`），结合上游自带的 3D 感知持久化 Python REPL 底座（`rua_harness`）与共享 SAM3 分割服务（`sam3_server.py`）完成闭环操控。

> **科学汇报口径声明（原生 Zero-shot vs 可选 RSI 扩展）**：**原生 Fast-RUA 本身不具备测试时递归自我改进（Test-Time RSI）能力**——它的能力提升来自离线简洁非思考 SFT（配合 50:50 思考 VQA 协同训练）与在线仿真 GRPO RL，推理部署时权重冻结且无跨 Episode 记忆。因此 `policy/fast_rua/` 通过 `policy.params.mode` 严格区分两种模式：
> - `"zero_shot"` *（默认 · 100% 忠实原生基线）*：纯冻结开源权重零样本评测，不做任何外置 Playground 复盘；
> - `"self_curate"` *（可选 · Direct / Transfer RSI 扩展）*：利用 Fast-RUA 50:50 VQA 协训保留下来的同一权重 `enable_thinking=True` 思考能力，在 Playground 每次结算拿到真实 `score` 后自复盘提炼 Markdown 技能卡，注入 Fast-RUA 原生自带的 `## Task-specific skill` 槽位（全程零闭源 API）。使用该模式的评测结果须在榜单中明确标注为 `Fast-RUA (self_curate)`。

> **同名项目消歧（`roboterax/Fast-RUA` vs `fast-rua/ORA`）**：本接入对应 **`roboterax/Fast-RUA`**（清华 IIIS / 星动纪元 RobotEra，后训练 `<1 s` 开源权重 + `rua_harness`，arXiv:2612.06021v3），与 **`fast-rua/ORA`**（UCSD Hao AI Lab，免训练模块化 TypeScript + Python 脚手架，arXiv:2612.45193）毫无从属关系；后者将留作未来独立策略目录 `policy/ora/`。

> 本地 `vllm` 与 `sam3` 服务均独立于宿主 Codex 网关运行，本适配强制通过 `api.model.request(...).attempt()` 上报每次调用与全部 4 项 Token 计数器（`input_tokens`、`output_tokens`、`cached_input_tokens`、`reasoning_tokens`），全量计入 `by_source.policy`。只看调度计划时使用 `plan`，无需启动 GPU 服务。

## 检查版本与入口

完成[安装与预检](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/install/)后，从 RoboEvolve 根目录运行。初始化锁定的 Fast-RUA 子模块并安装策略进程的纯 CPU 轻量依赖（严格来自 `harness/requirements.txt` 的 5 个轻量包：`numpy`、`opencv-python-headless`、`pillow`、`httpx`、`pyyaml`——**策略进程内无需安装 `torch`、`vllm` 或 `verl`**）。

```bash
bench=plugin/RoboRSIBench
git submodule update --init -- "$bench"
git -C "$bench" submodule update --init -- policy/fast_rua/upstream
git -C "$bench/policy/fast_rua/upstream" rev-parse HEAD
python -m pip install -e "./$bench[fast_rua]"
roborsibench plan --protocol zero-shot --scene kitchen --target A1
```

核对输出中的上游提交为 [5c2f02c](https://github.com/roboterax/Fast-RUA/tree/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc)（`main` 分支，Apache-2.0）。入口 `policy/fast_rua/policy.py` 导出 `Policy(BasePolicy)`。保留 `upstream/`、`fastrua_runtime/`、`prompts/`、`services/` 与 `ports.json`，模型权重和 GPU 推理虚拟环境放在策略目录之外。

无需 GPU 服务或仿真器，即可运行 CPU 单元测试套验证适配器：

```bash
pytest "$bench/tests/policy_fast_rua"
```

## 手动启动本地 vLLM 与 SAM3 服务

客户端与运维脚本共同读取 `policy/fast_rua/ports.json`，默认 `vllm` 端口 `18080`、`sam3` 端口 `18300`：

```json
{
  "vllm": 18080,
  "sam3": 18300
}
```

评测前由操作员在两个前台 GPU 终端中手动启动以下服务：

1. **本地 vLLM 服务**（RoboRSIBench Exam 主推 **`Fast-RUA-27B-Real`**，因其真机数据更适应主动核验后调用 `finish(status="done")`；也可按需切换 `Fast-RUA-27B-RL` 或超低延迟 MoE `Fast-RUA-Qwen4-35B-A3B-SFT`）。必须启用 `--enable-auto-tool-choice --tool-call-parser qwen3_xml --reasoning-parser qwen3`、`--default-chat-template-kwargs '{"enable_thinking":false}'` 与 `--max-images 48`。追求 `<1 s` 实时延迟使用 `--spec-method dflash`（配 `z-lab/Qwen3.8-27B-DFlash2`），标准并发使用 `none`（注：当前公开 27B 权重不含 MTP head，切勿使用 `mtp`）。
2. **上游 SAM3 服务**（`upstream/harness/services/sam3_server.py`）：将缓存图像的 ViT Trunk 放至 Pinned CPU 内存实现零显存增长，原生支持文本、点、框分割与 SHA-256 图像去重。

```bash
# 终端 1：启动本地 vLLM（Fast-RUA-27B-Real + 可选 DFlash2）
bash plugin/RoboRSIBench/policy/fast_rua/services/start_vllm.sh \
  --model Haodong082399/Fast-RUA-27B-Real --spec-method dflash --gpu 0

# 终端 2：启动上游 Fast-RUA SAM3 服务
bash plugin/RoboRSIBench/policy/fast_rua/services/start_sam3.sh \
  --checkpoint /path/to/sam3.pt --gpu 1

# 终端 3：双服务真实预检（验证 non-thinking 与 thinking 双模式、qwen3_xml 解析与 SAM3 /health）
python plugin/RoboRSIBench/policy/fast_rua/services/check.py
```

## 运行 Zero-shot、Direct 与 Transfer

准备好[录制环境](https://scalelab-evolve.github.io/docs/zh/docs/roborsibench/runs/)并保持上述两个本地服务运行：

```bash
# Zero-shot（默认，100% 纯原生 Fast-RUA 静态权重基线）
roborsibench run --protocol zero-shot --scene kitchen --target A1 \
  --policy plugin/RoboRSIBench/policy/fast_rua \
  --runtime-launcher "$PWD/script/launch/roboevolve-python.sh" \
  --output "$PWD/runs/fastrua-zs-kitchen-a1"
roborsibench inspect "$PWD/runs/fastrua-zs-kitchen-a1/zero-shot/kitchen"

# Direct / Transfer（可选 self_curate RSI 扩展；在配置中设置 policy.params.mode="self_curate"）
roborsibench plan --protocol transfer --scene kitchen --target B1
```

## 从上游流程到评测节点

上游 `rua_harness` 通过两个原生工具（持久化 Python REPL `python(code)` 与 `finish(status, summary)`）在子进程沙盒（`kernel/host.py` 使用 `Popen(..., start_new_session=True)` 与 `AF_UNIX` `socketpair`）中控制会自动判停的仿真器。

在 RoboRSIBench 中，`policy/sandbox.py` 禁止 `setsid`、`setpgid` 与 `AF_UNIX`（原生 `kernel/host.py` 会直接报 `EPERM` 崩溃）；Exam 绝不会在达成目标时自动结束，必须由策略自主调用 `api.done`；相机接口采用 OpenCV 光学系且不提供真值 `robot_mask`。本适配完整保留了 Fast-RUA 的 `robot.*` API、`Camera.from_cv`、`DepthScene`、`Conversation` 以及 `Move`/`Thing` 打印格式，同时彻底解决全部底层冲突：

```mermaid
flowchart TD
    P["Policy.interact() 校验 frozen-manifest.sha256 + 读取 5 份文档与 resources/"] --> S["将首帧 RGB-D 与 resources/ 参考图钉选进 Conversation (images_max=20, images_low=14)"]
    S --> L["MeteredVllmClient POST /v1/chat/completions (enable_thinking=False, tools=[python, finish])"]
    L -->|python(code)| K["InProcessCellKernel (持久 ns + AST 尾表达式 + cell_builtins + sys.settrace)"]
    K -->|robot.find / measure| M["MeteredSam3Client (:18300) + 上游 DepthScene (Camera.from_cv + 近似 robot_mask)"]
    K -->|robot.goto / drive / gripper| A["SyncBridge -> api.robot.plan_ee / plan_motion / api.action"]
    A -->|继续闭环| L
    L -->|finish(status=done 或 give_up)| E{"评测阶段"}
    A -->|Exam 触发 STEP_LIMIT| FR["读取冻结 observation_ref -> 本地 vLLM 1 轮仅开放 finish 终审"]
    FR --> E
    E -->|Exam| X["api.done / api.give_up(declaration_source='agent')"]
    E -->|Playground zero_shot| Z["直接 submit()（不做外置复盘）"]
    E -->|Playground self_curate| SC["结算拿真实 score -> 同 vLLM 切 enable_thinking=True 复盘写 lessons/.../fast_rua/ -> 下一 seed 或封存 submit"]
```

### 磁盘隔离与 KV-Cache 图片窗口对齐

- **持久经验区（仅 `self_curate` 模式写入）**：`<workspace>/<scoped_lessons>/fast_rua/` 存放紧凑 Markdown 任务技能卡（`skills/*.md`，对齐上游 `harness/skills/franka/*.md` 格式）与 `frozen-manifest.sha256`；零符号链接，原生兼容 Transfer `compose_experience` 多父目录聚合。
- **单局临时区**：`$HOME/fastrua_ephemeral/`（`TMPDIR` 与 `guarded_open` 唯一可写的 `cell_scratch/`），永不进入 `Versions.freeze()` 快照。
- **图片窗口对齐**：强制配置 `images_max=20, images_low=14`（严格贴合 Fast-RUA SFT/RL 训练分布且远低于 vLLM `--max-images 48` 上限），首轮相机图与 `resources/` 公开参考图均标为 `pinned=True` 永不裁剪。

## 适配记录与源码对照

以下路径相对于 `policy/fast_rua/`。`fastrua_runtime/__init__.py` 将 `upstream/harness/src` 加入 `sys.path` 并断言 `Path(rua_harness.__file__).resolve().parent == SOURCE / "rua_harness"`。

| 上游依据 | RoboRSIBench 的改动与原因 | 本地实现 |
| --- | --- | --- |
| [`kernel/host.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/kernel/host.py) 与 [`kernel/sandbox.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/kernel/sandbox.py) | 废弃会撞上 seccomp `setsid` 禁令的子进程 `Popen(start_new_session=True)`；改用进程内持久化 `InProcessCellKernel`，原样 `import` 上游 `cell_builtins`（29 模块白名单）并复现 AST 尾表达式求值与 `sys.settrace` 超时看门狗 | `fastrua_runtime/cell_kernel.py` |
| [`vision/cameras.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/vision/cameras.py) 与 [`vision/rgbd.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/vision/rgbd.py) | 原样 `import`。直接调用上游 `Camera.from_cv(name, K, T_world_cam, W, H)` 完成 OpenCV → OpenGL 外参翻转；用腕部 TCP 投影与 `view/kinematics` 连杆胶囊球构造轻量近似 `robot_mask`，保留上游 MAD 深度去噪与持物跟踪 | `fastrua_runtime/adapter.py` |
| [`vision/sam3_client.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/vision/sam3_client.py) 与 [`services/sam3_server.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/services/sam3_server.py) | 原样运行上游 `sam3_server.py`；子类化 `Sam3Client` 为 `MeteredSam3Client`，将每次 `/image` 与 `/segment` 请求经 `api.model.request` 记入 `by_source.policy` | `fastrua_runtime/clients.py`、`services/start_sam3.sh` |
| [`runtime/conversation.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/runtime/conversation.py) 与 [`real/franka/session.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/real/franka/session.py) | 原样 `import`（`Conversation`、`Picture`）。沿用真机 `FrankaSession` 的 `finish(status="done")` 枚举与 `## Task-specific skill` 原生槽位，并补齐 Exam `STEP_LIMIT` 末帧冻结单轮终审 | `fastrua_runtime/worker.py`、`fastrua_runtime/skills.py`、`prompts/` |
| [`benches/pose.py`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/harness/src/rua_harness/benches/pose.py) 与 `robot/{results,proxy}.py` | 原样 `import`（`+X` 前/`+Y` 左/`+Z` 上天然对齐 RoboRSIBench `odom`，完整保留 `Move`/`Grip`/`Thing`/`Blocked`/`Dropped` 文本格式）。将 `goto(dry_run=...)` 映射至 `plan_ee`/`plan_motion`，超市 `drive()` 对接纯 `[vx, 0]`/`[0, wz]` A* 导航 + `nav_map()` + `read_scanner()`，实验室副本体移液枪增补 `move_aux_joints()` | `fastrua_runtime/motion.py`、`fastrua_runtime/navigation.py`、`fastrua_runtime/bridge.py` |
| [`serving/serve_vllm.sh`](https://github.com/roboterax/Fast-RUA/blob/5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc/serving/serve_vllm.sh) | 直接在 `ports.json["vllm"]` 启动本地 vLLM；省去多余一跳 `local_gateway.py`，在 `MeteredVllmClient` 内强制注入 `chat_template_kwargs={"enable_thinking": ...}`、`stream=False` 并上报标准 4 键用量 | `services/start_vllm.sh`、`services/check.py`、`fastrua_runtime/clients.py` |

## 核对一次运行

- **双服务计量核验**：检查场景输出目录的 `model-usage.json`。由于 Fast-RUA 直连本地 vLLM 与 SAM3，`by_source.gateway` 应为空，而 `by_source.policy` 必须完整记录每次 vLLM 推理（`input_tokens`、`output_tokens`、`cached_input_tokens`、`reasoning_tokens` 四键齐全且 `usage_complete == true`）以及每次 SAM3 分割调用。
- **模式与自主交卷核验**：汇总榜单前核对运行模式为 `"zero_shot"` 还是 `"self_curate"`；Exam 须确认 `declaration_source == "agent"`，并在 `self_curate` 模式下校验 `lessons/<scoped>/fast_rua/frozen-manifest.sha256` 未被篡改。

**2026-12-30 验证记录**　上游子模块锁定 `5c2f02c3d39a2fb89b7c31e9df61e7ded58ababc`（`roboterax/Fast-RUA@main`，Apache-2.0），`tests/policy_fast_rua` 全部 3 项端到端 CPU 单元测试（覆盖回环 vLLM + SAM3 4 键计量、`Camera.from_cv`/`DepthScene`、`zero_shot`、`self_curate`、Transfer 与 `STEP_LIMIT` 末帧终审）在无 GPU 与无仿真器环境下通过。可在 RoboRSIBench 插件根目录执行下列只读复核命令：

```bash
git rev-parse HEAD:policy/fast_rua/upstream
git -C policy/fast_rua/upstream rev-parse HEAD
python -c "import policy.fast_rua.fastrua_runtime as fr; print(fr.UPSTREAM_RUA_HARNESS_PKG)"
pytest tests/policy_fast_rua
```
