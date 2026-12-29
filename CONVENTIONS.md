# L2 Agent 运行时 · 代码、文档与提交规范

> 架构边界见 `ARCHITECTURE.md`；目标范围见 `BOUNDARY.md`；层间契约见父仓库 `docs/integration.md`。

> **平台边界（2026-12-28）**：本规范仅约束本层原生契约与实现；外部统一入口、平台鉴权与入参/出参规范化由
> `api-gateway` 承担，内部地址与配置由 Nacos 下发。本层可整体替换为 GitHub 同类项目，替换约束见
> [`docs/layer-replacement-guide.md`](../docs/layer-replacement-guide.md)。

## 1. 代码规范

- **Python 3.12**，UTF-8，4 空格缩进，单行 ≤ 100 字符；使用 `from __future__ import annotations`。
- **类型标注**：所有公开函数/方法必须有参数与返回值类型标注；内部临时变量可省略。
- **docstring**：每个模块首行一句中文说明职责；公开函数写清输入、输出与副作用
  （是否写 DB / 写 Trace / 启动子进程 / 发 HTTP）。
- **命名**：模块/函数 `snake_case`，类 `PascalCase`，常量 `UPPER_SNAKE`；私有实现前缀 `_`。
- **异步边界**：HTTP 调用（`httpx.AsyncClient`）、MCP 调用、Agent loop、FastAPI 路由全部 `async def`；
  PostgreSQL 访问经 `asyncpg` 异步连接池实现，封在 `store/` 内，不在路由/循环里写 SQL。
- **无隐式全局状态**：config、store、llm client、mcp manager、policy、run service 全部实例化后注入
  （`create_app(config, store, service)`）；模块级只允许只读常量与无状态纯函数。
- **依赖白名单**：运行期仅 `fastapi / uvicorn / httpx / pydantic / mcp` + 标准库。禁止引入
  LangChain / LangGraph / OpenAI Agents SDK / mcp-agent / smolagents / Pydantic AI 等 Agent 框架，
  禁止 `openai` SDK，禁止 `docker` Python SDK（沙箱走 `docker` CLI）；禁止自己实现 MCP 线协议
  （客户端用官方 `mcp` SDK）。
- **错误处理**：
  - 对外错误体统一 `{"error": {"message", "type", "code"}}`，带明确状态码；
  - 工具层错误（拒绝、超时、isError、未知工具）一律转成 `role="tool"` 的错误消息返回模型，**不抛给循环**；
  - 只有 LLM 调用失败/配置错误是 run 级致命错误；
  - 禁止裸吞异常（catch 后必须记账、写 Trace 或记录日志）。
- **密钥处理**：API Key 只从环境变量读取（`gateway.api_key_env` 指定变量名），不写进配置文件/日志/
  Trace/PostgreSQL；沙箱容器只注入配置里显式声明的 `env`，不透传宿主环境。
- **时间与 ID**：UTC 时间戳 `YYYY-MM-DDTHH:MM:SSZ`；`run_id` = `run_<16hex>`、`trace_id` = `tr_<16hex>`、
  `span_id` = `sp_<16hex>`（与 L1 的 `tr_`/`sp_` 前缀一致）。
- **日志**：标准库 `logging`，`%(asctime)s %(levelname)s %(name)s: %(message)s`；CLI 的进度/日志走 stderr，
  最终答案走 stdout。

## 2. 测试规范

- 使用 `pytest`，`pytest.ini` 已设 `pythonpath = .` 与 `asyncio_mode = auto`；
  从仓库根运行 `.venv/bin/python -m pytest -q`。
- 测试文件 `tests/test_<模块名>.py`，与 `agent_runtime/` 下模块对应；`tests/conftest.py` 提供：
  - PostgreSQL 测试 schema（`l2_test`）与临时 Trace 目录；
  - 示例配置工厂（默认 `tool_protocol=native`、不启用真实网络）；
  - stub LLM 与 stub MCP servers 的 fixture。
- **测试替身（tests/stubs/）**：
  - LLM：用 `httpx.MockTransport` / stub ASGI app 模拟 OpenAI 兼容网关（非流式与 SSE 流式均可编程返回
    `content` / `tool_calls` / `usage`），**不打真实网络**；
  - MCP stdio：`tests/stubs/mcp_stdio_server.py`（标准库 JSON-RPC 最小 server，支持 `initialize` /
    `tools/list` / `tools/call`），由真实 `mcp` SDK 客户端经子进程启动；另可用 `examples/mcp/` 的示例 server；
  - MCP HTTP：测试 fixture 在本地随机端口启动一个 Streamable HTTP MCP server（可用 mcp SDK 或 stub ASGI），
    测试结束关闭；必须真实走 `http://` 的 Streamable HTTP 客户端路径；
  - Docker 沙箱：真实 Docker 测试用 `pytest.mark.skipif` 在 daemon 不可用时跳过；镜像用
    `python:3.12-slim`（已在本机拉取），沙箱内 server 用标准库实现并只读挂载进容器。
  - 集成测试：真实 L1 网关（`:8100`）/ L0 引擎（`:8000`）未启动时 `pytest.skip`，不阻塞单层开发。
- **断言类型**（按优先级）：
  1. HTTP 状态码 + 错误 `code` 精确匹配（404 `run_not_found`、422 校验失败）；
  2. 协议不变量：压缩后的消息列表无孤立 `tool` 消息、assistant `tool_calls` 与 tool 消息配对完整；
     每轮 messages 交替合法；
  3. 行为断言：deny 的工具被拒且模型收到 `[tool denied]` 后继续并给出最终答案；`max_turns` 结束状态为
     `max_turns`；`isError=true` / 超时 / 未知工具的错误文本进入 tool 消息且 loop 继续；
  4. 数据断言：PostgreSQL `runs / turns / tool_calls` 行数与字段值（token 合计、denied=1、is_error=1）；
  5. Trace 断言：JSONL 行字段齐全、`layer="L2"`、同一 `trace_id`、`agent_run` 为根、`parent_id` 指向它、
     `kind` ∈ {agent_run, llm, tool}；
  6. 沙箱断言：容器内访问外网失败（`--network none`）、内存/超时超限被终止、调用结束后无残留容器；
  7. 流式断言：SSE 分片按事件聚合出完整 content / tool_calls / usage。
- **禁止**只断言「没抛异常」或「返回 200」作为核心验收。
- 测试必须可重复：不依赖真实时钟（超时/UUID 用短超时真实等待或注入）、不依赖外部服务（除显式 skip 集成测试）、
  不依赖执行顺序、不写仓库目录（用 `tmp_path`）。

## 3. 文档规范

- 全部中文；`docs/README.md` 为 Diátaxis 四象限导航总入口，新增文档必须登记到总索引与对应象限 `README.md`。
- 象限职责：`docs/tutorials/`（从零上手）、`docs/how-to/`（具体任务）、
  `docs/reference/`（可查事实清单：API / CLI / 配置 / 数据库 schema / Trace / 工具协议）、
  `docs/explanation/`（原理与取舍、调研对照、交付物设计）、`docs/phase-reports/`（P0–P6 四段式阶段报告）；
  `docs/project_report.md` 为综合审查与 BOUNDARY 验收报告。
- `findings.md` **只记实测事实与数字**（带日期、命令、结果），不写推测；配置/环境变化就地更新，不另建真相源。
- `task_plan.md` 记阶段、验收标准、执行命令；`progress.md` 只勾阶段状态。
- `docs/explanation/design.md` 讲原理与取舍（为什么 native tool_calls 为主、为什么 react_text 降级、为什么 deny 优先、
  为什么压缩追加到 system、为什么用 `docker run` CLI、为什么串行 run），不放事实清单。
- 交付物设计文档：
  - `docs/explanation/agent-loop.md`（P3）：ReAct 循环状态机、消息协议、终止/错误处理、上下文压缩、native vs react_text；
  - `docs/reference/tool-protocol.md`（P4）：MCP 两种 transport、工具命名/schema 转换、结果归一化、错误分类、权限、超时；
  - `docs/explanation/sandbox-threat-model.md`（P4）：资产、攻击面、控制措施、残留风险、非目标；
  - `docs/project_report.md`（P6）：审查与综合报告 + BOUNDARY 验收证据。
- 文档中的数字/指标（压缩前后估算 token、端到端延迟、测试数量）必须给可复现命令与原始数据，不得手写估算值。
- `docs/config.example.toml` 保持 `docs/` 原位（`tests/test_config.py` 硬编码引用），字段与 `ARCHITECTURE.md` §3.8 一致。

## 4. Git 与提交规范

- 本目录是**独立子 git**（`main` 分支），与父仓库 `/home/mirror/projects/dev/aicoding` 分离；
  父仓库只跟踪 `L2-agent-runtime/BOUNDARY.md`，其余由父仓库 `.gitignore` 排除。
- Conventional Commits 风格：`feat(P3): ...` / `docs: ...` / `test: ...` / `fix: ...` / `chore: ...`。
- **按阶段提交**：每完成一个 P 阶段做一次提交，提交前必须
  1. `.venv/bin/python -m pytest -q` 全绿；
  2. `git status --short` 无意外产物（`.venv/`、`data/`、`traces/`、`agent.toml`、`__pycache__/` 均被忽略）。
- 不提交密钥、真实凭据、traces、`agent.toml`、大文件 / 镜像。

## 5. 阶段完成定义（DoD）

| 阶段 | 必须存在 | 必须通过的验证 |
|---|---|---|
| P0 | 子 git、`ARCHITECTURE.md`、`CONVENTIONS.md`、`task_plan.md`、`findings.md`、`progress.md`、`docs/README.md`、`docs/explanation/design.md`、`docs/explanation/references.md`、`docs/config.example.toml`、`requirements.txt`、`pytest.ini`、`pyproject.toml` | 子仓库提交完成；父仓库 clean |
| P1 | `.venv`、`agent_runtime/__init__.py`、`config.py`、`store/postgres.py`、`trace.py`、`cli.py`、`__main__.py` | `agent check` 通过；配置校验 / Store CRUD / Trace JSONL 单测全绿 |
| P2 | `llm.py`、`mcp/tools.py`、`mcp/client.py`、`mcp/manager.py`、`tests/stubs/mcp_stdio_server.py`、`examples/mcp/` 示例 server | stub LLM 的流式/非流式 tool_calls 与 usage 聚合全绿；真实 stdio（示例 server）+ 真实 Streamable HTTP 的 `list_tools` / `call_tool` 全绿；连接失败 / 超时 / `isError` 处理覆盖 |
| P3 | `policy.py`、`context.py`、`loop.py`、`runner.py`、CLI `agent run`、`docs/explanation/agent-loop.md` | mock LLM + 2 个以上工具的端到端 run 成功；deny 工具被拒后 Agent 继续并最终完成；`max_turns` 生效；>80% 上下文触发压缩且不崩溃、消息配对合法；`agent run "<task>"` 一条命令跑通 |
| P4 | `mcp/sandbox.py`、沙箱配置示例、`examples/mcp/` 沙箱可运行示例、`docs/reference/tool-protocol.md`、`docs/explanation/sandbox-threat-model.md` | 真实 Docker 沙箱：工具发现 + 调用通过；容器内无外网；内存/CPU/超时超限被限制并终止；无残留容器；`agent check` 能检测 docker 可用性 |
| P5 | `api/app.py`、`api/runs.py`、CLI `serve` / `runs`、PostgreSQL 查询、Trace 三类事件 | TestClient 覆盖 `/healthz`、`POST /v1/runs`、`GET /v1/runs/{run_id}`、`GET /v1/runs`（含 404/422）；运行记录轮次/工具/token/耗时可查；Trace `agent_run`/`llm`/`tool` 字段齐全、共享 `trace_id`、`X-Trace-Id` 传给 L1 |
| P6 | 全量测试、真实 L1+L0 链路联调（native `tool_calls` 端到端；`react_text` 可选降级单测）、`docs/project_report.md`、BOUNDARY 验收逐条证据 | 全部测试通过；端到端验收全绿；`git status` clean |

## 6. 工作区初始化检查单

```bash
cd /home/mirror/projects/dev/aicoding/L2-agent-runtime
git status                       # 子仓库 clean（阶段提交后）
cd .. && git status              # 父仓库 clean
.venv/bin/agent check            # P1 起可用
.venv/bin/python -m pytest -q
```
