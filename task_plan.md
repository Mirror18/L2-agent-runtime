# L2 Agent 运行时 · 执行计划

> 目标见 `BOUNDARY.md`；层间契约见父仓库 `docs/integration.md`。
> 状态：**P0–P6 全部完成**。P0 已完成子 git、环境勘察、成熟项目调研
> （`docs/explanation/references.md`，14 个项目）、架构/规范/计划/文档骨架；P1 已完成依赖安装、
> 配置校验、SQLite 存储、Trace 工具与 `agent check` CLI；P2 已完成 OpenAI 兼容 LLM
> 客户端（非流式与 SSE 流式聚合）、MCP 客户端（stdio 与 Streamable HTTP 双 transport）、
> 工具模型与结果归一化、MCPManager 多 Server 聚合生命周期管理与示例 Server；P3 已完成
> 工具权限（`policy.py`，deny 优先）、上下文估算与压缩（`context.py`，摘要/降级/硬上限/
> 消息配对不变量）、Agent loop（`loop.py`，native 主协议 + `react_text` 降级）、编排与
> 落盘（`runner.py`，串行锁 + Trace 三类事件 + SQLite）、CLI `agent run` 与 `docs/explanation/agent-loop.md`；
> P4 已完成 Docker 沙箱（`mcp/sandbox.py` argv/挂载/清理/探测、`MCPServerConnection` 沙箱接入与
> `terminate()`、`MCPManager` 超时杀容器/失效重连、`agent check` docker/mounts/遗留容器检查）、
> 沙箱探针示例 server（`examples/mcp/sandbox_probe_server.py`）、`docs/reference/tool-protocol.md`、
> `docs/explanation/sandbox-threat-model.md`；P5 已完成 HTTP API（`api/app.py`、`api/runs.py`）、
> 运行记录查询与 404/422 契约、Trace 三类事件树与 X-Trace-Id 传递、CLI `agent serve` 与 `agent runs list/show`；
> P6 已完成全量测试（163 项全绿）、真实 L1+L0 链路端到端联调（原生 tool_calls、多工具调用、deny 拦截与自纠、
> 跨层 Trace 共享 trace_id、流式 usage 聚合）、`react_text` 降级路径端到端覆盖、`docs/project_report.md` 项目审查与验收报告。

## 架构选型（P0 定稿）

- 单进程 Python 3.12 + FastAPI/uvicorn；配置 TOML（pydantic 校验，`extra="forbid"`）+ 环境变量覆盖。
- LLM 客户端：`httpx` 手写 OpenAI 兼容 Chat Completions 客户端（非流式 + SSE 流式聚合 `content` /
  `tool_calls` / `usage`），不引入 `openai` SDK；模型一律走 L1 网关（`AICODING_GATEWAY_URL/KEY`）。
- 工具接入：官方 `mcp` Python SDK（`>=2,<3`，当前 2.4.1）客户端，真实接入 **stdio** 与 **Streamable HTTP**
  两种 MCP Server；不自己实现 JSON-RPC；`MCPManager` 懒连接 + `list_tools` 缓存 + 关闭清理。
- Agent loop：ReAct 风格；**native tool_calls 为主协议**（L0 P7 已补齐原生 `tools` / `tool_calls`，
  真实 L1+L0 链路可直达）；另保留 `react_text` 文本 JSON 降级协议（配置切换，用于不支持 `tools` 的模型/后端）；
  `max_turns` + `max_tool_calls` 限制。
- 工具权限：会话级 / 配置级 `allow` / `deny`，规则 `*` / `server.*` / `server.tool`，**deny 优先**；
  被拒绝的调用返回 `[tool denied]` tool 消息给模型，Agent 继续（不中断）。
- 上下文管理：保守启发式 token 估算，> 窗口 80% 触发压缩；保留 system + 最近 `keep_recent_turns`
  个用户轮组，其余尝试 LLM 摘要（追加到 system），失败降级规则摘要，仍超硬上限则整组丢弃；
  永不拆散 assistant `tool_calls` 与 `tool` 消息配对。
- Docker 沙箱：**仅 stdio MCP Server**；用 `docker run -i --rm` CLI 作为 SDK 的 stdio 子进程
  （不引入 docker Python SDK）；默认 `--network none`、`--memory 256m`、`--cpus 0.5`、`--pids-limit 64`、
  `--read-only`、`--cap-drop ALL`、`--no-new-privileges`、`--user 65534:65534`、只读挂载（强制 `:ro`）、
  只注入显式 env；超时/退出 `docker rm -f` 兜底。
- 存储：SQLite（WAL）三张表 `runs / turns / tool_calls`，同步 `sqlite3`，封在 `store/`。
- Trace：`$AICODING_TRACE_DIR/trace.jsonl` 追加，写 `agent_run` / `llm` / `tool` 三类事件，
  `agent_run` 为根 span，调用 L1 时带 `X-Trace-Id` 共享 `trace_id`；`layer="L2"`。
- 并发模型：单进程；`RunService` 用 `asyncio.Lock` 串行执行 run（避免共享 stdio MCP session 并发问题）；
  `POST /v1/runs` 同步执行并返回结果。
- 依赖白名单：`fastapi / uvicorn / httpx / pydantic / mcp` + 标准库；禁止 Agent 框架 / openai SDK /
  docker Python SDK / 自实现 MCP 协议；沙箱走 docker CLI；示例 server 用标准库实现最小 MCP JSON-RPC。

## 调研结论（详见 `docs/explanation/references.md`）

- 调研 14 个成熟项目（MCP Python SDK、MCP 规范、MCP 参考 servers、OpenAI Agents SDK、
  Claude Agent SDK、smolagents、SWE-agent、OpenHands、mcp-agent、LangGraph、Pydantic AI、
  docker/mcp-gateway、E2B、Google ADK），直接读 README 与 6 个仓库源码/规范。
- 最小共识 = 本层 BOUNDARY 的 8 项能力；采纳 12 项机制（max_turns、工具错误回模型自纠、isError 语义、
  官方 SDK 双 transport、deny 优先权限、工具超时 error-as-result、连接缓存与超时、阈值上下文压缩、
  SQLite 记录、Docker 隔离参数、工具输出精简、span 追踪）。
- 明确不采纳：多 Agent / handoffs、CodeAgent、durable execution、MCP 反向能力（sampling/elicitation/
  roots/oauth）、网关控制面、云沙箱、多 provider 直连、guardrails/评测平台、HITL 审批暂停、长期记忆、
  工具市场。

## 目录结构（规划）

```
L2-agent-runtime/
├── BOUNDARY.md                 # 父仓库也跟踪
├── README.md  ARCHITECTURE.md  CONVENTIONS.md
├── task_plan.md  findings.md  progress.md
├── requirements.txt  pytest.ini  pyproject.toml
├── agent_runtime/
│   ├── __init__.py  __main__.py
│   ├── cli.py                  # agent check|run|serve|runs
│   ├── config.py               # TOML + env → pydantic 配置
│   ├── llm.py                  # OpenAI 兼容客户端（httpx，流式 + tool_calls）
│   ├── loop.py                 # ReAct 循环（纯逻辑，注入依赖）
│   ├── context.py              # token 估算 + 阈值压缩（摘要/截断）
│   ├── policy.py               # allow / deny 判定
│   ├── runner.py               # RunService：编排 + 锁 + Trace + 持久化
│   ├── trace.py                # JSONL Trace（agent_run / llm / tool）
│   ├── mcp/
│   │   ├── tools.py            # 工具模型 / 命名编码 / schema 转换 / 结果归一化
│   │   ├── client.py           # MCPServerConnection（mcp SDK Client）
│   │   ├── manager.py          # MCPManager：生命周期、聚合、调用
│   │   └── sandbox.py          # docker run 参数、容器清理、docker 探测
│   ├── store/
│   │   ├── __init__.py
│   │   └── sqlite.py           # runs / turns / tool_calls
│   └── api/
│       ├── __init__.py
│       ├── app.py              # create_app + lifespan + /healthz
│       └── runs.py             # POST/GET /v1/runs*
├── examples/
│   └── mcp/
│       ├── calc_server.py      # 标准库最小 MCP stdio server（add/multiply/echo，可直跑可沙箱）
│       └── http_server.py      # Streamable HTTP 示例（P2 定实现方式）
├── tests/
│   ├── conftest.py
│   ├── stubs/                  # stub LLM（MockTransport）+ stub MCP server
│   └── test_<module>.py
└── docs/                # Diátaxis 四象限 + phase-reports
    ├── README.md  project_report.md  config.example.toml
    ├── tutorials/quickstart.md
    ├── how-to/                       # connect-real-l1-l0 / run-sandboxed-mcp-server / configure-tool-policy
    ├── reference/                    # api / cli / config / database-schema / trace / tool-protocol
    ├── explanation/                  # design / references / agent-loop / sandbox-threat-model
    └── phase-reports/                # P0–P6
```

## 阶段与验收

| 阶段 | 内容 | 执行要点 | 验收 |
|---|---|---|---|
| P0 | 子 git + 环境勘察 + 成熟项目调研 + 架构/规范/计划/文档骨架 | `git init -b main`；`.gitignore` / `requirements.txt` / `pytest.ini` / `pyproject.toml`；写 `README.md`、`ARCHITECTURE.md`、`CONVENTIONS.md`、`task_plan.md`、`findings.md`、`progress.md`、`docs/README.md`、`docs/explanation/design.md`、`docs/explanation/references.md`、`docs/config.example.toml` | ✅ 子仓库提交完成；父仓库 clean；文档索引与架构约束齐备 |
| P1 | 依赖 + 配置 + SQLite 存储 + Trace 工具 + `agent check` | `.venv` 装 `requirements.txt` + `pip install -e .`；`config.py`（pydantic 校验、env 覆盖、示例配置可加载）；`store/sqlite.py`（建表 + CRUD + 查询）；`trace.py`（JSONL 事件构造/追加/写锁）；`cli.py` + `__main__.py`（`agent check`） | ✅ `agent check --config docs/config.example.toml` 通过；配置校验/Store CRUD/Trace 单测全绿（46 passed）；`.venv/bin/agent` 可执行 |
| P2 | OpenAI 兼容 LLM 客户端 + MCP 客户端（双 transport） | `llm.py`（httpx、非流式 + SSE 聚合 content/tool_calls/usage、`X-Trace-Id`、`LLMError`）；`mcp/tools.py`（命名/schema/结果归一化/截断）；`mcp/client.py` + `manager.py`（`mcp.Client`、stdio + Streamable HTTP、连接超时、单 server 失败降级）；`examples/mcp/calc_server.py`；stub LLM | ✅ stub LLM 流式/非流式 tool_calls 与 usage 聚合测试全绿；真实 stdio（`calc_server.py` 子进程）+ 真实本地 Streamable HTTP server 的 `list_tools` / `call_tool` 全绿；连接失败 / 超时 / `isError` 处理覆盖 |
| P3 | 工具权限 + 上下文压缩 + Agent loop + runner + CLI `run` | `policy.py`；`context.py`（估算/阈值/摘要+降级/配对不变量）；`loop.py`（native 主协议 + `react_text` 可选分支）；`runner.py`（串行锁、事件→Trace/SQLite、RunResult）；`cli.py run`；`docs/explanation/agent-loop.md` | ✅ mock LLM + ≥2 工具端到端 run 成功；deny 工具被拒且 Agent 收到错误后继续并完成；max_turns 生效；>80% 触发压缩不崩溃且消息配对合法；`agent run "<task>"` 一条命令跑通（stub 网关）；✔ 122 passed（`test_policy/context/loop/runner/e2e_cli`） |
| P4 | Docker 沙箱 + 沙箱/server 文档 | `mcp/sandbox.py`（argv 构造、mounts 校验、cleanup、docker_available、list_sandbox_containers）；`MCPServerConnection` 接入沙箱 server（`docker run -i --rm`）与 `terminate()`；`MCPManager` 超时杀容器/失效重连；`examples/mcp/sandbox_probe_server.py`；`agent check` 检测 docker/mounts/遗留容器；`docs/reference/tool-protocol.md`、`docs/explanation/sandbox-threat-model.md` | ✅ 真实 Docker 沙箱：`calc` 工具发现 + add/multiply 调用通过（`docker inspect` 参数取证）；容器内无外网（`OSError: Network is unreachable`）；128m 内存申请 512MB 被 OOM 杀（`OOMKilled=true ExitCode=137`）；`--cpus 0.25` 实测 24.86%；超时杀容器 + 失效重连；结束后无残留容器；`agent check` 在 docker 不可用时报错；✔ 149 passed（`test_sandbox.py` 27 项含真实 Docker） |
| P5 | HTTP API + 运行记录查询 + Trace 三类事件 + CLI `serve`/`runs` | `api/app.py`（`create_app`、lifespan、`/healthz`）；`api/runs.py`（POST/GET/GET 列表、404/422）；`runner.py` 完成 Trace 三类事件（`agent_run` 根 + `llm`/`tool` 子 + `X-Trace-Id`）；`cli.py serve` / `runs list` / `runs show` | ✅ TestClient 覆盖 `/healthz`、`POST /v1/runs`、`GET /v1/runs/{id}`（404）、`GET /v1/runs`；运行记录轮次/工具/token/耗时可查；Trace JSONL 字段齐全、共享 `trace_id`、`parent_id` 指向 `agent_run`；L1 收到 `X-Trace-Id`；✔ 162 passed（`tests/test_api.py` 9 项全绿、`tests/test_cli.py` 覆盖 serve/runs） |
| P6 | 全量测试 + 真实 L1/L0 链路联调 + 文档收口 | `docs/project_report.md`；对照 BOUNDARY 验收表逐条取证；起/复用 L1（后端接运行中的 L0）跑真实 `agent run`（native `tool_calls` 端到端，`calc` 的 add/multiply 两个工具）；`react_text` 作为可选降级路径单测覆盖；必要时修 bug；全量 pytest；分阶段 git commit | ✅ 全部测试通过；BOUNDARY 验收表逐条有证据（测试名或实测命令）；真实 L1+L0 链路结果记入 `findings.md`；`git status` clean |

## BOUNDARY 验收对照（计划 → 证据在对应阶段补齐）

| 验收项 | 覆盖阶段 | 计划证据 |
|---|---|---|
| 端到端：CLI 跑一个需要调用 2 个以上工具的任务，自动完成并输出最终答案 | P2/P3/P6 | P3 stub 端到端测试（2 个工具）；P6 真实 L1+L0 `agent run` 实测（`calc` 的 add/multiply） |
| 工具发现：接入 stdio 与 HTTP 两种 MCP Server，正确列出并调用工具 | P2/P4 | `tests/test_mcp_stdio.py`、`tests/test_mcp_http.py`（真实 SDK 客户端） |
| 权限：配置 deny 的工具被调用时被拒绝，且 Agent 能收到错误并继续 | P3 | `tests/test_policy.py`、`tests/test_loop.py`、`tests/test_runner.py` 中 deny 后继续完成的用例 |
| 沙箱：沙箱内 MCP Server 无法访问外网、超时被终止、内存超限被限制 | P4 | `tests/test_sandbox.py`（真实 docker，27 项）：`--network none` 外连失败（`OSError: Network is unreachable`）、`--memory` OOM 杀（`OOMKilled=true ExitCode=137`）、`--cpus` 节流（24.86%）、超时杀容器/失效重连、无残留容器 |
| 上下文：长对话（超上下文 80%）能继续运行不崩溃 | P3 | `tests/test_context.py` + `tests/test_loop.py`：触发压缩后估算 ≤ 阈值、配对合法、run 完成 |
| 记录：运行记录可查询，包含每轮工具调用与 token 用量 | P1/P5 | `tests/test_store.py`、`tests/test_api.py`、`agent runs show` 实测 |
| 层间契约：端口 8200、`/healthz`、`/v1/runs*`、`agent run` CLI、Trace JSONL 共享 trace_id | P5/P6 | `tests/test_api.py`、`tests/test_trace.py`、`docs/project_report.md` 验收对照 |

## 风险与对策

1. **L0 原生工具调用已补齐（原风险已缓解）**：P0 时点实测 L0 忽略 `tools`、无 `tool_calls`；
   L0 P7 已按「下层需要时补齐」在 API/模板层补齐（`api/tool_calls.py` + `api/app.py`，56 项测试全绿），
   真实 Qwen3-0.6B 非流式/流式 `tool_calls`、tool 结果回填与经 L1 透传均实测通过
   （见 `findings.md` 2026-12-26 更新节、`../L0-inference-engine/findings.md` §9）。
   对策：P6 直接用 native 主路径跑真实 L1+L0 端到端；`react_text` 保留为不支持 `tools` 的模型/后端的后备；
   L2 不依赖 `tool_choice="required"` 的解码期强制（L0 仅透传）。
2. **MCP SDK v2 API 较新（PyPI 2.4.1）**：以 P2 安装后的实际包为准；所有 SDK 调用封在 `mcp/client.py`，
   API 变化只改一处；`requirements.txt` 锁 `>=2,<3`；P1/P2 先写最小冒烟确认 `Client` / `StdioServerParameters` /
   `ListToolsResult` / `CallToolResult` 形状。
3. **Docker 依赖**：CLI + daemon 已实测可用（29.1.3），`python:3.12-slim` 已拉取且 `--network none` 实测可运行；
   镜像不可用时 `agent check` 明确报错；无 docker 环境的测试 `skipif`；容器清理失败兜底 `docker rm -f`。
4. **stdio MCP 单 session 并发**：MVP 用 `asyncio.Lock` 串行 run（HTTP 请求排队）；并发扩展点 = 每 run 独立 session；
   在 `docs/explanation/design.md`/`ARCHITECTURE.md` 明确记录。
5. **0.6B 小模型不稳定**：native 测试用确定性 stub；真实 Qwen3-0.6B 已实测能正确返回 `add` 工具调用（非流式/流式），
   但仍保留有限 `max_turns` 与错误反馈；若换用不支持 tools 的模型可切 `react_text`（解析失败给提示并可重试）；
   实测数据（成功率/轮次）如实记入 `findings.md`，不隐藏失败。
6. **上下文估算误差**：保守启发式（偏低估风险）；压缩后有硬上限 + 最后截断兜底；真实 token 以 L1/L0 `usage` 为准。
7. **摘要调用失败/超时/空响应**：自动降级规则摘要；压缩永不抛异常；压缩次数进 Trace attrs / 运行记录。
8. **L1 未运行**：开发期单测全 stub；L1/L0 集成测试 `skipif`；P6 按 L1 `docs/config.example.toml` 起网关
   （后端接已运行的 L0 `:8000`）做真实冒烟；L1 需先签发 Key（`gateway keys create`）。
9. **超时终止子进程/容器**：`asyncio.wait_for` 包裹 `call_tool`；超时后沙箱 `docker rm -f`；
   stdio 子进程由 SDK 退出上下文关闭；测试验证无残留容器/进程。
10. **父仓库跟踪 `BOUNDARY.md`**：子 git 接管后父仓库不再提交本目录其他文件（父 `.gitignore` 已排除），
    保持父仓库 clean；提交前双向检查 `git status`。

## 执行命令速查

```bash
cd /home/mirror/projects/dev/aicoding/L2-agent-runtime
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .
.venv/bin/agent check --config docs/config.example.toml
cp docs/config.example.toml agent.toml
.venv/bin/agent run "用计算器工具算出 12*7 然后总结"
.venv/bin/agent serve --host 127.0.0.1 --port 8200
curl http://127.0.0.1:8200/healthz
curl -X POST http://127.0.0.1:8200/v1/runs -H 'Content-Type: application/json' \
  -d '{"task":"用计算器工具算出 12*7 然后总结"}'
.venv/bin/python -m pytest -q
cd .. && git status --short       # 父仓库保持 clean
```
