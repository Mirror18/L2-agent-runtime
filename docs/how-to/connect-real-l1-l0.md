# L2 · 串接真实 L1 + L0 链路

> 目标：让 L2 通过真实 L1 网关与 L0 本地推理引擎完成原生 `tool_calls` 任务，并验证跨层 Trace。
> 前置：L0 已在 `:8000` 运行（Qwen3-0.6B，P7 工具调用），L1 已在 `:8100` 运行且后端 `l0-local` 指向 L0。
> 原理见 [`../explanation/design.md`](../explanation/design.md) §3。

## 1. 签发 L1 网关 Key

```bash
cd ../L1-model-gateway
.venv/bin/python -m gateway keys create --tenant l2 --name l2-e2e \
  --config docs/config.example.toml
export AICODING_GATEWAY_KEY='sk-aic-...'
```

## 2. 配置 L2

`docs/config.example.toml` 已包含 `calc` stdio MCP Server 与指向 L1 的 `[gateway]`。
确保 `[agent].tool_protocol = "native"`（L0 P7 已支持原生 `tools` / `tool_calls`）：
`react_text` 仅作为不支持 `tools` 的模型/后端的可选降级协议。

## 3. 执行真实任务

```bash
cd ../L2-agent-runtime
AICODING_GATEWAY_KEY="$AICODING_GATEWAY_KEY" .venv/bin/agent run \
  --config docs/config.example.toml \
  "请调用计算器工具完成两项计算：第一项计算 12+7，第二项计算 12*7，然后汇报两项的结果。"
```

2026-12-27 实测：第 1 轮模型同时发起 `calc.add` 与 `calc.multiply`，第 2 轮输出
`第一项计算结果：19，第二项计算结果：84。`；`status=ok`，`turns=2`，tokens 1258/384，14.89s（`run_9f0671734d944870`）。

## 4. 权限拦截与自纠

```bash
AICODING_GATEWAY_KEY="$AICODING_GATEWAY_KEY" .venv/bin/agent run \
  --config docs/config.example.toml --deny "calc.multiply" "请计算 12*7"
```

被拒工具不实际调用，回填 `[tool denied] Tool 'calc.multiply' is denied by policy.`；
SQLite `tool_calls.denied=1, is_error=1`，模型收到错误后自纠，run 仍可 `ok`。

## 5. 跨层 Trace 验证

在 L2 `traces/trace.jsonl` 与 `../L1-model-gateway/traces/trace.jsonl` 中按同一 `trace_id` 检索：
- L2：`agent_run` 根事件（`parent_id=null`）+ `llm` / `tool` 子事件（`layer="L2"`）；
- L1：由 L2 发起的 `llm` 事件（`layer="L1"`、`tenant=l2`、`backend=l0-local`、`stream=true`）；
- L0：`llm` 事件（`layer="L0"`）；三者通过 `X-Trace-Id` 请求头串接。
详见 [`../reference/trace.md`](../reference/trace.md) 与 `../findings.md` P6 节。
