#!/usr/bin/env python3
"""标准库最小 MCP stdio server：受控执行测试命令（供上层委托测试沙箱）。

工具：
- run_tests(workdir, command="pytest -q", timeout_s=60)
  在指定工作目录内以子进程执行白名单测试命令（pytest / python / python3 / unittest），
  不使用 shell、拒绝元字符与 `..`，返回 JSON 文本：
  {"status": "passed|failed|skipped", "exit_code": int, "command": str, "output": str}
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2024-11-05"

SERVER_CAPABILITIES = {"tools": {}}
SERVER_INFO = {"name": "test_runner", "version": "1.0.0"}

_ALLOWED_COMMANDS = {"pytest", "python", "python3", "unittest"}
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_./:=@-]+$")
_MAX_OUTPUT_CHARS = 8000

TOOLS = [
    {
        "name": "run_tests",
        "description": "在指定工作目录中执行测试命令（pytest -q 等），返回 JSON 结果",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workdir": {"type": "string", "description": "测试工作目录绝对路径"},
                "command": {
                    "type": "string",
                    "description": "测试命令，默认 pytest -q（仅允许 pytest/python/python3/unittest）",
                    "default": "pytest -q",
                },
                "timeout_s": {"type": "number", "description": "超时秒数，默认 60", "default": 60},
            },
            "required": ["workdir"],
        },
    },
]


def _parse_command(raw: Any) -> list[str]:
    if isinstance(raw, list):
        tokens = [str(item) for item in raw]
    else:
        text = str(raw or "pytest -q").strip()
        tokens = text.split()
    if not tokens:
        raise ValueError("测试命令不能为空")
    head = Path(tokens[0]).name
    if head not in _ALLOWED_COMMANDS:
        raise ValueError(f"不允许执行该命令: {tokens[0]}")
    for token in tokens[1:]:
        if token == "-c" or token.startswith("-c"):
            raise ValueError(f"测试命令参数非法（禁止 -c 代码注入）: {token!r}")
        if not _SAFE_TOKEN_RE.match(token) or ".." in token:
            raise ValueError(f"测试命令参数非法: {token!r}")
    return tokens


def _resolve_executable(tokens: list[str]) -> list[str]:
    head = Path(tokens[0]).name
    rest = tokens[1:]
    if head == "pytest":
        pytest_bin = shutil.which("pytest")
        if pytest_bin:
            return [pytest_bin, *rest]
        return [sys.executable, "-m", "pytest", *rest]
    if head in {"python", "python3"}:
        return [sys.executable, *rest]
    if head == "unittest":
        return [sys.executable, "-m", "unittest", *rest]
    raise ValueError(f"不允许执行该命令: {tokens[0]}")


def run_tests(args: dict[str, Any]) -> dict[str, Any]:
    workdir_raw = str(args.get("workdir") or "").strip()
    if not workdir_raw:
        return {"status": "skipped", "exit_code": -1, "command": "", "output": "缺少 workdir"}
    workdir = Path(workdir_raw).resolve()
    if not workdir.is_dir():
        return {
            "status": "skipped",
            "exit_code": -1,
            "command": "",
            "output": f"工作目录不存在: {workdir}",
        }
    try:
        tokens = _parse_command(args.get("command"))
        cmd = _resolve_executable(tokens)
    except ValueError as exc:
        return {"status": "failed", "exit_code": -2, "command": str(args.get("command")), "output": str(exc)}
    try:
        timeout_s = float(args.get("timeout_s") or 60)
    except (TypeError, ValueError):
        timeout_s = 60.0
    timeout_s = max(1.0, min(timeout_s, 300.0))

    env = os.environ.copy()
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    # 让 `pytest` 可执行文件也能导入 workdir 下的项目模块（等价于 python -m pytest 的 sys.path[0]）
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{workdir}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(workdir)
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(workdir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            timeout=timeout_s,
            check=False,
        )
        output = (proc.stdout or b"").decode("utf-8", errors="replace")
        exit_code = int(proc.returncode)
        if len(output) > _MAX_OUTPUT_CHARS:
            output = output[:_MAX_OUTPUT_CHARS] + "\n…（输出已截断）"
        return {
            "status": "passed" if exit_code == 0 else "failed",
            "exit_code": exit_code,
            "command": " ".join(tokens),
            "output": output,
        }
    except subprocess.TimeoutExpired as exc:
        raw = exc.stdout or b""
        output = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        return {
            "status": "failed",
            "exit_code": -1,
            "command": " ".join(tokens),
            "output": f"测试超时（>{timeout_s}s）\n{output}"[:_MAX_OUTPUT_CHARS],
        }
    except FileNotFoundError as exc:
        return {
            "status": "skipped",
            "exit_code": -1,
            "command": " ".join(tokens),
            "output": f"测试命令不可用: {exc}",
        }
    except Exception as exc:  # noqa: BLE001 - 统一收敛为失败结果
        return {
            "status": "failed",
            "exit_code": -1,
            "command": " ".join(tokens),
            "output": f"测试执行异常: {exc}",
        }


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
    if name != "run_tests":
        return {"content": [{"type": "text", "text": f"未知工具: {name}"}], "isError": True}
    result = run_tests(args if isinstance(args, dict) else {})
    return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}], "isError": False}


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
