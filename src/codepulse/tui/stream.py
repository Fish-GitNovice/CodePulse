"""流式消费与计时：把 Provider 的事件流接到界面上。

consume_stream 由 app 提交为后台 asyncio task 运行；tick 由 app 的
set_interval 驱动。两者都通过 app 对象访问状态（app.py 持有全部状态，
这里只做"事件 → 界面"的搬运）。

事件分派用 isinstance：这是 Agent Loop 消费端的雏形——
ToolCallComplete 分支会把事件交给工具执行器。
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
import time

from ..agent import Agent, AgentOptions, AgentRuntime, ToolPhase
from ..background import background_scope
from ..permission.sandbox import scoped_worktree_sandbox
from ..tool import with_cwd
from ..verification import display_outcome
from .transcript import Transcript


def tick(app) -> None:
    """定时器回调：推进等待动画帧并刷新「思考中 / 正在输出」计时。"""
    if app.stream_task is None or app.compacting:
        return
    app.frame_index = (app.frame_index + 1) % len(app.FRAMES)
    app.refresh_streaming_view()


async def consume_stream(app) -> None:
    """消费单轮 Agent 事件；历史归 Agent 管理，UI 不再重复写入回复。"""
    terminal = None
    reply_review_provider = None
    try:
        await app.session_controller.flush_checkpoints()
        system = app.agent_system_prompt()
        if app.team_mgr is not None:
            from ..team.coordinator import lead_prompt
            system += lead_prompt(worktree_enabled=getattr(app, "worktree_mgr", None) is not None)
            if app.team_mgr.list():
                import json
                system += "\nCurrent teams: " + json.dumps([t.snapshot() for t in app.team_mgr.list()], ensure_ascii=False)
        if app.coordinator_mode:
            from ..team.coordinator import SYSTEM_SUFFIX
            system += SYSTEM_SUFFIX
        from ..config import ProviderConfig
        from ..llm import lazy_reply_review_provider_for
        active_cfg = getattr(app, "provider_config", None)
        if not isinstance(active_cfg, ProviderConfig):
            providers = getattr(app, "providers", ()) or ()
            idx = getattr(app, "provider_index", 0)
            if isinstance(idx, int) and 0 <= idx < len(providers) and isinstance(providers[idx], ProviderConfig):
                active_cfg = providers[idx]
        if isinstance(active_cfg, ProviderConfig):
            reply_review_provider = lazy_reply_review_provider_for(
                active_cfg,
                enabled=bool(getattr(getattr(app, "preferences", None), "reply_review_enabled", True)),
            )
        agent = app.session_controller.create_agent(
            app.provider,
            app.registry,
            system,
            options=AgentOptions(
                version=app.version,
                cwd=app.effective_cwd(),
                max_iterations=app.preferences.max_iterations,
            ),
            runtime=AgentRuntime(
                permission_engine=app.permission_engine,
                permission_prompt=app.permission_prompt,
                on_loop_complete=app.on_loop_complete,
                active_skills=app.active_skills,
                hook_engine=app.hook_engine,
                tool_filter=app.team_tool_filter,
                summary_provider=getattr(app, "summary_provider", None),
                reply_review_provider=reply_review_provider,
            ),
            agent_factory=Agent,
        )
        from ..model_scope import execution_source
        agent.model_source = execution_source(app)
        app._active_agent = agent
        # 进入 Worktree 后，本轮所有工具调用都以副本目录为工作目录（explicit cwd，
        # 不改进程 cwd）；没进 Worktree 时 with_cwd("") 是空操作。后台任务按会话
        # 归属记账，退出时按会话终止，和桌面端共用同一层。
        with (
            scoped_worktree_sandbox(app.registry, app.permission_engine, app.active_cwd),
            with_cwd(app.active_cwd),
            background_scope(app.cwd, getattr(app, "session_id", "")),
        ):
            async with aclosing(app.session_controller.run(agent, mode=app.turn_mode)) as stream:
                async for event in stream:
                    if getattr(event, 'user_message', ''):
                        from .view import user_block
                        app.query_one('#log', Transcript).finish_typing()
                        app.query_one('#log', Transcript).write(user_block(event.user_message))
                        app.cur_reply = ''
                    if app._session_closing:
                        return
                    # 过程详情：轮次 / 首个输出时刻 / 本轮累计 token。状态行和
                    # 耗时行据此显示「第 N 轮 · ↑x ↓y · 首字 Ns」，排查"卡在哪一步"。
                    if event.iteration:
                        app.turn_iteration = max(app.turn_iteration, event.iteration)
                    if app.first_output_at is None and (event.text or event.thinking or event.tool):
                        app.first_output_at = time.monotonic()
                    if event.notice:
                        app.show_notice(event.notice, event.notice_kind)
                    elif getattr(event, "retry", None) is not None:
                        retry = event.retry
                        if getattr(retry, "phase", "") not in {"started", "interrupted"}:
                            app.show_notice(
                                f"请求失败（{retry.reason}），正在自动重试（第 {retry.attempt}/{retry.limit} 次）…",
                                "retry",
                            )
                    if getattr(event, 'plan', None) is not None:
                        app.show_notice('计划进度：\n' + '\n'.join(
                            {'pending': '○', 'in_progress': '◉', 'completed': '✓'}.get(step.status, '○') + ' ' + step.title
                            for step in event.plan.steps), 'plan')
                    if event.compact:
                        status = event.compact
                        label = "自动压缩" if status.reason == "auto" else "超限恢复"
                        if status.phase == "before":
                            text = f"[上下文] 正在{label}（约 {status.before:,} tokens）…"
                        elif status.phase == "after":
                            text = f"[上下文] {label}完成：约 {status.before:,} → {status.after:,} tokens。"
                        else:
                            text = f"[上下文] {status.error}"
                        app.show_notice(text, "context")
                    if event.reset_text:
                        app.cur_reply = ""
                        app.query_one("#log", Transcript).reset_typing()
                        app.refresh_streaming_view()
                    review_usage = getattr(event, "usage_purpose", "") in {"reply_review", "reply_calibration", "decision_check"}
                    if event.input_tokens:
                        app.total_input_tokens += event.input_tokens
                        app.turn_input_tokens += event.input_tokens
                    if event.input_tokens and not review_usage:
                        app.input_tokens = event.input_tokens
                        # usage 锚点更新后重算上下文占用（状态栏的 ctx 百分比）。
                        app._update_context_meter()
                    if event.output_tokens:
                        if not review_usage:
                            app.output_tokens += event.output_tokens
                        app.total_output_tokens += event.output_tokens
                        app.turn_output_tokens += event.output_tokens
                    # 仅在收到模型用量时替换缓存计数，包含明确为零的计数。
                    if not review_usage and (event.input_tokens or event.output_tokens
                                             or event.cache_read or event.cache_write
                                             or (event.stop_reason and not event.done)):
                        app.cache_read = event.cache_read
                        app.cache_write = event.cache_write
                    if getattr(event, "thinking", ""):
                        app.append_thinking(event.thinking)
                    if event.text:
                        app.append_reply(event.text)
                    if event.commit:
                        app.commit_reply()
                    if event.tool:
                        if event.tool.phase == ToolPhase.END:
                            app.finish_tool(event.tool)
                        else:
                            app.show_tool(event.tool)
                    # Let the generator run past its final yield so Agent._run
                    # exits normally instead of hitting GeneratorExit on aclose().
                    if event.err:
                        terminal = event
                    elif event.done and (terminal is None or not terminal.err):
                        terminal = event
        # Closing the stream persists the execution journal and releases its
        # lease. Keep the UI busy until that asynchronous cleanup finishes;
        # otherwise a new submission or shutdown can race the previous turn.
        if terminal is not None and not app._session_closing:
            if terminal.err:
                app.finish_with_error(terminal.err)
            elif terminal.stop_reason == "cancelled":
                app.finish_with_cancelled()
            else:
                outcome = display_outcome(terminal)
                waiting = outcome == 'needs_input'
                # finish_with_success 提交并清空 cur_reply，必须在它之前判断是否需要补显。
                if waiting and agent.pending_clarification is not None and not app.cur_reply:
                    app.append_reply(agent.pending_clarification.render())
                app.finish_with_success(animate=True)
                if outcome == 'partial':
                    app.show_notice('任务部分完成，请核对验收结果。')
                elif outcome == 'blocked':
                    app.show_notice('任务受阻，请查看回复中的原因。')
                if waiting:
                    app.show_notice('等待补充信息，请直接输入答复继续。')
    except asyncio.CancelledError:
        # Agent.run normally converts cancellation into a balanced terminal event.
        # This branch covers cancellation between two event deliveries.
        if not app._session_closing:
            app.finish_with_cancelled()
    except Exception as err:  # 分类异常统一在此展示：显示错误但不退出
        if not app._session_closing:
            app.finish_with_error(err)
    finally:
        app._active_agent = None
        if reply_review_provider is not None:
            from ..runtime_services import close_provider
            await asyncio.gather(close_provider(reply_review_provider), return_exceptions=True)
