"""Inspect executions and safely continue within both old and current grants."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
import json

from typing import Any

from .base import BaseTool, Result, schema


class TaskExecutions(BaseTool):
    name = 'task_executions'
    read_only = True
    description = '查看当前工作区的持久化执行记录。无参数列出最近记录；execution_id 返回步骤与验收状态，不返回历史对话。'
    parameters = schema([], execution_id='执行记录 ID（不是定时任务定义 ID）')

    async def _execute(self, args: dict[str, Any]) -> Result:
        from ..execution import ExecutionJournal
        from ..agent.context import current_caller
        from .ctx import cwd_from_ctx
        caller = current_caller()
        parent = caller[0] if caller else None
        journal = (parent.execution_journal if parent is not None else None) or ExecutionJournal(
            parent.cwd if parent is not None else cwd_from_ctx() or self.cwd)
        if args.get('execution_id'):
            run = await asyncio.to_thread(journal.get, args['execution_id'])
            value = {key: run[key] for key in ('id', 'status', 'updated', 'report')}
            value['steps'] = [{key: step[key] for key in ('tool_id', 'name', 'status', 'read_only')}
                              for step in run['steps']]
        else:
            value = await asyncio.to_thread(journal.list)
        return Result(json.dumps(value, ensure_ascii=False))


class ContinueTask(BaseTool):
    name = 'continue_task'
    timeout = 1800
    description = ('续做指定 execution_id 的中断或部分完成任务。沿用已存对话、已完成步骤和原权限上限，'
                   '同时遵守当前授权。已确认完成的同参数操作复用结果；结果未知的外部操作须由用户核对，不能自动重试。')
    parameters = schema(['execution_id'], execution_id='task_executions 返回的执行记录 ID')

    async def _execute(self, args: dict[str, Any]) -> Result:
        from ..agent import Agent
        from ..agent.context import current_caller
        from ..execution import ExecutionJournal, RecoveryBlocked
        from ..permission import PermissionEngine
        from ..runtime_services import snapshot_mcp
        caller = current_caller()
        if caller is None:
            return Result('续做必须从当前 Agent 的授权上下文发起', True, 'permission_denied')
        parent, _ = caller
        journal = parent.execution_journal or ExecutionJournal(parent.cwd)
        try:
            with journal.claim(args['execution_id']):
                conversation, run = await asyncio.to_thread(journal.restore, args['execution_id'], claimed=True)
                policy = run['policy']
                live = snapshot_mcp(parent.cwd, registry=parent.registry)
                if any(live.get(name) != fingerprint for name, fingerprint in policy.get('mcp_servers', {}).items()):
                    raise RecoveryBlocked('原任务使用的 MCP 服务配置已改变或未连接，请重新核对授权')
                allowed = [name for name in policy.get('allowed_tools', []) if parent._tool_allowed(name)
                           and (parent.tool_filter is None or parent.tool_filter(name))]
                engine = PermissionEngine(parent.cwd, mode=policy.get('permission_mode', 'default'),
                                          sandbox=parent.registry.sandbox, parent=parent.permission_engine)
                engine.adopt_session_grants(parent.permission_engine)
                from ..agent import Agent, AgentOptions, AgentRuntime
                child = Agent(
                    parent.provider,
                    parent.registry,
                    policy.get('system_prompt') or parent.system,
                    options=AgentOptions(
                        cwd=parent.cwd,
                        dont_ask=parent.dont_ask,
                        origin=policy.get('origin', 'main'),
                        allowed_tools=allowed,
                        denied_tools=list(parent.denied_tools | {'continue_task'}),
                        max_iterations=min(parent.max_iterations, policy.get('max_iterations', parent.max_iterations)),
                        tool_loading=parent.tool_loading,
                    ),
                    runtime=AgentRuntime(
                        permission_engine=engine,
                        permission_prompt=parent.permission_prompt,
                        active_skills=parent.active_skills,
                        summary_provider=(parent.context_manager.summary_provider
                                          if parent.context_manager is not None else None),
                        hook_engine=parent.hook_engine,
                    ),
                )
                child.execution_journal, child.resume_execution_id = journal, run['id']
                conversation.add_user('用户要求从此中断位置继续完成原目标。先检查实际状态，保留已完成步骤；'
                                      '不要重复发送、提交、生成或其他已完成操作。不能扩大原授权。完成后用 verify_task 验收。')
                error, outcome = None, 'failed'
                async with aclosing(child.run(conversation)) as events:
                    async for event in events:
                        if event.err:
                            error = type(event.err).__name__
                        if event.outcome:
                            outcome = event.outcome
                report = child.completion_report
                passed = not error and outcome == 'answered' and report.get('status') in {'completed', 'answered'}
                value = {'execution_id': child.execution_id, 'resumed_from': run['id'],
                         'answer': child._final_text(conversation), 'verification': report, 'error': error}
                return Result(json.dumps(value, ensure_ascii=False), not passed,
                              'ok' if passed else 'continuation_incomplete',
                              verification={'status': 'passed' if passed else 'failed', 'report': report})
        except RecoveryBlocked as exc:
            return Result(str(exc), True, 'recovery_required')
