"""Explicit composition collaborator for tool batch scheduling and event emission.

Extracted from :mod:`codepulse.agent.runner_tools` and
:mod:`codepulse.agent.runner_phases` to keep parallel read-only batching,
serial mutation ordering, steering interruption, and journal checkpointing
self-contained and easy to reason about.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from ..conversation import Conversation
from ..llm import Request, ToolCallComplete, ToolResultBlock
from ..secret_guard import redact
from ..tool import Result
from .events import ToolEvent, ToolPhase
from .plan import PlanDoc
from .runner_helpers import pkg_symbol
from .types import (
    STEERING_INTERRUPT_GRACE,
    STEERING_INTERRUPTED_NOTICE,
    Event,
    PlanMode,
    _Response,
)

if TYPE_CHECKING:  # pragma: no cover
    from .runner import Agent


async def _wait_queue_or_steering(
    queue: asyncio.Queue[tuple[ToolCallComplete, Result | ToolEvent | BaseException | None]],
    steer_event: asyncio.Event,
    steering_pending: Callable[[], bool],
    steer_deadline: float,
) -> tuple[bool, ToolCallComplete | None, Result | ToolEvent | BaseException | None]:
    """Dequeue the next worker event or wake immediately when steering arrives."""
    try:
        call, queued_result = queue.get_nowait()
        return True, call, queued_result
    except asyncio.QueueEmpty:
        pass
    if steer_deadline:
        try:
            call, queued_result = await asyncio.wait_for(
                queue.get(), max(0.0, steer_deadline - time.monotonic()),
            )
            return True, call, queued_result
        except TimeoutError:
            return False, None, None
    steer_event.clear()
    if steering_pending():
        return False, None, None
    wait_get = asyncio.create_task(queue.get())
    wait_steer = asyncio.create_task(steer_event.wait())
    dequeued = False
    call_out: ToolCallComplete | None = None
    result_out: Result | ToolEvent | BaseException | None = None
    try:
        done_tasks, _ = await asyncio.wait(
            (wait_get, wait_steer),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if wait_get in done_tasks:
            call_out, result_out = wait_get.result()
            dequeued = True
        else:
            wait_get.cancel()
            await asyncio.gather(wait_get, return_exceptions=True)
            if not wait_get.cancelled() and wait_get.exception() is None:
                call_out, result_out = wait_get.result()
                dequeued = True
    finally:
        if not wait_steer.done():
            wait_steer.cancel()
            await asyncio.gather(wait_steer, return_exceptions=True)
        if not wait_get.done():
            wait_get.cancel()
            await asyncio.gather(wait_get, return_exceptions=True)
    return dequeued, call_out, result_out


class ToolBatchExecutor:
    """Schedules read-only parallel / write-serial tool batches and emits turn tool events."""

    def __init__(self, agent: Any) -> None:
        self.agent: Agent = agent

    def _clarification_isolation_applies(self, calls: list[ToolCallComplete]) -> bool:
        if len(calls) <= 1 or not any(call.tool_name == 'ask_user' for call in calls):
            return False
        from ..harness_profile import is_legacy

        pseudo_readonly = {'load_skill', 'update_plan', 'review_ui'}
        has_mutating = any(
            call.tool_name != 'ask_user' and (
                call.tool_name in pseudo_readonly
                or call.tool_name.startswith('mcp__')
                or not self.agent.registry.is_read_only(call.tool_name)
            )
            for call in calls
        )
        return is_legacy() or has_mutating

    async def execute_calls(
        self,
        calls: list[ToolCallComplete],
        mode: PlanMode,
        conv: Conversation,
        *,
        on_complete: Callable[[ToolCallComplete, Result], None] | None = None,
        audit: Callable[..., None] | None = None,
        timings: dict[str, tuple[float, float | None]] | None = None,
    ) -> AsyncGenerator[tuple[ToolCallComplete, Result | ToolEvent | None], None]:
        """Execute read-only contiguous batches concurrently and keep mutations serial."""
        from .progress import StallPolicy

        agent = self.agent
        received_at = time.perf_counter()
        completed_ids: set[str] = set()
        completed_results: dict[str, Result] = {}
        miss_limit = (getattr(agent, 'stall_policy', None) or StallPolicy()).discovery_misses
        misses = {'read': 0, 'search': 0}
        discovery_only = all(c.tool_name in {'find', 'search', 'read'} for c in calls)

        def complete(call: ToolCallComplete, result: Result) -> None:
            if call.tool_id not in completed_ids:
                if discovery_only:
                    empty = not result.content.strip() or (
                        call.tool_name != 'read' and result.content.lstrip().startswith('未找到匹配'))
                    group = 'read' if call.tool_name == 'read' else 'search'
                    misses[group] = misses[group] + 1 if result.is_error or empty or result.code == 'already_read' else 0
                completed_ids.add(call.tool_id)
                completed_results[call.tool_id] = result
                if on_complete is not None:
                    on_complete(call, result)

        if self._clarification_isolation_applies(calls):
            for call in calls:
                yield call, None
                result = Result('追问必须单独提交；本批所有操作均未执行。', True, 'clarification_isolation')
                complete(call, result)
                yield call, result
            return

        approval_lock = asyncio.Lock()
        index = 0
        while index < len(calls):
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError()
            end = index + 1
            if agent.registry.can_run_in_parallel(calls[index].tool_name):
                while end < len(calls) and agent.registry.can_run_in_parallel(calls[end].tool_name):
                    end += 1
            batch = calls[index:end]
            interrupted = False
            started_ids: set[str] = set()
            dispatched_ids: set[str] = set()
            yielded_end_ids: set[str] = set()
            async for item in self._run_single_batch(
                batch,
                mode,
                conv,
                approval_lock=approval_lock,
                received_at=received_at,
                discovery_only=discovery_only,
                misses=misses,
                miss_limit=miss_limit,
                complete=complete,
                audit=audit,
                timings=timings,
                started_ids=started_ids,
                dispatched_ids=dispatched_ids,
                yielded_end_ids=yielded_end_ids,
            ):
                if item is None:
                    interrupted = True
                    break
                yield item
            if interrupted:
                for call_item, payload in self._build_steering_interrupted_events(
                    calls[index:],
                    started_ids=started_ids,
                    dispatched_ids=dispatched_ids,
                    completed_ids=completed_ids,
                    completed_results=completed_results,
                    yielded_end_ids=yielded_end_ids,
                    complete=complete,
                    audit=audit,
                ):
                    yield call_item, payload
                return
            index = end
            if agent.pending_clarification is not None and index < len(calls):
                for skipped in calls[index:]:
                    yield skipped, None
                    result = Result('已进入等待用户答复状态，后续调用未执行。', True, 'clarification_isolation')
                    complete(skipped, result)
                    yield skipped, result
                return

    async def _run_single_batch(
        self,
        batch: list[ToolCallComplete],
        mode: PlanMode,
        conv: Conversation,
        *,
        approval_lock: asyncio.Lock,
        received_at: float,
        discovery_only: bool,
        misses: dict[str, int],
        miss_limit: int,
        complete: Callable[[ToolCallComplete, Result], None],
        audit: Callable[..., None] | None,
        timings: dict[str, tuple[float, float | None]] | None,
        started_ids: set[str],
        dispatched_ids: set[str],
        yielded_end_ids: set[str],
    ) -> AsyncGenerator[tuple[ToolCallComplete, Result | ToolEvent | None] | None, None]:
        agent = self.agent
        queue: asyncio.Queue[tuple[ToolCallComplete, Result | ToolEvent | BaseException | None]] = asyncio.Queue()
        pending = iter(batch)
        queued_at = time.perf_counter()

        def state(call: ToolCallComplete, status: str, *, decision: str = "", code: str = "") -> None:
            queue.put_nowait((call, ToolEvent(call.tool_id, call.tool_name, call.arguments,
                                              ToolPhase.REQUESTED, approval_status=status)))
            if audit is not None:
                extra: dict[str, str] = {}
                if decision:
                    extra['decision'] = decision
                if code:
                    extra['code'] = code
                audit('tool_approval', tool_id=call.tool_id, tool_name=call.tool_name, status=status, **extra)

        async def worker() -> None:
            for call in pending:
                started = time.perf_counter()
                mono_started = time.monotonic()
                if timings is not None:
                    timings[call.tool_id] = (mono_started, None)
                dispatched_ids.add(call.tool_id)
                queue.put_nowait((call, None))
                try:
                    group = 'read' if call.tool_name == 'read' else 'search'
                    if discovery_only and misses[group] >= miss_limit:
                        result = Result('本批连续未命中，剩余探查未执行。请核对目录或向用户确认资料位置。',
                                        True, 'discovery_budget')
                    else:
                        result = await agent._execute_one(call, mode, conv, approval_lock,
                                                          on_complete=complete, on_state=state)
                    complete(call, result)
                    run_ms = round((time.perf_counter() - started) * 1000, 3)
                    if timings is not None:
                        timings[call.tool_id] = (mono_started, run_ms)
                    if audit is not None:
                        audit('tool_timing', tool_id=call.tool_id, tool_name=call.tool_name,
                              queue_ms=round((started - queued_at) * 1000, 3),
                              total_queue_ms=round((started - received_at) * 1000, 3),
                              run_ms=run_ms)
                    queue.put_nowait((call, result))
                    running = asyncio.current_task()
                    if running is not None and running.cancelling():
                        queue.put_nowait((call, asyncio.CancelledError()))
                        return
                except BaseException as exc:
                    queue.put_nowait((call, exc))
                    return

        workers = [asyncio.create_task(worker()) for _ in range(min(agent.max_parallel_tools, len(batch)))]
        remaining = len(batch)
        steer_deadline = 0.0
        loop = asyncio.get_running_loop()
        steer_event = asyncio.Event()
        agent.steering.subscribe_waiter(loop, steer_event)
        try:
            while remaining:
                if agent.steering.pending:
                    if not steer_deadline:
                        steer_deadline = time.monotonic() + pkg_symbol('STEERING_INTERRUPT_GRACE', STEERING_INTERRUPT_GRACE)
                    elif time.monotonic() >= steer_deadline:
                        yield None
                        return
                else:
                    steer_deadline = 0.0
                dequeued, call, queued_result = await _wait_queue_or_steering(
                    queue, steer_event, lambda: bool(agent.steering.pending), steer_deadline,
                )
                if not dequeued or call is None:
                    continue
                if isinstance(queued_result, BaseException):
                    raise queued_result
                if queued_result is None:
                    started_ids.add(call.tool_id)
                if isinstance(queued_result, Result):
                    remaining -= 1
                    yielded_end_ids.add(call.tool_id)
                yield call, queued_result
            consumer = asyncio.current_task()
            if consumer is not None and consumer.cancelling():
                raise asyncio.CancelledError()
        except asyncio.CancelledError:
            import sqlite3
            journal = agent.execution_journal
            if journal is not None and agent.execution_id:
                try:
                    await asyncio.shield(asyncio.to_thread(journal.interrupt, agent.execution_id))
                except (sqlite3.Error, OSError):
                    logging.getLogger(__name__).warning('中断状态未能落库', exc_info=True)
            raise
        finally:
            agent.steering.unsubscribe_waiter(loop, steer_event)
            for worker_task in workers:
                worker_task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    def _build_steering_interrupted_events(
        self,
        remaining_calls: list[ToolCallComplete],
        *,
        started_ids: set[str],
        dispatched_ids: set[str],
        completed_ids: set[str],
        completed_results: dict[str, Result],
        yielded_end_ids: set[str],
        complete: Callable[[ToolCallComplete, Result], None],
        audit: Callable[..., None] | None,
    ) -> list[tuple[ToolCallComplete, Result | None]]:
        agent = self.agent
        agent._steering_interrupted.extend(
            call.tool_name for call in remaining_calls
            if (call.tool_id in started_ids or call.tool_id in dispatched_ids)
            and call.tool_id not in completed_ids
        )
        events: list[tuple[ToolCallComplete, Result | None]] = []
        for pending_call in remaining_calls:
            if pending_call.tool_id in completed_ids:
                if pending_call.tool_id not in yielded_end_ids:
                    if pending_call.tool_id not in started_ids:
                        events.append((pending_call, None))
                    events.append((pending_call, completed_results[pending_call.tool_id]))
                continue
            if pending_call.tool_id not in started_ids:
                events.append((pending_call, None))
            result = Result(STEERING_INTERRUPTED_NOTICE, True, 'user_steering_interrupted')
            complete(pending_call, result)
            events.append((pending_call, result))
        if audit is not None:
            audit('steering_interrupt', tool_ids=[call.tool_id for call in remaining_calls],
                  grace_ms=round(pkg_symbol('STEERING_INTERRUPT_GRACE', STEERING_INTERRUPT_GRACE) * 1000, 3))
        return events

    async def execute_tool_batch(
        self,
        conv: Conversation,
        mode: PlanMode,
        request: Request,
        active_response: _Response,
        iteration: int,
        completion: Any,
        results: list[ToolResultBlock],
        journal_started: bool,
    ) -> AsyncGenerator[Event, None]:
        """Run one assistant round's tool calls, persist results, and yield ToolEvents."""
        agent = self.agent

        def execution_status(call: ToolCallComplete, result: Result) -> str:
            from ..execution import result_status
            return str(result_status(result, agent._tool_is_read_only(call.tool_name)
                                     and not call.tool_name.startswith('mcp__')))

        def accept_result(call: ToolCallComplete, result: Result) -> None:
            completion.observe(call, result, read_only=agent._tool_is_read_only(call.tool_name)
                               and not call.tool_name.startswith('mcp__'))
            # Parallel completion order alone does not prove a dependent read.
            if (single_call_batch and call.tool_name == "read"
                    and getattr(getattr(agent, "artifact_contract", None), "read_alternatives", ())
                    and agent.registry.is_builtin_tool("read")):
                completion.record_source_read(result)
            results.append(result.to_block(call.tool_id, execution_status(call, result), str(agent.cwd)))
            audit_fields: dict[str, Any] = {
                'tool_name': call.tool_name,
                'tool_id': call.tool_id,
                'code': result.code,
                'is_error': result.is_error,
                'truncated': result.truncated,
            }
            if result.raw_size is not None:
                audit_fields['raw_size'] = result.raw_size
            if result.returned_size is not None:
                audit_fields['returned_size'] = result.returned_size
            if result.archive_path:
                audit_fields['archive_path'] = result.archive_path
            if result.is_error:
                raw_err = ' '.join(str(result.content or '').split())
                if result.code == 'execution_error' and ':' in raw_err:
                    prefix = raw_err.split(':', 1)[0].strip()
                    if prefix and len(prefix) <= 64 and prefix.replace('_', '').isalnum():
                        audit_fields['error_type'] = prefix
                if raw_err:
                    audit_fields['error_message_redacted'] = redact(raw_err[:240])[0]
            request.audit('tool_result', **audit_fields)
            if agent.registry.is_builtin_tool(call.tool_name) and call.tool_name == "read" and not result.is_error and result.file_snapshot is not None:
                agent.context_manager.runtime.recovery.record_file(*result.file_snapshot)

        timings: dict[str, tuple[float, float | None]] = {}
        committed_to_conv = False
        single_call_batch = len(active_response.calls) == 1
        journal = agent.execution_journal
        async with aclosing(agent._execute(active_response.calls, mode, conv,
                                           on_complete=accept_result, audit=request.audit,
                                           timings=timings)) as execution:
            async for call, result in execution:
                if isinstance(result, ToolEvent):
                    yield Event(tool=result, iteration=iteration)
                    continue
                if result is None:
                    mono_started = timings.get(call.tool_id, (time.monotonic(), None))[0]
                    yield Event(tool=ToolEvent(call.tool_id, call.tool_name, call.arguments, ToolPhase.START,
                                               started_at=mono_started), iteration=iteration)
                    continue
                if single_call_batch and not committed_to_conv and len(results) == 1:
                    conv.add_tool_results(results)
                    if journal_started and journal is not None:
                        await asyncio.to_thread(journal.checkpoint, agent.execution_id, conv.messages())
                    committed_to_conv = True
                mono_started, run_ms = timings.get(call.tool_id, (0.0, None))
                if run_ms is None and mono_started > 0.0:
                    run_ms = round(max(0.0, (time.monotonic() - mono_started) * 1000), 3)
                yield Event(tool=ToolEvent(call.tool_id, call.tool_name, call.arguments, ToolPhase.END,
                                           result, execution_status(call, result),
                                           started_at=mono_started, duration_ms=run_ms), iteration=iteration)
                if call.tool_name == 'update_plan' and not result.is_error:
                    try:
                        yield Event(plan=PlanDoc.parse(json.loads(result.content)), iteration=iteration)
                    except (ValueError, KeyError, TypeError):
                        pass
                elif call.tool_name == 'continue_task' and agent.plan is not None:
                    yield Event(plan=agent.plan, iteration=iteration)
        if not committed_to_conv:
            order = {call.tool_id: index for index, call in enumerate(active_response.calls)}
            results.sort(key=lambda result: order[result.tool_use_id])
            conv.add_tool_results(results)
            if journal_started and journal is not None:
                await asyncio.to_thread(journal.checkpoint, agent.execution_id, conv.messages())


__all__ = ['ToolBatchExecutor']
