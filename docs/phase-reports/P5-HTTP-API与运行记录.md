# L2 · P5 阶段报告：HTTP API、运行记录查询与 CLI 管理

## 目标

提供 `POST /v1/runs`、`GET /v1/runs/{run_id}`、`GET /v1/runs` 与 CLI `serve` / `runs list` / `runs show`。

## 做了什么

- `api/app.py` + `api/runs.py`：`create_app`、`lifespan`、`/healthz`、run 执行与详情/分页查询，404 `run_not_found`、422 参数校验、run 失败仍 200 + `status="error"`。
- `cli.py`：`serve` 委托 uvicorn；`runs list` 表格输出；`runs show --json` 对齐 GET 详情。
- Trace 三类事件父子指针与 `X-Trace-Id` 传递。

## 遇到的问题与解决

- run 失败与 HTTP 失败分离：遵循层间契约，run 级 `status=error` 返回 200 并带 `error` 字段，仅请求校验失败 422、未预期异常 500。

## 验收对照

| 验收项 | 结果 |
|---|---|
| HTTP API 执行/详情/分页/404/422 | ✅ `tests/test_api.py` |
| Trace `agent_run` / `llm` / `tool` 同 trace_id、parent 指向根 | ✅ |
| CLI `serve` / `runs list` / `runs show` | ✅ `tests/test_cli.py` |
| 全量单测 | ✅ 162 passed |
