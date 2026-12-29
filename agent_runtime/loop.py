"""Agent ReAct 循环：native tool_calls 主协议 + react_text 文本 JSON 降级协议。

公开接口：`RunRequest`、`LoopResult`、`LoopCallbacks`、`run_loop`。
本模块是**纯逻辑**模块：LLM、工具执行、策略、压缩全部注入；
不写数据库、不写 Trace、不启动子进程，只通过 `LoopCallbacks` 上报事件。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from agent_runtime.config import AgentConfig
from agent_runtime.context import compact_messages, needs_compaction
from agent_runtime.llm import LLMError
from agent_runtime.loop_helpers import (
    _Executor,
    _assistant_tool_call,
    _build_react_text_prompt,
    _execute_tool_call,
    _extract_json_object,
    _invoke,
    _openai_tool_list,
    _parse_arguments,
    _REACT_RETRY_HINT,
)
from agent_runtime.loop_types import (
    DEFAULT_SYSTEM_PROMPT,
    REACT_TEXT_SYSTEM_PROMPT,
    CompactionInfo,
    LlmTurnInfo,
    LoopCallbacks,
    LoopResult,
    RunRequest,
    ToolCallInfo,
    TurnResult,
)
from agent_runtime.policy import ToolPolicy
from agent_runtime.trace import new_span_id

logger = logging.getLogger(__name__)

__all__ = [
    "CompactionInfo",
    "LlmTurnInfo",
    "LoopCallbacks",
    "LoopResult",
    "RunRequest",
    "ToolCallInfo",
    "TurnResult",
    "run_loop",
]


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
