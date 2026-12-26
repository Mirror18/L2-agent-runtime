# 进度记录

- [x] P0 子 git 初始化、环境勘察（含 L0 tool-call 能力实测）、成熟项目调研、架构/规范/计划/文档骨架落盘
- [x] P1 依赖 + 配置 + SQLite 存储 + Trace 工具 + `agent check` CLI
- [x] P2 OpenAI 兼容 LLM 客户端（流式 + tool_calls）+ MCP 客户端（stdio / Streamable HTTP）
- [x] P3 工具权限 + 上下文压缩 + Agent loop + runner + CLI `agent run`
- [x] P4 Docker 沙箱（无网络 / 内存 / CPU / 超时）+ `docs/reference/tool-protocol.md`、`docs/explanation/sandbox-threat-model.md`
- [x] P5 HTTP API（:8200）+ 运行记录查询 + Trace 三类事件 + CLI `serve` / `runs`
- [x] P6 全量测试 + 真实 L1/L0 链路联调 + 文档收口 + BOUNDARY 验收对照
