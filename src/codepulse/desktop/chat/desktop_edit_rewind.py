"""Message edit, recall, and checkpoint rewind controller for SilverDesktopApp."""
from __future__ import annotations

import logging

from PySide6.QtCore import QThreadPool, QTimer, Qt
from PySide6.QtWidgets import QDialog

from codepulse import sessions
from codepulse.desktop.chat.desktop_attachments import extract_attached_files
from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob


class EditRewindController:
    """Handles message editing, recall confirmation, and file-history rewind."""

    def __init__(self, app) -> None:
        self._app = app

    def _edit_view_from_top(self):
        """编辑长消息时视图停回开头，光标仍留在末尾。

        `moveCursor(End)` 之后 Qt 会把视图滚到光标处；行数一旦超过输入框的
        `MAX_VISIBLE_LINES`（12 行），开头那几行就被滚出去了，看着像原文被
        截断（2026-11-16 用户截图：气泡里有「使用Three.js…」，编辑框里从
        「action4 3D 拆解可视化页面：」开始）。光标位置不动，接着写还是续在末尾；
        高度自适应那一拍的 ensureCursorVisible 会再拉一次，所以压两拍。
        """
        editor = self._app.input
        editor.verticalScrollBar().setValue(0)
        for delay in (0, 40):
            QTimer.singleShot(delay, editor, lambda: editor.verticalScrollBar().setValue(0))

    def _edit_message(self, message):
        pending = getattr(message, 'pending_message', None)
        if pending is not None:
            # 已在对话里、但模型还没读到：编辑等于撤回后改回草稿（任务还在跑）。
            self._app._edit_pending_message(pending)
            return
        index = message.history_index
        if message.role != "user" or index is None or not 0 <= index < len(self._app.conversation.history):
            return
        if self._app.busy:
            # 正在回复时点编辑：先停下本轮，停稳后由 `_run_deferred_message_action` 接着走。
            self._app._defer_message_action(message, "edit")
            return
        target_msg = self._app.conversation.history[index]
        target_content = target_msg.content
        target_images = list(target_msg.images)
        history = getattr(self._app, "file_history", None)
        if history is None or not getattr(history, "snapshots", None):
            self._enter_message_edit(message, target_content, target_images)
            return
        if self._app._edit_probe_job is not None:
            # 上一条的检查点比对还在跑：不叠加任务，也不中途换编辑对象。
            self._app._set_status("正在比对检查点，请稍候", timeout_ms=2600)
            return
        # “这条消息之后改了哪些文件”要在工作线程里比对：备份读盘加全文
        # difflib，大仓库会卡住 UI。结果回来后再决定弹确认框还是直接编辑。
        self._app._edit_probe = (message, index, target_content, target_images, "edit", self._app.conversation, dict(extract_attached_files(target_msg.attachment_context)))
        job = WorkspaceJob("edit_probe", 0, lambda cancelled: self._probe_checkpoint(history, index))
        job.signals.completed.connect(self._edit_probe_finished, Qt.ConnectionType.QueuedConnection)
        self._app._edit_probe_job = job
        QThreadPool.globalInstance().start(job)

    def _probe_checkpoint(self, history, index):
        """工作线程入口：定位检查点并汇总其后文件改动，不碰任何 Qt 对象。"""
        try:
            snap_idx = history.snapshot_for_history_index(index)
        except (OSError, ValueError):
            return None, []
        if snap_idx is None:
            return None, []
        backups = getattr(history.snapshots[snap_idx], "backups", None) or {}
        if not backups:
            return snap_idx, []
        return snap_idx, history.summarize_changes(snap_idx)

    def _recall_message(self, message):
        """页脚 ↩：整条撤回。未读补充直接摘掉；历史行先确认，确认后若本轮仍在跑
        再停下并回退到该消息之前——点「取消」绝不打断正在运行的回复。"""
        pending = getattr(message, 'pending_message', None)
        if pending is not None:
            self._app._withdraw_pending_message(pending)
            return
        index = message.history_index
        if message.role != "user" or index is None or not 0 <= index < len(self._app.conversation.history):
            return
        target_msg = self._app.conversation.history[index]
        target_content = target_msg.content
        target_images = list(target_msg.images)
        history = getattr(self._app, "file_history", None)
        if history is None or not getattr(history, "snapshots", None):
            # 没有检查点也要先确认：撤回是不可逆动作，绝不静默删轮，也不在确认前停掉运行中的回复。
            expected_conv = self._app.conversation
            prompt = (
                "当前回复正在进行中，确认后将先停止并撤回这条消息及其后的对话（没有可还原的文件检查点）。"
                if self._app.busy else
                "撤回这条消息及其后的对话？没有可还原的文件检查点。"
            )
            if self._app._confirm("确认撤回", prompt, "撤回"):
                if self._app.conversation is not expected_conv or message not in self._app.transcript.messages:
                    return
                self._execute_confirmed_recall(message, index, target_content, None, False)
            return
        if self._app._edit_probe_job is not None:
            # 上一条的检查点比对还在跑：不叠加任务，也不中途换撤回对象。
            self._app._set_status("正在比对检查点，请稍候", timeout_ms=2600)
            return
        # “这条消息之后改了哪些文件”要在工作线程里比对（同编辑入口的探测），
        # 结果回来后先弹确认框；只有用户点确认后才停止运行中的回复并执行回退。
        self._app._edit_probe = (
            message, index, target_content, target_images, "recall",
            self._app.conversation, dict(extract_attached_files(target_msg.attachment_context)),
        )
        job = WorkspaceJob("edit_probe", 0, lambda cancelled: self._probe_checkpoint(history, index))
        job.signals.completed.connect(self._edit_probe_finished, Qt.ConnectionType.QueuedConnection)
        self._app._edit_probe_job = job
        QThreadPool.globalInstance().start(job)

    def _execute_confirmed_recall(self, message, index, target_content, snap_idx, restore):
        """用户已点「撤回」确认：若本轮仍在运行，此时才停下并在停稳后落账。"""
        if self._app.busy:
            self._app._deferred_message_action = (message, "recall_confirmed", index, target_content, snap_idx, restore)
            self._app.stop()
            self._app._set_status("正在停止，停止后完成撤回…", timeout_ms=4000)
            return
        self._finish_confirmed_recall(index, target_content, snap_idx, restore)

    def _finish_confirmed_recall(self, index, target_content, snap_idx, restore):
        if not 0 <= index < len(self._app.conversation.history):
            return
        current = self._app.conversation.history[index]
        if current.role != "user" or current.content != target_content:
            return
        if snap_idx is None:
            self._recall_truncate(index)
            return
        self._recall_rewind(snap_idx, restore)

    def _edit_probe_finished(self, payload):
        _kind, _ticket, result, error = payload
        self._app._edit_probe_job = None
        probe = self._app._edit_probe
        self._app._edit_probe = None
        if probe is None:
            return
        message, index, target_content, target_images = probe[:4]
        mode = probe[4] if len(probe) > 4 else "edit"
        expected_conv = probe[5] if len(probe) > 5 else None
        if expected_conv is not None and self._app.conversation is not expected_conv:
            return
        source_conv = expected_conv if expected_conv is not None else self._app.conversation
        target_files = probe[6] if len(probe) > 6 else extract_attached_files(
            source_conv.history[index].attachment_context
            if 0 <= index < len(source_conv.history) else ""
        )
        if error:
            logging.getLogger(__name__).warning("检查点比对失败：%s", error)
        snap_idx, changed_files = result if isinstance(result, tuple) else (None, [])
        if mode != "recall" and self._app.busy:
            return
        # 比对期间会话可能已被改写（压缩 / 回滚 / 另一次编辑）：对象或内容
        # 对不上就丢掉这次结果，绝不能拿旧差异去还原文件。
        if not 0 <= index < len(self._app.conversation.history):
            return
        current = self._app.conversation.history[index]
        if current.role != "user" or current.content != target_content:
            return
        def _still_valid(*, require_idle: bool) -> bool:
            if expected_conv is not None and self._app.conversation is not expected_conv:
                return False
            if require_idle and self._app.busy:
                return False
            if not 0 <= index < len(self._app.conversation.history):
                return False
            item = self._app.conversation.history[index]
            return item.role == "user" and item.content == target_content

        if mode == "recall":
            # 撤回必须先确认：有文件差异走「确认撤回」弹窗（列明改动、可选还原），
            # 无差异也过一道简单确认，绝不静默删轮；点取消不打断正在运行的回复。
            was_busy = self._app.busy
            restore = False
            if changed_files:
                from codepulse.desktop.chat.desktop_undo_dialog import UndoConfirmDialog
                dialog = UndoConfirmDialog(self._app, changed_files)
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return
                restore = dialog.restore_files()
            else:
                prompt = (
                    "当前回复正在进行中，确认后将先停止并撤回这条消息及其后的对话。"
                    if was_busy else
                    "撤回这条消息及其后的对话？本轮没有文件改动。"
                )
                if not self._app._confirm("确认撤回", prompt, "撤回"):
                    return
                # 弹窗期间仍在跑的回复可能刚改过文件：有检查点时一并还原，无改动则是空操作。
                restore = bool(was_busy and snap_idx is not None)
            if not _still_valid(require_idle=False):
                return
            self._execute_confirmed_recall(message, index, target_content, snap_idx, restore)
            return
        if snap_idx is not None and changed_files:
            from codepulse.desktop.chat.desktop_undo_dialog import UndoConfirmDialog
            dialog = UndoConfirmDialog(self._app, changed_files)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            if not _still_valid(require_idle=True):
                return
            if dialog.restore_files():
                self._rewind_to_checkpoint(snap_idx, target_content, target_images, target_files)
                return
        self._enter_message_edit(message, target_content, target_images, target_files)

    def _rewind_to_checkpoint(self, snap_idx, target_content, target_images, target_files=None):
        try:
            changes, messages = self._app.file_history.rewind(snap_idx, restore_files=True)
        except (OSError, ValueError) as exc:
            self._app._set_status(f"还原文件失败：{exc}")
            return
        self._finish_rewind(messages, changes)
        # 消息已随历史撤掉，正文与附件回到输入框当作新草稿继续编辑。
        self._app.input.setPlainText(target_content)
        self._app._attached_files = dict(target_files or {})
        self._app._attached_images = {f"history:{i}": image for i, image in enumerate(target_images)}
        self._app._refresh_attachments()
        self._app._layout_stage()
        self._app.input.setFocus()
        self._app.input.moveCursor(self._app.input.textCursor().MoveOperation.End)
        self._edit_view_from_top()

    def _recall_rewind(self, snap_idx, restore_files):
        """撤回：回退对话到该消息之前，按确认框的选择决定是否还原本轮文件。"""
        try:
            changes, messages = self._app.file_history.rewind(snap_idx, restore_files=restore_files)
        except (OSError, ValueError) as exc:
            self._app._set_status(f"撤回失败：{exc}")
            return
        self._finish_rewind(messages, changes)

    def _recall_truncate(self, index):
        """消息早于第一个检查点：没有文件可还原，只截断对话。"""
        self._finish_rewind(self._app.conversation.messages()[:index], [])

    def _finish_rewind(self, messages, changes):
        """撤回/回滚共用的收尾：截掉消息、刷新各处视图并落盘会话。"""
        from codepulse.desktop.chat.desktop_clarification import close_question

        close_question(self._app)
        if self._app._editing_message is not None:
            self._cancel_message_edit(restore=False)
            self._app.input.clear()
            self._app._attached_files.clear()
            self._app._attached_images.clear()
            self._app._refresh_attachments()
        self._app._turn_outcome = ""
        self._app._last_error = ""
        self._app._stopped = False
        if hasattr(self._app, "_pending_team_messages"):
            self._app._pending_team_messages.clear()
        self._app._overview_tool_calls = []
        self._app._overview_plan = None
        self._app._overview_last_elapsed_sec = 0.0
        drop_guidance = getattr(self._app, "_drop_pending_guidance", None)
        if callable(drop_guidance):
            if not messages:
                drop_guidance()
            else:
                kept_ids = {getattr(m, "steering_id", "") for m in messages if getattr(m, "steering_id", "")}
                queue_items = getattr(self._app, "_pending_prompt_queue", None)
                if queue_items is not None:
                    stale = [item for item in list(queue_items) if item.kind == "pending" and item.steering_id not in kept_ids]
                    for item in stale:
                        queue_items.remove(item)
                        remove_row = getattr(self._app, "_remove_pending_row", None)
                        if callable(remove_row):
                            remove_row(item)
                    sync_pending = getattr(self._app, "_sync_pending_messages", None)
                    if callable(sync_pending):
                        sync_pending()
        self._app.conversation.replace_messages(messages)
        # 与 TUI 对齐：回滚后上下文回到检查点，重置自动压缩熔断计数以免永久失效。
        runtime = getattr(self._app, "context_runtime", None)
        auto_compact = getattr(runtime, "auto_compact", None)
        if auto_compact is not None and callable(getattr(auto_compact, "succeeded", None)):
            auto_compact.succeeded()
        view = getattr(self._app, "conversation_view", None)
        if view is not None and hasattr(view, "note_user_activity"):
            view.note_user_activity()
        self._app._render_conversation()
        self._app._set_chat_mode(bool(messages))
        sid = self._app.session_id
        has_override = bool(sid and sessions.has_title_override(self._app.project, sid))
        rewound_title = sessions.title_from_messages(messages)
        if not has_override:
            self._app._set_chat_title("新会话" if not messages else rewound_title)
            view = getattr(self._app, "conversation_view", None)
            if view is not None:
                view._view_metadata = None
        ring = getattr(self._app, "context_ring", None)
        if ring is not None:
            ring.refresh()
        workspace = getattr(self._app, "file_workspace", None)
        if workspace is not None:
            clear_turn = getattr(workspace, "clear_turn_changes", None)
            if callable(clear_turn):
                clear_turn()
            refresh_fn = getattr(workspace, "refresh_changes", None) or getattr(workspace, "refresh", None)
            if callable(refresh_fn):
                try:
                    refresh_fn()
                except Exception:
                    logging.getLogger(__name__).debug("撤回后刷新工作区变更失败", exc_info=True)
        if sid is not None:
            self._app._flush_persistence()
            try:
                self._app.session_controller.save(title=None if has_override else rewound_title)
            except (OSError, ValueError):
                pass
            sessions.forget_session_meta(self._app.project, sid)
        overview = getattr(self._app, "overview_store", None)
        if overview is not None:
            overview.on_session_changed()
        refresh_sessions = getattr(self._app, "_refresh_sessions", None)
        if callable(refresh_sessions):
            refresh_sessions()
        if changes:
            self._app._set_status(f"已撤回并还原 {len(changes)} 个文件", timeout_ms=5200)

    def _enter_message_edit(self, message, target_content, target_images, target_files=None):
        if self._app._editing_message is None:
            self._app._edit_draft = self._app.input.toPlainText()
            self._app._edit_attachments = (dict(self._app._attached_files), dict(self._app._attached_images))
        self._app._editing_message = message
        # Historical rows may show a short preview. Edit the original message,
        # rather than the text currently laid out in its widget.
        self._app.input.setPlainText(target_content)
        if target_files is None and message.history_index is not None and 0 <= message.history_index < len(self._app.conversation.history):
            target_files = extract_attached_files(self._app.conversation.history[message.history_index].attachment_context)
        self._app._attached_files = dict(target_files or {})
        self._app._attached_images = {f"history:{i}": image for i, image in enumerate(target_images)}
        self._app._refresh_attachments()
        self._app.edit_notice.show()
        self._app._sync_retry_notice()
        self._app._layout_stage()
        self._app.input.setFocus()
        self._app.input.moveCursor(self._app.input.textCursor().MoveOperation.End)
        self._edit_view_from_top()

    def _cancel_message_edit(self, restore=True):
        if self._app._editing_message is None:
            return
        self._app._editing_message = None
        self._app.edit_notice.hide()
        self._app._sync_retry_notice()
        if restore:
            self._app.input.setPlainText(self._app._edit_draft)
            if self._app._edit_attachments is not None:
                self._app._attached_files, self._app._attached_images = self._app._edit_attachments
                self._app._refresh_attachments()
        self._app._input_changed()
        self._app._edit_draft = ""
        self._app._edit_attachments = None
        # edit_notice.hide() 只是把布局失效投递出去，此刻同步读
        # compose_layout.sizeHint() 拿到的仍是编辑态高度，输入卡会永远
        # 停在编辑时的尺寸。延后一拍再排，与输入框长高的处理一致。
        self._app._schedule_compose_relayout()

