# L2 · 运行 Docker 沙箱中的 MCP Server

> 目标：把 stdio MCP Server 放进无网络、只读、非 root、限内存/CPU 的 Docker 容器执行，并验证隔离。
> 原理与威胁模型见 [`../explanation/sandbox-threat-model.md`](../explanation/sandbox-threat-model.md)；
> 协议细节见 [`../reference/tool-protocol.md`](../reference/tool-protocol.md)。

## 1. 配置

在 `agent.toml`（或 `docs/config.example.toml` 副本）中设置全局 `[sandbox]` 与 `[[mcp_servers]]`：

```toml
[sandbox]
image = "python:3.12-slim"
memory = "256m"
cpus = 0.5
pids_limit = 64
network = false
read_only = true
user = "65534:65534"
startup_timeout_s = 60.0

[[mcp_servers]]
name = "calc-sb"
transport = "stdio"
enabled = true
command = "python"
args = ["/opt/mcp/calc_server.py"]
sandbox = true
mounts = ["examples/mcp/calc_server.py:/opt/mcp/calc_server.py:ro"]
```

约束：
- 仅 `transport="stdio"` 可设 `sandbox=true`；`http` 设 true 会校验失败；
- `sandbox=true` 必须提供 `command`；
- `mounts` 必须显式 `:ro`，禁止 `:rw`；相对宿主路径按配置文件所在目录解析，宿主路径必须存在；
- 单个 server 可覆盖 `[sandbox]` 的 `image` / `memory` / `cpus` / `pids_limit` / `network` / `read_only` / `user` / `startup_timeout_s`。

## 2. 检查与执行

```bash
.venv/bin/agent check          # 检查 docker 可用性、mounts 与遗留 aicoding-l2-* 容器
.venv/bin/agent run "用计算器工具算出 12*7 然后总结" --allow "calc-sb.*"
.venv/bin/agent runs show <run_id> --json
```

实现：`mcp/sandbox.py` 构造 `docker run -i --rm --network none --memory ... --memory-swap ...
--cpus ... --pids-limit ... --cap-drop ALL --security-opt no-new-privileges --user 65534:65534
--read-only --tmpfs /tmp:rw,size=64m,noexec,nosuid --mount ...readonly` 作为 MCP SDK stdio 子进程；
容器名 `aicoding-l2-<server>-<8hex>`，清理只接受此前缀。

## 3. 隔离验证（2026-12-26 实测）

- 工具发现 + 调用：`calc-sb__add(12,7)=19`、`calc-sb__multiply(12,7)=84`，`docker inspect` 取证参数齐全；
- 无外网：`socket.create_connection(("1.1.1.1", 80))` → `OSError: [Errno 101] Network is unreachable`；
- 内存超限（`128m` 申请 512MB）：`OOMKilled=true ExitCode=137`；
- CPU 配额（`--cpus 0.25`）：实测 24.86%；
- 工具超时（`tool_timeout_s=5` + `sleep(30)`）：5.15s 返回 `[tool error]` 并 `docker rm -f` 清理，下次 run 重连；
- 只读 rootfs + 非 root：`uid=65534`，根路径写入 `Read-only file system`，仅显式环境变量注入容器。

`examples/mcp/sandbox_probe_server.py` 提供 `net_probe` / `sleep` / `memory_bomb` / `env_dump` / `fs_probe`
五个探针工具用于复现上述验证。

## 4. 故障与清理

- 超时或连接异常：`MCPManager` 先 `docker rm -f` 再关会话并标记 server 失效，下次 `ensure_started()` 重连新容器；
- 启动超时：`startup_timeout_s` 到期抛 `MCPConnectError`，记入 `unavailable_servers` 并清理容器；
- 遗留容器：`agent check` 发出 warning，可用 `docker ps -a --filter name=aicoding-l2-` 检查并手动清理。
