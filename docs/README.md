# L2 文档索引（Diátaxis）

> 三层加载：顶层约束（`ARCHITECTURE.md` / `CONVENTIONS.md` / `BOUNDARY.md`）→ 本索引 → 四象限正文。
> 实测事实见 `../findings.md`；配置变化就地更新，不另建真相源文件。

## 顶层约束与计划

| 文档 | 内容 | 阶段 |
|---|---|---|
| `../BOUNDARY.md` | 目标、最小 MVP 范围、验收标准、前置依赖、层间契约（父仓库也跟踪） | P0 |
| `../README.md` | 项目入口、定位、快速开始、文档导航 | P0 |
| `../ARCHITECTURE.md` | 分层与依赖方向、模块接口表、run 生命周期、Agent loop、MCP 接入、权限、上下文压缩、Docker 沙箱、PostgreSQL `l2` 数据模型、Trace、API/CLI/配置契约、禁止黑盒约束、文档架构 | P0 起持续 |
| `../CONVENTIONS.md` | 代码 / 测试 / 文档 / 提交规范、阶段 DoD、初始化检查单 | P0 |
| `../task_plan.md` | P0–P6 阶段计划、目录规划、BOUNDARY 验收对照、风险与对策、执行命令 | P0 起持续 |
| `../findings.md` | 实测事实与数字（环境勘察、L0 工具调用能力、成熟项目调研、各阶段实测） | P0 起持续 |
| `../progress.md` | 阶段勾选状态 | P0 起持续 |
| `project_report.md` | 项目审查与架构综合报告（原理、实现、问题攻坚、实测结果、BOUNDARY 验收证据） | P6 |

> 父仓库跨层文档：`../../docs/integration.md`（端口 / API / 环境变量 / Trace / 冒烟验收）、`../../docs/adr/`。
> 示例 MCP server 与接入配置见 `../examples/mcp/`：`calc_server.py`（stdio，可直跑可沙箱）、
> `sandbox_probe_server.py`（沙箱隔离验证探针：net_probe / sleep / memory_bomb / env_dump / fs_probe）、
> `http_server.py`（Streamable HTTP）。

## 教程（从零上手）：[`tutorials/`](tutorials/README.md)

- [`tutorials/quickstart.md`](tutorials/quickstart.md)：配置 → `agent check` → `agent run` → `agent serve` → API 调用。

## 操作指南（完成具体任务）：[`how-to/`](how-to/README.md)

- [`how-to/connect-real-l1-l0.md`](how-to/connect-real-l1-l0.md)：串接真实 L1 + L0 链路。
- [`how-to/run-sandboxed-mcp-server.md`](how-to/run-sandboxed-mcp-server.md)：配置并验证 Docker 沙箱 stdio MCP Server。
- [`how-to/configure-tool-policy.md`](how-to/configure-tool-policy.md)：allow / deny 规则与请求级覆盖。

## 参考（事实清单）：[`reference/`](reference/README.md)

- [`reference/api.md`](reference/api.md)：`GET /healthz`、`POST /v1/runs`、`GET /v1/runs/{run_id}`、`GET /v1/runs`、错误体。
- [`reference/cli.md`](reference/cli.md)：`agent check|run|serve|runs list|runs show` 参数与退出码 0/1/2。
- [`reference/config.md`](reference/config.md)：TOML 全字段、环境变量、校验规则。
- [`reference/database-schema.md`](reference/database-schema.md)：3 表 ER / DDL / 索引 / 字段字典 / 保留策略。
- [`reference/trace.md`](reference/trace.md)：`agent_run` / `llm` / `tool` 事件字段、`parent_id`、`X-Trace-Id` 透传。
- [`reference/tool-protocol.md`](reference/tool-protocol.md)：MCP 工具接入协议、命名、结果归一化、错误分类与沙箱接入点。

## 解释（原理与取舍）：[`explanation/`](explanation/README.md)

- [`explanation/design.md`](explanation/design.md)：native tool_calls 与 react_text 降级、权限 deny 优先、上下文压缩追加 system、Docker CLI 包装 stdio、PostgreSQL `l2` 三表、Trace 双 llm 事件、单进程串行。
- [`explanation/references.md`](explanation/references.md)：成熟项目调研对照（14 个项目，采纳与不采纳）。
- [`explanation/agent-loop.md`](explanation/agent-loop.md)：ReAct 循环状态机、消息协议、终止与错误处理、上下文压缩、权限判定、RunService 编排。
- [`explanation/sandbox-threat-model.md`](explanation/sandbox-threat-model.md)：Docker 沙箱威胁模型（资产、信任边界、攻击面、控制措施、残留风险）。
- [`explanation/testing-architecture.md`](explanation/testing-architecture.md)：测试设计、测试目录架构、asyncpg/MCP/Docker 测试分层与替身。

## 阶段报告：[`phase-reports/`](phase-reports/README.md)

`P0` 子 git 与调研 · `P1` 配置/存储/Trace · `P2` LLM/MCP 客户端 · `P3` Agent loop/权限/压缩 · `P4` Docker 沙箱 · `P5` HTTP API/CLI 管理 · `P6` 全量测试与真实 L1+L0 联调。

## 保留在原位的示例文件

- `config.example.toml`：示例配置（`tests/test_config.py` 硬编码引用，保持原位）。
