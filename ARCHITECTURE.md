# L2 Agent 运行时 · 架构约定

> 本文是**代码与模块结构的约束**，不是实现说明。目标：`BOUNDARY.md`；层间契约：父仓库 `docs/integration.md`。
> 任何新增模块必须能对应到下表的一格，并遵守依赖方向与可验证原则。

## 1. 分层与依赖方向

```
agent_runtime/__main__.py / cli.py     CLI 入口（check / run / serve / runs）          [P1/P3/P5]
        │
        ▼
agent_runtime/api/                      HTTP 协议层（FastAPI）                           [P5]
  app.py                                create_app / lifespan / GET /healthz
  runs.py                               POST /v1/runs、GET /v1/runs、GET /v1/runs/{run_id}
        │
        ▼
agent_runtime/runner.py                 RunService：一次 run 的唯一编排者（串行锁、Trace、持久化）[P3]
        │
        ├──────────────▶ agent_runtime/loop.py      ReAct 循环（纯逻辑，依赖全部注入）       [P3]
        │                        │
        │                        ├─▶ agent_runtime/llm.py      OpenAI 兼容客户端（httpx，流式 + tool_calls）[P2]
        │                        ├─▶ agent_runtime/context.py  token 估算 + 阈值压缩（截断/摘要）[P3]
        │                        └─▶ agent_runtime/policy.py   工具 allow / deny 判定               [P3]
        │
        ├──────────────▶ agent_runtime/mcp/         MCP 工具接入与沙箱
        │                  tools.py     统一工具模型 / 模型侧命名 <-> (server, tool) / schema 转换 [P2]
        │                  client.py    MCPServerConnection（mcp SDK Client：stdio / Streamable HTTP）[P2]
        │                  manager.py   MCPManager：连接生命周期、工具聚合、按名调用             [P2]
        │                  sandbox.py   沙箱 `docker run` 参数构造、容器清理、docker 可用性检查  [P4]
        │
        ├──────────────▶ agent_runtime/store/postgres.py runs / turns / tool_calls 三张表（l2 schema）[P1]
        ├──────────────▶ agent_runtime/trace.py          JSONL Trace（agent_run / llm / tool）  [P1]
        └──────────────▶ agent_runtime/config.py         TOML + env 只读配置（pydantic 校验）   [P1]
```

**依赖只能向下，禁止反向和跨层：**

- `api` 只调 `runner` / `store` / `config`；**不直接 `httpx` 调模型**、不 import `mcp`、不写 SQL。
- `runner` 是唯一编排者：组合 `loop`、`llm`、`mcp.manager`、`context`、`policy`、`store`、`trace`。
- `loop` **不 import** `mcp`、`store`、`trace`、`fastapi`、`httpx`；只依赖注入的协议对象
  （LLM 客户端协议、工具注册表协议、权限策略、事件回调），便于纯单测、不落盘不发网络。
- `mcp` 只依赖 `mcp` SDK 与标准库（`asyncio.subprocess` 调 `docker` CLI 仅用于清理/探测）；
  `client.py` / `manager.py` 不 import `store` / `api` / `llm`。
- `store` 只依赖 `asyncpg` 连接池与配置数据类，返回普通 dataclass；不 import `loop` / `mcp`。
- `trace` 是横切工具，只依赖标准库；`loop` 不直接调用它（事件由 `runner` 通过回调统一落盘）。
- `config` 不 import 任何 `agent_runtime.*` 模块。
- 同步/异步边界：HTTP 调用、MCP 调用、FastAPI 路由、`loop` 全部 `async`；
  PostgreSQL 访问异步实现（asyncpg 连接池），封在 `store/` 内。

## 2. 模块职责与公开接口

| 模块 | 文件 | 公开接口 | 阶段 |
|---|---|---|---|
| 配置 | `agent_runtime/config.py` | `AppConfig.load(path?, env?)`；pydantic 模型（`ServerConfig` / `AgentConfig` / `GatewayConfig` / `PolicyConfig` / `SandboxConfig` / `MCPServerConfig`），`extra="forbid"`；校验失败抛 `ConfigError` | P1 |
| 存储 | `agent_runtime/store/postgres.py` | `Store(db_url, schema=l2)`：`verify_schema()`；`create_run()` / `record_turn()` / `record_tool_call()` / `finish_run()` / `get_run()` / `get_run_detail()` / `list_runs()` | P1 |
| 追踪 | `agent_runtime/trace.py` | `TraceWriter(trace_dir)`：`new_trace_id()` / `new_span_id()` / `emit(kind, name, ...)`；`$AICODING_TRACE_DIR/trace.jsonl` 追加 | P1 |
| LLM 客户端 | `agent_runtime/llm.py` | `OpenAICompatClient(base_url, api_key, timeout)`：`chat_completion(payload, trace_id, timeout?, on_delta?) -> LLMResult`（`content` / `tool_calls` / `finish_reason` / `usage` / `latency_ms`）；`LLMError` | P2 |
| MCP 工具模型 | `agent_runtime/mcp/tools.py` | `ToolBinding(server, tool, model_name, description, parameters)`；`to_openai_tools(bindings)`；`normalize_tool_result(CallToolResult) -> (text, is_error)`；`decode_model_name()` | P2 |
| MCP 连接 | `agent_runtime/mcp/client.py` | `MCPServerConnection(name, config, sandbox_cfg?, base_dir?)`：`connect()` / `list_tools()` / `call_tool(name, arguments, timeout)` / `terminate()`（沙箱先 `docker rm -f` 再关会话）/ `close()`；`MCPClientError` / `MCPConnectError` / `MCPToolTimeout`；`sandbox=true` 的 stdio server 用 `docker run -i --rm` 作为 SDK 的 stdio 子进程，启动超时改用 `SandboxSpec.startup_timeout_s` | P2/P4 |
| MCP 管理 | `agent_runtime/mcp/manager.py` | `MCPManager(servers, connect_timeout_s?, tool_timeout_s?, tool_output_max_chars?, sandbox_cfg?, base_dir?)`：`ensure_started()` / `get_tools()` / `resolve()` / `resolve_canonical()` / `get_connection(name)` / `call_tool(server, tool, arguments, timeout)` / `aclose()`；server 级失败降级并记录；超时/协议异常标记失效并 `terminate()`，下次 `ensure_started()` 重连 | P2/P4 |
| 沙箱 | `agent_runtime/mcp/sandbox.py` | `SandboxSpec`（`from_configs(sandbox, server)` 合并全局默认与单 server 覆盖）；`new_container_name(server) -> str`（`aicoding-l2-<server>-<8hex>`）；`build_docker_run_args(name, image, cmd, args, spec, mounts, env, base_dir) -> list[str]`；`resolve_mounts()` / `validate_mounts()`（`:ro` 强制、相对路径按配置目录解析、宿主路径必须存在）；`cleanup_container(name)`（拒绝非 `aicoding-l2-` 前缀）；`docker_available() -> bool`；`list_sandbox_containers() -> list[str]` | P4 |
| 权限 | `agent_runtime/policy.py` | `ToolPolicy(allow, deny)`：`decide(server, tool) -> PolicyDecision(allowed, reason, matched_rule)`；`from_config(default_allow, default_deny, request_allow?, request_deny?)`；规则语法 `*` / `server.*` / `server.tool`，deny 优先 | P3 |
| 上下文 | `agent_runtime/context.py` | `estimate_tokens(messages) -> int`；`needs_compaction(messages, cfg) -> bool`；`async compact_messages(messages, cfg, llm?, trace_id?, model?) -> CompactionResult`；`truncate_tool_output(text, max_chars) -> str`；`validate_message_pairing(messages) -> list[str]` | P3 |
| ReAct 循环 | `agent_runtime/loop.py` | `async run_loop(request, cfg, llm, tools, policy, callbacks?, executor?, trace_id?) -> LoopResult`；不落盘；`LoopResult` 含 `status / final_answer / turns / tool_calls / compactions / input_tokens / output_tokens / denied_tool_calls`；`RunRequest` / `LoopCallbacks` | P3 |
| 编排 | `agent_runtime/runner.py` | `RunService(config, store, trace_writer, llm, mcp_manager)`：`run(RunRequest) -> RunResult`；`get_run(run_id)` / `list_runs()`；`aclose()`；内部 `asyncio.Lock` 串行执行 run | P3/P5 |
| HTTP API | `agent_runtime/api/app.py` | `create_app(config, store, service) -> FastAPI`；lifespan 建/关 `RunService`；`GET /healthz` | P5 |
| HTTP API | `agent_runtime/api/runs.py` | `POST /v1/runs`、`GET /v1/runs/{run_id}`、`GET /v1/runs` | P5 |
| CLI | `agent_runtime/cli.py` | `main(argv) -> int`：`check` / `run` / `serve` / `runs list` / `runs show`；console script `agent` | P1/P3/P5 |
| 入口 | `agent_runtime/__main__.py` | `python -m agent_runtime ...` → `cli.main()` | P1 |

## 3. 关键设计约束（实现前先读 `docs/explanation/design.md`）

### 3.1 一次 run 的生命周期（固定顺序）

```
POST /v1/runs 或 CLI agent run
  → 校验请求（task 非空；max_turns/tools_allow/tools_deny/trace_id 可选）
  → 生成 run_id = run_<16hex>；trace_id = 请求值或 tr_<16hex>
  → store.create_run(status="running")
  → MCPManager.ensure_started()（懒连接、发现工具；单个 server 失败降级为警告，不阻塞 run）
  → 构建 messages：[system, user(task)]
  → loop.run_loop(...)（纯逻辑）：
      每一轮：
        1) context.needs_compaction() → 需要则 compact_messages()
        2) llm.chat_completion(messages, tools, stream=cfg.use_stream, trace_id) → 回调 on_llm
        3) 无 tool_calls → 结束：status="ok"，final_answer=content
        4) 有 tool_calls → 追加 assistant 消息（含 tool_calls）
             逐个 tool_call：
                a) policy.decide(server, tool) → 拒绝：构造 denied tool 消息（不调用）
                b) 允许：MCPManager.call_tool(timeout=tool_timeout_s) → 归一化结果
                c) 异常/超时 → 构造 error tool 消息（不抛给循环）
                d) 追加 role="tool" 消息（tool_call_id 对应）；回调 on_tool
            检查 max_turns / max_tool_calls：超限结束（status="max_turns"）
  → 写 turns / tool_calls / runs 完成行
  → TraceWriter.emit(kind="agent_run") + 期间每个 llm/tool 事件
  → 返回 RunResult（status = ok | max_turns | error）
```

- **run 同步执行**：`POST /v1/runs` 等 run 结束后返回结果（MVP 不做异步队列/轮询）。
- **串行执行**：`RunService` 用 `asyncio.Lock` 串行化 run（避免多个 run 共享 stdio MCP session 的并发问题）；
  HTTP 请求排队等待，不返回 409。扩展点：每 run 独立 MCP session（后续迭代）。
- **致命错误**只有配置/网关/LLM 调用失败（`LLMError`）：`status="error"`，其余能返回给模型的错误都走 tool 消息。
- **LLM 调用失败不在 L2 重试**：回退/冷却由 L1 网关负责（避免重复计费与重复工具调用）；L2 直接以
  `status="error"` 结束并把原因写入 `runs.error` 与 Trace。

### 3.2 Agent loop 与消息协议（`loop.py`）

- 消息使用 OpenAI Chat Completions 格式：`system` / `user` / `assistant`（`content` + 可选 `tool_calls`）/
  `tool`（`tool_call_id` + `content`）。**原生 tool_calls 是主协议**。
- 终止条件：① 模型返回无 `tool_calls` 的 assistant 消息（最终答案）；② 达到 `agent.max_turns`（默认 8）
  或 `agent.max_tool_calls`（默认 16，0 表示不限）→ `status="max_turns"`；③ 致命错误 → `status="error"`。
- 每轮最多执行该响应中的全部 tool_calls；工具按响应顺序**串行**执行（MVP 不并行，便于审计与确定性）。
- 工具错误语义（借鉴 MCP 规范与 OpenAI Agents SDK）：
  - MCP 工具返回 `isError=true` → tool 消息内容加 `[tool error] ` 前缀，`is_error=true`，模型可继续自纠；
  - 权限拒绝 → `[tool denied] Tool '<server>.<tool>' is denied by policy.`，`denied=true`，`is_error=true`；
  - 超时/连接异常/协议错误 → `[tool error] ...`，`is_error=true`，不抛出循环；
  - 未知工具名（模型幻觉）→ `[tool error] Unknown tool ...`，不抛出循环。
- assistant 消息即使 `content` 为空也要保留（带 `tool_calls`），保证下一轮协议合法。
- `max_turns` 达到时 `final_answer` 取最后一条 assistant 的 `content`（可能为空），`error` 写明原因。
- **文本 ReAct 降级协议** `agent.tool_protocol = "react_text"`（默认 `native`）：
  - 背景：P0 实测时 L0 API 忽略 `tools` 字段、不产生 `tool_calls`；**L0 P7 已补齐原生工具调用**
    （`tools` / `tool_choice` / `tool_calls` / `role="tool"`；L0 56 项测试 + 真实 Qwen3-0.6B 经 L1 实测通过，
    见 `../L0-inference-engine/findings.md` §9），因此 native 是真实 L1+L0 链路的主路径；
    `react_text` 保留为「不支持 `tools` 的模型/后端」的可选降级协议；
  - 形态：system 提示约定模型每轮只输出一个 JSON 对象：
    `{"tool": "<server>.<tool>", "arguments": {...}}` 或 `{"final_answer": "..."}`；
    `loop.py` 解析（容错提取第一个 JSON 对象）后走**同一套**工具执行/权限/记录逻辑；
  - 解析失败：追加一条提示消息让模型重试，计入轮数；连续失败达 `max_turns` 结束；
  - 该协议不改变 native 主路径，也不改变对父层的 API 契约。
- `loop.py` 通过 `callbacks`（`on_turn_start / on_llm / on_tool / on_compaction`）向 `runner` 报告事件，
  自身不写库、不写 Trace。

### 3.3 MCP 工具接入（`mcp/`）

- **只用官方 MCP Python SDK**（`mcp>=2,<3`，本机 PyPI 最新 2.4.1）作为客户端；不在本仓库重写 JSON-RPC 协议。
  实际 API 在 P2 安装后以 `mcp.Client` / `StdioServerParameters` / `ListToolsResult` / `CallToolResult` 为准。
- **两种 transport**（对齐父契约与 BOUNDARY）：
  - `stdio`：`StdioServerParameters(command, args, env, cwd)`，SDK 启动子进程并走行分隔 JSON-RPC；
    `sandbox=true` 时 `command="docker"`，`args` 为 `build_docker_run_args(...)`（见 §3.6）。
  - `http`：Streamable HTTP，`Client(url, headers=...)`；配置 `url` 必须为 `http(s)://...`。
    HTTP MCP Server 由外部运维部署，**不在 L2 沙箱内**（威胁模型明确）。
- **连接生命周期**：`MCPManager` 懒连接（首次 run 时）；每个 enabled server 建立一个 session，
  `list_tools()` 结果缓存为 `ToolBinding`；进程退出（`RunService.aclose` / FastAPI lifespan）关闭所有 session。
  - 连接/初始化/`list_tools` 的总超时 `agent.connect_timeout_s`（默认 15s）。
  - 单个 server 连接失败：记录日志与 `agent_run.attrs.unavailable_servers`，其余 server 正常；不阻塞 run。
  - 工具调用超时后：若为沙箱 server，`sandbox.cleanup_container()` 并标记连接失效，下次 run 重新连接。
- **模型侧工具命名**：OpenAI function name 需满足 `^[a-zA-Z0-9_-]{1,64}$`（且不能含 `.`）。
  - 内部唯一标识：`(server, tool)`；策略规则写可读形式 `server.tool`。
  - 发给模型：`<server_safe>__<tool_safe>`，非法字符替换 `_`；超过 64 字符时保留前 55 位 + `_` + 8 位
    sha1（按 `server.tool`）；发生冲突同样加短哈希；`ToolRegistry` 维护 `model_name -> ToolBinding` 映射。
- **schema 转换**：`Tool.inputSchema`（JSON Schema）直接作为 `function.parameters`（缺失时用空 object schema）；
  `description` 取 `Tool.description`；`ToolAnnotations` 仅作为提示文本附加，**不用于安全判断**（MCP 规范：
  客户端必须把 annotations 视为不可信）。
- **结果归一化**（`normalize_tool_result`）：
  - `content` 中 `TextContent` 按顺序拼接（`\n`）；
  - 图片/音频/资源链接/嵌入资源 → 文本占位（如 `[image omitted: image/png, 1234 bytes]`）；
  - 无文本内容但有 `structuredContent` → `json.dumps(..., ensure_ascii=False)`；
  - `isError=true` → 文本前缀 `[tool error] `，`is_error=true`；
  - 最终文本按 `agent.tool_output_max_chars`（默认 4000）头尾截断：
    `... [truncated N chars] ...`。
- **错误分类**（对齐 MCP 规范 tools.mdx）：工具执行错误（`isError`）交给模型自纠；
  协议错误（JSON-RPC error / 连接断开 / 超时）由 L2 转成 `[tool error]` 工具消息给模型，不中断 run。
- **工具发现时机**：首次 run 前一次性发现并缓存；MVP 不订阅 `tools/list_changed` 通知（后续迭代）。

### 3.4 工具权限（`policy.py`）

- 规则语法（简单可预测，不支持正则/前缀通配）：
  - `*`：所有工具；
  - `server.*`：某 server 的全部工具；
  - `server.tool`：精确匹配。
- 判定顺序：**deny 优先，再 allow**：
  1. 命中 deny → 拒绝（reason 写明命中的规则）；
  2. allow 非空时：未命中 allow → 拒绝；
  3. allow 为空 → 默认允许。
- 合并规则：请求的 `tools_allow` / `tools_deny` 为 `null`/缺省时用配置 `[policy]` 的 `default_allow` /
  `default_deny`；请求显式传入（含 `[]`，表示不允许任何工具）则**替换**对应默认值。
- 拒绝行为：不调用工具；向模型返回 `[tool denied]` tool 消息；`tool_calls.denied=1`、`is_error=1`；
  Trace `tool` 事件 `status="error"` + `attrs.denied=true`；**Agent 继续运行**（BOUNDARY 验收要求）。
- 工具列表**不过滤**被 deny 的工具（策略执行层是权威拦截点）；这样验收可观察到「模型尝试调用 deny 工具 → 被拒 → 继续」。

### 3.5 上下文管理（`context.py`）

- **估算**：`estimate_tokens(messages)` 用保守启发式（不引入 tokenizer 依赖）：
  每条消息固定 6 token 开销 + 文本字符 `ASCII/4 + 非 ASCII/1.5` 向上取整 + `tool_calls` JSON 同口径；
  `estimate_tokens` 只用于触发决策，真实用量一律以 L1/L0 返回的 `usage` 为准并落库。
- **阈值**：每轮 LLM 调用前检查 `estimate_tokens(messages) > context_window_tokens * compact_threshold_ratio`
  （默认 12288 × 0.8），超过则压缩。
- **压缩流程**（按顺序）：
  1. 单条 tool 结果超过 `tool_output_max_chars` 先截断（写入时已截断，压缩时再次确保）。
  2. 保留 system 消息 + 最近 `keep_recent_turns`（默认 2）个**用户轮组**（user 消息及其后的
     assistant/tool 消息组）；其余为待压缩区。
  3. 若 `summarize=true` 且待压缩区非空：调用一次不带 tools 的 LLM 生成摘要（超时/失败则跳过），
     把摘要**追加到原 system 消息**（保持单 system 消息，避免模板兼容问题）；待压缩区被丢弃。
  4. 降级（`summarize=false`、调用失败或摘要为空）：把待压缩区转成规则摘要（每条消息截取前 200 字符，
     总量 ≤ 2000 字符）追加到 system 消息。
  5. 仍超过 `context_window_tokens` 硬上限：从保留区最旧轮组开始整组丢弃（至少保留最后一组），
     并把保留的 tool 结果截到 500 字符；若只剩最后一组仍超限，截断最长消息内容直到满足估算上限。
- **不变量**（每轮必须成立，单测覆盖）：
  - 首条为 `system`；
  - 不出现孤立的 `tool` 消息（其 `tool_call_id` 必须对应前文某个 assistant 的 `tool_calls`）；
  - 每个含 `tool_calls` 的 assistant 消息后都有完整的对应 tool 消息组（丢弃时整组丢弃）；
  - 压缩永不抛异常；压缩次数记入 `agent_run.attrs.compactions` 与 `turns` 记录。
- 非目标：不引入向量记忆、长期记忆、tiktoken；不做逐 token 精确预算（后续可替换 `estimate_tokens` 实现）。

### 3.6 Docker 沙箱（`mcp/sandbox.py` + `mcp/client.py`）

- 适用范围：**仅 stdio MCP Server**。配置 `sandbox = true` 时必须 `transport = "stdio"`（配置校验拒绝其他组合）。
- 实现方式：`stdio_client` 启动的"服务端进程"就是 `docker run -i --rm ...`（docker CLI），
  容器内 stdout/stdin 即 MCP JSON-RPC 通道；**不引入 docker Python SDK**。
- 默认容器参数（`[sandbox]` 可配，单 server 可覆盖 `image/memory/cpus/pids_limit/network/read_only/user/startup_timeout_s`）：
  - `--network none`（`network = true` 时改 `bridge`，默认 false）
  - `--memory 256m --memory-swap 256m --cpus 0.5 --pids-limit 64`
  - `--read-only --tmpfs /tmp:rw,size=64m,noexec,nosuid`
  - `--cap-drop ALL --security-opt no-new-privileges`
  - `--user 65534:65534`
  - `--name aicoding-l2-<server>-<8hex>`（唯一名，用于超时/退出后 `docker rm -f` 兜底）
  - 无 `-p` 端口映射；环境变量只传配置里显式声明的 `env`（**不**透传宿主环境，防密钥泄漏）
  - `mounts`（`host_path:container_path[:ro]`）：相对路径相对**配置文件所在目录**解析为绝对路径后，
    转成 `--mount type=bind,src=...,dst=...,readonly`（必须显式 `:ro`，否则 `agent check` 报错）
- 超时：启动 + MCP initialize 受 `sandbox.startup_timeout_s`（默认 60s）约束；单次 `tools/call` 受
  `agent.tool_timeout_s`（默认 30s）约束；超时后先 `docker rm -f <name>` 杀容器再关闭会话（`terminate()`），
  标记该 server 连接失效，下次 `ensure_started()` 重新连接（新容器名）。
- 清理：MCP session 关闭时先退出 stdio 上下文（关 stdin → 容器 `--rm` 退出），再 `docker rm -f` 兜底；
  容器名统一 `aicoding-l2-*`，`cleanup_container` 拒绝删除非该前缀容器；`agent check` 提示遗留容器。
- 检测：`agent check` 在存在 `sandbox=true` 的 server 时调用 `docker_available()`（`docker info`），
  不可用则退出非 0 并给出提示；同时校验 `mounts`（宿主路径存在、显式 `:ro`）并提示遗留容器。
- 沙箱威胁模型见 `docs/explanation/sandbox-threat-model.md`（P4 交付）。

### 3.7 PostgreSQL 存储模型（`store/postgres.py`，schema `l2`，Flyway 迁移 `migrations/V1__init_schema.sql`）

三张表（`BIGSERIAL` 主键、`BOOLEAN` 标志、`search_path=l2,public`）：

```sql
runs(
  run_id TEXT PRIMARY KEY,          -- run_<16hex>
  trace_id TEXT NOT NULL,
  task TEXT NOT NULL,
  model TEXT,
  status TEXT NOT NULL,             -- running | ok | max_turns | error
  final_answer TEXT,
  error TEXT,
  turns INTEGER NOT NULL DEFAULT 0,
  tool_calls_count INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,         -- UTC YYYY-MM-DDTHH:MM:SSZ
  finished_at TEXT
)
turns(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  turn_index INTEGER NOT NULL,      -- 1 起
  assistant_content TEXT,
  tool_call_count INTEGER NOT NULL DEFAULT 0,
  finish_reason TEXT,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
)
tool_calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  turn_index INTEGER NOT NULL,
  call_id TEXT NOT NULL,
  server TEXT NOT NULL,
  tool TEXT NOT NULL,
  arguments_json TEXT NOT NULL,
  result_text TEXT,
  is_error INTEGER NOT NULL DEFAULT 0,
  denied INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
)
```

- 索引：`turns(run_id)`、`tool_calls(run_id)`、`runs(created_at)`。
- 查询：`get_run_detail(run_id)` 返回 run + 按 `turn_index` 排序的 turns + tool_calls；
  `list_runs(limit, offset, status?)` 按 `created_at DESC`。
- 取舍：不引入 ORM；DDL 由 Flyway 迁移管理，应用启动仅 `verify_schema()`；
  异步 `asyncpg` 连接池 + 单进程串行 run。

### 3.8 HTTP API 与 CLI 契约

**HTTP（`:8200`，与父仓库契约一致）**

- `GET /healthz` → `{"status":"ok"}`。
- `POST /v1/runs`
  - 请求：`{task, model?, tools_allow?, tools_deny?, max_turns?, trace_id?}`（`task` 非空字符串）。
  - 同步执行，200 返回：
    ```json
    {
      "run_id": "run_xxx", "trace_id": "tr_xxx", "status": "ok | max_turns | error",
      "final_answer": "... | null", "error": null, "model": "qwen3-0.6b",
      "turns": 2, "latency_ms": 1234.5,
      "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
      "tool_calls": [
        {"call_id": "call_1", "turn": 1, "server": "calc", "tool": "add",
         "arguments": {"a": 1, "b": 2}, "result": "...",
         "is_error": false, "denied": false, "latency_ms": 12.0}
      ]
    }
    ```
  - run 本身失败（`status=error`）也返回 200 + `status`/`error` 字段；请求校验失败 422；
    未预期内部异常 500。
- `GET /v1/runs/{run_id}` → 200：run 字段 + `task` / `created_at` / `finished_at` + `turns_detail[]` + `tool_calls[]`；
  未知 `run_id` → 404。
- `GET /v1/runs?limit=50&offset=0&status=` → `{"runs": [ ...run 摘要（不含 turns_detail）... ], "total": n}`，
  按 `created_at DESC`。
- 错误体（L2 自有 API）：`{"error": {"message": "...", "type": "...", "code": "..."}}`；
  404 用 `code="run_not_found"`；422 保留 FastAPI 默认结构（详见 `docs/reference/api.md`）。

**CLI（console script `agent`，等价于 `python -m agent_runtime`）**

| 命令 | 行为 |
|---|---|
| `agent check [--config PATH]` | 校验配置、初始化 DB、检查 docker（配置了沙箱时，含 mounts 校验与遗留容器提示）、检查网关 Key 是否存在；打印摘要，失败退出非 0 |
| `agent run "<task>" [--config PATH] [--model M] [--allow RULE ...] [--deny RULE ...] [--max-turns N] [--trace-id ID] [--json] [--no-stream]` | 执行一次 run；进度/工具摘要写到 stderr，最终答案写到 stdout（`--json` 输出完整结果 JSON） |
| `agent serve [--config PATH] [--host H] [--port P]` | 启动 HTTP API（uvicorn，默认 `server.host:server.port` = `127.0.0.1:8200`） |
| `agent runs list [--config PATH] [--limit N] [--offset N] [--status S]` | 列出运行记录 |
| `agent runs show <run_id> [--config PATH] [--json]` | 查看运行详情（轮次、工具调用、token、耗时） |

- 退出码：`0` = `ok`；`1` = `error`（运行失败 / 配置或连接错误）；`2` = `max_turns`。
- 配置查找顺序：`--config` > `AICODING_AGENT_CONFIG` > `./agent.toml` > 内置默认；文件不存在时用内置默认
  （`docs/config.example.toml` 只是示例）。

**配置结构（TOML，字段与 `docs/config.example.toml` 一致）**

- `[server]`：`host`、`port`、`database_url`、`db_schema`、`trace_dir`
- `[agent]`：`model`、`max_turns`、`max_tool_calls`、`tool_protocol`（`native` | `react_text`）、`use_stream`、
  `tool_timeout_s`、`connect_timeout_s`、`llm_timeout_s`、`context_window_tokens`、`compact_threshold_ratio`、
  `keep_recent_turns`、`tool_output_max_chars`、`summarize`
- `[gateway]`：`base_url`、`api_key_env`
- `[policy]`：`default_allow`、`default_deny`
- `[sandbox]`：`image`、`memory`、`cpus`、`pids_limit`、`network`、`read_only`、`user`、`startup_timeout_s`
- `[[mcp_servers]]`：`name`（唯一，`^[a-zA-Z0-9_-]+$`）、`transport`（`stdio` | `http`）、`enabled`；
  - `stdio`：`command`、`args`、`env`、`cwd`、`sandbox`、`mounts`、可选覆盖 `[sandbox]` 字段
  - `http`：`url`、`headers`、`timeout_s`
- 校验规则：`transport="http"` 时 `sandbox` 不得为 true；`sandbox=true` 需要 `command`；`mounts` 必须 `:ro`；
  `compact_threshold_ratio ∈ (0, 1]`；端口 1–65535；未知字段报错（`extra="forbid"`）。

**环境变量（与父仓库 `docs/integration.md` 一致，优先级 命令行 > 环境变量 > TOML > 默认）**

| 变量 | 默认 | 说明 |
|---|---|---|
| `AICODING_TRACE_DIR` | `./traces` | Trace JSONL 目录，覆盖 `server.trace_dir` |
| `AICODING_GATEWAY_URL` | `http://127.0.0.1:8100/v1` | 覆盖 `gateway.base_url` |
| `AICODING_GATEWAY_KEY` | 无 | 网关 Bearer Key；`gateway.api_key_env` 指定读取哪个环境变量（默认此名） |
| `AICODING_AGENT_CONFIG` | 无 | 配置文件路径 |

### 3.9 Trace（`trace.py`）

严格使用父仓库 `docs/integration.md` §2 的事件字段：`ts / trace_id / span_id / parent_id / layer / kind /
name / model / input_tokens / output_tokens / cost_usd / latency_ms / status / error / attrs`。

| kind | 何时写 | name | parent_id | 关键字段 / attrs |
|---|---|---|---|---|
| `agent_run` | run 结束（异常也在 finally 写） | `agent_run` | `null` | `latency_ms` 总耗时；`input_tokens`/`output_tokens` 汇总；`status` ok/error；`attrs`: `turns`、`tool_calls`、`compactions`、`denied_tool_calls`、`model`、`unavailable_servers`、`protocol` |
| `llm` | 每轮模型调用后 | `chat_completion` | `agent_run` 的 `span_id` | `model`、`input_tokens`、`output_tokens`、`latency_ms`、`status`、`attrs`: `turn`、`finish_reason`、`tool_call_count`、`stream` |
| `tool` | 每次工具调用（含被拒绝/未知工具）后 | `<server>.<tool>`（可读原始名） | `agent_run` 的 `span_id` | `latency_ms`、`status` ok/error、`error`；`attrs`: `turn`、`call_id`、`server`、`tool`、`denied`、`is_error` |

- `trace_id` 优先取请求传入值，否则新建 `tr_<16hex>`；`span_id`/`span` 均 `sp_<16hex>`。
- 调用 L1 时通过请求头 `X-Trace-Id: <trace_id>` 传递同一 trace_id（L1 会在响应头回传），
  使 L1 写入的 `llm` 事件（`layer="L1"`）与 L2 事件在同一 trace 下。L2 自己的 `llm` 事件（`layer="L2"`）
  是运行时侧观测，与 L1 的网关侧 `llm` 事件并存，用 `layer` 区分。
- 写入：`<trace_dir>/trace.jsonl`（与 L1 共文件、追加模式）；模块级写锁；写失败只告警不影响主流程
  （与 L1 `gateway/api/trace.py` 同策略）。`cost_usd` L2 侧恒为 `0.0`（成本由 L1 记账）。

### 3.10 禁止黑盒与依赖白名单

- **运行期依赖白名单**：`fastapi / uvicorn / httpx / pydantic / mcp` + Python 标准库
  （`tomllib`、`asyncio`、`subprocess`、`uuid`、`json`、`hashlib`、`logging`、`argparse` 等）+ `asyncpg`。
- **禁止**引入现成 Agent 框架：LangChain / LangGraph / OpenAI Agents SDK / mcp-agent / smolagents /
  Pydantic AI / CrewAI / AutoGen 等——agent loop、权限、压缩是本项目的核心作品，必须在本仓库可读可测。
- **禁止**引入 `openai` SDK：用 `httpx` 直接调 OpenAI 兼容协议（与 L1 的 `OpenAICompatClient` 同风格）。
- **禁止**自己实现 MCP 线协议：客户端一律用官方 `mcp` SDK；服务端示例（`examples/mcp/`）可以用标准库
  实现最小 JSON-RPC，用作测试夹具与沙箱演示。
- **不引入 docker Python SDK**：沙箱通过 `docker` CLI 参数实现（参数即文档，少一个依赖）；
  清理/探活走 `asyncio.create_subprocess_exec("docker", ...)`。
- 禁止把测试写成对真实外部服务的强依赖（除显式 `skipif` 的集成测试）。
- 日志用标准库 `logging`；Trace 独立 JSONL，不混在日志里。

## 4. 与父仓库契约的对应

| 契约项 | L2 落点 |
|---|---|
| 端口 8200 | `server.port` 默认 8200 |
| `GET /healthz` | `api/app.py` |
| `POST /v1/runs`、`GET /v1/runs/{run_id}`、`GET /v1/runs` | `api/runs.py` |
| 模型调用走 `AICODING_GATEWAY_URL` + `AICODING_GATEWAY_KEY` | `llm.py` + `config.py` |
| CLI `agent run "<task>"` | `cli.py`（console script + `python -m agent_runtime`） |
| Trace JSONL 共享 `trace_id`（`agent_run` / `llm` / `tool`） | `trace.py` + `X-Trace-Id` 请求头 |
| 被 L3 作为 agent 步骤调用、被 L5 评测 | REST API（§3.8） |

## 5. 变更控制

- 新增模块必须能对应到 §2 表格的一格；分层或依赖方向变化先改本文。
- 对外契约（HTTP 字段、环境变量、Trace 格式）以父仓库 `docs/integration.md` 为准；L2 不改父契约，
  如需新增字段必须回到父仓库同步文档。
- `docs/explanation/design.md` 讲原理与取舍；`docs/reference/database-schema.md` 为 3 表 DDL 事实源；
  `docs/reference/trace.md` 为 Trace 事件事实源；`docs/README.md` 为 Diátaxis 四象限文档索引；新增文档必须登记。
- 文档架构约定：`docs/tutorials/`（从零上手）、`docs/how-to/`（具体任务）、
  `docs/reference/`（可查事实清单：API / CLI / 配置 / 数据库 / Trace / 工具协议）、
  `docs/explanation/`（原理与取舍、调研对照、交付物设计）、`docs/phase-reports/`（P0–P6 四段式阶段报告）；
  `docs/config.example.toml` 保持原位（`tests/test_config.py` 硬编码引用）。
