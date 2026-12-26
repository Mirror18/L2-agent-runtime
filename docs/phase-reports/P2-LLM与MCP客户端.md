# L2 · P2 阶段报告：OpenAI 兼容 LLM 客户端与 MCP 双 transport

## 目标

实现通过 L1 网关调用模型的 `httpx` 客户端，并用官方 MCP SDK 接入 stdio 与 Streamable HTTP 两种 Server。

## 做了什么

- `llm.py`：`OpenAICompatClient` 支持非流式/SSE 流式、`tool_calls` 解析、usage 采集、`X-Trace-Id` 透传与超时。
- `mcp/tools.py`：统一 `ToolBinding`、模型侧命名 `<server>__<tool>`、`to_openai_tools`、`normalize_tool_result`。
- `mcp/client.py` + `mcp/manager.py`：`MCPServerConnection` 懒连接/调用/终止，`MCPManager` 工具聚合、按名调用、server 级失败降级与失效重连。
- `mcp/sandbox.py` 雏形与示例 `examples/mcp/{calc_server,http_server}.py`。

## 遇到的问题与解决

- 禁止自研 MCP 线协议：一律使用官方 `mcp` SDK（`mcp>=2,<3`）；示例服务端用标准库实现最小 JSON-RPC 作测试夹具。
- 不引入 `openai` SDK：用 `httpx` 直连 OpenAI 兼容协议，风格与 L1 一致。

## 验收对照

| 验收项 | 结果 |
|---|---|
| stub 网关 LLM 非流式/流式 + tool_calls | ✅ `tests/test_llm.py` |
| stdio + Streamable HTTP MCP 工具发现与调用 | ✅ `tests/test_mcp_*.py` |
