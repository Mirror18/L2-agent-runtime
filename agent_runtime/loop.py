"""Agent ReAct 循环：native tool_calls 主协议 + react_text 文本 JSON 降级协议。

公开接口：`RunRequest`、`LoopResult`、`LoopCallbacks`、`run_loop`。
本模块是**纯逻辑**模块：LLM、工具执行、策略、压缩全部注入；
不写数据库、不写 Trace、不启动子进程，只通过 `LoopCallbacks` 上报事件。
"""
from __future__ import annotations

import inspect
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from agent_runtime.config import AgentConfig
from agent_runtime.context import compact_messages, needs_compaction
from agent_runtime.llm import LLMError
from agent_runtime.policy import ToolPolicy
from agent_runtime.trace import new_span_id

logger = logging.getLogger(__name__)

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


async def _invoke(callback: Callable[[Any], Any] | None, payload: Any) -> None:
    """调用回调（兼容同步/异步），回调异常只记 warning 不中断循环。"""
    if callback is None:
        return
    try:
        result = callback(payload)
        if inspect.isawaitable(result):
            await result
    except Exception as exc:  # noqa: BLE001 - 观测回调不能打断 run
        logger.warning("loop 回调执行失败（忽略）: %s", exc)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """从自由文本中容错提取第一个 JSON 对象。"""
    if not isinstance(text, str) or not text.strip():
        return None
    stripped = text.strip()
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    fence = re.search(r"```(?:json)?\s*(.*?)```", stripped, flags=re.DOTALL)
    candidates = [fence.group(1)] if fence else []
    candidates.append(stripped)
    for candidate in candidates:
        start = candidate.find("{")
        while start != -1:
            try:
                parsed, _ = _JSON_DECODER.raw_decode(candidate[start:])
            except json.JSONDecodeError:
                start = candidate.find("{", start + 1)
                continue
            if isinstance(parsed, dict):
                return parsed
            start = candidate.find("{", start + 1)
    return None


def _parse_arguments(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    """解析模型返回的工具参数 JSON 字符串；失败返回 (None, 错误说明)。"""
    if not raw or not raw.strip():
        return {}, None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON arguments: {exc}"
    if not isinstance(parsed, dict):
        return None, f"arguments must be a JSON object, got {type(parsed).__name__}"
    return parsed, None


def _build_react_text_prompt(openai_tools: list[dict[str, Any]]) -> str:
    lines = [REACT_TEXT_SYSTEM_PROMPT]
    for tool in openai_tools:
        fn = tool.get("function", {})
        name = fn.get("name", "")
        description = fn.get("description", "")
        parameters = json.dumps(fn.get("parameters", {}), ensure_ascii=False)
        canonical = tool.get("canonical_name") or name
        lines.append(f"- {canonical}: {description} parameters={parameters}")
    return "\n".join(lines)


def _resolve_model_name(tools: Any, model_name: str) -> Any | None:
    """工具提供者按模型侧名称反查绑定（兼容 resolve / resolve_tool 两种命名）。"""
    for attr in ("resolve", "resolve_tool"):
        resolver = getattr(tools, attr, None)
        if callable(resolver):
            return resolver(model_name)
    return None


def _openai_tool_list(tools: Any) -> list[dict[str, Any]]:
    """从注入的工具提供者导出 OpenAI tools，并附带可读全限定名。"""
    raw = tools.get_tools() if hasattr(tools, "get_tools") else []
    result: list[dict[str, Any]] = []
    for item in raw or []:
        tool = dict(item)
        name = tool.get("function", {}).get("name", "")
        binding = _resolve_model_name(tools, name)
        if binding is not None:
            tool["canonical_name"] = f"{binding.server}.{binding.tool}"
        result.append(tool)
    return result


class _Executor:
    """工具解析与调用适配（工具提供者 + 工具执行器）。"""

    def __init__(self, tools: Any, executor: Any | None) -> None:
        self.tools = tools
        self.executor = executor if executor is not None else tools

    def resolve_model_name(self, model_name: str) -> Any | None:
        return _resolve_model_name(self.tools, model_name)

    def resolve_canonical(self, server: str, tool: str) -> Any | None:
        if hasattr(self.tools, "resolve_canonical"):
            return self.tools.resolve_canonical(server, tool)
        return None

    async def call(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        timeout_s: float,
    ) -> tuple[str, bool]:
        try:
            if hasattr(self.executor, "call_tool"):
                outcome = self.executor.call_tool(server, tool, arguments, timeout_s)
            else:  # pragma: no cover - 明确报错便于发现注入错误
                raise TypeError("注入的工具执行器缺少 call_tool 方法")
            if inspect.isawaitable(outcome):
                outcome = await outcome
            text, is_error = outcome
            return str(text), bool(is_error)
        except Exception as exc:  # noqa: BLE001 - 工具异常一律转成模型可见错误
            logger.warning("工具 %s.%s 执行异常: %s", server, tool, exc)
            return f"[tool error] Tool '{server}.{tool}' failed: {exc}", True


async def _execute_tool_call(
    *,
    turn_index: int,
    call_id: str,
    model_name: str,
    raw_arguments: str,
    executor: _Executor,
    policy: ToolPolicy,
    timeout_s: float,
    canonical: tuple[str, str] | None = None,
) -> tuple[dict[str, Any], ToolCallInfo]:
    """执行单个工具调用：解析参数 → 查绑定 → 权限判定 → 调用/拒绝 → 观测记录。

    返回 `(assistant 侧 tool_call 记录, ToolCallInfo)`；任何错误都转成模型可见文本。
    """
    start = time.perf_counter()
    binding = None
    if canonical is not None:
        binding = executor.resolve_canonical(canonical[0], canonical[1])
    if binding is None and canonical is None:
        binding = executor.resolve_model_name(model_name)

    if binding is None:
        server, tool = canonical if canonical is not None else (model_name, model_name)
        text = (
            f"[tool error] Unknown tool '{model_name}'. "
            "Available tools are listed in the tool definitions."
        )
        elapsed = (time.perf_counter() - start) * 1000.0
        info = ToolCallInfo(
            turn_index=turn_index,
            call_id=call_id,
            server=server,
            tool=tool,
            arguments_json=raw_arguments or "{}",
            result_text=text,
            is_error=True,
            denied=False,
            latency_ms=elapsed,
            status="error",
            error="unknown_tool",
        )
        tool_call = _assistant_tool_call(call_id, model_name, raw_arguments)
        return tool_call, info

    server, tool = binding.server, binding.tool
    arguments, parse_error = _parse_arguments(raw_arguments)
    if parse_error is not None:
        text = f"[tool error] Tool '{server}.{tool}' invalid arguments: {parse_error}"
        elapsed = (time.perf_counter() - start) * 1000.0
        info = ToolCallInfo(
            turn_index=turn_index,
            call_id=call_id,
            server=server,
            tool=tool,
            arguments_json=raw_arguments or "",
            result_text=text,
            is_error=True,
            denied=False,
            latency_ms=elapsed,
            status="error",
            error=parse_error,
        )
        tool_call = _assistant_tool_call(call_id, binding.model_name, raw_arguments)
        return tool_call, info

    decision = policy.decide(server, tool)
    if not decision.allowed:
        text = _DENIED_TEMPLATE.format(server=server, tool=tool)
        elapsed = (time.perf_counter() - start) * 1000.0
        info = ToolCallInfo(
            turn_index=turn_index,
            call_id=call_id,
            server=server,
            tool=tool,
            arguments_json=json.dumps(arguments, ensure_ascii=False),
            result_text=text,
            is_error=True,
            denied=True,
            latency_ms=elapsed,
            status="error",
            error=f"denied: {decision.reason}",
        )
        tool_call = _assistant_tool_call(call_id, binding.model_name, raw_arguments)
        return tool_call, info

    text, is_error = await executor.call(server, tool, arguments, timeout_s)
    elapsed = (time.perf_counter() - start) * 1000.0
    info = ToolCallInfo(
        turn_index=turn_index,
        call_id=call_id,
        server=server,
        tool=tool,
        arguments_json=json.dumps(arguments, ensure_ascii=False),
        result_text=text,
        is_error=bool(is_error),
        denied=False,
        latency_ms=elapsed,
        status="error" if is_error else "ok",
        error=None if not is_error else (text[:500] if text else "tool_error"),
    )
    tool_call = _assistant_tool_call(call_id, binding.model_name, raw_arguments)
    return tool_call, info


def _assistant_tool_call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


async def run_loop(
    request: RunRequest,
    cfg: AgentConfig,
    llm: Any,
    tools: Any,
    policy: ToolPolicy,
    callbacks: LoopCallbacks | None = None,
    executor: Any | None = None,
    trace_id: str | None = None,
) -> LoopResult:
    """执行一次 ReAct 循环（纯逻辑，不落盘）。

    输入：
        request: 任务与请求级覆盖项
        cfg: Agent 配置（max_turns / 协议 / 压缩 / 超时）
        llm: `chat_completion(messages, model, tools, stream, trace_id, timeout_s)`
        tools: 工具提供者（`get_tools()` / `resolve(model_name)` / `resolve_canonical`）
        policy: 工具权限策略（deny 优先）
        callbacks: 观测回调（LLM 轮次、工具调用、压缩）
        executor: 工具执行器（默认复用 `tools` 的 `call_tool`）
        trace_id: 透传 L1 的追踪 ID

    输出：
        `LoopResult`（status = ok | max_turns | error；含 turns / tool_calls / compactions / usage）
    """
    callbacks = callbacks or LoopCallbacks()
    tool_exec = _Executor(tools, executor)
    model = request.model or cfg.model
    max_turns = request.max_turns if request.max_turns is not None else cfg.max_turns
    max_turns = max(1, int(max_turns))
    protocol = cfg.tool_protocol

    openai_tools = _openai_tool_list(tools) if protocol == "native" else []
    system_prompt = (
        DEFAULT_SYSTEM_PROMPT
        if protocol == "native"
        else _build_react_text_prompt(_openai_tool_list(tools))
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": request.task},
    ]

    result = LoopResult(
        status="max_turns",
        final_answer=None,
        error=None,
        model=model,
        unavailable_servers=list(getattr(tools, "unavailable_servers", []) or []),
    )

    tool_call_total = 0
    last_assistant_content: str | None = None
    finished = False

    for turn_index in range(1, max_turns + 1):
        # 1) 上下文压缩（仅估算超阈值时触发；永不抛异常）
        if needs_compaction(messages, cfg):
            compacted = await compact_messages(
                messages, cfg, llm=llm, trace_id=trace_id, model=model
            )
            if compacted.compacted:
                messages = [dict(m) for m in compacted.messages]
                info = CompactionInfo(
                    turn_index=turn_index,
                    strategy=compacted.strategy,
                    estimate_before=compacted.estimate_before,
                    estimate_after=compacted.estimate_after,
                    dropped_groups=compacted.dropped_groups,
                    hard_truncated=compacted.hard_truncated,
                )
                result.compactions.append(info)
                result.compactions_count += 1
                logger.info(
                    "第 %d 轮触发上下文压缩: strategy=%s %d -> %d tokens, dropped_groups=%d",
                    turn_index,
                    info.strategy,
                    info.estimate_before,
                    info.estimate_after,
                    info.dropped_groups,
                )
                await _invoke(callbacks.on_compaction, info)

        # 2) 调用模型
        start = time.perf_counter()
        llm_span_id = new_span_id()
        try:
            response = await llm.chat_completion(
                messages=messages,
                model=model,
                tools=openai_tools if protocol == "native" and openai_tools else None,
                temperature=cfg.temperature,
                stream=cfg.use_stream if protocol == "native" else False,
                trace_id=trace_id,
                parent_span_id=llm_span_id,
                timeout_s=cfg.llm_timeout_s,
            )
        except LLMError as exc:
            elapsed = (time.perf_counter() - start) * 1000.0
            logger.error("第 %d 轮 LLM 调用失败: %s", turn_index, exc)
            await _invoke(
                callbacks.on_llm,
                LlmTurnInfo(
                    turn_index=turn_index,
                    span_id=llm_span_id,
                    model=model,
                    content=None,
                    finish_reason=None,
                    tool_call_count=0,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=elapsed,
                    stream=cfg.use_stream if protocol == "native" else False,
                    status="error",
                    error=str(exc),
                ),
            )
            result.status = "error"
            result.error = f"LLM 调用失败: {exc}"
            finished = True
            break
        except Exception as exc:  # noqa: BLE001 - 非预期异常统一收敛为 run 级错误
            elapsed = (time.perf_counter() - start) * 1000.0
            logger.error("第 %d 轮 LLM 调用非预期异常: %s", turn_index, exc, exc_info=True)
            await _invoke(
                callbacks.on_llm,
                LlmTurnInfo(
                    turn_index=turn_index,
                    span_id=llm_span_id,
                    model=model,
                    content=None,
                    finish_reason=None,
                    tool_call_count=0,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=elapsed,
                    stream=cfg.use_stream if protocol == "native" else False,
                    status="error",
                    error=str(exc),
                ),
            )
            result.status = "error"
            result.error = f"LLM 调用异常: {exc}"
            finished = True
            break

        elapsed = (time.perf_counter() - start) * 1000.0
        content = response.content
        usage = getattr(response, "usage", None)
        in_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        out_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        result.input_tokens += in_tokens
        result.output_tokens += out_tokens
        native_calls = list(getattr(response, "tool_calls", []) or [])
        last_assistant_content = content

        # 3) 分支：native tool_calls / react_text JSON
        if protocol != "native":
            parsed = _extract_json_object(content or "")
            if parsed is None:
                await _invoke(
                    callbacks.on_llm,
                    LlmTurnInfo(
                        turn_index=turn_index,
                        span_id=llm_span_id,
                        model=model,
                        content=content,
                        finish_reason=getattr(response, "finish_reason", None),
                        tool_call_count=0,
                        input_tokens=in_tokens,
                        output_tokens=out_tokens,
                        latency_ms=elapsed,
                        stream=False,
                    ),
                )
                turn_record = TurnResult(
                    turn_index=turn_index,
                    assistant_content=content,
                    tool_call_count=0,
                    finish_reason=getattr(response, "finish_reason", None),
                    input_tokens=in_tokens,
                    output_tokens=out_tokens,
                    latency_ms=elapsed,
                )
                result.turns.append(turn_record)
                await _invoke(callbacks.on_turn, turn_record)
                messages.append({"role": "assistant", "content": content or ""})
                messages.append({"role": "user", "content": _REACT_RETRY_HINT})
                continue

            if "final_answer" in parsed:
                answer = str(parsed.get("final_answer") or "")
                await _invoke(
                    callbacks.on_llm,
                    LlmTurnInfo(
                        turn_index=turn_index,
                        span_id=llm_span_id,
                        model=model,
                        content=answer,
                        finish_reason=getattr(response, "finish_reason", None),
                        tool_call_count=0,
                        input_tokens=in_tokens,
                        output_tokens=out_tokens,
                        latency_ms=elapsed,
                        stream=False,
                    ),
                )
                turn_record = TurnResult(
                    turn_index=turn_index,
                    assistant_content=answer,
                    tool_call_count=0,
                    finish_reason=getattr(response, "finish_reason", None),
                    input_tokens=in_tokens,
                    output_tokens=out_tokens,
                    latency_ms=elapsed,
                )
                result.turns.append(turn_record)
                await _invoke(callbacks.on_turn, turn_record)
                result.final_answer = answer
                result.status = "ok"
                finished = True
                break

            canonical_raw = parsed.get("tool")
            args_value = parsed.get("arguments", {})
            if not isinstance(canonical_raw, str) or "." not in canonical_raw:
                await _invoke(
                    callbacks.on_llm,
                    LlmTurnInfo(
                        turn_index=turn_index,
                        span_id=llm_span_id,
                        model=model,
                        content=content,
                        finish_reason=getattr(response, "finish_reason", None),
                        tool_call_count=0,
                        input_tokens=in_tokens,
                        output_tokens=out_tokens,
                        latency_ms=elapsed,
                        stream=False,
                    ),
                )
                turn_record = TurnResult(
                    turn_index=turn_index,
                    assistant_content=content,
                    tool_call_count=0,
                    finish_reason=getattr(response, "finish_reason", None),
                    input_tokens=in_tokens,
                    output_tokens=out_tokens,
                    latency_ms=elapsed,
                )
                result.turns.append(turn_record)
                await _invoke(callbacks.on_turn, turn_record)
                messages.append({"role": "assistant", "content": content or ""})
                messages.append({"role": "user", "content": _REACT_RETRY_HINT})
                continue

            server, tool_name = canonical_raw.split(".", 1)
            call_id = f"call_{turn_index}_1"
            raw_arguments = (
                json.dumps(args_value, ensure_ascii=False)
                if isinstance(args_value, dict)
                else json.dumps(args_value, ensure_ascii=False)
            )

            await _invoke(
                callbacks.on_llm,
                LlmTurnInfo(
                    turn_index=turn_index,
                    span_id=llm_span_id,
                    model=model,
                    content=content,
                    finish_reason=getattr(response, "finish_reason", None),
                    tool_call_count=1,
                    input_tokens=in_tokens,
                    output_tokens=out_tokens,
                    latency_ms=elapsed,
                    stream=False,
                ),
            )

            tool_call, tool_info = await _execute_tool_call(
                turn_index=turn_index,
                call_id=call_id,
                model_name=canonical_raw,
                raw_arguments=raw_arguments,
                executor=tool_exec,
                policy=policy,
                timeout_s=cfg.tool_timeout_s,
                canonical=(server, tool_name),
            )
            result.tool_calls.append(tool_info)
            tool_call_total += 1
            if tool_info.denied:
                result.denied_tool_calls += 1
            await _invoke(callbacks.on_tool, tool_info)

            turn_record = TurnResult(
                turn_index=turn_index,
                assistant_content=content,
                tool_call_count=1,
                finish_reason=getattr(response, "finish_reason", None),
                input_tokens=in_tokens,
                output_tokens=out_tokens,
                latency_ms=elapsed,
            )
            result.turns.append(turn_record)
            await _invoke(callbacks.on_turn, turn_record)

            messages.append({"role": "assistant", "content": content or ""})
            messages.append(
                {
                    "role": "user",
                    "content": f"[tool result {server}.{tool_name}] {tool_info.result_text}",
                }
            )

            if cfg.max_tool_calls > 0 and tool_call_total >= cfg.max_tool_calls:
                result.status = "max_turns"
                result.error = (
                    f"达到最大工具调用次数 max_tool_calls={cfg.max_tool_calls}"
                )
                result.final_answer = content
                finished = True
                break
            continue

        # native 主协议
        await _invoke(
            callbacks.on_llm,
            LlmTurnInfo(
                turn_index=turn_index,
                span_id=llm_span_id,
                model=model,
                content=content,
                finish_reason=getattr(response, "finish_reason", None),
                tool_call_count=len(native_calls),
                input_tokens=in_tokens,
                output_tokens=out_tokens,
                latency_ms=elapsed,
                stream=bool(cfg.use_stream),
            ),
        )

        if not native_calls:
            answer = content if content is not None else ""
            turn_record = TurnResult(
                turn_index=turn_index,
                assistant_content=content,
                tool_call_count=0,
                finish_reason=getattr(response, "finish_reason", None),
                input_tokens=in_tokens,
                output_tokens=out_tokens,
                latency_ms=elapsed,
            )
            result.turns.append(turn_record)
            await _invoke(callbacks.on_turn, turn_record)
            result.final_answer = answer
            result.status = "ok"
            finished = True
            break

        # 有 tool_calls：先落 assistant 消息，再串行执行每个调用
        assistant_message: dict[str, Any] = {
            "role": "assistant",
            "content": content,
            "tool_calls": [
                _assistant_tool_call(
                    call_id=getattr(tc, "id", "") or f"call_{turn_index}_{index}",
                    name=getattr(getattr(tc, "function", None), "name", ""),
                    arguments=getattr(getattr(tc, "function", None), "arguments", ""),
                )
                for index, tc in enumerate(native_calls, start=1)
            ],
        }
        # 补齐缺失 call_id，保证配对不变量可验证
        for index, call in enumerate(assistant_message["tool_calls"], start=1):
            if not call["id"]:
                call["id"] = f"call_{turn_index}_{index}"
        messages.append(assistant_message)

        executed_in_turn = 0
        tool_records: list[ToolCallInfo] = []
        for call in assistant_message["tool_calls"]:
            call_id = call["id"]
            fn_name = call["function"]["name"]
            fn_args = call["function"]["arguments"]
            _, tool_info = await _execute_tool_call(
                turn_index=turn_index,
                call_id=call_id,
                model_name=fn_name,
                raw_arguments=fn_args,
                executor=tool_exec,
                policy=policy,
                timeout_s=cfg.tool_timeout_s,
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": tool_info.result_text,
                }
            )
            result.tool_calls.append(tool_info)
            tool_records.append(tool_info)
            tool_call_total += 1
            executed_in_turn += 1
            if tool_info.denied:
                result.denied_tool_calls += 1
            await _invoke(callbacks.on_tool, tool_info)

        turn_record = TurnResult(
            turn_index=turn_index,
            assistant_content=content,
            tool_call_count=executed_in_turn,
            finish_reason=getattr(response, "finish_reason", None),
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            latency_ms=elapsed,
        )
        result.turns.append(turn_record)
        await _invoke(callbacks.on_turn, turn_record)

        if cfg.max_tool_calls > 0 and tool_call_total >= cfg.max_tool_calls:
            result.status = "max_turns"
            result.error = f"达到最大工具调用次数 max_tool_calls={cfg.max_tool_calls}"
            result.final_answer = content
            finished = True
            break

    if not finished:
        result.status = "max_turns"
        result.error = f"达到最大轮数 max_turns={max_turns}"
        result.final_answer = last_assistant_content

    return result
