"""MCP Server 多实例生命周期聚合与工具调用路由管理器。

公开接口：`MCPManager`。
支持懒连接、单 server 失败降级、Docker 沙箱 server、OpenAI 工具 schema 导出、
错误捕获与结果归一化；沙箱 server 超时/异常后清理容器并标记连接失效，下次 run 重连。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from agent_runtime.config import MCPServerConfig, SandboxConfig
from agent_runtime.mcp.client import (
    MCPClientError,
    MCPServerConnection,
    MCPToolTimeout,
)
from agent_runtime.mcp.tools import ToolBinding, ToolRegistry, normalize_tool_result

logger = logging.getLogger(__name__)


class MCPManager:
    """管理多个 MCP Server 的生命周期、统一工具注册与调用分发。"""

    def __init__(
        self,
        server_configs: list[MCPServerConfig],
        connect_timeout_s: float = 15.0,
        tool_timeout_s: float = 30.0,
        tool_output_max_chars: int = 4000,
        sandbox_cfg: SandboxConfig | None = None,
        base_dir: str | Path | None = None,
    ) -> None:
        self.server_configs = server_configs
        self.connect_timeout_s = connect_timeout_s
        self.tool_timeout_s = tool_timeout_s
        self.tool_output_max_chars = tool_output_max_chars
        self.sandbox_cfg = sandbox_cfg
        self.base_dir = base_dir

        self.registry = ToolRegistry()
        self._connections: dict[str, MCPServerConnection] = {}
        self.unavailable_servers: list[str] = []
        self._invalidated: set[str] = set()
        self._started = False

    @property
    def is_started(self) -> bool:
        """是否已完成首次启动/发现流程。"""
        return self._started

    def get_connection(self, server: str) -> MCPServerConnection | None:
        """按 server 名返回当前连接对象（供测试/诊断查询容器名等）。"""
        return self._connections.get(server)

    async def ensure_started(self) -> None:
        """幂等地确保所有已启用的 MCP Server 完成连接并注册工具。

        若某个 Server 连接失败，降级记入 unavailable_servers，不阻塞其他 Server。
        已失效（超时/协议错误被清理）的 Server 在下次调用时重新连接。
        """
        if self._started and not self._invalidated:
            return

        if not self._started:
            self.unavailable_servers.clear()

        for cfg in self.server_configs:
            if not cfg.enabled:
                logger.info("跳过未启用的 MCP Server: %r", cfg.name)
                continue

            conn = self._connections.get(cfg.name)
            if conn is not None and cfg.name not in self._invalidated and conn.is_connected:
                continue
            if conn is not None:
                # 失效连接：先关闭（沙箱 server 会 docker rm -f 清理容器）
                await conn.close()

            conn = MCPServerConnection(
                cfg,
                sandbox_cfg=self.sandbox_cfg,
                base_dir=self.base_dir,
            )
            self._connections[cfg.name] = conn

            try:
                await conn.connect(timeout_s=self.connect_timeout_s)
                tools = await conn.list_tools(timeout_s=self.connect_timeout_s)
                for tool in tools:
                    binding = self.registry.register_mcp_tool(cfg.name, tool)
                    logger.debug(
                        "注册工具: %s -> 模型名 %s",
                        binding.canonical_name,
                        binding.model_name,
                    )
            except Exception as exc:
                logger.warning(
                    "MCP Server %r 启动或发现工具失败，降级为不可用: %s",
                    cfg.name,
                    exc,
                )
                await conn.close()
                if cfg.name not in self.unavailable_servers:
                    self.unavailable_servers.append(cfg.name)
            else:
                if cfg.name in self.unavailable_servers:
                    self.unavailable_servers.remove(cfg.name)
                self._invalidated.discard(cfg.name)

        self._started = True

    def get_tools(self) -> list[dict[str, Any]]:
        """获取所有可用工具的 OpenAI Chat Completions tools 格式定义。"""
        return self.registry.to_openai_tools()

    def list_tool_details(self) -> list[dict[str, Any]]:
        """返回全部已注册工具的完整定义（供 /admin/mcp/tools 展示）。"""
        return [
            {
                "server": b.server,
                "tool": b.tool,
                "canonical_name": b.canonical_name,
                "model_name": b.model_name,
                "description": b.description,
                "parameters": b.input_schema,
            }
            for b in self.registry.get_bindings()
        ]

    def server_statuses(self) -> list[dict[str, Any]]:
        """返回每个 MCP Server 的连接与健康状态快照。"""
        statuses: list[dict[str, Any]] = []
        for cfg in self.server_configs:
            conn = self._connections.get(cfg.name)
            connected = bool(conn is not None and getattr(conn, "is_connected", False))
            statuses.append(
                {
                    "name": cfg.name,
                    "transport": getattr(cfg, "transport", "stdio"),
                    "enabled": bool(cfg.enabled),
                    "connected": connected,
                    "unavailable": cfg.name in self.unavailable_servers,
                    "sandbox": bool(getattr(cfg, "sandbox", False)),
                }
            )
        return statuses

    def resolve_tool(self, model_name: str) -> ToolBinding | None:
        """根据模型输出的工具名称反查内部工具绑定。"""
        return self.registry.resolve(model_name)

    def resolve(self, model_name: str) -> ToolBinding | None:
        """`resolve_tool` 的别名（供 loop 的工具提供者接口使用）。"""
        return self.registry.resolve(model_name)

    def resolve_canonical(self, server: str, tool: str) -> ToolBinding | None:
        """根据 (server, tool) 反查工具绑定（供 react_text 可读全限定名解析）。"""
        return self.registry.resolve_canonical(server, tool)

    async def _invalidate(self, server: str, conn: MCPServerConnection) -> None:
        """标记 server 连接失效并终止（沙箱 server 先杀容器，下次 run 重连）。"""
        self._invalidated.add(server)
        try:
            await conn.terminate()
        except Exception as exc:  # noqa: BLE001 - 清理失败只告警，不中断工具错误返回
            logger.warning("终止失效连接 %r 时异常: %s", server, exc)

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> tuple[str, bool]:
        """向指定的 MCP Server 发起工具调用，返回归一化后的 (result_text, is_error)。

        所有的调用异常、超时或连接失效一律转为 role='tool' 友好的错误文本，不向外抛异常。
        超时或协议异常会清理连接（沙箱 server 执行 `docker rm -f`）并标记失效，
        由下一次 `ensure_started()` 重连。
        """
        conn = self._connections.get(server)
        if conn is None or not conn.is_connected:
            return (
                f"[tool error] Server {server!r} is unavailable or not connected.",
                True,
            )

        actual_timeout = timeout_s if timeout_s is not None else self.tool_timeout_s
        try:
            raw_res = await conn.call_tool(
                name=tool,
                arguments=arguments or {},
                timeout_s=actual_timeout,
            )
            return normalize_tool_result(raw_res, max_chars=self.tool_output_max_chars)
        except MCPToolTimeout as exc:
            logger.warning("工具调用 %s.%s 超时: %s", server, tool, exc)
            await self._invalidate(server, conn)
            suffix = "（沙箱容器已终止，下次 run 重连）" if conn.is_sandboxed else ""
            return (
                f"[tool error] Tool call '{server}.{tool}' timed out after {actual_timeout}s"
                f"{suffix}: {exc}",
                True,
            )
        except MCPClientError as exc:
            logger.warning("工具调用 %s.%s 失败: %s", server, tool, exc)
            await self._invalidate(server, conn)
            return f"[tool error] Tool call '{server}.{tool}' failed: {exc}", True
        except Exception as exc:
            logger.error("工具调用 %s.%s 发生非预期异常: %s", server, tool, exc, exc_info=True)
            await self._invalidate(server, conn)
            return f"[tool error] Tool call '{server}.{tool}' error: {exc}", True

    async def aclose(self) -> None:
        """关闭所有已连接的 MCP Server（沙箱 server 清理容器）。"""
        for conn in list(self._connections.values()):
            await conn.close()
        self._connections.clear()
        self._invalidated.clear()
        self._started = False
