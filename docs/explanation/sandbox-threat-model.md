# L2 Docker 沙箱威胁模型（P4 交付物）

> 讲**防什么、怎么防、防不住什么**：资产、信任边界、攻击面、控制措施、残留风险、非目标。
> 实现细节见 `../reference/tool-protocol.md` §8 与 `../../ARCHITECTURE.md` §3.6；参数取舍见 `design.md` §7。

## 1. 资产（要保护什么）

| 资产 | 说明 |
|---|---|
| 宿主文件系统 | 用户 home、项目仓库、SSH/云凭据（`~/.ssh`、`~/.aws`、`.env`、`secrets/`） |
| 宿主环境变量 | `AICODING_GATEWAY_KEY` 等 API Key、代理/数据库口令 |
| 宿主进程与内核 | 其他服务（L0/L1 网关）、宿主稳定性与资源 |
| 网络与内网 | 宿主所在内网、云元数据服务（`169.254.169.254`）、外网数据外渗通道 |
| 宿主 Docker daemon | daemon 为 root 等价权限；容器逃逸/daemon 滥用即失去一切隔离 |
| 运行时数据 | PostgreSQL `l2.runs/turns/tool_calls`、Trace（JSONL 或 PG `traces.spans`）、网关 Key |
| 模型上下文 | 工具输出进入模型上下文，恶意输出可诱导后续调用（提示注入） |

## 2. 信任边界与假设

- **不可信**：stdio MCP Server 的实现（第三方代码或受提示注入影响的自写 server）、
  MCP 返回的 `Tool.description` / `ToolAnnotations` / `inputSchema`、模型返回的 `tool_calls` 参数。
- **可信**：宿主上的 `docker` CLI 与 daemon、`agent_runtime` 代码与配置、L1 网关。
- **不在边界内**：Streamable HTTP MCP Server（外部运维部署的服务，见 §6）；
  L1/L0 推理引擎；L3/L5 上层调用方。
- 沙箱 server 视为「可能执行任意代码」：所有隔离假设按「容器内代码已完全被攻击者控制」设计。

## 3. 攻击面

| 向量 | 场景 | 控制措施 |
|---|---|---|
| 任意代码执行 | MCP server 本身就是被执行代码（第三方包、被篡改的脚本） | Docker 容器隔离；非 root（65534:65534）；`--cap-drop ALL`；`--security-opt no-new-privileges`；`--read-only` rootfs |
| 数据外渗 / 下载载荷 | server 向公网或内网发起连接、访问云元数据 | 默认 `--network none`（无任何网络接口）；需联网必须显式配置 `network = true`（改 `bridge`，风险自担并写入审计） |
| 密钥泄漏 | 宿主环境变量（含 `AICODING_GATEWAY_KEY`）被 server 读取 | `StdioServerParameters.env=None`（docker CLI 只透传 SDK 白名单 `HOME/LOGNAME/PATH/SHELL/TERM/USER`，不传给容器）；容器 `-e` 只注入配置里显式声明的 `env`；`agent check` 不打印 Key 值 |
| 宿主文件篡改 | server 写宿主文件、篡改仓库/凭据 | `mounts` 必须显式 `:ro`（配置校验 + `validate_mounts` 双重强制，拒绝 `:rw`）；只挂载显式声明的文件；未挂载的宿主路径容器内不可见 |
| 资源耗尽（内存） | server 申请大量内存拖垮宿主 | `--memory <M> --memory-swap <M>`（默认 256m，swap 同值禁止换出膨胀）；超限被内核 OOM 杀（实测 `OOMKilled=true, ExitCode=137`） |
| 资源耗尽（CPU） | server 无限循环占满核 | `--cpus 0.5`（默认，单核的一半）；实测 `--cpus 0.25` 下 CPU 占用约 25% |
| 资源耗尽（进程/文件） | fork 炸弹、写满磁盘 | `--pids-limit 64`；`--read-only` + `--tmpfs /tmp:rw,size=64m,noexec,nosuid`（临时目录 64m 上限且不可执行） |
| 提权 | 容器内 setuid / 能力滥用 | `--cap-drop ALL` 丢弃全部 capability；`no-new-privileges` 禁 setuid 提权；非 root 用户 |
| 端口暴露 | server 监听宿主端口被外部访问 | 不传 `-p` / `--publish`；`--network none` 下无外部接口 |
| 超时挂死 | server 不响应工具调用，拖住整个 run | `asyncio.wait_for`（`agent.tool_timeout_s`）；超时 `docker rm -f` 杀容器并标记失效，下次 run 重连 |
| 启动挂死 | server 永不完成 MCP initialize | `sandbox.startup_timeout_s`（默认 60s）约束启动 + 握手；超时杀容器并降级为不可用 |
| 容器残留 | 异常退出后留下容器占用资源/携带状态 | `docker run --rm`；`terminate()`/`close()`/`aclose()` 均 `docker rm -f` 兜底；容器名统一 `aicoding-l2-*`；`agent check` 提示遗留容器 |
| 挂载路径逃逸 | 相对路径解析到意外位置、容器路径非绝对 | 相对宿主路径按**配置文件所在目录**解析并 `resolve()`；容器路径必须绝对；宿主路径必须存在 |
| 误删非沙箱容器 | 清理逻辑被注入任意容器名 | `cleanup_container` 拒绝非 `aicoding-l2-` 前缀名称 |
| 工具输出污染上下文 | 超长/恶意工具输出挤爆上下文或注入指令 | `normalize_tool_result` 截断（`tool_output_max_chars`，默认 4000）；非文本内容占位；上下文压缩兜底；权限执行层独立于模型 |
| 提示注入诱导越权调用 | 工具输出或模型幻觉调用被 deny 的工具 | 策略在**执行层**拦截（deny 优先），工具列表不过滤但拒绝不调用；拒绝结果回模型且落库/Trace |
| 恶意 `ToolAnnotations` | server 声明 `readOnlyHint` 等诱导客户端放行 | annotations 不用于安全判断（MCP 规范：不可信），只作为描述提示 |
| MCP 协议层攻击 | JSON-RPC 畸形/超大响应/反向请求（sampling/elicitation/roots） | 只用官方 `mcp` SDK 客户端；未注册 sampling/elicitation/roots 回调（反向请求被拒）；工具输出与 schema 解析容错 |

## 4. 控制措施清单（默认生效）

```
docker run -i --rm
  --name aicoding-l2-<server>-<8hex>
  --network none                 # network=true 才改 bridge
  --memory 256m --memory-swap 256m
  --cpus 0.5
  --pids-limit 64
  --cap-drop ALL
  --security-opt no-new-privileges
  --user 65534:65534
  --read-only
  --tmpfs /tmp:rw,size=64m,noexec,nosuid
  --mount type=bind,src=<绝对路径>,dst=<容器路径>,readonly
  -e KEY=VALUE                   # 仅配置显式声明，按 key 排序
  <image> <command> <args...>
```

- 无 `-p`、无 `--privileged`、无 `--pid=host`、无 `--net=host`、无 `-v /var/run/docker.sock`、无 `rw` 挂载。
- 这些参数由 `mcp/sandbox.py::build_docker_run_args` 唯一构造，`tests/test_sandbox.py` 对 argv
  与 `docker inspect` 双重断言，防止回归。
- 配置校验（`config.py`）与运行时校验（`validate_mounts`）双重把关 `mounts` 必须 `:ro`；
  `agent check` 额外校验宿主路径存在并探测 docker 可用性。

## 5. 残留风险（明确接受）

| 残留风险 | 说明 | 缓解/后续 |
|---|---|---|
| 共享内核 | 容器与宿主共享 Linux 内核；内核漏洞/容器逃逸 0-day 可突破隔离 | MVP 接受；高安全场景换 gVisor/Kata/Firecracker 或云沙箱（E2B/Modal），当前不引入 |
| Docker daemon root 等价 | 能访问 daemon 即 root 等价；本层不调用 docker socket 进容器，但宿主 daemon 被攻破则隔离失效 | 运行 L2 的用户与 daemon 权限分离属部署责任；不挂载 docker.sock |
| 镜像供应链 | `python:3.12-slim` 等镜像内容与 tag 漂移、镜像内漏洞 | 固定/内部镜像仓库 + 定期扫描属部署责任；不在容器内 `pip install` |
| 无用户命名空间重映射 | 容器内 uid 65534 映射到宿主 uid 65534（非 root），但未启用 userns-remap | 依赖 Docker 默认能力集 + `cap-drop ALL`；宿主可启用 userns-remap |
| CPU 节流非硬杀 | `--cpus` 是配额节流（实测约 25%），不是超限即杀；无限循环会持续占用配额直到工具超时 | 由 `tool_timeout_s` 终止；如需硬限制可加 `--cpu-quota`/外部 cgroup 监控 |
| 磁盘写入 | `/tmp` 为 64m tmpfs；只读 rootfs 阻止持久化，但内存 tmpfs 占用计入容器内存 | 64m 上限 + 内存上限双重约束 |
| 网络显式放开 | `network = true` 时容器可访问外网/内网（含云元数据） | 默认关闭；放开需人工配置并审计；不做域名/出站白名单（非目标） |
| 提示注入 | 容器内 server 返回的文本进入模型上下文，可能诱导模型调用其他工具 | 权限执行层拦截越权调用；不信任 annotations；run 记录/Trace 可审计；不做输出内容过滤（非目标） |
| 超时杀容器延迟 | 超时后 `docker rm -f` 为异步子进程，极端情况下（daemon 卡顿）容器清理可能延迟数秒 | `terminate()` 先杀容器再关会话；`agent check` 提示遗留容器；测试断言无残留 |
| 工具输出截断不完整 | 头尾截断可能丢失中间关键信息 | 上限可配置（`tool_output_max_chars`）；截断标记 `[truncated N chars]` 对模型可见 |

## 6. 非目标（明确不在本层防护范围）

- **Streamable HTTP MCP Server 的沙箱化**：外部服务不在 L2 沙箱边界内；L2 只做客户端连接与超时/权限控制，
  不负责其隔离、鉴权（除配置的 `headers`）与网络策略。
- **多租户隔离 / RBAC**：单用户本地运行时，无租户概念。
- **出站网络白名单 / 域名过滤 / DLP**：`network=false` 或 `true` 二选一，不做细粒度出站策略。
- **seccomp 自定义 profile / AppArmor / SELinux 策略**：依赖 Docker 默认 seccomp，不额外下发 profile。
- **镜像构建、签名与漏洞扫描**：由部署方负责；本层只引用 `sandbox.image`。
- **HITL 审批暂停**：工具审批归 L3；L2 只有 allow/deny 静态策略。
- **工具输出内容审查**：不做提示注入检测/内容过滤（只做长度截断与占位）。
- **云沙箱（E2B/Modal）/ microVM（Firecracker）**：见 `design.md` §7、§10。

## 7. 验证证据（可复现命令与结果）

| 验证 | 命令/测试 | 实测结果（2026-12-26） |
|---|---|---|
| 无外网 | `tests/test_sandbox.py::test_sandbox_container_has_no_network` | 容器内 `socket.create_connection(("1.1.1.1", 80))` → `[tool error] OSError: [Errno 101] Network is unreachable` |
| 内存超限 | `test_sandbox_memory_limit_kills_container`、`test_sandbox_memory_limit_oom_evidence` | 128m 容器申请 512MB → `OOMKilled=true ExitCode=137`；管理器收到 `[tool error] ... Connection closed` 并清理容器 |
| CPU 配额 | `test_sandbox_cpu_limit_throttles_usage` | `--cpus 0.25` 无限循环容器 `docker stats` → `CPU=24.86%`；`docker inspect` `NanoCpus=250000000` |
| 超时终止 | `test_sandbox_tool_timeout_kills_container_and_reconnects` | `tool_timeout_s=2` + `sleep(30)` → 约 2s 返回 `timed out`；容器被清理；下次 `ensure_started()` 重连成功 |
| 启动超时 | `test_sandbox_startup_timeout_cleans_container`、`test_sandbox_cpu_limit_and_startup_timeout` | 永不握手的 server 在 `startup_timeout_s=2` 后降级不可用，无残留容器 |
| 只读 + 非 root | `test_sandbox_env_not_leaked_and_uid_readonly` | `uid=65534 gid=65534`；`/tmp` 写入 ok；根路径写入 `Read-only file system` |
| 环境变量隔离 | `test_sandbox_env_not_leaked_and_uid_readonly` | 宿主 `AICODING_GATEWAY_KEY` 不出现在容器 `os.environ`；仅 `EXPLICIT_FLAG=1` 与镜像自带变量 |
| 参数取证 | `test_sandbox_calc_list_tools_and_call_tools` | `docker inspect`：`NetworkMode=none`、`Memory=268435456`、`MemorySwap=268435456`、`NanoCpus=500000000`、`PidsLimit=64`、`ReadonlyRootfs=true`、`CapDrop=["ALL"]`、`SecurityOpt` 含 `no-new-privileges`、`User=65534:65534`、`Tmpfs["/tmp"]=rw,size=64m,noexec,nosuid`、无端口绑定 |
| 无残留容器 | 全部沙箱用例结束断言 | `docker ps -a --filter name=aicoding-l2- --format '{{.Names}}'` 输出为空 |
| docker 不可用检测 | `tests/test_cli.py::test_check_docker_unavailable_for_sandbox_server` | `agent check` 退出码 1，`status="error"`，errors 含 docker 不可用提示 |
