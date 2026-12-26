#!/usr/bin/env python3
"""标准库最小 MCP stdio server：沙箱隔离验证探针（无第三方依赖）。

与 `calc_server.py` 同构的最小 JSON-RPC 实现，额外提供验证沙箱边界的工具：
- net_probe: 尝试向外网建立 TCP 连接（验证 `--network none`）
- sleep: 阻塞指定秒数（验证工具调用超时后容器被终止）
- memory_bomb: 申请大量内存（验证 `--memory` 限制生效）
- env_dump: 输出容器内环境变量（验证只注入显式 env，不透传宿主环境）
- fs_probe: 尝试写 `/tmp` 与根文件系统，并返回 uid/gid（验证只读 rootfs 与非 root）

可直跑，也可只读挂载进 Docker 沙箱运行。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from typing import Any

PROTOCOL_VERSION = "2024-11-05"

SERVER_CAPABILITIES = {"tools": {}}

SERVER_INFO = {
    "name": "sandbox-probe",
    "version": "1.0.0",
}

TOOLS = [
    {
        "name": "net_probe",
        "description": "尝试向外网建立 TCP 连接；失败时返回 OSError 文本",
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "description": "目标主机", "default": "1.1.1.1"},
                "port": {"type": "integer", "description": "目标端口", "default": 80},
                "timeout": {"type": "number", "description": "连接超时秒数", "default": 2.0},
            },
        },
    },
    {
        "name": "sleep",
        "description": "阻塞指定秒数后返回（用于验证调用超时终止）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "seconds": {"type": "number", "description": "睡眠秒数", "default": 30.0},
            },
        },
    },
    {
        "name": "memory_bomb",
        "description": "申请并触碰指定 MB 内存（用于验证内存上限）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mb": {"type": "integer", "description": "申请的内存 MB 数", "default": 512},
            },
        },
    },
    {
        "name": "env_dump",
        "description": "返回容器内环境变量 JSON（用于验证 env 不透传）",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "fs_probe",
        "description": "返回 uid/gid 与根文件系统、/tmp 的写入探测结果",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def handle_initialize(params: dict[str, Any]) -> dict[str, Any]:
    requested_version = params.get("protocolVersion", PROTOCOL_VERSION)
    return {
        "protocolVersion": requested_version,
        "capabilities": SERVER_CAPABILITIES,
        "serverInfo": SERVER_INFO,
    }


def _text_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _net_probe(args: dict[str, Any]) -> dict[str, Any]:
    host = str(args.get("host", "1.1.1.1"))
    port = int(args.get("port", 80))
    timeout = float(args.get("timeout", 2.0))
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return _text_result(f"connected to {host}:{port}")
    except OSError as exc:
        return _text_result(f"{type(exc).__name__}: {exc}", is_error=True)


def _sleep(args: dict[str, Any]) -> dict[str, Any]:
    seconds = float(args.get("seconds", 30.0))
    time.sleep(seconds)
    return _text_result(f"slept {seconds}s")


def _memory_bomb(args: dict[str, Any]) -> dict[str, Any]:
    mb = int(args.get("mb", 512))
    try:
        data = bytearray(mb * 1024 * 1024)
        # 逐页写入，确保内存被真实分配（避免只保留虚拟地址空间）
        for offset in range(0, len(data), 4096):
            data[offset] = 1
        return _text_result(f"allocated {mb} MB")
    except MemoryError as exc:
        return _text_result(f"MemoryError: {exc}", is_error=True)


def _env_dump(_args: dict[str, Any]) -> dict[str, Any]:
    return _text_result(json.dumps(dict(os.environ), ensure_ascii=False, sort_keys=True))


def _fs_probe(_args: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "uid": os.getuid(),
        "gid": os.getgid(),
        "cwd": os.getcwd(),
    }
    try:
        with open("/tmp/aicoding-probe", "w", encoding="utf-8") as fh:
            fh.write("ok")
        result["tmp_write"] = "ok"
    except OSError as exc:
        result["tmp_write"] = f"{type(exc).__name__}: {exc}"
    try:
        with open("/aicoding-probe", "w", encoding="utf-8") as fh:
            fh.write("should fail")
        result["root_write"] = "ok"
    except OSError as exc:
        result["root_write"] = f"{type(exc).__name__}: {exc}"
    return _text_result(json.dumps(result, ensure_ascii=False, sort_keys=True))


_HANDLERS = {
    "net_probe": _net_probe,
    "sleep": _sleep,
    "memory_bomb": _memory_bomb,
    "env_dump": _env_dump,
    "fs_probe": _fs_probe,
}


def handle_call_tool(params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    args = params.get("arguments") or {}
    handler = _HANDLERS.get(str(name))
    if handler is None:
        return _text_result(f"未知工具: {name}", is_error=True)
    try:
        return handler(args if isinstance(args, dict) else {})
    except Exception as exc:  # noqa: BLE001 - 工具执行异常按 MCP isError 语义返回
        return _text_result(f"工具执行异常: {type(exc).__name__}: {exc}", is_error=True)


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue

        try:
            req = json.loads(line)
        except Exception:
            continue

        if not isinstance(req, dict):
            continue

        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if req_id is None:
            continue

        resp: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}

        if method == "initialize":
            resp["result"] = handle_initialize(params)
        elif method == "ping":
            resp["result"] = {}
        elif method == "tools/list":
            resp["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            resp["result"] = handle_call_tool(params)
        else:
            resp["error"] = {"code": -32601, "message": f"Method not found: {method}"}

        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
