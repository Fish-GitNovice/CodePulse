"""Explicit composition collaborator for no-tool response verification and turn epilogue.

Extracted from :mod:`codepulse.agent.runner` and :mod:`codepulse.agent.runner_phases`
so response cleanup, premature-stop / UI / spec / truthfulness gates, reply review,
error recording, delivery assessment, and journal commit stay modular and below
complexity limits.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import replace
import json
import logging
import os
import re
import time
from typing import TYPE_CHECKING, Any

from ..conversation import Conversation
from ..hook import Event as HookEvent
from ..llm import Message, Request, ToolCallComplete, ToolResultBlock, request_context
from ..llm.output import OutputContract
from ..secret_guard import redact
from ..tool import Result
from .continuation_guard import (
    MAX_PREMATURE_STOP_RECOVERIES,
    continuation_nudge_reminder,
    detect_premature_stop,
    is_continuation_request,
    is_status_check_request,
    pending_file_verification,
)
from .pending_question import pending_choice, supports_text_confirmation
from .reply_calibration import calibrate_reply
from .reply_review import ReviewResult, review_reply
from .runner_helpers import _TurnRunState
from .spec_check import checklist_reminder
from .tool_loading import DISCOVERY_NAME
from .types import EMPTY_REPLY_NOTICE, ERROR_NOTICE, Event, PlanMode, _Response

if TYPE_CHECKING:  # pragma: no cover
    from .runner import Agent


def _review_history(request: Request) -> list[Message]:
    # Internal repair prompts are not new user instructions.
    return [m for m in request.messages if m.turn_status != 'repair_retry']


class TurnFinalizer:
    """Coordinates text-only response checks, reply review/calibration, and turn epilogue."""

    def __init__(self, agent: Any) -> None:
        self.agent: Agent = agent

    async def run_reply_calibration(
        self,
        request: Request,
        active_response: _Response,
        iteration: int,
        *,
        skip_max_items: bool = False,
    ) -> AsyncGenerator[Event, None]:
        """Single-shot bounded calibration when an answer violates objective UX/length/constraint rules."""
        agent = self.agent
        assert agent.reply_review_provider is not None
        assert agent._trace is not None
        if active_response.end is None or active_response.end.stop_reason not in {'stop', 'end_turn', 'stop_sequence'}:
            return
        if os.getenv("CODEPULSE_REPLY_CALIBRATION", "1") == "0":
            return
        cal = await calibrate_reply(
            agent.reply_review_provider,
            _review_history(request),
            active_response.text,
            trace=agent._trace,
            iteration=iteration,
            skip_max_items=skip_max_items,
        )
        agent.reply_calibration_status = cal.status
        agent.reply_calibration_elapsed_ms = cal.elapsed_ms
        if cal.end is not None:
            yield Event(
                input_tokens=cal.end.input_tokens, output_tokens=cal.end.output_tokens,
                cache_read=cal.end.cache_read, cache_write=cal.end.cache_write or cal.end.cache_creation,
                input_includes_cache=cal.end.input_includes_cache,
                usage_purpose='reply_calibration', elapsed_ms=cal.elapsed_ms,
            )
        if cal.status == 'calibrated' and cal.text != active_response.text:
            active_response.text = cal.text
            if active_response.end is not None:
                active_response.end = replace(active_response.end, response_items=[])
            if active_response.visible_chars > 0:
                active_response.visible_chars = 0
                yield Event(reset_text=True)

    async def run_reply_review(
        self,
        request: Request,
        active_response: _Response,
        iteration: int,
    ) -> AsyncGenerator[Event, None]:
        agent = self.agent
        assert agent.reply_review_provider is not None
        assert agent._trace is not None
        if active_response.end is None or active_response.end.stop_reason not in {'stop', 'end_turn', 'stop_sequence'}:
            review = ReviewResult(active_response.text, 'skipped')
        else:
            review = await review_reply(
                agent.reply_review_provider, _review_history(request), active_response.text,
                trace=agent._trace, iteration=iteration, screen=True, visible_chars=active_response.visible_chars,
                internal=request_context(request),
            )
        agent.reply_review_status = (
            'calibrated'
            if review.status == 'not_needed' and getattr(agent, 'reply_calibration_status', '') == 'calibrated'
            else review.status
        )
        agent.reply_review_elapsed_ms = getattr(agent, 'reply_calibration_elapsed_ms', 0.0) + review.elapsed_ms
        visible = active_response.text[:active_response.visible_chars]
        revised = review.text
        if len(revised) < len(visible) and visible.rstrip() == revised:
            revised = visible
        if not revised.startswith(visible):
            agent.reply_review_status = 'invalid'
        elif revised != active_response.text:
            compact = revised.replace(' ', '')
            constraints = await asyncio.to_thread(agent._spec_constraints)
            if any(item.kind == 'require' and item.literal.replace(' ', '') not in compact
                   for item in constraints):
                agent.reply_review_status = 'accepted'
            else:
                active_response.text = revised
                if active_response.end is not None:
                    active_response.end = replace(active_response.end, response_items=[])
        if review.end is not None:
            yield Event(
                input_tokens=review.end.input_tokens, output_tokens=review.end.output_tokens,
                cache_read=review.end.cache_read, cache_write=review.end.cache_write or review.end.cache_creation,
                input_includes_cache=review.end.input_includes_cache,
                usage_purpose='reply_review', elapsed_ms=review.elapsed_ms,
            )
        if agent.reply_review_status in {'unavailable', 'invalid'}:
            agent._trace.write('reply_review_notice', iteration=iteration, status=agent.reply_review_status)
            yield Event(notice='回复校对未完成，已保留原文。', notice_kind='reply_review')
        chunk = active_response.text[active_response.visible_chars:]
        active_response.visible_chars = len(active_response.text)
        yield Event(text=chunk)

    def _clean_response_markup(
        self,
        state: _TurnRunState,
        iteration: int,
        *,
        reviewed: bool,
    ) -> list[Event]:
        agent = self.agent
        assert state.active_response is not None and state.request is not None
        active_response, request, conv = state.active_response, state.request, state.conv
        if state.turn_contract is not None or not active_response.text:
            return []
        from .reply_review import collapse_stitched_duplicate_draft, strip_leaked_system_reminders, verbatim_reply
        from .runner_stream import strip_leaked_tool_markup

        user_texts = [m.content for m in conv.history if m.role == 'user' and not m.tool_results and m.content]
        original_text = active_response.text
        cleaned_text = strip_leaked_system_reminders(
            original_text, user_texts=user_texts, messages=request.messages, internal=request_context(request),
        )
        if cleaned_text != original_text and agent._trace is not None:
            agent._trace.write('leaked_system_reminder_stripped', iteration=iteration, removed_chars=len(original_text) - len(cleaned_text))
        dsml_stripped = strip_leaked_tool_markup(cleaned_text, user_text=agent._last_user_text(conv))
        if dsml_stripped != cleaned_text:
            if agent._trace is not None:
                agent._trace.write('leaked_tool_markup_stripped', iteration=iteration, removed_chars=len(cleaned_text) - len(dsml_stripped))
            cleaned_text = dsml_stripped
        if reviewed and cleaned_text and not verbatim_reply(_review_history(request)):
            collapsed = collapse_stitched_duplicate_draft(cleaned_text)
            if collapsed is not None:
                cleaned_text = collapsed
        if cleaned_text == original_text:
            return []
        active_response.text = cleaned_text
        if active_response.end is not None:
            active_response.end = replace(active_response.end, response_items=[])
        streamed_prefix = original_text[:active_response.visible_chars]
        emitted: list[Event] = []
        if active_response.visible_chars > 0 and not cleaned_text.startswith(streamed_prefix):
            active_response.visible_chars = 0
            emitted.append(Event(reset_text=True))
            if not reviewed and cleaned_text:
                active_response.visible_chars = len(cleaned_text)
                emitted.append(Event(text=cleaned_text))
                emitted.append(Event(text_done=True))
        return emitted

    def _trigger_retry_events(
        self,
        state: _TurnRunState,
        notice_text: str,
        *,
        continuation: bool = False,
    ) -> list[Event]:
        assert state.active_response is not None and state.request is not None
        state.response_saved = True
        state.continue_loop = True
        # Only project the draft into the next request, never the public transcript.
        state.repair_draft = None if continuation else state.active_response.text
        return self.agent._reset_for_repair_retry(
            state.conv, state.active_response, state.request, notice_text,
        )

    def _detect_premature_stop_for_turn(
        self,
        state: _TurnRunState,
        report: dict[str, Any],
        goal: str,
        *,
        skip_repair: bool,
        is_minimal_profile: bool,
    ) -> Any:
        agent = self.agent
        assert state.active_response is not None and state.request is not None
        if is_minimal_profile or state.turn_contract is not None or state.mode is not PlanMode.NORMAL or skip_repair:
            return None
        request = state.request
        edit_available = any(tool['name'] == 'edit' for tool in request.tools)
        domain_tools = tuple(
            str(tool['name']) for tool in request.tools
            if tool['name'] != DISCOVERY_NAME
            and not str(tool['name']).startswith('mcp__')
            and not agent.registry.is_builtin_tool(str(tool['name']))
        )
        domain_tools_called = bool(domain_tools) and any(
            op.get('tool') in domain_tools for op in (report.get('operations') or ())
        )
        return detect_premature_stop(
            state.active_response.text,
            had_tools=state.progress.completed > 0,
            user_continued=is_continuation_request(goal),
            goal=goal,
            has_unfinished_plan=bool(
                agent.plan is not None and any(step.status != 'completed' for step in agent.plan.steps)
            ),
            is_blocked=report['status'] == 'needs_attention',
            has_missing_target=bool(agent._repair_guard.missing),
            inspected_only=(
                not agent._workspace_mutated and not report['failed_operations'] and not report['delivery']
                and edit_available and state.progress.read_succeeded
            ),
            single_edit=agent._workspace_mutated and len(report['delivery'].get('artifacts', ())) == 1,
            allow_implicit_review=(
                edit_available and not report['failed_operations'] and not report['checks']
                and not agent._input_failures and not agent.steering.pending
            ),
            pending_file_check=(
                any(tool['name'] == 'verify_task' for tool in request.tools)
                and pending_file_verification(goal, report)
            ),
            available_domain_tools=domain_tools,
            domain_tools_called=domain_tools_called,
        )

    def _handle_false_completion_claim(
        self,
        state: _TurnRunState,
        report: dict[str, Any],
        iteration: int,
        final_round: bool,
        *,
        reviewed: bool,
        skip_repair: bool,
        is_minimal_profile: bool,
    ) -> tuple[list[Event], bool]:
        from ..verification import detect_false_completion_claim

        agent = self.agent
        assert state.active_response is not None
        active_response = state.active_response
        false_claim = (
            None
            if (state.turn_contract is not None or skip_repair or state.mode is not PlanMode.NORMAL)
            else detect_false_completion_claim(active_response.text, report)
        )
        if false_claim is None:
            return [], False
        claimed_phrase, failed_tools = false_claim
        failed_list = '、'.join(failed_tools[:4])
        if (not is_minimal_profile and not final_round and iteration < agent.max_iterations
                and not state.truthfulness_repair_used):
            state.truthfulness_repair_used = True
            if agent._trace is not None:
                agent._trace.write('truthfulness_repair_triggered', iteration=iteration, claimed=claimed_phrase, failed_tools=failed_tools)
            agent._truthfulness_note = (
                f'【真实性核对拦截】你的草稿开头出现了“{claimed_phrase}”这类全局完成表述，'
                f'但本轮仍有未解决的失败操作：{failed_list}。'
                '请立即重写最终汇报：开头必须明确说明任务为“部分完成 / 未全部完成”，'
                '如实区分成功项与失败项及具体失败原因，严禁以“全部完成/均已完成”作为开头或总述。'
            )
            return self._trigger_retry_events(state, '正在核对失败步骤并修正完成状态汇报。'), True
        emitted: list[Event] = []
        banner = f'注意：以下操作未成功（{failed_list}），当前为部分完成而非全部完成。\n\n'
        if not active_response.text.startswith('注意：以下操作未成功'):
            corrected = active_response.text.replace(claimed_phrase, '部分完成', 1)
            active_response.text = banner + corrected
            if active_response.end is not None:
                active_response.end = replace(active_response.end, response_items=[])
            if active_response.visible_chars > 0:
                active_response.visible_chars = 0
                emitted.append(Event(reset_text=True))
                active_response.visible_chars = len(active_response.text)
                emitted.append(Event(text=active_response.text))
                if not reviewed:
                    emitted.append(Event(text_done=True))
        return emitted, False

    async def _commit_final_answer(
        self,
        state: _TurnRunState,
        iteration: int,
        final_round: bool,
        *,
        premature: Any,
        goal: str,
        can_ask: bool,
        reviewed: bool,
    ) -> AsyncGenerator[Event, None]:
        agent = self.agent
        assert state.active_response is not None and state.request is not None
        active_response, request, conv, completion = (
            state.active_response, state.request, state.conv, state.completion,
        )
        was_empty_reply = not active_response.text.strip()
        if was_empty_reply:
            active_response.text = EMPTY_REPLY_NOTICE
            yield Event(text=active_response.text)
        if reviewed:
            active_response.visible_chars = len(active_response.text)
            yield Event(text_done=True)
        if not final_round and not await asyncio.to_thread(agent.steering.finish_if_empty):
            agent._save(conv, active_response)
            agent._usage(conv, active_response, request)
            state.response_saved = True
            yield Event(commit=True)
            state.continue_loop = True
            return
        if premature is not None:
            agent._unfinished_reason = premature.reason
        agent.completion_report = await asyncio.to_thread(agent._assess_delivery, completion)
        agent.completion_report['goal'] = {'original': agent._task_goal, 'updates': agent._task_updates}
        agent.completion_report['pending_steering'] = 0
        # A fallback text question never grants tool permissions.
        text_channel = not can_ask and supports_text_confirmation(agent, state, request, active_response)
        waited = (pending_choice(active_response.text, user_text=goal)
                  if (can_ask or text_channel) and not was_empty_reply else None)
        from ..verification import completion_notice, should_save_report, task_status
        saved_report = agent.completion_report if should_save_report(agent.completion_report) else None
        agent._save(
            conv,
            active_response,
            turn_status='failed' if was_empty_reply else ('needs_input' if waited else 'answered'),
            turn_error='empty_reply' if was_empty_reply else '',
            completion_report=saved_report,
        )
        agent._usage(conv, active_response, request)
        state.response_saved = True
        persist_err = getattr(conv, 'persistence_error', None)
        if persist_err is not None:
            state.outcome = 'failed'
            state.termination_reason = 'persistence_failed'
            await agent._dispatch_hook(HookEvent.STOP, iter=iteration, outcome=state.outcome)
            yield Event(
                notice=f'会话持久化失败（{type(persist_err).__name__}: {persist_err}），本轮结果未能完整落盘。',
                notice_kind='persistence',
            )
            yield Event(err=persist_err, done=True, outcome='failed', stop_reason='persistence_failed')
            state.finished = True
            return
        if was_empty_reply:
            state.outcome = 'failed'
            state.termination_reason = 'empty_reply'
            await agent._dispatch_hook(HookEvent.STOP, iter=iteration, outcome=state.outcome)
            yield Event(done=True, outcome='failed', stop_reason='empty_reply')
            state.finished = True
            return
        if agent.on_loop_complete is not None and active_response.end and active_response.end.stop_reason in {"stop", "end_turn"}:
            try:
                agent.on_loop_complete(conv)
            except Exception:
                logging.getLogger(__name__).debug("loop complete callback failed", exc_info=True)
        if waited is not None:
            state.outcome = 'needs_input'
            state.termination_reason = 'needs_input'
            agent.pending_clarification = waited
            await agent._dispatch_hook(HookEvent.STOP, iter=iteration, outcome=state.outcome)
            yield Event(done=True, outcome=state.outcome, stop_reason='needs_input')
            state.finished = True
            return
        await agent._dispatch_hook(HookEvent.STOP, iter=iteration)
        state.outcome = 'answered'
        resolved_stop_reason = (
            active_response.end.stop_reason
            if active_response.end and active_response.end.stop_reason
            else "end_turn"
        )
        state.termination_reason = resolved_stop_reason
        delivery = completion_notice(agent.completion_report)
        if delivery:
            yield Event(notice=delivery, notice_kind='verification')
        scoped = agent._scope_notice()
        if scoped:
            yield Event(notice=scoped, notice_kind='task_scope')
        yield Event(done=True, outcome=state.outcome, task_status=task_status(agent.completion_report),
                    stop_reason=resolved_stop_reason)
        state.finished = True

    async def _check_ui_and_spec_gates(
        self,
        state: _TurnRunState,
        report: dict[str, Any],
        iteration: int,
        final_round: bool,
        *,
        skip_repair: bool,
        is_minimal_profile: bool,
        is_legacy_profile: bool,
    ) -> tuple[list[Event], bool, list[str], list[str], list[str]]:
        agent = self.agent
        assert state.active_response is not None
        active_response, completion = state.active_response, state.completion
        missing_ui: list[str] = list(completion.ui.assessment()['missing'])
        ui_needs_retest = is_legacy_profile or (completion.ui.tested_revision != completion.ui.revision)
        if (not is_minimal_profile and not skip_repair and ui_needs_retest and completion.ui.can_trigger_recovery()
                and state.turn_contract is None and state.mode is PlanMode.NORMAL and iteration < agent.max_iterations):
            completion.ui.mark_recovery_triggered()
            agent._ui_recovery_note = (
                f'【本次收尾被验收闸门拦截（第 {completion.ui.recovery_attempts} 次，不是陈旧提醒）】\n'
                '刚刚实时核查的缺失项：' + '；'.join(missing_ui) + '\n'
                '请先补齐对应检查（重跑 ui_test / 查看截图 / 调用 verify_task）；'
                '若确因环境限制无法补齐，请明确说明真实阻塞项，不要忽略本次拦截直接宣布全部完成。'
            )
            if agent._trace is not None:
                agent._trace.write('ui_recovery_triggered', iteration=iteration, attempt=completion.ui.recovery_attempts, missing=missing_ui, position=completion.ui.position)
            events = self._trigger_retry_events(state, '正在补充交互成品验收：' + '；'.join(missing_ui) + '。')
            return events, True, missing_ui, [], []

        artifacts = list((report.get('delivery') or {}).get('artifacts') or [])
        violations = (
            []
            if (state.turn_contract is not None or skip_repair)
            else await asyncio.to_thread(agent._spec_audit, active_response.text, artifacts)
        )
        agent.spec_violations = violations
        if (not is_minimal_profile and violations and not skip_repair and not agent._spec_repair_used
                and not final_round and state.turn_contract is None
                and state.mode is PlanMode.NORMAL and iteration < agent.max_iterations):
            agent._spec_repair_used = True
            if agent._trace is not None:
                agent._trace.write('spec_repair_triggered', iteration=iteration, violation_count=len(violations))
            agent._spec_note = (
                checklist_reminder(agent._spec_constraints())
                + '\n已核对出未满足项（本地实测，不是推测）：'
                + json.dumps(violations, ensure_ascii=False)
                + '\n按限制修正成品或正文后重新交付；不要解释核对过程本身。'
            )
            return self._trigger_retry_events(state, '正在按交付前的规格核对补齐。'), True, missing_ui, artifacts, violations
        return [], False, missing_ui, artifacts, violations

    async def handle_no_tool_response(
        self,
        state: _TurnRunState,
        iteration: int,
        final_round: bool,
    ) -> AsyncGenerator[Event, None]:
        """Handle a text-only response: cleanup, repair gates, review, and turn finalization."""
        from ..harness_profile import is_legacy, is_minimal

        agent = self.agent
        assert state.active_response is not None and state.request is not None
        active_response, request, completion = state.active_response, state.request, state.completion
        state.continue_loop = False
        state.finished = False
        reviewed = agent._reply_review_active() and state.turn_contract is None
        for ev in self._clean_response_markup(state, iteration, reviewed=reviewed):
            yield ev

        report = completion.assessment()
        goal = next((update for update in reversed(agent._task_updates)
                     if not is_continuation_request(update) and not is_status_check_request(update)), agent._task_goal)
        refused = active_response.end is not None and active_response.end.stop_reason == 'refusal'
        can_ask = (not refused and not agent.is_subagent and not agent.dont_ask and state.turn_contract is None
                   and agent._tool_allowed('ask_user') and (not agent.tool_filter or agent.tool_filter('ask_user')))
        skip_repair = refused or (can_ask and pending_choice(active_response.text, user_text=goal) is not None)
        is_minimal_profile = is_minimal()
        is_legacy_profile = is_legacy()

        if (not state.quantitative_review_used and not final_round and not skip_repair
                and not agent._task_updates and not agent.steering.pending and state.turn_contract is None
                and state.mode is PlanMode.NORMAL and iteration < agent.max_iterations
                and not state.budget.closing and (state.quantity_checkpoint or agent._decision_guard)):
            from .decision_evidence import review_quantities, source_current
            if agent._decision_guard and not await source_current(agent._decision_source, agent.registry, state.conv):
                agent._decision_guard = ""
                state.decision_report = ""
            note = review_quantities(active_response.text, state.quantity_checkpoint, agent._decision_guard)
            if note:
                state.quantitative_review_used = True
                agent._truthfulness_note = note
                if agent._trace is not None:
                    agent._trace.write('quantitative_review', iteration=iteration)
                for ev in self._trigger_retry_events(state, '正在复核数量与推导依据。'):
                    yield ev
                return

        premature = self._detect_premature_stop_for_turn(
            state, report, goal, skip_repair=skip_repair, is_minimal_profile=is_minimal_profile,
        )
        agent._unfinished_reason = ''
        if (premature is not None and not final_round and iteration < agent.max_iterations
                and agent._continuation_recoveries < MAX_PREMATURE_STOP_RECOVERIES
                and (premature.reason != 'uninvoked_domain_tool' or not agent._continuation_recoveries)
                and (premature.reason not in {'inspect_gap', 'partial_edit'} or (is_legacy_profile and not agent._continuation_recoveries))
                and (premature.reason not in {'unfinished_execution', 'unfinished_read_only', 'requested_verification'}
                     or agent._continuation_at != state.progress.completed)):
            agent._continuation_recoveries += 1
            agent._continuation_at = state.progress.completed
            agent._continuation_note = continuation_nudge_reminder(premature)
            agent._trace.write('premature_stop_recovered', iteration=iteration,
                               reason=premature.reason, attempt=agent._continuation_recoveries)
            for ev in self._trigger_retry_events(state, '正在继续完成剩余步骤。', continuation=True):
                yield ev
            return

        gate_events, retry_for_gate, missing_ui, artifacts, violations = await self._check_ui_and_spec_gates(
            state, report, iteration, final_round,
            skip_repair=skip_repair, is_minimal_profile=is_minimal_profile, is_legacy_profile=is_legacy_profile,
        )
        for ev in gate_events:
            yield ev
        if retry_for_gate:
            return

        if reviewed:
            from ..prompt.projection import is_builtin_system_prompt
            if (not is_minimal_profile and not skip_repair
                    and state.mode is PlanMode.NORMAL
                    and is_builtin_system_prompt(agent.system)):
                async for ev in agent._run_reply_calibration(
                    request, active_response, iteration, skip_max_items=not is_minimal_profile and bool(violations),
                ):
                    yield ev
            async for ev in agent._run_reply_review(request, active_response, iteration):
                yield ev

        claim_events, retry_for_claim = self._handle_false_completion_claim(
            state, report, iteration, final_round,
            reviewed=reviewed, skip_repair=skip_repair, is_minimal_profile=is_minimal_profile,
        )
        for ev in claim_events:
            yield ev
        if retry_for_claim:
            return

        if (missing_ui and state.turn_contract is None
                and completion.ui.recovery_attempts > 0
                and completion.ui.position <= completion.ui._last_recovery_position
                and agent._trace is not None):
            agent._trace.write('ui_recovery_ignored', iteration=iteration, attempts=completion.ui.recovery_attempts, missing=missing_ui)
        if violations:
            remaining = await asyncio.to_thread(agent._spec_audit, active_response.text, artifacts)
            agent.spec_violations = remaining
            if remaining:
                yield Event(notice='规格核对：' + '；'.join(remaining) + '。', notice_kind='verification')

        async for ev in self._commit_final_answer(
            state, iteration, final_round,
            premature=premature, goal=goal, can_ask=can_ask, reviewed=reviewed,
        ):
            yield ev

    async def record_turn_error(
        self,
        conv: Conversation,
        exc: Exception,
        active_response: _Response | None,
        response_saved: bool,
        pending_calls: list[ToolCallComplete],
        completed_results: list[ToolResultBlock],
        turn_contract: OutputContract | None,
    ) -> list[Event]:
        agent = self.agent
        assert agent._trace is not None
        from ..request_trace import error_metadata
        agent._trace.write('error', **error_metadata(exc))
        safe_error = redact(str(exc))[0]
        emitted: list[Event] = []
        failed_response = active_response
        if failed_response is not None and not response_saved and turn_contract is None:
            emitted.append(Event(text=failed_response.text[failed_response.visible_chars:]))
        if failed_response is not None and turn_contract is not None and not failed_response.calls:
            failed_response = replace(failed_response, text='')
        if failed_response is not None and not response_saved and (
                failed_response.text or failed_response.calls or failed_response.thinking):
            call_ids = [call.tool_id for call in failed_response.calls]
            if failed_response.calls and (any(not call_id for call_id in call_ids) or len(call_ids) != len(set(call_ids))):
                failed_response = replace(failed_response, calls=[])
            agent._save(conv, failed_response, turn_status='failed', turn_error=safe_error)
            if failed_response.calls:
                conv.add_tool_results([
                    ToolResultBlock(call.tool_id, Result(safe_error, True, "agent_error").to_content(), True)
                    for call in failed_response.calls
                ])
        elif pending_calls and (not conv.history or conv.history[-1].role == "assistant"):
            done_ids = {result.tool_use_id for result in completed_results if result.tool_use_id}
            available: dict[str, ToolResultBlock] = {
                result.tool_use_id: result for result in completed_results if result.tool_use_id
            }
            ordered_results: list[ToolResultBlock] = []
            seen_ids: set[str] = set()
            for call in pending_calls:
                cid = call.tool_id
                if not cid or cid in seen_ids:
                    continue
                seen_ids.add(cid)
                if cid in done_ids:
                    ordered_results.append(available[cid])
                else:
                    ordered_results.append(
                        ToolResultBlock(cid, Result(safe_error, True, "agent_error").to_content(), True)
                    )
            if ordered_results:
                conv.add_tool_results(ordered_results)
        if not conv.history or conv.history[-1].role == "user":
            conv.add_assistant(ERROR_NOTICE, turn_status='failed', turn_error=safe_error)
        elif conv.history[-1].turn_status != 'failed' or conv.history[-1].turn_error != safe_error:
            await asyncio.to_thread(conv.patch_message, -1, turn_status='failed', turn_error=safe_error)
        return emitted

    @staticmethod
    def commit_terminal(journal: Any, run_id: str, messages: Any, *, status: str, report: Any) -> None:
        try:
            journal.checkpoint(run_id, messages, status=status, report=report)
        except Exception as error:
            try:
                committed = journal.checkpoint_matches(run_id, messages, status=status, report=report)
            except Exception:
                committed = False
            if not committed:
                raise
            logging.getLogger(__name__).warning(
                '终态已回读核实，提交后发生异常（%s）', type(error).__name__)

    def assess_delivery(self, completion: Any) -> dict[str, Any]:
        agent = self.agent
        if getattr(agent, 'artifact_contract', None) is not None:
            completion.assess_contract(agent, agent.artifact_contract)
        report = dict(completion.assessment())
        if report.get('status') in ('answered', 'completed'):
            goals = [agent._task_goal]
            for update in agent._task_updates:
                if re.match(r'\s*(?:(?:更改|改|替换|取消|切换)目标|目标(?:已)?(?:变|改)|新目标'
                            r'|(?:change|replace|cancel) (?:the )?(?:goal|task)\b|new goal\b)', update, re.I):
                    goals.clear()
                goals.append(update)
            gaps = completion.delivery_gaps('\n'.join(goals), agent.registry.sandbox)
            if gaps:
                report['status'] = 'partial'
                report['evidence_status'] = 'incomplete'
                report['evidence_gaps'] = gaps
                report['not_checked'] = [*gaps, *report.get('not_checked', [])]
        if agent._unfinished_reason:
            report['unfinished_reason'] = agent._unfinished_reason
        if agent.spec_violations:
            report['spec_violations'] = list(agent.spec_violations)
        if (agent._unfinished_reason or agent.spec_violations) and report.get('status') != 'needs_attention':
            report['status'] = 'partial'
        return report

    async def finalize_epilogue(
        self,
        conv: Conversation,
        completion: Any,
        outcome: str,
        termination_reason: str,
        turn_started: float,
        retried: int,
        journal_started: bool,
        lease: Any,
        *,
        timings_state: _TurnRunState | None = None,
    ) -> None:
        agent = self.agent
        finalize_started = time.perf_counter()
        agent.steering.close()
        try:
            try:
                await agent._cancel_mcp_warm_tasks()
                if await agent._apersist_steering(conv) and outcome != 'answered':
                    conv.add_assistant('执行已停止，以上补充要求已保留，尚未处理。',
                                       turn_status='cancelled' if outcome == 'interrupted' else outcome)
                agent.completion_report = await asyncio.to_thread(agent._assess_delivery, completion)
                if outcome in ('failed', 'interrupted', 'blocked'):
                    current_status = str(agent.completion_report.get('status') or '')
                    if current_status in ('', 'answered', 'completed'):
                        agent.completion_report['status'] = outcome
                elif outcome == 'needs_input':
                    agent.completion_report['status'] = 'needs_input'
                elif outcome == 'tools_returned':
                    agent.completion_report['status'] = 'partial'
                agent.completion_report['goal'] = {'original': agent._task_goal, 'updates': agent._task_updates}
                agent.completion_report['pending_steering'] = sum(
                    message.turn_status == 'steering_pending' for message in conv.history)
                from ..verification import should_save_report
                for index in range(len(conv.history) - 1, -1, -1):
                    message = conv.history[index]
                    if message.turn_status == 'steering_pending':
                        continue
                    if message.role == 'user' and not message.tool_results:
                        break
                    if message.role == 'assistant':
                        if (should_save_report(agent.completion_report)
                                and conv.history[index].completion_report != agent.completion_report):
                            await asyncio.to_thread(conv.patch_message, index, completion_report=agent.completion_report)
                        break
                journal = agent.execution_journal
                if journal_started and journal is not None:
                    status = (
                        str(agent.completion_report.get('status') or outcome)
                        if outcome in ('answered', 'tools_returned')
                        else outcome
                    )
                    try:
                        await asyncio.to_thread(
                            agent._commit_terminal, journal, agent.execution_id, conv.messages(),
                            status=status, report=agent.completion_report,
                        )
                    except Exception as exc:
                        agent._checkpoint_failure = RuntimeError(
                            f'执行记录提交未确认（{type(exc).__name__}），请先核对持久状态，勿重复提交。')
                        outcome, termination_reason = 'failed', 'persistence_failed'
                        agent.completion_report['status'] = 'needs_attention'
                        logging.getLogger(__name__).error('%s', agent._checkpoint_failure)
                        try:
                            from ..observability import emit_alert

                            emit_alert(
                                'persistence_failed',
                                str(agent._checkpoint_failure),
                                key=f'{agent.execution_id}:persistence_failed',
                                severity='critical',
                                details={'execution_id': agent.execution_id},
                            )
                        except Exception:
                            pass
                        try:
                            await asyncio.to_thread(journal.interrupt, agent.execution_id)
                        except Exception as recovery_error:
                            logging.getLogger(__name__).error(
                                '执行记录中断标记也未能提交（%s）', type(recovery_error).__name__)
                        if conv.history and conv.history[-1].role == 'assistant':
                            await asyncio.to_thread(conv.patch_message, -1, turn_status='failed',
                                                    turn_error=termination_reason, completion_report=agent.completion_report)
            finally:
                if lease is not None:
                    await asyncio.to_thread(lease.__exit__, None, None, None)
            if agent._trace is not None:
                now = time.perf_counter()
                duration_ms = round((now - turn_started) * 1000, 3)
                finalize_ms = round((now - finalize_started) * 1000, 3)
                extra_outcome: dict[str, Any] = {}
                if timings_state is not None:
                    prepare_ms = round(timings_state.prepare_ms, 3)
                    stream_ms = round(timings_state.stream_ms, 3)
                    tool_batch_ms = round(timings_state.tool_batch_ms, 3)
                    unattributed_ms = round(max(0.0, duration_ms - prepare_ms - stream_ms - tool_batch_ms - finalize_ms), 3)
                    extra_outcome['timings_ms'] = {
                        'prepare': prepare_ms,
                        'model_stream': stream_ms,
                        'tool_batch': tool_batch_ms,
                        'finalize': finalize_ms,
                        'unattributed': unattributed_ms,
                    }
                agent._trace.write('outcome', outcome=outcome,
                                   duration_ms=duration_ms,
                                   stop_reason=termination_reason,
                                   iterations=agent._trace_iteration, retries=retried,
                                   completion_status=agent.completion_report.get('status', ''),
                                   **extra_outcome)
        finally:
            if getattr(agent, 'context_manager', None) is not None:
                agent.context_manager._active_trace = None
            if agent._trace is not None:
                agent._trace.close()


__all__ = ['TurnFinalizer']
