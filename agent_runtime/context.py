"""上下文估算与阈值压缩：保守 token 估算、摘要/规则降级、消息配对不变量。

公开接口：`estimate_tokens`、`needs_compaction`、`truncate_tool_output`、
`compact_messages`、`CompactionResult`、`validate_message_pairing`。
压缩永不抛异常；不写文件、不发网络（摘要调用经注入的 LLM 客户端）。
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
from dataclasses import dataclass
from typing import Any

from agent_runtime.config import AgentConfig

logger = logging.getLogger(__name__)

_MESSAGE_OVERHEAD_TOKENS = 6
_RULE_SUMMARY_MAX_CHARS = 2000
_RULE_ITEM_MAX_CHARS = 200
_HARD_TOOL_OUTPUT_CHARS = 500
_LLM_SUMMARY_MAX_CHARS = 4000
_SUMMARY_TIMEOUT_S = 30.0
_SUMMARY_SYSTEM_PROMPT = (
    "你是一个对话压缩助手。请把以下 Agent 运行记录压缩成简洁的中文摘要，"
    "保留关键事实、工具调用结果与尚未完成的任务，不要编造未出现的信息。"
)


@dataclass(slots=True)
class CompactionResult:
    """一次上下文压缩的结果与统计。"""

    messages: list[dict[str, Any]]
    compacted: bool
    strategy: str
    estimate_before: int
    estimate_after: int
    dropped_groups: int
    hard_truncated: bool = False
    summary_text: str | None = None


def _count_text_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_count = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = len(text) - ascii_count
    return math.ceil(ascii_count / 4 + non_ascii / 1.5)


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """保守启发式估算消息列表的 token 数（仅用于触发压缩决策）。

    口径：每条消息固定 6 token 开销 + 文本内容（ASCII 每 4 字符 1 token，
    非 ASCII 每 1.5 字符 1 token，向上取整）+ `tool_calls` JSON 同口径。
    """
    total = 0.0
    for message in messages:
        if not isinstance(message, dict):
            total += _MESSAGE_OVERHEAD_TOKENS
            continue
        total += _MESSAGE_OVERHEAD_TOKENS
        content = message.get("content")
        if isinstance(content, str):
            total += _count_text_tokens(content)
        elif content is not None:
            try:
                total += _count_text_tokens(json.dumps(content, ensure_ascii=False))
            except (TypeError, ValueError):
                total += _count_text_tokens(str(content))
        tool_calls = message.get("tool_calls")
        if tool_calls:
            try:
                total += _count_text_tokens(
                    json.dumps(tool_calls, ensure_ascii=False, default=str)
                )
            except (TypeError, ValueError):
                total += _count_text_tokens(str(tool_calls))
    return math.ceil(total)


def needs_compaction(messages: list[dict[str, Any]], cfg: AgentConfig) -> bool:
    """判断是否需要压缩：估算 token > 上下文窗口 × 阈值比例。"""
    threshold = cfg.context_window_tokens * cfg.compact_threshold_ratio
    return estimate_tokens(messages) > threshold


def truncate_tool_output(text: str, max_chars: int) -> str:
    """头尾保留截断：超长时插入 `... [truncated N chars] ...`。"""
    if max_chars <= 0:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if len(text) <= max_chars:
        return text
    excess = len(text) - max_chars
    placeholder = f"\n... [truncated {excess} chars] ...\n"
    keep = max_chars - len(placeholder)
    if keep <= 0:
        return text[:max_chars]
    half = keep // 2
    head = text[:half]
    tail = text[-half:] if half > 0 else ""
    return f"{head}{placeholder}{tail}"


def validate_message_pairing(messages: list[dict[str, Any]]) -> list[str]:
    """检查消息配对不变量，返回违规描述列表（空列表表示合法）。"""
    violations: list[str] = []
    if not messages:
        return ["消息列表为空"]
    if messages[0].get("role") != "system":
        violations.append("首条消息不是 system")

    pending: dict[str, int] = {}
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            violations.append(f"第 {index} 条消息不是字典")
            continue
        role = message.get("role")
        if role == "assistant":
            if pending:
                violations.append(
                    f"第 {index} 条 assistant 之前仍有未回填的 tool_calls: {sorted(pending)}"
                )
                pending.clear()
            for tool_call in message.get("tool_calls") or []:
                call_id = tool_call.get("id") if isinstance(tool_call, dict) else None
                if not call_id:
                    violations.append(f"第 {index} 条 assistant 的 tool_call 缺少 id")
                    continue
                pending[str(call_id)] = index
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in pending:
                violations.append(
                    f"第 {index} 条 tool 消息是孤立消息（tool_call_id={call_id!r}）"
                )
            else:
                del pending[str(call_id)]
        elif role in ("user", "system"):
            if pending:
                violations.append(
                    f"第 {index} 条 {role} 消息之前仍有未回填的 tool_calls: {sorted(pending)}"
                )
                pending.clear()
    if pending:
        violations.append(f"末尾仍有未回填的 tool_calls: {sorted(pending)}")
    return violations


def _split_groups(body: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """按 user 消息切分用户轮组（tool/assistant 消息归属其前的 user 组）。"""
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] | None = None
    for message in body:
        if message.get("role") == "user":
            if current is not None:
                groups.append(current)
            current = [message]
        else:
            if current is None:
                current = [message]
            else:
                current.append(message)
    if current is not None:
        groups.append(current)
    return groups


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif content is None:
        text = ""
    else:
        try:
            text = json.dumps(content, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(content)
    tool_calls = message.get("tool_calls")
    if tool_calls:
        try:
            calls_text = json.dumps(tool_calls, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            calls_text = str(tool_calls)
        text = f"{text} [tool_calls: {calls_text}]".strip()
    return text


def _rule_summary(groups: list[list[dict[str, Any]]]) -> str:
    """规则摘要：每条消息截前 200 字符，总量不超过 2000 字符。"""
    lines: list[str] = []
    total = 0
    for group in groups:
        for message in group:
            role = message.get("role", "unknown")
            text = " ".join(_message_text(message).split())
            if len(text) > _RULE_ITEM_MAX_CHARS:
                text = text[:_RULE_ITEM_MAX_CHARS] + "…"
            line = f"{role}: {text}"
            if total + len(line) + 1 > _RULE_SUMMARY_MAX_CHARS:
                remaining = _RULE_SUMMARY_MAX_CHARS - total - 1
                if remaining > 0:
                    lines.append(line[:remaining])
                return "\n".join(lines)
            lines.append(line)
            total += len(line) + 1
    return "\n".join(lines)


async def _summarize_with_llm(
    groups: list[list[dict[str, Any]]],
    cfg: AgentConfig,
    llm: Any,
    trace_id: str | None,
    model: str | None,
) -> str | None:
    """调用注入的 LLM 生成摘要；失败/超时/空响应返回 None（不抛异常）。"""
    transcript = _rule_summary(groups)
    if not transcript:
        return None
    request_messages = [
        {"role": "system", "content": _SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": transcript},
    ]
    timeout_s = min(cfg.llm_timeout_s, _SUMMARY_TIMEOUT_S)
    try:
        response = await asyncio.wait_for(
            llm.chat_completion(
                messages=request_messages,
                model=model or cfg.model,
                stream=False,
                trace_id=trace_id,
                timeout_s=timeout_s,
            ),
            timeout=timeout_s + 5.0,
        )
    except Exception as exc:  # noqa: BLE001 - 摘要失败必须降级而非中断
        logger.warning("LLM 摘要失败，降级规则摘要: %s", exc)
        return None
    content = getattr(response, "content", None)
    if not isinstance(content, str) or not content.strip():
        return None
    return content.strip()[:_LLM_SUMMARY_MAX_CHARS]


def _append_summary(system_message: dict[str, Any] | None, summary: str) -> dict[str, Any]:
    base = ""
    if system_message is not None:
        content = system_message.get("content") if system_message is not None else ""
        base = content if isinstance(content, str) else ""
    combined = f"{base}\n\n[上下文压缩摘要]\n{summary}" if base else f"[上下文压缩摘要]\n{summary}"
    message: dict[str, Any] = {"role": "system", "content": combined}
    return message


def _assemble(
    system_message: dict[str, Any] | None,
    groups: list[list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [system_message] if system_message is not None else []
    for group in groups:
        messages.extend(group)
    return messages


def _truncate_longest_until_fits(
    messages: list[dict[str, Any]],
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    """最后手段：按优先级反复对半截断最长消息内容，直到估算 ≤ 硬上限。

    优先级：① assistant/tool 内容 → ② system（含摘要）→ ③ 最后才动 user 任务描述，
    尽量保留用户原始任务与系统提示。
    """
    changed = False
    tiers: tuple[tuple[str, ...], ...] = (("assistant", "tool"), ("system",), ("user",))
    for roles in tiers:
        for _ in range(200):
            if estimate_tokens(messages) <= limit:
                return messages, changed
            best_message: dict[str, Any] | None = None
            best_length = 0
            for message in messages:
                if message.get("role") not in roles:
                    continue
                content = message.get("content")
                if isinstance(content, str) and len(content) > best_length:
                    best_message = message
                    best_length = len(content)
            if best_message is None or best_length <= 1:
                break
            best_message["content"] = best_message["content"][: best_length // 2]
            changed = True
    return messages, changed


async def compact_messages(
    messages: list[dict[str, Any]],
    cfg: AgentConfig,
    llm: Any | None = None,
    trace_id: str | None = None,
    model: str | None = None,
) -> CompactionResult:
    """按阈值压缩上下文：保留 system + 最近轮组，其余摘要/规则降级/硬丢弃。

    永不抛异常：内部异常时记录告警并返回原消息（`compacted=False`）。
    """
    try:
        return await _compact(messages, cfg, llm, trace_id, model)
    except Exception as exc:  # noqa: BLE001 - 压缩失败不能中断 run
        logger.warning("上下文压缩异常，保留原消息: %s", exc)
        estimate = estimate_tokens(messages)
        return CompactionResult(
            messages=list(messages),
            compacted=False,
            strategy="none",
            estimate_before=estimate,
            estimate_after=estimate,
            dropped_groups=0,
        )


async def _compact(
    messages: list[dict[str, Any]],
    cfg: AgentConfig,
    llm: Any | None,
    trace_id: str | None,
    model: str | None,
) -> CompactionResult:
    work = copy.deepcopy(list(messages))
    estimate_before = estimate_tokens(work)
    if not needs_compaction(work, cfg):
        return CompactionResult(
            messages=work,
            compacted=False,
            strategy="none",
            estimate_before=estimate_before,
            estimate_after=estimate_before,
            dropped_groups=0,
        )

    system_message: dict[str, Any] | None = None
    body = work
    if work and isinstance(work[0], dict) and work[0].get("role") == "system":
        system_message = work[0]
        body = work[1:]

    groups = _split_groups(body)
    # 1) 单条过长的 tool 结果先截断
    for group in groups:
        for message in group:
            if message.get("role") == "tool" and isinstance(message.get("content"), str):
                message["content"] = truncate_tool_output(
                    message["content"], cfg.tool_output_max_chars
                )

    keep_count = max(1, min(cfg.keep_recent_turns, len(groups))) if groups else 0
    kept_groups = groups[-keep_count:] if keep_count else []
    to_compact = groups[:-keep_count] if groups and len(groups) > keep_count else []

    strategy = "none"
    summary_text: str | None = None
    dropped_groups = 0
    compacted = False
    hard_truncated = False

    if to_compact:
        summary: str | None = None
        if cfg.summarize and llm is not None:
            summary = await _summarize_with_llm(to_compact, cfg, llm, trace_id, model)
            if summary:
                strategy = "llm_summary"
        if not summary:
            summary = _rule_summary(to_compact)
            strategy = "rule_summary" if summary else "none"
        if summary:
            system_message = _append_summary(system_message, summary)
            summary_text = summary
        dropped_groups += len(to_compact)
        compacted = True

    work = _assemble(system_message, kept_groups)
    estimate_after = estimate_tokens(work)

    # 2) 硬上限：从最旧保留轮组开始整组丢弃（至少保留最后一组）
    if estimate_after > cfg.context_window_tokens:
        while (
            estimate_tokens(work) > cfg.context_window_tokens and len(kept_groups) > 1
        ):
            kept_groups.pop(0)
            dropped_groups += 1
            hard_truncated = True
            work = _assemble(system_message, kept_groups)
        # 3) 保留区的 tool 结果截到 500 字符
        if estimate_tokens(work) > cfg.context_window_tokens:
            for message in work:
                if message.get("role") == "system":
                    continue
                if message.get("role") == "tool" and isinstance(message.get("content"), str):
                    if len(message["content"]) > _HARD_TOOL_OUTPUT_CHARS:
                        message["content"] = truncate_tool_output(
                            message["content"], _HARD_TOOL_OUTPUT_CHARS
                        )
                        hard_truncated = True
        # 4) 仍超限：截断最长消息内容
        if estimate_tokens(work) > cfg.context_window_tokens:
            work, truncated = _truncate_longest_until_fits(work, cfg.context_window_tokens)
            hard_truncated = hard_truncated or truncated

    estimate_after = estimate_tokens(work)
    return CompactionResult(
        messages=work,
        compacted=compacted or hard_truncated,
        strategy=strategy,
        estimate_before=estimate_before,
        estimate_after=estimate_after,
        dropped_groups=dropped_groups,
        hard_truncated=hard_truncated,
        summary_text=summary_text,
    )
