# L2 Agent 运行时 · 实测事实与发现

> 只记实测事实与数字（带日期、命令、结果），不写推测。配置/环境变化就地更新。

## 2026-12-26 · P0 环境勘察

| 项 | 命令 | 实测结果 |
|---|---|---|
| Python | `python3 --version`；`python3 -m pip --version` | Python 3.12.16（pyenv shim），pip 25.0.1 |
| 系统 site-packages | `python3 -c "importlib.util.find_spec(...)"` | docker / mcp / fastapi / httpx 均**未安装**；sqlite3 3.46.1 可用（标准库） |
| 可用 CLI | `which uv node npm curl sqlite3` | uv `~/.local/bin/uv`、Node v24.22.2 / npm、curl 可用；`sqlite3` CLI 未安装（不阻塞） |
| Docker | `docker --version`；`docker info --format '{{.ServerVersion}}'` | Docker 29.1.3，daemon 可用（ServerVersion 29.1.3，Storage Driver overlayfs，Cgroup v2） |
| 沙箱 smoke | `docker run --rm --network none alpine:latest echo sandbox-ok` | 输出 `sandbox-ok`（`--network none` 可用） |
| 沙箱镜像 | `docker pull python:3.12-slim`；`docker pull swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/library/python:3.12-slim` | 两者均成功（Docker Hub 与华为云 SWR 镜像可达）；此前本地无 python 镜像；本地另有 `alpine:latest` |
| L0 引擎 | `curl -sS -m 2 http://127.0.0.1:8000/healthz`；`curl http://127.0.0.1:8000/v1/models` | 运行中：200；模型 `qwen3-0.6b`（`owned_by: l0`） |
| L1 网关 | `curl -sS -m 2 http://127.0.0.1:8100/healthz` | 未运行（connection refused） |
| 环境变量 | `env \| grep -E 'AICODING\|OPENAI\|ANTHROPIC'` | 未设置任何 `AICODING_*` 或云端 API Key |
| 父仓库状态 | `git -C /home/mirror/projects/dev/aicoding status --short` | clean；父 `.gitignore` 忽略 `/L[0-5]-*/*`，仅放行 `BOUNDARY.md` |
| 子 git | `git init -b main`（本目录） | 独立子仓库已初始化，分支 `main` |
| 外网 | `curl -sS -m 12 -o /dev/null -w "%{http_code}" <url>` | raw.githubusercontent 200、github.com 200、codeload.github.com 200、pypi.org 200、dl-cdn.alpinelinux.org 200；`api.github.com` 匿名 403（限流）；`registry-1.docker.io/v2/` 401（正常认证挑战，`docker pull` 成功） |
| PyPI 版本 | `curl https://pypi.org/pypi/<pkg>/json` | `mcp` 最新 2.4.1（`requires-python >=3.11`）；`docker` 7.2.0；`openai` 3.76.1（本项目不引入） |
| 磁盘 | `df -h .` | 853G 可用 |

## 2026-12-26 · L0 OpenAI 兼容 API 工具调用能力实测

> **更新（同日，L0 P7）**：L0 已按「下层需要时补齐」补齐 OpenAI 原生工具调用，本节限制已解除；
> 最新实测见文末「2026-12-26 · L0 P7 补齐原生工具调用后的实测」。

- 读 `L0-inference-engine/api/app.py`：
  - `ChatMessage` 只有 `role: str` 与 `content: Any`，`model_config = ConfigDict(extra="ignore")`；
  - `ChatCompletionRequest` 无 `tools` / `tool_choice` 字段（`extra="ignore"`）；
  - `normalize_messages()` 只输出 `{"role", "content"}`，`apply_chat_template()` 只接收 role/content 消息。
- 实测：`curl -sS -m 60 http://127.0.0.1:8000/v1/chat/completions -d '{"model":"qwen3-0.6b","messages":[{"role":"user","content":"What is 2+3? Use a tool if available."}],"tools":[{"type":"function","function":{"name":"add","description":"add two integers","parameters":{"type":"object","properties":{"a":{"type":"integer"},"b":{"type":"integer"}},"required":["a","b"]}}}],"max_tokens":64,"temperature":0}'`
  → HTTP 200，`message` 只有 `content`（空串）与 `reasoning_content`，`finish_reason="length"`，**无 `tool_calls`**；请求里的 `tools` 被忽略。
- 结论（事实）：当前 L0 无法产生原生 OpenAI `tool_calls`，也不保留 `tool` 角色消息的 `tool_call_id`。
  L2 的 native tool-call 验收需使用支持 `tools` 的 OpenAI 兼容 stub / 模型（经 L1）；
  与真实 L0 的端到端任务需要 L2 的文本 ReAct 降级协议（`tool_protocol="react_text"`，见 `docs/explanation/design.md`），
  或在后续迭代由 L0 侧补原生 tool calling。

## 2026-12-26 · 成熟 Agent Runtime 项目调研（借鉴设计依据）

调研方式：`curl` 读取 GitHub raw README；`git clone --depth 1` 浅克隆 6 个仓库读源码/规范
（`modelcontextprotocol/python-sdk`、`openai/openai-agents-python`、`huggingface/smolagents`、
`SWE-agent/SWE-agent`、`modelcontextprotocol/modelcontextprotocol`、`anthropics/claude-agent-sdk-python`）。
GitHub API 匿名 403（限流），未使用 API。完整对照见 `docs/explanation/references.md`。

| 项目 | 读取到的具体机制 |
|---|---|
| MCP Python SDK（main 分支源码 / PyPI 2.4.1） | `Client(url)` 走 `streamable_http_client`，`Client(StdioServerParameters(...))` 走 `stdio_client`；统一 `Client` 暴露 `list_tools()`、`call_tool(name, arguments, read_timeout_seconds=...)`；`StdioServerParameters` 字段 `command / args / env / cwd / encoding`；`CallToolResult` 有 `content / structuredContent / isError`；`mcp.client.session.ClientSession` 与 `Client` 并存 |
| MCP 规范（2025-11-25 / 2026-07-28 schema + docs） | 标准 transport：stdio（客户端启动子进程，JSON-RPC 按行，stderr 可写日志）与 Streamable HTTP（单端点 POST/GET，可选 SSE，服务端**必须**校验 Origin 防 DNS rebinding）；工具错误分协议级 JSON-RPC error 与执行级 `isError: true`；工具执行错误 **Clients SHOULD 提供**给模型以自纠；SHOULD 有 human-in-the-loop 可拒绝工具调用；`ToolAnnotations` 必须视为不可信；SEP-1024：客户端安装本地 server 前须显式同意并展示完整命令/参数 |
| OpenAI Agents SDK（`src/agents/run.py`、`tool.py`、`mcp/server.py`、`memory/sqlite_session.py`） | agent loop：Tool calls 执行后默认把结果发回模型；达到 `max_turns` 默认抛 `MaxTurnsExceeded`（可 `max_turns=None` 关闭）；`default_tool_error_function` 返回固定文案不泄漏异常；函数工具超时默认 `timeout_behavior="error_as_result"`（把超时文本给模型）；`SQLiteSession` 用 `sessions` + `messages` 两表存对话历史；MCP server 类覆盖 stdio / Streamable HTTP / SSE，支持 `cache_tools_list`、`tool_filter`、`client_session_timeout_seconds` |
| Claude Agent SDK（`README.md`、`src/claude_agent_sdk/types.py`） | `allowed_tools` 是自动批准的 allowlist（**不**移除工具），未列工具落到 `permission_mode` / `can_use_tool`；`disallowed_tools` 才真正阻止工具；`PreToolUse` hook 可返回 `permissionDecision: "deny"` + `permissionDecisionReason`；权限评估顺序见文档 |
| smolagents（README、`src/smolagents/agents.py`、`remote_executors.py`） | `CodeAgent` 以 Python 代码为动作，`ToolCallingAgent` 走 JSON tool calling；`max_steps` 默认 20，`final_answer_checks` 校验最终答案，达到上限 `state="max_steps_error"`；README 明确警告 `LocalPythonExecutor` **不是安全边界**，须用 Docker/E2B/Modal/Blaxel；`DockerExecutor` 用 `docker.from_env()` 起 Jupyter Kernel Gateway 容器并透传 `container_run_kwargs` |
| SWE-agent（README、`docs/background/aci.md`、`sweagent/tools/tools.py`） | ACI（Agent-Computer Interface）设计：编辑前跑 linter 拦语法错误；文件查看器每次 100 行；空输出显式告知"命令成功但无输出"；工具配置 `execution_timeout=30`、`total_execution_timeout=1800`、`max_consecutive_execution_timeouts=3`；默认在 Docker 容器内跑环境 |
| OpenHands | README 区分无沙箱（agent 对宿主文件有完全权限）与 Docker 沙箱两种模式，并建议使用 Docker 沙箱；架构文档：前端 / Agent Server / 沙箱分离，前端不负责执行动作与沙箱隔离 |
| mcp-agent | 完整 MCP 支持（OAuth / Sampling / Elicitation / Roots）；基于 Temporal 的 durable execution；多种 workflow pattern（orchestrator / map-reduce / evaluator-optimizer / router）；MCPApp / Agent 生命周期管理 |
| LangGraph | 低层有状态编排：durable execution 断点恢复、human-in-the-loop interrupt、短期/长期记忆 |
| Pydantic AI | 强类型 `Agent` + `RunContext` 工具；Harness 提供 context management / compaction、tool output limits、guardrails、Temporal durable execution；沙箱抽象支持本地 / Docker / Modal / E2B / Daytona 等 |
| docker/mcp-gateway | 每个 MCP server 跑在隔离 Docker 容器中；npx/uvx server 给最小宿主权限；secrets 不走环境变量；网关统一聚合多 server 的 tools/resources/prompts 发现 |
| E2B | 云端隔离沙箱运行 AI 生成代码（`Sandbox.create` + SDK） |
| Google ADK | tool confirmation flow（HITL 显式确认）、MCP tools、workflow runtime、A2A |

## 2026-12-26 · 沙箱镜像与命令实测

| 项 | 命令 | 实测结果 |
|---|---|---|
| 本地镜像 | `docker images --format '{{.Repository}}:{{.Tag}}'` | 本地已有 `alpine:latest`、`postgres:*`、`redis:7-alpine` 等；**无** python 镜像（拉取后已有 `python:3.12-slim`） |
| 无网络容器 | `docker run --rm --network none python:3.12-slim python -c "print('ok')"`；`docker run --rm --network none python:3.12-slim python -c "import socket; socket.create_connection(('1.1.1.1', 80), timeout=2)"` | 前者输出 `ok`；后者抛出 `OSError`（`net-blocked: OSError`）→ `--network none` 确实阻断外连（P4 沙箱验证基线） |

## 2026-12-26 · L0 P7 补齐原生工具调用后的实测（更新上节）

- L0 已按「下层需要时补齐」在 API/模板层实现原生工具调用（`api/tool_calls.py` + `api/app.py`）：
  `tools` / `tool_choice`（`none` 不渲染工具；function 对象按名称过滤；`auto` / `required` 渲染全部，
  `required` 不做解码期强制）、assistant `tool_calls` 与 `role="tool"` 模板渲染、响应 `tool_calls`
  （流式 `delta.tool_calls`）且 `finish_reason="tool_calls"`；L0 测试 56 项全绿。
  L0 文档已同步：`L0-inference-engine/{BOUNDARY,ARCHITECTURE,task_plan,findings,progress,docs/design}.md` 与
  父仓库 `docs/integration.md`。
- 真实 Qwen3-0.6B（L0 新进程 `:8000`）实测：
  - 非流式带 `tools`（`add`）：HTTP 200，`finish_reason="tool_calls"`，`tool_calls=[{"name":"add",
    "arguments":"{\"a\": 12, \"b\": 7}"}]`，usage `prompt 187 / completion 26`；
  - 回填 `role="tool"` 结果 `"19"` 后：`finish_reason="stop"`，`content="The result of adding 12 and 7 is 19."`，
    usage `228 / 16 / 244`；
  - SSE 流式带 `tools`：收到 `delta.tool_calls`（index 0，add，`{"a": 12, "b": 7}`）与 `finish_reason="tool_calls"`，
    usage chunk `187 / 26`；
  - 经 L1 网关（`:8100`，`l0-local` 后端）非流式/流式均透传成功（L1 Trace `backend="l0-local"`，`trace_id=tr_l1_tools_*`）。
- 对 L2 的影响：真实 L1+L0 链路可直接走 **native `tool_calls`** 做端到端验收（BOUNDARY 端到端验收）；
  `react_text` 降级保留为「不支持 `tools` 的模型/后端」的可选后备，不再是真实 L0 链路的必需项。
- 环境更新：L0 已用新代码重启（`python cli.py serve --host 127.0.0.1 --port 8000 --model models/Qwen3-0.6B`）；
  L1 网关（`:8100`）运行中（默认 L0 后端 `l0-local`）；工具测试用的临时 L1 Key 已吊销。

## 2026-12-26 · P1 依赖 / 配置 / 存储 / Trace / CLI check 实测

| 项 | 命令 | 实测结果 |
|---|---|---|
| 虚拟环境与依赖 | `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/pip install -e .` | 安装成功：fastapi 0.168.5、uvicorn 0.58.0、httpx 0.29.0、pydantic 2.14.4、mcp 2.4.1、pytest 9.2.0、pytest-asyncio 1.5.0（Python 3.12.16） |
| 可编辑安装注意 | 包目录尚未创建时先跑 `pip install -e .` | editable finder 的 `MAPPING` 为空，`.venv/bin/agent` 报 `ModuleNotFoundError: No module named 'agent_runtime'`；创建 `agent_runtime/` 后重跑 `pip install -e .`，`MAPPING` 包含 `agent_runtime`，console script 可执行 |
| 全量单测 | `.venv/bin/python -m pytest -q` | 46 passed（`test_config.py` / `test_store.py` / `test_trace.py` / `test_cli.py`），耗时 0.12s |
| `agent check`（示例配置） | `.venv/bin/agent check --config docs/config.example.toml` | 退出码 0，stdout 输出 JSON 摘要（`status="ok"`、`port=8200`、3 个 MCP server 配置、`docker_ok=null`）；未设置 `AICODING_GATEWAY_KEY` 时打印警告 `gateway_key_set=false`；初始化 `data/agent.db`（SQLite WAL） |
| `agent check`（带 Key） | `AICODING_GATEWAY_KEY=dummy .venv/bin/agent check --config docs/config.example.toml` | 退出码 0，`gateway_key_set=true`，无警告 |
| 模块入口 | `.venv/bin/python -m agent_runtime check --config docs/config.example.toml` | 退出码 0，与 console script 一致 |
| Trace 写入 | 单测 `tests/test_trace.py` | JSONL 字段与父契约一致（`ts/trace_id/span_id/parent_id/layer/kind/name/model/input_tokens/output_tokens/cost_usd/latency_ms/status/error/attrs`），`layer="L2"`、`cost_usd=0.0`；写锁并发写入 40 条无交错；写失败只告警返回 False |

## 2026-12-26 · P2 LLM 客户端与 MCP 双 Transport 实测

| 项 | 命令 | 实测结果 |
|---|---|---|
| OpenAI 兼容客户端 | `tests/test_llm.py`（6 项） | 非流式与 SSE 流式聚合全部通过；测试覆盖普通文本、多 tool_calls 分块聚合、usage 提取、`X-Trace-Id` 与 `Authorization` 头传递、HTTP 4xx/5xx 与超时异常转 `LLMError` |
| MCP stdio 客户端 | `tests/test_mcp_stdio.py`（3 项） | 真实官方 `mcp` SDK 启动 `examples/mcp/calc_server.py` 子进程；成功发现 `add/multiply/echo`；调用 `add` (12+7=19)、`multiply` (12*7=84)、`echo` 正确返回；非法参数/未知工具正确触发 `isError`；无效命令抛出 `MCPClientError` |
| MCP Streamable HTTP | `tests/test_mcp_http.py`（3 项） | 真实 `MCPServer.streamable_http_app()` 绑定随机端口；`MCPServerConnection` 经 HTTP 连接成功列出工具并调用 `multiply(9,8)=72`；服务不可达时正常抛出 `MCPClientError` |
| MCP 工具模型与归一化 | `tests/test_mcp_tools.py`（6 项） | OpenAI 函数名安全编码与反查；超过 64 字符自动附带哈希防冲突；MCP Tool schema 映射；结果归一化正确提取 TextContent、图片/资源占位符、structuredContent，`isError` 自动添加 `[tool error]` 前缀；超过阈值进行首尾保留截断 |
| MCP 多 Server 管理器 | `tests/test_mcp_manager.py`（3 项） | `MCPManager` 聚合 stdio 与 http 两种 server；单 server 连接失败时优雅降级并记录 `unavailable_servers`，不阻塞其余正常 server；未知工具或未就绪调用返回 `[tool error]` 且 `is_error=True` |
| 全量单测 | `.venv/bin/python -m pytest -q` | 67 passed，耗时 1.38s，零失败零报错 |


## 2026-12-26 · P3 权限 / 上下文压缩 / Agent loop / runner / CLI run 实测

| 项 | 命令 | 实测结果 |
|---|---|---|
| 权限策略 | `tests/test_policy.py`（13 项） | 规则 `*` / `server.*` / `server.tool` 生效；deny 优先于 allow；请求级 `tools_allow`/`tools_deny` 显式传入（含 `[]`）替换配置默认；`request_allow=[]` 等价追加 `deny=["*"]`（不允许任何工具）；非法规则（空串、无点、`server.`、`server.a.b`、非法 server 名）构造时抛 `ValueError` |
| 上下文压缩 | `tests/test_context.py`（12 项） | 估算口径：每条消息 6 token + ASCII/4 + 非 ASCII/1.5 + tool_calls JSON；阈值 `> context_window_tokens × ratio` 触发；规则摘要（每条 200 字符、总量 ≤2000）追加到原 system（`[上下文压缩摘要]`）；LLM 摘要失败/空响应降级规则摘要；硬上限时整组丢弃旧轮组 + tool 结果截 500 字符 + 最后按 `assistant/tool → system → user` 优先级对半截断；压缩后 `validate_message_pairing` 为空；输入消息经 deepcopy 不被就地修改 |
| Agent loop（native 主协议） | `tests/test_loop.py`（14 项） | 单轮多个 tool_calls 串行执行并全部回填；`max_turns` / `max_tool_calls` 生效（status=`max_turns`）；`isError`、工具异常、未知工具、坏参数 JSON 都转成 `[tool error]` tool 消息且循环继续；`[tool denied]` 后 Agent 继续并完成；LLM 失败（`LLMError`）为 run 级 `status="error"`；压缩触发时每轮请求 `validate_message_pairing` 为空且只有 1 条 system |
| Agent loop（react_text 降级） | `tests/test_loop.py` | JSON 对象 `{"tool","arguments"}` → 执行 → `{"final_answer"}` 结束；解析失败追加 user 提示并计入轮数；native 下不传 `tools`；deny 规则同样生效 |
| RunService 编排 | `tests/test_runner.py`（11 项） | 真实 stdio MCP（`calc_server.py` 子进程）+ StubLLM：2 个工具（add/multiply）端到端完成，SQLite `runs` 行 `turns=2 tool_calls_count=2 input=74 output=21`、`turns` 2 行、`tool_calls` 2 行（`result_text` 19/84）；Trace 1 `agent_run` + 2 `llm` + 2 `tool`，同一 `trace_id`、`parent_id` 指向根 span、`layer="L2"`、`cost_usd=0.0`；deny 时工具真正未调用且 `denied=1 / is_error=1 / status="error"`；`max_turns` 时 `agent_run.status="error"`、`attrs.status="max_turns"`；LLM 失败写 `runs.error` 与 Trace error；坏 server 降级记 `unavailable_servers`；并发两个 run 由 `asyncio.Lock` 串行执行；请求 `trace_id` 透传 |
| CLI `agent run` | `tests/test_e2e_cli.py`（2 项）+ `tests/test_cli.py`（9 项含 check） | 真实 HTTP stub 网关（本地 `ThreadingHTTPServer` 随机端口，非流式）+ 真实 stdio MCP：`agent run "用计算器算出 12*7 然后总结"` 退出码 0，stdout 最终答案、stderr 工具摘要与 run 摘要；网关收到 2 次请求，`Authorization: Bearer <key>` 与 `X-Trace-Id` 与 Trace 中 `trace_id` 一致；`--deny calc.multiply` 时 stderr `tool calc.multiply (denied...)`、模型收到 `[tool denied]` 且 run 仍 `ok`；退出码映射 `ok=0 / error=1 / max_turns=2` |
| 全量单测 | `.venv/bin/python -m pytest -q` | 122 passed，耗时 2.94s，零失败零报错 |

## 2026-12-26 · P4 Docker 沙箱与工具协议实测

| 项 | 命令 | 实测结果 |
|---|---|---|
| 沙箱 argv 与挂载校验（纯逻辑） | `tests/test_sandbox.py` 前 11 项 | `docker run -i --rm --network none --memory 256m --memory-swap 256m --cpus 0.5 --pids-limit 64 --cap-drop ALL --security-opt no-new-privileges --user 65534:65534 --read-only --tmpfs /tmp:rw,size=64m,noexec,nosuid --mount type=bind,src=...,dst=...,readonly -e KEY=V`；无 `-p`/`--privileged`/`rw`；`mounts` 相对路径按配置文件目录解析、宿主路径不存在报错、`:rw`/非绝对容器路径/缺 `:ro` 均拒绝；`cleanup_container` 拒绝非 `aicoding-l2-` 前缀；`SandboxSpec.from_configs` 合并全局默认与单 server 覆盖 |
| 沙箱 calc 工具发现 + 调用 | `test_sandbox_calc_list_tools_and_call_tools` | 真实 `docker run` 启动 `calc_server.py`：发现 `calc-sb__add/multiply/echo`；`add(12,7)=19`、`multiply(12,7)=84`；`docker inspect` 取证：`NetworkMode=none`、`Memory=268435456`、`MemorySwap=268435456`、`NanoCpus=500000000`、`PidsLimit=64`、`ReadonlyRootfs=true`、`CapDrop=["ALL"]`、`SecurityOpt` 含 `no-new-privileges`、`User=65534:65534`、`Tmpfs["/tmp"]=rw,size=64m,noexec,nosuid`、无端口绑定 |
| 容器内无外网 | `test_sandbox_container_has_no_network` | 容器内 `socket.create_connection(("1.1.1.1", 80), timeout=2)` → `[tool error] OSError: [Errno 101] Network is unreachable`（`is_error=True`） |
| 内存超限 | `test_sandbox_memory_limit_kills_container`、`test_sandbox_memory_limit_oom_evidence` | `--memory 128m` 容器申请 512MB → 直接取证 `OOMKilled=true ExitCode=137`（`exit=137`）；管理器侧 0.2s 内收到 `[tool error] Tool call 'probe.memory_bomb' failed: ... Connection closed`，连接标记失效并清理容器 |
| CPU 配额 | `test_sandbox_cpu_limit_throttles_usage` | `--cpus 0.25` 无限循环容器 `docker stats --no-stream` → `CPU=24.86%`（另一次 24.74%）；`docker inspect` `NanoCpus=250000000`；无配额时单核约 100% |
| 工具调用超时 | `test_sandbox_tool_timeout_kills_container_and_reconnects` | `tool_timeout_s=5` + `sleep(30)` → 5.15s 返回 `[tool error] Tool call 'probe.sleep' timed out after 5.0s（沙箱容器已终止，下次 run 重连）`；容器被 `docker rm -f` 清理；`ensure_started()` 重连成功（新容器名）且工具可用；测试内 `tool_timeout_s=2` 时约 2s 返回 |
| 启动超时 | `test_sandbox_startup_timeout_cleans_container`、`test_sandbox_cpu_limit_and_startup_timeout` | `startup_timeout_s=2` 的永不握手 server（`sleep 30` / `while True: pass`）→ 约 2.1s 抛 `MCPConnectError 连接超时（>2.0s）`，降级 `unavailable_servers`，无残留容器 |
| 只读 rootfs + 非 root + 环境变量隔离 | `test_sandbox_env_not_leaked_and_uid_readonly` | 容器内 `uid=65534 gid=65534`；`/tmp` 写入 ok；根路径写入 `OSError: [Errno 30] Read-only file system`；宿主 `AICODING_GATEWAY_KEY` 不出现在容器 `os.environ`；仅配置显式 `EXPLICIT_FLAG=1` + 镜像自带 `PATH/HOME/LANG/PYTHON_*/GPG_KEY` 等 |
| 沙箱接入完整 run | `test_runner_end_to_end_with_sandboxed_calc` | `RunService.from_config` + 沙箱 `calc-sb` + StubLLM：2 个工具（add/multiply）端到端 `status=ok`，`final_answer="12+7=19，12*7=84。"`，SQLite `tool_calls` 2 行；结束后无残留容器 |
| CLI `agent run` + 沙箱 | `test_cli_agent_run_with_sandbox_relative_mount` | 配置目录相对挂载 `mcp/calc_server.py:/opt/mcp/calc_server.py:ro`；stub 网关 + 真实 docker 沙箱：退出码 0，stderr `tool calc-sb.multiply (ok...)`，无残留容器 |
| `agent check` | `tests/test_cli.py` + `test_sandbox.py` | docker 可用：`docker_ok=true`、`leftover_sandbox_containers=[]`；docker 不可用（`_docker_available` 打桩 False）：退出码 1、`status="error"`、errors 含 docker 不可用；遗留容器：warning `发现遗留的沙箱容器 [...]`；mounts 宿主路径不存在：`status="error"`、errors 含 `mounts 校验失败` |
| 并发多 server 缺陷与修复 | 多 server（probe + calc-sb）同 run 时 | 官方 `mcp` SDK 2.4.1 的 stdio transport 基于 anyio task group；多个连接在调用方同一 task 内交错进入/退出会触发 `RuntimeError: Attempted to exit a cancel scope in a different task than it was entered in` / `Attempted to exit a cancel scope that isn't the current task's current cancel scope`。修复：`MCPServerConnection` 改为**每个连接一个独立 session task**（`_session_main` 负责 `Client.__aenter__`、所有 `list_tools`/`call_tool` 与 `Client.__aexit__`，调用方经命令队列 + Future 交互）；多 server 并发/超时/重连/关闭全部通过且无 anyio 错误日志 |
| 全量单测 | `.venv/bin/python -m pytest -q` | 149 passed，耗时 16.4s（其中 `tests/test_sandbox.py` 27 项含真实 Docker，约 14s）；`docker ps -a --filter name=aicoding-l2-` 无残留 |

## 2026-12-26 · P5 HTTP API / 运行记录查询 / Trace 三类事件 / CLI serve 与 runs 实测

| 项 | 命令 | 实测结果 |
|---|---|---|
| HTTP API 应用工厂与健康检查 | `tests/test_api.py::test_healthz` | `create_app` + lifespan 正常管理 RunService 生命周期；`GET /healthz` 返回 200 `{"status":"ok"}` |
| 执行任务与详情查询 | `test_create_run_and_get_detail_success` | `POST /v1/runs`（StubLLM + calc.add）返回 200，字段齐全（`run_id`、`trace_id`、`status="ok"`、`final_answer`、`turns=2`、`usage`、`tool_calls`）；`GET /v1/runs/{id}` 返回 200，详情包含 run 完整字段、按轮次排序的 `turns_detail` 与 `tool_calls` |
| 参数校验与异常收敛 | `test_create_run_validation_errors`、`test_create_run_agent_error_returns_200` | task 为空串或纯空白时 FastAPI 返回 422；max_turns < 1 返回 422；非 JSON 体返回 422；底层运行抛 `LLMError` 时遵循层间契约返回 200 + `status="error"`、`error` 详情、`final_answer=null` |
| 运行记录查询与 404 契约 | `test_get_run_not_found`、`test_list_runs_pagination_and_status` | 未知 `run_id` 返回 404 与标准错误体 `{"error": {"message": "...", "type": "not_found", "code": "run_not_found"}}`；`GET /v1/runs` 分页（limit/offset）与 status 过滤正常，按 `created_at DESC, rowid DESC` 稳定排序；非法分页参数返回 422 |
| Trace 三类事件与调用树契约 | `test_trace_events_shared_trace_id_and_parent_pointer` | `trace.jsonl` 中 `agent_run`、`llm`、`tool` 事件字段齐全；`layer="L2"`，`cost_usd=0.0`；所有事件严格共享相同 `trace_id`；`agent_run` 为根（`parent_id=null`），`llm` 与 `tool` 的 `parent_id` 均精确指向 `agent_run` 的 `span_id`；传入自定义 `trace_id` 时沿用 |
| 网关 X-Trace-Id 传递 | `tests/test_llm.py` | 非流式与 SSE 流式请求均在请求头中携带 `X-Trace-Id: <trace_id>`，保证 L1 网关与 L2 事件汇聚至同一 Trace |
| CLI `serve` 命令 | `tests/test_cli.py::test_serve_invokes_uvicorn` | `agent serve --host 0.0.0.0 --port 8205` 成功读取配置并委托 `uvicorn.run` |
| CLI `runs` 命令 | `tests/test_cli.py::test_runs_list_*`、`test_runs_show_*` | `agent runs list` 表格输出（RUN_ID/STATUS/TURNS/TOKENS/LATENCY/CREATED_AT/TASK）；`agent runs show <id>` 文本结构化展示（轮次明细 + 工具调用明细）；`--json` 输出对齐 GET 详情的完整 JSON；未知 ID 提示错误并退出码 1；空数据库自动初始化 schema |
| 全量单测 | `.venv/bin/python -m pytest -q` | 162 passed，耗时 17.2s，零失败零报错 |

## 2026-12-27 · P6 全量测试 / 真实 L1+L0 链路联调 / 文档收口实测

| 项 | 命令 | 实测结果 |
|---|---|---|
| L1+L0 真实网关 Key 准备 | `cd ../L1-model-gateway && .venv/bin/python -m gateway keys create --tenant l2 --name l2-e2e --config docs/config.example.toml` | 签发 Key `sk-aic-8b989e836cd9c6fdd459c3378a1e2dae`（tenant: l2，rpm: 60，quota: 1000000），状态 active |
| 真实多工具调用端到端（Native 主协议） | `AICODING_GATEWAY_KEY="sk-aic-8b989e836cd9c6fdd459c3378a1e2dae" .venv/bin/agent run --config docs/config.example.toml "请调用计算器工具完成两项计算：第一项计算 12+7，第二项计算 12*7，然后汇报两项的结果。"` | 退出码 0；第 1 轮模型同时发起 `calc.add` (2.75ms，结果 19) 与 `calc.multiply` (0.57ms，结果 84)；第 2 轮输出 `第一项计算结果：19，第二项计算结果：84。`；`run_9f0671734d944870` status=ok，turns=2，tokens=1258/384，总耗时 14.89s；Trace `tr_d7c03162b57b4125` |
| 真实权限拦截与自纠（Deny 策略） | `AICODING_GATEWAY_KEY="sk-aic-8b989e836cd9c6fdd459c3378a1e2dae" .venv/bin/agent run --config docs/config.example.toml --deny "calc.multiply" "请计算 12*7"` | 退出码 0；第 1 轮发起 `calc.multiply` 被拦截（denied，0.02ms，未实际调用工具），回填 `[tool denied]` 错误消息；模型接收自纠，输出合理解释 `工具调用失败原因：工具 'calc.multiply' 被拒绝...`；run 状态 ok；SQLite 记录 `tool_calls.denied=1, is_error=1` |
| 跨层分布式 Trace 统一追踪验证 | 查询 L2 `traces/trace.jsonl` 与 L1 `../L1-model-gateway/traces/trace.jsonl` 中的 `tr_d7c03162b57b4125` | L2 与 L1 共享相同 `trace_id`；L2 包含 1 个 `agent_run` 根事件（parent=null）+ 2 个 `llm` 事件 + 2 个 `tool` 事件（parent 均指向根）；L1 记录 2 次由 L2 发起的 `llm` 事件（tenant=l2，backend=l0-local，stream=true）；分布式调用链完全对齐 |
| 流式 Usage 聚合增强 | 在 SSE 流式请求中补充标准 OpenAI `stream_options: {"include_usage": true}` | L0/L1 能够在流末尾发送 usage chunk，L2 客户端准确捕获 prompt/completion tokens，CLI 摘要与 SQLite 记录完整统计 token 用量 |
| `react_text` 协议端到端覆盖 | `tests/test_e2e_cli.py::test_agent_run_cli_react_text_protocol_end_to_end` | 模拟仅支持文本 JSON 的模型：第 1 轮返回 `{"tool": "calc.multiply", "arguments": ...}`，第 2 轮返回 `{"final_answer": "..."}`；CLI `agent run` 端到端完成，SQLite 记录与 Trace 中 `protocol="react_text"` 正常记录 |
| BOUNDARY 验收报告交付物 | `docs/project_report.md` | 全景报告撰写完成，涵盖 6 大验收项逐条取证、真实链路实测数据、Session Task 攻坚细节、Docker 沙箱安全边界取证 |
| 全量单测验证 | `.venv/bin/python -m pytest -q` | 163 passed，耗时 17.59s（含 27 项宿主真实 Docker 测试），100% 通过，零失败零报错 |

