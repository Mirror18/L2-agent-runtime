"""CLI `agent check` 测试：配置/DB 初始化、警告与错误退出码。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_runtime import cli
from agent_runtime.cli import main


from tests.conftest import TEST_DB_URL, TEST_SCHEMA
def test_check_ok_with_gateway_key(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AICODING_GATEWAY_KEY", "test-key")
    rc = main(["check", "--config", str(config_file)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["config"] == str(config_file)
    assert out["port"] == 8200
    assert out["gateway_key_set"] is True
    assert out["errors"] == []
    assert out["warnings"] == []
    assert out["database_url"] == TEST_DB_URL
    assert out["db_schema"] == TEST_SCHEMA


def test_check_missing_key_warns(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AICODING_GATEWAY_KEY", raising=False)
    rc = main(["check", "--config", str(config_file)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["gateway_key_set"] is False
    assert any("AICODING_GATEWAY_KEY" in w for w in out["warnings"])


def test_check_invalid_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[agent]\nunknown_field = 1\n", encoding="utf-8")
    rc = main(["check", "--config", str(bad)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "配置错误" in captured.err
    assert "unknown_field" in captured.err


def test_check_missing_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["check", "--config", str(tmp_path / "nope.toml")])
    assert rc == 1
    assert "配置错误" in capsys.readouterr().err


def test_check_docker_unavailable_for_sandbox_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = tmp_path / "sandbox.toml"
    cfg.write_text(
        f'[server]\ndatabase_url = "{TEST_DB_URL}"\ndb_schema = "{TEST_SCHEMA}"\ntrace_dir = "{tmp_path / "traces"}"\n'
        '[[mcp_servers]]\nname = "calc"\ntransport = "stdio"\ncommand = "python"\n'
        "sandbox = true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AICODING_GATEWAY_KEY", "test-key")
    monkeypatch.setattr(cli, "_docker_available", lambda: False)
    rc = main(["check", "--config", str(cfg)])
    assert rc == 1
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["status"] == "error"
    assert out["docker_ok"] is False
    assert any("docker" in e for e in out["errors"])


def test_check_still_runs_without_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AICODING_GATEWAY_KEY", "test-key")
    rc = main(["check"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["config"] == "(defaults)"
    assert out["database_url"] == TEST_DB_URL
    assert out["db_schema"] == TEST_SCHEMA

def test_run_prints_answer_and_records_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI `agent run` 一条命令跑通（stub 网关 + 真实 stdio MCP）：stderr 进度，stdout 答案。"""
    import sys

    from agent_runtime import cli
    from agent_runtime.runner import RunService
    from tests.stubs.llm import StubLLM, make_response, make_tool_call

    calc_path = str(Path(cli.__file__).resolve().parents[1] / "examples" / "mcp" / "calc_server.py")
    cfg = tmp_path / "run.toml"
    cfg.write_text(
        f'[server]\ndatabase_url = "{TEST_DB_URL}"\ndb_schema = "{TEST_SCHEMA}"\ntrace_dir = "{tmp_path / "traces"}"\n'
        "[agent]\nuse_stream = false\n"
        "[[mcp_servers]]\n"
        'name = "calc"\ntransport = "stdio"\n'
        f'command = "{sys.executable}"\nargs = ["{calc_path}"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("AICODING_GATEWAY_KEY", "test-key")

    stub = StubLLM(
        [
            make_response(
                tool_calls=[make_tool_call("call_1", "calc__add", '{"a": 12, "b": 7}')],
                finish_reason="tool_calls",
            ),
            make_response(content="12+7=19。", finish_reason="stop"),
        ]
    )
    real_from_config = RunService.from_config

    def fake_from_config(config, **kwargs):
        return real_from_config(config, llm=stub, **kwargs)

    monkeypatch.setattr(
        RunService,
        "from_config",
        classmethod(lambda cls, config, **kw: fake_from_config(config, **kw)),
    )

    rc = cli.main(["run", "算 12+7", "--config", str(cfg)])
    captured = capsys.readouterr()
    assert rc == 0
    assert "12+7=19。" in captured.out
    assert "tool calc.add" in captured.err
    assert "status=ok" in captured.err

    # --json 输出完整结果 JSON
    stub2 = StubLLM([make_response(content="直接回答", finish_reason="stop")])
    monkeypatch.setattr(
        RunService,
        "from_config",
        classmethod(lambda cls, config, **kw: real_from_config(config, llm=stub2, **kw)),
    )
    rc_json = cli.main(["run", "直接回答就行", "--config", str(cfg), "--json"])
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert rc_json == 0
    assert payload["status"] == "ok"
    assert payload["final_answer"] == "直接回答"
    assert payload["usage"]["total_tokens"] > 0


def test_run_exit_code_mapping() -> None:
    from agent_runtime.cli import _exit_code_for_status

    assert _exit_code_for_status("ok") == 0
    assert _exit_code_for_status("error") == 1
    assert _exit_code_for_status("max_turns") == 2


def test_run_missing_config_returns_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["run", "任务", "--config", str(tmp_path / "nope.toml")])
    assert rc == 1
    assert "配置错误" in capsys.readouterr().err


def test_serve_invokes_uvicorn(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI `agent serve` 调用 uvicorn.run 启动服务。"""
    import uvicorn

    recorded: dict[str, Any] = {}

    def mock_run(app: Any, **kwargs: Any) -> None:
        recorded["app"] = app
        recorded.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", mock_run)
    rc = main(["serve", "--config", str(config_file), "--host", "0.0.0.0", "--port", "8205"])
    assert rc == 0
    assert recorded.get("host") == "0.0.0.0"
    assert recorded.get("port") == 8205
    assert recorded.get("app") is not None
    assert "8205" in capsys.readouterr().err


def test_runs_list_empty(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """空数据库下 `agent runs list` 提示未找到记录。"""
    rc = main(["runs", "list", "--config", str(config_file)])
    assert rc == 0
    assert "未找到运行记录" in capsys.readouterr().err


def test_runs_list_and_show_detail(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`agent runs list` 与 `agent runs show` 文本与 --json 格式。"""
    import asyncio

    from agent_runtime.store.postgres import Store

    run_id = "run_cli_test_12345"

    async def _seed() -> None:
        store = Store(TEST_DB_URL, schema=TEST_SCHEMA)
        try:
            await store.create_run(run_id, "tr_cli_test", "测试 CLI 运行记录", model="qwen3-0.6b")
            await store.record_turn(
                run_id,
                turn_index=1,
                assistant_content="思考中",
                tool_call_count=1,
                finish_reason="tool_calls",
                input_tokens=20,
                output_tokens=10,
                latency_ms=150.0,
            )
            await store.record_tool_call(
                run_id,
                turn_index=1,
                call_id="call_001",
                server="calc",
                tool="add",
                arguments_json='{"a": 1, "b": 2}',
                result_text="3",
                latency_ms=12.0,
            )
            await store.finish_run(
                run_id,
                status="ok",
                final_answer="结果为 3",
                turns=1,
                tool_calls_count=1,
                input_tokens=20,
                output_tokens=10,
                latency_ms=200.0,
            )
        finally:
            await store.close()

    asyncio.run(_seed())

    # 1. runs list
    rc_list = main(["runs", "list", "--config", str(config_file)])
    assert rc_list == 0
    out_list = capsys.readouterr().out
    assert "RUN_ID" in out_list
    assert run_id in out_list
    assert "ok" in out_list

    # 2. runs show (文本格式)
    rc_show = main(["runs", "show", run_id, "--config", str(config_file)])
    assert rc_show == 0
    out_show = capsys.readouterr().out
    assert f"Run ID:      {run_id}" in out_show
    assert "Final Answer:\n结果为 3" in out_show
    assert "calc.add" in out_show
    assert "call_001" in out_show

    # 3. runs show (--json 格式)
    rc_show_json = main(["runs", "show", run_id, "--config", str(config_file), "--json"])
    assert rc_show_json == 0
    out_json = capsys.readouterr().out
    data = json.loads(out_json)
    assert data["run_id"] == run_id
    assert data["final_answer"] == "结果为 3"
    assert len(data["turns_detail"]) == 1
    assert len(data["tool_calls"]) == 1
    assert data["tool_calls"][0]["arguments"] == {"a": 1, "b": 2}


def test_runs_show_not_found(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`agent runs show` 查询不存在记录报错退出非 0。"""
    rc = main(["runs", "show", "run_not_exist_abc", "--config", str(config_file)])
    assert rc == 1
    assert "不存在" in capsys.readouterr().err
