# L2 Agent 运行时 · 数据库设计（PostgreSQL schema `l2`）

> 事实清单，DDL 真相源为 `migrations/V1__init_schema.sql`（Flyway 管理）。
> 共用一个 PostgreSQL 库 `aicoding`，本层独占 schema `l2`；连接搜索路径 `l2,public`。
> 审查日期：2026-12-27。

## 1. 概览

| 项 | 值 |
|---|---|
| 数据库 | PostgreSQL 17，共享库 `aicoding`，schema `l2` |
| 访问方式 | `agent_runtime/store/postgres.py:Store`，**全面异步** `asyncpg` 连接池 |
| 迁移 | Flyway `flyway-l2`（`AICODING_L2_DATABASE_URL`；历史表 `l2.flyway_schema_history`） |
| 表数 | 3：`runs`、`turns`、`tool_calls` |

## 2. 表与关系

```
runs (1) ──< (N) turns         turns.run_id → runs.run_id
runs (1) ──< (N) tool_calls    tool_calls.run_id → runs.run_id
```

- `runs`：`seq BIGSERIAL`（同秒创建按插入顺序稳定倒序）、`run_id` 主键、状态/答案/汇总指标；
- `turns`：`id BIGSERIAL` 自增轮次明细；
- `tool_calls`：`id BIGSERIAL`，`is_error`/`denied` 为 `BOOLEAN`。

## 3. 异步访问约定

- Store 方法全部为 `async def`（`create_run` / `record_turn` / `record_tool_call` / `finish_run` /
  `get_run` / `get_run_detail` / `list_runs` 等）；连接池懒加载，首次调用 `await store.connect()`。
- 应用启动/CLI `agent check` 通过 `verify_schema()` 检查 schema 已由 Flyway 迁移。
- 配置字段 `server.database_url` / `server.db_schema`（环境变量 `AICODING_L2_DATABASE_URL` / `AICODING_L2_DB_SCHEMA`）。
- 无 SQLite 兼容分支；无内存/本地文件数据库。
