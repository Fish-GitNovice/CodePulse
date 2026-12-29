"""配置加载与校验：读取 .codepulse/config.yaml，产出 providers 列表。

校验原则：任何问题都抛带位置的 ConfigError（如 "providers[1].api_key 不能为空"），
绝不带出崩溃堆栈——启动期配置错误要让人一眼看懂怎么改。
密钥支持 ${ENV_VAR} 引用。设置保存时对直接输入的模型密钥使用系统密钥库保护。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
import hashlib
import os
from pathlib import Path
import re
import sys
import threading
from typing import Literal, Any, Sequence
from .plugin_approval import PluginApproval
from urllib.parse import urlsplit

import yaml

from . import bounded_yaml, config_secrets, config_trust, git_exclude, userdirs
from .child_env import ENV_REF_PATTERN, is_credential
from .secret_guard import redact, register_secret
from .provider_catalog import (
    CAP_THINKING,
    is_loopback_url,
    provider_keys,
    resolve_capabilities,
    resolve_model,
    resolve_provider,
)
from .reasoning import REASONING_LEVELS


def select_provider(providers: Sequence[ProviderConfig], requested: str) -> ProviderConfig:
    """Resolve a connection name first. A model alias must be unambiguous."""
    if not providers:
        raise ValueError("尚未配置任何模型提供商（providers 为空）")
    needle = (requested or "").strip()
    if not needle:
        return providers[0]
    for attr in ("name", "model"):
        matches = [p for p in providers if getattr(p, attr) == needle]
        if not matches:
            matches = [p for p in providers if getattr(p, attr).casefold() == needle.casefold()]
        if len(matches) == 1:
            return matches[0]
        if matches:
            names = "、".join(p.name for p in matches)
            raise ValueError(f"模型选择 {requested!r} 对应多个配置（{names}），请指定唯一提供商名称")
    available = ", ".join(f"{p.name}({p.model})" for p in providers)
    raise ValueError(f"未找到模型 {requested!r}；可用配置：{available}")


class ConfigError(Exception):
    """配置文件缺失、格式错误或字段非法时抛出，message 面向用户可读。"""


class ConfigChangedError(ConfigError):
    """A model config changed since the settings page read it."""


_UNSET_VERSION = object()


def config_version(path: str | Path) -> str | None:
    """Fingerprint the exact file so an older settings page cannot restore removed models."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


@dataclass
class ProviderConfig:
    name: str                                   # 状态栏左侧显示
    protocol: Literal["anthropic", "openai", "openai-compat", "unconfigured"]   # 未确认的项目连接只供展示
    api_key: str                                # 认证密钥
    model: str                                  # 模型名，状态栏右侧显示
    base_url: str | None = None                 # 自定义端点（中转站）；None 用 SDK 默认
    thinking: bool | None = None                # None 使用模型默认；True 开启；False 明确关闭
    max_output_tokens: int | None = None            # 单轮生成预算；None 按模型官方档位推导
    context_window: int | None = None           # 显式上下文窗口；None 走 validator 探测
    # 压缩摘要专用模型（同连接上的廉价模型名）；空串沿用主模型。
    # 摘要是全应用最大的一次单请求（输入可达窗口一半），主模型昂贵时路由到
    # 同端点的廉价模型收益明显。除 model 外的配置（端点、密钥、采样）原样继承。
    summary_model: str = ""

    # ── 模型配置 v2：以下字段全部可选，旧配置逐字不改也照常工作 ──
    # 目录预设 key（YAML 里写 `use: deepseek`）；空串表示"完全自定义"，不查目录。
    provider: str = ""
    # 已解析的能力集合（显式 > 目录预设 > 协议默认），见 provider_catalog。
    capabilities: frozenset[str] = field(default_factory=frozenset)
    temperature: float | None = None            # 采样温度；None 用模型接口默认
    top_p: float | None = None                  # 核采样；None 用模型接口默认
    timeout: float | None = None                # 单次请求超时（秒）；None 用 SDK 默认
    max_retries: int | None = None              # SDK 层重试次数；None 用 SDK 默认
    headers: dict[str, str] = field(default_factory=dict)   # 附加请求头（支持 ${ENV}）
    params: dict[str, Any] = field(default_factory=dict)    # 附加请求体参数，原样透传
    # 能力是否由用户显式声明：显式声明在换模型时保持不动，推断出来的则按新模型重算。
    capabilities_explicit: bool = False
    # Optional UI grouping; each model still has an independent runtime config.
    connection_id: str = ""
    display_name: str = ""
    # 单个模型的显示名（模型目录里「模型 ID + 显示名称」的第二栏）。
    # 空串表示按模型 ID 推断（见 provider_catalog.model_title），用户改过才落盘。
    model_label: str = ""
    # Explicit opt-in for endpoints supporting constrained function arguments.
    strict_tools: bool = False
    # Opt-in for Chat Completions endpoints supporting content cache breakpoints.
    prompt_cache: Literal['auto', 'ephemeral'] = 'auto'
    # 地址原样使用：不做 /chat/completions 归一化。
    # 给"自建了非 OpenAI 路径"的端点用（例如自己在网关里挂了 /messages）。
    # 归一化本身在保存表单时做，这个标记的唯一作用是**别动我填的地址**。
    use_custom_protocol: bool = False
    # 用户显式声明的推理档位（low / high / max）；空元组表示按模型自动识别。
    # 自建网关上的私有型号名（`acme-think-v2`）无法从名字推断，这是唯一的声明口。
    reasoning_efforts: tuple[str, ...] = ()
    # 未识别型号的推理方言兜底：""（自动识别）/ "effort" / "budget"。
    reasoning_dialect: Literal["", "effort", "budget"] = ""
    # 可选的 UI 档位 → API 实际值映射（如 {"max": "xhigh"} 或 {"max": "max"}）。
    reasoning_effort_map: dict[str, str] = field(default_factory=dict)
    # Legacy metadata, retained only to migrate the previous image default.
    # All configured models now belong to one catalogue, with no usage opt-in.
    purpose: Literal["chat", "image"] = "chat"
    # Runtime-only provenance (never written back to config.yaml).
    origin: Literal["", "user", "project", "magpie"] = ""
    untrusted: bool = False

    def supports(self, capability: str) -> bool:
        """该 provider 是否声明了某项能力（vision / tool_use / thinking …）。"""
        return capability in self.capabilities

    def for_model(self, model: str) -> "ProviderConfig":
        """换模型：重算"模型元数据"类派生字段，其余原样保留。

        UI 换模型、子 Agent 角色 pin 模型都会走到这里。能力是**模型元数据**，
        换了模型就该按新模型重新解析——否则换成不支持视觉的模型后，
        上层还以为能收图。反过来，用户显式声明过能力就是"以我为准"，
        换模型也不该被覆盖。

        `context_window` 不在这里重算：它可能是用户按中转站限制手填的 provider 级配置，
        而 provider 构造时 `resolve_context_window` 已经会在它是 None 时按新模型推断。
        """
        if self.capabilities_explicit:
            return replace(self, model=model)
        return replace(
            self,
            model=model,
            capabilities=resolve_capabilities(self.protocol, provider=self.provider, model=model),
        )

    def for_subagent_model(self, model: str) -> "ProviderConfig | None":
        """解析子 Agent 的模型档位或显式模型名；非 Anthropic 端点不把 Claude 档位名直传给接口。

        子 Agent 角色定义允许写 `haiku` / `sonnet` / `opus` 档位别名：
        - Anthropic 协议映射到目录里的正式型号，避免发裸别名触发 404；
        - OpenAI / 国产兼容端点（百炼、DeepSeek、智谱等）直接返回 None，让调用方回退
          沿用父 provider（inherit），而不是把 `model="haiku"` 发出去炸 404。
        """
        wanted = str(model or "").strip()
        if not wanted or wanted == "inherit":
            return None
        tier_map = {
            "haiku": "claude-haiku-4-5",
            "sonnet": "claude-sonnet-4-5",
            "opus": "claude-opus-4-1",
        }
        lowered = wanted.lower()
        if lowered in tier_map:
            if self.protocol == "anthropic" or self.provider == "anthropic":
                return self.for_model(tier_map[lowered])
            return None
        return self.for_model(wanted)

    def for_background_model(self, model: str) -> "ProviderConfig":
        """Use the selected model's budget without exceeding a connection cap."""
        from .llm.validator import resolve_context_window
        switched = self.for_model(model)
        if model == self.model:
            return switched
        window = resolve_context_window(None, model, self.protocol)
        if self.context_window:
            window = min(window, self.context_window)
        return replace(switched, context_window=window)


@dataclass
class Config:
    providers: list[ProviderConfig] = field(default_factory=list)
    # 子 Agent 的后台能力开关（YAML: enableSubAgentBackground）。None 视为开启：
    # 关闭后 run_in_background / 超时切后台 / Fork 全部失效，子 Agent 强制前台。
    enable_subagent_background: bool | None = None
    coordinator_mode: bool = False
    # Compatibility view of the unified catalogue for image consumers.
    image_providers: list[ProviderConfig] = field(default_factory=list)
    # 非阻断的配置诊断警告（如缺少 base_url、疑似过短密钥、明文密钥、旧 name: 自动匹配），
    # 桌面端模型设置页与诊断工具可直接消费，不再只打进用户看不见的 stderr。
    warnings: tuple[str, ...] = ()

    @property
    def all_providers(self) -> list[ProviderConfig]:
        # 重名条目（例如两段 `use: dashscope` 未手写 name，或同端点不同密钥）不能互相覆盖吞掉。
        seen: set[tuple[str, str, str, str, str]] = set()
        merged: list[ProviderConfig] = []
        for cfg in (*self.providers, *self.image_providers):
            key = (cfg.name, cfg.model, cfg.base_url or "", cfg.protocol, cfg.api_key)
            if key not in seen:
                seen.add(key)
                merged.append(cfg)
        return merged

    def effective_enable_subagent_background(self) -> bool:
        return True if self.enable_subagent_background is None else self.enable_subagent_background


DEFAULT_MCP_CALL_TIMEOUT = 120.0


def _mcp_call_timeout(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 3600:
        raise ValueError("call_timeout 必须是大于 0 且不超过 3600 的秒数")
    return float(value)


@dataclass(frozen=True)
class MCPServerConfig:
    """A validated external MCP server definition.

    ``enabled`` 是唯一的"用户开关"：停用的条目仍然留在配置里（名字被占用，
    重名添加会被拒绝），但不会进入任何连接路径。它**不参与信任指纹**——
    关掉再打开不该让用户重新确认一次来源。
    """

    name: str
    type: Literal["stdio", "http"]
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    disabled_tools: tuple[str, ...] = ()
    call_timeout: float = DEFAULT_MCP_CALL_TIMEOUT
    plugin_approval: PluginApproval | None = field(default=None, repr=False)


_PROTOCOLS = ("anthropic", "openai", "openai-compat")
# 匹配 "${VAR_NAME}" 整体：变量名必须以下划线或字母开头。定义在 `child_env`，
# 因为子进程环境过滤要按同一套语法判断"哪些变量是配置里指名要的"。
_ENV_VAR_PATTERN = ENV_REF_PATTERN


def _key_reference(value: str) -> re.Match[str] | None:
    return _ENV_VAR_PATTERN.fullmatch(value) or re.fullmatch(r"\$([A-Za-z_][A-Za-z0-9_]*)", value)


_WARNED_PLAINTEXT_KEYS: set[tuple[int, str]] = set()
_PLAINTEXT_WARN_LOCK = threading.Lock()


def _expand_api_key(
    value: object,
    index: int,
    *,
    warn_plaintext: bool = True,
    warnings_out: list[str] | None = None,
) -> str:
    """解析 api_key 中的 ${ENV_VAR}，并拒绝未解析的变量。

    三个细节：
    - fullmatch：整串必须恰好是一个 ${VAR}，防止 "sk-abc${X}" 这类混写漏检；
    - 解析不到就报错而不是静默用空 key——401 报错比"莫名其妙没权限"好查得多；
    - 兼容完整的 $VAR 引用，明文中的美元符号保留原样。

    ``warn_plaintext=False`` 给不校验 key 的本地/自托管端点用：那里填的是
    ``"local"`` 占位串，不是密钥，按明文密钥告警只会每启动一次吓人一次。
    """
    raw = str(value).strip()
    match = _key_reference(raw)
    if match:
        env_name = match.group(1)
        resolved = os.environ.get(env_name, "").strip()
        if not resolved:
            raise ConfigError(
                f"providers[{index}].api_key 引用的环境变量 {env_name} 未设置"
            )
        # 登记为已知密钥：此后任何工具输出里出现这把 key 都会被掩码，
        # 不再依赖"读不到配置文件"这一道门。
        register_secret(resolved)
        return resolved
    if warn_plaintext:
        # 明文 key 落盘即风险：配置文件会被备份/同步，同机其他账户也可能可读。
        # 保持兼容（不报错），但明确提示迁移到环境变量引用（同一进程内去重刷屏）。
        msg = (
            f"providers[{index}].api_key 是明文密钥，"
            "建议改为 \"${ENV_VAR}\" 引用环境变量，避免密钥随配置文件泄露"
        )
        dedup_key = (index, hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12])
        should_print = False
        with _PLAINTEXT_WARN_LOCK:
            if dedup_key not in _WARNED_PLAINTEXT_KEYS:
                _WARNED_PLAINTEXT_KEYS.add(dedup_key)
                should_print = True
        if should_print:
            print(f"[config] warning: {msg}", file=sys.stderr)
        if warnings_out is not None:
            warnings_out.append(msg)
    # 明文 key 也登记：它本来就写在项目内的 config.yaml 里，只要有一次读取
    # 或一次 `run printenv` 就会外泄，登记后至少输出侧是干净的。
    register_secret(raw)
    return raw


def _expand_env_refs(value: str, where: str) -> str:
    """把字符串里所有 ``${VAR}`` 替换成环境变量值；未设置的变量报错。

    与 api_key 的 fullmatch 策略不同：headers 里常见 "Bearer ${TOKEN}" 这种混写，
    所以要全局替换而不是整串匹配。报错也点名位置（providers[0].headers.Authorization）。
    """
    # 只登记认证类头的值。把每个 ${VAR} 都登记成密钥，会让 "application/json"
    # 这类普通值把输出里同名的正常文本一起涂掉。
    sensitive = any(word in where.lower() for word in
                    ("authorization", "api-key", "apikey", "token", "secret", "key"))

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        resolved = os.environ.get(name, "").strip()
        if not resolved:
            raise ConfigError(f"{where} 引用的环境变量 {name} 未设置")
        if sensitive:
            register_secret(resolved)
        return resolved

    return _ENV_VAR_PATTERN.sub(replace, value)


def _optional_number(
    item: dict[str, Any], key: str, index: int, *, low: float, high: float, low_exclusive: bool = False
) -> float | None:
    """解析可选浮点字段并做区间校验；未写返回 None（表示"用模型接口默认"）。

    ``low_exclusive=True`` 用于 timeout 这类"必须大于 0"的字段：0 秒超时没有意义，
    但写成 ``low=0`` 的闭区间会把它放过去。
    """
    raw = item.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ConfigError(f"providers[{index}].{key} 必须是数字")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"providers[{index}].{key} 必须是数字") from exc
    in_range = (low < value <= high) if low_exclusive else (low <= value <= high)
    if not in_range:
        bound = f"({low}, {high}]" if low_exclusive else f"{low} ~ {high}"
        raise ConfigError(f"providers[{index}].{key} 必须在 {bound} 之间，当前为 {value}")
    return value


def _optional_int(item: dict[str, Any], key: str, index: int, *, minimum: int) -> int | None:
    """解析可选整数字段；bool 与浮点一律拒绝（1.5 次重试没有意义）。"""
    raw = item.get(key)
    if raw is None:
        return None
    if isinstance(raw, (bool, float)):
        raise ConfigError(f"providers[{index}].{key} 必须是整数")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"providers[{index}].{key} 必须是整数") from exc
    if value < minimum:
        raise ConfigError(f"providers[{index}].{key} 不能小于 {minimum}")
    return value


_AUTH_SCHEME_PREFIX = re.compile(r"^(?:bearer|basic|token)\s+", re.I)


def _register_credential_value(key: str, value: str) -> None:
    """Register literal or expanded credential values (stripping auth scheme prefixes)."""
    if not (is_credential(key) or _SECRET_HEADER.search(key)):
        return
    stripped = _AUTH_SCHEME_PREFIX.sub("", value.strip(), count=1).strip()
    register_secret(stripped)
    register_secret(value)


def _string_map(item: dict[str, Any], key: str, index: int) -> dict[str, str]:
    """解析字符串键值对字段（headers），值支持 ${ENV} 引用。"""
    raw = item.get(key)
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
    ):
        raise ConfigError(f"providers[{index}].{key} 必须是字符串键值对")
    expanded: dict[str, str] = {}
    for k, v in raw.items():
        resolved = _expand_env_refs(v, f"providers[{index}].{key}.{k}")
        _register_credential_value(k, resolved)
        expanded[k] = resolved
    return expanded


def _reasoning_efforts(raw: object, index: int) -> tuple[str, ...]:
    """解析用户声明的推理档位；空列表/未写都表示"按模型自动识别"。

    只收 `REASONING_LEVELS` 里的名字：写个 `medium` 上去，请求侧根本不知道
    该把它翻成哪个 API 值，静默忽略只会让人以为声明生效了。
    """
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ConfigError(f"providers[{index}].reasoning_efforts 必须是档位名列表")
    levels: list[str] = []
    for value in raw:
        name = str(value).strip().lower()
        if name not in REASONING_LEVELS:
            raise ConfigError(
                f"providers[{index}].reasoning_efforts 含未知档位 {value!r}；"
                f"可用：{', '.join(REASONING_LEVELS)}"
            )
        if name not in levels:
            levels.append(name)
    return tuple(level for level in REASONING_LEVELS if level in levels)


def _reasoning_dialect(raw: object, index: int, protocol: str) -> Literal["", "effort", "budget"]:
    """解析推理方言兜底（"" / "effort" / "budget"）；"auto" 归一为空串。"""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ConfigError(f"providers[{index}].reasoning_dialect 必须是字符串（auto / effort / budget）")
    name = raw.strip().lower()
    if name in ("", "auto"):
        return ""
    if name == "effort":
        return "effort"
    if name == "budget":
        if protocol != "openai-compat":
            raise ConfigError(f"providers[{index}].reasoning_dialect=budget 仅适用于 openai-compat")
        return "budget"
    raise ConfigError(
        f"providers[{index}].reasoning_dialect 含未知方言 {raw!r}；可用：auto, effort, budget"
    )


def _reasoning_effort_map(raw: object, index: int) -> dict[str, str]:
    """解析 UI 档位到 API effort 值的显式映射（如 {max: xhigh}）。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"providers[{index}].reasoning_effort_map 必须是键值映射")
    mapped: dict[str, str] = {}
    for raw_level, raw_api in raw.items():
        level = str(raw_level).strip().lower()
        if level not in REASONING_LEVELS:
            raise ConfigError(
                f"providers[{index}].reasoning_effort_map 含未知档位 {raw_level!r}；"
                f"可用：{', '.join(REASONING_LEVELS)}"
            )
        if not isinstance(raw_api, str) or not raw_api.strip():
            raise ConfigError(f"providers[{index}].reasoning_effort_map.{raw_level} 必须是非空字符串")
        mapped[level] = raw_api.strip().lower()
    return mapped


def _params_map(item: dict[str, Any], index: int) -> dict[str, Any]:
    """附加请求体参数：不做 ${ENV} 展开（它们是模型参数，不是密钥），原样透传。"""
    raw = item.get("params")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"providers[{index}].params 必须是键值映射")
    return dict(raw)


def _atomic_write_text(path: Path, text: str) -> None:
    """配置落盘：原子写原语 + 凭据文件的权限收紧。

    POSIX 下临时文件以 0600 创建（原语的 mode 参数在替换前施加）；
    Windows 上 `chmod` 是空操作，可见性完全由继承的 ACL 决定——
    漫游配置或宽松父目录会让其他账户读到明文凭据，所以落盘后用
    `icacls` 显式裁掉继承、只授当前账户（失败仅告警：能写入配置
    比权限完美更重要，2026-11-17 审计 P0-1）。
    """
    from .mutations import atomic_write

    atomic_write(path, text, mode=0o600)


def _restrict_windows_acl(path: Path) -> None:
    from .mutations import restrict_windows_acl

    restrict_windows_acl(path)


def upsert_mcp_server(root: str | Path, name: str, definition: dict[str, Any], *,
                      user_config: str | Path | None = None, layer: str = "project") -> None:
    """把一个 MCP server 写入某一层配置（保留文件其余内容），原子写。

    默认写项目级 ``.codepulse.yaml``（/mcp add 的历史语义）；``layer="user"``
    写用户级 config.yaml，供连接器面板编辑跨项目的条目——不改层写的话，编辑一个
    用户级条目会在项目层落一份同名副本，把原条目永久遮蔽掉。

    写入前做与 load_mcp_servers 一致的基础校验，避免把明显非法的定义落盘。
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name) or "__" in name:
        raise ValueError("服务器名只能包含字母、数字、下划线或短横线（1~100 位），且不能包含双下划线 '__'")
    kind = str(definition.get("type", ""))
    if kind not in {"stdio", "http"}:
        raise ValueError("type 必须是 stdio 或 http")
    if kind == "stdio" and not str(definition.get("command", "")).strip():
        raise ValueError("stdio 类型必须提供 command")
    if kind == "http" and not valid_mcp_url(str(definition.get("url", ""))):
        raise ValueError("http 类型的 url 必须是不含账号密码的 http(s) 地址")
    if "call_timeout" in definition:
        _mcp_call_timeout(definition["call_timeout"])
    if not isinstance(definition.get("enabled", True), bool):
        raise ValueError("enabled 必须是 true 或 false")
    if layer == "project":
        path = Path(root) / ".codepulse.yaml"
    elif layer == "user":
        path = user_config_path(user_config)
    else:
        raise ValueError("layer 必须是 project 或 user")
    # 缺省即启用：不把 `enabled: true` 写进配置，YAML 里只留真正需要表达的键。
    definition = dict(definition)
    if definition.get("enabled", True):
        definition.pop("enabled", None)
    from .mutations import file_lock
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        data: dict[str, Any] = {}
        if path.exists():
            try:
                loaded = bounded_yaml.load(path)
            except (OSError, UnicodeError, yaml.YAMLError) as exc:
                raise ValueError(f"现有 {path.name} 无法解析，请先手动修复：{exc}") from exc
            if loaded is not None:
                if not isinstance(loaded, dict):
                    raise ValueError(f"现有 {path.name} 顶层必须是键值映射")
                data = loaded
        servers = data.setdefault("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ValueError("现有 mcp_servers 段必须是键值映射")
        existing_entry = servers.get(name)
        if isinstance(existing_entry, dict) and "call_timeout" in existing_entry:
            definition.setdefault("call_timeout", existing_entry["call_timeout"])
        if (
            isinstance(existing_entry, dict)
            and "disabled_tools" not in definition
            and isinstance(existing_entry.get("disabled_tools"), list)
            and existing_entry["disabled_tools"]
        ):
            definition["disabled_tools"] = list(existing_entry["disabled_tools"])
        servers[name] = definition
        # 2026-11-17 审计 P0-1：根级 .codepulse.yaml 可能被 git 跟踪，/mcp add 的
        # 明文 env/headers 一写进去 `git add .` 就推到远端。写前先把它加进本地排除，
        # 再做与 save_providers 同款的明文凭据守卫（被跟踪的文件直接拒绝明文）。
        _guard_secret_write(path, data, pattern=path.name)
        data = config_secrets.protect_config(path, data, providers=False)
        _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def remove_mcp_server(root: str | Path, name: str, *, user_config: str | Path | None = None,
                      layer: str = "project") -> bool:
    """从指定层的 MCP 配置移除一个 server；返回是否真的移除了。

    layer="project"（默认）写项目级 ``<root>/.codepulse.yaml``，保持与
    /mcp remove 一致的历史语义；layer="user" 写用户级 config.yaml，
    供设置页移除全局服务器。两层同名时项目级覆盖用户级，设置页按
    各自条目的来源决定调用哪一层。
    """
    if layer == "project":
        path = Path(root) / ".codepulse.yaml"
    elif layer == "user":
        path = user_config_path(user_config)
    else:
        raise ValueError("layer 必须是 project 或 user")
    if not path.exists():
        return False
    from .mutations import file_lock
    with file_lock(path):
        if not path.exists():
            return False
        try:
            data = bounded_yaml.load(path)
        except (OSError, UnicodeError, yaml.YAMLError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("mcp_servers"), dict):
            return False
        if name not in data["mcp_servers"]:
            return False
        del data["mcp_servers"][name]
        _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return True


def set_mcp_server_enabled(root: str | Path, name: str, enabled: bool, *,
                           user_config: str | Path | None = None,
                           layer: str = "project",
                           expected_file: bytes | None = None) -> bool:
    """把某层里的一个 MCP server 标记为启用/停用；返回是否真的改到了。

    只动 ``mcp_servers[name].enabled`` 一个键：command/args/env/headers 原样保留
    ——停用是"先别连"，不是"删掉重填"。启用时把这个键**摘掉**（缺省即启用），
    配置里就不会留一地的 ``enabled: true``。

    与 ``remove_mcp_server`` 同一种失败口径：文件读不出来、层级写错、名字不存在
    都返回 False，由调用方提示"配置文件可能已被外部改动"，不抛异常给界面层。
    """
    if layer == "project":
        path = Path(root) / ".codepulse.yaml"
    elif layer == "user":
        path = user_config_path(user_config)
    else:
        raise ValueError("layer 必须是 project 或 user")
    if not path.exists():
        return False
    from .mutations import file_lock
    with file_lock(path):
        if not path.exists():
            return False
        try:
            raw = path.read_bytes()
            if expected_file is not None and expected_file != raw:
                return False
            data = bounded_yaml.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("mcp_servers"), dict):
            return False
        definition = data["mcp_servers"].get(name)
        if not isinstance(definition, dict):
            return False
        if enabled:
            if "enabled" not in definition:
                return True   # 本来就是启用状态，不必重写文件
            definition.pop("enabled")
        else:
            if definition.get("enabled") is False:
                return True
            definition["enabled"] = False
        _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return True


def set_mcp_tool_enabled(root: str | Path, name: str, tool_name: str, enabled: bool, *,
                         user_config: str | Path | None = None,
                         layer: str = "project") -> bool:
    """Persist per-tool enable/disable state for one MCP server via ``disabled_tools``."""
    clean_tool = str(tool_name or "").strip()
    if not clean_tool:
        raise ValueError("工具名称不能为空")
    if layer == "project":
        path = Path(root) / ".codepulse.yaml"
    elif layer == "user":
        path = user_config_path(user_config)
    else:
        raise ValueError("layer 必须是 project 或 user")
    if not path.exists():
        return False
    from .mutations import file_lock
    with file_lock(path):
        if not path.exists():
            return False
        try:
            data = bounded_yaml.load(path)
        except (OSError, UnicodeError, yaml.YAMLError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("mcp_servers"), dict):
            return False
        definition = data["mcp_servers"].get(name)
        if not isinstance(definition, dict):
            return False
        raw_disabled = definition.get("disabled_tools")
        disabled = {
            str(item).strip()
            for item in (raw_disabled if isinstance(raw_disabled, list) else ())
            if str(item).strip()
        }
        before = set(disabled)
        if enabled:
            disabled.discard(clean_tool)
        else:
            disabled.add(clean_tool)
        if disabled == before:
            return True
        if disabled:
            definition["disabled_tools"] = sorted(disabled)
        else:
            definition.pop("disabled_tools", None)
        _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return True


def set_mcp_disabled_tools(root: str | Path, name: str, disabled_tools: list[str] | tuple[str, ...] | set[str], *,
                           user_config: str | Path | None = None,
                           layer: str = "project") -> bool:
    """Replace the ``disabled_tools`` list for one MCP server atomically."""
    if layer == "project":
        path = Path(root) / ".codepulse.yaml"
    elif layer == "user":
        path = user_config_path(user_config)
    else:
        raise ValueError("layer 必须是 project 或 user")
    if not path.exists():
        return False
    cleaned = sorted({str(item).strip() for item in (disabled_tools or ()) if str(item).strip()})
    from .mutations import file_lock
    with file_lock(path):
        if not path.exists():
            return False
        try:
            data = bounded_yaml.load(path)
        except (OSError, UnicodeError, yaml.YAMLError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("mcp_servers"), dict):
            return False
        definition = data["mcp_servers"].get(name)
        if not isinstance(definition, dict):
            return False
        if cleaned:
            definition["disabled_tools"] = cleaned
        else:
            definition.pop("disabled_tools", None)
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
    return Path(user_config).expanduser() if user_config else userdirs.path("config.yaml")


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


def merge_provider_configs(
    user_providers: list[ProviderConfig],
    project_providers: list[ProviderConfig],
) -> list[ProviderConfig]:
    """Merge user-level and project-level provider lists.

    User-level entries remain visible in every workspace so personal keys never
    vanish when opening a repository with its own ``.codepulse/config.yaml``.
    A project entry overrides any user entry sharing the same ``name`` or
    connection group (``connection_id or name``), matching how the settings UI
    groups multi-model connections so one connection never splits across layers.
    """
    project_names = {p.name for p in project_providers if p.name}
    project_groups = {
        (p.connection_id or p.name)
        for p in project_providers
        if (p.connection_id or p.name)
    }
    merged = [
        p for p in user_providers
        if p.name not in project_names and (p.connection_id or p.name) not in project_groups
    ]
    merged.extend(project_providers)
    return merged


def _tag_config_origin(
    cfg: Config,
    origin: Literal["", "user", "project", "magpie"],
    *,
    untrusted_indices: set[int] | frozenset[int] = frozenset(),
) -> Config:
    providers = [
        replace(p, origin=origin, untrusted=(idx in untrusted_indices))
        for idx, p in enumerate(cfg.providers)
    ]
    untrusted_names = {p.name for p in providers if p.untrusted and p.name}
    images = [
        replace(p, origin=origin, untrusted=(p.name in untrusted_names))
        for p in cfg.image_providers
    ]
    return replace(cfg, providers=providers, image_providers=images)


def merge_configs(
    user_cfg: Config | None,
    project_cfg: Config | None,
    *,
    include_magpie: bool = True,
) -> Config:
    """Combine user and project ``Config`` layers and optionally overlay Magpie."""
    if user_cfg is None and project_cfg is None:
        raise ConfigError("没有可合并的模型配置")
    if user_cfg is None:
        assert project_cfg is not None
        merged = project_cfg
    elif project_cfg is None:
        merged = user_cfg
    else:
        seen_warnings: set[str] = set()
        warnings: list[str] = []
        for w in (*user_cfg.warnings, *project_cfg.warnings):
            if w not in seen_warnings:
                seen_warnings.add(w)
                warnings.append(w)
        merged = Config(
            providers=merge_provider_configs(user_cfg.providers, project_cfg.providers),
            image_providers=merge_provider_configs(user_cfg.image_providers, project_cfg.image_providers),
            enable_subagent_background=(
                project_cfg.enable_subagent_background
                if project_cfg.enable_subagent_background is not None
                else user_cfg.enable_subagent_background
            ),
            coordinator_mode=bool(project_cfg.coordinator_mode or user_cfg.coordinator_mode),
            warnings=tuple(warnings),
        )
    if include_magpie:
        merged = _apply_magpie_overlay(merged)
    return merged


def _untrusted_provider_indices(dropped_fields: list[str]) -> set[int]:
    indices: set[int] = set()
    for field_name in dropped_fields:
        if field_name.startswith("providers["):
            rest = field_name[len("providers["):]
            idx_str, sep, _ = rest.partition("]")
            if sep and idx_str.isdigit():
                indices.add(int(idx_str))
    return indices


def _load_optional_layer(
    path: Path,
    *,
    origin: Literal["user", "project"],
    project_root: str | Path | None = None,
    trust_path: str | Path | None = None,
    allow_empty_providers: bool = False,
) -> Config | None:
    if not path.is_file():
        return None
    data = _read_config_mapping(path)
    dropped: list[str] = []
    if project_root is not None:
        data = apply_config_trust(
            data, path=path, project_root=project_root, trust_path=trust_path, dropped=dropped,
        )
    if allow_empty_providers:
        if data is None or (isinstance(data, dict) and not data.get("providers")):
            return None
    untrusted_indices: set[int] | frozenset[int] = (
        _untrusted_provider_indices(dropped) if project_root is not None else frozenset()
    )
    cfg = _config_from_mapping(data, untrusted_indices=untrusted_indices, config_path=path)
    return _tag_config_origin(cfg, origin, untrusted_indices=untrusted_indices)


def load_merged(
    root: str | Path,
    *,
    user_config: str | Path | None = None,
    trust_path: str | Path | None = None,
    include_project: bool = True,
    include_magpie: bool = True,
) -> Config:
    """Load merged ``user + project + magpie`` model configuration.

    User-level ``~/.codepulse/config.yaml`` is always loaded when present so
    personal providers stay visible in every workspace. Project-level
    ``<project>/.codepulse/config.yaml`` is merged on top (overriding matching
    provider names) and gated by ``config_trust``. Magpie overlay is appended
    once at the end with ``origin="magpie"``.
    """
    user_file = user_config_path(user_config)
    proj_file = project_config_path(root) if include_project else None
    if proj_file is not None and _same_path(proj_file, user_file):
        proj_file = None

    user_cfg: Config | None = None
    proj_cfg: Config | None = None
    if user_file.is_file():
        user_cfg = _load_optional_layer(
            user_file,
            origin="user",
            allow_empty_providers=(proj_file is not None and proj_file.is_file()),
        )
    if proj_file is not None and proj_file.is_file():
        proj_cfg = _load_optional_layer(
            proj_file,
            origin="project",
            project_root=root,
            trust_path=trust_path,
            allow_empty_providers=(user_cfg is not None),
        )

    if user_cfg is None and proj_cfg is None:
        if include_project:
            raise ConfigError(
                f"配置文件不存在：既没有 {project_config_path(root)}，"
                f"也没有用户级默认 {user_file}\n"
                "请参考 .codepulse/config.yaml.example 创建其中之一"
            )
        raise ConfigError(
            f"配置文件不存在：{user_file}\n"
            "请参考 .codepulse/config.yaml.example 创建"
        )
    return merge_configs(user_cfg, proj_cfg, include_magpie=include_magpie)


def load_effective(root: str | Path, *, user_config: str | Path | None = None,
                   trust_path: str | Path | None = None) -> Config:
    """加载项目生效配置：合并用户级全局默认与项目级覆盖，再叠加 Magpie。

    错误信息同时点出两个候选路径，避免"明明有全局默认却提示缺项目配置"这类误报。
    项目级配置随仓库分发，其 ``base_url`` / ``headers`` 只有在用户目录的信任库
    确认过之后才会生效；用户级全局配置是用户自己维护的，保持可信。
    """
    return load_merged(
        root,
        user_config=user_config,
        trust_path=trust_path,
        include_project=True,
        include_magpie=True,
    )


def effective_config_path(root: str | Path, *, user_config: str | Path | None = None) -> Path:
    """桌面端保存模型配置时该落到哪个文件。

    口径是"你改的就是你看到的那个"：加载时生效的是哪个文件，就写回哪个文件
    （项目自带配置 → 项目文件；只有全局默认 → 全局文件）；两者都没有时新建
    项目级 ``.codepulse/config.yaml``。界面会把完整路径显示出来，不让人猜。
    """
    return resolve_config_path(root, user_config=user_config) or project_config_path(root)


def provider_mapping(cfg: ProviderConfig) -> dict[str, Any]:
    """:class:`ProviderConfig` → 可写回 YAML 的映射。

    三个取舍，目标都是让写出来的配置**和手写的一样干净**：
    - 没配过的字段不落盘，否则每个 provider 都会被灌满
      未设置的 thinking / 推导出来的 max_output_tokens 这类噪音；
    - 用 ``use:`` 引入的 provider，协议 / 端点 / 名字若与目录预设一致就不重复写，
      保持"两行接入"的样子；改过（例如指向中转站）才显式落盘；
    - ``context_window`` / ``max_output_tokens`` 与目录预设推断出的值相同时也不写——
      那是推导出来的，不是用户钉死的，写进去反而会把预设锁死。
    """
    preset = resolve_provider(cfg.provider) if cfg.provider else None
    model_preset = resolve_model(cfg.provider, cfg.model) if cfg.provider else None
    data: dict[str, Any] = {}
    if preset is not None:
        data["use"] = cfg.provider
    if preset is None or cfg.name != preset.key:
        data["name"] = cfg.name
    if preset is None or preset.protocol != cfg.protocol:
        data["protocol"] = cfg.protocol
    if cfg.base_url and (preset is None or preset.base_url != cfg.base_url):
        data["base_url"] = cfg.base_url
    data["api_key"] = cfg.api_key
    data["model"] = cfg.model
    # Keep old metadata on existing entries for inherited defaults. It no longer
    # restricts routing; newly added models never need a purpose field.
    if cfg.purpose != "chat":
        data["purpose"] = cfg.purpose
    if cfg.connection_id:
        data["connection_id"] = cfg.connection_id
    if cfg.display_name:
        data["display_name"] = cfg.display_name
    if cfg.model_label:
        data["model_label"] = cfg.model_label
    if cfg.summary_model:
        data["summary_model"] = cfg.summary_model
    if cfg.thinking is not None:
        data["thinking"] = cfg.thinking
    derived_output = model_preset.max_output_tokens if model_preset is not None else None
    if cfg.max_output_tokens is not None and cfg.max_output_tokens != derived_output:
        data["max_output_tokens"] = cfg.max_output_tokens
    derived_window = model_preset.context_window if model_preset is not None else None
    if cfg.context_window is not None and cfg.context_window != derived_window:
        data["context_window"] = cfg.context_window
    if cfg.capabilities_explicit:
        data["capabilities"] = sorted(cfg.capabilities)
    if cfg.temperature is not None:
        data["temperature"] = cfg.temperature
    if cfg.top_p is not None:
        data["top_p"] = cfg.top_p
    if cfg.timeout is not None:
        data["timeout"] = cfg.timeout
    if cfg.max_retries is not None:
        data["max_retries"] = cfg.max_retries
    if cfg.headers:
        data["headers"] = dict(cfg.headers)
    if cfg.params:
        data["params"] = dict(cfg.params)
    if cfg.strict_tools:
        data["strict_tools"] = True
    if cfg.prompt_cache != 'auto':
        data['prompt_cache'] = cfg.prompt_cache
    if cfg.use_custom_protocol:
        data["use_custom_protocol"] = True
    if cfg.reasoning_efforts:
        data["reasoning_efforts"] = list(cfg.reasoning_efforts)
    if cfg.reasoning_dialect:
        data["reasoning_dialect"] = cfg.reasoning_dialect
    if cfg.reasoning_effort_map:
        data["reasoning_effort_map"] = dict(cfg.reasoning_effort_map)
    return data


@contextmanager
def provider_write_guard(versions: dict[Path, str | None]) -> Iterator[None]:
    """Check all affected files before the first write, in a consistent lock order."""
    from .mutations import file_lock

    with ExitStack() as stack:
        for path in sorted(versions, key=lambda p: os.path.normcase(str(p.resolve()))):
            stack.enter_context(file_lock(path))
            if config_version(path) != versions[path]:
                raise ConfigChangedError("模型配置已被其他窗口或程序修改，请重新打开设置后再保存。")
        yield


def _retain_hidden_providers(
    existing: list[dict[str, Any]], visible: list[ProviderConfig], edited: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Only rows originally shown in the editor can be removed by that editor."""
    visible_names = {cfg.name for cfg in visible}
    result = list(edited)

    def name_of(row: dict[str, Any]) -> str:
        name = str(row.get("name") or "")
        if name.strip():
            return name
        preset = resolve_provider(str(row.get("use") or ""))
        return preset.key if preset else ""

    new_names = {name_of(row) for row in edited}
    for index, original in enumerate(existing):
        if not isinstance(original, dict):
            raise ConfigError(f"providers[{index}] 应该是键值对")
        name = name_of(original)
        if name in visible_names:
            continue
        if name in new_names:
            raise ConfigError(f"模型名称 {name} 已被隐藏的配置占用，请换一个名称。")
        result.insert(index, original)
    return result


def save_providers(
    root: str | Path,
    providers: list[ProviderConfig],
    *,
    user_config: str | Path | None = None,
    expected_version: str | None | object = _UNSET_VERSION,
    config_path: str | Path | None = None,
    image_provider: str | None | object = _UNSET_VERSION,
    image_defaults: dict[str, Any] | None = None,
    trust_path: str | Path | None = None,
    trusted_sections: tuple[str, ...] = ("providers",),
    allow_empty: bool = False,
    original_providers: list[ProviderConfig] | None = None,
    inherited_image_names: tuple[str, ...] = (),
) -> Path:
    """把 provider 列表写回生效的 config.yaml，返回写入的路径。

    桌面端「模型」设置页保存时走这里。写入是**原子替换**（临时文件 + ``os.replace``），
    并且**只替换 providers 段**——MCP、feature 开关等其余顶层键原样保留，
    手工加的注释以外的结构不会被这次保存抹掉。

    ``config_path`` pins a catalogue borrowed by the desktop's default workspace;
    edits must go back to the file displayed in settings, not the launch folder.

    When editing a merged catalogue, pass the original visible rows for this
    file so project overrides cannot delete hidden user entries.

    ``allow_empty=True`` allows clearing the ``providers`` key from a secondary
    layer (e.g. removing the last project-level override when user-level
    providers still exist) without touching ``image_generation`` /
    ``video_generation`` / other sections.

    现有文件解析不了时直接报错而不是覆盖：宁可让用户先修好，也不能把一份
    写坏的文件换成另一份写坏的文件。
    """
    from .mutations import file_lock

    path = Path(config_path) if config_path is not None else effective_config_path(root, user_config=user_config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        return _save_providers_locked(
            path,
            providers,
            user_config=user_config,
            expected_version=expected_version,
            image_provider=image_provider,
            image_defaults=image_defaults,
            trust_path=trust_path,
            trusted_sections=trusted_sections,
            allow_empty=allow_empty,
            original_providers=original_providers,
            inherited_image_names=inherited_image_names,
        )


def _save_providers_locked(
    path: Path,
    providers: list[ProviderConfig],
    *,
    user_config: str | Path | None = None,
    expected_version: str | None | object = _UNSET_VERSION,
    image_provider: str | None | object = _UNSET_VERSION,
    image_defaults: dict[str, Any] | None = None,
    trust_path: str | Path | None = None,
    trusted_sections: tuple[str, ...] = ("providers",),
    allow_empty: bool = False,
    original_providers: list[ProviderConfig] | None = None,
    inherited_image_names: tuple[str, ...] = (),
) -> Path:
    if expected_version is not _UNSET_VERSION and config_version(path) != expected_version:
        raise ConfigChangedError("模型配置已被其他窗口或程序修改，请重新打开设置后再保存。")
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = bounded_yaml.load(path)
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise ConfigError(f"现有 {path.name} 无法解析，请先手动修复：{exc}") from exc
        if loaded is not None:
            if not isinstance(loaded, dict):
                raise ConfigError(f"{path.name} 顶层必须是键值映射")
            data = loaded
    before = {**data}
    pending_rows: set[int] = set()
    project_root = _config_project_root(path, user_config)
    if not providers and allow_empty:
        data.pop("providers", None)
    else:
        sources_by_name: dict[str, dict[str, Any]] = {}
        sources_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for item in (data.get('providers') or []):
            if isinstance(item, dict):
                item_name = str(item.get('name') or item.get('use') or '')
                item_model = str(item.get('model') or '')
                sources_by_name.setdefault(item_name, item)
                sources_by_key[(item_name, item_model)] = item
        rows = []
        for cfg in providers:
            source = sources_by_key.get((cfg.name, cfg.model)) or sources_by_name.get(cfg.name, {})
            if cfg.untrusted:
                # Keep the original connection on disk without authorizing it
                # when the user edits a label, model or a different connection.
                if project_root is None or not source or not cfg.model.strip() or cfg.protocol != "unconfigured":
                    raise ConfigError("请重新确认项目模型的连接设置后再保存。")
                row = {**source, "model": cfg.model}
                rows.append(row)
                pending_rows.add(id(row))
                continue
            row = provider_mapping(cfg)
            raw_key = source.get('api_key', '')
            preset = resolve_provider(source.get('use', ''))
            if not raw_key and preset and preset.api_key_env:
                raw_key = '${' + preset.api_key_env + '}'
            key_ref = _key_reference(raw_key.strip()) if isinstance(raw_key, str) else None
            if key_ref and os.environ.get(key_ref.group(1), "").strip() == cfg.api_key:
                row['api_key'] = raw_key
            for key, value in source.get('headers', {}).items() if isinstance(source.get('headers'), dict) else ():
                if isinstance(value, str) and _ENV_VAR_PATTERN.search(value):
                    try:
                        expanded = _expand_env_refs(value, f"headers.{key}")
                    except ConfigError:
                        continue
                    if expanded == cfg.headers.get(key):
                        row.setdefault('headers', {})[key] = value
            rows.append(row)
        data["providers"] = rows
    if original_providers is not None:
        retained = _retain_hidden_providers(
            before.get("providers") or [], original_providers, data.get("providers") or [],
        )
        if retained:
            data["providers"] = retained
            if project_root is not None:
                # Rows omitted from this editor must keep their prior trust state.
                trust = config_trust.load_trust(trust_path)
                if "providers" not in config_trust.trusted_sections(trust, project_root, before):
                    reviewed = config_trust.approved_provider_indices(trust, project_root, before)
                    pending_rows.update(id(row) for i, row in enumerate(before.get("providers") or [])
                                        if i not in reviewed)
    if image_provider is _UNSET_VERSION and original_providers is None:
        # Migrate the old role flag into a default-model reference, rather than
        # retaining a role that hides the model from one of the two callers.
        legacy_image = next((cfg.name for cfg in providers if cfg.purpose == "image"), None)
        previous = data.get("image_generation", {})
        if legacy_image and isinstance(previous, dict) and not ("provider" in previous or previous.get("model")):
            image_provider = legacy_image
    if image_provider is _UNSET_VERSION:
        pass
    else:
        if (image_provider is not None and image_provider not in inherited_image_names
                and image_provider not in {cfg.name for cfg in providers}):
            raise ConfigError("所选图片生成模型不存在，请重新选择。")
        # A reference replaces legacy connection fields only after an explicit
        # models edit. Keep rendering defaults, never retain a second API key.
        previous = data.get("image_generation", image_defaults or {})
        if not isinstance(previous, dict):
            raise ConfigError("image_generation 需要为键值映射。")
        data["image_generation"] = {key: value for key, value in previous.items()
                                    if key in {"size", "quality", "timeout", "backend", "comfyui"}}
        if image_defaults:
            data["image_generation"].update({key: value for key, value in image_defaults.items()
                                              if key in {"size", "quality", "timeout", "backend", "comfyui"}})
        data["image_generation"]["provider"] = image_provider
    # Validate the complete replacement before touching a working config file.
    pending = {i for i, row in enumerate(data.get("providers") or []) if id(row) in pending_rows}
    if not (allow_empty and not providers) and not _config_from_mapping(data, untrusted_indices=pending, config_path=path).providers:
        raise ConfigError("至少要保留一个模型。")
    _guard_secret_write(path, data)
    data = config_secrets.protect_config(path, data, skip=pending, servers=False)
    if project_root is not None:
        # 仅确认本次明确编辑的区域，保留但不授权其他媒体连接。
        # 先记录授权：信任库写入失败时不改变现有配置。
        try:
            config_trust.remember_sections(trust_path, project_root, before, data, trusted_sections,
                                           pending_providers=pending)
        except (OSError, ValueError) as exc:
            raise ConfigError(f"无法记录项目配置信任：{exc}") from exc
    _atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return path


_SECRET_HEADER = re.compile(r"(?:authorization|token|secret|api[-_]?key|credential|passw(?:or)?d)", re.I)


def _plaintext_secret_fields(data: dict[str, Any]) -> list[str]:
    """Names (not values) of plaintext credentials that would land on disk."""
    found: list[str] = []

    def plain(value: Any, *, api_key: bool = False, header: bool = False) -> bool:
        if not isinstance(value, str):
            return False
        text = value.strip()
        if not text or text.lower() in {"local", "none"} or config_secrets.sealed(text):
            return False
        if header:
            text = re.sub(r"^(?:bearer|basic) +", "", text, flags=re.I)
        return (_key_reference(text) if api_key else _ENV_VAR_PATTERN.fullmatch(text)) is None

    rows = data.get("providers")
    for index, item in enumerate(rows if isinstance(rows, list) else []):
        if not isinstance(item, dict):
            continue
        if plain(item.get("api_key"), api_key=True):
            found.append(f"providers[{index}].api_key")
        headers = item.get("headers")
        if isinstance(headers, dict):
            for name, value in headers.items():
                if _SECRET_HEADER.search(str(name)) and plain(value, header=True):
                    found.append(f"providers[{index}].headers.{name}")
        pending = [(item.get("params"), f"providers[{index}].params")]
        seen: set[int] = set()
        while pending:
            node, prefix = pending.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            if isinstance(node, list):
                pending.extend((v, f"{prefix}[{i}]") for i, v in enumerate(node))
            if isinstance(node, dict):
                for key, child in node.items():
                    if key == "extra_headers" and isinstance(child, dict):
                        for header, value in child.items():
                            if plain(value, header=True) and (_SECRET_HEADER.search(str(header)) or is_credential(str(header))):
                                found.append(f"{prefix}.extra_headers.{header}")
                    if isinstance(child, (dict, list)):
                        pending.append((child, f"{prefix}.{key}"))
    image = data.get("image_generation")
    if isinstance(image, dict):
        if plain(image.get("api_key")):
            found.append("image_generation.api_key")
        comfy = image.get("comfyui")
        if isinstance(comfy, dict) and plain(comfy.get("auth_password")):
            found.append("image_generation.comfyui.auth_password")
    video = data.get("video_generation")
    if isinstance(video, dict) and plain(video.get("auth_password")):
        found.append("video_generation.auth_password")
    # MCP 定义：env / headers 里的明文凭据同样会随仓库外带（2026-11-17 审计
    # P0-1）。键名凭 `is_credential` 判定；无凭据字样的值再用 secret_guard 的
    # 形态规则兜一层（sk-/AKIA/PEM 等认得出前缀的串不落到明文）。
    servers = data.get("mcp_servers")
    for server_name, item in (servers or {}).items() if isinstance(servers, dict) else ():
        if not isinstance(item, dict):
            continue
        for section in ("headers", "env"):
            values = item.get(section)
            if not isinstance(values, dict):
                continue
            for key, value in values.items():
                if not plain(value, header=section == "headers"):
                    continue
                if is_credential(str(key)) or _SECRET_HEADER.search(str(key)) \
                        or redact(str(value))[1] > 0:
                    found.append(f"mcp_servers.{server_name}.{section}.{key}")
    return found


def _guard_secret_write(path: Path, data: dict[str, Any], *, pattern: str = git_exclude.PATTERN) -> None:
    """Keep secrets out of tracked files and make new configs git-ignored."""
    try:
        repository = git_exclude.repo_root(path)
    except OSError:
        repository = None
    if repository is None:
        return
    secrets = _plaintext_secret_fields(data)
    tracked = git_exclude.is_tracked(repository, path)
    ignored = False if tracked else git_exclude.ensure_ignored(path, pattern=pattern, root=repository, tracked=False)
    if secrets and not ignored:
        where = "已被 Git 跟踪" if tracked else "无法被 Git 忽略"
        raise ConfigError(
            f"{path.name} {where}，拒绝写入明文密钥（{', '.join(secrets)}）。"
            "请改用 \"${ENV_VAR}\" 引用环境变量，或把该文件从版本库移除并加入忽略规则。"
        )


def _config_project_root(path: Path, user_config: str | Path | None) -> Path | None:
    if _same_path(path, user_config_path(user_config)):
        return None
    if path.parent.name == ".codepulse" and path.name == "config.yaml":
        return path.parent.parent
    return None


def load(path: str | Path, *, project_root: str | Path | None = None,
         trust_path: str | Path | None = None,
         dropped_fields: list[str] | None = None,
         apply_magpie: bool = True) -> Config:
    """加载并校验配置，任何问题都抛 ConfigError，绝不带出崩溃堆栈。

    校验链（顺序即报错优先级）：文件存在 → YAML 合法 → 有 providers
    → 逐项必填字段 → protocol 合法 → 数值字段可解析。

    传入 ``project_root`` 时，只有该项目的 ``.codepulse/config.yaml`` 会经过
    路由信任门（见 :mod:`codepulse.config_trust`）；用户级全局配置和普通
    ``config.yaml`` 单元测试路径保持原样。
    """
    p = Path(path)
    data = _read_config_mapping(p)
    dropped: list[str] = []
    data = apply_config_trust(data, path=p, project_root=project_root, trust_path=trust_path, dropped=dropped)
    if dropped_fields is not None:
        dropped_fields.extend(dropped)
    cfg = _config_from_mapping(data, untrusted_indices=_untrusted_provider_indices(dropped), config_path=p)
    if project_root is not None and _same_path(p, project_config_path(project_root)):
        cfg = _tag_config_origin(cfg, "project", untrusted_indices=_untrusted_provider_indices(dropped))
    elif _same_path(p, user_config_path()):
        cfg = _tag_config_origin(cfg, "user")
    if apply_magpie and _is_app_config_file(p):
        cfg = _apply_magpie_overlay(cfg)
    return cfg


# ── Magpie 接入：~/.codepulse/magpie.yaml 覆盖层 ──────────────────────────
# Magpie（usemagpie.ai）的 Agent 插件只能按「点分路径」改写标量键，改不动
# config.yaml 里的 providers 列表；所以适配插件（packaging/magpie-plugin）让
# Magpie 把选中的模型写进单独的 ~/.codepulse/magpie.yaml（model / base_url /
# api_key），CodePulse 加载应用配置时把它并成列表末尾的 magpie provider。
# 用户在 Magpie 里断开或清除模型后该文件没有 model，这个 provider 自然消失。
_MAGPIE_PROVIDER_NAME = "magpie"
_MAGPIE_DEFAULT_BASE_URL = "http://127.0.0.1:3425/v1"
_MAGPIE_DEFAULT_API_KEY = "magpie-codepulse"


def magpie_overlay_path() -> Path:
    """Magpie 适配插件写入的文件（用户级，默认 ``~/.codepulse/magpie.yaml``）。"""
    return userdirs.path("magpie.yaml")


def _magpie_provider() -> ProviderConfig | None:
    try:
        data = bounded_yaml.load(magpie_overlay_path())
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    model = str(data.get("model") or "").strip()
    if not model:
        return None
    base_url = str(data.get("base_url") or "").strip() or _MAGPIE_DEFAULT_BASE_URL
    if not _valid_provider_base_url(base_url):
        return None
    api_key = str(data.get("api_key") or "").strip() or _MAGPIE_DEFAULT_API_KEY
    if api_key != _MAGPIE_DEFAULT_API_KEY:
        _register_credential_value("api_key", api_key)
    return ProviderConfig(
        name=_MAGPIE_PROVIDER_NAME,
        protocol="openai-compat",
        api_key=api_key,
        model=model,
        base_url=base_url,
        capabilities=resolve_capabilities("openai-compat"),
        display_name="Magpie",
        origin="magpie",
    )


def _apply_magpie_overlay(cfg: Config) -> Config:
    provider = _magpie_provider()
    if provider is None:
        return cfg
    providers = [p for p in cfg.providers if p.name != _MAGPIE_PROVIDER_NAME]
    providers.append(provider)
    images = [p for p in cfg.image_providers if p.name != _MAGPIE_PROVIDER_NAME]
    images.append(provider)
    return replace(cfg, providers=providers, image_providers=images)


def _is_app_config_file(path: Path) -> bool:
    """是否是应用真正生效的模型配置（用户级，或项目 ``.codepulse/config.yaml``）。"""
    if _same_path(path, user_config_path()):
        return True
    return path.name == "config.yaml" and path.parent.name == ".codepulse"


_WARNED_UNTRUSTED_FIELDS: set[tuple[str, str]] = set()
_WARNED_UNSET_MCP_VARS: set[tuple[str, str, str]] = set()


def apply_config_trust(data: Any, *, path: str | Path, project_root: str | Path | None,
                       trust_path: str | Path | None = None, dropped: list[str] | None = None) -> Any:
    """Apply the project-config routing trust gate and warn about dropped fields.

    Only the exact ``<project>/.codepulse/config.yaml`` is gated; user-level
    global configs and plain parser inputs pass through unchanged.

    ``dropped`` is an optional out-parameter: callers that must explain *why* a
    field is missing (the video/image tools) collect the field names here instead
    of only leaving a warning on stderr that the chat model never sees.
    """
    if project_root is None or not _same_path(path, project_config_path(project_root)):
        return data
    trust = config_trust.load_trust(trust_path)
    approved = config_trust.trusted_sections(trust, project_root, data)
    if approved == config_trust.ROUTING_SECTIONS:
        return data
    data, dropped_fields = config_trust.sanitize(
        data, approved=approved, approved_providers=config_trust.approved_provider_indices(trust, project_root, data),
    )
    if dropped is not None:
        dropped.extend(dropped_fields)
    for field_name in dropped_fields:
        warn_key = (os.path.normcase(str(Path(path).resolve(strict=False))), str(field_name))
        if warn_key in _WARNED_UNTRUSTED_FIELDS:
            continue
        _WARNED_UNTRUSTED_FIELDS.add(warn_key)
        print(
            f"[config] warning: 项目配置 {Path(path)} 中的 {field_name} 未受信任，已忽略。"
            "请在桌面端设置中检查并保存对应连接。",
            file=sys.stderr,
        )
    return data


def _read_config_mapping(path: Path) -> Any:
    if not path.exists():
        raise ConfigError(f"配置文件不存在: {path}\n请参考 .codepulse/config.yaml.example 创建")
    try:
        return bounded_yaml.load(path)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"读取或解析配置失败: {exc}") from exc


def _same_path(left: str | Path, right: str | Path) -> bool:
    try:
        return os.path.normcase(str(Path(left).resolve(strict=False))) == os.path.normcase(
            str(Path(right).resolve(strict=False)))
    except (OSError, ValueError, RuntimeError):
        return False


def _config_from_mapping(data: Any, *, untrusted_indices: set[int] | frozenset[int] = frozenset(),
                         config_path: Path | None = None) -> Config:

    if not isinstance(data, dict) or "providers" not in data:
        raise ConfigError("配置缺少顶层 providers 列表")

    raw_list = data["providers"]
    if not isinstance(raw_list, list) or not raw_list:
        raise ConfigError("providers 列表不能为空")

    providers: list[ProviderConfig] = []
    warnings: list[str] = []
    for i, item in enumerate(raw_list):
        if not isinstance(item, dict):
            raise ConfigError(f"providers[{i}] 应该是键值对")
        raw_purpose = item.get("purpose", "chat")
        if raw_purpose == "chat":
            purpose: Literal["chat", "image"] = "chat"
        elif raw_purpose == "image":
            purpose = "image"
        else:
            raise ConfigError(f"providers[{i}].purpose 必须是 chat 或 image")
        for field_name in ('connection_id', 'display_name', 'model_label'):
            if item.get(field_name) is not None and not isinstance(item[field_name], str):
                raise ConfigError(f"providers[{i}].{field_name} 必须是文字")

        if i in untrusted_indices:
            # Display metadata only. Never infer a preset from the name, expand
            # an environment reference or pick the default endpoint of an SDK.
            name = str(item.get("name") or item.get("use") or "").strip()
            model = str(item.get("model") or "").strip()
            if not name or not model:
                raise ConfigError(f"providers[{i}] 缺少模型名称或标识")
            providers.append(ProviderConfig(
                name, "unconfigured", "", model, untrusted=True, purpose=purpose,
                connection_id=item.get("connection_id") or "", display_name=item.get("display_name") or "",
                model_label=item.get("model_label") or "",
            ))
            continue

        sealed_key = config_secrets.sealed(item.get("api_key"))
        if config_path is not None:
            item = config_secrets.open_provider(config_path, item)
        elif sealed_key:
            raise ConfigError("读取受保护的凭据需要原配置路径。")

        # ① 目录预设：`use: deepseek` 从内置目录补齐 protocol / base_url / 环境变量名。
        #    写错时列出可用项，而不是让人去翻文档。
        use = item.get("use")
        preset = None
        if use is not None and str(use).strip():
            preset = resolve_provider(str(use))
            if preset is None:
                raise ConfigError(
                    f"providers[{i}].use 未知的内置 provider {use!r}；"
                    f"可用：{', '.join(provider_keys())}"
                )

        # ② protocol：显式优先，其次预设；两者都没有才报错。
        raw_protocol = item.get("protocol")
        if raw_protocol is None or not str(raw_protocol).strip():
            if preset is None:
                raise ConfigError(
                    f"providers[{i}].protocol 不能为空"
                    "（或写 `use: <内置 provider>` 让目录补齐）"
                )
            raw_protocol = preset.protocol
        protocol = str(raw_protocol).strip().lower()
        if protocol not in _PROTOCOLS:
            raise ConfigError(
                f"providers[{i}].protocol 必须是 {' / '.join(_PROTOCOLS)} 之一，"
                f"当前为 {raw_protocol!r}"
            )

        # ③ name：显式优先，其次预设 key（显示名可以随便起）。
        raw_name = item.get("name")
        if raw_name is None or not str(raw_name).strip():
            if preset is None:
                raise ConfigError(f"providers[{i}].name 不能为空")
            raw_name = preset.key

        # ③-b 兼容旧手写配置：`name: dashscope` 没写 `use:` 也没写 `base_url:` 时，
        # 自动识别同名内置预设（协议需一致且有预设端点），避免静默回落到 api.openai.com，
        # 且在重新保存时可自动规范写回 `use:`。
        raw_base_peek = item.get("base_url")
        has_explicit_base = raw_base_peek is not None and bool(str(raw_base_peek).strip())
        if preset is None and not has_explicit_base:
            inferred = resolve_provider(str(raw_name).strip())
            if inferred is not None and inferred.protocol == protocol and inferred.base_url:
                preset = inferred
                warn_msg = (
                    f"providers[{i}] 仅写了 name: {inferred.key} 而未写 use: {inferred.key}，"
                    f"已自动匹配内置端点（{inferred.base_url}），建议改写为 use: {inferred.key}"
                )
                print(f"[config] warning: {warn_msg}", file=sys.stderr)
                warnings.append(warn_msg)

        # ④ model：始终必填——目录不可能穷举所有中转站的模型名。
        raw_model = item.get("model")
        if raw_model is None or not str(raw_model).strip():
            raise ConfigError(f"providers[{i}].model 不能为空")
        model = str(raw_model).strip()

        # ⑤ api_key：显式 → 预设声明的环境变量 → 本地端点占位串。
        raw_key = item.get("api_key")
        key_from_preset = False
        key_is_placeholder = False
        if raw_key is None or not str(raw_key).strip():
            if preset is None:
                raise ConfigError(f"providers[{i}].api_key 不能为空")
            if preset.api_key_required:
                raw_key = "${" + preset.api_key_env + "}"
                key_from_preset = True
            else:
                raw_key = "local"  # Ollama 一类不校验 key，但 SDK 要求非空
                key_is_placeholder = True
        try:
            api_key = _expand_api_key(
                raw_key, i, warn_plaintext=not (key_is_placeholder or sealed_key), warnings_out=warnings
            )
        except ConfigError as exc:
            if key_from_preset and preset is not None:
                raise ConfigError(
                    f"{exc}\n提示：providers[{i}] 用了内置 provider {preset.key!r}，"
                    f"密钥默认从环境变量 {preset.api_key_env} 读取；也可显式写 api_key 覆盖。"
                ) from exc
            raise

        model_preset = resolve_model(preset.key, model) if preset is not None else None

        # ⑥ 数值字段：显式 > 模型预设 > 默认。错误信息照旧精确到字段。
        max_output_tokens: int | None
        raw_max_output = item.get("max_output_tokens")
        if raw_max_output is not None:
            if isinstance(raw_max_output, (bool, float)):
                raise ConfigError(f"providers[{i}].max_output_tokens 必须是正整数")
            try:
                max_output_tokens = int(raw_max_output)
            except (TypeError, ValueError) as exc:
                raise ConfigError(f"providers[{i}].max_output_tokens 必须是整数") from exc
            # 写 0 会被下游当成"没配"静默回落到默认值，写负数则原样发给 API 在运行期报错：
            # 两种都在启动期拦掉，和 context_window 的校验保持一致。
            if max_output_tokens <= 0:
                raise ConfigError(f"providers[{i}].max_output_tokens 必须是正整数")
        elif model_preset is not None and model_preset.max_output_tokens is not None:
            max_output_tokens = model_preset.max_output_tokens
        else:
            # None = "没配过"，交给 reasoning.output_budget 按模型官方档位推导。
            max_output_tokens = None

        context_window: int | None
        raw_context = item.get("context_window")
        if raw_context is not None:
            if isinstance(raw_context, (bool, float)):
                raise ConfigError(f"providers[{i}].context_window 必须是正整数")
            try:
                context_window = int(raw_context)
            except (TypeError, ValueError) as exc:
                raise ConfigError(f"providers[{i}].context_window 必须是整数") from exc
            if context_window <= 0:
                raise ConfigError(f"providers[{i}].context_window 必须是正整数")
        elif model_preset is not None:
            context_window = model_preset.context_window
        else:
            context_window = None

        # ⑦ base_url：显式优先，其次预设；官方端点留 None 交给 SDK 默认。
        raw_base = item.get("base_url")
        base_url = (
            str(raw_base).strip()
            if raw_base is not None and str(raw_base).strip()
            else (preset.base_url if preset is not None else None)
        )
        if base_url is not None and not _valid_provider_base_url(base_url):
            raise ConfigError(f"providers[{i}].base_url 必须是不含账号密码和控制字符的 http(s) 地址")
        if protocol == "openai-compat" and preset is None and base_url is None:
            warn_msg = (
                f"providers[{i}]（{raw_name}）使用 openai-compat 协议但未配置 base_url，"
                "请求将默认发往 api.openai.com；如使用第三方或中转服务请补充 base_url"
            )
            print(f"[config] warning: {warn_msg}", file=sys.stderr)
            warnings.append(warn_msg)
        requires_key = (
            preset.api_key_required if preset is not None else not is_loopback_url(base_url or "")
        )
        if not key_is_placeholder and requires_key and api_key != "local" and len(api_key) < 12:
            warn_msg = (
                f"providers[{i}].api_key 长度仅 {len(api_key)} 字符，疑似无效或占位密钥，"
                "请检查是否填写完整"
            )
            print(f"[config] warning: {warn_msg}", file=sys.stderr)
            warnings.append(warn_msg)

        # ⑧ 能力：显式替换 > 目录预设 > 协议默认。
        raw_capabilities = item.get("capabilities")
        try:
            capabilities = resolve_capabilities(
                protocol,
                provider=preset.key if preset is not None else "",
                model=model,
                explicit=raw_capabilities,
            )
        except ValueError as exc:
            raise ConfigError(f"providers[{i}].{exc}") from exc

        # ⑨ thinking：协议不支持时降级并告警，而不是把无效参数发给 API 等它报错。
        thinking = item.get("thinking")
        if thinking is not None and not isinstance(thinking, bool):
            raise ConfigError(f"providers[{i}].thinking 必须是 true、false 或 null")
        if thinking and CAP_THINKING not in capabilities:
            print(
                f"[config] warning: providers[{i}].thinking 已忽略——"
                f"协议 {protocol} 的能力声明里没有 thinking",
                file=sys.stderr,
            )
            thinking = None

        strict_tools = item.get("strict_tools", False)
        if not isinstance(strict_tools, bool):
            raise ConfigError(f"providers[{i}].strict_tools 必须是 true 或 false")
        prompt_cache = item.get('prompt_cache', 'auto')
        if prompt_cache not in ('auto', 'ephemeral'):
            raise ConfigError(f"providers[{i}].prompt_cache 必须是 auto 或 ephemeral")
        if prompt_cache == 'ephemeral' and protocol != 'openai-compat':
            raise ConfigError(f"providers[{i}].prompt_cache=ephemeral 仅适用于 openai-compat")
        use_custom_protocol = item.get("use_custom_protocol", False)
        if not isinstance(use_custom_protocol, bool):
            raise ConfigError(f"providers[{i}].use_custom_protocol 必须是 true 或 false")
        reasoning_efforts = _reasoning_efforts(item.get("reasoning_efforts"), i)
        reasoning_dialect = _reasoning_dialect(item.get("reasoning_dialect"), i, protocol)
        reasoning_effort_map = _reasoning_effort_map(item.get("reasoning_effort_map"), i)
        providers.append(
            ProviderConfig(
                name=str(raw_name),
                protocol=protocol,  # type: ignore[arg-type]
                api_key=api_key,
                model=model,
                base_url=base_url,
                thinking=thinking,
                max_output_tokens=max_output_tokens,
                context_window=context_window,
                provider=preset.key if preset is not None else "",
                capabilities=capabilities,
                temperature=_optional_number(item, "temperature", i, low=0.0, high=2.0),
                top_p=_optional_number(item, "top_p", i, low=0.0, high=1.0),
                timeout=_optional_number(item, "timeout", i, low=0.0, high=86_400.0, low_exclusive=True),
                max_retries=_optional_int(item, "max_retries", i, minimum=0),
                headers=_string_map(item, "headers", i),
                params=_params_map(item, i),
                capabilities_explicit=raw_capabilities is not None,
                connection_id=str(item.get("connection_id", "") or "").strip(),
                display_name=str(item.get("display_name", "") or "").strip(),
                model_label=str(item.get("model_label", "") or "").strip(),
                summary_model=str(item.get("summary_model", "") or "").strip(),
                strict_tools=strict_tools,
                prompt_cache=prompt_cache,
                use_custom_protocol=use_custom_protocol,
                reasoning_efforts=reasoning_efforts,
                reasoning_dialect=reasoning_dialect,
                reasoning_effort_map=reasoning_effort_map,
                purpose=purpose,
            )
        )
    background = data.get("enableSubAgentBackground")
    if background is not None and not isinstance(background, bool):
        raise ConfigError("enableSubAgentBackground 必须是 true 或 false")
    features = data.get("features", {})
    if not isinstance(features, dict) or not isinstance(features.get("coordinatorMode", False), bool):
        raise ConfigError("features.coordinatorMode 必须是 true 或 false")
    return Config(
        providers=providers,
        image_providers=list(providers),
        enable_subagent_background=background,
        coordinator_mode=features.get("coordinatorMode", False),
        warnings=tuple(warnings),
    )


_MCP_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _valid_provider_base_url(value: str) -> bool:
    """Validate provider base_url: http(s) only, no userinfo or control characters."""
    if not isinstance(value, str) or not value.strip():
        return False
    if any(ord(char) < 32 or char.isspace() for char in value.strip()):
        return False
    try:
        parsed = urlsplit(value.strip())
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and "@" not in parsed.netloc
            and (parsed.port is None or 1 <= parsed.port <= 65535)
        )
    except (TypeError, ValueError):
        return False


def valid_mcp_url(value: str) -> bool:
    """MCP HTTP 端点只能是干净的 http(s) URL。

    拒绝 file/data 等 scheme，避免把标准库 urlopen 的执行面交给项目配置；
    也拒绝内嵌账号密码和换行（会把凭据/额外请求头带进网络层）。
    """
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value.strip())
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and (parsed.port is None or 1 <= parsed.port <= 65535)
            and not any(char in value for char in "\r\n\x00")
        )
    except (TypeError, ValueError):
        return False


def _expand_mcp_value(value: str, server: str, field: str) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in os.environ:
            warn_key = (str(server), str(field), str(name))
            if warn_key not in _WARNED_UNSET_MCP_VARS:
                _WARNED_UNSET_MCP_VARS.add(warn_key)
                print(f"[mcp] warning: {server}.{field} references unset ${{{name}}}", file=sys.stderr)
            return ""
        # 展开出来的凭据要登记，和 `_expand_api_key` 同一口径：否则这把 key
        # 只在"配置里写的是 ${VAR}"时逃过输出侧脱敏，换个写法就漏。
        if is_credential(name):
            register_secret(os.environ[name])
        return os.environ[name]

    return _MCP_VAR_PATTERN.sub(replace, value)


_MCP_CACHE_LOCK = threading.Lock()
_MCP_LAYER_CACHE: dict[Path, tuple[bytes, dict[str, Any]]] = {}
_LEGACY_MCP_MIGRATED_MARKER = ".legacy_account_mcp_migrated"
_LEGACY_MCP_MIGRATION_DONE: set[Path] = set()


def migrate_legacy_account_mcp_servers(user_config: str | Path | None = None) -> list[str]:
    """将旧版登录账号目录（``<home>/users/*/config.yaml``）中的 ``mcp_servers`` 一次性合并回全局配置。

    移除登录功能后，用户级配置路径从 ``~/.codepulse/users/<id>/config.yaml`` 退回
    ``~/.codepulse/config.yaml``。若旧账号目录里仍存有用户添加的 MCP 服务，
    这里按修改时间从新到旧将根目录尚未包含的条目补齐回全局 ``config.yaml``，
    并写入迁移标记文件防止日后用户主动移除服务时又被旧文件复活。

    返回本次实际迁移过来的 MCP 服务名列表。
    """
    target = user_config_path(user_config)
    home = target.parent
    users_dir = home / "users"
    marker = home / _LEGACY_MCP_MIGRATED_MARKER
    if not users_dir.is_dir() or marker.exists():
        return []

    try:
        candidates = sorted(
            (p for p in users_dir.glob("*/config.yaml") if p.is_file()),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []

    legacy_servers: dict[str, dict[str, Any]] = {}
    for source in candidates:
        try:
            loaded = bounded_yaml.load(source)
        except (OSError, UnicodeError, yaml.YAMLError):
            continue
        if not isinstance(loaded, dict):
            continue
        raw_servers = loaded.get("mcp_servers")
        if not isinstance(raw_servers, dict):
            continue
        for name, definition in raw_servers.items():
            key = str(name)
            if key in legacy_servers or not isinstance(definition, dict):
                continue
            if definition.get("type") not in {"stdio", "http"}:
                continue
            legacy_servers[key] = dict(definition)

    from .mutations import atomic_write, file_lock

    target.parent.mkdir(parents=True, exist_ok=True)
    migrated: list[str] = []
    with file_lock(target):
        if marker.exists():
            return []
        if legacy_servers:
            data: dict[str, Any] = {}
            if target.exists():
                try:
                    loaded = bounded_yaml.load(target)
                except (OSError, UnicodeError, yaml.YAMLError):
                    return []
                if loaded is not None:
                    if not isinstance(loaded, dict):
                        return []
                    data = loaded
            existing = data.get("mcp_servers")
            if existing is None:
                existing = {}
                data["mcp_servers"] = existing
            elif not isinstance(existing, dict):
                return []
            for name, definition in legacy_servers.items():
                if name not in existing:
                    existing[name] = definition
                    migrated.append(name)
            if migrated:
                _guard_secret_write(target, data)
                data = config_secrets.protect_config(target, data, providers=False)
                _atomic_write_text(target, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
                with _MCP_CACHE_LOCK:
                    _MCP_LAYER_CACHE.pop(target, None)
        try:
            marker_body = "\n".join(migrated) + ("\n" if migrated else "")
            atomic_write(marker, marker_body, mode=0o600)
        except OSError:
            pass
    return migrated


def _maybe_migrate_legacy_account_mcp(user_path: Path) -> None:
    home = user_path.parent
    with _MCP_CACHE_LOCK:
        if home in _LEGACY_MCP_MIGRATION_DONE:
            return
    if not (home / "users").is_dir():
        return
    marker = home / _LEGACY_MCP_MIGRATED_MARKER
    if not marker.exists():
        try:
            migrate_legacy_account_mcp_servers(user_path)
        except (OSError, ConfigError):
            return
    if marker.exists():
        with _MCP_CACHE_LOCK:
            if len(_LEGACY_MCP_MIGRATION_DONE) >= 64:
                _LEGACY_MCP_MIGRATION_DONE.clear()
            _LEGACY_MCP_MIGRATION_DONE.add(home)


def _read_mcp_layer(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except OSError:
        with _MCP_CACHE_LOCK:
            _MCP_LAYER_CACHE.pop(path, None)
        return {}
    stamp = hashlib.sha256(raw).digest()
    with _MCP_CACHE_LOCK:
        cached = _MCP_LAYER_CACHE.get(path)
        if cached is not None and cached[0] == stamp:
            return dict(cached[1])
    try:
        value = bounded_yaml.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        print(f"[mcp] warning: ignoring invalid config {path}: {exc}", file=sys.stderr)
        return {}
    if not isinstance(value, dict) or not isinstance(value.get("mcp_servers", {}), dict):
        return {}
    servers = dict(value.get("mcp_servers", {}))
    with _MCP_CACHE_LOCK:
        if len(_MCP_LAYER_CACHE) >= 32:
            _MCP_LAYER_CACHE.clear()
        _MCP_LAYER_CACHE[path] = (stamp, servers)
    return dict(servers)


def project_mcp_server_names(root: str | Path) -> set[str]:
    """列出项目级 .codepulse.yaml 中定义的 MCP 服务器名。

    与 load_mcp_servers 的合并结果不同：这里只看项目层，供"首次使用需确认"
    区分自带配置（项目分发）与用户自己配置的服务器。
    """
    return set(_read_mcp_layer(Path(root).resolve() / ".codepulse.yaml"))


def mcp_server_names(root: str | Path, *, user_config: str | Path | None = None) -> set[str]:
    """合并前两层后的 MCP 服务器名集合（项目级覆盖用户级，不做条目校验）。

    只读两份 YAML 的键名，比 load_mcp_servers 便宜得多：供设置页搜索
    关键字这类"需要知道有哪些名字、但不需要展开配置"的轻量用途。
    """
    project_root = Path(root).resolve()
    user_path = user_config_path(user_config)
    if user_config is None:
        _maybe_migrate_legacy_account_mcp(user_path)
    names: set[str] = set()
    for layer in (_read_mcp_layer(user_path),
                  _read_mcp_layer(project_root / ".codepulse.yaml")):
        names.update(str(name) for name in layer)
    return names


def _read_mcp_enabled(raw: dict[str, Any]) -> bool:
    """解析 ``enabled``：只有明确写成假值才算停用。

    手写 YAML 里 ``enabled`` 可能写成 ``false`` / ``"no"`` / ``0``。读不懂的值
    一律按启用处理——把一条用户以为在用的服务静默摘掉，比多连一次严重得多。
    """
    value = raw.get("enabled", True)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "no", "off", "0", "disabled"}
    return True


def load_mcp_servers(root: str | Path, *, user_config: str | Path | None = None,
                     include_disabled: bool = False,
                     include_plugins: bool | None = None) -> list[MCPServerConfig]:
    """Load plugin/user/project MCP servers; invalid entries are isolated and skipped.

    Project entries replace user entries, which replace plugin entries by server
    name. Values in env/headers expand only ``${VAR}``; command, args and names
    remain literal.

    默认**不返回** ``enabled: false`` 的条目：连接路径（运行时、CLI、TUI、
    定时任务）都直接用这个函数取要连什么，不该各自记得再过滤一遍。管理界面
    （设置页 / 连接器面板）要看到停用项，显式传 ``include_disabled=True``。
    """
    project_root = Path(root).resolve()
    user_path = user_config_path(user_config)
    if user_config is None:
        _maybe_migrate_legacy_account_mcp(user_path)
    if include_plugins is None:
        include_plugins = user_config is None
    merged: dict[str, tuple[Any, PluginApproval | None]] = {}
    if include_plugins:
        from codepulse.plugins.store import PluginStore
        for plugin in PluginStore().enabled_plugins():
            for name, definition in (plugin.manifest.mcp_servers or {}).items():
                merged[str(name)] = definition, plugin.approval
    sources: dict[str, Path] = {}
    for source in (user_path, project_root / ".codepulse.yaml"):
        for name, definition in _read_mcp_layer(source).items():
            merged[str(name)] = definition, None
            sources[str(name)] = source
    servers: list[MCPServerConfig] = []
    for name, (raw, approval) in merged.items():
        if "__" in name or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name):
            print(f"[mcp] warning: skip server {name}: invalid server name (must not contain '__')", file=sys.stderr)
            continue
        if not isinstance(raw, dict):
            print(f"[mcp] warning: skip server {name}: definition must be a map", file=sys.stderr)
            continue
        kind = raw.get("type")
        if kind not in {"stdio", "http"}:
            print(f"[mcp] warning: skip server {name}: type must be stdio or http", file=sys.stderr)
            continue
        enabled = _read_mcp_enabled(raw)
        if not enabled and not include_disabled:
            continue
        if name in sources:
            try:
                raw = config_secrets.open_server(sources[name], name, raw)
            except ConfigError:
                print(f"[mcp] warning: skip server {name}: cannot unlock credentials", file=sys.stderr)
                continue
        try:
            call_timeout = _mcp_call_timeout(raw.get("call_timeout", DEFAULT_MCP_CALL_TIMEOUT))
        except ValueError as exc:
            print(f"[mcp] warning: skip server {name}: {exc}", file=sys.stderr)
            continue
        raw_disabled_tools = raw.get("disabled_tools")
        disabled_tools = tuple(sorted({
            str(item).strip()
            for item in (raw_disabled_tools if isinstance(raw_disabled_tools, list) else ())
            if isinstance(item, str) and item.strip()
        }))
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
            expanded_env = {k: _expand_mcp_value(v, name, "env") for k, v in env.items()}
            for k, v in expanded_env.items():
                _register_credential_value(k, v)
            servers.append(MCPServerConfig(
                name, "stdio", command=command, args=tuple(args), env=expanded_env,
                plugin_approval=approval,
                enabled=enabled, disabled_tools=disabled_tools, call_timeout=call_timeout,
            ))
        else:
            url = raw.get("url")
            headers = raw.get("headers", {})
            if not isinstance(url, str) or not valid_mcp_url(url):
                print(f"[mcp] warning: skip server {name}: http url must be a plain http(s) address", file=sys.stderr)
                continue
            if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
                print(f"[mcp] warning: skip server {name}: headers must be a string map", file=sys.stderr)
                continue
            expanded_headers = {k: _expand_mcp_value(v, name, "headers") for k, v in headers.items()}
            for k, v in expanded_headers.items():
                _register_credential_value(k, v)
            servers.append(MCPServerConfig(
                name, "http", url=url, headers=expanded_headers,
                plugin_approval=approval,
                enabled=enabled, disabled_tools=disabled_tools, call_timeout=call_timeout,
            ))
    return servers
