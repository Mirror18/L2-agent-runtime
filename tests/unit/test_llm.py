"""LLM 客户端（OpenAI 兼容，非流式 + SSE 流式聚合）单元测试。"""
from __future__ import annotations

import json
import httpx
import pytest

from agent_runtime.llm import LLMClient, LLMError, ChatCompletionResponse


@pytest.mark.asyncio
async def test_sync_chat_completion_text() -> None:
    captured_headers: dict[str, str] = {}
    captured_body: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(request.headers)
        captured_body.update(json.loads(request.read()))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "model": "qwen3-0.6b",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "你好，我是助手。"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = LLMClient(
            base_url="http://mock-gateway/v1",
            api_key="test-key",
            http_client=http_client,
        )
        resp = await client.chat_completion(
            messages=[{"role": "user", "content": "你好"}],
            model="qwen3-0.6b",
            trace_id="tr_1234567890abcdef",
        )

    assert resp.content == "你好，我是助手。"
    assert resp.finish_reason == "stop"
    assert resp.tool_calls == []
    assert resp.usage.prompt_tokens == 12
    assert resp.usage.completion_tokens == 8
    assert resp.usage.total_tokens == 20
    assert captured_headers.get("authorization") == "Bearer test-key"
    assert captured_headers.get("x-trace-id") == "tr_1234567890abcdef"
    assert captured_body["model"] == "qwen3-0.6b"


@pytest.mark.asyncio
async def test_sync_chat_completion_tool_calls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-2",
                "model": "qwen3-0.6b",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_abc123",
                                    "type": "function",
                                    "function": {
                                        "name": "calc__add",
                                        "arguments": '{"a": 12, "b": 7}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 25, "completion_tokens": 15, "total_tokens": 40},
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = LLMClient(base_url="http://mock-gateway/v1", http_client=http_client)
        resp = await client.chat_completion(
            messages=[{"role": "user", "content": "12+7等于几"}],
            model="qwen3-0.6b",
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "calc__add",
                        "parameters": {"type": "object", "properties": {"a": {}, "b": {}}},
                    },
                }
            ],
        )

    assert resp.content is None
    assert resp.finish_reason == "tool_calls"
    assert len(resp.tool_calls) == 1
    tc = resp.tool_calls[0]
    assert tc.id == "call_abc123"
    assert tc.function.name == "calc__add"
    assert tc.function.arguments == '{"a": 12, "b": 7}'

    # 验证转换为 assistant 消息
    msg = resp.to_assistant_message()
    assert msg["role"] == "assistant"
    assert msg["content"] is None
    assert len(msg["tool_calls"]) == 1
    assert msg["tool_calls"][0]["function"]["name"] == "calc__add"


@pytest.mark.asyncio
async def test_stream_chat_completion_aggregate() -> None:
    chunks = [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "结果"}}]},
        {"choices": [{"index": 0, "delta": {"content": "是 84。"}}, {"finish_reason": "stop"}]},
        {
            "choices": [{"index": 0, "delta": {}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16},
        },
    ]

    def sse_lines() -> str:
        lines = []
        for c in chunks:
            lines.append(f"data: {json.dumps(c)}\n\n")
        lines.append("data: [DONE]\n\n")
        return "".join(lines)

    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(request.headers)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=sse_lines(),
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = LLMClient(base_url="http://mock-gateway/v1", http_client=http_client)
        resp = await client.chat_completion(
            messages=[{"role": "user", "content": "12*7"}],
            model="qwen3-0.6b",
            stream=True,
            trace_id="tr_stream_98765",
        )

    assert resp.content == "结果是 84。"
    assert resp.tool_calls == []
    assert resp.usage.prompt_tokens == 10
    assert resp.usage.completion_tokens == 6
    assert resp.usage.total_tokens == 16
    assert captured_headers.get("x-trace-id") == "tr_stream_98765"


@pytest.mark.asyncio
async def test_stream_chat_completion_tool_calls_chunk_aggregation() -> None:
    # 模拟 tool_calls 碎片化返回：先推 id + name，再分块推 arguments
    chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_chunk_1",
                                "type": "function",
                                "function": {"name": "calc__multiply", "arguments": '{"a":'},
                            }
                        ],
                    },
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": " 12, "},
                            }
                        ]
                    },
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": '"b": 7}'},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    ]

    def sse_lines() -> str:
        lines = []
        for c in chunks:
            lines.append(f"data: {json.dumps(c)}\n\n")
        lines.append("data: [DONE]\n\n")
        return "".join(lines)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse_lines())

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = LLMClient(base_url="http://mock-gateway/v1", http_client=http_client)
        resp = await client.chat_completion(
            messages=[{"role": "user", "content": "计算 12*7"}],
            model="qwen3-0.6b",
            stream=True,
        )

    assert resp.content is None
    assert resp.finish_reason == "tool_calls"
    assert len(resp.tool_calls) == 1
    tc = resp.tool_calls[0]
    assert tc.id == "call_chunk_1"
    assert tc.function.name == "calc__multiply"
    assert tc.function.arguments == '{"a": 12, "b": 7}'


@pytest.mark.asyncio
async def test_llm_error_status_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = LLMClient(base_url="http://mock-gateway/v1", http_client=http_client)
        with pytest.raises(LLMError) as exc_info:
            await client.chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model="qwen3-0.6b",
                stream=False,
            )

    assert exc_info.value.status_code == 401
    assert "401" in str(exc_info.value)


@pytest.mark.asyncio
async def test_llm_timeout_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = LLMClient(base_url="http://mock-gateway/v1", http_client=http_client)
        with pytest.raises(LLMError) as exc_info:
            await client.chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model="qwen3-0.6b",
            )

    assert "timed out" in str(exc_info.value).lower()
