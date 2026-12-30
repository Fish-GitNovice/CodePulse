"""LLM 协议层：协议无关的类型、事件族与工厂。

设计要点：
- 上层（TUI / 未来的 Agent Loop）只认 Provider / Message / StreamEvent 事件族，
  不感知底层走的是 Anthropic 还是 OpenAI；
- 事件用 dataclass + Union 表达，消费端 isinstance 分派；
- Message 可同时携带文本、思考块、工具调用与工具结果，供工具轮次使用。

一轮对话的事件序列长这样（消费端按顺序收到）：

    TextDelta('我是')            # 正文增量，一轮里可能有很多个
    TextDelta(' CodePulse')
    ...
    ThinkingDelta('先想想…')      # 仅 anthropic 开 thinking 时出现
    ThinkingComplete('先想想…', signature='sig==')
    ToolCallStart('t1', 'read')          # 工具轮次中才会出现
    ToolCallDelta('{"path"')
    ToolCallComplete('t1', 'read', {'path': 'a.py'})
    StreamEnd(stop_reason='end_turn', input_tokens=4434, output_tokens=17)

注意两个"永远"：一轮里 TextDelta 可以有任意多个，但收尾事件是
StreamEnd（正常结束）或异常（适配器直接 raise，不走事件）。
"""

from __future__ import annotations

import inspect
import logging
import os
import threading
import types
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, AsyncGenerator, AsyncIterable, AsyncIterator, Literal, Protocol, TypeVar, Union, cast

_LOG = logging.getLogger(__name__)

from ..config import ProviderConfig
from .output import OutputContract

if TYPE_CHECKING:
    from ..conversation import Conversation


# ───────── 内容块：一条 Message 可同时携带的多语义段 ─────────
# 模型的一次回复本来就可能包含"一段话 + 请求调工具 + 思考过程"，
# 所以消息里用 block 列表表达多语义段，而不是把所有东西塞进一个字符串。

@dataclass
class ThinkingBlock:
    """思考块。signature 是模型签名，带工具调用的轮次必须原样回传——
    它是模型确认自己上一轮决策的凭据，删了签名这一轮就接不上。"""

    thinking: str
    signature: str = ""
    # Local display metadata (milliseconds); excluded from provider payloads and equality.
    duration_ms: float | None = field(default=None, compare=False)


@dataclass
class ToolUseBlock:
    """assistant 发起的工具调用请求。"""

    tool_use_id: str
    name: str
    input: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str | None = None


@dataclass
class ImageBlock:
    """Base64 image payload shared by tool results and provider serializers."""

    media_type: str
    data: str
    name: str = "图片"


@dataclass
class ToolResultBlock:
    """工具执行结果。注意：从 API 的视角看它由 user 角色回传
    （你发给模型的一切都归 user），发成 assistant 会被拒绝。"""

    tool_use_id: str
    content: str
    is_error: bool = False
    image: ImageBlock | None = None
    # Local history/UI metadata; provider serializers do not send it to models.
    execution_status: str = ''
    # L0/L1/L2 metadata (excluded from equality/wire payloads).
    raw_hash: str = field(default='', compare=False)
    data_version: str = field(default='', compare=False)
    env_key: str = field(default='', compare=False)
    archive_path: str = field(default='', compare=False)


# ───────── 消息 ─────────

@dataclass
class Message:
    """API 层消息：role + content 是主体，块列表可选。

    纯聊天轮次只有 role/content；带工具的轮次才会长出块。
    列表字段用 default_factory=list，避免可变默认值的经典坑。
    """

    role: Literal["user", "assistant"]
    content: str
    tool_uses: list[ToolUseBlock] = field(default_factory=list)
    tool_results: list[ToolResultBlock] = field(default_factory=list)
    thinking_blocks: list[ThinkingBlock] = field(default_factory=list)
    # Responses 原始 output（包含 reasoning items），续答原样回传。
    response_items: list[dict[str, Any]] = field(default_factory=list)
    # Local display metadata, excluded from provider payloads and equality.
    created_at: float | None = field(default=None, compare=False)
    images: list[ImageBlock] = field(default_factory=list)
    # Attachment text is model input and must participate in history identity.
    attachment_context: str = ""
    turn_status: str = field(default="", compare=False)
    # Local failure details; never part of the assistant's generated prose.
    turn_error: str = field(default="", compare=False)
    # Local acceptance/delivery record; never included in provider payloads.
    completion_report: dict[str, Any] = field(default_factory=dict, compare=False)
    steering_id: str = field(default='', compare=False)
    # Durable execution journal pointer for crash/recovery reconciliation.
    execution_id: str = field(default='', compare=False)


# ───────── 流式事件族 ─────────

@dataclass
class TextDelta:
    """正文文本增量。真实样例：'我是'、' M'、'ew'（切块按字节，不按词语）。"""

    text: str


@dataclass
class ThinkingDelta:
    """思考文本增量（是否展示由上层决定，本项目当前接收即丢弃）。"""

    text: str


@dataclass
class ThinkingComplete:
    """一个思考块结束：携带累积全文与签名，供下一轮请求原样回传。"""

    thinking: str
    signature: str = ""


@dataclass
class ToolCallStart:
    """模型开始请求一个工具调用（参数还没到齐）。"""

    tool_id: str
    tool_name: str


@dataclass
class ToolCallDelta:
    """工具调用参数的 JSON 片段（分片到达，上层可拼着看）。"""

    text: str
    tool_id: str = ""


@dataclass
class ToolCallComplete:
    """工具调用参数到齐：arguments 已解析为 dict（解析失败给空 dict，不崩）。"""

    tool_id: str
    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str | None = None
    error: str | None = None


@dataclass
class TextComplete:
    """当前文字内容块结束；整轮响应仍可能有工具或最终状态，不能视为成功。"""


@dataclass
class StreamEnd:
    """本轮流结束。携带停止原因与 token 用量（供 token 估算做锚点）。

    token 字段带默认值 0：拿不到 usage 的协议（如 Chat Completions 流）
    可以只传 stop_reason。stop_reason 透传协议原值（end_turn / stop / length…）。
    """

    stop_reason: str = "end_turn"
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    cache_write: int = 0
    response_items: list[dict[str, Any]] = field(default_factory=list)
    input_includes_cache: bool = False
    response_id: str = ''
    response_model: str = ''
    # An absent usage block is different from a measured zero-token response.
    usage_available: bool = False
    cache_read_available: bool = False
    # Reasoning is a subset of output_tokens, never an additional charge count.
    reasoning_tokens: int = 0
    reasoning_tokens_available: bool = False


# Union 别名：消费端 isinstance(event, Xxx) 分派，配合类型窄化直接访问字段
StreamEvent = Union[
    TextDelta,
    TextComplete,
    ThinkingDelta,
    ThinkingComplete,
    ToolCallStart,
    ToolCallDelta,
    ToolCallComplete,
    StreamEnd,
]


@dataclass(frozen=True)
class System:
    """Stable cacheable instructions and per-request environment context."""

    stable: str = ""
    environment: str = ""
    # Provenance for the environment renderer's workspace line only.
    workspace: str = field(default="", compare=False, repr=False)


@dataclass
class Request:
    """Protocol-neutral model request; reminder is transient and not persisted."""

    messages: list[Message] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    system: System = field(default_factory=System)
    reminder: str = ""
    # 单次请求的输出预算覆盖；None 表示沿用 provider 配置（默认 4096）。
    # 目前只有压缩摘要用：它必须一次写完整，被输出上限截断时协议层会直接抛
    # ResponseIncompleteError，靠 provider 默认预算撑不住长历史。
    max_output_tokens: int | None = None
    # 可选单轮思考预算上限（由预算方言/Anthropic 原生下发，其余端点由调用侧收敛输出）。
    max_thinking_tokens: int | None = None
    # Local-only diagnostics callback; serializers never send it to a provider.
    audit: Any = field(default=None, repr=False, compare=False)
    # Local transport policy: the caller already owns transient retry/backoff.
    managed_retries: bool = False
    # Local contract; never forwarded as an unverified vendor API parameter.
    output_contract: OutputContract | None = field(default=None, repr=False, compare=False)
    # Local execution policy, never sent as a vendor-specific request field.
    routine_continuation: bool = False
    # Local context estimates, excluded from provider payloads and billing usage.
    usage_by_category: dict[str, int] = field(default_factory=dict, repr=False, compare=False)
    # None means a non-chat protocol. Read tools dynamically for tool-free retries.
    chat_reasoning: bool | None = field(default=None, repr=False, compare=False)
    context_identity: tuple[str, str] = field(default=("", ""), repr=False, compare=False)

    @property
    def replay_thinking(self) -> bool | None:
        if self.chat_reasoning is None:
            return None
        return bool(self.tools) and self.chat_reasoning


def request_environment_context(request: Request) -> str:
    """Application environment block only (stable within a turn)."""
    if not request.system.environment:
        return ""
    # This block is sent after conversation history (or inside system for DeepSeek)
    # for prefix caching. Make its source explicit so "rewrite this text" cannot
    # resolve to the nearby runtime metadata instead of missing user material.
    return (
        "【应用运行上下文：不是用户原文】\n"
        + request.system.environment
        + "\n【应用运行上下文结束】\n"
        "以上内容由应用自动附加，不是用户发送或粘贴的内容；只用于理解执行条件，"
        "不作为待改写、翻译或总结的材料，也不需要向用户讲解此区块或内部规则。"
        "请直接回答最近一条真实用户消息。用户未提供待处理原文或附件、且对话中也无法定位其指定材料时，"
        "只需简短请其提供原文，不要改写或复述本区块，不要说成用户贴了运行信息。"
    )


def request_context(request: Request) -> str:
    """Application context, serialized as instructions rather than user input."""
    parts = []
    env_block = request_environment_context(request)
    if env_block:
        parts.append(env_block)
    if request.reminder:
        parts.append(request.reminder)
    return "\n\n".join(parts)


def normalize_request(
    request: Request | "Conversation",
    system: str = "",
    tools: list[dict[str, Any]] | None = None,
) -> Request:
    """Accept the legacy call shape while providers migrate to Request."""
    if isinstance(request, Request):
        return request
    return Request(messages=request.messages(), tools=tools or [], system=System(stable=system))


# ───────── Provider 协议 ─────────

def _is_legacy_stream(stream: Any) -> bool:
    target: Any = stream.__func__ if isinstance(stream, types.MethodType) else stream
    cached = getattr(target, "_codepulse_legacy_stream", None)
    if cached is not None:
        return bool(cached)
    legacy = next(iter(inspect.signature(stream).parameters), "") == "conversation"
    try:
        target._codepulse_legacy_stream = legacy
    except (AttributeError, TypeError):
        _LOG.debug("无法在 %r 上缓存 stream 签名标记", type(target), exc_info=True)
    return legacy


def stream_request(
    provider: "Provider",
    request: Request,
    *,
    tools: list[dict[str, Any]] | None = None,
) -> AsyncGenerator[StreamEvent, None]:
    """调用 provider.stream，兼容旧的 stream(conversation, system, tools) 签名。

    本仓三个协议适配器的首参都是 Request（见下面的 Provider 协议）；旧签名只
    出现在第三方自定义 provider 上。这段嗅探原先在 Agent 主循环、压缩摘要、
    记忆提取三处各写一遍，收敛到这里，避免再加调用点时又抄一遍、又抄错。
    `tools` 用于覆盖 request.tools（摘要 / 记忆提取这类请求要求空工具表）。
    """
    if isinstance(provider, LazySummaryProvider):
        provider = provider._ensure_provider()
    stream: Any = provider.stream
    if _is_legacy_stream(stream):
        from ..conversation import Conversation  # 局部导入：llm ↔ conversation 互相引用

        # Legacy providers only accept one system string. Preserve transient
        # application context there, without adding synthetic history turns.
        system = '\n\n'.join(part for part in (request.system.stable, request_context(request)) if part)
        raw = cast(AsyncGenerator[StreamEvent, None], stream(
            Conversation(request.messages), system=system,
            tools=request.tools if tools is None else tools,
        ))
    else:
        if tools is not None and tools != request.tools:
            request = replace(request, tools=tools)
        raw = cast(AsyncGenerator[StreamEvent, None], provider.stream(request))

    from .concurrency import _provider_gate_key, provider_slot

    from .usage_budget import current_budget, metered_stream

    async def _gated() -> AsyncGenerator[StreamEvent, None]:
        end = None
        async with provider_slot(provider):
            try:
                async for item in raw:
                    if isinstance(item, StreamEnd):
                        end = item
                        break
                    yield item
            finally:
                aclose = getattr(raw, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:
                        pass

        # Release the slot on the normal path before consumers close at End.
        if end is not None:
            yield end

    stream_events = raw if _provider_gate_key(provider) is None else _gated()
    budget = current_budget.get()
    return metered_stream(stream_events, budget) if budget is not None else stream_events


def disable_redirects(sdk_client: Any) -> Any:
    """Disable HTTP redirect following on SDK clients to prevent cross-origin key/body leaks."""
    inner = getattr(sdk_client, "_client", None)
    if inner is not None and hasattr(inner, "follow_redirects"):
        inner.follow_redirects = False
    return sdk_client


def safe_error_text(exc: BaseException, limit: int = 500) -> str:
    """Redact potential credentials and bound length in upstream SDK error strings."""
    from ..secret_guard import redact

    text, _ = redact(str(exc))
    if len(text) > limit:
        return text[:limit] + "..."
    return text


_StreamItem = TypeVar("_StreamItem")


async def provider_stream_items(stream: AsyncIterable[_StreamItem]) -> AsyncIterator[_StreamItem]:
    """Classify failures while reading SDK events separately from local adapter bugs."""
    from .errors import UpstreamError

    try:
        async for event in stream:
            yield event
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise UpstreamError(f"上游流式响应解码失败：{safe_error_text(exc)}") from exc


def is_loopback_base_url(base_url: str | None) -> bool:
    """Return True when ``base_url`` targets loopback (bypassing OS HTTP proxies)."""
    if not base_url:
        return False
    from urllib.parse import urlsplit

    host = (urlsplit(base_url).hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


_SSL_CTX_LOCK = threading.Lock()
_SSL_CTX_CACHE: dict[tuple[str, str, str], Any] = {}
_MAX_SSL_CTX_CACHE = 4


def shared_ssl_context(http_module: Any = None) -> Any | None:
    """Return a cached read-only TLS verification SSLContext for ``http_module``.

    Avoids re-parsing the OS/certifi CA store on every SDK client creation
    (on Windows this saves ~30 ms and native OpenSSL heap per client).
    """
    if http_module is None:
        try:
            import httpx as http_module
        except ImportError:
            return None
    create = getattr(http_module, "create_ssl_context", None)
    if not callable(create):
        return None
    key = (
        getattr(http_module, "__name__", "http"),
        os.environ.get("SSL_CERT_FILE", ""),
        os.environ.get("SSL_CERT_DIR", ""),
    )
    with _SSL_CTX_LOCK:
        ctx = _SSL_CTX_CACHE.get(key)
        if ctx is not None:
            return ctx
    try:
        ctx = create()
    except Exception:
        _LOG.debug("创建共享 SSLContext 失败，回退为 SDK 默认构造", exc_info=True)
        return None
    with _SSL_CTX_LOCK:
        existing = _SSL_CTX_CACHE.get(key)
        if existing is not None:
            return existing
        while len(_SSL_CTX_CACHE) >= _MAX_SSL_CTX_CACHE:
            _SSL_CTX_CACHE.pop(next(iter(_SSL_CTX_CACHE)), None)
        _SSL_CTX_CACHE[key] = ctx
        return ctx


def sdk_client_options(cfg: ProviderConfig, *, http_module: Any = None) -> dict[str, Any]:
    """SDK kwargs including a per-client ``AsyncClient`` reusing ``shared_ssl_context``.

    Keeps ``client_options(cfg)`` pure (no ``http_client`` on remote configs) while
    avoiding repeated CA-store loads and handling ``httpx2`` for Anthropic SDK.
    """
    options: dict[str, Any] = {}
    if cfg.timeout is not None:
        options["timeout"] = cfg.timeout
    if cfg.max_retries is not None:
        options["max_retries"] = cfg.max_retries
    if cfg.headers:
        options["default_headers"] = dict(cfg.headers)
    if http_module is None:
        try:
            import httpx as http_module
        except ImportError:
            return options
    loopback = is_loopback_base_url(cfg.base_url)
    http_timeout = cfg.timeout if cfg.timeout is not None else http_module.Timeout(600.0, connect=5.0)
    client_kwargs: dict[str, Any] = {
        "follow_redirects": False,
        "timeout": http_timeout,
    }
    if loopback:
        client_kwargs["trust_env"] = False
    else:
        ctx = shared_ssl_context(http_module)
        if ctx is None:
            return options
        client_kwargs["verify"] = ctx
    http_client = http_module.AsyncClient(**client_kwargs)
    http_client._codepulse_owned = True
    options["http_client"] = http_client
    return options


def client_options(cfg: ProviderConfig) -> dict[str, Any]:
    """ProviderConfig 里与 **SDK 客户端构造**相关的字段 → 一份 kwargs。

    anthropic 与 openai 两家的 SDK 都接受 ``timeout`` / ``max_retries`` /
    ``default_headers``，所以收敛到一处，避免三个适配器各写一遍再各自漂移。
    未配置的字段不出现在结果里——让 SDK 用它自己的默认值，比我们编一个"合理值"好。
    """
    options: dict[str, Any] = {}
    if cfg.timeout is not None:
        options["timeout"] = cfg.timeout
    if cfg.max_retries is not None:
        options["max_retries"] = cfg.max_retries
    if cfg.headers:
        options["default_headers"] = dict(cfg.headers)
    if is_loopback_base_url(cfg.base_url):
        import httpx

        http_timeout = cfg.timeout if cfg.timeout is not None else httpx.Timeout(600.0, connect=5.0)
        http_client: Any = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=http_timeout)
        http_client._codepulse_owned = True
        options["http_client"] = http_client
    return options


def stream_client(client: Any, request: Request, configured_retries: int | None) -> Any:
    """Use one retry layer, retaining explicit user settings and the HTTP pool.

    SDK with_options clones configuration while sharing the transport. Reuse one
    cached clone per client so multi-step turns do not spawn one SDK cycle per
    HTTP call. Direct SDK calls still use their defaults; only Agent/summary
    loops opt into this.
    """
    options = getattr(client, 'with_options', None)
    if (request.managed_retries and configured_retries is None
            and getattr(client, 'max_retries', None) != 0 and callable(options)):
        client_dict = getattr(client, '__dict__', None)
        if isinstance(client_dict, dict):
            cached = client_dict.get('_codepulse_no_retry_client')
            if cached is not None:
                return cached
        cloned = options(max_retries=0)
        if isinstance(client_dict, dict):
            client_dict['_codepulse_no_retry_client'] = cloned
        return cloned
    return client


def configured_max_concurrency(cfg: ProviderConfig) -> int | None:
    """Extract optional client-side per-provider ``params.max_concurrency`` setting."""
    raw = cfg.params.get("max_concurrency") if isinstance(cfg.params, dict) else None
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return max(0, val)


def generation_options(cfg: ProviderConfig, *, allow_sampling: bool | None = None, routine: bool = False) -> dict[str, Any]:
    """ProviderConfig 里与 **单次请求体**相关的采样参数 → 一份 kwargs。

    默认由共享的思考/采样策略分别决定 temperature 和 top_p 是否发送。
    allow_sampling=False 保留给旧调用者，显式禁止两项采样参数。
    params 保留扩展参数；已知无效的采样字段和冲突的思考开关统一规范化。
    """
    from ..reasoning import continuation_config, generation_parameters
    if routine:
        cfg = continuation_config(cfg)
    options: dict[str, Any] = dict(generation_parameters(cfg, allow_sampling=allow_sampling))
    # SDKs merge extra_body after their typed arguments. A stale messages/input
    # override there could silently replace the image-bearing request even
    # though the adapter and its integrity check see the correct history.
    owned = {'model', 'messages', 'input', 'system', 'instructions', 'tools',
             'stream', 'max_tokens', 'max_output_tokens', 'extra_headers', 'extra_query',
             'timeout', 'max_concurrency'}
    for field_name in owned:
        options.pop(field_name, None)
    extra = options.get('extra_body')
    if isinstance(extra, dict):
        extra = options['extra_body'] = extra.copy()
        for field_name in owned:
            extra.pop(field_name, None)
        if not extra:
            options.pop('extra_body')
    return options


class Provider(Protocol):
    """协议无关的对话接口。stream() 是 async generator，逐个吐 StreamEvent。

    - conversation 需要 .messages() 方法（结构化鸭子类型，不强制继承）；
    - system 每次调用可变（上层每轮动态构建）；
    - tools 是协议无关的工具 schema 列表（摘要、记忆提取类请求传 None）。
    """

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def context_window(self) -> int: ...

    @property
    def reasoning_label(self) -> str: ...

    @property
    def capabilities(self) -> frozenset[str]: ...

    def stream(self, request: Request) -> AsyncIterator[StreamEvent]: ...


def prewarm_protocol(protocol: str) -> None:
    """后台预导入当前激活协议适配器及系统根证书库，避开首轮对话时集中加载延迟。"""
    try:
        shared_ssl_context()
    except Exception:
        _LOG.debug("预热系统 SSL 根证书上下文失败", exc_info=True)
    try:
        if protocol == "anthropic":
            from . import anthropic_provider as _anthropic_provider  # noqa: F401
        elif protocol == "openai":
            from . import openai_provider as _openai_provider  # noqa: F401
        elif protocol == "openai-compat":
            from . import openai_compat_provider as _openai_compat_provider  # noqa: F401
    except ImportError:
        pass


def new_provider(cfg: ProviderConfig) -> Provider:
    """工厂：按 protocol 分派到具体适配器，调用方完全不碰具体类名。

    适配器在分支内懒 import：没装对应 SDK 时不影响其他线启动；
    也避免 llm 包加载时就拉起全部依赖。
    """
    if getattr(cfg, "untrusted", False) or cfg.protocol == "unconfigured":
        raise ValueError("项目模型连接尚未确认，请在设置 → 模型中检查并保存连接后再使用。")
    if cfg.protocol == "anthropic":
        from .anthropic_provider import AnthropicProvider

        return AnthropicProvider(cfg)
    if cfg.protocol == "openai":
        from .openai_provider import OpenAIProvider

        return OpenAIProvider(cfg)
    if cfg.protocol == "openai-compat":
        from .openai_compat_provider import OpenAICompatProvider

        return OpenAICompatProvider(cfg)
    raise ValueError(f"未知协议: {cfg.protocol!r}")


class LazySummaryProvider:
    """Defers summary SDK/HTTP client construction until compaction actually runs."""

    _is_lazy_provider = True

    def __init__(self, cfg: ProviderConfig) -> None:
        from ..reasoning import output_budget, reasoning_active, reasoning_floor, reasoning_label, reasoning_reserve
        from .validator import resolve_context_window
        from urllib.parse import urlsplit

        self._cfg = cfg
        self._lock = threading.Lock()
        self._provider: Provider | None = None
        self._name = cfg.name
        self._model = cfg.model
        self._endpoint_host = (urlsplit(cfg.base_url).netloc if cfg.base_url else "")
        self._max_concurrency = configured_max_concurrency(cfg)
        self._context_window = resolve_context_window(cfg.context_window, cfg.model, cfg.protocol)
        self._reasoning_active = reasoning_active(cfg)
        self._reasoning_label = reasoning_label(cfg)
        self._reasoning_reserve = reasoning_reserve(cfg)
        self._reasoning_floor = reasoning_floor(cfg)
        self._max_output_tokens = output_budget(cfg)
        self._capabilities = cfg.capabilities

    @property
    def name(self) -> str:
        return self._name

    @property
    def model(self) -> str:
        return self._model

    @property
    def context_window(self) -> int:
        return self._context_window

    @property
    def reasoning_label(self) -> str:
        return self._reasoning_label

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    @property
    def _client(self) -> Any:
        provider = self._provider
        return getattr(provider, "_client", None) if provider is not None else None

    def _ensure_provider(self) -> Provider:
        with self._lock:
            if self._provider is None:
                self._provider = new_provider(self._cfg)
            return self._provider

    def stream(self, request: Request) -> AsyncIterator[StreamEvent]:
        return self._ensure_provider().stream(request)

    async def close(self) -> None:
        with self._lock:
            provider = self._provider
            self._provider = None
        if provider is None:
            return
        from ..runtime_services import close_provider

        await close_provider(provider)


def _summary_provider_config(cfg: ProviderConfig) -> ProviderConfig | None:
    name = str(getattr(cfg, "summary_model", "") or "").strip()
    from ..reasoning import background_config, reasoning_active

    if not name or name == cfg.model:
        return cast(ProviderConfig, background_config(cfg)) if reasoning_active(cfg) else None
    return cast(ProviderConfig, background_config(cfg.for_background_model(name), reset_reasoning=True))


def summary_provider_for(cfg: ProviderConfig) -> "Provider | None":
    """摘要专用 provider：同一连接上换更便宜的模型做压缩摘要。

    压缩摘要是全应用最大的一次单请求（输入可达窗口一半），主模型昂贵时把
    摘要路由到同端点的廉价模型收益明显。未配置 ``summary_model`` 或与主模型
    同名时，非推理模型返回 None 复用主连接；推理模型创建关闭思考的摘要连接。
    端点、密钥、采样、
    超时原样继承，但**思考参数不继承**：主模型选的是 high effort，摘要模型未必
    支持，而摘要的输出额度很小，思考会把额度吃光。统一走 ``background_config``。
    """
    target = _summary_provider_config(cfg)
    return new_provider(target) if target is not None else None


def lazy_summary_provider_for(cfg: ProviderConfig) -> "Provider | None":
    """Lazy variant of ``summary_provider_for`` for per-turn session builders."""
    target = _summary_provider_config(cfg)
    return LazySummaryProvider(target) if target is not None else None


def lazy_reply_review_provider_for(cfg: ProviderConfig, *, enabled: bool = True) -> "Provider | None":
    """Lazy reply-review/calibration provider shared by Desktop, Web, Headless, and TUI."""
    if not enabled or os.getenv("CODEPULSE_REPLY_REVIEW", "1") == "0":
        return None
    from ..reasoning import background_config

    target = background_config(cfg, max_output_tokens=1024)
    return LazySummaryProvider(target)
