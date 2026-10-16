"""Qt conversation adapter: renders events, history and recovery actions.

Session business state belongs to SessionController; this adapter only reads
and updates its explicit window view. The window keeps small callback forwarders
so existing shortcuts and integrations retain their entry points.
"""
from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
import weakref
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QSignalBlocker, Signal, Slot
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QHBoxLayout, QListWidgetItem, QVBoxLayout, QWidget

from . import desktop_events as events, desktop_theme as theme
from . import sessions
from .agent import Phase, ToolEvent
from .conversation import Conversation
from .desktop_chat import ChatLineEdit
from .desktop_session_cache import (
    SessionPage, SessionPageCache, SessionState, archive_version, history_version, session_key,
)
from .desktop_session_loader import LatestSessionLoader
from .desktop_navigation import PINNED_ROLE, TIP_ROLE
from .desktop_typography import text_font
from .history_window import (
    ASSISTANT_PREVIEW_CHARS,
    HISTORY_PAGE_CHARS,
    HISTORY_PAGE_RECORDS,
    INITIAL_HISTORY_RECORDS,
    fence_safe_cut,
    history_window_start,
    record_display_chars,
)
from .hook import Event as HookEvent
from .sessions import delete_session, export_session, get_session_file_path, list_sessions, load_session, rename_session
from .tool import Result

SESSION_PROJECT_ROLE = Qt.ItemDataRole.UserRole + 1
# What one synchronous open may cost the GUI thread, in two measured terms.
#
# Opening a chat does two jobs: `load_session` parses the whole archive, and the
# transcript paints one bounded page. The old gate asked only "is the file bigger
# than 8 MiB?" and used that as a proxy for both, which is wrong in both
# directions — a 177 KB archive whose newest record carries three 30 KB tool
# calls still needs a page worth of paint, while a 21 MiB archive of one-line
# messages parses in ~220 ms and would only need a thread for that.
#
# Calibrated on this repo (min of repeated runs):
#     archive      parse       first-page render work
#     3.6 MiB      23 ms       12 K
#     21.4 MiB     240 ms      12 K
#     107 MiB      1.5 s       —
# Parse runs ~6–14 ms per MiB, so the two limits below keep both terms near or
# below the ~100 ms where a switch starts to feel like a hang.
SYNC_LOAD_BYTES = 4 * 1024 * 1024
SYNC_RENDER_BUDGET = HISTORY_PAGE_CHARS


class _SessionLoadBridge(QObject):
    """Carry one background archive read back onto the GUI thread.

    The real host is a QWidget, but embedders and tests hand the view a plain
    stand-in object. The bridge therefore owns nothing that requires the host
    to be a QObject: it only parents itself to the host when that is possible,
    so constructing the view never depends on the host's type.
    """

    completed = Signal(object)

    def __init__(self, owner, parent=None):
        super().__init__(parent if isinstance(parent, QObject) else None)
        self._owner = owner
        self.completed.connect(self._deliver, Qt.ConnectionType.QueuedConnection)
        if self.parent() is not None:
            # Closing the window must invalidate an archive still in flight.
            self.parent().installEventFilter(self)

    def eventFilter(self, watched, event):
        if watched is self.parent() and event.type() == QEvent.Type.Close:
            self._owner.close()
        return False

    @Slot(object)
    def _deliver(self, payload):
        self._owner._complete_background_load(payload)


class DesktopConversationView:
    def __init__(self, window, *, dialog_factory, session_popup_factory, button_factory, label_factory):
        self.window = window
        self.dialog_factory = dialog_factory
        self.session_popup_factory = session_popup_factory
        self.button_factory = button_factory
        self.label_factory = label_factory
        self._history_conversation = None
        self._history_start = 0
        self._connected_transcript = None
        self._session_load_generation = 0
        self._session_load_bridge = _SessionLoadBridge(self, window)
        self.session_cache = SessionPageCache()
        self._view_conversation = None
        self._view_key = None
        self._view_metadata = None
        self._view_archive_version = None
        self._view_history_version = None
        self.session_states = {}
        self._loader = LatestSessionLoader()
        self._navigation_timer = QTimer(self._session_load_bridge)
        self._navigation_timer.setSingleShot(True)
        self._navigation_timer.setInterval(40)
        self._navigation_timer.timeout.connect(self._open_queued_selection)
        self._pending_selection = None
        self._interactive_generation = None
        self._staged_restore = None
        self._closed = False
        self._render_timer = QTimer(self._session_load_bridge)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._advance_staged_restore)

    def close(self):
        self._closed = True
        self._session_load_generation += 1
        self._navigation_timer.stop()
        self._pending_selection = None
        self._loader.close()
        self._cancel_staged_restore()
        self.session_cache.clear()
        self.session_states.clear()

    @staticmethod
    def _context_signature(conversation):
        return (*history_version(conversation), conversation._anchor_input_tokens, conversation._anchor_chars)

    def remember_current_state(self, version=None):
        if self._closed:
            return
        w = self.window
        controller = w.session_controller
        conversation = self._view_conversation
        if conversation is None or controller.conversation is not conversation or not controller.session_id:
            return
        key = session_key(controller.project, controller.session_id)
        if controller.runtime.session_id != key[1]:
            return
        try:
            version = archive_version(*key) if version is None else version
        except (OSError, ValueError):
            version = ()
        if (self._view_archive_version is not None and version != self._view_archive_version
                and history_version(conversation) == self._view_history_version):
            # Do not stamp externally changed data as if the current model had read it.
            version = self._view_archive_version
        expanded = []
        for index, row in enumerate(w.transcript.messages):
            activity = row.activity
            tools = tuple(key for key, record in activity.records.items() if record.toggle.isChecked()) if activity else ()
            process = activity is not None and not activity.process_content.isHidden()
            full = row.body_expand_button is not None and row.body_expand_button.isHidden()
            if tools or process or full:
                expanded.append((index, process, tools, full))
        ring = getattr(w, "context_ring", None)
        signature = self._context_signature(conversation)
        history = controller._file_history
        summary = getattr(getattr(w, "pinned_summary", None), "data", None)
        if history is None and summary is not None and summary._loaded_key == summary._session_key():
            history = summary._loaded_history
        checkpoint = None
        if history is not None and hasattr(history, "directory"):
            try:
                checkpoint = (weakref.ref(history), sessions._file_fingerprint(history.directory / "checkpoints.json"))
            except (OSError, TypeError):
                pass
        self.session_states[key] = SessionState(
            key, version, controller.runtime, self._history_start,
            w.transcript.verticalScrollBar().value(), w.transcript.follow_bottom,
            w.input.toPlainText(), dict(w._attached_files), dict(w._attached_images),
            (w.total_input_tokens, w.total_output_tokens, w.cache_read_tokens, w.cache_write_tokens),
            {name: getattr(w, name) for name in (
                "_turn_stage", "_last_error", "_stopped", "_input_locked", "_recovery_available",
                "_session_hooks_started", "_session_ended", "_turn_attachment_context") if hasattr(w, name)},
            {name: getattr(w, name) for name in (
                "active_skills", "skills_catalog", "skills_registry", "skill_tools", "skill_executor") if hasattr(w, name)},
            tuple(expanded), signature,
            ring.used if ring is not None and getattr(ring, "conversation_signature", None) == signature else None,
            (conversation._anchor_input_tokens, conversation._anchor_chars),
            (w.input.textCursor().position(), w.input.textCursor().anchor()), checkpoint)

    def _restore_session_state(self, state, *, rebuilt=False):
        w = self.window
        valid = False
        if state is not None:
            try:
                version = archive_version(*state.key)
                valid = bool(state.archive_version) and (version[0], version[2]) == (
                    state.archive_version[0], state.archive_version[2])
            except (OSError, ValueError):
                pass
        if valid:
            w.session_controller.restore_runtime(state.runtime)
            w.conversation._anchor_input_tokens, w.conversation._anchor_chars = state.token_anchor
            if state.checkpoint is not None:
                history = state.checkpoint[0]()
                if history is not None:
                    try:
                        if sessions._file_fingerprint(history.directory / "checkpoints.json") == state.checkpoint[1]:
                            w.file_history = history
                    except OSError:
                        pass
            if state.runtime.hook_engine is not None:
                w.hook_engine = state.runtime.hook_engine
            for name, value in state.skills.items():
                setattr(w, name, value)
            if state.skills:
                w.skill_executor.config = w.providers[w.provider_index]
                w._reload_skill_commands()
            for name, value in state.flags.items():
                setattr(w, name, value)
        else:
            for name, value in (("_turn_stage", ""), ("_last_error", ""), ("_stopped", False),
                                ("_input_locked", False), ("_turn_attachment_context", "")):
                setattr(w, name, value)
            if w.conversation.history:
                from .agent import CANCELLED_NOTICE, ERROR_NOTICE
                last = w.conversation.history[-1]
                if last.turn_status == "failed" or last.content == ERROR_NOTICE:
                    w._last_error = last.content or "请求失败"
                if last.turn_status == "cancelled" or last.content == CANCELLED_NOTICE:
                    w._stopped = True
            current = w.transcript.current
            w._recovery_available = current is not None and getattr(current, "recovery_widget", None) is not None
            # Skill tools close over ActiveSkills; create a separate binding for
            # a first visit rather than sharing another session's activated SOPs.
            w._setup_skills()
            w.context_runtime.active_skills = w.active_skills
            w.hook_engine = w._load_session_hooks()
            w.context_runtime.hook_engine = w.hook_engine
        if state is not None:
            with QSignalBlocker(w.input):
                w.input.setPlainText(state.draft)
                cursor = w.input.textCursor()
                limit = w.input.document().characterCount()-1
                cursor.setPosition(min(state.cursor[1], limit))
                cursor.setPosition(min(state.cursor[0], limit), QTextCursor.MoveMode.KeepAnchor)
                w.input.setTextCursor(cursor)
            w._attached_files = dict(state.files)
            w._attached_images = dict(state.images)
            (w.total_input_tokens, w.total_output_tokens,
             w.cache_read_tokens, w.cache_write_tokens) = state.usage if valid else (0, 0, 0, 0)
            w._refresh_attachments()
            if valid and rebuilt:
                for index, process, tools, full in state.expanded_rows:
                    if index >= len(w.transcript.messages):
                        continue
                    row = w.transcript.messages[index]
                    if full:
                        row.expand_body()
                    if row.activity is not None:
                        if process and row.activity.process_content.isHidden():
                            row.activity._toggle_history()
                        for key in tools:
                            if key in row.activity.records:
                                row.activity.records[key].toggle.setChecked(True)
            w._layout_stage()
            self._restore_cached_scroll(state)
        ring = getattr(w, "context_ring", None)
        if ring is not None:
            used = state.context_used if valid and state.context_signature == self._context_signature(w.conversation) else None
            ring.refresh(used=used)
        w._input_changed()

    def _save_current_page(self):
        """Keep the actual widgets and data; no replay or history copy on return."""
        w = self.window
        self.remember_current_state()
        conversation = self._view_conversation
        key = self._view_key
        if conversation is w.conversation and (key is None or key[0] == Path(w.project).resolve()):
            key = session_key(w.project, w.session_id)
        if conversation is None or key is None or key[1] is None:
            return False
        if (self._view_history_version is not None
                and id(conversation.history) != self._view_history_version[0]):
            # Compact/replace may update the model without replaying the page.
            return False
        try:
            version = archive_version(*key)
        except (OSError, ValueError):
            return False
        if (not (version[0] or version[2])
                or (self._view_archive_version is not None and version != self._view_archive_version
                    and history_version(conversation) == self._view_history_version)):
            return False
        size = sum(item[2] for item in version if item is not None)
        state = self.session_states.get(key)
        history = state.checkpoint[0]() if state is not None and state.checkpoint is not None else None
        w.transcript._session_file_history = history
        checkpoint_size = state.checkpoint[1][2] if history is not None and state.checkpoint[1] is not None else 0
        metadata = self._view_metadata or sessions.SessionMeta(
            key[1], w.chat_title.toolTip() or w.chat_title.text(), 0,
            len(conversation.history), "", "", size)
        page = SessionPage(
            key, conversation, w.transcript, metadata, version, history_version(conversation),
            self._history_start, w.transcript.verticalScrollBar().value(), w.transcript.follow_bottom,
            theme.current(), (size + checkpoint_size) * 3 + len(w.transcript.messages) * 16_384,
            w.input.toPlainText(), dict(w._attached_files), dict(w._attached_images),
            (w.total_input_tokens, w.total_output_tokens, w.cache_read_tokens, w.cache_write_tokens),
            w._recovery_available)
        self.session_cache.put(page)
        return True

    def _activate_page(self, conversation, key, cached=None):
        w = self.window
        if conversation is self._view_conversation and cached is None:
            return
        previous = w.transcript
        retained = self._save_current_page()
        previous.hide()
        if cached is not None:
            w.transcript = cached.transcript
        elif self._view_conversation is None and not previous.messages:
            w.transcript = previous
        else:
            w.transcript = type(previous)(w.stage)
            w.transcript.editRequested.connect(w._edit_message)
            w.transcript.undoRequested.connect(w._undo_turn_changes)
            w.transcript.diffRequested.connect(w._show_turn_diff)
            w.transcript.hide()
        if not retained and previous is not w.transcript:
            previous.deleteLater()
        w.transcript.setGeometry(previous.geometry())
        self._view_conversation = conversation
        self._view_key = key
        self._view_metadata = cached.metadata if cached is not None else None
        self._view_archive_version = cached.archive_version if cached is not None else None
        self._view_history_version = cached.history_version if cached is not None else history_version(conversation)
        self._history_conversation = conversation if cached is not None else None
        self._history_start = cached.history_start if cached is not None else 0
        if self._connected_transcript is not w.transcript:
            # A cached page already has this connection. Keep one per page.
            if not w.transcript.property("sessionHistoryConnected"):
                w.transcript.loadEarlierRequested.connect(self._load_earlier_messages)
                w.transcript.setProperty("sessionHistoryConnected", True)
            self._connected_transcript = w.transcript
        preferences = getattr(w, "_appearance_preferences", None)
        if preferences is not None and (w.transcript.appearance != preferences
                                         or cached is not None and cached.theme != theme.current()):
            w.transcript.apply_appearance(preferences)
        if cached is None and key[1] is not None and key not in self.session_states:
            # A first visit has no draft; do not carry another chat's files or text.
            w.input.clear()
            w._attached_files.clear()
            w._attached_images.clear()
            w.total_input_tokens = w.total_output_tokens = 0
            w.cache_read_tokens = w.cache_write_tokens = 0
            w._refresh_attachments()

    def _restore_cached_scroll(self, page):
        transcript = self.window.transcript
        transcript._scroll_timer.stop()
        bar = transcript.verticalScrollBar()
        with QSignalBlocker(bar):
            bar.setValue(bar.maximum() if page.follow_bottom else page.scroll)
        transcript.follow_bottom = page.follow_bottom
        transcript._update_edge_fade()

    def _resume_from_command(self, arguments):
        w = self.window
        session_id = arguments.strip()
        if not session_id:
            if w.side.isHidden():
                w._toggle_sidebar()
            if w.sessions_box.count():
                w._set_status("在左侧“最近会话”中选择要恢复的会话")
                w.sessions_box.setFocus()
            else:
                w._set_status("当前项目还没有历史会话")
            return
        w._open_session_by_id(session_id)

    def _open_session_by_id(self, session_id):
        w = self.window
        for index in range(w.sessions_box.count()):
            item = w.sessions_box.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == session_id:
                w._open_selected_session(item)
                return
        self._request_session_open(w.project, session_id, title=None, from_sidebar=False)

    def _drain(self):
        w = self.window
        while True:
            try:
                item = w.messages.get_nowait()
            except queue.Empty:
                return
            if item.scope is not None and not item.scope.accepts(w.session_controller.identity):
                if isinstance(item, events.PermissionNeeded):
                    item.reject()
                continue
            if isinstance(item, events.CommandOutput):
                w._command_output(item.text, item.is_error)
            elif isinstance(item, events.CommandIntent) and item.action is events.Action.MODE:
                w._apply_permission_mode(item.value)
            elif isinstance(item, events.CommandIntent) and item.action is events.Action.CLEAR:
                w.new_chat()
                w._command_output("已开始新会话；旧会话仍保留在左侧“最近会话”。")
            elif isinstance(item, events.CommandIntent) and item.action is events.Action.QUIT:
                w.close()
            elif isinstance(item, events.CommandIntent) and item.action is events.Action.RESUME:
                w._resume_from_command(item.value)
            elif isinstance(item, events.CommandIntent) and item.action is events.Action.SEND:
                w._submit(item.extra)
            elif isinstance(item, events.PromptGateDone):
                # 会话级 Hook 的判定结果（None = 放行）。
                w._finish_prompt_gate(item.decision)
            elif isinstance(item, events.CommandIntent) and item.action is events.Action.EXTENSION:
                w._command_extension(item.value, item.extra)
            elif isinstance(item, events.Usage):
                w.total_input_tokens += item.input_tokens
                w.total_output_tokens += item.output_tokens
                w._refresh_usage()
            elif isinstance(item, events.InputLock):
                w._input_locked = bool(item.locked)
                w._input_changed()
            elif isinstance(item, events.AssistantMessage):
                w.conversation.add_assistant(item.text)
                row = w.transcript.start_message("assistant", created_at=w.conversation.history[-1].created_at)
                row.append(item.text)
                w.transcript.set_busy(w.busy)
                if w.session_id is not None:
                    try:
                        w.session_controller.save()
                    except (OSError, ValueError):
                        pass
                w._refresh_sessions()
            elif isinstance(item, events.TaskNotice):
                label = f"（{item.name}）" if item.name else ""
                w._notice(f"后台任务 {item.task_id}{label} 已完成，结果会在下一轮请求中带给你。")
            elif isinstance(item, events.TeamReport):
                w._queue_team_message(item.text)
            elif isinstance(item, events.CommandIntent) and item.action is events.Action.COMPACT:
                w._start_compact()
            elif isinstance(item, events.Stage):
                w._turn_stage = item.text
            elif isinstance(item, events.ModelEvent):
                event = item.event
                if getattr(event, "input_tokens", 0):
                    w.total_input_tokens += event.input_tokens
                if getattr(event, "output_tokens", 0):
                    w.total_output_tokens += event.output_tokens
                if getattr(event, "cache_read", 0):
                    w.cache_read_tokens = event.cache_read
                if getattr(event, "cache_write", 0):
                    w.cache_write_tokens = event.cache_write
                if getattr(event, "input_tokens", 0) or getattr(event, "output_tokens", 0):
                    w._refresh_usage()
                if getattr(event, "compact", None) is not None:
                    w._show_compact(event.compact)
                if getattr(event, "iteration", 0):
                    w._turn_stage = "正在处理请求"
                if getattr(event, "reset_text", False) and w.transcript.current is not None:
                    w.transcript.current.reset_body()
                    w.transcript.current.body.hide()
                    # 重试会重放本轮的思考流；不清掉已渲染的推理就会显示两份。
                    activity = w.transcript.activity()
                    if activity is not None:
                        activity.reset_reasoning()
                if getattr(event, "thinking", "") and w.show_thinking:
                    w.transcript.reasoning(event.thinking)
                    w._turn_stage = "正在思考"
                if event.text:
                    w._append(event.text)
                    w._turn_stage = "正在回复"
                if event.tool:
                    w.transcript.tool_event(event.tool)
                    w._turn_stage = "正在准备工具调用" if event.tool.phase == Phase.REQUESTED else "正在执行工具" if event.tool.phase == Phase.START else "正在处理工具结果"
                if event.notice:
                    w._append("\n"+event.notice+"\n", "meta")
                    w._turn_stage = event.notice
                if event.err:
                    w._append("\n错误："+str(event.err)+"\n", "error")
                    w._last_error = str(event.err)
                if getattr(event, "stop_reason", None) == "cancelled":
                    w._stopped = True
            elif isinstance(item, events.PermissionNeeded):
                w._turn_stage = "等待工具授权"
                activity = w.transcript.activity()
                if activity is not None:
                    activity.waiting(item.request.tool_name)
                w._show_permission(item.request, item.future, item.loop)
            elif isinstance(item, (events.Failure, events.Cancelled)):
                w._append("\n"+(item.text if isinstance(item, events.Failure) else "已停止。")+"\n", "error" if isinstance(item, events.Failure) else "meta")
                if isinstance(item, events.Failure):
                    w._last_error = item.text
                else:
                    w._stopped = True
            elif isinstance(item, events.Finished):
                self._sync_reply_timestamp()
                activity = w.transcript.activity()
                if activity is not None:
                    activity.finish(w._last_error, w._stopped)
                    w._show_turn_changes(activity)
                w.busy = False
                w.transcript.set_busy(False)
                w.provider_menu.setEnabled(True)
                w.permission_menu.setEnabled(not w.plan_mode)
                w.send_controls.setCurrentWidget(w.send_button)
                w._input_changed()
                w._set_status(
                    "请求失败  ·  可重试，或切换模型后重试" if w._last_error
                    else "已停止  ·  可继续任务" if w._stopped
                    else w._usage_text()
                )
                w._refresh_sessions()
                ring = getattr(w, "context_ring", None)
                if ring is not None:
                    ring.refresh()
                if w._last_error or w._stopped:
                    w._offer_recovery(stopped=w._stopped and not w._last_error)
                w.input.setFocus()
                # 本轮结束后才处理攒下的队员消息：运行中开新轮会把正在跑的回合截断。
                w._flush_team_messages()
            if w.busy and not w._last_error:
                activity = w.transcript.activity()
                if activity is not None:
                    activity.set_phase(w._turn_stage)

    def _offer_recovery(self, *, stopped=False):
        w = self.window
        if not w.conversation.history:
            return
        row = w.transcript.current
        if row is None:
            return
        w._recovery_available = True
        previous = getattr(row, "recovery_widget", None)
        if previous is not None:
            row.column_layout.removeWidget(previous)
            previous.deleteLater()
        controls = QWidget()
        controls.setObjectName("turnRecovery")
        layout = QHBoxLayout(controls)
        layout.setContentsMargins(0, 4, 0, 0)
        if not stopped:
            retry = self.button_factory("重试", lambda: w._recover_turn(False))
            retry.setObjectName("retryTurn")
            retry.setToolTip("保留已有工具结果，重新连接当前模型")
            layout.addWidget(retry)
        resume = self.button_factory("继续任务", lambda: w._recover_turn(True))
        resume.setObjectName("continueTurn")
        resume.setToolTip("基于已完成的步骤继续；不会重新发送原始问题")
        layout.addWidget(resume)
        layout.addStretch()
        row.column_layout.addWidget(controls)
        row.recovery_widget = controls
        row.changed.emit()

    def _recover_turn(self, continuation=False):
        w = self.window
        if w.busy or w._input_locked or not w._recovery_available:
            return
        from .agent import CANCELLED_NOTICE, ERROR_NOTICE
        history = w.conversation.messages()
        if history and history[-1].role == "assistant" and history[-1].content in {CANCELLED_NOTICE, ERROR_NOTICE}:
            history.pop()
            w.conversation.replace_messages(history)
        if not history:
            return
        instruction = (
            "继续完成上一项任务，先检查已保存的工具结果及当前文件状态。"
            "不要重复已成功的修改或命令；结果未知的操作先核对再决定是否重做。"
        )
        w._turn_attachment_context = ""
        if history[-1].role == "assistant":
            # A partial reply must remain in the transcript and history. Give
            # providers a real follow-up user turn rather than assistant prefill.
            w.conversation.add_user(instruction)
            w._start_message("user", instruction, created_at=w.conversation.history[-1].created_at,
                                history_index=len(w.conversation.history)-1)
        else:
            # Preserve the draft/attachments waiting in the composer. Recovery
            # belongs to the submitted turn, not to that unsent draft.
            if continuation or any(message.tool_results for message in history):
                for index in range(len(history)-1, -1, -1):
                    message = history[index]
                    if message.role == "user" and not message.tool_results:
                        context = message.attachment_context
                        history[index] = replace(message, attachment_context=(context+"\n\n"+instruction).strip() if instruction not in context else context)
                        w.conversation.replace_messages(history)
                        break
        w._start_message("assistant")
        w._launch_turn()

    def _sync_reply_timestamp(self):
        """The live grouped reply uses the same first record as history restore."""
        w = self.window
        row = w.transcript.current
        if row is None or row.role != "assistant" or row.literal:
            return
        first_reply = None
        for message in reversed(w.conversation.history):
            if message.role == "user" and not message.tool_results:
                break
            if message.role == "assistant":
                first_reply = message
        if first_reply is not None:
            row.set_timestamp(first_reply.created_at)

    def new_chat(self, *, silent=False):
        """Start a fresh session.

        ``silent`` keeps the *visible* reset (clearing the transcript, showing the
        welcome screen, renaming the title to 「新会话」) out of the way, while
        still resetting the session state.  A project switch uses it because the
        target session is loaded a moment later and overwrites all of that
        anyway — painting the empty state in between is what makes the whole
        window flash on every cross-project session switch.
        """
        w = self.window
        if w.busy:
            return
        self._session_load_generation += 1
        self._navigation_timer.stop()
        self._pending_selection = None
        self._loader.cancel_pending()
        self._cancel_staged_restore()
        w._close_settings_page()
        w._end_session_hooks_for_switch()
        w._cancel_message_edit(restore=False)
        conversation = Conversation()
        self._activate_page(conversation, session_key(w.project, None))
        w.conversation = conversation
        self._history_conversation = None
        self._history_start = 0
        w._turn_attachment_context = ""
        w.session_id = None
        w._reset_session_resources()
        w._setup_skills()
        w._recovery_available = False
        w._turn_stage = w._last_error = ""
        w._stopped = w._input_locked = False
        w.input.clear()
        w.sessions_box.clearSelection()
        w._set_status("")
        if not silent:
            # 这三件事都会让整块对话区换一张脸：清空消息、显示欢迎页、把标题改成
            # 「新会话」。跨项目切换时它们只是中转态，中途画出来就是闪屏。
            w.transcript.clear()
            w._set_chat_title("新会话")
            w._set_chat_mode(False)
        w.input.setFocus()

    def _iter_recent_sessions(self):
        """「最近」跨项目汇总：项目下的会话存储仍然分开，列表只是合在一起看。

        只扫已知的那些项目（`project_paths`），按打开时间从新到旧排；没有访问
        记录的旧会话回落到更新时间，不存在的目录直接跳过。
        """
        w = self.window
        live = self._live_conversations()
        entries = []
        for project in w.project_registry.session_paths:
            if not project.is_dir():
                continue
            # 只有当前项目的这个会话是"正开着的"；别的项目里的会话档案不会因
            # 这次刷新而变，照常走指纹缓存。
            for session in list_sessions(str(project), live=live if project == w.project else None):
                entries.append((session, project))
        entries.sort(key=lambda pair: w.project_registry.last_visited(pair[1], pair[0].session_id) or pair[0].updated_at, reverse=True)
        return entries

    def _live_conversations(self):
        """{session_id: 内存中的消息}——交给 `list_sessions` 免去重扫当前档案。"""
        w = self.window
        controller = getattr(w, "session_controller", None)
        session_id = getattr(w, "session_id", None)
        if controller is None or not session_id or controller.project != w.project:
            return None
        messages = controller.conversation.history
        return {session_id: messages} if messages else None

    def _refresh_sessions(self):
        w = self.window
        query = w.session_query
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is None:
            # 只在 `SidebarNavigation` 构造出来之前会走到（`ReferenceChrome.__init__`
            # 末尾会调一次 `_refresh_sessions`）。那一刻窗口还没构造完，列表由紧随其后的
            # 那次调用填；这里不建"第二份列表"。
            return
        all_entries = w._iter_recent_sessions()
        entries = all_entries[:100]
        # 置顶压过"最近打开"：`_iter_recent_sessions` 是按访问时间排的，置顶要排在最前，
        # 否则「置顶」这个动作在界面上看不出任何变化。
        entries.sort(key=lambda pair: not navigation.is_pinned(pair[0].session_id, pair[1]))
        visible = [(session, project) for session, project in entries
                   if not query or query in navigation.title(session).casefold()
                   or query in session.session_id.casefold()]
        listing = w.sessions_box
        scroll = listing.verticalScrollBar().value()
        updates = listing.updatesEnabled()
        if updates:
            listing.setUpdatesEnabled(False)
        try:
            with QSignalBlocker(listing):
                existing = {(str(w._session_project(listing.item(row))),
                             listing.item(row).data(Qt.ItemDataRole.UserRole)): listing.item(row)
                            for row in range(listing.count())}
                desired = {(str(project), session.session_id) for session, project in visible}
                for row in range(listing.count()-1, -1, -1):
                    item = listing.item(row)
                    key = (str(w._session_project(item)), item.data(Qt.ItemDataRole.UserRole))
                    if key not in desired:
                        del existing[key]
                        listing.takeItem(row)
                active = None
                for row, (session, project) in enumerate(visible):
                    key = (str(project), session.session_id)
                    item = existing.get(key)
                    prototype = navigation.item(session, project)
                    if item is None:
                        item = prototype
                        listing.insertItem(row, item)
                    else:
                        current_row = listing.row(item)
                        if current_row != row:
                            listing.insertItem(row, listing.takeItem(current_row))
                        item.setText(prototype.text())
                        item.setData(TIP_ROLE, prototype.data(TIP_ROLE))
                        item.setData(PINNED_ROLE, prototype.data(PINNED_ROLE))
                    if project == w.project and session.session_id == w.session_id:
                        active = item
                if active is None:
                    listing.clearSelection()
                    listing.setCurrentRow(-1)
                elif active is not listing.currentItem():
                    listing.setCurrentItem(active)
                listing.doItemsLayout()
                listing.verticalScrollBar().setValue(scroll)
        finally:
            if updates:
                listing.setUpdatesEnabled(True)
        navigation.refresh(all_entries)
        w.sessions_heading.setText("最近")
        pinned = sum(navigation.is_pinned(session.session_id, project) for session, project in entries)
        w.sessions_heading.setToolTip(
            f"所有项目共 {len(visible)} 个会话" + (f"，其中 {pinned} 个置顶" if pinned else ""))

    def _session_project(self, item) -> Path:
        """这条会话属于哪个项目；旧条目没记项目时回落到当前项目。"""
        w = self.window
        stored = item.data(SESSION_PROJECT_ROLE)
        return Path(stored) if stored else w.project

    def _filter_sessions(self, text):
        w = self.window
        w.session_query = (text or "").strip().casefold()
        w._refresh_sessions()

    def _show_session_menu(self, position, *, source=None):
        w = self.window
        source = source if source is not None else w.sessions_box
        item = source.itemAt(position)
        if item is None or w.busy:
            return
        # Refreshing either list can destroy its Qt items while the menu is
        # open. Actions retain the project/id snapshot, not a live list row.
        snapshot = QListWidgetItem(item.text())
        for role in (Qt.ItemDataRole.UserRole, SESSION_PROJECT_ROLE):
            snapshot.setData(role, item.data(role))
        item = snapshot
        actions = [
            ("重命名", lambda: w._rename_session(item)),
            ("导出", lambda: w._export_session(item)),
            (None, None),
            ("删除", lambda: w._delete_session(item)),
        ]
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is not None:
            # 置顶在两种主题下都可用。此前只在深色档注入，而且点了不生效——列表顺序
            # 根本没人读这个标志（见 docs/ui-component-audit.md 缺陷 3）。
            project = w._session_project(item)
            session_id = item.data(Qt.ItemDataRole.UserRole)
            actions.insert(0, ("取消置顶" if navigation.is_pinned(session_id, project) else "置顶",
                               lambda: navigation.toggle_pin(session_id, project)))
        menu = self.session_popup_factory(w, actions)
        w._session_menu = menu
        point = source.viewport().mapToGlobal(position)
        screen = QApplication.screenAt(point) or QApplication.primaryScreen()
        bounds = screen.availableGeometry()
        menu.move(min(point.x(), bounds.right()-menu.width()),
                  min(point.y(), bounds.bottom()-menu.height()))
        menu.show()

    def _ask_session_title(self, current):
        w = self.window
        dialog = self.dialog_factory(w)
        dialog.setWindowTitle("重命名会话")
        dialog.setModal(True)
        dialog.setFixedWidth(420)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(15)
        layout.addWidget(self.label_factory("重命名会话", font_size=20))
        field = ChatLineEdit(current)
        field.setFont(text_font(16))
        field.setFixedHeight(43)
        theme.style_widget(field, "QLineEdit { background: rgba(255,255,255,75); border: 1px solid rgba(255,255,255,155); border-radius: 11px; padding: 0 12px; color: #202124; selection-background-color: #b5c9df; }")
        field.returnPressed.connect(dialog.accept)
        layout.addWidget(field)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(self.button_factory("取消", dialog.reject))
        actions.addWidget(self.button_factory("保存", dialog.accept, "newChat"))
        layout.addLayout(actions)
        QTimer.singleShot(0, lambda: (field.setFocus(), field.selectAll()))
        return field.text() if dialog.exec() == QDialog.DialogCode.Accepted else None

    def _rename_session(self, item):
        w = self.window
        if w.busy:
            return
        session_id = item.data(Qt.ItemDataRole.UserRole)
        project = w._session_project(item)
        proposed = w._ask_session_title(item.text())
        if proposed is None:
            return
        try:
            title = rename_session(project, session_id, proposed)
        except (OSError, ValueError) as exc:
            w._set_status(f"重命名失败：{exc}")
            return
        item.setText(title)
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is not None:
            for listing in (w.sessions_box, *navigation.project_lists.values()):
                for index in range(listing.count()):
                    sibling = listing.item(index)
                    if sibling.data(Qt.ItemDataRole.UserRole) == session_id and w._session_project(sibling) == project:
                        sibling.setText(title)
        if session_id == w.session_id and project == w.project:
            w._set_chat_title(title)
        w._set_status("会话已重命名")

    def _export_session(self, item):
        w = self.window
        if w.busy:
            return
        session_id = item.data(Qt.ItemDataRole.UserRole)
        filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", item.text()).strip(" .")[:48] or "会话"
        suggested = str(Path.home() / "Desktop" / f"{filename}.md")
        destination, selected_filter = QFileDialog.getSaveFileName(
            w, "导出会话", suggested, "Markdown (*.md);;JSON (*.json)")
        if not destination:
            return
        path = Path(destination)
        if path.suffix.lower() not in {".md", ".json"}:
            path = Path(str(path) + (".json" if selected_filter.startswith("JSON") else ".md"))
        format = "json" if path.suffix.lower() == ".json" else "markdown"
        try:
            export_session(w._session_project(item), session_id, path, format=format)
        except (OSError, ValueError) as exc:
            w._set_status(f"导出失败：{exc}")
            return
        w._set_status(f"已导出到 {path}")

    def _delete_session(self, item):
        w = self.window
        if w.busy:
            return
        session_id = item.data(Qt.ItemDataRole.UserRole)
        project = w._session_project(item)
        try:
            if not delete_session(project, session_id):
                raise FileNotFoundError("会话不存在")
        except (OSError, ValueError) as exc:
            w._set_status(f"删除失败：{exc}")
            return
        if w.session_id == session_id and project == w.project:
            w.new_chat()
        self.session_states.pop(session_key(project, session_id), None)
        w._refresh_sessions()
        w._set_status("会话已删除", timeout_ms=3000)

    def _open_selected_session(self, item):
        w = self.window
        w._close_settings_page()
        # 先把要用的值取成本地变量：跨项目时 `_set_project` 会刷新「最近」列表，
        # `sessions_box.clear()` 会把 item 的 C++ 对象销毁，之后再读就是
        # "Internal C++ object already deleted"。
        session_id = item.data(Qt.ItemDataRole.UserRole)
        project = w._session_project(item)
        title = item.text()
        self._request_session_open(project, session_id, title=title, from_sidebar=True)

    def queue_selected_session(self, item):
        """Copy the item before a refresh can destroy it; coalesce real clicks."""
        if self.window.busy:
            return
        self._session_load_generation += 1
        self._cancel_staged_restore()
        self._loader.cancel_pending()
        self._pending_selection = (self._session_project(item), item.data(Qt.ItemDataRole.UserRole), item.text())
        self._navigation_timer.start()

    def _open_queued_selection(self):
        selection, self._pending_selection = self._pending_selection, None
        if selection is None or self.window.busy:
            return
        project, session_id, title = selection
        self.window._close_settings_page()
        self._request_session_open(project, session_id, title=title, from_sidebar=True, interactive=True)

    @staticmethod
    def _requires_background_load(project, session_id):
        """Keep ordinary chats synchronous; send the unavoidable work elsewhere.

        The decision has two calibrated terms, because opening pays for two
        different things (see the constants above): parsing the archive, which
        scales with its size, and painting one page, which scales with the render
        work the newest records represent. A size-only gate cannot see the second
        one at all — a 177 KB archive whose newest record carries three 30 KB
        tool calls has a 90 K page — so measure both, and only then decide.
        """
        try:
            archive = get_session_file_path(str(project), session_id)
        except ValueError:
            return False  # Let load_session report the invalid ID normally.
        try:
            if archive.stat().st_size >= SYNC_LOAD_BYTES:
                return True
        except OSError:
            pass  # A missing file is load_session's error to raise.
        work = sessions.first_screen_work(str(project), session_id, records=INITIAL_HISTORY_RECORDS)
        return work >= SYNC_RENDER_BUDGET

    def _request_session_open(self, project, session_id, *, title, from_sidebar,
                              announce=True, on_opened=None, on_failure=None, interactive=False):
        """Open one archive without letting its size decide how long the GUI stalls.

        Every entry point (sidebar click, ``/resume``, restoring a project's
        remembered conversation) shares this: ordinary archives are read inline,
        large ones go to a worker thread, and any newer navigation request
        supersedes a read still in flight. Returns whether the request was
        accepted; ``False`` means the caller still owns its follow-up work.
        """
        w = self.window
        if w.busy:
            return False
        self._navigation_timer.stop()
        self._pending_selection = None
        # Any new navigation request supersedes an archive still loading.
        self._session_load_generation += 1
        self._cancel_staged_restore()
        self._loader.cancel_pending()
        request = self._session_load_generation
        self._interactive_generation = request if interactive else None
        if from_sidebar and session_id == w.session_id and project == w.project:
            w.project_registry.visit_session(project, session_id)
            w._set_status("")
            return True
        cached = self.session_cache.take(project, session_id)
        if cached is not None:
            committed = self._commit_loaded_session(
                project, session_id, title, from_sidebar, cached.metadata, cached.conversation,
                announce=announce, cached=cached)
            if committed and on_opened is not None:
                on_opened()
            if committed and from_sidebar:
                w._set_status("")
            if not committed:
                self.session_cache.put(cached)
            return True
        # Read the target before touching the visible/session state. A missing
        # archive must leave the current conversation and project together.
        if interactive or self._requires_background_load(project, session_id):
            origin = (w.project, w.session_id, w.conversation,
                      w.conversation.history, len(w.conversation.history))
            bridge = self._session_load_bridge

            def load_in_background():
                try:
                    metadata, conv = load_session(str(project), session_id)
                    error = None
                except Exception as exc:
                    metadata = conv = None
                    error = exc
                return metadata, conv, error

            def deliver(result):
                bridge.completed.emit((request, origin, project, session_id, title,
                                       from_sidebar, announce, on_opened, on_failure, *result))

            self._loader.submit(session_key(project, session_id), load_in_background, deliver)
            if announce:
                w._set_status("正在打开会话…")
            return True
        try:
            metadata, conv = load_session(str(project), session_id)
        except Exception as exc:
            self._report_open_failure(exc, on_failure)
            return True
        committed = self._commit_loaded_session(project, session_id, title, from_sidebar,
                                                metadata, conv, announce=announce)
        if committed and on_opened is not None:
            on_opened()
        if committed and from_sidebar:
            w._set_status("")
        return True

    def _report_open_failure(self, error, on_failure):
        if on_failure is not None:
            try:
                on_failure(error)
            except Exception:
                logging.getLogger(__name__).warning("会话打开失败回调出错", exc_info=True)
        self.window._set_status(f"无法打开会话：{error}")

    def _complete_background_load(self, payload):
        (request, origin, project, session_id, title, from_sidebar, announce, on_opened, on_failure,
         metadata, conv, error) = payload
        w = self.window
        if (request != self._session_load_generation or w.busy
                or w.project != origin[0] or w.session_id != origin[1]
                or w.conversation is not origin[2]
                or w.conversation.history is not origin[3]
                or len(w.conversation.history) != origin[4]):
            return
        if error is not None:
            self._report_open_failure(error, on_failure)
            return
        if request == self._interactive_generation:
            self._start_staged_restore(payload)
            return
        committed = self._commit_loaded_session(project, session_id, title, from_sidebar,
                                                metadata, conv, announce=announce)
        if committed and on_opened is not None:
            on_opened()
        if committed and from_sidebar:
            w._set_status("")

    def _cancel_staged_restore(self):
        self._render_timer.stop()
        job, self._staged_restore = self._staged_restore, None
        if job is not None:
            job["iterator"].close()
            job["page"]._restore_depth = 0
            job["page"].deleteLater()

    def _start_staged_restore(self, payload):
        w = self.window
        request, origin, project, session_id, *_ = payload
        metadata, conversation, _error = payload[-3:]
        state = self.session_states.get(session_key(project, session_id))
        start = (min(state.history_start, max(0, len(conversation.history)-1)) if state else
                 history_window_start(conversation.history, len(conversation.history), record_limit=INITIAL_HISTORY_RECORDS))
        page = type(w.transcript)(w.stage)
        page.hide()
        page.setGeometry(w.transcript.geometry())
        page.apply_appearance(w._appearance_preferences)
        page.setUpdatesEnabled(False)
        page._restore_depth = 1
        self._staged_restore = {
            "payload": payload, "page": page, "state": state, "start": start,
            "theme": theme.current(),
            "iterator": self._iter_build_conversation(start, transcript=page, conversation=conversation),
        }
        self._render_timer.start(0)

    def _advance_staged_restore(self):
        job = self._staged_restore
        if job is None:
            return
        payload = job["payload"]
        (request, origin, project, session_id, title, from_sidebar, announce, on_opened, on_failure,
         metadata, conversation, _error) = payload
        w = self.window
        if (request != self._session_load_generation or w.busy or w.project != origin[0]
                or w.session_id != origin[1] or w.conversation is not origin[2]
                or w.conversation.history is not origin[3] or len(w.conversation.history) != origin[4]):
            self._cancel_staged_restore()
            return
        deadline = time.perf_counter() + .006
        try:
            while time.perf_counter() < deadline:
                next(job["iterator"])
        except StopIteration:
            page = job["page"]
            page._restore_depth = 0
            with page.restore_batch():
                pass
            page.setUpdatesEnabled(True)
            page._needs_state_replay = True
            state = job["state"]
            version = archive_version(project, session_id)
            prepared = SessionPage(
                session_key(project, session_id), conversation, page, metadata, version,
                history_version(conversation), job["start"], state.scroll if state else 0,
                state.follow_bottom if state else True, job["theme"],
                sum(item[2] for item in version if item) * 3 + len(page.messages) * 16_384,
                state.draft if state else "", dict(state.files) if state else {},
                dict(state.images) if state else {}, state.usage if state else (0, 0, 0, 0),
                getattr(page, "_history_recovery_stopped", None) is not None)
            self._staged_restore = None
            committed = self._commit_loaded_session(
                project, session_id, title, from_sidebar, metadata, conversation,
                announce=announce, cached=prepared)
            if committed:
                if on_opened is not None:
                    on_opened()
                if from_sidebar:
                    w._set_status("")
            else:
                page.deleteLater()
            return
        except Exception as error:
            self._cancel_staged_restore()
            self._report_open_failure(error, on_failure)
            return
        self._render_timer.start(0)

    def _commit_loaded_session(self, project, session_id, title, from_sidebar, metadata, conv, *, announce=True, cached=None):
        w = self.window
        if w.session_controller.persistence_error is not None:
            try:
                w.session_controller.save()
            except (OSError, ValueError) as error:
                w._set_status(f"无法保存当前会话：{error}")
                return False
        state = self.session_states.get(session_key(project, session_id))
        if not from_sidebar:
            self._activate_page(conv, session_key(project, session_id), cached)
            w.conversation = conv
            w._adopt_session(session_id)
            self._view_metadata = metadata
            if cached is None:
                if state is not None:
                    self._history_conversation = conv
                    self._history_start = min(state.history_start, max(0, len(conv.history)-1))
                w._render_conversation()
            self._restore_session_state(state, rebuilt=cached is None or getattr(w.transcript, "_needs_state_replay", False))
            w.transcript._needs_state_replay = False
            w._set_chat_mode(bool(conv.history))
            if cached is not None and state is None:
                self._restore_cached_scroll(cached)
            navigation = getattr(w, "sidebar_navigation", None)
            w._set_chat_title(navigation.title(metadata) if navigation is not None else metadata.title)
            if announce:
                w._set_status(f"已恢复会话 {session_id}")
            return True
        # 「最近」是跨项目的：点了一条别的项目的会话，先切到那个项目再打开。
        # `_set_project` 内部会 new_chat()，所以这里不带任何当前状态过去。
        # 用 silent：否则会先闪一下空会话的欢迎页，目标会话紧接着才加载出来
        # （用户报的"每次切换对话整个界面闪一下"就是这么来的）。
        switched = project != w.project
        if switched:
            w._set_project(project, opened=True, silent=True)
            if w.busy or w.project != project:
                w._set_status(f"无法打开会话：项目 {project} 切换失败")
                return False
        # 会话级 Hook：旧会话先收尾，新会话再以 SessionResume 开场。payload 各自
        # 在对应会话的标识生效时抓——SessionEnd 在切换前、SessionResume 在切换后。
        updates_enabled = w.stage.updatesEnabled()
        w.stage.setUpdatesEnabled(False)
        try:
            steps: list[tuple[HookEvent, dict]] = []
            if w._session_hooks_started:
                steps.append((HookEvent.SESSION_END, w._hook_payload(HookEvent.SESSION_END)))
            w._cancel_message_edit()
            self._activate_page(conv, session_key(project, session_id), cached)
            w.conversation = conv
            w._adopt_session(session_id)
            self._view_metadata = metadata
            if cached is None:
                if state is not None:
                    self._history_conversation = conv
                    self._history_start = min(state.history_start, max(0, len(conv.history)-1))
                w._render_conversation()
            self._restore_session_state(state, rebuilt=cached is None or getattr(w.transcript, "_needs_state_replay", False))
            w.transcript._needs_state_replay = False
            if cached is not None and getattr(w.transcript, "_history_recovery_stopped", None) is not None:
                if not w._recovery_available:
                    w._offer_recovery(stopped=w.transcript._history_recovery_stopped)
            steps.append((HookEvent.SESSION_RESUME, w._hook_payload(HookEvent.SESSION_RESUME)))
            w._session_hooks_started = True
            w._spawn_hook_chain(*steps)
            w._set_chat_mode(bool(conv.history))
            w._set_chat_title(title)
            w.input.setFocus()
            w.project_registry.visit_session(project, session_id)
            navigation = getattr(w, "sidebar_navigation", None)
            if navigation is not None and w.selected_project is not None:
                navigation.expanded.add(project)
            w._refresh_sessions()
            w._layout_stage()
            if state is not None:
                self._restore_cached_scroll(state)
            elif cached is not None:
                self._restore_cached_scroll(cached)
        finally:
            w.stage.setUpdatesEnabled(updates_enabled)
        return True

    def _history_window_start(self, end, *, record_limit=HISTORY_PAGE_RECORDS):
        return history_window_start(self.window.conversation.history, end, record_limit=record_limit)

    def _load_earlier_messages(self):
        if self._history_conversation is not self.window.conversation or self._history_start <= 0:
            return
        start = self._history_window_start(self._history_start)
        self._render_conversation(start_index=start, preserve_scroll=True)

    def _render_conversation(self, *, start_index=None, preserve_scroll=False):
        w = self.window
        restored_state = None
        if self._view_conversation is not w.conversation:
            key = session_key(w.project, w.session_id)
            restored_state = self.session_states.get(key)
            cached = self.session_cache.take(*key) if key[1] is not None else None
            if cached is not None and cached.conversation is not w.conversation:
                self.session_cache.dispose(cached)
                cached = None
            self._activate_page(w.conversation, key, cached)
            if cached is not None and start_index is None:
                self._restore_session_state(restored_state)
                w._layout_stage()
                self._restore_cached_scroll(cached)
                return
            if restored_state is not None and start_index is None:
                start_index = min(restored_state.history_start, max(0, len(w.conversation.history)-1))
        if self._connected_transcript is not w.transcript:
            if not w.transcript.property("sessionHistoryConnected"):
                w.transcript.loadEarlierRequested.connect(self._load_earlier_messages)
                w.transcript.setProperty("sessionHistoryConnected", True)
            self._connected_transcript = w.transcript
        if start_index is None:
            if self._history_conversation is w.conversation:
                start_index = min(self._history_start, len(w.conversation.history))
            else:
                start_index = self._history_window_start(len(w.conversation.history), record_limit=INITIAL_HISTORY_RECORDS)
        self._history_conversation = w.conversation
        self._history_start = start_index
        with w.transcript.restore_batch(preserve_scroll=preserve_scroll):
            self._build_conversation(start_index)
            self.window._layout_stage()
        if restored_state is not None:
            self._restore_session_state(restored_state, rebuilt=True)
        self._view_history_version = history_version(w.conversation)
        if w.session_id is not None:
            try:
                self._view_archive_version = archive_version(w.project, w.session_id)
            except (OSError, ValueError):
                self._view_archive_version = None

    def _build_conversation(self, start_index=0):
        for _ in self._iter_build_conversation(start_index):
            pass

    def _iter_build_conversation(self, start_index=0, *, transcript=None, conversation=None):
        w = self.window
        transcript = w.transcript if transcript is None else transcript
        conversation = w.conversation if conversation is None else conversation
        transcript.clear()
        transcript._history_recovery_stopped = None
        if transcript is w.transcript:
            w._recovery_available = False
        records = {}
        assistant_row = None
        assistant_body_parts = []
        assistant_visible_chars = 0
        turn_started = None
        turn_ended = None
        earlier_calls = None

        def finish_turn():
            if assistant_row is not None and assistant_row.activity is not None:
                if assistant_body_parts:
                    full_body = "".join(assistant_body_parts)
                    if assistant_visible_chars < len(full_body):
                        assistant_row.set_body_preview(full_body)
                elapsed = max(0, turn_ended-turn_started) if turn_started is not None and turn_ended is not None else 0
                assistant_row.activity.finish(elapsed_seconds=elapsed)

        history = conversation.history
        for index in range(start_index, len(history)):
            message = history[index]
            if message.role == "user" and (message.content or message.images) and not message.tool_results:
                finish_turn()
                assistant_row = None
                assistant_body_parts = []
                assistant_visible_chars = 0
                turn_started = message.created_at
                turn_ended = None
                records.clear()
                row = transcript.start_message("user", message.content[:ASSISTANT_PREVIEW_CHARS], created_at=message.created_at,
                                          history_index=index, historical=True)
                if len(message.content) > ASSISTANT_PREVIEW_CHARS:
                    row.set_body_preview(message.content)
                row.set_images(message.images)
            elif message.role == "assistant":
                turn_ended = message.created_at or turn_ended
                if assistant_row is None:
                    assistant_row = transcript.start_message("assistant", "", created_at=message.created_at,
                                                        historical=True)
                    assistant_row.add_activity()
                    assistant_body_parts = []
                    assistant_visible_chars = 0
                if message.thinking_blocks and w.show_thinking:
                    for block in message.thinking_blocks:
                        assistant_row.activity.add_reasoning(block.thinking, preview_limit=ASSISTANT_PREVIEW_CHARS)
                if message.tool_uses:
                    if assistant_body_parts:
                        assistant_row.activity.add_commentary("".join(assistant_body_parts), preview_limit=ASSISTANT_PREVIEW_CHARS)
                        assistant_row.reset_body()
                        assistant_row.body.hide()
                        assistant_body_parts = []
                        assistant_visible_chars = 0
                    if message.content:
                        assistant_row.activity.add_commentary(message.content, preview_limit=ASSISTANT_PREVIEW_CHARS)
                elif message.content:
                    chunk = ("\n\n" if assistant_body_parts else "") + message.content
                    assistant_body_parts.append(chunk)
                    # 切点先吸到围栏边界再截：直接按字符数切会把代码块切一半，
                    # 围栏不再闭合，代码卡片匹配不到闭合围栏就不画——预览里的
                    # "完整的代码"会没了框（见 history_window.fence_safe_cut）。
                    combined = "".join(assistant_body_parts)
                    cut = fence_safe_cut(combined, ASSISTANT_PREVIEW_CHARS)
                    if cut > assistant_visible_chars:
                        assistant_row.append(combined[assistant_visible_chars:cut])
                        assistant_visible_chars = cut
            for call in message.tool_uses:
                arguments = call.input if isinstance(call.input, dict) else {}
                transcript.tool_event(ToolEvent(call.tool_use_id, call.name, arguments, Phase.REQUESTED))
                records[call.tool_use_id] = transcript.activity()
                yield index
            for result in message.tool_results:
                activity = records.get(result.tool_use_id)
                if activity is None:
                    # A bounded first page can begin between a tool request and
                    # its result. Recreate just that record from the earlier
                    # source so the visible result remains inspectable.
                    if earlier_calls is None:
                        earlier_calls = {}
                        for prior_index in range(start_index-1, -1, -1):
                            for call in history[prior_index].tool_uses:
                                earlier_calls.setdefault(call.tool_use_id, call)
                    call = earlier_calls.get(result.tool_use_id)
                    if call is None:
                        continue
                    if assistant_row is not None and assistant_body_parts:
                        assistant_row.activity.add_commentary("".join(assistant_body_parts), preview_limit=ASSISTANT_PREVIEW_CHARS)
                        assistant_row.reset_body()
                        assistant_row.body.hide()
                        assistant_body_parts = []
                        assistant_visible_chars = 0
                    arguments = call.input if isinstance(call.input, dict) else {}
                    transcript.tool_event(ToolEvent(call.tool_use_id, call.name, arguments, Phase.REQUESTED))
                    assistant_row = transcript.current
                    activity = records[result.tool_use_id] = transcript.activity()
                record = activity.records[result.tool_use_id]
                content = result.content
                if len(content) <= 30_000:
                    try:
                        decoded = json.loads(content)
                        if isinstance(decoded, dict) and "content" in decoded:
                            content = str(decoded["content"])
                    except (ValueError, TypeError):
                        pass
                activity.tool_event(ToolEvent(result.tool_use_id, record.name, record.arguments, Phase.END, Result(content, result.is_error)))
                activity.phase_label.hide()
                yield index
            yield index
        finish_turn()
        transcript.set_earlier_count(start_index)
        if conversation.history:
            from .agent import CANCELLED_NOTICE, ERROR_NOTICE
            terminal = conversation.history[-1].content
            state = conversation.history[-1].turn_status
            if terminal in {CANCELLED_NOTICE, ERROR_NOTICE} or state in {"cancelled", "failed"}:
                transcript._history_recovery_stopped = terminal == CANCELLED_NOTICE or state == "cancelled"
                if transcript is w.transcript:
                    w._offer_recovery(stopped=transcript._history_recovery_stopped)
