# L2 Agent 运行时 · 数据库设计（SQLite）

> 事实清单，DDL 真相源为 `agent_runtime/store/sqlite.py:_SCHEMA`。
> 审查日期：2026-12-27。

## 1. 概览

| 项 | 值 |
|---|---|
| 数据库 | SQLite（单文件，默认 `data/agent.db`，支持 `:memory:` 测试） |
| 日志模式 | `PRAGMA journal_mode=WAL`；`PRAGMA foreign_keys=ON` |
| 访问方式 | 同步 `sqlite3`，封在 `agent_runtime/store/sqlite.py:Store`；单进程串行 run 可接受 |
| 建表方式 | `CREATE TABLE IF NOT EXISTS` + `CREATE INDEX IF NOT EXISTS`；**无 ORM、无迁移框架（无 alembic）** |
| 表数 | 3：`runs`、`turns`、`tool_calls` |

## 2. ER 与职责

```
runs (1) ──< (N) turns        turns.run_id → runs.run_id（REFERENCES）
runs (1) ──< (N) tool_calls   tool_calls.run_id → runs.run_id（REFERENCES）
```

| 表 | 职责 | 写入时机 |
|---|---|---|
| `runs` | 一次 Agent run 的元数据、状态、最终答案、汇总 token/耗时 | `create_run(status="running")`，run 结束 `finish_run()` 更新 |
| `turns` | 每轮 LLM 调用记录（按 `turn_index` 1 起） | 每轮结束 `record_turn()` 追加 |
| `tool_calls` | 每次工具调用/拒绝/错误的参数、结果与耗时 | 每次工具调用结束 `record_tool_call()` 追加 |

## 3. DDL（与 `_SCHEMA` 一致）

```sql
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY,             -- run_<16hex>
  trace_id TEXT NOT NULL,              -- tr_<16hex> 或外部传入
  task TEXT NOT NULL,
  model TEXT,
  status TEXT NOT NULL,                -- running | ok | max_turns | error
  final_answer TEXT,
  error TEXT,
  turns INTEGER NOT NULL DEFAULT 0,
  tool_calls_count INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,            -- UTC YYYY-MM-DDTHH:MM:SSZ
  finished_at TEXT
);

CREATE TABLE IF NOT EXISTS turns(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  turn_index INTEGER NOT NULL,         -- 1 起
  assistant_content TEXT,
  tool_call_count INTEGER NOT NULL DEFAULT 0,
  finish_reason TEXT,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  turn_index INTEGER NOT NULL,
  call_id TEXT NOT NULL,               -- 模型返回的 tool_call id
  server TEXT NOT NULL,
  tool TEXT NOT NULL,
  arguments_json TEXT NOT NULL,        -- JSON 文本
  result_text TEXT,
  is_error INTEGER NOT NULL DEFAULT 0,
  denied INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_turns_run_id ON turns(run_id);
CREATE INDEX IF NOT EXISTS idx_tool_calls_run_id ON tool_calls(run_id);
CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs(created_at);
```

## 4. 字段字典与枚举

| 表.字段 | 枚举/语义 |
|---|---|
| `runs.status` | `running`（执行中）、`ok`（最终答案）、`max_turns`（达轮数或工具数上限）、`error`（配置/网关/LLM 致命错误） |
| `runs.trace_id` | 与 L1 / L0 共享的 `X-Trace-Id`；`trace.jsonl` 事件按此关联 |
| `runs.turns` / `tool_calls_count` | 汇总计数，与 `turns` / `tool_calls` 明细行数一致 |
| `runs.input_tokens` / `output_tokens` | 各轮 LLM 调用汇总（来自 L1 / 模型响应 usage） |
| `turns.turn_index` / `tool_calls.turn_index` | 1 起的自增轮次序号，与 `RunResult` 的 `turn` 对应 |
| `turns.finish_reason` | 模型返回的 `stop` / `tool_calls` / `length` 等 |
| `tool_calls.arguments_json` | 工具参数 JSON 文本；`GET /v1/runs/{id}` 会解析为 `arguments` 字段 |
| `tool_calls.is_error` | 工具返回 `isError=true`、超时/连接异常、未知工具或权限拒绝时为 1 |
| `tool_calls.denied` | 权限策略拒绝时为 1（不实际调用 MCP Server） |
| `tool_calls.result_text` | 归一化后的工具输出文本（含 `[tool error]` / `[tool denied]` 前缀） |

## 5. 写入与查询模式

- `create_run()` 插入 `running` 行；run 结束（正常、max_turns、异常）更新状态与 `finished_at`；
  `record_turn()` / `record_tool_call()` 逐轮、逐调用追加明细。
- `get_run_detail(run_id)` 返回 `RunDetail`（run + 按 `turn_index` 排序的 turns 与 tool_calls）；
  `list_runs(limit, offset, status?)` 按 `created_at DESC` 分页，走 `idx_runs_created_at`；
  明细查询走 `idx_turns_run_id` / `idx_tool_calls_run_id`。
- run 的 fatal error 记在 `runs.error`，工具级错误只进 `tool_calls` 并以 `[tool error]` 消息回模型自纠。

## 6. 保留、清理与迁移

- **无迁移框架**：schema 变更需手写 `ALTER TABLE` 并同步 `_SCHEMA`；`CREATE TABLE IF NOT EXISTS` 不升级旧表。
- **保留建议**：`data/agent.db` 与 `traces/` 均被 `.gitignore` 忽略，属本地运行态数据；
  按 `created_at` 定期归档/清理超过 90 天的旧 run（先删 `tool_calls` / `turns` 再删 `runs`，满足外键约束）。
- 不存密钥：网关 Key 仅从 `AICODING_GATEWAY_KEY`（或 `gateway.api_key_env`）读取，不落库。

字段对外序列化见 [`api.md`](api.md)；L2 事件与 L1 的关联见 [`trace.md`](trace.md)。
