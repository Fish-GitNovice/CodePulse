"""Core configuration data models and errors."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Literal, Sequence

from .provider_catalog import resolve_capabilities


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


@dataclass
class ProviderConfig:
    name: str                                   # 状态栏左侧显示
    protocol: Literal["anthropic", "openai", "openai-compat", "unconfigured"]   # 未确认的项目连接只供展示
    api_key: str                                # 认证密钥
    model: str                                  # 模型名，状态栏右侧显示
    base_url: str | None = None                 # 自定义端点（中转站）；None 用 SDK 默认
    thinking: bool | None = None                # None 使用模型默认；True 开启；False 明确关闭
    max_output_tokens: int | None = None        # 单轮生成预算；None 按模型官方档位推导
    context_window: int | None = None           # 显式上下文窗口；None 走 validator 探测
    # 压缩摘要专用模型（同连接上的廉价模型名）；空串沿用主模型。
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
    model_label: str = ""
    # Explicit opt-in for endpoints supporting constrained function arguments.
    strict_tools: bool = False
    # Opt-in for Chat Completions endpoints supporting content cache breakpoints.
    prompt_cache: Literal["auto", "ephemeral"] = "auto"
    # 地址原样使用：不做 /chat/completions 归一化。
    use_custom_protocol: bool = False
    # 用户显式声明的推理档位（low / high / max）；空元组表示按模型自动识别。
    reasoning_efforts: tuple[str, ...] = ()
    # 未识别型号的推理方言兜底：""（自动识别）/ "effort" / "budget"。
    reasoning_dialect: Literal["", "effort", "budget"] = ""
    # 可选的 UI 档位 → API 实际值映射（如 {"max": "xhigh"} 或 {"max": "max"}）。
    reasoning_effort_map: dict[str, str] = field(default_factory=dict)
    # Legacy metadata, retained only to migrate the previous image default.
    purpose: Literal["chat", "image"] = "chat"
    # Runtime-only provenance (never written back to config.yaml).
    origin: Literal["", "user", "project", "magpie"] = ""
    untrusted: bool = False

    def supports(self, capability: str) -> bool:
        """该 provider 是否声明了某项能力（vision / tool_use / thinking …）。"""
        return capability in self.capabilities

    def for_model(self, model: str) -> ProviderConfig:
        """换模型：重算"模型元数据"类派生字段，其余原样保留。"""
        if self.capabilities_explicit:
            return replace(self, model=model)
        return replace(
            self,
            model=model,
            capabilities=resolve_capabilities(self.protocol, provider=self.provider, model=model),
        )

    def for_subagent_model(self, model: str) -> ProviderConfig | None:
        """解析子 Agent 的模型档位或显式模型名；非 Anthropic 端点不把 Claude 档位名直传给接口。"""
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

    def for_background_model(self, model: str) -> ProviderConfig:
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
    enable_subagent_background: bool | None = None
    coordinator_mode: bool = False
    # Compatibility view of the unified catalogue for image consumers.
    image_providers: list[ProviderConfig] = field(default_factory=list)
    warnings: tuple[str, ...] = ()

    @property
    def all_providers(self) -> list[ProviderConfig]:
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
