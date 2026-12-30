"""Qt conversation adapter: renders events and history.

Session business state belongs to SessionController; this adapter only reads
and updates its explicit window view. The window keeps small callback forwarders
so existing shortcuts and integrations retain their entry points.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import replace
import json
import logging
import queue
import threading
import time
import weakref
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QSignalBlocker, Signal, Slot
from PySide6.QtGui import QTextCursor

from codepulse.desktop.chat.desktop_document_attachments import snapshot_files
from codepulse.desktop import desktop_events as events
from codepulse.desktop.theme import desktop_theme as theme
from codepulse import sessions
from codepulse.agent.contracts import CANCELLED_NOTICE, ToolPhase
from codepulse.desktop.chat.desktop_session_cache import (
    ComposerDraft, SessionPage, SessionPageCache, SessionState, archive_version, history_version, page_cost, session_key,
)
from codepulse.desktop.chat.desktop_session_loader import LatestSessionLoader
from codepulse.desktop.theme.desktop_scaling import controller as scaling_controller
from codepulse.history_window import (
    ASSISTANT_PREVIEW_CHARS as ASSISTANT_PREVIEW_CHARS,
    HISTORY_PAGE_CHARS,
    HISTORY_PAGE_RECORDS as HISTORY_PAGE_RECORDS,
    INITIAL_HISTORY_RECORDS as INITIAL_HISTORY_RECORDS,
    history_window_start,
)
from codepulse.sessions import (
    delete_session as delete_session,
    export_session as export_session,
    get_session_file_path as get_session_file_path,
    list_sessions as list_sessions,
    load_session,
    rename_session as rename_session,
)

_LOG = logging.getLogger(__name__)

_TURN_WINDOW_FLAGS: tuple[str, ...] = (
    "_turn_stage", "_last_error", "_stopped", "_input_locked",
    "_session_hooks_started", "_session_ended", "_turn_attachment_context",
    "_overview_tool_calls", "_overview_plan", "_overview_last_elapsed_sec",
    "_session_telemetry",
)
_TURN_RESET_DEFAULTS: tuple[tuple[str, object], ...] = (
    ("_turn_stage", ""), ("_last_error", ""), ("_stopped", False),
    ("_input_locked", False), ("_turn_attachment_context", ""),
)
_SKILL_WINDOW_ATTRS: tuple[str, ...] = (
    "active_skills", "skills_catalog", "skills_registry", "skill_tools", "skill_executor",
)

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


from codepulse.desktop.chat.desktop_conversations_restore import _ConversationRestoreMixin
from codepulse.desktop.chat.desktop_conversations_sessions import _ConversationSessionsMixin


class DesktopConversationView(_ConversationSessionsMixin, _ConversationRestoreMixin):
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
        self._user_activity_generation = 0
        self._session_load_bridge = _SessionLoadBridge(self, window)
        self.session_cache = SessionPageCache()
        self._view_conversation = None
        self._view_key = None
        self._view_metadata = None
        self._view_archive_version = None
        self._view_history_version = None
        self.session_states = OrderedDict()
        # Keep only unsent composer content when heavyweight runtime state expires.
        self._evicted_drafts = {}
        self._max_session_states = 48
        self._loader = LatestSessionLoader()
        self._navigation_timer = QTimer(self._session_load_bridge)
        self._navigation_timer.setSingleShot(True)
        # Coalesce bursts before dispatching to the worker, without spending a
        # full frame waiting on each individual sidebar click.
        self._navigation_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._navigation_timer.setInterval(5)
        self._navigation_timer.timeout.connect(self._open_queued_selection)
        self._pending_selection = None
        self._staged_restore = None
        self._closed = False
        self._render_timer = QTimer(self._session_load_bridge)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._advance_staged_restore)
        self._earlier_restore = None
        self._earlier_timer = QTimer(self._session_load_bridge)
        self._earlier_timer.setTimerType(Qt.TimerType.PreciseTimer)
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
        self._project_metas_cache: dict[Path, list] = {}
        self._reuse_idle_projects_once: bool = False
        self._turn_end_refresh_timer = QTimer(self._session_load_bridge)
        self._turn_end_refresh_timer.setSingleShot(True)
        self._turn_end_refresh_timer.setInterval(80)
        self._turn_end_refresh_timer.timeout.connect(self._flush_turn_end_refresh)
        self._turn_end_refresh_ticks = 0

    def close(self):
        self._closed = True
        self._session_load_generation += 1
        self._navigation_timer.stop()
        self._deferred_cache_timer.stop()
        self._turn_end_refresh_timer.stop()
        self._pending_selection = None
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
        self._evicted_drafts.clear()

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
                timeline = activity.timeline
                group = activity._history_expanded
                batches = timeline.expanded_ids() if timeline else None
                activity_disclosures.append((index, group, thoughts, batches))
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
                _LOG.debug("读取检查点指纹失败", exc_info=True)
        self.session_states[key] = SessionState(
            key, version, controller.runtime, self._history_start,
            w.transcript.verticalScrollBar().value(), w.transcript.follow_bottom,
            w.input.toPlainText(), snapshot_files(w._attached_files), dict(w._attached_images),
            (w.total_input_tokens, w.total_output_tokens, w.cache_read_tokens, w.cache_write_tokens),
            {name: getattr(w, name) for name in _TURN_WINDOW_FLAGS if hasattr(w, name)},
            {name: getattr(w, name) for name in _SKILL_WINDOW_ATTRS if hasattr(w, name)},
            tuple(expanded), signature,
            ring.used if ring is not None and getattr(ring, "conversation_signature", None) == signature else None,
            conversation.usage_anchor(),
            (w.input.textCursor().position(), w.input.textCursor().anchor()), checkpoint,
            activity_disclosures=tuple(activity_disclosures), pending_messages=tuple(w._pending_prompt_queue),
            last_input=getattr(w, "last_input_tokens", None),
            telemetry=getattr(w, "_session_telemetry", None))
        self.session_states.move_to_end(key)
        if len(self.session_states) > self._max_session_states:
            for candidate_key in list(self.session_states):
                if len(self.session_states) <= self._max_session_states:
                    break
                if candidate_key == key:
                    continue
                runs = getattr(w, "session_runs", None)
                active_run = runs.find(*candidate_key) if runs is not None else None
                if not self.session_states[candidate_key].pending_messages and active_run is None:
                    evicted = self.session_states.pop(candidate_key)
                    if evicted.draft or evicted.files or evicted.images or getattr(evicted.files, "pending", None):
                        self._evicted_drafts[candidate_key] = ComposerDraft(
                            evicted.draft, evicted.files, evicted.images, evicted.cursor)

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
        valid = stats_valid = False
        if state is not None:
            try:
                version = archive_version(*state.key)
                valid = bool(state.archive_version) and (version[0], version[2]) == (
                    state.archive_version[0], state.archive_version[2])
                # Sidecar changes invalidate statistics, not runtime bindings.
                stats_valid = valid and version[3:] == state.archive_version[3:]
            except (OSError, ValueError):
                pass
        if valid:
            w.session_controller.restore_runtime(state.runtime)
            w.conversation.restore_usage_anchor(state.token_anchor)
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
                target_cfg = (
                    w.providers[min(max(w.provider_index, 0), len(w.providers) - 1)]
                    if getattr(w, "providers", None)
                    else None
                )
                cfg_changed = getattr(w.skill_executor, "config", None) != target_cfg
                w.skill_executor.config = target_cfg
                if prev_skills[0] is not w.skills_catalog or prev_skills[1] is not w.skill_executor or cfg_changed:
                    w._reload_skill_commands()
            for name, value in state.flags.items():
                setattr(w, name, value)
        else:
            for name, value in _TURN_RESET_DEFAULTS:
                setattr(w, name, value)
            w._overview_tool_calls = []
            w._overview_plan = None
            w._overview_last_elapsed_sec = 0.0
            if w.conversation.history:
                from codepulse.agent.contracts import CANCELLED_NOTICE, ERROR_NOTICE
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
        draft = state
        if w.session_id:
            saved = self._evicted_drafts.pop(session_key(w.project, w.session_id), None)
            if draft is None:
                draft = saved
        if draft is not None:
            with QSignalBlocker(w.input):
                w.input.setPlainText(draft.draft)
                cursor = w.input.textCursor()
                limit = w.input.document().characterCount()-1
                cursor.setPosition(min(draft.cursor[1], limit))
                cursor.setPosition(min(draft.cursor[0], limit), QTextCursor.MoveMode.KeepAnchor)
                w.input.setTextCursor(cursor)
            w._attached_files = snapshot_files(draft.files)
            w._document_imports.resumed()
            w._attached_images = dict(draft.images)
        if state is not None:
            (w.total_input_tokens, w.total_output_tokens,
             w.cache_read_tokens, w.cache_write_tokens) = state.usage if stats_valid else _archived_usage(w)
            w.last_input_tokens = state.last_input if stats_valid else _archived_last_input(w)
            if stats_valid and getattr(state, "telemetry", None) is not None:
                w._session_telemetry = state.telemetry
            else:
                self._hydrate_archived_telemetry()
            w._refresh_attachments()
            if (valid and rebuilt) or layout:
                transcript = w.transcript
                updates_enabled = transcript.updatesEnabled() if hasattr(transcript, "updatesEnabled") else False
                if updates_enabled:
                    transcript.setUpdatesEnabled(False)
                try:
                    if valid and rebuilt:
                        transcript._restore_depth += 1
                        try:
                            for index, process, tools, full in state.expanded_rows:
                                if index >= len(transcript.messages):
                                    continue
                                row = transcript.messages[index]
                                if full:
                                    row.expand_body()
                                if row.activity is not None:
                                    if process and row.activity.process_content.isHidden():
                                        row.activity._history_expanded = True
                                        row.activity.set_activities_expanded(True)
                                    for key in tools:
                                        if key in row.activity.records:
                                            row.activity.records[key].toggle.setChecked(True)
                            for index, group, thoughts, batches in state.activity_disclosures:
                                if index >= len(transcript.messages):
                                    continue
                                activity = transcript.messages[index].activity
                                if activity is None:
                                    continue
                                if activity._history_expanded != group:
                                    activity._toggle_history()
                                if batches is not None and activity.timeline:
                                    activity.timeline.restore_expanded(batches)
                                for i, thought in enumerate(activity._thought_rows.values()):
                                    thought.toggle.setChecked(i in thoughts)
                        finally:
                            transcript._restore_depth -= 1
                    if layout:
                        w._layout_stage()
                    rows = getattr(transcript, "rows", None)
                    if rows is not None:
                        rows.invalidate()
                        rows.activate()
                    sync_size = getattr(transcript, "_sync_content_size", None)
                    if callable(sync_size):
                        sync_size()
                    if layout:
                        self._restore_cached_scroll(state)
                finally:
                    if updates_enabled:
                        transcript.setUpdatesEnabled(True)
        else:
            # 首次打开该会话（含侧栏分阶段恢复 cached=prepared）：必须清空上一会话
            # 遗留在共用输入框里的草稿文本与图片/文件附件，避免串台。
            if draft is None:
                with QSignalBlocker(w.input):
                    w.input.clear()
                w._attached_files = {}
                w._attached_images.clear()
            w._popped_image_keys.clear()
            (w.total_input_tokens, w.total_output_tokens,
             w.cache_read_tokens, w.cache_write_tokens) = _archived_usage(w)
            w.last_input_tokens = _archived_last_input(w)
            w._overview_tool_calls = []
            w._overview_plan = None
            w._overview_last_elapsed_sec = 0.0
            self._hydrate_archived_telemetry()
            w._refresh_attachments()
        self._seed_restored_anchor_window(w.conversation, getattr(self, "_view_metadata", None))
        ring = getattr(w, "context_ring", None)
        if ring is not None:
            used = state.context_used if valid and state.context_signature == self._context_signature(w.conversation) else None
            ring.refresh(used=used, defer_overhead=True)
        refresh_meter = getattr(w, "_refresh_speed_meter", None)
        if callable(refresh_meter):
            refresh_meter()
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
        metadata = self._view_metadata
        model = str(getattr(metadata, "model", "") or "")
        provider = str(getattr(metadata, "provider", "") or "")
        controller = getattr(w, "session_controller", None)
        writer = getattr(controller, "writer", None) if (
            controller is not None and controller.conversation is conversation
        ) else None
        if writer is not None and getattr(writer, "model", ""):
            model = str(writer.model)
            provider = str(getattr(writer, "provider", "") or "")
        elif not model and conversation is w.conversation:
            turn_cfg = getattr(w, "_turn_provider_config", None)
            if getattr(turn_cfg, "model", ""):
                model = str(turn_cfg.model)
                provider = str(getattr(turn_cfg, "name", "") or "")
        if metadata is None:
            metadata = sessions.SessionMeta(
                key[1], w.chat_title.toolTip() or w.chat_title.text(), 0,
                len(conversation.history), model, provider, size)
        elif model and (metadata.model != model or metadata.provider != provider):
            metadata = replace(metadata, model=model, provider=provider)
        page = SessionPage(
            key, conversation, w.transcript, metadata, version, history_version(conversation),
            self._history_start, w.transcript.verticalScrollBar().value(), w.transcript.follow_bottom,
            theme.current(), page_cost(conversation, len(w.transcript.messages)),
            w.input.toPlainText(), dict(w._attached_files), dict(w._attached_images),
            (w.total_input_tokens, w.total_output_tokens, w.cache_read_tokens, w.cache_write_tokens),
            last_input=getattr(w, "last_input_tokens", None),
            telemetry=getattr(w, "_session_telemetry", None))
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
        sync_retry = getattr(w, "_sync_retry_notice", None)
        if callable(sync_retry):
            transcript.failureStateChanged.connect(sync_retry)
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
            dispose_fn = getattr(previous, "dispose_resources", None)
            if callable(dispose_fn):
                dispose_fn()
            else:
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
                history=conversation.history,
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
            w._attached_files = {}
            w._attached_images.clear()
            (w.total_input_tokens, w.total_output_tokens,
             w.cache_read_tokens, w.cache_write_tokens) = _archived_usage(w, conversation)
            w.last_input_tokens = _archived_last_input(w, conversation)
            w._refresh_attachments()
        w._sync_retry_notice(reset_dismissed=True)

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
            sidebar = w.navigation_sidebar
            if sidebar.is_collapsed() if hasattr(sidebar, "is_collapsed") else sidebar.isHidden():
                w._set_sidebar_visible(True)
            if w.sessions_box.count():
                w._set_status("在左侧空间中选择要恢复的会话", timeout_ms=3600)
                w.sessions_box.setFocus()
            else:
                w._set_status("当前项目还没有历史会话", timeout_ms=3600)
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
                self.schedule_turn_end_refresh()
            timer = getattr(w, "_drain_timer", None)
            if timer is not None and not getattr(w, "_closing", False):
                runs = getattr(w, "session_runs", None)
                has_backlog = (not w.messages.empty()) or bool(runs is not None and runs.replay)
                if has_backlog:
                    timer.start(8)
                elif w.busy or (runs is not None and runs._any_running()):
                    timer.start(30)
                else:
                    timer.stop()

    # 轮次结束后等正文收尾动效走完，最多再等这么多个tick；到顶就照常刷新，
    # 不让一个卡住的流把「最近」的重排永远压着。
    TURN_END_REFRESH_MAX_TICKS = 150

    def schedule_turn_end_refresh(self):
        """一轮结束后排一次侧栏刷新：「最近」按轮次结束时刻排，这一下只是重排。

        但它不必和回复收尾挤在同一帧：存档多的项目里这是整轮结束后最长的一次同步
        停顿，放在逐字揭示还在走的时候，看到的就是动效刚起步卡一下。等正文不再有
        待揭示的内容再刷；刷新本身只重扫本进程正在写的项目，空闲项目沿用上次清单。
        """
        self._turn_end_refresh_ticks = 0
        self._turn_end_refresh_timer.start()

    def _flush_turn_end_refresh(self):
        w = self.window
        if self._closed or getattr(w, "_closing", False):
            return
        self._turn_end_refresh_ticks += 1
        row = getattr(w.transcript, "current", None)
        stream = getattr(row, "stream", None) if row is not None else None
        if (
            self._turn_end_refresh_ticks < self.TURN_END_REFRESH_MAX_TICKS
            and stream is not None
            and getattr(stream, "finishing", False)
            and stream.pending()
        ):
            self._turn_end_refresh_timer.start()
            return
        self._reuse_idle_projects_once = True
        try:
            w._refresh_sessions()
        finally:
            self._reuse_idle_projects_once = False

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
            self._dispatch_drained_item(item, runs)

    def _dispatch_drained_item(self, item, runs):
        w = self.window
        if isinstance(item, events.PreviewRequested):
            if not item.future.done():
                try:
                    w.file_workspace.open_preview(item)
                except Exception as exc:
                    item.reject('preview_unavailable', f'无法打开右侧预览：{exc}')
        elif isinstance(item, events.CommandOutput):
            w._command_output(item.text, item.is_error)
        elif isinstance(item, events.CommandIntent):
            self._dispatch_command_intent(item)
        elif isinstance(item, events.PromptGateDone):
            w._finish_prompt_gate(item.decision)
        elif isinstance(item, events.Usage):
            w.total_input_tokens += item.input_tokens
            w.total_output_tokens += item.output_tokens
            w._refresh_usage()
        elif isinstance(item, events.InputLock):
            w._input_locked = bool(item.locked)
            w._input_changed()
        elif isinstance(item, events.AssistantMessage):
            self._handle_assistant_message_item(item)
        elif isinstance(item, events.TaskNotice):
            label = f"（{item.name}）" if item.name else ""
            note = f" {item.note}" if getattr(item, "note", "") else ""
            w._notice(f"后台任务 {item.task_id}{label} 已完成，结果会在下一轮请求中带给你。{note}")
        elif isinstance(item, events.TeamReport):
            w._queue_team_message(item.text)
        elif isinstance(item, events.Stage):
            activity = w.transcript.activity()
            if getattr(activity, "presentation", None) and item.text in {"正在连接模型", "正在连接工具服务"}:
                w._stage(item.text)
            else:
                w._stage_status(item.text)
        elif isinstance(item, events.TurnStateSync):
            self._handle_turn_state_sync(item)
        elif isinstance(item, events.ModelEvent):
            self._handle_model_event(item.event)
        elif isinstance(item, events.PermissionNeeded):
            w._stage("等待你的授权")
            if w.transcript.current is not None:
                w.transcript.current.stream.flush()
            activity = w.transcript.activity()
            if activity is not None:
                activity.waiting(item.request.tool_name)
            w._show_permission(item.request, item.future, item.loop)
        elif isinstance(item, (events.Failure, events.Cancelled)):
            self._handle_terminal_error_or_cancel(item)
        elif isinstance(item, events.Finished):
            self._handle_finished_item(runs)

    def _dispatch_command_intent(self, item):
        w = self.window
        if item.action is events.Action.MODE:
            w._apply_permission_mode(item.value)
        elif item.action is events.Action.CLEAR:
            w.new_chat()
            w._set_status("已开始新会话；旧会话仍保留在左侧空间。", timeout_ms=4200)
        elif item.action is events.Action.QUIT:
            w.close()
        elif item.action is events.Action.RESUME:
            w._resume_from_command(item.value)
        elif item.action is events.Action.SEND:
            w._submit(item.extra)
        elif item.action is events.Action.EXTENSION:
            w._command_extension(item.value, item.extra)
        elif item.action is events.Action.COMPACT:
            w._start_compact()

    def _handle_assistant_message_item(self, item):
        w = self.window
        w.conversation.add_assistant(item.text)
        if w.session_id is None:
            w.session_id = w.context_runtime.session_id
        if not getattr(w, "showing_chat", True):
            w._set_chat_mode(True)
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
                    _LOG.warning("后台保存外挂助手消息失败", exc_info=True)

            w._enqueue_persist(_save_message_turn)
        w._refresh_sessions()

    def _handle_turn_state_sync(self, item):
        w = self.window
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

    def _handle_steered_user_message(self, event):
        w = self.window
        # 同一条补充只切一次段。事件被重放（重连、队列回放）时再切一次，
        # 会把刚起的那一段也封掉，对话里就多出一条空消息。
        _steering = getattr(event, 'steering_id', '')
        if _steering and _steering in w._steering_segments:
            return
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
            _row = next((row for row in w.transcript.messages
                         if row.role == 'user' and getattr(row, 'history_index', None) == _index), None)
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
            w.transcript.current = _segment
            if _segment.activity is not None:
                _segment.activity.begin_waiting()
                _segment.activity.status("正在处理补充要求。")
            else:
                w.transcript.start_activity(w._turn_started, continuation=_head is not None)
        elif _cut_early:
            w.transcript.current = _live
        else:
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
                w.transcript.start_message_before(_anchor, 'assistant', supersede=False, continuation=_cont, turn_head=_head)
            w.transcript.start_activity(w._turn_started, continuation=_cont)

    def _hydrate_archived_telemetry(self) -> None:
        from codepulse.session_telemetry import SessionTelemetry, load_session_telemetry

        w = self.window
        fallback_usage = (
            getattr(w, "total_input_tokens", 0),
            getattr(w, "total_output_tokens", 0),
            getattr(w, "cache_read_tokens", 0),
            getattr(w, "cache_write_tokens", 0),
        )
        metadata = getattr(self, "_view_metadata", None)
        fallback_model = str(getattr(metadata, "model", "") or "")
        if not fallback_model:
            providers = getattr(w, "providers", None) or ()
            p_idx = int(getattr(w, "provider_index", 0) or 0)
            if 0 <= p_idx < len(providers):
                fallback_model = str(getattr(providers[p_idx], "model", "") or "")
        session_id = getattr(w, "session_id", None)
        if not session_id:
            telemetry = SessionTelemetry()
            telemetry.seed_legacy_usage(fallback_usage, model=fallback_model)
            w._session_telemetry = telemetry
            return
        try:
            session_dir = get_session_file_path(w.project, session_id).parent
        except ValueError:
            telemetry = SessionTelemetry()
            telemetry.seed_legacy_usage(fallback_usage, model=fallback_model)
            w._session_telemetry = telemetry
            return
        w._session_telemetry = load_session_telemetry(
            session_dir,
            fallback_usage=fallback_usage,
            fallback_model=fallback_model,
        )

    def _handle_model_event(self, event):
        w = self.window
        telemetry = getattr(w, "_session_telemetry", None)
        if telemetry is None:
            from codepulse.session_telemetry import SessionTelemetry
            telemetry = SessionTelemetry()
            w._session_telemetry = telemetry
        if getattr(event, 'user_message', ''):
            self._handle_steered_user_message(event)
        if getattr(event, 'outcome', ''):
            from codepulse.verification import display_outcome
            w._turn_outcome = display_outcome(event)
        elif getattr(event, 'stop_reason', '') == 'needs_input':
            w._turn_outcome = 'needs_input'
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
        if getattr(event, "usage_purpose", "") in {"reply_review", "reply_calibration", "decision_check"}:
            # Keep billable usage, but preserve the main model's last request
            # and speed data exactly as archive replay does.
            telemetry.model_ms += max(0.0, event.elapsed_ms)
            w._refresh_usage()
            return
        if has_input:
            step_cache_read = max(0, int(getattr(event, "cache_read", 0) or 0))
            step_cache_write = max(0, int(getattr(event, "cache_write", 0) or 0))
            step_in = max(0, int(getattr(event, "input_tokens", 0) or 0))
            step_uncached = (max(0, step_in - step_cache_read)
                             if getattr(event, "input_includes_cache", False)
                             else max(0, step_in + step_cache_write))
            w.cache_read_tokens = step_cache_read
            w.cache_write_tokens = step_cache_write
            w.last_input_tokens = step_uncached
        if has_input or getattr(event, "output_tokens", 0):
            resp_model = str(getattr(event, "response_model", "") or "").strip()
            if not resp_model:
                cfg = getattr(w, "_turn_provider_config", None)
                if cfg is None:
                    providers = getattr(w, "providers", None) or ()
                    p_idx = int(getattr(w, "provider_index", 0) or 0)
                    cfg = providers[p_idx] if 0 <= p_idx < len(providers) else None
                resp_model = str(getattr(cfg, "model", "") or "").strip()
            telemetry.finish_step(
                model=resp_model,
                input_tokens=int(getattr(event, "input_tokens", 0) or 0),
                output_tokens=int(getattr(event, "output_tokens", 0) or 0),
                cache_read=int(getattr(event, "cache_read", 0) or 0),
                cache_write=int(getattr(event, "cache_write", 0) or 0),
                input_includes_cache=bool(getattr(event, "input_includes_cache", False)),
                elapsed_ms=float(getattr(event, "elapsed_ms", 0.0) or 0.0),
                ttft_ms=float(getattr(event, "ttft_ms", 0.0) or 0.0),
            )
            w._refresh_usage()
        if getattr(event, "context_size", 0):
            # 装配只更新目标容量。实测用量及其来源由 update_usage 一起更新。
            turn_cfg = getattr(w, "_turn_provider_config", None)
            if turn_cfg is None:
                providers = getattr(w, "providers", None) or ()
                p_idx = int(getattr(w, "provider_index", 0) or 0)
                turn_cfg = providers[p_idx] if 0 <= p_idx < len(providers) else None
            w.context_window = int(event.context_size)
            if w.conversation is not None:
                w.conversation.seed_usage_window(
                    event.context_size, getattr(turn_cfg, "model", ""), getattr(turn_cfg, "name", ""))
            ring = getattr(w, "context_ring", None)
            if ring is not None:
                ring.refresh()
        if getattr(event, "compact", None) is not None:
            w._show_compact(event.compact)
        if getattr(event, "iteration", 0):
            telemetry.begin_step()
            if hasattr(w, "_refresh_speed_meter"):
                w._refresh_speed_meter()
            w._stage("等待模型响应")
            activity = w.transcript.activity()
            if activity is not None:
                activity.begin_waiting(event.iteration)
        if getattr(event, "reset_text", False) and w.transcript.current is not None:
            telemetry.reset_active_step()
            if hasattr(w, "_refresh_speed_meter"):
                w._refresh_speed_meter()
            dropped = w.transcript.current.stream.discard_unsealed_text()
            w.transcript.current.body.hide()
            activity = w.transcript.activity()
            if activity is not None:
                if dropped is None:
                    activity.reset_reasoning()
                activity.begin_waiting()
                w._stage("正在重新连接模型")
        is_cancel_text = bool(
            getattr(event, "stop_reason", None) == "cancelled"
            and event.text in {CANCELLED_NOTICE, "本轮已取消，已保留当前对话历史。"}
        )
        stream_toks = int(getattr(event, "stream_output_tokens", 0) or 0)
        stream_ms = float(getattr(event, "stream_elapsed_ms", 0.0) or 0.0)
        stream_ttft = float(getattr(event, "ttft_ms", 0.0) or 0.0)
        thinking_delta = getattr(event, "thinking", "") or ""
        text_delta = "" if is_cancel_text else (getattr(event, "text", "") or "")
        tool_req = bool(event.tool is not None and event.tool.phase == ToolPhase.REQUESTED)
        # Buffered final prose, local notices and tool completion events can
        # arrive after StreamEnd. They must not reopen a finished model step.
        if stream_toks > 0 or (telemetry.in_flight and (thinking_delta or text_delta or tool_req)):
            if telemetry.note_stream_delta(
                text=text_delta,
                thinking=thinking_delta,
                has_tool=tool_req,
                stream_output_tokens=stream_toks,
                stream_elapsed_ms=stream_ms,
                ttft_ms=stream_ttft,
            ):
                if hasattr(w, "_refresh_speed_meter"):
                    w._refresh_speed_meter()
        is_tool_stream_progress = bool(
            stream_toks > 0
            and not thinking_delta
            and not text_delta
            and not event.tool
            and not getattr(event, "text_done", False)
            and not event.notice
            and getattr(event, "retry", None) is None
            and not event.err
            and not getattr(event, "done", False)
            and not getattr(event, "output_tokens", 0)
            and not getattr(event, "input_tokens", 0)
        )
        if is_tool_stream_progress:
            activity = w.transcript.activity()
            if activity is not None and hasattr(activity, "note_tool_stream_progress"):
                activity.note_tool_stream_progress()
            if getattr(w, "_turn_stage", "") != "正在生成工具参数":
                w._stage("正在生成工具参数")
        # Stream live reasoning into the outer batch's chronological timeline
        # (compact 1-line live preview inside the expandable batch when enabled).
        if thinking_delta and w.show_thinking:
            w.transcript.reasoning(thinking_delta)
            if getattr(w, "_turn_stage", "") != "正在思考":
                w._stage("正在思考")
        if text_delta:
            activity = w.transcript.activity()
            if activity is not None and hasattr(activity, "note_text_queued"):
                activity.note_text_queued()
            w._append(text_delta)
            if not w._stopped and getattr(w, "_turn_stage", "") != "正在回复":
                w._stage("正在回复")
        if getattr(event, 'text_done', False):
            activity = w.transcript.activity()
            if activity is not None:
                activity.response_text_done()
            if not w._stopped:
                w._stage('等待模型结束确认')
        if event.tool:
            w.transcript.tool_event(event.tool)
            w.file_workspace.present_tool_output(event.tool)
            w._stage("正在准备工具调用" if event.tool.phase == ToolPhase.REQUESTED else "正在执行工具" if event.tool.phase == ToolPhase.START else "正在处理工具结果")
            if event.tool.approval_status:
                stage = {
                    'awaiting_approval': '等待你的授权',
                    'approved': '正在执行工具',
                    'allow_once': '正在执行工具',
                    'allow_session': '正在执行工具',
                    'allow_always': '正在执行工具',
                    'reuse': '会话授权复用',
                    'legacy_broad_rule': '宽规则放行',
                    'denied': '授权已拒绝',
                    'expired': '审批超时',
                    'unavailable': '无法发起授权',
                }.get(event.tool.approval_status)
                if stage:
                    w._stage(stage)
            if event.tool.phase == ToolPhase.END:
                if telemetry.note_tool_end(event.tool.tool_id, getattr(event.tool, "duration_ms", None)):
                    meter = getattr(w, "speed_meter", None)
                    if getattr(meter, "popup", None) is not None and meter.popup.isVisible():
                        meter.refresh()
                from codepulse.toolnames import canonical_tool_name
                if (canonical_tool_name(event.tool.name) == "ask_user"
                        and event.tool.result is not None
                        and not event.tool.result.is_error
                        and w.transcript.current is not None):
                    from codepulse.desktop.chat.desktop_clarification import clarification_prompt_from_tool_args
                    prompt_text = clarification_prompt_from_tool_args(event.tool.arguments)
                    if prompt_text:
                        w.transcript.current.set_clarification_prompt(prompt_text)
            overview = getattr(w, "overview_store", None)
            if overview is not None:
                overview.on_tool_event(event.tool)
        if event.notice and getattr(event, 'retry', None) is None:
            notice_kind = getattr(event, 'notice_kind', '')
            if notice_kind == 'steering':
                w._pop_pending_guidance('pending', getattr(event, 'steering_id', ''))
            if notice_kind in {
                'repair_retry', 'verification', 'task_scope', 'reply_review',
                'spill', 'context', 'retry', 'output_format', 'plan', 'execution_limit', '',
            }:
                activity = w.transcript.activity()
                if activity is not None:
                    activity.add_notice(event.notice)
                if not getattr(activity, "presentation", None):
                    w._stage_status(event.notice)
            else:
                w._append("\n" + event.notice + "\n", "meta")
                w._stage_status(event.notice)
        if getattr(event, 'retry', None) is not None:
            activity = w.transcript.activity()
            if activity is not None:
                activity.phase_label.set_retry(event.retry)
        if event.err:
            telemetry.cancel_or_fail_step()
            if hasattr(w, "_refresh_speed_meter"):
                w._refresh_speed_meter()
            w._last_error = str(event.err)
            if w.transcript.current is None:
                w.transcript.start_message('assistant')
            err_payload: dict[str, object] = {
                'code': type(event.err).__name__,
                'message': str(event.err),
            }
            retries = getattr(event.err, 'retries', None)
            if isinstance(retries, int) and not isinstance(retries, bool) and retries > 0:
                err_payload['retries'] = retries
            status_code = getattr(event.err, 'status_code', None)
            if status_code is not None:
                err_payload['status_code'] = status_code
            w.transcript.current.stream.finish('error', err_payload)
        if getattr(event, "stop_reason", None) == "cancelled":
            telemetry.cancel_or_fail_step()
            if hasattr(w, "_refresh_speed_meter"):
                w._refresh_speed_meter()
            w._stopped = True
        if getattr(event, 'done', False):
            telemetry.cancel_or_fail_step()
            if hasattr(w, "_refresh_speed_meter"):
                w._refresh_speed_meter()
            self._finish_reply()
            runs = getattr(w, 'session_runs', None)
            run = runs.current() if runs is not None else None
            if run is not None:
                run.finalized_status = (w._turn_outcome, w._stopped, w._last_error)
            if not w._stopped and not w._last_error and w._turn_outcome not in {'blocked', 'partial', 'needs_input'}:
                w._stage('正在收尾')
                w._set_status('回复已结束，正在收尾')

    def _handle_terminal_error_or_cancel(self, item):
        w = self.window
        telemetry = getattr(w, "_session_telemetry", None)
        if telemetry is not None:
            telemetry.cancel_or_fail_step()
            if hasattr(w, "_refresh_speed_meter"):
                w._refresh_speed_meter()
        is_failure = isinstance(item, events.Failure)
        if is_failure:
            w._last_error = item.text
        else:
            w._stopped = True
        if w.transcript.current is None:
            w.transcript.start_message('assistant')
        stream = w.transcript.current.stream
        if is_failure and stream.adapter.stopped:
            stream.transport_error(item.text)
        else:
            stream.finish('error' if is_failure else 'cancel',
                          {'code': 'request_error', 'message': item.text} if is_failure else None)

    def _handle_finished_item(self, runs):
        w = self.window
        compacting = bool(getattr(w, "_compacting", False))
        w._compacting = False
        try:
            # The model's done event normally sealed this page. The worker
            # still sends Finished after cleanup, including for early failures.
            current = runs.current() if runs is not None else None
            status = (w._turn_outcome, w._stopped, w._last_error)
            if not compacting and getattr(current, 'finalized_status', None) != status:
                self._finish_reply()
        finally:
            if runs is not None:
                run = runs.current()
                staged = run.gate.get('staged_message') if run is not None and run.gate else None
                if staged is not None and staged not in w._pending_prompt_queue:
                    staged.kind = 'held'
                    w._pending_prompt_queue.appendleft(staged)
                    w._pending_prompt = None
                    w._sync_pending_messages()
                runs.finished()
                if run is not None and w.session_id is not None:
                    w.project_registry.touch_activity(w.project, w.session_id)
            w._persist_usage(async_write=True)
            w.busy = False
            if hasattr(w, "_sync_sleep_guard"):
                w._sync_sleep_guard()
            w.transcript.set_busy(False)
        w.provider_menu.setEnabled(True)
        w.permission_menu.setEnabled(not w.plan_mode)
        w._turn_provider_config = None
        if getattr(w, "_provider_sync_pending", False):
            w._provider_sync_pending = False
            w._sync_provider_runtime(close_popup=False)
        w.send_controls.setCurrentWidget(w.send_button)
        w._input_changed()
        status = ("请求失败" if w._last_error else "已停止" if w._stopped else
                  "任务部分完成，请核对验收结果" if w._turn_outcome == 'partial' else "")
        w._set_status(status or w._usage_text(), timeout_ms=4000 if status else 0)
        self.schedule_turn_end_refresh()
        ring = getattr(w, "context_ring", None)
        if ring is not None:
            ring.refresh()
        telemetry = getattr(w, "_session_telemetry", None)
        if telemetry is not None:
            telemetry.cancel_or_fail_step()
        if hasattr(w, "_refresh_speed_meter"):
            w._refresh_speed_meter()
        overview = getattr(w, "overview_store", None)
        if overview is not None:
            overview.on_turn_finished()
        w._turn_finished = None
        if w._settings_dialog is None:
            w.input.setFocus()
        if compacting:
            return
        if w._turn_outcome == 'needs_input' and not w._last_error and not w._stopped:
            from codepulse.desktop.chat.desktop_clarification import show_question
            w._set_status('等待你补充信息，提交后继续执行', timeout_ms=4000)
            show_question(w)
        w._continue_pending_guidance()
        if w._turn_outcome not in {'needs_input', 'blocked', 'partial'}:
            w._flush_team_messages()
        w._flush_queued_prompts()

    def _finish_reply(self):
        w = self.window
        self._sync_reply_timestamp()
        tail = w.transcript.current
        needs_input = w._turn_outcome == 'needs_input'
        task_outcome = w._turn_outcome if w._turn_outcome in {'blocked', 'partial'} else ''
        blocked = task_outcome == 'blocked'
        if tail is not None and tail.role == 'assistant':
            head = tail.turn_head or tail
            end_time = getattr(w, '_turn_finished', None)
            if end_time is None:
                end_time = time.monotonic()
            elapsed = (max(0, end_time - w._turn_started)
                       if getattr(w, '_turn_started', None) is not None else None)
            segments = [head, *head.turn_segments]
            for seg in segments:
                seg.suppress_footer = seg is not tail
                if seg.activity is not None:
                    seg.activity.finish(w._last_error, w._stopped,
                                        elapsed_seconds=elapsed, needs_input=needs_input,
                                        blocked=blocked, task_outcome=task_outcome)
                seg.set_generating(False)
                seg.stream.finish('cancel' if w._stopped and seg is tail else 'end')
                seg.stream.flush()
                seg.reveal_artifacts()
                seg._refresh_footer()
            if hasattr(w.transcript, '_sync_row_gaps'):
                w.transcript._sync_row_gaps()
        else:
            activity = w.transcript.activity()
            if activity is not None:
                activity.finish(w._last_error, w._stopped, needs_input=needs_input,
                                blocked=blocked, task_outcome=task_outcome)
            if tail is not None:
                tail.set_generating(False)
                tail.stream.flush()
        # 成品的两个落点同一拍：对话里的卡片由 `set_generating(False)` 亮出，
        # 右栏的自动展开也只能到这时再顶开。
        w.file_workspace.reveal_pending_output()
        if getattr(w, "notify_on_complete", True) and not w.isHidden() and not w.isActiveWindow():
            from PySide6.QtWidgets import QApplication
            QApplication.alert(w)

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

    def note_user_activity(self) -> None:
        """Record an explicit user submission or history mutation in the active session."""
        self._user_activity_generation += 1

    def cancel_pending_navigation(self):
        """Let a new-task action supersede delayed sidebar/session loads."""
        self._session_load_generation += 1
        self._navigation_timer.stop()
        self._pending_selection = None
        self._loader.cancel_pending()
        self._cancel_staged_restore()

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
        from codepulse.mutations import win_long_path
        try:
            from codepulse.session_telemetry import requests_file_stamp
            if sum(size for _, _, size in requests_file_stamp(archive.parent) or ()) >= 256 * 1024:
                return True
            if win_long_path(archive).stat().st_size >= SYNC_LOAD_BYTES:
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
            runs = getattr(w, "session_runs", None)
            if runs is not None and hasattr(runs, "acknowledge_finished") and runs.acknowledge_finished(project, session_id):
                rail = getattr(w, "left_rail", None)
                if rail is not None:
                    rail._refresh_badges(force=True)
            if on_opened is not None:
                on_opened()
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
            origin = (w.project, w.session_id, w.conversation, self._user_activity_generation)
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
                        # Warm the request timeline on the same background read.
                        # Activation merges current usage totals into a cached copy.
                        try:
                            from codepulse.session_telemetry import load_session_telemetry
                            load_session_telemetry(sessions.get_session_file_path(project, session_id).parent)
                        except (OSError, ValueError, OverflowError):
                            _LOG.debug("预读会话用量失败", exc_info=True)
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
                # The loader can hand this read to a newer request for the
                # same session. Keep its decoded tools and cache with the result.
                return metadata, conv, error, predecoded_tools, pending_cache

            def deliver(result):
                bridge.completed.emit((request, origin, project, session_id, title,
                                       from_sidebar, announce, on_opened, on_failure, *result))

            self._loader.submit(
                session_key(project, session_id),
                load_in_background,
                deliver,
            )
            self._sync_meta_warm_gate()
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

    def _notify_open_failure(self, error, on_failure):
        if on_failure is not None:
            try:
                on_failure(error)
            except Exception:
                logging.getLogger(__name__).warning("会话打开失败回调出错", exc_info=True)

    def _report_open_failure(self, error, on_failure):
        self._notify_open_failure(error, on_failure)
        self.window._set_status(f"无法打开会话：{error}", timeout_ms=4200)

    def _open_request_state(self, request, origin) -> str:
        """Return 'valid', 'superseded', or 'stale' for an in-flight session open."""
        if self._closed or request != self._session_load_generation:
            return "superseded"
        w = self.window
        if (w.project != origin[0]
                or w.session_id != origin[1]
                or w.conversation is not origin[2]
                or self._user_activity_generation != origin[3]):
            return "stale"
        return "valid"

    def _discard_stale_open(self, on_failure, *, announce: bool, reason: str) -> None:
        if self._closed:
            return
        self._notify_open_failure(RuntimeError(reason), on_failure)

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
            while True:
                with self._deferred_cache_lock:
                    if self._closed or not self._deferred_cache_queue:
                        self._deferred_cache_active = False
                        return
                    batch, self._deferred_cache_queue = self._deferred_cache_queue, []
                try:
                    sessions.flush_deferred_cache_writes(batch)
                except Exception:
                    _LOG.warning("延迟写入会话缓存失败", exc_info=True)

        threading.Thread(target=worker, name="codepulse-cache-flush", daemon=True).start()

    def _complete_background_load(self, payload):
        (request, origin, project, session_id, title, from_sidebar, announce, on_opened, on_failure,
         metadata, conv, error, *extras) = payload
        predecoded, pending_cache = extras or ({}, [])
        if extras:
            payload = payload[:-2]
        state = self._open_request_state(request, origin)
        if state != "valid":
            self._sync_meta_warm_gate()
            if state == "stale":
                self._discard_stale_open(on_failure, announce=announce, reason="会话上下文已变化，已取消打开")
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

