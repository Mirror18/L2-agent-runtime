# L2 · P1 阶段报告：配置、SQLite 存储、Trace 与 check

## 目标

实现严格校验的 TOML+env 配置、SQLite 三表运行存储、统一 JSONL Trace 与 `agent check`。

## 做了什么

- `config.py`：pydantic 模型（`extra="forbid"`），`AppConfig.load` 按 `--config > AICODING_AGENT_CONFIG > ./agent.toml > 内置默认` 加载，环境变量覆盖。
- `store/sqlite.py`：`runs` / `turns` / `tool_calls` 三表（WAL、外键开启）与 3 个索引；`create_run` / `record_turn` / `record_tool_call` / `finish_run` / `get_run` / `get_run_detail` / `list_runs`。
- `trace.py`：`TraceWriter` 追加 `agent_run` / `llm` / `tool` 事件，模块级写锁，写失败仅告警。
- `cli.py check`：校验配置、初始化 DB、检查 Docker 与网关 Key。

## 遇到的问题与解决

- 配置严格性与易用性：`extra="forbid"` 避免拼写错误静默失效，同时默认文件缺失时回退内置默认，便于快速启动。

## 验收对照

| 验收项 | 结果 |
|---|---|
| 配置校验 / DB 建表 CRUD / Trace 契约单测 | ✅ 67 passed（P1 阶段全量） |
| `agent check` | ✅ 输出配置、DB、Docker 与网关 Key 摘要 |
