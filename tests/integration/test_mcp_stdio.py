"""真实 stdio MCP 客户端（calc_server.py 子进程）单元测试。"""
from __future__ import annotations

import sys
from pathlib import Path
import pytest

from agent_runtime.config import MCPServerConfig
from agent_runtime.mcp.client import MCPServerConnection, MCPClientError
from agent_runtime.mcp.tools import normalize_tool_result


@pytest.fixture
def calc_server_config() -> MCPServerConfig:
    calc_path = str(Path(__file__).parent.parent.parent / "examples" / "mcp" / "calc_server.py")
    return MCPServerConfig(
        name="calc",
        transport="stdio",
        command=sys.executable,
        args=[calc_path],
    )


@pytest.mark.asyncio
async def test_stdio_calc_server_list_tools(calc_server_config: MCPServerConfig) -> None:
    conn = MCPServerConnection(calc_server_config)
    try:
        await conn.connect(timeout_s=5.0)
        assert conn.is_connected is True

        tools = await conn.list_tools(timeout_s=5.0)
        names = [t.name for t in tools]
        assert "add" in names
        assert "multiply" in names
        assert "echo" in names
    finally:
        await conn.close()
        assert conn.is_connected is False


@pytest.mark.asyncio
async def test_stdio_calc_server_call_tools(calc_server_config: MCPServerConfig) -> None:
    conn = MCPServerConnection(calc_server_config)
    try:
        await conn.connect(timeout_s=5.0)

        # 1. add
        res_add = await conn.call_tool("add", {"a": 12, "b": 7})
        text, is_err = normalize_tool_result(res_add)
        assert text == "19"
        assert is_err is False

        # 2. multiply
        res_mul = await conn.call_tool("multiply", {"a": 12, "b": 7})
        text, is_err = normalize_tool_result(res_mul)
        assert text == "84"
        assert is_err is False

        # 3. echo
        res_echo = await conn.call_tool("echo", {"text": "hello mcp"})
        text, is_err = normalize_tool_result(res_echo)
        assert text == "hello mcp"
        assert is_err is False

        # 4. 未知工具触发 isError
        res_unknown = await conn.call_tool("non_existent", {})
        text, is_err = normalize_tool_result(res_unknown)
        assert is_err is True
        assert "[tool error]" in text

        # 5. 参数缺失异常触发 isError
        res_bad_args = await conn.call_tool("add", {"a": 1})
        text, is_err = normalize_tool_result(res_bad_args)
        assert is_err is True
        assert "[tool error]" in text
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_stdio_bad_command_raises() -> None:
    bad_cfg = MCPServerConfig(
        name="bad",
        transport="stdio",
        command="non_existent_command_12345",
    )
    conn = MCPServerConnection(bad_cfg)
    with pytest.raises(MCPClientError) as exc_info:
        await conn.connect(timeout_s=2.0)
    assert "失败" in str(exc_info.value) or "No such file" in str(exc_info.value)
    assert conn.is_connected is False
