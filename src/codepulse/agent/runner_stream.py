"""Streaming, retry, and steering-interruption mixin for :class:`codepulse.agent.runner.Agent`."""
from __future__ import annotations

import asyncio
import time
import os
from collections import deque
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from dataclasses import replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .budget import TurnBudget

from ..compact.budget import safety_margin
from ..compact.token import estimate_request
from ..conversation import Conversation, StreamUnits
from ..llm import (
    Request,
    StreamEnd,
    StreamEvent,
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
    PromptTooLongError,
    UpstreamError,
)
from ..llm.output import OutputFormatError
from ..request_trace import error_metadata
from .draft_budget import RepetitionWatch
from .events import ToolEvent, ToolPhase
from .reply_review import streaming_boundary, verbatim_reply
from .runner_helpers import _TurnRunState, pkg_symbol
from .stream_retry import (
    StreamRetry,
    _budget_allows,
    _DraftThinkingLimit,
    _LEAKED_TOOL_CALL_GUIDANCE as _LEAKED_TOOL_CALL_GUIDANCE,
    _remaining_backoff as _remaining_backoff,
)
from .tool_markup import (
    detect_leaked_tool_markup as detect_leaked_tool_markup,
    strip_leaked_tool_markup as strip_leaked_tool_markup,
)
from .types import (
    STEERING_STREAM_GRACE,
    STREAM_MAX_RETRIES,
    TRUNCATION_SLOW_RETRY_SECONDS,
    Event,
    _Response,
)


_STREAM_IDLE_TIMEOUT = 120.0


class _StreamBuffer:
    """Accumulate one provider response and publish incremental UI events."""

    def __init__(self, agent: _AgentStreamMixin, response: _Response, request: Request) -> None:
        self.agent = agent
        self.response = response
        self.request = request
        self.record = agent._trace.begin(request, agent._trace_iteration)
        self.review_tail = agent._reply_review_active() and request.output_contract is None
        self.buffer_tail = self.review_tail and not verbatim_reply(request.messages)
        self.first: set[str] = set()
        self.raw_arguments: dict[str, str] = {}
        self.names: dict[str, str] = {}
        self.previews: dict[str, dict[str, str]] = {}
        self.prior_ids: set[str] = getattr(agent, '_turn_tool_ids', set())
        self.remapped_ids: dict[str, str] = {}
        self.stream_started = time.perf_counter()
        self.first_output_perf: float | None = None
        self.thinking_started_perf: float | None = None
        self.ttft_ms = 0.0
        self.stream_tokens = 0
        self.text_counter, self.thinking_counter, self.tool_counter = StreamUnits(), StreamUnits(), StreamUnits()
        self.watch = RepetitionWatch(response.draft_budget) if response.draft_budget else None
        self.last_tool_progress_emit = 0.0

        self.open_raws: set[str] = set()
        self.finished_raws: set[str] = set()
        self.seen_assigned: set[str] = set()
        self.assigned_seq: dict[str, list[str]] = {}
        self.mutation_slots: set[tuple[str, str, str]] = set()

        self.text_parts: list[str] = []
        self.stream_text = response.text
        self.tool_seen = False
        self.text_done_emitted = False

    def _fresh_tool_id(self, raw_id: str, marker: str) -> str:
        suffix = max(1, self.agent._trace_iteration) if marker == 'r' else 2
        candidate = f"{raw_id}__{marker}{suffix}"
        while candidate in self.prior_ids or candidate in self.seen_assigned or candidate in self.names:
            suffix += 1
            candidate = f"{raw_id}__{marker}{suffix}"
        return candidate

    def _record_slot(self, raw_id: str, assigned_id: str) -> str:
        self.remapped_ids[raw_id] = assigned_id
        self.seen_assigned.add(assigned_id)
        self.assigned_seq.setdefault(raw_id, []).append(assigned_id)
        return assigned_id

    def _unique_tool_id(self, raw_id: str, kind: str = 'delta') -> str:
        # One raw id can be reused by a second slot inside the same response,
        # so a mapping is reused only while its call is still open. Chunks of
        # the same call must never be split into different ids.
        if not raw_id:
            return ""
        if kind == 'complete' and raw_id in self.open_raws:
            self.open_raws.discard(raw_id)
            self.finished_raws.add(raw_id)
            return self.remapped_ids.get(raw_id, raw_id)
        if kind == 'start':
            self.open_raws.add(raw_id)
            if raw_id in self.remapped_ids and raw_id not in self.finished_raws:
                return self.remapped_ids[raw_id]
            if raw_id in self.prior_ids or raw_id in self.remapped_ids or raw_id in self.seen_assigned:
                candidate = self._fresh_tool_id(raw_id, 'r' if raw_id in self.prior_ids else 'd')
            else:
                candidate = raw_id
            return self._record_slot(raw_id, candidate)
        if kind == 'complete':
            # A complete without a start: the first one owns the raw id and
            # any later complete for the same id is a different call.
            self.finished_raws.add(raw_id)
            if raw_id in self.remapped_ids or raw_id in self.prior_ids or raw_id in self.seen_assigned:
                candidate = self._fresh_tool_id(raw_id, 'd' if raw_id in self.remapped_ids else 'r')
                return self._record_slot(raw_id, candidate)
            return self._record_slot(raw_id, raw_id)
        if raw_id in self.remapped_ids:
            return self.remapped_ids[raw_id]
        if raw_id not in self.prior_ids and raw_id not in self.seen_assigned:
            return self._record_slot(raw_id, raw_id)
        candidate = self._fresh_tool_id(raw_id, 'r')
        return self._record_slot(raw_id, candidate)

    def _progress(
        self, *, text: str = "", thinking: str = "", tool: ToolEvent | None = None, now: float | None = None,
    ) -> Event:
        elapsed = (time.perf_counter() if now is None else now) - self.stream_started
        return Event(text=text, thinking=thinking, tool=tool, stream_output_tokens=self.stream_tokens,
                     stream_elapsed_ms=round(elapsed * 1000.0, 3), ttft_ms=self.ttft_ms)

    def _text(self, text: str) -> Iterator[Event]:
        response = self.response
        if text:
            units = self.text_counter.feed(text)
            self.stream_tokens += units
            response.text_units += units
        if not self.buffer_tail:
            if text:
                self.text_parts.append(text)
                if self.request.output_contract is None:
                    response.visible_chars += len(text)
                    yield self._progress(text=text)
            return
        # Keep only a possible optional suffix for semantic review.
        self.stream_text += text
        if self.tool_seen:
            if text:
                response.visible_chars = len(self.stream_text)
                yield self._progress(text=text)
        else:
            visible = streaming_boundary(self.stream_text, response.visible_chars)
            if visible > response.visible_chars:
                chunk = self.stream_text[response.visible_chars:visible]
                response.visible_chars = visible
                yield self._progress(text=chunk)

    def _tool_delta(self, event: ToolCallDelta) -> Iterator[Event]:
        from ..llm.tools import TOOL_ARGUMENT_PREVIEW_BYTES, preview_tool_arguments

        if event.text:
            if self.first_output_perf is None:
                self.first_output_perf = time.perf_counter()
                self.ttft_ms = round((self.first_output_perf - self.stream_started) * 1000.0, 3)
            units = self.tool_counter.feed(event.text)
            self.stream_tokens += units
            self.response.tool_arg_units += units
        tool_id = self._unique_tool_id(event.tool_id) if event.tool_id else ""
        # A missing ID is unambiguous only when there is a single call.
        if not tool_id and len(self.names) == 1:
            tool_id = next(iter(self.names))
        now = time.perf_counter()
        if not event.text:
            return
        name = self.names.get(tool_id, "") if tool_id else ""
        if name:
            # Bound the preview, while counting all tokens and retaining the complete call.
            raw = self.raw_arguments.get(tool_id, "")
            remaining = TOOL_ARGUMENT_PREVIEW_BYTES - len(raw)
            if remaining > 0:
                raw += event.text[:remaining]
                self.raw_arguments[tool_id] = raw
                arguments = preview_tool_arguments(raw)
                if arguments and arguments != self.previews.get(tool_id):
                    self.previews[tool_id] = arguments
                    self.last_tool_progress_emit = now
                    yield self._progress(tool=ToolEvent(tool_id, name, arguments, ToolPhase.REQUESTED), now=now)
                    return
        if now - self.last_tool_progress_emit >= 0.1:
            self.last_tool_progress_emit = now
            yield self._progress(now=now)

    def _tool(self, event: ToolCallStart | ToolCallComplete) -> Iterator[Event]:
        response = self.response
        if not self.tool_seen:
            self.tool_seen = True
            if self.buffer_tail and response.visible_chars < len(self.stream_text):
                chunk = self.stream_text[response.visible_chars:]
                response.visible_chars = len(self.stream_text)
                yield self._progress(text=chunk)
            if self.review_tail and not self.text_done_emitted and (self.stream_text or self.text_parts):
                self.text_done_emitted = True
                yield Event(text_done=True)
        if isinstance(event, ToolCallStart):
            mapped_id = self._unique_tool_id(event.tool_id, 'start')
            self.names[mapped_id] = event.tool_name
            yield self._progress(tool=ToolEvent(mapped_id, event.tool_name, {}, ToolPhase.REQUESTED))
            return
        # Preserve the protocol pair for a repeated slot, but
        # never dispatch the same mutation twice under a fresh ID.
        if not event.error and (event.tool_name.startswith('mcp__')
                                or not self.agent.registry.is_read_only(event.tool_name)):
            from ..execution import encoded
            slot = (event.tool_id, event.tool_name, encoded(event.arguments))
            if slot in self.mutation_slots:
                event = replace(event, error='同一响应内的重复变更已拦截，请核对首次调用的结果。')
            self.mutation_slots.add(slot)
        mapped_id = self._unique_tool_id(event.tool_id, 'complete')
        if mapped_id != event.tool_id:
            event = replace(event, tool_id=mapped_id)
        response.calls.append(event)

    def accept(self, event: StreamEvent) -> Iterator[Event]:
        response = self.response
        # Actual events, including a single byte, take precedence over estimates.
        if (isinstance(event, (ToolCallStart, ToolCallDelta, ToolCallComplete, ThinkingComplete))
                or (isinstance(event, TextDelta) and event.text)):
            self.watch = None
        kind = ('text' if isinstance(event, TextDelta) and event.text else
                'thinking' if isinstance(event, ThinkingDelta) and event.text else
                'tool' if isinstance(event, (ToolCallStart, ToolCallComplete)) else None)
        if kind is not None and kind not in self.first:
            self.first.add(kind)
            is_first = self.first_output_perf is None
            self.record('first_output', kind=kind, is_first=is_first)
            if is_first:
                self.first_output_perf = time.perf_counter()
                self.ttft_ms = round((self.first_output_perf - self.stream_started) * 1000.0, 3)
        if isinstance(event, TextDelta):
            yield from self._text(event.text)
        elif isinstance(event, TextComplete):
            if self.request.output_contract is None and (not self.review_tail or self.tool_seen):
                self.text_done_emitted = True
                yield Event(text_done=True)
        elif isinstance(event, ThinkingDelta):
            # 思考增量只用于实时展示：界面的"思考过程"区边收边渲染。
            # 完整且带签名的思考块由 ThinkingComplete 收尾（见下），随回复
            # 入库、并在下一轮原样回传——两条路径互不重复。
            if event.text:
                if self.thinking_started_perf is None:
                    self.thinking_started_perf = time.perf_counter()
                units = self.thinking_counter.feed(event.text)
                self.stream_tokens += units
                response.thinking_units += units
                if (self.watch and not response.text and not self.agent.steering.pending
                        and self.watch.observe(event.text, response.thinking_units,
                                               time.perf_counter() - self.thinking_started_perf)
                        and _budget_allows(self.agent.budget, 60.0)):
                    raise _DraftThinkingLimit
            yield self._progress(thinking=event.text)
        elif isinstance(event, ThinkingComplete):
            duration_ms = (
                round((time.perf_counter() - self.thinking_started_perf) * 1000.0, 1)
                if self.thinking_started_perf is not None
                else None
            )
            self.thinking_started_perf = None
            response.thinking.append(ThinkingBlock(event.thinking, event.signature, duration_ms=duration_ms))
        elif isinstance(event, ToolCallDelta):
            yield from self._tool_delta(event)
        elif isinstance(event, (ToolCallStart, ToolCallComplete)):
            yield from self._tool(event)
        elif isinstance(event, StreamEnd):
            response.end = event

    def sync_text(self) -> None:
        if self.text_parts:
            self.response.text += "".join(self.text_parts)
            self.text_parts.clear()
        elif self.stream_text is not self.response.text:
            self.response.text = self.stream_text

    def finish(self, format_retry: bool) -> Iterator[Event]:
        response, request = self.response, self.request
        if response.end is None:
            raise UpstreamError("模型响应异常结束，工具未执行")
        if response.end.stop_reason == "refusal":
            # A provider may refuse after streaming tentative calls. Never
            # execute these or replay them as unanswered calls on the next turn.
            response.calls.clear()
            response.end = replace(response.end, response_items=[
                item for item in response.end.response_items if item.get("type") != "function_call"
            ])
        if self.assigned_seq and response.end.response_items:
            item_cursors: dict[str, int] = {}
            rewritten_items = []
            for item in response.end.response_items:
                if item.get('type') == 'function_call':
                    raw_cid = item.get('call_id')
                    if isinstance(raw_cid, str):
                        seq = self.assigned_seq.get(raw_cid)
                        if seq:
                            pos = item_cursors.get(raw_cid, 0)
                            item_cursors[raw_cid] = pos + 1
                            if pos < len(seq) and seq[pos] != raw_cid:
                                item = {**item, 'call_id': seq[pos]}
                rewritten_items.append(item)
            response.end = replace(response.end, response_items=rewritten_items)
        if self.review_tail and response.calls:
            if response.visible_chars < len(response.text):
                chunk = response.text[response.visible_chars:]
                response.visible_chars = len(response.text)
                yield Event(text=chunk)
            if response.text and not self.text_done_emitted:
                self.text_done_emitted = True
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
        if hasattr(self.agent, '_turn_tool_ids'):
            self.agent._turn_tool_ids.update(ids)
        if response.calls and response.end.stop_reason not in {"tool_calls", "tool_use"}:
            raise LLMError(f"模型未完整提交工具请求：{response.end.stop_reason}")
        self.record('response', stop_reason=response.end.stop_reason,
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
            usage_available=response.end.usage_available,
            input_tokens=response.end.input_tokens,
            output_tokens=response.end.output_tokens,
            stop_reason=response.end.stop_reason,
            cache_read=response.end.cache_read,
            cache_write=response.end.cache_write or response.end.cache_creation,
            input_includes_cache=response.end.input_includes_cache,
            elapsed_ms=round((time.perf_counter() - self.stream_started) * 1000.0, 3),
            ttft_ms=self.ttft_ms,
            response_model=response.end.response_model,
        )


class _AgentStreamMixin:
    """Streaming transport, retry/truncation recovery, and steering interruption."""

    budget: TurnBudget | None = None

    if TYPE_CHECKING:  # pragma: no cover
        from .steering import SteeringInbox

        provider: Any
        registry: Any
        reply_review_provider: Any
        context_manager: Any
        steering: SteeringInbox
        _trace: Any
        _trace_iteration: int
        _task_goal: str
        _turn_output_floor: int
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
        return (os.getenv('CODEPULSE_REPLY_REVIEW', '1') != '0' and self.reply_review_provider is not None
                and bool(getattr(self.reply_review_provider, 'enabled', True)))

    async def _stream_once(self, conv: Conversation, response: _Response, request: Request, *, format_retry: bool = True) -> AsyncGenerator[Event, None]:
        buffer = _StreamBuffer(self, response, request)
        record = buffer.record
        text_synced = False
        raw_stream = stream_request(self.provider, request)
        stream_iter = raw_stream.__aiter__()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(stream_iter.__anext__(), timeout=_STREAM_IDLE_TIMEOUT)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError as exc:
                    raise UpstreamError(
                        f"模型流式响应超时（超过 {int(_STREAM_IDLE_TIMEOUT)} 秒无新输出），已中断等待",
                        error_code="stream_idle_timeout",
                        is_timeout=True,
                    ) from exc
                for update in buffer.accept(event):
                    yield update
                if isinstance(event, StreamEnd):
                    break
            buffer.sync_text()
            text_synced = True
            for update in buffer.finish(format_retry):
                yield update
            if request.output_contract is not None and not response.calls:
                assert response.end is not None  # finish() rejects incomplete streams.
                if response.end.stop_reason not in {'end_turn', 'stop', 'stop_sequence'}:
                    raise OutputFormatError('回复未完整结束，未作为有效 JSON 交付')
                try:
                    validated = request.output_contract.validate(response.text)
                except OutputFormatError:
                    if not format_retry:
                        raise
                    # One final-answer retry only; clone request so transient network retries
                    # never observe mutated tools=[] or duplicated reminders.
                    retry_request = replace(
                        request,
                        tools=[],
                        reminder=request.reminder + '\n格式校验失败。依据已有材料重新给出最终 JSON，不调用工具，不添加解释。',
                    )
                    budget = int(retry_request.max_output_tokens or getattr(self.provider, '_max_output_tokens', 0) or 0)
                    cw = self.context_manager.context_window
                    if cw > 0 and pkg_symbol('estimate_request', estimate_request)(retry_request, conv) + budget + safety_margin(cw) >= cw:
                        raise OutputFormatError('格式校验失败，剩余上下文不足以安全修正') from None
                    record('output_format', action='retry')
                    response.text = ''
                    response.calls.clear()
                    response.thinking.clear()
                    response.end = None
                    response.visible_chars = 0
                    response.thinking_units = 0
                    response.text_units = 0
                    response.tool_arg_units = 0
                    yield Event(notice='回复格式未通过校验，正在进行一次格式修正。', notice_kind='output_format')
                    async with aclosing(self._stream_once(conv, response, retry_request, format_retry=False)) as retry_stream:
                        async for retry_event in retry_stream:
                            yield retry_event
                    response.usage_request = retry_request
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
        except _DraftThinkingLimit:
            record('draft_thinking_redirect', estimated_thinking_units=response.thinking_units)
            raise
        except asyncio.CancelledError:
            if response.end is None:
                record('request_error', error_type='CancelledError')
            raise
        except GeneratorExit:
            if response.end is None:
                record('request_error', error_type='GeneratorExit')
            raise
        except Exception as exc:
            record('request_error', **error_metadata(exc))
            raise
        finally:
            if not text_synced:
                buffer.sync_text()
            aclose = getattr(stream_iter, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass

    async def _retry_interrupted(self, delay: float) -> bool:
        """Stop waiting for an outdated request when the user changes the task."""
        loop, changed = asyncio.get_running_loop(), asyncio.Event()
        self.steering.subscribe_waiter(loop, changed)
        timer = asyncio.create_task(asyncio.sleep(delay))
        steering = asyncio.create_task(changed.wait())
        try:
            await asyncio.wait((timer, steering), return_when=asyncio.FIRST_COMPLETED)
            return self.steering.pending
        finally:
            self.steering.unsubscribe_waiter(loop, changed)
            for task in (timer, steering):
                task.cancel()
            await asyncio.gather(timer, steering, return_exceptions=True)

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
            try:
                async with aclosing(self._stream_once(conv, response, request)) as stream:
                    async for item in stream:
                        await _push(item)
            except asyncio.CancelledError:
                # 生成方被取消（停止按钮、provider 内部取消、整轮收尾）必须原样
                # 传成 CancelledError：换成普通结束会让上层把它记成「响应异常结束」，
                # 取消就变成了失败。
                _push_nowait(stopped)
                raise
            except Exception as exc:  # 按产出顺序交给消费者抛，重试/压缩逻辑不搬家
                _push_nowait(exc)
            finally:
                _push_nowait(done)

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

    def _stream_iteration_with_retries(
        self, state: _TurnRunState, final_round: bool,
    ) -> AsyncGenerator[Event, None]:
        return StreamRetry(
            self, state, final_round,
            slow_retry_seconds=TRUNCATION_SLOW_RETRY_SECONDS, max_retries=STREAM_MAX_RETRIES,
        ).run()
