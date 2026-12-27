"""RunService：编排一次 run（串行锁 + MCP 生命周期 + PostgreSQL 落盘 + Trace 事件）。

公开接口：`RunService`、`RunResult`。
`run()` 是唯一允许写 DB / 写 Trace / 持锁的入口；agent loop 本身仍是纯逻辑。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from pathlib import Path

from agent_runtime.config import AppConfig
from agent_runtime.llm import LLMClient
from agent_runtime.loop import (
    CompactionInfo,
    LlmTurnInfo,
    LoopCallbacks,
    LoopResult,
    RunRequest,
    ToolCallInfo,
    TurnResult,
    run_loop,
)
from agent_runtime.mcp.manager import MCPManager
from agent_runtime.policy import ToolPolicy
from agent_runtime.store.postgres import Store, new_run_id, utc_now
from agent_runtime.trace import TraceWriter, new_trace_id

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RunResult:
    """一次 run 的对外结果（字段对齐 POST /v1/runs 响应形状）。"""

    run_id: str
    trace_id: str
    status: str
    final_answer: str | None
    error: str | None
    model: str
    turns: int
    latency_ms: float
    usage: dict[str, int] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    compactions: int = 0
    denied_tool_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "status": self.status,
            "final_answer": self.final_answer,
            "error": self.error,
            "model": self.model,
            "turns": self.turns,
            "latency_ms": round(self.latency_ms, 2),
            "usage": dict(self.usage),
            "tool_calls": list(self.tool_calls),
            "compactions": self.compactions,
            "denied_tool_calls": self.denied_tool_calls,
        }


def config_base_dir(config: AppConfig) -> Path:
    """配置文件所在目录（沙箱相对挂载路径的解析基准）；无配置文件时用 cwd。"""
    if config.source_path:
        return Path(config.source_path).resolve().parent
    return Path.cwd()


def _tool_call_dict(info: ToolCallInfo) -> dict[str, Any]:
    try:
        arguments: Any = json.loads(info.arguments_json) if info.arguments_json else {}
    except json.JSONDecodeError:
        arguments = info.arguments_json
    return {
        "call_id": info.call_id,
        "turn": info.turn_index,
        "server": info.server,
        "tool": info.tool,
        "arguments": arguments,
        "result": info.result_text,
        "is_error": info.is_error,
        "denied": info.denied,
        "latency_ms": round(info.latency_ms, 2),
    }


class RunService:
    """执行 run 的编排服务：串行锁、事件 → Trace / PostgreSQL、RunResult 组装。"""

    def __init__(
        self,
        config: AppConfig,
        store: Store,
        trace_writer: TraceWriter,
        llm: Any,
        mcp_manager: Any,
    ) -> None:
        self.config = config
        self.store = store
        self.trace_writer = trace_writer
        self.llm = llm
        self.mcp_manager = mcp_manager
        self._lock = asyncio.Lock()
        # run_id -> 对应的 asyncio.Task（用于 /v1/runs/{id}/cancel 强制中止）
        self._inflight: dict[str, asyncio.Task[Any]] = {}

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        *,
        store: Store | None = None,
        trace_writer: TraceWriter | None = None,
        llm: Any = None,
        mcp_manager: Any = None,
        env: dict[str, str] | None = None,
    ) -> "RunService":
        """按配置构造真实依赖（PostgreSQL / Trace / LLM 客户端 / MCPManager）。"""
        owns_store = store is None
        actual_store = store or Store(
            config.server.database_url, schema=config.server.db_schema
        )
        actual_trace = trace_writer or TraceWriter(config.server.trace_dir)
        actual_llm = llm or LLMClient(
            base_url=config.gateway.base_url,
            api_key=config.gateway_api_key(env),
            timeout_s=config.agent.llm_timeout_s,
        )
        actual_mcp = mcp_manager or MCPManager(
            config.mcp_servers,
            connect_timeout_s=config.agent.connect_timeout_s,
            tool_timeout_s=config.agent.tool_timeout_s,
            tool_output_max_chars=config.agent.tool_output_max_chars,
            sandbox_cfg=config.sandbox,
            base_dir=config_base_dir(config),
        )
        service = cls(config, actual_store, actual_trace, actual_llm, actual_mcp)
        service._owns_store = owns_store
        return service

    async def aclose(self) -> None:
        """关闭 MCP 连接与 LLM HTTP 客户端（幂等）。"""
        for closer in (
            getattr(self.mcp_manager, "aclose", None),
            getattr(self.llm, "aclose", None),
            getattr(self.store, "close", None) if getattr(self, "_owns_store", False) else None,
        ):
            if closer is None:
                continue
            try:
                outcome = closer()
                if inspect.isawaitable(outcome):
                    await outcome
            except Exception as exc:  # noqa: BLE001 - 关闭失败只告警
                logger.warning("关闭资源时异常: %s", exc)

    def build_policy(self, request: RunRequest) -> ToolPolicy:
        """按配置默认规则 + 请求级覆盖构造本次 run 的权限策略。"""
        return ToolPolicy.from_config(
            default_allow=self.config.policy.default_allow,
            default_deny=self.config.policy.default_deny,
            request_allow=request.tools_allow,
            request_deny=request.tools_deny,
        )

    async def run(
        self,
        request: RunRequest,
        *,
        run_id: str | None = None,
        trace_id: str | None = None,
        model: str | None = None,
        skip_create: bool = False,
        register: bool = True,
    ) -> RunResult:
        """串行执行一次 run：建记录 → 工具发现 → 循环 → 落盘与 Trace → 返回结果。"""
        task = (request.task or "").strip()
        if not task:
            raise ValueError("task 不能为空")

        actual_run_id = run_id or new_run_id()
        current = asyncio.current_task()
        if register and current is not None:
            self._inflight[actual_run_id] = current
        try:
            async with self._lock:
                return await self._run_locked(
                    request,
                    task,
                    run_id=actual_run_id,
                    trace_id=trace_id,
                    model=model,
                    skip_create=skip_create,
                )
        finally:
            if register and self._inflight.get(actual_run_id) is current:
                self._inflight.pop(actual_run_id, None)

    async def submit(self, request: RunRequest) -> dict[str, Any]:
        """异步提交一次 run：立即落库并返回 run_id，后台串行执行（支持 cancel 中止）。"""
        task = (request.task or "").strip()
        if not task:
            raise ValueError("task 不能为空")
        run_id = new_run_id()
        trace_id = request.trace_id or new_trace_id()
        model = request.model or self.config.agent.model
        await self.store.create_run(run_id=run_id, trace_id=trace_id, task=task, model=model)
        background = asyncio.create_task(
            self._run_background(request, task, run_id, trace_id, model)
        )
        self._inflight[run_id] = background
        background.add_done_callback(
            lambda t, rid=run_id: self._inflight.pop(rid, None)
            if self._inflight.get(rid) is t
            else None
        )
        return {
            "run_id": run_id,
            "trace_id": trace_id,
            "model": model,
            "status": "running",
        }

    async def _run_background(
        self, request: RunRequest, task: str, run_id: str, trace_id: str, model: str
    ) -> RunResult:
        try:
            return await self.run(
                request,
                run_id=run_id,
                trace_id=trace_id,
                model=model,
                skip_create=True,
                register=False,
            )
        except asyncio.CancelledError:
            await self._mark_cancelled(run_id)
            raise

    async def _mark_cancelled(self, run_id: str) -> None:
        """把仍在 running 的记录置为 cancelled 并补一条 Trace。"""
        record = await self.store.get_run(run_id)
        if record is None or record.status != "running":
            return
        await self.store.finish_run(
            run_id,
            status="cancelled",
            final_answer=None,
            error="cancelled by user",
            turns=record.turns,
            tool_calls_count=record.tool_calls_count,
            input_tokens=record.input_tokens,
            output_tokens=record.output_tokens,
            latency_ms=record.latency_ms,
        )
        self.trace_writer.emit(
            "agent_run",
            "agent_run",
            trace_id=record.trace_id,
            status="error",
            error="cancelled by user",
            model=record.model,
            attrs={"run_id": run_id, "cancelled": True},
        )

    async def cancel(self, run_id: str) -> Any:
        """强制中止运行实例：取消在途任务并把记录置为 cancelled；返回最新详情或 None。"""
        task = self._inflight.get(run_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - 被取消任务的异常不向管理面泄漏
                pass
        record = await self.store.get_run(run_id)
        if record is None:
            return None
        if record.status == "running":
            await self._mark_cancelled(run_id)
        return await self.store.get_run_detail(run_id)

    async def _run_locked(
        self,
        request: RunRequest,
        task: str,
        *,
        run_id: str | None = None,
        trace_id: str | None = None,
        model: str | None = None,
        skip_create: bool = False,
    ) -> RunResult:
        cfg = self.config
        run_id = run_id or new_run_id()
        trace_id = trace_id or request.trace_id or new_trace_id()
        model = model or request.model or cfg.agent.model
        root_span_id = self.trace_writer.new_span_id()
        started_at = time.perf_counter()

        if not skip_create:
            await self.store.create_run(run_id=run_id, trace_id=trace_id, task=task, model=model)

        loop_result: LoopResult | None = None
        fatal_error: str | None = None
        try:
            await self.mcp_manager.ensure_started()
            policy = self.build_policy(request)

            callbacks = LoopCallbacks(
                on_llm=lambda info: self._on_llm(trace_id, root_span_id, info),
                on_tool=lambda info: self._on_tool(run_id, trace_id, root_span_id, info),
                on_turn=lambda info: self._on_turn(run_id, info),
            )
            loop_result = await run_loop(
                RunRequest(
                    task=task,
                    model=model,
                    tools_allow=request.tools_allow,
                    tools_deny=request.tools_deny,
                    max_turns=request.max_turns,
                    trace_id=trace_id,
                ),
                cfg.agent,
                self.llm,
                self.mcp_manager,
                policy,
                callbacks=callbacks,
                trace_id=trace_id,
            )
        except Exception as exc:  # noqa: BLE001 - 非预期异常收敛为 error 终态并记录
            logger.error("run %s 执行异常: %s", run_id, exc, exc_info=True)
            fatal_error = f"run 执行异常: {exc}"

        latency_ms = (time.perf_counter() - started_at) * 1000.0
        return await self._finalize(
            run_id=run_id,
            trace_id=trace_id,
            root_span_id=root_span_id,
            parent_span_id=request.parent_span_id,
            model=model,
            latency_ms=latency_ms,
            loop_result=loop_result,
            fatal_error=fatal_error,
        )

    async def _finalize(
        self,
        *,
        run_id: str,
        trace_id: str,
        root_span_id: str,
        parent_span_id: str | None,
        model: str,
        latency_ms: float,
        loop_result: LoopResult | None,
        fatal_error: str | None,
    ) -> RunResult:
        if loop_result is None:
            status = "error"
            error = fatal_error or "run 未产生结果"
            final_answer = None
            turns = 0
            input_tokens = 0
            output_tokens = 0
            tool_calls_dicts: list[dict[str, Any]] = []
            compactions = 0
            denied = 0
            unavailable: list[str] = []
        else:
            status = loop_result.status
            error = loop_result.error
            final_answer = loop_result.final_answer
            turns = len(loop_result.turns)
            input_tokens = loop_result.input_tokens
            output_tokens = loop_result.output_tokens
            tool_calls_dicts = [_tool_call_dict(info) for info in loop_result.tool_calls]
            compactions = loop_result.compactions_count
            denied = loop_result.denied_tool_calls
            unavailable = list(loop_result.unavailable_servers)

        await self.store.finish_run(
            run_id,
            status=status,
            final_answer=final_answer,
            error=error,
            turns=turns,
            tool_calls_count=len(tool_calls_dicts),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
        )

        self.trace_writer.emit(
            "agent_run",
            "agent_run",
            trace_id=trace_id,
            span_id=root_span_id,
            parent_id=parent_span_id,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            status="ok" if status == "ok" else "error",
            error=error,
            attrs={
                "run_id": run_id,
                "turns": turns,
                "tool_calls": len(tool_calls_dicts),
                "compactions": compactions,
                "denied_tool_calls": denied,
                "model": model,
                "protocol": self.config.agent.tool_protocol,
                "unavailable_servers": unavailable,
                "status": status,
            },
        )

        return RunResult(
            run_id=run_id,
            trace_id=trace_id,
            status=status,
            final_answer=final_answer,
            error=error,
            model=model,
            turns=turns,
            latency_ms=latency_ms,
            usage={
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
            },
            tool_calls=tool_calls_dicts,
            compactions=compactions,
            denied_tool_calls=denied,
        )

    async def _on_llm(
        self, trace_id: str, root_span_id: str, info: LlmTurnInfo
    ) -> None:
        self.trace_writer.emit(
            "llm",
            "chat_completion",
            trace_id=trace_id,
            span_id=info.span_id,
            parent_id=root_span_id,
            model=info.model,
            input_tokens=info.input_tokens,
            output_tokens=info.output_tokens,
            latency_ms=info.latency_ms,
            status=info.status,
            error=info.error,
            attrs={
                "turn": info.turn_index,
                "finish_reason": info.finish_reason,
                "tool_call_count": info.tool_call_count,
                "stream": info.stream,
            },
        )

    async def _on_tool(
        self, run_id: str, trace_id: str, root_span_id: str, info: ToolCallInfo
    ) -> None:
        await self.store.record_tool_call(
            run_id=run_id,
            turn_index=info.turn_index,
            call_id=info.call_id,
            server=info.server,
            tool=info.tool,
            arguments_json=info.arguments_json,
            result_text=info.result_text,
            is_error=info.is_error,
            denied=info.denied,
            latency_ms=info.latency_ms,
        )
        self.trace_writer.emit(
            "tool",
            f"{info.server}.{info.tool}",
            trace_id=trace_id,
            parent_id=root_span_id,
            latency_ms=info.latency_ms,
            status=info.status,
            error=info.error,
            attrs={
                "turn": info.turn_index,
                "call_id": info.call_id,
                "server": info.server,
                "tool": info.tool,
                "denied": info.denied,
                "is_error": info.is_error,
            },
        )

    async def _on_turn(self, run_id: str, info: TurnResult) -> None:
        await self.store.record_turn(
            run_id=run_id,
            turn_index=info.turn_index,
            assistant_content=info.assistant_content,
            tool_call_count=info.tool_call_count,
            finish_reason=info.finish_reason,
            input_tokens=info.input_tokens,
            output_tokens=info.output_tokens,
            latency_ms=info.latency_ms,
        )

    async def get_run(self, run_id: str) -> Any:
        """查询一次运行的完整记录（run + turns + tool_calls），不存在返回 None。"""
        return await self.store.get_run_detail(run_id)

    async def list_runs(
        self,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
    ) -> tuple[list[Any], int]:
        """按 created_at DESC 列出运行记录，返回 (records, total)。"""
        return await self.store.list_runs(limit=limit, offset=offset, status=status)
