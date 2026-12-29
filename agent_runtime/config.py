"""TOML + 环境变量 → pydantic 配置模型（严格校验，extra="forbid"）。

公开接口：`AppConfig.load(path?, env?)`；校验失败抛 `ConfigError`。
本模块不 import 任何 `agent_runtime.*` 模块，不写 DB/Trace，不启动子进程。
"""
from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Any, Literal, Mapping

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

ENV_AGENT_CONFIG = "AICODING_AGENT_CONFIG"
ENV_TRACE_DIR = "AICODING_TRACE_DIR"
ENV_GATEWAY_URL = "AICODING_GATEWAY_URL"
ENV_DATABASE_URL = "AICODING_L2_DATABASE_URL"
ENV_DB_SCHEMA = "AICODING_L2_DB_SCHEMA"

_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_MEMORY_RE = re.compile(r"^[0-9]+[bkmgBKMG]?$")


class ConfigError(ValueError):
    """配置读取或校验失败。"""


def _dotenv_values() -> dict[str, str]:
    """读取层根目录 .env，作为未显式设置时的本地兜底默认值。"""
    env_file = Path(__file__).resolve().parents[1] / ".env"
    values: dict[str, str] = {}
    if not env_file.is_file():
        return values
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


class ServerConfig(BaseModel):
    """HTTP 服务与本地数据路径配置。"""

    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = Field(default=8200, ge=1, le=65535)
    database_url: str = "postgresql://aicoding:aicoding@127.0.0.1:55432/aicoding"
    db_schema: str = "l2"
    trace_dir: str = "./traces"


class AgentConfig(BaseModel):
    """Agent loop / 上下文 / 超时配置。"""

    model_config = ConfigDict(extra="forbid")

    model: str = "qwen3-0.6b"
    max_turns: int = Field(default=8, ge=1)
    max_tool_calls: int = Field(default=16, ge=0)
    tool_protocol: Literal["native", "react_text"] = "native"
    use_stream: bool = True
    temperature: float | None = Field(default=0.0, ge=0.0, le=2.0)
    tool_timeout_s: float = Field(default=30.0, gt=0)
    connect_timeout_s: float = Field(default=15.0, gt=0)
    llm_timeout_s: float = Field(default=120.0, gt=0)
    context_window_tokens: int = Field(default=12288, ge=1)
    compact_threshold_ratio: float = Field(default=0.8, gt=0, le=1)
    keep_recent_turns: int = Field(default=2, ge=1)
    tool_output_max_chars: int = Field(default=4000, ge=1)
    summarize: bool = True


class GatewayConfig(BaseModel):
    """L1 模型网关（OpenAI 兼容）连接配置；不保存密钥本身。"""

    model_config = ConfigDict(extra="forbid")

    base_url: str = "http://127.0.0.1:8100/v1"
    api_key_env: str = "AICODING_GATEWAY_KEY"

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("gateway.base_url 必须以 http:// 或 https:// 开头")
        return value

    @field_validator("api_key_env")
    @classmethod
    def _validate_api_key_env(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("gateway.api_key_env 不能为空")
        return value


class PolicyConfig(BaseModel):
    """配置级默认工具权限规则（请求级规则会替换对应默认值）。"""

    model_config = ConfigDict(extra="forbid")

    default_allow: list[str] = Field(default_factory=lambda: ["*"])
    default_deny: list[str] = Field(default_factory=list)

    @field_validator("default_allow", "default_deny")
    @classmethod
    def _validate_rules(cls, rules: list[str]) -> list[str]:
        for rule in rules:
            if rule == "*":
                continue
            if "." not in rule:
                raise ValueError(f"非法权限规则 {rule!r}：仅支持 * / server.* / server.tool")
            server, tool = rule.split(".", 1)
            if not _SERVER_NAME_RE.match(server) or not tool.strip():
                raise ValueError(f"非法权限规则 {rule!r}：仅支持 * / server.* / server.tool")
        return rules


class SandboxConfig(BaseModel):
    """Docker 沙箱默认资源与隔离参数（仅 stdio MCP Server 生效）。"""

    model_config = ConfigDict(extra="forbid")

    image: str = "python:3.12-slim"
    memory: str = "256m"
    cpus: float = Field(default=0.5, gt=0)
    pids_limit: int = Field(default=64, gt=0)
    network: bool = False
    read_only: bool = True
    user: str = "65534:65534"
    startup_timeout_s: float = Field(default=60.0, gt=0)

    @field_validator("memory")
    @classmethod
    def _validate_memory(cls, value: str) -> str:
        if not _MEMORY_RE.match(value):
            raise ValueError("sandbox.memory 格式应为数字 + 可选单位（如 256m、1g）")
        return value

    @field_validator("image", "user")
    @classmethod
    def _validate_nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("sandbox 配置项不能为空")
        return value


class MCPServerConfig(BaseModel):
    """单个 MCP Server 接入配置；stdio 可启用 Docker 沙箱，http 不可。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    transport: Literal["stdio", "http"] = "stdio"
    enabled: bool = True

    # stdio
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    sandbox: bool = False
    mounts: list[str] = Field(default_factory=list)

    # http (Streamable HTTP)
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = Field(default=15.0, gt=0)

    # 单 server 可选沙箱覆盖（仅 sandbox=true 有意义）
    image: str | None = None
    memory: str | None = None
    cpus: float | None = Field(default=None, gt=0)
    pids_limit: int | None = Field(default=None, gt=0)
    network: bool | None = None
    read_only: bool | None = None
    user: str | None = None
    startup_timeout_s: float | None = Field(default=None, gt=0)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not _SERVER_NAME_RE.match(value):
            raise ValueError(f"mcp server 名称非法 {value!r}：仅允许 [a-zA-Z0-9_-]+")
        return value

    @field_validator("memory")
    @classmethod
    def _validate_memory(cls, value: str | None) -> str | None:
        if value is not None and not _MEMORY_RE.match(value):
            raise ValueError("mcp server 覆盖的 memory 格式应为数字 + 可选单位（如 128m）")
        return value

    @field_validator("mounts")
    @classmethod
    def _validate_mounts(cls, mounts: list[str]) -> list[str]:
        for mount in mounts:
            parts = mount.split(":")
            if len(parts) < 3 or not parts[0].strip() or not parts[1].strip():
                raise ValueError(f"mount 必须为 host_path:container_path:ro（显式 :ro）：{mount!r}")
            options = [opt.strip() for opt in parts[-1].split(",") if opt.strip()]
            if "ro" not in options:
                raise ValueError(f"mount 必须只读（显式 :ro）：{mount!r}")
            if "rw" in options:
                raise ValueError(f"mount 不允许 :rw：{mount!r}")
        return mounts

    @model_validator(mode="after")
    def _validate_transport(self) -> "MCPServerConfig":
        if self.transport == "http":
            if self.sandbox:
                raise ValueError(f"mcp server {self.name!r}: transport=http 不支持 sandbox=true")
            if not self.url or not self.url.startswith(("http://", "https://")):
                raise ValueError(f"mcp server {self.name!r}: transport=http 需要 http(s):// url")
        else:
            if not self.command or not self.command.strip():
                raise ValueError(f"mcp server {self.name!r}: transport=stdio 需要 command")
        return self


class AppConfig(BaseModel):
    """应用总配置；`load()` 负责 TOML 解析、环境变量覆盖与校验。"""

    model_config = ConfigDict(extra="forbid")

    server: ServerConfig = Field(default_factory=ServerConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)

    _source_path: str | None = PrivateAttr(default=None)

    @property
    def source_path(self) -> str | None:
        """实际加载的配置文件路径；使用内置默认时为 None。"""
        return self._source_path

    @model_validator(mode="after")
    def _validate_servers(self) -> "AppConfig":
        names = [server.name for server in self.mcp_servers]
        if len(set(names)) != len(names):
            raise ValueError(f"mcp server 名称重复: {names}")
        return self

    def gateway_api_key(self, env: Mapping[str, str] | None = None) -> str | None:
        """按 `gateway.api_key_env` 读取网关 Key（默认读进程环境变量），缺失返回 None。"""
        source = os.environ if env is None else env
        value = source.get(self.gateway.api_key_env, "")
        return value or None

    @classmethod
    def load(
        cls,
        path: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> "AppConfig":
        """加载配置：显式 path > AICODING_AGENT_CONFIG > ./agent.toml > 内置默认。

        环境变量 `AICODING_TRACE_DIR` 覆盖 `server.trace_dir`，
        `AICODING_GATEWAY_URL` 覆盖 `gateway.base_url`；校验失败抛 `ConfigError`。
        """
        dotenv = _dotenv_values() if env is None else {}
        process_env: Mapping[str, str] = os.environ if env is None else env
        path_env: Mapping[str, str] = {**dotenv, **process_env} if env is None else process_env
        config_path = _resolve_config_path(path, path_env)

        data: dict[str, Any] = {}
        if config_path is not None:
            try:
                raw = config_path.read_bytes()
            except OSError as exc:
                raise ConfigError(f"无法读取配置文件 {config_path}: {exc}") from exc
            try:
                parsed = tomllib.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                raise ConfigError(f"解析 TOML 失败 {config_path}: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ConfigError(f"配置文件顶层必须是 table: {config_path}")
            data = parsed

        if env is None:
            _apply_nacos_overrides(data)
            _apply_env_overrides(data, dotenv, only_if_missing=True)
            _apply_env_overrides(data, process_env)
        else:
            _apply_env_overrides(data, process_env)

        try:
            config = cls.model_validate(data)
        except ValidationError as exc:
            raise ConfigError(f"配置校验失败: {exc}") from exc

        config._source_path = str(config_path) if config_path is not None else None
        return config


def _resolve_config_path(
    path: str | os.PathLike[str] | None,
    env: Mapping[str, str],
) -> Path | None:
    """解析配置文件路径；未找到默认文件时返回 None（使用内置默认）。"""
    if path is not None:
        candidate = Path(path)
        if not candidate.is_file():
            raise ConfigError(f"配置文件不存在: {candidate}")
        return candidate

    env_path = env.get(ENV_AGENT_CONFIG, "").strip()
    if env_path:
        candidate = Path(env_path)
        if not candidate.is_file():
            raise ConfigError(f"{ENV_AGENT_CONFIG} 指向的配置文件不存在: {candidate}")
        return candidate

    default_candidate = Path("agent.toml")
    if default_candidate.is_file():
        return default_candidate
    return None


def _apply_nacos_overrides(data: dict[str, Any]) -> None:
    """从 Nacos l2.yaml 覆盖配置（env 覆盖在之后执行，优先级 env > Nacos > TOML）。"""
    if not os.environ.get("AICODING_NACOS_SERVER", "").strip():
        return
    import sys
    from pathlib import Path as _Path

    _root = str(_Path(__file__).resolve().parents[2])
    if _root not in sys.path:
        sys.path.insert(0, _root)
    from platform_bridge import nacos_config

    flat = nacos_config.load("l2-agent")
    if not flat:
        return

    def _set(section: str, field: str, nkey: str, cast=str):
        val = flat.get("aicoding." + nkey)
        if val is None or val == "":
            return
        try:
            value = cast(val)
        except (TypeError, ValueError):
            return
        sec = data.get(section)
        if not isinstance(sec, dict):
            sec = {}
            data[section] = sec
        sec[field] = value

    _set("server", "db_schema", "server.db-schema")
    _set("server", "database_url", "database.url")
    _set("gateway", "base_url", "gateway-url")
    _set("agent", "model", "agent.model")
    _set("agent", "max_turns", "agent.max-turns", int)
    _set("agent", "max_tool_calls", "agent.max-tool-calls", int)
    _set("agent", "temperature", "agent.temperature", float)
    _set("agent", "tool_protocol", "agent.tool-protocol")
    _set("agent", "use_stream", "agent.use-stream", _to_bool)
    _set("agent", "tool_timeout_s", "agent.tool-timeout-s", float)
    _set("agent", "connect_timeout_s", "agent.connect-timeout-s", float)
    _set("agent", "llm_timeout_s", "agent.llm-timeout-s", float)
    _set("sandbox", "image", "sandbox.image")
    _set("sandbox", "memory", "sandbox.memory")
    _set("sandbox", "cpus", "sandbox.cpus", float)
    _set("sandbox", "pids_limit", "sandbox.pids-limit", int)
    _set("sandbox", "network", "sandbox.network", _to_bool)
    _set("sandbox", "read_only", "sandbox.read-only", _to_bool)
    _set("sandbox", "startup_timeout_s", "sandbox.startup-timeout-s", float)


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"非法布尔值: {value!r}")


def _apply_env_overrides(
    data: dict[str, Any],
    env: Mapping[str, str],
    *,
    only_if_missing: bool = False,
) -> None:
    """将契约环境变量覆盖到原始配置字典（不修改调用方数据以外的状态）。"""
    for env_key, field in (
        (ENV_DATABASE_URL, "database_url"),
        ("AICODING_DATABASE_URL", "database_url"),
        (ENV_DB_SCHEMA, "db_schema"),
    ):
        value = env.get(env_key, "").strip()
        if not value:
            continue
        section = data.get("server")
        if section is None:
            section = {}
            data["server"] = section
        if isinstance(section, dict):
            if only_if_missing and field in section:
                continue
            # 层专属变量优先于统一变量 AICODING_DATABASE_URL
            if (
                field == "database_url"
                and env_key == "AICODING_DATABASE_URL"
                and env.get(ENV_DATABASE_URL, "").strip()
            ):
                continue
            section[field] = value

    trace_dir = env.get(ENV_TRACE_DIR, "").strip()
    if trace_dir:
        section = data.get("server")
        if section is None:
            section = {}
            data["server"] = section
        if isinstance(section, dict):
            if only_if_missing and "trace_dir" in section:
                pass
            else:
                section["trace_dir"] = trace_dir
        else:
            # 交给 pydantic 报出原始类型错误（保持 extra="forbid" 语义）
            data["server"] = {"trace_dir": trace_dir, "_invalid": section}

    gateway_url = env.get(ENV_GATEWAY_URL, "").strip()
    if gateway_url:
        section = data.get("gateway")
        if section is None:
            section = {}
            data["gateway"] = section
        if isinstance(section, dict):
            if not (only_if_missing and "base_url" in section):
                section["base_url"] = gateway_url
        else:
            data["gateway"] = {"base_url": gateway_url, "_invalid": section}
