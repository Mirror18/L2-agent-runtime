# L2 Agent 运行时 · CLI 参考

> 入口：console script `agent`（`pyproject.toml`）或 `python -m agent_runtime`（`agent_runtime/cli.py`）。
> 配置查找顺序：`--config` > `AICODING_AGENT_CONFIG` > `./agent.toml` > 内置默认。

## 命令总览

| 命令 | 说明 |
|---|---|
| `agent check` | 校验配置与 PostgreSQL schema（`l2`）、检查 Docker 沙箱（含 mounts 校验与遗留容器提示）与网关 Key |
| `agent run "<task>"` | 执行一次 Agent run |
| `agent serve` | 启动 HTTP API（uvicorn，默认 `127.0.0.1:8200`） |
| `agent runs list` | 列出运行记录 |
| `agent runs show <run_id>` | 查看运行详情（轮次、工具调用、token、耗时） |

## 参数明细

| 命令 | 参数 | 默认 | 说明 |
|---|---|---|---|
| 全部 | `--config PATH` | 见查找顺序 | TOML 配置文件 |
| `run` | `task`（位置参数） | 必填 | 任务描述 |
| | `--model M` | `[agent].model` | 覆盖模型 |
| | `--allow RULE` / `--deny RULE` | 配置默认 | 可重复，替换对应默认值；deny 优先 |
| | `--max-turns N` | `[agent].max_turns` | 覆盖最大轮数 |
| | `--trace-id ID` | 新生成 | 指定 trace_id |
| | `--json` | 关 | 输出完整结果 JSON |
| | `--no-stream` | 关 | 禁用流式（覆盖 `[agent].use_stream`） |
| `serve` | `--host` / `--port` | 配置值 | 覆盖监听地址/端口 |
| `runs list` | `--limit` / `--offset` / `--status` | `50` / `0` / 全部 | 分页与状态过滤 |
| `runs show` | `run_id`（位置参数）、`--json` | — | 查看指定运行详情 |

`agent run` 进度与工具摘要写 stderr，最终答案写 stdout（`--json` 输出完整 JSON）。

## 退出码

| 码 | 含义 |
|---:|---|
| `0` | `check` 通过 / `status="ok"` / 查询与 serve 正常退出 |
| `1` | 运行失败（`status="error"`）、配置或连接错误、参数非法 |
| `2` | `status="max_turns"`（达到轮数上限，非致命） |

## 速查

```bash
.venv/bin/agent check --config agent.toml
.venv/bin/agent run "用计算器工具算出 12*7 然后总结" --allow "calc.*" --json
.venv/bin/agent serve --host 127.0.0.1 --port 8200
.venv/bin/agent runs list --status ok --limit 20
.venv/bin/agent runs show run_<16hex> --json
```
