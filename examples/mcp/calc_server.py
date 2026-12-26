#!/usr/bin/env python3
"""标准库最小 MCP stdio server（无第三方依赖，可直跑、可沙箱运行）。

提供三个基础工具：
- add: 两数相加
- multiply: 两数相乘
- echo: 回显文本
"""
from __future__ import annotations

import json
import sys
from typing import Any

PROTOCOL_VERSION = "2024-11-05"

SERVER_CAPABILITIES = {
    "tools": {},
}

SERVER_INFO = {
    "name": "calc",
    "version": "1.0.0",
}

TOOLS = [
    {
        "name": "add",
        "description": "计算两数之和 (a + b)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "number", "description": "第一个数"},
                "b": {"type": "number", "description": "第二个数"},
            },
            "required": ["a", "b"],
        },
    },
    {
        "name": "multiply",
        "description": "计算两数之积 (a * b)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "number", "description": "第一个数"},
                "b": {"type": "number", "description": "第二个数"},
            },
            "required": ["a", "b"],
        },
    },
    {
        "name": "echo",
        "description": "回显输入的文本",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要回显的文本内容"},
            },
            "required": ["text"],
        },
    },
]


def handle_initialize(params: dict[str, Any]) -> dict[str, Any]:
    requested_version = params.get("protocolVersion", PROTOCOL_VERSION)
    return {
        "protocolVersion": requested_version,
        "capabilities": SERVER_CAPABILITIES,
        "serverInfo": SERVER_INFO,
    }


def handle_call_tool(params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    args = params.get("arguments") or {}

    try:
        if name == "add":
            a = float(args["a"])
            b = float(args["b"])
            val = a + b
            res_str = str(int(val) if val.is_integer() else val)
            return {
                "content": [{"type": "text", "text": res_str}],
                "isError": False,
            }
        elif name == "multiply":
            a = float(args["a"])
            b = float(args["b"])
            val = a * b
            res_str = str(int(val) if val.is_integer() else val)
            return {
                "content": [{"type": "text", "text": res_str}],
                "isError": False,
            }
        elif name == "echo":
            text = str(args.get("text", ""))
            return {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            }
        else:
            return {
                "content": [{"type": "text", "text": f"未知工具: {name}"}],
                "isError": True,
            }
    except Exception as exc:
        return {
            "content": [{"type": "text", "text": f"工具执行异常: {exc}"}],
            "isError": True,
        }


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

        # 通知（无 id）不需要返回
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
            # -32601 Method not found
            resp["error"] = {"code": -32601, "message": f"Method not found: {method}"}

        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
