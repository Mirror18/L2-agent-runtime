# L2 · P4 阶段报告：Docker 沙箱与工具协议

## 目标

为 stdio MCP Server 提供真实 Docker 隔离（无网络、内存/CPU/PID/超时限制、只读 rootfs、非 root），交付工具协议与威胁模型文档。

## 做了什么

- `mcp/sandbox.py`：`SandboxSpec.from_configs`、`build_docker_run_args`、`resolve_mounts` / `validate_mounts`、`cleanup_container`、`docker_available`、`list_sandbox_containers`；容器名前缀 `aicoding-l2-`。
- `MCPServerConnection` 以 `docker run -i --rm ...` 作为 SDK stdio 子进程；`terminate()` 先 `docker rm -f` 再关会话；`MCPManager` 超时杀容器并标记失效重连。
- 示例 `examples/mcp/sandbox_probe_server.py`（net_probe / sleep / memory_bomb / env_dump / fs_probe）与 `docs/reference/tool-protocol.md`、`docs/explanation/sandbox-threat-model.md`。

## 遇到的问题与解决

- **多 server 并发 anyio cancel scope 报错**：官方 `mcp` SDK 2.4.1 stdio transport 基于 anyio task group，多个连接在同一调用方 task 内交错进入/退出触发 `Attempted to exit a cancel scope in a different task`。修复：每个连接一个独立 session task（`_session_main` 负责 `Client.__aenter__`、全部请求与 `__aexit__`），调用方经命令队列 + Future 交互；多 server 并发/超时/重连全部通过。

## 验收对照

| 验收项 | 结果 |
|---|---|
| 真实 Docker 沙箱工具调用与 `docker inspect` 取证 | ✅ `NetworkMode=none`、Memory 256m、NanoCpus 5e8、PidsLimit 64、`ReadonlyRootfs=true`、`CapDrop=["ALL"]`、User 65534:65534 |
| 无外网 / OOM / CPU / 超时 / 只读 / 非 root / 环境变量隔离 | ✅ `Network is unreachable`、`OOMKilled=true ExitCode=137`、`CPU=24.86%`、5.15s 超时清理重连、`Read-only file system` |
| 无残留容器 | ✅ `docker ps -a --filter name=aicoding-l2-` 为空 |
| 全量单测 | ✅ 149 passed（27 项含真实 Docker） |
