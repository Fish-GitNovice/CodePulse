"""Build a single model request, keeping per-iteration state out of the Agent."""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..capability import OUTPUT_BUDGET_CEILING, raise_output_budget
from ..compact import ContextCompactionError
from ..compact.budget import safety_margin
from ..compact.layer1 import deduplicate_results
from ..compact.token import estimate_request, request_overhead, usage_categories
from ..conversation import Conversation
from ..hook import Event as HookEvent
from ..llm import Message, Request, System, ToolResultBlock
from ..llm.serialization import sanitize_request_messages
from ..prompt import request_hints, system_reminder
from ..prompt.reminder import SALUTATION, reply_focus
from ..prompt.projection import is_builtin_system_prompt
from .draft_budget import DraftBudget, discovery_only, supports_thinking_budget
from .reply_review import allows_style_hint
from .runner_helpers import DEFAULT_ESTIMATE_REQUEST, _TurnRunState, decision_evidence_enabled, dynamic_tool_prompt_tokens, pkg_symbol
from .explicit_steps import ENTRY_HINT, ORDER_HINT, entry_file_requested
from .types import Event, PlanMode

if TYPE_CHECKING:
    from .runner_phases import _AgentPhasesMixin


_DOC_SKILL_SIGNAL_RE = re.compile(
    r'(?:[\w./\\\-\u4e00-\u9fff]|^)\.(?:docx|pdf|pptx|ppt)\b'
    r'|word\s*文档|演示文稿|幻灯片',
    re.I,
)
_SHEET_SKILL_SIGNAL_RE = re.compile(
    r'(?:[\w./\\\-\u4e00-\u9fff]|^)\.(?:xlsx|xlsm|xls|csv|tsv)\b'
    r'|电子表格|工作表|\bexcel\b',
    re.I,
)
_GIT_TASK_SIGNAL_RE = re.compile(
    r'\bgit(?:\s+(?:status|log|diff|add|stage|commit|branch|switch|checkout|push|pull|fetch|remote|init))?\b'
    r'|\bcommit\s+hash\b'
    r'|暂存(?:并)?提交|暂存区|提交(?:代码|源码|更改|修改|暂存)|查看\s*git|核对\s*git|切换分支|拉取分支|推送分支',
    re.I,
)
_CORE_GIT_PRELOAD = frozenset({'git_status', 'git_diff', 'git_log', 'git_stage', 'git_unstage', 'git_commit'})


async def dispatch_projection() -> None:
    """Let the scheduled projection submit its worker before prompt rendering."""
    await asyncio.sleep(0)


def _turn_document_skill_flags(conv: Conversation) -> tuple[bool, bool]:
    """Detect whether the active turn operates on Office/PDF documents or spreadsheets."""
    texts: list[str] = []
    for message in reversed(conv.history):
        if message.role == 'assistant':
            for call in message.tool_uses:
                if call.name in {'read', 'write', 'edit', 'validate_file', 'read_document_image'}:
                    path_val = (call.input or {}).get('path')
                    if isinstance(path_val, str) and path_val:
                        texts.append(path_val)
            continue
        if message.role == 'user' and not message.tool_results:
            if message.content:
                texts.append(message.content)
            break
    joined = '\n'.join(texts)
    return bool(_DOC_SKILL_SIGNAL_RE.search(joined)), bool(_SHEET_SKILL_SIGNAL_RE.search(joined))


def project_untrusted_tool_results(registry: Any, history: list[Message]) -> list[Message]:
    """Wrap external / MCP / untrusted web tool results in data-only XML envelopes."""
    untrusted_builtin = frozenset({'web_fetch', 'web_search', 'browser', 'browser_snapshot'})
    tool_by_id: dict[str, str] = {}
    for msg in history:
        for call in msg.tool_uses:
            if call.tool_use_id and call.name:
                tool_by_id[call.tool_use_id] = call.name
    out: list[Message] = []
    changed = False
    for msg in history:
        if not msg.tool_results:
            out.append(msg)
            continue
        new_blocks: list[ToolResultBlock] = []
        msg_changed = False
        for block in msg.tool_results:
            tname = tool_by_id.get(block.tool_use_id, '')
            is_external_source = bool(
                tname
                and (
                    tname in untrusted_builtin
                    or tname.startswith('mcp__')
                    or registry.tool_origin(tname) == 'external'
                )
            )
            if (
                is_external_source
                and not block.is_error
                and block.content
                and not block.content.startswith(('<untrusted-data ', '<persisted-output>', '[重复工具结果]'))
            ):
                safe_body = re.sub(r'</untrusted-data\b', '&lt;/untrusted-data', block.content, flags=re.I)
                wrapped = f'<untrusted-data source="{tname}" trust="data-only">\n{safe_body}\n</untrusted-data>'
                new_blocks.append(replace(block, content=wrapped))
                msg_changed = True
            else:
                new_blocks.append(block)
        if msg_changed:
            out.append(replace(msg, tool_results=new_blocks))
            changed = True
        else:
            out.append(msg)
    return out if changed else history


def plan_and_trim_request_budget(
    agent: _AgentPhasesMixin,
    state: _TurnRunState,
    conv: Conversation,
    messages: list[Message],
    *,
    final_round: bool,
    stable_system: str,
    env_text: str,
    active_block: str,
    tool_defs: list[dict[str, Any]],
    tool_directory: str,
    reminder: str,
) -> tuple[str, str, str]:
    """Run unified token-level budget check, trimming reminder/tool directory if needed."""
    from ..prompt.budget_planner import plan_request_budget

    plan_tokenizer = agent.context_manager._tokenizer() if agent.context_manager is not None else None
    ctx_window = int(
        getattr(agent.context_manager, 'context_window', 0)
        or getattr(agent.provider, 'context_window', 128_000)
        or 128_000
    )
    out_reserve = state.budget.limits.limit_output(
        int(getattr(agent.provider, '_max_output_tokens', 4_096) or 4_096)
    )
    tool_tok = 0 if final_round else math.ceil(len(json.dumps(tool_defs, ensure_ascii=False).encode('utf-8')) / 3)
    active_dir = '' if final_round else tool_directory
    env_for_budget = env_text
    if active_dir and active_dir in env_for_budget:
        env_for_budget = env_for_budget.replace(active_dir, '', 1)
    if active_block and active_block in env_for_budget:
        env_for_budget = env_for_budget.replace(active_block, '', 1)
    budget_plan = plan_request_budget(
        context_window=ctx_window,
        output_reserve=out_reserve,
        stable_system=stable_system,
        tool_tokens=tool_tok,
        env_text=env_for_budget,
        active_skills_text=active_block,
        tool_directory=active_dir,
        reminder_text=reminder,
        history_tokens=conv.estimate_tokens(messages),
        tokenizer=plan_tokenizer,
    )
    trimmed_reminder = budget_plan.reminder
    if active_dir and budget_plan.tool_directory != active_dir:
        if active_dir in env_text:
            env_text = env_text.replace(active_dir, budget_plan.tool_directory, 1)
        tool_directory = budget_plan.tool_directory
    if agent._trace is not None:
        agent._trace.context['budget_plan'] = {
            'by_segment': budget_plan.by_segment,
            'total_tokens': budget_plan.total_tokens,
            'input_limit': budget_plan.input_limit,
            'headroom': budget_plan.headroom,
            'shed_actions': list(budget_plan.shed_actions),
        }
    return trimmed_reminder, env_text, tool_directory


class IterationRequestBuilder:
    """Collect inputs and budget a single request, including any history rebuilds."""

    def __init__(
        self, agent: _AgentPhasesMixin, state: _TurnRunState,
        iteration: int, final_round: bool, prepare_started: float,
        reply_strategy: Callable[..., str],
    ) -> None:
        self.agent = agent
        self.state = state
        self.iteration = iteration
        self.final_round = final_round
        self.prepare_started = prepare_started
        self.reply_strategy = reply_strategy
        self.write_receipt = ""
        self.receipt_tools: set[str] = set()
        self.readback_hint = ''

    async def prepare(self) -> AsyncGenerator[Event, None]:
        async with aclosing(self._prepare_reminders()) as reminders:
            async for event in reminders:
                yield event
        self._select_tools()
        await self._gather_context()
        for phase in (self._compact, self._apply_limits):
            async with aclosing(phase()) as events:
                async for event in events:
                    yield event
        yield self._finish()

    async def _prepare_reminders(self) -> AsyncGenerator[Event, None]:
        agent, state = self.agent, self.state
        iteration, final_round = self.iteration, self.final_round
        conv, mode, completion = state.conv, state.mode, state.completion
        if iteration == 1:
            await agent._dispatch_hook(HookEvent.PRE_USER_MESSAGE, prompt=agent._last_user_text(conv))
        if agent.notification_fn is not None:
            notifications = agent.notification_fn()
            if notifications and agent.origin == "team":
                conv.add_team_notification("\n".join(notifications))
            else:
                agent.context_manager.runtime.append_reminders(notifications)
        routine = (iteration > 1 and not final_round and mode is PlanMode.NORMAL
                   and not state.budget.warned and not agent.plan and not agent._task_updates
                   and request_hints.routine_policy_present(agent, state.work_updates))
        visible_failure = False
        if (iteration > 1 and not final_round and mode is PlanMode.NORMAL
                and request_hints.cache_friendly(agent)
                and agent.registry.is_builtin_tool("read")):
            report = completion.assessment()
            self.receipt_tools = {name for name in ("read", "write", "edit", "apply_patch")
                                  if agent.registry.is_builtin_tool(name)}
            visible_failure = request_hints.visible_failure_receipts(
                report, conv.history, self.receipt_tools, agent._task_goal, agent.registry)
            if (request_hints.visible_writes_only(report, conv.history)
                    or request_hints.can_use_policy(report, conv.history, self.receipt_tools, agent._task_goal)
                    or visible_failure):
                self.write_receipt = completion.reminder()
        routine = routine and (request_hints.routine_batch(agent.registry, conv.history)
                               or (visible_failure and len(conv.history) >= 2
                                   and len(conv.history[-2].tool_uses) == 1
                                   and len(conv.history[-1].tool_results) == 1
                                   and conv.history[-1].tool_results[0].is_error
                                   and any(op['tool_id'] == conv.history[-1].tool_results[0].tool_use_id
                                           for op in report['failed_operations'])))
        reminder = agent._build_iteration_reminder(
            mode, iteration, budget=state.budget, deadline_closing=state.budget.closing,
            turn_contract=state.turn_contract, progress=state.progress, stalled=state.stalled, completion=completion,
            defer_acceptance=bool(self.write_receipt),
            update_reminder=None if routine else state.work_updates.reminder(
                has_new_result=state.progress.has_new_result,
                closing=final_round or state.budget.warned
                or (agent.plan is not None and all(step.status == 'completed' for step in agent.plan.steps)),
            ),
        )
        standalone_chat = False
        if (iteration == 1 and mode is PlanMode.NORMAL and not state.turn_contract
                and not agent._task_updates and conv.history and agent.plan is None):
            last = conv.history[-1]
            if (last.role == 'user' and not last.tool_results and not last.images
                    and not last.attachment_context and not last.steering_id
                    and (len(conv.history) == 1 or conv.history[-2].turn_status != 'needs_input')):
                # Omit only the optional Git status hint for an unambiguous
                # opening greeting or arithmetic question. Never filter tools.
                text = last.content.strip() if len(last.content) <= 80 else ''
                standalone_chat = (len(conv.history) == 1 and not agent._first_probe
                                   and bool(SALUTATION.fullmatch(text) or re.fullmatch(
                                       r'(?:hello|hi|thanks|thank you)[!.！。]*|'
                                       r'\d+\s*[+*/×÷-]\s*\d+\s*(?:=|等于几|等于多少)?[?？]?', text, re.I)))
                focus = reply_focus(last.content)
                if focus and allows_style_hint(conv.history) and is_builtin_system_prompt(agent.system):
                    reminder += '\n' + system_reminder(focus)
        from ..harness_profile import is_minimal
        agent._decision_guard = ''
        agent._decision_source = None
        self.readback_hint = ''
        if (mode is PlanMode.NORMAL and not is_minimal()
                and is_builtin_system_prompt(agent.system)):
            if decision_evidence_enabled() and not agent._task_updates and not agent.steering.pending:
                from .turn_evidence import prepare_evidence
                evidence = await prepare_evidence(agent, state, iteration, final_round=final_round)
                if evidence.usage:
                    yield evidence.usage
                for hint in evidence.hints:
                    reminder += '\n' + system_reminder(hint)
                self.readback_hint = evidence.readback
            strategy = self.reply_strategy(conv.history, has_json_contract=state.turn_contract is not None)
            if strategy:
                reminder = (reminder + '\n' + strategy) if reminder else strategy
        self.reminder = reminder
        self.standalone_chat = standalone_chat

    def _select_tools(self) -> None:
        agent, state = self.agent, self.state
        iteration, final_round = self.iteration, self.final_round
        conv, mode, completion = state.conv, state.mode, state.completion
        reminder = self.reminder
        freeze_tools = bool(getattr(agent.provider, 'freeze_midturn_tools', False))
        deferred_hints: list[str] = []
        if (iteration == 1 and not final_round and agent._tool_loading is not None
                and _GIT_TASK_SIGNAL_RE.search(agent._task_goal or '')):
            agent._tool_loading.loaded.update(_CORE_GIT_PRELOAD)
        if completion.ui.changed and agent._tool_loading is not None and not final_round:
            preloads = {'start_preview', 'open_preview', 'deliver'}
            if 'read_image' not in {d['name'] for d in agent._available_tool_definitions(mode)}:
                preloads.update({'review_ui', 'verify_task'})
            if freeze_tools and iteration > 1:
                missing_preloads = sorted(preloads - agent._tool_loading.loaded)
                if missing_preloads:
                    deferred_hints.extend(missing_preloads)
            else:
                agent._tool_loading.loaded.update(preloads)
        file_acceptance = (iteration > 1 and not final_round and mode is PlanMode.NORMAL
                           and agent._pending_file_acceptance(completion))
        if file_acceptance and agent._tool_loading is not None:
            # Avoid invalidating the entire cached catalog just for a hint.
            # Explicit discovery still exposes the full authorized verifier.
            stable_catalog = (agent.tool_loading == 'guided' and agent._discovery_allowed()
                              and getattr(agent.provider, 'cache_guided_instructions', False) is True)
            if freeze_tools or stable_catalog:
                if 'verify_task' not in agent._tool_loading.loaded:
                    deferred_hints.append('verify_task')
            else:
                # Selection still intersects requested names with the authorized definitions.
                agent._tool_loading.loaded.add('verify_task')
        available_defs, tool_defs, tool_directory = agent._select_iteration_tools(mode)
        if state.progress.discovery_exhausted and not final_round:
            # Leave the rest of the authorized tool set usable. Some providers
            # require a fixed tool list for the entire turn.
            if not freeze_tools:
                tool_defs = [tool for tool in tool_defs if tool['name'] not in {'find', 'search'}]
            reminder += '\n' + system_reminder(
                '暂停重复搜索。直接读取已知路径或继续其他独立步骤。有新证据后再搜索；'
                '若确实缺少资料，说明具体缺口。')
        if iteration == 1 and tool_directory and not final_round and mode is PlanMode.NORMAL:
            tool_defs, tool_directory = agent._offer_named_tool(available_defs, conv.history) or (tool_defs, tool_directory)
        available_names = {d['name'] for d in available_defs}
        exposed = {d['name'] for d in tool_defs}
        if deferred_hints and not final_round:
            discoverable = sorted({name for name in deferred_hints if name in available_names and name not in exposed})
            if discoverable and 'discover_tools' in exposed:
                reminder += '\n' + system_reminder(
                    '如需验收或预览相关工具，可调用 discover_tools(names='
                    + json.dumps(discoverable, ensure_ascii=False)
                    + ') 按需加载。'
                )
        probe = agent._first_probe
        if (iteration == 1 and mode is PlanMode.NORMAL and not final_round and not probe
                and not state.turn_contract and not agent._task_updates and agent.plan is None
                and {'read', 'find'} <= exposed and entry_file_requested(agent._task_goal)):
            reminder += '\n' + system_reminder(ENTRY_HINT)
        if probe and probe.attempted:
            agent._first_probe = None
        elif probe and not probe.reminded and not final_round and probe.name in exposed:
            reminder += '\n' + system_reminder(ORDER_HINT)
            probe.reminded = True
        if self.readback_hint and 'read' in exposed:
            reminder += '\n' + system_reminder(self.readback_hint)
        elif file_acceptance and 'verify_task' in exposed:
            reminder += '\n' + system_reminder(
                '若目标是核对文件中的明确文本或 JSON 值，优先用一次 verify_task 合并独立的 file_contains 或 json_value 条件，'
                '不为相同条件反复通读。功能和其他约束仍需另验。')
        elif file_acceptance and 'validate_file' in exposed:
            reminder += '\n' + system_reminder(
                '当前仍有未验证的文件变更。若格式受支持且用户允许，请对最终文件调用 validate_file 检查结构，'
                '另按用户要求核对内容。已检查的同一版本无需重复。')
        self.reminder = reminder
        self.available_names = available_names
        self.exposed = exposed
        self.tool_defs = tool_defs
        self.tool_directory = tool_directory

    async def _gather_context(self) -> None:
        agent, state = self.agent, self.state
        conv, mode, completion = state.conv, state.mode, state.completion
        final_round, standalone_chat = self.final_round, self.standalone_chat
        available_names, exposed = self.available_names, self.exposed
        reminder, tool_directory = self.reminder, self.tool_directory
        env_task: asyncio.Task[Any] | None = None
        prepare_task: asyncio.Task[tuple[list[Message], int]] | None = None
        attached_images: list[dict[str, str]] = []
        active_block = ''
        try:
            if state.environment is None and getattr(agent, 'include_environment', True):
                env_task = asyncio.create_task(agent._gather_environment(set() if standalone_chat else exposed))
            attached_images = await agent._materialize_iteration_images(state, conv)
            if not final_round:
                completion.ui.set_visual_tools(
                    available_names,
                    has_generate_image=(completion.ui.game and 'generate_image' in available_names
                                        and agent._image_gen_ready_cached(state)),
                )
            completion.ui.set_reference_images(attached_images)
            ui_reminder = completion.ui.reminder()
            if completion.ui.figure:
                criteria = [c.text for c in agent._spec_constraints() if c.kind == 'criterion']
                if criteria:
                    ui_reminder += '\n' + system_reminder(
                        '用户本轮提出的质量判据，逐条对照后才能收尾（JSON 为用户消息数据）：'
                        + json.dumps(criteria[-4:], ensure_ascii=False))
            if ui_reminder and mode is PlanMode.NORMAL:
                reminder += '\n' + system_reminder(ui_reminder)
            base_frontend, base_graphics, base_game = getattr(
                agent, '_turn_ui_guides',
                (completion.ui.active, completion.ui.graphics, completion.ui.game),
            )
            need_documents, need_spreadsheets = _turn_document_skill_flags(conv)
            active_block = agent._active_skill_block(
                frontend=base_frontend or (completion.ui.changed and completion.ui.active),
                graphics=base_graphics or (completion.ui.changed and completion.ui.graphics),
                game=base_game or (completion.ui.changed and completion.ui.game),
                documents=need_documents,
                spreadsheets=need_spreadsheets,
                exposed=exposed,
            )
            visual = completion.ui.visual_status()
            agent._trace.context['ui_workflow'] = {
                'active': completion.ui.active, 'game': completion.ui.game,
                'graphics': completion.ui.graphics,
                'visual_channel': visual['channel'], 'screenshots': visual['total'],
                'pending_screenshots': visual['pending_count'],
            }
            if agent.context_manager is not None:
                prepare_task = asyncio.create_task(agent.context_manager.aprepare_messages(conv))
                # With a cached environment the next await may run entirely inline.
                # Dispatch the projection worker before synchronous prompt rendering.
                if self.iteration > 1 and env_task is None:
                    await dispatch_projection()
            if env_task is not None:
                state.environment = await env_task
                env_task = None
            state.environment, stable_system, env_text = await agent._build_system_and_trace(
                mode=mode, final_round=final_round, available_names=available_names,
                exposed=exposed, tool_directory=tool_directory, environment=state.environment,
                attached_images=attached_images,
            )
            if standalone_chat:
                # If the model unexpectedly calls a tool, the next request
                # needs a real environment with the normal project checks.
                state.environment = None
            if active_block:
                env_text = f"{env_text}\n\n{active_block}" if env_text else active_block
            dyn_fn = getattr(agent, 'dynamic_context_fn', None)
            if callable(dyn_fn):
                try:
                    dyn_extra = str(dyn_fn() or '').strip()
                except Exception:
                    dyn_extra = ''
                if dyn_extra:
                    env_text = f"{env_text}\n\n{dyn_extra}" if env_text else dyn_extra
            if prepare_task is not None:
                messages, spilled = await prepare_task
                prepare_task = None
            else:
                messages, spilled = conv.messages(), 0
        finally:
            for pending_task in (env_task, prepare_task):
                if pending_task is not None and not pending_task.done():
                    pending_task.cancel()
                    await asyncio.gather(pending_task, return_exceptions=True)

        if self.write_receipt:
            self.write_receipt = '\n' + system_reminder(self.write_receipt)
            reminder += self.write_receipt
        reminder, env_text, tool_directory = agent._plan_and_trim_request_budget(
            state,
            conv,
            messages,
            final_round=final_round,
            stable_system=stable_system,
            env_text=env_text,
            active_block=active_block,
            tool_defs=self.tool_defs,
            tool_directory=tool_directory,
            reminder=reminder,
        )

        self.messages = messages
        self.spilled = spilled
        self.active_block = active_block
        self.reminder = reminder
        self.tool_directory = tool_directory
        self.stable_system = stable_system
        self.env_text = env_text

    def _project_messages(self, history: list[Message]) -> list[Message]:
        agent = self.agent
        projected = sanitize_request_messages(agent._project_steering_input(history))
        if projected and projected[-1].turn_status == 'repair_retry' and projected[-1].role == 'assistant':
            draft = self.state.repair_draft
            if draft is None:
                # Continuations must drop premature conclusions and old thinking.
                instruction = '请按原任务继续执行尚未完成的步骤。'
            else:
                projected = projected[:-1]
                if draft:
                    projected.append(Message('assistant', draft, turn_status='repair_retry'))
                instruction = '请根据本轮核对提示修订上一份答复。'
            projected = [*projected, Message('user', instruction, turn_status='repair_retry')]
        deduped = pkg_symbol('deduplicate_results', deduplicate_results)(
            projected, runtime=getattr(agent.context_manager, 'runtime', None))
        return agent._project_untrusted_tool_results(deduped)

    def _assemble(self, history: list[Message]) -> Request:
        provider = self.agent.provider
        projected = self._project_messages(history)
        reminder = self.reminder
        # Budget the full receipt. Only compact our own intact suffix if the
        # projected history still supplies every matching call and result.
        if self.write_receipt and reminder.endswith(self.write_receipt):
            report = self.state.completion.assessment()
            names = self.receipt_tools & self.exposed
            if ("read" in names and request_hints.cache_friendly(self.agent)
                    and (request_hints.can_use_policy(report, projected, names, self.agent._task_goal)
                         or request_hints.visible_failure_receipts(
                             report, projected, names, self.agent._task_goal, self.agent.registry, self.exposed))
                    and request_hints.guidance(self.agent, names) in self.stable_system):
                reminder = reminder.removesuffix(self.write_receipt)
            elif request_hints.visible_writes_only(report, projected):
                reminder = reminder.removesuffix(self.write_receipt) + '\n' + system_reminder(request_hints.WRITE_CHECK)
        return Request(
            messages=projected,
            chat_reasoning=getattr(provider, 'chat_reasoning', None),
            context_identity=(getattr(provider, 'model', ''), getattr(provider, 'name', '')),
            tools=[] if self.final_round else self.tool_defs,
            system=System(stable=self.stable_system, environment=self.env_text,
                          workspace=getattr(self.state.environment, 'working_dir', '')),
            reminder=reminder, output_contract=self.state.turn_contract,
        )

    def _estimate(self, request: Request, overhead: int | None = None) -> int:
        if overhead is None:
            overhead = request_overhead(request, tokenizer=self.tokenizer)
        estimate = pkg_symbol('estimate_request', estimate_request)
        conv = self.state.conv
        full_input = (estimate(request, conv, overhead_tokens=overhead)
                      if estimate is DEFAULT_ESTIMATE_REQUEST else estimate(request, conv))
        self.agent._current_messages_tokens = max(0, full_input - overhead)
        return int(full_input)

    async def _compact(self) -> AsyncGenerator[Event, None]:
        agent, state = self.agent, self.state
        conv, completion = state.conv, state.completion
        final_round, limits = self.final_round, state.budget.limits
        tool_defs, tool_directory, exposed = self.tool_defs, self.tool_directory, self.exposed
        messages, spilled = self.messages, self.spilled
        turn_floor = max(completion.ui.output_floor(), int(getattr(agent, '_turn_output_floor', 0) or 0))
        self.tokenizer: Any = None
        budget_request: Request | None = None
        reuse_budget = False
        full_input = 0
        if agent.context_manager is not None:
            manager = agent.context_manager
            if spilled:
                spilled_paths = [b.archive_path for m in messages for b in m.tool_results if b.archive_path]
                agent._trace.write('spill', count=spilled, paths=spilled_paths[:16],
                                  session_totals=dict(agent.context_manager.runtime.replacements.projection_counts))
                yield Event(notice=f"已压缩 {spilled} 个大型工具结果，保留摘要或归档引用。", notice_kind="spill")
            budget_request = self._assemble(messages)
            self.tokenizer = tokenizer = manager._tokenizer()
            non_tool_overhead = request_overhead(Request(
                system=budget_request.system, reminder=budget_request.reminder,
                output_contract=budget_request.output_contract,
            ), tokenizer=tokenizer)
            dir_overhead = math.ceil(len(tool_directory.encode('utf-8')) / 3) if (tool_directory and not final_round) else 0
            guidance_overhead = dynamic_tool_prompt_tokens(
                agent.system,
                () if final_round else exposed,
                getattr(agent.provider, 'capabilities', None),
                tokenizer,
            )
            agent._base_request_overhead = max(0, non_tool_overhead - dir_overhead - guidance_overhead)
            budget_overhead = request_overhead(budget_request, tokenizer=tokenizer) if budget_request.tools else non_tool_overhead
            full_input = self._estimate(budget_request, budget_overhead)
            output_budget = int(getattr(agent.provider, '_max_output_tokens', 0) or 0)
            safety = safety_margin(manager.context_window)
            # Reserve the desired turn output before deciding whether to compact.
            # The final request is clamped again against its actual input below.
            output_budget = raise_output_budget(
                output_budget, turn_floor, available=manager.context_window - budget_overhead - safety - 1,
            )
            output_budget = limits.limit_output(output_budget)
            input_limit = manager.input_limit(output_budget)
            if budget_overhead + output_budget + safety >= manager.context_window:
                raise ContextCompactionError(
                    "系统提示、工具定义和输出预留已超过上下文安全预算；"
                    "压缩对话无法解决，请减少工具或输出上限，或选择更大窗口的模型")
            async for ev in agent._maybe_auto_compact(
                state, messages, budget_request, tool_defs, full_input, input_limit,
                budget_overhead=budget_overhead, project_messages=self._project_messages,
            ):
                yield ev
            messages = state.compact_messages
            reuse_budget = state.reuse_budget
        else:
            messages = conv.messages()

        if final_round:
            tool_defs = []
        if reuse_budget and budget_request is not None:
            request = budget_request
        else:
            request = self._assemble(messages)
            full_input = self._estimate(request)
        self.request = request
        self.full_input = full_input
        self.tool_defs = tool_defs
        self.messages = messages
        self.turn_floor = turn_floor

    async def _apply_limits(self) -> AsyncGenerator[Event, None]:
        agent, state = self.agent, self.state
        conv, mode, completion = state.conv, state.mode, state.completion
        iteration, final_round = self.iteration, self.final_round
        request, messages, full_input = self.request, self.messages, self.full_input
        turn_floor, limits = self.turn_floor, state.budget.limits
        context_window = (
            agent.context_manager.context_window
            if agent.context_manager is not None
            else int(getattr(agent.provider, 'context_window', 0) or 0)
        )
        safety = safety_margin(context_window) if context_window > 0 else 0
        current_budget = int(request.max_output_tokens or getattr(agent.provider, '_max_output_tokens', 0) or 0)
        reserve = (
            raise_output_budget(
                current_budget, turn_floor,
                available=context_window - full_input - safety,
            )
            if context_window > 0 else current_budget
        )
        output_budget = limits.limit_output(max(current_budget, reserve))
        if getattr(agent.provider, "_explicit_output_budget", False):
            output_budget = min(output_budget, agent.provider._max_output_tokens)
        thinking_cap = limits.max_thinking_tokens_per_request
        if state.budget.closing and limits.task_wall_budget_s is not None:
            thinking_cap = min(thinking_cap, 2_048) if thinking_cap is not None else 2_048
        if (thinking_cap is not None and limits.max_output_tokens_per_request is None
                and getattr(agent.provider, '_reasoning_active', False) and not supports_thinking_budget(agent.provider)):
            # Only a user-configured or closing cap should reduce shared output up front.
            soft_cap = max(2_048, thinking_cap + 2_048)
            output_budget = min(output_budget, soft_cap) if output_budget > 0 else soft_cap
        if context_window > 0 and full_input + output_budget + safety >= context_window and agent.context_manager is not None:
            # Last-resort Layer-1 pressure spill when active-turn tool results overflow
            # a small window before Layer-2 has any earlier history to summarize.
            pressure_messages, extra_spilled = await agent.context_manager.aprepare_messages_under_pressure(conv)
            if extra_spilled > 0:
                messages = pressure_messages
                request = self._assemble(messages)
                full_input = self._estimate(request)
                agent._trace.write('spill', count=extra_spilled, pressure=True)
                yield Event(
                    notice=f"上下文接近窗口上限，已压缩 {extra_spilled} 个工具结果以继续执行。",
                    notice_kind="spill",
                )
        if context_window > 0 and full_input + output_budget + safety >= context_window:
            remaining = context_window - full_input - safety - 1
            min_usable = min(output_budget, 2048) if output_budget > 0 else 2048
            if remaining < min_usable and agent.context_manager is not None and not state.skip_emergency_compaction and len(conv.history) >= 4:
                async for em_ev, next_messages, next_request, next_full_input in agent._emergency_compact_for_request(
                    conv, messages, request, self.tool_defs,
                    before_em=full_input, tokenizer=self.tokenizer, assemble_request=self._assemble,
                ):
                    messages, request, full_input = next_messages, next_request, next_full_input
                    yield em_ev
            if full_input + output_budget + safety >= context_window:
                remaining = context_window - full_input - safety - 1
                if remaining >= min_usable and remaining < output_budget:
                    request.max_output_tokens = remaining
                    output_budget = remaining
                    yield Event(
                        notice=f"当前上下文接近窗口上限，已将本轮输出上限临时调整为 {remaining:,} tokens 以继续对话。",
                        notice_kind="context",
                    )
                else:
                    raise ContextCompactionError(
                        f"完整请求预计需要 {full_input:,} 输入 tokens 和 {output_budget:,} 输出 tokens，"
                        "超过上下文安全预算；请减少工具、附件或输出上限，或选择更大窗口的模型")
        # Spilling or emergency compaction can replace the request.
        request.managed_retries = True
        request.routine_continuation = (
            iteration > 1 and state.progress.routine_success
            and not final_round and mode is PlanMode.NORMAL
            and state.turn_contract is None and not completion.ui.active
        )
        self.request = request
        self.full_input = full_input
        self.current_budget = current_budget
        self.output_budget = output_budget
        self.thinking_cap = thinking_cap
        self.safety = safety
        self.context_window = context_window

    def _finish(self) -> Event:
        agent, state = self.agent, self.state
        conv, mode, completion = state.conv, state.mode, state.completion
        request, limits = self.request, state.budget.limits
        output_budget, thinking_cap = self.output_budget, self.thinking_cap
        # Apply after all possible request rebuilds. Never lower a shared
        # output budget preemptively: a long write needs its full allowance.
        request.max_thinking_tokens = thinking_cap
        if (thinking_cap is None and output_budget > OUTPUT_BUDGET_CEILING
                and completion.ui.active and mode is PlanMode.NORMAL and not self.final_round
                and not completion.ui.changed and not completion.ui.game and not completion.ui.recreate
                and {'write', 'edit'} <= self.exposed and agent.origin == 'main'
                and not state.turn_contract and not agent._task_updates and agent.plan is None
                and not state.draft_redirected and not state.progress.read_succeeded
                and not state.budget.soft_due and state.active_response is not None
                and discovery_only(conv.history)):
            draft = DraftBudget(output_budget, state.budget.remaining_seconds, state.peak_thinking_units)
            state.active_response.draft_budget = draft
            agent._trace.write('draft_thinking_budget', iteration=self.iteration, review_after=draft.review_after)
        agent._trace.write('prepare', iteration=self.iteration,
                          duration_ms=round((time.perf_counter() - self.prepare_started) * 1000, 3),
                          estimated_input_tokens=self.full_input, output_reserve=output_budget)
        request.usage_by_category = usage_categories(
            request, conv, skill_text=self.active_block, estimated_total=self.full_input, tokenizer=self.tokenizer,
        )
        # Pressure spill and emergency compaction may have rebuilt the request.
        if output_budget != self.current_budget or limits.max_output_tokens_per_request is not None:
            request.max_output_tokens = output_budget
        state.request = request
        state.tool_defs = self.tool_defs
        state.active_block = self.active_block
        state.full_input = self.full_input
        state.output_budget = output_budget
        state.safety = self.safety
        return Event(usage_by_category=request.usage_by_category,
                    context_used=sum(request.usage_by_category.values()),
                    context_size=self.context_window)
