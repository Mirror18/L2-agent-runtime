# L2 · 快速上手：配置并运行一次 Agent 任务

> 前置：Python 3.12；若要用真实模型，先启动 L1（`:8100`）与 L0（`:8000`）并签发网关 Key。
> 配置字段见 [`../reference/config.md`](../reference/config.md)。

## 1. 安装与检查

```bash
cd /home/mirror/projects/dev/aicoding/L2-agent-runtime
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .
cp docs/config.example.toml agent.toml
export AICODING_GATEWAY_KEY='sk-aic-...'
.venv/bin/agent check --config agent.toml
```

`check` 校验 TOML、校验 PostgreSQL `l2` schema、检查 Docker（若配置沙箱）与网关 Key。

## 2. 运行一次任务

```bash
.venv/bin/agent run "用计算器工具算出 12*7 然后总结" --allow "calc.*"
.venv/bin/agent run "用计算器工具算出 12*7 然后总结" --json   # 输出完整结果 JSON
```

进度与工具摘要写 stderr，最终答案写 stdout。退出码：`0`=`ok`，`1`=`error`，`2`=`max_turns`。

## 3. 启动 HTTP API 并查询

```bash
.venv/bin/agent serve --host 127.0.0.1 --port 8200

curl -s http://127.0.0.1:8200/healthz
curl -s -X POST http://127.0.0.1:8200/v1/runs \
  -H 'Content-Type: application/json' \
  -d '{"task":"用计算器工具算出 12*7 然后总结","tools_allow":["calc.*"]}'
curl -s http://127.0.0.1:8200/v1/runs?limit=20
```

`POST /v1/runs` 同步执行，等 run 结束返回；运行记录写入 PostgreSQL（`l2` schema），可用 `agent runs list` / `agent runs show <run_id>` 查询。

## 4. 查看 Trace

事件追加到 `$AICODING_TRACE_DIR/trace.jsonl`（默认 `./traces/trace.jsonl`），
与 L1 共享 `trace_id`：L2 写 `agent_run` / `llm` / `tool`，L1 写网关侧 `llm`。

## 下一步

- 串接真实 L1+L0：[`../how-to/connect-real-l1-l0.md`](../how-to/connect-real-l1-l0.md)
- 配置沙箱 MCP Server：[`../how-to/run-sandboxed-mcp-server.md`](../how-to/run-sandboxed-mcp-server.md)
- 工具权限策略：[`../how-to/configure-tool-policy.md`](../how-to/configure-tool-policy.md)
