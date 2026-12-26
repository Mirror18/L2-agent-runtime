"""SQLite Store 测试：建表幂等、CRUD、排序/过滤/分页、外键约束。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_runtime.store.sqlite import Store, new_run_id


def test_init_schema_is_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "nested" / "agent.db"
    store = Store(db)
    try:
        store.init_schema()
        store.init_schema()
        tables = {
            row[0]
            for row in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"runs", "turns", "tool_calls"} <= tables
        journal = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal).lower() == "wal"
    finally:
        store.close()


def test_new_run_id_format() -> None:
    run_id = new_run_id()
    assert run_id.startswith("run_")
    assert len(run_id) == len("run_") + 16


def test_create_and_finish_run(store: Store) -> None:
    store.create_run("run_aaa", "tr_aaa", "task one", model="qwen3-0.6b")
    run = store.get_run("run_aaa")
    assert run is not None
    assert run.status == "running"
    assert run.task == "task one"
    assert run.model == "qwen3-0.6b"
    assert run.turns == 0
    assert run.finished_at is None

    store.finish_run(
        "run_aaa",
        status="ok",
        final_answer="42",
        turns=2,
        tool_calls_count=3,
        input_tokens=100,
        output_tokens=20,
        latency_ms=123.5,
    )
    done = store.get_run("run_aaa")
    assert done is not None
    assert done.status == "ok"
    assert done.final_answer == "42"
    assert done.error is None
    assert done.turns == 2
    assert done.tool_calls_count == 3
    assert done.input_tokens == 100
    assert done.output_tokens == 20
    assert done.latency_ms == 123.5
    assert done.finished_at is not None


def test_finish_unknown_run_raises(store: Store) -> None:
    with pytest.raises(KeyError):
        store.finish_run("run_missing", status="ok")


def test_get_run_missing_returns_none(store: Store) -> None:
    assert store.get_run("run_missing") is None
    assert store.get_run_detail("run_missing") is None


def test_turns_and_tool_calls_detail(store: Store) -> None:
    store.create_run("run_bbb", "tr_bbb", "do math")
    store.record_turn(
        "run_bbb",
        2,
        assistant_content="final",
        tool_call_count=0,
        finish_reason="stop",
        input_tokens=30,
        output_tokens=5,
        latency_ms=20.0,
    )
    store.record_turn(
        "run_bbb",
        1,
        assistant_content=None,
        tool_call_count=2,
        finish_reason="tool_calls",
        input_tokens=10,
        output_tokens=3,
        latency_ms=10.0,
    )
    store.record_tool_call(
        "run_bbb",
        1,
        "call_1",
        "calc",
        "add",
        '{"a": 1, "b": 2}',
        result_text="3",
        latency_ms=2.5,
    )
    store.record_tool_call(
        "run_bbb",
        1,
        "call_2",
        "calc",
        "multiply",
        '{"a": 3, "b": 4}',
        result_text="[tool denied] blocked",
        is_error=True,
        denied=True,
        latency_ms=0.5,
    )
    detail = store.get_run_detail("run_bbb")
    assert detail is not None
    assert [t.turn_index for t in detail.turns] == [1, 2]
    assert detail.turns[0].assistant_content is None
    assert detail.turns[0].finish_reason == "tool_calls"
    assert [c.call_id for c in detail.tool_calls] == ["call_1", "call_2"]
    first = detail.tool_calls[0]
    assert first.server == "calc"
    assert first.tool == "add"
    assert first.arguments_json == '{"a": 1, "b": 2}'
    assert first.result_text == "3"
    assert first.is_error is False
    assert first.denied is False
    assert first.latency_ms == 2.5
    second = detail.tool_calls[1]
    assert second.is_error is True
    assert second.denied is True


def test_list_runs_order_filter_and_pagination(store: Store) -> None:
    store.create_run("run_1", "tr_1", "t1", status="ok", created_at="2026-12-26T00:00:01Z")
    store.create_run("run_2", "tr_2", "t2", status="error", created_at="2026-12-26T00:00:03Z")
    store.create_run("run_3", "tr_3", "t3", status="ok", created_at="2026-12-26T00:00:02Z")

    runs, total = store.list_runs()
    assert total == 3
    assert [r.run_id for r in runs] == ["run_2", "run_3", "run_1"]

    page, page_total = store.list_runs(limit=1, offset=1)
    assert page_total == 3
    assert [r.run_id for r in page] == ["run_3"]

    oks, ok_total = store.list_runs(status="ok")
    assert ok_total == 2
    assert [r.run_id for r in oks] == ["run_3", "run_1"]


def test_list_runs_rejects_negative_paging(store: Store) -> None:
    with pytest.raises(ValueError):
        store.list_runs(limit=-1)
    with pytest.raises(ValueError):
        store.list_runs(offset=-1)


def test_foreign_key_enforced(store: Store) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.record_turn("run_missing", 1)
    with pytest.raises(sqlite3.IntegrityError):
        store.record_tool_call("run_missing", 1, "c", "s", "t", "{}")


def test_reopen_persists_data(tmp_path: Path) -> None:
    db = tmp_path / "agent.db"
    first = Store(db)
    first.init_schema()
    first.create_run("run_persist", "tr_p", "persist me")
    first.finish_run("run_persist", status="ok", final_answer="done")
    first.close()

    second = Store(db)
    second.init_schema()
    try:
        run = second.get_run("run_persist")
        assert run is not None
        assert run.final_answer == "done"
        assert run.status == "ok"
    finally:
        second.close()
