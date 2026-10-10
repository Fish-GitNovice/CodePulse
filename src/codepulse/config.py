"""配置加载与校验：读取 .codepulse/config.yaml，产出 providers 列表。

校验原则：任何问题都抛带位置的 ConfigError（如 "providers[1].api_key 不能为空"），
绝不带出崩溃堆栈——启动期配置错误要让人一眼看懂怎么改。
密钥支持 ${ENV_VAR} 引用（见 _expand_api_key），明文 key 零落盘。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import sys
from typing import Literal, Any

import yaml


class ConfigError(Exception):
    """配置文件缺失、格式错误或字段非法时抛出，message 面向用户可读。"""


@dataclass
class ProviderConfig:
    name: str                                   # 状态栏左侧显示
    protocol: Literal["anthropic", "openai", "openai-compat"]   # 走哪家协议
    api_key: str                                # 认证密钥
    model: str                                  # 模型名，状态栏右侧显示
    base_url: str | None = None                 # 自定义端点（中转站）；None 用 SDK 默认
    thinking: bool = False                      # 扩展思考：anthropic 走思考预算，openai 请求推理摘要
    max_output_tokens: int = 4096               # 单轮生成预算
    context_window: int | None = None           # 显式上下文窗口；None 走 validator 探测


@dataclass
class Config:
    providers: list[ProviderConfig] = field(default_factory=list)
    # 子 Agent 的后台能力开关（YAML: enableSubAgentBackground）。None 视为开启：
    # 关闭后 run_in_background / 超时切后台 / Fork 全部失效，子 Agent 强制前台。
    enable_subagent_background: bool | None = None
    coordinator_mode: bool = False

    def effective_enable_subagent_background(self) -> bool:
        return True if self.enable_subagent_background is None else self.enable_subagent_background


@dataclass(frozen=True)
class MCPServerConfig:
    """A validated external MCP server definition."""

    name: str
    type: Literal["stdio", "http"]
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)


_PROTOCOLS = ("anthropic", "openai", "openai-compat")
_REQUIRED_FIELDS = ("name", "protocol", "api_key", "model")
# 匹配 "${VAR_NAME}" 整体：变量名必须以下划线或字母开头
_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_api_key(value: object, index: int) -> str:
    """解析 api_key 中的 ${ENV_VAR}，并拒绝未解析的变量。

    三个细节：
    - fullmatch：整串必须恰好是一个 ${VAR}，防止 "sk-abc${X}" 这类混写漏检；
    - 解析不到就报错而不是静默用空 key——401 报错比"莫名其妙没权限"好查得多；
    - 非 ${VAR} 形式退回 expandvars，兼容写死 key 或 $VAR 风格的配置。
    """
    raw = str(value).strip()
    match = _ENV_VAR_PATTERN.fullmatch(raw)
    if match:
        env_name = match.group(1)
        resolved = os.environ.get(env_name, "").strip()
        if not resolved:
            raise ConfigError(
                f"providers[{index}].api_key 引用的环境变量 {env_name} 未设置"
            )
        return resolved
    if "$" not in raw:
        # 明文 key 落盘即风险：配置文件会被备份/同步，同机其他账户也可能可读。
        # 保持兼容（不报错），但明确提示迁移到环境变量引用。
        print(
            f"[config] warning: providers[{index}].api_key 是明文密钥，"
            "建议改为 \"${ENV_VAR}\" 引用环境变量，避免密钥随配置文件泄露",
            file=sys.stderr,
        )
    return os.path.expandvars(raw)


def _atomic_write_text(path: Path, text: str) -> None:
    """同目录临时文件 + 原子替换，避免写入中断产生半截配置。

    POSIX 下临时文件以 0600 创建：配置可能含密钥或 MCP 定义，
    替换后的正式文件沿用临时文件的 inode，权限随之保留。
    """
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".codepulse-yaml-", dir=path.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def upsert_mcp_server(root: str | Path, name: str, definition: dict[str, Any]) -> None:
    """把一个 MCP server 写入项目级 .codepulse.yaml（保留文件其余内容），原子写。

    供 /mcp add 使用：写入前做与 load_mcp_servers 一致的基础校验，
    避免把明显非法的定义落盘。
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name):
        raise ValueError("服务器名只能包含字母、数字、下划线或短横线（1~100 位）")
    kind = str(definition.get("type", ""))
    if kind not in {"stdio", "http"}:
        raise ValueError("type 必须是 stdio 或 http")
    if kind == "stdio" and not str(definition.get("command", "")).strip():
        raise ValueError("stdio 类型必须提供 command")
    if kind == "http" and not str(definition.get("url", "")).strip():
        raise ValueError("http 类型必须提供 url")
    path = Path(root) / ".codepulse.yaml"
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ValueError(f"现有 .codepulse.yaml 无法解析，请先手动修复：{exc}") from exc
        if loaded is not None:
            if not isinstance(loaded, dict):
                raise ValueError("现有 .codepulse.yaml 顶层必须是键值映射")
            data = loaded
    servers = data.setdefault("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("现有 mcp_servers 段必须是键值映射")
    servers[name] = definition
    _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def remove_mcp_server(root: str | Path, name: str) -> bool:
    """从项目级 .codepulse.yaml 移除一个 server；返回是否真的移除了。"""
    path = Path(root) / ".codepulse.yaml"
    if not path.exists():
        return False
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return False
    if not isinstance(data, dict) or not isinstance(data.get("mcp_servers"), dict):
        return False
    if name not in data["mcp_servers"]:
        return False
    del data["mcp_servers"][name]
    _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return True


def project_config_path(root: str | Path) -> Path:
    """项目级配置文件：``<项目根>/.codepulse/config.yaml``。"""
    return Path(root) / ".codepulse" / "config.yaml"


def user_config_path(user_config: str | Path | None = None) -> Path:
    """用户级（全局）配置文件；``None`` 走默认 ``~/.codepulse/config.yaml``。

    技能、MCP、记忆、指令都已有 ``~/.codepulse`` 用户层，唯独模型配置此前漏了这一层，
    导致每开一个新项目都得重新配模型。这里把它补齐，口径与其它子系统一致。
    """
    return Path(user_config).expanduser() if user_config else Path.home() / ".codepulse" / "config.yaml"


def resolve_config_path(root: str | Path, *, user_config: str | Path | None = None) -> Path | None:
    """按「项目级 → 用户级全局默认」解析模型配置，返回生效的那个路径。

    有项目自带的 ``.codepulse/config.yaml`` 就完全用它；否则继承用户级全局默认
    （``~/.codepulse/config.yaml``）；两者都没有时返回 ``None``，由调用方决定怎么报错
    （桌面端会继续沿用内存里的当前设置，CLI 则报配置缺失）。
    """
    project = project_config_path(root)
    if project.exists():
        return project
    fallback = user_config_path(user_config)
    return fallback if fallback.exists() else None


def load_effective(root: str | Path, *, user_config: str | Path | None = None) -> Config:
    """加载项目生效配置：先项目级，再用户级全局默认；都没有才报错。

    错误信息同时点出两个候选路径，避免"明明有全局默认却提示缺项目配置"这类误报。
    """
    path = resolve_config_path(root, user_config=user_config)
    if path is None:
        raise ConfigError(
            f"配置文件不存在：既没有 {project_config_path(root)}，"
            f"也没有用户级默认 {user_config_path(user_config)}\n"
            "请参考 .codepulse/config.yaml.example 创建其中之一"
        )
    return load(path)


def load(path: str | Path) -> Config:
    """加载并校验配置，任何问题都抛 ConfigError，绝不带出崩溃堆栈。

    校验链（顺序即报错优先级）：文件存在 → YAML 合法 → 有 providers
    → 逐项必填字段 → protocol 合法 → 数值字段可解析。
    """
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"配置文件不存在: {p}\n请参考 .codepulse/config.yaml.example 创建")

    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML 解析失败: {exc}") from exc

    if not isinstance(data, dict) or "providers" not in data:
        raise ConfigError("配置缺少顶层 providers 列表")

    raw_list = data["providers"]
    if not isinstance(raw_list, list) or not raw_list:
        raise ConfigError("providers 列表不能为空")

    providers: list[ProviderConfig] = []
    for i, item in enumerate(raw_list):
        if not isinstance(item, dict):
            raise ConfigError(f"providers[{i}] 应该是键值对")

        # 必填字段逐个点名，报错精确到第几项第几个字段
        for key in _REQUIRED_FIELDS:
            value = item.get(key)
            if value is None or not str(value).strip():
                raise ConfigError(f"providers[{i}].{key} 不能为空")

        protocol = str(item["protocol"]).strip().lower()
        if protocol not in _PROTOCOLS:
            raise ConfigError(
                f"providers[{i}].protocol 必须是 {' / '.join(_PROTOCOLS)} 之一，"
                f"当前为 {item['protocol']!r}"
            )

        # 数值字段同样给可读错误，不让 int() 的异常裸奔到用户面前
        raw_max_output = item.get("max_output_tokens")
        try:
            max_output_tokens = int(raw_max_output) if raw_max_output is not None else 4096
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"providers[{i}].max_output_tokens 必须是整数") from exc
        # 写 0 会被下游当成"没配"静默回落到默认值，写负数则原样发给 API 在运行期报错：
        # 两种都在启动期拦掉，和 context_window 的校验保持一致。
        if isinstance(raw_max_output, (bool, float)) or max_output_tokens <= 0:
            raise ConfigError(f"providers[{i}].max_output_tokens 必须是正整数")
        context_window_raw = item.get("context_window")
        try:
            context_window = int(context_window_raw) if context_window_raw is not None else None
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"providers[{i}].context_window 必须是整数") from exc
        if context_window is not None and (isinstance(context_window_raw, (bool, float)) or context_window <= 0):
            raise ConfigError(f"providers[{i}].context_window 必须是正整数")

        providers.append(
            ProviderConfig(
                name=str(item["name"]),
                protocol=protocol,  # type: ignore[arg-type]
                api_key=_expand_api_key(item["api_key"], i),
                model=str(item["model"]),
                base_url=(str(item["base_url"]).strip() or None) if item.get("base_url") else None,
                thinking=bool(item.get("thinking", False)),
                max_output_tokens=max_output_tokens,
                context_window=context_window,
            )
        )
    background = data.get("enableSubAgentBackground")
    if background is not None and not isinstance(background, bool):
        raise ConfigError("enableSubAgentBackground 必须是 true 或 false")
    features = data.get("features", {})
    if not isinstance(features, dict) or not isinstance(features.get("coordinatorMode", False), bool):
        raise ConfigError("features.coordinatorMode 必须是 true 或 false")
    return Config(providers=providers, enable_subagent_background=background, coordinator_mode=features.get("coordinatorMode", False))


_MCP_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_mcp_value(value: str, server: str, field: str) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in os.environ:
            print(f"[mcp] warning: {server}.{field} references unset ${{{name}}}", file=sys.stderr)
            return ""
        return os.environ[name]

    return _MCP_VAR_PATTERN.sub(replace, value)


def _read_mcp_layer(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        print(f"[mcp] warning: ignoring invalid config {path}: {exc}", file=sys.stderr)
        return {}
    if not isinstance(value, dict) or not isinstance(value.get("mcp_servers", {}), dict):
        return {}
    return value["mcp_servers"]


def project_mcp_server_names(root: str | Path) -> set[str]:
    """列出项目级 .codepulse.yaml 中定义的 MCP 服务器名。

    与 load_mcp_servers 的合并结果不同：这里只看项目层，供"首次使用需确认"
    区分自带配置（项目分发）与用户自己配置的服务器。
    """
    return set(_read_mcp_layer(Path(root).resolve() / ".codepulse.yaml"))


def load_mcp_servers(root: str | Path, *, user_config: str | Path | None = None) -> list[MCPServerConfig]:
    """Load user/project MCP servers; invalid entries are isolated and skipped.

    Project entries replace user entries by server name. Values in env/headers
    expand only ``${VAR}``; command, args and names remain literal.
    """
    project_root = Path(root).resolve()
    user_path = user_config_path(user_config)
    layers = (_read_mcp_layer(user_path), _read_mcp_layer(project_root / ".codepulse.yaml"))
    merged: dict[str, Any] = {}
    for layer in layers:
        for name, definition in layer.items():
            merged[str(name)] = definition
    servers: list[MCPServerConfig] = []
    for name, raw in merged.items():
        if not isinstance(raw, dict):
            print(f"[mcp] warning: skip server {name}: definition must be a map", file=sys.stderr)
            continue
        kind = raw.get("type")
        if kind not in {"stdio", "http"}:
            print(f"[mcp] warning: skip server {name}: type must be stdio or http", file=sys.stderr)
            continue
        if kind == "stdio":
            command = raw.get("command")
            args = raw.get("args", [])
            env = raw.get("env", {})
            if not isinstance(command, str) or not command.strip():
                print(f"[mcp] warning: skip server {name}: stdio command is required", file=sys.stderr)
                continue
            if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
                print(f"[mcp] warning: skip server {name}: args must be a string list", file=sys.stderr)
                continue
            if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
                print(f"[mcp] warning: skip server {name}: env must be a string map", file=sys.stderr)
                continue
            servers.append(MCPServerConfig(name, "stdio", command=command, args=tuple(args), env={k: _expand_mcp_value(v, name, "env") for k, v in env.items()}))
        else:
            url = raw.get("url")
            headers = raw.get("headers", {})
            if not isinstance(url, str) or not url.strip():
                print(f"[mcp] warning: skip server {name}: http url is required", file=sys.stderr)
                continue
            if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
                print(f"[mcp] warning: skip server {name}: headers must be a string map", file=sys.stderr)
                continue
            servers.append(MCPServerConfig(name, "http", url=url, headers={k: _expand_mcp_value(v, name, "headers") for k, v in headers.items()}))
    return servers
