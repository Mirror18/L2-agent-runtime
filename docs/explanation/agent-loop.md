# L2 Agent Loop（P3 交付物）

> 讲**怎么实现**：状态机、消息协议、终止与错误处理、上下文压缩、权限判定、编排与观测。
> 原理与取舍见 `design.md` §3–§8；实测数字见 `../../findings.md`；接口约束见 `../../ARCHITECTURE.md` §3.1–§3.5、§3.9。

## 1. 模块划分与依赖方向

```
runner.py (RunService：锁 + 编排 + 落盘 + Trace)
  └─ loop.py (run_loop：纯逻辑状态机，不写库/不写文件/不起进程)
       ├─ context.py (估算 / 阈值 / 压缩，纯逻辑 + 注入 llm)
       ├─ policy.py  (allow / deny 判定，纯函数)
       └─ llm.py     (OpenAI 兼容客户端，只经注入接口调用)
  └─ mcp/manager.py (工具发现与调用，异常一律转成文本)
```

- `run_loop(request, cfg, llm, tools, policy, callbacks, executor?, trace_id?)` 的
  `llm` / `tools` / `policy` 全部注入，因此单测可用 `tests/stubs/llm.py`（`StubLLM`）与
  `tests/stubs/tools.py`（`FakeTools`）覆盖状态机，不启动子进程、不碰数据库。
- 循环只通过 `LoopCallbacks`（`on_llm` / `on_tool` / `on_turn` / `on_compaction`）上报观测事件；
  回调可以是同步或 async，回调内部异常只记 warning，不影响 run。
- `runner.py` 是唯一写 PostgreSQL（`l2` schema）与 Trace 的地方：把回调事件转成 `turns` / `tool_calls` 行与
  `llm` / `tool` Trace 事件，run 结束写 `agent_run` 根事件。

## 2. 状态机

```
                 ┌──────────────────────────────┐
                 ▼                              │
  [start] ─▶ 轮次前置检查 ─▶ LLM 调用 ─▶ 有 tool_calls? ──否──▶ [ok]
                 │                │             │
                 │                │             └── 是 ─▶ 逐个工具调用 ─▶ 回填 tool 消息
                 │                │                              │
                 │                └─ LLMError ─▶ [error]         └─ 超 max_tool_calls ─▶ [max_turns]
                 │
                 └─ 轮次用尽 ─▶ [max_turns]
```

| 步骤（每轮） | 行为 |
|---|---|
| 1. 压缩检查 | `context.needs_compaction(messages, cfg)` 为真则 `compact_messages(...)`，更新 `messages` 并记录 `CompactionInfo` |
| 2. 模型调用 | `llm.chat_completion(messages, model, tools(=native 且工具有定义), stream(=native 且 use_stream), trace_id, timeout_s=llm_timeout_s)` |
| 3. 分支 | `native`：读 `response.tool_calls`；`react_text`：从 `content` 解析 JSON 对象 |
| 4. 工具执行 | 按响应顺序**串行**执行；每个调用：参数解析 → 绑定解析 → `policy.decide` → 调用 → 回填 `role="tool"` |
| 5. 终止判定 | 无工具调用 → `ok`；累计工具数 ≥ `max_tool_calls`（>0 时）→ `max_turns`；轮次用尽 → `max_turns` |

- 循环轮数上限取 `request.max_turns`（显式传入）否则 `cfg.max_turns`；`max_tool_calls=0` 表示不限。
- 终止状态只有三种：`ok` / `max_turns` / `error`（与 `runs.status` 一致）。
- `max_turns` 时 `final_answer` 取最后一条 assistant 的 `content`（可能为 `None`），`error` 写明原因。
- `react_text` 解析失败：追加一条 `user` 提示消息要求重试，计入轮数，不执行工具。

## 3. 消息协议与不变量

OpenAI Chat Completions 消息形态：`system` / `user` / `assistant`（`content` + 可选 `tool_calls`）/
`tool`（`tool_call_id`）。

- **首条恒为 `system`**：压缩时摘要**追加**到原 system 的 `content`（标记 `[上下文压缩摘要]`），
  不新增第二条 system / user 消息。
- **配对不变量**（`context.validate_message_pairing`，单测与集成测试都断言）：
  - 每个 `role="tool"` 的 `tool_call_id` 必须对应前文某个 assistant `tool_calls` 的 `id`；
  - 每个含 `tool_calls` 的 assistant 之后必须有完整的对应 tool 消息组；
  - 压缩以「用户轮组」为最小单位整组丢弃，绝不留下孤立 tool 消息。
- assistant 消息即使 `content` 为空也保留（带 `tool_calls`）；缺失 `id` 的 tool_call 会补
  `call_<turn>_<index>`，保证后续配对可验证。
- `native` 的 tools 由 `MCPManager.get_tools()`（OpenAI 格式）提供；`react_text` 不传 `tools`，
  改为 system 提示中列出 `server.tool` 与参数 schema。

## 4. 工具错误语义（全部转成模型可见消息，不抛出循环）

| 情形 | 回填的 `tool` 消息内容 | `ToolCallInfo` |
|---|---|---|
| 权限拒绝 | `[tool denied] Tool '<server>.<tool>' is denied by policy.` | `denied=True, is_error=True, status="error"` |
| MCP `isError=true` | `[tool error] <text>`（由 `normalize_tool_result` 加前缀） | `is_error=True, status="error"` |
| 工具抛异常 / 超时 / 连接失效 | `[tool error] Tool '<server>.<tool>' failed: <exc>` | `is_error=True, status="error"` |
| 未知工具名（模型幻觉） | `[tool error] Unknown tool '<name>'...` | `is_error=True, status="error"` |
| 参数不是合法 JSON 对象 | `[tool error] Tool '<server>.<tool>' invalid arguments: <err>` | `is_error=True, status="error"` |

- 只有 **LLM 调用失败**（`LLMError` 或非预期异常）是 run 级致命错误：`status="error"`，
  错误写入 `runs.error` 与 `agent_run.error`，不重试（回退/冷却由 L1 负责）。
- 被拒绝的工具**不会真的调用**（`FakeTools.calls` / MCP 调用计数为 0，单测断言）。
- 工具列表**不过滤** deny 的工具：策略执行层是权威拦截点，便于验收「模型尝试 → 被拒 → 继续」。

## 5. 上下文压缩

- **估算**（`estimate_tokens`）：每条消息固定 6 token + 文本（ASCII 每 4 字符 1 token，
  非 ASCII 每 1.5 字符 1 token，向上取整）+ `tool_calls` JSON 同口径；仅用于触发决策，
  真实用量以 L1/L0 返回的 `usage` 落库为准。
- **触发**：每轮 LLM 调用前，`estimate_tokens(messages) > context_window_tokens × compact_threshold_ratio`
  （默认 12288 × 0.8 = 9830）。
- **流程**（`compact_messages` 返回 `CompactionResult`）：
  1. `copy.deepcopy` 输入（不就地改调用方消息）；
  2. 单条 `tool` 结果超 `tool_output_max_chars` 先截断（`truncate_tool_output` 头尾保留）；
  3. 按 user 消息切分组，保留最近 `keep_recent_turns` 组；其余为压缩区；
  4. 压缩区尝试 LLM 摘要（`summarize=true` 且注入了 llm）：system 提示 + 规则转录，超时/失败/空响应 → 跳过；
  5. 失败则规则摘要（每条截 200 字符，总量 ≤ 2000 字符）；摘要追加到原 system；
  6. 仍超 `context_window_tokens` 硬上限：从最旧保留组整组丢弃（至少留 1 组）→ 保留区 tool 结果截 500 字符
     → 最后对最长消息按 `assistant/tool → system → user` 优先级反复对半截断。
- **永不抛异常**：内部异常捕获后告警并原样返回（`strategy="none"`）。
- **观测**：`CompactionInfo(turn_index, strategy, estimate_before, estimate_after, dropped_groups, hard_truncated)`
  经 `on_compaction` → Trace `agent_run.attrs.compactions`（次数）与 `runs.turns`（轮次记录）。

## 6. 权限判定（`policy.py`）

- 规则三形态：`*` / `server.*` / `server.tool`；非法规则（空串、无点、`server.`、`server.a.b` 等）
  构造时抛 `ValueError`。
- 判定顺序：**先 deny 后 allow**；deny 命中即拒（`matched_rule` 为命中规则）；allow 非空时未命中即拒；
  allow 为空（未配置）默认允许。
- 合并：`ToolPolicy.from_config(default_allow, default_deny, request_allow, request_deny)`；
  请求显式传入（含 `[]`）替换对应默认值。`request_allow=[]` 语义为「不允许任何工具」，
  等价于追加 `deny=["*"]`（因为空 allow 本体语义是默认允许）。

## 7. 编排与观测（`runner.py`）

`RunService(config, store, trace_writer, llm, mcp_manager)`；`from_config(config, ...)` 组装真实依赖。

一次 `await service.run(RunRequest(...))` 的固定顺序：

1. `task` 去空白后为空 → 抛 `ValueError`（不建记录）；
2. `asyncio.Lock` 串行（并发请求排队，不 409）；
3. 生成 `run_id = run_<16hex>`、`trace_id = 请求值 or tr_<16hex>`、`root_span_id`；
4. `store.create_run(status="running")`；
5. `mcp_manager.ensure_started()`（单 server 失败降级，记 `unavailable_servers`）；
6. 构造策略 + 回调，调用 `run_loop(...)`；
7. 回调：`on_llm` → Trace `llm`（`parent_id=root_span_id`）；`on_tool` → `store.record_tool_call` +
   Trace `tool`；`on_turn` → `store.record_turn`；
8. `store.finish_run(...)` 写终态、轮数、工具数、token 合计、耗时；
9. Trace `agent_run`（`parent_id=None`，`status = "ok" if run.status=="ok" else "error"`，
   `attrs` 含 `run_id / turns / tool_calls / compactions / denied_tool_calls / model / protocol /
   unavailable_servers / status`）；
10. 返回 `RunResult`（`to_dict()` 对齐 `POST /v1/runs` 响应形状）。

`RunService` 还提供 `get_run(run_id)` / `list_runs(limit, offset, status)` / `aclose()`（P5 复用）。

## 8. CLI `agent run`

```
agent run "<task>" [--config PATH] [--model M] [--allow RULE ...] [--deny RULE ...]
                   [--max-turns N] [--trace-id ID] [--json] [--no-stream]
```

- stderr：每个工具调用一行 `[turn N] tool server.tool (ok|error|denied, Nms)` + 一行 run 摘要；
  警告/错误也走 stderr。
- stdout：默认只打最终答案；`--json` 打完整 `RunResult.to_dict()`。
- 退出码：`0` = `ok`，`1` = `error` / 配置错误 / 参数错误，`2` = `max_turns`。
- 参数覆盖：`--model` → `agent.model`，`--max-turns` → `agent.max_turns`，`--no-stream` → `use_stream=false`；
  `--allow/--deny` 透传为请求级规则（替换配置默认）。

## 9. 测试与验收对照（P3）

| 验收点 | 测试 |
|---|---|
| 权限规则语法、deny 优先、请求级替换 | `tests/test_policy.py`（13 项） |
| token 估算、阈值、截断、配对不变量、摘要/降级/硬上限 | `tests/test_context.py`（12 项） |
| native 主协议：多工具、max_turns、max_tool_calls、isError/异常/未知工具/坏参数、压缩、LLM 失败 | `tests/test_loop.py`（14 项） |
| react_text 协议：工具→最终答案、解析失败重试、deny 生效 | `tests/test_loop.py` + `tests/test_runner.py` |
| 真实 stdio MCP（2 个工具）+ stub LLM 端到端：PostgreSQL `l2` 三表 + Trace 三类事件 + 共享 `trace_id` | `tests/test_runner.py` |
| deny 工具被拒且 Agent 收到 `[tool denied]` 后继续并完成（Trace/PG 记 denied） | `tests/test_runner.py::test_runner_denied_tool_agent_continues_and_records_denied` |
| max_turns 生效（status/PG/Trace） | `tests/test_loop.py`、`tests/test_runner.py` |
| >80% 触发压缩不崩溃且消息配对合法、run 完成 | `tests/test_context.py`、`tests/test_loop.py`、`tests/test_runner.py` |
| `agent run "<task>"` 一条命令跑通（stub 网关 + 真实 stdio MCP） | `tests/test_cli.py::test_run_prints_answer_and_records_json` |
| 并发 run 串行执行（Lock）、显式 `trace_id` 透传 | `tests/test_runner.py` |
