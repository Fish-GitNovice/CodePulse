"""Staged/tail conversation restore and history builder mixin for :class:`DesktopConversationView`."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from codepulse.agent.contracts import CANCELLED_NOTICE, ERROR_NOTICE, ToolEvent, ToolPhase
from codepulse.desktop.chat.desktop_chat import TranscriptBuilder, _StagedTranscriptPage
from codepulse.desktop.chat.desktop_session_cache import (
    SessionPage,
    archive_version,
    history_version,
    page_cost,
    session_key,
)
from codepulse.desktop.chat.desktop_stream import is_non_sealing_tool
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scaling import controller as scaling_controller
from codepulse.history_window import (
    ASSISTANT_PREVIEW_CHARS,
    HISTORY_PAGE_RECORDS,
    INITIAL_HISTORY_RECORDS,
    fence_safe_cut,
    history_window_start,
)
from codepulse.hook import Event as HookEvent
from codepulse.tool import Result
from codepulse.verification import display_outcome

# Probe the actual reading height before paying for a full page of widgets.
# Keep larger backfill batches for short rows and collapsed tool groups.
VIEWPORT_PROBE_RECORDS = 4
VIEWPORT_BACKFILL_RECORDS = 12
_LOG = logging.getLogger(__name__)


def _dc():
    from codepulse.desktop.chat import desktop_conversations as dc
    return dc


class _ConversationRestoreMixin:
    """Progressive transcript hydration, pagination, and history frame rendering."""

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
            history = conversation.history
            limit = VIEWPORT_BACKFILL_RECORDS
            # Four brief replies usually need an immediate second layout.
            # Probe only when longer or multiline messages may fill the page.
            if len(history) > limit and any(
                len(msg.content) > 80 or "\n" in msg.content
                for msg in history[-VIEWPORT_PROBE_RECORDS:]
            ):
                limit = VIEWPORT_PROBE_RECORDS
            start = history_window_start(history, len(history), record_limit=limit)
        page = None
        with _dc()._sliced_restore_guards(w):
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
        state = self._open_request_state(request, origin)
        if state != "valid":
            self._cancel_staged_restore()
            if state == "stale":
                self._discard_stale_open(on_failure, announce=announce, reason="会话上下文已变化，已取消打开")
            return
        deadline = time.perf_counter() + .014
        try:
            with _dc()._sliced_restore_guards(w):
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
                last_input=state.last_input if state else None,
                telemetry=getattr(state, "telemetry", None) if state else None)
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
                self._notify_open_failure(RuntimeError("无法提交已加载的会话"), on_failure)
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

    def _seed_restored_anchor_window(self, conv, metadata) -> None:
        """从磁盘恢复已有历史会话时，把会话上次真实执行的模型与窗口记为锚点基线。

        优先采用 requests.jsonl 还原出的实际执行模型（避免此前点过下拉框触发
        `_remember_session_model` 改写 metadata.model 后误认成新模型），无日志时再回退 metadata。
        """
        if not getattr(conv, "history", None) or getattr(conv, "_anchor_window_tokens", 0):
            return
        w = self.window
        telemetry = getattr(w, "_session_telemetry", None)
        tel_model = str(
            getattr(telemetry, "last_request_model", "")
            or (telemetry.steps[-1].model if telemetry is not None and getattr(telemetry, "steps", None) else "")
            or getattr(telemetry, "actual_model", "")
            or ""
        ).strip()
        tel_provider = str(getattr(telemetry, "last_request_provider", "") or "").strip()
        meta_model = str(getattr(metadata, "model", "") or "").strip()
        meta_provider = str(getattr(metadata, "provider", "") or "").strip()
        sess_model = tel_model or meta_model
        sess_provider = tel_provider or (meta_provider if not tel_model or tel_model.lower() == meta_model.lower() else "")
        if not sess_model:
            return
        providers = getattr(w, "providers", None) or ()
        matched = next(
            (p for p in providers if p.model == sess_model and (not sess_provider or p.name == sess_provider)),
            next((p for p in providers if p.model == sess_model), None),
        )
        from codepulse.desktop.shell import desktop_panels
        from codepulse.llm.validator import resolve_context_window
        window_tokens = (
            desktop_panels.resolve_window_tokens(matched)
            if matched is not None
            else resolve_context_window(None, sess_model)
        )
        conv.seed_usage_window(window_tokens, sess_model, sess_provider)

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
            w._cancel_message_edit()
            self._activate_page(conv, session_key(project, session_id), cached)
            w.conversation = conv
            w._turn_outcome = next((display_outcome(m) for m in reversed(conv.history) if m.role == 'assistant'), '')
            w._adopt_session(session_id)
            runs = getattr(w, "session_runs", None)
            if runs is not None and hasattr(runs, "acknowledge_finished") and runs.acknowledge_finished(project, session_id):
                rail = getattr(w, "left_rail", None)
                if rail is not None:
                    rail._refresh_badges(force=True)
            self._view_metadata = metadata
            w.live_provider = w.live_summary_provider = w.live_registry = w.live_permission = None
            w.tool_count = 0
            w.mcp_summary = []
            w.context_window = w._provider_window()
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
            if discarded:
                w._refresh_sessions()
            if announce:
                w._set_status(f"已恢复会话 {session_id}", timeout_ms=3200)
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
            with _dc()._suspend_ui_filters(w):
                steps: list[tuple[HookEvent, dict]] = []
                if w._session_hooks_started and w.session_runs.current() is None:
                    steps.append((HookEvent.SESSION_END, w._hook_payload(HookEvent.SESSION_END)))
                w._cancel_message_edit()
                self._activate_page(conv, session_key(project, session_id), cached)
                w.conversation = conv
                w._adopt_session(session_id, synced=True)
                runs = getattr(w, "session_runs", None)
                if runs is not None and hasattr(runs, "acknowledge_finished") and runs.acknowledge_finished(project, session_id):
                    rail = getattr(w, "left_rail", None)
                    if rail is not None:
                        rail._refresh_badges(force=True)
                self._view_metadata = metadata
                w.live_provider = w.live_summary_provider = w.live_registry = w.live_permission = None
                w.tool_count = 0
                w.mcp_summary = []
                w.context_window = w._provider_window()
                # 模型是会话级的：这个会话上次用什么，打开就选回什么。
                w._select_session_model(metadata, refresh_ring=False)
                w._turn_outcome = next((display_outcome(m) for m in reversed(conv.history) if m.role == 'assistant'), '')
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
            with _dc()._sliced_restore_guards(self.window):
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
            earlier_turns=_dc().count_user_turns(job["conversation"].history, job["start"]),
            history=job["conversation"].history,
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
            'iterator': self._prepare_earlier_page(page, start, end, w.conversation),
        }
        # 离屏分片构建和测量，最后整页插入，保持当前阅读位置。
        self._earlier_timer.start(0)

    def _prepare_earlier_page(self, page, start, end, conversation):
        """Measure the hidden prefix in slices, never the already visible rows."""
        yield from self._iter_build_conversation(
            start, transcript=page, conversation=conversation, end_index=end,
        )
        scaling = scaling_controller()
        width = max(150, self.window.transcript.viewport().width())
        for message in page.messages:
            if scaling is not None:
                scaling.refresh_subtree(message, fonts=True)
            message.set_width(width)
            yield
        page.prepared_width = width

    def _cancel_earlier_restore(self):
        self._earlier_timer.stop()
        job, self._earlier_restore = self._earlier_restore, None
        if job is not None:
            if job['iterator'] is not None:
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
        # 滚轮缓动、拖动滚动条或按住画布时优先响应输入。
        transcript = getattr(w, 'transcript', None)
        scrolling = transcript is not None and getattr(transcript, 'is_scrolling', None)
        if callable(scrolling) and scrolling():
            self._earlier_timer.start(48)
            return
        if QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            self._earlier_timer.start(48)
            return
        if job['iterator'] is None:
            # Commit in a fresh event-loop turn. Don't add an entire layout
            # pass to the last measurement slice or interrupt a new gesture.
            page = job['page']
            self._earlier_restore = None
            self._history_start = job['start']
            w.transcript.set_earlier_count(
                job['start'],
                earlier_turns=_dc().count_user_turns(w.conversation.history, job['start']),
                history=w.conversation.history,
            )
            w.transcript.prepend_history(page, replace_leading=job['leading'])
            return
        deadline = time.perf_counter() + .006
        try:
            # Match the initial restore and suspend global filters only
            # within this slice. The iterator scales each new row once.
            with _dc()._sliced_restore_guards(w):
                while time.perf_counter() < deadline:
                    next(job['iterator'])
        except StopIteration:
            job['iterator'] = None
            self._earlier_timer.start(1)
            return
        except (AttributeError, TypeError):
            self._cancel_earlier_restore()
            raise
        except Exception:
            self._cancel_earlier_restore()
            logging.getLogger(__name__).exception('历史消息加载失败')
            return
        # Yield between slices, but don't add a timer delay for every row.
        # The next slice still checks for a wheel gesture, drag or theme change.
        self._earlier_timer.start(0)

    def jump_to_history_index(self, history_index: int) -> bool:
        """Load any unloaded prefix up to *history_index* and scroll to that turn."""
        w = self.window
        transcript = getattr(w, "transcript", None)
        conversation = getattr(w, "conversation", None)
        if transcript is None or conversation is None:
            return False
        history = conversation.history
        if not (0 <= history_index < len(history)):
            return False

        existing = next(
            (m for m in transcript.messages
             if m.role == "user" and getattr(m, "history_index", None) == history_index),
            None,
        )
        if existing is not None:
            transcript.scroll_to_message(existing)
            return True

        if self._history_conversation is not conversation:
            return False

        self._cancel_earlier_restore()
        self._cancel_staged_restore()
        target_start = self._turn_start(history, history_index)

        leading = 0
        for row in transcript.messages:
            if row.role == "user" and row.history_index is not None:
                break
            leading += 1
        end = (transcript.messages[leading].history_index
               if leading < len(transcript.messages) else len(history))

        if target_start < end:
            page = _StagedTranscriptPage(transcript)
            try:
                with _dc()._sliced_restore_guards(w):
                    iterator = self._iter_build_conversation(
                        target_start,
                        transcript=page,
                        conversation=conversation,
                        end_index=end,
                        defer_after=target_start + 14 if (end - target_start > 18) else None,
                    )
                    for _ in iterator:
                        pass
            except (AttributeError, TypeError):
                page.deleteLater()
                raise
            except Exception:
                page.deleteLater()
                logging.getLogger(__name__).exception("跳转到历史消息失败")
                return False
            self._history_start = target_start
            transcript.set_earlier_count(
                target_start,
                earlier_turns=_dc().count_user_turns(history, target_start),
                history=history,
            )
            transcript.prepend_history(page, replace_leading=leading)

        target_row = next(
            (m for m in transcript.messages
             if m.role == "user" and getattr(m, "history_index", None) == history_index),
            None,
        )
        if target_row is None:
            target_row = next(
                (m for m in transcript.messages
                 if m.role == "user" and getattr(m, "history_index", None) == target_start),
                None,
            )
        if target_row is None:
            return False
        transcript.scroll_to_message(target_row)
        return True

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
                earlier_turns=_dc().count_user_turns(w.conversation.history, self._history_start),
                history=w.conversation.history,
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
        from codepulse.desktop.desktop_glass_build import (
            COMPOSER_BOTTOM_MARGIN,
            COMPOSER_COMPACT_SIDE_MARGIN,
            COMPOSER_SIDE_MARGIN,
            composer_gutter,
        )

        w = self.window
        lane = max(1, w.stage.width())
        overview_ctrl = getattr(w, "overview_controller", None)
        docked_overview = bool(overview_ctrl is not None and overview_ctrl.is_docked_visible())
        file_workspace = getattr(w, "file_workspace", None)
        right_panel_open = bool(
            (file_workspace is not None and file_workspace.isVisible()) or docked_overview
        )
        vbar = page.verticalScrollBar()
        bar_extent = vbar.overlay_extent() if hasattr(vbar, "overlay_extent") else vbar.sizeHint().width()
        # Match _layout_stage(): when overview is docked, the scrollbar floats on
        # chat_panel's right edge instead of reserving width inside stage/page.
        scrollbar_slot = 0 if (docked_overview or getattr(vbar, "_overlay", False)) else vbar.sizeHint().width()
        cap_fn = getattr(w, "_composer_cap", None)
        compose_h = w.compose_layout.sizeHint().height()
        height = max(1, w.stage.height() - compose_h - COMPOSER_BOTTOM_MARGIN)
        page.setGeometry(0, 0, lane, height)
        if callable(cap_fn):
            gutter = composer_gutter(
                bar_extent,
                scroll_gap=page.SCROLL_GAP,
                min_margin=COMPOSER_COMPACT_SIDE_MARGIN if right_panel_open else COMPOSER_SIDE_MARGIN,
            )
            chat_width = min(cap_fn(), max(1, lane - round(2 * gutter)))
            left = max(0, round((lane - chat_width) / 2))
            page.set_reading_inset(left, max(0, lane - left - chat_width - scrollbar_slot))
            return
        geom = w.compose_group.geometry()
        page.set_reading_inset(max(0, geom.left()), max(0, lane - geom.left() - geom.width() - scrollbar_slot))

    @staticmethod
    def _turn_start(history, start):
        # Tool requests/results and mid-turn continuations are part of the same
        # turn, not independent chat rows.
        while start > 0 and not (_dc().is_user_turn_record(history[start])
                                 and not _dc().is_turn_continuation_user(history, start)):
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
                transcript.set_earlier_count(
                    start,
                    earlier_turns=_dc().count_user_turns(history, start),
                    history=history,
                )
                transcript.prepend_history(stage)
                built_start = start
            if not fill_viewport or start == 0:
                return start
            scaling = scaling_controller()
            # Only a fully hydrated and scaled page can reuse the probe at
            # commit. Hydrating a deferred body adds widgets during layout.
            reusable = (scaling is None or scaling.busy) and all(
                not message.is_dehydrated for message in transcript.messages
            )
            if scaling is not None and scaling.busy:
                scaling.refresh_subtree(transcript.content, fonts=True)
            self._size_initial_page(transcript)
            for message in transcript.messages:
                if message.isHidden():
                    message.show()
            transcript._relayout_rows(force=True)
            if transcript.rows.minimumSize().height() > transcript.viewport().height():
                transcript._prepared_laid_out_width = transcript._laid_out_width if reusable else None
                return start
            transcript._prepared_laid_out_width = None
            # Complete the first batch without overshooting it. A turn with
            # many tool records can span more than a batch on its own.
            built = limit - start
            batch = VIEWPORT_BACKFILL_RECORDS
            if built == VIEWPORT_PROBE_RECORDS:
                batch -= built
            start = self._turn_start(history, history_window_start(
                history, start, record_limit=batch))

    def _build_conversation(self, start_index=0, *, fill_viewport=False):
        iterator = self._iter_prepare_history(start_index, transcript=self.window.transcript,
                                             conversation=self.window.conversation,
                                             fill_viewport=fill_viewport)
        while True:
            try:
                next(iterator)
            except StopIteration as finished:
                return finished.value

    def _iter_build_conversation(self, start_index=0, *, transcript: TranscriptBuilder | None = None,
                                 conversation=None, end_index=None,
                                 predecoded_tools=None, defer_after=None):
        w = self.window
        transcript = w.transcript if transcript is None else transcript
        if not isinstance(transcript, TranscriptBuilder):
            raise TypeError(f"{type(transcript).__name__} does not implement TranscriptBuilder")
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
        task_outcome = ''
        failed = stopped = blocked = False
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
                                        stopped=stopped, elapsed_seconds=elapsed, needs_input=needs_input,
                                        blocked=blocked, task_outcome=task_outcome)
                    # 验收记录和实时路径落在同一个位置：过程区末尾的旁注，不是正文的一段。
                    # 它要等这一轮的工具都还原完才加，否则会排在失败行前面。
                    notice = getattr(seg, '_history_notice', '')
                    if notice:
                        seg.activity.add_notice(notice)
                        seg._history_notice = ''
                seg._refresh_footer()

        history = conversation.history
        current_user_prompt = ''
        stop_index = len(history) if end_index is None else end_index
        defer_before = (stop_index - 14) if (end_index is None and stop_index - start_index > 18) else start_index
        for index in range(start_index, stop_index):
            defer_row = index < defer_before or (defer_after is not None and index >= defer_after)
            message = history[index]
            if message.turn_status == 'steering_pending':
                continue
            if _dc().is_user_turn_record(message):
                clarification_reply = _dc().is_clarification_reply_record(history, index)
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
                    failed = stopped = blocked = False
                    turn_head = None
                    assistant_row = None
                    assistant_body_parts = []
                    assistant_visible_chars = 0
                    turn_started = message.created_at
                    turn_ended = None
                    current_user_prompt = message.content or ''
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
                if clarification_reply:
                    from codepulse.desktop.chat.desktop_clarification import extract_clarification_questions
                    quote = extract_clarification_questions(message.attachment_context)
                    if quote:
                        row.set_clarification_quote(quote)
            elif message.role == "assistant":
                # imported via contracts
                cancelled_notices = {CANCELLED_NOTICE, "本轮已取消，已保留当前对话历史。"}
                needs_input = message.turn_status == 'needs_input'
                outcome = display_outcome(message)
                task_outcome = outcome if outcome in {'blocked', 'partial'} else ''
                blocked = task_outcome == 'blocked'
                failed = failed or message.turn_status == 'failed' or message.content == ERROR_NOTICE
                stopped = stopped or message.turn_status == 'cancelled' or message.content in cancelled_notices
                turn_error = message.turn_error or turn_error
                turn_ended = message.created_at or turn_ended
                if assistant_row is None:
                    if turn_head is None:
                        assistant_row = transcript.start_message("assistant", "", created_at=message.created_at,
                                                            historical=True, defer_body=defer_row)
                        turn_head = assistant_row
                        act = assistant_row.add_activity()
                        act._history_prompt = current_user_prompt
                    else:
                        assistant_row = transcript.start_message("assistant", "", created_at=message.created_at,
                                                            historical=True, supersede=False,
                                                            continuation=True, turn_head=turn_head, defer_body=defer_row)
                        act = assistant_row.add_activity()
                        act._history_prompt = current_user_prompt
                        act.suppress_header = True
                    assistant_row.stream.begin_history()
                    assistant_body_parts = []
                    assistant_visible_chars = 0
                if w.show_thinking:
                    for tb in message.thinking_blocks:
                        if tb.thinking:
                            duration_s = (
                                float(tb.duration_ms) / 1000.0
                                if tb.duration_ms is not None and tb.duration_ms > 0
                                else None
                            )
                            assistant_row.stream.thinking(tb.thinking, duration_s=duration_s, close=True)
                # Tool boundaries seal public progress into the timeline;
                # the final response remains in the independent answer body.
                is_repair_retry = (
                    message.turn_status == 'repair_retry'
                    or (
                        not message.tool_uses
                        and isinstance(message.content, str)
                        and message.content.startswith((
                            '正在补充交互成品验收：',
                            '正在继续完成剩余步骤。',
                            '正在按交付前的规格核对补齐。',
                            '正在核对失败步骤并修正完成状态汇报。',
                        ))
                        and index + 1 < stop_index
                        and history[index + 1].role == 'assistant'
                    )
                )
                if is_repair_retry and message.content:
                    assistant_row.activity.add_notice(message.content)
                elif message.content and message.content != ERROR_NOTICE and message.content not in cancelled_notices:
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
            has_sealing_tool = any(
                not is_non_sealing_tool(call.name, call.input if isinstance(call.input, dict) else None)
                for call in message.tool_uses
            )
            if has_sealing_tool and assistant_body_parts:
                full_body = "".join(assistant_body_parts)
                assistant_row.stream.record_full_sealed_text(
                    full_body if assistant_visible_chars < len(full_body) else '', at=message.created_at)
            for call in message.tool_uses:
                arguments = call.input if isinstance(call.input, dict) else {}
                transcript.tool_event(ToolEvent(call.tool_use_id, call.name, arguments, ToolPhase.REQUESTED))
                records[call.tool_use_id] = (transcript.activity(), call)
                yield index
            if message.tool_uses and has_sealing_tool:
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
                from codepulse.toolnames import canonical_tool_name
                if canonical_tool_name(call.name) == 'ask_user' and not restored.is_error:
                    from codepulse.desktop.chat.desktop_clarification import clarification_prompt_from_tool_args
                    prompt_text = clarification_prompt_from_tool_args(arguments)
                    owner = getattr(activity, '_stream_owner', None) or assistant_row
                    if prompt_text and owner is not None:
                        owner.set_clarification_prompt(prompt_text)
                yield index
            yield index
        finish_turn()
        transcript.set_earlier_count(
            start_index,
            earlier_turns=_dc().count_user_turns(history, start_index),
            history=history,
        )
