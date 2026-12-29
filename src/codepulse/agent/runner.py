"""ReAct Agent Loop：模型、工具结果和模型之间的有界事件循环。

同一个类同时承担主 Agent 与子 Agent（SubAgent）两种角色：

* 主 Agent 用 ``run``——交互式，一轮一轮等用户输入，事件通过异步生成器交给界面。
* 子 Agent 用 ``run_to_completion``——非交互式，任务直接注入，模型不再调工具即
  结束，返回最后一条 assistant 文本。它内部复用 ``run``，所以 Hook、权限判定、
  上下文压缩在子 Agent 里同样生效，不存在两套循环逻辑。

子 Agent 的差异集中在构造参数：公共规则后的角色职责、更小的模型、
自己的权限模式与 ``dont_ask`` 兜底、被过滤过的工具集（``allowed_tools`` /
``denied_tools``），以及 ``origin`` 标记——它决定嵌套调用能否被拦下。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import weakref
from contextlib import aclosing
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncGenerator, Callable
from collections.abc import Awaitable, Sequence

from ..conversation import Conversation
from ..compact import ContextManager, SessionRuntime, new_session_runtime
from ..compact.token import estimate_request
_DEFAULT_ESTIMATE_REQUEST = estimate_request
from ..hook import DispatchResult, Engine as HookEngine, Event as HookEvent, ExecutionResult, SubagentAction, is_blocking, parse_subagent_decision
from ..llm import ImageBlock, Message, Provider, Request, ToolCallComplete, ToolResultBlock
from ..llm.output import OutputContract, infer_output_contract
from ..permission.models import APPROVAL_TTL_SECONDS, PermissionMode
from ..prompt import build_system_prompt, compose_role_prompt, plan_reminder, reply_reminder, system_reminder
from ..prompt.scoped import ScopedInstructions
from ..tool import Registry
from ..tool.ask_user import MAX_QUESTION_CHAIN, asked_rounds_in_chain
from .pending_question import pending_choice
from .continuation_guard import (
    MAX_PREMATURE_STOP_RECOVERIES,
    continuation_nudge_reminder,
    detect_premature_stop,
    read_only_wrap_up,
    is_continuation_request,
    is_status_check_request,
    pending_file_verification,
)
from ..toolnames import canonical_tool_name
from ..permission import PermissionEngine, PermissionPrompt
from ..permission.scope import TaskScope, scope_for_turn
if TYPE_CHECKING:  # pragma: no cover
    from .decision import Clarification
    from .spec_check import Constraint
    from ..execution import ExecutionJournal
    from ..filehistory import FileHistory
    from ..verification import CompletionTracker
from .events import Phase as Phase
from .progress import StallPolicy, ToolProgress
from .runner_helpers import (
    _TurnRunState,
    cancel_tool_results,
    extract_final_text,
    forward_subagent_event,
    is_synthetic_text,
    record_turn_usage,
    result_code_from_content,
    save_assistant_turn,
)
from .runner_phases import _AgentPhasesMixin
from .runner_stream import _AgentStreamMixin
from .runner_tools import _AgentToolsMixin
from .budget import TurnBudget, TurnLimits
from .tool_loading import DISCOVERY_NAME, ToolLoading, select_tool_loading_mode
from .explicit_steps import FirstProbe
from .repair_guard import RepairGuard
from .plan import PlanDoc, PlanStore
from .spec_check import audit as audit_spec, checklist_reminder, extract_turn_constraints, snapshot_workspace_files
from ..skills import ActiveSkills
from .steering import SteeringInbox, SteerResult, wrap_steering_content
from ..request_trace import TurnTrace
from ..work_updates import WorkUpdates

from .types import (
    CANCELLED_NOTICE,
    CLARIFICATION_REJECTIONS,
    EMPTY_REPLY_NOTICE,
    MAX_ITERATIONS,
    MAX_PARALLEL_TOOLS,
    MAX_UNKNOWN_TOOL_ROUNDS,
    NO_PROGRESS_NOTICE,
    PLAN_REMINDER_INTERVAL,
    TURN_LIMIT_NOTICE,
    UNKNOWN_TOOL_NOTICE,
    AgentOptions,
    AgentRuntime,
    ApprovalUpgrader,
    Event,
    MaxTurnsReached,
    Origin,
    PlanMode,
    _CAPABILITY_TOOLS,
    _Response,
)

class Agent(_AgentStreamMixin, _AgentToolsMixin, _AgentPhasesMixin):
    """执行有界 ReAct 循环，并把每个可观察状态转成事件。"""

    def __init__(self, provider: Provider, registry: Registry, system: str | None = None, *, version: str = "", cwd: str | None = None, max_iterations: int = MAX_ITERATIONS, max_unknown_tool_rounds: int = MAX_UNKNOWN_TOOL_ROUNDS, permission_engine: PermissionEngine | None = None, permission_prompt: PermissionPrompt | None = None, context_runtime: SessionRuntime | None = None, on_loop_complete: Callable[[Conversation], None] | None = None, file_history: FileHistory | None = None,
                            active_skills: ActiveSkills | None = None, allowed_tools: list[str] | None = None, hook_engine: HookEngine | None = None, system_prompt: str | None = None, max_turns: int = 0, permission_mode: PermissionMode | None = None, dont_ask: bool = False, approval_upgrader: ApprovalUpgrader | None = None, denied_tools: list[str] | None = None, origin: Origin = "main", notification_fn: Callable[[], list[str]] | None = None,
                            tool_filter: Callable[[str], bool] | None = None, max_parallel_tools: int = MAX_PARALLEL_TOOLS, summary_provider: Provider | None = None, output_contract: OutputContract | None = None, reply_review_provider: Provider | None = None, turn_limits: TurnLimits | None = None, stall_policy: StallPolicy | None = None, tool_loading: str | None = None,
                            include_environment: bool = True,
                            options: AgentOptions | None = None, runtime: AgentRuntime | None = None) -> None:
        if options is not None:
            defaults = AgentOptions()
            if options.version != defaults.version:
                version = options.version
            if options.cwd is not None:
                cwd = options.cwd
            if options.max_iterations != defaults.max_iterations:
                max_iterations = options.max_iterations
            if options.max_unknown_tool_rounds != defaults.max_unknown_tool_rounds:
                max_unknown_tool_rounds = options.max_unknown_tool_rounds
            if options.max_turns != defaults.max_turns:
                max_turns = options.max_turns
            if options.permission_mode is not None:
                permission_mode = options.permission_mode
            if options.dont_ask != defaults.dont_ask:
                dont_ask = options.dont_ask
            if options.origin != defaults.origin:
                origin = options.origin
            if options.allowed_tools is not None:
                allowed_tools = options.allowed_tools
            if options.denied_tools is not None:
                denied_tools = options.denied_tools
            if options.max_parallel_tools != defaults.max_parallel_tools:
                max_parallel_tools = options.max_parallel_tools
            if options.output_contract is not None:
                output_contract = options.output_contract
            if options.turn_limits is not None:
                turn_limits = options.turn_limits
            if options.stall_policy is not None:
                stall_policy = options.stall_policy
            if options.tool_loading is not None:
                tool_loading = options.tool_loading
            if options.include_environment != defaults.include_environment:
                include_environment = options.include_environment
        if runtime is not None:
            if runtime.permission_engine is not None:
                permission_engine = runtime.permission_engine
            if runtime.permission_prompt is not None:
                permission_prompt = runtime.permission_prompt
            if runtime.context_runtime is not None:
                context_runtime = runtime.context_runtime
            if runtime.on_loop_complete is not None:
                on_loop_complete = runtime.on_loop_complete
            if runtime.file_history is not None:
                file_history = runtime.file_history
            if runtime.active_skills is not None:
                active_skills = runtime.active_skills
            if runtime.hook_engine is not None:
                hook_engine = runtime.hook_engine
            if runtime.approval_upgrader is not None:
                approval_upgrader = runtime.approval_upgrader
            if runtime.notification_fn is not None:
                notification_fn = runtime.notification_fn
            if runtime.tool_filter is not None:
                tool_filter = runtime.tool_filter
            if runtime.summary_provider is not None:
                summary_provider = runtime.summary_provider
            if runtime.reply_review_provider is not None:
                reply_review_provider = runtime.reply_review_provider
        self.provider = provider
        self.include_environment = bool(include_environment)
        self.stop_after_tool_batch = bool(options and options.stop_after_tool_batch)
        explicit_loading = tool_loading if tool_loading is not None else os.getenv('CODEPULSE_TOOL_LOADING')
        if explicit_loading is not None and explicit_loading not in {'full', 'adaptive', 'guided'}:
            raise ValueError('tool_loading must be full, adaptive or guided')
        self._tool_loading: ToolLoading | None = None
        self._mcp_warm_tasks: set[asyncio.Task[None]] = set()
        self._base_request_overhead = 0
        self._current_messages_tokens = 0
        self._repair_guard = RepairGuard('', str(cwd or registry.cwd), tool_names=registry.names())
        self._input_failures: dict[str, str] = {}
        self._untrusted_directive_seen = False
        self._spec_baseline: frozenset[Path] | None = None
        self.turn_limits = turn_limits or TurnLimits.from_env()
        self.approval_ttl_seconds = options.approval_ttl_seconds if options is not None else APPROVAL_TTL_SECONDS
        self.budget: TurnBudget | None = None
        self.permission_unavailable: list[tuple[str, str]] = []
        self.stall_policy = stall_policy
        self.reply_review_provider = reply_review_provider if origin == 'main' else None
        self.reply_review_status = 'disabled'
        self.reply_review_elapsed_ms = 0.0
        self.reply_calibration_status = 'disabled'
        self.reply_calibration_elapsed_ms = 0.0
        self.output_contract = output_contract
        self.registry = registry
        # system_prompt 与既有的 system 同义，供 SubAgent 按角色定义注入系统提示。
        if system_prompt or system:
            self.system = system_prompt or system or ''
        else:
            from ..memory.context_trust import prompt_instructions
            self.system = build_system_prompt(instructions=prompt_instructions(cwd or registry.cwd))
        self.version = version
        self.cwd = cwd or str(registry.cwd)
        self._project_rules = ScopedInstructions(self.cwd)
        # max_turns 与 max_iterations 同义：子 Agent 用角色定义里的轮数上限。
        self.max_iterations = max(1, max_turns if max_turns > 0 else max_iterations)
        self.max_unknown_tool_rounds = max(1, max_unknown_tool_rounds)
        self.max_parallel_tools = max(1, max_parallel_tools)
        # 默认构造也要共享工具层的沙箱：引擎会从规则里载入 additionalDirectories
        # 并写进 sandbox.extra_roots，工具层若拿着另一个实例就看不到这些目录，
        # 于是"引擎判项目内、工具层判项目外"，受信任目录静默失效。
        self.permission_engine = permission_engine or PermissionEngine(
            self.cwd, sandbox=getattr(registry, "sandbox", None)
        )
        if permission_mode is not None:
            self.permission_engine.set_mode(permission_mode)
        self.permission_mode = permission_mode
        # 子 Agent 的 dontAsk：规则与沙箱都判过之后，Ask 一律拒绝——不询问不等于默认授权。
        self.dont_ask = dont_ask
        self.approval_upgrader = approval_upgrader
        self.origin = origin
        self.notification_fn = notification_fn
        self.dynamic_context_fn: Callable[[], str] | None = None
        self.tool_filter = tool_filter
        self._sync_permission_tools()
        self.permission_prompt = permission_prompt
        self.on_loop_complete = on_loop_complete
        self.pending_clarification: Clarification | None = None
        self.trace_context: dict[str, object] = {}
        self.turn_id = ''
        self._trace_iteration: int = 0
        self.execution_journal: ExecutionJournal | None = None
        self._owns_execution_journal: bool = False
        self._owns_provider: bool = False
        from .context import current_caller
        caller = current_caller()
        if caller is not None and getattr(caller[0], 'execution_journal', None) is not None:
            from ..execution import ExecutionJournal
            if self.cwd == caller[0].cwd:
                self.execution_journal = caller[0].execution_journal
            else:
                self.execution_journal = ExecutionJournal(self.cwd)
                self._owns_execution_journal = True
        if self.execution_journal is not None:
            from ..execution import reconcile_on_startup
            reconcile_on_startup(self.execution_journal)
        self.execution_id = ''
        self.resume_execution_id = ''
        self.completion_report: dict[str, object] = {}
        self._task_goal = ''
        self._first_probe: FirstProbe | None = None
        self._task_updates: list[str] = []
        self._checkpoint_failure: RuntimeError | None = None
        # 交付前规格回查：上一轮核对出的未满足项，和本轮是否已用过那次修补机会。
        self.spec_violations: list[str] = []
        self._spec_note = ''
        self._truthfulness_note = ''
        self._spec_repair_used = False
        self._ui_recovery_note = ''
        # 半途停顿自动续跑：避免模型做完一部分就发纯文本询问“要不要继续”或预告“下一步我先……”。
        self._continuation_recoveries = 0
        self._continuation_at = -1
        self._unfinished_reason = ''
        self._continuation_note = ''
        self._initial_continuation_note = ''
        self._user_continued = False
        # 引导消息（Steer）：owner 归因到当前执行 ID，日志与恢复可按轮归档；
        # 使用 weakref 避免 SteeringInbox ↔ Agent 自引用环延迟释放 OS 句柄。
        agent_ref = weakref.ref(self)

        def _persist_steering(text: str, **payload: Any) -> str:
            agent = agent_ref()
            return "" if agent is None else agent._record_steering(text, **payload)

        def _steering_owner() -> str:
            agent = agent_ref()
            return "" if agent is None else agent.execution_id

        self.steering = SteeringInbox(_persist_steering, owner=_steering_owner)
        # 本轮内已注入的插话身份集合：只有这些消息在模型输入投影里带包装。
        self._injected_steering: set[str] = set()
        # 本轮的插话中止记录（工具名）：补充到达时正在跑的步骤被中止，下一次请求
        # 要带上「哪一步被补充打断」，否则模型会以为那一步只是没做。
        self._steering_interrupted: list[str] = []
        # 生成中途被补充叫停（流已断开、没有 StreamEnd）：请求收尾处按「没收尾」处理。
        self._steering_cut_stream: bool = False
        self._execute_accepts_validate: tuple[object, bool] | None = None
        self._strict_schema_valid: dict[tuple[str, int], tuple[dict[str, Any], bool]] = {}
        self._recovered_results: dict[str, dict[str, Any]] = {}
        self._uncertain_calls: set[str] = set()
        self._uncertain_browser_opens: set[str] = set()
        self._nonzero_exit_runs: set[str] = set()
        self._nonzero_exit_workspace_snapshot: dict[str, tuple[int, int]] | None = None
        self._retryable_tool_errors: set[str] = set()
        self._workspace_mutated: bool = False
        self._browser_was_closed = False
        self._deferred_replace_version: int | None = None
        self._subagent_host: Any = None
        self._project_backend: Any = None
        self.file_history = file_history
        # 本轮任务范围契约（文档任务才激活）；每轮 _run 开头重设。
        self.turn_scope: TaskScope | None = None
        # 激活的 Skill（duck 类型：实现 activate/clear/snapshot 即可，见 skills.active）。
        self.active_skills = active_skills
        # allowedTools 非空时工具清单按白名单收窄（fork 模式的渐进式披露）；
        # 常规角色默认保留系统工具。独立 Skill 另用 tool_filter 限制在显式声明范围内。
        # 旧工具名（bash / read_file…）先归一化：老的角色定义与 Skill 仍然可用。
        self.allowed_tools = None if allowed_tools is None else [canonical_tool_name(name) for name in allowed_tools if name]
        # 显式剔除名单：系统工具会绕过白名单，后台子 Agent 靠它拿掉任务元工具。
        self.denied_tools = frozenset(canonical_tool_name(name) for name in (denied_tools or []) if name)
        # 能力门槛：openai-compat 等端点缺省不声明 vision，此时 read_image 即使
        # 注册在案也不暴露、不执行。反过来，主模型已明确声明 vision 且 read_image
        # 可用时隐藏 review_ui：自己就能亲眼看截图，不该再把图转交给配置里的其他
        # 视觉模型（既多花一次请求又丢上下文）。capabilities 缺失（老式第三方
        # provider）视为未知而不是「确定不支持」，保持原有兼容性。
        capabilities = getattr(provider, "capabilities", None)
        denied_by_cap = {
            name for name, capability in _CAPABILITY_TOOLS.items()
            if capabilities is not None and capability not in capabilities
        }
        if (capabilities is not None and "vision" in capabilities
                and registry.get("read_image") is not None):
            denied_by_cap.add("review_ui")
        self.capability_denied_tools = frozenset(denied_by_cap)
        # Child agents can have different windows and authorized registries.
        # Only an explicit override is inherited, never an automatic decision.
        self.tool_loading_override = explicit_loading
        self.tool_loading = explicit_loading or select_tool_loading_mode(
            self._available_tool_definitions(PlanMode.NORMAL), int(getattr(provider, 'context_window', 0) or 0),
        )
        self._tool_loading = ToolLoading() if self.tool_loading != 'full' else None
        # Hook 引擎：为 None 时所有 dispatchHook 调用都是空操作，Agent 行为与
        # 未安装 Hook 系统时完全一致（测试与 fork 子 Agent 都走这条路径）。
        if isinstance(hook_engine, HookEngine) and getattr(getattr(registry, "sandbox", None), "root_only", False):
            hook_engine = hook_engine.for_worktree()
        self.hook_engine = hook_engine
        if hook_engine is not None and not self.is_subagent and hasattr(hook_engine, "set_subagent_runner"):
            hook_agent_ref = weakref.ref(self)

            async def _hook_subagent_proxy(
                action: SubagentAction,
                payload: dict[str, Any],
                timeout: float,
                blocking: bool,
            ) -> ExecutionResult:
                agent = hook_agent_ref()
                if agent is None:
                    return ExecutionResult(error="agent已释放")
                return await agent._run_hook_subagent(action, payload, timeout, blocking)

            hook_engine.set_subagent_runner(_hook_subagent_proxy)
        session_runtime = context_runtime or new_session_runtime(self.cwd)
        session_runtime.hook_engine = hook_engine
        self.context_manager = ContextManager(provider, session_runtime, summary_provider=summary_provider)
        self.plan_store = PlanStore(session_runtime.root, session_runtime.session_id)
        self.plan: PlanDoc | None = None

    @property
    def is_subagent(self) -> bool:
        return self.origin != "main"

    def permission_note(self) -> str:
        if not self.permission_unavailable:
            return ""
        first_tool = self.permission_unavailable[0][0]
        count = len(self.permission_unavailable)
        if count == 1:
            return f"1 个操作因需要授权未执行：{first_tool}"
        return f"{count} 个操作因需要授权未执行：{first_tool} 等"

    def steer(self, text: str, *, images: Sequence[ImageBlock] = (), attachment_context: str = '') -> SteerResult:
        """Accept trusted UI input for the next safe boundary, never tool text.

        返回结构化结果：reason='idle' 表示本轮已结束（inbox 已关闭），
        reason='invalid' 表示内容不合格或持久化失败；owner_execution_id
        绑定当前执行，供调用方与日志归因。
        """
        return self.steering.submit(text, images=images, attachment_context=attachment_context)

    def unsteer(self, identity: str) -> bool:
        import sqlite3
        try:
            reject = self.execution_journal.reject_steering if self.execution_journal is not None else None
            return self.steering.withdraw(identity, reject)
        except (OSError, sqlite3.Error):
            logging.getLogger(__name__).warning('补充消息撤回失败，保留条目', exc_info=True)
            return False

    def _record_steering(self, text: str, **payload: Any) -> str:
        from uuid import uuid4
        import sqlite3
        if self.execution_journal is None:
            return uuid4().hex
        if not self.execution_id:
            return ''
        try:
            return self.execution_journal.accept_steering(self.execution_id, text, **payload)
        except (OSError, sqlite3.Error):
            logging.getLogger(__name__).warning('补充消息未能持久化，保留输入草稿', exc_info=True)
            return ''

    def _persist_steering(self, conv: Conversation, *, checkpoint: bool = True) -> bool:
        # No await between taking accepted input and persisting it. Pending
        # messages must pass the hook before any provider can see them.
        entries = self.steering.drain_entries()
        for entry in entries:
            conv.add_user(entry.text, images=list(entry.images), attachment_context=entry.attachment_context,
                          turn_status='steering_pending', steering_id=entry.identity)
        if checkpoint and entries and self.execution_journal is not None and self.execution_id:
            self.execution_journal.checkpoint(self.execution_id, conv.messages())
        return any(message.turn_status == 'steering_pending' for message in conv.history)

    async def _apersist_steering(self, conv: Conversation) -> bool:
        entries_had_new = bool(self.steering.pending)
        has_pending = self._persist_steering(conv, checkpoint=False)
        if entries_had_new and self.execution_journal is not None and self.execution_id:
            await asyncio.to_thread(self.execution_journal.checkpoint, self.execution_id, conv.messages())
        return has_pending

    async def _consume_steering(self, conv: Conversation, *, injected: bool = False) -> list[Event]:
        """消费缓冲区里的插话并逐条过 Hook 审查。

        injected=True 表示这是轮内注入（iteration > 1）：该消息在模型输入投影里
        会被包成 system-reminder，而不是当成新的用户轮。轮首消费的插话是本轮
        开场消息（含上轮遗留的 pending），保持原文不包装。
        """
        events = []
        await self._apersist_steering(conv)
        while True:
            pending = next(((i, message) for i, message in enumerate(conv.history)
                            if message.role == 'user' and message.turn_status == 'steering_pending'), None)
            if pending is None:
                break
            index, message = pending
            text = message.content
            decision = await self._dispatch_hook(HookEvent.USER_PROMPT_SUBMIT, prompt=text)
            history = conv.messages()
            if decision.blocked:
                if message.steering_id and self.execution_journal is not None:
                    await asyncio.to_thread(self.execution_journal.reject_steering, message.steering_id)
                del history[index]
                await asyncio.to_thread(conv.replace_messages, history)
                events.append(Event(notice='补充要求被策略拦截：' + text + '\n' + decision.blocked_result(),
                                    notice_kind='steering', steering_id=message.steering_id))
                continue
            await asyncio.to_thread(conv.patch_message, index, turn_status='')
            if injected and message.steering_id:
                self._injected_steering.add(message.steering_id)
            events.append(Event(user_message=text, user_history_index=index, steering_id=message.steering_id))
            self._task_updates.append(text)
            self._task_updates = self._task_updates[-8:]
            if self._first_probe and not (is_continuation_request(text) or is_status_check_request(text)):
                self._first_probe = None
            self._repair_guard.authorize(text)
            if self.turn_scope is not None and self.turn_scope.active:
                self.turn_scope.allow_from_text(text, self.cwd)
        if events and self.execution_journal is not None and self.execution_id:
            await asyncio.to_thread(self.execution_journal.checkpoint, self.execution_id, conv.messages())
        if any(event.user_message for event in events):
            reminders = [
                '用户在执行过程中补充了消息。先读懂这条消息再动手：它通常是对当前做法的补充或修正。'
                '结合原任务、已完成步骤和最新要求继续。询问进度时简短回答并继续原任务；'
                '修改要求时只调整受影响步骤。只有用户明确取消或替换目标时才放弃原任务，'
                '不重做已完成的操作；权限边界不变。',
                '补充若推翻了前文的结论或已产出的内容（文件、数据、判断、说法），以它为准：'
                '先说明改变了什么，再修正受影响的部分；与它冲突的旧做法一律作废，不要沿用。']
            if self._steering_interrupted:
                steps = '、'.join(dict.fromkeys(self._steering_interrupted))
                reminders.append(f'补充到达时正在执行的 {steps} 已中止，可能留下不完整结果；'
                                 '继续前先核实它留下的状态（文件内容、进程、部分输出），再决定重做还是一边修一边继续。')
                self._steering_interrupted.clear()
            self.context_manager.runtime.append_reminders(reminders)
        return events

    def _project_steering_input(self, messages: list[Message]) -> list[Message]:
        """请求投影（三产物分离）：只给模型看的引导包装，绝不落历史。

        本轮内注入的插话（_injected_steering）在发给模型前包成
        `<system-reminder data-role="message-queue">`，历史与 UI 始终是原文。
        未变化的 Message 原样共享，不做多余克隆。
        """
        if not self._injected_steering:
            return messages
        projected = []
        changed = False
        for message in messages:
            if (message.role == 'user' and message.content and message.steering_id
                    and message.steering_id in self._injected_steering):
                projected.append(replace(message, content=wrap_steering_content(message.content)))
                changed = True
            else:
                projected.append(message)
        return projected if changed else messages

    # ── Hook 接入───────────────────────────────────────

    def _hook_payload(self, event: HookEvent, **extra: Any) -> dict[str, Any]:
        payload = {
            "event": event.value,
            "session_id": self.context_manager.runtime.session_id,
            "cwd": self.cwd,
            "mode": self.permission_engine.mode if self.permission_engine is not None else "default",
        }
        if "tool_input" in extra:
            extra["tool_input"] = deepcopy(extra["tool_input"])
        payload.update(extra)
        if self.is_subagent:
            payload["is_subagent"] = True
        return payload

    async def _run_hook_subagent(
        self,
        action: SubagentAction,
        payload: dict[str, Any],
        timeout: float,
        blocking: bool,
    ) -> ExecutionResult:
        """Execute a bounded, read-only review subagent for a ``subagent`` hook rule."""
        return await run_hook_subagent(
            provider=self.provider,
            registry=self.registry,
            cwd=self.cwd,
            action=action,
            payload=payload,
            timeout=timeout,
            blocking=blocking,
            system_prompt=self.system,
            permission_engine=self.permission_engine,
            summary_provider=self.context_manager.summary_provider,
            is_subagent=self.is_subagent or payload.get("is_subagent") is True,
        )

    async def _dispatch_hook(
        self,
        event: HookEvent,
        *,
        before_approval: bool | None = None,
        **extra: Any,
    ) -> DispatchResult:
        """派发一个生命周期事件；prompt 动作的文本进入下一轮 reminder 队列。

        Hook 是辅助机制：任何意外都在这里被吞掉并记日志，绝不中断 Agent 主流程
        （asyncio.CancelledError 除外，取消必须继续传播）。唯一的例外是拦截类
        事件（PreToolUse / UserPromptSubmit）：引擎连一次判定都没能返回时按
        「拦住」处理——否决是这两个事件的语义，一次内部异常不该等于静默放行。
        """
        engine = self.hook_engine
        if engine is None:
            return DispatchResult()
        try:
            payload = self._hook_payload(event, **extra)
            if before_approval is not None:
                result: DispatchResult = await engine.dispatch(event, payload, before_approval=before_approval)
            else:
                result = await engine.dispatch(event, payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.getLogger(__name__).warning("hook dispatch failed: %s", exc, exc_info=True)
            if is_blocking(event):
                return DispatchResult(
                    blocked=True,
                    reason=f"拦截类 Hook 未能完成判定，已按拒绝处理：{type(exc).__name__}: {exc}",
                    hook_name="<dispatch>",
                )
            return DispatchResult()
        if result.injected_prompts:
            self.context_manager.runtime.append_reminders(result.injected_prompts)
        return result

    def _build_reminder(self, mode: PlanMode, iteration: int) -> str:
        parts: list[str] = []
        if mode is PlanMode.PLAN:
            parts.append(plan_reminder(iteration == 1 or (iteration - 1) % PLAN_REMINDER_INTERVAL == 0))
        # Hook 注入的提醒排在 plan reminder 之后，取走即清空——它只对紧接着的
        # 那次请求有效，不入持久对话历史。
        parts.extend(system_reminder(text) for text in self.context_manager.runtime.take_reminders())
        # The full policy remains in the stable prefix. Refresh the concise
        # output reminder only in legacy mode; slim/minimal avoid repeating it.
        from ..harness_profile import is_legacy
        if is_legacy() and (iteration - 1) % PLAN_REMINDER_INTERVAL == 0:
            parts.append(reply_reminder())
        return "\n\n".join(parts)

    @staticmethod
    def _last_user_text(conv: Conversation) -> str:
        return next((m.content for m in reversed(conv.history)
                     if m.role == "user" and not m.tool_results and m.content
                     and m.turn_status != 'steering_pending'), "")

    def _spec_constraints(self) -> list[Constraint]:
        """本轮生效的限制型约束：原始目标加后续补充，按出现顺序去重。

        只在交付点调用（不逐轮调用）：抽取本身很便宜，但约束一旦进了每轮请求
        就会变成又一段固定开销，与上下文预算的目标冲突。
        """
        return extract_turn_constraints(self._task_goal, self._task_updates)

    def _spec_audit(self, answer: str, artifacts: list[str]) -> list[str]:
        constraints = self._spec_constraints()
        violations = (audit_spec(constraints, answer, project=self.cwd, artifacts=artifacts,
                                 baseline=self._spec_baseline) if constraints else [])
        if self._first_probe and not self._first_probe.attempted:
            violations.append('用户指定的首个原样只读试调尚未取得结果')
        return violations

    def _scope_notice(self) -> str:
        """回合结束时如实汇报范围外的操作。

        范围契约只把操作降级为「请你确认」，不会静默放行也不会静默撤销，所以这里
        报的是本次尝试的次数——用户据此决定是否用检查点撤回。没有尝试就不打扰。
        """
        scope = self.turn_scope
        if scope is None or not scope.blocked:
            return ''
        items = list(scope.blocked.values())
        self._trace.write('task_scope', reason=scope.reason,
                          blocked=items[:20], count=len(items))
        shown = '；'.join(items[:3])
        more = f' 等 {len(items)} 项' if len(items) > 3 else ''
        return (f'本轮有 {len(items)} 次操作超出文档任务范围，已在确认框单独说明：{shown}{more}。'
                '如果你只要补文档，可以用检查点把这些改动撤回。')

    def _save(self, conv: Conversation, response: _Response, *, turn_status: str = '', turn_error: str = '',
              completion_report: dict[str, object] | None = None) -> None:
        save_assistant_turn(
            conv,
            response,
            turn_status=turn_status,
            turn_error=turn_error,
            completion_report=completion_report,
            execution_id=str(getattr(self, "execution_id", "") or ""),
        )

    def _usage(self, conv: Conversation, response: _Response, request: Request) -> None:
        provider = getattr(self, "provider", None)
        ctx_win = (
            getattr(self.context_manager, "context_window", 0)
            if self.context_manager is not None
            else getattr(provider, "context_window", 0)
        )
        record_turn_usage(
            conv,
            response,
            request,
            model=str(getattr(provider, "model", "") or ""),
            provider=str(getattr(provider, "name", "") or ""),
            window_tokens=int(ctx_win or 0),
            tokenizer=self.context_manager._tokenizer() if self.context_manager is not None else None,
        )

    @staticmethod
    def _cancel_results(calls: list[ToolCallComplete], notice: str = CANCELLED_NOTICE, code: str = "cancelled") -> list[ToolResultBlock]:
        return cancel_tool_results(calls, notice, code)

    def _repair_cancelled_history(self, conv: Conversation, response: _Response | None, saved: bool, pending_calls: list[ToolCallComplete], completed: list[ToolResultBlock] | None = None, *, notice: str = CANCELLED_NOTICE, code: str = "cancelled", status: str = "cancelled", defer_replace: bool = False) -> list[Message] | None:
        """取消时补齐 assistant/tool-result 配对，避免下一轮请求失效。"""
        if response is not None and not saved:
            if response.calls:
                valid_calls: list[ToolCallComplete] = []
                seen_ids: set[str] = set()
                for call in response.calls:
                    if not call.tool_id or call.tool_id in seen_ids:
                        continue
                    seen_ids.add(call.tool_id)
                    valid_calls.append(call)
                if len(valid_calls) != len(response.calls):
                    response = replace(response, calls=valid_calls)
            if response.calls:
                self._save(conv, response)
                pending_calls = response.calls
            elif response.text:
                conv.add_assistant(response.text, turn_status=status)
        if pending_calls:
            dedup_pending: list[ToolCallComplete] = []
            seen_pending: set[str] = set()
            for call in pending_calls:
                if not call.tool_id or call.tool_id in seen_pending:
                    continue
                seen_pending.add(call.tool_id)
                dedup_pending.append(call)
            pending_calls = dedup_pending
        if pending_calls:
            if not conv.history or conv.history[-1].role == "assistant":
                completed = completed or []
                done_ids = {result.tool_use_id for result in completed}
                available = {result.tool_use_id: result for result in
                             completed + self._cancel_results([call for call in pending_calls if call.tool_id not in done_ids], notice, code)}
                conv.add_tool_results([available[call.tool_id] for call in pending_calls])
            if conv.history and conv.history[-1].role == "user":
                conv.add_assistant(notice)
        elif not conv.history or conv.history[-1].role == "user":
            conv.add_assistant(notice)
        if conv.history and conv.history[-1].role == "assistant" and conv.history[-1].turn_status != status:
            if defer_replace:
                with conv._lock:
                    history = conv.messages()
                    self._deferred_replace_version = conv.version
                history[-1] = replace(history[-1], turn_status=status)
                return history
            conv.patch_message(-1, turn_status=status)
        return None

    async def run(self, conv: Conversation, mode: PlanMode = PlanMode.NORMAL) -> AsyncGenerator[Event, None]:
        budget = TurnBudget(self.turn_limits)
        self.budget = budget
        terminal = None
        self._checkpoint_failure = None
        # Never leave a timeout active across yield: it would cancel UI work in
        # the consumer's task. Cancellation still drains tools and repairs history.
        try:
            async with aclosing(self._run(conv, mode, budget)) as events:
                while True:
                    try:
                        if budget.exhausted:
                            event = await anext(events)
                        else:
                            async with asyncio.timeout_at(budget.deadline) as scope:
                                budget.scope = scope
                                event = await anext(events)
                    except StopAsyncIteration:
                        break
                    if event.done or event.err is not None:
                        # Drain through the epilogue before publishing a terminal
                        # frame. Closing after done must never cancel a commit.
                        budget.exhausted = True
                        terminal = event
                    else:
                        yield event
            if self._checkpoint_failure is not None:
                yield Event(done=True, err=self._checkpoint_failure, outcome='failed',
                            stop_reason='persistence_failed', task_status='partial')
            elif terminal is not None:
                if terminal.outcome == 'answered' and terminal.task_status:
                    from ..verification import task_status
                    terminal = replace(terminal, task_status=task_status(self.completion_report))
                yield terminal
        finally:
            self.budget = None

    def _reset_turn_state(self, conv: Conversation) -> None:
        self.permission_unavailable.clear()
        self._project_rules.begin_turn()
        self.steering.open()
        self._tool_loading = ToolLoading() if self.tool_loading != 'full' else None
        self._task_goal = self._last_user_text(conv)
        if self._tool_loading is not None:
            self._tool_loading.restore(conv.history, self._available_tool_definitions(PlanMode.NORMAL), goal=self._task_goal)
        self._decision_guard = ''
        self._decision_warned = False
        self._lookup_warned = False
        self._first_probe = None
        self._user_continued = is_continuation_request(self._task_goal)
        if not self._user_continued:
            self._repair_guard = RepairGuard(self._task_goal, self.cwd, tool_names=self.registry.names())
        self._truthfulness_note = ''
        self._task_updates = []
        self._turn_output_floor = 0
        self._input_failures = {}
        self._untrusted_directive_seen = False
        self._injected_steering = set()
        self._steering_interrupted = []
        self._workspace_mutated = False
        self._browser_was_closed = False
        self._uncertain_calls.clear()
        self._uncertain_browser_opens.clear()
        self._nonzero_exit_runs.clear()
        self._nonzero_exit_workspace_snapshot = None
        self._retryable_tool_errors.clear()
        self._recovered_results.clear()
        self.permission_engine.reset_turn_denials()
        # 生成期被补充叫停的标记：由 `_stream_until_steering` 置位，请求收尾处消费。
        self._steering_cut_stream = False
        self.reply_review_status = 'disabled'
        self.reply_review_elapsed_ms = 0.0
        self.reply_calibration_status = 'disabled'
        self.reply_calibration_elapsed_ms = 0.0
        # 本轮任务范围：文档任务只允许写出文档，模式（含完全访问）不再等于范围无限。
        # 每轮按当轮原话重设，上一轮的围栏不会遗留到下一个任务。
        self.turn_scope = scope_for_turn(self._task_goal, self.cwd)
        self.permission_engine.set_scope(self.turn_scope)
        # 回答提问继续任务时，把追问预算送到模型眼前的决策点上：提示词它可能不重读，
        # 但这句 reminder 在下一次请求里一定出现。能定的都自己定，别把机会浪费掉。
        rounds = asked_rounds_in_chain(conv.history)
        if rounds:
            left = MAX_QUESTION_CHAIN - rounds
            if left > 0:
                budget_note = (f'本任务已向用户追问 {rounds} 次（上限 {MAX_QUESTION_CHAIN} 次）。'
                               f'剩下的不确定项能定的都自己定并说明假设；再追问最多还有 {left} 次机会。')
            else:
                budget_note = (f'本任务已向用户追问 {MAX_QUESTION_CHAIN} 次，达到上限。'
                               '常规不确定项一律按现有信息选合理默认值继续并说明假设，'
                               '再调用 ask_user 只会被打回（高危不可逆二次确认及需用户本人登录/验证交接除外）。')
            self.context_manager.runtime.append_reminders([budget_note])

    def _init_turn_trace(self) -> TurnTrace:
        from uuid import uuid4

        turn_id = self.turn_id or uuid4().hex
        self.turn_id = turn_id
        session_id = str(getattr(getattr(self.context_manager, 'runtime', None), 'session_id', '') or '')
        ctx = self.trace_context if isinstance(self.trace_context, dict) else {}
        trace = TurnTrace(
            self.context_manager.runtime.session_dir,
            turn_id=turn_id,
            provider=getattr(self.provider, 'name', ''),
            model=self.provider.model,
            origin=self.origin,
            context=ctx,
            metrics_directory=self.context_manager.runtime.root / '.codepulse' / 'metrics' / 'turns',
            session_id=session_id,
            trace_id=str(ctx.get('trace_id') or ''),
            parent_turn_id=str(ctx.get('parent_turn_id') or ''),
            parent_session_id=str(ctx.get('parent_session_id') or ''),
            parent_execution_id=str(ctx.get('parent_execution_id') or ''),
        )
        startup = ctx.get('startup')
        if isinstance(startup, dict):
            trace.write('startup', **{name: value for name, value in startup.items()
                        if name in {'mcp_reused', 'http_reused', 'mcp_connect_ms', 'provider_prepare_ms', 'duration_ms'}
                        and isinstance(value, (int, float, bool))})
        return trace

    def _seed_completion_goal(self, conv: Conversation, completion: CompletionTracker) -> None:
        last_text = self._last_user_text(conv)
        completion.ui.request(last_text)
        # Design guide injection stays turn-local; UI acceptance verification still inherits across follow-ups.
        self._turn_ui_guides = (completion.ui.active, completion.ui.graphics, completion.ui.game)
        if not completion.ui.active:
            # 续聊（如"那你接着呀""做的太烂了""再改改"）往往不含"网页游戏/前端"关键词；
            # 向前追溯本会话历史用户请求以继承 UI/游戏验收口径。若本轮并未修改 UI 文件，
            # UIQuality.changed 为 False，不会对纯问答误触发验收。
            for previous in reversed(conv.messages()[:-1]):
                if previous.role == 'user' and previous.content and not previous.tool_results:
                    completion.ui.request(previous.content)
                    if completion.ui.active:
                        break

    async def _handle_no_tool_response(
        self,
        state: _TurnRunState,
        iteration: int,
        final_round: bool,
    ) -> AsyncGenerator[Event, None]:
        """Handle a text-only response: premature-stop recovery, UI/spec repair, review, and turn finalization."""
        assert state.active_response is not None and state.request is not None
        active_response, request, conv = state.active_response, state.request, state.conv
        completion = state.completion
        state.continue_loop = False
        state.finished = False
        reviewed = self._reply_review_active() and state.turn_contract is None
        if state.turn_contract is None and active_response.text:
            from .reply_review import collapse_stitched_duplicate_draft, strip_leaked_system_reminders, verbatim_reply
            from .runner_stream import strip_leaked_tool_markup
            user_texts = [m.content for m in conv.history if m.role == 'user' and not m.tool_results and m.content]
            original_text = active_response.text
            cleaned_text = strip_leaked_system_reminders(original_text, user_texts=user_texts)
            if cleaned_text != original_text and self._trace is not None:
                self._trace.write(
                    'leaked_system_reminder_stripped',
                    iteration=iteration,
                    removed_chars=len(original_text) - len(cleaned_text),
                )
            dsml_stripped = strip_leaked_tool_markup(cleaned_text, user_text=self._last_user_text(conv))
            if dsml_stripped != cleaned_text:
                if self._trace is not None:
                    self._trace.write(
                        'leaked_tool_markup_stripped',
                        iteration=iteration,
                        removed_chars=len(cleaned_text) - len(dsml_stripped),
                    )
                cleaned_text = dsml_stripped
            if reviewed and cleaned_text and not verbatim_reply(request.messages):
                collapsed = collapse_stitched_duplicate_draft(cleaned_text)
                if collapsed is not None:
                    cleaned_text = collapsed
            if cleaned_text != original_text:
                active_response.text = cleaned_text
                if active_response.end is not None:
                    active_response.end = replace(active_response.end, response_items=[])
                streamed_prefix = original_text[:active_response.visible_chars]
                if active_response.visible_chars > 0 and not cleaned_text.startswith(streamed_prefix):
                    active_response.visible_chars = 0
                    yield Event(reset_text=True)
                    if not reviewed and cleaned_text:
                        active_response.visible_chars = len(cleaned_text)
                        yield Event(text=cleaned_text)
                        yield Event(text_done=True)
        report = completion.assessment()
        # A status check or "continue" doesn't replace the active assignment.
        goal = next((update for update in reversed(self._task_updates)
                     if not is_continuation_request(update) and not is_status_check_request(update)), self._task_goal)
        edit_available = any(tool['name'] == 'edit' for tool in request.tools)
        domain_tools = tuple(
            str(tool['name']) for tool in request.tools
            if tool['name'] != DISCOVERY_NAME
            and not str(tool['name']).startswith('mcp__')
            and not self.registry.is_builtin_tool(str(tool['name']))
        )
        domain_tools_called = bool(domain_tools) and any(
            op.get('tool') in domain_tools for op in (report.get('operations') or ())
        )
        from ..harness_profile import is_legacy, is_minimal
        refused = active_response.end is not None and active_response.end.stop_reason == 'refusal'
        can_ask = (not refused and not self.is_subagent and not self.dont_ask and state.turn_contract is None
                   and self._tool_allowed('ask_user') and (not self.tool_filter or self.tool_filter('ask_user')))
        skip_repair = refused or (can_ask and pending_choice(active_response.text, user_text=goal) is not None)
        if (not state.quantitative_review_used and not final_round and not skip_repair
                and not self._task_updates and not self.steering.pending and state.turn_contract is None
                and state.mode is PlanMode.NORMAL and iteration < self.max_iterations
                and not state.budget.closing and (state.quantity_checkpoint or self._decision_guard)):
            from .decision_evidence import review_quantities
            note = review_quantities(active_response.text, state.quantity_checkpoint, self._decision_guard)
            if note:
                state.quantitative_review_used = True
                self._truthfulness_note = note
                if self._trace is not None:
                    self._trace.write('quantitative_review', iteration=iteration)
                state.response_saved = True
                for ev in self._reset_for_repair_retry(conv, active_response, request, '正在复核数量与推导依据。'):
                    yield ev
                state.continue_loop = True
                return
        premature = (
            None
            if (is_minimal() or state.turn_contract is not None or state.mode is not PlanMode.NORMAL
                or skip_repair)
            else detect_premature_stop(
                active_response.text,
                had_tools=state.progress.completed > 0,
                user_continued=is_continuation_request(goal),
                goal=goal,
                has_unfinished_plan=bool(
                    self.plan is not None and any(step.status != 'completed' for step in self.plan.steps)
                ),
                is_blocked=report['status'] == 'needs_attention',
                has_missing_target=bool(self._repair_guard.missing),
                inspected_only=(
                    not self._workspace_mutated and not report['failed_operations'] and not report['delivery']
                    and edit_available and state.progress.read_succeeded
                ),
                single_edit=self._workspace_mutated and len(report['delivery'].get('artifacts', ())) == 1,
                allow_implicit_review=(
                    edit_available and not report['failed_operations'] and not report['checks']
                    and not self._input_failures and not self.steering.pending
                ),
                pending_file_check=(
                    any(tool['name'] == 'verify_task' for tool in request.tools)
                    and pending_file_verification(goal, report)
                ),
                available_domain_tools=domain_tools,
                domain_tools_called=domain_tools_called,
            )
        )
        self._unfinished_reason = ''
        if (premature is not None and not final_round and iteration < self.max_iterations
                and self._continuation_recoveries < MAX_PREMATURE_STOP_RECOVERIES
                and (premature.reason != 'uninvoked_domain_tool' or not self._continuation_recoveries)
                and (premature.reason not in {'inspect_gap', 'partial_edit'} or (is_legacy() and not self._continuation_recoveries))
                and (premature.reason not in {'unfinished_execution', 'unfinished_read_only', 'requested_verification'}
                     or self._continuation_at != state.progress.completed)):
            self._continuation_recoveries += 1
            self._continuation_at = state.progress.completed
            self._continuation_note = continuation_nudge_reminder(premature)
            self._trace.write('premature_stop_recovered', iteration=iteration,
                              reason=premature.reason, attempt=self._continuation_recoveries)
            state.response_saved = True
            for ev in self._reset_for_repair_retry(conv, active_response, request, '正在继续完成剩余步骤。'):
                yield ev
            state.continue_loop = True
            return
        missing_ui = completion.ui.assessment()['missing']
        ui_needs_retest = is_legacy() or (completion.ui.tested_revision != completion.ui.revision)
        if (not is_minimal() and not skip_repair and ui_needs_retest and completion.ui.can_trigger_recovery()
                and state.turn_contract is None
                and state.mode is PlanMode.NORMAL and iteration < self.max_iterations):
            completion.ui.mark_recovery_triggered()
            self._ui_recovery_note = (
                f'【本次收尾被验收闸门拦截（第 {completion.ui.recovery_attempts} 次，不是陈旧提醒）】\n'
                '刚刚实时核查的缺失项：' + '；'.join(missing_ui) + '\n'
                '请先补齐对应检查（重跑 ui_test / 查看截图 / 调用 verify_task）；'
                '若确因环境限制无法补齐，请明确说明真实阻塞项，不要忽略本次拦截直接宣布全部完成。'
            )
            if self._trace is not None:
                self._trace.write(
                    'ui_recovery_triggered',
                    iteration=iteration,
                    attempt=completion.ui.recovery_attempts,
                    missing=missing_ui,
                    position=completion.ui.position,
                )
            state.response_saved = True
            for ev in self._reset_for_repair_retry(
                conv, active_response, request, '正在补充交互成品验收：' + '；'.join(missing_ui) + '。',
            ):
                yield ev
            state.continue_loop = True
            return
        artifacts = list((report.get('delivery') or {}).get('artifacts') or [])
        violations = (
            []
            if (state.turn_contract is not None or skip_repair)
            else await asyncio.to_thread(self._spec_audit, active_response.text, artifacts)
        )
        self.spec_violations = violations
        if (not is_minimal() and violations and not skip_repair and not self._spec_repair_used and not final_round
                and state.turn_contract is None
                and state.mode is PlanMode.NORMAL and iteration < self.max_iterations):
            self._spec_repair_used = True
            if self._trace is not None:
                self._trace.write(
                    'spec_repair_triggered',
                    iteration=iteration,
                    violation_count=len(violations),
                )
            self._spec_note = (checklist_reminder(self._spec_constraints())
                               + '\n已核对出未满足项（本地实测，不是推测）：'
                               + json.dumps(violations, ensure_ascii=False)
                               + '\n按限制修正成品或正文后重新交付；不要解释核对过程本身。')
            state.response_saved = True
            for ev in self._reset_for_repair_retry(conv, active_response, request, '正在按交付前的规格核对补齐。'):
                yield ev
            state.continue_loop = True
            return
        if reviewed:
            from ..prompt.projection import is_builtin_system_prompt
            if (not is_minimal() and not skip_repair
                    and state.mode is PlanMode.NORMAL
                    and is_builtin_system_prompt(self.system)):
                async for ev in self._run_reply_calibration(
                    request, active_response, iteration, skip_max_items=not is_minimal() and bool(violations),
                ):
                    yield ev
            async for ev in self._run_reply_review(request, active_response, iteration):
                yield ev
        from ..verification import detect_false_completion_claim
        false_claim = (
            None
            if (state.turn_contract is not None or skip_repair or state.mode is not PlanMode.NORMAL)
            else detect_false_completion_claim(active_response.text, report)
        )
        if false_claim is not None:
            claimed_phrase, failed_tools = false_claim
            failed_list = '、'.join(failed_tools[:4])
            if (not is_minimal() and not final_round and iteration < self.max_iterations
                    and not state.truthfulness_repair_used):
                state.truthfulness_repair_used = True
                if self._trace is not None:
                    self._trace.write(
                        'truthfulness_repair_triggered',
                        iteration=iteration,
                        claimed=claimed_phrase,
                        failed_tools=failed_tools,
                    )
                self._truthfulness_note = (
                    f'【真实性核对拦截】你的草稿开头出现了“{claimed_phrase}”这类全局完成表述，'
                    f'但本轮仍有未解决的失败操作：{failed_list}。'
                    '请立即重写最终汇报：开头必须明确说明任务为“部分完成 / 未全部完成”，'
                    '如实区分成功项与失败项及具体失败原因，严禁以“全部完成/均已完成”作为开头或总述。'
                )
                state.response_saved = True
                for ev in self._reset_for_repair_retry(
                    conv, active_response, request, '正在核对失败步骤并修正完成状态汇报。',
                ):
                    yield ev
                state.continue_loop = True
                return
            banner = f'注意：以下操作未成功（{failed_list}），当前为部分完成而非全部完成。\n\n'
            if not active_response.text.startswith('注意：以下操作未成功'):
                # A second false all-clear cannot be left in the delivered answer.
                corrected = active_response.text.replace(claimed_phrase, '部分完成', 1)
                active_response.text = banner + corrected
                if active_response.end is not None:
                    active_response.end = replace(active_response.end, response_items=[])
                if active_response.visible_chars > 0:
                    active_response.visible_chars = 0
                    yield Event(reset_text=True)
                    active_response.visible_chars = len(active_response.text)
                    yield Event(text=active_response.text)
                    if not reviewed:
                        yield Event(text_done=True)
        if (missing_ui and state.turn_contract is None
                and completion.ui.recovery_attempts > 0
                and completion.ui.position <= completion.ui._last_recovery_position
                and self._trace is not None):
            self._trace.write(
                'ui_recovery_ignored',
                iteration=iteration,
                attempts=completion.ui.recovery_attempts,
                missing=missing_ui,
            )
        if violations:
            remaining = await asyncio.to_thread(self._spec_audit, active_response.text, artifacts)
            self.spec_violations = remaining
            if remaining:
                yield Event(notice='规格核对：' + '；'.join(remaining) + '。',
                            notice_kind='verification')
        was_empty_reply = not active_response.text.strip()
        if was_empty_reply:
            active_response.text = EMPTY_REPLY_NOTICE
            yield Event(text=active_response.text)
        if reviewed:
            active_response.visible_chars = len(active_response.text)
            yield Event(text_done=True)
        if not final_round and not await asyncio.to_thread(self.steering.finish_if_empty):
            self._save(conv, active_response)
            self._usage(conv, active_response, request)
            state.response_saved = True
            yield Event(commit=True)
            state.continue_loop = True
            return
        if premature is not None:
            self._unfinished_reason = premature.reason
        self.completion_report = await asyncio.to_thread(self._assess_delivery, completion)
        self.completion_report['goal'] = {'original': self._task_goal, 'updates': self._task_updates}
        self.completion_report['pending_steering'] = 0
        waited = pending_choice(active_response.text, user_text=goal) if can_ask and not was_empty_reply else None
        from ..verification import completion_notice, should_save_report, task_status
        saved_report = self.completion_report if should_save_report(self.completion_report) else None
        self._save(
            conv,
            active_response,
            turn_status='failed' if was_empty_reply else ('needs_input' if waited else 'answered'),
            turn_error='empty_reply' if was_empty_reply else '',
            completion_report=saved_report,
        )
        self._usage(conv, active_response, request)
        state.response_saved = True
        persist_err = getattr(conv, 'persistence_error', None)
        if persist_err is not None:
            state.outcome = 'failed'
            state.termination_reason = 'persistence_failed'
            await self._dispatch_hook(HookEvent.STOP, iter=iteration, outcome=state.outcome)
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
            await self._dispatch_hook(HookEvent.STOP, iter=iteration, outcome=state.outcome)
            yield Event(done=True, outcome='failed', stop_reason='empty_reply')
            state.finished = True
            return
        if self.on_loop_complete is not None and active_response.end and active_response.end.stop_reason in {"stop", "end_turn"}:
            try:
                self.on_loop_complete(conv)
            except Exception:
                logging.getLogger(__name__).debug("loop complete callback failed", exc_info=True)
        if waited is not None:
            state.outcome = 'needs_input'
            state.termination_reason = 'needs_input'
            self.pending_clarification = waited
            await self._dispatch_hook(HookEvent.STOP, iter=iteration, outcome=state.outcome)
            yield Event(done=True, outcome=state.outcome, stop_reason='needs_input')
            state.finished = True
            return
        await self._dispatch_hook(HookEvent.STOP, iter=iteration)
        state.outcome = 'answered'
        resolved_stop_reason = (
            active_response.end.stop_reason
            if active_response.end and active_response.end.stop_reason
            else "end_turn"
        )
        state.termination_reason = resolved_stop_reason
        delivery = completion_notice(self.completion_report)
        if delivery:
            yield Event(notice=delivery, notice_kind='verification')
        scoped = self._scope_notice()
        if scoped:
            yield Event(notice=scoped, notice_kind='task_scope')
        yield Event(done=True, outcome=state.outcome, task_status=task_status(self.completion_report),
                    stop_reason=resolved_stop_reason)
        state.finished = True

    async def _run_tool_round_tail(self, state: _TurnRunState, iteration: int) -> AsyncGenerator[Event, None]:
        """Persist assistant tool calls, execute tool batch, and update loop-progress guards."""
        assert state.active_response is not None and state.request is not None
        conv, active_response, request = state.conv, state.active_response, state.request
        if active_response.text.strip():
            state.work_updates.observe(active_response.text)
        self._save(conv, active_response)
        self._usage(conv, active_response, request)
        state.response_saved = True
        state.pending_calls = list(active_response.calls)
        journal = self.execution_journal
        if state.journal_started and journal is not None:
            await asyncio.to_thread(journal.checkpoint, self.execution_id, conv.messages())
        yield Event(commit=True)
        results = state.completed_results
        batch_started = time.perf_counter()
        try:
            async with aclosing(self._execute_tool_batch(
                conv, state.mode, request, active_response, iteration, state.completion, results, state.journal_started,
            )) as batch_events:
                async for tool_event in batch_events:
                    yield tool_event
        finally:
            state.tool_batch_ms += (time.perf_counter() - batch_started) * 1000.0
        state.pending_calls = []
        rejected = next((code for code in (self._result_code(item.content) for item in results)
                         if code in CLARIFICATION_REJECTIONS), '')
        state.rejected_clarifications = state.rejected_clarifications + 1 if rejected else 0
        if state.rejected_clarifications >= 2:
            text = CLARIFICATION_REJECTIONS[rejected]
            conv.add_assistant(text, turn_status='blocked')
            state.outcome = 'blocked'
            state.termination_reason = 'clarification_limit'
            yield Event(text='\n\n' + text, done=True, outcome='blocked', stop_reason='clarification_limit')
            await self._dispatch_hook(HookEvent.STOP, iter=iteration, outcome='blocked')
            state.finished = True
            return
        if self.pending_clarification is not None:
            conv.add_assistant('', turn_status='needs_input')
            state.outcome = 'needs_input'
            state.termination_reason = 'needs_input'
            yield Event(done=True, outcome='needs_input', stop_reason='needs_input')
            await self._dispatch_hook(HookEvent.STOP, iter=iteration, outcome='needs_input')
            state.finished = True
            return
        all_unknown = bool(results) and all(item.is_error and self._result_code(item.content) == "unknown_tool" for item in results)
        state.unknown_rounds = state.unknown_rounds + 1 if all_unknown else 0
        if state.unknown_rounds >= self.max_unknown_tool_rounds:
            conv.add_assistant(UNKNOWN_TOOL_NOTICE, turn_status='blocked')
            await self._dispatch_hook(HookEvent.STOP, iter=iteration)
            state.outcome = 'blocked'
            state.termination_reason = 'unknown_tool_limit'
            yield Event(text=UNKNOWN_TOOL_NOTICE, done=True, outcome=state.outcome, stop_reason="unknown_tool_limit")
            state.finished = True
            return
        state.progress.observe(active_response.calls, results)
        if state.progress.stalled:
            state.stalled = True
            if self._trace is not None:
                self._trace.write(
                    'tool_progress_stalled',
                    iteration=iteration,
                    discovery_rounds=state.progress.discovery_rounds,
                    discovery_misses=state.progress.discovery_misses,
                    stale_rounds=state.progress.stale_rounds,
                    failure_rounds=state.progress.failure_rounds,
                    preview_failures=state.progress.preview_failures,
                    repeated_failures=state.progress.repeated_failures,
                    total_repeated_failures=state.progress.total_repeated_failures,
                    poll_rounds=state.progress.poll_rounds,
                    unedited_run_failures=state.progress.unedited_run_failures,
                    unedited_run_probes=state.progress.unedited_run_probes,
                )
            yield Event(notice=NO_PROGRESS_NOTICE)
        elif state.progress.warning_due:
            if self._trace is not None:
                self._trace.write(
                    'tool_progress_warning',
                    iteration=iteration,
                    stale_rounds=state.progress.stale_rounds,
                    failure_rounds=state.progress.failure_rounds,
                    preview_failures=state.progress.preview_failures,
                    repeated_failures=state.progress.repeated_failures,
                    total_repeated_failures=state.progress.total_repeated_failures,
                    poll_rounds=state.progress.poll_rounds,
                    unedited_run_failures=state.progress.unedited_run_failures,
                    unedited_run_probes=state.progress.unedited_run_probes,
                )
            self.context_manager.runtime.append_reminders([
                "连续多轮工具调用返回相同结果或相同报错，任务没有推进。不要只改命令写法重试同一错误；"
                "读取具体错误，核实 shell、环境变量作用域与启动方式后再修正。不要再重复相同目录/文件检查，"
                "利用已有结果实施下一步；如确实无法推进，说明具体阻碍。不要再次问好或重复承诺。"])
            yield Event(notice="检测到重复检查，正在要求模型调整执行步骤。")

    async def _run(self, conv: Conversation, mode: PlanMode, budget: TurnBudget) -> AsyncGenerator[Event, None]:
        self._sync_permission_tools()
        self._reset_turn_state(conv)
        self._turn_tool_ids = {call.tool_use_id for message in conv.history for call in message.tool_uses if call.tool_use_id}
        if self.permission_engine.mode == "plan":
            mode = PlanMode.PLAN
        from ..harness_profile import is_legacy
        if is_legacy() and mode is PlanMode.NORMAL and not self.resume_execution_id:
            probe = FirstProbe.parse(self._task_goal)
            if (probe and self.registry.is_read_only(probe.name) and self._tool_allowed(probe.name)
                    and (self.tool_filter is None or self.tool_filter(probe.name))):
                self._first_probe = probe
        self._trace_iteration = 0
        self.pending_clarification = None
        turn_contract = self.output_contract or infer_output_contract(self._last_user_text(conv))
        self.spec_violations = []
        self._spec_note = ''
        self._spec_repair_used = False
        self._ui_recovery_note = ''
        self._continuation_recoveries = 0
        self._continuation_at = -1
        self._unfinished_reason = ''
        self._continuation_note = self._initial_continuation_note
        self._initial_continuation_note = ''
        self._spec_baseline = (await asyncio.to_thread(snapshot_workspace_files, self.cwd)
                               if any(c.kind == 'forbid_ext' for c in self._spec_constraints())
                               else None)
        self._trace = self._init_turn_trace()
        self.context_manager._active_trace = self._trace
        from ..runtime_logging import bind_log_context
        self.completion_report = {}
        from ..verification import CompletionTracker
        state = _TurnRunState(
            conv=conv, mode=mode, budget=budget,
            completion=CompletionTracker(self.cwd),
            turn_contract=turn_contract,
            progress=ToolProgress(self.stall_policy),
            turn_started=time.perf_counter(),
            work_updates=WorkUpdates(self._task_goal),
        )
        with bind_log_context(
            trace_id=self._trace.trace_id,
            span_id=self._trace.span_id,
            turn_id=self._trace.turn_id,
            session_id=self._trace.session_id,
            execution_id=self.execution_id,
            parent_turn_id=self._trace.parent_turn_id,
        ):
            try:
                async for ev in self._setup_turn_plan_and_journal(state):
                    yield ev
                for iteration in range(1, self.max_iterations + 2):
                    prior_updates = len(self._task_updates)
                    async for ev in self._consume_iteration_steering(state, iteration):
                        yield ev
                    if len(self._task_updates) != prior_updates:
                        state.progress.reset_discovery()
                        state.stalled = state.progress.stalled
                    prepare_started = time.perf_counter()
                    self._trace_iteration = iteration
                    yield Event(iteration=iteration)
                    state.active_response = _Response()
                    state.response_saved = False
                    state.pending_calls = []
                    state.completed_results = []
                    if budget.reason == 'approval_budget_exhausted':
                        state.outcome = 'blocked'
                        state.termination_reason = 'approval_budget_exhausted'
                        yield Event(
                            notice='审批等待累计时间已超过上限，本轮已结束；未执行的操作尚未提交。',
                            notice_kind='execution_limit',
                            done=True,
                            outcome='blocked',
                            stop_reason='approval_budget_exhausted',
                        )
                        return
                    deadline_closing = budget.closing
                    if deadline_closing:
                        yield Event(notice='本轮接近时间上限，正在依据已有结果收尾。', notice_kind='execution_limit')
                    elif not budget.warned and budget.soft_due:
                        budget.warned = True
                        yield Event(notice='本轮已接近时间预算，正在优先收敛已有工作。', notice_kind='execution_limit')
                    final_round = state.stalled or deadline_closing or iteration > self.max_iterations
                    async with aclosing(self._prepare_iteration_request(state, iteration, final_round, prepare_started)) as prep_events:
                        async for ev in prep_events:
                            yield ev
                    state.prepare_ms += (time.perf_counter() - prepare_started) * 1000.0
                    stream_phase_started = time.perf_counter()
                    try:
                        async with aclosing(self._stream_iteration_with_retries(state, final_round)) as stream_events:
                            async for ev in stream_events:
                                yield ev
                    finally:
                        state.stream_ms += (time.perf_counter() - stream_phase_started) * 1000.0
                    if state.auto_compaction_transient and self.context_manager is not None and not self.context_manager.runtime.auto_compact.tripped():
                        state.skip_emergency_compaction = False
                        state.auto_compaction_transient = False
                    if self._steering_cut_stream:
                        self._steering_cut_stream = False
                        assert state.request is not None and state.active_response is not None
                        flushed, state.response_saved = self._flush_interrupted_response(
                            conv, state.active_response, state.request, iteration,
                            with_trace=True, pending_tools=state.pending_tools,
                        )
                        for ev in flushed:
                            yield ev
                        continue
                    if self.steering.pending and not final_round:
                        assert state.request is not None and state.active_response is not None
                        flushed, state.response_saved = self._flush_interrupted_response(
                            conv, state.active_response, state.request, iteration, with_trace=False,
                        )
                        for ev in flushed:
                            yield ev
                        continue
                    final_status = state.completion.assessment()['status']
                    verified_final = (
                        not state.stalled
                        and not state.active_response.calls
                        and (final_status == 'completed' or (final_status == 'answered' and (
                            iteration == 1 or (
                                not self.is_subagent and not deadline_closing and state.turn_contract is None
                                and not self._workspace_mutated and not self._input_failures
                                and state.progress.completed > 0 and not self._repair_guard.missing
                                and not self.steering.pending
                                and not (self.plan and any(step.status != 'completed' for step in self.plan.steps))
                                and read_only_wrap_up(self._last_user_text(conv), state.active_response.text)
                            )
                        )))
                    )
                    if final_round and not verified_final:
                        assert state.request is not None
                        if state.active_response is not None and state.turn_contract is None:
                            from .reply_review import strip_leaked_system_reminders
                            from .runner_stream import strip_leaked_tool_markup
                            user_texts = [m.content for m in conv.history if m.role == 'user' and not m.tool_results and m.content]
                            orig_final = state.active_response.text
                            cleaned_final = strip_leaked_system_reminders(orig_final, user_texts=user_texts)
                            dsml_stripped = strip_leaked_tool_markup(cleaned_final, user_text=self._last_user_text(conv))
                            if dsml_stripped != cleaned_final:
                                if self._trace is not None:
                                    self._trace.write(
                                        'leaked_tool_markup_stripped',
                                        iteration=iteration,
                                        removed_chars=len(cleaned_final) - len(dsml_stripped),
                                    )
                                cleaned_final = dsml_stripped
                            if cleaned_final != orig_final:
                                state.active_response.text = cleaned_final
                                if state.active_response.end is not None:
                                    state.active_response.end = replace(state.active_response.end, response_items=[])
                                if state.active_response.visible_chars > 0 and not cleaned_final.startswith(orig_final[:state.active_response.visible_chars]):
                                    state.active_response.visible_chars = 0
                                    yield Event(reset_text=True)
                            if state.active_response.visible_chars < len(state.active_response.text):
                                tail = state.active_response.text[state.active_response.visible_chars:]
                                state.active_response.visible_chars = len(state.active_response.text)
                                yield Event(text=tail)
                                yield Event(text_done=True)
                        state.termination_reason, done_event = self._apply_final_round_block(
                            conv, state.active_response, state.request,
                            deadline_closing=deadline_closing, stalled=state.stalled,
                        )
                        state.response_saved = True
                        await self._dispatch_hook(HookEvent.STOP, iter=iteration)
                        state.outcome = 'blocked'
                        yield done_event
                        return
                    if not state.active_response.calls:
                        async with aclosing(self._handle_no_tool_response(state, iteration, final_round)) as reply_events:
                            async for ev in reply_events:
                                yield ev
                        if state.continue_loop:
                            continue
                        if state.finished:
                            return
                    async with aclosing(self._run_tool_round_tail(state, iteration)) as tail_events:
                        async for ev in tail_events:
                            yield ev
                    if budget.reason == 'approval_budget_exhausted':
                        state.outcome = 'blocked'
                        state.termination_reason = 'approval_budget_exhausted'
                        yield Event(
                            notice='审批等待累计时间已超过上限，本轮已结束；未执行的操作尚未提交。',
                            notice_kind='execution_limit',
                            done=True,
                            outcome='blocked',
                            stop_reason='approval_budget_exhausted',
                        )
                        return
                    if state.finished:
                        return
                    if self.stop_after_tool_batch and state.active_response.calls:
                        # Headless callers consume the persisted results directly. A returned
                        # batch may contain errors and is not a verified final answer.
                        state.outcome = 'tools_returned'
                        state.termination_reason = 'tool_batch'
                        await self._dispatch_hook(HookEvent.STOP, iter=iteration, outcome=state.outcome)
                        yield Event(done=True, outcome=state.outcome, stop_reason=state.termination_reason)
                        return
            except asyncio.CancelledError:
                deadline = budget.timed_out
                budget.exhausted = deadline
                state.outcome = 'blocked' if deadline else 'interrupted'
                state.termination_reason = 'turn_deadline' if deadline else 'cancelled'
                if state.active_response is not None and not state.response_saved and state.turn_contract is None:
                    yield Event(text=state.active_response.text[state.active_response.visible_chars:])
                notice = TURN_LIMIT_NOTICE if deadline else CANCELLED_NOTICE
                replaced = self._repair_cancelled_history(
                    conv, state.active_response, state.response_saved, state.pending_calls, state.completed_results,
                    notice=notice, code='turn_deadline' if deadline else 'cancelled',
                    status='blocked' if deadline else 'cancelled', defer_replace=True,
                )
                if replaced is not None:
                    expected_version = getattr(self, "_deferred_replace_version", None)
                    self._deferred_replace_version = None
                    target_status = 'blocked' if deadline else 'cancelled'

                    async def _commit_cancelled_history() -> None:
                        if expected_version is not None:
                            applied = await asyncio.to_thread(
                                conv.compare_and_replace, replaced, expected_version=expected_version
                            )
                            if not applied:
                                latest = conv.messages()
                                if latest and latest[-1].role == "assistant" and latest[-1].turn_status != target_status:
                                    await asyncio.to_thread(conv.patch_message, -1, turn_status=target_status)
                        else:
                            await asyncio.to_thread(conv.replace_messages, replaced)

                    # Shield cancelled-history repair against a second cancel so we never
                    # leave dangling tool_use blocks without matching tool_results.
                    commit_task = asyncio.ensure_future(_commit_cancelled_history())
                    outer_cancel: asyncio.CancelledError | None = None
                    while not commit_task.done():
                        try:
                            await asyncio.shield(commit_task)
                        except asyncio.CancelledError as exc:
                            outer_cancel = exc
                    if outer_cancel is not None:
                        raise outer_cancel from None
                yield Event(text=notice, done=True, outcome=state.outcome,
                            stop_reason='turn_deadline' if deadline else 'cancelled',
                            notice_kind='execution_limit' if deadline else '')
            except GeneratorExit:
                state.outcome = 'interrupted'
                state.termination_reason = 'cancelled'
                self._repair_cancelled_history(
                    conv, state.active_response, state.response_saved, state.pending_calls, state.completed_results,
                )
                raise
            except Exception as exc:
                state.outcome = 'failed'
                if not state.termination_reason:
                    state.termination_reason = str(getattr(exc, 'error_code', '') or type(exc).__name__)
                for ev in await self._record_turn_error(
                    conv, exc, state.active_response, state.response_saved,
                    state.pending_calls, state.completed_results, state.turn_contract,
                ):
                    yield ev
                from ..secret_guard import redact

                safe_detail = redact(f"{type(exc).__name__}: {exc}")[0]
                await self._dispatch_hook(HookEvent.NOTIFICATION, kind="stream_error", detail=safe_detail)
                yield Event(err=exc, outcome='failed')
            finally:
                await self._finalize_turn_epilogue(
                    conv, state.completion, state.outcome, state.termination_reason,
                    state.turn_started, state.total_retries, state.journal_started, state.lease,
                    timings_state=state,
                )

    @staticmethod
    def _result_code(content: str) -> str:
        return result_code_from_content(content)

    # ── SubAgent 支持───────────────────────────────────

    def _run_capability_allowed(self) -> bool:
        if self.registry.get("run") is None:
            return False
        if "run" in self.denied_tools or "run" in self.capability_denied_tools:
            return False
        if self.allowed_tools is not None and "run" not in self.allowed_tools:
            return False
        if self.tool_filter is not None and not self.tool_filter("run"):
            return False
        return True

    def _tool_allowed(self, name: str) -> bool:
        if name in self.denied_tools or name in self.capability_denied_tools:
            return False
        if (
            name == "terminal_screenshot"
            and self.registry.is_builtin_tool("terminal_screenshot")
            and not self._run_capability_allowed()
        ):
            return False
        return ((name == DISCOVERY_NAME and self._tool_loading is not None and not self.registry.has_registered(name))
                or self.allowed_tools is None or name in self.allowed_tools or self.registry.is_system_tool(name))

    def _available_tool_definitions(self, mode: PlanMode) -> list[dict[str, Any]]:
        definitions = (self.registry.definitions_filtered(self.allowed_tools, read_only_only=mode is PlanMode.PLAN)
                       if self.allowed_tools is not None else self.registry.definitions(read_only_only=mode is PlanMode.PLAN))
        definitions = self._apply_denied(definitions)
        definitions = [d for d in definitions if self._tool_allowed(str(d['name']))]
        if self.tool_filter is not None:
            definitions = [d for d in definitions if self.tool_filter(str(d['name']))]
        if self.is_subagent:
            definitions = [d for d in definitions if d['name'] != 'ask_user']
        return sorted(definitions, key=lambda d: d['name'])

    def _discovery_allowed(self) -> bool:
        return (self._tool_loading is not None and not self.registry.has_registered(DISCOVERY_NAME)
                and self._tool_allowed(DISCOVERY_NAME)
                and (self.tool_filter is None or self.tool_filter(DISCOVERY_NAME)))

    def _tool_is_read_only(self, name: str) -> bool:
        return ((name == DISCOVERY_NAME and self._discovery_allowed())
                or self.registry.is_read_only(name))

    def _apply_denied(self, tool_defs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        denied = self.denied_tools | self.capability_denied_tools
        if not denied:
            return tool_defs
        return [item for item in tool_defs if str(item.get("name")) not in denied]

    @staticmethod
    def _is_synthetic(text: str) -> bool:
        """循环自己写的提示语（含带上限轮数的变体）不算模型产出的结果。"""
        return is_synthetic_text(text)

    @staticmethod
    def _final_text(conv: Conversation) -> str:
        """取最后一条「真实」assistant 文本；循环自己写的提示语不算结果。"""
        return extract_final_text(conv)

    @staticmethod
    def _forward_event(event: Event, queue: asyncio.Queue[Event]) -> None:
        """转发聚合与概览所需的事件：工具开始/结束、token 用量与实时上下文占用。"""
        forward_subagent_event(event, queue)

    async def run_to_completion(self, conv: Conversation, task: str = "", events: asyncio.Queue[Event] | None = None) -> str:
        """子 Agent 的「跑到底」执行：任务注入 → 循环 → 返回最终文本。

        复用主循环 ``run``，所以 Hook 派发、权限判定、上下文压缩的行为完全一致；
        收尾时只接受本轮已交付的回答。受阻、未验收或等待输入的任务不能向父任务
        返回成功，也不触发主对话专属的记忆提取回调。

        异常语义：出错抛原异常（交给 TaskManager 记 failed）；被取消抛
        ``CancelledError``；跑满轮次抛 ``MaxTurnsReached``（携带已产出的文本）。
        """
        if task:
            conv.add_user(task)
        stop_reason = ""
        terminal = None
        async with aclosing(self.run(conv, mode=PlanMode.NORMAL)) as stream:
            async for event in stream:
                if events is not None:
                    self._forward_event(event, events)
                if event.err is not None:
                    raise event.err
                if event.done:
                    terminal = event
                    stop_reason = event.stop_reason
        text = self._final_text(conv)
        if stop_reason == "cancelled":
            # run 把取消转成了终态事件，这里还原成取消，让 TaskManager 记 cancelled。
            raise asyncio.CancelledError()
        if stop_reason == "max_iterations":
            raise MaxTurnsReached(text)
        if stop_reason == "no_progress":
            raise RuntimeError(NO_PROGRESS_NOTICE + ('\n' + text if text else ''))
        if stop_reason == "empty_reply":
            from ..llm.errors import UpstreamError
            raise UpstreamError(EMPTY_REPLY_NOTICE)
        if terminal is None or terminal.outcome != 'answered' or terminal.task_status != 'completed':
            detail = terminal.task_status or terminal.outcome if terminal else 'missing_terminal'
            raise RuntimeError(f'子任务未交付（{detail}, {stop_reason}）' + ('\n' + text if text else ''))
        return text


async def run_hook_subagent(
    *,
    provider: Any,
    registry: Registry,
    cwd: str | Path,
    action: SubagentAction,
    payload: dict[str, Any],
    timeout: float,
    blocking: bool,
    system_prompt: str = "",
    permission_engine: PermissionEngine | None = None,
    summary_provider: Any = None,
    is_subagent: bool = False,
) -> ExecutionResult:
    """Execute a bounded, read-only review subagent for a ``subagent`` hook rule."""
    from ..conversation import Conversation
    from ..secret_guard import redact
    from ..subagent import load_catalog

    if is_subagent:
        return ExecutionResult(error="nested subagent hook is disallowed")
    if provider is None:
        return ExecutionResult(error="no provider configured for subagent hook")

    cwd_str = str(cwd)
    role_prompt = (
        "你是一个只读安全与规范审查子 Agent。仅使用只读工具核查上下文，禁止任何修改。\n"
        "最后必须输出一行 JSON 判定：{\"decision\": \"allow\" | \"block\", \"reason\": \"简明原因\"}。"
    )
    try:
        catalog = load_catalog(cwd_str)
        definition = catalog.resolve(action.agent_name)
        if definition is not None and definition.system_prompt:
            role_prompt = f"{definition.system_prompt}\n\n{role_prompt}"
    except Exception:
        pass

    from ..harness_profile import is_slim
    from ..prompt import compose_light_role_prompt

    base_system = system_prompt or build_system_prompt()
    try:
        review_system = (
            compose_light_role_prompt(role_prompt, source=f"hook:{action.agent_name}")
            if (is_slim() and not system_prompt)
            else compose_role_prompt(base_system, role_prompt, source=f"hook:{action.agent_name}")
        )
    except ValueError:
        review_system = base_system

    read_only_tools = ["read", "find", "search", "read_image", "git_status", "git_diff", "git_log"]
    user_dir = permission_engine.rules.user_dir if permission_engine is not None else None
    sandbox = permission_engine.sandbox if permission_engine is not None else None
    review_engine = PermissionEngine(
        cwd_str,
        mode="plan",
        user_dir=user_dir,
        sandbox=sandbox,
        parent=permission_engine,
    )
    reviewer = Agent(
        provider,
        registry,
        system_prompt=review_system,
        options=AgentOptions(
            cwd=cwd_str,
            max_turns=4,
            allowed_tools=read_only_tools,
            dont_ask=True,
            origin="definition",
            tool_loading="full",
        ),
        runtime=AgentRuntime(
            permission_engine=review_engine,
            hook_engine=None,
            summary_provider=summary_provider,
        ),
    )
    from .context import current_caller
    caller = current_caller()
    if caller is not None:
        parent_agent = caller[0]
        parent_trace = getattr(parent_agent, '_trace', None)
        parent_turn_id = str(getattr(parent_agent, 'turn_id', '') or getattr(parent_trace, 'turn_id', '') or '')
        parent_session_id = str(
            getattr(getattr(getattr(parent_agent, 'context_manager', None), 'runtime', None), 'session_id', '') or ''
        )
        parent_execution_id = str(getattr(parent_agent, 'execution_id', '') or '')
        trace_id = str(getattr(parent_trace, 'trace_id', '') or '') or parent_turn_id
        reviewer.trace_context.update({
            key: val
            for key, val in (
                ('trace_id', trace_id),
                ('parent_turn_id', parent_turn_id),
                ('parent_session_id', parent_session_id),
                ('parent_execution_id', parent_execution_id),
            )
            if val
        })
    safe_payload, _ = redact(json.dumps(payload, ensure_ascii=False, sort_keys=True)[:12000])
    review_task = (
        f"审查要求（来自 Hook 角色 {action.agent_name}）：\n{action.prompt}\n\n"
        f"事件负载：\n```json\n{safe_payload}\n```\n\n"
        "请先用只读工具核实必要上下文，最后严格输出 JSON：{\"decision\": \"allow\" 或 \"block\", \"reason\": \"...\"}。"
    )
    reply = await asyncio.wait_for(
        reviewer.run_to_completion(Conversation(), review_task),
        timeout=max(0.1, float(timeout)),
    )
    return parse_subagent_decision(reply, blocking=blocking)


def make_hook_subagent_runner(
    *,
    cwd: str | Path | Callable[[], str | Path],
    provider: Any = None,
    registry: Registry | None = None,
    system_prompt: str = "",
    permission_engine: PermissionEngine | None = None,
    summary_provider: Any = None,
    provider_getter: Callable[[], Any] | None = None,
    registry_getter: Callable[[], Registry | None] | None = None,
    system_getter: Callable[[], str] | None = None,
    permission_engine_getter: Callable[[], PermissionEngine | None] | None = None,
    summary_provider_getter: Callable[[], Any] | None = None,
    is_subagent: bool = False,
) -> Callable[[SubagentAction, dict[str, Any], float, bool], Awaitable[ExecutionResult]]:
    """Build a lazily-resolved subagent runner so Turn-1 hooks work before ``Agent(...)``."""

    async def _runner(
        action: SubagentAction,
        payload: dict[str, Any],
        timeout: float,
        blocking: bool,
    ) -> ExecutionResult:
        resolved_cwd = cwd() if callable(cwd) else cwd
        resolved_provider = provider_getter() if provider_getter is not None else provider
        resolved_registry = registry_getter() if registry_getter is not None else registry
        if resolved_registry is None:
            from ..tool import new_default_registry
            resolved_registry = new_default_registry(resolved_cwd)
        resolved_system = system_getter() if system_getter is not None else system_prompt
        resolved_perm = permission_engine_getter() if permission_engine_getter is not None else permission_engine
        resolved_summary = summary_provider_getter() if summary_provider_getter is not None else summary_provider
        return await run_hook_subagent(
            provider=resolved_provider,
            registry=resolved_registry,
            cwd=resolved_cwd,
            action=action,
            payload=payload,
            timeout=timeout,
            blocking=blocking,
            system_prompt=resolved_system,
            permission_engine=resolved_perm,
            summary_provider=resolved_summary,
            is_subagent=is_subagent or payload.get("is_subagent") is True,
        )

    return _runner
