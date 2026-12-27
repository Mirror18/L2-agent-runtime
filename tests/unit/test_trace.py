"""JSONL Trace 工具测试：ID 生成、事件字段、追加写、写锁/失败降级。"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import pytest

from agent_runtime.trace import (
    TraceWriter,
    build_event,
    new_span_id,
    new_trace_id,
)


def test_id_formats() -> None:
    assert re.fullmatch(r"tr_[0-9a-f]{16}", new_trace_id())
    assert re.fullmatch(r"sp_[0-9a-f]{16}", new_span_id())


def test_build_event_fields_and_defaults() -> None:
    event = build_event("llm", "chat_completion", trace_id="tr_abc")
    assert set(event) == {
        "ts",
        "trace_id",
        "span_id",
        "parent_id",
        "layer",
        "kind",
        "name",
        "model",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "latency_ms",
        "status",
        "error",
        "attrs",
    }
    assert event["layer"] == "L2"
    assert event["kind"] == "llm"
    assert event["name"] == "chat_completion"
    assert event["parent_id"] is None
    assert re.fullmatch(r"sp_[0-9a-f]{16}", event["span_id"])
    assert event["cost_usd"] == 0.0
    assert event["attrs"] == {}
    assert event["status"] == "ok"


def test_build_event_custom_fields() -> None:
    event = build_event(
        "tool",
        "calc.add",
        trace_id="tr_abc",
        span_id="sp_fixed",
        parent_id="sp_root",
        model="qwen3-0.6b",
        input_tokens=10,
        output_tokens=5,
        latency_ms=12.5,
        status="error",
        error="denied",
        attrs={"denied": True, "turn": 1},
        ts="2026-12-26T00:00:00Z",
    )
    assert event["span_id"] == "sp_fixed"
    assert event["parent_id"] == "sp_root"
    assert event["ts"] == "2026-12-26T00:00:00Z"
    assert event["attrs"] == {"denied": True, "turn": 1}
    assert event["error"] == "denied"


def test_build_event_rejects_bad_kind() -> None:
    with pytest.raises(ValueError, match="kind"):
        build_event("bogus", "x", trace_id="tr_abc")
    with pytest.raises(ValueError, match="trace_id"):
        build_event("llm", "x", trace_id="")


def test_emit_appends_jsonl(trace_writer: TraceWriter) -> None:
    span = trace_writer.emit("agent_run", "agent_run", trace_id="tr_1")
    trace_writer.emit("llm", "chat_completion", trace_id="tr_1", parent_id=span["span_id"])
    trace_writer.emit("tool", "calc.add", trace_id="tr_1", parent_id=span["span_id"])
    lines = trace_writer.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    events = [json.loads(line) for line in lines]
    assert [e["kind"] for e in events] == ["agent_run", "llm", "tool"]
    assert all(e["trace_id"] == "tr_1" for e in events)
    assert events[1]["parent_id"] == events[0]["span_id"]
    assert events[2]["parent_id"] == events[0]["span_id"]


def test_emit_creates_nested_dir(tmp_path: Path) -> None:
    writer = TraceWriter(tmp_path / "a" / "b" / "traces")
    writer.emit("tool", "x", trace_id="tr_1")
    assert writer.path.is_file()


def test_write_failure_only_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    writer = TraceWriter(blocker)
    with caplog.at_level(logging.WARNING):
        event = writer.emit("llm", "chat_completion", trace_id="tr_1")
        ok = writer.write({"kind": "llm"})
    assert event["trace_id"] == "tr_1"
    assert ok is False
    assert any("Trace 写入失败" in rec.message for rec in caplog.records)


def test_concurrent_emit_no_interleaving(trace_writer: TraceWriter) -> None:
    import threading

    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            for j in range(10):
                trace_writer.emit("tool", f"t{idx}-{j}", trace_id="tr_concurrent")
        except BaseException as exc:  # pragma: no cover - 失败时收集
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    lines = trace_writer.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 40
    events: list[dict[str, Any]] = [json.loads(line) for line in lines]
    assert all(e["trace_id"] == "tr_concurrent" for e in events)
