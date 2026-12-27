"""真实 stdio MCP 客户端（test_runner_server.py）单元测试：受控测试执行。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent_runtime.config import MCPServerConfig
from agent_runtime.mcp.client import MCPServerConnection
from agent_runtime.mcp.tools import normalize_tool_result


@pytest.fixture
def runner_config() -> MCPServerConfig:
    server_path = str(Path(__file__).parent.parent.parent / "examples" / "mcp" / "test_runner_server.py")
    return MCPServerConfig(
        name="test_runner", transport="stdio", command=sys.executable, args=[server_path]
    )


def _write_project(root: Path, *, fixed: bool) -> Path:
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    result = "+" if fixed else "-"
    (root / "app" / "ops.py").write_text(
        f"def calc(a, b):\n    return a {result} b\n", encoding="utf-8"
    )
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "test_ops.py").write_text(
        "from app.ops import calc\n\n\ndef test_calc():\n    assert calc(3, 2) == 5\n",
        encoding="utf-8",
    )
    return root


@pytest.mark.asyncio
async def test_test_runner_server_lists_tool(runner_config: MCPServerConfig) -> None:
    conn = MCPServerConnection(runner_config)
    try:
        await conn.connect(timeout_s=5.0)
        tools = await conn.list_tools(timeout_s=5.0)
        assert [t.name for t in tools] == ["run_tests"]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_test_runner_server_runs_pytest_and_reports_status(
    runner_config: MCPServerConfig, tmp_path: Path
) -> None:
    project = _write_project(tmp_path / "proj", fixed=False)
    conn = MCPServerConnection(runner_config)
    try:
        await conn.connect(timeout_s=5.0)
        res = await conn.call_tool("run_tests", {"workdir": str(project)})
        text, is_err = normalize_tool_result(res)
        assert is_err is False
        data = json.loads(text)
        assert data["status"] == "failed"
        assert data["exit_code"] != 0
        assert "test_calc" in data["output"] or "FAILED" in data["output"]

        # 修复后通过
        _write_project(tmp_path / "proj", fixed=True)
        res2 = await conn.call_tool("run_tests", {"workdir": str(project)})
        text2, is_err2 = normalize_tool_result(res2)
        assert is_err2 is False
        data2 = json.loads(text2)
        assert data2["status"] == "passed"
        assert data2["exit_code"] == 0
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_test_runner_server_rejects_disallowed_commands(
    runner_config: MCPServerConfig, tmp_path: Path
) -> None:
    conn = MCPServerConnection(runner_config)
    try:
        await conn.connect(timeout_s=5.0)
        for command in ("rm -rf /", "python -c import os", "pytest ../escape"):
            res = await conn.call_tool(
                "run_tests", {"workdir": str(tmp_path), "command": command}
            )
            text, is_err = normalize_tool_result(res)
            assert is_err is False
            data = json.loads(text)
            assert data["status"] == "failed", (command, data)
            assert "不允许" in data["output"] or "非法" in data["output"]

        missing = await conn.call_tool("run_tests", {"workdir": str(tmp_path / "nope")})
        text_m, _ = normalize_tool_result(missing)
        assert json.loads(text_m)["status"] == "skipped"
    finally:
        await conn.close()
