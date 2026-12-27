"""真实 Streamable HTTP MCP 客户端单元测试。"""
from __future__ import annotations

import socket
import threading
import time
from collections.abc import Generator
import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer

from agent_runtime.config import MCPServerConfig
from agent_runtime.mcp.client import MCPServerConnection, MCPClientError
from agent_runtime.mcp.tools import normalize_tool_result


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def http_mcp_server() -> Generator[str, None, None]:
    port = find_free_port()
    server = MCPServer(name="test_http_calc")

    @server.tool(description="计算两数之和")
    def add(a: float, b: float) -> float:
        return a + b

    @server.tool(description="计算两数之积")
    def multiply(a: float, b: float) -> float:
        return a * b

    app = server.streamable_http_app()
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(cfg)

    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()

    url = f"http://127.0.0.1:{port}/mcp"

    # 等待 server 监听就绪
    for _ in range(50):
        if srv.started:
            break
        time.sleep(0.05)

    try:
        yield url
    finally:
        srv.should_exit = True
        thread.join(timeout=2.0)


@pytest.mark.asyncio
async def test_http_mcp_list_tools(http_mcp_server: str) -> None:
    cfg = MCPServerConfig(
        name="remote_calc",
        transport="http",
        url=http_mcp_server,
    )
    conn = MCPServerConnection(cfg)
    try:
        await conn.connect(timeout_s=5.0)
        assert conn.is_connected is True

        tools = await conn.list_tools(timeout_s=5.0)
        names = [t.name for t in tools]
        assert "add" in names
        assert "multiply" in names
    finally:
        await conn.close()
        assert conn.is_connected is False


@pytest.mark.asyncio
async def test_http_mcp_call_tool(http_mcp_server: str) -> None:
    cfg = MCPServerConfig(
        name="remote_calc",
        transport="http",
        url=http_mcp_server,
    )
    conn = MCPServerConnection(cfg)
    try:
        await conn.connect(timeout_s=5.0)

        res = await conn.call_tool("multiply", {"a": 9, "b": 8})
        text, is_err = normalize_tool_result(res)
        assert "72" in text
        assert is_err is False
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_http_mcp_unreachable_raises() -> None:
    dead_port = find_free_port()
    cfg = MCPServerConfig(
        name="dead_server",
        transport="http",
        url=f"http://127.0.0.1:{dead_port}/mcp",
    )
    conn = MCPServerConnection(cfg)
    with pytest.raises(MCPClientError):
        await conn.connect(timeout_s=1.0)
    assert conn.is_connected is False
