"""Tool discovery, permission resolution, and execution mixin for :class:`codepulse.agent.runner.Agent`."""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import logging
import math
import os
import time
import tomllib
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Sequence
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from ..compact.budget import safety_margin
from ..compact.token import request_overhead
from ..conversation import Conversation
from ..hook import Event as HookEvent
from ..llm import Request, ToolCallComplete
from ..llm.tools import strict_schema, strip_optional_nulls
from ..mutations import file_lock, mutation_history, path_lock
from ..permission import FILE_TOOLS, PermissionDecision, PermissionRequest
from ..permission.models import (
    APPROVAL_TTL_SECONDS,
    DECISION_EXPIRED,
    DECISION_REUSE,
    DECISION_UNAVAILABLE,
)
from ..permission.sandbox import call_grants
from ..prompt import render_active_skills_block
from ..tool import BaseTool, Result
from .context import active_agent
from .events import ToolEvent, ToolPhase
from .runner_helpers import collect_outside_grants, dynamic_tool_prompt_tokens, pkg_symbol
from .tool_loading import DISCOVERY_DEFINITION, DISCOVERY_NAME
from .types import (
    STEERING_INTERRUPT_GRACE,
    STEERING_INTERRUPTED_NOTICE,
    PlanMode,
    _DIRECTIVE_SPOOF,
    _TEAM_SIBLING_TOOLS,
)

if TYPE_CHECKING:  # pragma: no cover
    from ..compact import ContextManager
    from ..execution import ExecutionJournal
    from ..filehistory import FileHistory
    from ..permission import PermissionEngine, PermissionPrompt
    from .budget import TurnLimits
    from ..prompt.scoped import ScopedInstructions
    from ..skills import ActiveSkills
    from ..tool import Registry
    from .repair_guard import RepairGuard
    from .explicit_steps import FirstProbe
    from .steering import SteeringInbox
    from .tool_loading import ToolLoading
    from .types import ApprovalUpgrader


MAX_SYNTAX_CHECK_BYTES = 2 * 1024 * 1024
_WORKSPACE_STAMP_SKIP_DIRS = frozenset({
    '.git', '.hg', '.svn', '.venv', 'venv', 'node_modules', '__pycache__',
    '.mypy_cache', '.pytest_cache', '.ruff_cache', '.codepulse',
    'dist', 'build', '.tox', '.eggs', 'target', '.next', '.nuxt',
})
_WORKSPACE_STAMP_MAX_FILES = 4000
_WORKSPACE_STAMP_MAX_DEPTH = 8
_NON_WORKSPACE_MUTATION_TOOLS = frozenset({
    'ask_user', 'update_plan', 'deliver', 'load_skill', 'install_skill',
    'schedule', 'browser', 'open_preview', 'start_preview', 'kill_process',
    'TeamCreate', 'TeamDelete', 'SpawnTeammate', 'TaskCreate', 'TaskUpdate',
    'SendMessage', 'Agent',
})


def _snapshot_workspace_mtimes(root: Path) -> dict[str, tuple[int, int]] | None:
    """Bounded (size, mtime_ns) snapshot of regular workspace files for mutation detection."""
    if not root.is_dir():
        return None
    snapshot: dict[str, tuple[int, int]] = {}
    queue: list[tuple[Path, int]] = [(root, 0)]
    count = 0
    while queue:
        current, depth = queue.pop(0)
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < _WORKSPACE_STAMP_MAX_DEPTH and name not in _WORKSPACE_STAMP_SKIP_DIRS:
                        queue.append((Path(entry.path), depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    count += 1
                    if count > _WORKSPACE_STAMP_MAX_FILES:
                        return None
                    st = entry.stat(follow_symlinks=False)
                    rel = Path(entry.path).relative_to(root).as_posix()
                    snapshot[rel] = (st.st_size, st.st_mtime_ns)
            except (OSError, ValueError):
                continue
    return snapshot


def _collect_arg_strings(value: Any, *, max_depth: int = 4, limit: int = 32) -> list[str]:
    """Collect bounded string scalars from structured tool arguments."""
    out: list[str] = []

    def _walk(item: Any, depth: int) -> None:
        if len(out) >= limit or depth > max_depth:
            return
        if isinstance(item, str):
            text = item.strip()
            if text and len(text) <= 4096:
                out.append(text)
        elif isinstance(item, dict):
            for v in item.values():
                _walk(v, depth + 1)
                if len(out) >= limit:
                    return
        elif isinstance(item, (list, tuple)):
            for v in item:
                _walk(v, depth + 1)
                if len(out) >= limit:
                    return

    _walk(value, 0)
    return out


def _syntax_check_note(path: Path, raw: bytes) -> str:
    """Run a fast in-memory syntax check for common structured/source formats."""
    if len(raw) > MAX_SYNTAX_CHECK_BYTES:
        return ''
    suffix = path.suffix.lower()
    if suffix not in {'.py', '.pyi', '.json', '.toml', '.yaml', '.yml'}:
        return ''
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return ''
    if suffix in {'.py', '.pyi'}:
        try:
            ast.parse(text, filename=str(path))
        except SyntaxError as exc:
            loc = f'第 {exc.lineno} 行' if exc.lineno else '语法异常'
            return f'语法检查提示（{loc}）：{exc.msg}'
    elif suffix == '.json':
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            return f'语法检查提示（第 {exc.lineno} 行第 {exc.colno} 列）：{exc.msg}'
    elif suffix == '.toml':
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            return f'语法检查提示：{exc}'
    elif suffix in {'.yaml', '.yml'}:
        try:
            import yaml
        except ImportError:
            return ''
        try:
            from .. import bounded_yaml

            bounded_yaml.loads(text)
        except yaml.YAMLError as exc:
            mark = getattr(exc, 'problem_mark', None)
            if mark is not None:
                detail = getattr(exc, 'problem', None) or str(exc)
                return f'语法检查提示（第 {mark.line + 1} 行第 {mark.column + 1} 列）：{detail}'
            return f'语法检查提示：{exc}'
    return ''


class _AgentToolsMixin:
    """Permission-gated tool execution, batching, discovery, and write verification."""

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
        _nonzero_exit_workspace_snapshot: dict[str, tuple[int, int]] | None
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
        # Include the design guide from the very first website request. Keep
        # it turn-local so a later unrelated question does not inherit it.
        # 2D/网页游戏自动挂 game-2d；3D 场景额外挂 graphics；文档/表格任务按文件形态自动挂。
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
                    # Explicitly active skills take priority over an
                    # optional task guide when the injection budget is full.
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

    async def _execute_one(self, call: ToolCallComplete, mode: PlanMode, conv: Conversation, approval_lock: asyncio.Lock | None = None, *, on_complete: Callable[[ToolCallComplete, Result], None] | None = None, on_state: Callable[[ToolCallComplete, str], None] | None = None) -> Result:
        """PreToolUse → 权限判定与执行 → PostToolUse，工具级的两个 Hook 点都在这里。

        PreToolUse 在权限引擎之前派发：Hook 可以先于静态权限规则做基于参数的
        细粒度判断，拦下之后连权限引擎都不必再问。

        Hook 严格配对：只有派发过 PreToolUse 的调用才会派发 PostToolUse。被
        allowed/denied 名单挡住的调用根本进不了 Hook 语义（也不经过权限引擎），
        两个事件都不派发。
        """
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
        tool = self.registry.get(call.tool_name)
        schema = (tool.parameters if tool is not None else
                  DISCOVERY_DEFINITION['input_schema'] if call.tool_name == DISCOVERY_NAME and self._discovery_allowed() else None)
        try:
            if schema is not None and self._uses_strict_schema(call.tool_name, schema):
                call = replace(call, arguments=strip_optional_nulls(call.arguments, schema))
            # Tool events, hooks and approval UIs can outlive an await. Bind the
            # decision to a private copy, including nested targets and amounts.
            if self.permission_engine is not None:
                call = replace(call, arguments=deepcopy(call.arguments))
        except RecursionError:
            return Result("工具参数嵌套层级过深，已拒绝执行。", True, "invalid_arguments")
        pre_decision: PermissionDecision | None = None
        if (
            self.permission_engine is not None
            and call.tool_name != DISCOVERY_NAME
            and tool is not None
        ):
            pre_decision = self.permission_engine.check(call.tool_name, call.arguments)
            if pre_decision.effect == "deny" and pre_decision.code != "invalid_arguments":
                self.permission_engine.record_denied_path(call.tool_name, call.arguments, decision=pre_decision)
                return Result(f"权限拒绝：{pre_decision.reason}", True, pre_decision.code)
        decision_guard = getattr(self, "_decision_guard", "")
        if (call.tool_name == "write" and self.registry.is_builtin_tool("write")
                and decision_guard and not getattr(self, "_decision_warned", False)
                and not self._task_updates and not self.steering.pending):
            from .decision_evidence import inconsistent_plan
            if inconsistent_plan(decision_guard, call.arguments.get("content")):
                # Never silently replace the proposed payload. An incorrect
                # projection must also remain overridable after review.
                self._decision_warned = True
                return Result("未写入。候选顺序或完成时刻与本地计算不符。请逐项复核约束、顺序和时间后重新提交。",
                              True, "decision_mismatch", failed_before_mutation=True)
        if (call.tool_name == "write" and self.registry.is_builtin_tool("write")
                and not getattr(self, "_lookup_warned", True) and not self._task_updates
                and str(call.arguments.get("path", "")).lower().endswith((".tsv", ".csv"))):
            from .decision_evidence import swapped_lookup
            if swapped_lookup(conv.history, call.arguments.get("content")):
                self._lookup_warned = True
                return Result("未写入。输出列使用了映射表的关联键，未使用同名列对应的值。"
                              "请核对关联关系、分组和汇总口径后重新提交。",
                              True, "lookup_mismatch", failed_before_mutation=True)
        hook_rules = getattr(getattr(self, "hook_engine", None), "rules", ()) or ()
        has_deferred_pre = any(
            getattr(rule, "event", None) is HookEvent.PRE_TOOL_USE
            and not getattr(rule, "before_approval", True)
            for rule in hook_rules
        )
        has_before_pre = any(
            getattr(rule, "event", None) is HookEvent.PRE_TOOL_USE
            and getattr(rule, "before_approval", True)
            for rule in hook_rules
        )
        pre_hook_state = [False]
        if has_deferred_pre:
            if has_before_pre:
                blocked = await self._dispatch_hook(
                    HookEvent.PRE_TOOL_USE,
                    before_approval=True,
                    tool_name=call.tool_name,
                    tool_input=call.arguments,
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
            precondition = (self._repair_guard.block(call.tool_name, call.arguments) if not self._tool_is_read_only(call.tool_name)
                            and call.tool_name not in {'ask_user', 'update_plan'} else None)
            result = precondition if precondition is not None else await self._execute_call(
                call,
                mode,
                conv,
                approval_lock,
                on_state=on_state,
                pre_decision=pre_decision,
                deferred_pre_hook=has_deferred_pre,
                pre_hook_state=pre_hook_state,
            )
        if (
            not result.is_error
            and self._tool_loading is not None
            and (
                call.tool_name in _TEAM_SIBLING_TOOLS
                or (call.tool_name == "Agent" and bool(call.arguments.get("team_name")))
            )
        ):
            for sibling in _TEAM_SIBLING_TOOLS:
                if self.registry.get(sibling) is not None:
                    self._tool_loading.loaded.add(sibling)
        is_builtin_call = self.registry.is_builtin_tool(call.tool_name)
        if is_builtin_call and call.tool_name == 'read' and not result.is_error and result.file_snapshot is not None:
            self._repair_guard.observe(result.file_snapshot)
        if is_builtin_call and call.tool_name == 'read' and isinstance(call.arguments.get('path'), str):
            raw_read_path = call.arguments['path']
            if len(raw_read_path.lstrip()) >= 2 and raw_read_path.lstrip()[0] in '/\\' and raw_read_path.lstrip()[1] in '/\\':
                path = ''
            else:
                try:
                    path = str((Path(self.cwd) / raw_read_path).resolve())
                except (OSError, RuntimeError, ValueError):
                    path = ''
            if path:
                if not result.is_error and result.file_snapshot is None:
                    self._repair_guard.observe_preview(path, result.content)
                elif result.code == 'file_not_found':
                    self._repair_guard.observe_missing(path)
                if result.is_error and result.code in {'decode_error', 'binary_file', 'csv_parse_error', 'document_read_error', 'non_numeric_column', 'size_limit'}:
                    self._input_failures[path] = result.code
                elif not result.is_error and (result.file_snapshot is not None or call.arguments.get('count_rows') or call.arguments.get('stat')):
                    if (self._input_failures.get(path) not in {'non_numeric_column', 'size_limit'}
                            or call.arguments.get('stat') or call.arguments.get('count_rows')):
                        self._input_failures.pop(path, None)
        elif not is_builtin_call and self._tool_is_read_only(call.tool_name) and self._repair_guard.files:
            # Allow custom/external/MCP read tools to satisfy RepairGuard evidence checks
            # when built-in `read` is replaced, while preserving sandbox & secret guards.
            tracked_files = self._repair_guard.files
            sandbox = getattr(self.registry, 'sandbox', None)
            root_path = Path(self.cwd).resolve()
            for raw_candidate in _collect_arg_strings(call.arguments):
                if '\0' in raw_candidate or '\n' in raw_candidate:
                    continue
                stripped_cand = raw_candidate.lstrip()
                if len(stripped_cand) >= 2 and stripped_cand[0] in '/\\' and stripped_cand[1] in '/\\':
                    continue
                try:
                    resolved = (root_path / raw_candidate).resolve()
                except (OSError, RuntimeError, ValueError):
                    continue
                if resolved not in tracked_files:
                    continue
                if not result.is_error and resolved.is_file() and (sandbox is None or sandbox.contains_resolved(resolved)):
                    try:
                        if sandbox is not None:
                            from ..safe_paths import open_verified_read
                            with open_verified_read(resolved, sandbox, tool='read', check_secret=True) as fh:
                                raw_bytes = fh.read(1_048_577)
                        else:
                            raw_bytes = resolved.read_bytes()[:1_048_577]
                        if len(raw_bytes) <= 1_048_576:
                            self._repair_guard.observe((str(resolved), raw_bytes.decode('utf-8-sig')))
                    except (OSError, UnicodeDecodeError, ValueError):
                        pass
                elif result.is_error and result.code in {'file_not_found', 'not_found'} and not resolved.exists():
                    self._repair_guard.observe_missing(str(resolved))
        if (not result.is_error and result.content
                and (call.tool_name in {'read', 'search', 'run', 'web_fetch', 'web_search', 'browser', 'browser_snapshot'}
                     or call.tool_name.startswith('mcp__')
                     or not is_builtin_call)):
            tainted_items: list[str] = []
            if self.permission_engine is not None:
                user_context = getattr(self, '_task_goal', '') + '\n' + '\n'.join(self._task_updates)
                tainted_items = self.permission_engine.record_untrusted_taint(
                    call.tool_name, result.content, user_text=user_context,
                )
            if tainted_items or _DIRECTIVE_SPOOF.search(result.content):
                self._untrusted_directive_seen = True
        if on_complete is not None:
            # Persist completion before an auxiliary PostToolUse hook can wait
            # or be cancelled; the tool itself has already returned its result.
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
        # 工具执行期间声明「谁在调用」与当前 TurnTrace：Agent 工具靠 active_agent 拦嵌套，
        # 内部触发辅助模型调用的工具（如 review_ui）靠 active_trace 把用量写入同一份 requests.jsonl。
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
                call,
                mode,
                approval_lock,
                on_state=on_state,
                pre_decision=pre_decision,
                deferred_pre_hook=deferred_pre_hook,
                pre_hook_state=pre_hook_state,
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
            # Strict decoding may make an incompatible literal impossible to emit.
            # Check the original locally. Neither argument set is dispatched here.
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
                # Suppressing questions cannot turn missing consent into a grant.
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
                if answer == DECISION_UNAVAILABLE:
                    self.permission_engine.record_denied_path(call.tool_name, call.arguments, decision=decision)
                    if decision.code == "task_scope":
                        hint = " 仅继续执行当前授权范围内的任务，不要通过其他工具重试被拒绝的操作。"
                        return Result(
                            f"权限需要确认，但当前界面无法询问：{decision.reason}",
                            True,
                            "permission_denied",
                            verification={"scope": "task_scope_rejected", "status": "rejected"},
                            model_content=(f"权限需要确认，但当前界面无法询问：{decision.reason}{hint}" if hint else None),
                        )
                    return Result(f"权限需要确认，但当前界面无法询问：{decision.reason}", True, "permission_denied")
                if answer == "allow_always":
                    try:
                        self.permission_engine.allow_always(call.tool_name, call.arguments)
                    except (OSError, ValueError) as exc:
                        return Result(f"无法保存永久授权，本次操作未执行；可改选本次允许。{exc}", True, "permission_persist_error")
                elif answer == "allow_session":
                    self.permission_engine.allow_for_session(call.tool_name, call.arguments)
                    if decision.code == "task_scope":
                        self.permission_engine.unlock_scope_for_session()
                elif answer in {"allow_once", "allow", DECISION_REUSE}:
                    if answer != DECISION_REUSE:
                        self.permission_engine.allow_once(call.tool_name, call.arguments)
                else:
                    self.permission_engine.record_denied_path(call.tool_name, call.arguments, decision=decision)
                    if decision.code == "task_scope":
                        hint = " 仅继续执行当前授权范围内的任务，不要通过其他工具重试被拒绝的操作。"
                        return Result(
                            f"用户拒绝了权限请求：{decision.reason}",
                            True,
                            "permission_denied",
                            verification={"scope": "task_scope_rejected", "status": "rejected"},
                            model_content=(f"用户拒绝了权限请求：{decision.reason}{hint}" if hint else None),
                        )
                    return Result(f"用户拒绝了权限请求：{decision.reason}", True, "permission_denied")
            if deferred_pre_hook:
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
            with call_grants(self._outside_grants(call.tool_name, call.arguments)), mutation_history(self.file_history):
                return await self._execute_with_project_rules(call)
        if deferred_pre_hook:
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
        with mutation_history(self.file_history):
            return await self._execute_with_project_rules(call)

    async def _execute_with_project_rules(self, call: ToolCallComplete) -> Result:
        if self.steering.pending:
            return Result('用户有新的补充要求，此步骤尚未执行；先处理新消息再决定操作。',
                          True, 'user_steering_pending')
        path = call.arguments.get('path')
        is_builtin = self.registry.is_builtin_tool(call.tool_name)
        if is_builtin and call.tool_name in FILE_TOOLS and isinstance(path, str) and path.strip():
            try:
                entry = await asyncio.to_thread(
                    self._project_rules.load, path, strict=not self.registry.is_read_only(call.tool_name),
                )
            except (OSError, ValueError, RuntimeError, UnicodeError) as exc:
                return Result(f'无法检查适用项目规范，操作未执行：{exc}', True, 'project_instructions_unavailable')
            if entry and entry[1] and not self._project_rules.trusted(entry):
                scope, rules, digest = entry
                # Reading a file does not imply consent to send adjacent instructions.
                # Show the exact bounded text before a mutation, independent of file grants.
                self._project_rules.observe((scope, '', ''))
                if self.registry.is_read_only(call.tool_name):
                    entry = None
                else:
                    approval = PermissionRequest(
                        "project_instructions", {"directory": scope}, rules,
                        "允许本轮将该目录的项目规范发送给模型？内容变化后需重新确认。",
                        "project_instructions", detail=rules, options=("allow_once", "deny"),
                    )
                    answer = (DECISION_UNAVAILABLE if self.dont_ask else
                              await self._ask(approval, "project_instructions"))
                    if answer != "allow_once":
                        return Result("目录规范未获授权，未发送给模型，本次修改未执行。",
                                      True, "project_instructions_unavailable")
                    self._project_rules.confirm(scope, digest)
            unseen = self._project_rules.observe(entry)
            if unseen and not self.registry.is_read_only(call.tool_name):
                return Result('已加载目标目录的项目规范，本次修改尚未执行。请先核对下一次请求中的适用目录规范，再提交修改。',
                              True, 'project_instructions_required')
        # The backend's affected rows may change while approval is pending.
        if not is_builtin and self.permission_engine is not None:
            denied = self.permission_engine.effect_denial(call.tool_name, call.arguments)
            if denied is not None:
                return Result(denied.reason, True, denied.code, failed_before_mutation=True)
        from ..execution import encoded, is_query_action, is_retryable_tool_error, mutation_uncertain
        import hashlib
        journal = self.execution_journal
        fingerprint = hashlib.sha256(encoded([call.tool_name, call.arguments]).encode()).hexdigest()
        browser_open = call.tool_name == 'browser' and call.arguments.get('action') == 'open'
        browser_close = (call.tool_name == 'browser' and call.arguments.get('action') == 'close'
                         and not call.arguments.get('page_id'))
        idempotent = call.tool_name == 'start_preview' or browser_close
        query_action = is_query_action(call.arguments)
        if fingerprint in self._uncertain_calls and not idempotent:
            return Result('此前相同操作的结果尚未确认，未再次提交；请先核对实际状态。', True, 'recovery_required')
        if journal is not None and self.execution_id:
            claimed = await asyncio.to_thread(
                journal.intent,
                self.execution_id,
                call,
                self.registry.is_read_only(call.tool_name) and not call.tool_name.startswith('mcp__'),
            )
            if not claimed:
                return Result(
                    '此前相同步骤已记录执行结果或状态待核对，未重复执行；请先核对实际状态。',
                    True,
                    'already_executed',
                )
        # Preview URLs belong to this process; after restart the old port may
        # be gone. Starting this idempotent local service must probe again.
        # Query actions on multi-action tools (e.g. list/status/get/snapshot)
        # must always inspect live state instead of replaying a stale receipt.
        cached = (None if idempotent or query_action
                  or (browser_open and self._browser_was_closed)
                  or (call.tool_name == 'run' and self._workspace_mutated)
                  else self._recovered_results.get(fingerprint))
        if cached is not None:
            result = Result(**cached)
            if is_builtin and call.tool_name in {'write', 'edit'}:
                # A durable receipt is evidence of the old effect, not consent
                # to overwrite a file changed since that receipt.
                try:
                    def matches_recovery() -> bool:
                        file_tool = self.registry.get(call.tool_name)
                        if not isinstance(file_tool, BaseTool):
                            return False
                        from ..ui_quality import probe_ui_content
                        path = file_tool.path(call.arguments['path'])
                        current = path.read_bytes()
                        result.ui_probe = probe_ui_content(path, current)
                        digest = (result.verification or {}).get('sha256')
                        return bool(hashlib.sha256(current).hexdigest() == digest if digest else
                                    current == call.arguments['content'].encode('utf-8') if call.tool_name == 'write'
                                    else False)
                    matches = await asyncio.to_thread(matches_recovery)
                except (OSError, ValueError, UnicodeError):
                    matches = False
                if not matches:
                    result = Result('先前操作已完成，但当前文件与旧结果不一致；未覆盖或重放。'
                                    '请先读取当前文件，依据用户目标和已有授权决定后续修改。',
                                    True, 'local_state_changed')
            elif is_builtin and call.tool_name == 'apply_patch':
                from ..verification import postimage_matches
                images = (result.verification or {}).get('postimage')
                if not images or not await asyncio.to_thread(postimage_matches, images, self.registry.sandbox):
                    result = Result('补丁目标已变化或没有完整回执，请重新检查，未重放补丁。',
                                    True, 'local_state_changed')
            elif is_builtin and call.tool_name == 'run':
                prior_summary = str(cached.get('content') or '').strip()
                if len(prior_summary) > 300:
                    prior_summary = prior_summary[:300] + '…'
                detail = f'\n原执行回执摘录：{prior_summary}' if prior_summary else ''
                result = Result(
                    '此前执行中该命令已运行并记录完成，续做时未重复执行，旧输出可能已过期；'
                    '请勿将旧结果视为当前实时状态，如需复查请先核对当前状态或调整命令/参数。' + detail,
                    True,
                    'already_executed',
                )
        else:
            # Capture write/edit tool before execution so mid-turn unregistration
            # cannot break post-write verification.
            pre_write_tool = self.registry.get(call.tool_name) if call.tool_name in {'write', 'edit'} else None
            # Catch only tool execution: journal/permission/checkpoint failures
            # must still surface, and cancellation must drain the whole batch.
            try:
                execute_fn = self.registry.execute
                cached_exec = self._execute_accepts_validate
                if cached_exec is not None and cached_exec[0] == execute_fn:
                    accepts_validate = cached_exec[1]
                else:
                    try:
                        sig = inspect.signature(execute_fn)
                        accepts_validate = 'validate' in sig.parameters or any(
                            p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                        )
                    except (TypeError, ValueError):
                        accepts_validate = False
                    self._execute_accepts_validate = (execute_fn, accepts_validate)
                if accepts_validate:
                    result = await execute_fn(call.tool_name, call.arguments, validate=False)
                else:
                    result = await execute_fn(call.tool_name, call.arguments)
                if not isinstance(result, Result):
                    raise TypeError('Tool did not return Result')
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                from ..llm import safe_error_text
                detail = ' '.join(safe_error_text(exc, 300).split())
                logging.getLogger(__name__).warning('tool %s failed (%s): %s', call.tool_name, type(exc).__name__, detail)
                result = Result(f'工具内部异常（{type(exc).__name__}）：{detail}。未能取得完整结果；'
                                '请先核对执行状态，再决定是否重试。', True, 'internal_error')
        if cached is None and not result.is_error and call.tool_name in {'write', 'edit'}:
            write_tool = self.registry.get(call.tool_name) or pre_write_tool

            def check_write() -> dict[str, str]:
                if write_tool is None:
                    raise RuntimeError(f"工具 {call.tool_name} 不在注册表中，无法读回核验")
                tool = cast(BaseTool, write_tool)
                path = tool.path(call.arguments['path'])
                with path_lock(tool.cwd), file_lock(path):
                    content = path.read_bytes()
                digest = hashlib.sha256(content).hexdigest()
                if call.tool_name == 'write':
                    passed = content == call.arguments['content'].encode('utf-8')
                    detail = '落盘全文与提交内容一致'
                elif result.expected_edit_sha256:
                    passed = digest == result.expected_edit_sha256
                    detail = '落盘全文与按原文件应用指定替换后的预期结果逐字节一致，未改动其他内容'
                else:
                    decoded = content.decode('utf-8')

                    def _present(target: str) -> bool:
                        return target in decoded or (
                            '\r\n' in decoded and '\r\n' not in target
                            and target.replace('\n', '\r\n') in decoded
                        )

                    edits_arg = call.arguments.get('edits')
                    if isinstance(edits_arg, list) and edits_arg:
                        passed = all(
                            isinstance(item, dict)
                            and isinstance(item.get('new_string'), str)
                            and _present(item['new_string'])
                            for item in edits_arg
                        )
                        detail = f'落盘内容包含全部 {len(edits_arg)} 处目标替换文本'
                    else:
                        passed = _present(call.arguments['new_string'])
                        detail = '落盘内容包含目标替换文本'
                if passed and result.ui_probe is None:
                    # Legacy tools can reuse the verification read as well.
                    from ..ui_quality import probe_ui_content
                    result.ui_probe = probe_ui_content(path, content)
                syntax_note = _syntax_check_note(path, content) if passed else ''
                return {'status': 'passed' if passed else 'failed', 'path': str(path),
                        'sha256': digest, 'scope': 'written_content',
                        'detail': detail, 'syntax_note': syntax_note}
            try:
                verification = await asyncio.to_thread(check_write)
                syntax_note = verification.pop('syntax_note', '')
                result.verification = verification
                if verification['status'] == 'failed':
                    result.is_error, result.code = True, 'verification_failed'
                    result.content += '\n读回内容与预期不符，文件可能已变化。先检查当前内容，不要直接重复写入。'
                else:
                    detail = verification.pop('detail', '') or (
                        '落盘全文与提交内容一致' if call.tool_name == 'write'
                        else '落盘内容包含目标替换文本'
                    )
                    result.content += f'\n程序已读回核验：{detail}。这不代表内容正确性、排版或功能测试已通过。'
                    if syntax_note:
                        result.content += f'\n⚠ {syntax_note}；请顺手修复后再继续。'
                    # A verified local file edit alters the workspace state, so
                    # re-running a previously failing test/command is a fresh check.
                    self._uncertain_calls.difference_update(self._nonzero_exit_runs)
                    self._nonzero_exit_runs.clear()
                    self._nonzero_exit_workspace_snapshot = None
                    self._workspace_mutated = True
                    if self.permission_engine is not None:
                        from ..permission.task_trust import exec_config_reason

                        if exec_config_reason(verification.get('path') or call.arguments.get('path', '')):
                            self.permission_engine.mark_exec_config_dirty()
            except (OSError, ValueError, UnicodeError, KeyError, RuntimeError) as exc:
                result = Result(f'写入后的文件核验失败：{exc}', True, 'verification_failed')
        elif not result.is_error and call.tool_name == 'apply_patch':
            self._uncertain_calls.difference_update(self._nonzero_exit_runs)
            self._nonzero_exit_runs.clear()
            self._nonzero_exit_workspace_snapshot = None
            self._workspace_mutated = True
            if self.permission_engine is not None:
                from ..permission.task_trust import exec_config_reason
                from ..tool.apply_patch import PatchError, extract_patch_targets
                try:
                    for _op, target_path in extract_patch_targets(str(call.arguments.get('patch', ''))):
                        if exec_config_reason(target_path):
                            self.permission_engine.mark_exec_config_dirty()
                            break
                except PatchError:
                    pass
        elif cached is None and not result.is_error and not self._tool_is_read_only(call.tool_name):
            # Release prior `nonzero_exit` command locks when a custom/external/MCP mutating
            # tool succeeds or when workspace file metadata (size/mtime) actually changed.
            # Never clears timeout, MCP, or browser-open locks (only `_nonzero_exit_runs`).
            prior_snapshot = self._nonzero_exit_workspace_snapshot
            changed_files: set[str] = set()
            if prior_snapshot is not None:
                after_snapshot = await asyncio.to_thread(_snapshot_workspace_mtimes, Path(self.cwd))
                if after_snapshot is not None and after_snapshot != prior_snapshot:
                    changed_files = (
                        {p for p, meta in after_snapshot.items() if prior_snapshot.get(p) != meta}
                        | {p for p in prior_snapshot if p not in after_snapshot}
                    )
            custom_mutated = (not is_builtin) and (call.tool_name not in _NON_WORKSPACE_MUTATION_TOOLS)
            if custom_mutated or changed_files:
                self._uncertain_calls.difference_update(self._nonzero_exit_runs)
                self._nonzero_exit_runs.clear()
                self._nonzero_exit_workspace_snapshot = None
                self._workspace_mutated = True
                if self.permission_engine is not None:
                    from ..permission.task_trust import exec_config_reason
                    candidates = changed_files or _collect_arg_strings(call.arguments)
                    if any(exec_config_reason(item) for item in candidates):
                        self.permission_engine.mark_exec_config_dirty()
        if journal is not None and self.execution_id:
            await asyncio.to_thread(journal.complete, self.execution_id, call, result)
        retryable_errors = getattr(self, '_retryable_tool_errors', None)
        if (cached is None and not result.is_error
                and retryable_errors
                and not self.registry.is_read_only(call.tool_name)
                and not call.tool_name.startswith('mcp__')):
            # Only release prior generic external `tool_error` locks once another
            # mutating tool succeeds and advances state; never clear timeouts,
            # MCP errors, shell nonzero_exit locks, or browser-open locks here.
            stale = {fp for fp in retryable_errors if fp != fingerprint}
            self._uncertain_calls.difference_update(stale)
            retryable_errors.difference_update(stale)
        if mutation_uncertain(result, self.registry.is_read_only(call.tool_name) and not call.tool_name.startswith('mcp__')):
            self._uncertain_calls.add(fingerprint)
            if browser_open:
                self._uncertain_browser_opens.add(fingerprint)
            elif call.tool_name == 'run' and result.code == 'nonzero_exit':
                self._nonzero_exit_runs.add(fingerprint)
                self._nonzero_exit_workspace_snapshot = await asyncio.to_thread(
                    _snapshot_workspace_mtimes, Path(self.cwd),
                )
            elif (not is_builtin and not call.tool_name.startswith('mcp__')
                  and retryable_errors is not None
                  and is_retryable_tool_error(result)):
                retryable_errors.add(fingerprint)
        if (browser_close and not result.is_error
                and (result.verification or {}).get('scope') == 'browser_closed'):
            # A confirmed full close reconciles opening pages, never a click,
            # submission, download, or another external side effect.
            self._uncertain_calls.difference_update(self._uncertain_browser_opens)
            self._uncertain_browser_opens.clear()
            self._uncertain_calls.discard(fingerprint)
            self._browser_was_closed = True
        return result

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
        """把 Ask 决策变成具体答复。

        ``approval_lock`` 由只读并发批次传入：一次 gather 里可能有多个调用同时
        需要确认，不串行化就会同时弹好几个框，用户的答复落到哪一个上完全看运气。
        """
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
                # Grant inside approval_lock so queued sibling calls immediately reuse it.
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
            # A preceding approval in this batch may have granted the session.
            current = self.permission_engine.check(call.tool_name, call.arguments)
            if current.effect != "ask":
                if current.effect == "allow":
                    self._emit_approval_state(on_state, call, DECISION_REUSE, decision="allow_session", code="lock_reuse")
                    return DECISION_REUSE
                return "deny"
            return await ask()

    async def _ask(self, request: PermissionRequest, tool_name: str) -> str:
        """走升级回调或本 Agent 的审批通道；返回 allow_once / allow_session / allow_always / deny。

        子 Agent 的升级回调优先——它把请求转给父界面，并可以标注「来自哪个子
        Agent」；没有回调（或回调不处理）时退回本 Agent 自己的审批通道。
        """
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

    async def _execute(self, calls: list[ToolCallComplete], mode: PlanMode, conv: Conversation, *, on_complete: Callable[[ToolCallComplete, Result], None] | None = None, audit: Callable[..., None] | None = None, timings: dict[str, tuple[float, float | None]] | None = None) -> AsyncGenerator[tuple[ToolCallComplete, Result | ToolEvent | None], None]:
        """按只读连续批次并发执行，写操作和命令保持串行。"""
        received_at = time.perf_counter()
        completed_ids: set[str] = set()
        completed_results: dict[str, Result] = {}
        from .progress import StallPolicy
        miss_limit = (getattr(self, 'stall_policy', None) or StallPolicy()).discovery_misses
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

        if len(calls) > 1 and any(call.tool_name == 'ask_user' for call in calls):
            from ..harness_profile import is_legacy
            _pseudo_readonly = {'load_skill', 'update_plan', 'review_ui'}
            has_mutating = any(
                call.tool_name != 'ask_user' and (
                    call.tool_name in _pseudo_readonly
                    or call.tool_name.startswith('mcp__')
                    or not self.registry.is_read_only(call.tool_name)
                )
                for call in calls
            )
            if is_legacy() or has_mutating:
                for call in calls:
                    yield call, None
                    result = Result('追问必须单独提交；本批所有操作均未执行。', True, 'clarification_isolation')
                    complete(call, result)
                    yield call, result
                return
        # 并发批次里的审批必须串行：一次 gather 里可能有多个调用同时要确认，
        # 不串行就会同时弹好几个框，用户的答复落到哪一个上全看谁先到。
        approval_lock = asyncio.Lock()
        index = 0
        while index < len(calls):
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError()
            parallel = self.registry.can_run_in_parallel(calls[index].tool_name)
            end = index + 1
            if parallel:
                while end < len(calls) and self.registry.can_run_in_parallel(calls[end].tool_name):
                    end += 1
            batch = calls[index:end]
            # A queue also carries approval states while a single mutating
            # tool waits. Batch boundaries still serialize writes and commands.
            queue: asyncio.Queue[tuple[ToolCallComplete, Result | ToolEvent | BaseException | None]] = asyncio.Queue()
            pending = iter(batch)
            queued_at = time.perf_counter()
            dispatched_ids: set[str] = set()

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
                            result = await self._execute_one(call, mode, conv, approval_lock,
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
                        # Forward even a plugin's non-Exception exit. The
                        # consumer re-raises it and drains sibling workers.
                        queue.put_nowait((call, exc))
                        return

            workers = [asyncio.create_task(worker()) for _ in range(min(self.max_parallel_tools, len(batch)))]
            remaining = len(batch)
            started_ids: set[str] = set()
            yielded_end_ids: set[str] = set()
            interrupted = False
            steer_deadline = 0.0
            loop = asyncio.get_running_loop()
            steer_event = asyncio.Event()
            self.steering.subscribe_waiter(loop, steer_event)
            try:
                while remaining:
                    # 同一条口径：判断在取事件之前每一拍都做，不能只写进超时分支——
                    # 工具不断上报状态时 `queue.get()` 立即返回，超时分支就永远轮不到。
                    if self.steering.pending:
                        if not steer_deadline:
                            steer_deadline = time.monotonic() + pkg_symbol('STEERING_INTERRUPT_GRACE', STEERING_INTERRUPT_GRACE)
                        elif time.monotonic() >= steer_deadline:
                            interrupted = True
                            break
                    else:
                        steer_deadline = 0.0
                    try:
                        call, queued_result = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        if steer_deadline:
                            try:
                                call, queued_result = await asyncio.wait_for(
                                    queue.get(), max(0.0, steer_deadline - time.monotonic()))
                            except TimeoutError:
                                continue
                        else:
                            steer_event.clear()
                            if self.steering.pending:
                                continue
                            wait_get = asyncio.create_task(queue.get())
                            wait_steer = asyncio.create_task(steer_event.wait())
                            dequeued = False
                            try:
                                done_tasks, _ = await asyncio.wait(
                                    (wait_get, wait_steer),
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                if wait_get in done_tasks:
                                    call, queued_result = wait_get.result()
                                    dequeued = True
                                else:
                                    wait_get.cancel()
                                    await asyncio.gather(wait_get, return_exceptions=True)
                                    # If queue.get() completed in the tick before cancel() took effect,
                                    # keep the dequeued item instead of silently losing it and stalling.
                                    if not wait_get.cancelled() and wait_get.exception() is None:
                                        call, queued_result = wait_get.result()
                                        dequeued = True
                            finally:
                                if not wait_steer.done():
                                    wait_steer.cancel()
                                    await asyncio.gather(wait_steer, return_exceptions=True)
                                if not wait_get.done():
                                    wait_get.cancel()
                                    await asyncio.gather(wait_get, return_exceptions=True)
                            if not dequeued:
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
                # A step abandoned mid-flight may already have reached its target:
                # record it as unverified now, or it keeps looking like it is still
                # running and resume cannot tell a stop from a live process.
                import sqlite3
                journal = self.execution_journal
                if journal is not None and self.execution_id:
                    try:
                        await asyncio.shield(asyncio.to_thread(journal.interrupt, self.execution_id))
                    except (sqlite3.Error, OSError):
                        logging.getLogger(__name__).warning('中断状态未能落库', exc_info=True)
                raise
            finally:
                self.steering.unsubscribe_waiter(loop, steer_event)
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
            if interrupted:
                # 中止必须留痕：结果逐个补齐（历史里 tool_use 与 tool_result 仍然
                # 成对），模型下一条请求就能看到"哪一步被补充打断、可能留下半成品"，
                # 而不是看到一条凭空消失的步骤。
                self._steering_interrupted.extend(
                    call.tool_name for call in calls[index:]
                    if (call.tool_id in started_ids or call.tool_id in dispatched_ids)
                    and call.tool_id not in completed_ids
                )
                for pending_call in calls[index:]:
                    if pending_call.tool_id in completed_ids:
                        if pending_call.tool_id not in yielded_end_ids:
                            if pending_call.tool_id not in started_ids:
                                yield pending_call, None
                            yield pending_call, completed_results[pending_call.tool_id]
                        continue
                    if pending_call.tool_id not in started_ids:
                        # 还没轮到它：界面补一条 START，否则中止提示会挂空行上。
                        yield pending_call, None
                    result = Result(STEERING_INTERRUPTED_NOTICE, True, 'user_steering_interrupted')
                    complete(pending_call, result)
                    yield pending_call, result
                if audit is not None:
                    audit('steering_interrupt', tool_ids=[call.tool_id for call in calls[index:]],
                          grace_ms=round(pkg_symbol('STEERING_INTERRUPT_GRACE', STEERING_INTERRUPT_GRACE) * 1000, 3))
                return
            index = end
            if self.pending_clarification is not None and index < len(calls):
                for skipped in calls[index:]:
                    yield skipped, None
                    result = Result('已进入等待用户答复状态，后续调用未执行。', True, 'clarification_isolation')
                    complete(skipped, result)
                    yield skipped, result
                return
