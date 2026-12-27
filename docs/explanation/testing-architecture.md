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
| 单元测试 | 配置校验、token/上下文算法、消息配对、权限规则、工具注册/归一化、Trace、LLM/MCP 协议适配 | `test_config.py`、`test_context.py`、`test_policy.py`、`test_mcp_tools.py`、`test_trace.py`、`test_llm.py` |
| 集成测试 | PostgreSQL Store、RunService + 真实 stdio/HTTP MCP + StubLLM、FastAPI API、CLI、MCP Manager | `test_store.py`、`test_runner.py`、`test_api.py`、`test_cli.py`、`test_mcp_*` |
| 端到端（e2e） | CLI 全链路：本地 HTTP stub 网关 + 真实 stdio MCP + 落库 + Trace | `test_e2e_cli.py`（`pytestmark = pytest.mark.e2e`） |
| 条件集成 | Docker 沙箱隔离/资源限制/超时/no-network/CLI 沙箱运行 | `test_sandbox.py`（`requires_docker` 自动 skip） |

## 3. 测试目录架构

```text
L2-agent-runtime/
├── pytest.ini
├── migrations/V1__init_schema.sql     # 测试 schema l2_test 的 DDL 来源
└── tests/
    ├── conftest.py                    # l2_test 建表/逐用例清理/session 删除；store/config_file/trace_writer 夹具
    ├── stubs/
    │   ├── llm.py                     # StubLLM：make_response / make_tool_call 脚本化响应
    │   └── tools.py                   # 工具相关测试替身
    ├── test_config.py                 # TOML/env/校验（端口、协议、MCP、mount、.env 兜底）
    ├── test_context.py                # token 估算、压缩阈值、工具输出截断、消息配对、规则/LLM 摘要压缩与降级
    ├── test_policy.py                 # allow/deny 优先级、通配规则、请求级覆盖、非法规则
    ├── test_llm.py                    # LLMClient 同步/流式聚合、tool_calls chunk 聚合、错误/超时
    ├── test_mcp_stdio.py              # stdio MCP：list/call、坏命令报错（真实 calc_server 子进程）
    ├── test_mcp_http.py               # Streamable HTTP MCP：list/call/不可达
    ├── test_mcp_manager.py            # 多 Server 聚合、单 Server 失败降级、未知 Server
    ├── test_mcp_test_runner.py        # 受控 test_runner MCP：命令白名单/pytest 执行/拒绝
    ├── test_mcp_tools.py              # 工具命名哈希、注册表解析、结果文本归一化/截断
    ├── test_loop.py                   # ReAct 循环：多工具、deny、工具错误、最大轮/调用、LLM 错误、压缩、react_text 降级
    ├── test_store.py                  # asyncpg Store：schema 校验、CRUD、排序分页、过滤、外键、重连持久化
    ├── test_runner.py                 # RunService 编排：真实 MCP + StubLLM、拒绝/最大轮/失败/压缩/并发锁/Trace/父 span
    ├── test_api.py                    # FastAPI /v1/runs* 契约、错误体、分页过滤、Trace 树、lifespan
    ├── test_cli.py                    # check/run/serve/runs list|show、退出码、警告汇总
    ├── test_e2e_cli.py                # 端到端 CLI：本地 OpenAI stub 网关 + 真实 MCP + PG 落库 + Trace 契约
    ├── test_sandbox.py                # Docker 沙箱参数、挂载校验、网络/内存/CPU/超时/isolation/清理（需 Docker）
    └── test_trace.py                  # Trace 事件字段/ID 格式/JSONL 追加/并发/失败仅告警
```

### 关键夹具与隔离

- `tests/conftest.py`
  - `TEST_DB_URL`（默认 `postgresql://aicoding:aicoding@127.0.0.1:55432/aicoding`）、`TEST_SCHEMA=l2_test`；
  - session autouse：按 `migrations/V1__init_schema.sql` 在 `l2_test` 重建三表，结束后 DROP；同时设置测试进程环境变量
    指向测试库，保证 CLI/子进程读取同一 schema；
  - 用例 autouse：`TRUNCATE tool_calls, turns, runs RESTART IDENTITY CASCADE`；
  - `store`：指向 `l2_test` 的异步 `Store`（asyncpg 连接池）；`config_file`：临时 TOML 配置；`trace_writer`：临时 Trace。
- `tests/stubs/llm.py`：`StubLLM` 记录收到的 messages/trace_id/parent_span_id，可按脚本返回 content/tool_calls/流式或抛 `LLMError`。
- `tests/test_api.py` / `test_runner.py` 内部工厂：`_config`/`_test_config`、`_service`/`_build_service` 组装真实 `MCPManager` 与
  可控 LLM；`test_e2e_cli.py` 内 `_StubGateway` 起本地 OpenAI 兼容 HTTP 服务。

## 4. 覆盖重点

- **Agent 循环**：native tool_calls 与 react_text 双协议、工具错误恢复、权限拒绝、最大轮/调用上限、压缩与消息配对不变量；
- **持久化**：run/turn/tool_call 全链路落库、字段类型（boolean/BIGSERIAL）、分页倒序、外键约束、重开连接后数据可见；
- **API/CLI 契约**：`/healthz`、`POST /v1/runs` 200（含错误终态）与 422 校验、详情/列表、Trace 父子关系、退出码 0/1/2；
- **MCP 与沙箱**：stdio/HTTP 协议、工具结果归一化、Docker 参数安全默认值、挂载只读校验、资源限制与超时回收；
- **Trace**：统一 `trace_id`、`parent_id` 指向 `agent_run`、`X-Trace-Id`/`X-Parent-Span-Id` 透传、写失败不影响主流程。

## 5. 扩展规范

- 新增协议/工具能力：在 `test_mcp_*` 或 `test_llm.py` 加协议层测试；在 `test_loop.py` 加循环行为测试；
  在 `test_runner.py` 加落库/Trace 集成断言；最后在 `test_e2e_cli.py` 增加一条端到端路径。
- 存储字段/索引变更：先更新 `migrations/V1__init_schema.sql`（或新增版本），再更新 `test_store.py` 与 `test_runner.py`。
- 需要外部服务（Docker/真实 L0）的用例统一用 `skipif`/标记，保证无外部环境时核心套件仍可通过。
