"""工具权限策略测试：规则语法、deny 优先、请求级替换与非法规则。"""
from __future__ import annotations

import pytest

from agent_runtime.policy import ToolPolicy


def test_wildcard_allow_and_empty_deny_allows_everything() -> None:
    policy = ToolPolicy(allow=["*"], deny=[])
    decision = policy.decide("calc", "add")
    assert decision.allowed is True
    assert decision.matched_rule == "*"


def test_server_wildcard_allows_only_that_server() -> None:
    policy = ToolPolicy(allow=["calc.*"], deny=[])
    assert policy.decide("calc", "add").allowed is True
    other = policy.decide("web", "search")
    assert other.allowed is False
    assert "not matched" in other.reason


def test_exact_rule_matches_only_that_tool() -> None:
    policy = ToolPolicy(allow=["calc.add"], deny=[])
    assert policy.decide("calc", "add").allowed is True
    assert policy.decide("calc", "multiply").allowed is False


def test_deny_takes_priority_over_allow() -> None:
    policy = ToolPolicy(allow=["*"], deny=["calc.add"])
    denied = policy.decide("calc", "add")
    assert denied.allowed is False
    assert denied.matched_rule == "calc.add"
    assert "denied by rule" in denied.reason
    # 其他工具仍受 allow 保护
    assert policy.decide("calc", "multiply").allowed is True


def test_deny_server_wildcard_blocks_all_tools_of_server() -> None:
    policy = ToolPolicy(allow=["*"], deny=["web.*"])
    assert policy.decide("web", "search").allowed is False
    assert policy.decide("web", "fetch").allowed is False
    assert policy.decide("calc", "add").allowed is True


def test_empty_allow_means_default_allow() -> None:
    policy = ToolPolicy(allow=[], deny=[])
    decision = policy.decide("anything", "goes")
    assert decision.allowed is True
    assert "default allow" in decision.reason


def test_empty_allow_with_deny_still_denies() -> None:
    policy = ToolPolicy(allow=[], deny=["secret.read"])
    assert policy.decide("secret", "read").allowed is False
    assert policy.decide("secret", "write").allowed is True


def test_from_config_uses_defaults_when_request_is_none() -> None:
    policy = ToolPolicy.from_config(
        default_allow=["*"], default_deny=["calc.echo"], request_allow=None, request_deny=None
    )
    assert policy.decide("calc", "echo").allowed is False
    assert policy.decide("calc", "add").allowed is True


def test_from_config_request_rules_replace_defaults() -> None:
    policy = ToolPolicy.from_config(
        default_allow=["*"],
        default_deny=["calc.add"],
        request_allow=["calc.add"],
        request_deny=[],
    )
    # 请求显式 deny=[] 替换了默认 deny，允许 calc.add
    assert policy.decide("calc", "add").allowed is True
    # 请求 allow 只含 calc.add，其他工具不被允许
    assert policy.decide("calc", "multiply").allowed is False


def test_from_config_empty_request_allow_denies_all_tools() -> None:
    policy = ToolPolicy.from_config(
        default_allow=["*"], default_deny=[], request_allow=[], request_deny=None
    )
    decision = policy.decide("calc", "add")
    assert decision.allowed is False
    assert decision.matched_rule == "*"


@pytest.mark.parametrize(
    "rule",
    ["", "  ", "calc", "calc.", ".add", "bad name.add", "calc.add.extra"],
)
def test_invalid_rules_raise_value_error(rule: str) -> None:
    with pytest.raises(ValueError):
        ToolPolicy(allow=[rule], deny=[])
    with pytest.raises(ValueError):
        ToolPolicy(allow=[], deny=[rule])
