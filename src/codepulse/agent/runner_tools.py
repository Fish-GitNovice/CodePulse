"""Tool discovery, permission resolution, and execution mixin for :class:`codepulse.agent.runner.Agent`.

Heavy batch scheduling, steering interruption, write read-back verification, and
workspace mutation tracking live in explicit composition collaborators
(:mod:`codepulse.agent.tool_executor` and :mod:`codepulse.agent.tool_verification`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Sequence
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from ..compact.budget import safety_margin
from ..compact.token import request_overhead
from ..conversation import Conversation
from ..hook import Event as HookEvent
from ..llm import Request, ToolCallComplete
from ..llm.tools import strict_schema, strip_optional_nulls
from ..mutations import mutation_history
from ..permission import FILE_TOOLS, PermissionDecision, PermissionRequest
from ..permission.models import (
    APPROVAL_TTL_SECONDS,
    DECISION_BATCH_UNAVAILABLE,
    DECISION_EXPIRED,
    DECISION_TOOL_UNAVAILABLE,
    DECISION_REUSE,
    DECISION_UNAVAILABLE,
)
from ..permission.sandbox import call_grants
from ..prompt import render_active_skills_block
from ..tool import Result
from .context import active_agent
from .events import ToolEvent
from .runner_helpers import collect_outside_grants, dynamic_tool_prompt_tokens
from .tool_executor import ToolBatchExecutor
from .tool_loading import DISCOVERY_DEFINITION, DISCOVERY_NAME
from .tool_verification import (
    MAX_SYNTAX_CHECK_BYTES,
    ToolExecutionPipeline,
    collect_arg_strings as _collect_arg_strings,
    snapshot_workspace_mtimes as _snapshot_workspace_mtimes,
    syntax_check_note as _syntax_check_note,
)
from .types import PlanMode

if TYPE_CHECKING:  # pragma: no cover
    from .decision_evidence import TableSource
    from ..compact import ContextManager
    from ..execution import ExecutionJournal
    from ..filehistory import FileHistory
    from ..permission import PermissionEngine, PermissionPrompt
    from ..prompt.scoped import ScopedInstructions
    from ..skills import ActiveSkills
    from ..tool import Registry
    from .budget import TurnLimits
    from .explicit_steps import FirstProbe
    from .repair_guard import RepairGuard
    from .steering import SteeringInbox
    from .tool_loading import ToolLoading
    from .types import ApprovalUpgrader


class _AgentToolsMixin:
    """Permission-gated tool execution, discovery, approval resolution, and delegation."""

    if TYPE_CHECKING:  # pragma: no cover
        registry: Registry
        permission_engine: PermissionEngine
        active_skills: ActiveSkills | None
        capability_denied_tools: frozenset[str]
        provider: Any
        _strict_schema_valid: dict[tuple[str, int], tuple[dict[str, Any], bool]]
        _repair_guard: RepairGuard
        _first_probe: FirstProbe | None
        _tool_loading: ToolLoading | None
        _task_updates: list[str]
        _decision_guard: str
        _decision_source: TableSource | None
        _decision_warned: bool
        _lookup_warned: bool
        _input_failures: dict[str, str]
        cwd: str
        system: str
        _untrusted_directive_seen: bool
        context_manager: ContextManager
        _base_request_overhead: int
        _current_messages_tokens: int
        _mcp_warm_tasks: set[asyncio.Task[None]]
        tool_filter: Callable[[str], bool] | None
        dont_ask: bool
        file_history: FileHistory | None
        steering: SteeringInbox
        _project_rules: ScopedInstructions
        execution_journal: ExecutionJournal | None
        execution_id: str
        _uncertain_calls: set[str]
        _browser_was_closed: bool
        pending_clarification: Any
        _recovered_results: dict[str, dict[str, Any]]
        _execute_accepts_validate: tuple[Any, bool] | None
        _nonzero_exit_runs: set[str]
        _probe_retries: set[str]
        _task_goal: str
        _nonzero_exit_workspace_snapshot: dict[str, tuple[int, int]] | None
        _workspace_mtime_snapshot_oversized: bool
        _retryable_tool_errors: set[str]
        _uncertain_browser_opens: set[str]
        _workspace_mutated: bool
        approval_upgrader: ApprovalUpgrader | None
        permission_prompt: PermissionPrompt | None
        hook_engine: Any
        turn_limits: TurnLimits
        approval_ttl_seconds: float
        budget: Any
        permission_unavailable: list[tuple[str, str]]
        max_parallel_tools: int
        _steering_interrupted: list[str]

        def _run_capability_allowed(self) -> bool: ...
        def _tool_allowed(self, name: str) -> bool: ...
        def _discovery_allowed(self) -> bool: ...
        async def _dispatch_hook(self, event: HookEvent, **kwargs: Any) -> Any: ...
        def _tool_is_read_only(self, name: str) -> bool: ...
        def _available_tool_definitions(self, mode: PlanMode) -> list[dict[str, Any]]: ...

    def _clear_read_cache(self, conv: Conversation | None = None) -> None:
        reader = self.registry.get("read")
        clear = getattr(reader, "clear_read_cache", None)
        if callable(clear):
            if conv is not None:
                try:
                    clear(conversation=conv)
                    return
                except TypeError:
                    pass
            clear()

    def _image_generation_ready(self) -> bool:
        tool = self.registry.get("generate_image")
        checker = getattr(tool, "is_configured", None)
        return bool(callable(checker) and checker())

    def _outside_grants(self, tool_name: str, arguments: dict[str, Any]) -> frozenset[str]:
        """引擎批准的项目外路径，作为一次性授权下发给工具层沙箱。"""
        return collect_outside_grants(self.permission_engine, tool_name, arguments)

    def _active_skill_block(self, *, frontend: bool = False, exposed: Collection[str] = (),
                            graphics: bool = False, game: bool = False,
                            documents: bool = False, spreadsheets: bool = False) -> str:
        entries: Sequence[Any] = []
        if self.active_skills is not None:
            entries = (self.active_skills.prompt_entries() if hasattr(self.active_skills, 'prompt_entries')
                       else self.active_skills.snapshot())
        wanted = (
            ([('frontend', 'frontend')] if frontend else [])
            + ([('game-2d', 'game-2d')] if game else [])
            + ([('graphics', 'graphics')] if graphics else [])
            + ([('documents', 'documents')] if documents else [])
            + ([('spreadsheets', 'spreadsheets')] if spreadsheets else [])
        )
        if wanted and 'load_skill' in exposed:
            loader = self.registry.get('load_skill')
            reference = getattr(loader, 'task_reference', None)
            candidates = list(entries)
            for name, _label in wanted:
                if not callable(reference):
                    break
                if any((entry.get('name') if isinstance(entry, dict) else entry[0]) == name
                       for entry in candidates):
                    continue
                if not self.permission_engine.check('load_skill', {'name': name}).allowed:
                    continue
                candidate = reference(name)
                if candidate is not None:
                    candidates.append(candidate)
            if len(candidates) > len(entries):
                try:
                    return render_active_skills_block(candidates)
                except ValueError:
                    pass
        return render_active_skills_block(entries)

    def _uses_strict_schema(self, name: str, schema: dict[str, Any]) -> bool:
        if not getattr(self.provider, 'strict_tools', False):
            return False
        key = (name, id(schema))
        cached = self._strict_schema_valid.get(key)
        if cached is not None and cached[0] is schema:
            return cached[1]
        try:
            strict_schema(schema)
            supported = True
        except ValueError:
            supported = False
        self._strict_schema_valid[key] = (schema, supported)
        return supported

    def _check_tool_access(self, call: ToolCallComplete) -> Result | None:
        if call.tool_name in self.capability_denied_tools:
            if call.tool_name == "review_ui":
                return Result(
                    "当前模型已声明图像输入能力，无需通过 review_ui 转交其他模型，请直接使用 read_image 亲自查看图片。",
                    True,
                    "review_ui_unnecessary",
                )
            return Result(
                f"当前模型未声明图像输入能力，{call.tool_name} 未执行；请改用支持视觉的模型后重试。",
                True,
                "vision_unavailable",
            )
        if not self._tool_allowed(call.tool_name):
            if call.tool_name == "terminal_screenshot" and not self._run_capability_allowed():
                return Result(
                    "当前环境已禁用或限制命令执行（run），terminal_screenshot 同步禁用，不得作为命令旁路使用。",
                    True,
                    "tool_filtered",
                )
            return Result("该工具不在当前 Agent 的允许工具范围内", True, "tool_filtered")
        if self.tool_filter is not None and not self.tool_filter(call.tool_name):
            return Result("该工具在当前团队或协调模式中不可用", True, "tool_filtered")
        if (self.registry.is_builtin_tool(call.tool_name)
                and call.tool_name in FILE_TOOLS and isinstance(call.arguments.get('path'), str)
                and '\x00' in call.arguments['path']):
            return Result("文件路径包含无效字符，未执行操作。", True, "invalid_path")
        return None

    async def _check_decision_guards(self, call: ToolCallComplete, conv: Conversation) -> Result | None:
        decision_guard = getattr(self, "_decision_guard", "")
        if (call.tool_name == "write" and self.registry.is_builtin_tool("write")
                and decision_guard and not getattr(self, "_decision_warned", False)
                and not self._task_updates and not self.steering.pending):
            from .decision_evidence import inconsistent_plan, source_current
            # A prior write in this same batch is not in conv.history yet.
            if not await source_current(self._decision_source, self.registry, conv):
                self._decision_guard = ""
            elif inconsistent_plan(decision_guard, call.arguments.get("content")):
                self._decision_warned = True
                return Result("未写入。候选顺序或完成时刻与本地计算不符。请逐项复核约束、顺序和时间后重新提交。",
                              True, "decision_mismatch", failed_before_mutation=True)
        if (call.tool_name == "write" and self.registry.is_builtin_tool("write")
                and not getattr(self, "_lookup_warned", True) and not self._task_updates
                and str(call.arguments.get("path", "")).lower().endswith((".tsv", ".csv"))):
            from .runner_helpers import decision_evidence_enabled
            if decision_evidence_enabled():
                from .decision_evidence import swapped_lookup
                if await asyncio.to_thread(swapped_lookup, conv.history[-40:], call.arguments.get("content"),
                                           registry=self.registry, conv=conv, cwd=self.cwd):
                    self._lookup_warned = True
                    return Result("未写入。输出列使用了映射表的关联键，未使用同名列对应的值。"
                                  "请核对关联关系、分组和汇总口径后重新提交。",
                                  True, "lookup_mismatch", failed_before_mutation=True)
        return None

    def _observe_tool_outcome(self, call: ToolCallComplete, result: Result) -> None:
        ToolExecutionPipeline(self).observe_tool_outcome(call, result)

    async def _execute_one(
        self,
        call: ToolCallComplete,
        mode: PlanMode,
        conv: Conversation,
        approval_lock: asyncio.Lock | None = None,
        *,
        on_complete: Callable[[ToolCallComplete, Result], None] | None = None,
        on_state: Callable[[ToolCallComplete, str], None] | None = None,
    ) -> Result:
        """PreToolUse → 权限判定与执行 → PostToolUse，工具级的两个 Hook 点都在这里。"""
        access_denial = self._check_tool_access(call)
        if access_denial is not None:
            return access_denial
        tool = self.registry.get(call.tool_name)
        schema = (tool.parameters if tool is not None else
                  DISCOVERY_DEFINITION['input_schema'] if call.tool_name == DISCOVERY_NAME and self._discovery_allowed() else None)
        try:
            if schema is not None and self._uses_strict_schema(call.tool_name, schema):
                call = replace(call, arguments=strip_optional_nulls(call.arguments, schema))
            if self.permission_engine is not None:
                call = replace(call, arguments=deepcopy(call.arguments))
        except RecursionError:
            return Result("工具参数嵌套层级过深，已拒绝执行。", True, "invalid_arguments")
        pre_decision: PermissionDecision | None = None
        if self.permission_engine is not None and call.tool_name != DISCOVERY_NAME and tool is not None:
            pre_decision = self.permission_engine.check(call.tool_name, call.arguments)
            if pre_decision.effect == "deny" and pre_decision.code != "invalid_arguments":
                self.permission_engine.record_denied_path(call.tool_name, call.arguments, decision=pre_decision)
                return Result(f"权限拒绝：{pre_decision.reason}", True, pre_decision.code)
        decision_denial = await self._check_decision_guards(call, conv)
        if decision_denial is not None:
            return decision_denial

        hook_rules = getattr(getattr(self, "hook_engine", None), "rules", ()) or ()
        has_deferred_pre = any(
            getattr(rule, "event", None) is HookEvent.PRE_TOOL_USE and not getattr(rule, "before_approval", True)
            for rule in hook_rules
        )
        has_before_pre = any(
            getattr(rule, "event", None) is HookEvent.PRE_TOOL_USE and getattr(rule, "before_approval", True)
            for rule in hook_rules
        )
        pre_hook_state = [False]
        if has_deferred_pre:
            if has_before_pre:
                blocked = await self._dispatch_hook(
                    HookEvent.PRE_TOOL_USE, before_approval=True,
                    tool_name=call.tool_name, tool_input=call.arguments,
                )
                pre_hook_state[0] = True
            else:
                from ..hook import DispatchResult
                blocked = DispatchResult()
        else:
            blocked = await self._dispatch_hook(HookEvent.PRE_TOOL_USE, tool_name=call.tool_name, tool_input=call.arguments)
            pre_hook_state[0] = True
        if blocked.blocked:
            result = Result(blocked.blocked_result(), True, "hook_blocked")
        else:
            precondition = (self._repair_guard.block(call.tool_name, call.arguments)
                            if not self._tool_is_read_only(call.tool_name)
                            and call.tool_name not in {'ask_user', 'update_plan'} else None)
            result = precondition if precondition is not None else await self._execute_call(
                call, mode, conv, approval_lock,
                on_state=on_state, pre_decision=pre_decision,
                deferred_pre_hook=has_deferred_pre, pre_hook_state=pre_hook_state,
            )
        self._observe_tool_outcome(call, result)
        if (not result.is_error and call.tool_name in {'write', 'edit'}
                and result.ui_probe is None and call.arguments.get('path')):
            from ..ui_quality import probe_published_file
            result.ui_probe = await probe_published_file(self.cwd, str(call.arguments['path']))
        if on_complete is not None:
            on_complete(call, result)
        if pre_hook_state[0]:
            await self._dispatch_hook(
                HookEvent.POST_TOOL_USE,
                tool_name=call.tool_name,
                tool_input=call.arguments,
                tool_result=result.content,
                is_error=result.is_error,
            )
        return result

    async def _execute_call(
        self,
        call: ToolCallComplete,
        mode: PlanMode,
        conv: Conversation,
        approval_lock: asyncio.Lock | None = None,
        *,
        on_state: Callable[..., None] | None = None,
        pre_decision: PermissionDecision | None = None,
        deferred_pre_hook: bool = False,
        pre_hook_state: list[bool] | None = None,
    ) -> Result:
        from contextlib import nullcontext
        from ..request_trace import active_trace

        backend = getattr(self, "_project_backend", None)
        subagent_host = getattr(self, "_subagent_host", None)
        host_ctx = (
            backend.bind_host(subagent_host)
            if backend is not None and subagent_host is not None and hasattr(backend, "bind_host")
            else nullcontext()
        )
        with active_agent(cast(Any, self), conv), active_trace(getattr(self, '_trace', None)), host_ctx:
            return await self._execute_guarded(
                call, mode, approval_lock,
                on_state=on_state, pre_decision=pre_decision,
                deferred_pre_hook=deferred_pre_hook, pre_hook_state=pre_hook_state,
            )

    def _would_exceed_tool_budget(self, available: list[dict[str, Any]]) -> bool:
        """Check whether newly selected tool schemas would exhaust the safe window."""
        if self.context_manager is None or self._tool_loading is None:
            return False
        selected, directory = self._tool_loading.select(available)
        tokenizer = self.context_manager._tokenizer()
        tools_overhead = request_overhead(Request(tools=selected), tokenizer=tokenizer)
        directory_overhead = math.ceil(len(directory.encode('utf-8')) / 3) if directory else 0
        selected_names = {str(item.get('name') or '') for item in selected}
        guidance_overhead = dynamic_tool_prompt_tokens(
            self.system,
            selected_names,
            getattr(self.provider, 'capabilities', None),
            tokenizer,
        )
        output_budget = self.turn_limits.limit_output(int(getattr(self.provider, '_max_output_tokens', 0) or 0))
        safety = safety_margin(self.context_manager.context_window)
        return (self._current_messages_tokens + self._base_request_overhead + directory_overhead
                + guidance_overhead + tools_overhead + output_budget + safety >= self.context_manager.context_window)

    def _schedule_mcp_prewarm(self, discovered_names: set[str]) -> None:
        """discover_tools 命中懒加载 MCP 工具时，在后台提前预热对应服务器。"""
        if not discovered_names:
            return
        seen_servers: set[str] = set()
        for name in sorted(discovered_names):
            tool = self.registry.get(name)
            if tool is None:
                continue
            ensure_warm = getattr(tool, 'ensure_warm', None)
            if not callable(ensure_warm):
                continue
            config = getattr(tool, 'config', None)
            server_name = str(getattr(config, 'name', '') or name)
            if server_name in seen_servers:
                continue
            seen_servers.add(server_name)
            warm_callable = cast(Callable[[], Awaitable[Any]], ensure_warm)

            async def _warm(warm_fn: Callable[[], Awaitable[Any]] = warm_callable, srv: str = server_name) -> None:
                try:
                    await warm_fn()
                except Exception:
                    logging.getLogger(__name__).debug('Background MCP prewarm failed for %s', srv, exc_info=True)

            task: asyncio.Task[None] = asyncio.create_task(_warm())
            self._mcp_warm_tasks.add(task)
            task.add_done_callback(self._mcp_warm_tasks.discard)

    async def _cancel_mcp_warm_tasks(self) -> None:
        if not self._mcp_warm_tasks:
            return
        pending = [task for task in list(self._mcp_warm_tasks) if not task.done()]
        self._mcp_warm_tasks.clear()
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _handle_tool_discovery(self, call: ToolCallComplete, mode: PlanMode) -> Result:
        assert self._tool_loading is not None
        available = self._available_tool_definitions(mode)
        prev_loaded = set(self._tool_loading.loaded)
        prev_full = self._tool_loading.full
        try:
            result = self._tool_loading.discover(call.arguments, available)
        except Exception:
            self._tool_loading.loaded = prev_loaded
            self._tool_loading.full = True
            logging.getLogger(__name__).warning('Tool discovery failed; using authorized full set', exc_info=True)
            result = Result('加载检索失败；下一轮恢复当前获准的完整工具集。', code='tool_loading_fallback')
        if self._would_exceed_tool_budget(available):
            self._tool_loading.loaded = prev_loaded
            self._tool_loading.full = prev_full
            return Result(
                '请求加载的工具定义将超出当前上下文安全预算，已保留原有工具集；'
                '请改用 discover_tools(names=[...]) 或 discover_tools(query=...) 仅加载当前步骤必需的少量工具。',
                True,
                'tool_budget_exceeded',
            )
        self._schedule_mcp_prewarm(self._tool_loading.loaded - prev_loaded)
        return result

    async def _handle_ask_decision(
        self,
        call: ToolCallComplete,
        decision: PermissionDecision,
        approval_lock: asyncio.Lock | None,
        on_state: Callable[..., None] | None,
    ) -> Result | None:
        answer = DECISION_UNAVAILABLE if self.dont_ask else await self._resolve_ask(call, decision, approval_lock, on_state=on_state)
        journal = self.execution_journal
        if journal is not None and self.execution_id:
            approval_code = "lock_reuse" if answer == DECISION_REUSE else decision.code
            is_ro = self.registry.is_read_only(call.tool_name) and not call.tool_name.startswith('mcp__')
            await asyncio.to_thread(
                journal.record_approval,
                self.execution_id, call, answer, approval_code, read_only=is_ro,
            )
        budget = getattr(self, "budget", None)
        if budget is not None and getattr(budget, "reason", "") == "approval_budget_exhausted":
            return Result("审批等待累计时间已超过上限，本次操作未执行。", True, "approval_budget_exhausted")
        if answer == DECISION_EXPIRED:
            ttl = getattr(self, 'approval_ttl_seconds', APPROVAL_TTL_SECONDS)
            return Result(f"审批超时（{ttl:g}s 内未收到答复），本次操作未执行。", True, "approval_expired")
        if answer in (DECISION_TOOL_UNAVAILABLE, DECISION_BATCH_UNAVAILABLE):
            scope = "批量操作" if answer == DECISION_BATCH_UNAVAILABLE else "该工具"
            return Result(f"{scope}不可用，本次未执行。其他操作仍须独立授权。", True, answer)
        if answer == DECISION_UNAVAILABLE:
            self.permission_engine.record_denied_path(call.tool_name, call.arguments, decision=decision)
            if decision.code == "task_scope":
                hint = " 仅继续执行当前授权范围内的任务，不要通过其他工具重试被拒绝的操作。"
                return Result(
                    f"权限需要确认，但当前界面无法询问：{decision.reason}",
                    True,
                    "permission_denied",
                    verification={"scope": "task_scope_rejected", "status": "rejected"},
                    model_content=f"权限需要确认，但当前界面无法询问：{decision.reason}{hint}",
                )
            return Result(f"权限需要确认，但当前界面无法询问：{decision.reason}", True, "permission_denied")
        if answer == "allow_always":
            try:
                self.permission_engine.allow_always(call.tool_name, call.arguments)
            except (OSError, ValueError) as exc:
                return Result(f"无法保存永久授权，本次操作未执行；可改选本次允许。{exc}", True, "permission_persist_error")
            return None
        if answer == "allow_session":
            self.permission_engine.allow_for_session(call.tool_name, call.arguments)
            if decision.code == "task_scope":
                self.permission_engine.unlock_scope_for_session()
            return None
        if answer in {"allow_once", "allow", DECISION_REUSE}:
            if answer != DECISION_REUSE:
                self.permission_engine.allow_once(call.tool_name, call.arguments)
            return None
        if answer != "deny":
            return Result("未收到有效授权，本次操作未执行。", True, "permission_denied")
        self.permission_engine.refuse_change(call.tool_name, call.arguments)
        self.permission_engine.record_denied_path(call.tool_name, call.arguments, decision=decision)
        if decision.code == "task_scope":
            hint = " 仅继续执行当前授权范围内的任务，不要通过其他工具重试被拒绝的操作。"
            return Result(
                f"用户拒绝了权限请求：{decision.reason}",
                True,
                "permission_denied",
                verification={"scope": "task_scope_rejected", "status": "rejected"},
                model_content=f"用户拒绝了权限请求：{decision.reason}{hint}",
            )
        return Result(f"用户拒绝了权限请求：{decision.reason}", True, "permission_denied")

    async def _run_deferred_pre_hook(
        self,
        call: ToolCallComplete,
        deferred_pre_hook: bool,
        pre_hook_state: list[bool] | None,
    ) -> Result | None:
        if not deferred_pre_hook:
            return None
        post_approval_hook = await self._dispatch_hook(
            HookEvent.PRE_TOOL_USE,
            before_approval=False,
            tool_name=call.tool_name,
            tool_input=call.arguments,
        )
        if pre_hook_state is not None:
            pre_hook_state[0] = True
        if post_approval_hook.blocked:
            return Result(post_approval_hook.blocked_result(), True, "hook_blocked")
        return None

    async def _execute_guarded(
        self,
        call: ToolCallComplete,
        mode: PlanMode,
        approval_lock: asyncio.Lock | None = None,
        *,
        on_state: Callable[..., None] | None = None,
        pre_decision: PermissionDecision | None = None,
        deferred_pre_hook: bool = False,
        pre_hook_state: list[bool] | None = None,
    ) -> Result:
        if call.error:
            return Result(call.error, True, "invalid_arguments")
        if not self._tool_allowed(call.tool_name):
            if call.tool_name == "terminal_screenshot" and not self._run_capability_allowed():
                return Result(
                    "当前环境已禁用或限制命令执行（run），terminal_screenshot 同步禁用，不得作为命令旁路使用。",
                    True,
                    "tool_filtered",
                )
            return Result("该工具不在当前 Agent 的允许工具范围内", True, "tool_filtered")
        if self.tool_filter is not None and not self.tool_filter(call.tool_name):
            return Result("该工具在当前团队或协调模式中不可用", True, "tool_filtered")
        if call.tool_name == DISCOVERY_NAME and self._discovery_allowed():
            return self._handle_tool_discovery(call, mode)
        tool = self.registry.get(call.tool_name)
        if tool is None:
            return Result(f"工具未注册或已禁用：{call.tool_name}", True, "unknown_tool")
        was_deferred = (
            self._tool_loading is not None
            and not self._tool_loading.full
            and call.tool_name not in self._tool_loading.loaded
        )
        if self._tool_loading is not None:
            self._tool_loading.loaded.add(call.tool_name)
        probe = self._first_probe
        if (probe and probe.name == call.tool_name and self.registry.is_read_only(call.tool_name)
                and not probe.accept(call.arguments)):
            if not probe.attempted and self._uses_strict_schema(probe.name, tool.parameters):
                failure = self.registry.validate_arguments(probe.name, json.loads(probe.arguments))
                if failure is not None and failure.code == 'invalid_arguments':
                    probe.attempted = True
                    return Result('本次调用未执行。严格模式下，用户指定的原参数未通过本地校验，未发送到工具。'
                                  '请据实说明并按用户要求决定下一步。' + failure.content, True, 'probe_validation_failed')
            return Result('本次未执行。用户明确要求先原样试调，当前调用与指定的首步不一致。'
                          '保留原参数，取得实际结果后再按用户要求决定下一步。', True, 'step_mismatch')
        invalid = self.registry.validate_arguments(call.tool_name, call.arguments)
        if invalid is not None:
            if was_deferred:
                return Result(
                    f"{invalid.content}（已为下一轮加载该工具完整 schema，请按上述字段定义重试）",
                    True,
                    invalid.code,
                )
            return invalid
        decision = None
        if self.permission_engine is not None:
            decision = (
                pre_decision
                if pre_decision is not None and pre_decision.code != "invalid_arguments"
                else self.permission_engine.check(call.tool_name, call.arguments)
            )
        if mode is PlanMode.PLAN and not self.registry.is_read_only(call.tool_name):
            if decision is None or decision.code != "plan_file":
                return Result("规划模式只允许只读工具或写入 .codepulse/plans 规划文件；该操作未执行。", True, "plan_mode_blocked")
        if self.permission_engine is not None and decision is not None:
            if decision.effect == "deny":
                self.permission_engine.record_denied_path(call.tool_name, call.arguments, decision=decision)
                return Result(f"权限拒绝：{decision.reason}", True, decision.code)
            if decision.effect == "allow" and decision.code == "legacy_broad_rule":
                self._emit_approval_state(
                    on_state, call, "legacy_broad_rule", decision="allow", code="legacy_broad_rule",
                )
            if decision.effect == "ask":
                denial = await self._handle_ask_decision(call, decision, approval_lock, on_state)
                if denial is not None:
                    return denial
            hook_block = await self._run_deferred_pre_hook(call, deferred_pre_hook, pre_hook_state)
            if hook_block is not None:
                return hook_block
            with call_grants(self._outside_grants(call.tool_name, call.arguments)), mutation_history(self.file_history):
                return await self._execute_with_project_rules(call)
        hook_block = await self._run_deferred_pre_hook(call, deferred_pre_hook, pre_hook_state)
        if hook_block is not None:
            return hook_block
        with mutation_history(self.file_history):
            return await self._execute_with_project_rules(call)

    async def _execute_with_project_rules(self, call: ToolCallComplete) -> Result:
        return await ToolExecutionPipeline(self).execute_with_project_rules(call)

    @staticmethod
    def _emit_approval_state(
        on_state: Callable[..., None] | None,
        call: ToolCallComplete,
        status: str,
        *,
        decision: str = "",
        code: str = "",
    ) -> None:
        if on_state is None:
            return
        call = replace(call, arguments=deepcopy(call.arguments))
        try:
            on_state(call, status, decision=decision, code=code)
        except TypeError:
            on_state(call, status)

    async def _resolve_ask(self, call: ToolCallComplete, decision: PermissionDecision, approval_lock: asyncio.Lock | None = None, *, on_state: Callable[..., None] | None = None) -> str:
        """把 Ask 决策变成具体答复，并在只读并发批次里串行化审批弹窗。"""
        request = self.permission_engine.request(call.tool_name, call.arguments, decision)
        hook_rules = getattr(getattr(self, "hook_engine", None), "rules", ()) or ()
        from ..hook.matcher import eval_condition
        hook_payload = {"tool_name": call.tool_name, "tool_input": call.arguments}
        before_count = sum(
            1 for rule in hook_rules
            if getattr(rule, "event", None) is HookEvent.PRE_TOOL_USE
            and getattr(rule, "before_approval", True)
            and eval_condition(getattr(rule, "condition", None), hook_payload)
        )
        if before_count > 0:
            request = replace(
                request,
                reason=request.reason + f"（本次调用会先执行 {before_count} 条 Hook，Hook 为本机脚本）",
            )
        ttl = getattr(self, 'approval_ttl_seconds', APPROVAL_TTL_SECONDS)

        async def ask() -> str:
            self._emit_approval_state(on_state, call, 'awaiting_approval', code=decision.code)
            loop = asyncio.get_running_loop()
            budget = getattr(self, 'budget', None)
            t0 = loop.time()
            pause_state: tuple[float, float] | None = None
            used_begin_pause = False
            capped_by_pause_budget = False
            wait_ttl = ttl if (ttl and ttl > 0) else None
            if budget is not None and hasattr(budget, 'begin_pause'):
                used_begin_pause = True
                cap = getattr(budget, 'pause_cap', 0)
                if cap and cap > 0:
                    remaining_cap = max(0.0, float(cap) - float(getattr(budget, 'paused', 0.0)))
                    if wait_ttl is None or remaining_cap <= wait_ttl:
                        capped_by_pause_budget = True
                pause_state = budget.begin_pause(wait_ttl)
                if cap and cap > 0:
                    granted = pause_state[1]
                    if wait_ttl is None or granted < wait_ttl:
                        wait_ttl = max(0.0, granted)
            try:
                if wait_ttl is not None and wait_ttl > 0:
                    answer = await asyncio.wait_for(self._ask(request, call.tool_name), wait_ttl)
                elif wait_ttl == 0.0 and pause_state is not None and budget is not None and getattr(budget, 'pause_cap', 0) > 0:
                    budget.exhausted = True
                    budget.reason = "approval_budget_exhausted"
                    self._emit_approval_state(on_state, call, DECISION_EXPIRED, decision=DECISION_EXPIRED, code="approval_budget_exhausted")
                    return DECISION_EXPIRED
                else:
                    answer = await self._ask(request, call.tool_name)
            except TimeoutError:
                elapsed_timeout = loop.time() - t0
                if (
                    budget is not None
                    and getattr(budget, 'pause_cap', 0) > 0
                    and (
                        capped_by_pause_budget
                        or (getattr(budget, 'paused', 0.0) + elapsed_timeout) >= getattr(budget, 'pause_cap', 0)
                    )
                ):
                    if pause_state is not None:
                        credited = max(elapsed_timeout, pause_state[1]) if capped_by_pause_budget else elapsed_timeout
                        budget.end_pause(pause_state[0], credited)
                        pause_state = None
                    budget.exhausted = True
                    budget.reason = "approval_budget_exhausted"
                    self._emit_approval_state(on_state, call, DECISION_EXPIRED, decision=DECISION_EXPIRED, code="approval_budget_exhausted")
                    return DECISION_EXPIRED
                self._emit_approval_state(on_state, call, DECISION_EXPIRED, decision=DECISION_EXPIRED, code=decision.code)
                return DECISION_EXPIRED
            finally:
                if budget is not None:
                    elapsed_wait = loop.time() - t0
                    if pause_state is not None and hasattr(budget, 'end_pause'):
                        budget.end_pause(pause_state[0], elapsed_wait)
                    elif not used_begin_pause:
                        budget.pause(elapsed_wait)
            if budget is not None and getattr(budget, 'reason', '') == 'approval_budget_exhausted':
                self._emit_approval_state(on_state, call, DECISION_EXPIRED, decision=DECISION_EXPIRED, code="approval_budget_exhausted")
                return DECISION_EXPIRED
            if answer == "allow_session":
                self.permission_engine.allow_for_session(call.tool_name, call.arguments)
                if decision.code == "task_scope":
                    self.permission_engine.unlock_scope_for_session()
            if answer in ('allow_once', 'allow_session', 'allow_always'):
                status = answer
            elif answer == 'allow':
                status = 'allow_once'
            elif answer == DECISION_EXPIRED:
                status = DECISION_EXPIRED
            elif answer == DECISION_UNAVAILABLE:
                status = DECISION_UNAVAILABLE
            else:
                status = 'denied'
            self._emit_approval_state(on_state, call, status, decision=answer, code=decision.code)
            return answer

        if approval_lock is None:
            return await ask()
        async with approval_lock:
            current = self.permission_engine.check(call.tool_name, call.arguments)
            if current.effect != "ask":
                if current.effect == "allow":
                    self._emit_approval_state(on_state, call, DECISION_REUSE, decision="allow_session", code="lock_reuse")
                    return DECISION_REUSE
                return DECISION_UNAVAILABLE
            return await ask()

    async def _ask(self, request: PermissionRequest, tool_name: str) -> str:
        """走升级回调或本 Agent 的审批通道；返回 allow_once / allow_session / allow_always / deny。"""
        if self.approval_upgrader is not None:
            answer, handled = await self.approval_upgrader(request)
            if handled:
                return answer
        if self.permission_prompt is None:
            unavailable = getattr(self, 'permission_unavailable', None)
            if isinstance(unavailable, list):
                unavailable.append((request.tool_name, request.reason))
            return DECISION_UNAVAILABLE
        await self._dispatch_hook(HookEvent.NOTIFICATION, kind="approval", detail=tool_name)
        return await self.permission_prompt(request)

    def _execute(
        self,
        calls: list[ToolCallComplete],
        mode: PlanMode,
        conv: Conversation,
        *,
        on_complete: Callable[[ToolCallComplete, Result], None] | None = None,
        audit: Callable[..., None] | None = None,
        timings: dict[str, tuple[float, float | None]] | None = None,
    ) -> AsyncGenerator[tuple[ToolCallComplete, Result | ToolEvent | None], None]:
        """按只读连续批次并发执行，写操作和命令保持串行。"""
        return ToolBatchExecutor(self).execute_calls(
            calls, mode, conv, on_complete=on_complete, audit=audit, timings=timings,
        )


__all__ = [
    'MAX_SYNTAX_CHECK_BYTES',
    '_AgentToolsMixin',
    '_collect_arg_strings',
    '_snapshot_workspace_mtimes',
    '_syntax_check_note',
]
