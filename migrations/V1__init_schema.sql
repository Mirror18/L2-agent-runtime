-- L2 Agent 运行时 schema（Flyway 管理）
CREATE TABLE IF NOT EXISTS l2.runs (
    seq BIGSERIAL NOT NULL,
    run_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    task TEXT NOT NULL,
    model TEXT,
    status TEXT NOT NULL,
    final_answer TEXT,
    error TEXT,
    turns INTEGER NOT NULL DEFAULT 0,
    tool_calls_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS l2.turns (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES l2.runs(run_id),
    turn_index INTEGER NOT NULL,
    assistant_content TEXT,
    tool_call_count INTEGER NOT NULL DEFAULT 0,
    finish_reason TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS l2.tool_calls (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES l2.runs(run_id),
    turn_index INTEGER NOT NULL,
    call_id TEXT NOT NULL,
    server TEXT NOT NULL,
    tool TEXT NOT NULL,
    arguments_json TEXT NOT NULL,
    result_text TEXT,
    is_error BOOLEAN NOT NULL DEFAULT FALSE,
    denied BOOLEAN NOT NULL DEFAULT FALSE,
    latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_turns_run_id ON l2.turns(run_id);
CREATE INDEX IF NOT EXISTS idx_tool_calls_run_id ON l2.tool_calls(run_id);
CREATE INDEX IF NOT EXISTS idx_runs_created_at ON l2.runs(created_at);
