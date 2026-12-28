"""Docker 沙箱参数构造、挂载校验、容器清理与 docker 可用性探测。

公开接口：`SandboxSpec`、`build_docker_run_args`、`new_container_name`、
`resolve_mounts`、`validate_mounts`、`cleanup_container`、`docker_available`、
`list_sandbox_containers`。

设计约束（见 ARCHITECTURE.md §3.6）：
- 仅用于 stdio MCP Server：把 `docker run -i --rm ...` 作为 MCP SDK 的 stdio 子进程；
- 参数本身就是安全策略：无网络、只读 rootfs、非 root、cap-drop ALL、资源上限、只读挂载；
- 只注入配置里显式声明的 env（不透传宿主环境，防密钥泄漏）；
- 不引入 docker Python SDK，清理/探测走 `docker` CLI 子进程；
- 容器名统一前缀 `aicoding-l2-`，`cleanup_container` 拒绝删除非本前缀容器。
"""
from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from agent_runtime.config import MCPServerConfig, SandboxConfig

logger = logging.getLogger(__name__)

CONTAINER_PREFIX = "aicoding-l2-sbx-"
_NAME_UNSAFE_RE = re.compile(r"[^a-zA-Z0-9_-]")
_DOCKER_INFO_TIMEOUT_S = 5.0
_CLEANUP_TIMEOUT_S = 10.0
_TMPFS_SPEC = "/tmp:rw,size=64m,noexec,nosuid"


@dataclass(slots=True)
class SandboxSpec:
    """单个沙箱 server 生效的 Docker 资源与隔离参数（全局默认 + server 覆盖）。"""

    image: str = "python:3.12-slim"
    memory: str = "256m"
    cpus: float = 0.5
    pids_limit: int = 64
    network: bool = False
    read_only: bool = True
    user: str = "65534:65534"
    startup_timeout_s: float = 60.0

    @classmethod
    def from_configs(
        cls,
        sandbox: SandboxConfig | None,
        server: MCPServerConfig,
    ) -> "SandboxSpec":
        """合并全局 `[sandbox]` 默认值与单 server 覆盖字段。"""
        base = sandbox or SandboxConfig()
        return cls(
            image=server.image or base.image,
            memory=server.memory or base.memory,
            cpus=server.cpus if server.cpus is not None else base.cpus,
            pids_limit=server.pids_limit if server.pids_limit is not None else base.pids_limit,
            network=server.network if server.network is not None else base.network,
            read_only=server.read_only if server.read_only is not None else base.read_only,
            user=server.user or base.user,
            startup_timeout_s=(
                server.startup_timeout_s
                if server.startup_timeout_s is not None
                else base.startup_timeout_s
            ),
        )


def new_container_name(server_name: str) -> str:
    """生成唯一容器名 `aicoding-l2-<server>-<8hex>`（server 非法字符替换为 `_`）。"""
    safe = _NAME_UNSAFE_RE.sub("_", server_name).strip("_") or "server"
    return f"{CONTAINER_PREFIX}{safe}-{uuid.uuid4().hex[:8]}"


def resolve_mounts(
    mounts: list[str] | None,
    base_dir: str | Path | None = None,
) -> list[tuple[str, str]]:
    """校验并解析 `host_path:container_path[:ro]` 挂载为 `(绝对宿主路径, 容器路径)`。

    规则：必须显式 `:ro`（拒绝 `rw`）；宿主路径相对路径按 `base_dir`（默认 cwd）解析为
    绝对路径；宿主路径必须存在；容器路径必须为绝对路径。非法时抛 `ValueError`。
    """
    resolved: list[tuple[str, str]] = []
    root = Path(base_dir) if base_dir is not None else Path.cwd()
    for raw in mounts or []:
        parts = raw.split(":")
        if len(parts) < 3:
            raise ValueError(f"mount 必须为 host_path:container_path:ro：{raw!r}")
        host_raw, container_path = parts[0].strip(), parts[1].strip()
        options = [opt.strip() for opt in parts[2].split(",") if opt.strip()]
        if not host_raw or not container_path:
            raise ValueError(f"mount 路径不能为空：{raw!r}")
        if "ro" not in options:
            raise ValueError(f"mount 必须显式只读 :ro：{raw!r}")
        if "rw" in options:
            raise ValueError(f"mount 不允许 :rw：{raw!r}")
        if not container_path.startswith("/"):
            raise ValueError(f"mount 容器路径必须为绝对路径：{raw!r}")

        host_path = Path(host_raw)
        if not host_path.is_absolute():
            host_path = root / host_path
        host_path = host_path.resolve()
        if not host_path.exists():
            raise ValueError(f"mount 宿主路径不存在：{host_path}（来自 {raw!r}）")
        resolved.append((str(host_path), container_path))
    return resolved


def validate_mounts(
    mounts: list[str] | None,
    base_dir: str | Path | None = None,
) -> list[str]:
    """校验挂载配置并返回规范化后的 `host:container:ro` 字符串列表。"""
    return [
        f"{host}:{container}:ro"
        for host, container in resolve_mounts(mounts, base_dir)
    ]


def build_docker_run_args(
    name: str,
    image: str,
    cmd: str,
    args: list[str] | None,
    spec: SandboxSpec,
    mounts: list[str] | None = None,
    env: dict[str, str] | None = None,
    base_dir: str | Path | None = None,
) -> list[str]:
    """构造 `docker run` 的 argv（不含可执行文件名 `docker` 本身）。

    输入：
        name: 容器名（`new_container_name` 生成，用于超时/退出后 `docker rm -f` 兜底）
        image: 容器镜像
        cmd: 容器内执行的命令（MCP server 入口）
        args: 传给 cmd 的参数
        spec: 生效的沙箱资源/隔离参数
        mounts: `host:container:ro` 只读挂载列表
        env: 仅显式注入容器的环境变量（不读取/不透传宿主环境）
        base_dir: 相对挂载路径的解析基准目录（通常是配置文件所在目录）

    输出：
        `docker run -i --rm ...` 参数列表；非法挂载抛 `ValueError`。
    """
    argv: list[str] = [
        "run",
        "-i",
        "--rm",
        "--name",
        name,
        "--network",
        "bridge" if spec.network else "none",
        "--memory",
        spec.memory,
        "--memory-swap",
        spec.memory,
        "--cpus",
        _format_cpus(spec.cpus),
        "--pids-limit",
        str(spec.pids_limit),
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        spec.user,
    ]
    if spec.read_only:
        argv.extend(["--read-only", "--tmpfs", _TMPFS_SPEC])

    for host_path, container_path in resolve_mounts(mounts, base_dir):
        argv.extend(
            [
                "--mount",
                f"type=bind,src={host_path},dst={container_path},readonly",
            ]
        )

    for key in sorted((env or {}).keys()):
        argv.extend(["-e", f"{key}={env[key]}"])

    argv.append(image)
    argv.append(cmd)
    argv.extend(args or [])
    return argv


def _format_cpus(cpus: float) -> str:
    """把 CPU 配额格式化为 docker 接受的十进制字符串（0.5 -> '0.5'）。"""
    text = f"{cpus:g}"
    return text


def _docker_prefix_ok(name: str) -> bool:
    return name.startswith(CONTAINER_PREFIX) and len(name) > len(CONTAINER_PREFIX)


async def cleanup_container(name: str) -> bool:
    """异步执行 `docker rm -f <name>` 清理沙箱容器（仅允许 `aicoding-l2-` 前缀）。

    返回：
        True 表示已删除或容器本就不存在；False 表示 docker 调用失败。
    副作用：启动 docker CLI 子进程。
    """
    if not _docker_prefix_ok(name):
        raise ValueError(f"拒绝清理非沙箱前缀容器：{name!r}")
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "rm",
            "-f",
            name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=_CLEANUP_TIMEOUT_S)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("清理容器 %s 超时（>%ss）", name, _CLEANUP_TIMEOUT_S)
            return False
    except OSError as exc:
        logger.warning("清理容器 %s 失败（docker 不可用？）: %s", name, exc)
        return False

    if proc.returncode == 0:
        logger.info("已清理沙箱容器 %s", name)
        return True
    message = (stderr or b"").decode("utf-8", errors="replace").strip()
    if "No such container" in message or "no such container" in message:
        return True
    logger.warning("清理容器 %s 返回非 0（%s）: %s", name, proc.returncode, message)
    return False


def docker_available() -> bool:
    """同步探测本机 docker CLI + daemon 是否可用（`docker info`，超时 5s）。"""
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=_DOCKER_INFO_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("docker 探测失败: %s", exc)
        return False
    return proc.returncode == 0


def list_sandbox_containers() -> list[str]:
    """同步列出遗留的 `aicoding-l2-*` 容器（含已退出未删除），docker 不可用返回空列表。"""
    try:
        proc = subprocess.run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"name={CONTAINER_PREFIX}",
                "--format",
                "{{.Names}}",
            ],
            capture_output=True,
            text=True,
            timeout=_DOCKER_INFO_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("列出沙箱容器失败: %s", exc)
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
