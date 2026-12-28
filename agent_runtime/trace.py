"""JSONL Trace 工具：构造并追加 agent_run / llm / tool 事件到 trace.jsonl。

只依赖标准库；模块级写锁保证多线程追加不交错；写失败只记 warning，不影响主流程。
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

LAYER = "L2"
TRACE_FILENAME = "trace.jsonl"
TRACE_KINDS = frozenset(
    {"llm", "tool", "agent_run", "workflow_step", "workflow_run", "approval", "eval", "app_task"}
)

_WRITE_LOCK = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_trace_id() -> str:
    """生成 trace_id：`tr_<16hex>`。"""
    return f"tr_{uuid.uuid4().hex[:16]}"


def new_span_id() -> str:
    """生成 span_id：`sp_<16hex>`。"""
    return f"sp_{uuid.uuid4().hex[:16]}"


def build_event(
    kind: str,
    name: str,
    *,
    trace_id: str,
    span_id: str | None = None,
    parent_id: str | None = None,
    layer: str = LAYER,
    model: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: float = 0.0,
    latency_ms: float = 0.0,
    status: str = "ok",
    error: str | None = None,
    attrs: Mapping[str, Any] | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    """构造符合父仓库 Trace 契约的事件字典（不写文件）。"""
    if kind not in TRACE_KINDS:
        raise ValueError(f"非法 Trace kind: {kind!r}")
    if not trace_id:
        raise ValueError("trace_id 不能为空")
    return {
        "ts": ts or _utc_now(),
        "trace_id": trace_id,
        "span_id": span_id or new_span_id(),
        "parent_id": parent_id,
        "layer": layer,
        "kind": kind,
        "name": name,
        "model": model,
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        "cost_usd": float(cost_usd),
        "latency_ms": float(latency_ms),
        "status": status,
        "error": error,
        "attrs": dict(attrs) if attrs else {},
    }


class TraceWriter:
    """向 `<trace_dir>/trace.jsonl` 追加事件的写入器（每次 emit 打开追加）。"""

    def __init__(self, trace_dir: str | Path) -> None:
        self.trace_dir = Path(trace_dir)

    @property
    def path(self) -> Path:
        return self.trace_dir / TRACE_FILENAME

    def new_trace_id(self) -> str:
        """生成 trace_id（`tr_<16hex>`）。"""
        return new_trace_id()

    def new_span_id(self) -> str:
        """生成 span_id（`sp_<16hex>`）。"""
        return new_span_id()

    def emit(
        self,
        kind: str,
        name: str,
        *,
        trace_id: str,
        span_id: str | None = None,
        parent_id: str | None = None,
        layer: str = LAYER,
        model: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
        status: str = "ok",
        error: str | None = None,
        attrs: Mapping[str, Any] | None = None,
        ts: str | None = None,
    ) -> dict[str, Any]:
        """构造事件并追加一行 JSONL；写失败只告警，仍返回事件字典。"""
        event = build_event(
            kind,
            name,
            trace_id=trace_id,
            span_id=span_id,
            parent_id=parent_id,
            layer=layer,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            status=status,
            error=error,
            attrs=attrs,
            ts=ts,
        )
        self.write(event)
        return event

    def write(self, event: Mapping[str, Any]) -> bool:
        """写入一条事件：Nacos/env 指定 db 模式时写 PG，否则追加 JSONL；失败告警不中断主流程。"""
        import os
        import sys
        use_db = False
        try:
            root = str(Path(__file__).resolve().parents[2])
            if root not in sys.path:
                sys.path.insert(0, root)
            from platform_bridge.trace_client import backend
            use_db = backend() == "db"
        except Exception:  # noqa: BLE001
            use_db = os.environ.get("AICODING_TRACE_BACKEND", "file").lower() == "db"
        if use_db:
            try:
                from platform_bridge.trace_client import write_event
                write_event(dict(event), trace_dir=self.trace_dir)
                return True
            except Exception as exc:  # noqa: BLE001
                logger.warning("event=degrade component=trace_db reason=insert_failed fallback=jsonl trace_id=%s error=%s",
                               event.get("trace_id"), exc)
                return False
        line = json.dumps(dict(event), ensure_ascii=False)
        try:
            with _WRITE_LOCK:
                self.trace_dir.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            return True
        except OSError as exc:
            logger.warning("Trace 写入失败（忽略，不影响主流程）: %s", exc)
            return False
