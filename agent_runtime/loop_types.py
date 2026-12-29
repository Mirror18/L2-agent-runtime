"""ReAct 循环的数据类型与提示词常量。"""

from __future__ import annotations

import json

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

DEFAULT_SYSTEM_PROMPT = (
    "你是一个可以调用外部工具的 Agent。请使用可用工具完成用户任务；"
    "需要工具时直接发起工具调用，不要凭空猜测结果。"
    "完成任务后用中文给出简洁的最终答案，不要输出多余格式。"
)
REACT_TEXT_SYSTEM_PROMPT = (
    "你是一个可以调用外部工具的 Agent。每轮只输出一个 JSON 对象，不要输出其他文字：\n"
    '调用工具时输出 {"tool": "<server>.<tool>", "arguments": {...}}；\n'
    '完成任务时输出 {"final_answer": "最终答案"}。\n'
    "可用工具如下：\n"
)
_REACT_RETRY_HINT = (
    "无法解析你的输出。请只输出一个 JSON 对象："
    '{"tool": "<server>.<tool>", "arguments": {...}} 或 {"final_answer": "..."}。'
)
_JSON_DECODER = json.JSONDecoder()
_DENIED_TEMPLATE = "[tool denied] Tool '{server}.{tool}' is denied by policy."


@dataclass(slots=True)
class RunRequest:
    """一次 run 的输入请求。"""

    task: str
    model: str | None = None
    tools_allow: list[str] | None = None
    tools_deny: list[str] | None = None
    max_turns: int | None = None
    trace_id: str | None = None
    parent_span_id: str | None = None


@dataclass(slots=True)
class LlmTurnInfo:
    """单轮模型调用的观测信息（供 runner 写 Trace/数据库）。"""

    turn_index: int
    model: str
    content: str | None
    finish_reason: str | None
    tool_call_count: int
    input_tokens: int
    output_tokens: int
    latency_ms: float
    stream: bool
    status: str = "ok"
    error: str | None = None
    span_id: str | None = None


@dataclass(slots=True)
class ToolCallInfo:
    """单次工具调用（含被拒/未知/异常）的观测信息。"""

    turn_index: int
    call_id: str
    server: str
    tool: str
    arguments_json: str
    result_text: str
    is_error: bool
    denied: bool
    latency_ms: float
    status: str = "ok"
    error: str | None = None


@dataclass(slots=True)
class CompactionInfo:
    """一次上下文压缩的观测信息。"""

    turn_index: int
    strategy: str
    estimate_before: int
    estimate_after: int
    dropped_groups: int
    hard_truncated: bool


@dataclass(slots=True)
class TurnResult:
    """一轮模型调用的汇总（落 turns 表）。"""

    turn_index: int
    assistant_content: str | None
    tool_call_count: int
    finish_reason: str | None
    input_tokens: int
    output_tokens: int
    latency_ms: float


@dataclass(slots=True)
class LoopResult:
    """一次循环执行的结果（不落盘，由 runner 负责持久化与 Trace）。"""

    status: str  # ok | max_turns | error
    final_answer: str | None
    error: str | None
    model: str
    turns: list[TurnResult] = field(default_factory=list)
    tool_calls: list[ToolCallInfo] = field(default_factory=list)
    compactions: list[CompactionInfo] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    compactions_count: int = 0
    denied_tool_calls: int = 0
    unavailable_servers: list[str] = field(default_factory=list)


@dataclass(slots=True)
class LoopCallbacks:
    """run_loop 的事件回调集合；可为同步或 async 函数，缺省则忽略。"""

    on_llm: Callable[[LlmTurnInfo], Awaitable[None] | None] | None = None
    on_tool: Callable[[ToolCallInfo], Awaitable[None] | None] | None = None
    on_compaction: Callable[[CompactionInfo], Awaitable[None] | None] | None = None
    on_turn: Callable[[TurnResult], Awaitable[None] | None] | None = None
