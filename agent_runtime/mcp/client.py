"""单个 MCP Server 连接封装（stdio 与 Streamable HTTP，基于官方 mcp.Client）。

公开接口：`MCPServerConnection`、`MCPClientError`。
通过官方 `mcp` Python SDK 管理单个连接生命周期；异常转为 `MCPClientError`。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx2
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

from agent_runtime.config import MCPServerConfig

logger = logging.getLogger(__name__)


class MCPClientError(Exception):
    """MCP 客户端连接、初始化或工具调用失败。"""


class MCPServerConnection:
    """单个 MCP Server 的会话连接封装。"""

    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self.name = config.name
        self.transport_type = config.transport
        self._client: Client | None = None
        self._http_client: httpx2.AsyncClient | None = None
        self._is_connected = False

    @property
    def is_connected(self) -> bool:
        """当前是否处于已连接状态。"""
        return self._is_connected

    async def connect(self, timeout_s: float = 15.0) -> None:
        """建立 MCP 会话连接并完成协议握手。

        输入：
            timeout_s: 连接与握手超时时间（秒）

        副作用：
            stdio 启动子进程；http 发起网络握手。失败时抛出 MCPClientError。
        """
        if self._is_connected and self._client is not None:
            return

        try:
            if self.transport_type == "stdio":
                if not self.config.command:
                    raise MCPClientError(f"Server {self.name!r} 未指定 command")

                server_params = StdioServerParameters(
                    command=self.config.command,
                    args=list(self.config.args),
                    env=dict(self.config.env) if self.config.env else None,
                    cwd=self.config.cwd,
                )
                self._client = Client(server_params)
            elif self.transport_type == "http":
                if not self.config.url:
                    raise MCPClientError(f"Server {self.name!r} 未指定 url")

                if self.config.headers:
                    self._http_client = httpx2.AsyncClient(headers=self.config.headers)
                    transport = streamable_http_client(self.config.url, http_client=self._http_client)
                    self._client = Client(transport)
                else:
                    self._client = Client(self.config.url)
            else:
                raise MCPClientError(f"不支持的 transport 类型: {self.transport_type!r}")

            await asyncio.wait_for(self._client.__aenter__(), timeout=timeout_s)
            self._is_connected = True
            logger.info("MCP server %r (%s) 连接成功", self.name, self.transport_type)
        except asyncio.TimeoutError as exc:
            await self.close()
            raise MCPClientError(
                f"连接 MCP server {self.name!r} 超时（>{timeout_s}s）"
            ) from exc
        except Exception as exc:
            await self.close()
            raise MCPClientError(
                f"连接 MCP server {self.name!r} 失败: {exc}"
            ) from exc

    async def list_tools(self, timeout_s: float = 15.0) -> list[Any]:
        """查询该 Server 暴露的工具列表。"""
        if not self._is_connected or self._client is None:
            raise MCPClientError(f"Server {self.name!r} 尚未建立连接")

        try:
            res = await asyncio.wait_for(self._client.list_tools(), timeout=timeout_s)
            return list(res.tools)
        except asyncio.TimeoutError as exc:
            raise MCPClientError(f"查询 Server {self.name!r} 工具列表超时") from exc
        except Exception as exc:
            self._is_connected = False
            raise MCPClientError(f"查询 Server {self.name!r} 工具列表失败: {exc}") from exc

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        timeout_s: float = 30.0,
    ) -> Any:
        """调用指定工具并返回原生 CallToolResult 对象。"""
        if not self._is_connected or self._client is None:
            raise MCPClientError(f"Server {self.name!r} 尚未建立连接")

        try:
            res = await asyncio.wait_for(
                self._client.call_tool(name=name, arguments=arguments or {}),
                timeout=timeout_s,
            )
            return res
        except asyncio.TimeoutError as exc:
            raise MCPClientError(f"调用 Server {self.name!r} 工具 {name!r} 超时（>{timeout_s}s）") from exc
        except Exception as exc:
            raise MCPClientError(f"调用 Server {self.name!r} 工具 {name!r} 异常: {exc}") from exc

    async def close(self) -> None:
        """优雅关闭 MCP 会话连接与子进程 / HTTP 资源。"""
        self._is_connected = False
        client = self._client
        self._client = None

        if client is not None:
            try:
                await client.__aexit__(None, None, None)
            except Exception as exc:
                logger.warning("关闭 MCP server %r 时异常: %s", self.name, exc)

        if self._http_client is not None and not self._http_client.is_closed:
            try:
                await self._http_client.aclose()
            except Exception as exc:
                logger.warning("关闭 HTTP 客户端时异常: %s", exc)
            finally:
                self._http_client = None
