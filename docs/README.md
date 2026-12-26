# L2 文档索引

| 文档 | 内容 | 阶段 |
|---|---|---|
| `../BOUNDARY.md` | 目标、最小 MVP 范围、验收标准、前置依赖、层间契约（父仓库也跟踪） | P0 |
| `../README.md` | 项目入口、定位、快速开始、文档导航 | P0 |
| `../ARCHITECTURE.md` | 分层与依赖方向、模块接口表、run 生命周期、Agent loop、MCP 工具接入、权限、上下文压缩、Docker 沙箱、SQLite、Trace、API/CLI/配置契约、禁止黑盒约束 | P0 |
| `../CONVENTIONS.md` | 代码 / 测试 / 文档 / 提交规范、阶段 DoD、初始化检查单 | P0 |
| `../task_plan.md` | P0–P6 阶段计划、目录规划、BOUNDARY 验收对照、风险与对策、执行命令 | P0 |
| `../findings.md` | 实测事实与数字（环境勘察、L0 工具调用能力、成熟项目调研、各阶段实测） | P0 起持续 |
| `../progress.md` | 阶段勾选状态 | P0 起持续 |
| `design.md` | 原理与取舍：native tool_calls 与 react_text 降级、权限 deny 优先、上下文压缩追加 system、Docker CLI 包装 stdio、SQLite 三表、Trace 双 llm 事件、单进程串行 | P0 初稿 |
| `references.md` | 成熟项目调研对照：MCP SDK / MCP 规范、OpenAI Agents SDK、Claude Agent SDK、smolagents、SWE-agent、OpenHands、mcp-agent、LangGraph、Pydantic AI、docker/mcp-gateway、E2B、ADK；采纳项与不采纳项 | P0 |
| `config.example.toml` | 示例配置：server / agent / gateway / policy / sandbox + stdio（含沙箱）与 HTTP MCP server | P0 |
| `agent-loop.md` | 交付物：ReAct 循环状态机、消息协议、终止与错误处理、上下文压缩、权限判定、RunService 编排与观测、CLI `agent run`、P3 验收对照 | P3 |
| `tool-protocol.md` | 交付物：MCP 工具接入（stdio / Streamable HTTP / stdio+Docker 沙箱）、工具命名与 schema 转换、结果归一化、错误分类、权限、超时与失效重连、沙箱接入点、P4 验收对照 | P4 |
| `sandbox-threat-model.md` | 交付物：Docker 沙箱威胁模型（资产、信任边界、攻击面、控制措施、残留风险、非目标、验证证据） | P4 |
| `project_report.md` | 项目审查与架构综合报告（原理、实现、问题攻坚、实测结果、BOUNDARY 验收证据） | P6 |

> 父仓库跨层文档：`../../docs/integration.md`（端口 / API / 环境变量 / Trace / 冒烟验收）、`../../docs/adr/`。
> 示例 MCP server 与接入配置见 `../examples/mcp/`：`calc_server.py`（stdio，可直跑可沙箱）、
> `sandbox_probe_server.py`（沙箱隔离验证探针：net_probe / sleep / memory_bomb / env_dump / fs_probe）、
> `http_server.py`（Streamable HTTP）。
