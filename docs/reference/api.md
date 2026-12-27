# L2 Agent 运行时 · HTTP API 参考

> 事实清单；默认 `http://127.0.0.1:8200`，由 `agent serve` 启动。
> 契约来源：父仓库 `docs/integration.md` 与 `../../ARCHITECTURE.md` §3.8。

## 端点总览

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | `200 {"status":"ok"}` |
| `POST` | `/v1/runs` | 触发一次 Agent run（同步执行，等 run 结束返回） |
| `GET` | `/v1/runs/{run_id}` | 查询 run 详情（含 `turns_detail[]`、`tool_calls[]`） |
| `GET` | `/v1/runs` | 分页列出 run 摘要，按 `created_at DESC` |

## `POST /v1/runs`

请求体 `CreateRunRequest`：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `task` | str | 必填 | 非空任务描述（去首尾空白） |
| `model` | str \| null | `null` | 覆盖 `[agent].model` |
| `tools_allow` | list[str] \| null | `null` | 请求级工具白名单规则，替换默认 allow |
| `tools_deny` | list[str] \| null | `null` | 请求级工具黑名单规则，替换默认 deny（deny 优先） |
| `max_turns` | int \| null | `null` | 最大轮数（≥1），覆盖 `[agent].max_turns` |
| `trace_id` | str \| null | `null` | 外部传入的 trace_id；请求体未提供时回落请求头 `X-Trace-Id`；仍缺省则生成 `tr_<16hex>` |
| `parent_span_id` | str \| null | `null` | 父 span ID；请求体未提供时回落请求头 `X-Parent-Span-Id`，写入 `agent_run` 事件 `parent_id` |

权限规则语法：`*` / `server.*` / `server.tool`。

响应（run 本身失败 `status="error"` 也返回 **200**，由 `status` / `error` 字段区分）：

```json
{
  "run_id": "run_<16hex>", "trace_id": "tr_<16hex>",
  "status": "ok | max_turns | error",
  "final_answer": "... | null", "error": null, "model": "qwen3-0.6b",
  "turns": 2, "latency_ms": 1234.5,
  "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
  "tool_calls": [
    {"call_id": "call_1", "turn": 1, "server": "calc", "tool": "add",
     "arguments": {"a": 1, "b": 2}, "result": "...",
     "is_error": false, "denied": false, "latency_ms": 12.0}
  ]
}
```

## `GET /v1/runs/{run_id}`

在摘要字段基础上追加 `task`、`created_at`、`finished_at`、`turns_detail[]`、`tool_calls[]`：
- `turns_detail[]`：`turn` / `turn_index`、`assistant_content`、`tool_call_count`、`finish_reason`、
  `input_tokens`、`output_tokens`、`latency_ms`、`created_at`；
- `tool_calls[]`：另含 `arguments` / `arguments_json`、`result` / `result_text`、`is_error`、`denied`。

未知 `run_id` 返回 404：

```json
{"detail": {"message": "Run '...' 不存在", "type": "not_found", "code": "run_not_found"}}
```

## `GET /v1/runs`

| 查询参数 | 默认 | 说明 |
|---|---|---|
| `limit` | `50`（1–200） | 返回条数 |
| `offset` | `0`（≥0） | 偏移量 |
| `status` | `null` | 状态过滤（`ok` / `error` / `max_turns` / `running`） |

响应：`{"runs": [ ...摘要（不含 turns_detail）... ], "total": n}`。

## 状态码

| HTTP | 场景 |
|---|---|
| `200` | 健康检查、run 完成（含 `status="error"` 的 run）、查询成功 |
| `404` | `GET /v1/runs/{run_id}` 未找到，code `run_not_found` |
| `422` | `POST /v1/runs` 参数校验失败（如空 `task`、`max_turns < 1`），FastAPI 默认结构 |
| `500` | 未预期内部异常 |

## Trace 与并发

- 每次 run 写 `agent_run` 根事件，期间每个 LLM 调用写 `llm`、每次工具调用（含拒绝/未知工具）写 `tool` 子事件，
  调用 L1 时透传 `X-Trace-Id`；详见 [`trace.md`](trace.md)。
- `RunService` 用 `asyncio.Lock` 串行化 run；HTTP 请求排队等待，不返回 409；run 同步执行，无异步队列/轮询。
