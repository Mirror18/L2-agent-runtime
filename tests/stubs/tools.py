"""stub 工具提供者：用于 loop 单元测试（不起 MCP 子进程）。"""
from __future__ import annotations

import asyncio
from typing import Any

from agent_runtime.mcp.tools import ToolBinding, ToolRegistry


class FakeTools:
    """内存工具提供者：ToolRegistry + 可编程工具结果/异常/超时。"""

    def __init__(self, tools: list[tuple[str, str]] | None = None) -> None:
        self.registry = ToolRegistry()
        for server, tool in tools or [("calc", "add"), ("calc", "multiply"), ("calc", "echo")]:
            self.registry.register(
                server,
                tool,
                description=f"{tool} tool",
                input_schema={
                    "type": "object",
                    "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                },
            )
        self.calls: list[dict[str, Any]] = []
        self.handlers: dict[tuple[str, str], Any] = {}
        self.default_result: tuple[str, bool] = ("ok", False)
        self.unavailable_servers: list[str] = []

    def get_tools(self) -> list[dict[str, Any]]:
        return self.registry.to_openai_tools()

    def resolve(self, model_name: str) -> ToolBinding | None:
        return self.registry.resolve(model_name)

    def resolve_canonical(self, server: str, tool: str) -> ToolBinding | None:
        return self.registry.resolve_canonical(server, tool)

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> tuple[str, bool]:
        self.calls.append(
            {
                "server": server,
                "tool": tool,
                "arguments": arguments or {},
                "timeout_s": timeout_s,
            }
        )
        handler = self.handlers.get((server, tool))
        if handler is None:
            return self.default_result
        outcome = handler(arguments or {})
        if asyncio.iscoroutine(outcome):
            return await outcome
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome
