"""OpenAI 协议适配器（Responses API）：封装 AsyncOpenAI，统一吐出事件族。

要点：
- 走 /v1/responses：input 是扁平 item 结构（serialization.build_openai_input）；
- 事件映射：output_text.delta → TextDelta，reasoning_summary_text.delta →
  ThinkingDelta，function_call 三兄弟 → ToolCall*，response.completed →
  StreamEnd（带 usage）；
- system 由调用方传入，作为 input 首条注入；
- 错误映射为统一业务异常，取消语义放行。

与 Anthropic 线的分发方式不同：Responses 的事件**自带语义类型字符串**
（event.type 直接是 "response.output_text.delta" 这种），不需要两层分发——
一层 if/elif 就能路由完。
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any, AsyncIterator
from urllib.parse import urlsplit

import httpx
import openai as _openai
from openai import AsyncOpenAI

from ..config import ProviderConfig
from ..reasoning import output_budget, reasoning_active, reasoning_floor, reasoning_label, reasoning_reserve
from . import (
    Request,
    StreamEnd,
    StreamEvent,
    TextDelta,
    TextComplete,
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
from .serialization import build_openai_input
from .tools import build_tool_definitions, complete_tool_call
from .validator import canonical_deepseek_slug, resolve_context_window

if TYPE_CHECKING:
    from ..conversation import Conversation


class OpenAIProvider:
    def __init__(self, cfg: ProviderConfig) -> None:
        # base_url 非空时覆盖官方端点——接中转站就靠它
        _opts = sdk_client_options(cfg, http_module=httpx) if AsyncOpenAI is _openai.AsyncOpenAI else client_options(cfg)
        self._client = disable_redirects(AsyncOpenAI(
            api_key=cfg.api_key, base_url=cfg.base_url or None, **_opts
        ))
        self._endpoint_host = (urlsplit(cfg.base_url).netloc if cfg.base_url else "") or "api.openai.com"
        self._max_concurrency = configured_max_concurrency(cfg)
        self._model = cfg.model
        self._configured_retries = cfg.max_retries
        self._name = cfg.name
        self._connection_id = str(getattr(cfg, "connection_id", "") or cfg.name or "")
        self._max_output_tokens = output_budget(cfg)
        self._explicit_output_budget = cfg.max_output_tokens is not None
        # 选了档位（或参数里有 effort）就是在推理，跟“显式打开思考”同等对待：
        # 之前只看 thinking=True，gpt-5.1 这类默认不思考的型号选了档位反而不请求
        # 推理摘要，界面上的“思考过程”永远是空的。
        self._thinking = reasoning_active(cfg) and not canonical_deepseek_slug(cfg.model)
        # 思考与正文共用 max_output_tokens：能力档位与压缩摘要靠这两个数把额度抬回来。
        self._reasoning_active = reasoning_active(cfg)
        # 档位在构造期已经烘进 cfg（with_reasoning_level），这里只留个标签给环境块。
        self._reasoning_label = reasoning_label(cfg)
        self._reasoning_reserve = reasoning_reserve(cfg)
        self._reasoning_floor = reasoning_floor(cfg)
        self._context_window = resolve_context_window(cfg.context_window, cfg.model, cfg.protocol)
        self._capabilities = cfg.capabilities
        self.strict_tools = cfg.strict_tools
        # 推理轮次不能同时带 temperature/top_p（Responses 会拒绝），构造期就定好。
        self._gen_options = generation_options(cfg)
        self._routine_gen_options = generation_options(cfg, routine=True)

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

    async def stream(
        self,
        request: Request | "Conversation",
        system: str = "",
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        req = normalize_request(request, system, tools)
        client = stream_client(self._client, req, self._configured_retries)
        # 1. 内部消息 → Responses 扁平 item；system 插队为第一条
        #    （Responses 没有 Anthropic 那样的顶层 system 参数）
        input_items = build_openai_input(req.messages)
        context = request_context(req)
        if context:
            # Some compatible endpoints map developer to user. System preserves
            # the instruction role across Responses implementations as well.
            input_items.append({"role": "system", "content": context})

        # 注意：Responses 的预算参数叫 max_output_tokens（Chat Completions 叫 max_tokens）
        # 请求级覆盖优先（压缩摘要需要比 provider 默认更长的输出预算）。
        kwargs: dict[str, Any] = {
            "model": self._model,
            "input": input_items,
            "max_output_tokens": req.max_output_tokens or self._max_output_tokens,
            "stream": True,
        }
        # 采样参数先铺底、结构字段后覆盖：用户 params 能调 temperature，但不能顶掉 input。
        from ..harness_profile import is_legacy
        options = self._routine_gen_options if (req.routine_continuation and is_legacy()) else self._gen_options
        kwargs = {**options, **kwargs}
        instructions = req.system.stable
        if instructions:
            kwargs["instructions"] = instructions
        if req.tools:
            kwargs["tools"] = build_tool_definitions(req.tools, "openai", strict=self.strict_tools)
        if self._thinking:
            # 只要本轮真的会推理（思考开关或 effort 档位），就请求可读的推理摘要
            # （reasoning_summary_text.delta → ThinkingDelta → 界面"思考过程"区）。
            # 部分中转站不认识该参数，可在 config.yaml 里把 thinking 关掉。
            reasoning_opts = dict(kwargs.get('reasoning') or {})
            if reasoning_opts.get('effort') != 'none':
                reasoning_opts.setdefault('summary', 'auto')
            kwargs['reasoning'] = reasoning_opts

        from ..request_trace import record_transport

        record_transport(req, kwargs, 'openai')

        usage_in = usage_out = 0
        cache_read = cache_write = 0
        usage_available = cache_read_available = False
        reasoning_tokens = 0
        reasoning_tokens_available = False
        thinking_parts: list[str] = []
        stop_reason = "end_turn"
        completed = False
        refused = False
        has_calls = False
        response_id = response_model = ''
        output_items: list[dict[str, Any]] = []
        item_call_ids: dict[str, str] = {}
        started_item_ids: set[str] = set()
        started_call_ids: set[str] = set()

        try:
            # create(stream=True) 返回 AsyncStream，逐个吐"带语义类型名"的事件
            stream = await client.responses.create(**kwargs)
            async with stream:
                from ..quota_feature import record_stream_headers_if_enabled
                record_stream_headers_if_enabled(stream, self._connection_id, self._name, include_host=False)
                async for event in provider_stream_items(stream):
                    etype = event.type
                    if etype == "response.output_text.delta":
                        if event.delta:
                            yield TextDelta(text=event.delta)
                    elif etype == "response.refusal.delta":
                        if event.delta:
                            refused = True
                            yield TextDelta(text=event.delta)
                    elif etype == "response.refusal.done":
                        if not refused and event.refusal:
                            yield TextDelta(text=event.refusal)
                        refused = True
                        yield TextComplete()
                    elif etype == "response.output_text.done":
                        yield TextComplete()
                    elif etype == "response.reasoning_summary_text.delta":
                        if event.delta:
                            thinking_parts.append(event.delta)
                            yield ThinkingDelta(text=event.delta)
                    elif etype == "response.output_item.added":
                        if getattr(event.item, "type", None) == "function_call":
                            explicit_call_id = getattr(event.item, "call_id", None) or ""
                            item_id = getattr(event.item, "id", None) or ""
                            name = getattr(event.item, "name", None) or ""
                            if item_id and explicit_call_id:
                                item_call_ids[item_id] = explicit_call_id
                            if explicit_call_id and name:
                                if item_id:
                                    started_item_ids.add(item_id)
                                started_call_ids.add(explicit_call_id)
                                yield ToolCallStart(explicit_call_id, name)
                    elif etype == "response.function_call_arguments.delta":
                        if event.delta:
                            yield ToolCallDelta(event.delta, item_call_ids.get(getattr(event, "item_id", ""), ""))
                    elif etype == "response.output_item.done":
                        item = event.item
                        dumped = item.model_dump(mode="json", exclude_none=True) if hasattr(item, "model_dump") else (dict(item) if isinstance(item, dict) else None)
                        if dumped is not None:
                            output_items.append(dumped)
                        if getattr(item, "type", None) == "function_call":
                            has_calls = True
                            item_id = getattr(item, "id", None) or ""
                            call_id = getattr(item, "call_id", None) or item_call_ids.get(item_id, "") or item_id
                            name = getattr(item, "name", None) or ""
                            arguments = getattr(item, "arguments", None) or "{}"
                            if call_id and name and item_id not in started_item_ids and call_id not in started_call_ids:
                                started_call_ids.add(call_id)
                                if item_id:
                                    started_item_ids.add(item_id)
                                yield ToolCallStart(call_id, name)
                            yield complete_tool_call(call_id, name, arguments)
                    elif etype == "response.completed":
                        completed = True
                        response_id = getattr(event.response, 'id', '') or ''
                        response_model = getattr(event.response, 'model', '') or ''
                        usage = event.response.usage
                        usage_available = usage is not None
                        # usage 对象存在但字段为 null 的中转端点也会走到这里：
                        # None 穿到锚点算术会炸整轮，与 anthropic 侧同口径兜 0。
                        usage_in = (usage.input_tokens if usage else 0) or 0
                        usage_out = (usage.output_tokens if usage else 0) or 0
                        output_details = getattr(usage, 'output_tokens_details', None)
                        reasoning_val = getattr(output_details, 'reasoning_tokens', None)
                        reasoning_tokens_available = reasoning_val is not None
                        reasoning_tokens = int(reasoning_val or 0)
                        details = getattr(usage, "input_tokens_details", None) if usage else None
                        cache_read = getattr(details, "cached_tokens", 0) or 0
                        cache_read_available = getattr(details, "cached_tokens", None) is not None
                        cache_write = getattr(details, "cache_write_tokens", 0) or 0
                        if getattr(event.response, "output", None):
                            raw_items = [
                                item.model_dump(mode="json", exclude_none=True) if hasattr(item, "model_dump") else dict(item)
                                for item in event.response.output
                                if hasattr(item, "model_dump") or isinstance(item, dict)
                            ]
                            # store=False 时服务端不持久化 reasoning item，重放无 encrypted_content
                            # 的 reasoning（仅带 rs_* id）会触发 Responses API 400。
                            if not kwargs.get("store", False):
                                raw_items = [
                                    item for item in raw_items
                                    if not (item.get("type") == "reasoning" and not item.get("encrypted_content"))
                                ]
                            output_items = raw_items
                            if not refused:
                                for item in raw_items:
                                    for part in item.get("content") or []:
                                        if isinstance(part, dict) and part.get("type") == "refusal" and part.get("refusal"):
                                            refused = True
                                            yield TextDelta(text=part["refusal"])
                        # The response is complete even if a relay keeps the SSE connection open.
                        break
                    elif etype in {"response.failed", "response.incomplete", "error"}:
                        resp = getattr(event, "response", None)
                        incomplete = getattr(resp, "incomplete_details", None)
                        reason = getattr(incomplete, "reason", None)
                        detail = getattr(resp, "error", None) or incomplete
                        text = str(detail or getattr(event, "message", ""))
                        if looks_like_prompt_too_long(text):
                            raise PromptTooLongError(f"OpenAI 请求超过上下文窗口：{text}")
                        if etype == "response.incomplete":
                            usage = getattr(resp, "usage", None)
                            details = getattr(usage, "input_tokens_details", None)
                            cached = getattr(details, "cached_tokens", None)
                            billed = StreamEnd(
                                stop_reason=reason or "length", input_tokens=getattr(usage, "input_tokens", 0) or 0,
                                output_tokens=getattr(usage, "output_tokens", 0) or 0, cache_read=cached or 0,
                                cache_read_available=cached is not None, usage_available=True, input_includes_cache=True,
                                response_model=getattr(resp, "model", "") or "",
                                response_id=getattr(resp, "id", "") or "",
                            ) if usage is not None else None
                            raise ResponseIncompleteError(
                                f"OpenAI 响应未成功完成：{etype}；{text}", usage=billed,
                                truncation_cause="" if reason in {"max_output_tokens", "length", None} else str(reason),
                            )
                        err_code = str(getattr(detail, "code", None) or getattr(event, "code", None) or "").lower()
                        lowered = f"{err_code} {text.lower()}"
                        if any(term in lowered for term in ("rate_limit", "too_many_requests")) or re.search(r"\b429\b", lowered):
                            raise RateLimitError(f"OpenAI 限流：{text}")
                        if any(term in lowered for term in (
                            "server_error", "overloaded", "service_unavailable", "bad_gateway",
                            "gateway_timeout", "timeout",
                        )) or re.search(r"\b(?:500|502|503|504|529)\b", lowered):
                            raise UpstreamError(f"OpenAI 上游暂时不可用：{text}")
                        raise LLMError(f"OpenAI 请求失败：{etype}；{text}")
            if not completed:
                raise UpstreamError("OpenAI 响应异常断流，未收到 response.completed")
            if not kwargs.get("store", False) and output_items:
                output_items = [
                    item for item in output_items
                    if not (item.get("type") == "reasoning" and not item.get("encrypted_content"))
                ]
            stop_reason = "refusal" if refused else ("tool_calls" if has_calls else "end_turn")
            # 思考块收尾：Responses 的推理摘要没有签名（也不参与回传），但上层
            # 靠 ThinkingComplete 才把这一轮的思考整块入库/折叠展示——只发
            # delta 会让"思考过程"区一直停在流式状态（兼容接口早有这一条）。
            if thinking_parts:
                yield ThinkingComplete(thinking="".join(thinking_parts))
            yield StreamEnd(
                stop_reason=stop_reason,
                input_tokens=usage_in,
                output_tokens=usage_out,
                cache_read=cache_read,
                cache_creation=cache_write,
                cache_write=cache_write,
                response_items=output_items,
                input_includes_cache=True,
                usage_available=usage_available,
                cache_read_available=cache_read_available,
                reasoning_tokens=reasoning_tokens,
                reasoning_tokens_available=reasoning_tokens_available,
                response_id=response_id,
                response_model=response_model,
            )
        except asyncio.CancelledError:
            raise  # 取消语义：让上层正常结束任务
        except _openai.AuthenticationError as e:
            status, code = extract_status_and_code(e)
            raise AuthenticationError(
                f"认证失败（端点：{self._endpoint_host}）：{safe_error_text(e)}",
                status_code=status or 401,
                error_code=code,
            ) from e
        except _openai.RateLimitError as e:
            status, code = extract_status_and_code(e)
            raise RateLimitError(
                f"接口限流（端点：{self._endpoint_host}）：{safe_error_text(e)}",
                retry_after=parse_retry_after(e),
                status_code=status or 429,
                error_code=code,
            ) from e
        except _openai.APITimeoutError as e:
            raise RequestTimeoutError(
                f"请求超时（端点：{self._endpoint_host}）：{safe_error_text(e)}"
            ) from e
        except _openai.APIConnectionError as e:
            # 本机代理死亡、DNS 失败等都归这里
            raise NetworkError(
                f"连接失败（端点：{self._endpoint_host}）：{safe_error_text(e)}"
            ) from e
        except _openai.APIStatusError as e:
            if looks_like_prompt_too_long(e):
                raise PromptTooLongError(f"请求超过上下文窗口（端点：{self._endpoint_host}）：{safe_error_text(e)}") from e
            status, code = extract_status_and_code(e)
            if status in TRANSIENT_STATUS:
                # 500/502/503/504 这类上游故障是瞬时的：归 UpstreamError（NetworkError
                # 的子类）让 Agent 自动重试，而不是当作终态失败。措辞只说清故障本身，
                # 「会自动重试」由 Agent 在决定重试时补——重试耗尽后那句承诺就是假的。
                raise UpstreamError(
                    f"上游返回 {status}（端点：{self._endpoint_host}）：服务暂时不可用。",
                    status_code=status,
                    error_code=code,
                    is_timeout=(status in {408, 504}),
                ) from e
            raise LLMError(
                f"接口错误（端点：{self._endpoint_host}）：{safe_error_text(e)}",
                status_code=status,
                error_code=code,
            ) from e
        except _openai.APIError as e:
            if looks_like_prompt_too_long(e):
                raise PromptTooLongError(f"请求超过上下文窗口（端点：{self._endpoint_host}）：{safe_error_text(e)}") from e
            status, code = extract_status_and_code(e)
            kind = stream_failure_kind(e)
            if kind == "rate_limit":
                raise RateLimitError(
                    f"接口限流（端点：{self._endpoint_host}）：{safe_error_text(e)}",
                    retry_after=parse_retry_after(e),
                    status_code=status or 429,
                    error_code=code,
                ) from e
            if kind == "upstream":
                raise UpstreamError(
                    f"流式上游错误（端点：{self._endpoint_host}）：{safe_error_text(e)}",
                    status_code=status,
                    error_code=code,
                    is_timeout=(status in {408, 504} or "timeout" in code.lower()),
                ) from e
            raise LLMError(
                f"接口错误（端点：{self._endpoint_host}）：{safe_error_text(e)}",
                status_code=status,
                error_code=code,
            ) from e
        except httpx.TimeoutException as e:
            raise RequestTimeoutError(
                f"流式传输超时（端点：{self._endpoint_host}）：{safe_error_text(e)}"
            ) from e
        except httpx.HTTPError as e:
            raise NetworkError(
                f"流式传输中断（端点：{self._endpoint_host}）：{safe_error_text(e)}"
            ) from e
        except UnicodeDecodeError as e:
            raise UpstreamError(f"流式响应解码失败：{safe_error_text(e)}") from e
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            raise LLMError(
                f"流式响应解析异常（端点：{self._endpoint_host}）：{safe_error_text(e)}"
            ) from e
