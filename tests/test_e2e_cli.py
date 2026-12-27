"""端到端集成测试：真实 HTTP 网关 stub + 真实 stdio MCP（calc）+ `agent run` CLI。

覆盖 BOUNDARY 的「`agent run "<task>"` 一条命令跑通（stub 网关）」验收：
真实 `LLMClient`（httpx）→ 本地 stub OpenAI 兼容网关；真实 `mcp` SDK stdio 子进程 → calc_server.py；
PostgreSQL / Trace 落盘；`X-Trace-Id` 透传到网关。
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agent_runtime import cli
from agent_runtime.store.postgres import Store
from agent_runtime.trace import TraceWriter

REPO_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.e2e
CALC_SERVER = str(REPO_ROOT / "examples" / "mcp" / "calc_server.py")


from tests.conftest import TEST_DB_URL, TEST_SCHEMA
class _StubGateway:
    """最小 OpenAI 兼容网关：第 1 次返回 tool_calls，第 2 次返回最终答案。"""

    def __init__(
        self,
        tool_name: str = "calc__multiply",
        responses: list[dict[str, object]] | None = None,
    ) -> None:
        self.tool_name = tool_name
        self.custom_responses = responses
        self.requests: list[dict[str, object]] = []
        self.headers: list[dict[str, str]] = []
        self._lock = threading.Lock()
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:  # 静默访问日志
                return

            def do_POST(self) -> None:  # noqa: N802 - http.server 接口
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                with gateway._lock:
                    gateway.requests.append(body)
                    gateway.headers.append(dict(self.headers))
                    index = len(gateway.requests)
                if gateway.custom_responses is not None:
                    payload = gateway.custom_responses[min(index - 1, len(gateway.custom_responses) - 1)]
                elif index == 1:
                    payload = {
                        "id": "chatcmpl-1",
                        "model": body.get("model", "qwen3-0.6b"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_gw_1",
                                            "type": "function",
                                            "function": {
                                                "name": gateway.tool_name,
                                                "arguments": '{"a": 12, "b": 7}',
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 40, "completion_tokens": 11, "total_tokens": 51},
                    }
                else:
                    payload = {
                        "id": "chatcmpl-2",
                        "model": body.get("model", "qwen3-0.6b"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "12 与 7 的积是 84。"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 60, "completion_tokens": 9, "total_tokens": 69},
                    }
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def stub_gateway() -> _StubGateway:
    gateway = _StubGateway(tool_name="calc__multiply")
    gateway.start()
    try:
        yield gateway
    finally:
        gateway.stop()


def test_agent_run_cli_end_to_end_with_real_http_and_mcp(
    tmp_path: Path,
    stub_gateway: _StubGateway,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    trace_dir = tmp_path / "traces"
    cfg = tmp_path / "agent.toml"
    cfg.write_text(
        f'[server]\ndatabase_url = "{TEST_DB_URL}"\ndb_schema = "{TEST_SCHEMA}"\ntrace_dir = "{trace_dir}"\n'
        "[agent]\nuse_stream = false\n"
        "[gateway]\n"
        f'base_url = "{stub_gateway.base_url}"\n'
        'api_key_env = "AICODING_GATEWAY_KEY"\n'
        "[[mcp_servers]]\n"
        'name = "calc"\ntransport = "stdio"\n'
        f'command = "{__import__("sys").executable}"\n'
        f'args = ["{CALC_SERVER}"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("AICODING_GATEWAY_KEY", "fake-key")

    rc = cli.main(["run", "用计算器算出 12*7 然后总结", "--config", str(cfg)])
    captured = capsys.readouterr()

    assert rc == 0
    assert "12 与 7 的积是 84。" in captured.out
    assert "tool calc.multiply" in captured.err
    assert "status=ok" in captured.err

    # 真实 HTTPS 请求已发出且带 Bearer Key + X-Trace-Id
    assert len(stub_gateway.requests) == 2
    auth_values = {h.get("Authorization") for h in stub_gateway.headers}
    assert auth_values == {"Bearer fake-key"}
    first = stub_gateway.requests[0]
    assert first["model"] == "qwen3-0.6b"
    tools = first.get("tools") or []
    assert any(t["function"]["name"] == "calc__multiply" for t in tools)
    second_messages = stub_gateway.requests[1]["messages"]
    assert second_messages[-1]["role"] == "tool"
    assert second_messages[-1]["content"] == "84"

    # PostgreSQL 落盘：run + 2 turns + 1 tool_call
    async def _check_db() -> None:
        store = Store(TEST_DB_URL, schema=TEST_SCHEMA)
        try:
            records, total = await store.list_runs()
            assert total == 1
            run = records[0]
            assert run.status == "ok"
            assert run.final_answer == "12 与 7 的积是 84。"
            assert run.turns == 2
            assert run.tool_calls_count == 1
            assert run.input_tokens == 100 and run.output_tokens == 20
            detail = await store.get_run_detail(run.run_id)
            assert detail is not None
            assert len(detail.turns) == 2
            assert len(detail.tool_calls) == 1
            assert detail.tool_calls[0].tool == "multiply"
            assert detail.tool_calls[0].result_text == "84"
        finally:
            await store.close()

    asyncio.run(_check_db())

    # Trace：agent_run 根 + 2 llm + 1 tool，同一 trace_id，X-Trace-Id 与之一致
    writer = TraceWriter(trace_dir)
    events = [json.loads(line) for line in writer.path.read_text(encoding="utf-8").splitlines()]
    kinds = [e["kind"] for e in events]
    assert kinds.count("agent_run") == 1
    assert kinds.count("llm") == 2
    assert kinds.count("tool") == 1
    trace_ids = {e["trace_id"] for e in events}
    assert len(trace_ids) == 1
    trace_id = trace_ids.pop()
    assert trace_id.startswith("tr_")
    sent_trace_ids = {h.get("X-Trace-Id") for h in stub_gateway.headers}
    assert sent_trace_ids == {trace_id}
    root = next(e for e in events if e["kind"] == "agent_run")
    assert all(e["parent_id"] == root["span_id"] for e in events if e is not root)
    assert root["attrs"]["turns"] == 2 and root["attrs"]["tool_calls"] == 1


def test_agent_run_cli_deny_flow_end_to_end(
    tmp_path: Path,
    stub_gateway: _StubGateway,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--deny calc.multiply`：deny 工具被拒但 run 仍完成（模型收到 [tool denied]）。"""
    cfg = tmp_path / "agent.toml"
    cfg.write_text(
        f'[server]\ndatabase_url = "{TEST_DB_URL}"\ndb_schema = "{TEST_SCHEMA}"\ntrace_dir = "{tmp_path / "traces"}"\n'
        "[agent]\nuse_stream = false\n"
        "[gateway]\n"
        f'base_url = "{stub_gateway.base_url}"\n'
        "[[mcp_servers]]\n"
        'name = "calc"\ntransport = "stdio"\n'
        f'command = "{__import__("sys").executable}"\n'
        f'args = ["{CALC_SERVER}"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("AICODING_GATEWAY_KEY", "fake-key")

    rc = cli.main(["run", "算 12*7", "--config", str(cfg), "--deny", "calc.multiply"])
    captured = capsys.readouterr()

    assert rc == 0
    assert "12 与 7 的积是 84。" in captured.out
    assert "tool calc.multiply (denied" in captured.err
    second_messages = stub_gateway.requests[1]["messages"]
    assert "[tool denied]" in second_messages[-1]["content"]

    async def _check_db() -> None:
        store = Store(TEST_DB_URL, schema=TEST_SCHEMA)
        try:
            records, _ = await store.list_runs()
            detail = await store.get_run_detail(records[0].run_id)
            assert detail is not None
            assert detail.run.status == "ok"
            assert detail.tool_calls[0].denied is True
            assert detail.tool_calls[0].is_error is True
        finally:
            await store.close()

    asyncio.run(_check_db())


def test_agent_run_cli_react_text_protocol_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI `agent run` 在 react_text 降级协议下端到端完成。"""
    gateway = _StubGateway(
        responses=[
            {
                "id": "chatcmpl-rt-1",
                "model": "qwen3-0.6b",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": '{"tool": "calc.multiply", "arguments": {"a": 9, "b": 8}}',
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
            },
            {
                "id": "chatcmpl-rt-2",
                "model": "qwen3-0.6b",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": '{"final_answer": "9*8 的计算结果是 72。"}',
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 70, "completion_tokens": 15, "total_tokens": 85},
            },
        ]
    )
    gateway.start()
    try:
        trace_dir = tmp_path / "traces"
        cfg = tmp_path / "agent.toml"
        cfg.write_text(
            f'[server]\ndatabase_url = "{TEST_DB_URL}"\ndb_schema = "{TEST_SCHEMA}"\ntrace_dir = "{trace_dir}"\n'
            "[agent]\nuse_stream = false\ntool_protocol = \"react_text\"\n"
            "[gateway]\n"
            f'base_url = "{gateway.base_url}"\n'
            'api_key_env = "AICODING_GATEWAY_KEY"\n'
            "[[mcp_servers]]\n"
            'name = "calc"\ntransport = "stdio"\n'
            f'command = "{__import__("sys").executable}"\n'
            f'args = ["{CALC_SERVER}"]\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("AICODING_GATEWAY_KEY", "fake-key")

        rc = cli.main(["run", "算 9*8", "--config", str(cfg)])
        captured = capsys.readouterr()

        assert rc == 0
        assert "9*8 的计算结果是 72。" in captured.out
        assert "tool calc.multiply" in captured.err

        async def _check_db() -> None:
            store = Store(TEST_DB_URL, schema=TEST_SCHEMA)
            try:
                records, total = await store.list_runs()
                assert total == 1
                assert records[0].status == "ok"
                assert records[0].turns == 2
                assert records[0].tool_calls_count == 1
            finally:
                await store.close()

        asyncio.run(_check_db())

        writer = TraceWriter(trace_dir)
        events = [json.loads(line) for line in writer.path.read_text(encoding="utf-8").splitlines()]
        root = next(e for e in events if e["kind"] == "agent_run")
        assert root["attrs"]["protocol"] == "react_text"
    finally:
        gateway.stop()

