# Policy Library

Each guide covers one policy's setup, upstream references, platform adaptations and verification steps.

每份指南记录一种策略的运行方法、上游出处、平台适配和验证步骤。

| Policy | Status | Paradigm | External GPU Services | English | 简体中文 |
| --- | --- | --- | --- | --- | --- |
| [ASPIRE](../../policy/aspire/policy.py) | Implemented | Block-by-block Code-as-Policies + Coordinator skill review | SAM3 + Contact-GraspNet | [Integration and change record](aspire.md) | [接入与适配记录](aspire_zh.md) |
| [RAX](../../policy/rax/policy.py) | Implemented | Offline Python 3D modeling + compiled `controller.py` + verified skill library | None | [Integration and change record](rax.md) | [接入与适配记录](rax_zh.md) |
| [RPent](../../policy/rpent/policy.py) | Implemented | Pure MCP tool-calling (`tools` mode) + 3-layer structured Markdown memory | None by default (optional SAM3) | [Integration and change record](rpent.md) | [接入与适配记录](rpent_zh.md) |
| [EmbodiedEvo](../../policy/embodiedevo/policy.py) | Implemented | Pure coding agent + 4 native L1 primitives + persistent namespace + `skills/` & `lessons/` | None | [Integration and change record](embodiedevo.md) | [接入与适配记录](embodiedevo_zh.md) |
| [Fast-RUA](../../policy/fast_rua/policy.py) | Implemented | Post-trained open `<1 s` weights + persistent Python REPL (`rua_harness`) | Local vLLM + SAM3 (`sam3_server.py`) | [Integration and change record](fast_rua.md) | [接入与适配记录](fast_rua_zh.md) |
