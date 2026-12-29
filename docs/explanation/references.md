# L2 Agent 运行时 · 成熟项目借鉴对照

> 日期：2026-12-26。调研方式：`curl` 读取各项目 GitHub raw README；
> `git clone --depth 1` 浅克隆 6 个仓库读源码/规范（`modelcontextprotocol/python-sdk`、
> `openai/openai-agents-python`、`huggingface/smolagents`、`SWE-agent/SWE-agent`、
> `modelcontextprotocol/modelcontextprotocol`、`anthropics/claude-agent-sdk-python`）。
> `api.github.com` 匿名 403（限流），未使用 API。本文回答「每个设计决策借自哪里、放弃了什么、为什么」，
> 供后续迭代回查。项目机制摘要事实另见 `../../findings.md` 2026-12-26 调研小节。

## 1. 参考项目清单

| 项目 | 语言/形态 | 调研到的关键机制 |
|---|---|---|
| [modelcontextprotocol/python-sdk](https://github.com/modelcontextprotocol/python-sdk) | Python（官方 MCP SDK，PyPI 2.4.1） | 统一 `Client`：`Client(url)` 走 `streamable_http_client`，`Client(StdioServerParameters(...))` 走 `stdio_client`；`list_tools()` / `call_tool(name, arguments, read_timeout_seconds=...)`；`StdioServerParameters(command, args, env, cwd, encoding)`；`CallToolResult.content / structuredContent / isError`；`ClientSession` 仍可用；支持 OAuth、in-memory transport 与 pytest 测试 |
| [modelcontextprotocol/modelcontextprotocol](https://github.com/modelcontextprotocol/modelcontextprotocol) | MCP 规范（schema + docs + SEP） | 两种标准 transport：stdio（客户端启动子进程、JSON-RPC 按行、stderr 可写日志）与 Streamable HTTP（单端点 POST/GET、可选 SSE、服务端必须校验 `Origin` 防 DNS rebinding）；工具错误分协议级 JSON-RPC error 与执行级 `isError: true`（Clients **SHOULD** 把执行错误交给模型以自纠）；SHOULD 保留 human-in-the-loop 可拒绝工具调用；`ToolAnnotations` 必须视为不可信；SEP-1024：本地 server 安装前须显式同意并展示完整命令与参数 |
| [modelcontextprotocol/servers](https://github.com/modelcontextprotocol/servers) | 参考 MCP server 集合 | 提供 `everything` / `fetch` / `filesystem` / `git` / `memory` / `time` 等参考实现；`npx` / `uvx` 启动方式；明确声明是教学参考实现、非生产就绪，使用者需自评安全 |
| [openai/openai-agents-python](https://github.com/openai/openai-agents-python) | Python Agent 框架 | `Runner` agent loop：tool calls 默认执行并回填模型；`max_turns` 超限默认抛 `MaxTurnsExceeded`；`default_tool_error_function` 返回固定文案不泄漏异常；函数工具 `timeout` 默认 `timeout_behavior="error_as_result"`；`SQLiteSession` 用 `sessions` + `messages` 两表；内置 MCP server 类覆盖 stdio / Streamable HTTP / SSE，带 `cache_tools_list`、`tool_filter`、`client_session_timeout_seconds`；guardrails、handoffs、approvals、tracing |
| [anthropics/claude-agent-sdk-python](https://github.com/anthropics/claude-agent-sdk-python) | Python SDK | `allowed_tools` 是自动批准 allowlist（**不**移除工具）；`disallowed_tools` 才真正阻止工具；未列工具落到 `permission_mode` / `can_use_tool`；`PreToolUse` hook 可返回 `permissionDecision: "deny"` + `permissionDecisionReason`；SDK MCP server（in-process 自定义工具）、hooks |
| [huggingface/smolagents](https://github.com/huggingface/smolagents) | Python Agent 框架 | `CodeAgent` 以 Python 代码为动作，`ToolCallingAgent` 走 JSON tool calling；`max_steps` 默认 20，`final_answer_checks` 校验答案，超限 `state="max_steps_error"`；README 明确警告 `LocalPythonExecutor` **不是安全边界**，须用 Docker / E2B / Modal / Blaxel；`DockerExecutor` 用 `docker.from_env()` 启动 Jupyter Kernel Gateway 容器并透传 `container_run_kwargs`；`ToolCollection.from_mcp` 支持 MCP 工具 |
| [SWE-agent/SWE-agent](https://github.com/SWE-agent/SWE-agent) | Python 编码 Agent | ACI（Agent-Computer Interface）设计：编辑命令前跑 linter 拦语法错误；文件查看器每次 100 行；空输出显式告知「命令成功但无输出」；工具配置 `execution_timeout=30`、`total_execution_timeout=1800`、`max_consecutive_execution_timeouts=3`；默认在 Docker 容器内运行 |
| [All-Hands-AI/OpenHands](https://github.com/All-Hands-AI/OpenHands) | 全栈 Coding Agent 平台 | README 区分无沙箱（agent 对宿主文件有完全权限）与 Docker 沙箱两种模式，推荐 Docker 沙箱；架构文档：前端 / Agent Server / 沙箱职责分离，前端不执行动作、不做沙箱隔离 |
| [lastmile-ai/mcp-agent](https://github.com/lastmile-ai/mcp-agent) | MCP 原生 Agent 框架 | 完整 MCP 支持（OAuth / Sampling / Elicitation / Roots）；基于 Temporal 的 durable execution；workflow patterns（orchestrator / map-reduce / evaluator-optimizer / router）；MCPApp / Agent 生命周期管理；agent 可作为 MCP server 暴露 |
| [langchain-ai/langgraph](https://github.com/langchain-ai/langgraph) | 图编排框架 | 低层有状态编排：durable execution 断点恢复、human-in-the-loop interrupt、短期/长期记忆、LangSmith 可观测性 |
| [pydantic/pydantic-ai](https://github.com/pydantic/pydantic-ai) | 类型化 Agent SDK | 强类型 `Agent` / `RunContext` / 输出校验；Harness 提供 context management & compaction、tool output limits、guardrails、sub-agents、Temporal durable execution；沙箱抽象支持本地 / Docker / Modal / E2B / Daytona；Pydantic Evals 评最终输出与工具轨迹 |
| [docker/mcp-gateway](https://github.com/docker/mcp-gateway) | Go / Docker MCP 网关 | 每个 MCP server 跑在隔离 Docker 容器；npx/uvx server 给最小宿主权限；secrets 不走环境变量；统一网关聚合多个 server 的 tools/resources/prompts 发现 |
| [e2b-dev/E2B](https://github.com/e2b-dev/E2B) | 云端代码沙箱 | `Sandbox.create()` + SDK 在云端隔离环境运行 AI 生成代码 |
| [google/adk-python](https://github.com/google/adk-python) | Agent 开发框架 | tool confirmation flow（HITL 显式确认）、MCP tools、workflow runtime、多 Agent 层级、A2A 协议 |

> 观察：这些项目的**最小共识**就是本层 BOUNDARY 的 8 件事：ReAct/工具循环、OpenAI 兼容模型接入、
> MCP 工具接入（两种 transport）、工具权限、沙箱执行、上下文管理、运行记录、CLI/HTTP 入口。
> 差异在线程级高级能力（多 Agent、durable execution、托管沙箱、评测平台、控制面），
> 均被本项目 BOUNDARY 列为非目标或归 L3/L5。

## 2. 采纳的借鉴（已写入 `ARCHITECTURE.md` / `design.md`）

| # | 采纳项 | 来源（具体机制） | 落到 L2 的形态 |
|---|---|---|---|
| 1 | **tool_calls 循环 + 轮数上限** | OpenAI Agents SDK `Runner`：tool calls 回填模型、`max_turns` 默认超限抛 `MaxTurnsExceeded` | `loop.py`：`max_turns`（默认 8）+ `max_tool_calls`（默认 16）上限；超限不抛异常，`status="max_turns"` 正常落库并返回 |
| 2 | **工具执行错误交给模型自纠** | MCP 规范 tools.mdx：`isError: true` 的执行错误 Clients SHOULD 提供给模型；协议错误可选。OpenAI Agents `default_tool_error_function` 固定文案不泄漏异常；超时默认 `error_as_result` | 所有工具层错误（`isError` / 超时 / 协议错误 / 未知工具 / 权限拒绝）转成 `role="tool"` 错误消息返回模型，循环继续；不下发 Python 异常堆栈细节 |
| 3 | **官方 MCP SDK 客户端 + 两种标准 transport** | MCP 规范 transports.mdx（stdio / Streamable HTTP）；python-sdk `Client(url)` / `Client(StdioServerParameters(...))` | `mcp/client.py` 只封装官方 `mcp.Client`：`stdio` 用 `StdioServerParameters`（沙箱时 `command="docker"`），`http` 用 URL；不自写 JSON-RPC |
| 4 | **工具结果的统一归一化** | MCP `CallToolResult`：`content`（Text/Image/Audio/ResourceLink/EmbeddedResource）、`structuredContent`、`isError` | `normalize_tool_result()`：文本拼接、非文本占位、`structuredContent` 兜底、`isError` 加 `[tool error]` 前缀；长度按 `tool_output_max_chars` 头尾截断 |
| 5 | **权限：allowlist + 显式阻止 + deny 原因** | Claude Agent SDK：`allowed_tools` 自动批准但**不移除**工具，`disallowed_tools` 才真正阻止，未列工具落 `permission_mode` / `can_use_tool`；`PreToolUse` hook 返回 `deny` + reason | `policy.py`：deny 优先 → 再 allow；allow 为空默认全允许；拒绝时把 `[tool denied] Tool '<server>.<tool>' is denied by policy.` 返回模型并记录命中原因；发给模型的工具列表不预先过滤 |
| 6 | **工具调用超时** | OpenAI Agents SDK 函数工具 `timeout` + `error_as_result` 默认；SWE-agent `execution_timeout` / `max_consecutive_execution_timeouts` | `tool_timeout_s`（默认 30s）用 `asyncio.wait_for` 包裹 `call_tool`；超时转工具错误消息；沙箱 server 超时后 `docker rm -f` 兜底并标记失效 |
| 7 | **工具发现缓存 + 连接超时** | OpenAI Agents MCP server `cache_tools_list`、`client_session_timeout_seconds`；mcp-agent 生命周期管理 | `MCPManager` 懒连接、`list_tools` 缓存一次、`connect_timeout_s`；单个 server 失败降级（不阻塞 run），进程/应用退出时统一关闭 |
| 8 | **上下文压缩（阈值触发）** | Pydantic AI Harness compaction / OpenAI Agents Sessions 的对话历史管理思路 | 自写简化版：`estimate_tokens` 保守启发式，> 80% 窗口触发；保留 system + 最近 N 个用户轮组，其余交给 LLM 摘要（失败降级规则摘要）追加到 system；消息配对不变量；不引入向量记忆/tiktoken |
| 9 | **运行记录持久化** | OpenAI Agents `SQLiteSession`（`sessions` + `messages` 两表） | 更偏审计与评测的 `runs / turns / tool_calls` 三表（现落共享 PostgreSQL `l2` schema）：记录 token、耗时、is_error、denied、参数与结果，供 `agent runs` 查询与 L5 评测取数 |
| 10 | **Docker 隔离执行工具/服务端** | smolagents：`LocalPythonExecutor` 不是安全边界，推荐 Docker/E2B/Modal，`DockerExecutor` 透传 `container_run_kwargs`；SWE-agent 默认容器内运行 + 超时；docker/mcp-gateway 每个 MCP server 一个隔离容器、最小权限、secrets 不走 env；OpenHands 推荐 Docker 沙箱 | `sandbox.py` 用 `docker run -i --rm --network none --memory 256m --cpus 0.5 --pids-limit 64 --read-only --cap-drop ALL --security-opt no-new-privileges --user 65534:65534` 包装 stdio MCP Server；只注入显式配置的 env；超时/退出 `docker rm -f` 兜底 |
| 11 | **工具输出精简、空结果显式文案** | SWE-agent ACI：限制每次输出量（100 行）、空输出给明确提示 | 单条工具结果按 `tool_output_max_chars` 截断（头尾保留）；空结果统一为 `(tool returned no output)`；不搬 linter（L2 不是编码专用） |
| 12 | **Trace span 父子结构** | 父仓库 `docs/integration.md` 的 JSONL 字段 + OpenTelemetry/OpenAI Agents tracing 的 span 概念 | `trace.py`：`agent_run` 为根 span，`llm` / `tool` 为其子 span；共享 `trace_id`，调用 L1 时通过 `X-Trace-Id` 透传 |

## 3. 明确不借鉴（MVP 外）

| 不采纳 | 来源 | 理由 |
|---|---|---|
| 多 Agent 协作 / handoffs / swarm / 子 Agent 委派 / 团队编排 | OpenAI Agents handoffs、mcp-agent workflows、ADK 多 Agent、smolagents 多 Agent | `BOUNDARY.md` 明确列为后续迭代；MVP 只做单 Agent 循环 |
| 代码即动作（CodeAgent）与代码解释器沙箱 | smolagents `CodeAgent`、Pydantic AI Monty | 只做 tool calling；避免在 L2 再引入一层「模型写代码执行」的沙箱；Docker 沙箱只用于 MCP server |
| durable execution / 断点恢复 / Temporal 工作流 | mcp-agent、LangGraph、Pydantic AI `TemporalDurability` | MVP 单进程同步 run，不需要暂停恢复；长任务编排归 L3 |
| MCP 反向能力：Sampling / Elicitation / Roots / OAuth | mcp-agent 完整 MCP 支持；python-sdk OAuth 客户端 | L2 作为 MCP client 只需要 `tools/list` + `tools/call`；server→client 能力在 MVP 不启用（`roots` 在 2026-07-28 规范已弃用） |
| MCP 网关 / 管理平面 / 容器化全部 server 的控制面 / secrets 管理 | docker/mcp-gateway、mcp-agent mcp-c | 属于更大的控制面产品；L2 只做最小 `docker run` 包装 |
| 云端托管沙箱（E2B / Modal / Blaxel / Daytona） | E2B、smolagents 远程执行器、Pydantic AI 沙箱后端 | 需要账号/密钥，MVP 用本机 Docker（已验证可用） |
| 多模型/多 provider 直连、模型回退 | Pydantic AI、ADK、LangGraph | 模型一律走 L1 网关（OpenAI 兼容）；回退/冷却已在 L1 实现 |
| guardrails / evals 平台 / 托管 tracing UI | OpenAI Agents guardrails/tracing、Pydantic Evals、LangSmith | 评测与门禁由 L5 负责；Trace 沿用父契约 JSONL，不引入外部 tracing 服务 |
| HITL 审批暂停/恢复、逐调用确认对话框 | OpenAI Agents interruptions/approvals、ADK tool confirmation、Claude PreToolUse `ask` | L2 MVP 只做静态 allow/deny；审批流归 L3 workflow 的 `approval` 步骤 |
| Responses API / hosted tools / computer use / realtime / voice | OpenAI Agents SDK、ADK | L2 只支持 OpenAI Chat Completions 兼容协议（父契约） |
| 长期记忆 / 向量记忆 / 跨 run 会话复用 | 父 BOUNDARY 后续迭代、LangGraph memory、OpenAI Agents Sessions 跨 run 记忆 | 明确非目标；每 run 使用独立消息列表，只把记录落 PostgreSQL `l2` schema |
| 工具市场 / MCP Registry / 联网安装 | MCP Registry、docker mcp catalog | 非目标；MCP server 由配置显式声明，不做一键安装（对应 SEP-1024 的同意要求由人工编辑配置替代） |
| 分布式限流 / 多租户 RBAC / 平台鉴权 | 平台横切能力 | 归 `api-gateway` + `auth-service`（见父仓库 `docs/api-conventions.md`）；L2 不自建 |

## 4. 与父仓库契约的关系

所有借鉴都**不改变层间契约**：端口 `8200`、`/healthz`、`POST /v1/runs`、`GET /v1/runs/{run_id}`、
`GET /v1/runs`、环境变量（`AICODING_TRACE_DIR` / `AICODING_GATEWAY_URL` / `AICODING_GATEWAY_KEY`）
与 Trace JSONL 字段仍以父仓库 `docs/integration.md` 为准。

- `react_text` 工具协议是配置可选（`tool_protocol`）的内部行为，不改变 HTTP 请求/响应字段；
- `tool_calls[]` 里的 `turn` / `is_error` / `denied` / `latency_ms`、`GET /v1/runs/{run_id}` 的
  `turns_detail` 等是父契约字段的**向后兼容扩展**，不修改已有字段语义；
- L2 写入 Trace 的三类事件（`agent_run` / `llm` / `tool`）全部使用父契约规定的字段集合与 `kind` 取值；
  调用 L1 时通过 `X-Trace-Id` 请求头传递 `trace_id`，让 L1 的 `llm` 事件与 L2 事件在同一 trace 下。
