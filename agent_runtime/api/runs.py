"""运行记录与执行路由（POST /v1/runs、GET /v1/runs/{run_id}、GET /v1/runs）。

对外契约对齐父仓库 docs/integration.md 与 ARCHITECTURE.md §3.8。
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator

from agent_runtime.loop import RunRequest
from agent_runtime.runner import RunService
from agent_runtime.store.postgres import RunDetail, RunRecord

router = APIRouter(prefix="/v1/runs", tags=["runs"])


def get_service(request: Request) -> RunService:
    """从 FastAPI app.state 获取 RunService 实例。"""
    service = getattr(request.app.state, "service", None)
    if service is None:
        raise RuntimeError("RunService 未在 app.state 中初始化")
    return service


class CreateRunRequest(BaseModel):
    """POST /v1/runs 请求体。"""

    task: str = Field(..., description="任务描述")
    model: str | None = Field(default=None, description="模型名称")
    tools_allow: list[str] | None = Field(default=None, description="工具白名单规则")
    tools_deny: list[str] | None = Field(default=None, description="工具黑名单规则")
    max_turns: int | None = Field(default=None, ge=1, description="最大轮数（>=1）")
    async_mode: bool = Field(default=False, description="true 时后台执行并立即返回 run_id（可 cancel）")
    trace_id: str | None = Field(default=None, description="可选外部传入的 trace_id")
    parent_span_id: str | None = Field(default=None, description="可选父 span ID（缺省回落 X-Parent-Span-Id）")

    @field_validator("task")
    @classmethod
    def check_task_non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("task 不能为空")
        return v.strip()


def serialize_run_record(r: RunRecord) -> dict[str, Any]:
    """将 PostgreSQL RunRecord 序列化为摘要字典。"""
    return {
        "run_id": r.run_id,
        "trace_id": r.trace_id,
        "task": r.task,
        "model": r.model,
        "status": r.status,
        "final_answer": r.final_answer,
        "error": r.error,
        "turns": r.turns,
        "tool_calls_count": r.tool_calls_count,
        "input_tokens": r.input_tokens,
        "output_tokens": r.output_tokens,
        "latency_ms": round(r.latency_ms, 2),
        "usage": {
            "input_tokens": r.input_tokens,
            "output_tokens": r.output_tokens,
            "total_tokens": r.input_tokens + r.output_tokens,
        },
        "created_at": r.created_at,
        "finished_at": r.finished_at,
    }


def serialize_run_detail(detail: RunDetail) -> dict[str, Any]:
    """将 PostgreSQL RunDetail（含轮次和工具调用明细）序列化为详情字典。"""
    run_dict = serialize_run_record(detail.run)

    turns_detail: list[dict[str, Any]] = []
    for t in detail.turns:
        turns_detail.append(
            {
                "turn": t.turn_index,
                "turn_index": t.turn_index,
                "assistant_content": t.assistant_content,
                "tool_call_count": t.tool_call_count,
                "finish_reason": t.finish_reason,
                "input_tokens": t.input_tokens,
                "output_tokens": t.output_tokens,
                "latency_ms": round(t.latency_ms, 2),
                "created_at": t.created_at,
            }
        )

    tool_calls: list[dict[str, Any]] = []
    for tc in detail.tool_calls:
        try:
            arguments = json.loads(tc.arguments_json) if tc.arguments_json else {}
        except Exception:
            arguments = tc.arguments_json
        tool_calls.append(
            {
                "call_id": tc.call_id,
                "turn": tc.turn_index,
                "turn_index": tc.turn_index,
                "server": tc.server,
                "tool": tc.tool,
                "arguments": arguments,
                "arguments_json": tc.arguments_json,
                "result": tc.result_text,
                "result_text": tc.result_text,
                "is_error": bool(tc.is_error),
                "denied": bool(tc.denied),
                "latency_ms": round(tc.latency_ms, 2),
                "created_at": tc.created_at,
            }
        )

    run_dict["turns_detail"] = turns_detail
    run_dict["tool_calls"] = tool_calls
    return run_dict


@router.post("", status_code=200)
async def create_run(
    req: CreateRunRequest,
    request: Request,
    service: RunService = Depends(get_service),
) -> dict[str, Any]:
    """触发一次 Agent run，同步执行并返回结果。

    trace_id 优先取请求体；未提供时回落请求头 `X-Trace-Id`（层间契约：贯穿整条调用链）。
    """
    trace_id = req.trace_id or request.headers.get("x-trace-id")
    parent_span_id = req.parent_span_id or request.headers.get("x-parent-span-id")
    run_req = RunRequest(
        task=req.task,
        model=req.model,
        tools_allow=req.tools_allow,
        tools_deny=req.tools_deny,
        max_turns=req.max_turns,
        trace_id=trace_id,
        parent_span_id=parent_span_id,
    )
    if req.async_mode:
        return await service.submit(run_req)
    result = await service.run(run_req)
    return result.to_dict()


@router.post("/{run_id}/cancel", status_code=200)
async def cancel_run(
    run_id: str,
    service: RunService = Depends(get_service),
) -> dict[str, Any]:
    """强制中止在途 Agent 任务（把记录置为 cancelled 并返回最新详情）。"""
    detail = await service.cancel(run_id)
    if detail is None:
        raise HTTPException(
            status_code=404,
            detail={
                "message": f"Run '{run_id}' 不存在",
                "type": "not_found",
                "code": "run_not_found",
            },
        )
    payload = serialize_run_detail(detail)
    payload["cancelled"] = detail.run.status == "cancelled"
    return payload


@router.get("/{run_id}", status_code=200)
async def get_run(
    run_id: str,
    service: RunService = Depends(get_service),
) -> dict[str, Any]:
    """按 run_id 查询运行详情（含 turns 与 tool_calls 明细）；不存在返回 404。"""
    detail = await service.get_run(run_id)
    if detail is None:
        raise HTTPException(
            status_code=404,
            detail={
                "message": f"Run '{run_id}' 不存在",
                "type": "not_found",
                "code": "run_not_found",
            },
        )
    return serialize_run_detail(detail)


@router.get("", status_code=200)
async def list_runs(
    limit: int = Query(50, ge=1, le=200, description="返回条数"),
    offset: int = Query(0, ge=0, description="偏移量"),
    status: str | None = Query(None, description="状态过滤（ok/error/max_turns）"),
    service: RunService = Depends(get_service),
) -> dict[str, Any]:
    """分页列出运行记录摘要，按 created_at DESC 排序。"""
    records, total = await service.list_runs(limit=limit, offset=offset, status=status)
    return {
        "runs": [serialize_run_record(r) for r in records],
        "total": total,
    }
