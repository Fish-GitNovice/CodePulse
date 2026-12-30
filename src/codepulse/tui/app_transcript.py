"""Streaming output, tool progress, and paginated session history mixin for :class:`CodePulseApp`."""
from __future__ import annotations

import asyncio
import json
import logging
import time

from textual.widgets import Static

from .. import sessions
from ..agent import ToolEvent, ToolPhase
from ..compact import ContextManager
from ..compact.manager import auto_compact_enabled
from ..editstat import EDIT_TOOLS, edit_stats
from ..execution import result_status
from ..failure_visibility import failure_state, recovered_tool_failures
from ..history_window import HISTORY_PAGE_RECORDS, INITIAL_HISTORY_RECORDS, history_window_start
from ..hook import Event as HookEvent
from ..llm import ThinkingBlock
from ..session.hooks import HookBinding
from ..tool import Result
from ..toolnames import canonical_tool_name
from ..verification import completion_notice
from .history import SessionScreen
from .transcript import Transcript
from .view import (
    assistant_block,
    elapsed_block,
    error_block,
    failure_context_block,
    hint_block,
    notice_block,
    stream_meta,
    streaming_view,
    tool_failure_notice,
    tool_line,
    tool_result_summary,
    turn_change_block,
    user_block,
)


class _TuiTranscriptMixin:
    """Streaming delta rendering, tool row lifecycle, and paginated session replay."""

    def append_reply(self, text: str) -> None:
        first_chunk = not self.cur_reply
        if first_chunk and text:
            self.commit_thinking()
        self.cur_reply += text
        self.query_one("#log", Transcript).append_reply(text)
        if first_chunk and text:
            # Attach the renderable once; subsequent deltas only fill its buffer.
            self.refresh_streaming_view()

    def append_thinking(self, text: str) -> None:
        """Show one safe activity signal per model step, never the private delta."""
        if text and not self.cur_thinking:
            self.cur_thinking = "正在分析任务…"
            if self.preferences.show_thinking:
                self.query_one("#log", Transcript).append_thinking(self.cur_thinking)
                self.refresh_streaming_view()

    def commit_thinking(self) -> None:
        self.query_one("#log", Transcript).commit_thinking()
        self.cur_thinking = ""

    def collect_thinking(self, thinking: str, signature: str) -> None:
        """ThinkingComplete 到达：把完整思考块（带签名）攒进本轮，随回复入库。"""
        self.turn_thinking.append(
            ThinkingBlock(thinking=thinking, signature=signature)
        )

    def show_notice(self, text: str, kind: str = "") -> None:
        """过程提示落到转录流：重试类（retry）是琥珀色警告，其余走上下文样式。"""
        self.query_one("#log", Transcript).write(notice_block(text, kind))

    def refresh_streaming_view(self) -> None:
        elapsed = max(0, int(time.monotonic() - self.turn_start))
        frame = self.FRAMES[self.frame_index % len(self.FRAMES)]
        meta = stream_meta(self.turn_iteration)
        log = self.query_one("#log", Transcript)
        thinking = log.typing_thinking if self.preferences.show_thinking else ""
        reply = log.typing_reply if self.cur_reply and log.typing_reply is not None else self.cur_reply
        working = bool(self.current_tools)
        typing_active = bool(reply and not isinstance(reply, str) and getattr(reply, "pending", False))
        # When 30fps typewriter already redraws #streaming, skip redundant 10fps spinner updates
        # until integer elapsed seconds, working state, meta, or reply/thinking object changes.
        stream_sig = (
            id(reply) if reply and not isinstance(reply, str) else reply,
            id(thinking) if thinking and not isinstance(thinking, str) else thinking,
            elapsed,
            "" if (typing_active and not working) else frame,
            meta,
            working,
        )
        if stream_sig != getattr(self, "_last_stream_sig", None):
            self._last_stream_sig = stream_sig
            # 工具行的状态由工具行自己原地更新（见 _refresh_running_tools），动态区
            # 只交代"整体在做什么"：有工具在跑就是执行中，否则是思考 / 输出。
            log.update_stream(streaming_view(reply, elapsed, frame, thinking, meta, working=working))
        self._refresh_running_tools(frame)
        if self.provider is not None:
            self._refresh_statusbar()

    def _refresh_running_tools(self, frame: str) -> None:
        """把仍在执行的工具行刷成当前动画帧与已耗时——原地更新，不新增行。"""
        if not self.current_tools:
            if getattr(self, "_tool_render_sigs", None):
                self._tool_render_sigs.clear()
            return
        now = time.monotonic()
        sigs = getattr(self, "_tool_render_sigs", None)
        if sigs is None:
            sigs = self._tool_render_sigs = {}
        width = self.size.width
        for tool_id, tool in self.current_tools.items():
            widget = self._tool_widgets.get(tool_id)
            if widget is None:
                continue
            started = self._tool_started_at.get(tool_id)
            elapsed = (now - started) if started is not None else None
            bucket = round(elapsed, 1) if elapsed is not None else None
            status = {
                'awaiting_approval': 'waiting',
                'denied': 'denied',
                'expired': 'denied',
                'unavailable': 'denied',
            }.get(tool.approval_status, 'running')
            sig = (tool.name, status, frame, bucket, width)
            if sigs.get(tool_id) == sig:
                continue
            sigs[tool_id] = sig
            widget.update(tool_line(
                tool.name, tool.arguments, status=status, frame=frame,
                duration=elapsed,
                width=width,
            ))

    def commit_reply(self, *, animate: bool = True) -> None:
        if self.cur_reply:
            frame = self.FRAMES[self.frame_index % len(self.FRAMES)]
            meta = stream_meta(self.turn_iteration)
            self.query_one("#log", Transcript).commit_reply(
                self.cur_reply, animate=animate, frame=frame, meta=meta,
            )
            self.cur_reply = ""

    def show_tool(self, tool: ToolEvent) -> None:
        should_refresh = True
        if tool.phase == ToolPhase.REQUESTED:
            status = {
                'awaiting_approval': 'waiting',
                'approved': 'running',
                'allow_once': 'running',
                'allow_session': 'running',
                'allow_always': 'running',
                'reuse': 'running',
                'legacy_broad_rule': 'running',
                'denied': 'denied',
                'expired': 'denied',
                'unavailable': 'denied',
            }.get(tool.approval_status, 'pending')
            if tool.approval_status:
                self.current_tools[tool.tool_id] = tool
            # 模型刚请求工具、参数还在流式解析：先占一行 pending，参数分片到达
            # 时原地补上路径/命令，START 时再换成 running——三个阶段共用同一行。
            widget = self._tool_widgets.get(tool.tool_id)
            if widget is None:
                self._tool_widgets[tool.tool_id] = self.query_one("#log", Transcript).write(
                    tool_line(tool.name, tool.arguments, status=status, width=self.size.width)
                )
            elif tool.arguments:
                widget.update(tool_line(tool.name, tool.arguments, status=status, width=self.size.width))
                should_refresh = bool(tool.approval_status)
            else:
                should_refresh = bool(tool.approval_status)
        elif tool.phase == ToolPhase.START:
            self.commit_thinking()
            self.current_tools[tool.tool_id] = tool
            self._tool_started_at[tool.tool_id] = time.monotonic()
            # 状态（○ → ⠋ → ✓/✗）在这一行里原地变化，同一个工具全程只占一行，
            # 不会"开始时写一行、运行时又画一遍"。
            widget = self._tool_widgets.get(tool.tool_id)
            if widget is None:
                widget = self.query_one("#log", Transcript).write(
                    tool_line(tool.name, tool.arguments, status="running", width=self.size.width)
                )
                self._tool_widgets[tool.tool_id] = widget
            else:
                widget.update(tool_line(tool.name, tool.arguments, status="running",
                                        width=self.size.width))
        if should_refresh:
            self.refresh_streaming_view()

    def finish_tool(self, tool: ToolEvent) -> None:
        started = self._tool_started_at.pop(tool.tool_id, None)
        duration = time.monotonic() - started if started is not None else None
        # 行数增减只对真正落盘的编辑有意义：失败 / 出错的编辑不记账、不显示，
        # 否则「已编辑 N 个文件」会把没发生的改动也算进去（桌面端以检查点比对兜底，
        # 终端直接用即时数字，所以这里必须更保守）。
        failed = tool.result is not None and tool.result.is_error
        state = (failure_state(failed, tool.result.code, tool.execution_status)
                 if tool.result is not None else 'end')
        stats = edit_stats(tool.name, tool.arguments) if (tool.name in EDIT_TOOLS and not failed) else None
        if stats is not None:
            path = tool.arguments.get("path") or tool.arguments.get("file_path")
            if path and (stats[0] or stats[1]):
                self._turn_edits.append((str(path), stats[0], stats[1]))
        # 先把工具行定格（✓/✗ + 实际耗时），再补结果行——顺序反了的话结果会
        # 跑到状态还没更新的那一行上面。
        widget = self._tool_widgets.pop(tool.tool_id, None)
        if widget is not None:
            widget.update(tool_line(tool.name, tool.arguments,
                                    status='error' if state == 'failed' else
                                    'uncertain' if state == 'uncertain' else
                                    'notice' if state == 'notice' else 'ok',
                                    duration=duration, width=self.size.width))
        detail = None
        if tool.result is not None:
            log = self.query_one('#log', Transcript)
            if failed:
                detail = log.write_animated(tool_failure_notice(tool.result, state))
            else:
                # 成功的工具补一行结果摘要（⎿ 内容行 + 退出码/行数增减）：终端里
                # 否则看不到工具到底返回了什么。耗时留在工具行上，这里不再重复。
                # 与失败行一样走打字机：工具交接时正文还在逐字揭示，结果行突然
                # 整块弹出会打断节奏。
                detail = log.write_animated(
                    tool_result_summary(tool.result, stats=stats))
        self._tool_outcomes[tool.tool_id] = tool
        self._finished_tool_widgets[tool.tool_id] = (widget, detail)
        recovered = recovered_tool_failures(self._tool_outcomes.values())
        log = self.query_one('#log', Transcript)
        for key, widgets in self._finished_tool_widgets.items():
            visible = key not in recovered
            for item in widgets:
                if item is not None:
                    item.display = visible
                    if not visible:
                        log.discard_animation(item.content)
        self.current_tools.pop(tool.tool_id, None)
        # 工具结果会撑大上下文：重算占用，状态栏的 ctx 百分比跟着走。
        self._update_context_meter()
        self.refresh_streaming_view()

    def finish_with_success(self, *, animate: bool = True) -> None:
        total = int(time.monotonic() - self.turn_start)
        self.commit_thinking()
        self.commit_reply(animate=animate)
        log = self.query_one("#log", Transcript)
        if not animate:
            log.finish_typing()
        if self.preferences.show_elapsed:
            first = self.first_output_at - self.turn_start if self.first_output_at else None
            log.write_completion(elapsed_block(
                total,
                first_seconds=first,
                rounds=self.turn_iteration,
                input_tokens=self.turn_input_tokens if self.preferences.show_usage else 0,
                output_tokens=self.turn_output_tokens if self.preferences.show_usage else 0,
            ))
        self._end_turn()

    def finish_with_error(self, err: Exception) -> None:
        # 到这里的 err 已是分类后的业务异常（AuthenticationError / NetworkError…）
        # 红色显示、程序不退出，用户可以继续下一轮；带一行诊断（模型 · 第几轮 ·
        # 已运行多久），网络类故障时能立刻判断"卡在哪一轮、是不是重试耗尽"。
        log = self.query_one("#log", Transcript)
        self.commit_thinking()
        self.commit_reply(animate=False)
        log.finish_typing()
        log.write(error_block(err))
        log.write(failure_context_block(
            self.provider.model if self.provider is not None else "",
            self.turn_iteration,
            time.monotonic() - self.turn_start,
        ))
        self._end_turn()

    def finish_with_cancelled(self) -> None:
        """收尾被取消的回合：保留已输出内容，不写成功耗时页脚。"""
        log = self.query_one("#log", Transcript)
        self.commit_thinking()
        self.commit_reply(animate=False)
        log.finish_typing()
        log.write(hint_block("⊘ 已取消本轮回复，当前对话已保留。"))
        self._end_turn()

    def _end_turn(self) -> None:
        """收尾一轮回的公共清理：停计时、清缓冲、回空闲态。"""
        if self.refresh_timer is not None:
            self.refresh_timer.stop()
            self.refresh_timer = None
        self.stream_task = None
        self.cur_reply = ""
        self.cur_thinking = ""
        self.turn_thinking = []
        # 回合结束仍停在 pending / running 的工具行（用户取消、出错中断，或模型
        # 没等结果就收尾）：定格为已取消，避免界面永远停在旋转帧上。
        for tool_id, tool in self.current_tools.items():
            widget = self._tool_widgets.get(tool_id)
            if widget is not None:
                widget.update(tool_line(tool.name, tool.arguments, status="cancelled",
                                        width=self.size.width))
        self.current_tools.clear()
        self._tool_widgets.clear()
        self._tool_started_at.clear()
        self._tool_outcomes.clear()
        self._finished_tool_widgets.clear()
        # 本轮改过文件就补一张变更汇总（对齐桌面端「已编辑 N 个文件」变更卡）。
        if self._turn_edits:
            self.query_one("#log", Transcript).write(turn_change_block(self._turn_edits))
            self._turn_edits = []
        frame = self.FRAMES[self.frame_index % len(self.FRAMES)]
        meta = stream_meta(self.turn_iteration)
        self.query_one("#log", Transcript).end_stream(frame=frame, meta=meta)
        self._save_session()  # 每轮结束自动落盘，会话历史列表因此总是最新
        if self.provider is not None:
            self._update_context_meter()
            self._refresh_statusbar()

    # ── 会话恢复与分页转录 ──────────────────────────────────────

    def action_open_history(self) -> None:
        if self.stream_task is not None or self._opening_history or len(self.screen_stack) > 1:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.push_screen(
                SessionScreen(sessions.list_sessions(self.cwd), self.cwd),
                self._handle_session_open,
            )
            return

        self._opening_history = True
        cwd = self.cwd

        async def _open_async() -> None:
            try:
                found = await asyncio.to_thread(sessions.list_sessions, cwd)
                if not self._session_closing and self.stream_task is None and len(self.screen_stack) == 1:
                    self.push_screen(SessionScreen(found, cwd), self._handle_session_open)
            finally:
                self._opening_history = False

        task = asyncio.create_task(_open_async())
        bg_tasks = getattr(self, "_bg_tasks", None)
        if bg_tasks is None:
            bg_tasks = set()
            self._bg_tasks = bg_tasks
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)

    def _handle_session_open(self, result: tuple[str, str | None]) -> None:
        action, session_id = result
        if action == "open" and session_id:
            self._resume_session(session_id)

    def _resume_session(self, session_id: str) -> None:
        if self.stream_task is not None:
            return
        try:
            meta, conversation = sessions.load_session(self.cwd, session_id)
            sessions.mark_session_opened(self.cwd, session_id)
        except Exception:
            self.query_one("#log", Transcript).write(
                assistant_block("恢复会话失败：会话文件可能已损坏。")
            )
            return
        # 离开旧会话之前抓下 SessionEnd 的 payload（切换后 session_id 就变了）。
        ended = self._hook_payload(HookEvent.SESSION_END)
        ended_binding = HookBinding(self.hook_engine, self.context_runtime)
        # 恢复历史会话同样从空的激活 Skill 集合开始。
        self.active_skills.clear()
        self.session_title = meta.title
        self.session_controller.bind(
            self.cwd,
            conversation,
            meta.session_id,
            active_skills=self.active_skills,
            hook_engine=self.hook_engine,
            synced=True,
        )
        self.context_runtime.reset_for_new_session()
        if pending := self._task_inbox.pop(meta.session_id, []):
            self.context_runtime.append_reminders(pending)
        reader = self.registry.get("read")
        if hasattr(reader, "clear_read_cache"):
            reader.clear_read_cache()
        self.turn_count = 0
        try:
            self._ensure_writer()
        except OSError:
            logging.getLogger(__name__).warning("恢复会话的写入器失败", exc_info=True)
        if time.time() - meta.updated_at > 6 * 3600:
            conversation.add_user(
                f"[系统提示] 本会话已暂停 {sessions.time_ago(meta.updated_at)}。部分上下文可能已过时，如需最新信息请重新读取相关文件。"
            )
        # 重置本轮临时状态与 token 统计（锚点随新 Conversation 从零开始）
        self.cur_reply = ""
        self.turn_thinking = []
        self.current_tools.clear()
        self._tool_widgets.clear()
        self._tool_started_at.clear()
        self.turn_start = time.monotonic()
        self.turn_iteration = 0
        self.first_output_at = None
        self.turn_input_tokens = self.turn_output_tokens = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.total_input_tokens = self.total_output_tokens = 0
        self.cache_read = 0
        self.cache_write = 0
        # 回放转录：清屏 → 头部 → 首屏（最近若干条记录）。更早的消息不落屏，
        # 由 _load_earlier 按页向上补齐——恢复耗时因此与上下文长度解耦。
        log = self.query_one("#log", Transcript)
        start = history_window_start(
            conversation.history,
            len(conversation.history),
            record_limit=INITIAL_HISTORY_RECORDS,
        )
        self._history_conversation = conversation
        self._history_start = start
        log.clear()
        log.write_many(self._history_blocks(start))
        log.write(assistant_block(f"已恢复会话「{meta.title}」，可继续对话。"))
        log.set_earlier_count(start)
        if self.provider is not None:
            manager = ContextManager(
                self.provider,
                self.context_runtime,
                summary_provider=getattr(self, "summary_provider", None),
            )
            self._update_context_meter()
            if auto_compact_enabled() and self._context_tokens >= manager.auto_threshold:
                self.compacting = True
                self.stream_task = asyncio.create_task(self._compact_now("auto"))
            self._refresh_statusbar()
        self._session_ended = False
        self._spawn_hook_chain(
            (HookEvent.SESSION_END, ended, ended_binding),
            (HookEvent.SESSION_RESUME, self._hook_payload(HookEvent.SESSION_RESUME)),
        )

    def _history_blocks(self, start: int, end: int | None = None):
        """Build the renderables for ``history[start:end]`` — one page of history."""
        blocks = []
        history = self.conversation.history
        cache = getattr(self, "_history_eval_cache", None)
        hist_id = id(history)
        hist_len = len(history)
        if cache is not None and cache[0] == hist_id and cache[1] == hist_len:
            results, hidden_tools, outcomes = cache[2], cache[3], cache[4]
        else:
            results = {}
            for message in history:
                for result in message.tool_results:
                    content, code = result.content, "ok"
                    try:
                        payload = json.loads(content) if result.is_error else None
                    except (ValueError, TypeError):
                        payload = None
                    if isinstance(payload, dict) and "content" in payload:
                        content, code = str(payload["content"]), payload.get("code", "ok")
                    results[result.tool_use_id] = (Result(content, result.is_error, code), result.execution_status)
            hidden_tools, outcomes, turn = set(), {}, []
            for message in history:
                if message.role == "user" and not message.tool_results:
                    hidden_tools.update(recovered_tool_failures(turn))
                    turn = []
                for use in message.tool_uses:
                    result, status = results.get(use.tool_use_id, (None, ""))
                    if result is not None and not status and result.code != "ok":
                        # 旧会话里的 `read_file` / `bash` 要按现名判只读，否则老记录
                        # 会把一次读文件的失败当成"结果不确定"。
                        status = result_status(
                            result,
                            read_only=self.registry.is_read_only(canonical_tool_name(use.name))
                            and not use.name.startswith("mcp__"),
                        )
                    event = ToolEvent(use.tool_use_id, use.name, use.input, ToolPhase.END, result, status)
                    outcomes[use.tool_use_id] = event
                    turn.append(event)
            hidden_tools.update(recovered_tool_failures(turn))
            self._history_eval_cache = (hist_id, hist_len, results, hidden_tools, outcomes)
        for m in history[max(0, start):end]:
            if m.role == "user" and m.content:
                if m.content.startswith("<context-summary>"):
                    summary = m.content.partition("<context-summary>")[2].partition("</context-summary>")[0].strip()
                    blocks.append(assistant_block(f"已恢复压缩后的上下文：\n{summary}"))
                else:
                    blocks.append(user_block(m.content))
            elif m.role == "assistant":
                if m.content:
                    blocks.append(assistant_block(m.content))
                if m.completion_report:
                    notice = completion_notice(m.completion_report)
                    if notice:
                        blocks.append(assistant_block(notice))
                for tool_use in m.tool_uses:
                    if tool_use.tool_use_id not in hidden_tools:
                        outcome = outcomes[tool_use.tool_use_id]
                        result = outcome.result
                        state = failure_state(result.is_error, result.code, outcome.execution_status) if result else "end"
                        blocks.append(
                            tool_line(
                                tool_use.name,
                                tool_use.input,
                                width=self.size.width,
                                status={
                                    "end": "ok",
                                    "failed": "error",
                                    "notice": "notice",
                                    "uncertain": "uncertain",
                                }[state]
                                if result
                                else "",
                            )
                        )
                        if result is not None:
                            # 与实时路径一致：失败给一行原因，成功给结果摘要。
                            blocks.append(
                                tool_failure_notice(result, state)
                                if result.is_error
                                else tool_result_summary(result)
                            )
        return blocks

    def action_scroll_page_up(self) -> None:
        self.query_one("#log", Transcript).scroll_page_up(animate=False)

    def action_scroll_page_down(self) -> None:
        self.query_one("#log", Transcript).scroll_page_down(animate=False)

    def action_load_earlier(self) -> None:
        self._load_earlier()

    def on_transcript_load_earlier_requested(self, event: Transcript.LoadEarlierRequested) -> None:
        event.stop()
        self._load_earlier()

    def _load_earlier(self) -> None:
        """Prepend the previous page, keeping the reader's place in the flow."""
        if self.stream_task is not None:
            return
        if self._history_conversation is not self.conversation or self._history_start <= 0:
            return
        log = self.query_one("#log", Transcript)
        previous = self._history_start
        start = history_window_start(
            self.conversation.history,
            previous,
            record_limit=HISTORY_PAGE_RECORDS,
        )
        if start >= previous:
            return
        # A page of history goes *above* the current first block, so mount each
        # block before the current head (the streaming area's predecessor, or the
        # streaming area itself when the transcript is otherwise empty).
        head = log.query_one("#streaming", Static)
        existing = log.query(".transcript-block")
        if existing:
            head = existing.first()
        log.prepend_many(self._history_blocks(start, previous), before=head)
        self._history_start = start
        log.set_earlier_count(start)
