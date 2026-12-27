"""stub LLM：可编程返回 content / tool_calls / usage，并记录调用入参。

用于 `test_loop.py` / `test_runner.py` / `test_cli.py` 的确定性测试；
也可配合 `LLMClient(http_client=...)` 的 MockTransport 验证真实 HTTP 路径。
"""
from __future__ import annotations

from typing import Any

from agent_runtime.llm import ChatCompletionResponse, LLMError, ToolCall, ToolCallFunction, Usage


def make_tool_call(call_id: str, name: str, arguments: str) -> ToolCall:
    """构造一个原生 tool_call 对象。"""
    return ToolCall(
        id=call_id,
        type="function",
        function=ToolCallFunction(name=name, arguments=arguments),
    )


def make_response(
    *,
    content: str | None = None,
    tool_calls: list[ToolCall] | None = None,
    finish_reason: str | None = None,
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    model: str = "qwen3-0.6b",
) -> ChatCompletionResponse:
    """构造一次 ChatCompletionResponse。"""
    return ChatCompletionResponse(
        content=content,
        tool_calls=list(tool_calls or []),
        finish_reason=finish_reason,
        usage=Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
        model=model,
    )


_SUMMARY_MARKER = "对话压缩助手"


class StubLLM:
    """按脚本逐次返回响应的 LLM 替身。

    - `responses`: 主循环每轮响应（`ChatCompletionResponse` 或 `Exception`）
    - `summary_responses`: 收到摘要请求（system 含「对话压缩助手」）时的响应或异常
    - 脚本耗尽后重复最后一项（若为异常则持续抛出）
    """

    def __init__(
        self,
        responses: list[ChatCompletionResponse | Exception],
        summary_responses: list[ChatCompletionResponse | Exception] | None = None,
    ) -> None:
        self.responses = list(responses)
        self.summary_responses = list(summary_responses) if summary_responses is not None else []
        self.calls: list[dict[str, Any]] = []
        self.summary_calls: list[dict[str, Any]] = []

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        model: str,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        temperature: float | None = None,
        stream: bool = False,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        timeout_s: float | None = None,
    ) -> ChatCompletionResponse:
        """模拟 OpenAI 兼容调用；按脚本返回或抛出 LLMError。"""
        record = {
            "messages": [dict(m) for m in messages],
            "model": model,
            "tools": tools,
            "tool_choice": tool_choice,
            "temperature": temperature,
            "stream": stream,
            "trace_id": trace_id,
            "parent_span_id": parent_span_id,
            "timeout_s": timeout_s,
        }
        is_summary = bool(
            messages
            and isinstance(messages[0].get("content"), str)
            and _SUMMARY_MARKER in str(messages[0]["content"])
        )
        if is_summary:
            self.summary_calls.append(record)
            script = self.summary_responses
        else:
            self.calls.append(record)
            script = self.responses

        if not script:
            raise AssertionError("StubLLM 响应脚本耗尽，未准备足够的响应")
        index = len(self.calls) - 1 if not is_summary else len(self.summary_calls) - 1
        item = script[min(index, len(script) - 1)]
        if isinstance(item, Exception):
            if isinstance(item, LLMError):
                raise item
            raise LLMError(str(item))
        return item
