"""Streaming, retry, and steering-interruption mixin for :class:`codepulse.agent.runner.Agent`."""
from __future__ import annotations

import asyncio
import random
import re
import time
import os
from collections import deque
from collections.abc import AsyncGenerator, Collection
from contextlib import aclosing
from dataclasses import replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .budget import TurnBudget

from ..capability import ARTIFACT_OUTPUT_FLOOR, OUTPUT_BUDGET_CEILING, grow_output_budget
from ..compact import ContextCompactionError
from ..compact.budget import safety_margin
from ..compact.token import estimate_request, request_overhead
from ..conversation import Conversation, StreamUnits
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
from ..prompt import system_reminder
from ..reasoning import DISCOVERED_THINKING_OUTPUT_BUDGET
from ..request_trace import error_metadata
from ..tool import Result
from .draft_budget import RepetitionWatch, supports_thinking_budget
from .events import ToolEvent, ToolPhase
from .reply_review import requested_literal, streaming_boundary, verbatim_reply
from .runner_helpers import _TurnRunState, pkg_symbol
from .types import (
    EMPTY_REPLY_MAX_RETRIES,
    MALFORMED_TOOL_CALL_MAX_RETRIES,
    STEERING_STREAM_GRACE,
    STREAM_MAX_RETRIES,
    STREAM_RETRY_AFTER_MAX_DELAY,
    STREAM_RETRY_BASE_DELAY,
    STREAM_RETRY_JITTER,
    STREAM_RETRY_MAX_DELAY,
    TRUNCATION_MAX_RETRIES,
    TRUNCATION_SLOW_RETRY_SECONDS,
    Event,
    RetryStatus,
    _Response,
    _retries_exhausted,
    _retry_budget_exhausted,
    _retry_reason,
    _retry_too_long,
    _truncation_exhausted,
    classify_truncation,
    truncation_retry_guidance,
)


_STREAM_IDLE_TIMEOUT = 120.0


class _DraftThinkingLimit(Exception):
    """Local strategy change before any text or tool, not a transport failure."""


_FENCED_CODE_RE = re.compile(r"(```|~~~).*?\1", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_DSML_BAR = r"[|｜│¦]"
_DSML_OPEN_RE = re.compile(
    rf"<\s*{_DSML_BAR}\s*DSML\s*{_DSML_BAR}\s*(calls|function_calls|invoke|parameter)\b([^>]*)>",
    re.IGNORECASE,
)
_DSML_CLOSE_RE = re.compile(
    rf"</\s*{_DSML_BAR}\s*DSML\s*{_DSML_BAR}\s*(calls|function_calls|invoke|parameter)\s*>",
    re.IGNORECASE,
)
_DSML_CLOSED_BLOCK_RE = re.compile(
    rf"<\s*{_DSML_BAR}\s*DSML\s*{_DSML_BAR}\s*(calls|function_calls|invoke|parameter)\b[^>]*>"
    rf"[\s\S]*?"
    rf"</\s*{_DSML_BAR}\s*DSML\s*{_DSML_BAR}\s*\1\s*>",
    re.IGNORECASE,
)
_DSML_NAME_ATTR_RE = re.compile(r"""\bname\s*=\s*(?:"([^"]+)"|'([^']+)')""", re.IGNORECASE)
_LEAKED_TOOL_CALL_GUIDANCE = (
    "上一条回复把工具调用输出成了未解析的原始标记文本（例如 DSML），未实际执行。"
    "若需要执行操作，请通过标准结构化 tool_calls 接口重新发起工具调用，"
    "不要在正文中输出任何 DSML/XML 调用标记；若只需回答用户问题，请直接作答。"
)
_EMPTY_REPLY_GUIDANCE = (
    "上一条响应未返回任何正文或工具调用。请直接给出完整答复，或通过标准工具调用继续执行任务。"
)


def detect_leaked_tool_markup(
    text: str,
    *,
    tool_names: Collection[str] = (),
) -> str | None:
    """Detect raw DeepSeek DSML tool-call markup leaked into assistant text.

    Inspects only content outside Markdown code fences/inline code so prose or
    examples discussing DSML are not misclassified as failed tool calls.
    """
    if not text or "dsml" not in text.lower():
        return None
    cleaned = _INLINE_CODE_RE.sub("", _FENCED_CODE_RE.sub("", text))
    if "dsml" not in cleaned.lower():
        return None
    opens = list(_DSML_OPEN_RE.finditer(cleaned))
    if not opens:
        return None
    closes = list(_DSML_CLOSE_RE.finditer(cleaned))
    open_tags = {match.group(1).lower() for match in opens}
    close_tags = {match.group(1).lower() for match in closes}
    offered = {name for name in tool_names if name}
    if open_tags & close_tags & {"calls", "function_calls"}:
        return "dsml"
    for match in opens:
        if match.group(1).lower() != "invoke":
            continue
        name_match = _DSML_NAME_ATTR_RE.search(match.group(2))
        if name_match is None:
            continue
        invoked = (name_match.group(1) or name_match.group(2) or "").strip()
        if (
            invoked in offered
            or (open_tags & {"calls", "function_calls", "parameter"})
            or "invoke" in close_tags
        ):
            return "dsml"
    return None


def strip_leaked_tool_markup(text: str, *, user_text: str = '') -> str:
    """Strip raw leaked DSML tool-call markup outside Markdown code fences and inline code.

    Intended as a last-resort sanitizer on final / no-tool wrap-up turns where
    retrying with structured tool calls is impossible. Preserves legitimate
    prose and fenced/inline code examples discussing DSML.
    """
    if not text or requested_literal(text, user_text) or detect_leaked_tool_markup(text) is None:
        return text
    protected: list[tuple[int, int]] = []
    for pat in (_FENCED_CODE_RE, _INLINE_CODE_RE):
        for match in pat.finditer(text):
            protected.append((match.start(), match.end()))
    protected.sort()

    def _pos_in_protected(pos: int) -> bool:
        for lo, hi in protected:
            if hi <= pos:
                continue
            if lo > pos:
                break
            return True
        return False

    cuts: list[tuple[int, int]] = []
    for match in _DSML_CLOSED_BLOCK_RE.finditer(text):
        # Check only whether the opening DSML tag itself is inside a code fence/inline code;
        # interior parameter payloads (e.g. Python docstrings or Markdown) often contain backticks.
        if not _pos_in_protected(match.start()):
            cuts.append((match.start(), match.end()))

    def _in_cuts(pos: int) -> bool:
        return any(lo <= pos < hi for lo, hi in cuts)

    # Keep prose after a broken wrapper. Unclosed parameter payloads remain private.
    for match in _DSML_OPEN_RE.finditer(text):
        if _in_cuts(match.start()) or _pos_in_protected(match.start()):
            continue
        if match[1].lower() == 'parameter':
            cuts.append((match.start(), len(text)))
            break
        cuts.append(match.span())

    if not cuts:
        return text
    cuts.sort()
    merged: list[tuple[int, int]] = []
    for lo, hi in cuts:
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    parts: list[str] = []
    cursor = 0
    for lo, hi in merged:
        parts.append(text[cursor:lo])
        cursor = hi
    parts.append(text[cursor:])
    cleaned = re.sub(r"\n{3,}", "\n\n", "".join(parts)).strip()
    return cleaned


def _remaining_backoff(delay: float, elapsed: float, error: Exception, emitted: bool) -> float:
    """Count slow connection setup toward retry spacing, never a server cooldown."""
    if elapsed < 1.0 or emitted or not isinstance(error, NetworkError) or isinstance(error, UpstreamError):
        return delay
    # Space attempt starts, not the end of a slow handshake and the next start.
    # Keep a jittered pause even when the failed attempt consumed the interval.
    return min(delay, max(0.1, delay / 8, delay - elapsed))


def _budget_allows(budget: TurnBudget | None, delay: float) -> bool:
    """Whether this turn still has room to sit out one more retry interval."""
    if budget is None:
        return True
    if getattr(budget, 'exhausted', False):
        return False
    return bool(budget.deadline - asyncio.get_running_loop().time() > delay)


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
        record = self._trace.begin(request, self._trace_iteration)
        review_tail = self._reply_review_active() and request.output_contract is None
        buffer_tail = review_tail and not verbatim_reply(request.messages)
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
        stream_started = time.perf_counter()
        first_output_perf: float | None = None
        thinking_started_perf: float | None = None
        ttft_ms = 0.0
        stream_tokens = 0
        text_counter, thinking_counter, tool_counter = StreamUnits(), StreamUnits(), StreamUnits()
        watch = RepetitionWatch(response.draft_budget) if response.draft_budget else None
        last_tool_progress_emit = 0.0

        open_raws: set[str] = set()
        finished_raws: set[str] = set()
        seen_assigned: set[str] = set()
        assigned_seq: dict[str, list[str]] = {}
        mutation_slots: set[tuple[str, str, str]] = set()

        def _fresh_tool_id(raw_id: str, marker: str) -> str:
            suffix = max(1, self._trace_iteration) if marker == 'r' else 2
            candidate = f"{raw_id}__{marker}{suffix}"
            while candidate in prior_ids or candidate in seen_assigned or candidate in names:
                suffix += 1
                candidate = f"{raw_id}__{marker}{suffix}"
            return candidate

        def _record_slot(raw_id: str, assigned_id: str) -> str:
            remapped_ids[raw_id] = assigned_id
            seen_assigned.add(assigned_id)
            assigned_seq.setdefault(raw_id, []).append(assigned_id)
            return assigned_id

        def _unique_tool_id(raw_id: str, kind: str = 'delta') -> str:
            # One raw id can be reused by a second slot inside the same response,
            # so a mapping is reused only while its call is still open. Chunks of
            # the same call must never be split into different ids.
            if not raw_id:
                return ""
            if kind == 'complete' and raw_id in open_raws:
                open_raws.discard(raw_id)
                finished_raws.add(raw_id)
                return remapped_ids.get(raw_id, raw_id)
            if kind == 'start':
                open_raws.add(raw_id)
                if raw_id in remapped_ids and raw_id not in finished_raws:
                    return remapped_ids[raw_id]
                if raw_id in prior_ids or raw_id in remapped_ids or raw_id in seen_assigned:
                    candidate = _fresh_tool_id(raw_id, 'r' if raw_id in prior_ids else 'd')
                else:
                    candidate = raw_id
                return _record_slot(raw_id, candidate)
            if kind == 'complete':
                # A complete without a start: the first one owns the raw id and
                # any later complete for the same id is a different call.
                finished_raws.add(raw_id)
                if raw_id in remapped_ids or raw_id in prior_ids or raw_id in seen_assigned:
                    candidate = _fresh_tool_id(raw_id, 'd' if raw_id in remapped_ids else 'r')
                    return _record_slot(raw_id, candidate)
                return _record_slot(raw_id, raw_id)
            if raw_id in remapped_ids:
                return remapped_ids[raw_id]
            if raw_id not in prior_ids and raw_id not in seen_assigned:
                return _record_slot(raw_id, raw_id)
            candidate = _fresh_tool_id(raw_id, 'r')
            return _record_slot(raw_id, candidate)

        text_parts: list[str] = []
        stream_text = response.text
        text_synced = False
        tool_seen = False
        text_done_emitted = False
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
                # Actual events, including a single byte, take precedence over estimates.
                if (isinstance(event, (ToolCallStart, ToolCallDelta, ToolCallComplete, ThinkingComplete))
                        or (isinstance(event, TextDelta) and event.text)):
                    watch = None
                kind = ('text' if isinstance(event, TextDelta) and event.text else
                        'thinking' if isinstance(event, ThinkingDelta) and event.text else
                        'tool' if isinstance(event, (ToolCallStart, ToolCallComplete)) else None)
                if kind is not None and kind not in first:
                    first.add(kind)
                    is_first = first_output_perf is None
                    record('first_output', kind=kind, is_first=is_first)
                    if is_first:
                        first_output_perf = time.perf_counter()
                        ttft_ms = round((first_output_perf - stream_started) * 1000.0, 3)
                if isinstance(event, TextDelta):
                    if event.text:
                        units = text_counter.feed(event.text)
                        stream_tokens += units
                        response.text_units += units
                    if request.output_contract is None and not buffer_tail:
                        if event.text:
                            text_parts.append(event.text)
                            response.visible_chars += len(event.text)
                            yield Event(
                                text=event.text,
                                stream_output_tokens=stream_tokens,
                                stream_elapsed_ms=round((time.perf_counter() - stream_started) * 1000.0, 3),
                                ttft_ms=ttft_ms,
                            )
                    elif request.output_contract is None:
                        # Clean completed sentences stream immediately. Only a
                        # possible optional suffix waits for semantic review.
                        stream_text += event.text
                        if tool_seen:
                            if event.text:
                                response.visible_chars = len(stream_text)
                                yield Event(
                                    text=event.text,
                                    stream_output_tokens=stream_tokens,
                                    stream_elapsed_ms=round((time.perf_counter() - stream_started) * 1000.0, 3),
                                    ttft_ms=ttft_ms,
                                )
                        else:
                            visible = streaming_boundary(stream_text, response.visible_chars)
                            if visible > response.visible_chars:
                                chunk = stream_text[response.visible_chars:visible]
                                response.visible_chars = visible
                                yield Event(
                                    text=chunk,
                                    stream_output_tokens=stream_tokens,
                                    stream_elapsed_ms=round((time.perf_counter() - stream_started) * 1000.0, 3),
                                    ttft_ms=ttft_ms,
                                )
                    else:
                        if event.text:
                            text_parts.append(event.text)
                elif isinstance(event, TextComplete):
                    if request.output_contract is None and (not review_tail or tool_seen):
                        text_done_emitted = True
                        yield Event(text_done=True)
                elif isinstance(event, ThinkingDelta):
                    # 思考增量只用于实时展示：界面的"思考过程"区边收边渲染。
                    # 完整且带签名的思考块由 ThinkingComplete 收尾（见下），随回复
                    # 入库、并在下一轮原样回传——两条路径互不重复。
                    if event.text:
                        if thinking_started_perf is None:
                            thinking_started_perf = time.perf_counter()
                        units = thinking_counter.feed(event.text)
                        stream_tokens += units
                        response.thinking_units += units
                        if (watch and not response.text and not self.steering.pending
                                and watch.observe(event.text, response.thinking_units,
                                                  time.perf_counter() - thinking_started_perf)
                                and _budget_allows(self.budget, 60.0)):
                            raise _DraftThinkingLimit
                    yield Event(
                        thinking=event.text,
                        stream_output_tokens=stream_tokens,
                        stream_elapsed_ms=round((time.perf_counter() - stream_started) * 1000.0, 3),
                        ttft_ms=ttft_ms,
                    )
                elif isinstance(event, ThinkingComplete):
                    duration_ms = (
                        round((time.perf_counter() - thinking_started_perf) * 1000.0, 1)
                        if thinking_started_perf is not None
                        else None
                    )
                    thinking_started_perf = None
                    response.thinking.append(ThinkingBlock(event.thinking, event.signature, duration_ms=duration_ms))
                elif isinstance(event, ToolCallStart):
                    if not tool_seen:
                        tool_seen = True
                        if buffer_tail and response.visible_chars < len(stream_text):
                            chunk = stream_text[response.visible_chars:]
                            response.visible_chars = len(stream_text)
                            yield Event(
                                text=chunk,
                                stream_output_tokens=stream_tokens,
                                stream_elapsed_ms=round((time.perf_counter() - stream_started) * 1000.0, 3),
                                ttft_ms=ttft_ms,
                            )
                        if review_tail and not text_done_emitted and (stream_text or text_parts):
                            text_done_emitted = True
                            yield Event(text_done=True)
                    mapped_id = _unique_tool_id(event.tool_id, 'start')
                    names[mapped_id] = event.tool_name
                    yield Event(
                        tool=ToolEvent(mapped_id, event.tool_name, {}, ToolPhase.REQUESTED),
                        stream_output_tokens=stream_tokens,
                        stream_elapsed_ms=round((time.perf_counter() - stream_started) * 1000.0, 3),
                        ttft_ms=ttft_ms,
                    )
                elif isinstance(event, ToolCallDelta):
                    if event.text:
                        if first_output_perf is None:
                            first_output_perf = time.perf_counter()
                            ttft_ms = round((first_output_perf - stream_started) * 1000.0, 3)
                        units = tool_counter.feed(event.text)
                        stream_tokens += units
                        response.tool_arg_units += units
                    tool_id = _unique_tool_id(event.tool_id) if event.tool_id else ""
                    if not tool_id:
                        # 个别中转端点只在分片里省略 ID；仅当当前只有一个调用时
                        # 才能安全归因，多个调用并存时宁可等完整参数。
                        tool_id = next(iter(names), "") if len(names) == 1 else ""
                    now_perf = time.perf_counter()
                    if not tool_id or not event.text:
                        if event.text and now_perf - last_tool_progress_emit >= 0.1:
                            last_tool_progress_emit = now_perf
                            yield Event(
                                stream_output_tokens=stream_tokens,
                                stream_elapsed_ms=round((now_perf - stream_started) * 1000.0, 3),
                                ttft_ms=ttft_ms,
                            )
                        continue
                    name = names.get(tool_id, "")
                    if not name:
                        if now_perf - last_tool_progress_emit >= 0.1:
                            last_tool_progress_emit = now_perf
                            yield Event(
                                stream_output_tokens=stream_tokens,
                                stream_elapsed_ms=round((now_perf - stream_started) * 1000.0, 3),
                                ttft_ms=ttft_ms,
                            )
                        continue
                    # Only the preview is bounded. Keep accounting for every
                    # delta and let ToolCallComplete supply the full arguments.
                    raw = raw_arguments.get(tool_id, "")
                    remaining = TOOL_ARGUMENT_PREVIEW_BYTES - len(raw)
                    arguments = None
                    if remaining > 0:
                        raw += event.text[:remaining]
                        raw_arguments[tool_id] = raw
                        arguments = preview_tool_arguments(raw)
                    if arguments and arguments != previews.get(tool_id):
                        previews[tool_id] = arguments
                        last_tool_progress_emit = now_perf
                        yield Event(
                            tool=ToolEvent(tool_id, name, arguments, ToolPhase.REQUESTED),
                            stream_output_tokens=stream_tokens,
                            stream_elapsed_ms=round((now_perf - stream_started) * 1000.0, 3),
                            ttft_ms=ttft_ms,
                        )
                    elif now_perf - last_tool_progress_emit >= 0.1:
                        last_tool_progress_emit = now_perf
                        yield Event(
                            stream_output_tokens=stream_tokens,
                            stream_elapsed_ms=round((now_perf - stream_started) * 1000.0, 3),
                            ttft_ms=ttft_ms,
                        )
                elif isinstance(event, ToolCallComplete):
                    if not tool_seen:
                        tool_seen = True
                        if buffer_tail and response.visible_chars < len(stream_text):
                            chunk = stream_text[response.visible_chars:]
                            response.visible_chars = len(stream_text)
                            yield Event(
                                text=chunk,
                                stream_output_tokens=stream_tokens,
                                stream_elapsed_ms=round((time.perf_counter() - stream_started) * 1000.0, 3),
                                ttft_ms=ttft_ms,
                            )
                        if review_tail and not text_done_emitted and (stream_text or text_parts):
                            text_done_emitted = True
                            yield Event(text_done=True)
                    # Preserve the protocol pair for a repeated slot, but
                    # never dispatch the same mutation twice under a fresh ID.
                    if not event.error and (event.tool_name.startswith('mcp__')
                                            or not self.registry.is_read_only(event.tool_name)):
                        from ..execution import encoded
                        slot = (event.tool_id, event.tool_name, encoded(event.arguments))
                        if slot in mutation_slots:
                            event = replace(event, error='同一响应内的重复变更已拦截，请核对首次调用的结果。')
                        mutation_slots.add(slot)
                    mapped_id = _unique_tool_id(event.tool_id, 'complete')
                    if mapped_id != event.tool_id:
                        event = replace(event, tool_id=mapped_id)
                    response.calls.append(event)
                elif isinstance(event, StreamEnd):
                    response.end = event
                    break
            if text_parts:
                response.text += "".join(text_parts)
                text_parts.clear()
            elif stream_text is not response.text:
                response.text = stream_text
            text_synced = True
            if response.end is None:
                raise UpstreamError("模型响应异常结束，工具未执行")
            if response.end.stop_reason == "refusal":
                # A provider may refuse after streaming tentative calls. Never
                # execute these or replay them as unanswered calls on the next turn.
                response.calls.clear()
                response.end = replace(response.end, response_items=[
                    item for item in response.end.response_items if item.get("type") != "function_call"
                ])
            if assigned_seq and response.end.response_items:
                item_cursors: dict[str, int] = {}
                rewritten_items = []
                for item in response.end.response_items:
                    if item.get('type') == 'function_call':
                        raw_cid = item.get('call_id')
                        if isinstance(raw_cid, str):
                            seq = assigned_seq.get(raw_cid)
                            if seq:
                                pos = item_cursors.get(raw_cid, 0)
                                item_cursors[raw_cid] = pos + 1
                                if pos < len(seq) and seq[pos] != raw_cid:
                                    item = {**item, 'call_id': seq[pos]}
                    rewritten_items.append(item)
                response.end = replace(response.end, response_items=rewritten_items)
            if review_tail and response.calls:
                if response.visible_chars < len(response.text):
                    chunk = response.text[response.visible_chars:]
                    response.visible_chars = len(response.text)
                    yield Event(text=chunk)
                if response.text and not text_done_emitted:
                    text_done_emitted = True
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
                elapsed_ms=round((time.perf_counter() - stream_started) * 1000.0, 3),
                ttft_ms=ttft_ms,
                response_model=response.end.response_model,
            )
            if request.output_contract is not None and not response.calls:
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
                if text_parts:
                    response.text += "".join(text_parts)
                    text_parts.clear()
                elif stream_text is not response.text:
                    response.text = stream_text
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

    async def _stream_iteration_with_retries(
        self,
        state: _TurnRunState,
        final_round: bool,
    ) -> AsyncGenerator[Event, None]:
        """Stream model response, handling prompt-length emergency compaction, truncation growth, and transient retries."""
        assert state.request is not None and state.active_response is not None
        request = state.request
        base_reminder = request.reminder
        offered_tool_names = frozenset(
            str(tool["name"])
            for tool in (request.tools or ())
            if isinstance(tool, dict) and tool.get("name")
        )
        truncated = 0
        compact_retry = False
        draft = state.active_response.draft_budget
        redirected = False

        def retry_space(guidance: str) -> tuple[str, int]:
            # Each strategy replaces the previous hint. Reserve only the new
            # wrapper and its text in addition to the original input.
            suffix = ('\n' if base_reminder else '') + system_reminder(guidance)
            window = self.context_manager.context_window
            available = window - state.full_input - state.safety
            if window > 0:
                tokenizer = getattr(self.context_manager, '_tokenizer', lambda: None)()
                available -= request_overhead(Request(reminder=suffix), tokenizer=tokenizer) + 1
            limit = state.budget.limits.max_output_tokens_per_request
            if limit is not None:
                available = min(available, limit)
            return base_reminder + suffix, available

        truncation_elapsed = 0.0
        malformed_tool_retries = 0
        empty_reply_retries = 0
        consecutive_retries = 0
        failed_seconds = 0.0
        rate_limits = 0
        partial_replays = 0
        emergency_compacted = False
        state.pending_tools = {}
        while True:
            emitted = False
            attempt_started = time.monotonic()
            if not truncated and not redirected:
                state.active_response.draft_budget = draft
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
                if not self._steering_cut_stream and state.pending_tools:
                    final_call_ids = {call.tool_id for call in state.active_response.calls}
                    for tool_id in list(state.pending_tools):
                        if tool_id in final_call_ids:
                            continue
                        name, arguments = state.pending_tools.pop(tool_id)
                        yield Event(tool=ToolEvent(
                            tool_id, name, arguments, ToolPhase.END,
                            Result('工具请求未完成，此步骤未执行。', True, 'stream_interrupted'),
                            'not_applied'))
                leaked_markup = (
                    detect_leaked_tool_markup(
                        state.active_response.text,
                        tool_names=offered_tool_names,
                    )
                    if (
                        offered_tool_names
                        and request.output_contract is None
                        and state.active_response.end is not None
                        and state.active_response.end.stop_reason != "refusal"
                        and not requested_literal(state.active_response.text, self._task_goal)
                        and not state.active_response.calls
                        and not self._steering_cut_stream
                    )
                    else None
                )
                if leaked_markup is None:
                    empty_reply = (
                        not state.active_response.text.strip()
                        and not state.active_response.calls
                        and not self._steering_cut_stream
                        and request.output_contract is None
                        and state.active_response.end is not None
                        and state.active_response.end.stop_reason in {"stop", "end_turn", "stop_sequence"}
                    )
                    if empty_reply and self.steering.pending and not final_round:
                        self._steering_cut_stream = True
                        break
                    if empty_reply and empty_reply_retries < EMPTY_REPLY_MAX_RETRIES:
                        empty_reply_retries += 1
                        state.total_retries += 1
                        if getattr(self, '_trace', None) is not None:
                            self._trace.write(
                                'empty_reply_retry',
                                iteration=self._trace_iteration,
                                attempt=empty_reply_retries,
                            )
                        yield Event(reset_text=True)
                        state.active_response = _Response()
                        yield Event(
                            notice=(
                                f"模型返回了空内容，正在自动重试"
                                f"（第 {empty_reply_retries}/{EMPTY_REPLY_MAX_RETRIES} 次）…"
                            ),
                            notice_kind="retry",
                        )
                        if _EMPTY_REPLY_GUIDANCE not in base_reminder:
                            request.reminder = (f"{base_reminder}\n" if base_reminder else "") + system_reminder(
                                _EMPTY_REPLY_GUIDANCE
                            )
                        continue
                    if state.active_response.end and state.active_response.calls:
                        state.peak_thinking_units = max(state.peak_thinking_units, state.active_response.thinking_units,
                                                        state.active_response.end.reasoning_tokens)
                    break
                if malformed_tool_retries >= MALFORMED_TOOL_CALL_MAX_RETRIES:
                    if getattr(self, '_trace', None) is not None:
                        self._trace.write(
                            'malformed_tool_markup_detected',
                            iteration=self._trace_iteration,
                            kind=leaked_markup,
                            attempt=malformed_tool_retries,
                            action='abort',
                        )
                    yield Event(reset_text=True)
                    state.active_response = _Response()
                    raise LLMError(
                        f"模型连续将工具调用输出为未解析的原始标记（{leaked_markup.upper()}），"
                        "工具未实际执行；请重试、切换模型，或检查上游网关的工具调用解析。"
                    )
                malformed_tool_retries += 1
                state.total_retries += 1
                if getattr(self, '_trace', None) is not None:
                    self._trace.write(
                        'malformed_tool_markup_detected',
                        iteration=self._trace_iteration,
                        kind=leaked_markup,
                        attempt=malformed_tool_retries,
                        action='retry',
                    )
                yield Event(reset_text=True)
                state.active_response = _Response()
                yield Event(
                    notice=(
                        f"模型将工具调用输出成了原始标记文本（{leaked_markup.upper()}），未实际执行，"
                        f"正在自动重试（第 {malformed_tool_retries}/{MALFORMED_TOOL_CALL_MAX_RETRIES} 次）…"
                    ),
                    notice_kind="retry",
                )
                if _LEAKED_TOOL_CALL_GUIDANCE not in base_reminder:
                    request.reminder = (f"{base_reminder}\n" if base_reminder else "") + system_reminder(
                        _LEAKED_TOOL_CALL_GUIDANCE
                    )
                continue
            except _DraftThinkingLimit:
                # The stream has closed. No text, tool invocation or signed
                # reasoning from this discarded attempt enters the conversation.
                assert draft is not None
                if self.steering.pending:
                    self._steering_cut_stream = True
                    state.active_response = _Response()
                    break
                state.draft_redirected = True
                redirected = True
                state.total_retries += 1
                state.active_response = _Response()
                # Only adjust independent reasoning controls. Preserve space for a long write.
                if supports_thinking_budget(self.provider):
                    request.max_thinking_tokens = draft.review_after
                request.reminder, available = retry_space(
                    '上次生成持续重复，尚未执行新操作。保留已完成的检查，简短构思，'
                    '按用户要求继续一个可验证的小步骤。长文件可分步写入，之后补全并验收。')
                if self.context_manager.context_window > 0 and available < state.output_budget:
                    if available < ARTIFACT_OUTPUT_FLOOR:
                        raise ContextCompactionError('上下文剩余空间不足，无法安全重试。') from None
                    state.output_budget = available
                    request.max_output_tokens = available
                yield Event(reset_text=True)
                yield Event(notice='检测到持续重复的思考，尚未输出正文或调用工具。已保留之前的操作，正在分步重试。',
                            notice_kind='retry')
                continue
            except PromptTooLongError as exc:
                for tool_id, (name, arguments) in state.pending_tools.items():
                    yield Event(tool=ToolEvent(
                        tool_id, name, arguments, ToolPhase.END,
                        Result('对话内容过长，正在压缩重试，此步骤未执行。', True, 'stream_interrupted'),
                        'not_applied'))
                state.pending_tools.clear()
                if emergency_compacted:
                    raise
                emergency_compacted = True
                state.active_response = _Response()
                async with aclosing(self._prepare_emergency_compaction(
                    state.conv, request, state.tool_defs, state.active_block,
                    state.output_budget, state.safety, exc, state.skip_emergency_compaction,
                )) as compact_events:
                    async for ev in compact_events:
                        yield ev
                state.full_input = pkg_symbol('estimate_request', estimate_request)(request, state.conv)
                if request.max_output_tokens:
                    state.output_budget = request.max_output_tokens
                base_reminder = request.reminder
            except ResponseIncompleteError as exc:
                truncated += 1
                attempt_elapsed = max(0.0, time.monotonic() - attempt_started)
                # A transport or adapter may have lowered the assembled request.
                if exc.output_limit is not None:
                    state.output_budget = exc.output_limit
                if exc.usage is not None:
                    usage = exc.usage
                    yield Event(
                        input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                        cache_read=usage.cache_read, cache_write=usage.cache_write or usage.cache_creation,
                        input_includes_cache=usage.input_includes_cache, response_model=usage.response_model,
                    )
                if exc.truncation_cause and exc.truncation_cause not in {"thinking_exhausted", "tool_args_truncated"}:
                    # A policy stop cannot be fixed by increasing the output budget.
                    raise LLMError(str(exc), error_code=exc.truncation_cause) from exc
                truncation_elapsed += attempt_elapsed
                resp = state.active_response
                had_pending_tools = bool(state.pending_tools)
                truncated_tools = tuple(dict.fromkeys(name for name, _ in state.pending_tools.values()))
                cause = classify_truncation(
                    thinking_units=resp.thinking_units,
                    text_units=resp.text_units,
                    tool_arg_units=resp.tool_arg_units,
                    has_pending_tools=had_pending_tools,
                    usage=exc.usage,
                )
                guidance = truncation_retry_guidance(cause, truncated_tools, offered_tools=offered_tool_names)
                # On a long shared-budget response, replaying 100k+ tokens can
                # repeat the same failure. Retry only the unexecuted step once.
                compact_step = (
                    truncated == 1 and had_pending_tools and cause == 'tool_args_truncated'
                    and not final_round
                    and (redirected or (state.output_budget > OUTPUT_BUDGET_CEILING and (
                        attempt_elapsed >= TRUNCATION_SLOW_RETRY_SECONDS
                        or (exc.usage is not None and exc.usage.reasoning_tokens >= OUTPUT_BUDGET_CEILING))))
                )
                if compact_step:
                    guidance += ' 本轮只提交一个完整的小步骤，控制在约 4000 tokens 内，收到执行结果后再继续。'
                retry_reminder, available = retry_space(guidance)
                compact_budget = 0
                if compact_step:
                    compact_budget = state.budget.limits.limit_output(state.output_budget)
                    if self.context_manager.context_window > 0:
                        compact_budget = min(compact_budget, available)
                grown = grow_output_budget(state.output_budget, available=available)
                # 运行时自发现：任何未收录的新模型只要实测吐出思考 token 且撞上 thinking_exhausted，
                # 在未手动钉死 max_output_tokens 且窗口足够时，直接跃迁到安全思考基线（65,536）
                # 只在本轮保留提高后的预算，避免影响复用同一模型的并行会话。
                explicit_cap = bool(getattr(self.provider, '_explicit_output_budget', False))
                provider_base_budget = int(getattr(self.provider, '_max_output_tokens', 0) or 0)
                if (
                    cause == 'thinking_exhausted'
                    and truncated == 1
                    and state.output_budget < DISCOVERED_THINKING_OUTPUT_BUDGET
                ):
                    if (
                        not explicit_cap
                        and self.context_manager.context_window >= 128_000
                    ):
                        discovered = min(DISCOVERED_THINKING_OUTPUT_BUDGET, max(0, int(available)))
                        if discovered > grown and discovered > state.output_budget:
                            grown = discovered
                            self._turn_output_floor = max(getattr(self, '_turn_output_floor', 0), discovered)
                    elif (
                        explicit_cap
                        and provider_base_budget >= ARTIFACT_OUTPUT_FLOOR
                        and state.output_budget <= 16_384
                        and self.context_manager.context_window >= 64_000
                    ):
                        # 常规配置了 8,192 / 16,384 上限的思考模型首轮被思考耗尽时，
                        # 仅倍增至 16,384 仍易在长方案题中再次空输出崩溃；允许本轮单次跃迁至 32,768。
                        thinking_jump = min(OUTPUT_BUDGET_CEILING, max(0, int(available)))
                        if thinking_jump > grown and thinking_jump > state.output_budget:
                            grown = thinking_jump
                            self._turn_output_floor = max(getattr(self, '_turn_output_floor', 0), thinking_jump)
                for tool_id, (name, arguments) in state.pending_tools.items():
                    yield Event(tool=ToolEvent(
                        tool_id, name, arguments, ToolPhase.END,
                        Result('输出被截断，此步骤未执行。', True, 'output_truncated'),
                        'not_applied'))
                state.pending_tools.clear()
                repeated_thinking_loop = (
                    cause == 'thinking_exhausted'
                    and truncated >= 2
                    and not had_pending_tools
                    and resp.text_units == 0
                )
                slow_zero_progress = (
                    truncated >= 2
                    and truncation_elapsed >= TRUNCATION_SLOW_RETRY_SECONDS * 2
                    and not had_pending_tools
                    and resp.text_units == 0
                )
                slow_thinking_exhausted = (
                    cause == 'thinking_exhausted'
                    and attempt_elapsed >= TRUNCATION_SLOW_RETRY_SECONDS
                    and (
                        truncated >= 2
                        or (not had_pending_tools and resp.text_units == 0 and attempt_elapsed >= TRUNCATION_SLOW_RETRY_SECONDS * 2)
                    )
                )
                # 当默认预算已达到或高于自动放大天花板（例如推理模型默认 65,536）导致
                # grown == 0 时，若首轮并未在长思考中耗尽过久，允许 1 次同预算策略纠偏重试
                # （要求精简思考、先写骨架再用 edit 分段补全），避免零重试直接报错。
                same_budget_retry = (
                    not grown
                    and truncated == 1
                    and state.output_budget > 0
                    and (self.context_manager.context_window <= 0 or available >= state.output_budget)
                    and not (cause == 'thinking_exhausted' and attempt_elapsed >= TRUNCATION_SLOW_RETRY_SECONDS)
                )
                if (
                    truncated > TRUNCATION_MAX_RETRIES
                    or compact_retry
                    or (redirected and cause == 'thinking_exhausted' and not had_pending_tools and not resp.text_units)
                    or (compact_step and compact_budget < ARTIFACT_OUTPUT_FLOOR)
                    or (not compact_step and not grown and not same_budget_retry)
                    or repeated_thinking_loop
                    or slow_zero_progress
                    or slow_thinking_exhausted
                ):
                    raise _truncation_exhausted(
                        exc, state.output_budget,
                        code=had_pending_tools or state.completion.ui.active,
                        cause=cause,
                        truncated_tools=truncated_tools,
                        attempts=max(0, truncated - 1) + int(redirected),
                        elapsed_seconds=truncation_elapsed,
                    ) from exc
                retry_budget = grown if grown else state.output_budget
                if compact_step:
                    compact_retry = True
                    retry_budget = compact_budget
                    if supports_thinking_budget(self.provider):
                        request.max_thinking_tokens = min(request.max_thinking_tokens or 4_096, 4_096)
                state.total_retries += 1
                yield Event(reset_text=True)
                state.active_response = _Response()
                budget_action = (
                    f"把上限提到 {retry_budget:,}" if retry_budget > state.output_budget
                    else f"保持上限 {retry_budget:,}"
                )
                if compact_step:
                    notice = (
                        '模型输出被截断，本次工具调用未执行。已保留之前的操作，'
                        f'正在用较小步骤重试一次（本次上限 {retry_budget:,} tokens）。'
                    )
                elif cause == 'thinking_exhausted':
                    notice = (
                        f"思考过程耗尽单轮上限（{state.output_budget:,} tokens），"
                        f"已要求精简思考并改为分步交付，{budget_action} 后重试（第 {truncated}/{TRUNCATION_MAX_RETRIES} 次）…"
                    )
                elif cause == 'tool_args_truncated':
                    tool_label = "、".join(truncated_tools) if truncated_tools else "工具"
                    notice = (
                        f"工具调用（{tool_label}）达到单轮上限（{state.output_budget:,} tokens）被截断且未落盘，"
                        f"已改为先写骨架再分段补全，并{budget_action} 后重试（第 {truncated}/{TRUNCATION_MAX_RETRIES} 次）…"
                    )
                else:
                    notice = (
                        f"输出达到单轮上限（{state.output_budget:,} tokens），"
                        f"已改为精简分步并{budget_action} 后重试（第 {truncated}/{TRUNCATION_MAX_RETRIES} 次）…"
                    )
                yield Event(notice=notice, notice_kind="retry")
                if grown and not compact_step and cause != 'thinking_exhausted' and not explicit_cap:
                    prev_floor = int(getattr(self, '_turn_output_floor', 0) or 0)
                    self._turn_output_floor = max(prev_floor, grown)
                state.output_budget = retry_budget
                request.max_output_tokens = retry_budget
                request.reminder = retry_reminder
            except (RateLimitError, NetworkError) as exc:
                consecutive_retries += 1
                attempt_seconds = time.monotonic() - attempt_started
                failed_seconds += attempt_seconds
                rate_limits += int(isinstance(exc, RateLimitError))
                response = state.active_response
                started = emitted or bool(response.text or response.calls or response.thinking_units
                                          or response.tool_arg_units or response.thinking)
                if consecutive_retries > STREAM_MAX_RETRIES:
                    for tool_id, (name, arguments) in state.pending_tools.items():
                        yield Event(tool=ToolEvent(
                            tool_id, name, arguments, ToolPhase.END,
                            Result('连接中断，此步骤未执行。', True, 'stream_interrupted'),
                            'not_applied'))
                    state.pending_tools.clear()
                    raise _retries_exhausted(exc, STREAM_MAX_RETRIES) from exc
                retry_base = pkg_symbol('STREAM_RETRY_BASE_DELAY', STREAM_RETRY_BASE_DELAY)
                retry_max_delay = pkg_symbol('STREAM_RETRY_MAX_DELAY', STREAM_RETRY_MAX_DELAY)
                retry_after_cap = pkg_symbol('STREAM_RETRY_AFTER_MAX_DELAY', STREAM_RETRY_AFTER_MAX_DELAY)
                retry_jitter = pkg_symbol('STREAM_RETRY_JITTER', STREAM_RETRY_JITTER)
                server_delay = exc.retry_after if isinstance(exc, (RateLimitError, UpstreamError)) else None
                if server_delay is not None:
                    if server_delay > retry_after_cap:
                        for tool_id, (name, arguments) in state.pending_tools.items():
                            yield Event(tool=ToolEvent(
                                tool_id, name, arguments, ToolPhase.END,
                                Result('连接中断，此步骤未执行。', True, 'stream_interrupted'),
                                'not_applied'))
                        state.pending_tools.clear()
                        raise _retry_too_long(exc, server_delay, retry_after_cap) from exc
                    delay = max(0.5, float(server_delay))
                else:
                    # Without Retry-After, 429 on high-latency endpoints needs a wider
                    # backoff span than generic transport glitches so queued callers do
                    # not burn all retries before in-flight upstream requests finish.
                    effective_base = (
                        max(2.0, retry_base * 2.0)
                        if isinstance(exc, RateLimitError) and retry_base >= 1.0
                        else retry_base
                    )
                    delay = _compute_retry_delay(
                        consecutive_retries,
                        base_delay=effective_base,
                        max_delay=retry_max_delay,
                        jitter=retry_jitter,
                    )
                    delay = _remaining_backoff(delay, attempt_seconds, exc, started)
                partial_replays += int(started)
                if request.audit is not None:
                    retry_extra: dict[str, object] = {}
                    err_meta = error_metadata(exc)
                    for key in ('error_type', 'error_code', 'is_timeout', 'http_status'):
                        if key in err_meta:
                            retry_extra[key] = err_meta[key]
                    request.audit('retry_scheduled', attempt=consecutive_retries,
                                  attempt_ms=round(attempt_seconds * 1000, 3),
                                  attempt_seconds=round(attempt_seconds, 3),
                                  failed_ms=round(failed_seconds * 1000, 3),
                                  backoff_ms=round(delay * 1000, 3),
                                  upstream=isinstance(exc, UpstreamError),
                                  rate_limits=rate_limits, partial_replays=partial_replays,
                                  **retry_extra)
                if not _budget_allows(self.budget, delay):
                    remaining_budget = (
                        self.budget.deadline - asyncio.get_running_loop().time()
                        if self.budget is not None
                        else 0.0
                    )
                    # Explicit server Retry-After (or >1s remaining) retires immediately;
                    # short computed backoffs (<=1s left) emit RetryStatus so the active
                    # turn deadline interrupts the sleep with stop_reason='turn_deadline'.
                    if server_delay is not None or remaining_budget > 1.0 or remaining_budget <= 0.0:
                        for tool_id, (name, arguments) in state.pending_tools.items():
                            yield Event(tool=ToolEvent(
                                tool_id, name, arguments, ToolPhase.END,
                                Result('连接中断，此步骤未执行。', True, 'stream_interrupted'),
                                'not_applied'))
                        state.pending_tools.clear()
                        raise _retry_budget_exhausted(exc, delay) from exc
                if emitted:
                    for tool_id, (name, arguments) in state.pending_tools.items():
                        yield Event(tool=ToolEvent(
                            tool_id, name, arguments, ToolPhase.END,
                            Result('连接中断，正在重试。', True, 'stream_interrupted'),
                            'not_applied'))
                    state.pending_tools.clear()
                    yield Event(reset_text=True)
                state.active_response = _Response()
                retry = RetryStatus(
                    _retry_reason(exc),
                    consecutive_retries,
                    STREAM_MAX_RETRIES,
                    time.monotonic() + delay,
                    phase="scheduled",
                )
                wait_label = f"{max(1, round(delay))} 秒后" if delay >= 0.5 else "即将"
                yield Event(
                    notice=f"{retry.reason}，{wait_label}自动重试（第 {consecutive_retries}/{STREAM_MAX_RETRIES} 次）…",
                    notice_kind="retry",
                    retry=retry,
                )
                if final_round:
                    await asyncio.sleep(delay)
                elif await self._retry_interrupted(delay):
                    self._steering_cut_stream = True
                    yield Event(retry=replace(retry, retry_at=None, phase="interrupted"))
                    return
                yield Event(retry=replace(retry, retry_at=None, phase="started"))
                state.total_retries += 1
            except Exception:
                for tool_id, (name, arguments) in state.pending_tools.items():
                    yield Event(tool=ToolEvent(
                        tool_id, name, arguments, ToolPhase.END,
                        Result('本轮异常终止，此步骤未执行。', True, 'stream_interrupted'),
                        'not_applied'))
                state.pending_tools.clear()
                raise
