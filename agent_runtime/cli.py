"""CLI 入口：`agent check`（P1）/ `agent run`（P3）；后续阶段扩展 serve / runs。"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence
from typing import Any

from agent_runtime.config import AppConfig, ConfigError
from agent_runtime.loop import RunRequest
from agent_runtime.mcp import sandbox as sandbox_mod
from agent_runtime.runner import RunService, config_base_dir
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

    run = sub.add_parser("run", help="执行一次 Agent run")
    run.add_argument("task", help="要完成的任务描述")
    run.add_argument("--config", default=None, help="配置文件路径（TOML）")
    run.add_argument("--model", default=None, help="覆盖 agent.model")
    run.add_argument("--allow", action="append", default=None, help="工具允许规则（可重复，替换配置默认）")
    run.add_argument("--deny", action="append", default=None, help="工具拒绝规则（可重复，替换配置默认）")
    run.add_argument("--max-turns", type=int, default=None, help="覆盖 agent.max_turns")
    run.add_argument("--trace-id", default=None, help="指定 trace_id（默认新生成）")
    run.add_argument("--json", action="store_true", help="输出完整结果的 JSON")
    run.add_argument("--no-stream", action="store_true", help="禁用流式（覆盖 agent.use_stream）")
    run.set_defaults(func=_cmd_run)
    return parser


def _docker_available() -> bool:
    """探测本机 docker CLI + daemon 是否可用（委托 `mcp.sandbox.docker_available`）。"""
    return sandbox_mod.docker_available()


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
    leftover_containers: list[str] = []
    base_dir = config_base_dir(config)
    for server in config.mcp_servers:
        if not (server.enabled and server.transport == "stdio" and server.sandbox):
            continue
        try:
            sandbox_mod.validate_mounts(server.mounts, base_dir)
        except ValueError as exc:
            errors.append(f"sandbox server {server.name!r} 的 mounts 校验失败: {exc}")

    if sandbox_servers:
        docker_ok = _docker_available()
        if not docker_ok:
            errors.append(
                f"存在 sandbox=true 的 MCP server {sandbox_servers}，但 docker 不可用"
                "（需要 docker CLI 与可用 daemon）"
            )
        else:
            leftover_containers = sandbox_mod.list_sandbox_containers()
            if leftover_containers:
                warnings.append(
                    f"发现遗留的沙箱容器 {leftover_containers}（可用 docker rm -f 清理）"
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
        "leftover_sandbox_containers": leftover_containers,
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


def _exit_code_for_status(status: str) -> int:
    """CLI 退出码：ok=0，error=1，max_turns=2。"""
    if status == "ok":
        return 0
    if status == "max_turns":
        return 2
    return 1


def _cmd_run(args: argparse.Namespace) -> int:
    """执行一次 run：摘要写 stderr，最终答案（或 --json 完整结果）写 stdout。"""
    import asyncio

    try:
        config = AppConfig.load(args.config)
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 1

    if args.model:
        config.agent.model = args.model
    if args.max_turns is not None:
        if args.max_turns < 1:
            print("参数错误: --max-turns 必须 >= 1", file=sys.stderr)
            return 1
        config.agent.max_turns = args.max_turns
    if args.no_stream:
        config.agent.use_stream = False

    task = (args.task or "").strip()
    if not task:
        print("参数错误: task 不能为空", file=sys.stderr)
        return 1

    async def _execute() -> Any:
        service = RunService.from_config(config)
        try:
            return await service.run(
                RunRequest(
                    task=task,
                    model=args.model,
                    tools_allow=args.allow,
                    tools_deny=args.deny,
                    max_turns=args.max_turns,
                    trace_id=args.trace_id,
                )
            )
        finally:
            await service.aclose()

    try:
        result = asyncio.run(_execute())
    except Exception as exc:  # noqa: BLE001 - CLI 需汇总错误并返回非 0
        print(f"运行失败: {exc}", file=sys.stderr)
        return 1

    for call in result.tool_calls:
        flag = "denied" if call.get("denied") else ("error" if call.get("is_error") else "ok")
        print(
            f"[turn {call.get('turn')}] tool {call.get('server')}.{call.get('tool')} "
            f"({flag}, {call.get('latency_ms')}ms)",
            file=sys.stderr,
        )
    print(
        f"run {result.run_id} status={result.status} turns={result.turns} "
        f"tokens={result.usage.get('input_tokens', 0)}/{result.usage.get('output_tokens', 0)} "
        f"latency={result.latency_ms:.0f}ms trace_id={result.trace_id}",
        file=sys.stderr,
    )

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        if result.final_answer:
            print(result.final_answer)
        if result.status == "max_turns":
            print(f"警告: {result.error or '达到最大轮数'}", file=sys.stderr)
        elif result.status == "error":
            print(f"错误: {result.error or 'run 失败'}", file=sys.stderr)
    return _exit_code_for_status(result.status)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口；返回进程退出码。"""
    logging.basicConfig(level=logging.WARNING, format=_LOG_FORMAT, stream=sys.stderr)
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    result = args.func(args)
    return int(result)
