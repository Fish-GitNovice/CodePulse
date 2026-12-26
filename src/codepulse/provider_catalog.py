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
from datetime import date
import re
from typing import Mapping
from urllib.parse import urlsplit, urlunsplit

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
class ReasoningPreset:
    """一个模型的推理档位口径。

    目录只描述"这个模型怎么表达思考深浅"，**不决定请求怎么发**：真正的线上
    参数由 ``reasoning`` 模块按协议推导。放在这里是为了让表单能给出正确的
    默认档位与候选档位，而不是让用户对着空下拉框猜。
    """

    default_effort: str = ""
    supported_efforts: tuple[str, ...] = ()
    can_disable_thinking: bool = True
    only_reasoning: bool = False


@dataclass(frozen=True)
class ModelPreset:
    """单个模型的元数据**提示**。用户显式配置永远优先，这里只是省去查文档。"""

    context_window: int | None = None
    max_output_tokens: int | None = None
    capabilities: frozenset[str] = frozenset()
    # 以下是"表单怎么呈现这个模型"的信息，不参与请求组装。
    display_name: str = ""
    reasoning: ReasoningPreset | None = None
    recommended: bool = False
    order: int = 100


@dataclass(frozen=True)
class ProviderPreset:
    """一家 provider 的接入默认值。

    `api_key_required=False` 是给本地/自托管端点（Ollama、vLLM）用的：它们不校验
    key，但 OpenAI 兼容 SDK 要求传一个非空字符串。

    末尾那组字段是**表单开关**（``endpoint_mode`` / ``model_input_mode`` /
    ``save_policy`` / ``show_capabilities_in_form`` / ``advanced_config_mode``）。
    界面差异全部由它们驱动，不允许在表单里写 ``if provider == 'xxx'``——
    那样每接一家新供应商就要改一次界面代码。
    """

    key: str
    label: str
    protocol: str
    api_key_env: str
    base_url: str | None = None
    api_key_required: bool = True
    capabilities: frozenset[str] = frozenset()
    models: Mapping[str, ModelPreset] = field(default_factory=dict)
    # ── 表单开关 ──
    group: str = "standard"
    order: int = 100
    # "readonly"：官方固定网关，地址不可改；"editable"：可指向中转站。
    endpoint_mode: str = "editable"
    # "select_or_input"：有候选就出可搜索下拉，也允许手填；"input"：只让手填。
    model_input_mode: str = "select_or_input"
    # "hidden"：不显示高级区；"optional"：可展开。
    advanced_config_mode: str = "optional"
    # "auto_from_model"：能力位由目录/模型推断；"manual"：由用户在表单里勾。
    save_policy: str = "auto_from_model"
    show_capabilities_in_form: bool = False
    # 反推供应商用：同一网关的历史地址/兼容地址（只参与匹配，不参与请求）。
    endpoint_aliases: tuple[str, ...] = ()
    # 模型显示名前缀（"智谱 / glm-4.6" 里的前半段）。
    name_prefix: str = ""
    vendor: str = ""
    icon: str = ""
    docs_url: str = ""
    purchase_url: str = ""

    @property
    def requires_key(self) -> bool:
        """表单要不要显示 API Key 输入框。"""
        return self.api_key_required


# ───────── 供应商分组 ─────────
# 下拉框按这个顺序分组，组内再按 `ProviderPreset.order`。
#
# 顺序按**用户使用频率**排，不按厂商的商务优先级：CodePulse 的主要场景是个人开发者
# 直连常用模型，所以「常用模型服务」排第一；包月套餐（Coding Plan / Token Plan）
# 是更专门的选择，排在后面；本地端点放最后。
PROVIDER_GROUPS: tuple[tuple[str, str], ...] = (
    ("standard", "常用模型服务"),
    ("coding_plan", "Coding Plan 套餐"),
    ("token_plan", "Token Plan 套餐"),
    ("custom", "本地与自托管"),
)

_GROUP_ORDER: dict[str, int] = {key: index for index, (key, _label) in enumerate(PROVIDER_GROUPS)}


def group_label(group: str) -> str:
    """分组 id → 中文标题；未知分组原样返回，不至于让下拉框空一格。"""
    for key, label in PROVIDER_GROUPS:
        if key == group:
            return label
    return group


# ───────── 内置目录 ─────────
# base_url 一律写"能被 OpenAI/Anthropic SDK 直接吃下"的形式：
# Anthropic SDK 自带 /v1 前缀，OpenAI 兼容端点则按各家文档带上版本段。
# 官方文档给的是完整对话地址（`.../chat/completions`），这里已经剥成 SDK 基址；
# 用户从文档里复制粘贴时由 `normalize_base_url` 负责同样的剥离。
PROVIDERS: dict[str, ProviderPreset] = {
    "anthropic": ProviderPreset(
        key="anthropic",
        label="Claude",
        protocol="anthropic",
        api_key_env="ANTHROPIC_API_KEY",
        group="standard",
        order=60,
        icon="claude",
        vendor="Anthropic",
        name_prefix="Claude",
        docs_url="https://docs.anthropic.com/",
        models={
            "claude-sonnet-4-5": ModelPreset(context_window=200_000, recommended=True, order=10),
            "claude-opus-4-1": ModelPreset(context_window=200_000, order=20),
            "claude-haiku-4-5": ModelPreset(context_window=200_000, order=30),
        },
    ),
    "openai": ProviderPreset(
        key="openai",
        label="OpenAI",
        protocol="openai",
        api_key_env="OPENAI_API_KEY",
        group="standard",
        order=70,
        icon="openai",
        vendor="OpenAI",
        name_prefix="OpenAI",
        models={
            "gpt-4.1": ModelPreset(context_window=1_000_000, recommended=True, order=10),
            "gpt-4o": ModelPreset(context_window=128_000, order=20),
        },
    ),
    # DeepSeek 于 2026-07-24 下线了 `deepseek-chat` / `deepseek-reasoner` 两个旧模型名，
    # 现行只有 `deepseek-flash`（V4.1-Flash）与 `deepseek-v4-pro`（V4-Pro）：上下文 1M，
    # 思考默认开启，视觉只有 flash 有。旧名不再写进目录——留着只会让人选到必然报错的条目。
    "deepseek": ProviderPreset(
        key="deepseek",
        label="DeepSeek",
        protocol="openai-compat",
        base_url="https://api.deepseek.com",
        api_key_env="DEEPSEEK_API_KEY",
        group="standard",
        order=10,
        icon="deepseek",
        vendor="DeepSeek",
        name_prefix="DeepSeek",
        models={
            "deepseek-flash": ModelPreset(
                context_window=1_000_000,
                capabilities=frozenset({CAP_JSON_MODE, CAP_THINKING, CAP_VISION}),
                display_name="DeepSeek-V4.1-Flash",
                reasoning=ReasoningPreset("high", ("low", "high", "max"), can_disable_thinking=True),
                recommended=True,
                order=10,
            ),
            "deepseek-v4-pro": ModelPreset(
                context_window=1_000_000,
                capabilities=frozenset({CAP_JSON_MODE, CAP_THINKING}),
                display_name="DeepSeek-V4-Pro",
                reasoning=ReasoningPreset("high", ("low", "high", "max"), can_disable_thinking=True),
                order=20,
            ),
        },
    ),
    "moonshot": ProviderPreset(
        key="moonshot",
        label="Kimi",
        protocol="openai-compat",
        base_url="https://api.moonshot.cn/v1",
        api_key_env="MOONSHOT_API_KEY",
        group="standard",
        order=30,
        icon="kimi",
        vendor="Moonshot",
        name_prefix="Kimi",
        # Kimi Coding Plan 走同一家的另一条路径，填了它也该认出是 Kimi。
        endpoint_aliases=("https://api.kimi.com/coding/v1",),
        models={
            # 2026-10-25 实测可正确读取本地截图；未列入的模型不再假设识图能力。
            "kimi-k2.7-code": ModelPreset(
                capabilities=frozenset({CAP_VISION}),
                display_name="Kimi-K2.7-Code",
                recommended=True,
            ),
        },
    ),
    "dashscope": ProviderPreset(
        key="dashscope",
        label="通义千问",
        protocol="openai-compat",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key_env="DASHSCOPE_API_KEY",
        group="standard",
        order=20,
        icon="qwen",
        vendor="Alibaba",
        name_prefix="通义千问",
        models={
            # 同一端点上的模型识图能力不一致：qwen3.6-flash 与 deepseek-v4.1-flash 实测可用，
            # 而旧版 deepseek-v4-flash-0731 会忽略图片并让请求长时间无输出。只给已验证的
            # 模型声明 vision，其余模型按「未声明」处理，不暴露 read_image。
            # qwen3.6 是混合思考模型，思考默认开启（enable_thinking），所以这里
            # 声明 thinking：否则用户在设置里勾"开启思考"会被当成无效配置忽略。
            "qwen3.6-flash": ModelPreset(
                capabilities=frozenset({CAP_VISION, CAP_THINKING}),
                display_name="Qwen3.6-Flash",
                recommended=True,
                order=10,
            ),
            "qwen3.7-flash": ModelPreset(
                capabilities=frozenset({CAP_VISION, CAP_THINKING}),
                display_name="Qwen3.7-Flash",
                order=15,
            ),
            "deepseek-v4.1-flash": ModelPreset(
                context_window=1_000_000,
                capabilities=frozenset({CAP_VISION, CAP_JSON_MODE, CAP_THINKING}),
                display_name="DeepSeek-V4.1-Flash",
                reasoning=ReasoningPreset("high", ("low", "high", "max"), can_disable_thinking=True),
                order=20,
            ),
            "deepseek-v4-pro": ModelPreset(
                capabilities=frozenset({CAP_JSON_MODE, CAP_THINKING}),
                display_name="DeepSeek-V4-Pro",
                reasoning=ReasoningPreset("high", ("low", "high", "max"), can_disable_thinking=True),
                order=25,
            ),
        },
    ),
    "zhipu": ProviderPreset(
        key="zhipu",
        label="智谱",
        protocol="openai-compat",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key_env="ZHIPUAI_API_KEY",
        group="standard",
        order=40,
        icon="zhipu",
        vendor="Zhipu",
        name_prefix="智谱",
        models={
            "glm-5.3-flash": ModelPreset(
                context_window=1_000_000,
                capabilities=frozenset({CAP_VISION}),
                display_name="GLM-5.3-Flash",
            ),
        },
    ),
    "siliconflow": ProviderPreset(
        key="siliconflow",
        label="硅基流动",
        protocol="openai-compat",
        base_url="https://api.siliconflow.cn/v1",
        api_key_env="SILICONFLOW_API_KEY",
        group="standard",
        order=50,
        icon="siliconflow",
        vendor="SiliconFlow",
        name_prefix="硅基流动",
    ),
    "openrouter": ProviderPreset(
        key="openrouter",
        label="OpenRouter",
        protocol="openai-compat",
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
        group="standard",
        order=90,
        icon="openrouter",
        vendor="OpenRouter",
        name_prefix="OpenRouter",
    ),
    "gemini": ProviderPreset(
        key="gemini",
        label="Gemini",
        protocol="openai-compat",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        api_key_env="GEMINI_API_KEY",
        capabilities=frozenset({CAP_VISION, CAP_THINKING}),
        group="standard",
        order=80,
        icon="gemini",
        vendor="Google",
        name_prefix="Gemini",
    ),
    "minimax": ProviderPreset(
        key="minimax",
        label="MiniMax",
        protocol="openai-compat",
        base_url="https://api.minimaxi.com/v1",
        api_key_env="MINIMAX_API_KEY",
        group="standard",
        order=100,
        icon="minimax",
        vendor="MiniMax",
        name_prefix="MiniMax",
        endpoint_aliases=("https://api.minimax.chat/v1",),
    ),
    "tencent-tokenhub": ProviderPreset(
        key="tencent-tokenhub",
        label="腾讯云 TokenHub（广州）",
        protocol="openai-compat",
        base_url="https://tokenhub.tencentmaas.com/v1",
        api_key_env="TENCENT_TOKENHUB_API_KEY",
        group="standard",
        order=110,
        icon="tencent-cloud",
        vendor="Tencent",
        name_prefix="腾讯云",
    ),
    "tencent-tokenhub-sg": ProviderPreset(
        key="tencent-tokenhub-sg",
        label="腾讯云 TokenHub（新加坡）",
        protocol="openai-compat",
        base_url="https://tokenhub-intl.tencentmaas.com/v1",
        api_key_env="TENCENT_TOKENHUB_API_KEY",
        group="standard",
        order=120,
        icon="tencent-cloud",
        vendor="Tencent",
        name_prefix="腾讯云",
    ),
    # ── Coding Plan 套餐：包月额度，端点是各家专属路径 ──
    "tencent-coding": ProviderPreset(
        key="tencent-coding",
        label="腾讯云 Coding Plan",
        protocol="openai-compat",
        base_url="https://api.lkeap.cloud.tencent.com/coding/v3",
        api_key_env="TENCENT_CODING_API_KEY",
        group="coding_plan",
        order=10,
        icon="tencent-cloud",
        vendor="Tencent",
        name_prefix="腾讯云",
        # 套餐网关地址固定，改地址等于换产品，所以这里不给编辑。
        endpoint_mode="readonly",
    ),
    "glm-coding": ProviderPreset(
        key="glm-coding",
        label="智谱 Coding Plan",
        protocol="openai-compat",
        base_url="https://open.bigmodel.cn/api/coding/paas/v4",
        api_key_env="ZHIPUAI_API_KEY",
        group="coding_plan",
        order=20,
        icon="zhipu",
        vendor="Zhipu",
        name_prefix="GLM Coding Plan",
        endpoint_mode="readonly",
        models={
            # 与官方文档一致：200K 输入、131K 输出、可关思考。GLM 的思考是
            # enabled/disabled 开关，不分档；能表达的只有"开=high"，别替它
            # 编造 low/max（`REASONING_LEVELS` 里也没有 medium）。
            "glm-4.6": ModelPreset(
                context_window=200_000,
                max_output_tokens=131_072,
                capabilities=frozenset({CAP_TOOL_USE, CAP_THINKING}),
                display_name="GLM-4.6",
                reasoning=ReasoningPreset("high", ("high",), can_disable_thinking=True),
                recommended=True,
            ),
        },
    ),
    "kimi-coding": ProviderPreset(
        key="kimi-coding",
        label="Kimi Coding Plan",
        protocol="openai-compat",
        base_url="https://api.kimi.com/coding/v1",
        api_key_env="MOONSHOT_API_KEY",
        group="coding_plan",
        order=30,
        icon="kimi",
        vendor="Moonshot",
        name_prefix="Kimi Coding Plan",
        endpoint_mode="readonly",
    ),
    # ── Token Plan 套餐：腾讯云按 token 计费的网关，广州/新加坡两区 ──
    "tencent-token-plan-pro": ProviderPreset(
        key="tencent-token-plan-pro",
        label="腾讯云 Token Plan（广州）/ 企业版专业套餐",
        protocol="openai-compat",
        base_url="https://tokenhub.tencentmaas.com/plan/v3",
        api_key_env="TENCENT_TOKENHUB_API_KEY",
        group="token_plan",
        order=10,
        icon="tencent-cloud",
        vendor="Tencent",
        name_prefix="腾讯云",
        endpoint_mode="readonly",
        models={
            # 目录里唯一能确证的一条：混合思考、可关、默认 high、最高 max。
            "hy4-preview": ModelPreset(
                context_window=983_040,
                max_output_tokens=65_536,
                capabilities=frozenset({CAP_TOOL_USE, CAP_THINKING}),
                display_name="Hunyuan-4-Preview",
                reasoning=ReasoningPreset("high", ("high", "max"), can_disable_thinking=True),
                recommended=True,
            ),
        },
    ),
    "tencent-token-plan-lite": ProviderPreset(
        key="tencent-token-plan-lite",
        label="腾讯云 Token Plan（广州）/ 企业版轻享套餐",
        protocol="openai-compat",
        base_url="https://tokenhub.tencentmaas.com/plan/v3",
        api_key_env="TENCENT_TOKENHUB_API_KEY",
        group="token_plan",
        order=20,
        icon="tencent-cloud",
        vendor="Tencent",
        name_prefix="腾讯云",
        endpoint_mode="readonly",
    ),
    "tencent-token-plan-pro-sg": ProviderPreset(
        key="tencent-token-plan-pro-sg",
        label="腾讯云 Token Plan（新加坡）/ 企业版专业套餐",
        protocol="openai-compat",
        base_url="https://tokenhub-intl.tencentmaas.com/plan/v3",
        api_key_env="TENCENT_TOKENHUB_API_KEY",
        group="token_plan",
        order=30,
        icon="tencent-cloud",
        vendor="Tencent",
        name_prefix="腾讯云",
        endpoint_mode="readonly",
    ),
    "tencent-token-plan-lite-sg": ProviderPreset(
        key="tencent-token-plan-lite-sg",
        label="腾讯云 Token Plan（新加坡）/ 企业版轻享套餐",
        protocol="openai-compat",
        base_url="https://tokenhub-intl.tencentmaas.com/plan/v3",
        api_key_env="TENCENT_TOKENHUB_API_KEY",
        group="token_plan",
        order=40,
        icon="tencent-cloud",
        vendor="Tencent",
        name_prefix="腾讯云",
        endpoint_mode="readonly",
    ),
    "tencent-token-plan": ProviderPreset(
        key="tencent-token-plan",
        label="腾讯云 Token Plan（个人版）",
        protocol="openai-compat",
        base_url="https://api.lkeap.cloud.tencent.com/plan/v3",
        api_key_env="TENCENT_TOKENHUB_API_KEY",
        group="token_plan",
        order=50,
        icon="tencent-cloud",
        vendor="Tencent",
        name_prefix="腾讯云",
        endpoint_mode="readonly",
    ),
    "tencent-token-plan-hy": ProviderPreset(
        key="tencent-token-plan-hy",
        label="腾讯云 Hy Token Plan（个人版）",
        protocol="openai-compat",
        base_url="https://api.lkeap.cloud.tencent.com/plan/v3",
        api_key_env="TENCENT_TOKENHUB_API_KEY",
        group="token_plan",
        order=60,
        icon="tencent-cloud",
        vendor="Tencent",
        name_prefix="腾讯云",
        endpoint_mode="readonly",
    ),
    # ── 本地与自托管：地址可改、Key 可空 ──
    "ollama": ProviderPreset(
        key="ollama",
        label="Ollama",
        protocol="openai-compat",
        base_url="http://localhost:11434/v1",
        api_key_env="OLLAMA_API_KEY",
        api_key_required=False,
        group="custom",
        order=10,
        icon="ollama",
        vendor="Ollama",
        # 本地跑什么模型只有本机知道，候选列表没意义，直接让手填。
        model_input_mode="input",
    ),
    # 通用自托管端点：vLLM / SGLang / DeepInfer / LM Studio / llama.cpp server 都归这一类。
    # 刻意不写 models——自托管端点上跑什么模型只有它自己的 /v1/models 知道，
    # 目录里写死等于骗人（上下文窗口会跟着错，压缩阈值也就跟着错）。
    "selfhosted": ProviderPreset(
        key="selfhosted",
        label="自托管",
        protocol="openai-compat",
        base_url="http://localhost:8000/v1",
        api_key_env="SELFHOSTED_API_KEY",
        api_key_required=False,
        group="custom",
        order=20,
        icon="generic",
        vendor="Self-hosted",
        model_input_mode="input",
        # 自建端点最容易遇到"非 OpenAI 协议"和"能力边界只有主人知道"，
        # 所以能力位交给用户勾、地址原样保留。
        save_policy="manual",
        show_capabilities_in_form=True,
        advanced_config_mode="optional",
    ),
}


def provider_keys() -> list[str]:
    """目录里可用的 provider 名，用于报错提示与帮助文案。"""
    return sorted(PROVIDERS)


# 供应商下拉里「自定义」那一项的哨兵值。它不是一个目录条目，而是"手填端点"
# 这条路：选中它之后 `resolve_provider` 返回 None，表单按自定义模式渲染。
CUSTOM_PROVIDER_KEY = "__custom__"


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
    这是**扁平**顺序（命令行提示、错误文案用）；设置页要的是分组顺序，见
    :func:`grouped_provider_keys`。
    """
    known = [key for key in DISPLAY_ORDER if key in PROVIDERS]
    rest = sorted(key for key in PROVIDERS if key not in DISPLAY_ORDER)
    return known + rest


def grouped_provider_keys() -> list[tuple[str, str, list[str]]]:
    """按分组给出下拉框内容：``[(组 id, 组标题, [provider key...]), ...]``。

    组内顺序是 `ProviderPreset.order`，同 order 再按 key 排——目录里两家的 order
    写重了也不会让下拉框顺序在两次启动之间跳来跳去。

    未知分组 id 不会被丢掉：它们排在已知分组之后、按字母序成组，这样新增分组
    忘了登记 `PROVIDER_GROUPS` 时只是位置难看，不会让某家供应商从界面上消失。
    """
    buckets: dict[str, list[tuple[int, str]]] = {}
    for key, preset in PROVIDERS.items():
        buckets.setdefault(preset.group, []).append((preset.order, key))
    known = [(group, label) for group, label in PROVIDER_GROUPS if group in buckets]
    extra = [(group, group_label(group)) for group in sorted(buckets) if group not in _GROUP_ORDER]
    result: list[tuple[str, str, list[str]]] = []
    for group, label in [*known, *extra]:
        keys = [key for _order, key in sorted(buckets[group], key=lambda item: (item[0], item[1]))]
        result.append((group, label, keys))
    return result


def model_options(key: str) -> list[tuple[str, ModelPreset]]:
    """该 provider 的候选模型，按"推荐优先 → order → 名字"排好。

    表单里的模型下拉直接用这个顺序：把推荐项排在前面，用户打开下拉第一眼
    看到的就是能直接用的那个，而不是按字典插入顺序碰运气。
    """
    preset = PROVIDERS.get(str(key).strip().lower())
    if preset is None:
        return []
    rows = list(preset.models.items())
    rows.sort(key=lambda item: (not item[1].recommended, item[1].order, item[0]))
    return rows


def suggested_models(key: str) -> list[str]:
    """该 provider 目录里已知的模型名，供界面的模型名输入框做候选。

    顺序跟下拉框一致（推荐优先），见 :func:`model_options`。
    """
    return [name for name, _preset in model_options(key)]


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


# 模型 ID 里的厂商词 → 官方写法。只收"大小写不能靠首字母大写猜出来"的那几家；
# 其余词走通用的 Title 规则，用户改过的显示名会覆盖这里的推断结果。
_MODEL_BRANDS = {
    "deepseek": "DeepSeek", "glm": "GLM", "qwen": "Qwen", "gpt": "GPT",
    "claude": "Claude", "kimi": "Kimi", "llama": "Llama", "gemini": "Gemini",
    "mistral": "Mistral", "hunyuan": "Hunyuan", "ernie": "ERNIE", "doubao": "Doubao",
    "moonshot": "Moonshot", "minimax": "MiniMax", "internlm": "InternLM",
    "gemma": "Gemma", "phi": "Phi", "sonnet": "Sonnet", "opus": "Opus",
    "haiku": "Haiku", "vl": "VL", "llm": "LLM", "tts": "TTS", "asr": "ASR",
    "api": "API", "id": "ID", "chatglm": "ChatGLM", "chatgpt": "ChatGPT",
    "openai": "OpenAI", "codellama": "CodeLlama", "grok": "Grok",
    "oss": "OSS", "moe": "MoE", "fp8": "FP8", "fp16": "FP16",
    "bf16": "BF16", "int8": "INT8", "int4": "INT4",
    "qwq": "QwQ", "qvq": "QVQ", "stepfun": "StepFun", "olmo": "OLMo", "dbrx": "DBRX",
}
_MODEL_BRAND_PREFIXES = tuple(sorted(_MODEL_BRANDS, key=len, reverse=True))


def humanize_model_id(model: str) -> str:
    """模型 ID → 显示名：规范大小写，保留原有分隔符。

    纯推断，只在用户没填显示名时兜底。规则刻意保守：宁可少改一个字母，
    也不要拼出一个厂商根本不这么写的名字——用户随时可以在表单里改。
    """
    text = str(model or "").strip()
    if not text:
        return ""
    # `openai/gpt-4o` 这类带命名空间的 ID 只保留模型段。
    text = text.rsplit("/", 1)[-1]

    def format_word(match: re.Match[str]) -> str:
        word = match.group()
        lowered = word.lower()
        if lowered in _MODEL_BRANDS:
            return _MODEL_BRANDS[lowered]
        # 连写的品牌与版本也保留品牌内部大小写（GLM5 / MiniMax2.5）。
        brand = next((key for key in _MODEL_BRAND_PREFIXES
                      if lowered.startswith(key) and re.fullmatch(
                          r"[vm]?\d[\w.]*", lowered[len(key):])), None)
        if brand:
            suffix = word[len(brand):]
            return _MODEL_BRANDS[brand] + suffix[:1].upper() + suffix[1:]
        if re.fullmatch(r"o\d+", lowered):
            return lowered
        if re.fullmatch(r"a\d+(?:\.\d+)?b", lowered):
            return lowered.upper()
        if word[0].isdigit():
            if re.fullmatch(r"\d+(?:\.\d+)?b", lowered):
                return lowered.upper()
            return word
        return word[:1].upper() + word[1:]

    return re.sub(r"[^-_\s]+", format_word, text)


def model_title(provider: str, model: str) -> str:
    """模型在界面上的显示名：目录声明优先，其次按 ID 推断。"""
    preset = resolve_model(provider, model)
    if preset is not None and preset.display_name:
        return preset.display_name
    return humanize_model_id(model)


def model_selector_labels(provider: str, model: str, label: str = "") -> tuple[str, str]:
    """Return a compact title and a version-aware menu title; never rewrite an API ID."""
    raw = str(model or '').strip()
    custom = str(label or '').strip()
    if custom and custom != raw:
        return custom, custom
    match = re.fullmatch(r'(.+)([-_])(\d{4}|20\d{6})', raw)
    if match:
        base, separator, revision = match.groups()
        try:
            date(int(revision[:4]) if len(revision) == 8 else 2000,
                 int(revision[-4:-2]), int(revision[-2:]))
        except ValueError:
            pass
        else:
            title = model_title(provider, base)
            return title, f'{title}{separator}{revision}'
    title = model_title(provider, raw)
    return title, title


def model_display_name(config, *, compact: bool = False) -> str:
    """Shared UI title for a configured model; configuration identifiers stay untouched."""
    labels = model_selector_labels(getattr(config, 'provider', ''),
                                   getattr(config, 'model', ''),
                                   getattr(config, 'model_label', ''))
    return labels[0 if compact else 1]


def protocol_default_capabilities(protocol: str) -> frozenset[str]:
    """协议级默认能力；未知协议回退到最保守的一组。"""
    return PROTOCOL_CAPABILITIES.get(protocol, frozenset({CAP_TOOL_USE, CAP_STREAMING}))


# ───────── 地址归一化与本地端点判定 ─────────

def _strip_suffix(path: str, suffix: str) -> str:
    """反复剥掉结尾的 ``suffix``（用户可能连着粘两遍）。"""
    lowered = path.lower()
    while lowered.endswith(suffix):
        path = path[: -len(suffix)].rstrip("/")
        lowered = path.lower()
    return path


def normalize_base_url(url: str, *, protocol: str = "openai-compat") -> str:
    """把"文档里粘来的完整对话地址"压成 SDK 需要的基址。

    各家文档给的都是完整地址（`https://x/v1/chat/completions`），而 SDK 自己会
    拼上 `/chat/completions`。直接存完整地址的结果是请求打到
    `.../chat/completions/chat/completions`，用户看到的是 404——**不是**模型名错。

    按协议各剥各的尾巴：
    - ``openai-compat``：`/chat/completions`
    - ``openai``（Responses）：`/responses`
    - ``anthropic``：`/messages`，再剥一层 `/v1`（Anthropic SDK 自带 `/v1/messages`）

    query/hash 一律丢掉：OpenAI 兼容端点的鉴权与版本都在路径或 header 里，
    真需要 query 的网关本来就不是这套协议（表单里另有"自定义协议"逃生口）。
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"}:
        return raw
    path = parts.path.rstrip("/")
    if protocol == "anthropic":
        path = _strip_suffix(path, "/messages")
        if path.lower().endswith("/v1"):
            path = path[:-3].rstrip("/")
    elif protocol == "openai":
        path = _strip_suffix(path, "/responses")
    else:
        path = _strip_suffix(path, "/chat/completions")
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


# 这些主机名永远指向本机：本地模型服务不校验 Key，是"空 Key 也能用"的唯一理由。
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"})


def is_loopback_url(url: str) -> bool:
    """端点是不是本机地址（localhost / 127.0.0.1 / [::1] / *.localhost）。"""
    try:
        host = (urlsplit(str(url or "").strip()).hostname or "").strip().lower()
    except ValueError:
        return False
    return bool(host) and (host in _LOOPBACK_HOSTS or host.endswith(".localhost"))


def infer_provider_key(base_url: str, model: str = "", vendor: str = "") -> str:
    """从已保存的配置反推它属于哪家供应商（列表行图标用）。

    保存的模型条目里没有 providerId，只有 url / vendor / model，所以按三级收敛：
    地址命中（含兼容地址）→ 多家命中时用模型名收敛 → vendor 名字匹配 → 放弃。

    地址命中多家是常态：同一家会同时挂"开放平台"和"Coding Plan"两个端点，
    而 `zhipu` 与 `glm-coding` 的地址并不相同，真正撞车的是腾讯云那几个同域网关。
    """
    target = normalize_base_url(base_url)
    if target:
        lowered = target.rstrip("/").lower()
        hits = []
        for key, preset in PROVIDERS.items():
            candidates = {preset.base_url or "", *preset.endpoint_aliases}
            for candidate in candidates:
                if candidate and normalize_base_url(candidate).rstrip("/").lower() == lowered:
                    hits.append(key)
                    break
        if len(hits) == 1:
            return hits[0]
        if hits:
            name = str(model or "").strip().lower()
            narrowed = [key for key in hits
                        if name and any(name == known or name.startswith(known)
                                        for known in PROVIDERS[key].models)]
            return (narrowed or hits)[0]
    label = str(vendor or "").strip().lower()
    if label:
        for key, preset in PROVIDERS.items():
            names = {preset.vendor.lower(), preset.label.lower(), preset.key.lower()}
            if label in names:
                return key
    return ""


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
    "CUSTOM_PROVIDER_KEY",
    "DISPLAY_ORDER",
    "KNOWN_CAPABILITIES",
    "PROTOCOL_CAPABILITIES",
    "PROVIDER_GROUPS",
    "PROVIDERS",
    "ModelPreset",
    "ProviderPreset",
    "ReasoningPreset",
    "group_label",
    "grouped_provider_keys",
    "infer_provider_key",
    "is_loopback_url",
    "model_options",
    "normalize_base_url",
    "normalize_capabilities",
    "ordered_provider_keys",
    "provider_keys",
    "protocol_default_capabilities",
    "resolve_capabilities",
    "resolve_model",
    "resolve_provider",
    "suggested_models",
]
