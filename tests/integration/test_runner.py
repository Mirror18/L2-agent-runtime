"""RunService 集成测试：真实 stdio MCP（calc_server）+ stub LLM，落库/Trace/deny/压缩/锁。

使用真实 `MCPManager` + `examples/mcp/calc_server.py` 子进程，验证编排层
（锁、事件 → Trace/PostgreSQL、RunResult）与 BOUNDARY 的 P3 验收点。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent_runtime.config import AppConfig, MCPServerConfig
from agent_runtime.llm import LLMError
from agent_runtime.loop import RunRequest
from agent_runtime.mcp.manager import MCPManager
from agent_runtime.runner import RunService
from agent_runtime.store.postgres import Store
from agent_runtime.trace import TraceWriter
from tests.stubs.llm import StubLLM, make_response, make_tool_call

REPO_ROOT = Path(__file__).resolve().parents[2]
CALC_SERVER = str(REPO_ROOT / "examples" / "mcp" / "calc_server.py")


from tests.conftest import TEST_DB_URL, TEST_SCHEMA
def _config(tmp_path: Path, **agent_overrides: object) -> AppConfig:
    agent: dict[str, object] = {
        "model": "qwen3-0.6b",
        "use_stream": False,
        "context_window_tokens": 100000,
    }
    agent.update(agent_overrides)
    return AppConfig.model_validate(
        {
            "server": {
                "database_url": TEST_DB_URL,
                "db_schema": TEST_SCHEMA,
                "trace_dir": str(tmp_path / "traces"),
            },
            "agent": agent,
            "gateway": {"base_url": "http://127.0.0.1:8100/v1"},
            "policy": {"default_allow": ["*"], "default_deny": []},
            "mcp_servers": [
                {
                    "name": "calc",
                    "transport": "stdio",
                    "enabled": True,
                    "command": sys.executable,
                    "args": [CALC_SERVER],
                }
            ],
        }
    )


def _service(
    config: AppConfig,
    llm: StubLLM,
    store: Store | None = None,
    trace: TraceWriter | None = None,
) -> tuple[RunService, Store, TraceWriter]:
    actual_store = store or Store(TEST_DB_URL, schema=TEST_SCHEMA)
    actual_trace = trace or TraceWriter(config.server.trace_dir)
    manager = MCPManager(
        config.mcp_servers,
        connect_timeout_s=config.agent.connect_timeout_s,
        tool_timeout_s=config.agent.tool_timeout_s,
        tool_output_max_chars=config.agent.tool_output_max_chars,
    )
    service = RunService(config, actual_store, actual_trace, llm, manager)
    return service, actual_store, actual_trace


def _read_trace(trace: TraceWriter) -> list[dict[str, object]]:
    if not trace.path.is_file():
        return []
    lines = trace.path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line]


@pytest.mark.asyncio
async def test_runner_end_to_end_with_two_real_mcp_tools(tmp_path: Path) -> None:
    config = _config(tmp_path)
    llm = StubLLM(
        [
            make_response(
                tool_calls=[
                    make_tool_call("call_1", "calc__add", '{"a": 12, "b": 7}'),
                    make_tool_call("call_2", "calc__multiply", '{"a": 12, "b": 7}'),
                ],
                finish_reason="tool_calls",
                prompt_tokens=30,
                completion_tokens=12,
            ),
            make_response(
                content="12+7=19，12*7=84。",
                finish_reason="stop",
                prompt_tokens=44,
                completion_tokens=9,
            ),
        ]
    )
    service, store, trace = _service(config, llm)
    try:
        result = await service.run(RunRequest(task="用计算器算出 12+7 与 12*7"))

        assert result.status == "ok"
        assert result.final_answer == "12+7=19，12*7=84。"
        assert result.turns == 2
        assert len(result.tool_calls) == 2
        assert [c["tool"] for c in result.tool_calls] == ["add", "multiply"]
        assert [c["arguments"] for c in result.tool_calls] == [
            {"a": 12, "b": 7},
            {"a": 12, "b": 7},
        ]
        assert [c["result"] for c in result.tool_calls] == ["19", "84"]
        assert all(c["is_error"] is False and c["denied"] is False for c in result.tool_calls)
        assert result.usage == {"input_tokens": 74, "output_tokens": 21, "total_tokens": 95}
        assert result.run_id.startswith("run_") and len(result.run_id) == 20
        assert result.trace_id.startswith("tr_") and len(result.trace_id) == 19

        # PostgreSQL：runs / turns / tool_calls 都有行且字段正确
        detail = await store.get_run_detail(result.run_id)
        assert detail is not None
        run = detail.run
        assert run.status == "ok"
        assert run.final_answer == "12+7=19，12*7=84。"
        assert run.turns == 2
        assert run.tool_calls_count == 2
        assert run.input_tokens == 74 and run.output_tokens == 21
        assert run.latency_ms > 0 and run.finished_at is not None
        assert [t.turn_index for t in detail.turns] == [1, 2]
        assert [t.tool_call_count for t in detail.turns] == [2, 0]
        assert detail.turns[0].finish_reason == "tool_calls"
        assert detail.turns[1].finish_reason == "stop"
        assert [t.assistant_content for t in detail.turns][1] == "12+7=19，12*7=84。"
        assert [c.call_id for c in detail.tool_calls] == ["call_1", "call_2"]
        assert [c.server for c in detail.tool_calls] == ["calc", "calc"]
        assert [c.result_text for c in detail.tool_calls] == ["19", "84"]
        assert json.loads(detail.tool_calls[0].arguments_json) == {"a": 12, "b": 7}
        assert all(c.is_error is False and c.denied is False for c in detail.tool_calls)

        # Trace：agent_run 根 + llm / tool 子事件，共享 trace_id，parent 指向根 span
        events = _read_trace(trace)
        kinds = [e["kind"] for e in events]
        assert kinds.count("agent_run") == 1
        assert kinds.count("llm") == 2
        assert kinds.count("tool") == 2
        root = next(e for e in events if e["kind"] == "agent_run")
        assert root["trace_id"] == result.trace_id
        assert root["layer"] == "L2"
        assert root["parent_id"] is None
        assert root["attrs"]["turns"] == 2
        assert root["attrs"]["tool_calls"] == 2
        assert root["attrs"]["denied_tool_calls"] == 0
        assert root["attrs"]["protocol"] == "native"
        children = [e for e in events if e["kind"] in ("llm", "tool")]
        assert all(e["trace_id"] == result.trace_id for e in children)
        assert all(e["parent_id"] == root["span_id"] for e in children)
        assert all(e["layer"] == "L2" for e in children)
        assert all(e["cost_usd"] == 0.0 for e in events)
        assert {e["name"] for e in children if e["kind"] == "tool"} == {"calc.add", "calc.multiply"}
        llm_events = [e for e in children if e["kind"] == "llm"]
        assert all(e["name"] == "chat_completion" for e in llm_events)
        assert [e["attrs"]["turn"] for e in llm_events] == [1, 2]
        assert llm_events[0]["attrs"]["tool_call_count"] == 2
        assert llm_events[0]["attrs"]["finish_reason"] == "tool_calls"
        assert llm_events[1]["attrs"]["tool_call_count"] == 0
        # 透传给 L1 的 trace_id 与 run trace_id 一致
        assert all(call["trace_id"] == result.trace_id for call in llm.calls)
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_runner_denied_tool_agent_continues_and_records_denied(tmp_path: Path) -> None:
    config = _config(tmp_path)
    llm = StubLLM(
        [
            make_response(
                tool_calls=[make_tool_call("call_deny", "calc__echo", '{"text": "secret"}')],
                finish_reason="tool_calls",
            ),
            make_response(content="该工具不可用，我直接给出答案：完成。", finish_reason="stop"),
        ]
    )
    service, store, trace = _service(config, llm)
    try:
        result = await service.run(
            RunRequest(task="回显 secret 然后完成", tools_deny=["calc.echo"])
        )

        assert result.status == "ok"
        assert result.final_answer == "该工具不可用，我直接给出答案：完成。"
        assert result.denied_tool_calls == 1
        assert result.tool_calls[0]["denied"] is True
        assert result.tool_calls[0]["is_error"] is True
        assert "[tool denied]" in result.tool_calls[0]["result"]

        detail = await store.get_run_detail(result.run_id)
        assert detail is not None
        assert len(detail.tool_calls) == 1
        assert detail.tool_calls[0].denied is True
        assert detail.tool_calls[0].is_error is True
        assert detail.run.status == "ok"
        # 模型确实收到 denied 消息后继续
        second_messages = llm.calls[1]["messages"]
        assert second_messages[-1]["role"] == "tool"
        assert "[tool denied]" in second_messages[-1]["content"]

        events = _read_trace(trace)
        tool_events = [e for e in events if e["kind"] == "tool"]
        assert len(tool_events) == 1
        assert tool_events[0]["status"] == "error"
        assert tool_events[0]["attrs"]["denied"] is True
        assert tool_events[0]["attrs"]["is_error"] is True
        root = next(e for e in events if e["kind"] == "agent_run")
        assert root["attrs"]["denied_tool_calls"] == 1
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_runner_max_turns_status_and_postgres(tmp_path: Path) -> None:
    config = _config(tmp_path, max_turns=2)
    llm = StubLLM(
        [
            make_response(
                tool_calls=[make_tool_call(f"call_{i}", "calc__add", '{"a": 1, "b": 2}')],
                finish_reason="tool_calls",
            )
            for i in range(1, 5)
        ]
    )
    service, store, trace = _service(config, llm)
    try:
        result = await service.run(RunRequest(task="循环调用"))

        assert result.status == "max_turns"
        assert result.error is not None and "max_turns" in result.error
        assert result.turns == 2
        assert len(result.tool_calls) == 2
        assert result.final_answer is None  # 最后一轮 assistant content 为 None
        detail = await store.get_run_detail(result.run_id)
        assert detail is not None and detail.run.status == "max_turns"
        root = next(e for e in _read_trace(trace) if e["kind"] == "agent_run")
        assert root["status"] == "error"  # max_turns 在 Trace 记为 error，attrs.status 为 max_turns
        assert root["attrs"]["status"] == "max_turns"
        assert root["error"] is not None
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_runner_llm_failure_marks_run_error_and_traces(tmp_path: Path) -> None:
    config = _config(tmp_path)
    llm = StubLLM([LLMError("gateway 503", status_code=503)])
    service, store, trace = _service(config, llm)
    try:
        result = await service.run(RunRequest(task="会失败的任务"))

        assert result.status == "error"
        assert result.error is not None and "503" in result.error
        assert result.final_answer is None
        assert result.turns == 0
        detail = await store.get_run_detail(result.run_id)
        assert detail is not None
        assert detail.run.status == "error"
        assert "503" in (detail.run.error or "")
        events = _read_trace(trace)
        assert [e["kind"] for e in events].count("llm") == 1
        llm_event = next(e for e in events if e["kind"] == "llm")
        assert llm_event["status"] == "error"
        root = next(e for e in events if e["kind"] == "agent_run")
        assert root["status"] == "error"
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_runner_records_compaction_and_completes_on_long_context(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        context_window_tokens=150,
        compact_threshold_ratio=0.5,
        keep_recent_turns=1,
        summarize=False,
    )
    llm = StubLLM(
        [
            *(
                make_response(
                    tool_calls=[make_tool_call(f"call_{i}", "calc__echo", '{"text": "x"}')],
                    finish_reason="tool_calls",
                )
                for i in range(1, 5)
            ),
            make_response(content="长对话压缩后完成。", finish_reason="stop"),
        ]
    )
    service, store, trace = _service(config, llm)
    try:
        result = await service.run(RunRequest(task="长对话"))

        assert result.status == "ok"
        assert result.final_answer == "长对话压缩后完成。"
        assert result.compactions >= 1
        # 每一次发给模型的请求都满足配对不变量（conftest 的 TOOL 回填校验）
        from agent_runtime.context import validate_message_pairing

        for call in llm.calls:
            assert validate_message_pairing(call["messages"]) == []
            assert call["messages"][0]["role"] == "system"
        detail = await store.get_run_detail(result.run_id)
        assert detail is not None and detail.run.status == "ok"
        root = next(e for e in _read_trace(trace) if e["kind"] == "agent_run")
        assert root["attrs"]["compactions"] >= 1
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_runner_rejects_empty_task(tmp_path: Path) -> None:
    config = _config(tmp_path)
    service, store, _ = _service(config, StubLLM([]))
    try:
        with pytest.raises(ValueError):
            await service.run(RunRequest(task="   "))
        records, total = await store.list_runs()
        assert records == [] and total == 0
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_runner_mcp_unavailable_server_degrades(tmp_path: Path) -> None:
    config = AppConfig.model_validate(
        {
            "server": {
                "database_url": TEST_DB_URL,
                "db_schema": TEST_SCHEMA,
                "trace_dir": str(tmp_path / "traces"),
            },
            "agent": {"use_stream": False, "context_window_tokens": 100000},
            "mcp_servers": [
                {
                    "name": "broken",
                    "transport": "stdio",
                    "command": "definitely-not-a-command-xyz",
                }
            ],
        }
    )
    llm = StubLLM([make_response(content="无工具也能回答", finish_reason="stop")])
    service, store, trace = _service(config, llm)
    try:
        result = await service.run(RunRequest(task="你好"))
        assert result.status == "ok"
        assert result.final_answer == "无工具也能回答"
        root = next(e for e in _read_trace(trace) if e["kind"] == "agent_run")
        assert root["attrs"]["unavailable_servers"] == ["broken"]
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_runner_serializes_concurrent_runs_with_lock(tmp_path: Path) -> None:
    import asyncio

    config = _config(tmp_path)
    llm = StubLLM([make_response(content="完成", finish_reason="stop")])
    service, store, _ = _service(config, llm)
    try:
        results = await asyncio.gather(
            service.run(RunRequest(task="任务一")),
            service.run(RunRequest(task="任务二")),
        )
        assert [r.status for r in results] == ["ok", "ok"]
        assert results[0].run_id != results[1].run_id
        records, total = await store.list_runs()
        assert total == 2
        # 串行执行：第二个请求在第一个结束后才开始（StubLLM 调用顺序与任务顺序一致）
        assert len(llm.calls) == 2
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_runner_preserves_request_trace_id(tmp_path: Path) -> None:
    config = _config(tmp_path)
    llm = StubLLM([make_response(content="ok", finish_reason="stop")])
    service, store, _ = _service(config, llm)
    try:
        result = await service.run(RunRequest(task="带 trace", trace_id="tr_fixed_1234567890"))
        assert result.trace_id == "tr_fixed_1234567890"
        assert llm.calls[0]["trace_id"] == "tr_fixed_1234567890"
        detail = await store.get_run_detail(result.run_id)
        assert detail is not None and detail.run.trace_id == "tr_fixed_1234567890"
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_runner_react_text_protocol_end_to_end(tmp_path: Path) -> None:
    """react_text 降级协议：走同一套权限/执行/记录/Trace 逻辑。"""
    config = _config(tmp_path, tool_protocol="react_text")
    llm = StubLLM(
        [
            make_response(content='{"tool": "calc.multiply", "arguments": {"a": 9, "b": 8}}'),
            make_response(content='{"final_answer": "9*8=72"}'),
        ]
    )
    service, store, trace = _service(config, llm)
    try:
        result = await service.run(RunRequest(task="算 9*8"))

        assert result.status == "ok"
        assert result.final_answer == "9*8=72"
        assert result.tool_calls[0]["tool"] == "multiply"
        assert result.tool_calls[0]["result"] == "72"
        assert llm.calls[0]["tools"] is None
        detail = await store.get_run_detail(result.run_id)
        assert detail is not None
        assert detail.run.status == "ok"
        assert len(detail.tool_calls) == 1
        assert detail.tool_calls[0].server == "calc"
        root = next(e for e in _read_trace(trace) if e["kind"] == "agent_run")
        assert root["attrs"]["protocol"] == "react_text"
        assert any(e["kind"] == "tool" and e["name"] == "calc.multiply" for e in _read_trace(trace))
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_runner_unknown_model_tool_call_becomes_tool_error(tmp_path: Path) -> None:
    config = _config(tmp_path)
    llm = StubLLM(
        [
            make_response(
                tool_calls=[make_tool_call("call_ghost", "calc__no_such_tool", "{}")],
                finish_reason="tool_calls",
            ),
            make_response(content="工具不存在，直接回答。", finish_reason="stop"),
        ]
    )
    service, store, trace = _service(config, llm)
    try:
        result = await service.run(RunRequest(task="调用不存在的工具"))

        assert result.status == "ok"
        assert result.tool_calls[0]["is_error"] is True
        assert "Unknown tool" in result.tool_calls[0]["result"]
        detail = await store.get_run_detail(result.run_id)
        assert detail is not None
        assert len(detail.tool_calls) == 1
        assert detail.tool_calls[0].is_error is True
        tool_events = [e for e in _read_trace(trace) if e["kind"] == "tool"]
        assert tool_events[0]["status"] == "error"
    finally:
        await service.aclose()
        await store.close()

@pytest.mark.asyncio
async def test_runner_propagates_parent_span_id(tmp_path: Path) -> None:
    config = _config(tmp_path)
    llm = StubLLM([make_response(content="ok", finish_reason="stop")])
    service, store, trace = _service(config, llm)
    try:
        result = await service.run(
            RunRequest(task="带父 span", trace_id="tr_parent_span_1", parent_span_id="sp_upstream")
        )
        events = _read_trace(trace)
        root = next(e for e in events if e["kind"] == "agent_run")
        assert root["parent_id"] == "sp_upstream"
        llm_ev = next(e for e in events if e["kind"] == "llm")
        assert llm_ev["parent_id"] == root["span_id"]
        assert llm.calls[0]["parent_span_id"] == llm_ev["span_id"]
        assert result.status == "ok"
    finally:
        await service.aclose()
        await store.close()
