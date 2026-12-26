"""上下文估算、阈值触发、压缩摘要/降级与消息配对不变量测试。"""
from __future__ import annotations

import json

import pytest

from agent_runtime.config import AgentConfig
from agent_runtime.context import (
    compact_messages,
    estimate_tokens,
    needs_compaction,
    truncate_tool_output,
    validate_message_pairing,
)
from tests.stubs.llm import StubLLM, make_response


def _cfg(**overrides: object) -> AgentConfig:
    base = {
        "context_window_tokens": 400,
        "compact_threshold_ratio": 0.8,
        "keep_recent_turns": 1,
        "tool_output_max_chars": 4000,
        "summarize": False,
    }
    base.update(overrides)
    return AgentConfig(**base)  # type: ignore[arg-type]


def _long_conversation(turns: int = 4, text_len: int = 300) -> list[dict[str, object]]:
    messages: list[dict[str, object]] = [{"role": "system", "content": "你是助手"}]
    for i in range(1, turns + 1):
        messages.append({"role": "user", "content": f"问题 {i}: " + ("甲乙丙丁" * (text_len // 4))})
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {
                            "name": "calc__add",
                            "arguments": json.dumps({"a": i, "b": 1}),
                        },
                    }
                ],
            }
        )
        messages.append(
            {"role": "tool", "tool_call_id": f"call_{i}", "content": "结果 " + ("x" * text_len)}
        )
        messages.append({"role": "assistant", "content": f"回答 {i}"})
    return messages


def test_estimate_tokens_accounts_ascii_non_ascii_and_tool_calls() -> None:
    ascii_message = [{"role": "user", "content": "a" * 40}]
    assert estimate_tokens(ascii_message) == 6 + 10  # 40/4 = 10
    non_ascii = [{"role": "user", "content": "中" * 6}]
    assert estimate_tokens(non_ascii) == 6 + 4  # ceil(6/1.5)=4
    with_calls = _long_conversation(turns=1, text_len=4)
    without_calls = [dict(m) for m in with_calls]
    for m, original in zip(without_calls, with_calls):
        if m.get("tool_calls"):
            m.pop("tool_calls")
    assert estimate_tokens(with_calls) > estimate_tokens(without_calls)


def test_needs_compaction_threshold() -> None:
    cfg = _cfg(context_window_tokens=100, compact_threshold_ratio=0.8)
    below = [{"role": "user", "content": "a" * 40}]  # 6 + 10 = 16 <= 80
    assert needs_compaction(below, cfg) is False
    above = [{"role": "user", "content": "a" * 320}]  # 6 + 80 = 86 > 80
    assert needs_compaction(above, cfg) is True


def test_truncate_tool_output_keeps_head_tail_and_marks_count() -> None:
    text = "A" * 100 + "B" * 100
    out = truncate_tool_output(text, 60)
    assert len(out) <= 60
    assert "truncated" in out
    assert out.startswith("A" * 10)
    assert out.endswith("B" * 10)
    assert truncate_tool_output("short", 60) == "short"
    assert truncate_tool_output("abc", 0) == ""


def test_validate_message_pairing_detects_orphan_tool_and_unfilled_calls() -> None:
    valid = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]
    assert validate_message_pairing(valid) == []

    orphan = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u"},
        {"role": "tool", "tool_call_id": "ghost", "content": "ok"},
    ]
    assert any("孤立" in v for v in validate_message_pairing(orphan))

    unfilled = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
        },
        {"role": "user", "content": "next"},
    ]
    assert any("未回填" in v for v in validate_message_pairing(unfilled))


@pytest.mark.asyncio
async def test_compact_rule_summary_appends_to_system_and_keeps_last_group() -> None:
    cfg = _cfg()
    messages = _long_conversation(turns=4, text_len=300)
    assert needs_compaction(messages, cfg) is True

    result = await compact_messages(messages, cfg, llm=None, trace_id="tr_test")

    assert result.compacted is True
    assert result.strategy == "rule_summary"
    assert result.estimate_after <= cfg.context_window_tokens
    assert result.estimate_after < result.estimate_before
    assert validate_message_pairing(result.messages) == []
    assert len([m for m in result.messages if m.get("role") == "system"]) == 1
    assert "[上下文压缩摘要]" in result.messages[0]["content"]
    # 最近的用户轮组保留
    assert any(
        (m.get("content") or "").startswith("问题 4")
        for m in result.messages
        if m.get("role") == "user"
    )
    # 最早的轮组已被压缩进摘要
    assert not any((m.get("content") or "").startswith("问题 1") for m in result.messages)
    # 原消息对象不被就地修改（deepcopy）
    assert any((m.get("content") or "").startswith("问题 1") for m in messages)


@pytest.mark.asyncio
async def test_compact_with_llm_summary_uses_injected_llm() -> None:
    cfg = _cfg(summarize=True)
    llm = StubLLM([], summary_responses=[make_response(content="这是 LLM 生成的摘要")])
    messages = _long_conversation(turns=3, text_len=200)

    result = await compact_messages(messages, cfg, llm=llm, trace_id="tr_abc", model="qwen3-0.6b")

    assert result.compacted is True
    assert result.strategy == "llm_summary"
    assert result.summary_text == "这是 LLM 生成的摘要"
    assert "[上下文压缩摘要]\n这是 LLM 生成的摘要" in result.messages[0]["content"]
    assert len(llm.summary_calls) == 1
    assert llm.summary_calls[0]["trace_id"] == "tr_abc"
    assert llm.summary_calls[0]["stream"] is False
    assert validate_message_pairing(result.messages) == []


@pytest.mark.asyncio
async def test_compact_falls_back_to_rule_when_llm_summary_fails_or_empty() -> None:
    cfg = _cfg(summarize=True)
    messages = _long_conversation(turns=3, text_len=200)

    failing = StubLLM([], summary_responses=[RuntimeError("gateway down")])
    result_fail = await compact_messages(messages, cfg, llm=failing)
    assert result_fail.compacted is True
    assert result_fail.strategy == "rule_summary"
    assert validate_message_pairing(result_fail.messages) == []

    empty = StubLLM([], summary_responses=[make_response(content="   ")])
    result_empty = await compact_messages(messages, cfg, llm=empty)
    assert result_empty.compacted is True
    assert result_empty.strategy == "rule_summary"


@pytest.mark.asyncio
async def test_compact_hard_limit_drops_oldest_groups_and_truncates_tool_results() -> None:
    # 较小窗口 + keep_recent_turns=2：摘要后仍超硬上限，必须整组丢弃旧轮组并截断 tool 结果
    cfg = _cfg(context_window_tokens=120, compact_threshold_ratio=0.4, keep_recent_turns=2)
    messages = _long_conversation(turns=3, text_len=1500)

    result = await compact_messages(messages, cfg, llm=None)

    assert result.compacted is True
    assert result.hard_truncated is True
    assert result.dropped_groups >= 1
    assert estimate_tokens(result.messages) <= cfg.context_window_tokens
    assert validate_message_pairing(result.messages) == []
    assert len([m for m in result.messages if m.get("role") == "system"]) == 1
    tool_messages = [m for m in result.messages if m.get("role") == "tool"]
    assert all(len(m["content"]) <= 500 for m in tool_messages)


@pytest.mark.asyncio
async def test_compact_noop_when_below_threshold() -> None:
    cfg = _cfg(context_window_tokens=100000)
    messages = _long_conversation(turns=2, text_len=20)
    result = await compact_messages(messages, cfg, llm=None)
    assert result.compacted is False
    assert result.strategy == "none"
    assert result.messages == messages
    assert result.estimate_before == result.estimate_after


@pytest.mark.asyncio
async def test_compact_never_raises_on_broken_messages() -> None:
    cfg = _cfg(context_window_tokens=10, compact_threshold_ratio=0.5)
    weird: list[dict[str, object]] = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "x" * 5000},
        {"role": "assistant", "content": "x" * 5000},
    ]
    result = await compact_messages(weird, cfg, llm=None)
    assert result.compacted is True
    # 窗口小到低于消息固定开销时无法满足硬上限，但必须不抛异常且尽力压缩
    assert result.hard_truncated is True
    assert estimate_tokens(result.messages) < estimate_tokens(weird)
