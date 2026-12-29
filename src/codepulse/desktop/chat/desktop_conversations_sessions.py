"""Sidebar session list, lifecycle, rename/export/delete mixin for :class:`DesktopConversationView`."""
from __future__ import annotations

import logging
import re
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QPalette, QShortcut
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QHBoxLayout, QLabel, QListWidgetItem, QPushButton, QVBoxLayout,
)

from codepulse import sessions
from codepulse.conversation import Conversation
from codepulse.desktop.chat.desktop_chat import ChatLineEdit
from codepulse.desktop.chat.desktop_session_cache import session_key
from codepulse.desktop.shell.desktop_navigation import PINNED_ROLE, RUNNING_ROLE, TIP_ROLE, is_empty_task
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_ui import font_css, navigation_font
from codepulse.glass.dialog import GlassDialog, ModalScrim
from codepulse.sessions import TITLE_MAX_CHARS, delete_session, export_session, list_sessions, rename_session

_LOG = logging.getLogger(__name__)
SESSION_PROJECT_ROLE = Qt.ItemDataRole.UserRole + 1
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


def _dc_list_sessions(cwd: str, *args, **kwargs):
    mod = sys.modules.get("codepulse.desktop.chat.desktop_conversations")
    fn = getattr(mod, "list_sessions", list_sessions) if mod is not None else list_sessions
    return fn(cwd, *args, **kwargs)


def _sidebar_signature(meta):
    return (meta.title, meta.updated_at, meta.message_count, meta.model,
            meta.provider, meta.preview, meta.explicitly_created)


class RenameSessionDialog(GlassDialog):
    """「重命名会话」居中模态弹窗，与当前黑曜石深色 / 极简浅色主题及新版弹窗保持统一。"""

    corner_radius = 16
    native_border = False

    def __init__(self, parent, current: str):
        super().__init__(parent, acrylic=False)
        self.setObjectName("renameSessionDialog")
        self.setWindowTitle("重命名会话")
        self.setModal(True)
        self._scrim = None
        self._initial_focused = False
        self.finished.connect(self._release_scrim)

        QShortcut(QKeySequence("Esc"), self, activated=self.reject)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(0)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        self.title_label = QLabel("重命名会话", self)
        self.title_label.setObjectName("renameSessionTitle")
        self.title_label.setFont(navigation_font(15, 700))
        head.addWidget(self.title_label, 1, Qt.AlignmentFlag.AlignVCenter)

        self.close_button = QPushButton(self)
        self.close_button.setObjectName("renameSessionClose")
        self.close_button.setAccessibleName("关闭")
        self.close_button.setToolTip("关闭 · Esc")
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_button.setAutoDefault(False)
        self.close_button.setFixedSize(ui_px(26), ui_px(26))
        self.close_button.setIconSize(QSize(14, 14))
        self.close_button.clicked.connect(self.reject)
        head.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(head)

        outer.addSpacing(14)

        self.title_input = ChatLineEdit(current, self)
        self.title_input.setObjectName("renameSessionInput")
        self.title_input.setFont(navigation_font(13.5, 400))
        self.title_input.setPlaceholderText("输入会话名称")
        self.title_input.setMaxLength(TITLE_MAX_CHARS)
        set_ui_height(self.title_input, 38)
        self.title_input.textChanged.connect(self._sync_submit_state)
        self.title_input.returnPressed.connect(self._submit)
        outer.addWidget(self.title_input)

        outer.addSpacing(18)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(8)
        footer.addStretch(1)

        self.cancel_button = QPushButton("取消", self)
        self.cancel_button.setObjectName("renameSessionCancel")
        self.cancel_button.setFont(navigation_font(13, 500))
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_button.setAutoDefault(False)
        set_ui_height(self.cancel_button, 32)
        self.cancel_button.clicked.connect(self.reject)
        footer.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.save_button = QPushButton("保存", self)
        self.save_button.setObjectName("renameSessionSave")
        self.save_button.setFont(navigation_font(13, 500))
        self.save_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_button.setAutoDefault(True)
        self.save_button.setDefault(True)
        set_ui_height(self.save_button, 32)
        self.save_button.clicked.connect(self._submit)
        footer.addWidget(self.save_button, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(footer)

        self.apply_palette()
        self._sync_submit_state()
        self.set_responsive_width(400, scale_ui_px=True, min_floor=280)

    def _sync_submit_state(self, _text: str = "") -> None:
        self.save_button.setEnabled(bool(self.title_input.text().strip()))

    def _submit(self) -> None:
        if not self.title_input.text().strip():
            self.title_input.setFocus()
            return
        self.accept()

    def apply_palette(self) -> None:
        from codepulse.desktop.workspace.desktop_workspace import icon

        dark = theme.is_dark()
        ink = theme.token("ink")
        ink_soft = theme.token("ink_soft")
        muted = theme.token("muted")
        border = theme.token("border")
        border_strong = theme.token("border_strong")
        hover = theme.token("hover")
        selected = theme.token("selected")
        text_selection = theme.token("text_selection")
        text_selection_ink = theme.token("text_selection_ink")
        ui_font_css = font_css()

        field_bg = "#0c0d11" if dark else "#f7f7f8"
        field_border = "#282b36" if dark else "#dcdce0"
        field_hover = "#363b4a" if dark else "#c9c9cf"
        field_focus = "#555c72" if dark else "#8a8a93"
        submit_bg = "#f4f4f5" if dark else "#18181b"
        submit_hover = "#ffffff" if dark else "#27272a"
        submit_pressed = "#e4e4e7" if dark else "#09090b"
        submit_fg = "#0b0d12" if dark else "#ffffff"
        submit_disabled_bg = "#1e2028" if dark else "#e5e5e7"
        submit_disabled_fg = "#565b69" if dark else "#9ca3af"

        theme.apply_stylesheet(
            self.title_label,
            f"QLabel {{ background:transparent; border:none; color:{ink};"
            f" font-family:{ui_font_css}; font-size:15px; font-weight:700; }}",
        )
        theme.apply_stylesheet(
            self.close_button,
            f"QPushButton {{ background:transparent; border:0; border-radius:8px; padding:0; }}"
            f"QPushButton:hover {{ background:{hover}; }}",
        )
        theme.apply_stylesheet(
            self.title_input,
            f"QLineEdit {{ background:{field_bg}; color:{ink}; border:1px solid {field_border};"
            f" border-radius:10px; padding:0 12px; font-family:{ui_font_css}; font-size:13.5px; font-weight:400;"
            f" selection-background-color:{text_selection}; selection-color:{text_selection_ink}; }}"
            f"QLineEdit:hover {{ border:1px solid {field_hover}; }}"
            f"QLineEdit:focus {{ border:1px solid {field_focus}; }}",
        )
        pal = self.title_input.palette()
        pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(muted))
        self.title_input.setPalette(pal)
        theme.apply_stylesheet(
            self.cancel_button,
            f"QPushButton {{ background:transparent; color:{ink_soft}; border:1px solid {border};"
            f" border-radius:9px; padding:0 16px 2px 16px;"
            f" font-family:{ui_font_css}; font-size:13px; font-weight:500; }}"
            f"QPushButton:hover {{ background:{hover}; color:{ink}; border-color:{border_strong}; }}"
            f"QPushButton:pressed {{ background:{selected}; color:{ink}; }}",
        )
        theme.apply_stylesheet(
            self.save_button,
            f"QPushButton {{ background:{submit_bg}; color:{submit_fg}; border:0;"
            f" border-radius:9px; padding:0 18px 2px 18px;"
            f" font-family:{ui_font_css}; font-size:13px; font-weight:500; }}"
            f"QPushButton:hover {{ background:{submit_hover}; }}"
            f"QPushButton:pressed {{ background:{submit_pressed}; }}"
            f"QPushButton:disabled {{ background:{submit_disabled_bg}; color:{submit_disabled_fg}; }}",
        )
        self.close_button.setIcon(icon("close", muted, self.devicePixelRatioF(), size=14))

    def _release_scrim(self, *_) -> None:
        if self._scrim is not None:
            self._scrim.release()
            self._scrim = None

    def showEvent(self, event) -> None:
        if self._scrim is None:
            host = self.parentWidget().window() if self.parentWidget() is not None else None
            self._scrim = ModalScrim.attach(host)
        super().showEvent(event)
        if not self._initial_focused:
            self._initial_focused = True
            QTimer.singleShot(0, self.title_input, lambda: (self.title_input.setFocus(), self.title_input.selectAll()))

    def hideEvent(self, event) -> None:
        self._release_scrim()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._release_scrim()
        super().closeEvent(event)

    def done(self, result: int) -> None:
        self._release_scrim()
        super().done(result)


class _ConversationSessionsMixin:
    """Session creation, sidebar list updates, metadata warming, and archive operations."""

    def _forget_view_state(self, project, session_id):
        key = session_key(project, session_id)
        self.session_states.pop(key, None)
        self._evicted_drafts.pop(key, None)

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
        from codepulse.session_telemetry import SessionTelemetry
        w._session_telemetry = SessionTelemetry()
        meter = getattr(w, "speed_meter", None)
        if meter is not None:
            meter.refresh()
            meter.hide_popup()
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
        w._turn_finished = None
        w.live_provider = w.live_summary_provider = w.live_registry = w.live_permission = None
        w.tool_count = 0
        w.mcp_summary = []
        if hasattr(w, "_provider_window"):
            w.context_window = w._provider_window()
        w._refresh_attachments()
        overview = getattr(w, "overview_store", None)
        if overview is not None:
            overview.on_session_changed(refresh_diff=not silent)
        background = getattr(w, "background_board", None)
        if background is not None:
            background.refresh()
        w.sessions_box.clearSelection()
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is not None:
            navigation.clear_session_selections()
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
        reuse_idle = bool(getattr(self, "_reuse_idle_projects_once", False))
        cache = getattr(self, "_project_metas_cache", None)
        preview_deadline = time.monotonic() + .016
        for project in w.project_registry.session_paths:
            deferred = []
            if reuse_idle and project not in live_projects and cache is not None and project in cache:
                project_metas = list(cache[project])
            else:
                live = self._live_conversations(project) if project in live_projects else None
                # 前台会话与所有后台仍在跑的会话都用内存历史覆盖，避免流式写入时反复重扫档案。
                project_metas = _dc_list_sessions(
                    str(project),
                    live=live,
                    fast_uncached_bytes=64 * 1024,
                    deferred=deferred,
                    preview_deadline=preview_deadline,
                )
                if cache is not None:
                    if deferred:
                        cache.pop(project, None)
                    else:
                        cache[project] = list(project_metas)
            by_id = {session.session_id: session for session in project_metas}
            for session in project_metas:
                entries.append((session, project))
            for archive_path, sid, fp in deferred:
                preview = by_id.get(sid)
                sig = _sidebar_signature(preview) if preview is not None else ()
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
            released = False
            try:
                while not self._closed:
                    with self._meta_warm_lock:
                        if not self._meta_warm_pending:
                            self._meta_warm_active = False
                            released = True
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
                        except Exception:
                            _LOG.warning("预热会话摘要失败", exc_info=True)
                            continue
                        finally:
                            with self._meta_warm_lock:
                                self._meta_warm_seen.discard((archive_path, sid, fp))
                        if _sidebar_signature(meta) != preview_sig:
                            changed.append((project, meta))
                    if not self._closed and changed:
                        try:
                            bridge.meta_warmed.emit(changed)
                        except RuntimeError:
                            break
            finally:
                if not released:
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
        reconcile = getattr(w, "_reconcile_projects", None)
        if callable(reconcile):
            reconcile()
        entries = w._iter_recent_sessions()
        # 置顶压过"最近活动"：`_iter_recent_sessions` 是按轮次结束时间排的，置顶要排在最前，
        # 否则「置顶」这个动作在界面上看不出任何变化。
        pinned = {(project, session.session_id) for session, project in entries
                  if navigation.is_pinned(session.session_id, project)}
        entries.sort(key=lambda pair: (pair[1], pair[0].session_id) not in pinned)
        visible = entries
        if navigation.scope.currentIndex() == 1:
            visible = [(session, project) for session, project in visible if project == w.project]
        self._update_session_listing(w.sessions_box, navigation, visible, pinned)
        # Project and recent rows have independent filters and running state.
        navigation.refresh(entries)
        self._render_recent_section(navigation.entries)
        self._sync_running_rows()
        navigation.mark_active_session()

    def _update_session_listing(self, listing, navigation, visible, pinned):
        # Only display data belongs in this snapshot. The scan above must still
        # observe other clients' edits and the active run can change separately.
        rows = [((str(project), session.session_id), navigation._tip_payload(session, project),
                 (project, session.session_id) in pinned) for session, project in visible]
        if listing.count() == len(rows) and getattr(listing, "_session_rows", None) == rows:
            return
        listing._session_rows = None
        scroll = listing.verticalScrollBar().value()
        updates = listing.updatesEnabled()
        if updates:
            listing.setUpdatesEnabled(False)
        try:
            with QSignalBlocker(listing):
                existing = {}
                desired = {key for key, _, _ in rows}
                for row in range(listing.count()-1, -1, -1):
                    item = listing.item(row)
                    key = (item.data(SESSION_PROJECT_ROLE), item.data(Qt.ItemDataRole.UserRole))
                    if key not in desired:
                        listing.takeItem(row)
                    else:
                        existing[key] = item
                for row, (key, tip, is_pinned) in enumerate(rows):
                    item = existing.get(key)
                    if item is None:
                        session, project = visible[row]
                        listing.insertItem(row, navigation.item(session, project))
                    else:
                        current_row = listing.row(item)
                        if current_row != row:
                            listing.insertItem(row, listing.takeItem(current_row))
                        if item.text() != tip[0]:
                            item.setText(tip[0])
                        if item.data(TIP_ROLE) != tip:
                            item.setData(TIP_ROLE, tip)
                        if item.data(PINNED_ROLE) != is_pinned:
                            item.setData(PINNED_ROLE, is_pinned)
                # 这里不选行：行会被原地搬动，选中由刷新末尾的
                # `SidebarNavigation.mark_active_session` 统一对到当前会话上。
                listing.doItemsLayout()
                listing.verticalScrollBar().setValue(scroll)
                listing._session_rows = rows
        finally:
            if updates:
                listing.setUpdatesEnabled(True)

    def _render_recent_section(self, visible_recent):
        """根据（可能经过搜索过滤的）会话清单渲染「最近」区块。"""
        w = self.window
        navigation = getattr(w, "sidebar_navigation", None)
        recent = getattr(w, "recent_box", None)
        if recent is None or navigation is None:
            return
        searching = bool(getattr(navigation, "search_query", ""))
        # 「查看更多」折叠：默认只列前 RECENT_VISIBLE 条，余下的收进行尾的
        # 查看更多行里；搜索状态下展示全部命中结果；展开态进签名，切换时强制重建行。
        show_all = searching or bool(getattr(navigation, "recent_show_all", False))
        display_recent = (visible_recent if show_all
                          else visible_recent[:navigation.RECENT_VISIBLE])
        signature = (show_all, searching,
                     tuple((session.session_id, str(project), navigation.title(session),
                            navigation.is_pinned(session.session_id, project))
                           for session, project in display_recent))
        if signature != getattr(recent, "recent_signature", None):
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
            from codepulse.desktop.theme.desktop_typography import ui_px
            recent.reveal_extent = (
                len(display_recent) * ui_px(ConversationDelegate.COMPACT_ROW_HEIGHT) + 2
                if display_recent else 0
            )
        else:
            navigation.sync_listing_tips(
                recent, {(project, session.session_id): session for session, project in display_recent}
            )
        w.recent_heading.setText(f"最近 ({len(visible_recent)})" if visible_recent else "最近")
        has_recent = bool(visible_recent)
        w.recent_heading.setVisible(True)
        w.recent_reveal.set_expanded(
            has_recent and (searching or w.recent_heading.isChecked()), recent.reveal_extent,
        )
        navigation.sync_recent_more_row()
        navigation.sync_recent_empty()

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
        # Still clear old markers after the last run finishes, without
        # rebuilding a Path and looking up the controller for every idle row.
        any_running = getattr(runs, "_any_running", None)
        check_runs = runs is not None and (any_running is None or any_running())
        for listing in navigation.session_listings():
            if listing is None:
                continue
            touched = False
            for row in range(listing.count()):
                item = listing.item(row)
                run = (runs.find(w._session_project(item), item.data(Qt.ItemDataRole.UserRole))
                       if check_runs else None)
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
            {"title": "重命名", "icon_name": "rename", "callback": lambda: w._rename_session(item)},
            {"title": "导出", "icon_name": "export", "callback": lambda: w._export_session(item)},
            (None, None),
            # 删除不可逆：菜单里用红字与垃圾桶图标，别和上面几项长得一样。
            {"title": "删除", "icon_name": "trash", "callback": lambda: w._delete_session(item), "danger": True},
        ]
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is not None:
            # 置顶在两种主题下都可用。此前只在深色档注入，而且点了不生效——列表顺序
            # 根本没人读这个标志（见 docs/ui-component-audit.md 缺陷 3）。
            project = w._session_project(item)
            session_id = item.data(Qt.ItemDataRole.UserRole)
            pinned = navigation.is_pinned(session_id, project)
            actions.insert(0, {
                "title": "取消置顶" if pinned else "置顶",
                "icon_name": "unpin" if pinned else "pin",
                "callback": lambda: navigation.toggle_pin(session_id, project),
            })
        menu = self.session_popup_factory(w, actions, width=None, compact=True)
        w._session_menu = menu
        point = source.viewport().mapToGlobal(position)
        screen = QApplication.screenAt(point) or QApplication.primaryScreen()
        bounds = screen.availableGeometry()
        menu.move(min(point.x(), bounds.right()-menu.width()),
                  min(point.y(), bounds.bottom()-menu.height()))
        menu.show()

    def _ask_session_title(self, current):
        w = self.window
        dialog = RenameSessionDialog(w, current)
        try:
            return dialog.title_input.text() if dialog.exec() == QDialog.DialogCode.Accepted else None
        finally:
            dialog.deleteLater()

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
        registry = getattr(w, "project_registry", None)
        if registry is not None:
            view = registry.views.get(project)
            if view is not None and view.session_id == session_id:
                view.title = title
        runs = getattr(w, "session_runs", None)
        if runs is not None:
            run = runs.find(project, session_id)
            if run is not None:
                run.title = title
        if session_id == w.session_id and project == w.project:
            w._set_chat_title(title)
        w._refresh_sessions()
        w._set_status("会话已重命名", timeout_ms=3000)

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
        w._set_status(f"已导出到 {path}", timeout_ms=4000)

    def _delete_session(self, item):
        """侧栏菜单入口：删的是「选中的那条」，按列表项定位。"""
        w = self.window
        session_id = item.data(Qt.ItemDataRole.UserRole)
        project = w._session_project(item)
        # 与窗口命令删当前会话（_delete_current_session）同一道确认门：rmtree
        # 连检查点一起删掉，一次误点没有回头路，两个入口都不能少这一步。
        runs = getattr(w, "session_runs", None)
        run = runs.find(project, session_id) if runs is not None else None
        if run is not None and getattr(run, "running", False):
            prompt = f"会话「{item.text()}」正在运行，删除将停止当前任务并移除会话记录。此操作不可撤销。"
        else:
            prompt = f"删除会话「{item.text()}」？此操作不可撤销。"
        if not w._confirm("删除会话", prompt, "删除"):
            return
        self.delete_session_files(project, session_id)

    def _reset_ui_after_stopped_current_run(self):
        w = self.window
        w._pending_prompt = None
        w._compacting = False
        w.busy = False
        w._cancel_requested = threading.Event()
        transcript = getattr(w, "transcript", None)
        if transcript is not None:
            transcript.set_busy(False)
        send_controls = getattr(w, "send_controls", None)
        send_button = getattr(w, "send_button", None)
        if send_controls is not None and send_button is not None:
            send_controls.setCurrentWidget(send_button)
        permission_menu = getattr(w, "permission_menu", None)
        if permission_menu is not None:
            permission_menu.setEnabled(not getattr(w, "plan_mode", False))
        input_changed = getattr(w, "_input_changed", None)
        if callable(input_changed):
            input_changed()
        sync_sleep = getattr(w, "_sync_sleep_guard", None)
        if callable(sync_sleep):
            sync_sleep()
        clear_toast = getattr(w, "_clear_transient_toast", None)
        if callable(clear_toast):
            clear_toast("正在检查提示词策略…")
            clear_toast("正在等待会话写入完成…")

    def delete_session_files(self, project, session_id):
        """删除会话：先停止/放句柄，再删文件，最后清索引。

        活着的会话把 ``conversation.jsonl`` 以 ``open("ab")`` 常开（sessions.Writer），
        Windows 不允许删仍被打开的文件。旧实现在这里直接 rmtree，于是「刚聊完、想
        删掉的这一场」永远失败（WinError 32）。顺序改成：

        1. 运行轮直接停止并释放（``force=True``）：取消异步任务、拒绝挂起授权、
           标记 controller 废弃以防止取消收尾重新写盘、终止后台命令并关闭句柄；
        2. 删的是当前会话就先 ``SessionController.close()``——非运行态只放句柄、
           不换身份，所以删除失败时用户还留在原来那一场（``ensure_writer`` 会在
           下一条消息时惰性重开文件，档案本来也还在）；若停掉的是正在运行的当前
           会话，则更换新的 ``SessionController`` 并复位空闲态；
        3. 删目录；成功后才 ``new_chat()``，让窗口落到一个全新身份上，不会把刚删
           掉的档案写回来；
        4. 清内存页缓存/会话状态、置顶、最近访问记录与后台命令。

        侧栏菜单（``_delete_session``）与窗口命令（``_delete_current_session``）
        共用这一条流程——删除只有一个实现，句柄顺序不会在某个入口漏掉。
        """
        w = self.window
        runs = getattr(w, "session_runs", None)
        existing_run = runs.find(project, session_id) if runs is not None else None
        was_running = bool(existing_run is not None and getattr(existing_run, "running", False))
        if not w.session_runs.release(project, session_id, force=True):
            w._set_status("请先停止这个会话的任务，再删除会话。", timeout_ms=3000)
            return False
        current = w.session_id == session_id and Path(project).resolve() == Path(w.project).resolve()
        if current and not was_running:
            w.session_controller.close()
        session_dir = None
        try:
            from codepulse.sessions import get_session_file_path
            session_dir = get_session_file_path(project, session_id).parent
        except (OSError, ValueError):
            session_dir = None
        from codepulse.tool.static_preview import previews
        previews.close_scope(project, session_id)
        if session_dir is not None:
            workspace = getattr(w, "file_workspace", None)
            if workspace is not None and hasattr(workspace, "close_session_paths"):
                workspace.close_session_paths(session_dir)
        try:
            removed = delete_session(project, session_id)
            if not removed and not was_running:
                raise FileNotFoundError("会话不存在")
        except (OSError, ValueError) as exc:
            if current and was_running:
                from codepulse.session.controller import SessionController
                fresh = SessionController(w.project)
                fresh.bind(w.project, w.conversation, session_id)
                w.session_controller = fresh
                self._reset_ui_after_stopped_current_run()
            w._refresh_sessions()
            w._set_status(f"删除失败：{exc}", timeout_ms=5000)
            return False
        from codepulse.artifacts import release_session_deliverables
        release_session_deliverables(Path(project), session_id)
        if current:
            if was_running:
                from codepulse.session.controller import SessionController
                w.session_controller = SessionController(w.project)
                self._view_key = None
                self._reset_ui_after_stopped_current_run()
            w.new_chat()
            if was_running:
                self._reset_ui_after_stopped_current_run()
        # 会话没了，它名下的后台命令与子 Agent 也失去查看入口：顺手终止，别留下孤儿进程。
        from codepulse.background import background_hub, scope_key
        from codepulse.desktop.chat.desktop_runs import cancel_session_subagents
        background_hub().kill_scope(scope_key(project, session_id))
        cancel_session_subagents(w, project, session_id)
        self._forget_view_state(project, session_id)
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
        runs = getattr(w, "session_runs", None)
        if runs is not None and hasattr(runs, "forget_completed"):
            runs.forget_completed(project, session_id)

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
            ids = [meta.session_id for meta in _dc_list_sessions(str(project))]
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
            session_dir = None
            try:
                from codepulse.sessions import get_session_file_path
                session_dir = get_session_file_path(str(project), session_id).parent
            except (OSError, ValueError):
                session_dir = None
            from codepulse.tool.static_preview import previews
            previews.close_scope(project, session_id)
            if session_dir is not None:
                workspace = getattr(w, "file_workspace", None)
                if workspace is not None and hasattr(workspace, "close_session_paths"):
                    workspace.close_session_paths(session_dir)
            try:
                if delete_session(str(project), session_id):
                    deleted += 1
                    from codepulse.artifacts import release_session_deliverables
                    release_session_deliverables(project, session_id)
            except (OSError, ValueError):
                failed += 1
                continue
            # 会话没了，它名下的后台命令与子 Agent 也失去查看入口：顺手终止，别留孤儿进程。
            from codepulse.background import background_hub, scope_key
            from codepulse.desktop.chat.desktop_runs import cancel_session_subagents
            background_hub().kill_scope(scope_key(project, session_id))
            cancel_session_subagents(w, project, session_id)
            self._forget_view_state(project, session_id)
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

