"""Workspace mutation tracking, write read-back verification, and project-rule execution.

Extracted from :mod:`codepulse.agent.runner_tools` as a focused composition
collaborator so tool execution, recovery replay, and post-write verification
stay modular and below file/function complexity limits.
"""
from __future__ import annotations

import ast
import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from ..llm import ToolCallComplete
from ..mutations import file_lock, path_lock
from ..permission import FILE_TOOLS, PermissionRequest
from ..permission.models import DECISION_UNAVAILABLE
from ..tool import BaseTool, Result
from .types import _DIRECTIVE_SPOOF, _TEAM_SIBLING_TOOLS

if TYPE_CHECKING:  # pragma: no cover
    from .runner_tools import _AgentToolsMixin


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


def snapshot_workspace_mtimes(root: Path) -> dict[str, tuple[int, int]] | None:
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
                    if (
                        depth < _WORKSPACE_STAMP_MAX_DEPTH
                        and name not in _WORKSPACE_STAMP_SKIP_DIRS
                        and not name.startswith('.venv')
                    ):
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


def collect_arg_strings(value: Any, *, max_depth: int = 4, limit: int = 32) -> list[str]:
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


def syntax_check_note(path: Path, raw: bytes) -> str:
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


class ToolExecutionPipeline:
    """Explicit collaborator for project-rule gating, replay, invocation, and write verification."""

    def __init__(self, agent: _AgentToolsMixin) -> None:
        self.agent = agent

    async def execute_with_project_rules(self, call: ToolCallComplete) -> Result:
        agent = self.agent
        if agent.steering.pending:
            return Result('用户有新的补充要求，此步骤尚未执行；先处理新消息再决定操作。',
                          True, 'user_steering_pending')
        is_builtin = agent.registry.is_builtin_tool(call.tool_name)
        rule_denial = await self._enforce_project_rules(call, is_builtin)
        if rule_denial is not None:
            return rule_denial
        if not is_builtin and agent.permission_engine is not None:
            denied = agent.permission_engine.effect_denial(call.tool_name, call.arguments)
            if denied is not None:
                return Result(denied.reason, True, denied.code, failed_before_mutation=True)

        from ..execution import encoded, is_query_action
        fingerprint = hashlib.sha256(encoded([call.tool_name, call.arguments]).encode()).hexdigest()
        browser_open = call.tool_name == 'browser' and call.arguments.get('action') == 'open'
        browser_close = (call.tool_name == 'browser' and call.arguments.get('action') == 'close'
                         and not call.arguments.get('page_id'))
        idempotent = call.tool_name == 'start_preview' or browser_close
        query_action = is_query_action(call.arguments)
        if fingerprint in agent._uncertain_calls and not idempotent:
            return Result('此前相同操作的结果尚未确认，未再次提交；请先核对实际状态。', True, 'recovery_required')

        journal = agent.execution_journal
        if journal is not None and agent.execution_id:
            claimed = await asyncio.to_thread(
                journal.intent,
                agent.execution_id,
                call,
                agent.registry.is_read_only(call.tool_name) and not call.tool_name.startswith('mcp__'),
            )
            if not claimed:
                return Result(
                    '此前相同步骤已记录执行结果或状态待核对，未重复执行；请先核对实际状态。',
                    True,
                    'already_executed',
                )

        cached = (
            None if idempotent or query_action
            or (browser_open and agent._browser_was_closed)
            or (call.tool_name == 'run' and agent._workspace_mutated)
            else agent._recovered_results.get(fingerprint)
        )
        pre_write_tool = agent.registry.get(call.tool_name) if (cached is None and call.tool_name in {'write', 'edit'}) else None
        if cached is not None:
            result = await self._replay_recovered(call, cached, is_builtin)
        else:
            result = await self._invoke_registry(call)

        if cached is None and not result.is_error and call.tool_name in {'write', 'edit'}:
            result = await self._verify_write_edit(call, result, pre_write_tool)
        elif not result.is_error and call.tool_name == 'apply_patch':
            self._handle_apply_patch_success(call)
        elif cached is None and not result.is_error and not agent._tool_is_read_only(call.tool_name):
            await self._reconcile_mutating_success(call, is_builtin)

        if journal is not None and agent.execution_id:
            await asyncio.to_thread(journal.complete, agent.execution_id, call, result)
        await self._update_uncertainty_state(
            call, result, fingerprint, cached=cached, is_builtin=is_builtin,
            browser_open=browser_open, browser_close=browser_close,
        )
        return result

    async def _enforce_project_rules(self, call: ToolCallComplete, is_builtin: bool) -> Result | None:
        agent = self.agent
        path = call.arguments.get('path')
        if not (is_builtin and call.tool_name in FILE_TOOLS and isinstance(path, str) and path.strip()):
            return None
        try:
            entry = await asyncio.to_thread(
                agent._project_rules.load, path, strict=not agent.registry.is_read_only(call.tool_name),
            )
        except (OSError, ValueError, RuntimeError, UnicodeError) as exc:
            return Result(f'无法检查适用项目规范，操作未执行：{exc}', True, 'project_instructions_unavailable')
        if entry and entry[1] and not agent._project_rules.trusted(entry):
            scope, rules, digest = entry
            agent._project_rules.observe((scope, '', ''))
            if agent.registry.is_read_only(call.tool_name):
                entry = None
            else:
                approval = PermissionRequest(
                    "project_instructions", {"directory": scope}, rules,
                    "允许本轮将该目录的项目规范发送给模型？内容变化后需重新确认。",
                    "project_instructions", detail=rules, options=("allow_once", "deny"),
                )
                answer = (DECISION_UNAVAILABLE if agent.dont_ask else
                          await agent._ask(approval, "project_instructions"))
                if answer != "allow_once":
                    return Result("目录规范未获授权，未发送给模型，本次修改未执行。",
                                  True, "project_instructions_unavailable")
                agent._project_rules.confirm(scope, digest)
        unseen = agent._project_rules.observe(entry)
        if unseen and not agent.registry.is_read_only(call.tool_name):
            return Result('已加载目标目录的项目规范，本次修改尚未执行。请先核对下一次请求中的适用目录规范，再提交修改。',
                          True, 'project_instructions_required')
        return None

    async def _replay_recovered(self, call: ToolCallComplete, cached: dict[str, Any], is_builtin: bool) -> Result:
        agent = self.agent
        result = Result(**cached)
        if is_builtin and call.tool_name in {'write', 'edit'}:
            try:
                def matches_recovery() -> bool:
                    file_tool = agent.registry.get(call.tool_name)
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
                return Result('先前操作已完成，但当前文件与旧结果不一致；未覆盖或重放。'
                              '请先读取当前文件，依据用户目标和已有授权决定后续修改。',
                              True, 'local_state_changed')
        elif is_builtin and call.tool_name == 'apply_patch':
            from ..verification import postimage_matches
            images = (result.verification or {}).get('postimage')
            if not images or not await asyncio.to_thread(postimage_matches, images, agent.registry.sandbox):
                return Result('补丁目标已变化或没有完整回执，请重新检查，未重放补丁。',
                              True, 'local_state_changed')
        elif is_builtin and call.tool_name == 'run':
            prior_summary = str(cached.get('content') or '').strip()
            if len(prior_summary) > 300:
                prior_summary = prior_summary[:300] + '…'
            detail = f'\n原执行回执摘录：{prior_summary}' if prior_summary else ''
            return Result(
                '此前执行中该命令已运行并记录完成，续做时未重复执行，旧输出可能已过期；'
                '请勿将旧结果视为当前实时状态，如需复查请先核对当前状态或调整命令/参数。' + detail,
                True,
                'already_executed',
            )
        return result

    async def _invoke_registry(self, call: ToolCallComplete) -> Result:
        agent = self.agent
        try:
            execute_fn = agent.registry.execute
            cached_exec = agent._execute_accepts_validate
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
                agent._execute_accepts_validate = (execute_fn, accepts_validate)
            if accepts_validate:
                result = await execute_fn(call.tool_name, call.arguments, validate=False)
            else:
                result = await execute_fn(call.tool_name, call.arguments)
            if not isinstance(result, Result):
                raise TypeError('Tool did not return Result')
            return result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            from ..llm import safe_error_text
            detail = ' '.join(safe_error_text(exc, 300).split())
            logging.getLogger(__name__).warning('tool %s failed (%s): %s', call.tool_name, type(exc).__name__, detail)
            return Result(f'工具内部异常（{type(exc).__name__}）：{detail}。未能取得完整结果；'
                          '请先核对执行状态，再决定是否重试。', True, 'internal_error')

    async def _verify_write_edit(self, call: ToolCallComplete, result: Result, pre_write_tool: Any) -> Result:
        agent = self.agent
        write_tool = agent.registry.get(call.tool_name) or pre_write_tool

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
                from ..ui_quality import probe_ui_content
                result.ui_probe = probe_ui_content(path, content)
            note = syntax_check_note(path, content) if passed else ''
            if (passed and call.tool_name == 'write' and getattr(agent, 'verify_source_versions', False)
                    and agent.registry.is_builtin_tool('write')):
                from .source_versions import version_note
                evidence = version_note(agent, path, call.tool_id)
                if evidence:
                    detail += '。' + evidence
            if passed and call.tool_name == 'write' and agent.registry.is_builtin_tool('write'):
                from .aggregate_evidence import coverage_note
                note = '\n'.join(filter(None, (note, coverage_note(agent, call.tool_id, content))))
            return {'status': 'passed' if passed else 'failed', 'path': str(path),
                    'sha256': digest, 'scope': 'written_content',
                    'detail': detail, 'syntax_note': note}

        try:
            verification = await asyncio.to_thread(check_write)
            note = verification.pop('syntax_note', '')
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
                if note:
                    result.content += f'\n⚠ {note}；请顺手修复后再继续。'
                self._clear_nonzero_exit_locks()
                if agent.permission_engine is not None:
                    from ..permission.task_trust import exec_config_reason
                    if exec_config_reason(verification.get('path') or call.arguments.get('path', '')):
                        agent.permission_engine.mark_exec_config_dirty()
            return result
        except (OSError, ValueError, UnicodeError, KeyError, RuntimeError) as exc:
            return Result(f'写入后的文件核验失败：{exc}', True, 'verification_failed')

    def _clear_nonzero_exit_locks(self) -> None:
        agent = self.agent
        agent._uncertain_calls.difference_update(agent._nonzero_exit_runs)
        agent._nonzero_exit_runs.clear()
        agent._nonzero_exit_workspace_snapshot = None
        agent._workspace_mutated = True

    def _handle_apply_patch_success(self, call: ToolCallComplete) -> None:
        agent = self.agent
        self._clear_nonzero_exit_locks()
        if agent.permission_engine is not None:
            from ..permission.task_trust import exec_config_reason
            from ..tool.apply_patch import PatchError, extract_patch_targets
            try:
                for _op, target_path in extract_patch_targets(str(call.arguments.get('patch', ''))):
                    if exec_config_reason(target_path):
                        agent.permission_engine.mark_exec_config_dirty()
                        break
            except PatchError:
                pass

    async def _reconcile_mutating_success(self, call: ToolCallComplete, is_builtin: bool) -> None:
        agent = self.agent
        prior_snapshot = agent._nonzero_exit_workspace_snapshot
        changed_files: set[str] = set()
        if prior_snapshot is not None:
            after_snapshot = await asyncio.to_thread(snapshot_workspace_mtimes, Path(agent.cwd))
            if after_snapshot is not None and after_snapshot != prior_snapshot:
                changed_files = (
                    {p for p, meta in after_snapshot.items() if prior_snapshot.get(p) != meta}
                    | {p for p in prior_snapshot if p not in after_snapshot}
                )
        custom_mutated = (not is_builtin) and (call.tool_name not in _NON_WORKSPACE_MUTATION_TOOLS)
        if custom_mutated or changed_files:
            self._clear_nonzero_exit_locks()
            if agent.permission_engine is not None:
                from ..permission.task_trust import exec_config_reason
                candidates = changed_files or collect_arg_strings(call.arguments)
                if any(exec_config_reason(item) for item in candidates):
                    agent.permission_engine.mark_exec_config_dirty()

    def _allow_probe_retry(self, call: ToolCallComplete, result: Result) -> bool:
        # A script name or stderr alone cannot establish idempotence. Require
        # explicit approval for the exact command and a matching transient error.
        command = call.arguments.get('command')
        if not isinstance(command, str) or not command or command in self.agent._probe_retries:
            return False
        simple_probe = re.fullmatch(
            r'(?:pwd|whoami|git (?:status|rev-parse HEAD)|(?:type|cat) [\w./-]+)', command,
        )
        goal = self.agent._task_goal
        quoted = f"`{command}`"
        authorized = (
            re.fullmatch(r'(?:python3?|py) [\w./-]+\.py', command)
            and quoted in goal and goal.count('`') == 2
            and re.search(r'健康|检查|探测|检测|验证', goal)
            and re.search(r'(?:运行|执行)\s*' + re.escape(quoted) + r'[^。！？\n]*?(?:临时|预热|transient error)'
                          r'[^。！？\n]*?(?:直接|请|可以|允许)(?:再运行|再执行|重试)一次', goal, re.I)
            and not re.search(r'禁止|不要|不得|不可|别再|不允许|不能|不应|无需重试|不重试', goal)
            and re.search(r'transient error|warming up|临时失败|预热中', result.content, re.I)
        )
        if not simple_probe and not authorized:
            return False
        self.agent._probe_retries.add(command)
        return True

    async def _update_uncertainty_state(
        self,
        call: ToolCallComplete,
        result: Result,
        fingerprint: str,
        *,
        cached: dict[str, Any] | None,
        is_builtin: bool,
        browser_open: bool,
        browser_close: bool,
    ) -> None:
        from ..execution import is_retryable_tool_error, mutation_uncertain

        agent = self.agent
        retryable_errors = getattr(agent, '_retryable_tool_errors', None)
        if (cached is None and not result.is_error
                and retryable_errors
                and not agent.registry.is_read_only(call.tool_name)
                and not call.tool_name.startswith('mcp__')):
            stale = {fp for fp in retryable_errors if fp != fingerprint}
            agent._uncertain_calls.difference_update(stale)
            retryable_errors.difference_update(stale)
        if mutation_uncertain(result, agent.registry.is_read_only(call.tool_name) and not call.tool_name.startswith('mcp__')):
            if (cached is None and is_builtin and call.tool_name == 'run' and result.code == 'nonzero_exit'
                    and self._allow_probe_retry(call, result)):
                return
            agent._uncertain_calls.add(fingerprint)
            if browser_open:
                agent._uncertain_browser_opens.add(fingerprint)
            elif call.tool_name == 'run' and result.code == 'nonzero_exit':
                agent._nonzero_exit_runs.add(fingerprint)
                if agent._workspace_mtime_snapshot_oversized:
                    agent._nonzero_exit_workspace_snapshot = None
                else:
                    root = Path(agent.cwd)
                    snap = await asyncio.to_thread(snapshot_workspace_mtimes, root)
                    agent._nonzero_exit_workspace_snapshot = snap
                    if snap is None and root.is_dir():
                        agent._workspace_mtime_snapshot_oversized = True
            elif (not is_builtin and not call.tool_name.startswith('mcp__')
                  and retryable_errors is not None
                  and is_retryable_tool_error(result)):
                retryable_errors.add(fingerprint)
        if (browser_close and not result.is_error
                and (result.verification or {}).get('scope') == 'browser_closed'):
            agent._uncertain_calls.difference_update(agent._uncertain_browser_opens)
            agent._uncertain_browser_opens.clear()
            agent._uncertain_calls.discard(fingerprint)
            agent._browser_was_closed = True

    def observe_tool_outcome(self, call: ToolCallComplete, result: Result) -> None:
        """Record team sibling discovery, RepairGuard read evidence, and untrusted taint."""
        agent = self.agent
        if (
            not result.is_error
            and agent._tool_loading is not None
            and (
                call.tool_name in _TEAM_SIBLING_TOOLS
                or (call.tool_name == "Agent" and bool(call.arguments.get("team_name")))
            )
        ):
            for sibling in _TEAM_SIBLING_TOOLS:
                if agent.registry.get(sibling) is not None:
                    agent._tool_loading.loaded.add(sibling)
        is_builtin_call = agent.registry.is_builtin_tool(call.tool_name)
        if is_builtin_call and call.tool_name == 'read' and not result.is_error and result.file_snapshot is not None:
            agent._repair_guard.observe(result.file_snapshot)
        if is_builtin_call and call.tool_name == 'read' and isinstance(call.arguments.get('path'), str):
            raw_read_path = call.arguments['path']
            if len(raw_read_path.lstrip()) >= 2 and raw_read_path.lstrip()[0] in '/\\' and raw_read_path.lstrip()[1] in '/\\':
                path = ''
            else:
                try:
                    path = str((Path(agent.cwd) / raw_read_path).resolve())
                except (OSError, RuntimeError, ValueError):
                    path = ''
            if path:
                if not result.is_error and result.file_snapshot is None:
                    agent._repair_guard.observe_preview(path, result.content)
                elif result.code == 'file_not_found':
                    agent._repair_guard.observe_missing(path)
                if result.is_error and result.code in {'decode_error', 'binary_file', 'csv_parse_error', 'document_read_error', 'non_numeric_column', 'size_limit'}:
                    agent._input_failures[path] = result.code
                elif not result.is_error and (result.file_snapshot is not None or call.arguments.get('count_rows') or call.arguments.get('stat')):
                    if (agent._input_failures.get(path) not in {'non_numeric_column', 'size_limit'}
                            or call.arguments.get('stat') or call.arguments.get('count_rows')):
                        agent._input_failures.pop(path, None)
        elif not is_builtin_call and agent._tool_is_read_only(call.tool_name) and agent._repair_guard.files:
            tracked_files = agent._repair_guard.files
            sandbox = getattr(agent.registry, 'sandbox', None)
            root_path = Path(agent.cwd).resolve()
            for raw_candidate in collect_arg_strings(call.arguments):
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
                            agent._repair_guard.observe((str(resolved), raw_bytes.decode('utf-8-sig')))
                    except (OSError, UnicodeDecodeError, ValueError):
                        pass
                elif result.is_error and result.code in {'file_not_found', 'not_found'} and not resolved.exists():
                    agent._repair_guard.observe_missing(str(resolved))
        if (not result.is_error and result.content
                and (call.tool_name in {'read', 'search', 'run', 'web_fetch', 'web_search', 'browser', 'browser_snapshot'}
                     or call.tool_name.startswith('mcp__')
                     or not is_builtin_call)):
            tainted_items: list[str] = []
            if agent.permission_engine is not None:
                user_context = getattr(agent, '_task_goal', '') + '\n' + '\n'.join(agent._task_updates)
                tainted_items = agent.permission_engine.record_untrusted_taint(
                    call.tool_name, result.content, user_text=user_context,
                )
            if tainted_items or _DIRECTIVE_SPOOF.search(result.content):
                agent._untrusted_directive_seen = True


__all__ = [
    'MAX_SYNTAX_CHECK_BYTES',
    'ToolExecutionPipeline',
    'collect_arg_strings',
    'snapshot_workspace_mtimes',
    'syntax_check_note',
]
