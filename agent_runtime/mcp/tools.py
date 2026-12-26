"""MCP 工具模型、命名编码、JSON Schema 转换与调用结果归一化。

公开接口：`ToolBinding`、`ToolRegistry`、`normalize_tool_result`。
本模块为纯逻辑无副作用模块，不发网络、不写文件、不持有子进程。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_SAFE_CHAR_RE = re.compile(r"[^a-zA-Z0-9_-]")
_DEFAULT_EMPTY_SCHEMA = {"type": "object", "properties": {}}


class ToolBinding(BaseModel):
    """工具在运行时中的绑定信息（server 原名 + 模型侧安全名称）。"""

    model_config = ConfigDict(extra="ignore")

    server: str
    tool: str
    model_name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=lambda: dict(_DEFAULT_EMPTY_SCHEMA))

    @property
    def canonical_name(self) -> str:
        """可读的内部全限定名，形如 'server.tool'。"""
        return f"{self.server}.{self.tool}"

    def to_openai_tool(self) -> dict[str, Any]:
        """转换为 OpenAI Chat Completions tools 格式。"""
        return {
            "type": "function",
            "function": {
                "name": self.model_name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


class ToolRegistry:
    """管理模型侧名称与真实 MCP 工具的双向映射与防冲突。"""

    def __init__(self) -> None:
        self._by_model_name: dict[str, ToolBinding] = {}
        self._by_canonical: dict[str, ToolBinding] = {}

    def encode_name(self, server: str, tool: str) -> str:
        """根据 server 与 tool 生成符合 OpenAI 规范的函数名 (^[a-zA-Z0-9_-]{1,64}$)。

        若超过 64 字符或存在冲突，附加 8 位哈希保证唯一。
        """
        canonical = f"{server}.{tool}"
        if canonical in self._by_canonical:
            return self._by_canonical[canonical].model_name

        server_safe = _SAFE_CHAR_RE.sub("_", server)
        tool_safe = _SAFE_CHAR_RE.sub("_", tool)
        base_name = f"{server_safe}__{tool_safe}"

        sha = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:8]

        if len(base_name) <= 64 and base_name not in self._by_model_name:
            candidate = base_name
        else:
            # 超过 64 字符或名字已被其他绑定占用：截断至最多 55 字符 + '_' + 8 位哈希（合计 <= 64）
            prefix = base_name[:55].rstrip("_")
            candidate = f"{prefix}_{sha}"

        # 兜底：若 candidate 仍被占用（极罕见），递增尝试哈希偏移
        if candidate in self._by_model_name and self._by_model_name[candidate].canonical_name != canonical:
            candidate = f"{base_name[:48].rstrip('_')}_{sha}_{len(self._by_model_name)}"

        return candidate

    def register(
        self,
        server: str,
        tool: str,
        description: str = "",
        input_schema: dict[str, Any] | None = None,
    ) -> ToolBinding:
        """注册一个工具，返回其 ToolBinding。"""
        canonical = f"{server}.{tool}"
        if canonical in self._by_canonical:
            return self._by_canonical[canonical]

        model_name = self.encode_name(server, tool)
        schema = input_schema if isinstance(input_schema, dict) else dict(_DEFAULT_EMPTY_SCHEMA)

        binding = ToolBinding(
            server=server,
            tool=tool,
            model_name=model_name,
            description=description or "",
            input_schema=schema,
        )
        self._by_model_name[model_name] = binding
        self._by_canonical[canonical] = binding
        return binding

    def register_mcp_tool(self, server: str, mcp_tool: Any) -> ToolBinding:
        """从 MCP SDK 的 Tool 对象提取属性并注册。"""
        name = getattr(mcp_tool, "name", "")
        description = getattr(mcp_tool, "description", "") or ""

        # inputSchema or input_schema
        schema = getattr(mcp_tool, "input_schema", None)
        if schema is None:
            schema = getattr(mcp_tool, "inputSchema", None)
        if hasattr(schema, "model_dump"):
            schema = schema.model_dump()

        return self.register(
            server=server,
            tool=name,
            description=description,
            input_schema=schema if isinstance(schema, dict) else None,
        )

    def resolve(self, model_name: str) -> ToolBinding | None:
        """根据发给模型的名称反查 ToolBinding；未知返回 None。"""
        return self._by_model_name.get(model_name)

    def resolve_canonical(self, server: str, tool: str) -> ToolBinding | None:
        """根据 (server, tool) 反查 ToolBinding。"""
        return self._by_canonical.get(f"{server}.{tool}")

    def get_bindings(self) -> list[ToolBinding]:
        """返回当前注册的全部工具绑定列表。"""
        return list(self._by_model_name.values())

    def to_openai_tools(self) -> list[dict[str, Any]]:
        """导出所有已注册工具为 OpenAI tools 格式列表。"""
        return [b.to_openai_tool() for b in self._by_model_name.values()]


def normalize_tool_result(result: Any, max_chars: int = 4000) -> tuple[str, bool]:
    """将 MCP 工具调用结果归一化为纯文本，并在超过最大字符数时头尾截断。

    输入：
        result: MCP CallToolResult、字典或字符串
        max_chars: 截断阈值（默认 4000 字符）

    输出：
        (normalized_text, is_error) 元组：
        - 若 isError 为 True，文本确保以 '[tool error] ' 开头
        - 超出 max_chars 时插入 '... [truncated N chars] ...'
    """
    text_parts: list[str] = []
    is_error: bool = False

    if isinstance(result, str):
        text_parts.append(result)
    elif result is not None:
        # 支持 CallToolResult 对象或类似 dict
        is_error = bool(getattr(result, "is_error", False) or getattr(result, "isError", False))
        if isinstance(result, dict):
            is_error = bool(result.get("is_error") or result.get("isError") or False)

        content = getattr(result, "content", None)
        if content is None and isinstance(result, dict):
            content = result.get("content")

        if isinstance(content, list):
            for item in content:
                if isinstance(item, str):
                    text_parts.append(item)
                    continue

                item_type = getattr(item, "type", None)
                if item_type is None and isinstance(item, dict):
                    item_type = item.get("type")

                if item_type == "text":
                    t = getattr(item, "text", "") or ""
                    if not t and isinstance(item, dict):
                        t = item.get("text", "")
                    text_parts.append(str(t))
                elif item_type == "image":
                    mime = getattr(item, "mime_type", None) or getattr(item, "mimeType", "image/unknown")
                    data = getattr(item, "data", "") or ""
                    if isinstance(item, dict):
                        mime = item.get("mime_type") or item.get("mimeType", "image/unknown")
                        data = item.get("data", "")
                    size = len(data) if isinstance(data, (str, bytes)) else 0
                    text_parts.append(f"[image omitted: {mime}, {size} bytes]")
                elif item_type in ("resource", "embedded_resource"):
                    res = getattr(item, "resource", None)
                    uri = getattr(res, "uri", "unknown") if res else "unknown"
                    if isinstance(item, dict):
                        res_dict = item.get("resource", {})
                        uri = res_dict.get("uri", "unknown") if isinstance(res_dict, dict) else "unknown"
                    text_parts.append(f"[resource omitted: {uri}]")
                else:
                    text_parts.append(f"[{item_type or 'content'} omitted]")

        structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
        if structured is None and isinstance(result, dict):
            structured = result.get("structured_content") or result.get("structuredContent")

        if not text_parts and structured is not None:
            text_parts.append(json.dumps(structured, ensure_ascii=False))

    raw_text = "\n".join(text_parts) if text_parts else ""

    if is_error and not raw_text.startswith("[tool error]"):
        raw_text = f"[tool error] {raw_text}".strip()

    # 截断处理
    if len(raw_text) > max_chars:
        excess = len(raw_text) - max_chars
        placeholder = f"\n... [truncated {excess} chars] ...\n"
        keep = max(0, max_chars - len(placeholder))
        half = keep // 2
        head = raw_text[:half]
        tail = raw_text[-half:] if half > 0 else ""
        raw_text = f"{head}{placeholder}{tail}"

    return raw_text, is_error
