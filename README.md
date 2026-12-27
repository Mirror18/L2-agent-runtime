# L2 Agent 运行时

> 可运行的 Agent 运行时：ReAct agent loop + MCP 工具接入 + Docker 沙箱隔离 + 运行记录。
> 最小 MVP 边界见 [`BOUNDARY.md`](BOUNDARY.md)；层间契约见父仓库 [`../docs/integration.md`](../docs/integration.md)。

## 定位

- 通过 L1 模型网关（OpenAI 兼容，`AICODING_GATEWAY_URL` + `AICODING_GATEWAY_KEY`）调用模型；
- 用官方 MCP Python SDK 接入 stdio 与 Streamable HTTP 两种 MCP Server，自动发现并执行工具调用；
- 按会话 allow / deny 列表做工具权限控制，越权调用返回错误给模型（不中断任务）；
- stdio MCP Server 可运行在 Docker 沙箱内（无网络 / 内存 / CPU / 超时限制）；
- 上下文接近上限时做截断/摘要压缩，不崩溃；
- 每次运行的轮次、工具调用、token、耗时写 PostgreSQL（`l2` schema），可查询；
- 提供 CLI（`agent run "<task>"`）与 HTTP API（`:8200`）；
- Trace 以 JSONL 写入 `$AICODING_TRACE_DIR`，与 L1 共享 `trace_id`。

## 当前状态

**P0–P6 全部完成**：子 git / 环境勘察 / 架构与规范骨架；配置校验、PostgreSQL 三表、Trace 与 `agent check`；
OpenAI 兼容 LLM 客户端与 MCP 双 transport；工具权限、上下文压缩、Agent loop、RunService 与 `agent run`；
Docker 沙箱（无网络 / 内存 / CPU / 超时 / 只读 / 非 root）；HTTP API（`serve` / `runs list` / `runs show`）；
全量测试、真实 L1+L0 链路联调取证与验收报告收口。详见 [`progress.md`](progress.md) 与 [`findings.md`](findings.md)。

## 快速开始

```bash
cd /home/mirror/projects/dev/aicoding/L2-agent-runtime
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .
cp docs/config.example.toml agent.toml
.venv/bin/agent check
.venv/bin/agent run "用计算器工具算出 12*7 然后总结"
.venv/bin/agent serve --host 127.0.0.1 --port 8200
```

## 目录结构

```
L2-agent-runtime/
├── BOUNDARY.md  ARCHITECTURE.md  CONVENTIONS.md
├── README.md  task_plan.md  findings.md  progress.md
├── agent_runtime/       # 源码：cli / config / api / loop / runner / llm / context / policy / mcp / store / trace
├── tests/               # pytest 测试与 stub LLM/tools
├── examples/mcp/        # 示例 MCP server（stdio / Streamable HTTP / 沙箱探针）
└── docs/                # Diátaxis 四象限 + phase-reports + project_report + config.example.toml
```

## 文档导航

完整索引见 [`docs/README.md`](docs/README.md)：
`docs/tutorials/quickstart.md`、`docs/how-to/`、
`docs/reference/`（含 [`api.md`](docs/reference/api.md)、[`database-schema.md`](docs/reference/database-schema.md)、[`trace.md`](docs/reference/trace.md)）、
`docs/explanation/`、`docs/phase-reports/P0–P6`、`docs/project_report.md`。
