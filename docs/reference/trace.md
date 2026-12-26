# L2 Agent 运行时 · Trace 事件参考

> 事实清单；实现见 `agent_runtime/trace.py`，契约源为父仓库 `docs/integration.md` §2。

## 公共事件字段

严格使用父仓库统一字段：`ts / trace_id / span_id / parent_id / layer / kind / name / model /
input_tokens / output_tokens / cost_usd / latency_ms / status / error / attrs`。

- `ts`：UTC `YYYY-MM-DDTHH:MM:SSZ`；
- `trace_id`：`tr_<16hex>`，优先取请求传入值，否则 `new_trace_id()` 生成；
- `span_id` / `parent_id`：`sp_<16hex>`，`agent_run` 为根（`parent_id=null`），`llm` / `tool` 为其子 span；
- `layer`：L2 事件恒为 `"L2"`；`cost_usd` L2 侧恒为 `0.0`（成本由 L1 记账）；
- `status`：`"ok"` / `"error"`；`attrs` 为结构化附加字段。

## 三类事件

| `kind` | 何时写 | `name` | `parent_id` | 关键字段 / `attrs` |
|---|---|---|---|---|
| `agent_run` | run 结束（`finally` 中，异常也在） | `agent_run` | `null` | `latency_ms` 总耗时；`input_tokens`/`output_tokens` 汇总；`status` ok/error；`attrs`: `turns`、`tool_calls`、`compactions`、`denied_tool_calls`、`model`、`unavailable_servers`、`protocol` |
| `llm` | 每轮模型调用后 | `chat_completion` | `agent_run` 的 `span_id` | `model`、`input_tokens`、`output_tokens`、`latency_ms`、`status`、`attrs`: `turn`、`finish_reason`、`tool_call_count`、`stream` |
| `tool` | 每次工具调用后（含拒绝/未知工具） | `<server>.<tool>`（可读原始名） | `agent_run` 的 `span_id` | `latency_ms`、`status`、`error`；`attrs`: `turn`、`call_id`、`server`、`tool`、`denied`、`is_error` |

`agent_runtime/trace.py:TRACE_KINDS` 还声明了 `workflow_step` / `workflow_run` / `approval` / `eval` 等跨层 kind，
但 L2 自身只产出上表三类。

## 跨层透传

- 调用 L1 时通过请求头 `X-Trace-Id: <trace_id>` 传递同一 trace_id（L1 在响应头回传）；
- L1 写入的 `llm` 事件（`layer="L1"`）与 L2 的 `llm` 事件（`layer="L2"`）并存于同一 trace，用 `layer` 区分；
- L1 再下传至 L0，形成 `L2 → L1 → L0` 同 trace 链。

## 写入策略

- 路径：`<trace_dir>/trace.jsonl`（与 L1 共享文件、追加模式），`trace_dir` 由 `[server].trace_dir` 或 `AICODING_TRACE_DIR` 决定；
- 模块级 `threading.Lock` 保证追加不交错；写失败仅 `logger.warning`，不影响主流程；
- 只追加不复写；`traces/` 被 `.gitignore` 忽略，按磁盘需要定期归档/清理，无自动轮转。
