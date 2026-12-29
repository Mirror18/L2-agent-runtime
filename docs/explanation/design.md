# L2 Agent 运行时 · 设计原理与取舍

> 本文讲**为什么这样设计**；代码/模块约束见 `../../ARCHITECTURE.md`，实测事实见 `../../findings.md`，
> 成熟项目对照见 `references.md`。

## 1. 设计目标与约束

- **目标**：一个能独立跑、能演示、能与 L1 网关 / MCP server 真实串联的最小 Agent 运行时
  （ReAct loop + MCP 工具 + Docker 沙箱 + 权限 + 上下文管理 + 运行记录 + CLI/HTTP API）。
- **约束**（来自 `BOUNDARY.md` 与父仓库 `docs/integration.md`）：
  - 模型只通过 L1 网关（OpenAI 兼容，`AICODING_GATEWAY_URL` + `AICODING_GATEWAY_KEY`）；
  - 端口 `8200`，`/healthz`、`/v1/runs`、`/v1/runs/{run_id}`、`/v1/runs`；
  - CLI `agent run "<task>"`；Trace JSONL 写 `$AICODING_TRACE_DIR` 并共享 `trace_id`；
  - 单进程 Python 3.12，依赖白名单（无 Agent 框架）。
- **非目标**（详见 §10）：多 Agent、长期/向量记忆、durable execution、Web UI、工具市场、多租户 RBAC。

## 2. 总体数据流

```
CLI / HTTP :8200
      │  RunRequest{task, model?, tools_allow?, tools_deny?, max_turns?, trace_id?}
      ▼
RunService（串行锁 + 编排）
      ├─▶ Store(PostgreSQL l2 schema)：runs / turns / tool_calls
      ├─▶ TraceWriter(JSONL)：agent_run / llm / tool（共享 trace_id）
      ▼
run_loop
      ├─ context.needs_compaction → compact_messages（LLM 摘要 / 规则降级）
      ├─ llm.chat_completion（httpx → L1 :8100，流式聚合 tool_calls + usage）
      ├─ policy.decide(server, tool)  ← allow / deny（deny 优先）
      └─ mcp.call_tool（stdio 直跑 / stdio + docker run 沙箱 / Streamable HTTP）
```

关键取舍：**`loop` 是纯逻辑模块**（LLM、工具、策略、压缩、回调全部注入），`runner` 是唯一负责落盘、
写 Trace、持锁的编排者。这样单测可以不起 HTTP、不碰 PostgreSQL、不起子进程，验证循环状态机与消息不变量。

## 3. 为什么自写 Agent loop（而不是用现成框架）

- 本项目是「按层从零构建」的作品，L2 的核心就是 agent loop、权限模型、上下文管理、沙箱边界；
  用 LangGraph / OpenAI Agents SDK / mcp-agent 会把核心变成配置。
- 但**不重复造轮子**：MCP 线协议用官方 `mcp` SDK（协议复杂且演进快）；模型 HTTP 客户端用 `httpx`
  手写（与 L1 的 `OpenAICompatClient` 同风格），不引入 `openai` SDK —— 少一个重依赖、协议字段完全可控、
  便于用 `MockTransport` 做确定性测试。
- 借鉴的是成熟项目的**机制**（见 `references.md` §2）：max_turns 终止、工具错误回模型自纠、
  isError 语义、deny 优先权限、超时 error-as-result、运行记录持久化、Docker 隔离等。

### 3.1 native tool_calls 为主协议 + `react_text` 可选降级

- 主协议：OpenAI `tools` 定义 + 模型返回 `tool_calls` + `role="tool"` 回填。它是父契约（OpenAI 兼容）
  的原生形态，也是 L5 评测与主流模型的通用路径。
- L0 联动（已闭环）：P0 时点实测 L0 API 只有 role/content、忽略 `tools`（见 `../../findings.md`）；
  **L0 P7 已按「下层需要时补齐」在 API/模板层补齐原生工具调用**（`tools` / `tool_choice` / `tool_calls` /
  `role="tool"`；`tool_choice` 的 `none` / function 过滤 / `auto` 生效，`required` 仅透传），
  真实 Qwen3-0.6B 的非流式/流式工具调用、tool 结果回填与经 L1 网关透传均已实测通过
  （`findings.md` 2026-12-26 更新节）。因此真实 L1+L0 链路直接走 `native`，P6 端到端验收用 native tool_calls。
- `react_text`（配置可选，默认不启用）：若接入不支持 `tools` 的模型/后端，可切换到文本 JSON 协议：
  system 提示要求模型输出 `{"tool": "server.tool", "arguments": {...}}` 或 `{"final_answer": "..."}`，
  由 `loop.py` 容错解析（提取第一个 JSON 对象）后走**同一套**权限/执行/记录/压缩逻辑。
- 取舍：`react_text` 只在 L2 内部、由配置切换，不改变任何对父层的 API 契约；
  保留它是为了「换模型不改运行时」，不再作为真实 L0 链路的必需项。
- 风险：0.6B 小模型遵循 JSON 指令的稳定性有限 → 解析失败作为可重试的提示消息并计入 max_turns，
  实测数据写 `findings.md`；不把不稳定行为隐藏成「成功」。

## 4. MCP 工具接入的取舍

- **官方 SDK 客户端**：`mcp>=2,<3`（当前 2.4.1）的 `Client` 统一支持 stdio（`StdioServerParameters`）
  与 Streamable HTTP（URL），自带 `list_tools` / `call_tool` / read timeout；不自己写 JSON-RPC 行协议。
- **两种 transport 都要真实接入**：BOUNDARY 验收要求 stdio 与 HTTP 各 1 个示例 server 都能列工具并调用；
  测试里 stdio 用标准库实现的最小 MCP server（子进程）与 HTTP 用本地启动的 Streamable HTTP server，
  都走真实 SDK 客户端，不 mock 传输层。
- **连接生命周期**：懒连接 + 首次 `list_tools` 缓存 + 进程退出关闭；单 server 连接失败降级为警告，
  不影响其他 server 与纯对话 run。好处：启动快、单个坏 server 不拖垮整个运行时；
  代价：MVP 不感知 `tools/list_changed`（后续迭代）。
- **单进程串行 run**：stdio MCP session 是单子进程连接，多个并发 run 共用会互相干扰响应路由；
  MCP SDK 客户端本身支持并发请求 ID，但为确定性、可审计与简单，`RunService` 用一把 `asyncio.Lock`
  串行执行 run（HTTP 请求排队）。BOUNDARY 不要求并发；扩展点是「每 run 独立 session」。
- **工具命名**：OpenAI function name 限制 `[A-Za-z0-9_-]{1,64}`，而 MCP 工具名可含 `.` 等字符 →
  发给模型用 `<server_safe>__<tool_safe>`，内部维护回 `(server, tool)` 的映射并提供可读 `server.tool`
  给权限规则/Trace；超长/冲突加 8 位 sha1 后缀保证唯一。
- **结果归一化**：`content` 文本优先，非文本给占位，无文本时回退 `structuredContent` JSON；
  `isError=true` 变成模型可见的 `[tool error]`；限制单条输出长度（防上下文被单次工具输出打爆，
  借鉴 SWE-agent ACI 的输出限制）。
- **权限不在工具列表层过滤**：给模型的工具列表保留全部已发现工具，由策略执行层做权威拦截。
  理由：① 验收要求能观察到「模型调用 deny 工具 → 被拒 → Agent 收到错误继续」；② 模型是否遵守列表
  不可信，执行层拦截才是安全边界。代价：多消耗一点工具 schema token（MVP 可接受）。

## 5. 工具权限（`policy.py`）

- 规则只有三种形态：`*`、`server.*`、`server.tool`；不做正则/前缀通配/优先级权重 —— 简单、可预测、
  可写单测、用户易理解。
- **deny 优先于 allow**：与防火墙/ACL 直觉一致，避免「既在 allow 又在 deny」的歧义；
  默认配置 `default_allow=["*"]`、`default_deny=[]`（本地运行时开箱可用）。
- **拒绝返回模型而不是抛异常**：Agent 可换个方式完成任务（验收要求「Agent 能收到错误并继续」）；
  同时记录 `tool_calls.denied=1` 与 Trace `status="error"` + `attrs.denied=true`，安全审计可见。
- 请求级 `tools_allow` / `tools_deny` 显式传入时**替换**配置默认（`[]` 表示不允许任何工具），
  便于 L3/L5 按会话收紧权限。

## 6. 上下文压缩（`context.py`）

- **阈值触发**：`estimate_tokens(messages) > context_window_tokens × 0.8`（默认 12288 × 0.8）。
  上下文窗口可配置（不同模型不同），默认值对齐 L0 当前 `qwen3-0.6b` 的 12288。
- **保守启发式估算**：不引入 tiktoken（多一个依赖、且不同模型 tokenizer 不同）；按
  `ASCII/4 + 非ASCII/1.5 + 每消息 6` 估算（偏低不低估，宁可早压缩）。真实用量以 L1/L0 返回的
  `usage` 为准落库；估算只用于触发决策。
- **压缩顺序**：先截断单条过长 tool 结果（已入库时就截断）→ 保留 system + 最近 `keep_recent_turns`
  个用户轮组 → 其余尝试 LLM 摘要 → 摘要**追加到 system**（而不是插入新的 system/user 消息）：
  - 插入额外 system 消息可能被部分 chat template 忽略或报错；
  - 插入 user 消息会打乱 user/assistant 交替语义；
  - 追加到原 system 后，后续消息序列保持原样。
- **降级**：摘要关闭/超时/失败/空响应 → 规则摘要（每条截前 200 字符，总量 ≤ 2000 字符）；
  仍超硬上限 → 从最旧轮组整组丢弃 + tool 结果截 500 字符 + 最后手段截断最长消息。
  **任何情况都不抛异常**。
- **消息配对不变量**：OpenAI 协议要求 assistant 的每个 `tool_call_id` 都有对应的 `tool` 消息；
  压缩以「用户轮组」为最小单位丢弃（一整组 user → assistant(tool_calls) → tool(s)），
  绝不留下孤立 tool 消息或缺失回填的 tool_calls。压缩后由 `context.py` 做一次不变量检查（单测覆盖）。
- **不做的**：向量记忆、长期记忆、逐 token 精确预算、跨 run 会话压缩（非目标）。

## 7. Docker 沙箱（`sandbox.py`）

- **只沙箱 stdio MCP Server**：stdio server 是本地子进程，直接跑在宿主上等于把任意代码执行权交给
  第三方 MCP 实现 / 潜在提示注入；用 `docker run -i --rm` 作为 SDK 的 stdio 子进程即可隔离。
  Streamable HTTP server 是外部服务，不在 L2 沙箱边界内（文档明确）。
- **用 `docker` CLI 而非 docker Python SDK**：沙箱参数本身就是安全策略（可读、可审计、可写进文档）；
  省一个依赖；清理走 `docker rm -f` 子进程。代价：依赖宿主机安装 docker CLI（`agent check` 检测）。
- **参数取舍**（默认最严格可用）：
  - `--network none`：防数据外渗与下载恶意载荷；需要联网的 server 必须显式配置 `network = true`；
  - `--read-only` + `--tmpfs /tmp:rw,size=64m,noexec,nosuid`：只读 rootfs + 受限临时目录；
  - `--cap-drop ALL` + `--security-opt no-new-privileges` + `--user 65534:65534`：去特权、非 root；
  - `--memory 256m --memory-swap 256m --cpus 0.5 --pids-limit 64`：防内存/CPU/进程耗尽；
  - 只注入显式 `env`（不透传宿主环境变量，防密钥泄漏）；只读挂载必须 `:ro`；
  - `--name aicoding-l2-<server>-<rand>`：超时或退出时 `docker rm -f` 兜底，不留残留容器。
- **超时**：单次工具调用 `tool_timeout_s`；容器启动 + MCP initialize `startup_timeout_s`；
  超时后杀容器并标记该 server 失效，下次 run 重连。
- **为什么不用 E2B / gVisor / Firecracker / microVM**：需要账号/额外运行时/更大工程量，
  MVP 阶段用本机 Docker 已足够演示「无网络、资源受限、非 root、只读」的隔离差距；
  残留风险（共享内核、Docker daemon root 等价、内核 0-day）写进 `sandbox-threat-model.md`。
- **示例镜像**：`python:3.12-slim`（已在 P0 拉取并验证 `--network none` 下可运行）；示例 MCP server
  只用标准库实现最小 JSON-RPC，无需在镜像里 `pip install` 任何依赖。

## 8. 持久化与可观测

- **PostgreSQL `l2` schema 三张表**（`runs / turns / tool_calls`）：不是只存对话历史。L2 的运行记录要服务三件事：
  ① 可查询的审计（每次 run 的轮次、工具调用、token、耗时）；② L5 评测取证（失败归因、统计）；
  ③ API `GET /v1/runs*` 的数据源。所以把工具调用单独成表（含 `server/tool/arguments/result/is_error/denied`），
  turns 记录每轮 assistant 内容与 token/耗时。
- **统一到共享 PostgreSQL（`l2` schema，Flyway 迁移）**：存储访问封在 `store/postgres.py`（`asyncpg` 连接池），
  应用启动/CLI `agent check` 通过 `verify_schema()` 校验迁移；无 SQLite 兼容分支。
  单进程串行 run 无需分布式锁，后续并发扩展可在同 schema 上做。
- **Trace 两类 `llm` 事件**：L2 调 L1 时带 `X-Trace-Id`，所以同一 `trace_id` 下会同时有
  L2 写的 `llm`（运行时侧观测：含 `turn`、`finish_reason`、`tool_call_count`）与 L1 写的 `llm`
  （网关侧观测：含上游模型、网关成本）。两者都是父契约的合法事件，用 `layer` 区分；
  整条链路按 `trace_id` 串联成树：`agent_run`（L2 root）→ `tool`（L2）/ `llm`（L2）与 L1 的 `llm`。
- **Trace（`file` 默认 JSONL；微服务/`db` 模式直写 PG）**：与 L1 相同策略；观测失败不能影响业务返回；`cost_usd` 在 L2 恒为 0
  （成本由 L1 记录，避免重复计费）。

## 9. 跨层联动与失败策略

- **模型调用失败不重试**：L1 已经做了后端路由、冷却、回退；L2 再重试会造成重复计费/重复工具调用，
  且拖长尾延迟。失败直接 `status="error"`，错误信息进 `runs.error` 与 Trace。
- **工具层错误全部降级为模型可见消息**：只有这样才能满足「Agent 收到错误并继续」的验收；
  循环级致命错误只有 LLM 调用失败。
- **L0 联动现状**：P0 实测时 L0 不支持 `tools`；L0 P7 已补齐原生工具调用并实测通过
  （真实 Qwen3-0.6B 返回 `tool_calls`、回填 tool 结果后产出最终答案、经 L1 透传成功）。
  L2 的 native 主路径直接用于真实 L1+L0 链路；若改用不支持 tools 的模型，再启用 `react_text` 降级。
- **L1 未运行时的独立开发**：单测全部 stub；集成测试对 L1/L0 用 `skipif`；P6 再起 L1（接 L0）做真实冒烟。

## 10. 非目标（与 `BOUNDARY.md` 一致）

- 复杂记忆系统（长期记忆、向量记忆、跨 run 会话记忆）
- 多 Agent 协作 / 子 Agent 委派 / handoffs / swarm
- 精细上下文压缩策略（只做截断 + 可选摘要）与 token 精确预算
- Web UI（先 CLI + HTTP API）
- 工具市场、MCP 服务端注册中心、一键安装 MCP server（对应 SEP-1024 的同意要求由人工配置替代）
- 多租户与 RBAC、HITL 审批暂停/恢复（审批归 L3）、durable execution / Temporal
- MCP 反向能力（Sampling / Elicitation / Roots / OAuth，`roots` 在 2026-07-28 规范已弃用）
- 云端沙箱（E2B / Modal / 多云）与多模型直连（统一走 L1）

## 11. 借鉴映射

采纳/不采纳项的完整来源对照见 `references.md`：
- 采纳：tool_calls 循环与 max_turns、isError 自纠、官方 MCP SDK 双 transport、权限 deny 优先、
  工具超时 error-as-result、上下文压缩、运行记录持久化、Docker 隔离参数、工具输出精简、span 追踪；
- 不采纳：多 Agent、CodeAgent、durable execution、MCP 反向能力、控制面/网关、云沙箱、多 provider 直连、
  guardrails/评测平台、审批暂停恢复、长期记忆、工具市场。
