"""pytest 公共 fixture：临时 SQLite、临时 Trace 目录、示例配置工厂。"""
from __future__ import annotations

from pathlib import Path

import pytest

from agent_runtime.store.sqlite import Store
from agent_runtime.trace import TraceWriter

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def store(tmp_path: Path) -> Store:
    """在 tmp_path 上创建并初始化一个临时 SQLite Store。"""
    s = Store(tmp_path / "agent.db")
    s.init_schema()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture
def trace_writer(tmp_path: Path) -> TraceWriter:
    """临时 Trace 目录的 TraceWriter。"""
    return TraceWriter(tmp_path / "traces")


@pytest.fixture
def config_text() -> str:
    """返回一份最小可加载的 TOML 配置模板（含 {db_path}/{trace_dir} 占位符）。"""
    return """
[server]
host = "127.0.0.1"
port = 8200
db_path = "{db_path}"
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


@pytest.fixture
def config_file(tmp_path: Path, config_text: str) -> Path:
    """把最小配置写入 tmp_path/agent.toml 并返回路径。"""
    path = tmp_path / "agent.toml"
    path.write_text(
        config_text.format(
            db_path=str(tmp_path / "agent.db").replace("\\", "/"),
            trace_dir=str(tmp_path / "traces").replace("\\", "/"),
        ),
        encoding="utf-8",
    )
    return path
