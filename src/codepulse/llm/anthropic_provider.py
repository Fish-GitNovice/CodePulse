"""Anthropic 协议适配器：Messages API + 流式 + thinking + 工具事件 + 错误分类。

要点：
- system 是顶层独立参数，只放会话级稳定内容并打上 cache_control（Anthropic prompt
  cache）；每轮变化的环境上下文追加在最后一条 user 消息尾部、缓存断点之后，
  它的变化不会打断已缓存的历史前缀；
- thinking 开启时按模型版本走自适应预算或固定预算；
- 流里两层分发：外层事件类型 × 内层 block 类型，thinking 累积带签名，
  tool_use 的 JSON 参数分片累积、block 结束时解析；
- 错误映射为统一业务异常（errors.py），取消语义放行。

一轮的流事件时间线（对应下面的分支）：
    message_start          ── 记下 input_tokens / 缓存命中数
    content_block_start    ── block 类型？thinking 置标志 / tool_use 发 ToolCallStart
    content_block_delta    ── text_delta→TextDelta；thinking_delta→累积+ThinkingDelta；
                              signature_delta→只累积；input_json_delta→累积+ToolCallDelta
    content_block_stop     ── thinking 发 ThinkingComplete；tool_use 解析 JSON 发 ToolCallComplete
    message_delta          ── stop_reason + 累计 output_tokens
    （流自然结束）          ── 发 StreamEnd 收尾
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
from typing import TYPE_CHECKING, Any, AsyncIterator
from urllib.parse import urlsplit

import anthropic as _anthropic
from anthropic import AsyncAnthropic
import httpx

from ..config import ProviderConfig
from . import (
    Request,
    StreamEnd,
    StreamEvent,
    TextComplete,
    TextDelta,
    ThinkingComplete,
    ThinkingDelta,
    ToolCallDelta,
    ToolCallStart,
    client_options,
    configured_max_concurrency,
    disable_redirects,
    generation_options,
    normalize_request,
    request_context,
    safe_error_text,
    sdk_client_options,
    provider_stream_items,
    stream_client,
)
from .errors import (
    AuthenticationError,
    LLMError,
    NetworkError,
    PromptTooLongError,
    RateLimitError,
    RequestTimeoutError,
    ResponseIncompleteError,
    TRANSIENT_STATUS,
    UpstreamError,
    extract_status_and_code,
    looks_like_prompt_too_long,
    parse_retry_after,
    stream_failure_kind,
)
from .serialization import build_anthropic_messages
from .tools import build_tool_definitions, complete_tool_call
from .validator import canonical_deepseek_slug, resolve_context_window
from ..reasoning import output_budget, reasoning_active, reasoning_floor, reasoning_label, reasoning_reserve

if TYPE_CHECKING:
    from ..conversation import Conversation


def _supports_adaptive_thinking(model: str) -> bool:
    """前缀匹配 + 主/次版本号检查：claude-opus/sonnet-4-6 及以后走自适应思考预算。

    用完整数字捕获而非单字符切片：避免 4-10、5-0 等版本号误判。
    """
    import re
    model = model.lower().split('/')[-1].replace('.', '-')
    match = re.match(r"^claude-(?:opus|sonnet)-(\d+)-(\d+)(?:$|-)", model)
    if not match:
        return False
    return (int(match.group(1)), int(match.group(2))) >= (4, 6)


def _mark_last_user_tail_for_cache(messages: list[dict[str, Any]]) -> None:
    """在最后一条 user 消息的尾部 block 上打缓存断点（原地修改构建产物）。

    prompt cache 的断点语义：标记处之前的内容若与前缀完全一致则命中缓存。
    历史只增不改，所以"最后一条 user 消息的尾部"是下一轮仍稳定的前缀。
    字符串 content 需要先转成 block 列表才能挂 cache_control。

    断点必须先打、动态上下文后追加（见 _append_context_tail）：上下文一旦
    进入断点之前的位置，它每轮的变化就会打断整条"工具 → system → 历史"
    缓存前缀，让全部历史按缓存写价（1.25x）重付。
    """
    for m in reversed(messages):
        if m.get("role") == "user":
            content = m["content"]
            if isinstance(content, str):
                m["content"] = [{
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }]
            elif isinstance(content, list) and content:
                # tool_result 型 user 消息：只在最后一个 block 上标记
                content[-1] = {**content[-1], "cache_control": {"type": "ephemeral"}}
            return


def _append_context_tail(messages: list[dict[str, Any]], context: str) -> None:
    """把每轮都会变的运行时上下文（环境快照、模式提醒）追加到末尾 user 消息。

    这些内容不能放进 system：Anthropic 的缓存前缀顺序是 tools → system →
    messages，system 里任何变化都会让其后整段消息历史的缓存失效。放进断点
    之后的 user 消息尾部，上下文变化只影响它自己这几百 token（走全价），
    已缓存的历史继续按 0.1x 命中。逐轮变化的内容也不落库——改的是序列化
    产物，不是会话历史。

    当末尾消息是 assistant（例如交付前修补 / 半途停顿自动续跑写入了状态句）
    时，不能把上下文挂回前一条 user 而留下 assistant 结尾（开启 thinking 时
    Anthropic 会拒收 prefill），必须追加新的 user 消息收尾。
    """
    block = {"type": "text", "text": context}
    if messages and messages[-1].get("role") == "user":
        content = messages[-1]["content"]
        if isinstance(content, str):
            messages[-1]["content"] = [{"type": "text", "text": content}, block] if content else [block]
        else:
            messages[-1]["content"] = list(content) + [block]
        return
    messages.append({"role": "user", "content": [block]})


def _fixed_thinking_budget(output_budget: int) -> int:
    """固定思考预算：给正文留一半，防止思考吃满 max_tokens 后正文被截断。

    此前的预算是 max_tokens - 1：长思考会把输出额度耗光，stop_reason 落在
    max_tokens 上，协议层按"响应不完整"报错，已生成的部分全部作废。预算是
    上限而不是目标，模型想少想可以提前收，留出一半正文空间没有质量损失。
    """
    return min(max(1024, output_budget // 2), output_budget - 1)


def _mark_last_tool_for_cache(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给最后一个 tool schema 打缓存断点。返回浅拷贝，不改动注册表里的原列表——
    tool schema 往往是模块级单例，原地改会污染其他调用。"""
    marked = [dict(t) for t in tools]
    if marked:
        marked[-1] = {**marked[-1], "cache_control": {"type": "ephemeral"}}
    return marked


@dataclass
class _StreamBlock:
    kind: str
    tool_id: str = ""
    name: str = ""
    initial: dict[str, Any] = field(default_factory=dict)
    parts: list[str] = field(default_factory=list)
    signatures: list[str] = field(default_factory=list)


class AnthropicProvider:
    def __init__(self, cfg: ProviderConfig) -> None:
        if AsyncAnthropic is _anthropic.AsyncAnthropic:
            _anth_http: Any
            try:
                import httpx2 as _anth_http
            except ImportError:
                _anth_http = httpx
            _opts = sdk_client_options(cfg, http_module=_anth_http)
        else:
            _opts = client_options(cfg)
        self._client = disable_redirects(AsyncAnthropic(
            api_key=cfg.api_key, base_url=cfg.base_url or None, **_opts
        ))
        self._endpoint_host = (urlsplit(cfg.base_url).netloc if cfg.base_url else "") or "api.anthropic.com"
        self._max_concurrency = configured_max_concurrency(cfg)
        self._model = cfg.model
        self._configured_retries = cfg.max_retries
        self._name = cfg.name
        self._connection_id = str(getattr(cfg, "connection_id", "") or cfg.name or "")
        self._thinking = reasoning_active(cfg) and not canonical_deepseek_slug(cfg.model)
        self._supports_wire_thinking_budget = self._thinking and not _supports_adaptive_thinking(self._model)
        self._max_output_tokens = output_budget(cfg)
        self._explicit_output_budget = cfg.max_output_tokens is not None
        # 思考与正文共用 max_tokens：能力档位与压缩摘要靠这两个数把额度抬回来。
        self._reasoning_active = reasoning_active(cfg)
        # 档位在构造期已经烘进 cfg（with_reasoning_level），这里只留个标签给环境块。
        self._reasoning_label = reasoning_label(cfg)
        self._reasoning_reserve = reasoning_reserve(cfg)
        self._reasoning_floor = reasoning_floor(cfg)
        self._context_window = resolve_context_window(cfg.context_window, cfg.model, cfg.protocol)
        self._capabilities = cfg.capabilities
        # 思考打开时不能同时带 temperature/top_p（Anthropic 会拒绝），在构造期就定好。
        self._gen_options = generation_options(cfg)
        self._routine_gen_options = generation_options(cfg, routine=True)

    @property
    def name(self) -> str:
        return self._name

    @property
    def freeze_midturn_tools(self) -> bool:
        """Anthropic caches tools -> system -> messages; mutating tools mid-turn busts the full cache."""
        return True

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

    async def stream(
        self,
        request: Request | "Conversation",
        system: str = "",
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        req = normalize_request(request, system, tools)
        client = stream_client(self._client, req, self._configured_retries)
        # 1. 内部消息 → Anthropic 块结构（合并连续 user、保签名）
        messages = build_anthropic_messages(req.messages, include_unsigned_thinking=
                                            bool(canonical_deepseek_slug(self._model)))
        # 2. 先在"最后一条 user 尾部"打缓存断点（下一轮前缀不变，可命中缓存）
        _mark_last_user_tail_for_cache(messages)
        # Runtime context rides after the cache breakpoint, inside the last
        # user message — changes to it must not invalidate the cached history.
        context = request_context(req)
        if context:
            _append_context_tail(messages, context)

        # 请求级覆盖优先（压缩摘要需要比 provider 默认更长的输出预算）。thinking 预算
        # 必须小于 max_tokens，所以下面统一按这个生效值推导，免得覆盖后越界被 API 拒。
        output_budget = req.max_output_tokens or self._max_output_tokens
        kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": output_budget,
            "messages": messages,
        }
        # 采样参数先铺底、结构字段后覆盖：用户 params 能调 temperature，但不能顶掉 messages。
        from ..harness_profile import is_legacy
        options = self._routine_gen_options if (req.routine_continuation and is_legacy()) else self._gen_options
        kwargs = {**options, **kwargs}
        # 3. system：顶层独立参数（与 OpenAI 系"塞 messages 首条"不同）+ 缓存断点。
        #    只放会话级稳定内容；每轮变化的上下文已在消息尾部（见 _append_context_tail）。
        system_blocks = []
        if req.system.stable:
            system_blocks.append({
                "type": "text",
                "text": req.system.stable,
                "cache_control": {"type": "ephemeral"},
            })
        if system_blocks:
            kwargs["system"] = system_blocks
        # 4. thinking：新模型使用 adaptive，老模型给固定预算（正文留一半）。
        if self._thinking:
            if _supports_adaptive_thinking(self._model):
                kwargs["thinking"] = {"type": "adaptive"}
            else:
                if output_budget <= 1024:
                    raise LLMError(
                        "思考需要 max_output_tokens 大于 1024（本次 "
                        f"{output_budget}）：请在模型设置里调大输出预算，或关闭思考。"
                    )
                budget_tokens = _fixed_thinking_budget(output_budget)
                if req.max_thinking_tokens is not None and req.max_thinking_tokens > 0:
                    budget_tokens = min(budget_tokens, max(1024, req.max_thinking_tokens))
                kwargs["thinking"] = {
                    "type": "enabled",
                    "budget_tokens": budget_tokens,
                }
        # 5. 工具 schema：浅拷贝打缓存断点（工具轮次才会用到）
        if req.tools:
            kwargs["tools"] = _mark_last_tool_for_cache(build_tool_definitions(req.tools, "anthropic"))
        from ..request_trace import record_transport

        record_transport(req, kwargs, 'anthropic')

        # Deltas may interleave. Never share an argument or signature buffer between indices.
        blocks: dict[int, _StreamBlock] = {}
        usage_in = usage_out = cache_read = cache_creation = 0
        usage_available = cache_read_available = False
        stop_reason = "end_turn"
        has_tool_calls = False
        stopped = False

        try:
            # async with：流结束 / 异常 / 取消时连接都由 SDK 自动释放
            async with client.messages.stream(**kwargs) as stream:
                from ..quota_feature import record_stream_headers_if_enabled
                record_stream_headers_if_enabled(stream, self._connection_id, self._name, include_host=False)
                async for event in provider_stream_items(stream):
                    etype = event.type
                    index = getattr(event, "index", 0)
                    if etype in {"message_start", "message_delta"}:
                        source = getattr(event, "message", None) if etype == "message_start" else event
                        usage = getattr(source, "usage", None)
                        if usage is not None:
                            usage_available = True
                            cached = getattr(usage, "cache_read_input_tokens", None)
                            cache_read_available |= cached is not None
                            usage_in = max(usage_in, getattr(usage, "input_tokens", None) or 0)
                            usage_out = max(usage_out, getattr(usage, "output_tokens", None) or 0)
                            cache_read = max(cache_read, cached or 0)
                            cache_creation = max(cache_creation, getattr(usage, "cache_creation_input_tokens", None) or 0)
                        if etype == "message_delta":
                            stop_reason = getattr(getattr(event, "delta", None), "stop_reason", None) or stop_reason
                    elif etype == "content_block_start":
                        if index in blocks:
                            raise UpstreamError("Anthropic 响应重复开启了未结束的内容块")
                        block = event.content_block
                        state = blocks[index] = _StreamBlock(block.type)
                        if block.type == "tool_use":
                            state.tool_id, state.name = block.id, block.name
                            state.initial = getattr(block, "input", None) or {}
                            yield ToolCallStart(tool_id=state.tool_id, tool_name=state.name)
                        elif block.type == "text" and getattr(block, "text", ""):
                            yield TextDelta(text=block.text)
                        elif block.type == "thinking":
                            if getattr(block, "thinking", ""):
                                state.parts.append(block.thinking)
                                yield ThinkingDelta(text=block.thinking)
                            if getattr(block, "signature", ""):
                                state.signatures.append(block.signature)
                    elif etype == "content_block_delta":
                        delta = event.delta
                        if delta is None:
                            continue
                        current = blocks.get(index)
                        if current is None:
                            raise UpstreamError("Anthropic 响应包含未知内容块的增量")
                        if current.kind == "text" and delta.type == "text_delta" and delta.text:
                            yield TextDelta(text=delta.text)
                        elif current.kind == "thinking" and delta.type == "thinking_delta" and delta.thinking:
                            current.parts.append(delta.thinking)
                            yield ThinkingDelta(text=delta.thinking)
                        elif current.kind == "thinking" and delta.type == "signature_delta" and delta.signature:
                            current.signatures.append(delta.signature)
                        elif current.kind == "tool_use" and delta.type == "input_json_delta" and delta.partial_json:
                            current.parts.append(delta.partial_json)
                            yield ToolCallDelta(text=delta.partial_json, tool_id=current.tool_id)
                    elif etype == "content_block_stop":
                        finished = blocks.pop(index, None)
                        if finished is None:
                            continue
                        if finished.kind == "thinking":
                            yield ThinkingComplete(thinking="".join(finished.parts),
                                                   signature="".join(finished.signatures))
                        elif finished.kind == "tool_use":
                            raw = "".join(finished.parts) or json.dumps(finished.initial)
                            has_tool_calls = True
                            yield complete_tool_call(finished.tool_id, finished.name, raw)
                        elif finished.kind == "text":
                            yield TextComplete()
                    elif etype == "message_stop":
                        stopped = True
                        break
            if not stopped:
                raise UpstreamError("Anthropic 响应异常断流，未收到 message_stop")
            if stop_reason == "model_context_window_exceeded":
                raise PromptTooLongError("Anthropic 请求超过上下文窗口")
            if stop_reason == "max_tokens":
                raise ResponseIncompleteError(f"Anthropic 响应不完整：{stop_reason}", usage=StreamEnd(
                    stop_reason=stop_reason, input_tokens=usage_in, output_tokens=usage_out,
                    cache_read=cache_read, cache_creation=cache_creation, cache_write=cache_creation,
                    usage_available=True, cache_read_available=cache_read_available,
                ) if usage_available else None)
            if stop_reason == "refusal":
                # Keep refusal distinguishable from normal completion for upstream UI/reporting.
                yield StreamEnd(
                    stop_reason="refusal",
                    input_tokens=usage_in,
                    output_tokens=usage_out,
                    cache_read=cache_read,
                    cache_creation=cache_creation,
                    cache_write=cache_creation,
                    usage_available=usage_available,
                    cache_read_available=cache_read_available,
                )
                return
            if blocks:
                raise UpstreamError("Anthropic 响应有未结束的内容块")
            if has_tool_calls and stop_reason == "end_turn":
                stop_reason = "tool_use"
            # 流自然结束：交出带计量的收尾事件
            yield StreamEnd(
                stop_reason=stop_reason,
                input_tokens=usage_in,
                output_tokens=usage_out,
                cache_read=cache_read,
                cache_creation=cache_creation,
                cache_write=cache_creation,
                usage_available=usage_available,
                cache_read_available=cache_read_available,
            )
        except asyncio.CancelledError:
            # 取消语义：必须放行——吞掉会破坏 asyncio 的任务取消协议。
            # 连接由上面的 async with 自动释放。
            raise
        except _anthropic.AuthenticationError as e:
            status, code = extract_status_and_code(e)
            raise AuthenticationError(f"Anthropic 认证失败：{safe_error_text(e)}", status_code=status or 401, error_code=code) from e
        except _anthropic.RateLimitError as e:
            # retry-after 头告诉上层等多久（秒）；缺失时给 None
            status, code = extract_status_and_code(e)
            raise RateLimitError(
                f"Anthropic 限流：{safe_error_text(e)}",
                retry_after=parse_retry_after(e),
                status_code=status or 429,
                error_code=code,
            ) from e
        except _anthropic.APITimeoutError as e:
            raise RequestTimeoutError(f"Anthropic 请求超时：{safe_error_text(e)}") from e
        except _anthropic.APIConnectionError as e:
            # 代理挂掉、DNS 失败等都归到这里（真实踩过：127.0.0.1:7897 代理死亡）
            raise NetworkError(f"Anthropic 连接失败：{safe_error_text(e)}") from e
        except _anthropic.APIStatusError as e:
            if looks_like_prompt_too_long(e):
                raise PromptTooLongError(f"Anthropic 请求超过上下文窗口：{safe_error_text(e)}") from e
            status, code = extract_status_and_code(e)
            if status in TRANSIENT_STATUS:
                # 529 overloading / 5xx 是瞬时故障：归 UpstreamError 让 Agent 自动重试。
                # 「会自动重试」由 Agent 在决定重试时补，provider 只说清故障本身。
                raise UpstreamError(
                    f"Anthropic 上游返回 {status}：服务暂时不可用。",
                    status_code=status,
                    error_code=code,
                    is_timeout=(status in {408, 504}),
                ) from e
            raise LLMError(f"Anthropic API 错误：{safe_error_text(e)}", status_code=status, error_code=code) from e
        except _anthropic.APIError as e:
            if looks_like_prompt_too_long(e):
                raise PromptTooLongError(f"Anthropic 请求超过上下文窗口：{safe_error_text(e)}") from e
            status, code = extract_status_and_code(e)
            kind = stream_failure_kind(e)
            if kind == "rate_limit":
                raise RateLimitError(
                    f"Anthropic 限流：{safe_error_text(e)}",
                    retry_after=parse_retry_after(e),
                    status_code=status or 429,
                    error_code=code,
                ) from e
            if kind == "upstream":
                raise UpstreamError(
                    f"Anthropic 流式上游错误：{safe_error_text(e)}",
                    status_code=status,
                    error_code=code,
                    is_timeout=(status in {408, 504} or "timeout" in code.lower()),
                ) from e
            raise LLMError(f"Anthropic API 错误：{safe_error_text(e)}", status_code=status, error_code=code) from e
        except httpx.TimeoutException as e:
            raise RequestTimeoutError(f"Anthropic 流式传输超时：{safe_error_text(e)}") from e
        except httpx.HTTPError as e:
            raise NetworkError(f"Anthropic 流式传输中断：{safe_error_text(e)}") from e
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise UpstreamError(f"流式响应解码失败：{safe_error_text(e)}") from e
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            raise LLMError(f"Anthropic 流式响应解析异常：{safe_error_text(e)}") from e
