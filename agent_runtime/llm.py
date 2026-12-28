"""OpenAI 兼容 Chat Completions 客户端（httpx，支持非流式与 SSE 流式聚合）。

公开接口：`LLMClient`、`LLMError`、`ChatCompletionResponse`、`ToolCall`、`Usage`。
只依赖 `httpx`、`pydantic` 与标准库；通过 `X-Trace-Id` 传递 trace 上下文。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Mapping

import httpx
from pydantic import BaseModel, ConfigDict, Field

def _unwrap_payload(data):
    """兼容统一包络与旧版原生响应（独立进程/部署场景无需额外 PYTHONPATH）。"""
    if isinstance(data, dict) and {"code", "message", "data", "trace_id"}.issubset(data.keys()):
        return data["data"]
    return data


logger = logging.getLogger(__name__)


class LLMError(Exception):
    """LLM 请求失败、网络超时或网关返回非 200 错误。"""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        response_body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.response_body = response_body

    def __str__(self) -> str:
        if self.status_code is not None:
            return f"{self.message} (status_code={self.status_code})"
        return self.message


class ToolCallFunction(BaseModel):
    """工具调用函数名与 JSON 字符串参数。"""

    model_config = ConfigDict(extra="ignore")

    name: str = ""
    arguments: str = ""


class ToolCall(BaseModel):
    """模型输出的原生工具调用项。"""

    model_config = ConfigDict(extra="ignore")

    id: str
    type: str = "function"
    function: ToolCallFunction


class Usage(BaseModel):
    """Token 用量统计。"""

    model_config = ConfigDict(extra="ignore")

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatCompletionResponse(BaseModel):
    """单轮 Chat Completion 聚合响应。"""

    model_config = ConfigDict(extra="ignore")

    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: Usage = Field(default_factory=Usage)
    model: str | None = None

    def to_assistant_message(self) -> dict[str, Any]:
        """转换为符合 OpenAI 规范的 assistant 消息字典。"""
        msg: dict[str, Any] = {
            "role": "assistant",
            "content": self.content,
        }
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": tc.type,
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in self.tool_calls
            ]
        return msg


class LLMClient:
    """基于 httpx 的 OpenAI 兼容 Chat Completions 客户端。"""

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout_s: float = 120.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout_s = timeout_s
        self._external_client = http_client
        self._client: httpx.AsyncClient | None = http_client

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self.timeout_s)
        return self._client

    async def aclose(self) -> None:
        """关闭内部持有的 HTTP 客户端连接（若由外部注入则不主动关闭）。"""
        if self._external_client is None and self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def _build_headers(
        self, trace_id: str | None = None, parent_span_id: str | None = None
    ) -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if trace_id:
            headers["X-Trace-Id"] = trace_id
        if parent_span_id:
            headers["X-Parent-Span-Id"] = parent_span_id
        return headers

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        model: str,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        stream: bool = False,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        timeout_s: float | None = None,
    ) -> ChatCompletionResponse:
        """发起 Chat Completion 请求，支持非流式与 SSE 流式自动聚合。

        输入：
            messages: OpenAI 消息列表
            model: 模型标识符
            tools: 可选的 OpenAI tools 列表
            tool_choice: 可选的 tool_choice（"auto", "none", {"type": "function", ...}）
            temperature: 采样温度
            stream: 是否使用 SSE 流式传输并在客户端聚合
            trace_id: 分布式追踪 ID（注入 X-Trace-Id）
            timeout_s: 单次请求超时覆盖（秒）

        输出：
            ChatCompletionResponse 聚合对象

        副作用：
            向网关发起 HTTP 请求；失败抛出 LLMError。
        """
        endpoint = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": stream,
        }
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = tools
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice
        if temperature is not None:
            payload["temperature"] = temperature

        headers = self._build_headers(trace_id=trace_id, parent_span_id=parent_span_id)
        req_timeout = timeout_s if timeout_s is not None else self.timeout_s
        client = await self._get_client()

        if stream:
            return await self._chat_completion_stream(
                client=client,
                endpoint=endpoint,
                payload=payload,
                headers=headers,
                timeout_s=req_timeout,
            )
        return await self._chat_completion_sync(
            client=client,
            endpoint=endpoint,
            payload=payload,
            headers=headers,
            timeout_s=req_timeout,
        )

    async def _chat_completion_sync(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout_s: float,
    ) -> ChatCompletionResponse:
        try:
            resp = await client.post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=timeout_s,
            )
        except httpx.TimeoutException as exc:
            raise LLMError(f"LLM request timed out after {timeout_s}s") from exc
        except httpx.RequestError as exc:
            raise LLMError(f"LLM request network error: {exc}") from exc

        if resp.status_code != 200:
            raise LLMError(
                f"LLM gateway returned error HTTP {resp.status_code}",
                status_code=resp.status_code,
                response_body=resp.text,
            )

        try:
            data = resp.json()
        except Exception as exc:
            raise LLMError(
                "LLM gateway returned non-JSON response",
                status_code=resp.status_code,
                response_body=resp.text,
            ) from exc

        return self._parse_json_response(data)

    async def _chat_completion_stream(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout_s: float,
    ) -> ChatCompletionResponse:
        headers = dict(headers)
        headers["Accept"] = "text/event-stream"

        try:
            async with client.stream(
                "POST",
                endpoint,
                json=payload,
                headers=headers,
                timeout=timeout_s,
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    text = body.decode("utf-8", errors="replace")
                    raise LLMError(
                        f"LLM gateway returned error HTTP {resp.status_code}",
                        status_code=resp.status_code,
                        response_body=text,
                    )

                return await self._aggregate_sse_stream(resp)
        except httpx.TimeoutException as exc:
            raise LLMError(f"LLM stream request timed out after {timeout_s}s") from exc
        except httpx.RequestError as exc:
            raise LLMError(f"LLM stream network error: {exc}") from exc

    async def _aggregate_sse_stream(self, resp: httpx.Response) -> ChatCompletionResponse:
        content_parts: list[str] = []
        finish_reason: str | None = None
        model_name: str | None = None
        usage: Usage = Usage()

        # 按 index 聚合 tool_calls: index -> {"id": str, "name": str, "args": list[str]}
        tool_calls_map: dict[int, dict[str, Any]] = {}

        async for raw_line in resp.aiter_lines():
            line = raw_line.strip()
            if not line:
                continue
            if not line.startswith("data:"):
                continue

            data_str = line[len("data:") :].strip()
            if not data_str:
                continue
            if data_str == "[DONE]":
                break

            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                logger.warning("忽略无法解析的 SSE chunk: %r", line)
                continue

            if not isinstance(chunk, dict):
                continue

            if "model" in chunk and chunk["model"]:
                model_name = str(chunk["model"])

            if "usage" in chunk and isinstance(chunk["usage"], dict):
                u = chunk["usage"]
                usage.prompt_tokens = int(u.get("prompt_tokens", usage.prompt_tokens))
                usage.completion_tokens = int(u.get("completion_tokens", usage.completion_tokens))
                usage.total_tokens = int(u.get("total_tokens", usage.total_tokens))

            choices = chunk.get("choices", [])
            if not choices or not isinstance(choices, list):
                continue

            first_choice = choices[0]
            if not isinstance(first_choice, dict):
                continue

            if first_choice.get("finish_reason"):
                finish_reason = str(first_choice["finish_reason"])

            delta = first_choice.get("delta")
            if not delta or not isinstance(delta, dict):
                continue

            if delta.get("content"):
                content_parts.append(str(delta["content"]))

            delta_tools = delta.get("tool_calls")
            if delta_tools and isinstance(delta_tools, list):
                for tc in delta_tools:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index", 0)
                    if idx not in tool_calls_map:
                        tool_calls_map[idx] = {
                            "id": tc.get("id") or f"call_{idx}",
                            "type": tc.get("type", "function"),
                            "name": "",
                            "args": [],
                        }
                    entry = tool_calls_map[idx]
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    if tc.get("type"):
                        entry["type"] = tc["type"]

                    fn = tc.get("function")
                    if fn and isinstance(fn, dict):
                        if fn.get("name"):
                            entry["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            entry["args"].append(str(fn["arguments"]))

        final_content = "".join(content_parts) if content_parts else None
        final_tool_calls: list[ToolCall] = []
        for idx in sorted(tool_calls_map.keys()):
            entry = tool_calls_map[idx]
            final_tool_calls.append(
                ToolCall(
                    id=entry["id"],
                    type=entry.get("type", "function"),
                    function=ToolCallFunction(
                        name=entry["name"],
                        arguments="".join(entry["args"]),
                    ),
                )
            )

        return ChatCompletionResponse(
            content=final_content,
            tool_calls=final_tool_calls,
            finish_reason=finish_reason,
            usage=usage,
            model=model_name,
        )

    def _parse_json_response(self, data: dict[str, Any]) -> ChatCompletionResponse:
        choices = data.get("choices", [])
        if not choices or not isinstance(choices, list):
            raise LLMError(f"LLM response missing choices: {data!r}")

        first_choice = choices[0]
        msg = first_choice.get("message", {})
        content = msg.get("content")
        finish_reason = first_choice.get("finish_reason")

        raw_tool_calls = msg.get("tool_calls") or []
        tool_calls: list[ToolCall] = []
        for tc in raw_tool_calls:
            if not isinstance(tc, dict):
                continue
            fn_data = tc.get("function", {})
            tool_calls.append(
                ToolCall(
                    id=tc.get("id", ""),
                    type=tc.get("type", "function"),
                    function=ToolCallFunction(
                        name=fn_data.get("name", ""),
                        arguments=fn_data.get("arguments", ""),
                    ),
                )
            )

        usage_data = data.get("usage", {})
        usage = Usage(
            prompt_tokens=int(usage_data.get("prompt_tokens", 0)),
            completion_tokens=int(usage_data.get("completion_tokens", 0)),
            total_tokens=int(usage_data.get("total_tokens", 0)),
        )

        return ChatCompletionResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
            model=data.get("model"),
        )
