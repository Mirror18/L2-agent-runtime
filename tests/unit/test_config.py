"""配置加载/校验测试（TOML + 环境变量覆盖 + extra=forbid）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from agent_runtime.config import AppConfig, ConfigError

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_CONFIG = REPO_ROOT / "docs" / "config.example.toml"


def test_load_example_config() -> None:
    cfg = AppConfig.load(EXAMPLE_CONFIG, env={})
    assert cfg.source_path == str(EXAMPLE_CONFIG)
    assert cfg.server.host == "127.0.0.1"
    assert cfg.server.port == 8200
    assert cfg.agent.tool_protocol == "native"
    assert cfg.agent.context_window_tokens == 12288
    assert cfg.agent.compact_threshold_ratio == 0.8
    assert cfg.gateway.base_url == "http://127.0.0.1:8100/v1"
    assert cfg.gateway.api_key_env == "AICODING_GATEWAY_KEY"
    assert cfg.policy.default_allow == ["*"]
    assert cfg.policy.default_deny == []
    assert cfg.sandbox.image == "python:3.12-slim"
    names = [s.name for s in cfg.mcp_servers]
    assert names == ["calc", "calc-sandboxed", "test_runner", "remote-tools"]
    assert cfg.mcp_servers[0].transport == "stdio"
    assert cfg.mcp_servers[3].transport == "http"
    assert cfg.mcp_servers[3].url == "http://127.0.0.1:9100/mcp"
    assert cfg.mcp_servers[1].mounts == ["examples/mcp/calc_server.py:/opt/mcp/calc_server.py:ro"]
    assert cfg.mcp_servers[2].sandbox is False
    assert cfg.mcp_servers[2].enabled is True


def test_defaults_when_no_config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = AppConfig.load(env={})
    assert cfg.source_path is None
    assert cfg.server.port == 8200
    assert cfg.agent.model == "qwen3-0.6b"
    assert cfg.gateway.base_url == "http://127.0.0.1:8100/v1"
    assert cfg.mcp_servers == []


def test_env_overrides(tmp_path: Path) -> None:
    cfg_path = tmp_path / "cfg.toml"
    cfg_path.write_text(
        '[server]\ntrace_dir = "./orig"\n[gateway]\nbase_url = "http://127.0.0.1:9999/v1"\n',
        encoding="utf-8",
    )
    cfg = AppConfig.load(
        cfg_path,
        env={
            "AICODING_TRACE_DIR": "/tmp/override-traces",
            "AICODING_GATEWAY_URL": "http://127.0.0.1:8100/v1",
        },
    )
    assert cfg.server.trace_dir == "/tmp/override-traces"
    assert cfg.gateway.base_url == "http://127.0.0.1:8100/v1"


def test_env_config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "from-env.toml"
    cfg_path.write_text("[agent]\nmodel = \"custom-model\"\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    cfg = AppConfig.load(env={"AICODING_AGENT_CONFIG": str(cfg_path)})
    assert cfg.source_path == str(cfg_path)
    assert cfg.agent.model == "custom-model"


def test_default_agent_toml_in_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "agent.toml").write_text('[agent]\nmodel = "cwd-model"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    cfg = AppConfig.load(env={})
    assert cfg.source_path == "agent.toml"
    assert cfg.agent.model == "cwd-model"


def test_missing_explicit_config_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="不存在"):
        AppConfig.load(tmp_path / "missing.toml", env={})


def test_missing_env_config_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="AICODING_AGENT_CONFIG"):
        AppConfig.load(env={"AICODING_AGENT_CONFIG": str(tmp_path / "missing.toml")})


def test_toml_syntax_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[server\nport = ", encoding="utf-8")
    with pytest.raises(ConfigError, match="解析 TOML 失败"):
        AppConfig.load(bad, env={})


def test_unknown_field_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "unknown.toml"
    bad.write_text("[agent]\nunknown_key = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown_key"):
        AppConfig.load(bad, env={})


def test_invalid_port_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "port.toml"
    bad.write_text("[server]\nport = 70000\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="port"):
        AppConfig.load(bad, env={})


def test_invalid_compact_threshold_ratio(tmp_path: Path) -> None:
    bad = tmp_path / "ratio.toml"
    bad.write_text("[agent]\ncompact_threshold_ratio = 1.5\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="compact_threshold_ratio"):
        AppConfig.load(bad, env={})


def test_invalid_tool_protocol(tmp_path: Path) -> None:
    bad = tmp_path / "proto.toml"
    bad.write_text('[agent]\ntool_protocol = "xml"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="tool_protocol"):
        AppConfig.load(bad, env={})


def test_http_transport_with_sandbox_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "http-sandbox.toml"
    bad.write_text(
        '[[mcp_servers]]\nname = "remote"\ntransport = "http"\nurl = "http://127.0.0.1:9000/mcp"\n'
        "sandbox = true\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="transport=http"):
        AppConfig.load(bad, env={})


def test_http_transport_requires_url(tmp_path: Path) -> None:
    bad = tmp_path / "http-nourl.toml"
    bad.write_text('[[mcp_servers]]\nname = "remote"\ntransport = "http"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="url"):
        AppConfig.load(bad, env={})


def test_stdio_requires_command(tmp_path: Path) -> None:
    bad = tmp_path / "stdio-cmd.toml"
    bad.write_text('[[mcp_servers]]\nname = "calc"\ntransport = "stdio"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="command"):
        AppConfig.load(bad, env={})


def test_mounts_require_explicit_ro(tmp_path: Path) -> None:
    bad = tmp_path / "mount.toml"
    bad.write_text(
        '[[mcp_servers]]\nname = "calc"\ntransport = "stdio"\ncommand = "python"\n'
        'sandbox = true\nmounts = ["a.py:/opt/a.py"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=":ro"):
        AppConfig.load(bad, env={})


def test_mounts_reject_rw(tmp_path: Path) -> None:
    bad = tmp_path / "mount-rw.toml"
    bad.write_text(
        '[[mcp_servers]]\nname = "calc"\ntransport = "stdio"\ncommand = "python"\n'
        'sandbox = true\nmounts = ["a.py:/opt/a.py:rw"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="rw"):
        AppConfig.load(bad, env={})


def test_mounts_accept_ro_and_sandbox_overrides(tmp_path: Path) -> None:
    good = tmp_path / "sandbox.toml"
    good.write_text(
        '[[mcp_servers]]\nname = "calc"\ntransport = "stdio"\ncommand = "python"\n'
        'sandbox = true\nmounts = ["a.py:/opt/a.py:ro"]\nmemory = "128m"\ncpus = 0.25\n'
        "pids_limit = 32\nnetwork = false\n",
        encoding="utf-8",
    )
    cfg = AppConfig.load(good, env={})
    server = cfg.mcp_servers[0]
    assert server.sandbox is True
    assert server.memory == "128m"
    assert server.cpus == 0.25
    assert server.pids_limit == 32
    assert server.network is False


def test_duplicate_server_names_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "dup.toml"
    bad.write_text(
        '[[mcp_servers]]\nname = "calc"\ncommand = "python"\n'
        '[[mcp_servers]]\nname = "calc"\ncommand = "python"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="重复"):
        AppConfig.load(bad, env={})


def test_invalid_server_name_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "name.toml"
    bad.write_text('[[mcp_servers]]\nname = "bad.name"\ncommand = "python"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="名称非法"):
        AppConfig.load(bad, env={})


def test_invalid_policy_rule_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "policy.toml"
    bad.write_text('[policy]\ndefault_deny = ["nodot"]\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="权限规则"):
        AppConfig.load(bad, env={})


def test_gateway_api_key_lookup() -> None:
    cfg = AppConfig()
    assert cfg.gateway_api_key({"AICODING_GATEWAY_KEY": "secret"}) == "secret"
    assert cfg.gateway_api_key({}) is None


def test_dotenv_file_provides_local_fallback() -> None:
    """层根目录 .env 存在并包含数据库/网关/Trace 默认兜底配置。"""
    from agent_runtime.config import _dotenv_values

    env_file = Path(__file__).resolve().parents[2] / ".env"
    assert env_file.is_file()
    values = _dotenv_values()
    assert values["AICODING_L2_DATABASE_URL"].startswith(("postgresql://", "postgres://"))
    assert values["AICODING_L2_DB_SCHEMA"] == "l2"
    assert values["AICODING_GATEWAY_URL"].startswith("http://")
