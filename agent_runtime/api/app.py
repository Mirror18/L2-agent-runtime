"""FastAPI 应用工厂与生命周期管理（create_app、lifespan、/healthz）。

只依赖 FastAPI、Runner、Store、Config；不直接调 LLM 或写 SQL。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from agent_runtime.api import runs
from agent_runtime.config import AppConfig
from agent_runtime.runner import RunService
from agent_runtime.store.postgres import Store


@asynccontextmanager
async def lifespan(app: FastAPI):
    """管理 RunService 生命周期：按需启动并在服务退出时关闭资源。"""
    owns_service = False
    if not getattr(app.state, "service", None):
        config: AppConfig = getattr(app.state, "config", None) or AppConfig.load()
        store: Store | None = getattr(app.state, "store", None)
        app.state.service = RunService.from_config(config, store=store)
        owns_service = True

    try:
        yield
    finally:
        service: RunService | None = getattr(app.state, "service", None)
        if service is not None and (
            owns_service or getattr(app.state, "close_service_on_shutdown", True)
        ):
            await service.aclose()


def create_app(
    config: AppConfig | None = None,
    store: Store | None = None,
    service: RunService | None = None,
) -> FastAPI:
    """创建并配置 FastAPI 应用实例。"""
    _root = str(Path(__file__).resolve().parents[3])
    if _root not in sys.path: sys.path.insert(0, _root)
    from platform_bridge.log_config import install_fastapi_trace_middleware

    app = FastAPI(
        title="L2 Agent 运行时",
        description="L2 Agent 运行时 HTTP API（POST /v1/runs, GET /v1/runs*）",
        version="0.1.0",
        lifespan=lifespan,
    )
    _traced_app = install_fastapi_trace_middleware(app, layer="L2", service="l2-agent")
    if _traced_app is not None:
        app = _traced_app
    # 微服务模式（AICODING_CORS_STANDALONE=false）下 CORS 收口到 api-gateway，避免双头
    if os.environ.get("AICODING_CORS_STANDALONE", "true").lower() != "false":
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["X-Trace-Id"],
        )
    app.state.config = config
    app.state.store = store
    app.state.service = service
    # 若外部显式传入 service，默认在 lifespan 退出时统一关闭
    app.state.close_service_on_shutdown = True

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": exc.detail},
            )
        code = "not_found" if exc.status_code == 404 else "http_error"
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "message": str(exc.detail),
                    "type": "http_error",
                    "code": code,
                }
            },
        )

    @app.get("/healthz", tags=["system"])
    async def healthz() -> dict[str, str]:
        """健康检查端点（父仓库契约：GET /healthz -> 200 {"status":"ok"}）。"""
        return {"status": "ok"}

    @app.get("/admin/mcp/tools", tags=["admin"])
    async def admin_mcp_tools(request: Request) -> dict[str, Any]:
        """当前加载的全部 MCP 工具定义与 Server 健康探活状态。"""
        service = getattr(request.app.state, "service", None)
        if service is None:
            raise HTTPException(
                status_code=503,
                detail={"message": "service 尚未初始化", "type": "http_error", "code": "service_unavailable"},
            )
        manager = service.mcp_manager
        await manager.ensure_started()
        return {
            "servers": manager.server_statuses(),
            "tools": manager.list_tool_details(),
            "unavailable_servers": list(manager.unavailable_servers),
        }

    @app.post("/admin/mcp/tools/{server}/{tool}/probe", tags=["admin"])
    async def admin_probe_mcp_tool(server: str, tool: str, request: Request) -> dict[str, Any]:
        """单工具连通性即时探测（请求体可选 {"arguments": {...}}）。"""
        service = getattr(request.app.state, "service", None)
        if service is None:
            raise HTTPException(
                status_code=503,
                detail={"message": "service 尚未初始化", "type": "http_error", "code": "service_unavailable"},
            )
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        arguments = {}
        if isinstance(body, dict) and isinstance(body.get("arguments"), dict):
            arguments = body["arguments"]
        manager = service.mcp_manager
        await manager.ensure_started()
        result_text, is_error = await manager.call_tool(server, tool, arguments)
        return {
            "server": server,
            "tool": tool,
            "arguments": arguments,
            "is_error": bool(is_error),
            "result": result_text,
        }

    app.include_router(runs.router)
    return app
