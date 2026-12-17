"""Streaming, retry, and steering-interruption mixin for :class:`codepulse.agent.runner.Agent`."""
from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..capability import grow_output_budget
from ..compact.budget import safety_margin
from ..compact.token import estimate_request
from ..conversation import Conversation
from ..llm import (
    Request,
    StreamEnd,
    TextComplete,
    TextDelta,
    ThinkingBlock,
    ThinkingComplete,
    ThinkingDelta,
    ToolCallComplete,
    ToolCallDelta,
    ToolCallStart,
    stream_request,
)
from ..llm.errors import (
    LLMError,
    NetworkError,
    PromptTooLongError,
    RateLimitError,
    ResponseIncompleteError,
    UpstreamError,
)
from ..llm.output import OutputFormatError
from ..tool import Result
from .events import ToolEvent, ToolPhase
from .reply_review import review_visible_chars
from .runner_helpers import _TurnRunState, pkg_symbol
from .types import (
    STEERING_STREAM_GRACE,
    STREAM_MAX_RETRIES,
    STREAM_RETRY_AFTER_MAX_DELAY,
    STREAM_RETRY_BASE_DELAY,
    STREAM_RETRY_JITTER,
    STREAM_RETRY_MAX_DELAY,
    TRUNCATION_MAX_RETRIES,
    Event,
    RetryStatus,
    _Response,
    _retries_exhausted,
    _retry_reason,
    _retry_too_long,
    _truncation_exhausted,
)


def _compute_retry_delay(
    attempt: int,
    *,
    base_delay: float = STREAM_RETRY_BASE_DELAY,
    max_delay: float = STREAM_RETRY_MAX_DELAY,
    jitter: float = STREAM_RETRY_JITTER,
) -> float:
    """Jittered exponential backoff: base * 2^(attempt-1) capped at max_delay, ±jitter."""
    raw = min(base_delay * (2.0 ** max(0, attempt - 1)), max_delay)
    spread = max(0.0, min(0.5, float(jitter)))
    if spread > 0.0:
        factor = random.uniform(1.0 - spread, 1.0 + spread)
        return max(0.5, min(max_delay, raw * factor))
    return max(0.5, raw)


class _AgentStreamMixin:
    """Streaming transport, retry/truncation recovery, and steering interruption."""

    if TYPE_CHECKING:  # pragma: no cover
        from .steering import SteeringInbox

        provider: Any
        reply_review_provider: Any
        context_manager: Any
        steering: SteeringInbox
        _trace: Any
        _trace_iteration: int
        _turn_tool_ids: set[str]
        _steering_cut_stream: bool

        def _prepare_emergency_compaction(
            self,
            conv: Conversation,
            request: Request,
            tool_defs: list[dict[str, Any]],
            active_block: str,
            output_budget: int,
            safety: int,
            exc: PromptTooLongError,
            auto_compaction_failed: bool,
        ) -> AsyncGenerator[Event, None]: ...

    def _reply_review_active(self) -> bool:
        return self.reply_review_provider is not None and bool(getattr(self.reply_review_provider, 'enabled', True))

    async def _stream_once(self, conv: Conversation, response: _Response, request: Request, *, format_retry: bool = True) -> AsyncGenerator[Event, None]:
        record = self._trace.begin(request, self._trace_iteration)
        review_tail = self._reply_review_active() and request.output_contract is None
        first = set()
        # Tool args arrive as JSON fragments. Keep the latest preview per call so
        # the UI can show path/query/command while the model is still streaming,
        # instead of waiting for the whole response and the execution phase.
        from ..llm.tools import TOOL_ARGUMENT_PREVIEW_BYTES, preview_tool_arguments

        raw_arguments: dict[str, str] = {}
        names: dict[str, str] = {}
        previews: dict[str, dict[str, str]] = {}
        prior_ids: set[str] = getattr(self, '_turn_tool_ids', set())
        remapped_ids: dict[str, str] = {}

        def _unique_tool_id(raw_id: str) -> str:
            if not raw_id:
                return ""
            if raw_id in remapped_ids:
                return remapped_ids[raw_id]
            if raw_id not in prior_ids:
                return raw_id
            suffix = max(1, self._trace_iteration)
            candidate = f"{raw_id}__r{suffix}"
            while candidate in prior_ids or candidate in remapped_ids.values():
                suffix += 1
                candidate = f"{raw_id}__r{suffix}"
            remapped_ids[raw_id] = candidate
            return candidate

        try:
            async for event in stream_request(self.provider, request):
                kind = ('text' if isinstance(event, TextDelta) and event.text else
                        'thinking' if isinstance(event, ThinkingDelta) and event.text else
                        'tool' if isinstance(event, (ToolCallStart, ToolCallComplete)) else None)
                if kind is not None and kind not in first:
                    first.add(kind)
                    record('first_output', kind=kind)
                if isinstance(event, TextDelta):
                    response.text += event.text
                    if request.output_contract is None:
                        # Clean completed sentences stream immediately. Only a
                        # possible optional suffix waits for semantic review.
                        visible = review_visible_chars(response.text) if review_tail else len(response.text)
                        if visible > response.visible_chars:
                            chunk = response.text[response.visible_chars:visible]
                            response.visible_chars = visible
                            yield Event(text=chunk)
                elif isinstance(event, TextComplete):
                    if request.output_contract is None and not review_tail:
                        yield Event(text_done=True)
                elif isinstance(event, ThinkingDelta):
                    # 思考增量只用于实时展示：界面的"思考过程"区边收边渲染。
                    # 完整且带签名的思考块由 ThinkingComplete 收尾（见下），随回复
                    # 入库、并在下一轮原样回传——两条路径互不重复。
                    yield Event(thinking=event.text)
                elif isinstance(event, ThinkingComplete):
                    response.thinking.append(ThinkingBlock(event.thinking, event.signature))
                elif isinstance(event, ToolCallStart):
                    mapped_id = _unique_tool_id(event.tool_id)
                    names[mapped_id] = event.tool_name
                    yield Event(tool=ToolEvent(mapped_id, event.tool_name, {}, ToolPhase.REQUESTED))
                elif isinstance(event, ToolCallDelta):
                    tool_id = _unique_tool_id(event.tool_id) if event.tool_id else ""
                    if not tool_id:
                        # 个别中转端点只在分片里省略 ID；仅当当前只有一个调用时
                        # 才能安全归因，多个调用并存时宁可等完整参数。
                        tool_id = next(iter(names), "") if len(names) == 1 else ""
                    if not tool_id or not event.text:
                        continue
                    name = names.get(tool_id, "")
                    if not name:
                        continue
                    raw = (raw_arguments.get(tool_id, "")+event.text)[:TOOL_ARGUMENT_PREVIEW_BYTES]
                    raw_arguments[tool_id] = raw
                    arguments = preview_tool_arguments(raw)
                    if arguments and arguments != previews.get(tool_id):
                        previews[tool_id] = arguments
                        yield Event(tool=ToolEvent(tool_id, name, arguments, ToolPhase.REQUESTED))
                elif isinstance(event, ToolCallComplete):
                    mapped_id = _unique_tool_id(event.tool_id)
                    if mapped_id != event.tool_id:
                        event = replace(event, tool_id=mapped_id)
                    response.calls.append(event)
                elif isinstance(event, StreamEnd):
                    response.end = event
                    break
            if response.end is None:
                raise UpstreamError("模型响应异常结束，工具未执行")
            if remapped_ids and response.end.response_items:
                response.end = replace(
                    response.end,
                    response_items=[
                        {**item, 'call_id': remapped_ids[item['call_id']]}
                        if item.get('type') == 'function_call' and item.get('call_id') in remapped_ids
                        else item
                        for item in response.end.response_items
                    ],
                )
            if review_tail and response.calls:
                chunk = response.text[response.visible_chars:]
                response.visible_chars = len(response.text)
                yield Event(text=chunk)
                yield Event(text_done=True)
            if request.output_contract is not None and not request.tools and response.calls:
                # 无工具的 JSON 收尾轮不能把未校验、也未显示的文本写入历史。
                response.calls.clear()
                response.end = replace(response.end, response_items=[
                    item for item in response.end.response_items
                    if item.get('type') not in {'function_call', 'message'}])
                raise OutputFormatError('JSON 收尾轮不能调用工具，未执行任何新操作')
            if not format_retry and response.calls:
                raise OutputFormatError('格式修正轮不能调用工具，未执行任何新操作')
            ids = [call.tool_id for call in response.calls]
            if any(not call_id for call_id in ids) or len(ids) != len(set(ids)):
                raise LLMError("工具调用缺少 ID 或 ID 重复，无法可靠回传结果")
            if hasattr(self, '_turn_tool_ids'):
                self._turn_tool_ids.update(ids)
            if response.calls and response.end.stop_reason not in {"tool_calls", "tool_use"}:
                raise LLMError(f"模型未完整提交工具请求：{response.end.stop_reason}")
            record('response', stop_reason=response.end.stop_reason,
                   response_id=response.end.response_id, response_model=response.end.response_model,
                   tool_names=[call.tool_name for call in response.calls],
                   input_tokens=response.end.input_tokens, output_tokens=response.end.output_tokens,
                   cache_read=response.end.cache_read,
                   cache_write=response.end.cache_write or response.end.cache_creation,
                   input_includes_cache=response.end.input_includes_cache,
                   usage_available=response.end.usage_available or bool(response.end.input_tokens or response.end.output_tokens),
                   cache_read_available=response.end.cache_read_available or bool(response.end.cache_read),
                   reasoning_tokens=response.end.reasoning_tokens,
                   reasoning_tokens_available=response.end.reasoning_tokens_available)
            yield Event(
                input_tokens=response.end.input_tokens,
                output_tokens=response.end.output_tokens,
                stop_reason=response.end.stop_reason,
                cache_read=response.end.cache_read,
                cache_write=response.end.cache_write or response.end.cache_creation,
                input_includes_cache=response.end.input_includes_cache,
            )
            if request.output_contract is not None and not response.calls:
                if response.end.stop_reason not in {'end_turn', 'stop', 'stop_sequence'}:
                    raise OutputFormatError('回复未完整结束，未作为有效 JSON 交付')
                try:
                    validated = request.output_contract.validate(response.text)
                except OutputFormatError:
                    if not format_retry:
                        raise
                    # One final-answer retry only; completed file writes and
                    # other external actions stay in history and cannot replay.
                    request.tools = []
                    request.reminder += '\n格式校验失败。依据已有材料重新给出最终 JSON，不调用工具，不添加解释。'
                    budget = int(request.max_output_tokens or getattr(self.provider, '_max_output_tokens', 0) or 0)
                    if pkg_symbol('estimate_request', estimate_request)(request, conv) + budget + safety_margin(self.context_manager.context_window) >= self.context_manager.context_window:
                        raise OutputFormatError('格式校验失败，剩余上下文不足以安全修正') from None
                    record('output_format', action='retry')
                    response.text = ''
                    response.calls.clear()
                    response.thinking.clear()
                    response.end = None
                    yield Event(notice='回复格式未通过校验，正在进行一次格式修正。', notice_kind='output_format')
                    async for retry_event in self._stream_once(conv, response, request, format_retry=False):
                        yield retry_event
                    return
                if validated != response.text:
                    record('output_format', action='remove_valid_json_fence_or_outer_whitespace')
                    if response.end.response_items:
                        response.end = replace(response.end, response_items=[
                            item for item in response.end.response_items if item.get('type') != 'message'] + [{
                                'type': 'message', 'role': 'assistant',
                                'content': [{'type': 'output_text', 'text': validated, 'annotations': []}]}])
                response.text = validated
                response.visible_chars = len(validated)
                yield Event(text=validated)
                yield Event(text_done=True)
        except asyncio.CancelledError:
            if response.end is None:
                record('request_error', error_type='CancelledError')
            raise
        except GeneratorExit:
            if response.end is None:
                record('request_error', error_type='GeneratorExit')
            raise
        except Exception as exc:
            record('request_error', error_type=type(exc).__name__)
            raise

    async def _stream_until_steering(self, conv: Conversation, response: _Response,
                                     request: Request, *, cuttable: bool = True) -> AsyncGenerator[Event, None]:
        """消费模型输出，同时把「等下一个事件」变成插话检查点。

        插话的落点原来只有两处：每轮开头消费、正文写完之后查缓冲。模型一口气写
        几十秒的那段时间没有落点——页面已经写着「补充已提交」，模型却还在自说自
        话地往下写。这里把流投进队列自己按拍取：连续 STEERING_INTERRUPT_GRACE 秒
        都有未读补充就停掉这次生成（`_steering_cut_stream`），已产出的正文留在
        历史里，下一条请求带着补充重新规划。

        停流 = 取消 pump 任务 → 关掉 provider 的响应流（连接随之释放），因此不再
        有 `StreamEnd`、`response.end` 保持 None，调用方必须按「没有收尾信息」处理。
        """
        buf: deque[Any] = deque()
        done = object()
        stopped = object()
        loop = asyncio.get_running_loop()
        get_waiter: asyncio.Future[None] | None = None
        put_waiter: asyncio.Future[None] | None = None

        def _wake_consumer() -> None:
            nonlocal get_waiter
            waiter = get_waiter
            if waiter is not None and not waiter.done():
                waiter.set_result(None)

        async def _push(value: Any) -> None:
            nonlocal put_waiter
            while len(buf) >= 64:
                put_waiter = loop.create_future()
                try:
                    await put_waiter
                finally:
                    put_waiter = None
            buf.append(value)
            _wake_consumer()

        def _push_nowait(value: Any) -> None:
            buf.append(value)
            _wake_consumer()

        async def pump() -> None:
            cancelled = False
            try:
                async with aclosing(self._stream_once(conv, response, request)) as stream:
                    async for item in stream:
                        await _push(item)
            except asyncio.CancelledError:
                cancelled = True
                # 生成方被取消（停止按钮、provider 内部取消、整轮收尾）必须原样
                # 传成 CancelledError：换成普通结束会让上层把它记成「响应异常结束」，
                # 取消就变成了失败。
                _push_nowait(stopped)
                raise
            except Exception as exc:  # 按产出顺序交给消费者抛，重试/压缩逻辑不搬家
                await _push(exc)
            finally:
                if cancelled:
                    _push_nowait(done)
                else:
                    await _push(done)

        task = asyncio.create_task(pump())
        steer_key = object()
        if cuttable:
            self.steering.subscribe_callback(loop, steer_key, _wake_consumer)
        deadline = 0.0
        try:
            while True:
                # 检查点放在「每取到一个事件之前」，不能只放在超时分支里：真实端点
                # 的 token 间隔只有几毫秒，`buf` 取数几乎不阻塞，把判断写在
                # `except TimeoutError` 里等于这段逻辑永远不执行——文字照样一路写到
                # 底，用户插的话要等整段写完才被读到。
                if not cuttable or not self.steering.pending:
                    deadline = 0.0
                elif not deadline:
                    deadline = time.monotonic() + STEERING_STREAM_GRACE
                elif time.monotonic() >= deadline:
                    self._steering_cut_stream = True
                    return
                if buf:
                    item = buf.popleft()
                    if put_waiter is not None and not put_waiter.done():
                        put_waiter.set_result(None)
                else:
                    get_waiter = loop.create_future()
                    try:
                        if deadline:
                            try:
                                async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                                    await get_waiter
                            except TimeoutError:
                                continue
                        elif cuttable and self.steering.pending:
                            continue
                        else:
                            await get_waiter
                    finally:
                        get_waiter = None
                    continue
                if item is stopped:
                    raise asyncio.CancelledError()
                if item is done:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            if cuttable:
                self.steering.unsubscribe_callback(steer_key)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _stream_iteration_with_retries(
        self,
        state: _TurnRunState,
        final_round: bool,
    ) -> AsyncGenerator[Event, None]:
        """Stream model response, handling prompt-length emergency compaction, truncation growth, and transient retries."""
        assert state.request is not None and state.active_response is not None
        request = state.request
        truncated = 0
        consecutive_retries = 0
        emergency_compacted = False
        state.pending_tools = {}
        while True:
            emitted = False
            try:
                async with aclosing(self._stream_until_steering(
                    state.conv, state.active_response, request,
                    cuttable=not final_round and state.turn_contract is None,
                )) as stream_events:
                    async for event in stream_events:
                        emitted = True
                        if event.tool is not None and event.tool.phase == ToolPhase.REQUESTED:
                            state.pending_tools[event.tool.tool_id] = (event.tool.name, event.tool.arguments)
                        yield event
                break
            except PromptTooLongError as exc:
                if emergency_compacted:
                    raise
                emergency_compacted = True
                state.active_response = _Response()
                state.pending_tools.clear()
                async with aclosing(self._prepare_emergency_compaction(
                    state.conv, request, state.tool_defs, state.active_block,
                    state.output_budget, state.safety, exc, state.skip_emergency_compaction,
                )) as compact_events:
                    async for ev in compact_events:
                        yield ev
                state.full_input = pkg_symbol('estimate_request', estimate_request)(request, state.conv)
            except ResponseIncompleteError as exc:
                truncated += 1
                grown = grow_output_budget(
                    state.output_budget,
                    available=(self.context_manager.context_window - state.full_input - state.safety),
                )
                if truncated > TRUNCATION_MAX_RETRIES or not grown:
                    raise _truncation_exhausted(
                        exc, state.output_budget,
                        code=bool(state.pending_tools) or state.completion.ui.active,
                    ) from exc
                for tool_id, (name, arguments) in state.pending_tools.items():
                    yield Event(tool=ToolEvent(
                        tool_id, name, arguments, ToolPhase.END,
                        Result('输出被截断，此步骤未执行。', True, 'output_truncated'),
                        'not_applied'))
                state.pending_tools.clear()
                yield Event(reset_text=True)
                state.active_response = _Response()
                yield Event(notice=(
                    f"输出达到单轮上限（{state.output_budget:,} tokens），"
                    f"已把上限提到 {grown:,} 后重试（第 {truncated}/{TRUNCATION_MAX_RETRIES} 次）…"),
                    notice_kind="retry")
                state.output_budget = grown
                request.max_output_tokens = grown
            except (RateLimitError, NetworkError) as exc:
                consecutive_retries += 1
                state.total_retries += 1
                if consecutive_retries > STREAM_MAX_RETRIES:
                    raise _retries_exhausted(exc, STREAM_MAX_RETRIES) from exc
                retry_base = pkg_symbol('STREAM_RETRY_BASE_DELAY', STREAM_RETRY_BASE_DELAY)
                retry_max_delay = pkg_symbol('STREAM_RETRY_MAX_DELAY', STREAM_RETRY_MAX_DELAY)
                retry_after_cap = pkg_symbol('STREAM_RETRY_AFTER_MAX_DELAY', STREAM_RETRY_AFTER_MAX_DELAY)
                retry_jitter = pkg_symbol('STREAM_RETRY_JITTER', STREAM_RETRY_JITTER)
                server_delay = exc.retry_after if isinstance(exc, RateLimitError) and exc.retry_after is not None else None
                if server_delay is not None:
                    if server_delay > retry_after_cap:
                        raise _retry_too_long(exc, server_delay, retry_after_cap) from exc
                    delay = max(0.5, float(server_delay))
                else:
                    delay = _compute_retry_delay(
                        consecutive_retries,
                        base_delay=retry_base,
                        max_delay=retry_max_delay,
                        jitter=retry_jitter,
                    )
                if emitted:
                    for tool_id, (name, arguments) in state.pending_tools.items():
                        yield Event(tool=ToolEvent(
                            tool_id, name, arguments, ToolPhase.END,
                            Result('连接中断，正在重试。', True, 'stream_interrupted'),
                            'not_applied'))
                    state.pending_tools.clear()
                    yield Event(reset_text=True)
                state.active_response = _Response()
                retry = RetryStatus(_retry_reason(exc), consecutive_retries, STREAM_MAX_RETRIES, time.monotonic() + delay)
                display_secs = max(1, round(delay))
                yield Event(
                    notice=f"{retry.reason}，{display_secs} 秒后自动重试（第 {consecutive_retries}/{STREAM_MAX_RETRIES} 次）…",
                    notice_kind="retry",
                    retry=retry,
                )
                await asyncio.sleep(delay)
                yield Event(retry=replace(retry, retry_at=None))
