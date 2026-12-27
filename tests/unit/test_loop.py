"""Agent loop 单元测试（纯逻辑，stub LLM + FakeTools）：主路径、deny、错误自纠、压缩、max_turns、react_text。"""
from __future__ import annotations

import json

import pytest

from agent_runtime.config import AgentConfig
from agent_runtime.context import validate_message_pairing
from agent_runtime.loop import (
    CompactionInfo,
    LlmTurnInfo,
    LoopCallbacks,
    RunRequest,
    ToolCallInfo,
    TurnResult,
    run_loop,
)
from agent_runtime.policy import ToolPolicy
from tests.stubs.llm import StubLLM, make_response, make_tool_call
from tests.stubs.tools import FakeTools


def _cfg(**overrides: object) -> AgentConfig:
    base: dict[str, object] = {
        "model": "qwen3-0.6b",
        "max_turns": 8,
        "max_tool_calls": 16,
        "tool_protocol": "native",
        "use_stream": False,
        "context_window_tokens": 100000,
        "compact_threshold_ratio": 0.8,
    }
    base.update(overrides)
    return AgentConfig(**base)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_native_loop_multiple_tools_end_to_end() -> None:
    llm = StubLLM(
        [
            make_response(
                content=None,
                tool_calls=[
                    make_tool_call("call_1", "calc__add", '{"a": 12, "b": 7}'),
                    make_tool_call("call_2", "calc__multiply", '{"a": 12, "b": 7}'),
                ],
                finish_reason="tool_calls",
                prompt_tokens=20,
                completion_tokens=10,
            ),
            make_response(content="12 与 7 的和是 19，积是 84。", finish_reason="stop"),
        ]
    )
    tools = FakeTools()
    tools.handlers[("calc", "add")] = lambda args: (str(args["a"] + args["b"]), False)
    tools.handlers[("calc", "multiply")] = lambda args: (str(args["a"] * args["b"]), False)
    events: dict[str, list[object]] = {"llm": [], "tool": [], "turn": []}
    callbacks = LoopCallbacks(
        on_llm=lambda info: events["llm"].append(info),
        on_tool=lambda info: events["tool"].append(info),
        on_turn=lambda info: events["turn"].append(info),
    )

    result = await run_loop(
        RunRequest(task="算出 12+7 和 12*7"),
        _cfg(),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=[]),
        callbacks=callbacks,
        trace_id="tr_loop_test",
    )

    assert result.status == "ok"
    assert result.final_answer == "12 与 7 的和是 19，积是 84。"
    assert result.error is None
    assert len(result.turns) == 2
    assert [t.tool_call_count for t in result.turns] == [2, 0]
    assert result.input_tokens > 0 and result.output_tokens > 0
    assert [c["tool"] for c in tools.calls] == ["add", "multiply"]
    assert [i.tool for i in result.tool_calls] == ["add", "multiply"]
    assert all(not i.is_error and not i.denied for i in result.tool_calls)
    assert [i.result_text for i in result.tool_calls] == ["19", "84"]
    assert len(events["llm"]) == 2
    assert len(events["tool"]) == 2
    assert len(events["turn"]) == 2

    # 第二轮请求消息里包含 assistant tool_calls 与其对应的 tool 回填消息
    second_messages = llm.calls[1]["messages"]
    assert validate_message_pairing(second_messages) == []
    assert [m["role"] for m in second_messages] == [
        "system",
        "user",
        "assistant",
        "tool",
        "tool",
    ]
    assert second_messages[2]["tool_calls"][0]["function"]["name"] == "calc__add"
    assert second_messages[3]["tool_call_id"] == "call_1"
    assert second_messages[4]["tool_call_id"] == "call_2"
    # tools 以 OpenAI 格式传入，trace_id 透传
    assert llm.calls[0]["tools"] is not None
    assert llm.calls[0]["trace_id"] == "tr_loop_test"


@pytest.mark.asyncio
async def test_native_loop_denied_tool_returns_error_and_agent_continues() -> None:
    llm = StubLLM(
        [
            make_response(
                content=None,
                tool_calls=[make_tool_call("call_d", "calc__echo", '{"text": "hi"}')],
                finish_reason="tool_calls",
            ),
            make_response(content="该工具被拒绝，我改用其它方式完成。", finish_reason="stop"),
        ]
    )
    tools = FakeTools()
    result = await run_loop(
        RunRequest(task="回显 hi"),
        _cfg(),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=["calc.echo"]),
    )

    assert result.status == "ok"
    assert result.final_answer is not None and "改用" in result.final_answer
    assert tools.calls == []  # 被拒绝的工具不得真正执行
    assert len(result.tool_calls) == 1
    denied = result.tool_calls[0]
    assert denied.denied is True
    assert denied.is_error is True
    assert denied.result_text == "[tool denied] Tool 'calc.echo' is denied by policy."
    assert result.denied_tool_calls == 1
    tool_message = llm.calls[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert "[tool denied]" in tool_message["content"]


@pytest.mark.asyncio
async def test_native_loop_tool_error_result_is_errorTrue_and_loop_continues() -> None:
    llm = StubLLM(
        [
            make_response(
                tool_calls=[make_tool_call("call_e", "calc__add", '{"a": 1}')],
                finish_reason="tool_calls",
            ),
            make_response(content="参数缺失，已说明。", finish_reason="stop"),
        ]
    )
    tools = FakeTools()
    tools.handlers[("calc", "add")] = lambda args: ("[tool error] missing b", True)

    result = await run_loop(
        RunRequest(task="加一加"),
        _cfg(),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=[]),
    )

    assert result.status == "ok"
    assert result.tool_calls[0].is_error is True
    assert result.tool_calls[0].result_text.startswith("[tool error]")
    assert result.denied_tool_calls == 0


@pytest.mark.asyncio
async def test_native_loop_tool_exception_and_unknown_tool_do_not_crash() -> None:
    llm = StubLLM(
        [
            make_response(
                tool_calls=[
                    make_tool_call("call_x", "calc__add", '{"a": 1, "b": 2}'),
                    make_tool_call("call_u", "nope__missing", "{}"),
                    make_tool_call("call_j", "calc__multiply", "not-json"),
                ],
                finish_reason="tool_calls",
            ),
            make_response(content="已收到三个错误并继续。", finish_reason="stop"),
        ]
    )
    tools = FakeTools()
    tools.handlers[("calc", "add")] = lambda args: RuntimeError("boom")

    result = await run_loop(
        RunRequest(task="测试错误"),
        _cfg(),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=[]),
    )

    assert result.status == "ok"
    assert len(result.tool_calls) == 3
    assert all(info.is_error for info in result.tool_calls)
    assert "boom" in result.tool_calls[0].result_text
    assert "Unknown tool" in result.tool_calls[1].result_text
    assert "invalid arguments" in result.tool_calls[2].result_text
    # 三条 tool 消息都回填并与 assistant 的 3 个 tool_call id 配对
    second_messages = llm.calls[1]["messages"]
    assert validate_message_pairing(second_messages) == []
    assert [m["tool_call_id"] for m in second_messages if m["role"] == "tool"] == [
        "call_x",
        "call_u",
        "call_j",
    ]


@pytest.mark.asyncio
async def test_native_loop_max_turns_stops_and_reports() -> None:
    script = [
        make_response(
            tool_calls=[make_tool_call(f"call_{i}", "calc__add", '{"a": 1, "b": 2}')],
            finish_reason="tool_calls",
        )
        for i in range(1, 10)
    ]
    llm = StubLLM(script)
    tools = FakeTools()
    tools.handlers[("calc", "add")] = lambda args: ("3", False)

    result = await run_loop(
        RunRequest(task="无限调用", max_turns=3),
        _cfg(max_turns=8),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=[]),
    )

    assert result.status == "max_turns"
    assert result.error is not None and "max_turns" in result.error
    assert len(result.turns) == 3
    assert len(llm.calls) == 3
    assert len(result.tool_calls) == 3


@pytest.mark.asyncio
async def test_native_loop_max_tool_calls_stops() -> None:
    llm = StubLLM(
        [
            make_response(
                tool_calls=[
                    make_tool_call("call_1", "calc__add", '{"a": 1, "b": 2}'),
                    make_tool_call("call_2", "calc__add", '{"a": 3, "b": 4}'),
                ],
                finish_reason="tool_calls",
            )
        ]
    )
    tools = FakeTools()
    tools.handlers[("calc", "add")] = lambda args: (str(args["a"] + args["b"]), False)

    result = await run_loop(
        RunRequest(task="多工具"),
        _cfg(max_tool_calls=2),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=[]),
    )

    assert result.status == "max_turns"
    assert result.error is not None and "max_tool_calls" in result.error
    assert len(result.tool_calls) == 2


@pytest.mark.asyncio
async def test_native_loop_llm_error_is_fatal_status_error() -> None:
    from agent_runtime.llm import LLMError

    llm = StubLLM([LLMError("gateway 502", status_code=502)])
    tools = FakeTools()
    llm_events: list[LlmTurnInfo] = []
    result = await run_loop(
        RunRequest(task="失败"),
        _cfg(),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=[]),
        callbacks=LoopCallbacks(on_llm=lambda info: llm_events.append(info)),
    )

    assert result.status == "error"
    assert result.error is not None and "502" in result.error
    assert result.turns == []
    assert len(llm_events) == 1 and llm_events[0].status == "error"


@pytest.mark.asyncio
async def test_native_loop_triggers_compaction_and_keeps_pairing_valid() -> None:
    cfg = _cfg(
        context_window_tokens=120,
        compact_threshold_ratio=0.5,
        keep_recent_turns=1,
        summarize=False,
    )
    responses = []
    for i in range(1, 4):
        responses.append(
            make_response(
                tool_calls=[make_tool_call(f"call_{i}", "calc__echo", '{"text": "x"}')],
                finish_reason="tool_calls",
            )
        )
    responses.append(make_response(content="压缩后仍完成。", finish_reason="stop"))
    llm = StubLLM(responses)
    tools = FakeTools()
    tools.handlers[("calc", "echo")] = lambda args: ("字" * 800, False)
    compactions: list[CompactionInfo] = []

    result = await run_loop(
        RunRequest(task="长对话任务"),
        cfg,
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=[]),
        callbacks=LoopCallbacks(on_compaction=lambda info: compactions.append(info)),
    )

    assert result.status == "ok"
    assert result.final_answer == "压缩后仍完成。"
    assert result.compactions_count >= 1
    assert len(compactions) == result.compactions_count
    assert all(info.estimate_before > info.estimate_after for info in compactions)
    # 压缩后每组请求消息仍满足配对不变量与首条 system
    for call in llm.calls:
        assert validate_message_pairing(call["messages"]) == []
        assert len([m for m in call["messages"] if m["role"] == "system"]) == 1
        # 用户原始任务在极端硬截断下仍作为前缀保留（不被整条丢弃）
        user_messages = [m for m in call["messages"] if m["role"] == "user"]
        assert user_messages and all(
            "长对话任务".startswith(m["content"]) for m in user_messages
        )
    # 单轮任务内只有 1 个用户轮组，压缩走硬上限截断（无待摘要区）
    assert all(info.strategy in ("none", "rule_summary", "llm_summary") for info in compactions)
    assert any(info.hard_truncated for info in compactions)
    tool_messages = [
        m for m in llm.calls[-1]["messages"] if m["role"] == "tool"
    ]
    assert all(len(m["content"]) <= 500 for m in tool_messages)


@pytest.mark.asyncio
async def test_react_text_protocol_tool_then_final_answer() -> None:
    llm = StubLLM(
        [
            make_response(content='{"tool": "calc.add", "arguments": {"a": 20, "b": 22}}'),
            make_response(content='{"final_answer": "结果是 42"}'),
        ]
    )
    tools = FakeTools()
    tools.handlers[("calc", "add")] = lambda args: ("42", False)

    result = await run_loop(
        RunRequest(task="20+22"),
        _cfg(tool_protocol="react_text"),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=[]),
    )

    assert result.status == "ok"
    assert result.final_answer == "结果是 42"
    assert [c["tool"] for c in tools.calls] == ["add"]
    assert result.tool_calls[0].result_text == "42"
    # native 协议下不传 tools
    assert llm.calls[0]["tools"] is None
    assert '"tool": "<server>.<tool>"' in llm.calls[0]["messages"][0]["content"]
    assert "calc.add" in llm.calls[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_react_text_parse_failure_retries_and_then_succeeds() -> None:
    llm = StubLLM(
        [
            make_response(content="我想用 calc.add 算一下"),
            make_response(content='```json\n{"final_answer": "重试后成功"}\n```'),
        ]
    )
    tools = FakeTools()

    result = await run_loop(
        RunRequest(task="重试"),
        _cfg(tool_protocol="react_text", max_turns=3),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=[]),
    )

    assert result.status == "ok"
    assert result.final_answer == "重试后成功"
    assert len(result.turns) == 2
    retry_hint = llm.calls[1]["messages"][-1]
    assert retry_hint["role"] == "user"
    assert "只输出一个 JSON 对象" in retry_hint["content"]


@pytest.mark.asyncio
async def test_react_text_respects_deny_policy() -> None:
    llm = StubLLM(
        [
            make_response(content='{"tool": "calc.echo", "arguments": {"text": "hi"}}'),
            make_response(content='{"final_answer": "被拒绝了"}'),
        ]
    )
    tools = FakeTools()
    result = await run_loop(
        RunRequest(task="回显"),
        _cfg(tool_protocol="react_text"),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=["calc.*"]),
    )

    assert result.status == "ok"
    assert tools.calls == []
    assert result.tool_calls[0].denied is True
    assert "[tool denied]" in llm.calls[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_native_loop_empty_tool_calls_content_is_final_answer() -> None:
    llm = StubLLM([make_response(content="直接回答", finish_reason="stop")])
    tools = FakeTools()
    result = await run_loop(
        RunRequest(task="你好"),
        _cfg(),
        llm,
        tools,
        ToolPolicy(allow=["*"], deny=[]),
    )
    assert result.status == "ok"
    assert result.final_answer == "直接回答"
    assert len(result.turns) == 1
    assert result.turns[0].tool_call_count == 0


@pytest.mark.asyncio
async def test_native_loop_passes_configured_temperature() -> None:
    """采样温度来自 [agent].temperature（默认 0.0），并透传给 LLM 调用。"""
    llm = StubLLM([make_response(content="ok", finish_reason="stop")])
    result = await run_loop(
        RunRequest(task="hi"),
        _cfg(temperature=0.25),
        llm,
        FakeTools(),
        ToolPolicy(allow=["*"], deny=[]),
    )
    assert result.status == "ok"
    assert llm.calls and llm.calls[0]["temperature"] == pytest.approx(0.25)

    default_llm = StubLLM([make_response(content="ok", finish_reason="stop")])
    await run_loop(
        RunRequest(task="hi"),
        _cfg(),
        default_llm,
        FakeTools(),
        ToolPolicy(allow=["*"], deny=[]),
    )
    assert default_llm.calls[0]["temperature"] == pytest.approx(0.0)
