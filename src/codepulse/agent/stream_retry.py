"""Recovery decisions and retry accounting for one streamed model request."""
from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .budget import TurnBudget
    from .runner_stream import _AgentStreamMixin

from ..capability import ARTIFACT_OUTPUT_FLOOR, OUTPUT_BUDGET_CEILING, grow_output_budget
from ..compact import ContextCompactionError
from ..compact.token import estimate_request, request_overhead
from ..llm import Request
from ..llm.errors import (
    LLMError,
    NetworkError,
    PromptTooLongError,
    RateLimitError,
    ResponseIncompleteError,
    UpstreamError,
)
from ..prompt import system_reminder
from ..reasoning import DISCOVERED_THINKING_OUTPUT_BUDGET
from ..request_trace import error_metadata
from ..tool import Result
from .draft_budget import supports_thinking_budget
from .events import ToolEvent, ToolPhase
from .reply_review import requested_literal
from .runner_helpers import _TurnRunState, pkg_symbol
from .tool_markup import detect_leaked_tool_markup
from .types import (
    EMPTY_REPLY_MAX_RETRIES,
    MALFORMED_TOOL_CALL_MAX_RETRIES,
    STREAM_RETRY_AFTER_MAX_DELAY,
    STREAM_RETRY_BASE_DELAY,
    STREAM_RETRY_JITTER,
    STREAM_RETRY_MAX_DELAY,
    TRUNCATION_MAX_RETRIES,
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


class _DraftThinkingLimit(Exception):
    """Local strategy change before any text or tool, not a transport failure."""


_LEAKED_TOOL_CALL_GUIDANCE = (
    "上一条回复把工具调用输出成了未解析的原始标记文本（例如 DSML），未实际执行。"
    "若需要执行操作，请通过标准结构化 tool_calls 接口重新发起工具调用，"
    "不要在正文中输出任何 DSML/XML 调用标记；若只需回答用户问题，请直接作答。"
)
_EMPTY_REPLY_GUIDANCE = (
    "上一条响应未返回任何正文或工具调用。请直接给出完整答复，或通过标准工具调用继续执行任务。"
)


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


def _close_pending_tools(
    state: _TurnRunState, message: str, code: str = "stream_interrupted",
) -> Iterator[Event]:
    for tool_id, (name, arguments) in state.pending_tools.items():
        yield Event(tool=ToolEvent(
            tool_id, name, arguments, ToolPhase.END, Result(message, True, code), 'not_applied',
        ))
    state.pending_tools.clear()


class StreamRetry:
    """Keep each request's retry counts, guidance and output budget independent."""

    def __init__(
        self, agent: _AgentStreamMixin, state: _TurnRunState, final_round: bool,
        *, slow_retry_seconds: float, max_retries: int,
    ) -> None:
        self.agent = agent
        self.state = state
        self.final_round = final_round
        self.slow_retry_seconds = slow_retry_seconds
        self.max_retries = max_retries
        self.interrupted = False
        assert state.request is not None and state.active_response is not None
        self.request = state.request
        self.base_reminder = self.request.reminder
        self.offered_tool_names = frozenset(
            str(tool["name"]) for tool in (self.request.tools or ())
            if isinstance(tool, dict) and tool.get("name")
        )
        self.draft = state.active_response.draft_budget
        self.truncated = 0
        self.compact_retry = False
        self.redirected = False
        self.truncation_elapsed = 0.0
        self.malformed_tool_retries = 0
        self.empty_reply_retries = 0
        self.consecutive_retries = 0
        self.failed_seconds = 0.0
        self.rate_limits = 0
        self.partial_replays = 0
        self.emergency_compacted = False

    def retry_space(self, guidance: str) -> tuple[str, int]:
        agent, state = self.agent, self.state
        # Each strategy replaces the previous hint. Reserve only the new
        # wrapper and its text in addition to the original input.
        suffix = ('\n' if self.base_reminder else '') + system_reminder(guidance)
        window = agent.context_manager.context_window
        available = window - state.full_input - state.safety
        if window > 0:
            tokenizer = getattr(agent.context_manager, '_tokenizer', lambda: None)()
            available -= request_overhead(Request(reminder=suffix), tokenizer=tokenizer) + 1
        limit = state.budget.limits.max_output_tokens_per_request
        if limit is not None:
            available = min(available, limit)
        return self.base_reminder + suffix, available

    async def run(self) -> AsyncGenerator[Event, None]:
        agent, state, request = self.agent, self.state, self.request
        assert state.active_response is not None
        state.pending_tools = {}
        while True:
            emitted = False
            attempt_started = time.monotonic()
            if not self.truncated and not self.redirected:
                state.active_response.draft_budget = self.draft
            try:
                async with aclosing(agent._stream_until_steering(
                    state.conv, state.active_response, request,
                    cuttable=not self.final_round and state.turn_contract is None,
                )) as stream_events:
                    async for event in stream_events:
                        emitted = True
                        if event.tool is not None and event.tool.phase == ToolPhase.REQUESTED:
                            state.pending_tools[event.tool.tool_id] = (event.tool.name, event.tool.arguments)
                        yield event
                if not agent._steering_cut_stream and state.pending_tools:
                    final_call_ids = {call.tool_id for call in state.active_response.calls}
                    for tool_id in list(state.pending_tools):
                        if tool_id in final_call_ids:
                            continue
                        name, arguments = state.pending_tools.pop(tool_id)
                        yield Event(tool=ToolEvent(
                            tool_id, name, arguments, ToolPhase.END,
                            Result('工具请求未完成，此步骤未执行。', True, 'stream_interrupted'),
                            'not_applied'))
                repair = self._reply_repair()
                if repair is None:
                    return
                for event in repair:
                    yield event
            except _DraftThinkingLimit:
                for event in self._redirect_draft():
                    yield event
                if self.interrupted:
                    return
            except PromptTooLongError as exc:
                for event in _close_pending_tools(state, '对话内容过长，正在压缩重试，此步骤未执行。'):
                    yield event
                if self.emergency_compacted:
                    raise
                self.emergency_compacted = True
                state.active_response = _Response()
                async with aclosing(agent._prepare_emergency_compaction(
                    state.conv, request, state.tool_defs, state.active_block,
                    state.output_budget, state.safety, exc, state.skip_emergency_compaction,
                )) as compact_events:
                    async for ev in compact_events:
                        yield ev
                state.full_input = pkg_symbol('estimate_request', estimate_request)(request, state.conv)
                if request.max_output_tokens:
                    state.output_budget = request.max_output_tokens
                self.base_reminder = request.reminder
            except ResponseIncompleteError as exc:
                for event in self._truncation(exc, attempt_started):
                    yield event
            except (RateLimitError, NetworkError) as exc:
                async with aclosing(self._network(exc, attempt_started, emitted)) as retries:
                    async for event in retries:
                        yield event
                if self.interrupted:
                    return
            except Exception:
                for event in _close_pending_tools(state, '本轮异常终止，此步骤未执行。'):
                    yield event
                raise

    def _reply_repair(self) -> Iterator[Event] | None:
        agent, state, request = self.agent, self.state, self.request
        assert state.active_response is not None
        leaked_markup = (
            detect_leaked_tool_markup(
                state.active_response.text,
                tool_names=self.offered_tool_names,
            )
            if (
                self.offered_tool_names
                and request.output_contract is None
                and state.active_response.end is not None
                and state.active_response.end.stop_reason != "refusal"
                and not requested_literal(state.active_response.text, agent._task_goal)
                and not state.active_response.calls
                and not agent._steering_cut_stream
            )
            else None
        )
        if leaked_markup is not None:
            return self._repair_markup(leaked_markup)
        response = state.active_response
        empty_reply = (
            not response.text.strip() and not response.calls and not agent._steering_cut_stream
            and request.output_contract is None and response.end is not None
            and response.end.stop_reason in {"stop", "end_turn", "stop_sequence"}
        )
        if empty_reply and agent.steering.pending and not self.final_round:
            agent._steering_cut_stream = True
            return None
        if empty_reply and self.empty_reply_retries < EMPTY_REPLY_MAX_RETRIES:
            return self._retry_empty()
        if response.end and response.calls:
            state.peak_thinking_units = max(state.peak_thinking_units, response.thinking_units, response.end.reasoning_tokens)
        return None

    def _retry_empty(self) -> Iterator[Event]:
        agent, state, request = self.agent, self.state, self.request
        self.empty_reply_retries += 1
        state.total_retries += 1
        if getattr(agent, '_trace', None) is not None:
            agent._trace.write(
                'empty_reply_retry',
                iteration=agent._trace_iteration,
                attempt=self.empty_reply_retries,
            )
        yield Event(reset_text=True)
        state.active_response = _Response()
        yield Event(
            notice=(
                f"模型返回了空内容，正在自动重试"
                f"（第 {self.empty_reply_retries}/{EMPTY_REPLY_MAX_RETRIES} 次）…"
            ),
            notice_kind="retry",
        )
        if _EMPTY_REPLY_GUIDANCE not in self.base_reminder:
            request.reminder = (f"{self.base_reminder}\n" if self.base_reminder else "") + system_reminder(
                _EMPTY_REPLY_GUIDANCE
            )

    def _repair_markup(self, leaked_markup: str) -> Iterator[Event]:
        agent, state, request = self.agent, self.state, self.request
        exhausted = self.malformed_tool_retries >= MALFORMED_TOOL_CALL_MAX_RETRIES
        if not exhausted:
            self.malformed_tool_retries += 1
            state.total_retries += 1
        if getattr(agent, '_trace', None) is not None:
            agent._trace.write(
                'malformed_tool_markup_detected',
                iteration=agent._trace_iteration,
                kind=leaked_markup,
                attempt=self.malformed_tool_retries,
                action='abort' if exhausted else 'retry',
            )
        yield Event(reset_text=True)
        state.active_response = _Response()
        if exhausted:
            raise LLMError(
                f"模型连续将工具调用输出为未解析的原始标记（{leaked_markup.upper()}），"
                "工具未实际执行；请重试、切换模型，或检查上游网关的工具调用解析。"
            )
        yield Event(
            notice=(
                f"模型将工具调用输出成了原始标记文本（{leaked_markup.upper()}），未实际执行，"
                f"正在自动重试（第 {self.malformed_tool_retries}/{MALFORMED_TOOL_CALL_MAX_RETRIES} 次）…"
            ),
            notice_kind="retry",
        )
        if _LEAKED_TOOL_CALL_GUIDANCE not in self.base_reminder:
            request.reminder = (f"{self.base_reminder}\n" if self.base_reminder else "") + system_reminder(
                _LEAKED_TOOL_CALL_GUIDANCE
            )

    def _redirect_draft(self) -> Iterator[Event]:
        agent, state, request = self.agent, self.state, self.request
        # The stream has closed. No text, tool invocation or signed
        # reasoning from this discarded attempt enters the conversation.
        assert self.draft is not None
        if agent.steering.pending:
            agent._steering_cut_stream = True
            state.active_response = _Response()
            self.interrupted = True
            return
        state.draft_redirected = True
        self.redirected = True
        state.total_retries += 1
        state.active_response = _Response()
        # Only adjust independent reasoning controls. Preserve space for a long write.
        if supports_thinking_budget(agent.provider):
            request.max_thinking_tokens = self.draft.review_after
        request.reminder, available = self.retry_space(
            '上次生成持续重复，尚未执行新操作。保留已完成的检查，简短构思，'
            '按用户要求继续一个可验证的小步骤。长文件可分步写入，之后补全并验收。')
        if agent.context_manager.context_window > 0 and available < state.output_budget:
            if available < ARTIFACT_OUTPUT_FLOOR:
                raise ContextCompactionError('上下文剩余空间不足，无法安全重试。') from None
            state.output_budget = available
            request.max_output_tokens = available
        yield Event(reset_text=True)
        yield Event(notice='检测到持续重复的思考，尚未输出正文或调用工具。已保留之前的操作，正在分步重试。',
                    notice_kind='retry')

    def _truncation(self, exc: ResponseIncompleteError, attempt_started: float) -> Iterator[Event]:
        agent, state, request = self.agent, self.state, self.request
        assert state.active_response is not None
        self.truncated += 1
        attempt_elapsed = max(0.0, time.monotonic() - attempt_started)
        # A transport or adapter may have lowered the assembled request.
        if exc.output_limit is not None:
            state.output_budget = exc.output_limit
        if exc.usage is not None:
            usage = exc.usage
            yield Event(
                usage_available=usage.usage_available,
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                cache_read=usage.cache_read, cache_write=usage.cache_write or usage.cache_creation,
                input_includes_cache=usage.input_includes_cache, response_model=usage.response_model,
            )
        if exc.truncation_cause and exc.truncation_cause not in {"thinking_exhausted", "tool_args_truncated"}:
            # A policy stop cannot be fixed by increasing the output budget.
            raise LLMError(str(exc), error_code=exc.truncation_cause) from exc
        self.truncation_elapsed += attempt_elapsed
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
        guidance = truncation_retry_guidance(cause, truncated_tools, offered_tools=self.offered_tool_names)
        # On a long shared-budget response, replaying 100k+ tokens can
        # repeat the same failure. Retry only the unexecuted step once.
        compact_step = (
            self.truncated == 1 and had_pending_tools and cause == 'tool_args_truncated'
            and not self.final_round
            and (self.redirected or (state.output_budget > OUTPUT_BUDGET_CEILING and (
                attempt_elapsed >= self.slow_retry_seconds
                or (exc.usage is not None and exc.usage.reasoning_tokens >= OUTPUT_BUDGET_CEILING))))
        )
        if compact_step:
            guidance += ' 本轮只提交一个完整的小步骤，控制在约 4000 tokens 内，收到执行结果后再继续。'
        retry_reminder, available = self.retry_space(guidance)
        compact_budget = 0
        if compact_step:
            compact_budget = state.budget.limits.limit_output(state.output_budget)
            if agent.context_manager.context_window > 0:
                compact_budget = min(compact_budget, available)
        ceiling = getattr(agent.provider, "retry_output_ceiling", None) or OUTPUT_BUDGET_CEILING
        grown = grow_output_budget(state.output_budget, available=available, ceiling=ceiling)
        explicit_cap = bool(getattr(agent.provider, '_explicit_output_budget', False))
        grown = self._thinking_growth(cause, grown, available, explicit_cap)
        if explicit_cap:
            grown = min(grown, agent.provider._max_output_tokens)
        if grown <= state.output_budget:
            grown = 0
        yield from _close_pending_tools(state, '输出被截断，此步骤未执行。', 'output_truncated')
        repeated_thinking_loop = (
            cause == 'thinking_exhausted'
            and self.truncated >= 2
            and not had_pending_tools
            and resp.text_units == 0
        )
        slow_zero_progress = (
            self.truncated >= 2
            and self.truncation_elapsed >= self.slow_retry_seconds * 2
            and not had_pending_tools
            and resp.text_units == 0
        )
        slow_thinking_exhausted = (
            cause == 'thinking_exhausted'
            and attempt_elapsed >= self.slow_retry_seconds
            and (
                self.truncated >= 2
                or (not had_pending_tools and resp.text_units == 0 and attempt_elapsed >= self.slow_retry_seconds * 2)
            )
        )
        # 当默认预算已达到或高于自动放大天花板（例如推理模型默认 65,536）导致
        # grown == 0 时，若首轮并未在长思考中耗尽过久，允许 1 次同预算策略纠偏重试
        # （要求精简思考、先写骨架再用 edit 分段补全），避免零重试直接报错。
        same_budget_retry = (
            not grown
            and self.truncated == 1
            and state.output_budget > 0
            and (agent.context_manager.context_window <= 0 or available >= state.output_budget)
            and not (cause == 'thinking_exhausted' and attempt_elapsed >= self.slow_retry_seconds)
        )
        if (
            self.truncated > TRUNCATION_MAX_RETRIES
            or self.compact_retry
            or (self.redirected and cause == 'thinking_exhausted' and not had_pending_tools and not resp.text_units)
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
                attempts=max(0, self.truncated - 1) + int(self.redirected),
                elapsed_seconds=self.truncation_elapsed,
            ) from exc
        retry_budget = grown if grown else state.output_budget
        if compact_step:
            self.compact_retry = True
            retry_budget = compact_budget
            if supports_thinking_budget(agent.provider):
                request.max_thinking_tokens = min(request.max_thinking_tokens or 4_096, 4_096)
        state.total_retries += 1
        yield Event(reset_text=True)
        state.active_response = _Response()
        notice = self._truncation_notice(cause, truncated_tools, compact_step, retry_budget)
        yield Event(notice=notice, notice_kind="retry")
        if grown and not compact_step and cause != 'thinking_exhausted' and not explicit_cap:
            prev_floor = int(getattr(agent, '_turn_output_floor', 0) or 0)
            agent._turn_output_floor = max(prev_floor, grown)
        state.output_budget = retry_budget
        request.max_output_tokens = retry_budget
        request.reminder = retry_reminder

    def _thinking_growth(self, cause: str, grown: int, available: int, explicit_cap: bool) -> int:
        agent, state = self.agent, self.state
        # 运行时自发现：任何未收录的新模型只要实测吐出思考 token 且撞上 thinking_exhausted，
        # 在未手动钉死 max_output_tokens 且窗口足够时，直接跃迁到安全思考基线（65,536）
        # 只在本轮保留提高后的预算，避免影响复用同一模型的并行会话。
        if (not explicit_cap and cause == 'thinking_exhausted' and self.truncated == 1
                and state.output_budget < DISCOVERED_THINKING_OUTPUT_BUDGET
                and agent.context_manager.context_window >= 128_000):
            discovered = min(DISCOVERED_THINKING_OUTPUT_BUDGET, max(0, available))
            if discovered > max(grown, state.output_budget):
                grown = discovered
                agent._turn_output_floor = max(getattr(agent, '_turn_output_floor', 0), discovered)
        return grown

    def _truncation_notice(
        self, cause: str, truncated_tools: tuple[str, ...], compact_step: bool, retry_budget: int,
    ) -> str:
        state = self.state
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
                f"已要求精简思考并改为分步交付，{budget_action} 后重试（第 {self.truncated}/{TRUNCATION_MAX_RETRIES} 次）…"
            )
        elif cause == 'tool_args_truncated':
            tool_label = "、".join(truncated_tools) if truncated_tools else "工具"
            notice = (
                f"工具调用（{tool_label}）达到单轮上限（{state.output_budget:,} tokens）被截断且未落盘，"
                f"已改为先写骨架再分段补全，并{budget_action} 后重试（第 {self.truncated}/{TRUNCATION_MAX_RETRIES} 次）…"
            )
        else:
            notice = (
                f"输出达到单轮上限（{state.output_budget:,} tokens），"
                f"已改为精简分步并{budget_action} 后重试（第 {self.truncated}/{TRUNCATION_MAX_RETRIES} 次）…"
            )
        return notice

    async def _network(
        self, exc: RateLimitError | NetworkError, attempt_started: float, emitted: bool,
    ) -> AsyncGenerator[Event, None]:
        agent, state, request = self.agent, self.state, self.request
        assert state.active_response is not None
        self.consecutive_retries += 1
        attempt_seconds = time.monotonic() - attempt_started
        self.failed_seconds += attempt_seconds
        self.rate_limits += int(isinstance(exc, RateLimitError))
        response = state.active_response
        started = emitted or bool(response.text or response.calls or response.thinking_units
                                  or response.tool_arg_units or response.thinking)
        if self.consecutive_retries > self.max_retries:
            for event in _close_pending_tools(state, '连接中断，此步骤未执行。'):
                yield event
            raise _retries_exhausted(exc, self.max_retries) from exc
        retry_base = pkg_symbol('STREAM_RETRY_BASE_DELAY', STREAM_RETRY_BASE_DELAY)
        retry_max_delay = pkg_symbol('STREAM_RETRY_MAX_DELAY', STREAM_RETRY_MAX_DELAY)
        retry_after_cap = pkg_symbol('STREAM_RETRY_AFTER_MAX_DELAY', STREAM_RETRY_AFTER_MAX_DELAY)
        retry_jitter = pkg_symbol('STREAM_RETRY_JITTER', STREAM_RETRY_JITTER)
        server_delay = exc.retry_after if isinstance(exc, (RateLimitError, UpstreamError)) else None
        if server_delay is not None:
            if server_delay > retry_after_cap:
                for event in _close_pending_tools(state, '连接中断，此步骤未执行。'):
                    yield event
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
                self.consecutive_retries,
                base_delay=effective_base,
                max_delay=retry_max_delay,
                jitter=retry_jitter,
            )
            delay = _remaining_backoff(delay, attempt_seconds, exc, started)
        self.partial_replays += int(started)
        if request.audit is not None:
            retry_extra: dict[str, object] = {}
            err_meta = error_metadata(exc)
            for key in ('error_type', 'error_code', 'is_timeout', 'http_status'):
                if key in err_meta:
                    retry_extra[key] = err_meta[key]
            request.audit('retry_scheduled', attempt=self.consecutive_retries,
                          attempt_ms=round(attempt_seconds * 1000, 3),
                          attempt_seconds=round(attempt_seconds, 3),
                          failed_ms=round(self.failed_seconds * 1000, 3),
                          backoff_ms=round(delay * 1000, 3),
                          upstream=isinstance(exc, UpstreamError),
                          rate_limits=self.rate_limits, partial_replays=self.partial_replays,
                          **retry_extra)
        if not _budget_allows(agent.budget, delay):
            remaining_budget = (
                agent.budget.deadline - asyncio.get_running_loop().time()
                if agent.budget is not None
                else 0.0
            )
            # Explicit server Retry-After (or >1s remaining) retires immediately;
            # short computed backoffs (<=1s left) emit RetryStatus so the active
            # turn deadline interrupts the sleep with stop_reason='turn_deadline'.
            if server_delay is not None or remaining_budget > 1.0 or remaining_budget <= 0.0:
                for event in _close_pending_tools(state, '连接中断，此步骤未执行。'):
                    yield event
                raise _retry_budget_exhausted(exc, delay) from exc
        if emitted:
            for event in _close_pending_tools(state, '连接中断，正在重试。'):
                yield event
            yield Event(reset_text=True)
        state.active_response = _Response()
        retry = RetryStatus(
            _retry_reason(exc),
            self.consecutive_retries,
            self.max_retries,
            time.monotonic() + delay,
            phase="scheduled",
        )
        wait_label = f"{max(1, round(delay))} 秒后" if delay >= 0.5 else "即将"
        yield Event(
            notice=f"{retry.reason}，{wait_label}自动重试（第 {self.consecutive_retries}/{self.max_retries} 次）…",
            notice_kind="retry",
            retry=retry,
        )
        if self.final_round:
            await asyncio.sleep(delay)
        elif await agent._retry_interrupted(delay):
            self.interrupted = True
            agent._steering_cut_stream = True
            yield Event(retry=replace(retry, retry_at=None, phase="interrupted"))
            return
        yield Event(retry=replace(retry, retry_at=None, phase="started"))
        state.total_retries += 1
