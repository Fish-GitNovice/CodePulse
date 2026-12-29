"""Turn submission, prompt gate, team runtime panel, and cancellation mixin for :class:`SilverDesktopApp`."""
from __future__ import annotations

import asyncio
import json
import re
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QListWidget, QVBoxLayout

from codepulse import history as prompt_history, sessions
from codepulse.command.dispatch import parse as parse_slash_command
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_events as events
from codepulse.desktop.chat.desktop_attachments import (
    extract_attached_file_paths,
    strip_attached_files_context,
)
from codepulse.desktop.chat.desktop_chat import ChatPlainTextEdit
from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import set_ui_height, text_font
from codepulse.desktop.theme.desktop_ui import enable_item_view_hover
from codepulse.glass import GlassDialog, button, label
from codepulse.hook import Event as HookEvent

TEAM_POLL_SECONDS = 0.5
TEAM_STOP_TIMEOUT = 15.0


class _GlassTurnsMixin:
    """Turn dispatch, prompt hooks gate, team orchestration view, and stop controls."""

    def _is_slash_command(self, prompt: str) -> bool:
        name, arguments, slash = parse_slash_command(prompt)
        if not slash:
            return False
        registry = getattr(self, "command_registry", None)
        if registry is not None:
            command = registry.lookup(name or ("help" if not arguments else ""))
            if command is not None:
                return True
        if "\n" in prompt or self._attached_files or self._attached_images or arguments:
            return False
        if prompt == "/":
            return True
        return bool(name) and bool(re.fullmatch(r"[A-Za-z0-9_?-]+", name))

    def send(self):
        prompt = self.input.toPlainText().strip()
        if self._document_imports.pending_paths():
            self._set_status("正在读取附件，请等待文档读取完成后发送…", timeout_ms=3200)
            return
        if self._input_locked:
            self._set_status("正在执行 Skill，请稍候…", timeout_ms=3200)
            return
        if self._is_slash_command(prompt):
            self.input.clear()
            if hasattr(self.input, "reset_history_navigation"):
                self.input.reset_history_navigation()
            self._input_changed()
            self._dispatch_command(prompt)
            return
        if self.busy:
            if prompt or self._attached_files or self._attached_images:
                self._dispatch_busy_prompt(prompt)
            return
        if not prompt and not self._attached_files and not self._attached_images:
            return
        draft = self.input.toPlainText()
        if not prompt:
            prompt = "请查看我添加的图片或文件。"
        self.input.clear()
        if hasattr(self.input, "reset_history_navigation"):
            self.input.reset_history_navigation()
        self._input_changed()
        if self._submit(prompt, draft=draft) is False:
            self.input.setPlainText(draft)
            self._input_changed()

    def _last_actionable_failure_row(self):
        transcript = getattr(self, "transcript", None)
        if transcript is None:
            return None
        last_fn = getattr(transcript, "_last_history_message", None)
        last = last_fn() if callable(last_fn) else (transcript.messages[-1] if transcript.messages else None)
        if last is None or not hasattr(last, "failure_card"):
            return None
        card = last.failure_card
        if card.isHidden() or not (card.retryable or card.provider_action):
            return None
        return last

    def _activate_failure_notice(self):
        row = self._last_actionable_failure_row()
        if row is None or self.retry_notice.isHidden() or self.busy or self._input_locked:
            return
        action = row.failure_card.provider_action
        if action == "switch_model" and len(self.provider_menu.items) > 1 and self.provider_menu.isEnabled():
            if self.provider_menu.popup is None:
                self.provider_menu.showPopup()
        elif action:
            self.open_settings("models")
        elif row.failure_card.retryable:
            self._retry_failed_reply(row)

    def _dismiss_retry_notice(self):
        row = self._last_actionable_failure_row()
        self._dismissed_retry_message = row
        notice = getattr(self, "retry_notice", None)
        if notice is not None and not notice.isHidden():
            notice.hide()
            self._layout_stage()

    def _sync_retry_notice(self, reset_dismissed: bool = False):
        notice = getattr(self, "retry_notice", None)
        if notice is None:
            return
        if reset_dismissed:
            self._dismissed_retry_message = None
        row = self._last_actionable_failure_row()
        blocked = (
            self.busy
            or self._input_locked
            or self._editing_message is not None
            or getattr(self, "_clarification_card", None) is not None
            or not getattr(self, "showing_chat", True)
        )
        should_show = row is not None and not blocked and row is not getattr(self, "_dismissed_retry_message", None)
        was_visible = not notice.isHidden()
        if should_show:
            card = row.failure_card
            notice.set_failure(
                summary=card.details.text(),
                has_progress=card.has_progress,
                retry_label=card.retry_label,
                enabled=True,
            )
            if not was_visible:
                notice.show()
                self._layout_stage()
            else:
                self._schedule_compose_relayout()
        else:
            if row is None:
                self._dismissed_retry_message = None
            notice.retry_button.setEnabled(False)
            if was_visible:
                notice.hide()
                self._layout_stage()

    def _retry_failed_reply(self, message=None):
        if message is None:
            message = self._last_actionable_failure_row()
        last_fn = getattr(self.transcript, "_last_history_message", None)
        is_last = (last_fn() is message) if callable(last_fn) else (bool(self.transcript.messages) and self.transcript.messages[-1] is message)
        if (self.busy or self._input_locked or self._editing_message is not None
                or message is None
                or not is_last
                or not hasattr(message, 'failure_card')
                or not getattr(message.failure_card, 'retryable', False)):
            return
        self._resume_failed_turn(message=message)

    def _require_configured_provider(self, draft: str = "") -> bool:
        if getattr(self, "providers", None):
            return True
        configured = getattr(getattr(self, "config", None), "providers", None)
        if configured:
            self._set_status("当前所有模型提供商均已停用，请在「设置 → 模型与服务」中启用至少一个提供商", timeout_ms=4500)
        else:
            self._set_status("尚未配置模型，请先在「设置 → 模型」中添加模型与 API Key", timeout_ms=4500)
        if draft and not self.input.toPlainText():
            self.input.setPlainText(draft)
            self._input_changed()
        open_fn = getattr(self, "open_settings", None)
        if callable(open_fn):
            open_fn("models")
        return False

    @staticmethod
    def _truncation_retry_note(error_code: str, error_text: str) -> str:
        from codepulse.agent.contracts import truncation_retry_guidance

        low_code = str(error_code or "").lower()
        low_text = str(error_text or "").lower()
        if (
            "responseincompleteerror" in low_code
            or "响应不完整" in error_text
            or "输出上限" in error_text
            or "输出达到单轮上限" in error_text
            or "思考过程耗尽" in error_text
            or "finish_reason" in low_text
            or "max_tokens" in low_text
            or "：length" in low_text
            or ": length" in low_text
        ):
            if "思考过程耗尽" in error_text or "思考耗尽单轮输出上限" in error_text or "thinking_exhausted" in low_text:
                return truncation_retry_guidance("thinking_exhausted")
            if "工具调用参数" in error_text or "工具输出超出单轮上限" in error_text:
                return truncation_retry_guidance("tool_args_truncated")
            return truncation_retry_guidance("text_truncated")
        return ""

    def _resume_failed_turn(self, *, message=None):
        if not self._require_configured_provider():
            return
        self._dismissed_retry_message = None
        notice = getattr(self, "retry_notice", None)
        if notice is not None:
            notice.retry_button.setEnabled(False)
            if not notice.isHidden():
                notice.hide()
                self._layout_stage()
        transcript = getattr(self, "transcript", None)
        tail_row = message
        if tail_row is None and transcript is not None:
            last_fn = getattr(transcript, "_last_history_message", None)
            if callable(last_fn):
                tail_row = last_fn()
            elif getattr(transcript, "messages", None):
                tail_row = transcript.messages[-1]

        history = self.conversation.history
        last = history[-1] if history else None
        raw_error_code = ""
        raw_error_text = str(getattr(last, "turn_error", "") or "")
        if tail_row is not None and hasattr(tail_row, "failure_card"):
            diag_text = getattr(tail_row.failure_card, "diagnostics", "")
            if diag_text:
                raw_error_code = diag_text.splitlines()[0]
                if not raw_error_text:
                    raw_error_text = diag_text
        self._retry_continuation_note = self._truncation_retry_note(raw_error_code, raw_error_text)

        from codepulse.agent.contracts import CANCELLED_NOTICE, ERROR_NOTICE
        partial_text = ""
        if (
            last is not None
            and last.role == 'assistant'
            and (last.turn_status == 'failed' or last.turn_error)
            and isinstance(getattr(last, 'content', None), str)
        ):
            candidate = last.content.strip()
            if candidate and candidate not in {ERROR_NOTICE, CANCELLED_NOTICE}:
                partial_text = candidate

        remaining = history
        if last is not None and last.role == 'assistant' and (last.turn_status == 'failed' or last.turn_error):
            remaining = history[:-1]
            self.conversation.replace_messages(remaining)
            view = getattr(self, "conversation_view", None)
            if view is not None:
                from codepulse.desktop.chat.desktop_conversations import history_version
                view._view_history_version = history_version(self.conversation)

        has_prior_tools = (
            bool(remaining)
            and remaining[-1].role == 'user'
            and bool(remaining[-1].tool_results)
        )
        tail_has_body = (
            tail_row is not None
            and getattr(tail_row, "role", None) == "assistant"
            and callable(getattr(tail_row, "_has_answer_body", None))
            and tail_row._has_answer_body()
        )
        if not has_prior_tools and partial_text and tail_has_body:
            tail_excerpt = partial_text[-2000:]
            prefix = (
                "上一轮回复已向用户输出了以下内容但中途中断；"
                "不要重复已输出的部分，请直接从中断处接着往下写，保持格式与上下文衔接：\n"
                f"---\n{tail_excerpt}\n---"
            )
            self._retry_continuation_note = (
                f"{prefix}\n\n{self._retry_continuation_note}"
                if self._retry_continuation_note else prefix
            )
        resuming_head = None
        if tail_row is not None and getattr(tail_row, "role", None) == "assistant":
            head = tail_row.turn_head or tail_row
            tail_has_completed = (
                getattr(tail_row, "activity", None) is not None
                and bool(tail_row.activity._history_tool_names())
            )
            chain = [head, *getattr(head, "turn_segments", ())]
            chain_has_completed = any(
                getattr(seg, "activity", None) is not None
                and bool(seg.activity._history_tool_names())
                for seg in chain
            )
            if (has_prior_tools and tail_has_completed) or (not has_prior_tools and partial_text and tail_has_body):
                if hasattr(tail_row, "clear_failure"):
                    tail_row.clear_failure()
                tail_act = getattr(tail_row, "activity", None)
                if tail_act is not None:
                    if tail_act.phase_label.text() in {"请求失败", "已停止"}:
                        tail_act.phase_label.show_status("")
                    if tail_row is not head:
                        tail_act._outcome = "已完成"
                        tail_act._retry_resolved = True
                resuming_head = head
            elif has_prior_tools and tail_row.turn_head is not None and chain_has_completed:
                if (
                    transcript is not None
                    and tail_row in getattr(transcript, "messages", ())
                    and hasattr(transcript, "remove_message")
                ):
                    transcript.remove_message(tail_row)
                resuming_head = head
            elif (
                transcript is not None
                and tail_row in getattr(transcript, "messages", ())
                and hasattr(transcript, "remove_message")
            ):
                transcript.remove_message(tail_row)
        self._set_chat_mode(True)
        view = getattr(self, "conversation_view", None)
        if view is not None and hasattr(view, "note_user_activity"):
            view.note_user_activity()
        if resuming_head is not None:
            original_prompt = next(
                (m.content for m in reversed(remaining) if m.role == 'user' and m.content),
                '',
            )
            if (
                original_prompt
                and getattr(resuming_head, 'activity', None) is not None
                and not resuming_head.activity._history_prompt
            ):
                resuming_head.activity._history_prompt = original_prompt
            cont = self._start_message('assistant', supersede=False, continuation=True, turn_head=resuming_head)
            if has_prior_tools and chain_has_completed:
                cont._resumed_after_failure = True
            self._launch_turn(resuming_head=resuming_head)
        else:
            self._start_message('assistant')
            self._launch_turn()

    def _submit(self, prompt: str, draft: str = "", *, include_attachments=True, extra_context: str = ""):
        if self.busy or not prompt:
            return False
        if not self._require_configured_provider(draft):
            return False
        monitor = self._model_config_watch
        if monitor is not None:
            monitor.check_now()
        events = self._prompt_gate_events()
        writer = self.session_controller.writer
        if events or (writer is not None and writer.local_write_busy()):
            from codepulse.desktop.chat.desktop_clarification import close_question
            close_question(self)
            return self._hold_prompt_for_gate(
                prompt, events, draft if events else (draft or prompt),
                include_attachments=include_attachments, extra_context=extra_context,
            )
        return self._begin_turn(prompt, include_attachments=include_attachments, extra_context=extra_context)

    def _prompt_gate_events(self) -> tuple[HookEvent, ...]:
        events: list[HookEvent] = []
        if not self._session_hooks_started and self._has_hook_rules(HookEvent.SESSION_START):
            events.append(HookEvent.SESSION_START)
        if self._has_hook_rules(HookEvent.USER_PROMPT_SUBMIT):
            events.append(HookEvent.USER_PROMPT_SUBMIT)
        return tuple(events)

    def _hold_prompt_for_gate(self, prompt: str, events: tuple[HookEvent, ...], draft: str, *,
                              include_attachments=True, extra_context: str = "") -> bool:
        held_files = dict(self._attached_files) if include_attachments else {}
        held_images = dict(self._attached_images) if include_attachments else {}
        self._pending_prompt = (prompt, draft, include_attachments, extra_context, held_files, held_images)
        self.busy = True
        self._turn_started = time.monotonic()
        self._turn_finished = None
        self.send_button.setEnabled(False)
        overview = getattr(self, "overview_store", None)
        if overview is not None:
            overview.on_turn_state_sync()
        if HookEvent.USER_PROMPT_SUBMIT in events:
            self._set_status("正在检查提示词策略…", timeout_ms=10000)
        elif not events:
            self._set_status("正在等待会话写入完成…", timeout_ms=10000)
        if HookEvent.SESSION_START in events:
            self._session_hooks_started = True
        queue_mgr = getattr(self, "_pending_queue", None)
        if not getattr(queue_mgr, "_flushing_queued", False):
            view = getattr(self, "conversation_view", None)
            if view is not None and hasattr(view, "note_user_activity"):
                view.note_user_activity()
        self.session_runs.start_gate(prompt, events, draft)
        if self._pending_prompt is None:
            # Rejected synchronously. The caller still owns the draft / queue entry.
            if HookEvent.SESSION_START in events:
                self._session_hooks_started = False
            if overview is not None:
                overview.on_turn_state_sync()
            return False
        if include_attachments and (self._attached_files or self._attached_images):
            self._attached_files.clear()
            self._attached_images.clear()
            self._refresh_attachments()
        return True

    async def _run_prompt_gate(self, prompt: str, events: tuple[HookEvent, ...]):
        runtime_setup = getattr(self, "_runtime_setup", None)
        if runtime_setup is not None and hasattr(runtime_setup, "bind_hook_subagent_runner"):
            runtime_setup.bind_hook_subagent_runner(getattr(self, "hook_engine", None))
        for event in events:
            extra = {"prompt": prompt} if event is HookEvent.USER_PROMPT_SUBMIT else {}
            result = await self._dispatch_hook(event, **extra)
            if event is HookEvent.USER_PROMPT_SUBMIT and result.blocked:
                return result
        return None

    def _restore_gate_draft(self, draft: str, held_files: dict, held_images: dict) -> None:
        if not (self.input.toPlainText() or self._attached_files or self._attached_images):
            if draft:
                self.input.setPlainText(draft)
                self._input_changed()
            if held_files or held_images:
                self._attached_files.update(held_files)
                self._attached_images.update(held_images)
                self._refresh_attachments()
            return
        if draft or held_files or held_images:
            self._pending_prompt_queue.appendleft(
                PendingMessage(draft, dict(held_files), dict(held_images), kind="held")
            )
            self._sync_pending_messages()

    def _finish_prompt_gate(self, blocked) -> None:
        pending = self._pending_prompt
        run = self.session_runs.current()
        staged = run.gate.get('staged_message') if run is not None and run.gate else None
        if (blocked is None and run is not None and run.gate and run.gate.get("archive_wait")
                and run.runner._cancel_requested.is_set()):
            blocked = events.ArchiveWaitStopped(cancelled=True)
        self.session_runs.finished()
        self._pending_prompt = None
        self.busy = False
        if hasattr(self, "_clear_transient_toast"):
            self._clear_transient_toast("正在检查提示词策略…")
            self._clear_transient_toast("正在等待会话写入完成…")
        if hasattr(self, "_sync_sleep_guard"):
            self._sync_sleep_guard()
        if hasattr(self, "transcript"):
            self.transcript.set_busy(False)
        self._input_changed()
        if pending is None or blocked is not None:
            overview = getattr(self, "overview_store", None)
            if overview is not None:
                overview.on_turn_state_sync()
        if pending is None:
            return
        prompt, draft, include_attachments, *rest = pending
        extra_context = rest[0] if rest else ""
        held_files = rest[1] if len(rest) > 1 else {}
        held_images = rest[2] if len(rest) > 2 else {}
        if isinstance(blocked, events.ArchiveWaitStopped) and blocked.cancelled:
            if staged is None:
                self._restore_gate_draft(draft, held_files, held_images)
            else:
                staged.kind = 'held'
                self._pending_prompt_queue.appendleft(staged)
                self._sync_pending_messages()
            self._set_status(blocked.blocked_result(), timeout_ms=4000)
            return
        if staged is not None:
            if blocked is not None:
                staged.kind = 'held'
                self._pending_prompt_queue.appendleft(staged)
                self._sync_pending_messages()
                self._notice(blocked.blocked_result(), error=True)
                from codepulse.desktop.chat.desktop_clarification import pending_question, show_question
                if (pending_question(self.conversation) is not None
                        and getattr(self, "_clarification_card", None) is None
                        and getattr(self, "_clarification_reopen", None) is None):
                    show_question(self)
                return
            files, images = self._attached_files, self._attached_images
            self._attached_files, self._attached_images = dict(staged.files), dict(staged.images)
            started = False
            try:
                started = self._begin_turn(
                    prompt, include_attachments=include_attachments, extra_context=extra_context,
                )
            finally:
                self._attached_files, self._attached_images = files, images
                self._refresh_attachments()
            if started is False:
                staged.kind = 'held'
                self._pending_prompt_queue.appendleft(staged)
                self._sync_pending_messages()
            return
        if blocked is not None:
            self._set_status("")
            self._restore_gate_draft(draft, held_files, held_images)
            self._notice(blocked.blocked_result(), error=True)
            from codepulse.desktop.chat.desktop_clarification import pending_question, show_question
            if (pending_question(self.conversation) is not None
                    and getattr(self, "_clarification_card", None) is None
                    and getattr(self, "_clarification_reopen", None) is None):
                show_question(self)
            return
        started = self._begin_turn(
            prompt, include_attachments=include_attachments, extra_context=extra_context,
            attachment_snapshot=(held_files, held_images),
        )
        if started is False:
            self._restore_gate_draft(draft, held_files, held_images)

    def _begin_turn(self, prompt: str, *, include_attachments=True, extra_context: str = "",
                    attachment_snapshot=None):
        # Only an immediate send owns the live composer. A waiting turn owns
        # its snapshot even when both dictionaries were empty at send time.
        files, images = (self._attached_files, self._attached_images) if attachment_snapshot is None else attachment_snapshot
        if not self._require_configured_provider():
            return False
        if include_attachments and images:
            resolved_images = self._resolve_images_dict(images)
            if resolved_images is None:
                return False
            submitted_images = list(resolved_images.values())
        else:
            submitted_images = []
        from codepulse.desktop.chat.desktop_clarification import close_question
        close_question(self)
        prompt_history.record_input(self, self.project, prompt)
        file_context = json.dumps(
            [{"path": path, "content": content} for path, content in files.items()],
            ensure_ascii=False,
        ) if include_attachments and files else ""
        context_parts = []
        if self.goal_text:
            context_parts.append("用户设定的长期任务目标：\n" + self.goal_text)
        if file_context:
            context_parts.append("用户添加的文件：\n" + file_context)
        if extra_context:
            context_parts.append(extra_context)
        self._turn_attachment_context = "\n\n".join(context_parts)
        editing_fork = self._editing_message is not None
        if editing_fork:
            index = self._editing_message.history_index
            original_context = strip_attached_files_context(self.conversation.history[index].attachment_context)
            if original_context:
                extra = self._turn_attachment_context
                self._turn_attachment_context = original_context + (
                    "\n\n" + extra if extra and extra not in original_context else ""
                )
            self.conversation = Conversation.from_messages(self.conversation.history[:index])
            self._reset_session_resources()
            self.session_id = None
            self._drop_pending_guidance()
            self._pending_team_messages.clear()
            self._overview_tool_calls = []
            self._overview_plan = None
            self._overview_last_elapsed_sec = 0.0
            from codepulse.session_telemetry import SessionTelemetry
            self._session_telemetry = SessionTelemetry()
            self._refresh_speed_meter()
            overview = getattr(self, "overview_store", None)
            if overview is not None:
                overview.on_session_changed(refresh_diff=False)
            self._cancel_message_edit(restore=False)
            self._render_conversation()
        if self.session_id is None:
            self.session_id = self.context_runtime.session_id
        has_override = bool(self.session_id and sessions.has_title_override(self.project, self.session_id))
        if not any(message.role == "user" for message in self.conversation.history) and not has_override:
            self._set_chat_title(prompt)
        if not self.showing_chat and not self.conversation.history and self.transcript.messages:
            # 欢迎页状态下隐藏 transcript 里遗留的命令输出（如 /clear）不应在首条对话时冒出。
            self.transcript.clear()
        answering_input = (
            not editing_fork
            and (
                self._turn_outcome == 'needs_input'
                or (bool(self.conversation.history)
                    and self.conversation.history[-1].role == 'assistant'
                    and self.conversation.history[-1].turn_status == 'needs_input')
            )
        )
        previous_assistant = (
            next((m for m in reversed(self.transcript.messages)
                  if m.role == 'assistant' and not getattr(m, 'literal', False)), None)
            if answering_input else None
        )
        resuming_head = ((previous_assistant.turn_head or previous_assistant)
                         if previous_assistant is not None else None)
        self.session_controller.submit_user(prompt, images=submitted_images,
                                            attachment_context=self._turn_attachment_context, defer_checkpoint=True)
        queue_mgr = getattr(self, "_pending_queue", None)
        if not getattr(queue_mgr, "_flushing_queued", False):
            view = getattr(self, "conversation_view", None)
            if view is not None and hasattr(view, "note_user_activity"):
                view.note_user_activity()
        self._set_chat_mode(True)
        sent = self.conversation.history[-1]
        transcript = self.transcript
        updates = transcript.updatesEnabled()
        if updates:
            transcript.setUpdatesEnabled(False)
        try:
            row = self._start_message("user", prompt, created_at=sent.created_at,
                                      history_index=len(self.conversation.history) - 1,
                                      suppress_footer=answering_input,
                                      clarification_reply=answering_input)
            row.set_images(sent.images)
            row.set_files(extract_attached_file_paths(sent.attachment_context))
            if answering_input:
                from codepulse.desktop.chat.desktop_clarification import extract_clarification_questions
                quote = extract_clarification_questions(sent.attachment_context)
                if quote:
                    row.set_clarification_quote(quote)
            if include_attachments and attachment_snapshot is None:
                self._attached_files.clear()
                self._attached_images.clear()
                self._refresh_attachments()
            if resuming_head is not None:
                self._start_message("assistant", supersede=False, continuation=True, turn_head=resuming_head)
                self._launch_turn(resuming_head=resuming_head)
            else:
                self._start_message("assistant")
                self._launch_turn()
        finally:
            if updates:
                transcript.setUpdatesEnabled(True)
        return True

    def _launch_turn(self, *, resuming_head=None):
        if not self._require_configured_provider():
            return False
        self.session_controller.prepare_turn()
        self._turn_provider_config = self._effective_provider_config(self.providers[self.provider_index])
        self.busy = True
        if hasattr(self, "_sync_sleep_guard"):
            self._sync_sleep_guard()
        self._keep_animating()
        self.transcript.set_busy(True)
        self._cancel_requested.clear()
        prior_elapsed = (resuming_head.activity.elapsed
                         if resuming_head is not None and resuming_head.activity is not None else 0)
        self._turn_started = time.monotonic() - prior_elapsed
        self._turn_finished = None
        self._steering_segments.clear()
        self._steering_rows.clear()
        self._steering_cut.clear()
        self._stage("正在连接模型")
        self._turn_outcome = ''
        self._last_error = ""
        self._stopped = False
        if resuming_head is not None and resuming_head.activity is not None:
            resuming_head.activity.resume_from_input(self._turn_started)
        prompt = next((m.content for m in reversed(self.conversation.history)
                       if m.role == "user" and m.content), "")
        head_has_prompt = bool(
            resuming_head is not None
            and resuming_head.activity is not None
            and resuming_head.activity._history_prompt
        )
        self.transcript.start_activity(
            self._turn_started,
            continuation=resuming_head is not None,
            prompt=None if head_has_prompt else prompt,
        )
        current_row = self.transcript.current
        if (
            resuming_head is not None
            and current_row is not None
            and getattr(current_row, '_resumed_after_failure', False)
            and current_row.activity is not None
            and current_row.activity.timeline is not None
        ):
            current_row.activity.timeline.add_resume_marker('已从中断处继续')
            if hasattr(self.transcript, '_sync_row_gaps'):
                self.transcript._sync_row_gaps()
        self._input_changed()
        self._refresh_speed_meter()
        self._set_status("")
        overview = getattr(self, "overview_store", None)
        if overview is not None:
            overview.on_turn_started()
        self.session_runs.start()

    def _queue_team_message(self, text):
        if not text:
            return
        self._pending_team_messages.append(text)
        self._flush_team_messages()

    def _flush_team_messages(self):
        if (self.busy or self._stopped or getattr(self, "_deferred_message_action", None) is not None
                or self._turn_outcome in {'needs_input', 'blocked', 'partial'} or not self._pending_team_messages):
            return
        text = "\n".join(self._pending_team_messages)
        self._pending_team_messages.clear()
        self._resume_turn_for_team(text)

    def _resume_turn_for_team(self, text):
        if self.busy:
            self._pending_team_messages.append(text)
            return
        if not self._require_configured_provider():
            return
        self.session_id = self.session_id or self.context_runtime.session_id
        self._set_chat_mode(True)
        self.conversation.add_team_notification(text)
        self._start_message("assistant")
        self._launch_turn()
        self._stage_status("正在整理协作结果")
        activity = self.transcript.activity()
        activity.add_notice("已收到协作成员的结果，正在整理回复。")

    def _show_teams(self):
        existing = getattr(self, "teams_dialog", None)
        if existing is not None:
            existing.raise_()
            existing.activateWindow()
            return
        manager = getattr(self, "team_manager", None)
        if manager is None:
            self._command_output("当前没有团队运行时。", True)
            return
        dismiss = getattr(self, "_dismiss_top_level_overlays", None)
        if callable(dismiss):
            dismiss(exclude="teams", close_settings=True)
        try:
            dialog = GlassDialog(self)
        except RuntimeError:
            return
        self.teams_dialog = dialog
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.finished.connect(lambda _code=0: setattr(self, "teams_dialog", None))
        dialog.setWindowTitle("CodePulse · 团队")
        dialog.set_responsive_size(680, 470, scale_ui_px=False, min_floor_w=340, min_floor_h=280)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(label("Agent Teams", font_size=16))
        layout.addWidget(label("队员由模型通过 TeamCreate / SpawnTeammate 建立；这里只做查看与停止。", "muted"))
        listing = QListWidget(dialog)
        enable_item_view_hover(listing)
        detail = ChatPlainTextEdit(dialog)
        detail.setReadOnly(True)
        detail.setFont(text_font(14, mono=True))
        theme.style_widget(
            detail,
            f"font-family:{typography.font_css(mono=True)};"
            f" font-weight:{typography.font_weight(mono=True)}; font-size:14px;")
        set_ui_height(detail, 170)
        layout.addWidget(listing, 1)
        layout.addWidget(detail)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button("优雅退出", lambda: self._stop_team_member(listing, pairs, False)))
        actions.addWidget(button("终止", lambda: self._stop_team_member(listing, pairs, True)))
        actions.addWidget(button("关闭", dialog.accept, "newChat"))
        layout.addLayout(actions)

        pairs: list = []

        def show_detail():
            index = listing.currentRow()
            if not pairs or index < 0 or index >= len(pairs):
                detail.setPlainText("")
                return
            _team, member = pairs[index]
            detail.setPlainText(
                f"角色：{member.agent_type or 'general-purpose'}\n"
                f"状态：{member.status}（{'运行中' if member.active else '空闲'}）\n"
                f"后端：{member.backend_type}\n"
                f"工作目录：{member.worktree_path or '共享项目目录'}\n"
                f"分支：{member.branch or '-'}\n"
                f"会话：{member.session_id or '-'}\n"
                f"任务：{member.task_id or '-'}\n\n"
                f"{(member.last_message or '（暂无消息）')[:1000]}"
            )

        def refresh():
            current = listing.currentRow()
            pairs.clear()
            for team in manager.list():
                for member in team.members.values():
                    if member.name != "lead":
                        pairs.append((team, member))
            listing.blockSignals(True)
            listing.clear()
            for team, member in pairs:
                activity = f" · {member.last_activity}" if member.last_activity else ""
                listing.addItem(
                    f"{team.name} / {member.name} · {member.status} · {member.tool_count} 次工具 · {member.tokens} tokens{activity}"
                )
            listing.blockSignals(False)
            if pairs:
                listing.setCurrentRow(min(max(current, 0), len(pairs) - 1))
            else:
                listing.addItem("当前没有队员；让 Agent 创建团队并派发任务。")
                listing.setCurrentRow(0)
            show_detail()

        listing.currentRowChanged.connect(lambda _row: show_detail())
        timer = QTimer(dialog)
        timer.timeout.connect(refresh)
        dialog.finished.connect(timer.stop)
        dialog.destroyed.connect(timer.stop)
        timer.start(int(TEAM_POLL_SECONDS * 1000))
        refresh()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _stop_team_member(self, listing, pairs, force):
        from codepulse.desktop import desktop_glass

        index = listing.currentRow()
        if not pairs or index < 0 or index >= len(pairs):
            return
        team, member = pairs[index]
        manager = self.team_manager
        runtime = getattr(self, "team_runtime", None)

        async def stop():
            if force and runtime is not None:
                await runtime.stop_member(team, member)
            else:
                await manager.send(team.name, "lead", member.name, "请结束当前工作并退出", type="shutdown_request")

        sink = self.messages.bind()

        def worker():
            try:
                future = asyncio.run_coroutine_threadsafe(stop(), self.worker_loop())
                future.result(timeout=TEAM_STOP_TIMEOUT)
            except Exception as exc:
                sink.put(events.CommandOutput(f"停止队员失败：{type(exc).__name__}: {exc}", True))

        desktop_glass.threading.Thread(target=worker, name="team-stop", daemon=True).start()

    def _signal_drain_wake(self):
        with self._drain_wake_lock:
            if self._drain_wake_pending:
                return
            self._drain_wake_pending = True
        wake = getattr(self, "_queue_wake", None)
        if wake is not None:
            wake.wake.emit()

    def _schedule_drain(self):
        with self._drain_wake_lock:
            self._drain_wake_pending = False
        if self._closing:
            return
        timer = getattr(self, "_drain_timer", None)
        if timer is not None and not timer.isActive():
            timer.start(0)

    def _show_permission(self, request, future, loop):
        from codepulse.desktop.chat.desktop_approval import ApprovalQueue
        if self._approvals is None:
            self._approvals = ApprovalQueue(self)
        self._approvals.add(request, future, loop)

    def stop(self):
        self._cancel_requested.set()
        self._stopped = True
        self._stage_status("正在停止")
        run = self.session_runs.current()
        if run is not None:
            run.runner.cancel()
        else:
            loop = self.loop
            task = self.task
            if loop is not None and task is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:
                    pass
        approvals = self._approvals
        if approvals is not None:
            approvals.cancel_all()
        from codepulse.desktop.chat.desktop_runs import cancel_session_subagents
        cancel_session_subagents(self, getattr(self, "project", None), getattr(self, "session_id", ""))

    def _end_session_hooks_for_switch(self) -> None:
        if self.session_runs.current() is not None or not self._session_hooks_started:
            return
        self._spawn_hook_chain((HookEvent.SESSION_END, self._hook_payload(HookEvent.SESSION_END)))

    def new_chat(self, *, silent=False):
        if not self.busy:
            self._show_chat()
        return self.conversation_view.new_chat(silent=silent)
