# L2 解释（原理与取舍）

- [`design.md`](design.md)：native tool_calls 与 react_text 降级、权限 deny 优先、上下文压缩、Docker CLI 包装 stdio、PostgreSQL `l2` 三表、Trace 双 llm 事件、单进程串行。
- [`references.md`](references.md)：成熟项目调研对照（14 个项目，采纳与不采纳）。
- [`agent-loop.md`](agent-loop.md)：ReAct 循环状态机、消息协议、终止与错误处理、上下文压缩、权限判定与 RunService 编排。
- [`sandbox-threat-model.md`](sandbox-threat-model.md)：Docker 沙箱威胁模型（资产、信任边界、攻击面、控制措施、残留风险）。
- [`testing-architecture.md`](testing-architecture.md)：测试设计、测试目录架构、asyncpg/MCP/Docker 测试分层与替身。
