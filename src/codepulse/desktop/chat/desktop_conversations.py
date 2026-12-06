"""Qt conversation adapter: renders events and history.

Session business state belongs to SessionController; this adapter only reads
and updates its explicit window view. The window keeps small callback forwarders
so existing shortcuts and integrations retain their entry points.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
import json
import logging
import queue
import re
import threading
import time
import weakref
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QSignalBlocker, Signal, Slot
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QHBoxLayout, QListWidgetItem, QVBoxLayout
from shiboken6 import isValid

from codepulse.desktop import desktop_events as events
from codepulse.desktop.theme import desktop_theme as theme
from codepulse import sessions
from codepulse.agent_events import ToolEvent, ToolPhase
from codepulse.conversation import Conversation
from codepulse.desktop.chat.desktop_chat import ChatLineEdit, _StagedTranscriptPage
from codepulse.desktop.chat.desktop_session_cache import (
    SessionPage, SessionPageCache, SessionState, archive_version, history_version, page_cost, session_key,
)
from codepulse.desktop.chat.desktop_session_loader import LatestSessionLoader
from codepulse.desktop.shell.desktop_navigation import PINNED_ROLE, RUNNING_ROLE, TIP_ROLE, is_empty_task
from codepulse.desktop.theme.desktop_scaling import controller as scaling_controller
from codepulse.desktop.theme.desktop_typography import control_font
from codepulse.history_window import (
    ASSISTANT_PREVIEW_CHARS,
    HISTORY_PAGE_CHARS,
    HISTORY_PAGE_RECORDS,
    INITIAL_HISTORY_RECORDS,
    fence_safe_cut,
    history_window_start,
)
from codepulse.hook import Event as HookEvent
from codepulse.sessions import delete_session, export_session, get_session_file_path, list_sessions, load_session, rename_session
from codepulse.tool import Result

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
#
# The token total is the third cost of a cold open: `estimate_tokens()` walks
# every record and measures CJK text with a regex, which is ~20 ms/MiB for mixed
# prose and ~100 ms/MiB for dense Chinese tool output. It is cached after the
# first scan and warmed in the loader thread, so the limit below only has to
# cover a synchronous first scan; 1 MiB keeps that under ~30 ms.
SYNC_LOAD_BYTES = 1 * 1024 * 1024
SYNC_RENDER_BUDGET = HISTORY_PAGE_CHARS
# Start from a small tail and let _iter_prepare_history fill the viewport.
# Building 48 offscreen records before publishing can still delay a cold click
# for seconds even though archive loading itself already runs in a worker.
INITIAL_VIEWPORT_RECORDS = 12


def is_user_turn_record(message) -> bool:
    """True when *message* starts a visible user turn row in the transcript."""
    return (message.turn_status != 'steering_pending'
            and message.role == 'user'
            and (bool(message.content) or bool(message.images))
            and not message.tool_results)


def is_clarification_reply_record(history, index: int) -> bool:
    """True when the user message at *index* answers a model clarification prompt."""
    message = history[index]
    if not is_user_turn_record(message) or getattr(message, 'steering_id', ''):
        return False
    for pos in range(index - 1, -1, -1):
        prior = history[pos]
        if prior.role == 'user' and not prior.tool_results:
            return False
        if prior.role == 'assistant':
            return prior.turn_status == 'needs_input'
    return False


def is_turn_continuation_user(history, index: int) -> bool:
    """True when the user message at *index* continues the same assistant turn."""
    message = history[index]
    if not is_user_turn_record(message):
        return False
    return bool(getattr(message, 'steering_id', '')) or is_clarification_reply_record(history, index)


def count_user_turns(history, end: int) -> int:
    """Count visible top-level user turns in ``history[:end]``, excluding clarification replies."""
    limit = max(0, min(end, len(history)))
    return sum(
        1 for index in range(limit)
        if is_user_turn_record(history[index]) and not is_clarification_reply_record(history, index)
    )


def _archived_usage(window, conversation=None) -> tuple[int, int, int, int]:
    """本会话档案里记着的累计用量，恢复窗口计数时用。

    服务端上报的输入/缓存 token 本地算不出来，只存在窗口字段里。以前每次
    重开旧会话都把它清零，上下文卡片底部那一整块「缓存复用 / 非缓存输入」
    就跟着消失（上面的百分比是本地估算的，照样有值），看起来像卡片缺了一截。

    ``conversation`` 要显式传：切会话时窗口还没换上新的会话对象，按
    ``window.conversation`` 取会拿到上一个会话的读数。
    """
    target = conversation if conversation is not None else getattr(window, "conversation", None)
    usage = getattr(target, "usage", None)
    if isinstance(usage, tuple) and len(usage) == 4 and all(
            isinstance(item, int) and not isinstance(item, bool) and item >= 0 for item in usage):
        return usage
    return (0, 0, 0, 0)


def _archived_last_input(window, conversation=None) -> int | None:
    """本会话最近一次请求的单步非缓存输入 token；老档案未记录则返回 None。"""
    target = conversation if conversation is not None else getattr(window, "conversation", None)
    value = getattr(target, "last_input_tokens", None)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


@contextmanager
def _suspend_ui_filters(host_window):
    """Temporarily detach global hover/window filters during bulk widget swaps."""
    from codepulse.desktop.theme import desktop_tooltip as tooltip_mod

    tooltip_mod.suspend_tooltip_filter()
    has_app_filter = host_window is not None and callable(getattr(host_window, "suspend_app_filter", None))
    if has_app_filter:
        host_window.suspend_app_filter()
    try:
        yield
    finally:
        if has_app_filter:
            host_window.resume_app_filter()
        tooltip_mod.resume_tooltip_filter()


@contextmanager
def _sliced_restore_guards(host_window):
    """Suspend global event filters during one synchronous sliced-restore burst."""
    scaling = scaling_controller()
    if scaling is not None:
        scaling.hold()
    try:
        with _suspend_ui_filters(host_window):
            yield
    finally:
        if scaling is not None:
            scaling.release(None)


class _SessionLoadBridge(QObject):
    """Carry one background archive read back onto the GUI thread.

    The real host is a QWidget, but embedders and tests hand the view a plain
    stand-in object. The bridge therefore owns nothing that requires the host
    to be a QObject: it only parents itself to the host when that is possible,
    so constructing the view never depends on the host's type.
    """

    completed = Signal(object)
    meta_warmed = Signal(object)

    def __init__(self, owner, parent=None):
        super().__init__(parent if isinstance(parent, QObject) else None)
        self._owner = owner
        self.completed.connect(self._deliver, Qt.ConnectionType.QueuedConnection)
        self.meta_warmed.connect(self._deliver_meta_warmed, Qt.ConnectionType.QueuedConnection)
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

    @Slot(object)
    def _deliver_meta_warmed(self, warmed):
        self._owner._on_meta_warmed(warmed)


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
        self.session_states = OrderedDict()
        self._max_session_states = 48
        self._loader = LatestSessionLoader()
        self._navigation_timer = QTimer(self._session_load_bridge)
        self._navigation_timer.setSingleShot(True)
        self._navigation_timer.setInterval(16)
        self._navigation_timer.timeout.connect(self._open_queued_selection)
        self._pending_selection = None
        self._staged_restore = None
        self._closed = False
        self._render_timer = QTimer(self._session_load_bridge)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._advance_staged_restore)
        self._earlier_restore = None
        self._earlier_timer = QTimer(self._session_load_bridge)
        self._earlier_timer.setSingleShot(True)
        self._earlier_timer.timeout.connect(self._advance_earlier_restore)
        self._tail_restore = None
        self._tail_timer = QTimer(self._session_load_bridge)
        self._tail_timer.setSingleShot(True)
        self._tail_timer.timeout.connect(self._advance_tail_restore)
        self._meta_warm_lock = threading.Lock()
        self._meta_warm_pending: list[tuple[Path, Path, str, tuple, tuple]] = []
        self._meta_warm_active = False
        self._meta_warm_seen: set[tuple[Path, str, tuple]] = set()
        self._meta_warm_idle = threading.Event()
        self._meta_warm_idle.set()
        self._pending_meta_refresh = False
        self._deferred_cache_lock = threading.Lock()
        self._deferred_cache_queue: list = []
        self._deferred_cache_active = False
        self._deferred_cache_timer = QTimer(self._session_load_bridge)
        self._deferred_cache_timer.setSingleShot(True)
        self._deferred_cache_timer.timeout.connect(self._flush_deferred_cache_async)
        self._request_extras: dict[int, tuple[dict[str, tuple[str, str]], list]] = {}

    def close(self):
        self._closed = True
        self._session_load_generation += 1
        self._navigation_timer.stop()
        self._deferred_cache_timer.stop()
        self._pending_selection = None
        self._request_extras.clear()
        self._loader.close()
        self._meta_warm_idle.set()
        with self._meta_warm_lock:
            self._meta_warm_pending.clear()
            self._meta_warm_seen.clear()
        with self._deferred_cache_lock:
            self._deferred_cache_queue.clear()
        self._cancel_staged_restore()
        self._cancel_earlier_restore()
        self._cancel_tail_restore()
        self.session_cache.clear()
        self.session_states.clear()

    @staticmethod
    def _context_signature(conversation):
        return (*history_version(conversation), conversation._anchor_input_tokens, conversation._anchor_units)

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
        activity_disclosures = []
        for index, row in enumerate(w.transcript.messages):
            activity = row.activity
            if activity is not None and activity._finished:
                thoughts = tuple(i for i, thought in enumerate(activity._thought_rows.values()) if thought.toggle.isChecked())
                activity_disclosures.append((index, activity._history_expanded, thoughts))
            tools = tuple(key for key, record in activity._records.items() if record.toggle.isChecked()) if activity else ()
            process = activity is not None and not activity.process_content.isHidden()
            full = row.body_expand_button is not None and row.body_expand_button.isHidden()
            if tools or process or full:
                expanded.append((index, process, tools, full))
        ring = getattr(w, "context_ring", None)
        signature = self._context_signature(conversation)
        history = controller._file_history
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
                "_turn_stage", "_last_error", "_stopped", "_input_locked",
                "_session_hooks_started", "_session_ended", "_turn_attachment_context",
                "_overview_tool_calls", "_overview_plan", "_overview_last_elapsed_sec") if hasattr(w, name)},
            {name: getattr(w, name) for name in (
                "active_skills", "skills_catalog", "skills_registry", "skill_tools", "skill_executor") if hasattr(w, name)},
            tuple(expanded), signature,
            ring.used if ring is not None and getattr(ring, "conversation_signature", None) == signature else None,
            (conversation._anchor_input_tokens, conversation._anchor_units),
            (w.input.textCursor().position(), w.input.textCursor().anchor()), checkpoint,
            activity_disclosures=tuple(activity_disclosures), pending_messages=tuple(w._pending_prompt_queue),
            last_input=getattr(w, "last_input_tokens", None))
        self.session_states.move_to_end(key)
        if len(self.session_states) > self._max_session_states:
            for candidate_key in list(self.session_states):
                if len(self.session_states) <= self._max_session_states:
                    break
                if candidate_key == key:
                    continue
                if not self.session_states[candidate_key].pending_messages and not w.runs.active(candidate_key):
                    self.session_states.pop(candidate_key, None)

    def _restore_session_state(self, state, *, rebuilt=False, layout=True):
        w = self.window
        from collections import deque
        w._pending_prompt_queue = deque(state.pending_messages if state is not None else ())
        from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
        known = {item.steering_id for item in w._pending_prompt_queue if item.steering_id}
        for message in w.conversation.history:
            if message.steering_id and message.turn_status == 'steering_pending' and message.steering_id not in known:
                files = {}
                if message.attachment_context:
                    try:
                        entries = json.loads(message.attachment_context)
                        files = {entry['path']: entry['content'] for entry in entries}
                    except (ValueError, KeyError, TypeError):
                        files = {'附加上下文.txt': message.attachment_context}
                images = {f'history:{i}': image for i, image in enumerate(message.images)}
                w._pending_prompt_queue.append(PendingMessage(message.content, files, images,
                                                              kind='pending', steering_id=message.steering_id,
                                                              created_at=message.created_at))
        w._sync_pending_messages()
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
            w.conversation._anchor_input_tokens, w.conversation._anchor_units = state.token_anchor
            if state.checkpoint is not None:
                history = state.checkpoint[0]()
                if history is not None:
                    try:
                        if sessions._file_fingerprint(history.directory / "checkpoints.json") == state.checkpoint[1]:
                            w.file_history = history
                    except OSError:
                        pass
            if callable(getattr(state.runtime.hook_engine, 'dispatch', None)):
                w.hook_engine = state.runtime.hook_engine
            else:
                # Repair old cached bindings through the trust-aware loader.
                w.hook_engine, w.pending_hook_rules = w._load_session_hooks()
                w.context_runtime.hook_engine = w.hook_engine
            prev_skills = (
                getattr(w, "skills_catalog", None),
                getattr(w, "skill_executor", None),
                getattr(getattr(w, "skill_executor", None), "config", None),
            )
            for name, value in state.skills.items():
                setattr(w, name, value)
            if state.skills:
                target_cfg = w.providers[w.provider_index]
                cfg_changed = getattr(w.skill_executor, "config", None) != target_cfg
                w.skill_executor.config = target_cfg
                if prev_skills[0] is not w.skills_catalog or prev_skills[1] is not w.skill_executor or cfg_changed:
                    w._reload_skill_commands()
            for name, value in state.flags.items():
                setattr(w, name, value)
        else:
            for name, value in (("_turn_stage", ""), ("_last_error", ""), ("_stopped", False),
                                ("_input_locked", False), ("_turn_attachment_context", "")):
                setattr(w, name, value)
            if w.conversation.history:
                from codepulse.agent import CANCELLED_NOTICE, ERROR_NOTICE
                last = w.conversation.history[-1]
                if last.turn_status == "failed" or last.content == ERROR_NOTICE:
                    w._last_error = last.turn_error or "请求失败"
                if last.turn_status == "cancelled" or last.content in {CANCELLED_NOTICE, "本轮已取消，已保留当前对话历史。"}:
                    w._stopped = True
            # Skill tools close over ActiveSkills; create a separate binding for
            # a first visit rather than sharing another session's activated SOPs.
            w._setup_skills()
            w.context_runtime.active_skills = w.active_skills
            # `_load_session_hooks()` 返回 (引擎, 被信任门挡下的规则)，必须拆包：
            # 把元组直接挂到 hook_engine 上，之后每一轮 Agent 的 PreToolUse 派发
            # 都会抛 AttributeError（'tuple' object has no attribute 'dispatch'），
            # 而拦截类事件按拒绝处理——所有工具调用都会变成 hook_blocked。
            w.hook_engine, w.pending_hook_rules = w._load_session_hooks()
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
             w.cache_read_tokens, w.cache_write_tokens) = state.usage if valid else _archived_usage(w)
            w.last_input_tokens = state.last_input if valid else _archived_last_input(w)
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
                            row.activity._history_expanded = True
                            row.activity.set_activities_expanded(True)
                        for key in tools:
                            if key in row.activity.records:
                                row.activity.records[key].toggle.setChecked(True)
                for index, group, thoughts in state.activity_disclosures:
                    if index >= len(w.transcript.messages):
                        continue
                    activity = w.transcript.messages[index].activity
                    if activity is None:
                        continue
                    if activity._history_expanded != group:
                        activity._toggle_history()
                    for i, thought in enumerate(activity._thought_rows.values()):
                        thought.toggle.setChecked(i in thoughts)
            if layout:
                w._layout_stage()
                self._restore_cached_scroll(state)
        else:
            # 首次打开该会话（含侧栏分阶段恢复 cached=prepared）：必须清空上一会话
            # 遗留在共用输入框里的草稿文本与图片/文件附件，避免串台。
            with QSignalBlocker(w.input):
                w.input.clear()
            w._attached_files.clear()
            w._attached_images.clear()
            w._popped_image_keys.clear()
            (w.total_input_tokens, w.total_output_tokens,
             w.cache_read_tokens, w.cache_write_tokens) = _archived_usage(w)
            w.last_input_tokens = _archived_last_input(w)
            w._overview_tool_calls = []
            w._overview_plan = None
            w._overview_last_elapsed_sec = 0.0
            w._refresh_attachments()
        ring = getattr(w, "context_ring", None)
        if ring is not None:
            used = state.context_used if valid and state.context_signature == self._context_signature(w.conversation) else None
            ring.refresh(used=used, defer_overhead=True)
        w._input_changed()
        overview = getattr(w, "overview_store", None)
        if overview is not None:
            overview.on_session_changed()

    def _save_current_page(self):
        """Keep the actual widgets and data; no replay or history copy on return."""
        w = self.window
        runs = getattr(w, "session_runs", None)
        if runs is not None and runs.owns_page(w.transcript):
            return True
        self.remember_current_state()
        conversation = self._view_conversation
        key = self._view_key
        if conversation is w.conversation and (key is None or key[0] == Path(w.project).resolve()):
            key = session_key(w.project, w.session_id)
        if conversation is None or key is None or key[1] is None:
            return False
        run = runs.current() if runs is not None else None
        if run is None and (
                self._view_history_version is not None
                and id(conversation.history) != self._view_history_version[0]):
            # Compact/replace may update the model without replaying the page.
            return False
        try:
            version = archive_version(*key)
        except (OSError, ValueError):
            if run is None:
                return False
            version = (None, None, None)
        if run is None and (
                not (version[0] or version[2])
                or (self._view_archive_version is not None and version != self._view_archive_version
                    and history_version(conversation) == self._view_history_version)):
            return False
        size = sum(item[2] for item in version if item is not None)
        state = self.session_states.get(key)
        history = state.checkpoint[0]() if state is not None and state.checkpoint is not None else None
        w.transcript._session_file_history = history
        metadata = self._view_metadata or sessions.SessionMeta(
            key[1], w.chat_title.toolTip() or w.chat_title.text(), 0,
            len(conversation.history), "", "", size)
        page = SessionPage(
            key, conversation, w.transcript, metadata, version, history_version(conversation),
            self._history_start, w.transcript.verticalScrollBar().value(), w.transcript.follow_bottom,
            theme.current(), page_cost(conversation, len(w.transcript.messages)),
            w.input.toPlainText(), dict(w._attached_files), dict(w._attached_images),
            (w.total_input_tokens, w.total_output_tokens, w.cache_read_tokens, w.cache_write_tokens),
            last_input=getattr(w, "last_input_tokens", None))
        if run is not None:
            run.page = page
        else:
            self.session_cache.put(page)
        return True

    def _connect_session_actions(self, transcript):
        """Wire one page's edit/undo/diff actions to this view exactly once.

        侧栏点开的会话页是 `_start_staged_restore` 里新建的，而 `_activate_page`
        只在"新建 transcript"那条分支里接过这三个信号——于是暂存页（也就是所有
        从侧栏点开的会话）上的编辑/撤销/差异按钮从来没有接线。按页打标记，谁先
        接上都只接一次。
        """
        if transcript.property("sessionActionsConnected"):
            return
        w = self.window
        transcript.editRequested.connect(w._edit_message)
        transcript.recallRequested.connect(w._recall_message)
        transcript.undoRequested.connect(w._undo_turn_changes)
        transcript.diffRequested.connect(w._show_turn_diff)
        transcript.retryRequested.connect(w._retry_failed_reply)
        transcript.setProperty("sessionActionsConnected", True)

    def _activate_page(self, conversation, key, cached=None):
        w = self.window
        from codepulse.desktop.chat.desktop_clarification import close_question
        close_question(w)
        if conversation is self._view_conversation and cached is None:
            return
        self._cancel_earlier_restore()
        previous = w.transcript
        retained = self._save_current_page()
        runs = getattr(w, "session_runs", None)
        if runs is not None and runs.current() is not None:
            runs.detach()
            retained = True
        restore_bar = getattr(w, "_restore_transcript_scrollbar", None)
        if callable(restore_bar):
            restore_bar(previous)
        previous.hide()
        if cached is not None:
            # fork 页是分片建的：激活前先补完剩余部分，否则读者会看到页面
            # 自上而下长出来（行一次比一次多，滚动位置也在变）。
            settled = self._settle_tail_restore(page=cached.transcript)
            if settled is not None:
                # 扩页后的起点可能比构建时算的更小；不写回来的话
                # `_history_start` 会偏大，"更早的消息"会漏掉中间一段。
                cached.history_start = settled
            w.transcript = cached.transcript
        elif self._view_conversation is None and not previous.messages:
            w.transcript = previous
        else:
            w.transcript = type(previous)(w.stage)
            self._connect_session_actions(w.transcript)
            w.transcript.hide()
        if not retained and previous is not w.transcript:
            previous.deleteLater()
        w.stage.transcript = w.transcript
        w.transcript.setGeometry(previous.geometry())
        self._view_conversation = conversation
        self._view_key = key
        self._view_metadata = cached.metadata if cached is not None else None
        self._view_archive_version = cached.archive_version if cached is not None else None
        self._view_history_version = cached.history_version if cached is not None else history_version(conversation)
        self._history_conversation = conversation if cached is not None else None
        self._history_start = cached.history_start if cached is not None else 0
        if cached is not None and self._history_start > 0:
            w.transcript.set_earlier_count(
                self._history_start,
                earlier_turns=count_user_turns(conversation.history, self._history_start),
            )
        if self._connected_transcript is not w.transcript:
            # A cached page already has this connection. Keep one per page.
            if not w.transcript.property("sessionHistoryConnected"):
                w.transcript.loadEarlierRequested.connect(self._load_earlier_messages)
                w.transcript.setProperty("sessionHistoryConnected", True)
            self._connected_transcript = w.transcript
        self._connect_session_actions(w.transcript)
        preferences = getattr(w, "_appearance_preferences", None)
        if preferences is not None and (w.transcript.appearance != preferences
                                         or cached is not None and cached.theme != theme.current()):
            w.transcript.apply_appearance(preferences)
        if cached is None and key[1] is not None and key not in self.session_states:
            # A first visit has no draft; do not carry another chat's files or text.
            w.input.clear()
            w._attached_files.clear()
            w._attached_images.clear()
            (w.total_input_tokens, w.total_output_tokens,
             w.cache_read_tokens, w.cache_write_tokens) = _archived_usage(w, conversation)
            w.last_input_tokens = _archived_last_input(w, conversation)
            w._refresh_attachments()

    def _restore_cached_scroll(self, page):
        transcript = self.window.transcript
        transcript._scroll_timer.stop()
        transcript._reading_position = None
        bar = transcript.verticalScrollBar()
        target = bar.maximum() if page.follow_bottom else page.scroll
        with QSignalBlocker(bar):
            bar.setValue(target)
        transcript.follow_bottom = page.follow_bottom
        transcript._sync_viewport_freeze(_allow_defer=False, _incremental_buffer=False)
        with QSignalBlocker(bar):
            bar.setValue(bar.maximum() if page.follow_bottom else page.scroll)
        transcript._sync_visible_appearance()
        transcript._update_edge_fade()

    def _resume_from_command(self, arguments):
        w = self.window
        session_id = arguments.strip()
        if not session_id:
            # 没有可恢复的 id：确保侧栏打开，让用户自己挑一条会话。
            # 这里必须"确保展开"而不是 `_toggle_sidebar()`：侧栏本来就开着时
            # 切换会把用户刚看到的面板收起来，还会把收起状态写进设置。
            if w.navigation_sidebar.isHidden():
                w._set_sidebar_visible(True)
            if w.sessions_box.count():
                w._set_status("在左侧空间中选择要恢复的会话")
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
        # Yield to input/paint/cancellation even if the producer continuously
        # fills the queue. Active drains use short coalesced slices and stop
        # the timer cleanly when idle instead of polling at 25 Hz forever.
        w = self.window
        transcript = w.transcript
        lock = getattr(w, "_drain_wake_lock", None)
        if lock is not None:
            with lock:
                w._drain_wake_pending = False
        transcript._stream_batch = True
        self._draining = True
        self._refresh_pending = False
        try:
            self._drain_batch(time.monotonic() + .008)
        finally:
            self._draining = False
            refresh_pending = self._refresh_pending
            self._refresh_pending = False
            transcript._stream_batch = False
            w.transcript._stream_batch = False
            end_batch = getattr(transcript, "end_stream_batch", None)
            if callable(end_batch):
                end_batch()
            if refresh_pending:
                w._refresh_sessions()
            timer = getattr(w, "_drain_timer", None)
            if timer is not None and not getattr(w, "_closing", False):
                runs = getattr(w, "session_runs", None)
                has_backlog = (not w.messages.empty()) or bool(runs is not None and runs.replay)
                if has_backlog:
                    timer.start(8)
                elif w.busy or (runs is not None and runs.runs):
                    timer.start(30)
                else:
                    timer.stop()

    def _drain_batch(self, deadline):
        w = self.window
        foreground_count = 0
        for _ in range(1024):
            if foreground_count >= 256 or time.monotonic() >= deadline:
                return
            try:
                runs = getattr(w, "session_runs", None)
                item = runs.replay.popleft() if runs is not None and runs.replay else w.messages.get_nowait()
            except queue.Empty:
                return
            if item.scope is not None and not item.scope.accepts(w.session_controller.identity):
                if runs is not None and runs.route(item):
                    continue
                if isinstance(item, events.PermissionNeeded):
                    item.reject()
                elif isinstance(item, events.PreviewRequested):
                    item.reject('preview_scope_changed')
                continue
            foreground_count += 1
            if isinstance(item, events.PreviewRequested):
                if not item.future.done():
                    try:
                        w.file_workspace.open_preview(item)
                    except Exception as exc:
                        item.reject('preview_unavailable', f'无法打开右侧预览：{exc}')
            elif isinstance(item, events.CommandOutput):
                w._command_output(item.text, item.is_error)
            elif isinstance(item, events.CommandIntent) and item.action is events.Action.MODE:
                w._apply_permission_mode(item.value)
            elif isinstance(item, events.CommandIntent) and item.action is events.Action.CLEAR:
                w.new_chat()
                w._command_output("已开始新会话；旧会话仍保留在左侧空间。")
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
                active = w.transcript.current if w.busy else None
                # 外挂说明行：它不接管本轮输出（下面会把 current 还回去），所以
                # 不能走"接替上一段"的收口逻辑，否则会把还在跑的回合腰斩。
                row = w.transcript.start_message("assistant", supersede=False,
                                                 created_at=w.conversation.history[-1].created_at)
                row.append(item.text)
                row.set_generating(False)
                row.stream.finish()
                if active is not None and not active.literal:
                    w.transcript.current = active
                w.transcript.set_busy(w.busy)
                if w.session_id is not None:
                    expected_conv = w.conversation
                    controller = w.session_controller

                    def _save_message_turn():
                        if controller.conversation is not expected_conv:
                            return
                        try:
                            controller.save()
                        except (OSError, ValueError):
                            pass

                    w._enqueue_persist(_save_message_turn)
                w._refresh_sessions()
            elif isinstance(item, events.TaskNotice):
                label = f"（{item.name}）" if item.name else ""
                w._notice(f"后台任务 {item.task_id}{label} 已完成，结果会在下一轮请求中带给你。")
            elif isinstance(item, events.TeamReport):
                w._queue_team_message(item.text)
            elif isinstance(item, events.CommandIntent) and item.action is events.Action.COMPACT:
                w._start_compact()
            elif isinstance(item, events.Stage):
                w._stage_status(item.text)
            elif isinstance(item, events.TurnStateSync):
                w.tool_count = item.tool_count
                w.mcp_summary = list(item.mcp_summary)
                if item.context_window:
                    w.context_window = item.context_window
                    ring = getattr(w, "context_ring", None)
                    if ring is not None and getattr(ring, "window_tokens", None) != item.context_window:
                        ring.refresh()
                w.live_provider = item.live_provider
                w.live_registry = item.live_registry
                w.live_permission = item.live_permission
                overview = getattr(w, "overview_store", None)
                if overview is not None:
                    overview.on_turn_state_sync()
            elif isinstance(item, events.ModelEvent):
                event = item.event
                if getattr(event, 'user_message', ''):
                    # 同一条补充只切一次段。事件被重放（重连、队列回放）时再切一次，
                    # 会把刚起的那一段也封掉，对话里就多出一条空消息。
                    _steering = getattr(event, 'steering_id', '')
                    if not (_steering and _steering in w._steering_segments):
                        if _steering:
                            w._steering_segments.add(_steering)
                        # 提交那一刻切好的段（工具还在跑时就是这么做的）：它正接着
                        # 这条补充的工具行，这里只认领，不能再切一刀——否则那次搬
                        # 过来的进度行会连着它的结果一起被撇在上面。
                        _cut_early = _steering in w._steering_cut
                        w._steering_cut.discard(_steering)
                        _live = w.transcript.current
                        _segment = w._steering_rows.pop(_steering, None) if _steering else None
                        if _segment is not None and _segment not in w.transcript.messages:
                            _segment = None
                        _head = ((_live.turn_head or _live)
                                 if (_live is not None and _live.role == 'assistant') else None)
                        if not _cut_early and _live is not None and _live.role == 'assistant':
                            _live.suppress_footer = True
                            _live.stream.feed(_live.stream.adapter.close('text'), immediate=True)
                            _live.stream.flush()
                            _live.set_generating(False)
                            _live._refresh_footer()
                            if _live.activity is not None:
                                _live.activity.phase_label.setVisible(False)
                        # 注入确认：这条补充提交时就已经作为普通用户消息排在对话末尾，
                        # 这里只把它从「未读」交回历史（同一行，不另起一行）。
                        history = w.conversation.history
                        _index = event.user_history_index
                        _staged, _row = w._take_pending_steering(_steering)
                        if _row is None and _index >= 0:
                            # 历史里那一行已经画过就复用，别插第二张一样的用户气泡。
                            _row = next((row for row in w.transcript.messages
                                         if row.role == 'user'
                                         and getattr(row, 'history_index', None) == _index), None)
                        record = history[_index] if 0 <= _index < len(history) else None
                        if _row is None:
                            _row = w._start_message(
                                'user',
                                event.user_message,
                                created_at=record.created_at if record is not None else None,
                                history_index=event.user_history_index,
                                suppress_footer=True,
                            )
                            if record is not None:
                                from codepulse.desktop.chat.desktop_attachments import extract_attached_file_paths
                                _row.set_images(record.images)
                                _row.set_files(extract_attached_file_paths(record.attachment_context))
                        else:
                            _row.history_index = _index
                            _row.suppress_footer = True
                            if record is not None and record.created_at is not None:
                                _row.set_timestamp(record.created_at)
                            else:
                                _row._refresh_footer()
                            w.transcript.current = _row
                        if _segment is not None and _segment is _live:
                            # 这一段的工具行刚好收完，阶段行切回「等待模型响应」，
                            # 接下来这次请求就把补充读进去。
                            w.transcript.current = _segment
                            if _segment.activity is not None:
                                _segment.activity.begin_waiting()
                            else:
                                w.transcript.start_activity(w._turn_started, continuation=_head is not None)
                        elif _cut_early:
                            # 后来那句补充已经把页面切到更下面了（这一段只剩认领
                            # 气泡的份）：把当前段还回去，别把还在跑的那段再切一刀。
                            w.transcript.current = _live
                        else:
                            # 还有没读到的补充时，本段回复要插在它上面，保持提交顺序。
                            _anchor = None
                            for _pending in w._pending_prompt_queue:
                                _candidate = getattr(_pending, 'row', None)
                                if _pending.kind == 'pending' and _candidate in w.transcript.messages:
                                    _anchor = _candidate
                                    break
                            _cont = _head is not None
                            if _anchor is None:
                                w._start_message('assistant', supersede=False, continuation=_cont, turn_head=_head)
                            else:
                                w.transcript.start_message_before(
                                    _anchor, 'assistant', supersede=False, continuation=_cont, turn_head=_head)
                            w.transcript.start_activity(w._turn_started, continuation=_cont)
                if getattr(event, 'outcome', ''):
                    w._turn_outcome = event.outcome
                if getattr(event, 'plan', None) is not None:
                    if w.transcript.current is not None:
                        w.transcript.current.stream.feed([event.plan.to_event()], immediate=True)
                    overview = getattr(w, "overview_store", None)
                    if overview is not None:
                        overview.on_plan_updated(event.plan)
                has_input = bool(getattr(event, "input_tokens", 0)
                                 or getattr(event, "cache_read", 0)
                                 or getattr(event, "cache_write", 0))
                if getattr(event, "input_tokens", 0):
                    w.total_input_tokens += event.input_tokens
                if getattr(event, "output_tokens", 0):
                    w.total_output_tokens += event.output_tokens
                if has_input:
                    step_cache_read = max(0, int(getattr(event, "cache_read", 0) or 0))
                    step_cache_write = max(0, int(getattr(event, "cache_write", 0) or 0))
                    step_in = max(0, int(getattr(event, "input_tokens", 0) or 0))
                    if getattr(event, "input_includes_cache", False):
                        step_uncached = max(0, step_in - step_cache_read)
                    else:
                        step_uncached = max(0, step_in + step_cache_write)
                    w.cache_read_tokens = step_cache_read
                    w.cache_write_tokens = step_cache_write
                    w.last_input_tokens = step_uncached
                if has_input or getattr(event, "output_tokens", 0):
                    w._refresh_usage()
                if getattr(event, "compact", None) is not None:
                    w._show_compact(event.compact)
                if getattr(event, "iteration", 0):
                    w._stage("等待模型响应")
                    activity = w.transcript.activity()
                    if activity is not None:
                        activity.begin_waiting(event.iteration)
                if getattr(event, "reset_text", False) and w.transcript.current is not None:
                    w.transcript.current.reset_body()
                    w.transcript.current.body.hide()
                    # 重试会重放本轮的思考流；不清掉已渲染的推理就会显示两份。
                    activity = w.transcript.activity()
                    if activity is not None:
                        activity.reset_reasoning()
                        activity.begin_waiting()
                        w._stage("正在重新连接模型")
                if getattr(event, "thinking", "") and w.show_thinking:
                    w.transcript.reasoning(event.thinking)
                    w._stage("正在思考")
                if event.text:
                    from codepulse.agent import CANCELLED_NOTICE
                    if not (getattr(event, "stop_reason", None) == "cancelled"
                            and event.text in {CANCELLED_NOTICE, "本轮已取消，已保留当前对话历史。"}):
                        w._append(event.text)
                        w._stage("正在回复")
                if getattr(event, 'text_done', False):
                    activity = w.transcript.activity()
                    if activity is not None:
                        activity.response_text_done()
                    w._stage('等待模型结束确认')
                if event.tool:
                    w.transcript.tool_event(event.tool)
                    w.file_workspace.present_tool_output(event.tool)
                    w._stage("正在准备工具调用" if event.tool.phase == ToolPhase.REQUESTED else "正在执行工具" if event.tool.phase == ToolPhase.START else "正在处理工具结果")
                    if event.tool.approval_status:
                        w._stage({'awaiting_approval': '等待你的授权', 'approved': '正在执行工具', 'denied': '授权已拒绝'}[event.tool.approval_status])
                    overview = getattr(w, "overview_store", None)
                    if overview is not None:
                        overview.on_tool_event(event.tool)
                if event.notice and getattr(event, 'retry', None) is None:
                    if getattr(event, 'notice_kind', '') == 'steering':
                        # 插话被策略拦截：核销对应的乐观引导行。
                        w._pop_pending_guidance('pending', getattr(event, 'steering_id', ''))
                    w._append("\n"+event.notice+"\n", "meta")
                    w._stage_status(event.notice)
                if getattr(event, 'retry', None) is not None:
                    activity = w.transcript.activity()
                    if activity is not None:
                        activity.phase_label.set_retry(event.retry)
                if event.err:
                    w._last_error = str(event.err)
                    if w.transcript.current is None:
                        w.transcript.start_message('assistant')
                    w.transcript.current.stream.finish('error', {
                        'code': type(event.err).__name__, 'message': str(event.err)})
                if getattr(event, "stop_reason", None) == "cancelled":
                    w._stopped = True
                if getattr(event, 'done', False):
                    # Agent 完成与连接/会话清理分开。保留 busy 防止新轮抢用资源，
                    # 但不要把后台清理时间算成模型还在打字。
                    self._finish_reply()
                    w._stage('正在收尾')
                    w._set_status('回复已结束，正在收尾')
            elif isinstance(item, events.PermissionNeeded):
                # 与工具事件带 approval_status='awaiting_approval' 时同一句话：
                # 授权等待只有一个状态，不该因为消息从哪个入口进来而换说法。
                w._stage("等待你的授权")
                if w.transcript.current is not None:
                    w.transcript.current.stream.flush()
                activity = w.transcript.activity()
                if activity is not None:
                    activity.waiting(item.request.tool_name)
                w._show_permission(item.request, item.future, item.loop)
            elif isinstance(item, (events.Failure, events.Cancelled)):
                if isinstance(item, events.Failure):
                    w._last_error = item.text
                else:
                    w._stopped = True
                if w.transcript.current is None:
                    w.transcript.start_message('assistant')
                stream = w.transcript.current.stream
                if isinstance(item, events.Failure) and stream.adapter.stopped:
                    stream.transport_error(item.text)
                else:
                    stream.finish('error' if isinstance(item, events.Failure) else 'cancel',
                        {'code': 'request_error', 'message': item.text} if isinstance(item, events.Failure) else None)
            elif isinstance(item, events.Finished):
                try:
                    self._finish_reply()
                finally:
                    # 收尾渲染是"画"，运行态是"记账"：画失败也要把账结清。
                    # 否则 `run.running` 与 `busy` 会一直停在"跑步中"——侧栏那条
                    # 会话行尾的脉冲点永远转下去，用户也没法再发下一条。异常本身
                    # 照旧抛出去（不吞），只是把记账放进 finally。
                    if runs is not None:
                        run = runs.current()
                        staged = run.gate.get('staged_message') if run is not None and run.gate else None
                        if staged is not None and staged not in w._pending_prompt_queue:
                            staged.kind = 'held'
                            w._pending_prompt_queue.appendleft(staged)
                            w._pending_prompt = None
                            w._sync_pending_messages()
                        runs.finished()
                        # 「最近」按轮次结束时间排：本轮收尾这一刻盖时间戳，失败/停止
                        # 也走到这里（`Finished` 是唯一的轮次终点事件），随后的
                        # `_refresh_sessions` 把这条会话搬到最前。
                        if w.session_id is not None:
                            w.project_registry.touch_activity(w.project, w.session_id)
                    # 轮次终点补记一次累计用量：第一轮的 usage 事件到达时档案
                    # 还没建（writer 为 None，`save_usage` 会静默跳过），只挂
                    # 在事件会上永久漏掉这一轮——用户重开会话就看不到缓存区。
                    w._persist_usage(async_write=True)
                    w.busy = False
                    w.transcript.set_busy(False)
                w.provider_menu.setEnabled(True)
                w.permission_menu.setEnabled(not w.plan_mode)
                # 运行中换过的模型现在才落地：本轮跑完，把 skill 执行器、上下文
                # 窗口这些运行时对象对齐到用户最后选中的那个。弹层保持原样，
                # 不打断可能正开着挑模型的用户。
                w._turn_provider_config = None
                if getattr(w, "_provider_sync_pending", False):
                    w._provider_sync_pending = False
                    w._sync_provider_runtime(close_popup=False)
                w.send_controls.setCurrentWidget(w.send_button)
                w._input_changed()
                w._set_status("请求失败" if w._last_error else "已停止" if w._stopped else w._usage_text())
                w._refresh_sessions()
                ring = getattr(w, "context_ring", None)
                if ring is not None:
                    ring.refresh()
                overview = getattr(w, "overview_store", None)
                if overview is not None:
                    overview.on_turn_finished()
                # A reply can finish while the user edits settings. Preserve
                # that editor's focus instead of moving it to hidden chat input.
                if w._settings_dialog is None:
                    w.input.setFocus()
                if w._turn_outcome == 'needs_input' and not w._last_error and not w._stopped:
                    from codepulse.desktop.chat.desktop_clarification import show_question
                    w._set_status('等待你补充信息，提交后继续执行')
                    show_question(w)
                # Reconcile accepted input before dispatching any new turn; persisted
                # unread supplements resume without appending a duplicate user message.
                w._continue_pending_guidance()
                # 本轮结束后才处理攒下的队员消息：运行中开新轮会把正在跑的回合截断。
                if w._turn_outcome != 'needs_input':
                    w._flush_team_messages()
                # Dispatch complete staged messages, including clarification supplements.
                w._flush_queued_prompts()

    def _finish_reply(self):
        w = self.window
        self._sync_reply_timestamp()
        tail = w.transcript.current
        needs_input = w._turn_outcome == 'needs_input'
        if tail is not None and tail.role == 'assistant':
            head = tail.turn_head or tail
            elapsed = (max(0, time.monotonic() - w._turn_started)
                       if getattr(w, '_turn_started', None) is not None else None)
            segments = [head, *head.turn_segments]
            for seg in segments:
                seg.suppress_footer = seg is not tail
                if seg.activity is not None:
                    seg.activity.finish(w._last_error, w._stopped,
                                        elapsed_seconds=elapsed, needs_input=needs_input)
                seg.set_generating(False)
                seg.stream.finish()
                seg.stream.flush()
                seg.reveal_artifacts()
                seg._refresh_footer()
        else:
            activity = w.transcript.activity()
            if activity is not None:
                activity.finish(w._last_error, w._stopped, needs_input=needs_input)
            if tail is not None:
                tail.set_generating(False)
                tail.stream.flush()
        # 成品的两个落点同一拍：对话里的卡片由 `set_generating(False)` 亮出，
        # 右栏的自动展开也只能到这时再顶开。
        w.file_workspace.reveal_pending_output()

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

    def cancel_pending_navigation(self):
        """Let a new-task action supersede delayed sidebar/session loads."""
        self._session_load_generation += 1
        self._navigation_timer.stop()
        self._pending_selection = None
        self._loader.cancel_pending()
        self._cancel_staged_restore()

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
        self.cancel_pending_navigation()
        w._close_settings_page()
        w._end_session_hooks_for_switch()
        w._cancel_message_edit(restore=False)
        conversation = Conversation()
        self._activate_page(conversation, session_key(w.project, None))
        w.conversation = conversation
        # 新会话的上下文是 0：圆环必须当场归零，否则新任务页第一帧顶着上一场的
        # 百分比（空会话画出一圈 30% 的弧）。换会话的其他路径（切项目、编辑重发）
        # 由 `ContextRing._sync_conversation` 兜底。
        ring = getattr(w, "context_ring", None)
        if ring is not None:
            ring.refresh(defer_overhead=True)
            ring.hide_popup()
        self._history_conversation = None
        self._history_start = 0
        w._turn_attachment_context = ""
        w.session_id = None
        w._reset_session_resources()
        w._setup_skills()
        w._turn_stage = w._last_error = ""
        w._steering_segments.clear()
        w._steering_rows.clear()
        w._steering_cut.clear()
        w._turn_outcome = ''
        w._stopped = w._input_locked = False
        # 新会话不继承上一场对话的排队、乐观引导行以及输入框草稿/附件。
        w._pending_prompt_queue.clear()
        w._drop_pending_guidance()
        w.input.clear()
        w._attached_files.clear()
        w._attached_images.clear()
        w._popped_image_keys.clear()
        w.total_input_tokens = w.total_output_tokens = 0
        w.cache_read_tokens = w.cache_write_tokens = 0
        w.last_input_tokens = None
        w._overview_tool_calls = []
        w._overview_plan = None
        w._overview_last_elapsed_sec = 0.0
        w._turn_started = None
        w._refresh_attachments()
        overview = getattr(w, "overview_store", None)
        if overview is not None:
            overview.on_session_changed(refresh_diff=not silent)
        background = getattr(w, "background_board", None)
        if background is not None:
            background.refresh()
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

        只扫已知的那些项目（`project_paths`），按最近一轮对话结束的时刻从新到旧
        排；没有活动记录的旧会话回落到更新时间，不存在的目录直接跳过。
        """
        w = self.window
        entries = []
        warm_requests = []
        live_projects = set()
        controller = getattr(w, "session_controller", None)
        session_id = getattr(w, "session_id", None)
        if controller is not None and session_id and controller.conversation.history:
            live_projects.add(controller.project)
        runs = getattr(w, "session_runs", None)
        if runs is not None:
            for run in runs.runs.values():
                run_controller = run.controller
                if getattr(run_controller, "session_id", None) and run_controller.conversation.history:
                    live_projects.add(run_controller.project)
        for project in w.project_registry.session_paths:
            deferred = []
            live = self._live_conversations(project) if project in live_projects else None
            # 前台会话与所有后台仍在跑的会话都用内存历史覆盖，避免流式写入时反复重扫档案。
            project_metas = list_sessions(
                str(project),
                live=live,
                fast_uncached_bytes=64 * 1024,
                deferred=deferred,
            )
            by_id = {session.session_id: session for session in project_metas}
            for session in project_metas:
                entries.append((session, project))
            for archive_path, sid, fp in deferred:
                preview = by_id.get(sid)
                sig = (
                    (preview.title, int(preview.updated_at or 0), bool(preview.message_count), preview.model)
                    if preview is not None else ()
                )
                warm_requests.append((project, archive_path, sid, fp, sig))
        if warm_requests:
            self._schedule_meta_warm(warm_requests)
        entries.sort(key=lambda pair: w.project_registry.last_activity(pair[1], pair[0].session_id) or pair[0].updated_at, reverse=True)
        # Older versions created an empty archive on every New Task click.
        # Show one reusable entry per space without deleting those archives
        # or hiding deliberately named drafts. Prefer the currently open task.
        empty_tasks = {}
        for session, project in entries:
            if is_empty_task(session):
                if project not in empty_tasks or (project == w.project and session.session_id == w.session_id):
                    empty_tasks[project] = session.session_id
        return [(session, project) for session, project in entries
                if not is_empty_task(session) or session.session_id == empty_tasks[project]]

    def _schedule_meta_warm(self, items: list[tuple[Path, Path, str, tuple, tuple]]) -> None:
        if self._closed:
            return
        with self._meta_warm_lock:
            added = False
            for project, archive_path, sid, fp, preview_sig in items:
                seen_key = (archive_path, sid, fp)
                if seen_key not in self._meta_warm_seen:
                    self._meta_warm_seen.add(seen_key)
                    self._meta_warm_pending.append((project, archive_path, sid, fp, preview_sig))
                    added = True
            if not added or self._meta_warm_active:
                return
            self._meta_warm_active = True

        bridge = self._session_load_bridge

        def worker():
            try:
                while not self._closed:
                    with self._meta_warm_lock:
                        if not self._meta_warm_pending:
                            self._meta_warm_active = False
                            break
                        batch = list(self._meta_warm_pending)
                        self._meta_warm_pending.clear()
                    changed = []
                    for project, archive_path, sid, fp, preview_sig in batch:
                        if self._closed:
                            break
                        if not self._meta_warm_idle.is_set():
                            self._meta_warm_idle.wait(timeout=2.0)
                        if self._closed:
                            break
                        try:
                            meta = sessions.warm_jsonl_meta(str(project), archive_path, sid, fp)
                        except (OSError, ValueError):
                            continue
                        warmed_sig = (meta.title, int(meta.updated_at or 0), bool(meta.message_count), meta.model)
                        if warmed_sig != preview_sig:
                            changed.append((project, meta))
                    if not self._closed and changed:
                        try:
                            bridge.meta_warmed.emit(changed)
                        except RuntimeError:
                            break
            finally:
                with self._meta_warm_lock:
                    self._meta_warm_active = False

        threading.Thread(target=worker, name="codepulse-meta-warm", daemon=True).start()

    def _sync_meta_warm_gate(self) -> None:
        if self._closed or (not self._loader_busy() and self._staged_restore is None):
            self._meta_warm_idle.set()
        else:
            self._meta_warm_idle.clear()

    def _loader_busy(self) -> bool:
        with self._loader._lock:
            return bool(self._loader._active or self._loader._pending is not None)

    def _flush_pending_meta_refresh(self) -> None:
        if self._closed or not self._pending_meta_refresh:
            return
        if self._staged_restore is not None or self._loader_busy():
            return
        self._pending_meta_refresh = False
        refresh = getattr(self.window, "_refresh_sessions", None)
        if callable(refresh):
            refresh()

    def _on_meta_warmed(self, warmed=None) -> None:
        if self._closed:
            return
        if self._staged_restore is not None or self._loader_busy():
            self._pending_meta_refresh = True
            return
        if not warmed:
            return
        refresh = getattr(self.window, "_refresh_sessions", None)
        if callable(refresh):
            refresh()

    def _live_conversations(self, project=None):
        """{session_id: 内存中的消息}——交给 `list_sessions` 免去重扫活跃/后台会话档案。"""
        w = self.window
        target = w.project if project is None else project
        live = {}
        controller = getattr(w, "session_controller", None)
        session_id = getattr(w, "session_id", None)
        if controller is not None and session_id and controller.project == target and controller.conversation.history:
            live[session_id] = controller.conversation.history
        runs = getattr(w, "session_runs", None)
        if runs is not None:
            for run in runs.runs.values():
                run_controller = run.controller
                run_session_id = getattr(run_controller, "session_id", None)
                if run_controller.project == target and run_session_id and run_controller.conversation.history:
                    live[run_session_id] = run_controller.conversation.history
        return live or None

    def _refresh_sessions(self):
        w = self.window
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is None:
            # 只在 `SidebarNavigation` 构造出来之前会走到（`ReferenceChrome.__init__`
            # 末尾会调一次 `_refresh_sessions`）。那一刻窗口还没构造完，列表由紧随其后的
            # 那次调用填；这里不建"第二份列表"。
            return
        entries = w._iter_recent_sessions()
        # 置顶压过"最近活动"：`_iter_recent_sessions` 是按轮次结束时间排的，置顶要排在最前，
        # 否则「置顶」这个动作在界面上看不出任何变化。
        entries.sort(key=lambda pair: not navigation.is_pinned(pair[0].session_id, pair[1]))
        visible = entries
        if navigation.scope.currentIndex() == 1:
            visible = [(session, project) for session, project in visible if project == w.project]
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
                # 这里不选行：行会被原地搬动，选中由刷新末尾的
                # `SidebarNavigation.mark_active_session` 统一对到当前会话上。
                listing.doItemsLayout()
                listing.verticalScrollBar().setValue(scroll)
        finally:
            if updates:
                listing.setUpdatesEnabled(True)
        # 侧栏项目树用同一份（未按 scope 过滤的）会话清单重建；
        # 标题上的计数（「空间 (6)」）由 `navigation.refresh` 一起更新——它数的是
        # 空间数量，不是这里的会话数。
        navigation.refresh(entries)
        # 「最近」区：完整会话清单，跨空间平铺，由共享侧栏滚动查看。
        # 行组件与空间子列表同款，签名没变就不动列表（避免每次刷新都重建）。
        recent = getattr(w, "recent_box", None)
        if recent is not None:
            visible_recent = entries
            # 「查看更多」折叠：默认只列前 RECENT_VISIBLE 条，余下的收进行尾的
            # 查看更多行里；展开态进签名，切换时强制重建行。
            show_all = bool(getattr(navigation, "recent_show_all", False))
            display_recent = (visible_recent if show_all
                              else visible_recent[:navigation.RECENT_VISIBLE])
            signature = (show_all,
                         tuple((session.session_id, str(project), navigation.title(session),
                                navigation.is_pinned(session.session_id, project))
                               for session, project in display_recent))
            if signature != getattr(recent, "recent_signature", None):
                # 「最近」按轮次结束时间排序：点开一条不改变顺序，哪条会话的对话先
                # 结束哪条先到最前。行是重建的，所以要把用户正看着的那一行按
                # （空间, 会话）重新点亮；只点亮「最近」自己这一行，空间树那边不
                # 跟随——用户要的是“点哪里只有哪里亮”。
                clicked = recent.currentItem()
                key = ((str(w._session_project(clicked)),
                        clicked.data(Qt.ItemDataRole.UserRole))
                       if clicked is not None else None)
                recent.recent_signature = signature
                with QSignalBlocker(recent):
                    recent.clear()
                    for session, project in display_recent:
                        recent.addItem(navigation.item(session, project))
                    if key is not None:
                        for row in range(recent.count()):
                            item = recent.item(row)
                            if (str(w._session_project(item)),
                                    item.data(Qt.ItemDataRole.UserRole)) == key:
                                recent.setCurrentItem(item)
                                break
                from codepulse.desktop.shell.desktop_navigation import ConversationDelegate
                # Keep every recent row at full height; the shared sidebar
                # viewport scrolls both sections together.
                from codepulse.desktop.theme.desktop_typography import ui_px
                recent.reveal_extent = len(display_recent) * ui_px(ConversationDelegate.COMPACT_ROW_HEIGHT) + 2
            else:
                navigation.sync_listing_tips(
                    recent, {(project, session.session_id): session for session, project in display_recent}
                )
            # 标题计数在签名门外即时刷新（箭头由 SectionHeading 自己画，不进文本）。
            # 计数始终是会话总数，不随「查看更多」折叠变。
            w.recent_heading.setText(f"最近 ({len(visible_recent)})")
            has_recent = bool(visible_recent)
            w.recent_heading.setVisible(has_recent)
            w.recent_reveal.set_expanded(has_recent and w.recent_heading.isChecked(), recent.reveal_extent)
            navigation.sync_recent_more_row()
        self._sync_running_rows()
        # 三处列表都可能刚被重排或重建，点击留下的选中会随行一起丢；把高亮重新
        # 对到「现在正在看的那条会话」上——程序性打开（`/resume`、恢复上次会话、
        # 切空间）同样要亮，否则用户看不出自己在看哪条。
        navigation.mark_active_session()

    def _sync_running_rows(self):
        """把「哪些会话还在跑」刷到侧栏每一行上。

        三处列表（遗留、最近、展开的空间子列表）的行可能因为签名没变而**不重建**
        （`refresh_projects` 的快照判断、「最近」的 recent_signature），运行状态又是
        独立于两者变化的——一轮开始/结束只改变运行注册表。所以这里原地刷写角色，
        不走重建；行的绘制只认 RUNNING_ROLE。
        """
        w = self.window
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is None:
            return
        runs = getattr(w, "session_runs", None)
        for listing in navigation.session_listings():
            if listing is None:
                continue
            touched = False
            for row in range(listing.count()):
                item = listing.item(row)
                run = runs.find(w._session_project(item), item.data(Qt.ItemDataRole.UserRole)) \
                    if runs is not None else None
                value = bool(run is not None and run.running)
                if bool(item.data(RUNNING_ROLE)) != value:
                    item.setData(RUNNING_ROLE, value)
                    touched = True
            if touched:
                listing.viewport().update()

    def _session_project(self, item) -> Path:
        """这条会话属于哪个项目；旧条目没记项目时回落到当前项目。"""
        w = self.window
        stored = item.data(SESSION_PROJECT_ROLE)
        return Path(stored) if stored else w.project

    def _show_session_menu(self, position, *, source=None):
        w = self.window
        source = source if source is not None else w.sessions_box
        item = source.itemAt(position)
        if item is None:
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
            # 删除不可逆：菜单里用红字，别和上面几项长得一样。
            {'title': "删除", 'callback': lambda: w._delete_session(item), 'danger': True},
        ]
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is not None:
            # 置顶在两种主题下都可用。此前只在深色档注入，而且点了不生效——列表顺序
            # 根本没人读这个标志（见 docs/ui-component-audit.md 缺陷 3）。
            project = w._session_project(item)
            session_id = item.data(Qt.ItemDataRole.UserRole)
            actions.insert(0, ("取消置顶" if navigation.is_pinned(session_id, project) else "置顶",
                               lambda: navigation.toggle_pin(session_id, project)))
        menu = self.session_popup_factory(w, actions, width=136, compact=True)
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
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(15)
        layout.addWidget(self.label_factory("重命名会话", font_size=20))
        field = ChatLineEdit(current)
        field.setFont(control_font(17))
        field.setFixedHeight(43)
        theme.style_widget(field, "QLineEdit { background: rgba(255,255,255,75); border: 1px solid rgba(255,255,255,155); border-radius: 11px; padding: 0 12px; color: @ink; selection-background-color: @text_selection; selection-color:@text_selection_ink; }")
        field.returnPressed.connect(dialog.accept)
        layout.addWidget(field)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(self.button_factory("取消", dialog.reject))
        actions.addWidget(self.button_factory("保存", dialog.accept, "newChat"))
        layout.addLayout(actions)
        if hasattr(dialog, "set_responsive_width"):
            dialog.set_responsive_width(420, scale_ui_px=False, min_floor=260)
        else:
            dialog.setFixedWidth(420)
        QTimer.singleShot(0, lambda: (field.setFocus(), field.selectAll()))
        return field.text() if dialog.exec() == QDialog.DialogCode.Accepted else None

    def _rename_session(self, item):
        w = self.window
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
        """侧栏菜单入口：删的是「选中的那条」，按列表项定位。"""
        w = self.window
        session_id = item.data(Qt.ItemDataRole.UserRole)
        project = w._session_project(item)
        # 与窗口命令删当前会话（_delete_current_session）同一道确认门：rmtree
        # 连检查点一起删掉，一次误点没有回头路，两个入口都不能少这一步。
        if not w._confirm("删除会话", f"删除会话「{item.text()}」？此操作不可撤销。", "删除"):
            return
        self.delete_session_files(project, session_id)

    def delete_session_files(self, project, session_id):
        """删除会话：先放句柄，再删文件，最后清索引。

        活着的会话把 ``conversation.jsonl`` 以 ``open("ab")`` 常开（sessions.Writer），
        Windows 不允许删仍被打开的文件。旧实现在这里直接 rmtree，于是「刚聊完、想
        删掉的这一场」永远失败（WinError 32）。顺序改成：

        1. 已结束的运行轮连句柄一起丢弃（还在跑的不让删，对齐 workbuddy 的
           ``shouldProtectSessionFromDelete``）；
        2. 删的是当前会话就先 ``SessionController.close()``——只放句柄、不换身份，
           所以删除失败时用户还留在原来那一场（``ensure_writer`` 会在下一条消息
           时惰性重开文件，档案本来也还在）；
        3. 删目录；成功后才 ``new_chat()``，让窗口落到一个全新身份上，不会把刚删
           掉的档案写回来；
        4. 清内存页缓存/会话状态、置顶、最近访问记录与后台命令。

        侧栏菜单（``_delete_session``）与窗口命令（``_delete_current_session``）
        共用这一条流程——删除只有一个实现，句柄顺序不会在某个入口漏掉。
        """
        w = self.window
        if not w.session_runs.release(project, session_id):
            w._set_status("请先停止这个会话的任务，再删除会话。", timeout_ms=3000)
            return False
        current = w.session_id == session_id and project == w.project
        if current:
            w.session_controller.close()
        try:
            if not delete_session(project, session_id):
                raise FileNotFoundError("会话不存在")
        except (OSError, ValueError) as exc:
            w._refresh_sessions()
            w._set_status(f"删除失败：{exc}", timeout_ms=5000)
            return False
        if current:
            w.new_chat()
        # 会话没了，它名下的后台命令也失去查看入口：顺手终止，别留下孤儿进程。
        from codepulse.background import background_hub, scope_key
        background_hub().kill_scope(scope_key(project, session_id))
        self.session_states.pop(session_key(project, session_id), None)
        # 会话没了，它留在页缓存里的那页（含 transcript 控件）也没有再显示的机会。
        cached = self.session_cache.take(project, session_id)
        if cached is not None:
            self.session_cache.dispose(cached)
        self._forget_session_indices(project, session_id)
        w._refresh_sessions()
        w._set_status("会话已删除", timeout_ms=3000)
        return True

    def _forget_session_indices(self, project, session_id):
        """会话的函数外索引：置顶开关、最近访问时间、上次停留的会话指针。

        这些都不在会话目录里，删档不会带走它们；留着会让同一 ID 再来时继承旧
        置顶/旧排序，也让「上次打开」指向一个不存在的会话（workbuddy 在删除后
        同样清掉 registry 与 usage 缓存）。
        """
        w = self.window
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is not None:
            navigation.forget_session(session_id, project)
        registry = getattr(w, "project_registry", None)
        if registry is not None:
            registry.forget_session(project, session_id)

    def delete_project_sessions(self, project):
        """移除项目时把它名下的聊天记录一并删掉。

        2026-11-16 口径：用户把「移除项目」读成「删掉这个项目」——旧实现只摘
        侧栏行、档案全留，于是他重新添加同一个文件夹时，那些十几天的旧会话又
        原样躺在侧栏里。现在移除＝删档：

        * 顺序照 `delete_session_files`：先放句柄（当前项目由调用方先切走，
          这里再兜一次 `session_controller.close()`），再删目录，最后清索引；
        * 被 park 的运行轮仍攥着 ``conversation.jsonl`` 的 "ab" 句柄，Windows
          删不掉；已结束的轮由 `session_runs.release` 丢弃，还在跑的轮不动，
          计入失败数而不是抛错——移除不能因为一条任务没停就整个失败；
        * 删完必须清「最近访问 / 上次停留 / 置顶」这些函数外索引，否则重新添加
          同一个文件夹时，侧栏会按旧索引把已经不存在的会话排在最前。

        返回 ``(删除条数, 失败条数)``。
        """
        w = self.window
        project = project if isinstance(project, Path) else Path(project)
        try:
            ids = [meta.session_id for meta in list_sessions(str(project))]
        except (OSError, ValueError):
            ids = []
        # 刚提交过、还没落盘的那一场不在磁盘清单里，也要一起清掉身份。
        if w.project == project and w.session_id and w.session_id not in ids:
            ids.append(w.session_id)
        if w.project == project:
            w.session_controller.close()
        deleted = failed = 0
        for session_id in ids:
            if not w.session_runs.release(project, session_id):
                failed += 1
                continue
            try:
                if delete_session(str(project), session_id):
                    deleted += 1
            except (OSError, ValueError):
                failed += 1
                continue
            # 会话没了，它名下的后台命令也失去查看入口：顺手终止，别留孤儿进程。
            from codepulse.background import background_hub, scope_key
            background_hub().kill_scope(scope_key(project, session_id))
            self.session_states.pop(session_key(project, session_id), None)
            cached = self.session_cache.take(project, session_id)
            if cached is not None:
                self.session_cache.dispose(cached)
            self._forget_session_indices(project, session_id)
        return deleted, failed

    def _open_selected_session(self, item):
        w = self.window
        w._show_chat()
        # 先把要用的值取成本地变量：跨项目时 `_set_project` 会刷新「最近」列表，
        # `sessions_box.clear()` 会把 item 的 C++ 对象销毁，之后再读就是
        # "Internal C++ object already deleted"。
        session_id = item.data(Qt.ItemDataRole.UserRole)
        project = w._session_project(item)
        title = item.text()
        self._request_session_open(project, session_id, title=title, from_sidebar=True)

    def queue_selected_session(self, item):
        """Copy the item before a refresh can destroy it; coalesce real clicks."""
        self._session_load_generation += 1
        self._cancel_staged_restore()
        self._loader.cancel_pending()
        if self._deferred_cache_timer.isActive():
            self._deferred_cache_timer.start(900)
        self._pending_selection = (self._session_project(item), item.data(Qt.ItemDataRole.UserRole), item.text())
        self._navigation_timer.start()

    def _open_queued_selection(self):
        selection, self._pending_selection = self._pending_selection, None
        if selection is None:
            return
        project, session_id, title = selection
        self.window._show_chat()
        self._request_session_open(project, session_id, title=title, from_sidebar=True, interactive=True)

    @staticmethod
    def _requires_background_load(project, session_id):
        """Keep ordinary chats synchronous; send the unavoidable work elsewhere.

        The decision has three calibrated terms, because a cold open pays for
        three different things (see the constants above): parsing the archive and
        totalling its tokens, both of which scale with size, and painting one
        page, which scales with the render work the newest records represent. A
        size-only gate cannot see the third one at all — a 177 KB archive whose
        newest record carries three 30 KB tool calls has a 90 K page — so measure
        all of them, and only then decide.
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
        work = sessions.first_screen_work(str(project), session_id, records=INITIAL_HISTORY_RECORDS,
                                          structural=True)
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
        self._navigation_timer.stop()
        self._pending_selection = None
        # Any new navigation request supersedes an archive still loading.
        self._session_load_generation += 1
        self._cancel_staged_restore()
        self._loader.cancel_pending()
        if self._deferred_cache_timer.isActive():
            self._deferred_cache_timer.start(900)
        request = self._session_load_generation
        if from_sidebar and session_id == w.session_id and project == w.project:
            # 点开的就是当前会话：只收掉状态栏提示。不再盖访问时间戳——
            # 「最近」按轮次结束时间排，点击不改变列表顺序。
            w._set_status("")
            return True
        runs = getattr(w, "session_runs", None)
        run = runs.find(project, session_id) if runs is not None else None
        if run is not None and (run.page is not None or run.running):
            committed = runs.restore(run, title)
            if committed and on_opened is not None:
                on_opened()
            return committed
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

            pending_cache = []
            predecoded_tools: dict[str, tuple[str, str]] = {}

            def load_in_background():
                try:
                    with sessions.defer_cache_writes(pending_cache):
                        metadata, conv = load_session(str(project), session_id)
                    # The token total walks the whole history with a regex; warm
                    # it here so the first switch does not pay that on the GUI
                    # thread while it computes the context ring.
                    if conv is not None:
                        conv.units()
                        conv.unit_breakdown()
                        conv._history_features()
                        try:
                            from codepulse.prompt import build_system_prompt, environment as prompt_env

                            prompt_env._system_name()
                            prompt_env._available_shells()
                            build_system_prompt()
                        except Exception:
                            pass
                        tail_start = history_window_start(
                            conv.history, len(conv.history), record_limit=INITIAL_VIEWPORT_RECORDS
                        )
                        for msg in conv.history[tail_start:]:
                            for res in msg.tool_results:
                                text = res.content
                                if text and (res.is_error or len(text) <= 30_000) and text.lstrip().startswith("{"):
                                    try:
                                        decoded = json.loads(text)
                                        if isinstance(decoded, dict) and "content" in decoded:
                                            predecoded_tools[res.tool_use_id] = (
                                                str(decoded["content"]),
                                                str(decoded.get("code") or "ok"),
                                            )
                                    except (ValueError, TypeError):
                                        pass
                    error = None
                except Exception as exc:
                    metadata = conv = None
                    error = exc
                if error is None and not self._closed:
                    self._request_extras[request] = (predecoded_tools, pending_cache)
                return metadata, conv, error

            def deliver(result):
                bridge.completed.emit((request, origin, project, session_id, title,
                                       from_sidebar, announce, on_opened, on_failure, *result))

            self._loader.submit(
                session_key(project, session_id),
                load_in_background,
                deliver,
            )
            self._sync_meta_warm_gate()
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

    def _enqueue_deferred_cache(self, pending: list) -> None:
        if not pending or self._closed:
            return
        with self._deferred_cache_lock:
            by_key = {(item[0], item[1]): item for item in self._deferred_cache_queue}
            for item in pending:
                by_key[(item[0], item[1])] = item
            self._deferred_cache_queue = list(by_key.values())
        self._deferred_cache_timer.start(900)

    def _flush_deferred_cache_async(self) -> None:
        if self._closed:
            return
        if self._staged_restore is not None or self._loader_busy() or self._navigation_timer.isActive():
            self._deferred_cache_timer.start(900)
            return
        with self._deferred_cache_lock:
            if not self._deferred_cache_queue or self._deferred_cache_active:
                return
            self._deferred_cache_active = True

        def worker():
            try:
                while not self._closed:
                    with self._deferred_cache_lock:
                        if not self._deferred_cache_queue:
                            self._deferred_cache_active = False
                            break
                        batch = list(self._deferred_cache_queue)
                        self._deferred_cache_queue.clear()
                    sessions.flush_deferred_cache_writes(batch)
            finally:
                with self._deferred_cache_lock:
                    self._deferred_cache_active = False

        threading.Thread(target=worker, name="codepulse-cache-flush", daemon=True).start()

    def _complete_background_load(self, payload):
        (request, origin, project, session_id, title, from_sidebar, announce, on_opened, on_failure,
         metadata, conv, error) = payload
        predecoded, pending_cache = self._request_extras.pop(request, ({}, []))
        w = self.window
        if (request != self._session_load_generation
                or w.project != origin[0] or w.session_id != origin[1]
                or w.conversation is not origin[2]
                or w.conversation.history is not origin[3]
                or (not w.busy and len(w.conversation.history) != origin[4])):
            self._sync_meta_warm_gate()
            return
        if error is not None:
            self._sync_meta_warm_gate()
            self._report_open_failure(error, on_failure)
            return
        self._start_staged_restore(payload, predecoded_tools=predecoded, pending_cache=pending_cache)
        self._sync_meta_warm_gate()

    def _cancel_staged_restore(self):
        self._render_timer.stop()
        job, self._staged_restore = self._staged_restore, None
        self._sync_meta_warm_gate()
        if job is not None:
            job["iterator"].close()
            job["page"]._restore_depth = 0
            job["page"].deleteLater()

    def _start_staged_restore(self, payload, *, predecoded_tools=None, pending_cache=None):
        """Prepare one bounded page offscreen, yielding between records.

        Publishing a smaller tail first exposes incomplete turns and a different
        scroll position, especially when that tail does not fill the viewport.
        Keep the current view until the entire first page is ready to commit.
        """
        w = self.window
        request, origin, project, session_id, *_ = payload
        metadata, conversation, _error = payload[-3:]
        state = self.session_states.get(session_key(project, session_id))
        if state is not None:
            start = min(state.history_start, max(0, len(conversation.history)-1))
        else:
            start = history_window_start(conversation.history, len(conversation.history),
                                         record_limit=INITIAL_VIEWPORT_RECORDS)
        page = None
        with _sliced_restore_guards(w):
            page = type(w.transcript)(w.stage)
            page.artifact_root = Path(project).resolve()
            page.hide()
            page.apply_appearance(w._appearance_preferences)
            self._size_initial_page(page)
            page.setUpdatesEnabled(False)
            page._restore_depth = 1
        scaling = scaling_controller()
        if scaling is not None and page is not None:
            scaling.refresh_subtree(page, fonts=True)
        self._staged_restore = {
            "payload": payload, "page": page, "state": state, "start": start,
            "theme": theme.current(), "pending_cache": pending_cache or [],
            "iterator": self._iter_prepare_history(
                start,
                transcript=page,
                conversation=conversation,
                fill_viewport=state is None,
                predecoded_tools=predecoded_tools,
            ),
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
        valid = not (request != self._session_load_generation
                     or w.project != origin[0] or w.session_id != origin[1]
                     or w.conversation is not origin[2]
                     or w.conversation.history is not origin[3]
                     or (not w.busy and len(w.conversation.history) != origin[4]))
        if not valid:
            self._cancel_staged_restore()
            return
        deadline = time.perf_counter() + .014
        try:
            with _sliced_restore_guards(w):
                while time.perf_counter() < deadline:
                    next(job["iterator"])
        except StopIteration as finished:
            job["start"] = finished.value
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
                page_cost(conversation, len(page.messages)),
                state.draft if state else "", dict(state.files) if state else {},
                dict(state.images) if state else {}, state.usage if state else (0, 0, 0, 0),
                last_input=state.last_input if state else None)
            pending_cache = job.get("pending_cache") or []
            self._staged_restore = None
            self._sync_meta_warm_gate()
            committed = self._commit_loaded_session(
                project, session_id, title, from_sidebar, metadata, conversation,
                announce=announce, cached=prepared)
            if committed:
                if on_opened is not None:
                    on_opened()
                if from_sidebar:
                    w._set_status("")
                if pending_cache:
                    self._enqueue_deferred_cache(pending_cache)
                if self._pending_meta_refresh:
                    QTimer.singleShot(0, self._flush_pending_meta_refresh)
            else:
                page.deleteLater()
            return
        except Exception as error:
            self._cancel_staged_restore()
            self._report_open_failure(error, on_failure)
            return
        self._render_timer.start(0)

    def _needs_session_list_refresh(self, project, session_id, *, discarded: bool, switched: bool) -> bool:
        w = self.window
        navigation = getattr(w, "sidebar_navigation", None)
        if discarded or navigation is None:
            return True
        if switched and navigation.scope.currentIndex() == 1:
            return True
        target = str(project)
        listing = w.sessions_box
        for row in range(listing.count()):
            item = listing.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == session_id and str(w._session_project(item)) == target:
                return False
        tree_list = getattr(navigation, "project_lists", {}).get(project)
        if tree_list is not None:
            for row in range(tree_list.count()):
                if tree_list.item(row).data(Qt.ItemDataRole.UserRole) == session_id:
                    return False
        recent = getattr(w, "recent_box", None)
        if recent is not None:
            for row in range(recent.count()):
                item = recent.item(row)
                if item.data(Qt.ItemDataRole.UserRole) == session_id and str(w._session_project(item)) == target:
                    return False
        return True

    def _commit_loaded_session(self, project, session_id, title, from_sidebar, metadata, conv, *, announce=True, cached=None):
        w = self.window
        w._flush_persistence()
        if w.session_controller.persistence_error is not None:
            try:
                w.session_controller.save()
            except (OSError, ValueError) as error:
                w._set_status(f"无法保存当前会话：{error}")
                return False
        discarded = False
        if w.session_id and (w.session_id != session_id or w.project != project):
            # 从一个还没开始对话的「新任务」跳到别的会话：那条空档案不必留。
            discarded = bool(w._discard_blank_session())
        state = self.session_states.get(session_key(project, session_id))
        if not from_sidebar:
            self._activate_page(conv, session_key(project, session_id), cached)
            w.conversation = conv
            w._turn_outcome = next((m.turn_status for m in reversed(conv.history) if m.role == 'assistant'), '')
            w._adopt_session(session_id)
            self._view_metadata = metadata
            # 模型是会话级的：这个会话上次用什么，打开就选回什么。
            w._select_session_model(metadata, refresh_ring=False)
            if cached is None:
                if state is not None:
                    self._history_conversation = conv
                    self._history_start = min(state.history_start, max(0, len(conv.history)-1))
                w._render_conversation()
            self._restore_session_state(
                state,
                rebuilt=cached is None or getattr(w.transcript, "_needs_state_replay", False),
                layout=False,
            )
            w.transcript._needs_state_replay = False
            w._set_chat_mode(bool(conv.history))
            if state is not None:
                self._restore_cached_scroll(state)
            elif cached is not None:
                self._restore_cached_scroll(cached)
            navigation = getattr(w, "sidebar_navigation", None)
            w._set_chat_title(navigation.title(metadata) if navigation is not None else metadata.title)
            if announce:
                w._set_status(f"已恢复会话 {session_id}")
            from codepulse.desktop.chat.desktop_clarification import show_question
            show_question(w)
            background = getattr(w, "background_board", None)
            if background is not None:
                background.refresh()
            return True
        # 「最近」是跨项目的：点了一条别的项目的会话，先切到那个项目再打开。
        # `_set_project` 内部会 new_chat()，所以这里不带任何当前状态过去。
        # 用 silent：否则会先闪一下空会话的欢迎页，目标会话紧接着才加载出来
        # （用户报的"每次切换对话整个界面闪一下"就是这么来的）。
        switched = project != w.project
        if switched:
            # 切项目前先保存当前会话的草稿与视图状态；`_set_project` 会替换
            # `w.project` 并清空输入框，等到 `_activate_page` 时旧会话草稿就丢了。
            self.remember_current_state()
            w._set_project(project, opened=True, silent=True, reveal_in_sidebar=False, for_session=True)
            if w.busy or w.project != project:
                w._set_status(f"无法打开会话：项目 {project} 切换失败")
                return False
        # 会话级 Hook：旧会话先收尾，新会话再以 SessionResume 开场。payload 各自
        # 在对应会话的标识生效时抓——SessionEnd 在切换前、SessionResume 在切换后。
        updates_enabled = w.stage.updatesEnabled()
        w.stage.setUpdatesEnabled(False)
        try:
            with _suspend_ui_filters(w):
                steps: list[tuple[HookEvent, dict]] = []
                if w._session_hooks_started and w.session_runs.current() is None:
                    steps.append((HookEvent.SESSION_END, w._hook_payload(HookEvent.SESSION_END)))
                w._cancel_message_edit()
                self._activate_page(conv, session_key(project, session_id), cached)
                w.conversation = conv
                w._adopt_session(session_id, synced=True)
                self._view_metadata = metadata
                # 模型是会话级的：这个会话上次用什么，打开就选回什么。
                w._select_session_model(metadata, refresh_ring=False)
                w._turn_outcome = next((m.turn_status for m in reversed(conv.history) if m.role == 'assistant'), '')
                if cached is None:
                    if state is not None:
                        self._history_conversation = conv
                        self._history_start = min(state.history_start, max(0, len(conv.history)-1))
                    w._render_conversation()
                self._restore_session_state(
                    state,
                    rebuilt=cached is None or getattr(w.transcript, "_needs_state_replay", False),
                    layout=False,
                )
                w.transcript._needs_state_replay = False
                steps.append((HookEvent.SESSION_RESUME, w._hook_payload(HookEvent.SESSION_RESUME)))
                w._session_hooks_started = True
                w._spawn_hook_chain(*steps)
                w._set_chat_mode(bool(conv.history))
                w._set_chat_title(title)
                w.input.setFocus()
                # 打开会话不盖时间戳：「最近」按轮次结束时间排，点开谁列表都不动。
                # 这里**不**碰 `navigation.expanded`：打开一条会话不是"展开这个空间"
                # 的手势。从「最近」区点了一条别的空间的会话时，替用户把上面的项目
                # 展开会把下面整段内容推走（用户反馈："点下面一条，上面的项目就自动
                # 打开了"）。空间的展开/收起只由项目行（`_toggle_project`）与显式切
                # 空间的动作（`select_project` / `new_chat_in_project`）决定。
                if self._needs_session_list_refresh(project, session_id, discarded=discarded, switched=switched):
                    w._refresh_sessions()
                    w._layout_stage()
                else:
                    self._sync_running_rows()
                    navigation = getattr(w, "sidebar_navigation", None)
                    if navigation is not None:
                        navigation.mark_active_session()
                if state is not None:
                    self._restore_cached_scroll(state)
                elif cached is not None:
                    self._restore_cached_scroll(cached)
        finally:
            w.stage.setUpdatesEnabled(updates_enabled)
        from codepulse.desktop.chat.desktop_clarification import show_question
        show_question(w)
        return True

    def _history_window_start(self, end, *, record_limit=HISTORY_PAGE_RECORDS):
        return history_window_start(self.window.conversation.history, end, record_limit=record_limit)

    def _tail_window_start(self, conversation, *, record_limit=INITIAL_HISTORY_RECORDS, end_index=None):
        """The newest window worth building, aligned to a turn boundary.

        Same opening cost as a normal first visit: a record/character budget can
        land inside a turn, so step back to the user row that owns the window —
        otherwise the first visible row is a tool result whose turn header is
        still "not loaded".
        """
        history = conversation.history
        limit = len(history) if end_index is None else min(end_index, len(history))
        return self._turn_start(history, history_window_start(
            history, limit, record_limit=record_limit))

    def begin_tail_page(self, transcript, conversation, *, record_limit=INITIAL_HISTORY_RECORDS,
                        end_index=None, on_ready=None):
        """Start building the newest window of `conversation` in short GUI slices.

        Opening a session already does this (`INITIAL_VIEWPORT_RECORDS` + slices),
        but the edit-retry fork used to replay the **entire** history into its
        page synchronously: 300 messages ≈ 7 s of the GUI thread, inside a call
        the user never sees progress for. A detached page has no reader looking
        at the top, so the tail window plus `earlier_count` is enough — the
        older prefix stays loadable once the page is activated.

        The window is then grown until it fills the viewport, exactly like a cold
        open (`_iter_prepare_history(fill_viewport=True)`). A page shorter than
        its viewport would otherwise render with a blank tail: paging is driven
        by visibility, and a hidden page never asks for more.

        Building costs ~20 ms per row and next to nothing else (an empty page
        measures 0.5 ms), so one 12-row page is ~230 ms of blocked GUI thread if
        done at once. Slices keep that under a frame or two each. Returns the
        history index the page starts at; `_settle_tail_restore()` finishes it
        early when the page is about to become visible.
        """
        # 上一个还没建完的 fork 页先补完：它属于另一个 run，不能留半成品。
        self._settle_tail_restore()
        start = self._tail_window_start(conversation, record_limit=record_limit, end_index=end_index)
        updates_enabled = transcript.updatesEnabled()
        # 尺寸必须先按最终聊天栏量一遍（与 `_start_staged_restore` 同一步）：
        # `fill_viewport` 是拿 `viewport().height()` 判断"够不够高"的，页面还没
        # 定尺寸时量到的是一条窄条，第一页就够高，激活后底部会留白。
        self._size_initial_page(transcript)
        previous_depth = transcript._restore_depth
        transcript.setUpdatesEnabled(False)
        transcript._restore_depth = 1
        self._tail_restore = {
            'page': transcript, 'conversation': conversation, 'start': start,
            'updates': updates_enabled, 'depth': previous_depth,
            'on_ready': on_ready,
            'iterator': self._iter_prepare_history(start, transcript=transcript,
                                                   conversation=conversation, fill_viewport=True,
                                                   end_index=end_index),
        }
        self._tail_timer.start(0)
        return start

    def _advance_tail_restore(self):
        job = self._tail_restore
        if job is None or self._closed:
            return
        deadline = time.perf_counter() + .014
        try:
            with _sliced_restore_guards(self.window):
                while time.perf_counter() < deadline:
                    next(job["iterator"])
        except StopIteration as finished:
            job["start"] = finished.value
            self._tail_restore = None
            self._finish_tail_restore(job)
            return
        except Exception:  # noqa: BLE001 - 页面可能已被丢弃，别再抛进事件循环
            self._tail_restore = None
            self._abort_tail_restore(job)
            return
        self._tail_timer.start(0)

    def _finish_tail_restore(self, job):
        page = job["page"]
        page._restore_depth = job["depth"]
        with page.restore_batch():
            pass
        if job["updates"]:
            page.setUpdatesEnabled(True)
        page.set_earlier_count(
            job["start"],
            earlier_turns=count_user_turns(job["conversation"].history, job["start"]),
        )
        # 扩页会让起点比初始值更小（一直往前补到铺满视口）；`history_start`
        # 必须跟着走，否则激活后"更早的消息"会漏掉中间那一段。
        ready = job.get("on_ready")
        if ready is not None:
            ready(job["start"])

    def _abort_tail_restore(self, job, *, notify=True):
        try:
            job["iterator"].close()
        except Exception:  # noqa: BLE001 - 生成器已结束或页面已销毁
            pass
        page = job["page"]
        try:
            page._restore_depth = job["depth"]
            if job["updates"]:
                page.setUpdatesEnabled(True)
        except RuntimeError:
            pass
        # 构建出错不等于调用方不要这一页了：fork 的 turn 还得跑，只是这一页
        # 可能不完整（事件仍会进 `run.pending`，恢复会话时重放）。
        ready = job.get("on_ready") if notify else None
        if ready is not None:
            ready(job["start"])

    def _cancel_tail_restore(self):
        job, self._tail_restore = self._tail_restore, None
        self._tail_timer.stop()
        if job is not None:
            self._abort_tail_restore(job, notify=False)

    def _settle_tail_restore(self, page=None):
        """Build any unfinished fork page to completion right now.

        `page` restricts the work to that transcript, so settling one page does
        not pay for another. Returns the page's start index, or None when there
        was nothing to settle (already finished, cancelled, or a different page).

        Call this before a sliced page becomes visible: while sliced it only
        holds part of the window, and showing it would make the page grow from
        the top in front of the reader.
        """
        job = self._tail_restore
        if job is None or (page is not None and job["page"] is not page):
            return None
        self._tail_timer.stop()
        self._tail_restore = None
        if not isValid(job["page"]):
            self._abort_tail_restore(job)
            return None
        try:
            try:
                while True:
                    next(job["iterator"])
            except StopIteration as finished:
                job["start"] = finished.value
        except Exception:  # noqa: BLE001
            self._abort_tail_restore(job)
            return None
        self._finish_tail_restore(job)
        return job["start"]

    def replay_tail_page(self, transcript, conversation, *, record_limit=INITIAL_HISTORY_RECORDS,
                         end_index=None):
        """Build the tail window synchronously (tests and callers that need it now)."""
        self.begin_tail_page(transcript, conversation, record_limit=record_limit, end_index=end_index)
        start = self._settle_tail_restore(page=transcript)
        return 0 if start is None else start

    def _load_earlier_messages(self):
        if self._history_conversation is not self.window.conversation or self._history_start <= 0:
            return
        if self._earlier_restore is not None:
            return
        # Keep the existing rows and disclosures. Only the older prefix is built
        # in short GUI slices, rather than replaying the entire growing page.
        self._cancel_staged_restore()
        w = self.window
        start = self._history_window_start(self._history_start)
        history = w.conversation.history
        while start > 0 and not (history[start].role == 'user' and not history[start].tool_results):
            start -= 1
        leading = 0
        for row in w.transcript.messages:
            if row.role == 'user' and row.history_index is not None:
                break
            leading += 1
        end = (w.transcript.messages[leading].history_index
               if leading < len(w.transcript.messages) else len(history))
        page = _StagedTranscriptPage(w.transcript)
        self._earlier_restore = {
            'target': w.transcript, 'conversation': w.conversation, 'start': start,
            'page': page, 'leading': leading,
            'iterator': self._iter_build_conversation(start, transcript=page,
                         conversation=w.conversation, end_index=end),
        }
        # 翻页不弹任何提示：往上翻本身就是"还要更早"，进度态只会挡住正文。
        # 分片构建仍然照旧（每片 6 ms），读者看到的是行陆续出现。
        self._earlier_timer.start(0)

    def _cancel_earlier_restore(self):
        self._earlier_timer.stop()
        job, self._earlier_restore = self._earlier_restore, None
        if job is not None:
            job['iterator'].close()
            job['page'].deleteLater()

    def _advance_earlier_restore(self):
        job = self._earlier_restore
        if job is None:
            return
        w = self.window
        if (self._closed or w.transcript is not job['target']
                or w.conversation is not job['conversation']):
            self._cancel_earlier_restore()
            return
        # A theme reveal owns a fixed pair of frames; don't insert rows during
        # the animation or compete with its frame budget.
        if getattr(w, '_theme_reveal', None) is not None:
            self._earlier_timer.start(32)
            return
        # 读者正在滚（滚轮缓动/拖滚动条）或手指按着拖画布时让路：一页消息
        # 每条 ~20ms，插在这几帧里就是"滑到顶部卡一下"。松手后 8ms 立刻续上。
        transcript = getattr(w, 'transcript', None)
        scrolling = transcript is not None and getattr(transcript, 'is_scrolling', None)
        if callable(scrolling) and scrolling():
            self._earlier_timer.start(48)
            return
        if QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            self._earlier_timer.start(48)
            return
        deadline = time.perf_counter() + .006
        try:
            while time.perf_counter() < deadline:
                next(job['iterator'])
        except StopIteration:
            page = job['page']
            # Do not relayout the temporary staged page first:
            # prepend_history inserts rows already parented to target.content
            # and runs _relayout_rows(changed=incoming, adopt_width=True) once.
            self._earlier_restore = None
            self._history_start = job['start']
            w.transcript.set_earlier_count(
                job['start'],
                earlier_turns=count_user_turns(w.conversation.history, job['start']),
            )
            w.transcript.prepend_history(page, replace_leading=job['leading'])
            return
        except Exception:
            self._cancel_earlier_restore()
            logging.getLogger(__name__).exception('历史消息加载失败')
            return
        self._earlier_timer.start(8)

    def _render_conversation(self, *, start_index=None, preserve_scroll=False):
        self._cancel_earlier_restore()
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
            self._history_start = self._build_conversation(
                start_index, fill_viewport=not preserve_scroll and restored_state is None
                and session_key(w.project, w.session_id) not in self.session_states)
            self.window._layout_stage()
            w.transcript.set_earlier_count(
                self._history_start,
                earlier_turns=count_user_turns(w.conversation.history, self._history_start),
            )
        if restored_state is not None:
            self._restore_session_state(restored_state, rebuilt=True)
        else:
            # 重建会把整条对话连行一起清掉；已提交待读取的补充要重新挂回末尾。
            w._sync_pending_messages()
        self._view_history_version = history_version(w.conversation)
        if w.session_id is not None:
            try:
                self._view_archive_version = archive_version(w.project, w.session_id)
            except (OSError, ValueError):
                self._view_archive_version = None

    def _size_initial_page(self, page):
        """Measure hidden history in the final chat lane, not the welcome layout."""
        w = self.window
        width = max(1, w.stage.width())
        height = max(1, w.stage.height() - w.compose_layout.sizeHint().height() - 12)
        page.setGeometry(0, 0, width, height)
        lane = w.compose_group.geometry()
        vbar = page.verticalScrollBar()
        scrollbar = 0 if getattr(vbar, "_overlay", False) else vbar.sizeHint().width()
        page.set_reading_inset(lane.left(), width - lane.left() - lane.width() - scrollbar)

    @staticmethod
    def _turn_start(history, start):
        # Tool requests/results and mid-turn continuations are part of the same
        # turn, not independent chat rows.
        while start > 0 and not (is_user_turn_record(history[start])
                                 and not is_turn_continuation_user(history, start)):
            start -= 1
        return start

    def _iter_prepare_history(self, start, *, transcript, conversation, fill_viewport, end_index=None,
                              predecoded_tools=None):
        """Prepare complete turns and enough visible rows before the first paint.

        A record/character budget alone can yield a single collapsed tool group.
        Extend that page while hidden until it fills the actual reading viewport
        or reaches the archive beginning. Older, offscreen history stays paged.

        `end_index` pins the page to a snapshot of the archive. Slicing a page
        that is being built for a running turn needs it: the turn appends its own
        records while the slices run, and without the pin the first viewport
        would swallow the prompt the caller is about to draw itself.
        """
        history = conversation.history
        limit = len(history) if end_index is None else min(end_index, len(history))
        if fill_viewport and start < limit:
            start = self._turn_start(history, start)
        built_start = None
        while True:
            if built_start is None:
                yield from self._iter_build_conversation(
                    start,
                    transcript=transcript,
                    conversation=conversation,
                    end_index=limit,
                    predecoded_tools=predecoded_tools,
                )
                built_start = start
            elif start < built_start:
                stage = _StagedTranscriptPage(transcript)
                yield from self._iter_build_conversation(
                    start,
                    transcript=stage,
                    conversation=conversation,
                    end_index=built_start,
                    predecoded_tools=predecoded_tools,
                )
                transcript.set_earlier_count(start, earlier_turns=count_user_turns(history, start))
                transcript.prepend_history(stage)
                built_start = start
            if not fill_viewport or start == 0:
                return start
            scaling = scaling_controller()
            if scaling is not None and scaling.busy:
                scaling.refresh_subtree(transcript.content, fonts=True)
            self._size_initial_page(transcript)
            for message in transcript.messages:
                if message.isHidden():
                    message.show()
            transcript._relayout_rows(force=True)
            if transcript.rows.minimumSize().height() > transcript.viewport().height():
                transcript._prepared_laid_out_width = transcript._laid_out_width
                return start
            transcript._prepared_laid_out_width = None
            start = self._turn_start(history, history_window_start(
                history, start, record_limit=INITIAL_VIEWPORT_RECORDS))

    def _build_conversation(self, start_index=0, *, fill_viewport=False):
        iterator = self._iter_prepare_history(start_index, transcript=self.window.transcript,
                                             conversation=self.window.conversation,
                                             fill_viewport=fill_viewport)
        while True:
            try:
                next(iterator)
            except StopIteration as finished:
                return finished.value

    def _iter_build_conversation(self, start_index=0, *, transcript=None, conversation=None, end_index=None,
                                 predecoded_tools=None):
        w = self.window
        transcript = w.transcript if transcript is None else transcript
        conversation = w.conversation if conversation is None else conversation
        transcript.clear()
        decoded_cache = predecoded_tools if predecoded_tools is not None else {}
        records = {}
        turn_head = None
        assistant_row = None
        assistant_body_parts = []
        assistant_visible_chars = 0
        turn_started = None
        turn_ended = None
        needs_input = False
        turn_error = ''
        failed = stopped = False
        earlier_calls = None

        def flush_segment_body(row):
            if row is None:
                return
            row.stream.replaying_history = False
            if assistant_body_parts:
                full_body = "".join(assistant_body_parts)
                if assistant_visible_chars < len(full_body):
                    row.set_body_preview(full_body)

        def seal_history_segment():
            if assistant_row is None:
                return
            flush_segment_body(assistant_row)
            assistant_row.stream.finish()
            assistant_row.suppress_footer = True
            assistant_row._refresh_footer()
            if assistant_row.activity is not None:
                assistant_row.activity.phase_label.hide()

        def finish_turn():
            if turn_head is None:
                return
            flush_segment_body(assistant_row)
            elapsed = max(0, turn_ended - turn_started) if turn_started is not None and turn_ended is not None else 0
            segments = [turn_head, *turn_head.turn_segments]
            tail = assistant_row if assistant_row in segments else segments[-1]
            for seg in segments:
                seg.stream.replaying_history = False
                seg.suppress_footer = seg is not tail
                if seg.activity is not None:
                    seg.activity.finish(error=turn_error or ('请求失败' if failed else ''),
                                        stopped=stopped, elapsed_seconds=elapsed, needs_input=needs_input)
                    # 验收记录和实时路径落在同一个位置：过程区末尾的旁注，不是正文的一段。
                    # 它要等这一轮的工具都还原完才加，否则会排在失败行前面。
                    notice = getattr(seg, '_history_notice', '')
                    if notice:
                        seg.activity.add_notice(notice)
                        seg._history_notice = ''
                seg._refresh_footer()

        history = conversation.history
        stop_index = len(history) if end_index is None else end_index
        defer_before = (stop_index - 14) if (end_index is None and stop_index - start_index > 18) else start_index
        for index in range(start_index, stop_index):
            defer_row = index < defer_before
            message = history[index]
            if message.turn_status == 'steering_pending':
                continue
            if is_user_turn_record(message):
                clarification_reply = is_clarification_reply_record(history, index)
                continuation_user = bool(getattr(message, 'steering_id', '')) or clarification_reply
                if turn_head is not None and continuation_user:
                    seal_history_segment()
                    needs_input = False
                    assistant_row = None
                    assistant_body_parts = []
                    assistant_visible_chars = 0
                else:
                    finish_turn()
                    needs_input = False
                    turn_error = ''
                    failed = stopped = False
                    turn_head = None
                    assistant_row = None
                    assistant_body_parts = []
                    assistant_visible_chars = 0
                    turn_started = message.created_at
                    turn_ended = None
                    records.clear()
                # 执行中的补充与追问回复在页脚上不重复展示时间/编辑/复制，
                # 仅保留首次发起该轮对话的用户消息页脚；其中追问回复不单独计入右侧导航条。
                row = transcript.start_message("user", message.content[:ASSISTANT_PREVIEW_CHARS], created_at=message.created_at,
                                          history_index=index, historical=True, suppress_footer=continuation_user,
                                          clarification_reply=clarification_reply, defer_body=defer_row)
                if len(message.content) > ASSISTANT_PREVIEW_CHARS:
                    row.set_body_preview(message.content)
                from codepulse.desktop.chat.desktop_attachments import extract_attached_file_paths
                row.set_images(message.images)
                row.set_files(extract_attached_file_paths(message.attachment_context))
            elif message.role == "assistant":
                from codepulse.agent import CANCELLED_NOTICE, ERROR_NOTICE
                cancelled_notices = {CANCELLED_NOTICE, "本轮已取消，已保留当前对话历史。"}
                needs_input = message.turn_status == 'needs_input'
                failed = failed or message.turn_status == 'failed' or message.content == ERROR_NOTICE
                stopped = stopped or message.turn_status == 'cancelled' or message.content in cancelled_notices
                turn_error = message.turn_error or turn_error
                turn_ended = message.created_at or turn_ended
                if assistant_row is None:
                    if turn_head is None:
                        assistant_row = transcript.start_message("assistant", "", created_at=message.created_at,
                                                            historical=True, defer_body=defer_row)
                        turn_head = assistant_row
                        assistant_row.add_activity()
                    else:
                        assistant_row = transcript.start_message("assistant", "", created_at=message.created_at,
                                                            historical=True, supersede=False,
                                                            continuation=True, turn_head=turn_head, defer_body=defer_row)
                        act = assistant_row.add_activity()
                        act.suppress_header = True
                    assistant_row.stream.begin_history()
                    assistant_body_parts = []
                    assistant_visible_chars = 0
                if message.thinking_blocks and w.show_thinking:
                    for block in message.thinking_blocks:
                        assistant_row.activity.add_reasoning(block.thinking, preview_limit=ASSISTANT_PREVIEW_CHARS)
                # Tool boundaries seal public progress into the timeline;
                # the final response remains in the independent answer body.
                if message.content and message.content != ERROR_NOTICE and message.content not in cancelled_notices:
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
                if message.completion_report:
                    from codepulse.verification import completion_notice
                    # 攒到回合末尾再加：这里还没还原这一轮的工具行，直接插会顶到失败行前面。
                    assistant_row._history_notice = completion_notice(message.completion_report)
            for call in message.tool_uses:
                arguments = call.input if isinstance(call.input, dict) else {}
                transcript.tool_event(ToolEvent(call.tool_use_id, call.name, arguments, ToolPhase.REQUESTED))
                records[call.tool_use_id] = (transcript.activity(), call)
                yield index
            if message.tool_uses:
                assistant_body_parts = []
                assistant_visible_chars = 0
            for result in message.tool_results:
                pending = records.get(result.tool_use_id)
                if pending is None:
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
                    arguments = call.input if isinstance(call.input, dict) else {}
                    transcript.tool_event(ToolEvent(call.tool_use_id, call.name, arguments, ToolPhase.REQUESTED))
                    assistant_row = transcript.current
                    pending = records[result.tool_use_id] = (transcript.activity(), call)
                activity, call = pending
                cached_pair = decoded_cache.get(result.tool_use_id)
                if cached_pair is not None:
                    content, code = cached_pair
                else:
                    content = result.content
                    code = 'ok'
                    if content and (result.is_error or len(content) <= 30_000) and content.lstrip().startswith("{"):
                        try:
                            decoded = json.loads(content)
                            if isinstance(decoded, dict) and "content" in decoded:
                                content = str(decoded["content"])
                                code = str(decoded.get('code') or 'ok')
                        except (ValueError, TypeError):
                            pass
                arguments = call.input if isinstance(call.input, dict) else {}
                restored = Result(content, result.is_error, code, image=result.image)
                status = result.execution_status
                if not status and code != 'ok':
                    # Older sessions lack local status metadata. Reuse the
                    # journal's rule, with this workspace's actual tool registry.
                    from codepulse.execution import result_status
                    status = result_status(restored, w.skills_registry.is_read_only(call.name)
                                           and not call.name.startswith('mcp__'))
                activity.tool_event(ToolEvent(result.tool_use_id, call.name, arguments,
                                              ToolPhase.END, restored, status))
                yield index
            yield index
        finish_turn()
        transcript.set_earlier_count(
            start_index,
            earlier_turns=count_user_turns(history, start_index),
        )
