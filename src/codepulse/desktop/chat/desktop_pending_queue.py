"""Staged busy-prompt queue and mid-turn steering coordination for the desktop window."""
from __future__ import annotations

import json
import sqlite3
import time
from collections import deque

from codepulse.desktop.chat.desktop_pending_messages import PendingMessage, PendingMessageRow
from codepulse.desktop.theme.desktop_typography import ui_px

PROMPT_QUEUE_LIMIT = 19


class DesktopPendingQueue:
    """Owns composer staged prompts and mid-turn steering row transitions."""

    def __init__(self, window) -> None:
        self.window = window

    def dispatch_busy_prompt(self, prompt: str) -> None:
        """Stage drafts that are not in the conversation yet; never as history."""
        w = self.window
        if len(w._pending_prompt_queue) >= PROMPT_QUEUE_LIMIT:
            w._set_status(f"待处理消息已达 {PROMPT_QUEUE_LIMIT} 条上限。", timeout_ms=3600)
            return
        resolved_images = w._resolve_images_dict(w._attached_images)
        if resolved_images is None:
            return
        message = PendingMessage(prompt, dict(w._attached_files), resolved_images)
        w._pending_prompt_queue.append(message)
        w.input.clear()
        w._attached_files.clear()
        w._attached_images.clear()
        w._refresh_attachments()
        w._input_changed()
        if getattr(w.preferences, "queue_send_mode", "immediate") == "immediate":
            # 直接先尝试引导提交，成功时无需为暂存区构造并立即销毁一行 PendingMessageRow。
            w._guide_pending_message(message)
            if message in w._pending_prompt_queue and message.kind != "pending":
                w._sync_pending_messages()
        else:
            w._sync_pending_messages()
            w._set_status("消息已暂存；点击“引导”可立即补充当前任务，或等待本轮结束后发送。", timeout_ms=3600)

    def sync_pending_messages(self) -> None:
        w = self.window
        while w.pending_messages_layout.count():
            item = w.pending_messages_layout.takeAt(0)
            item.widget().hide()
            item.widget().deleteLater()
        w._pending_guidance_rows = []
        staged = [message for message in w._pending_prompt_queue if message.kind != "pending"]
        for message in staged:
            row = PendingMessageRow(
                message,
                w._guide_pending_message,
                w._remove_pending_message,
                w._edit_pending_message,
                w.pending_messages_content,
            )
            w.pending_messages_layout.addWidget(row)
            w._pending_guidance_rows.append((row, message.kind))
        w._sync_pending_transcript_rows()
        w.pending_messages_layout.invalidate()
        height = sum(row.sizeHint().height() for row, _kind in w._pending_guidance_rows)
        height += max(0, len(w._pending_guidance_rows) - 1) * w.pending_messages_layout.spacing()
        w.pending_messages_content.setMinimumHeight(height)
        max_h = max(ui_px(144), ui_px(44) * 3 + w.pending_messages_layout.spacing() * 2)
        w.pending_messages.setFixedHeight(min(max_h, height))
        w.pending_messages.setVisible(bool(staged))
        layout_stage = getattr(w, "_layout_stage", None)
        if callable(layout_stage) and not getattr(getattr(w, "transcript", None), "_restore_depth", 0):
            layout_stage()
        else:
            w._schedule_compose_relayout()

    def sync_pending_transcript_rows(self) -> None:
        """Ensure each submitted steering supplement has a visible transcript row."""
        w = self.window
        for message in w._pending_prompt_queue:
            if message.kind != "pending":
                continue
            row = getattr(message, "row", None)
            if row is not None and row in w.transcript.messages:
                continue
            message.row = w.transcript.start_pending_message(
                message.text or "请查看我添加的图片或文件。",
                created_at=message.created_at,
                images=list(message.images.values()),
                files=list(message.files.keys()),
                pending=message,
            )
            message.row.offer_withdraw(
                lambda _checked=False, message=message: w._withdraw_pending_message(message)
            )

    def remove_pending_row(self, message) -> None:
        w = self.window
        row = getattr(message, "row", None)
        message.row = None
        if row is not None and row in w.transcript.messages:
            w.transcript.remove_message(row)

    def guide_pending_message(self, message) -> None:
        w = self.window
        if w._input_locked or message not in w._pending_prompt_queue:
            return
        if message.kind == "pending":
            return
        if not w.busy:
            w._send_pending_message(message)
            return
        kwargs = {}
        if message.files:
            kwargs["attachment_context"] = json.dumps(
                [{"path": path, "content": content} for path, content in message.files.items()],
                ensure_ascii=False,
            )
        if message.images:
            resolved_images = w._resolve_images_dict(message.images)
            if resolved_images is None:
                return
            kwargs["images"] = list(resolved_images.values())
        result = w.session_runs.steer(message.text or "请查看我添加的图片或文件。", **kwargs)
        if result and getattr(result, "steered", False):
            view = getattr(w, "conversation_view", None)
            if view is not None and hasattr(view, "note_user_activity"):
                view.note_user_activity()
            message.kind = "pending"
            message.steering_id = getattr(result, "steering_id", "")
            w._sync_pending_messages()
            w._cut_for_steering(message)
            w._set_status("补充已提交：模型会先读懂它，正在跑的步骤会尽快让路。", timeout_ms=3600)
        else:
            if getattr(result, "reason", "") == "invalid":
                message.kind = "held"
                w._set_status("消息未能提交，请编辑后重试。", timeout_ms=4200)
            else:
                w._set_status("当前任务正在准备或结束，消息已保留，将在本轮结束后发送。", timeout_ms=3600)

    def cut_for_steering(self, message):
        """Keep mid-turn steering within one continuous turn by splitting subsequent activity."""
        w = self.window
        previous = w.transcript.current
        if previous is None or previous.role != "assistant" or previous.activity is None:
            return None
        if previous.activity._streaming_response or previous.activity._response_kind == "text":
            return None
        head = previous.turn_head or previous
        provisional = False
        for key, row in list(w._steering_rows.items()):
            if row is previous:
                w._steering_rows.pop(key, None)
                w._steering_cut.add(key)
                provisional = True
        if provisional and previous.is_blank():
            w.transcript.remove_message(previous)
            previous = next(
                (seg for seg in reversed([head, *head.turn_segments]) if seg in w.transcript.messages),
                head,
            )
        previous.suppress_footer = True
        previous.stream.feed(previous.stream.adapter.close("text"), immediate=True)
        previous.stream.flush()
        previous.set_generating(False)
        previous._refresh_footer()
        if previous.activity is not None:
            previous.activity.phase_label.setVisible(False)
        started = getattr(w, "_turn_started", time.monotonic())
        segment = w._start_message("assistant", supersede=False, continuation=True, turn_head=head)
        w.transcript.start_activity(started, continuation=True)
        segment.stream.flush()
        has_waiting = any(
            record.state == "waiting"
            for seg in (head, *head.turn_segments)
            if seg.activity is not None
            for record in seg.activity._records.values()
        )
        has_running = any(
            record.state in {"requested", "start"}
            for seg in (head, *head.turn_segments)
            if seg.activity is not None
            for record in seg.activity._records.values()
        )
        if has_waiting:
            segment.activity._response_kind = "tool"
            segment.activity.phase_label.start("等待你的授权")
        elif has_running:
            segment.activity._response_kind = "tool"
            segment.activity.phase_label.start("正在执行工具…")
        else:
            segment.activity.begin_waiting()
            segment.activity.status("正在接收补充要求。")
        if message.steering_id:
            w._steering_rows[message.steering_id] = segment
            w._steering_cut.add(message.steering_id)
        return segment

    def withdraw_pending_message(self, message) -> bool:
        w = self.window
        if message not in w._pending_prompt_queue:
            return False
        if message.kind == "pending":
            if not w.busy:
                persisted = next(
                    (
                        item
                        for item in w.conversation.history
                        if item.steering_id == message.steering_id and item.turn_status == "steering_pending"
                    ),
                    None,
                )
                if persisted is None:
                    return False
                from codepulse.execution import ExecutionJournal
                try:
                    ExecutionJournal(w.project).reject_steering(message.steering_id)
                    w.conversation.replace_messages(
                        [item for item in w.conversation.history if item is not persisted]
                    )
                    if w.session_id is not None:
                        w.session_controller.save()
                except (OSError, sqlite3.Error):
                    w._set_status("消息未能撤回，请稍后重试。", timeout_ms=4200)
                    return False
            elif not message.steering_id or not w.session_runs.unsteer(message.steering_id):
                w._set_status("这条补充已开始读取，请在输入框继续补充修改。", timeout_ms=4200)
                return False
            seg = w._steering_rows.pop(message.steering_id, None)
            w._steering_cut.discard(message.steering_id)
            if seg is not None and seg is w.transcript.current and seg.is_blank() and seg.turn_head is not None:
                chain = [seg.turn_head, *seg.turn_head.turn_segments]
                idx = chain.index(seg) if seg in chain else -1
                prev = chain[idx - 1] if idx > 0 else seg.turn_head
                prev_pos = w.transcript.messages.index(prev) if prev in w.transcript.messages else -1
                seg_pos = w.transcript.messages.index(seg) if seg in w.transcript.messages else -1
                between = (
                    [m for m in w.transcript.messages[prev_pos + 1:seg_pos] if m is not message.row]
                    if 0 <= prev_pos < seg_pos else [None]
                )
                if not between and prev in w.transcript.messages:
                    w.transcript.remove_message(seg)
                    w.transcript.current = prev
                    prev.suppress_footer = False
                    prev.set_generating(w.busy)
                    prev._refresh_footer()
                    if prev.activity is not None and prev.activity.running:
                        has_waiting = any(r.state == "waiting" for r in prev.activity._records.values())
                        has_running = any(r.state in {"requested", "start"} for r in prev.activity._records.values())
                        if has_waiting:
                            prev.activity._response_kind = "tool"
                            prev.activity.phase_label.start("等待你的授权")
                        elif has_running:
                            prev.activity._response_kind = "tool"
                            prev.activity.phase_label.start("正在执行工具…")
                        else:
                            prev.activity.begin_waiting()
        w._pending_prompt_queue.remove(message)
        w._remove_pending_row(message)
        w._sync_pending_messages()
        return True

    def edit_pending_message(self, message) -> None:
        w = self.window
        if w._document_imports.pending_paths():
            w._set_status("正在读取当前草稿的附件，请完成后再编辑消息。", timeout_ms=3600)
            return
        editing = getattr(w, "_editing_message", None) is not None
        edit_draft = getattr(w, "_edit_draft", "") if editing else ""
        edit_attachments = getattr(w, "_edit_attachments", None) if editing else None
        draft = w.input.toPlainText()
        replacement = (
            PendingMessage(draft, dict(w._attached_files), dict(w._attached_images), kind="held")
            if draft or w._attached_files or w._attached_images
            else None
        )
        queue_snapshot = list(w._pending_prompt_queue)
        insert_at = queue_snapshot.index(message) if message in queue_snapshot else None
        if not w._withdraw_pending_message(message):
            return
        displaced: list[PendingMessage] = []
        if editing:
            w._cancel_message_edit(restore=False)
            ef, ei = edit_attachments or ({}, {})
            if edit_draft or ef or ei:
                displaced.append(PendingMessage(edit_draft, dict(ef), dict(ei), kind="held"))
        if replacement is not None:
            displaced.append(replacement)
        if displaced:
            if insert_at is None:
                w._pending_prompt_queue.extend(displaced)
            else:
                pos = min(insert_at, len(w._pending_prompt_queue))
                for offset, held in enumerate(displaced):
                    w._pending_prompt_queue.insert(pos + offset, held)
        w.input.setPlainText(message.text)
        w._attached_files = dict(message.files)
        w._attached_images = dict(message.images)
        w._refresh_attachments()
        w._input_changed()
        w._sync_pending_messages()
        w.input.setFocus()
        w.input.moveCursor(w.input.textCursor().MoveOperation.End)
        w._edit_view_from_top()

    def drop_pending_guidance(self, kind=None) -> None:
        w = self.window
        kept = deque(
            message for message in w._pending_prompt_queue if kind is not None and message.kind != kind
        )
        for message in w._pending_prompt_queue:
            if message not in kept:
                w._remove_pending_row(message)
        w._pending_prompt_queue = kept
        w._sync_pending_messages()

    def pop_pending_guidance(self, kind, steering_id: str = "") -> bool:
        w = self.window
        for message in w._pending_prompt_queue:
            if message.kind == kind and (not steering_id or message.steering_id == steering_id):
                w._pending_prompt_queue.remove(message)
                w._remove_pending_row(message)
                w._sync_pending_messages()
                return True
        return False

    def take_pending_steering(self, steering_id: str = ""):
        """Dequeue a steering message once read, keeping its conversation row without withdraw."""
        w = self.window
        message = next(
            (
                item
                for item in w._pending_prompt_queue
                if item.kind == "pending" and (not steering_id or item.steering_id == steering_id)
            ),
            None,
        )
        if message is None:
            return None, None
        w._pending_prompt_queue.remove(message)
        row = getattr(message, "row", None)
        message.row = None
        if row is not None:
            row.clear_withdraw()
            row.pending_message = None
            row.refresh_edit_action(w.busy)
        return message, row

    def send_pending_message(self, message) -> None:
        w = self.window
        if w.busy or message not in w._pending_prompt_queue or message.kind == "pending":
            return
        if getattr(w, "_editing_message", None) is not None:
            w._cancel_message_edit(restore=True)
        draft = w.input.toPlainText()
        files, images = w._attached_files, w._attached_images
        w._attached_files, w._attached_images = dict(message.files), dict(message.images)
        original_index = w._pending_prompt_queue.index(message)
        w._pending_prompt_queue.remove(message)
        w._sync_pending_messages()
        started = False
        try:
            res = w._submit(message.text or "请查看我添加的图片或文件。", draft="")
            started = bool(res)
            if started:
                run = w.session_runs.current()
                if run is not None and run.gate is not None:
                    run.gate["staged_message"] = message
        finally:
            if not started:
                if message not in w._pending_prompt_queue:
                    w._pending_prompt_queue.insert(
                        min(original_index, len(w._pending_prompt_queue)),
                        message,
                    )
                w._sync_pending_messages()
            if w.input.toPlainText() != draft:
                w.input.setPlainText(draft)
            w._attached_files, w._attached_images = files, images
            w._refresh_attachments()

    def flush_queued_prompts(self) -> None:
        w = self.window
        if w.busy or w._last_error or w._stopped or getattr(w, '_turn_outcome', '') in {'needs_input', 'blocked'}:
            return
        message = next((item for item in w._pending_prompt_queue if item.kind == "queued"), None)
        if message is not None:
            self._flushing_queued = True
            try:
                w._send_pending_message(message)
            finally:
                self._flushing_queued = False

    def continue_pending_guidance(self) -> None:
        w = self.window
        pending = [message for message in w._pending_prompt_queue if message.kind == "pending"]
        if not pending:
            return
        saved = {message.steering_id: message for message in w.conversation.history if message.steering_id}
        resume = False
        for message in pending:
            persisted = saved.get(message.steering_id)
            if persisted is None:
                message.kind = "queued"
                w._remove_pending_row(message)
            elif persisted.turn_status == "steering_pending":
                resume = True
            else:
                w._pending_prompt_queue.remove(message)
                w._remove_pending_row(message)
        w._sync_pending_messages()
        if (resume and not w.busy and not w._last_error and not w._stopped
                and getattr(w, '_turn_outcome', '') not in {'needs_input', 'blocked'}):
            provisional = next(
                (seg for seg in w._steering_rows.values()
                 if seg in w.transcript.messages and seg.is_blank()),
                None,
            )
            if provisional is not None:
                head = provisional.turn_head or provisional
                w.transcript.current = provisional
                w._launch_turn(resuming_head=head)
                return
            prev = next(
                (m for m in reversed(w.transcript.messages)
                 if m.role == "assistant" and not getattr(m, "literal", False)),
                None,
            )
            head = (prev.turn_head or prev) if prev is not None else None
            if head is not None:
                w._start_message("assistant", supersede=False, continuation=True, turn_head=head)
                w._launch_turn(resuming_head=head)
            else:
                w._start_message("assistant")
                w._launch_turn()
