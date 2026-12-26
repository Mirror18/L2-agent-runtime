"""单个 MCP Server 连接封装（stdio / Streamable HTTP / stdio + Docker 沙箱）。

公开接口：`MCPServerConnection`、`MCPClientError`、`MCPConnectError`、`MCPToolTimeout`。
通过官方 `mcp` Python SDK 管理单个连接生命周期；异常转为 `MCPClientError` 子类。
`sandbox=True` 的 stdio server 用 `docker run -i --rm ...` 作为 SDK 的 stdio 子进程
（argv 由 `mcp/sandbox.py` 构造），关闭/超时时 `docker rm -f` 兜底清理容器。

实现要点：官方 SDK 的 stdio transport 基于 anyio task group（cancel scope 绑定到进入它的
task）。多个连接若在调用方 task 里交错进入/退出，会触发
`Attempted to exit a cancel scope that isn't the current task's current cancel scope`。
因此每个连接由**独立的 session task** 持有：该 task 负责 `Client.__aenter__` / 所有
`list_tools` / `call_tool` 请求 / `Client.__aexit__`，调用方通过命令队列与 Future 交互。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

from agent_runtime.config import MCPServerConfig, SandboxConfig
from agent_runtime.mcp.sandbox import (
    SandboxSpec,
    build_docker_run_args,
    cleanup_container,
    new_container_name,
)

logger = logging.getLogger(__name__)

_CLOSE_GRACE_S = 5.0
_TASK_JOIN_TIMEOUT_S = 5.0


class MCPClientError(Exception):
    """MCP 客户端连接、初始化或工具调用失败。"""


class MCPConnectError(MCPClientError):
    """连接/握手/工具发现失败（`MCPClientError` 的子类，保持向后兼容）。"""


class MCPToolTimeout(MCPClientError):
    """单次工具调用超时（调用方应清理沙箱容器并标记连接失效）。"""


@dataclass(slots=True)
class _Command:
    """发往 session task 的请求（在 session task 内执行 SDK 调用）。"""

    kind: str  # list_tools | call_tool | close
    name: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    future: asyncio.Future[Any] | None = None


class MCPServerConnection:
    """单个 MCP Server 的会话连接封装（stdio 直跑 / stdio + Docker / Streamable HTTP）。"""

    def __init__(
        self,
        config: MCPServerConfig,
        sandbox_cfg: SandboxConfig | None = None,
        base_dir: str | Path | None = None,
    ) -> None:
        self.config = config
        self.name = config.name
        self.transport_type = config.transport
        self.sandbox_cfg = sandbox_cfg
        self.base_dir = base_dir
        self._http_client: httpx2.AsyncClient | None = None
        self._is_connected = False
        self._container_name: str | None = None
        self._spec: SandboxSpec | None = None
        self._task: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[_Command] | None = None
        self._ready: asyncio.Future[None] | None = None

    @property
    def is_connected(self) -> bool:
        """当前是否处于已连接状态。"""
        return self._is_connected

    @property
    def is_sandboxed(self) -> bool:
        """是否为 Docker 沙箱 server。"""
        return bool(self.config.sandbox and self.transport_type == "stdio")

    @property
    def container_name(self) -> str | None:
        """当前沙箱容器名（非沙箱为 None）。"""
        return self._container_name

    def _build_server_params(self) -> tuple[Any, float]:
        """构造传给官方 SDK `Client` 的 server 描述与连接超时。"""
        if self.transport_type == "stdio":
            if not self.config.command:
                raise MCPConnectError(f"Server {self.name!r} 未指定 command")

            if self.is_sandboxed:
                self._spec = SandboxSpec.from_configs(self.sandbox_cfg, self.config)
                self._container_name = new_container_name(self.name)
                docker_args = build_docker_run_args(
                    name=self._container_name,
                    image=self._spec.image,
                    cmd=self.config.command,
                    args=list(self.config.args),
                    spec=self._spec,
                    mounts=list(self.config.mounts),
                    env=dict(self.config.env) if self.config.env else None,
                    base_dir=self.base_dir,
                )
                server_params = StdioServerParameters(
                    command="docker",
                    args=docker_args,
                    env=None,
                    cwd=None,
                )
                logger.info(
                    "沙箱 server %r 启动容器 %s（image=%s, network=%s, memory=%s）",
                    self.name,
                    self._container_name,
                    self._spec.image,
                    "bridge" if self._spec.network else "none",
                    self._spec.memory,
                )
                return server_params, self._spec.startup_timeout_s

            return (
                StdioServerParameters(
                    command=self.config.command,
                    args=list(self.config.args),
                    env=dict(self.config.env) if self.config.env else None,
                    cwd=self.config.cwd,
                ),
                15.0,
            )

        if self.transport_type == "http":
            if not self.config.url:
                raise MCPConnectError(f"Server {self.name!r} 未指定 url")
            if self.config.headers:
                self._http_client = httpx2.AsyncClient(headers=self.config.headers)
                transport = streamable_http_client(self.config.url, http_client=self._http_client)
                return transport, 15.0
            return self.config.url, 15.0

        raise MCPConnectError(f"不支持的 transport 类型: {self.transport_type!r}")

    async def connect(self, timeout_s: float = 15.0) -> None:
        """建立 MCP 会话连接并完成协议握手。

        输入：
            timeout_s: 连接与握手超时时间（秒）；沙箱 server 改用
                `SandboxSpec.startup_timeout_s`（默认 60s，覆盖容器启动 + MCP initialize）

        副作用：
            stdio 启动子进程；沙箱启动 docker 容器；http 发起网络握手。
            失败时抛出 `MCPConnectError`，并清理已启动的沙箱容器。
        """
        if self._is_connected and self._task is not None:
            return

        try:
            server_ref, default_timeout = self._build_server_params()
            effective_timeout = (
                self._spec.startup_timeout_s if self._spec is not None else timeout_s
            )
            if default_timeout and self._spec is None:
                effective_timeout = timeout_s

            loop = asyncio.get_running_loop()
            self._ready = loop.create_future()
            self._queue = asyncio.Queue()
            self._task = asyncio.create_task(self._session_main(server_ref))

            await asyncio.wait_for(self._ready, timeout=effective_timeout)
            self._is_connected = True
            logger.info("MCP server %r (%s) 连接成功", self.name, self.transport_type)
        except asyncio.TimeoutError as exc:
            await self.terminate()
            raise MCPConnectError(
                f"连接 MCP server {self.name!r} 超时（>{effective_timeout}s）"
            ) from exc
        except MCPClientError:
            await self.terminate()
            raise
        except Exception as exc:
            await self.terminate()
            raise MCPConnectError(
                f"连接 MCP server {self.name!r} 失败: {exc}"
            ) from exc

    async def _session_main(self, server_ref: Any) -> None:
        """连接专属的 session task：进入 SDK 客户端、顺序执行命令、退出并清理。"""
        client: Client | None = None
        ready = self._ready
        queue = self._queue
        assert ready is not None and queue is not None

        try:
            client = Client(server_ref)
            await client.__aenter__()
        except BaseException as exc:  # noqa: BLE001 - 连接失败需回传给 connect()
            if not ready.done():
                ready.set_exception(
                    exc if isinstance(exc, Exception) else RuntimeError(f"连接被取消: {exc!r}")
                )
            await self._release_resources(client)
            return

        if not ready.done():
            ready.set_result(None)

        try:
            while True:
                command = await queue.get()
                if command.kind == "close":
                    if command.future is not None and not command.future.done():
                        command.future.set_result(None)
                    break
                future = command.future
                try:
                    if command.kind == "list_tools":
                        res = await client.list_tools()
                        result: Any = list(res.tools)
                    elif command.kind == "call_tool":
                        result = await client.call_tool(
                            name=command.name,
                            arguments=command.arguments or {},
                        )
                    else:
                        raise MCPClientError(f"未知命令: {command.kind}")
                except BaseException as exc:  # noqa: BLE001 - 回传给调用方 Future
                    if future is not None and not future.done():
                        if isinstance(exc, Exception):
                            future.set_exception(exc)
                        else:
                            future.cancel()
                else:
                    if future is not None and not future.done():
                        future.set_result(result)
        finally:
            self._is_connected = False
            await self._release_resources(client)

    async def _release_resources(self, client: Client | None) -> None:
        """在 session task 内退出 SDK 客户端并释放 HTTP 资源（同 task 退出 cancel scope）。"""
        if client is not None:
            try:
                await client.__aexit__(None, None, None)
            except BaseException as exc:  # noqa: BLE001 - 关闭失败只告警
                logger.warning("关闭 MCP server %r 会话时异常: %s", self.name, exc)
        if self._http_client is not None:
            http_client = self._http_client
            self._http_client = None
            try:
                if not http_client.is_closed:
                    await http_client.aclose()
            except Exception as exc:  # noqa: BLE001 - 关闭失败只告警
                logger.warning("关闭 HTTP 客户端时异常: %s", exc)

    async def _request(self, command: _Command, timeout_s: float, timeout_exc: Exception) -> Any:
        """向 session task 提交命令并等待结果（超时抛指定异常）。"""
        if self._queue is None or self._task is None or self._task.done():
            raise MCPConnectError(f"Server {self.name!r} 尚未建立连接")
        loop = asyncio.get_running_loop()
        command.future = loop.create_future()
        self._queue.put_nowait(command)
        try:
            return await asyncio.wait_for(command.future, timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            raise timeout_exc from exc

    async def list_tools(self, timeout_s: float = 15.0) -> list[Any]:
        """查询该 Server 暴露的工具列表。"""
        if not self._is_connected:
            raise MCPConnectError(f"Server {self.name!r} 尚未建立连接")
        try:
            return await self._request(
                _Command(kind="list_tools"),
                timeout_s,
                MCPConnectError(f"查询 Server {self.name!r} 工具列表超时"),
            )
        except MCPConnectError:
            raise
        except Exception as exc:
            raise MCPConnectError(f"查询 Server {self.name!r} 工具列表失败: {exc}") from exc

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        timeout_s: float = 30.0,
    ) -> Any:
        """调用指定工具并返回原生 CallToolResult 对象。

        超时抛 `MCPToolTimeout`；其他异常抛 `MCPClientError`（连接可能已失效）。
        """
        if not self._is_connected:
            raise MCPConnectError(f"Server {self.name!r} 尚未建立连接")
        try:
            return await self._request(
                _Command(kind="call_tool", name=name, arguments=arguments or {}),
                timeout_s,
                MCPToolTimeout(
                    f"调用 Server {self.name!r} 工具 {name!r} 超时（>{timeout_s}s）"
                ),
            )
        except MCPToolTimeout:
            raise
        except MCPClientError:
            raise
        except Exception as exc:
            raise MCPClientError(f"调用 Server {self.name!r} 工具 {name!r} 异常: {exc}") from exc

    async def terminate(self) -> None:
        """强制终止连接：沙箱 server 先 `docker rm -f` 杀容器，再关闭会话。

        用于工具调用超时/协议异常/启动超时等场景：先杀容器让阻塞中的 SDK 调用立即返回，
        再让 session task 自行退出（不等待 SDK 的进程优雅退出宽限期）。
        """
        container = self._container_name
        if container is not None:
            self._container_name = None
            try:
                await cleanup_container(container)
            except Exception as exc:  # noqa: BLE001 - 清理失败只告警
                logger.warning("强制清理沙箱容器 %s 时异常: %s", container, exc)
        await self.close()

    async def close(self) -> None:
        """优雅关闭 MCP 会话连接与子进程 / HTTP 资源；沙箱 server 额外 `docker rm -f` 兜底。

        先向 session task 发送 close 命令并等待其在自身 task 内退出 SDK 客户端；
        超过宽限期仍未退出则取消该 task（避免 anyio cancel scope 跨 task 退出错误）。
        """
        self._is_connected = False
        task = self._task
        queue = self._queue
        if task is not None and queue is not None and not task.done():
            loop = asyncio.get_running_loop()
            future: asyncio.Future[None] = loop.create_future()
            queue.put_nowait(_Command(kind="close", future=future))
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=_CLOSE_GRACE_S)
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=_TASK_JOIN_TIMEOUT_S)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    logger.warning("MCP server %r 的 session task 未能及时退出", self.name)
            except asyncio.CancelledError:
                pass
        self._task = None
        self._queue = None
        self._ready = None

        if self._container_name is not None:
            container = self._container_name
            self._container_name = None
            try:
                await cleanup_container(container)
            except Exception as exc:  # noqa: BLE001 - 清理失败只告警
                logger.warning("清理沙箱容器 %s 时异常: %s", container, exc)
