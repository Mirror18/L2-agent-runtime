# L2 Agent 运行时 · 测试设计文档

> 说明 L2 测试设计、测试目录架构、替身/夹具与扩展规范。
> 入口：`cd L2-agent-runtime && .venv/bin/python -m pytest -q`（或根目录 `./scripts/test-all.sh`）。

## 1. 设计原则

1. **分层替换外部依赖**：
   - LLM：`tests/stubs/llm.py` 的 `StubLLM` 脚本化返回响应/工具调用/异常，不访问真实 L1；
   - MCP 工具：stdio 场景使用真实 `examples/mcp/calc_server.py` 子进程，HTTP 场景用本地轻量测试服务器；
   - 存储：真实 PostgreSQL schema `l2_test`，`asyncpg` 全面异步访问，不使用 SQLite/内存库；
   - 沙箱：真实 Docker CLI 集成用例在 Docker 不可用时自动 skip。
2. **按生命周期与协议边界拆分**：配置、上下文压缩、消息配对、MCP 客户端/工具注册、权限策略、Agent 循环、RunService 编排、
   HTTP API、CLI、Trace、沙箱分别独立测试；`RunService` 作为唯一写库/写 Trace 入口再做集成验证。
3. **确定性**：`StubLLM` 固定脚本与参数；`context_window_tokens` 放大避免意外压缩；时间/并发断言只验证不变量与边界；
   gateway stub 使用本地 `ThreadingHTTPServer` 随机端口，无外网依赖。
4. **隔离**：所有临时配置/Trace 写 `tmp_path`；测试 schema 独立并在 session 结束清理；环境变量通过 `monkeypatch` 控制。

## 2. 测试分层与标记

| 层级 | 目标 | 文件 |
|---|---|---|
| 单元测试 | 配置校验、token/上下文算法、消息配对、权限规则、工具注册/归一化、Trace、LLM/MCP 协议适配 | `unit/test_config.py`、`unit/test_context.py`、`unit/test_policy.py`、`unit/test_mcp_tools.py`、`unit/test_trace.py`、`unit/test_llm.py` |
| 集成测试 | PostgreSQL Store、RunService + 真实 stdio/HTTP MCP + StubLLM、FastAPI API、CLI、MCP Manager | `integration/test_store.py`、`integration/test_runner.py`、`integration/test_api.py`、`integration/test_cli.py`、`test_mcp_*` |
| 端到端（e2e） | CLI 全链路：本地 HTTP stub 网关 + 真实 stdio MCP + 落库 + Trace | `e2e/test_e2e_cli.py`（`pytestmark = pytest.mark.e2e`） |
| 条件集成 | Docker 沙箱隔离/资源限制/超时/no-network/CLI 沙箱运行 | `integration/test_sandbox.py`（`requires_docker` 自动 skip） |

## 3. 测试目录架构

```text
L2-agent-runtime/
├── pytest.ini
├── migrations/V1__init_schema.sql     # 测试 schema l2_test 的 DDL 来源
└── tests/
    ├── __init__.py
    ├── conftest.py                    # l2_test 建表/逐用例清理/session 删除；store/config_file/trace_writer
    ├── stubs/                         # 测试替身（StubLLM、工具替身）
    │   ├── __init__.py
    │   ├── llm.py
    │   └── tools.py
    ├── unit/                          # 无 DB/外部服务：配置、上下文、权限、Loop、协议解析、Trace、MCP 工具模型
    │   ├── test_config.py
    │   ├── test_context.py
    │   ├── test_policy.py
    │   ├── test_llm.py
    │   ├── test_loop.py
    │   ├── test_mcp_tools.py
    │   └── test_trace.py
    ├── integration/                   # PG Store、RunService、MCP stdio/HTTP、API、CLI、Docker 沙箱
    │   ├── test_store.py
    │   ├── test_runner.py
    │   ├── test_api.py
    │   ├── test_cli.py
    │   ├── test_mcp_stdio.py
    │   ├── test_mcp_http.py
    │   ├── test_mcp_manager.py
    │   ├── test_mcp_test_runner.py
    │   └── test_sandbox.py
    └── e2e/                           # CLI 全链路：本地 HTTP stub 网关 + 真实 MCP + PG + Trace
        └── test_e2e_cli.py
```

> 目录按 `unit/`、`integration/`、`e2e/` 分层组织；公共夹具在 `tests/conftest.py`，替身在 `tests/stubs/` / `tests/fakes.py`，辅助脚本在 `tests/helpers/`。pytest 从 `tests/` 递归收集。

## 4. 覆盖重点

- **Agent 循环**：native tool_calls 与 react_text 双协议、工具错误恢复、权限拒绝、最大轮/调用上限、压缩与消息配对不变量；
- **持久化**：run/turn/tool_call 全链路落库、字段类型（boolean/BIGSERIAL）、分页倒序、外键约束、重开连接后数据可见；
- **API/CLI 契约**：`/healthz`、`POST /v1/runs` 200（含错误终态）与 422 校验、详情/列表、Trace 父子关系、退出码 0/1/2；
- **MCP 与沙箱**：stdio/HTTP 协议、工具结果归一化、Docker 参数安全默认值、挂载只读校验、资源限制与超时回收；
- **Trace**：统一 `trace_id`、`parent_id` 指向 `agent_run`、`X-Trace-Id`/`X-Parent-Span-Id` 透传、写失败不影响主流程。

## 5. 扩展规范

- 新增协议/工具能力：在 `test_mcp_*` 或 `unit/test_llm.py` 加协议层测试；在 `unit/test_loop.py` 加循环行为测试；
  在 `integration/test_runner.py` 加落库/Trace 集成断言；最后在 `e2e/test_e2e_cli.py` 增加一条端到端路径。
- 存储字段/索引变更：先更新 `migrations/V1__init_schema.sql`（或新增版本），再更新 `integration/test_store.py` 与 `integration/test_runner.py`。
- 需要外部服务（Docker/真实 L0）的用例统一用 `skipif`/标记，保证无外部环境时核心套件仍可通过。
