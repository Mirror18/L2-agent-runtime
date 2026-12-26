"""CLI 入口：`agent check`（P1）；后续阶段扩展 run / serve / runs。"""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

from agent_runtime.config import AppConfig, ConfigError
from agent_runtime.store.sqlite import Store

logger = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent",
        description="L2 Agent 运行时 CLI（check / run / serve / runs）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="校验配置、初始化 DB、检查沙箱与网关 Key")
    check.add_argument("--config", default=None, help="配置文件路径（TOML）")
    check.set_defaults(func=_cmd_check)
    return parser


def _docker_available() -> bool:
    """探测本机 docker CLI + daemon 是否可用（同步子进程）。"""
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("docker 探测失败: %s", exc)
        return False
    return proc.returncode == 0


def _cmd_check(args: argparse.Namespace) -> int:
    """校验配置、初始化 SQLite schema、检查沙箱 docker 与网关 Key 是否存在。"""
    try:
        config = AppConfig.load(args.config)
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 1

    errors: list[str] = []
    warnings: list[str] = []

    try:
        store = Store(config.server.db_path)
        try:
            store.init_schema()
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001 - 检查命令需汇总为错误并退出非 0
        errors.append(f"初始化 SQLite 失败 ({config.server.db_path}): {exc}")

    sandbox_servers = [
        server.name
        for server in config.mcp_servers
        if server.enabled and server.transport == "stdio" and server.sandbox
    ]
    docker_ok: bool | None = None
    if sandbox_servers:
        docker_ok = _docker_available()
        if not docker_ok:
            errors.append(
                f"存在 sandbox=true 的 MCP server {sandbox_servers}，但 docker 不可用"
                "（需要 docker CLI 与可用 daemon）"
            )

    key_env = config.gateway.api_key_env
    key_set = bool(os.environ.get(key_env, ""))
    if not key_set:
        warnings.append(f"环境变量 {key_env} 未设置（运行 run 前需要提供网关 Key）")

    status = "ok" if not errors else "error"
    summary: dict[str, Any] = {
        "status": status,
        "config": config.source_path or "(defaults)",
        "host": config.server.host,
        "port": config.server.port,
        "db_path": config.server.db_path,
        "trace_dir": os.environ.get("AICODING_TRACE_DIR") or config.server.trace_dir,
        "model": config.agent.model,
        "tool_protocol": config.agent.tool_protocol,
        "mcp_servers": [
            {"name": s.name, "transport": s.transport, "enabled": s.enabled}
            for s in config.mcp_servers
        ],
        "sandbox_servers": sandbox_servers,
        "docker_ok": docker_ok,
        "gateway_url": config.gateway.base_url,
        "gateway_key_env": key_env,
        "gateway_key_set": key_set,
        "warnings": warnings,
        "errors": errors,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    for message in errors:
        print(f"错误: {message}", file=sys.stderr)
    for message in warnings:
        print(f"警告: {message}", file=sys.stderr)
    return 0 if not errors else 1


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口；返回进程退出码。"""
    logging.basicConfig(level=logging.WARNING, format=_LOG_FORMAT, stream=sys.stderr)
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    result = args.func(args)
    return int(result)
