"""ReAct 循环的纯函数辅助：回调调用、输出解析、Prompt 构造与工具执行。"""

from __future__ import annotations

import inspect
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from agent_runtime.loop_types import (
    REACT_TEXT_SYSTEM_PROMPT,
    ToolCallInfo,
    _DENIED_TEMPLATE,
    _JSON_DECODER,
    _REACT_RETRY_HINT,
)
from agent_runtime.policy import ToolPolicy

logger = logging.getLogger(__name__)



async def _invoke(callback: Callable[[Any], Any] | None, payload: Any) -> None:
    """调用回调（兼容同步/异步），回调异常只记 warning 不中断循环。"""
    if callback is None:
        return
    try:
        result = callback(payload)
        if inspect.isawaitable(result):
            await result
    except Exception as exc:  # noqa: BLE001 - 观测回调不能打断 run
        logger.warning("loop 回调执行失败（忽略）: %s", exc)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """从自由文本中容错提取第一个 JSON 对象。"""
    if not isinstance(text, str) or not text.strip():
        return None
    stripped = text.strip()
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    fence = re.search(r"```(?:json)?\s*(.*?)```", stripped, flags=re.DOTALL)
    candidates = [fence.group(1)] if fence else []
    candidates.append(stripped)
    for candidate in candidates:
        start = candidate.find("{")
        while start != -1:
            try:
                parsed, _ = _JSON_DECODER.raw_decode(candidate[start:])
            except json.JSONDecodeError:
                start = candidate.find("{", start + 1)
                continue
            if isinstance(parsed, dict):
                return parsed
            start = candidate.find("{", start + 1)
    return None


def _parse_arguments(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    """解析模型返回的工具参数 JSON 字符串；失败返回 (None, 错误说明)。"""
    if not raw or not raw.strip():
        return {}, None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON arguments: {exc}"
    if not isinstance(parsed, dict):
        return None, f"arguments must be a JSON object, got {type(parsed).__name__}"
    return parsed, None


def _build_react_text_prompt(openai_tools: list[dict[str, Any]]) -> str:
    lines = [REACT_TEXT_SYSTEM_PROMPT]
    for tool in openai_tools:
        fn = tool.get("function", {})
        name = fn.get("name", "")
        description = fn.get("description", "")
        parameters = json.dumps(fn.get("parameters", {}), ensure_ascii=False)
        canonical = tool.get("canonical_name") or name
        lines.append(f"- {canonical}: {description} parameters={parameters}")
    return "\n".join(lines)


def _resolve_model_name(tools: Any, model_name: str) -> Any | None:
    """工具提供者按模型侧名称反查绑定（兼容 resolve / resolve_tool 两种命名）。"""
    for attr in ("resolve", "resolve_tool"):
        resolver = getattr(tools, attr, None)
        if callable(resolver):
            return resolver(model_name)
    return None


def _openai_tool_list(tools: Any) -> list[dict[str, Any]]:
    """从注入的工具提供者导出 OpenAI tools，并附带可读全限定名。"""
    raw = tools.get_tools() if hasattr(tools, "get_tools") else []
    result: list[dict[str, Any]] = []
    for item in raw or []:
        tool = dict(item)
        name = tool.get("function", {}).get("name", "")
        binding = _resolve_model_name(tools, name)
        if binding is not None:
            tool["canonical_name"] = f"{binding.server}.{binding.tool}"
        result.append(tool)
    return result


class _Executor:
    """工具解析与调用适配（工具提供者 + 工具执行器）。"""

    def __init__(self, tools: Any, executor: Any | None) -> None:
        self.tools = tools
        self.executor = executor if executor is not None else tools

    def resolve_model_name(self, model_name: str) -> Any | None:
        return _resolve_model_name(self.tools, model_name)

    def resolve_canonical(self, server: str, tool: str) -> Any | None:
        if hasattr(self.tools, "resolve_canonical"):
            return self.tools.resolve_canonical(server, tool)
        return None

    async def call(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        timeout_s: float,
    ) -> tuple[str, bool]:
        try:
            if hasattr(self.executor, "call_tool"):
                outcome = self.executor.call_tool(server, tool, arguments, timeout_s)
            else:  # pragma: no cover - 明确报错便于发现注入错误
                raise TypeError("注入的工具执行器缺少 call_tool 方法")
            if inspect.isawaitable(outcome):
                outcome = await outcome
            text, is_error = outcome
            return str(text), bool(is_error)
        except Exception as exc:  # noqa: BLE001 - 工具异常一律转成模型可见错误
            logger.warning("工具 %s.%s 执行异常: %s", server, tool, exc)
            return f"[tool error] Tool '{server}.{tool}' failed: {exc}", True


async def _execute_tool_call(
    *,
    turn_index: int,
    call_id: str,
    model_name: str,
    raw_arguments: str,
    executor: _Executor,
    policy: ToolPolicy,
    timeout_s: float,
    canonical: tuple[str, str] | None = None,
) -> tuple[dict[str, Any], ToolCallInfo]:
    """执行单个工具调用：解析参数 → 查绑定 → 权限判定 → 调用/拒绝 → 观测记录。

    返回 `(assistant 侧 tool_call 记录, ToolCallInfo)`；任何错误都转成模型可见文本。
    """
    start = time.perf_counter()
    binding = None
    if canonical is not None:
        binding = executor.resolve_canonical(canonical[0], canonical[1])
    if binding is None and canonical is None:
        binding = executor.resolve_model_name(model_name)

    if binding is None:
        server, tool = canonical if canonical is not None else (model_name, model_name)
        text = (
            f"[tool error] Unknown tool '{model_name}'. "
            "Available tools are listed in the tool definitions."
        )
        elapsed = (time.perf_counter() - start) * 1000.0
        info = ToolCallInfo(
            turn_index=turn_index,
            call_id=call_id,
            server=server,
            tool=tool,
            arguments_json=raw_arguments or "{}",
            result_text=text,
            is_error=True,
            denied=False,
            latency_ms=elapsed,
            status="error",
            error="unknown_tool",
        )
        tool_call = _assistant_tool_call(call_id, model_name, raw_arguments)
        return tool_call, info

    server, tool = binding.server, binding.tool
    arguments, parse_error = _parse_arguments(raw_arguments)
    if parse_error is not None:
        text = f"[tool error] Tool '{server}.{tool}' invalid arguments: {parse_error}"
        elapsed = (time.perf_counter() - start) * 1000.0
        info = ToolCallInfo(
            turn_index=turn_index,
            call_id=call_id,
            server=server,
            tool=tool,
            arguments_json=raw_arguments or "",
            result_text=text,
            is_error=True,
            denied=False,
            latency_ms=elapsed,
            status="error",
            error=parse_error,
        )
        tool_call = _assistant_tool_call(call_id, binding.model_name, raw_arguments)
        return tool_call, info

    decision = policy.decide(server, tool)
    if not decision.allowed:
        text = _DENIED_TEMPLATE.format(server=server, tool=tool)
        elapsed = (time.perf_counter() - start) * 1000.0
        info = ToolCallInfo(
            turn_index=turn_index,
            call_id=call_id,
            server=server,
            tool=tool,
            arguments_json=json.dumps(arguments, ensure_ascii=False),
            result_text=text,
            is_error=True,
            denied=True,
            latency_ms=elapsed,
            status="error",
            error=f"denied: {decision.reason}",
        )
        tool_call = _assistant_tool_call(call_id, binding.model_name, raw_arguments)
        return tool_call, info

    text, is_error = await executor.call(server, tool, arguments, timeout_s)
    elapsed = (time.perf_counter() - start) * 1000.0
    info = ToolCallInfo(
        turn_index=turn_index,
        call_id=call_id,
        server=server,
        tool=tool,
        arguments_json=json.dumps(arguments, ensure_ascii=False),
        result_text=text,
        is_error=bool(is_error),
        denied=False,
        latency_ms=elapsed,
        status="error" if is_error else "ok",
        error=None if not is_error else (text[:500] if text else "tool_error"),
    )
    tool_call = _assistant_tool_call(call_id, binding.model_name, raw_arguments)
    return tool_call, info


def _assistant_tool_call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }

