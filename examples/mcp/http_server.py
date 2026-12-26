#!/usr/bin/env python3
"""Streamable HTTP MCP Server 示例（基于官方 MCP SDK 的 MCPServer）。

提供基础计算工具并绑定在指定端口（默认 127.0.0.1:8210/mcp），供 L2 运行时以 HTTP transport 接入。
"""
from __future__ import annotations

import argparse
import uvicorn
from mcp.server.mcpserver import MCPServer

mcp = MCPServer(name="http_calc")


@mcp.tool(description="计算两数之和 (a + b)")
def add(a: float, b: float) -> float:
    return a + b


@mcp.tool(description="计算两数之积 (a * b)")
def multiply(a: float, b: float) -> float:
    return a * b


@mcp.tool(description="回显文本")
def echo(text: str) -> str:
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description="启动 Streamable HTTP MCP Server")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址")
    parser.add_argument("--port", type=int, default=8210, help="监听端口")
    args = parser.parse_args()

    app = mcp.streamable_http_app()
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
