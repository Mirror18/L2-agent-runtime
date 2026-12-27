"""MCPManager 多 Server 聚合生命周期与工具分发调用测试。"""
from __future__ import annotations

import sys
from pathlib import Path
import pytest

from agent_runtime.config import MCPServerConfig
from agent_runtime.mcp.manager import MCPManager
from tests.integration.test_mcp_http import http_mcp_server  # reuse fixture


@pytest.fixture
def calc_stdio_config() -> MCPServerConfig:
    calc_path = str(Path(__file__).parent.parent.parent / "examples" / "mcp" / "calc_server.py")
    return MCPServerConfig(
        name="local_calc",
        transport="stdio",
        command=sys.executable,
        args=[calc_path],
    )


@pytest.mark.asyncio
async def test_manager_multi_server_aggregation(
    calc_stdio_config: MCPServerConfig,
    http_mcp_server: str,
) -> None:
    http_cfg = MCPServerConfig(
        name="remote_calc",
        transport="http",
        url=http_mcp_server,
    )
    manager = MCPManager([calc_stdio_config, http_cfg])
    try:
        await manager.ensure_started()
        assert manager.is_started is True
        assert manager.unavailable_servers == []

        # 验证工具发现与导出
        tools = manager.get_tools()
        names = [t["function"]["name"] for t in tools]
        assert "local_calc__add" in names
        assert "local_calc__multiply" in names
        assert "local_calc__echo" in names
        assert "remote_calc__add" in names
        assert "remote_calc__multiply" in names

        # 验证反查
        binding = manager.resolve_tool("local_calc__add")
        assert binding is not None
        assert binding.server == "local_calc"
        assert binding.tool == "add"

        # 验证分发调用
        text, is_err = await manager.call_tool("local_calc", "add", {"a": 3, "b": 4})
        assert text == "7"
        assert is_err is False

        text_rem, is_err_rem = await manager.call_tool("remote_calc", "multiply", {"a": 3, "b": 4})
        assert "12" in text_rem
        assert is_err_rem is False
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_manager_single_server_failure_degrades_gracefully(
    calc_stdio_config: MCPServerConfig,
) -> None:
    bad_cfg = MCPServerConfig(
        name="broken_server",
        transport="stdio",
        command="command_not_found_abcdef",
    )
    manager = MCPManager([bad_cfg, calc_stdio_config])
    try:
        # 不应抛异常，失败 server 降级记入 unavailable_servers
        await manager.ensure_started()
        assert "broken_server" in manager.unavailable_servers

        # 正常的 local_calc 依然可以工作
        tools = manager.get_tools()
        names = [t["function"]["name"] for t in tools]
        assert "local_calc__add" in names

        text, is_err = await manager.call_tool("local_calc", "multiply", {"a": 5, "b": 6})
        assert text == "30"
        assert is_err is False

        # 调用不可用 server 返回 tool error 消息
        text_bad, is_err_bad = await manager.call_tool("broken_server", "test", {})
        assert is_err_bad is True
        assert "[tool error]" in text_bad
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_manager_unknown_server_call() -> None:
    manager = MCPManager([])
    await manager.ensure_started()
    text, is_err = await manager.call_tool("unknown_server", "echo", {})
    assert is_err is True
    assert "[tool error]" in text
    await manager.aclose()
