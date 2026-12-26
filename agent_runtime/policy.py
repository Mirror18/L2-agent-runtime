"""工具权限策略：规则 `*` / `server.*` / `server.tool`，deny 优先于 allow。

公开接口：`ToolPolicy`、`PolicyDecision`。
本模块为纯逻辑无副作用模块，不发网络、不写文件、不启动子进程。
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """一次工具权限判定结果。"""

    allowed: bool
    reason: str
    matched_rule: str | None = None


def _validate_rule(rule: str) -> None:
    if not isinstance(rule, str) or not rule.strip():
        raise ValueError(f"非法权限规则 {rule!r}：规则不能为空")
    if rule == "*":
        return
    if "." not in rule:
        raise ValueError(f"非法权限规则 {rule!r}：仅支持 * / server.* / server.tool")
    server, tool = rule.split(".", 1)
    if not _SERVER_NAME_RE.match(server) or not tool.strip():
        raise ValueError(f"非法权限规则 {rule!r}：仅支持 * / server.* / server.tool")
    if tool != "*":
        if "*" in tool or "." in tool:
            raise ValueError(f"非法权限规则 {rule!r}：仅支持 * / server.* / server.tool")


def _rule_matches(rule: str, server: str, tool: str) -> bool:
    if rule == "*":
        return True
    rule_server, rule_tool = rule.split(".", 1)
    if rule_server != server:
        return False
    return rule_tool == "*" or rule_tool == tool


def _first_match(rules: Sequence[str], server: str, tool: str) -> str | None:
    for rule in rules:
        if _rule_matches(rule, server, tool):
            return rule
    return None


class ToolPolicy:
    """工具权限判定器；deny 优先于 allow，allow 为空表示默认允许。"""

    def __init__(
        self,
        allow: Sequence[str] | None = None,
        deny: Sequence[str] | None = None,
    ) -> None:
        """构造策略；规则语法非法时抛 ValueError。"""
        self.allow: tuple[str, ...] = tuple(allow) if allow is not None else ()
        self.deny: tuple[str, ...] = tuple(deny) if deny is not None else ()
        for rule in (*self.allow, *self.deny):
            _validate_rule(rule)

    @classmethod
    def from_config(
        cls,
        default_allow: Sequence[str],
        default_deny: Sequence[str],
        request_allow: Sequence[str] | None = None,
        request_deny: Sequence[str] | None = None,
    ) -> "ToolPolicy":
        """合并配置默认规则与请求级规则。

        `request_allow` / `request_deny` 为 None 时用配置默认值；
        显式传入（含 `[]`）则替换对应默认值：`request_allow=[]` 表示不允许任何工具
        （实现为等价规则 `deny=["*"]`，因为空 allow 语义是"默认允许"）。
        """
        allow = list(default_allow) if request_allow is None else list(request_allow)
        deny = list(default_deny) if request_deny is None else list(request_deny)
        if request_allow is not None and not allow:
            deny = ["*", *deny]
        return cls(allow=allow, deny=deny)

    def decide(self, server: str, tool: str) -> PolicyDecision:
        """判定 `(server, tool)` 是否允许执行：先查 deny，再查 allow。"""
        deny_hit = _first_match(self.deny, server, tool)
        if deny_hit is not None:
            return PolicyDecision(
                allowed=False,
                reason=f"denied by rule {deny_hit!r}",
                matched_rule=deny_hit,
            )

        if self.allow:
            allow_hit = _first_match(self.allow, server, tool)
            if allow_hit is None:
                return PolicyDecision(
                    allowed=False,
                    reason="not matched by any allow rule",
                    matched_rule=None,
                )
            return PolicyDecision(
                allowed=True,
                reason=f"allowed by rule {allow_hit!r}",
                matched_rule=allow_hit,
            )

        return PolicyDecision(allowed=True, reason="no allow rules configured (default allow)")
