"""Qt conversation adapter: renders events, history and recovery actions.

Session business state belongs to SessionController; this adapter only reads
and updates its explicit window view. The window keeps small callback forwarders
so existing shortcuts and integrations retain their entry points.
"""
from __future__ import annotations

import json
import queue
import re
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QSignalBlocker
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QHBoxLayout, QListWidgetItem, QVBoxLayout, QWidget

from . import desktop_events as events, desktop_theme as theme
from .agent import Phase, ToolEvent
from .conversation import Conversation
from .desktop_chat import ChatLineEdit
from .desktop_navigation import PINNED_ROLE, TIP_ROLE
from .desktop_typography import text_font
from .hook import Event as HookEvent
from .sessions import delete_session, export_session, list_sessions, load_session, rename_session
from .tool import Result

SESSION_PROJECT_ROLE = Qt.ItemDataRole.UserRole + 1



class DesktopConversationView:
    def __init__(self, window, *, dialog_factory, session_popup_factory, button_factory, label_factory):
        self.window = window
        self.dialog_factory = dialog_factory
        self.session_popup_factory = session_popup_factory
        self.button_factory = button_factory
        self.label_factory = label_factory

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
        try:
            metadata, conversation = load_session(str(w.project), session_id)
        except Exception as exc:
            w._set_status(f"无法打开会话：{exc}")
            return
        w.conversation = conversation
        w._adopt_session(session_id)
        w._render_conversation()
        w._set_chat_mode(bool(conversation.history))
        navigation = getattr(w, "sidebar_navigation", None)
        w._set_chat_title(navigation.title(metadata) if navigation is not None else metadata.title)
        w._set_status(f"已恢复会话 {session_id}")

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
                w._refresh_dock()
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
                w._refresh_dock()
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
        w._close_settings_page()
        w._end_session_hooks_for_switch()
        w._cancel_message_edit(restore=False)
        w.conversation = Conversation()
        w._turn_attachment_context = ""
        w.session_id = None
        w._reset_session_resources()
        w._setup_skills()
        w._recovery_available = False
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
        entries = []
        for project in w.project_registry.session_paths:
            if not project.is_dir():
                continue
            for session in list_sessions(str(project)):
                entries.append((session, project))
        entries.sort(key=lambda pair: w.project_registry.last_visited(pair[1], pair[0].session_id) or pair[0].updated_at, reverse=True)
        return entries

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
        if w.busy:
            return
        if session_id == w.session_id and project == w.project:
            w.project_registry.visit_session(project, session_id)
            w._refresh_sessions()
            return
        # Read the target before touching the visible/session state. A missing
        # archive must leave the current conversation and project together.
        try:
            _, conv = load_session(str(project), session_id)
        except Exception as exc:
            w._set_status(f"无法打开会话：{exc}")
            return
        # 「最近」是跨项目的：点了一条别的项目的会话，先切到那个项目再打开。
        # `_set_project` 内部会 new_chat()，所以这里不带任何当前状态过去。
        # 用 silent：否则会先闪一下空会话的欢迎页，目标会话紧接着才加载出来
        # （用户报的"每次切换对话整个界面闪一下"就是这么来的）。
        switched = project != w.project
        if switched:
            w._set_project(project, opened=True, silent=True)
            if w.busy or w.project != project:
                w._set_status(f"无法打开会话：项目 {project} 切换失败")
                return
        # 会话级 Hook：旧会话先收尾，新会话再以 SessionResume 开场。payload 各自
        # 在对应会话的标识生效时抓——SessionEnd 在切换前、SessionResume 在切换后。
        with w.transcript.restore_batch():
            steps: list[tuple[HookEvent, dict]] = []
            if w._session_hooks_started:
                steps.append((HookEvent.SESSION_END, w._hook_payload(HookEvent.SESSION_END)))
            w._cancel_message_edit()
            w.conversation = conv
            w._adopt_session(session_id)
            steps.append((HookEvent.SESSION_RESUME, w._hook_payload(HookEvent.SESSION_RESUME)))
            w._session_hooks_started = True
            w._spawn_hook_chain(*steps)
            w._render_conversation()
            w._set_chat_mode(bool(conv.history))
            w._set_chat_title(title)
            w.input.setFocus()
            w.project_registry.visit_session(project, session_id)
            navigation = getattr(w, "sidebar_navigation", None)
            if navigation is not None and w.selected_project is not None:
                navigation.expanded.add(project)
            w._refresh_sessions()
            w._layout_stage()

    def _render_conversation(self):
        with self.window.transcript.restore_batch():
            self._build_conversation()
            self.window._layout_stage()

    def _build_conversation(self):
        w = self.window
        w.transcript.clear()
        w._recovery_available = False
        records = {}
        assistant_row = None
        turn_started = None
        turn_ended = None

        def finish_turn():
            if assistant_row is not None and assistant_row.activity is not None:
                elapsed = max(0, turn_ended-turn_started) if turn_started is not None and turn_ended is not None else 0
                assistant_row.activity.finish(elapsed_seconds=elapsed)

        for index, message in enumerate(w.conversation.history):
            if message.role == "user" and (message.content or message.images) and not message.tool_results:
                finish_turn()
                assistant_row = None
                turn_started = message.created_at
                turn_ended = None
                records.clear()
                row = w._start_message("user", message.content, created_at=message.created_at,
                                          history_index=index, historical=True)
                row.set_images(message.images)
            elif message.role == "assistant":
                turn_ended = message.created_at or turn_ended
                if assistant_row is None:
                    assistant_row = w._start_message("assistant", "", created_at=message.created_at,
                                                        historical=True)
                    assistant_row.add_activity()
                if message.thinking_blocks and w.show_thinking:
                    for block in message.thinking_blocks:
                        assistant_row.activity.add_reasoning(block.thinking)
                if message.tool_uses:
                    if message.content:
                        assistant_row.activity.add_commentary(message.content)
                elif message.content:
                    prefix = "\n\n" if assistant_row.body.toPlainText() else ""
                    assistant_row.append(prefix+message.content)
            for call in message.tool_uses:
                w.transcript.tool_event(ToolEvent(call.tool_use_id, call.name, call.input, Phase.REQUESTED))
                records[call.tool_use_id] = w.transcript.activity()
            for result in message.tool_results:
                activity = records.get(result.tool_use_id)
                if activity is None:
                    continue
                record = activity.records[result.tool_use_id]
                content = result.content
                try:
                    decoded = json.loads(content)
                    if isinstance(decoded, dict) and "content" in decoded:
                        content = str(decoded["content"])
                except (ValueError, TypeError):
                    pass
                activity.tool_event(ToolEvent(result.tool_use_id, record.name, record.arguments, Phase.END, Result(content, result.is_error)))
                activity.phase_label.hide()
        finish_turn()
        if w.conversation.history:
            from .agent import CANCELLED_NOTICE, ERROR_NOTICE
            terminal = w.conversation.history[-1].content
            state = w.conversation.history[-1].turn_status
            if terminal in {CANCELLED_NOTICE, ERROR_NOTICE} or state in {"cancelled", "failed"}:
                w._offer_recovery(stopped=terminal == CANCELLED_NOTICE or state == "cancelled")
