"""Docker 沙箱测试：argv 构造/挂载校验/清理（纯逻辑）+ 真实 Docker 隔离验证。

真实 Docker 用例在 daemon 或 `python:3.12-slim` 镜像不可用时自动 skip。
覆盖 BOUNDARY 的沙箱验收：无外网（`--network none`）、内存/CPU/超时超限被限制并终止、
无残留容器、`agent check` 检测 docker 可用性。
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_runtime import cli
from agent_runtime.config import MCPServerConfig, SandboxConfig
from agent_runtime.mcp import sandbox as sandbox_mod
from agent_runtime.mcp.client import MCPServerConnection
from agent_runtime.mcp.manager import MCPManager
from agent_runtime.mcp.sandbox import (
    CONTAINER_PREFIX,
    SandboxSpec,
    build_docker_run_args,
    cleanup_container,
    list_sandbox_containers,
    new_container_name,
    resolve_mounts,
    validate_mounts,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CALC_SERVER = REPO_ROOT / "examples" / "mcp" / "calc_server.py"
PROBE_SERVER = REPO_ROOT / "examples" / "mcp" / "sandbox_probe_server.py"
SANDBOX_IMAGE = "python:3.12-slim"


from tests.conftest import TEST_DB_URL, TEST_SCHEMA
def _docker_ready() -> bool:
    if not sandbox_mod.docker_available():
        return False
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", SANDBOX_IMAGE],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


DOCKER_READY = _docker_ready()
requires_docker = pytest.mark.skipif(
    not DOCKER_READY,
    reason=f"需要可用的 docker daemon 与本地镜像 {SANDBOX_IMAGE}",
)


def _sandbox_server(
    name: str,
    script: Path,
    container_path: str,
    **overrides: object,
) -> MCPServerConfig:
    data: dict[str, object] = {
        "name": name,
        "transport": "stdio",
        "enabled": True,
        "command": "python",
        "args": [container_path],
        "sandbox": True,
        "mounts": [f"{script}:{container_path}:ro"],
    }
    data.update(overrides)
    return MCPServerConfig.model_validate(data)


def _docker_inspect(container: str) -> dict[str, object]:
    proc = subprocess.run(
        ["docker", "inspect", container],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert isinstance(payload, list) and payload
    return payload[0]


# ---------------------------------------------------------------------------
# 纯逻辑：argv 构造、挂载校验、容器名与清理
# ---------------------------------------------------------------------------


def test_build_docker_run_args_defaults_are_restrictive(tmp_path: Path) -> None:
    script = tmp_path / "srv.py"
    script.write_text("# stub", encoding="utf-8")
    name = new_container_name("calc")
    argv = build_docker_run_args(
        name=name,
        image="python:3.12-slim",
        cmd="python",
        args=["/opt/mcp/srv.py"],
        spec=SandboxSpec(),
        mounts=[f"{script}:/opt/mcp/srv.py:ro"],
        env={"FOO": "bar"},
        base_dir=tmp_path,
    )
    assert argv[:3] == ["run", "-i", "--rm"]
    assert argv[argv.index("--name") + 1] == name
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--memory") + 1] == "256m"
    assert argv[argv.index("--memory-swap") + 1] == "256m"
    assert argv[argv.index("--cpus") + 1] == "0.5"
    assert argv[argv.index("--pids-limit") + 1] == "64"
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert argv[argv.index("--security-opt") + 1] == "no-new-privileges"
    assert argv[argv.index("--user") + 1] == "65534:65534"
    assert "--read-only" in argv
    assert argv[argv.index("--tmpfs") + 1] == "/tmp:rw,size=64m,noexec,nosuid"
    mount_arg = argv[argv.index("--mount") + 1]
    assert mount_arg == f"type=bind,src={script.resolve()},dst=/opt/mcp/srv.py,readonly"
    assert argv[argv.index("-e") + 1] == "FOO=bar"
    # 镜像、命令与参数在最后
    assert argv[-3:] == ["python:3.12-slim", "python", "/opt/mcp/srv.py"]
    # 没有端口映射、没有 rw 挂载、没有特权
    assert "-p" not in argv and "--privileged" not in argv
    assert not any("rw" == opt for opt in argv)


def test_build_docker_run_args_network_override_and_read_only_off(tmp_path: Path) -> None:
    spec = SandboxSpec(network=True, read_only=False, memory="128m", cpus=0.25, pids_limit=32)
    argv = build_docker_run_args("n", "img", "cmd", [], spec, base_dir=tmp_path)
    assert argv[argv.index("--network") + 1] == "bridge"
    assert "--read-only" not in argv
    assert argv[argv.index("--memory") + 1] == "128m"
    assert argv[argv.index("--cpus") + 1] == "0.25"
    assert argv[argv.index("--pids-limit") + 1] == "32"


def test_sandbox_spec_merges_server_overrides() -> None:
    base = SandboxConfig(memory="256m", cpus=0.5, pids_limit=64, network=False, read_only=True)
    server = MCPServerConfig(
        name="calc",
        transport="stdio",
        command="python",
        sandbox=True,
        memory="128m",
        cpus=0.25,
        pids_limit=32,
        network=True,
        read_only=False,
        user="1000:1000",
        startup_timeout_s=5.0,
    )
    spec = SandboxSpec.from_configs(base, server)
    assert spec.memory == "128m"
    assert spec.cpus == 0.25
    assert spec.pids_limit == 32
    assert spec.network is True
    assert spec.read_only is False
    assert spec.user == "1000:1000"
    assert spec.startup_timeout_s == 5.0
    # 未覆盖的字段沿用全局默认
    spec2 = SandboxSpec.from_configs(base, MCPServerConfig(name="x", command="python", sandbox=True))
    assert spec2.memory == "256m" and spec2.image == "python:3.12-slim"
    assert spec2.network is False and spec2.startup_timeout_s == 60.0


def test_resolve_mounts_relative_to_base_dir(tmp_path: Path) -> None:
    host = tmp_path / "sub" / "srv.py"
    host.parent.mkdir()
    host.write_text("# stub", encoding="utf-8")
    resolved = resolve_mounts(["sub/srv.py:/opt/srv.py:ro"], tmp_path)
    assert resolved == [(str(host.resolve()), "/opt/srv.py")]
    assert validate_mounts(["sub/srv.py:/opt/srv.py:ro"], tmp_path) == [
        f"{host.resolve()}:/opt/srv.py:ro"
    ]


@pytest.mark.parametrize(
    "mount, message",
    [
        ("a.py:/opt/a.py", "host_path:container_path:ro"),
        ("a.py:/opt/a.py:rw", "rw"),
        (":/opt/a.py:ro", "路径不能为空"),
        ("a.py:opt/a.py:ro", "绝对路径"),
    ],
)
def test_resolve_mounts_rejects_invalid(tmp_path: Path, mount: str, message: str) -> None:
    (tmp_path / "a.py").write_text("#", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        resolve_mounts([mount], tmp_path)


def test_resolve_mounts_rejects_missing_host_path(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="不存在"):
        resolve_mounts(["missing.py:/opt/a.py:ro"], tmp_path)


def test_new_container_name_has_prefix_and_sanitizes() -> None:
    name = new_container_name("calc.sandbox")
    assert name.startswith(f"{CONTAINER_PREFIX}calc_sandbox-")
    assert len(name.rsplit("-", 1)[-1]) == 8
    assert new_container_name("calc") != new_container_name("calc")


@pytest.mark.asyncio
async def test_cleanup_container_rejects_foreign_prefix() -> None:
    with pytest.raises(ValueError, match="前缀"):
        await cleanup_container("postgres-main")


@pytest.mark.asyncio
async def test_cleanup_container_missing_returns_true() -> None:
    # 不存在的容器（docker 可用时返回 True；docker 不可用时清理失败返回 False）
    name = new_container_name("does-not-exist")
    result = await cleanup_container(name)
    if DOCKER_READY:
        assert result is True
    else:
        assert result is False


# ---------------------------------------------------------------------------
# 真实 Docker：参数生效 + 工具发现/调用 + 隔离边界 + 清理
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@requires_docker
async def test_sandbox_calc_list_tools_and_call_tools() -> None:
    cfg = _sandbox_server("calc-sb", CALC_SERVER, "/opt/mcp/calc_server.py")
    manager = MCPManager([cfg], sandbox_cfg=SandboxConfig(), base_dir=REPO_ROOT)
    try:
        await manager.ensure_started()
        assert manager.unavailable_servers == []
        names = [t["function"]["name"] for t in manager.get_tools()]
        assert "calc-sb__add" in names
        assert "calc-sb__multiply" in names
        assert "calc-sb__echo" in names

        conn = manager.get_connection("calc-sb")
        assert conn is not None
        container = conn.container_name
        assert container is not None and container.startswith(CONTAINER_PREFIX)

        text, is_err = await manager.call_tool("calc-sb", "add", {"a": 12, "b": 7})
        assert (text, is_err) == ("19", False)
        text, is_err = await manager.call_tool("calc-sb", "multiply", {"a": 12, "b": 7})
        assert (text, is_err) == ("84", False)

        # 运行中的容器实际生效的隔离参数（docker inspect 取证）
        inspect = _docker_inspect(container)
        host_config = inspect["HostConfig"]
        assert host_config["NetworkMode"] == "none"
        assert host_config["Memory"] == 256 * 1024 * 1024
        assert host_config["MemorySwap"] == 256 * 1024 * 1024
        assert host_config["NanoCpus"] == 500_000_000
        assert host_config["PidsLimit"] == 64
        assert host_config["ReadonlyRootfs"] is True
        assert host_config["CapDrop"] == ["ALL"]
        assert any("no-new-privileges" in opt for opt in host_config["SecurityOpt"])
        assert inspect["Config"]["User"] == "65534:65534"
        assert not host_config.get("PortBindings")
        tmpfs = host_config["Tmpfs"]
        assert tmpfs["/tmp"] == "rw,size=64m,noexec,nosuid"
    finally:
        await manager.aclose()

    assert container not in list_sandbox_containers()


@pytest.mark.asyncio
@requires_docker
async def test_sandbox_container_has_no_network() -> None:
    cfg = _sandbox_server("probe-net", PROBE_SERVER, "/opt/mcp/sandbox_probe_server.py")
    manager = MCPManager([cfg], sandbox_cfg=SandboxConfig(), base_dir=REPO_ROOT)
    try:
        await manager.ensure_started()
        text, is_err = await manager.call_tool(
            "probe-net", "net_probe", {"host": "1.1.1.1", "port": 80, "timeout": 2}
        )
        assert is_err is True
        assert "OSError" in text
        assert "Network is unreachable" in text or "Network unreachable" in text
    finally:
        await manager.aclose()

    assert list_sandbox_containers() == []


@pytest.mark.asyncio
@requires_docker
async def test_sandbox_env_not_leaked_and_uid_readonly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 宿主环境变量不应进入容器；仅配置里显式声明的 env 注入
    monkeypatch.setenv("AICODING_GATEWAY_KEY", "host-secret-should-not-leak")
    cfg = _sandbox_server(
        "probe-env",
        PROBE_SERVER,
        "/opt/mcp/sandbox_probe_server.py",
        env={"EXPLICIT_FLAG": "1"},
    )
    manager = MCPManager([cfg], sandbox_cfg=SandboxConfig(), base_dir=REPO_ROOT)
    try:
        await manager.ensure_started()
        text, is_err = await manager.call_tool("probe-env", "env_dump", {})
        assert is_err is False
        env = json.loads(text)
        assert env.get("EXPLICIT_FLAG") == "1"
        assert "AICODING_GATEWAY_KEY" not in env
        assert "host-secret-should-not-leak" not in text

        fs_text, fs_err = await manager.call_tool("probe-env", "fs_probe", {})
        assert fs_err is False
        probe = json.loads(fs_text)
        assert probe["uid"] == 65534 and probe["gid"] == 65534
        assert probe["tmp_write"] == "ok"
        assert "Read-only file system" in probe["root_write"]
    finally:
        await manager.aclose()

    assert list_sandbox_containers() == []


@pytest.mark.asyncio
@requires_docker
async def test_sandbox_memory_limit_kills_container() -> None:
    cfg = _sandbox_server(
        "probe-mem",
        PROBE_SERVER,
        "/opt/mcp/sandbox_probe_server.py",
        memory="128m",
    )
    manager = MCPManager(
        [cfg],
        sandbox_cfg=SandboxConfig(),
        base_dir=REPO_ROOT,
        tool_timeout_s=20.0,
    )
    try:
        await manager.ensure_started()
        conn = manager.get_connection("probe-mem")
        assert conn is not None and conn.container_name is not None
        container = conn.container_name

        text, is_err = await manager.call_tool("probe-mem", "memory_bomb", {"mb": 512})
        assert is_err is True
        assert "[tool error]" in text
        # 容器因 OOM 被杀：连接失效且容器被清理，无残留
        assert "probe-mem" in manager._invalidated
        assert container not in list_sandbox_containers()
    finally:
        await manager.aclose()

    assert list_sandbox_containers() == []


@pytest.mark.asyncio
@requires_docker
async def test_sandbox_tool_timeout_kills_container_and_reconnects() -> None:
    cfg = _sandbox_server("probe-timeout", PROBE_SERVER, "/opt/mcp/sandbox_probe_server.py")
    manager = MCPManager(
        [cfg],
        sandbox_cfg=SandboxConfig(),
        base_dir=REPO_ROOT,
        tool_timeout_s=2.0,
    )
    try:
        await manager.ensure_started()
        conn = manager.get_connection("probe-timeout")
        assert conn is not None and conn.container_name is not None
        container = conn.container_name

        started = time.perf_counter()
        text, is_err = await manager.call_tool("probe-timeout", "sleep", {"seconds": 30})
        elapsed = time.perf_counter() - started
        assert is_err is True
        assert "timed out" in text
        assert elapsed < 20.0  # 不应等满 30s 的 sleep
        assert "probe-timeout" in manager._invalidated
        assert container not in list_sandbox_containers()

        # 下次 ensure_started 重新连接，工具仍可用
        await manager.ensure_started()
        assert "probe-timeout" not in manager._invalidated
        assert manager.unavailable_servers == []
        new_conn = manager.get_connection("probe-timeout")
        assert new_conn is not None and new_conn.is_connected
        assert new_conn.container_name != container
        text2, is_err2 = await manager.call_tool("probe-timeout", "net_probe", {"timeout": 1})
        assert is_err2 is True and "OSError" in text2
    finally:
        await manager.aclose()

    assert list_sandbox_containers() == []


@pytest.mark.asyncio
@requires_docker
async def test_sandbox_startup_timeout_cleans_container(tmp_path: Path) -> None:
    """镜像启动即失败/握手超时：连接失败抛 MCPConnectError 且不留残留容器。"""
    # 用 sleep 作为"server"：握手永远不会完成，startup_timeout_s 很小时超时
    cfg = MCPServerConfig(
        name="probe-stuck",
        transport="stdio",
        command="sleep",
        args=["30"],
        sandbox=True,
        startup_timeout_s=2.0,
    )
    conn = MCPServerConnection(cfg, sandbox_cfg=SandboxConfig(), base_dir=REPO_ROOT)
    try:
        with pytest.raises(Exception) as exc_info:
            await conn.connect(timeout_s=2.0)
        assert "超时" in str(exc_info.value) or "失败" in str(exc_info.value)
        assert conn.is_connected is False
        assert conn.container_name is None
    finally:
        await conn.close()

    assert list_sandbox_containers() == []


@pytest.mark.asyncio
@requires_docker
async def test_sandbox_cpu_limit_and_startup_timeout(tmp_path: Path) -> None:
    """CPU 配额写入 HostConfig，且永不握手的 server 在 startup_timeout_s 后被终止并清理。"""
    cfg = MCPServerConfig(
        name="cpu-stuck",
        transport="stdio",
        command="python",
        args=["-c", "while True: pass"],
        sandbox=True,
        cpus=0.25,
        startup_timeout_s=2.0,
    )
    manager = MCPManager(
        [cfg],
        sandbox_cfg=SandboxConfig(),
        base_dir=REPO_ROOT,
        connect_timeout_s=2.0,
    )
    started = time.perf_counter()
    try:
        await manager.ensure_started()
        elapsed = time.perf_counter() - started
        assert manager.unavailable_servers == ["cpu-stuck"]
        assert manager.get_tools() == []
        assert elapsed < 20.0  # 不等待无限循环，按 startup_timeout_s 收敛
        assert list_sandbox_containers() == []
    finally:
        await manager.aclose()
    assert list_sandbox_containers() == []


@pytest.mark.asyncio
@requires_docker
async def test_runner_end_to_end_with_sandboxed_calc(tmp_path: Path) -> None:
    """真实 Docker 沙箱 server 接入完整 run：StubLLM + calc 沙箱工具（add/multiply）端到端。"""
    from agent_runtime.config import AppConfig
    from agent_runtime.loop import RunRequest
    from agent_runtime.runner import RunService
    from agent_runtime.store.postgres import Store
    from agent_runtime.trace import TraceWriter
    from tests.stubs.llm import StubLLM, make_response, make_tool_call

    cfg_path = tmp_path / "agent.toml"
    cfg_path.write_text(
        f'[server]\ndatabase_url = "{TEST_DB_URL}"\ndb_schema = "{TEST_SCHEMA}"\ntrace_dir = "{tmp_path / "traces"}"\n'
        "[agent]\nuse_stream = false\n",
        encoding="utf-8",
    )
    config = AppConfig.load(cfg_path, env={})
    config.mcp_servers = [
        _sandbox_server("calc-sb", CALC_SERVER, "/opt/mcp/calc_server.py")
    ]
    store = Store(TEST_DB_URL, schema=TEST_SCHEMA)
    service = RunService.from_config(
        config,
        store=store,
        trace_writer=TraceWriter(config.server.trace_dir),
        llm=StubLLM(
            [
                make_response(
                    tool_calls=[
                        make_tool_call("call_1", "calc-sb__add", '{"a": 12, "b": 7}'),
                        make_tool_call("call_2", "calc-sb__multiply", '{"a": 12, "b": 7}'),
                    ],
                    finish_reason="tool_calls",
                ),
                make_response(content="12+7=19，12*7=84。", finish_reason="stop"),
            ]
        ),
    )
    try:
        result = await service.run(RunRequest(task="用沙箱计算器算 12+7 与 12*7"))
        assert result.status == "ok"
        assert result.final_answer == "12+7=19，12*7=84。"
        assert [(c["server"], c["tool"], c["result"]) for c in result.tool_calls] == [
            ("calc-sb", "add", "19"),
            ("calc-sb", "multiply", "84"),
        ]
        detail = await service.get_run(result.run_id)
        assert detail is not None and len(detail.tool_calls) == 2
    finally:
        await service.aclose()
        await store.close()
    assert list_sandbox_containers() == []


@pytest.mark.asyncio
@requires_docker
async def test_sandbox_cpu_limit_throttles_usage() -> None:
    """CPU 配额实际生效：无限循环容器在 --cpus 0.25 下占用被节流（远低于 100%）。"""
    name = new_container_name("cpu-throttle")
    argv = build_docker_run_args(
        name=name,
        image=SANDBOX_IMAGE,
        cmd="python",
        args=["-c", "while True: pass"],
        spec=SandboxSpec(cpus=0.25),
    )
    detach_argv = [*argv]
    detach_argv[detach_argv.index("-i")] = "-d"
    try:
        started = subprocess.run(
            ["docker", *detach_argv], capture_output=True, text=True, timeout=30, check=False
        )
        if started.returncode != 0:
            pytest.skip(f"无法启动 CPU 探针容器: {started.stderr.strip()}")
        await asyncio.sleep(2.0)
        stats = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{.CPUPerc}}", name],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert stats.returncode == 0, stats.stderr
        cpu_percent = float(stats.stdout.strip().rstrip("%"))
        # 未限制时单核会接近 100%；配额 0.25 时应约 25%（留出测量容差）
        assert cpu_percent < 45.0, f"CPU 未被节流: {cpu_percent}%"
        inspect = _docker_inspect(name)
        assert inspect["HostConfig"]["NanoCpus"] == 250_000_000
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15, check=False)

    assert name not in list_sandbox_containers()


@pytest.mark.asyncio
@requires_docker
async def test_sandbox_memory_limit_oom_evidence() -> None:
    """直接取证：--memory 128m 容器申请 512MB 被内核 OOM 终止（退出码 137）。"""
    name = new_container_name("oom-probe")
    argv = build_docker_run_args(
        name=name,
        image=SANDBOX_IMAGE,
        cmd="python",
        args=[
            "-c",
            "d=bytearray(512*1024*1024)\nfor i in range(0,len(d),4096): d[i]=1\nprint('survived')",
        ],
        spec=SandboxSpec(memory="128m"),
    )
    try:
        proc = subprocess.run(
            ["docker", *argv],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        assert proc.returncode != 0, f"容器应被 OOM 终止，stdout={proc.stdout!r}"
        assert "survived" not in proc.stdout
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15, check=False)

    assert name not in list_sandbox_containers()


@pytest.mark.asyncio
@requires_docker
async def test_sandbox_missing_host_mount_fails_connect_cleanly() -> None:
    cfg = MCPServerConfig(
        name="probe-badmount",
        transport="stdio",
        command="python",
        args=["/opt/mcp/calc_server.py"],
        sandbox=True,
        mounts=["/no/such/file.py:/opt/mcp/calc_server.py:ro"],
    )
    conn = MCPServerConnection(cfg, sandbox_cfg=SandboxConfig(), base_dir=REPO_ROOT)
    with pytest.raises(Exception) as exc_info:
        await conn.connect(timeout_s=5.0)
    assert "不存在" in str(exc_info.value)
    assert conn.container_name is None
    assert list_sandbox_containers() == []


# ---------------------------------------------------------------------------
# agent check：docker 检测 + mounts 校验 + 遗留容器提示
# ---------------------------------------------------------------------------


def test_check_reports_docker_ok_and_leftovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = tmp_path / "sandbox.toml"
    cfg.write_text(
        f'[server]\ndatabase_url = "{TEST_DB_URL}"\ndb_schema = "{TEST_SCHEMA}"\ntrace_dir = "{tmp_path / "traces"}"\n'
        '[[mcp_servers]]\nname = "calc"\ntransport = "stdio"\ncommand = "python"\n'
        f'args = ["/opt/mcp/calc_server.py"]\nsandbox = true\n'
        f'mounts = ["{CALC_SERVER}:/opt/mcp/calc_server.py:ro"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("AICODING_GATEWAY_KEY", "test-key")
    monkeypatch.setattr(cli, "_docker_available", lambda: True)
    monkeypatch.setattr(
        sandbox_mod,
        "list_sandbox_containers",
        lambda: ["aicoding-l2-sbx-calc-deadbeef"],
    )
    rc = cli.main(["check", "--config", str(cfg)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["docker_ok"] is True
    assert out["leftover_sandbox_containers"] == ["aicoding-l2-sbx-calc-deadbeef"]
    assert any("遗留" in w for w in out["warnings"])


def test_check_reports_invalid_mount_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = tmp_path / "sandbox-badmount.toml"
    cfg.write_text(
        f'[server]\ndatabase_url = "{TEST_DB_URL}"\ndb_schema = "{TEST_SCHEMA}"\ntrace_dir = "{tmp_path / "traces"}"\n'
        '[[mcp_servers]]\nname = "calc"\ntransport = "stdio"\ncommand = "python"\n'
        'sandbox = true\nmounts = ["missing.py:/opt/mcp/calc_server.py:ro"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("AICODING_GATEWAY_KEY", "test-key")
    monkeypatch.setattr(cli, "_docker_available", lambda: True)
    rc = cli.main(["check", "--config", str(cfg)])
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert rc == 1
    assert out["status"] == "error"
    assert any("mounts 校验失败" in e for e in out["errors"])


@requires_docker
def test_cli_agent_run_with_sandbox_relative_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI `agent run` + 沙箱 server：相对挂载按配置文件所在目录解析，端到端成功且无残留容器。"""
    from tests.e2e.test_e2e_cli import _StubGateway

    mcp_dir = tmp_path / "mcp"
    mcp_dir.mkdir()
    (mcp_dir / "calc_server.py").write_text(
        CALC_SERVER.read_text(encoding="utf-8"), encoding="utf-8"
    )
    cfg = tmp_path / "agent.toml"
    cfg.write_text(
        f'[server]\ndatabase_url = "{TEST_DB_URL}"\ndb_schema = "{TEST_SCHEMA}"\ntrace_dir = "{tmp_path / "traces"}"\n'
        "[agent]\nuse_stream = false\n"
        "[[mcp_servers]]\n"
        'name = "calc-sb"\ntransport = "stdio"\ncommand = "python"\n'
        'args = ["/opt/mcp/calc_server.py"]\nsandbox = true\n'
        'mounts = ["mcp/calc_server.py:/opt/mcp/calc_server.py:ro"]\n',
        encoding="utf-8",
    )
    gateway = _StubGateway(tool_name="calc-sb__multiply")
    gateway.start()
    try:
        monkeypatch.setenv("AICODING_GATEWAY_KEY", "fake-key")
        monkeypatch.setenv("AICODING_GATEWAY_URL", gateway.base_url)
        rc = cli.main(["run", "算 12*7", "--config", str(cfg)])
        captured = capsys.readouterr()
        assert rc == 0
        assert "12 与 7 的积是 84。" in captured.out
        assert "tool calc-sb.multiply (ok" in captured.err
        assert "status=ok" in captured.err
        assert len(gateway.requests) == 2
    finally:
        gateway.stop()

    assert list_sandbox_containers() == []


@requires_docker
def test_check_detects_real_docker_daemon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = tmp_path / "sandbox-real.toml"
    cfg.write_text(
        f'[server]\ndatabase_url = "{TEST_DB_URL}"\ndb_schema = "{TEST_SCHEMA}"\ntrace_dir = "{tmp_path / "traces"}"\n'
        '[[mcp_servers]]\nname = "calc"\ntransport = "stdio"\ncommand = "python"\n'
        'args = ["/opt/mcp/calc_server.py"]\nsandbox = true\n'
        f'mounts = ["{CALC_SERVER}:/opt/mcp/calc_server.py:ro"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("AICODING_GATEWAY_KEY", "test-key")
    rc = cli.main(["check", "--config", str(cfg)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["docker_ok"] is True
    assert out["sandbox_servers"] == ["calc"]
    assert out["leftover_sandbox_containers"] == []
