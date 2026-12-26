# L2 · P3 阶段报告：Agent loop、工具权限、上下文压缩与 CLI run

## 目标

实现纯逻辑 ReAct 循环、allow/deny 权限、上下文阈值压缩、RunService 编排与 `agent run`。

## 做了什么

- `policy.py`：`*` / `server.*` / `server.tool` 规则，deny 优先，请求级覆盖配置默认。
- `context.py`：token 估算、阈值触发、规则摘要追加 system（LLM 摘要失败时降级）与硬上限截断，保证消息配对合法。
- `loop.py`：`native` 主协议 + `react_text` 降级；工具错误/拒绝/未知工具转 `[tool error]` / `[tool denied]` 消息回模型自纠；`max_turns` / `max_tool_calls` 终止。
- `runner.py`：`RunService` 用 `asyncio.Lock` 串行 run，统一落 SQLite 与 Trace；`cli.py run` 端到端。

## 遇到的问题与解决

- 工具异常是否中断任务：统一收敛为 tool 消息，仅配置/网关/LLM 致命错误使 run `status="error"`。
- 压缩破坏 assistant/tool 配对：压缩后以 `validate_message_pairing` 断言保证协议合法，输入消息深拷贝不就地修改。

## 验收对照

| 验收项 | 结果 |
|---|---|
| mock LLM + ≥2 工具端到端、deny 后继续、max_turns、>80% 压缩 | ✅ `tests/test_policy/context/loop/runner/e2e_cli.py` 122 passed |
| `agent run` 一条命令跑通 | ✅ stub HTTP 网关 + 真实 stdio MCP，退出码 0/1/2 正确 |
