"""PostgreSQL 运行记录存储（asyncpg 连接池）：runs / turns / tool_calls。

Schema 由 Flyway 迁移管理；本模块只做异步 CRUD，返回普通 dataclass。
"""
from __future__ import annotations

import os
import uuid
import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import asyncpg

DEFAULT_DATABASE_URL = "postgresql://aicoding:aicoding@127.0.0.1:55432/aicoding"
DEFAULT_DB_SCHEMA = "l2"


def utc_now() -> str:
    """返回 UTC 时间戳 `YYYY-MM-DDTHH:MM:SSZ`。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id() -> str:
    """生成运行 ID：`run_<16hex>`。"""
    return f"run_{uuid.uuid4().hex[:16]}"


@dataclass(slots=True)
class RunRecord:
    """runs 表一行。"""

    run_id: str
    trace_id: str
    task: str
    model: str | None
    status: str
    final_answer: str | None
    error: str | None
    turns: int
    tool_calls_count: int
    input_tokens: int
    output_tokens: int
    latency_ms: float
    created_at: str
    finished_at: str | None


@dataclass(slots=True)
class TurnRecord:
    """turns 表一行。"""

    id: int
    run_id: str
    turn_index: int
    assistant_content: str | None
    tool_call_count: int
    finish_reason: str | None
    input_tokens: int
    output_tokens: int
    latency_ms: float
    created_at: str


@dataclass(slots=True)
class ToolCallRecord:
    """tool_calls 表一行。"""

    id: int
    run_id: str
    turn_index: int
    call_id: str
    server: str
    tool: str
    arguments_json: str
    result_text: str | None
    is_error: bool
    denied: bool
    latency_ms: float
    created_at: str


@dataclass(slots=True)
class RunDetail:
    """一次运行的完整记录：run + 按轮次排序的 turns / tool_calls。"""

    run: RunRecord
    turns: list[TurnRecord]
    tool_calls: list[ToolCallRecord]


class Store:
    """PostgreSQL 运行记录仓库（全面异步）。"""

    _instances: "weakref.WeakSet[Store]" = weakref.WeakSet()

    def __init__(
        self,
        database_url: str | None = None,
        *,
        schema: str | None = None,
        min_size: int = 1,
        max_size: int = 10,
    ) -> None:
        self.database_url = (
            database_url
            or os.environ.get("AICODING_L2_DATABASE_URL")
            or os.environ.get("AICODING_DATABASE_URL")
            or DEFAULT_DATABASE_URL
        )
        self.schema = schema or os.environ.get("AICODING_L2_DB_SCHEMA", DEFAULT_DB_SCHEMA)
        self.min_size = min_size
        self.max_size = max_size
        self._pool: asyncpg.Pool | None = None
        self._verified = False
        Store._instances.add(self)

    async def connect(self) -> asyncpg.Pool:
        """创建连接池并校验 schema（幂等）。"""
        if self._pool is None:
            self._pool = await asyncpg.create_pool(
                dsn=self.database_url.replace("postgres://", "postgresql://", 1),
                min_size=self.min_size,
                max_size=self.max_size,
                server_settings={"search_path": f"{self.schema},public"},
            )
        if not self._verified:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    """SELECT to_regclass($1) AS runs,
                              to_regclass($2) AS turns,
                              to_regclass($3) AS tool_calls""",
                    f"{self.schema}.runs",
                    f"{self.schema}.turns",
                    f"{self.schema}.tool_calls",
                )
            if not row or any(row[name] is None for name in ("runs", "turns", "tool_calls")):
                await self.close()
                raise RuntimeError(
                    f"schema {self.schema!r} 尚未迁移，请先执行 ./scripts/db-migrate.sh"
                )
            self._verified = True
        return self._pool

    async def verify_schema(self) -> None:
        """显式校验连接与 schema。"""
        await self.connect()

    async def initialize(self) -> None:
        """兼容旧调用名：Flyway 负责 DDL，这里只建立连接并校验 schema。"""
        await self.connect()

    async def close(self) -> None:
        """关闭连接池。"""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
        self._verified = False

    def terminate_sync(self) -> None:
        """同步强制关闭连接池（测试清理用，需在事件循环外调用）。"""
        pool = getattr(self, "_pool", None)
        if pool is not None:
            pool.terminate()
            self._pool = None
        self._verified = False

    async def __aenter__(self) -> "Store":
        await self.connect()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    async def create_run(
        self,
        run_id: str,
        trace_id: str,
        task: str,
        model: str | None = None,
        status: str = "running",
        created_at: str | None = None,
    ) -> None:
        """写入一条 runs 初始行（默认 status=running）。"""
        pool = await self.connect()
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO runs(run_id, trace_id, task, model, status, created_at)
                   VALUES ($1, $2, $3, $4, $5, $6)""",
                run_id, trace_id, task, model, status, created_at or utc_now(),
            )

    async def record_turn(
        self,
        run_id: str,
        turn_index: int,
        assistant_content: str | None = None,
        tool_call_count: int = 0,
        finish_reason: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: float = 0.0,
        created_at: str | None = None,
    ) -> int:
        """追加一轮 turns 记录，返回自增 id。"""
        pool = await self.connect()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """INSERT INTO turns(run_id, turn_index, assistant_content, tool_call_count,
                       finish_reason, input_tokens, output_tokens, latency_ms, created_at)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
                   RETURNING id""",
                run_id, turn_index, assistant_content, tool_call_count,
                finish_reason, input_tokens, output_tokens, latency_ms,
                created_at or utc_now(),
            )
        return int(row["id"])

    async def record_tool_call(
        self,
        run_id: str,
        turn_index: int,
        call_id: str,
        server: str,
        tool: str,
        arguments_json: str,
        result_text: str | None = None,
        is_error: bool = False,
        denied: bool = False,
        latency_ms: float = 0.0,
        created_at: str | None = None,
    ) -> int:
        """追加一条 tool_calls 记录，返回自增 id。"""
        pool = await self.connect()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """INSERT INTO tool_calls(run_id, turn_index, call_id, server, tool,
                       arguments_json, result_text, is_error, denied, latency_ms, created_at)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                   RETURNING id""",
                run_id, turn_index, call_id, server, tool, arguments_json,
                result_text, is_error, denied, latency_ms, created_at or utc_now(),
            )
        return int(row["id"])

    async def finish_run(
        self,
        run_id: str,
        status: str,
        final_answer: str | None = None,
        error: str | None = None,
        turns: int = 0,
        tool_calls_count: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: float = 0.0,
        finished_at: str | None = None,
    ) -> None:
        """更新 runs 行的终态、汇总计数与耗时；run 不存在时抛 KeyError。"""
        pool = await self.connect()
        async with pool.acquire() as conn:
            result = await conn.execute(
                """UPDATE runs SET status=$1, final_answer=$2, error=$3, turns=$4,
                       tool_calls_count=$5, input_tokens=$6, output_tokens=$7,
                       latency_ms=$8, finished_at=$9
                   WHERE run_id=$10""",
                status, final_answer, error, turns, tool_calls_count,
                input_tokens, output_tokens, latency_ms,
                finished_at or utc_now(), run_id,
            )
        if result.endswith(" 0"):
            raise KeyError(run_id)

    async def get_run(self, run_id: str) -> RunRecord | None:
        """按 run_id 查询 runs 行，不存在返回 None。"""
        pool = await self.connect()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM runs WHERE run_id=$1", run_id)
        return _row_to_run(row) if row is not None else None

    async def get_turns(self, run_id: str) -> list[TurnRecord]:
        """按 turn_index 顺序返回某 run 的所有 turns。"""
        pool = await self.connect()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM turns WHERE run_id=$1 ORDER BY turn_index ASC, id ASC",
                run_id,
            )
        return [_row_to_turn(row) for row in rows]

    async def get_tool_calls(self, run_id: str) -> list[ToolCallRecord]:
        """按 turn_index 顺序返回某 run 的所有 tool_calls。"""
        pool = await self.connect()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM tool_calls WHERE run_id=$1 ORDER BY turn_index ASC, id ASC",
                run_id,
            )
        return [_row_to_tool_call(row) for row in rows]

    async def get_run_detail(self, run_id: str) -> RunDetail | None:
        """返回 run + turns + tool_calls；run 不存在返回 None。"""
        run = await self.get_run(run_id)
        if run is None:
            return None
        return RunDetail(
            run=run,
            turns=await self.get_turns(run_id),
            tool_calls=await self.get_tool_calls(run_id),
        )

    async def list_runs(
        self,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
    ) -> tuple[list[RunRecord], int]:
        """按 created_at DESC 列出运行摘要，返回 (records, total)。"""
        if limit < 0 or offset < 0:
            raise ValueError("limit/offset 不能为负数")
        pool = await self.connect()
        async with pool.acquire() as conn:
            if status:
                total_row = await conn.fetchrow(
                    "SELECT COUNT(*) AS n FROM runs WHERE status=$1", status
                )
                rows = await conn.fetch(
                    """SELECT * FROM runs WHERE status=$1
                       ORDER BY created_at DESC, seq DESC LIMIT $2 OFFSET $3""",
                    status, limit, offset,
                )
            else:
                total_row = await conn.fetchrow("SELECT COUNT(*) AS n FROM runs")
                rows = await conn.fetch(
                    """SELECT * FROM runs
                       ORDER BY created_at DESC, seq DESC LIMIT $1 OFFSET $2""",
                    limit, offset,
                )
        total = int(total_row["n"]) if total_row is not None else 0
        return [_row_to_run(row) for row in rows], total


def _row_to_run(row: Mapping[str, Any] | asyncpg.Record) -> RunRecord:
    return RunRecord(
        run_id=row["run_id"],
        trace_id=row["trace_id"],
        task=row["task"],
        model=row["model"],
        status=row["status"],
        final_answer=row["final_answer"],
        error=row["error"],
        turns=int(row["turns"]),
        tool_calls_count=int(row["tool_calls_count"]),
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        latency_ms=float(row["latency_ms"]),
        created_at=row["created_at"],
        finished_at=row["finished_at"],
    )


def _row_to_turn(row: Mapping[str, Any] | asyncpg.Record) -> TurnRecord:
    return TurnRecord(
        id=int(row["id"]),
        run_id=row["run_id"],
        turn_index=int(row["turn_index"]),
        assistant_content=row["assistant_content"],
        tool_call_count=int(row["tool_call_count"]),
        finish_reason=row["finish_reason"],
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        latency_ms=float(row["latency_ms"]),
        created_at=row["created_at"],
    )


def _row_to_tool_call(row: Mapping[str, Any] | asyncpg.Record) -> ToolCallRecord:
    return ToolCallRecord(
        id=int(row["id"]),
        run_id=row["run_id"],
        turn_index=int(row["turn_index"]),
        call_id=row["call_id"],
        server=row["server"],
        tool=row["tool"],
        arguments_json=row["arguments_json"],
        result_text=row["result_text"],
        is_error=bool(row["is_error"]),
        denied=bool(row["denied"]),
        latency_ms=float(row["latency_ms"]),
        created_at=row["created_at"],
    )
