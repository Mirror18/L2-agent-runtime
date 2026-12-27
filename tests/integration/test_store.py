"""PostgreSQL Store 测试：schema 校验、CRUD、排序/过滤/分页、外键约束（全面异步）。"""
from __future__ import annotations

from pathlib import Path

import asyncpg
import pytest

from agent_runtime.store.postgres import Store, new_run_id
from tests.conftest import TEST_DB_URL, TEST_SCHEMA


@pytest.mark.asyncio
async def test_schema_verification_and_idempotent_init() -> None:
    store = Store(TEST_DB_URL, schema=TEST_SCHEMA)
    try:
        await store.verify_schema()
        await store.initialize()
        await store.initialize()
        pool = await store.connect()
        async with pool.acquire() as conn:
            tables = {
                row["table_name"]
                for row in await conn.fetch(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema=$1",
                    TEST_SCHEMA,
                )
            }
        assert {"runs", "turns", "tool_calls"} <= tables
    finally:
        await store.close()


def test_new_run_id_format() -> None:
    run_id = new_run_id()
    assert run_id.startswith("run_")
    assert len(run_id) == len("run_") + 16


@pytest.mark.asyncio
async def test_create_and_finish_run(store: Store) -> None:
    await store.create_run("run_aaa", "tr_aaa", "task one", model="qwen3-0.6b")
    run = await store.get_run("run_aaa")
    assert run is not None
    assert run.status == "running"
    assert run.task == "task one"
    assert run.model == "qwen3-0.6b"
    assert run.turns == 0
    assert run.finished_at is None

    await store.finish_run(
        "run_aaa",
        status="ok",
        final_answer="42",
        turns=2,
        tool_calls_count=3,
        input_tokens=100,
        output_tokens=20,
        latency_ms=123.5,
    )
    done = await store.get_run("run_aaa")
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


@pytest.mark.asyncio
async def test_finish_unknown_run_raises(store: Store) -> None:
    with pytest.raises(KeyError):
        await store.finish_run("run_missing", status="ok")


@pytest.mark.asyncio
async def test_get_run_missing_returns_none(store: Store) -> None:
    assert await store.get_run("run_missing") is None
    assert await store.get_run_detail("run_missing") is None


@pytest.mark.asyncio
async def test_turns_and_tool_calls_detail(store: Store) -> None:
    await store.create_run("run_bbb", "tr_bbb", "do math")
    await store.record_turn(
        "run_bbb",
        2,
        assistant_content="final",
        tool_call_count=0,
        finish_reason="stop",
        input_tokens=30,
        output_tokens=5,
        latency_ms=20.0,
    )
    await store.record_turn(
        "run_bbb",
        1,
        assistant_content=None,
        tool_call_count=2,
        finish_reason="tool_calls",
        input_tokens=10,
        output_tokens=3,
        latency_ms=10.0,
    )
    await store.record_tool_call(
        "run_bbb",
        1,
        "call_1",
        "calc",
        "add",
        '{"a": 1, "b": 2}',
        result_text="3",
        latency_ms=2.5,
    )
    await store.record_tool_call(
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
    detail = await store.get_run_detail("run_bbb")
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


@pytest.mark.asyncio
async def test_list_runs_order_filter_and_pagination(store: Store) -> None:
    await store.create_run("run_1", "tr_1", "t1", status="ok", created_at="2026-12-26T00:00:01Z")
    await store.create_run("run_2", "tr_2", "t2", status="error", created_at="2026-12-26T00:00:03Z")
    await store.create_run("run_3", "tr_3", "t3", status="ok", created_at="2026-12-26T00:00:02Z")

    runs, total = await store.list_runs()
    assert total == 3
    assert [r.run_id for r in runs] == ["run_2", "run_3", "run_1"]

    page, page_total = await store.list_runs(limit=1, offset=1)
    assert page_total == 3
    assert [r.run_id for r in page] == ["run_3"]

    oks, ok_total = await store.list_runs(status="ok")
    assert ok_total == 2
    assert [r.run_id for r in oks] == ["run_3", "run_1"]


@pytest.mark.asyncio
async def test_list_runs_rejects_negative_paging(store: Store) -> None:
    with pytest.raises(ValueError):
        await store.list_runs(limit=-1)
    with pytest.raises(ValueError):
        await store.list_runs(offset=-1)


@pytest.mark.asyncio
async def test_foreign_key_enforced(store: Store) -> None:
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await store.record_turn("run_missing", 1)
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await store.record_tool_call("run_missing", 1, "c", "s", "t", "{}")


@pytest.mark.asyncio
async def test_reopen_persists_data() -> None:
    first = Store(TEST_DB_URL, schema=TEST_SCHEMA)
    await first.create_run("run_persist", "tr_p", "persist me")
    await first.finish_run("run_persist", status="ok", final_answer="done")
    await first.close()

    second = Store(TEST_DB_URL, schema=TEST_SCHEMA)
    try:
        run = await second.get_run("run_persist")
        assert run is not None
        assert run.final_answer == "done"
        assert run.status == "ok"
    finally:
        await second.close()
