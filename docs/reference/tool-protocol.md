# L2 工具协议（P4 交付物）

> 讲**怎么实现**：MCP 双 transport 接入、工具命名与 schema 转换、结果归一化、错误分类、
> 权限判定、超时与失效重连、Docker 沙箱接入点。
> 原理与取舍见 `../explanation/design.md` §4、§5、§7；沙箱威胁模型见 `../explanation/sandbox-threat-model.md`；
> 接口约束见 `../../ARCHITECTURE.md` §3.3–§3.6；实测数字见 `../../findings.md`。

## 1. 模块与依赖方向

```
loop.py (纯逻辑，不 import mcp)
  │ 依赖注入的工具提供者/执行器协议：
  │   get_tools() / resolve(model_name) / resolve_canonical(server, tool) / call_tool(...)
  ▼
mcp/manager.py  MCPManager：懒连接、聚合、工具注册表、调用分发、失效重连
  ├─▶ mcp/client.py     MCPServerConnection：单个 server 的会话（stdio / http / stdio+沙箱）
  │     └─▶ mcp/sandbox.py  SandboxSpec / build_docker_run_args / cleanup_container / docker_available
  └─▶ mcp/tools.py      ToolBinding / ToolRegistry / normalize_tool_result（纯逻辑）
```

- `mcp` 只依赖官方 `mcp` SDK、`httpx2`（SDK 自带 HTTP 客户端）与标准库；
  `asyncio.create_subprocess_exec("docker", ...)` 仅用于容器清理，`subprocess.run` 仅用于 docker 探测。
- `mcp` 不 import `store` / `api` / `llm` / `loop`；`loop` 不 import `mcp`（只依赖注入的协议对象）。
- 工具调用错误一律转为模型可见文本（`(text, is_error)` 二元组），**不向循环抛异常**。

## 2. 两种 transport（官方 MCP SDK 客户端）

| transport | 配置 | SDK 形态 | 生命周期 |
|---|---|---|---|
| `stdio` | `command` / `args` / `env` / `cwd` | `Client(StdioServerParameters(...))` | 启动子进程 → MCP initialize 握手 → `list_tools` → 会话结束关闭子进程 |
| `http` | `url`（`http(s)://`）/ `headers` / `timeout_s` | `Client(url)` 或 `streamable_http_client(url, http_client=...)` | 网络握手 → `list_tools`；服务由外部运维，**不在 L2 沙箱内** |
| `stdio` + `sandbox=true` | 同上 + `mounts`（`host:container:ro`）+ 可选资源覆盖 | `Client(StdioServerParameters(command="docker", args=build_docker_run_args(...)))` | 启动 `docker run -i --rm` 子进程 → 容器内 server 即 MCP JSON-RPC 对端 |

- 连接/初始化/`list_tools` 的总超时：`agent.connect_timeout_s`（默认 15s）；
  **沙箱 server 改用 `sandbox.startup_timeout_s`（默认 60s）**，覆盖容器启动 + MCP initialize。
- 单个 server 连接失败（命令不存在、握手超时、容器启动失败、挂载非法）：
  记录 warning，加入 `MCPManager.unavailable_servers`（写入 `agent_run.attrs.unavailable_servers`），
  其余 server 正常，run 不中断。
- 工具发现时机：首次 run 的 `MCPManager.ensure_started()` 一次性 `list_tools` 并注册缓存；
  MVP 不订阅 `tools/list_changed`。
- 工具发现**不按权限过滤**：策略执行层（`policy.py`）是权威拦截点，便于验收
  「模型尝试调用 deny 工具 → 被拒 → Agent 继续」。

## 3. 工具命名与 schema 转换（`mcp/tools.py`）

- 内部唯一标识：`(server, tool)`，可读全限定名 `server.tool`（权限规则、Trace `name`、PG `l2.tool_calls` 落库用）。
- 发给模型（OpenAI function name 需匹配 `^[a-zA-Z0-9_-]{1,64}$`）：
  `<server_safe>__<tool_safe>`，非法字符替换 `_`；超过 64 字符或与已有名字冲突时
  取 `base[:55] + "_" + sha1("server.tool")[:8]`（≤ 64）；仍冲突时追加序号兜底。
- `ToolRegistry` 维护 `model_name -> ToolBinding` 与 `server.tool -> ToolBinding` 双向映射，
  `ToolBinding` 字段：`server / tool / model_name / description / input_schema`。
- schema 转换：MCP `Tool.inputSchema`（JSON Schema）直接作为 `function.parameters`；
  缺失或非 dict 时用空 object schema `{"type": "object", "properties": {}}`；
  `description` 取 `Tool.description`。`ToolAnnotations` 不作为安全判断依据（MCP 规范：不可信）。

## 4. 结果归一化（`normalize_tool_result`）

按顺序处理 MCP `CallToolResult`（对象或 dict 均支持）：

1. `content` 中 `TextContent` 按顺序用 `\n` 拼接；
2. 非文本内容转文本占位：图片 `[image omitted: <mime>, <n> bytes]`、
   资源/嵌入资源 `[resource omitted: <uri>]`、其他 `[<type> omitted]`；
3. 没有任何文本但有 `structuredContent` → `json.dumps(..., ensure_ascii=False)`；
4. `isError=true` 且文本未以 `[tool error]` 开头 → 加 `[tool error] ` 前缀，返回 `is_error=True`；
5. 超过 `agent.tool_output_max_chars`（默认 4000）→ 头尾保留截断，中间插入
   `... [truncated N chars] ...`。

## 5. 错误分类与模型可见消息

| 情形 | 来源 | 回填的 `tool` 消息 | 记录 |
|---|---|---|---|
| 权限拒绝 | `policy.decide` | `[tool denied] Tool '<server>.<tool>' is denied by policy.` | `denied=1, is_error=1`；Trace `tool.status="error"` + `attrs.denied=true` |
| 工具执行错误 | MCP `isError=true` | `[tool error] <text>` | `is_error=1`；Trace `status="error"` |
| 参数非法 JSON / 非对象 | `loop.py` | `[tool error] Tool '<server>.<tool>' invalid arguments: <err>` | `is_error=1`；Trace `status="error"` |
| 未知工具（模型幻觉） | `loop.py` | `[tool error] Unknown tool '<name>'...` | `is_error=1`；Trace `status="error"` |
| 工具调用超时 | `MCPToolTimeout` | `[tool error] Tool call '<server>.<tool>' timed out after <N>s（沙箱容器已终止，下次 run 重连）: ...` | `is_error=1`；连接失效 + 容器清理 |
| 协议错误/连接断开 | `MCPClientError` | `[tool error] Tool call '<server>.<tool>' failed: ...` | `is_error=1`；连接失效 + 容器清理 |
| server 未连接/不可用 | `MCPManager.call_tool` | `[tool error] Server '<name>' is unavailable or not connected.` | `is_error=1` |

- 只有 **LLM 调用失败**（`LLMError`）是 run 级致命错误（`status="error"`）；工具层错误全部回给模型自纠。
- 超时语义对齐 MCP 规范与 OpenAI Agents SDK 的 `timeout_behavior="error_as_result"`：
  超时不是异常而是工具结果，模型可换策略继续。

## 6. 超时、失效与重连

- 单次工具调用超时：`agent.tool_timeout_s`（默认 30s），在 `MCPServerConnection.call_tool` 用
  `asyncio.wait_for` 包裹；超时抛 `MCPToolTimeout`。
- 超时/协议异常后 `MCPManager._invalidate(server, conn)`：
  1. 标记 `server` 失效（`_invalidated`）；
  2. `MCPServerConnection.terminate()`：沙箱 server 先 `docker rm -f <name>` 杀容器（docker CLI 立即退出，
     不等 SDK 的优雅退出宽限期），再走 `close()` 关闭会话；非沙箱 server 只 `close()`；
  3. 返回 `[tool error] ...` 给模型，run 继续。
- 下一次 `ensure_started()`（下一次 run 或同一 run 的后续轮次）会重连失效 server：
  关闭旧连接 → 新建 `MCPServerConnection`（沙箱 server 生成新的容器名）→ 重新握手 + `list_tools`。
- `aclose()`（run 结束 / FastAPI lifespan 关闭 / CLI 退出）关闭全部连接；
  沙箱 server 关闭后再次 `docker rm -f` 兜底，保证无残留容器。

## 7. 权限判定（`policy.py`）

- 规则形态：`*`（全部）/ `server.*`（某 server 全部）/ `server.tool`（精确）；不支持正则/前缀通配。
- 判定顺序：**deny 优先** → allow 非空时未命中即拒 → allow 为空默认允许。
- 合并：请求的 `tools_allow` / `tools_deny` 显式传入（含 `[]`）时**替换**配置默认值；
  `request_allow=[]` 等价于「不允许任何工具」（追加 `deny=["*"]`）。
- 拒绝行为：不调用工具；返回 `[tool denied]` tool 消息；`tool_calls.denied=1 / is_error=1`；
  Trace `tool` 事件 `status="error"` + `attrs.denied=true`；**Agent 继续运行**。

## 8. Docker 沙箱接入点（`mcp/sandbox.py` + `mcp/client.py`）

- 仅 stdio server 可 `sandbox=true`（配置校验拒绝 `transport="http"` + `sandbox=true`）。
- `MCPServerConnection.connect()` 在 `sandbox=true` 时：
  1. `SandboxSpec.from_configs(sandbox_cfg, server)` 合并全局 `[sandbox]` 与单 server 覆盖；
  2. `new_container_name(server)` 生成 `aicoding-l2-<server>-<8hex>`；
  3. `build_docker_run_args(...)` 构造 `docker run -i --rm ...` argv；
  4. `StdioServerParameters(command="docker", args=argv, env=None, cwd=None)` 交给官方 SDK。
- 容器默认隔离参数：`--network none`、`--memory 256m --memory-swap 256m`、`--cpus 0.5`、
  `--pids-limit 64`、`--cap-drop ALL`、`--security-opt no-new-privileges`、`--user 65534:65534`、
  `--read-only --tmpfs /tmp:rw,size=64m,noexec,nosuid`；无 `-p` 端口映射；
  只注入配置里显式声明的 `env`（不透传宿主环境）；`mounts` 必须显式 `:ro`，
  相对宿主路径按**配置文件所在目录**解析为绝对路径，转成 `--mount type=bind,src=...,dst=...,readonly`。
- `cleanup_container(name)`：`asyncio.create_subprocess_exec("docker", "rm", "-f", name)`，
  拒绝删除非 `aicoding-l2-` 前缀容器；容器不存在视为成功。
- `docker_available()`：同步 `docker info`（5s 超时）；`list_sandbox_containers()`：`docker ps -a --filter name=aicoding-l2-`。
- `agent check`：存在 `sandbox=true` 的启用 server 时校验 `mounts`（宿主路径存在、显式 `:ro`、容器路径绝对）、
  探测 docker（不可用 → `status="error"` 退出码 1）、提示遗留 `aicoding-l2-*` 容器（warning）。
- 详细威胁模型与控制措施见 `../explanation/sandbox-threat-model.md`。

## 9. 测试与验收对照（P4）

| 验收点 | 测试（`tests/test_sandbox.py`，真实 Docker 用例在 daemon/镜像不可用时 skip） |
|---|---|
| argv 默认隔离参数 / 覆盖项 / 镜像与命令位置 / 无 `-p`/`--privileged` | `test_build_docker_run_args_defaults_are_restrictive`、`test_build_docker_run_args_network_override_and_read_only_off` |
| 全局 `[sandbox]` 与单 server 覆盖合并 | `test_sandbox_spec_merges_server_overrides` |
| 挂载校验：相对路径基准、`:ro` 强制、拒绝 `:rw`/相对容器路径/缺失宿主路径 | `test_resolve_mounts_relative_to_base_dir`、`test_resolve_mounts_rejects_invalid`、`test_resolve_mounts_rejects_missing_host_path` |
| 容器命名唯一 + 清理只允许 `aicoding-l2-` 前缀 | `test_new_container_name_has_prefix_and_sanitizes`、`test_cleanup_container_rejects_foreign_prefix`、`test_cleanup_container_missing_returns_true` |
| 真实 Docker：`calc` 工具发现 + add/multiply 调用 + `docker inspect` 参数取证 | `test_sandbox_calc_list_tools_and_call_tools` |
| 容器内无外网（`OSError: Network is unreachable`） | `test_sandbox_container_has_no_network` |
| 只注入显式 env（宿主 `AICODING_GATEWAY_KEY` 不泄漏）、uid=65534、rootfs 只读、`/tmp` 可写 | `test_sandbox_env_not_leaked_and_uid_readonly` |
| 内存超限被 OOM 终止（连接失效 + 无残留容器；直接取证 `OOMKilled=true ExitCode=137`） | `test_sandbox_memory_limit_kills_container`、`test_sandbox_memory_limit_oom_evidence` |
| CPU 配额生效（`--cpus 0.25` 实测约 25%，`NanoCpus=250000000`） | `test_sandbox_cpu_limit_throttles_usage` |
| 超时杀容器 + 失效重连 + 无残留容器 | `test_sandbox_tool_timeout_kills_container_and_reconnects` |
| 启动超时（server 永不握手）被终止并清理；CPU 配额写入配置 | `test_sandbox_startup_timeout_cleans_container`、`test_sandbox_cpu_limit_and_startup_timeout` |
| 挂载缺失在连接阶段报错且不残留容器 | `test_sandbox_missing_host_mount_fails_connect_cleanly` |
| 沙箱 server 接入完整 run（StubLLM + calc 沙箱，2 个工具端到端） | `test_runner_end_to_end_with_sandboxed_calc` |
| CLI `agent run` + 沙箱 server（相对挂载按配置目录解析） | `test_cli_agent_run_with_sandbox_relative_mount` |
| `agent check`：docker 可用/不可用、遗留容器 warning、mounts 校验失败 | `tests/test_cli.py::test_check_docker_unavailable_for_sandbox_server`、`test_check_reports_docker_ok_and_leftovers`、`test_check_reports_invalid_mount_path`、`test_check_detects_real_docker_daemon` |
| 非沙箱 stdio/http 行为未回归 | `tests/test_mcp_stdio.py`、`tests/test_mcp_http.py`、`tests/test_mcp_manager.py` |
