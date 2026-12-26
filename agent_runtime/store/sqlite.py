"""SQLite 运行记录存储：runs / turns / tool_calls 三张表（WAL、外键开启）。

只依赖标准库 `sqlite3`；返回普通 dataclass；同步接口（单进程串行 run 可接受）。
"""
from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY,
  trace_id TEXT NOT NULL,
  task TEXT NOT NULL,
  model TEXT,
  status TEXT NOT NULL,
  final_answer TEXT,
  error TEXT,
  turns INTEGER NOT NULL DEFAULT 0,
  tool_calls_count INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  finished_at TEXT
);

CREATE TABLE IF NOT EXISTS turns(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  turn_index INTEGER NOT NULL,
  assistant_content TEXT,
  tool_call_count INTEGER NOT NULL DEFAULT 0,
  finish_reason TEXT,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  turn_index INTEGER NOT NULL,
  call_id TEXT NOT NULL,
  server TEXT NOT NULL,
  tool TEXT NOT NULL,
  arguments_json TEXT NOT NULL,
  result_text TEXT,
  is_error INTEGER NOT NULL DEFAULT 0,
  denied INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_turns_run_id ON turns(run_id);
CREATE INDEX IF NOT EXISTS idx_tool_calls_run_id ON tool_calls(run_id);
CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs(created_at);
"""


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
    """SQLite 运行记录仓库；公开方法会写 DB / 读 DB，不做网络或子进程操作。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            parent = Path(self.db_path).parent
            if str(parent) not in ("", "."):
                parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        """关闭底层连接。"""
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def init_schema(self) -> None:
        """幂等建表与建索引（WAL 已在连接时启用）。"""
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def create_run(
        self,
        run_id: str,
        trace_id: str,
        task: str,
        model: str | None = None,
        status: str = "running",
        created_at: str | None = None,
    ) -> None:
        """写入一条 runs 初始行（默认 status=running）。"""
        self._conn.execute(
            "INSERT INTO runs(run_id, trace_id, task, model, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, trace_id, task, model, status, created_at or utc_now()),
        )
        self._conn.commit()

    def record_turn(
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
        cur = self._conn.execute(
            "INSERT INTO turns(run_id, turn_index, assistant_content, tool_call_count, "
            "finish_reason, input_tokens, output_tokens, latency_ms, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                turn_index,
                assistant_content,
                tool_call_count,
                finish_reason,
                input_tokens,
                output_tokens,
                latency_ms,
                created_at or utc_now(),
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def record_tool_call(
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
        cur = self._conn.execute(
            "INSERT INTO tool_calls(run_id, turn_index, call_id, server, tool, arguments_json, "
            "result_text, is_error, denied, latency_ms, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                turn_index,
                call_id,
                server,
                tool,
                arguments_json,
                result_text,
                int(is_error),
                int(denied),
                latency_ms,
                created_at or utc_now(),
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def finish_run(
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
        cur = self._conn.execute(
            "UPDATE runs SET status=?, final_answer=?, error=?, turns=?, tool_calls_count=?, "
            "input_tokens=?, output_tokens=?, latency_ms=?, finished_at=? WHERE run_id=?",
            (
                status,
                final_answer,
                error,
                turns,
                tool_calls_count,
                input_tokens,
                output_tokens,
                latency_ms,
                finished_at or utc_now(),
                run_id,
            ),
        )
        self._conn.commit()
        if cur.rowcount == 0:
            raise KeyError(run_id)

    def get_run(self, run_id: str) -> RunRecord | None:
        """按 run_id 查询 runs 行，不存在返回 None。"""
        row = self._conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return _row_to_run(row) if row is not None else None

    def get_turns(self, run_id: str) -> list[TurnRecord]:
        """按 turn_index 顺序返回某 run 的所有 turns。"""
        rows = self._conn.execute(
            "SELECT * FROM turns WHERE run_id=? ORDER BY turn_index ASC, id ASC", (run_id,)
        ).fetchall()
        return [_row_to_turn(row) for row in rows]

    def get_tool_calls(self, run_id: str) -> list[ToolCallRecord]:
        """按 turn_index 顺序返回某 run 的所有 tool_calls。"""
        rows = self._conn.execute(
            "SELECT * FROM tool_calls WHERE run_id=? ORDER BY turn_index ASC, id ASC", (run_id,)
        ).fetchall()
        return [_row_to_tool_call(row) for row in rows]

    def get_run_detail(self, run_id: str) -> RunDetail | None:
        """返回 run + turns + tool_calls；run 不存在返回 None。"""
        run = self.get_run(run_id)
        if run is None:
            return None
        return RunDetail(
            run=run, turns=self.get_turns(run_id), tool_calls=self.get_tool_calls(run_id)
        )

    def list_runs(
        self,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
    ) -> tuple[list[RunRecord], int]:
        """按 created_at DESC 列出运行摘要，返回 (records, total)。"""
        if limit < 0 or offset < 0:
            raise ValueError("limit/offset 不能为负数")
        where = "WHERE status=?" if status else ""
        params: tuple[object, ...] = (status,) if status else ()
        total_row = self._conn.execute(
            f"SELECT COUNT(*) AS n FROM runs {where}", params
        ).fetchone()
        total = int(total_row["n"]) if total_row is not None else 0
        rows = self._conn.execute(
            f"SELECT * FROM runs {where} ORDER BY created_at DESC, run_id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return [_row_to_run(row) for row in rows], total


def _row_to_run(row: sqlite3.Row) -> RunRecord:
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


def _row_to_turn(row: sqlite3.Row) -> TurnRecord:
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


def _row_to_tool_call(row: sqlite3.Row) -> ToolCallRecord:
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
