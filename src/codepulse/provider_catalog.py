"""内置 provider / 模型目录：把「接入一家模型」从手填五行压到两行。

成熟的多模型 agent 都有一张这样的目录表，形状高度一致：

- **LiteLLM**：`model_list` 里 `model_name`（对外别名）→ `litellm_params.model:
  provider/真实模型`，provider 前缀自动决定 base_url 与鉴权；`api_key:
  os.environ/KEY` 从环境变量取。
- **Aider**：`--model provider/model` 一个参数跑通鉴权与转发，未知模型的上下文
  窗口与价格在 `.aider.model.metadata.json` 里补。
- **Continue**：每个模型声明 `provider` / `model` / `contextWindow` /
  `capabilities: [tool_use, image_input]`，能力"能自动推断，也可手动覆盖"。
- **Cline**：`apiProvider` + `openAiBaseUrl` + `openAiModelInfo{maxTokens,
  contextWindow}`，把模型信息显式写进设置。

共同的结论：**协议 / 端点 / 环境变量名 / 上下文窗口 / 能力** 这五样都该有默认值，
用户只回答"用哪家、哪个模型、key 从哪来"。

解析优先级（高 → 低）：**用户显式配置 → 本目录预设 → 协议默认**。

本模块只放纯数据，不 import `config` 或 `llm`：两边都要用它，放在中间层是为了
避免 `config ↔ llm` 的循环导入（`llm/__init__.py` 已经 import 了 config）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

# ───────── 能力名 ─────────
# 用「系统能据此做决策」的能力，而不是把厂商特性名照搬。上层关心的是：
# 能不能收图、能不能调工具、能不能开思考、能不能省缓存钱、能不能锁 JSON。
CAP_TOOL_USE = "tool_use"
CAP_VISION = "vision"
CAP_THINKING = "thinking"
CAP_PROMPT_CACHE = "prompt_cache"
CAP_JSON_MODE = "json_mode"
CAP_STREAMING = "streaming"

KNOWN_CAPABILITIES: frozenset[str] = frozenset({
    CAP_TOOL_USE, CAP_VISION, CAP_THINKING, CAP_PROMPT_CACHE, CAP_JSON_MODE, CAP_STREAMING,
})

# 别名归一：Continue 管视觉叫 `image_input`，别家叫 `vision`；配置里两种都收。
_CAPABILITY_ALIASES: dict[str, str] = {
    "image_input": CAP_VISION,
    "image": CAP_VISION,
    "images": CAP_VISION,
    "tools": CAP_TOOL_USE,
    "function_calling": CAP_TOOL_USE,
    "reasoning": CAP_THINKING,
    "cache": CAP_PROMPT_CACHE,
    "json": CAP_JSON_MODE,
    "stream": CAP_STREAMING,
}

# 协议默认能力：目录没写、用户也没写时的兜底。
# 注意这是**保守下限**——openai-compat 面向的是"能跑 Chat Completions 的任意端点"，
# 端点是否真支持视觉/JSON 模式无法从协议本身推断，所以只声明到协议保证的程度。
#
# openai 那条带 thinking：Responses 适配器在 thinking 打开时会发
# `reasoning: {summary: auto}` 拿推理摘要，所以这是协议级能力，不是模型级。
PROTOCOL_CAPABILITIES: Mapping[str, frozenset[str]] = {
    "anthropic": frozenset({CAP_TOOL_USE, CAP_VISION, CAP_THINKING, CAP_PROMPT_CACHE, CAP_STREAMING}),
    "openai": frozenset({CAP_TOOL_USE, CAP_VISION, CAP_THINKING, CAP_STREAMING}),
    "openai-compat": frozenset({CAP_TOOL_USE, CAP_STREAMING}),
}


def normalize_capabilities(names: object) -> frozenset[str]:
    """把配置里的能力名列表归一成集合；无法识别的名字抛 ValueError。

    不静默丢弃未知能力名：写错 `capabilites: [vision]` 这种，静默会让人以为生效了，
    实际什么都没声明——启动期直接报错比运行期"图片发不出去"好查得多。
    """
    if names is None:
        return frozenset()
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, (list, tuple, set, frozenset)):
        raise ValueError("capabilities 必须是能力名列表")
    result: set[str] = set()
    for raw in names:
        name = str(raw).strip().lower()
        if not name:
            continue
        name = _CAPABILITY_ALIASES.get(name, name)
        if name not in KNOWN_CAPABILITIES:
            raise ValueError(
                f"未知的能力名 {raw!r}；可用：{', '.join(sorted(KNOWN_CAPABILITIES))}"
            )
        result.add(name)
    return frozenset(result)


@dataclass(frozen=True)
class ModelPreset:
    """单个模型的元数据**提示**。用户显式配置永远优先，这里只是省去查文档。"""

    context_window: int | None = None
    max_output_tokens: int | None = None
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ProviderPreset:
    """一家 provider 的接入默认值。

    `api_key_required=False` 是给本地/自托管端点（Ollama、vLLM）用的：它们不校验
    key，但 OpenAI 兼容 SDK 要求传一个非空字符串。
    """

    key: str
    label: str
    protocol: str
    api_key_env: str
    base_url: str | None = None
    api_key_required: bool = True
    capabilities: frozenset[str] = frozenset()
    models: Mapping[str, ModelPreset] = field(default_factory=dict)


# ───────── 内置目录 ─────────
# base_url 一律写"能被 OpenAI/Anthropic SDK 直接吃下"的形式：
# Anthropic SDK 自带 /v1 前缀，OpenAI 兼容端点则按各家文档带上版本段。
PROVIDERS: dict[str, ProviderPreset] = {
    "anthropic": ProviderPreset(
        key="anthropic",
        label="Anthropic Claude",
        protocol="anthropic",
        api_key_env="ANTHROPIC_API_KEY",
        models={
            "claude-sonnet-4-5": ModelPreset(context_window=200_000),
            "claude-opus-4-1": ModelPreset(context_window=200_000),
            "claude-haiku-4-5": ModelPreset(context_window=200_000),
        },
    ),
    "openai": ProviderPreset(
        key="openai",
        label="OpenAI",
        protocol="openai",
        api_key_env="OPENAI_API_KEY",
        models={
            "gpt-4.1": ModelPreset(context_window=1_000_000),
            "gpt-4o": ModelPreset(context_window=128_000),
        },
    ),
    # DeepSeek 于 2026-07-24 下线了 `deepseek-chat` / `deepseek-reasoner` 两个旧模型名，
    # 现行只有 `deepseek-flash`（V4.1-Flash）与 `deepseek-v4-pro`（V4-Pro）：上下文 1M，
    # 思考默认开启，视觉只有 flash 有。旧名不再写进目录——留着只会让人选到必然报错的条目。
    "deepseek": ProviderPreset(
        key="deepseek",
        label="DeepSeek 深度求索",
        protocol="openai-compat",
        base_url="https://api.deepseek.com",
        api_key_env="DEEPSEEK_API_KEY",
        models={
            "deepseek-flash": ModelPreset(
                context_window=1_000_000,
                capabilities=frozenset({CAP_JSON_MODE, CAP_THINKING, CAP_VISION}),
            ),
            "deepseek-v4-pro": ModelPreset(
                context_window=1_000_000,
                capabilities=frozenset({CAP_JSON_MODE, CAP_THINKING}),
            ),
        },
    ),
    "moonshot": ProviderPreset(
        key="moonshot",
        label="Moonshot Kimi",
        protocol="openai-compat",
        base_url="https://api.moonshot.cn/v1",
        api_key_env="MOONSHOT_API_KEY",
        models={
            # 2026-10-25 实测可正确读取本地截图；未列入的模型不再假设识图能力。
            "kimi-k2.7-code": ModelPreset(capabilities=frozenset({CAP_VISION})),
        },
    ),
    "dashscope": ProviderPreset(
        key="dashscope",
        label="阿里云百炼 / 通义千问",
        protocol="openai-compat",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key_env="DASHSCOPE_API_KEY",
        models={
            # 同一端点上的模型识图能力不一致：qwen3.6-flash 实测可用，而
            # deepseek-v4-flash-0731 会忽略图片并让请求长时间无输出。只给
            # 已验证的模型声明 vision，其余模型按「未声明」处理，不暴露
            # read_image。
            # qwen3.6 是混合思考模型，思考默认开启（enable_thinking），所以这里
            # 声明 thinking：否则用户在设置里勾"开启思考"会被当成无效配置忽略。
            "qwen3.6-flash": ModelPreset(capabilities=frozenset({CAP_VISION, CAP_THINKING})),
        },
    ),
    "zhipu": ProviderPreset(
        key="zhipu",
        label="智谱 GLM",
        protocol="openai-compat",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key_env="ZHIPUAI_API_KEY",
    ),
    "siliconflow": ProviderPreset(
        key="siliconflow",
        label="硅基流动 SiliconFlow",
        protocol="openai-compat",
        base_url="https://api.siliconflow.cn/v1",
        api_key_env="SILICONFLOW_API_KEY",
    ),
    "openrouter": ProviderPreset(
        key="openrouter",
        label="OpenRouter",
        protocol="openai-compat",
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
    ),
    "gemini": ProviderPreset(
        key="gemini",
        label="Google Gemini（OpenAI 兼容层）",
        protocol="openai-compat",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        api_key_env="GEMINI_API_KEY",
    ),
    "ollama": ProviderPreset(
        key="ollama",
        label="Ollama 本地模型",
        protocol="openai-compat",
        base_url="http://localhost:11434/v1",
        api_key_env="OLLAMA_API_KEY",
        api_key_required=False,
    ),
    # 通用自托管端点：vLLM / SGLang / DeepInfer / LM Studio / llama.cpp server 都归这一类。
    # 刻意不写 models——自托管端点上跑什么模型只有它自己的 /v1/models 知道，
    # 目录里写死等于骗人（上下文窗口会跟着错，压缩阈值也就跟着错）。
    "selfhosted": ProviderPreset(
        key="selfhosted",
        label="自托管 / OpenAI 兼容端点",
        protocol="openai-compat",
        base_url="http://localhost:8000/v1",
        api_key_env="SELFHOSTED_API_KEY",
        api_key_required=False,
    ),
}


def provider_keys() -> list[str]:
    """目录里可用的 provider 名，用于报错提示与帮助文案。"""
    return sorted(PROVIDERS)


# 界面展示顺序：国内直连的排前面（这是主要使用场景），然后是国际服务与本地。
DISPLAY_ORDER: tuple[str, ...] = (
    "deepseek",
    "dashscope",
    "moonshot",
    "zhipu",
    "siliconflow",
    "anthropic",
    "openai",
    "openrouter",
    "gemini",
    "ollama",
    "selfhosted",
)


def ordered_provider_keys() -> list[str]:
    """按展示顺序排列的 provider 名；不在 DISPLAY_ORDER 里的排在最后（按字母序）。

    新加目录项时忘了更新 DISPLAY_ORDER 也不会丢——它只会排到末尾，不会消失。
    """
    known = [key for key in DISPLAY_ORDER if key in PROVIDERS]
    rest = sorted(key for key in PROVIDERS if key not in DISPLAY_ORDER)
    return known + rest


def suggested_models(key: str) -> list[str]:
    """该 provider 目录里已知的模型名，供界面的模型名输入框做候选。"""
    preset = PROVIDERS.get(str(key).strip().lower())
    return list(preset.models) if preset is not None else []


def resolve_provider(key: str) -> ProviderPreset | None:
    """按名字取预设；名字大小写不敏感，前后空白忽略。"""
    return PROVIDERS.get(str(key).strip().lower())


def resolve_model(provider: str, model: str) -> ModelPreset | None:
    """按 provider + 模型名取模型预设。

    先用整串精确匹配；不中再退回"模型名是预设键的前缀"（覆盖
    `deepseek-flash-1017` 这类带日期戳的变体）。
    """
    preset = PROVIDERS.get(str(provider).strip().lower())
    if preset is None or not model:
        return None
    name = str(model).strip().lower()
    if name in preset.models:
        return preset.models[name]
    for key, value in preset.models.items():
        if name.startswith(key):
            return value
    return None


def protocol_default_capabilities(protocol: str) -> frozenset[str]:
    """协议级默认能力；未知协议回退到最保守的一组。"""
    return PROTOCOL_CAPABILITIES.get(protocol, frozenset({CAP_TOOL_USE, CAP_STREAMING}))


def resolve_capabilities(
    protocol: str,
    *,
    provider: str = "",
    model: str = "",
    explicit: object = None,
) -> frozenset[str]:
    """能力三层解析：显式声明 > 目录预设 > 协议默认。

    显式声明是**替换**而不是叠加——用户写了 `capabilities: [tool_use]`，就是
    "我知道这个端点的能力边界，以我为准"，此时不该再悄悄并进协议默认的 vision。
    """
    if explicit is not None:
        return normalize_capabilities(explicit)
    caps: set[str] = set(protocol_default_capabilities(protocol))
    preset = PROVIDERS.get(str(provider).strip().lower()) if provider else None
    if preset is not None:
        caps |= set(preset.capabilities)
    model_preset = resolve_model(provider, model) if provider else None
    if model_preset is not None:
        caps |= set(model_preset.capabilities)
    return frozenset(caps)


__all__ = [
    "CAP_TOOL_USE",
    "CAP_VISION",
    "CAP_THINKING",
    "CAP_PROMPT_CACHE",
    "CAP_JSON_MODE",
    "CAP_STREAMING",
    "DISPLAY_ORDER",
    "KNOWN_CAPABILITIES",
    "PROTOCOL_CAPABILITIES",
    "PROVIDERS",
    "ModelPreset",
    "ProviderPreset",
    "normalize_capabilities",
    "ordered_provider_keys",
    "provider_keys",
    "protocol_default_capabilities",
    "resolve_capabilities",
    "resolve_model",
    "resolve_provider",
    "suggested_models",
]
