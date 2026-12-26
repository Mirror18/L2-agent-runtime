"""MCP 工具模型、命名编码与结果归一化单元测试。"""
from __future__ import annotations

from mcp.types import CallToolResult, TextContent, ImageContent, Tool as McpTool

from agent_runtime.mcp.tools import ToolRegistry, normalize_tool_result


def test_tool_registry_naming_and_resolve() -> None:
    registry = ToolRegistry()
    b = registry.register(
        server="calc_server",
        tool="add_numbers",
        description="Add two numbers",
        input_schema={"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}},
    )
    assert b.model_name == "calc_server__add_numbers"
    assert b.canonical_name == "calc_server.add_numbers"

    # 反查
    resolved = registry.resolve("calc_server__add_numbers")
    assert resolved is not None
    assert resolved.server == "calc_server"
    assert resolved.tool == "add_numbers"

    # OpenAI tools 格式输出
    tools = registry.to_openai_tools()
    assert len(tools) == 1
    fn = tools[0]["function"]
    assert fn["name"] == "calc_server__add_numbers"
    assert fn["description"] == "Add two numbers"
    assert "properties" in fn["parameters"]


def test_tool_registry_long_name_hash() -> None:
    registry = ToolRegistry()
    long_server = "extremely_long_server_name_for_enterprise_database_service"
    long_tool = "perform_complex_analytical_query_and_summarize_results_v2"
    b = registry.register(long_server, long_tool)

    assert len(b.model_name) <= 64
    assert "_" in b.model_name
    # 可以通过 model_name 准确反查
    resolved = registry.resolve(b.model_name)
    assert resolved is not None
    assert resolved.server == long_server
    assert resolved.tool == long_tool


def test_tool_registry_register_mcp_tool() -> None:
    registry = ToolRegistry()
    mcp_tool = McpTool(
        name="echo",
        description="Echo string",
        input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
    )
    b = registry.register_mcp_tool("util", mcp_tool)
    assert b.model_name == "util__echo"
    assert b.description == "Echo string"
    assert b.input_schema["properties"]["text"]["type"] == "string"


def test_normalize_tool_result_text_and_error() -> None:
    # 正常文本
    res = CallToolResult(
        content=[TextContent(type="text", text="12 * 7 = 84")],
        is_error=False,
    )
    text, is_err = normalize_tool_result(res)
    assert text == "12 * 7 = 84"
    assert is_err is False

    # 错误结果自动加 [tool error] 前缀
    err_res = CallToolResult(
        content=[TextContent(type="text", text="division by zero")],
        is_error=True,
    )
    err_text, is_err = normalize_tool_result(err_res)
    assert err_text == "[tool error] division by zero"
    assert is_err is True


def test_normalize_tool_result_non_text_and_structured() -> None:
    # 包含图片和文本
    res = CallToolResult(
        content=[
            TextContent(type="text", text="Graph generated:"),
            ImageContent(type="image", data="aW1hZ2VkYXRh", mime_type="image/png"),
        ],
        is_error=False,
    )
    text, is_err = normalize_tool_result(res)
    assert "Graph generated:" in text
    assert "[image omitted: image/png" in text
    assert is_err is False

    # 仅 structuredContent
    res_struct = CallToolResult(
        content=[],
        structured_content={"status": "ok", "value": 42},
        is_error=False,
    )
    text_s, is_err_s = normalize_tool_result(res_struct)
    assert '"status": "ok"' in text_s
    assert '"value": 42' in text_s


def test_normalize_tool_result_truncation() -> None:
    long_text = "x" * 5000
    res = CallToolResult(content=[TextContent(type="text", text=long_text)], is_error=False)
    text, is_err = normalize_tool_result(res, max_chars=200)

    assert len(text) <= 220
    assert "... [truncated" in text
    assert is_err is False
