# L2 Agent 运行时

> 可运行的 Agent 运行时：ReAct agent loop + MCP 工具接入 + Docker 沙箱隔离 + 运行记录。
> 最小 MVP 边界见 [`BOUNDARY.md`](BOUNDARY.md)；层间契约见父仓库 [`../docs/integration.md`](../docs/integration.md)。

## 定位

- 通过 L1 模型网关（OpenAI 兼容，`AICODING_GATEWAY_URL` + `AICODING_GATEWAY_KEY`）调用模型；
- 用官方 MCP Python SDK 接入 stdio 与 Streamable HTTP 两种 MCP Server，自动发现并执行工具调用；
- 按会话 allow / deny 列表做工具权限控制，越权调用返回错误给模型（不中断任务）；
- stdio MCP Server 可运行在 Docker 沙箱内（无网络 / 内存 / CPU / 超时限制）；
- 上下文接近上限时做截断/摘要压缩，不崩溃；
- 每次运行的轮次、工具调用、token、耗时写 SQLite，可查询；
- 提供 CLI（`agent run "<task>"`）与 HTTP API（`:8200`）；
- Trace 以 JSONL 写入 `$AICODING_TRACE_DIR`，与 L1 共享 `trace_id`。

## 快速开始（P0–P4 可用；serve/runs 待 P5）

```bash
cd /home/mirror/projects/dev/aicoding/L2-agent-runtime
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .
cp docs/config.example.toml agent.toml
.venv/bin/agent check
.venv/bin/agent run "用计算器工具算出 12*7 然后总结"
.venv/bin/agent serve --host 127.0.0.1 --port 8200
```

## 文档

文档索引见 [`docs/README.md`](docs/README.md)：

- 架构约束：[`ARCHITECTURE.md`](ARCHITECTURE.md)
- 代码 / 测试 / 文档 / 提交规范：[`CONVENTIONS.md`](CONVENTIONS.md)
- 执行计划：[`task_plan.md`](task_plan.md)
- 实测事实：[`findings.md`](findings.md)
- 进度：[`progress.md`](progress.md)
- 设计原理与取舍：[`docs/design.md`](docs/design.md)
- 成熟项目调研对照：[`docs/references.md`](docs/references.md)
- 配置示例：[`docs/config.example.toml`](docs/config.example.toml)
- 交付物设计文档（P3–P6）：`docs/agent-loop.md`、`docs/tool-protocol.md`、`docs/sandbox-threat-model.md`

## 当前状态

P0–P4 完成：子 git / 环境勘察 / 成熟项目调研 / 架构与规范骨架；依赖与配置校验、SQLite 存储、
Trace、`agent check`；OpenAI 兼容 LLM 客户端与 MCP 双 transport 客户端；工具权限、上下文压缩、
Agent loop、RunService 编排、`agent run` CLI；Docker 沙箱（无网络 / 内存 / CPU / 超时 / 只读 / 非 root）
与 `docs/tool-protocol.md`、`docs/sandbox-threat-model.md`。P5–P6 待实现，见 [`progress.md`](progress.md)。
