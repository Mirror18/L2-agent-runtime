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
from agent_runtime.store.postgres import Store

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

    serve = sub.add_parser("serve", help="启动 HTTP API 服务（uvicorn）")
    serve.add_argument("--config", default=None, help="配置文件路径（TOML）")
    serve.add_argument("--host", default=None, help="监听地址（默认读取 server.host，即 127.0.0.1）")
    serve.add_argument("--port", type=int, default=None, help="监听端口（默认读取 server.port，即 8200）")
    serve.set_defaults(func=_cmd_serve)

    runs = sub.add_parser("runs", help="运行记录查询（list / show）")
    runs_sub = runs.add_subparsers(dest="runs_command", required=True)

    runs_list = runs_sub.add_parser("list", help="列出运行记录")
    runs_list.add_argument("--config", default=None, help="配置文件路径（TOML）")
    runs_list.add_argument("--limit", type=int, default=50, help="返回条目上限（默认 50）")
    runs_list.add_argument("--offset", type=int, default=0, help="分页偏移（默认 0）")
    runs_list.add_argument("--status", default=None, help="按状态过滤（ok/error/max_turns）")
    runs_list.set_defaults(func=_cmd_runs_list)

    runs_show = runs_sub.add_parser("show", help="查看运行详情")
    runs_show.add_argument("run_id", help="运行 ID（如 run_xxx）")
    runs_show.add_argument("--config", default=None, help="配置文件路径（TOML）")
    runs_show.add_argument("--json", action="store_true", help="输出完整详情 JSON")
    runs_show.set_defaults(func=_cmd_runs_show)

    return parser


def _docker_available() -> bool:
    """探测本机 docker CLI + daemon 是否可用（委托 `mcp.sandbox.docker_available`）。"""
    return sandbox_mod.docker_available()


def _cmd_check(args: argparse.Namespace) -> int:
    """校验配置、检查 PostgreSQL schema、检查沙箱 docker 与网关 Key 是否存在。"""
    try:
        config = AppConfig.load(args.config)
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 1

    errors: list[str] = []
    warnings: list[str] = []

    try:
        import asyncio

        store = Store(config.server.database_url, schema=config.server.db_schema)

        async def _check_store() -> None:
            try:
                await store.verify_schema()
            finally:
                await store.close()

        asyncio.run(_check_store())
    except Exception as exc:  # noqa: BLE001 - 检查命令需汇总为错误并退出非 0
        errors.append(
            f"连接 PostgreSQL 失败 ({config.server.database_url} schema={config.server.db_schema}): {exc}"
        )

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
        "database_url": config.server.database_url,
        "db_schema": config.server.db_schema,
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


def _cmd_serve(args: argparse.Namespace) -> int:
    """启动 HTTP API 服务（基于 uvicorn）。"""
    import uvicorn

    from agent_runtime.api.app import create_app

    try:
        config = AppConfig.load(args.config)
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 1

    host = args.host or config.server.host
    port = args.port or config.server.port

    print(f"启动 L2 Agent 运行时 HTTP API: http://{host}:{port}", file=sys.stderr)
    app = create_app(config=config)
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


def _cmd_runs_list(args: argparse.Namespace) -> int:
    """列出运行记录。"""
    try:
        config = AppConfig.load(args.config)
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 1

    import asyncio

    async def _load():
        store = Store(config.server.database_url, schema=config.server.db_schema)
        try:
            return await store.list_runs(
                limit=args.limit, offset=args.offset, status=args.status
            )
        finally:
            await store.close()

    records, total = asyncio.run(_load())

    if not records:
        print("未找到运行记录", file=sys.stderr)
        return 0

    header = f"{'RUN_ID':<20} {'STATUS':<10} {'TURNS':<6} {'TOKENS (IN/OUT)':<18} {'LATENCY':<10} {'CREATED_AT':<22} {'TASK'}"
    print(header)
    print("-" * len(header))
    for r in records:
        tokens_str = f"{r.input_tokens}/{r.output_tokens}"
        lat_str = f"{r.latency_ms:.0f}ms"
        task_snippet = r.task.replace("\n", " ")
        if len(task_snippet) > 35:
            task_snippet = task_snippet[:32] + "..."
        print(
            f"{r.run_id:<20} {r.status:<10} {r.turns:<6} {tokens_str:<18} {lat_str:<10} {r.created_at:<22} {task_snippet}"
        )
    print(f"\n共 {total} 条记录（显示 {len(records)} 条）")
    return 0


def _cmd_runs_show(args: argparse.Namespace) -> int:
    """查看运行详情。"""
    from agent_runtime.api.runs import serialize_run_detail

    try:
        config = AppConfig.load(args.config)
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 1

    import asyncio

    async def _load():
        store = Store(config.server.database_url, schema=config.server.db_schema)
        try:
            return await store.get_run_detail(args.run_id)
        finally:
            await store.close()

    detail = asyncio.run(_load())

    if detail is None:
        print(f"错误: 运行记录 '{args.run_id}' 不存在", file=sys.stderr)
        return 1

    detail_dict = serialize_run_detail(detail)
    if args.json:
        print(json.dumps(detail_dict, ensure_ascii=False, indent=2))
        return 0

    run = detail.run
    print(f"Run ID:      {run.run_id}")
    print(f"Trace ID:    {run.trace_id}")
    print(f"Status:      {run.status}")
    print(f"Model:       {run.model or '(unknown)'}")
    print(f"Latency:     {run.latency_ms:.1f}ms")
    print(f"Created At:  {run.created_at}")
    print(f"Finished At: {run.finished_at or '-'}")
    print(f"Task:        {run.task}")
    if run.final_answer:
        print(f"\nFinal Answer:\n{run.final_answer}")
    if run.error:
        print(f"\nError:\n{run.error}")

    print(
        f"\nTokens: input={run.input_tokens}, output={run.output_tokens}, "
        f"total={run.input_tokens + run.output_tokens}"
    )
    print(f"Turns:  {run.turns}")
    print(f"Tools:  {run.tool_calls_count} calls")

    if detail.turns:
        print("\n--- 轮次明细 (Turns) ---")
        for t in detail.turns:
            content_preview = (t.assistant_content or "").replace("\n", " ")
            if len(content_preview) > 50:
                content_preview = content_preview[:47] + "..."
            print(
                f"  [Turn {t.turn_index}] finish={t.finish_reason} "
                f"tools={t.tool_call_count} tokens={t.input_tokens}/{t.output_tokens} "
                f"latency={t.latency_ms:.1f}ms content={content_preview!r}"
            )

    if detail.tool_calls:
        print("\n--- 工具调用明细 (Tool Calls) ---")
        for tc in detail.tool_calls:
            flag = "denied" if tc.denied else ("error" if tc.is_error else "ok")
            res_preview = (tc.result_text or "").replace("\n", " ")
            if len(res_preview) > 60:
                res_preview = res_preview[:57] + "..."
            print(
                f"  [Turn {tc.turn_index}] {tc.server}.{tc.tool} ({flag}, {tc.latency_ms:.1f}ms)\n"
                f"    call_id: {tc.call_id}\n"
                f"    args:    {tc.arguments_json}\n"
                f"    result:  {res_preview}"
            )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口；返回进程退出码。"""
    logging.basicConfig(level=logging.WARNING, format=_LOG_FORMAT, stream=sys.stderr)
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    result = args.func(args)
    return int(result)
