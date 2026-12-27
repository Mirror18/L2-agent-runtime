# L2 Agent 运行时 · 配置参考

> 事实清单；配置模型在 `agent_runtime/config.py`（pydantic，`extra="forbid"`），
> 示例 `docs/config.example.toml` 保持原位（被测试与部署脚本引用）。

## 配置查找与覆盖

`AppConfig.load(path?, env?)` 顺序：`--config` > `AICODING_AGENT_CONFIG` > `./agent.toml` > 内置默认。
显式路径/环境变量指定文件不存在抛 `ConfigError`；默认文件不存在时用内置默认。

| 环境变量 | 覆盖项 |
|---|---|
| `AICODING_AGENT_CONFIG` | 配置文件路径 |
| `AICODING_TRACE_DIR` | `server.trace_dir` |
| `AICODING_GATEWAY_URL` | `gateway.base_url` |
| `AICODING_GATEWAY_KEY` | 网关 Bearer Key（默认由 `gateway.api_key_env` 指定读取此变量） |
| `AICODING_L2_DATABASE_URL` | `server.database_url`（兜底 `AICODING_DATABASE_URL`） |
| `AICODING_L2_DB_SCHEMA` | `server.db_schema` |

优先级：命令行 > 环境变量 > TOML > 内置默认。校验失败抛 `ConfigError`。

## TOML 各节

### `[server]`

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `host` | str | `"127.0.0.1"` | 监听地址 |
| `port` | int | `8200` | 1–65535 |
| `database_url` | str | `"postgresql://aicoding:aicoding@127.0.0.1:55432/aicoding"` | PostgreSQL 连接串 |
| `db_schema` | str | `"l2"` | 本层 schema（Flyway 管理） |
| `trace_dir` | str | `"./traces"` | Trace JSONL 目录 |

### `[agent]`

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `model` | str | `"qwen3-0.6b"` | 传给 L1 的模型名 |
| `max_turns` | int | `8` | ≥1 |
| `max_tool_calls` | int | `16` | ≥0，0 表示不限 |
| `tool_protocol` | `"native" \| "react_text"` | `"native"` | 原生 tool_calls 主协议 / 文本 JSON 降级 |
| `use_stream` | bool | `true` | LLM 调用是否流式 |
| `temperature` | float \| null | `0.0` | `[0, 2]`；工具选择需要可复现，默认 0.0 |
| `tool_timeout_s` | float | `30.0` | >0 |
| `connect_timeout_s` | float | `15.0` | >0 |
| `llm_timeout_s` | float | `120.0` | >0 |
| `context_window_tokens` | int | `12288` | ≥1（与 L0 有效上下文一致） |
| `compact_threshold_ratio` | float | `0.8` | `(0, 1]` |
| `keep_recent_turns` | int | `2` | ≥1 |
| `tool_output_max_chars` | int | `4000` | ≥1 |
| `summarize` | bool | `true` | 压缩时是否用 LLM 摘要 |

### `[gateway]`

| 字段 | 默认 | 说明 |
|---|---|---|
| `base_url` | `"http://127.0.0.1:8100/v1"` | 必须 `http(s)://` |
| `api_key_env` | `"AICODING_GATEWAY_KEY"` | 读取网关 Key 的环境变量名（不保存密钥本身） |

### `[policy]`

| 字段 | 默认 | 说明 |
|---|---|---|
| `default_allow` | `["*"]` | 规则语法 `*`、`server.*`、`server.tool` |
| `default_deny` | `[]` | deny 优先；请求级 `tools_allow`/`tools_deny` 替换对应默认值 |

### `[sandbox]`（仅 `sandbox=true` 的 stdio MCP Server 生效）

| 字段 | 默认 | 说明 |
|---|---|---|
| `image` | `"python:3.12-slim"` | Docker 镜像 |
| `memory` | `"256m"` | 格式：数字 + 可选单位 `[bkmgBKMG]?` |
| `cpus` | `0.5` | >0 |
| `pids_limit` | `64` | >0 |
| `network` | `false` | 无网络 |
| `read_only` | `true` | 只读根文件系统 |
| `user` | `"65534:65534"` | 非 root |
| `startup_timeout_s` | `60.0` | >0 |

### `[[mcp_servers]]`

| 字段 | 类型 | 说明 |
|---|---|---|
| `name` | str | 必填、唯一，`^[a-zA-Z0-9_-]+$` |
| `transport` | `"stdio" \| "http"` | 默认 `stdio` |
| `enabled` | bool | 默认 `true` |
| `command` / `args` / `env` / `cwd` | — | stdio 必填 `command` |
| `sandbox` | bool | 仅 stdio 可 true；`http` 配 `sandbox=true` 报错 |
| `mounts` | list[str] | 必须 `host_path:container_path:ro`（显式 `:ro`，禁止 `:rw`） |
| `url` / `headers` / `timeout_s` | — | `http` 必填 `http(s)://` `url`，`timeout_s` 默认 `15.0` |
| 沙箱覆盖 | `image` / `memory` / `cpus` / `pids_limit` / `network` / `read_only` / `user` / `startup_timeout_s` | 合并 `[sandbox]` 全局默认 |

## 校验规则汇总

所有模型 `extra="forbid"`（未知字段报错）；端口 1–65535；`compact_threshold_ratio ∈ (0,1]`；
`transport="http"` 不允许 `sandbox=true`；`sandbox=true` 的 stdio 必须有 `command`；mounts 必须 `:ro`；
mcp server 名称唯一且匹配 `^[a-zA-Z0-9_-]+$`；权限规则仅 `*`/`server.*`/`server.tool`。
