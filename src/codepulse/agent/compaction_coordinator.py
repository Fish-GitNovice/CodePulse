"""Explicit composition collaborator for auto and emergency context compaction.

Extracted from :mod:`codepulse.agent.runner_phases` to consolidate Layer-1
incremental pruning, Layer-2 auto compaction, emergency compaction fallbacks,
and unified compaction trace recording.
"""
from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from dataclasses import replace
import time
from typing import TYPE_CHECKING, Any

from ..compact import ContextCompactionError
from ..compact.layer1 import deduplicate_results
from ..compact.manager import CompactEvent, _is_transient_compaction_error, auto_compact_enabled
from ..compact.token import estimate_request, request_overhead, usage_categories
from ..conversation import Conversation
from ..hook import Event as HookEvent
from ..llm import Message, Request
from ..llm.errors import PromptTooLongError
from ..llm.serialization import sanitize_request_messages
from ..secret_guard import redact
from .runner_helpers import DEFAULT_ESTIMATE_REQUEST, _TurnRunState, pkg_symbol
from .types import Event

if TYPE_CHECKING:  # pragma: no cover
    from .runner_phases import _AgentPhasesMixin


class CompactionCoordinator:
    """Coordinates auto-compaction, pressure pruning, and emergency recovery for an Agent."""

    def __init__(self, agent: _AgentPhasesMixin) -> None:
        self.agent = agent

    def _write_trace(
        self,
        *,
        reason: str,
        before_tokens: int,
        after_tokens: int,
        started: float,
        ok: bool,
        error_type: str = '',
        error: str = '',
    ) -> None:
        trace = self.agent._trace
        if trace is None:
            return
        fields: dict[str, Any] = {
            'reason': reason,
            'before_tokens': before_tokens,
            'after_tokens': after_tokens,
            'duration_ms': round((time.perf_counter() - started) * 1000, 3),
            'ok': bool(ok),
            'status': 'completed' if ok else 'failed',
        }
        if error_type:
            fields['error_type'] = error_type
        if not ok and error:
            fields['error_message_redacted'] = redact(' '.join(error.split())[:512])[0]
        trace.write('compaction', **fields)

    def _reset_caches_after_compaction(self, conv: Conversation) -> None:
        agent = self.agent
        agent._project_rules.reset_exposure()
        agent._clear_read_cache(conv)
        if agent.file_history is not None:
            agent.file_history.mark_compacted()

    async def _try_incremental_pruning(
        self,
        state: _TurnRunState,
        messages: list[Message],
        budget_request: Request,
        full_input: int,
        input_limit: int,
        *,
        budget_overhead: int,
        project_messages: Callable[[list[Message]], list[Message]] | None,
    ) -> Event | None:
        agent = self.agent
        manager = agent.context_manager
        if not any(m.tool_results or m.tool_uses for m in messages):
            return None
        pruned_messages, extra_spilled = await manager.aprepare_messages_under_pressure(state.conv)
        projected_pruned = (
            project_messages(pruned_messages)
            if project_messages is not None
            else pkg_symbol('deduplicate_results', deduplicate_results)(
                sanitize_request_messages(agent._project_steering_input(pruned_messages)),
                runtime=manager.runtime,
            )
        )
        pruned_req = replace(budget_request, messages=projected_pruned)
        est_fn = pkg_symbol('estimate_request', estimate_request)
        pruned_input = (
            est_fn(pruned_req, state.conv, overhead_tokens=budget_overhead)
            if (est_fn is DEFAULT_ESTIMATE_REQUEST and budget_overhead > 0)
            else est_fn(pruned_req, state.conv, tokenizer=manager._tokenizer())
            if est_fn is DEFAULT_ESTIMATE_REQUEST
            else est_fn(pruned_req, state.conv)
        )
        if pruned_input >= input_limit or pruned_input >= full_input:
            return None
        state.compact_messages = pruned_messages
        state.reuse_budget = False
        if agent._trace is not None:
            agent._trace.write(
                'spill',
                count=extra_spilled,
                pre_compact_pruned=True,
                before_tokens=full_input,
                after_tokens=pruned_input,
            )
        return Event(
            notice=f"接近上下文上限，已先执行本地增量剪枝（约 {full_input:,} → {pruned_input:,} tokens），避免触发全量摘要。",
            notice_kind="spill",
        )

    def _should_skip_auto_compact(
        self,
        state: _TurnRunState,
        manager: Any,
        budget_request: Request,
        full_input: int,
        input_limit: int,
    ) -> bool:
        enabled = (
            manager.is_auto_compact_enabled()
            if hasattr(manager, "is_auto_compact_enabled")
            else auto_compact_enabled()
        )
        if state.auto_compaction_failed or not enabled:
            return True
        if state.auto_compaction_min_messages > 0 and len(state.conv.history) < state.auto_compaction_min_messages:
            return True
        if state.auto_compactions_this_turn >= 10 or state.auto_compaction_stalled_count >= 2:
            return True
        if (
            state.auto_compactions_this_turn >= 1
            and (self.agent._trace_iteration - state.last_auto_compact_iteration) < 4
            and full_input < input_limit
        ):
            return True
        now_mono = time.monotonic()
        if state.auto_compaction_retry_at > 0.0:
            if now_mono < state.auto_compaction_retry_at:
                return True
            state.auto_compaction_transient_failures = 0
            state.auto_compaction_retry_at = 0.0
        elif state.auto_compaction_transient_failures >= 2:
            return True
        return not manager.should_auto_compact(state.conv, budget_request.messages, full_input, input_limit)

    async def maybe_auto_compact(
        self,
        state: _TurnRunState,
        messages: list[Message],
        budget_request: Request,
        tool_defs: list[dict[str, Any]],
        full_input: int,
        input_limit: int,
        *,
        budget_overhead: int = 0,
        project_messages: Callable[[list[Message]], list[Message]] | None = None,
    ) -> AsyncGenerator[Event, None]:
        """Run proactive or threshold-based auto-compaction; store compacted messages on state."""
        agent = self.agent
        manager = agent.context_manager
        assert manager is not None
        state.compact_messages = messages
        state.reuse_budget = True
        if self._should_skip_auto_compact(state, manager, budget_request, full_input, input_limit):
            return
        pruned_event = await self._try_incremental_pruning(
            state, messages, budget_request, full_input, input_limit,
            budget_overhead=budget_overhead, project_messages=project_messages,
        )
        if pruned_event is not None:
            yield pruned_event
            return

        state.reuse_budget = False
        before = full_input
        compact_started = time.perf_counter()
        yield Event(compact=CompactEvent("auto", "before", before))
        await agent._dispatch_hook(HookEvent.PRE_COMPACT, trigger="auto")
        after = before
        compact_ok = False
        compact_error = ''
        compact_error_type = ''
        try:
            if await manager.acompact(state.conv, tool_defs, reason="auto", messages=messages, request=budget_request):
                compact_ok = True
                state.auto_compaction_transient_failures = 0
                state.auto_compaction_retry_at = 0.0
                state.auto_compaction_min_messages = 0
                state.auto_compactions_this_turn += 1
                state.last_auto_compact_iteration = agent._trace_iteration
                if manager.context_window > 0 and manager.context_window <= 32_000:
                    manager.runtime.archive_reread_chars = min(
                        int(getattr(manager.runtime, "archive_reread_chars", 8_000) or 8_000),
                        max(1_600, manager.context_window // 5),
                    )
                state.compact_messages, _ = await manager.aprepare_messages(state.conv)
                self._reset_caches_after_compaction(state.conv)
                after = estimate_request(
                    replace(budget_request, messages=state.compact_messages),
                    state.conv,
                    tokenizer=manager._tokenizer(),
                )
                if before > 0 and after <= int(before * 0.90):
                    state.auto_compaction_stalled_count = 0
                else:
                    state.auto_compaction_stalled_count += 1
                yield Event(compact=CompactEvent("auto", "after", before, after))
            else:
                compact_error = manager.last_error or "未产生更小的上下文，已保留原对话"
                if "没有可压缩的更早历史" in (manager.last_error or ""):
                    state.auto_compaction_min_messages = len(state.conv.history) + 6
                    state.last_auto_compact_iteration = agent._trace_iteration
                else:
                    state.auto_compaction_failed = True
                    state.skip_emergency_compaction = True
                state.auto_compaction_transient = False
                yield Event(compact=CompactEvent("auto", "failed", before, error=compact_error))
        except ContextCompactionError as exc:
            compact_error_type = type(exc).__name__
            compact_error = str(exc)
            if _is_transient_compaction_error(exc):
                state.auto_compaction_transient_failures += 1
                if state.auto_compaction_transient_failures >= 2:
                    state.auto_compaction_retry_at = time.monotonic() + 60.0
            else:
                state.auto_compaction_failed = True
            state.skip_emergency_compaction = True
            state.auto_compaction_transient = not manager.runtime.auto_compact.tripped()
            suffix = ("；连续失败三次，已暂停自动压缩，可用 /compact 手动重试"
                      if manager.runtime.auto_compact.tripped() else "；保留原上下文继续请求")
            yield Event(compact=CompactEvent("auto", "failed", before, error=str(exc) + suffix))
        finally:
            await agent._dispatch_hook(HookEvent.POST_COMPACT, trigger="auto", before_tokens=before, after_tokens=after)
            self._write_trace(
                reason='auto',
                before_tokens=before,
                after_tokens=after,
                started=compact_started,
                ok=compact_ok,
                error_type=compact_error_type,
                error=compact_error,
            )

    async def prepare_emergency_compaction(
        self,
        conv: Conversation,
        request: Request,
        tool_defs: list[dict[str, Any]],
        active_block: str,
        output_budget: int,
        safety: int,
        exc: PromptTooLongError,
        auto_compaction_failed: bool,
    ) -> AsyncGenerator[Event, None]:
        agent = self.agent
        if agent.context_manager is None:
            raise exc
        if auto_compaction_failed:
            raise ContextCompactionError(
                "本轮自动压缩未成功，模型仍拒绝上下文长度；原对话已保留，"
                "未再次等待摘要，请稍后用 /compact 重试或切换更大窗口的模型") from None
        yield Event(reset_text=True)
        tokenizer = agent.context_manager._tokenizer()
        before = estimate_request(request, conv, tokenizer=tokenizer)
        compact_started = time.perf_counter()
        yield Event(compact=CompactEvent("emergency", "before", before))
        await agent._dispatch_hook(HookEvent.PRE_COMPACT, trigger="emergency")
        compacted = False
        compact_error = ""
        compact_error_type = ""
        try:
            request.messages, _, compacted = await agent.context_manager.aprepare(conv, tool_defs, force=True, request=request)
            if not compacted:
                compact_error = str(agent.context_manager.last_error or "")
        except Exception as compact_exc:
            compact_error_type = type(compact_exc).__name__
            compact_error = str(compact_exc)
            raise
        finally:
            after_tokens = estimate_request(request, conv, tokenizer=tokenizer) if compacted else before
            await agent._dispatch_hook(
                HookEvent.POST_COMPACT, trigger="emergency",
                before_tokens=before, after_tokens=after_tokens,
            )
            self._write_trace(
                reason='emergency',
                before_tokens=before,
                after_tokens=after_tokens if compacted else before,
                started=compact_started,
                ok=bool(compacted),
                error_type=compact_error_type,
                error=compact_error,
            )
        if not compacted:
            yield Event(compact=CompactEvent("emergency", "failed", before, error=agent.context_manager.last_error))
            raise ContextCompactionError(
                f"本轮无法通过压缩腾出空间：{agent.context_manager.last_error or str(exc)}"
                "；原对话已保留，可开始新会话、减少附件或换更大窗口的模型"
            ) from exc
        self._reset_caches_after_compaction(conv)
        request.messages = agent._project_steering_input(request.messages)
        request.messages = pkg_symbol('deduplicate_results', deduplicate_results)(
            sanitize_request_messages(request.messages), runtime=getattr(agent.context_manager, 'runtime', None))
        overhead = request_overhead(request, tokenizer=tokenizer)
        est_fn = pkg_symbol('estimate_request', estimate_request)
        full_input = (est_fn(request, conv, overhead_tokens=overhead)
                      if est_fn is DEFAULT_ESTIMATE_REQUEST else est_fn(request, conv))
        agent._current_messages_tokens = max(0, full_input - overhead)
        yield Event(compact=CompactEvent("emergency", "after", before, full_input))
        if full_input + output_budget + safety >= agent.context_manager.context_window:
            remaining = agent.context_manager.context_window - full_input - safety - 1
            min_usable = min(output_budget, 2048) if output_budget > 0 else 2048
            if remaining >= min_usable and remaining < output_budget:
                request.max_output_tokens = remaining
                output_budget = remaining
                yield Event(
                    notice=f"压缩后上下文仍接近窗口上限，已将本轮输出上限临时调整为 {remaining:,} tokens 以继续重试。",
                    notice_kind="context",
                )
            else:
                raise ContextCompactionError("压缩后仍超过上下文安全预算，未继续重试；请开始新会话或选择更大窗口的模型")
        request.usage_by_category = usage_categories(
            request, conv, skill_text=active_block, estimated_total=full_input, tokenizer=tokenizer)
        yield Event(
            usage_by_category=request.usage_by_category,
            context_used=sum(request.usage_by_category.values()),
            context_size=agent.context_manager.context_window,
        )

    async def emergency_compact_for_request(
        self,
        conv: Conversation,
        messages: list[Message],
        request: Request,
        tool_defs: list[dict[str, Any]],
        *,
        before_em: int,
        tokenizer: Any,
        assemble_request: Callable[[list[Message]], Request],
    ) -> AsyncGenerator[tuple[Event, list[Message], Request, int], None]:
        """Run emergency Layer-2 compaction fallback before overflowing the context window."""
        agent = self.agent
        assert agent.context_manager is not None
        em_started = time.perf_counter()
        yield Event(compact=CompactEvent("emergency", "before", before_em)), messages, request, before_em
        await agent._dispatch_hook(HookEvent.PRE_COMPACT, trigger="emergency")
        em_ok = False
        em_error = ''
        em_error_type = ''
        after_em = before_em
        full_input = before_em
        try:
            em_ok = await agent.context_manager.acompact(
                conv, tool_defs, reason="emergency", messages=messages, request=request,
            )
            if em_ok:
                messages, _ = await agent.context_manager.aprepare_messages(conv)
                self._reset_caches_after_compaction(conv)
                request = assemble_request(messages)
                overhead = request_overhead(request, tokenizer=tokenizer)
                est_fn = pkg_symbol('estimate_request', estimate_request)
                full_input = (est_fn(request, conv, overhead_tokens=overhead)
                              if est_fn is DEFAULT_ESTIMATE_REQUEST else est_fn(request, conv))
                agent._current_messages_tokens = max(0, full_input - overhead)
                after_em = full_input
            else:
                em_error = agent.context_manager.last_error or "紧急压缩未腾出足够空间"
        except ContextCompactionError as exc:
            em_ok = False
            em_error_type = type(exc).__name__
            em_error = str(exc)
        finally:
            await agent._dispatch_hook(
                HookEvent.POST_COMPACT, trigger="emergency",
                before_tokens=before_em, after_tokens=after_em,
            )
            self._write_trace(
                reason='emergency',
                before_tokens=before_em,
                after_tokens=after_em,
                started=em_started,
                ok=bool(em_ok),
                error_type=em_error_type,
                error=em_error,
            )
        if em_ok:
            yield Event(compact=CompactEvent("emergency", "after", before_em, after_em)), messages, request, full_input
        else:
            yield Event(compact=CompactEvent(
                "emergency", "failed", before_em,
                error=agent.context_manager.last_error or "紧急压缩未腾出足够空间",
            )), messages, request, full_input


__all__ = ['CompactionCoordinator']
