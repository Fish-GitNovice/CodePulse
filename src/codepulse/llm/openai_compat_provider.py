"""OpenAI 兼容协议适配器（Chat Completions）：各类中转/兼容端点的通用方言。

与 openai_provider（Responses API）的差异：
- 请求体是 messages 结构（serialization.build_chat_completion_messages），
  system 作为首条消息注入；
- 接收兼容端点的 reasoning_content；DeepSeek 工具请求完整回传思考上下文；
- usage 依赖中转端点自己附带（部分端点不带）：拿不到时字段为 0，
  Conversation 的 token 估算会回退到纯字符估算。
"""

from __future__ import annotations

import asyncio
import json
import os
from uuid import uuid4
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
    ThinkingComplete,
    ThinkingDelta,
    ToolCallStart,
    ToolCallDelta,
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
from .serialization import build_chat_completion_messages
from .tools import build_tool_definitions, complete_tool_call
from .validator import canonical_deepseek_slug, resolve_context_window

if TYPE_CHECKING:
    from ..conversation import Conversation


class OpenAICompatProvider:
    def __init__(self, cfg: ProviderConfig) -> None:
        _opts = sdk_client_options(cfg, http_module=httpx) if AsyncOpenAI is _openai.AsyncOpenAI else client_options(cfg)
        self._client = disable_redirects(AsyncOpenAI(
            api_key=cfg.api_key, base_url=cfg.base_url or None, **_opts
        ))
        self._endpoint_host = (urlsplit(cfg.base_url).netloc if cfg.base_url else "") or "api.openai.com"
        self._max_concurrency = configured_max_concurrency(cfg)
        self._default_openai_endpoint = not bool(cfg.base_url)
        self._model = cfg.model
        self._configured_retries = cfg.max_retries
        self._name = cfg.name
        self._connection_id = str(getattr(cfg, "connection_id", "") or cfg.name or "")
        self._max_output_tokens = output_budget(cfg)
        self._explicit_output_budget = cfg.max_output_tokens is not None
        # DashScope's dated snapshot documents 384 Ki output. Do not infer
        # the same capacity for similarly named models on other relays.
        self.retry_output_ceiling = (
            393_216 if self._endpoint_host == "dashscope.aliyuncs.com"
            and cfg.model == "deepseek-v4.1-flash-1214" else None
        )
        # 思考与正文共用 max_tokens：能力档位与压缩摘要靠这两个数把额度抬回来。
        self._reasoning_active = reasoning_active(cfg)
        # 档位在构造期已经烘进 cfg（with_reasoning_level），这里只留个标签给环境块。
        self._reasoning_label = reasoning_label(cfg)
        self._reasoning_reserve = reasoning_reserve(cfg)
        self._reasoning_floor = reasoning_floor(cfg)
        self._context_window = resolve_context_window(cfg.context_window, cfg.model, cfg.protocol)
        self._capabilities = cfg.capabilities
        self.strict_tools = cfg.strict_tools
        if cfg.prompt_cache not in {'auto', 'ephemeral'}:
            raise ValueError('prompt_cache must be auto or ephemeral')
        self._prompt_cache = cfg.prompt_cache
        self._auto_stream_usage = 'stream_options' not in cfg.params
        self._stream_usage_supported = True
        # Reasoning models can reject sampling overrides while thinking.
        self._gen_options = generation_options(cfg)
        from ..reasoning import sampling_policy
        policy = sampling_policy(cfg)
        self._sampling_changes = {}
        for key in ("temperature", "top_p"):
            requested = cfg.params.get(key, getattr(cfg, key, None))
            actual = self._gen_options.get(key)
            if requested is not None and requested != actual:
                self._sampling_changes[key] = {"requested": requested, "effective": actual}
        self._sampling_reason = policy.reason
        self._routine_gen_options = generation_options(cfg, routine=True)

    @property
    def name(self) -> str:
        return self._name

    @property
    def model(self) -> str:
        return self._model

    @property
    def chat_reasoning(self) -> bool:
        return bool(canonical_deepseek_slug(self._model))

    @property
    def cache_guided_instructions(self) -> bool:
        """Use the stable locally authored prefix for DeepSeek tool requests."""
        slug = canonical_deepseek_slug(self._model)
        return self._prompt_cache == "auto" and bool(slug)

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
        # 1. 内部消息 → Chat Completions 结构，system 插队为首条消息
        #    （该协议没有独立 system 参数，和 Responses 不同）
        messages = build_chat_completion_messages(
            req.messages,
            include_reasoning=bool(req.tools) and self.chat_reasoning and req.chat_reasoning is not False,
            strip_old_reasoning=True,
        )
        context = request_context(req)
        context_role = os.getenv("CODEPULSE_CONTEXT_ROLE", "auto").strip().lower()
        if context_role not in {"auto", "system", "user"}:
            raise ValueError("CODEPULSE_CONTEXT_ROLE must be auto, system or user")
        # Metadata belongs to the application. Never splice it into user
        # input or tool data, even when that could improve prefix reuse.
        in_system = context_role == "system" or (context_role == "auto" and self.chat_reasoning)
        system_tail = context if in_system else ""
        stable = req.system.stable
        if system_tail and in_system:
            stable = "\n\n".join(filter(None, (stable, system_tail)))
        if stable:
            content: Any = stable
            if self._prompt_cache == 'ephemeral':
                content = []
                if req.system.stable:
                    content.append({'type': 'text', 'text': req.system.stable,
                                    'cache_control': {'type': 'ephemeral'}})
                if system_tail and in_system:
                    content.append({'type': 'text', 'text': system_tail})
            messages.insert(0, {"role": "system", "content": content})
        if context and not in_system:
            messages.append({"role": "user", "content": context})

        # 注意：这里的预算参数叫 max_tokens（Responses API 叫 max_output_tokens）
        # 请求级覆盖优先（压缩摘要需要比 provider 默认更长的输出预算）。
        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "max_tokens": req.max_output_tokens or self._max_output_tokens,
            "stream": True,
        }
        # 采样参数先铺底、结构字段后覆盖：用户 params 能调 temperature，但不能顶掉 messages。
        # Keep reasoning effort/budget constant on implicit-cache endpoints (prompt_cache="auto"):
        # switching effort mid-turn partitions the upstream KV cache and collapses hit rate to ~0%.
        from ..harness_profile import is_legacy
        options = (
            self._routine_gen_options
            if req.routine_continuation and self._prompt_cache != "auto" and is_legacy()
            else self._gen_options
        )
        kwargs = {**options, **kwargs}
        if req.max_thinking_tokens is not None and req.max_thinking_tokens > 0:
            extra_body = kwargs.get("extra_body")
            if isinstance(extra_body, dict) and "thinking_budget" in extra_body:
                updated_extra = dict(extra_body)
                current_tb = updated_extra.get("thinking_budget")
                if isinstance(current_tb, (int, float)) and not isinstance(current_tb, bool):
                    updated_extra["thinking_budget"] = min(int(current_tb), req.max_thinking_tokens)
                else:
                    updated_extra["thinking_budget"] = req.max_thinking_tokens
                kwargs["extra_body"] = updated_extra
        # Compatible relays may opt out with params.stream_options: null.
        if self._auto_stream_usage and self._stream_usage_supported:
            kwargs["stream_options"] = {"include_usage": True}
        if req.tools:
            kwargs["tools"] = build_tool_definitions(req.tools, "openai-compat", strict=self.strict_tools)
        if self._sampling_changes and req.audit is not None:
            req.audit("sampling_policy", changes=self._sampling_changes, reason=self._sampling_reason)
        from ..request_trace import record_transport

        record_transport(req, kwargs, 'openai-compat')

        stop_reason = None
        refused = False
        usage_in = usage_out = cache_read = cache_write = 0
        usage_available = cache_read_available = False
        reasoning_tokens = 0
        reasoning_tokens_available = False
        calls: dict[int, dict[str, Any]] = {}
        active_raw_index: dict[int, int] = {}
        call_namespace = uuid4().hex
        thinking_parts: list[str] = []

        try:
            try:
                stream = await client.chat.completions.create(**kwargs)
            except _openai.BadRequestError as exc:
                detail = str(exc).lower()
                # Retry only a rejected optional usage parameter, before any
                # stream exists. Authentication, schema and other 400s propagate.
                if not (self._auto_stream_usage and 'stream_options' in kwargs and
                        any(key in detail for key in ('stream_options', 'include_usage')) and
                        any(word in detail for word in ('unsupported', 'unknown', 'unrecognized', 'unexpected', 'not permitted', 'not support'))):
                    raise
                self._stream_usage_supported = False
                kwargs.pop('stream_options')
                if req.audit is not None:
                    req.audit('usage_fallback')
                record_transport(req, kwargs, 'openai-compat')
                stream = await client.chat.completions.create(**kwargs)
            async with stream:
                from ..quota_feature import record_stream_completed_if_enabled, record_stream_headers_if_enabled
                record_stream_headers_if_enabled(stream, self._connection_id, self._name, include_host=False)
                response_id = response_model = ""
                async for chunk in provider_stream_items(stream):
                    chunk_id = getattr(chunk, "id", None)
                    if not response_id and isinstance(chunk_id, str) and chunk_id.strip():
                        response_id = chunk_id
                    model = getattr(chunk, "model", None)
                    if isinstance(model, str) and model:
                        response_model = model
                    usage = getattr(chunk, "usage", None)
                    if usage is not None:
                        usage_available = True
                        usage_in = max(usage_in, getattr(usage, "prompt_tokens", 0) or 0)
                        usage_out = max(usage_out, getattr(usage, "completion_tokens", 0) or 0)
                        output_details = getattr(usage, 'completion_tokens_details', None)
                        reasoning = getattr(output_details, 'reasoning_tokens', None)
                        reasoning_tokens_available |= reasoning is not None
                        reasoning_tokens = max(reasoning_tokens, reasoning or 0)
                        details = getattr(usage, "prompt_tokens_details", None)
                        cached = getattr(details, "cached_tokens", None)
                        if cached is None:
                            cached = getattr(usage, "prompt_cache_hit_tokens", None)
                        cache_read_available |= cached is not None
                        cache_read = max(cache_read, cached or 0)
                        cache_write = max(cache_write, getattr(details, 'cache_creation_input_tokens', None)
                                          or getattr(details, "cache_write_tokens", 0) or 0)
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    if choice.finish_reason and (stop_reason in (None, "stop")
                                                 or choice.finish_reason == "content_filter"
                                                 or (choice.finish_reason == "length" and stop_reason != "content_filter")):
                        stop_reason = choice.finish_reason
                    delta_obj = choice.delta
                    if delta_obj is None:
                        continue
                    reasoning = getattr(delta_obj, "reasoning_content", None) or getattr(delta_obj, "reasoning", None)
                    if isinstance(reasoning, str) and reasoning:
                        thinking_parts.append(reasoning)
                        yield ThinkingDelta(text=reasoning)
                    refusal = getattr(delta_obj, "refusal", None)
                    if isinstance(refusal, str) and refusal:
                        refused = True
                        yield TextDelta(text=refusal)
                    elif getattr(delta_obj, "content", None):
                        yield TextDelta(text=delta_obj.content)
                    for delta in getattr(delta_obj, "tool_calls", None) or []:
                        raw_index = getattr(delta, "index", None)
                        raw_index = raw_index if isinstance(raw_index, int) else None
                        if raw_index is not None:
                            if raw_index in active_raw_index:
                                mapped_index = active_raw_index[raw_index]
                            else:
                                used_by_other = set(active_raw_index.values())
                                mapped_index = (
                                    (max(calls, default=-1) + 1)
                                    if (raw_index in calls or raw_index in used_by_other)
                                    else raw_index
                                )
                            existing_call = calls.get(mapped_index)
                            incoming_name = (delta.function.name if delta.function else "") or ""
                            incoming_args = (delta.function.arguments if delta.function else "") or ""
                            # Repeated names are metadata, not fragments of a new call.
                            # No JSON parsing per fragment. Split only at a fresh object
                            # boundary with positive evidence of a distinct call.
                            new_after_unnamed = bool(
                                existing_call and not existing_call["id"] and existing_call["args"]
                                and existing_call["args"][-1].rstrip().endswith("}")
                                and incoming_name and incoming_args.lstrip().startswith("{")
                                and (incoming_name != existing_call["name"] or
                                     (not delta.id and existing_call["args"] != ["{}"]))
                            )
                            if existing_call is not None and (
                                new_after_unnamed
                                or (delta.id and existing_call["id"] and delta.id != existing_call["id"])
                            ):
                                existing = (
                                    next((idx for idx, item in calls.items() if item["id"] == delta.id), None)
                                    if delta.id else None
                                )
                                call_index = existing if existing is not None else (max(calls, default=-1) + 1)
                            else:
                                call_index = mapped_index
                            active_raw_index[raw_index] = call_index
                        elif delta.id:
                            existing = next((idx for idx, item in calls.items() if item["id"] == delta.id), None)
                            call_index = existing if existing is not None else (max(calls, default=-1) + 1)
                        else:
                            call_index = max(calls, default=0)
                        state = calls.setdefault(call_index, {"id": "", "emitted_id": "", "name": "", "args": [], "started": False})
                        if delta.id:
                            state["id"] = delta.id
                        if delta.function:
                            name = delta.function.name or ""
                            if name and name != state["name"] and not state["started"]:
                                state["name"] = name if name.startswith(state["name"]) else state["name"] + name
                            fragment = delta.function.arguments or ""
                            if (not state["started"] and state["args"] == ["{}"] and
                                    fragment.lstrip().startswith("{") and (not name or name == state["name"])):
                                state["args"].clear()
                            if not state["started"] and state["name"] and state["id"] and state["args"]:
                                # Open the call once the upstream id is known and something is
                                # already buffered, flushing it first: every event then carries
                                # the id the model actually assigned. A relay that defers
                                # delta.id is buffered until it arrives; one that omits it
                                # entirely is emitted at completion with a response-scoped
                                # synthetic id.
                                state["emitted_id"] = state["id"]
                                state["started"] = True
                                yield ToolCallStart(state["id"], state["name"])
                                yield ToolCallDelta("".join(state["args"]), state["id"])
                            if fragment:
                                state["args"].append(fragment)
                                if state["started"]:
                                    yield ToolCallDelta(fragment, state["emitted_id"])
            if stop_reason is None:
                raise UpstreamError("Chat Completions 异常断流，未收到 finish_reason")
            # Even a length-limited response can be billed. Notify before the
            # terminal event, since callers need not resume the generator.
            record_stream_completed_if_enabled(self._endpoint_host, self._connection_id)
            if refused and stop_reason not in {"length", "content_filter"}:
                stop_reason = "refusal"
                calls.clear()
            if calls and stop_reason in {"function_call", "stop"}:
                stop_reason = "tool_calls"
            end = StreamEnd(
                stop_reason=stop_reason,
                response_id=response_id,
                response_model=response_model,
                input_tokens=usage_in,
                output_tokens=usage_out,
                cache_read=cache_read,
                cache_creation=cache_write,
                cache_write=cache_write,
                input_includes_cache=True,
                usage_available=usage_available,
                cache_read_available=cache_read_available,
                reasoning_tokens=reasoning_tokens,
                reasoning_tokens_available=reasoning_tokens_available,
            )
            if stop_reason == "length":
                # Preserve billed usage without publishing a successful end or incomplete tool calls.
                raise ResponseIncompleteError(
                    f"Chat Completions 响应不完整：{stop_reason}",
                    output_limit=kwargs["max_tokens"], usage=end if usage_available else None,
                )
            if stop_reason == "content_filter":
                raise ResponseIncompleteError("Chat Completions 输出被内容安全策略拦截（content_filter）",
                                              truncation_cause="content_filter", usage=end if usage_available else None)
            if thinking_parts:
                yield ThinkingComplete(thinking="".join(thinking_parts))
            for index in sorted(calls):
                call = calls[index]
                # 部分中转端点不发 tool_call id；置空会让 agent 层的 ID 校验
                # 拒掉整轮。用响应命名空间与流内序号生成 ID，跨响应不冲突。
                call_id = call.get("emitted_id") or call["id"] or f"call_{call_namespace}_{index}"
                full_args = "".join(call["args"])
                if not call['started']:
                    yield ToolCallStart(call_id, call['name'])
                    if full_args:
                        yield ToolCallDelta(full_args, call_id)
                yield complete_tool_call(call_id, call["name"], full_args)
            yield end
            # Missing usage retains zero counters, with availability reported separately.
        except asyncio.CancelledError:
            raise  # 取消语义：让上层正常结束任务
        except _openai.AuthenticationError as e:
            if self._default_openai_endpoint:
                raise AuthenticationError(
                    f"认证失败（端点：{self._endpoint_host}；未配置 base_url 时默认请求 OpenAI，"
                    f"若使用的不是 OpenAI 请检查 base_url）：{safe_error_text(e)}"
                ) from e
            raise AuthenticationError(
                f"认证失败（端点：{self._endpoint_host}）：{safe_error_text(e)}"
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
            raise NetworkError(
                f"连接失败（端点：{self._endpoint_host}）：{safe_error_text(e)}"
            ) from e
        except _openai.APIStatusError as e:
            if looks_like_prompt_too_long(e):
                raise PromptTooLongError(f"兼容接口请求超过上下文窗口：{safe_error_text(e)}") from e
            status, code = extract_status_and_code(e)
            if status in TRANSIENT_STATUS:
                # 5xx 是上游故障而非本地网络问题；「会自动重试」由 Agent 补。
                raise UpstreamError(
                    f"上游返回 {status}（端点：{self._endpoint_host}）：服务暂时不可用。",
                    status_code=status,
                    error_code=code,
                    is_timeout=(status in {408, 504}),
                ) from e
            raise LLMError(
                f"兼容接口错误（端点：{self._endpoint_host}）：{safe_error_text(e)}",
                status_code=status,
                error_code=code,
            ) from e
        except _openai.APIError as e:
            if looks_like_prompt_too_long(e):
                raise PromptTooLongError(f"兼容接口请求超过上下文窗口：{safe_error_text(e)}") from e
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
                    f"兼容接口流式上游错误（端点：{self._endpoint_host}）：{safe_error_text(e)}",
                    status_code=status,
                    error_code=code,
                    is_timeout=(status in {408, 504} or "timeout" in code.lower()),
                ) from e
            raise LLMError(
                f"兼容接口错误（端点：{self._endpoint_host}）：{safe_error_text(e)}",
                status_code=status,
                error_code=code,
            ) from e
        except httpx.TimeoutException as e:
            raise RequestTimeoutError(
                f"兼容接口流式传输超时（端点：{self._endpoint_host}）：{safe_error_text(e)}"
            ) from e
        except httpx.HTTPError as e:
            raise NetworkError(
                f"兼容接口流式传输中断（端点：{self._endpoint_host}）：{safe_error_text(e)}"
            ) from e
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise UpstreamError(f"流式响应解码失败：{safe_error_text(e)}") from e
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            raise LLMError(
                f"兼容接口流式响应解析异常（端点：{self._endpoint_host}）：{safe_error_text(e)}"
            ) from e
