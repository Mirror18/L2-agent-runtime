"""pytest 公共 fixture：共享 PostgreSQL 测试 schema（l2_test）与临时 Trace 目录。"""
from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

from agent_runtime.store.postgres import Store
from agent_runtime.trace import TraceWriter

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_DB_URL = os.environ.get(
    "AICODING_TEST_POSTGRES_URL", "postgresql://aicoding:aicoding@127.0.0.1:55432/aicoding"
)
TEST_SCHEMA = "l2_test"
MIGRATION = REPO_ROOT / "migrations" / "V1__init_schema.sql"

os.environ.setdefault("AICODING_L2_DATABASE_URL", TEST_DB_URL)
os.environ.setdefault("AICODING_L2_DB_SCHEMA", TEST_SCHEMA)


async def _ensure_schema() -> None:
    dsn = TEST_DB_URL.replace("postgres://", "postgresql://", 1)
    conn = await asyncpg.connect(dsn=dsn, server_settings={"search_path": f"{TEST_SCHEMA},public"})
    try:
        await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{TEST_SCHEMA}"')
        await conn.execute(f'DROP TABLE IF EXISTS "{TEST_SCHEMA}".tool_calls, '
                           f'"{TEST_SCHEMA}".turns, "{TEST_SCHEMA}".runs CASCADE')
        sql = MIGRATION.read_text(encoding="utf-8").replace("l2.", f"{TEST_SCHEMA}.")
        for statement in sql.split(";"):
            stmt = statement.strip()
            if stmt:
                await conn.execute(stmt)
    finally:
        await conn.close()


async def _truncate() -> None:
    dsn = TEST_DB_URL.replace("postgres://", "postgresql://", 1)
    conn = await asyncpg.connect(dsn=dsn, server_settings={"search_path": f"{TEST_SCHEMA},public"})
    try:
        await conn.execute(
            f'TRUNCATE TABLE "{TEST_SCHEMA}".tool_calls, "{TEST_SCHEMA}".turns, '
            f'"{TEST_SCHEMA}".runs RESTART IDENTITY CASCADE'
        )
    finally:
        await conn.close()


async def _drop_schema() -> None:
    dsn = TEST_DB_URL.replace("postgres://", "postgresql://", 1)
    conn = await asyncpg.connect(dsn=dsn)
    try:
        await conn.execute(f'DROP SCHEMA IF EXISTS "{TEST_SCHEMA}" CASCADE')
    finally:
        await conn.close()


@pytest.fixture(scope="session", autouse=True)
def _schema_ready() -> None:
    asyncio.run(_ensure_schema())
    yield
    asyncio.run(_drop_schema())


@pytest.fixture(autouse=True)
def clean_db(_schema_ready) -> Iterator[None]:
    asyncio.run(_truncate())
    yield
    asyncio.run(_truncate())


@pytest_asyncio.fixture()
async def store():
    """指向测试 schema 的异步 Store。"""
    s = Store(TEST_DB_URL, schema=TEST_SCHEMA)
    await s.connect()
    try:
        yield s
    finally:
        await s.close()


@pytest.fixture()
def trace_writer(tmp_path: Path) -> TraceWriter:
    """临时 Trace 目录的 TraceWriter。"""
    return TraceWriter(tmp_path / "traces")


@pytest.fixture()
def config_text() -> str:
    """返回一份最小可加载的 TOML 配置模板。"""
    return """
[server]
host = "127.0.0.1"
port = 8200
database_url = "{database_url}"
db_schema = "{db_schema}"
trace_dir = "{trace_dir}"

[agent]
model = "qwen3-0.6b"
tool_protocol = "native"

[gateway]
base_url = "http://127.0.0.1:8100/v1"
api_key_env = "AICODING_GATEWAY_KEY"

[[mcp_servers]]
name = "calc"
transport = "stdio"
enabled = false
command = "python"
args = ["examples/mcp/calc_server.py"]
"""


@pytest.fixture()
def config_file(tmp_path: Path, config_text: str) -> Path:
    """把最小配置写入 tmp_path/agent.toml 并返回路径。"""
    path = tmp_path / "agent.toml"
    path.write_text(
        config_text.format(
            database_url=TEST_DB_URL,
            db_schema=TEST_SCHEMA,
            trace_dir=str(tmp_path / "traces").replace("\\", "/"),
        ),
        encoding="utf-8",
    )
    return path
