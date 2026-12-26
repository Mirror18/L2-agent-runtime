# L2 · 配置工具权限策略（allow / deny）

> 目标：限制 Agent 可调用的 MCP 工具，并在被拒后让模型自纠而非中断 run。
> 原理见 [`../explanation/design.md`](../explanation/design.md) §5；实现 `agent_runtime/policy.py`。

## 规则语法

仅三种形式：`*`（全部）、`server.*`（某 server 全部工具）、`server.tool`（精确工具）。
`server` 仅允许 `[a-zA-Z0-9_-]+`；非法规则在构造 `ToolPolicy` 时抛 `ValueError`。
**deny 始终优先于 allow**。

## 配置级默认规则

```toml
[policy]
default_allow = ["*"]
default_deny = ["calc.multiply"]
```

## 请求级覆盖

`POST /v1/runs` 的 `tools_allow` / `tools_deny` 或 CLI `--allow` / `--deny` 会**替换**对应的配置默认值：

```bash
.venv/bin/agent run "请计算 12*7" --deny "calc.multiply"
```

```bash
curl -s -X POST http://127.0.0.1:8200/v1/runs \
  -H 'Content-Type: application/json' \
  -d '{"task":"请计算 12*7","tools_deny":["calc.multiply"]}'
```

`tools_allow=[]` 等价追加 `deny=["*"]`（不允许任何工具）。

## 拒绝后的行为

- 工具**不实际调用** MCP Server；
- 回填 `role="tool"` 消息：`[tool denied] Tool '<server>.<tool>' is denied by policy.`，
  `denied=true`、`is_error=true`，模型收到后可自纠继续；
- `tool_calls` 表记录 `denied=1, is_error=1`；Trace `tool` 事件 `attrs.denied=true, status="error"`；
- `agent_run` 的 `attrs.denied_tool_calls` 汇总拦截次数。

## 实测参考

2026-12-27 真实 L1+L0 链路中 `--deny "calc.multiply"` 请求 `12*7`：工具被拦截且未执行，
模型收到 `[tool denied]` 后输出合理解释，run 仍 `status=ok`。详见 `../findings.md` P6 节。
