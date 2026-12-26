"""CLI `agent check` 测试：配置/DB 初始化、警告与错误退出码。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_runtime import cli
from agent_runtime.cli import main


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
    assert Path(out["db_path"]).is_file()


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
        f'[server]\ndb_path = "{tmp_path / "a.db"}"\ntrace_dir = "{tmp_path / "traces"}"\n'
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
    assert Path(out["db_path"]).is_file()
