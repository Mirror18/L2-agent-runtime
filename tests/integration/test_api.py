"""HTTP API 接口测试（TestClient 测试 /healthz、/v1/runs、/v1/runs/{id}、Trace 契约）。

验收点对齐 task_plan.md P5 与 ARCHITECTURE.md §3.8：
- /healthz 返回 200 {"status": "ok"}
- POST /v1/runs：200 返回完整结果（含 status=error 时的 200 与 422 校验失败）
- GET /v1/runs/{id}：200 返回运行详情；未知 ID 返回 404 code="run_not_found"
- GET /v1/runs：分页列表与 status 过滤
- Trace 三类事件：共享 trace_id、parent_id 指向 agent_run
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent_runtime.api.app import create_app
from agent_runtime.config import AppConfig
from agent_runtime.llm import LLMError
from agent_runtime.mcp.manager import MCPManager
from agent_runtime.runner import RunService
from agent_runtime.store.postgres import Store
from agent_runtime.trace import TraceWriter
from tests.stubs.llm import StubLLM, make_response, make_tool_call

REPO_ROOT = Path(__file__).resolve().parents[2]
CALC_SERVER = str(REPO_ROOT / "examples" / "mcp" / "calc_server.py")


from tests.conftest import TEST_DB_URL, TEST_SCHEMA
def _test_config(tmp_path: Path) -> AppConfig:
    return AppConfig.model_validate(
        {
            "server": {
                "database_url": TEST_DB_URL,
                "db_schema": TEST_SCHEMA,
                "trace_dir": str(tmp_path / "test_traces"),
            },
            "agent": {
                "model": "qwen3-0.6b",
                "use_stream": False,
                "context_window_tokens": 100000,
            },
            "gateway": {"base_url": "http://127.0.0.1:8100/v1"},
            "policy": {"default_allow": ["*"], "default_deny": []},
            "mcp_servers": [
                {
                    "name": "calc",
                    "transport": "stdio",
                    "enabled": True,
                    "command": sys.executable,
                    "args": [CALC_SERVER],
                }
            ],
        }
    )


def _build_service(
    config: AppConfig,
    llm: Any,
) -> tuple[RunService, Store, TraceWriter]:
    store = Store(TEST_DB_URL, schema=TEST_SCHEMA)
    trace = TraceWriter(config.server.trace_dir)
    manager = MCPManager(
        config.mcp_servers,
        connect_timeout_s=config.agent.connect_timeout_s,
        tool_timeout_s=config.agent.tool_timeout_s,
        tool_output_max_chars=config.agent.tool_output_max_chars,
    )
    service = RunService(config, store, trace, llm, manager)
    service._owns_store = True
    return service, store, trace


def test_healthz() -> None:
    """GET /healthz 返回 200 {"status": "ok"}。"""
    app = create_app()
    with TestClient(app) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


def test_create_run_and_get_detail_success(tmp_path: Path) -> None:
    """POST /v1/runs 执行成功并可通过 GET /v1/runs/{id} 查询详情。"""
    cfg = _test_config(tmp_path)
    llm = StubLLM(
        [
            make_response(
                tool_calls=[
                    make_tool_call("call_add_1", "calc__add", json.dumps({"a": 10, "b": 25}))
                ],
                prompt_tokens=30,
                completion_tokens=15,
            ),
            make_response(content="10 + 25 = 35", prompt_tokens=50, completion_tokens=10),
        ]
    )
    service, store, trace = _build_service(cfg, llm)
    app = create_app(config=cfg, store=store, service=service)

    with TestClient(app) as client:
        # 1. POST /v1/runs
        post_resp = client.post(
            "/v1/runs",
            json={"task": "计算 10+25", "model": "qwen3-0.6b"},
        )
        assert post_resp.status_code == 200
        data = post_resp.json()
        assert data["status"] == "ok"
        assert data["final_answer"] == "10 + 25 = 35"
        assert data["error"] is None
        assert data["turns"] == 2
        assert data["usage"]["input_tokens"] == 80
        assert data["usage"]["output_tokens"] == 25
        assert len(data["tool_calls"]) == 1
        tc = data["tool_calls"][0]
        assert tc["server"] == "calc"
        assert tc["tool"] == "add"
        assert tc["arguments"] == {"a": 10, "b": 25}
        assert "35" in str(tc["result"])
        assert tc["is_error"] is False
        assert tc["denied"] is False

        run_id = data["run_id"]
        trace_id = data["trace_id"]
        assert run_id.startswith("run_")
        assert trace_id.startswith("tr_")

        # 2. GET /v1/runs/{run_id}
        get_resp = client.get(f"/v1/runs/{run_id}")
        assert get_resp.status_code == 200
        detail = get_resp.json()
        assert detail["run_id"] == run_id
        assert detail["trace_id"] == trace_id
        assert detail["task"] == "计算 10+25"
        assert detail["status"] == "ok"
        assert detail["final_answer"] == "10 + 25 = 35"
        assert detail["turns"] == 2
        assert detail["tool_calls_count"] == 1
        assert len(detail["turns_detail"]) == 2
        assert detail["turns_detail"][0]["turn"] == 1
        assert detail["turns_detail"][0]["tool_call_count"] == 1
        assert detail["turns_detail"][1]["turn"] == 2
        assert detail["turns_detail"][1]["assistant_content"] == "10 + 25 = 35"
        assert len(detail["tool_calls"]) == 1
        assert detail["tool_calls"][0]["call_id"] == tc["call_id"]
        assert detail["tool_calls"][0]["arguments"] == {"a": 10, "b": 25}


def test_create_run_custom_trace_id(tmp_path: Path) -> None:
    """POST /v1/runs 传入自定义 trace_id 时沿用该 ID。"""
    cfg = _test_config(tmp_path)
    llm = StubLLM([make_response(content="完成")])
    service, store, trace = _build_service(cfg, llm)
    app = create_app(config=cfg, store=store, service=service)

    custom_trace = "tr_custom_trace_9999"
    with TestClient(app) as client:
        resp = client.post(
            "/v1/runs",
            json={"task": "纯文本任务", "trace_id": custom_trace},
        )
        assert resp.status_code == 200
        assert resp.json()["trace_id"] == custom_trace

        # 请求体未提供时，沿用请求头 X-Trace-Id（层间契约）
        resp_header = client.post(
            "/v1/runs",
            json={"task": "仅请求头携带 trace_id"},
            headers={"X-Trace-Id": "tr_header_trace_8888"},
        )
        assert resp_header.status_code == 200
        assert resp_header.json()["trace_id"] == "tr_header_trace_8888"


def test_create_run_validation_errors(tmp_path: Path) -> None:
    """POST /v1/runs 参数校验失败返回 422。"""
    cfg = _test_config(tmp_path)
    llm = StubLLM([])
    service, store, trace = _build_service(cfg, llm)
    app = create_app(config=cfg, store=store, service=service)

    with TestClient(app) as client:
        # task 缺失
        r1 = client.post("/v1/runs", json={})
        assert r1.status_code == 422

        # task 仅含空白字符
        r2 = client.post("/v1/runs", json={"task": "   "})
        assert r2.status_code == 422

        # max_turns < 1
        r3 = client.post("/v1/runs", json={"task": "任务", "max_turns": 0})
        assert r3.status_code == 422

        # 非 JSON 体
        r4 = client.post(
            "/v1/runs",
            content="not a json",
            headers={"Content-Type": "application/json"},
        )
        assert r4.status_code == 422


def test_create_run_agent_error_returns_200(tmp_path: Path) -> None:
    """POST /v1/runs 当底层运行失败时按契约返回 200 + status='error'。"""
    cfg = _test_config(tmp_path)

    class FailingLLM:
        async def chat_completion(self, *args: Any, **kwargs: Any) -> Any:
            raise LLMError("模拟网关连接断开", status_code=502)

        async def aclose(self) -> None:
            pass

    service, store, trace = _build_service(cfg, FailingLLM())
    app = create_app(config=cfg, store=store, service=service)

    with TestClient(app) as client:
        resp = client.post("/v1/runs", json={"task": "会失败的任务"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "error"
        assert "模拟网关连接断开" in (data["error"] or "")
        assert data["final_answer"] is None


def test_get_run_not_found(tmp_path: Path) -> None:
    """GET /v1/runs/{id} 未知 ID 返回 404 与标准错误体 code='run_not_found'。"""
    cfg = _test_config(tmp_path)
    llm = StubLLM([])
    service, store, trace = _build_service(cfg, llm)
    app = create_app(config=cfg, store=store, service=service)

    with TestClient(app) as client:
        resp = client.get("/v1/runs/run_non_existent_999")
        assert resp.status_code == 404
        body = resp.json()
        assert "error" in body
        assert body["error"]["code"] == "run_not_found"
        assert body["error"]["type"] == "not_found"
        assert "run_non_existent_999" in body["error"]["message"]


def test_list_runs_pagination_and_status(tmp_path: Path) -> None:
    """GET /v1/runs 分页列表查询与 status 过滤。"""
    cfg = _test_config(tmp_path)
    llm = StubLLM(
        [
            make_response(content="答复 1"),
            make_response(content="答复 2"),
            make_response(content="答复 3"),
        ]
    )
    service, store, trace = _build_service(cfg, llm)
    app = create_app(config=cfg, store=store, service=service)

    with TestClient(app) as client:
        # 创建 3 个 run
        for i in range(1, 4):
            r = client.post("/v1/runs", json={"task": f"任务 {i}"})
            assert r.status_code == 200

        # 全量查询
        res_all = client.get("/v1/runs")
        assert res_all.status_code == 200
        data_all = res_all.json()
        assert data_all["total"] == 3
        assert len(data_all["runs"]) == 3
        # 降序验证：最新创建的排在前面
        assert data_all["runs"][0]["task"] == "任务 3"

        # 分页验证
        res_page = client.get("/v1/runs?limit=2&offset=1")
        assert res_page.status_code == 200
        data_page = res_page.json()
        assert data_page["total"] == 3
        assert len(data_page["runs"]) == 2
        assert data_page["runs"][0]["task"] == "任务 2"

        # 状态过滤
        res_status = client.get("/v1/runs?status=ok")
        assert res_status.status_code == 200
        assert res_status.json()["total"] == 3

        res_error = client.get("/v1/runs?status=error")
        assert res_error.status_code == 200
        assert res_error.json()["total"] == 0

        # 非法 limit / offset
        r_neg = client.get("/v1/runs?limit=-1")
        assert r_neg.status_code == 422


def test_trace_events_shared_trace_id_and_parent_pointer(tmp_path: Path) -> None:
    """Trace JSONL 事件契约：agent_run 根 + llm/tool 子事件共享 trace_id 且 parent_id 指向 agent_run。"""
    cfg = _test_config(tmp_path)
    llm = StubLLM(
        [
            make_response(
                tool_calls=[
                    make_tool_call("call_add_2", "calc__add", json.dumps({"a": 3, "b": 4}))
                ],
                prompt_tokens=20,
                completion_tokens=10,
            ),
            make_response(content="结果是 7", prompt_tokens=30, completion_tokens=5),
        ]
    )
    service, store, trace = _build_service(cfg, llm)
    app = create_app(config=cfg, store=store, service=service)

    with TestClient(app) as client:
        resp = client.post("/v1/runs", json={"task": "3+4"})
        assert resp.status_code == 200
        run_data = resp.json()
        trace_id = run_data["trace_id"]

    trace_file = Path(cfg.server.trace_dir) / "trace.jsonl"
    assert trace_file.exists()

    events = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) >= 3  # 至少 1 tool + 2 llm + 1 agent_run

    agent_run_events = [e for e in events if e["kind"] == "agent_run"]
    llm_events = [e for e in events if e["kind"] == "llm"]
    tool_events = [e for e in events if e["kind"] == "tool"]

    assert len(agent_run_events) == 1
    assert len(llm_events) == 2
    assert len(tool_events) == 1

    root = agent_run_events[0]
    assert root["trace_id"] == trace_id
    assert root["parent_id"] is None
    assert root["layer"] == "L2"
    assert root["status"] == "ok"
    assert root["attrs"]["run_id"] == run_data["run_id"]
    assert root["attrs"]["turns"] == 2

    root_span_id = root["span_id"]
    for ev in llm_events + tool_events:
        assert ev["trace_id"] == trace_id, "子事件必须共享相同 trace_id"
        assert ev["parent_id"] == root_span_id, "子事件 parent_id 必须指向 agent_run span_id"
        assert ev["layer"] == "L2"
        assert "latency_ms" in ev
        assert "ts" in ev


def test_lifespan_closes_service_resources(tmp_path: Path) -> None:
    """FastAPI lifespan 退出时正确触发 service.aclose()。"""
    cfg = _test_config(tmp_path)
    closed = False

    class ClosingService:
        def __init__(self) -> None:
            self.store = Store(TEST_DB_URL, schema=TEST_SCHEMA)

        async def get_run(self, run_id: str) -> Any:
            return None

        async def list_runs(self, *args: Any, **kwargs: Any) -> Any:
            return [], 0

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    app = create_app(config=cfg, service=ClosingService())
    with TestClient(app) as client:
        r = client.get("/healthz")
        assert r.status_code == 200
        assert closed is False

    assert closed is True


def test_async_run_can_be_cancelled(tmp_path: Path) -> None:
    """async_mode 提交后可通过 cancel 强制中止并落 cancelled 终态。"""
    import asyncio as _asyncio

    class BlockingLLM:
        async def chat_completion(self, *args: Any, **kwargs: Any) -> Any:
            await _asyncio.sleep(60)
            return make_response(content="never")

    cfg = _test_config(tmp_path)
    service, store, _trace = _build_service(cfg, BlockingLLM())
    app = create_app(config=cfg, store=store, service=service)
    with TestClient(app) as client:
        resp = client.post("/v1/runs", json={"task": "长任务", "async_mode": True})
        assert resp.status_code == 200, resp.text
        started = resp.json()
        assert started["status"] == "running" and started["run_id"].startswith("run_")

        cancelled = client.post(f"/v1/runs/{started['run_id']}/cancel")
        assert cancelled.status_code == 200, cancelled.text
        body = cancelled.json()
        assert body["cancelled"] is True and body["status"] == "cancelled"

        detail = client.get(f"/v1/runs/{started['run_id']}").json()
        assert detail["status"] == "cancelled" and detail["error"] == "cancelled by user"

        # 幂等：再次取消已完成/已取消的任务返回当前状态
        again = client.post(f"/v1/runs/{started['run_id']}/cancel")
        assert again.status_code == 200 and again.json()["cancelled"] is True
        assert client.post("/v1/runs/run_missing/cancel").status_code == 404


def test_admin_mcp_tools_and_probe(tmp_path: Path) -> None:
    """GET /admin/mcp/tools 返回工具定义与 Server 健康状态；单工具可即时探测。"""
    cfg = _test_config(tmp_path)
    llm = StubLLM([make_response(content="ok")])
    service, store, _trace = _build_service(cfg, llm)
    app = create_app(config=cfg, store=store, service=service)
    with TestClient(app) as client:
        resp = client.get("/admin/mcp/tools")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert any(s["name"] == "calc" and s["connected"] for s in data["servers"])
        assert any(t["server"] == "calc" and t["tool"] == "multiply" for t in data["tools"])
        multiply = next(t for t in data["tools"] if t["tool"] == "multiply")
        assert multiply["canonical_name"] == "calc.multiply"
        assert "properties" in multiply["parameters"]

        probe = client.post(
            "/admin/mcp/tools/calc/multiply/probe", json={"arguments": {"a": 6, "b": 7}}
        )
        assert probe.status_code == 200, probe.text
        probe_body = probe.json()
        assert probe_body["is_error"] is False and "42" in probe_body["result"]
