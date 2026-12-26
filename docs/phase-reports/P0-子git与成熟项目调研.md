# L2 · P0 阶段报告：子 git、环境勘察与成熟项目调研

## 目标

建立独立子 git，勘察环境与 L0 工具调用能力，调研成熟 Agent/MCP 项目并形成架构、规范、执行计划骨架。

## 做了什么

- 子 git `init -b main`；写 `BOUNDARY.md`、`ARCHITECTURE.md`、`CONVENTIONS.md`、`task_plan.md`、`findings.md`、`progress.md`、`docs/README.md`、`docs/explanation/design.md`、`docs/explanation/references.md`、`docs/config.example.toml`。
- 调研 14 个成熟项目（MCP SDK / MCP 规范、OpenAI Agents SDK、Claude Agent SDK、smolagents、SWE-agent、OpenHands、mcp-agent、LangGraph、Pydantic AI、docker/mcp-gateway、E2B、ADK 等），形成采纳/不采纳对照。
- P0 实测发现 L0 API 忽略 `tools`，据此设计 `native` 主协议 + `react_text` 文本降级双轨；后来 L0 P7 补齐原生工具调用，native 成为真实链路主路径。

## 遇到的问题与解决

- GitHub API 匿名 403 限流：改为直接读取 raw README / 官方文档页，不依赖 API。
- 上游 L0 暂不支持 `tools`：设计降级协议并保留 native 主路径，避免阻塞 L2 开发。

## 验收对照

| 验收项 | 结果 |
|---|---|
| 子仓库提交完成、父仓库 clean | ✅ |
| 文档索引与架构约束齐备 | ✅ |
