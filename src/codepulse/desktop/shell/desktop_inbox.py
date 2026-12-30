"""Cross-session notifications anchored to the activity rail."""
from __future__ import annotations

import contextlib
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import sqlite3
import time

from PySide6.QtCore import QPoint, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from codepulse.automation.paths import automation_home
from codepulse.automation.outcomes import RUN_STATES, notification_kind
from codepulse.desktop.shell.desktop_activity_list import ActivityArtwork, ActivityRow, SectionLabel
from codepulse.desktop.shell.desktop_usage_kit import (
    PillSegmentButton as _PillSegmentButton,
    SegmentedTrack as _SegmentedTrack,
    UsageAccentBadge,
    UsageRowRule,
    ensure_kit_icons as _ensure_compact_icons,
    style_usage_label,
    usage_ui_font,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, WhitePopup
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea
from codepulse.desktop.theme.desktop_typography import ui_px


class _MiniIconButton(QPushButton):
    """Subtle 26x26 borderless icon button."""

    def __init__(self, symbol: str, tooltip: str, parent=None) -> None:
        super().__init__("", parent)
        self._symbol = symbol
        self._hovered = False
        sz = ui_px(26)
        self.setFixedSize(sz, sz)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip)

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:
        from codepulse.desktop.shell.desktop_aether import glyph

        _ensure_compact_icons()
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self._hovered or self.isChecked() or self.hasFocus():
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#1c1e26") if theme.is_dark() else QColor("#f3f3f3"))
                p.drawRoundedRect(QRectF(0, 0, self.width(), self.height()), 6.0, 6.0)
            ink = theme.token_color("link" if self.isChecked() else "ink" if self._hovered else "muted")
            sz = ui_px(17)
            ix = round((self.width() - sz) / 2.0)
            iy = round((self.height() - sz) / 2.0)
            glyph(self._symbol, ink.name(), self.devicePixelRatioF(), size=sz).paint(p, ix, iy, sz, sz)


@dataclass(frozen=True)
class InboxItem:
    key: str
    kind: str          # 'waiting' | 'error' | 'done' | 'schedule' | 'skipped'
    title: str
    subtitle: str
    space_name: str
    timestamp: float
    action_label: str = "查看"
    session_id: str | None = None
    project: Path | None = None
    is_automation: bool = False
    task_id: str | None = None
    detail: str = ""


def _format_relative(ts: float, now: float | None = None) -> str:
    if not ts or ts <= 0:
        return ""
    ref = time.time() if now is None else now
    delta = max(0, int(ref - ts))
    if delta < 10:
        return "刚刚"
    if delta < 60:
        return f"{delta}秒前"
    mins = delta // 60
    if mins < 60:
        return f"{mins}分钟前"
    hours = mins // 60
    if hours < 24:
        return f"{hours}小时前"
    days = hours // 24
    return f"{days}天前"


def _parse_run_timestamp(value: object, fallback: float) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip()).timestamp()
        except (ValueError, OSError, OverflowError):
            pass
    return fallback


def _unseen_rows(columns, *, project=None, suffix="", args=()):
    """Keep project scope and the definition of unread identical for all queries."""
    db_path = automation_home() / "tasks.sqlite3"
    if not db_path.exists():
        return []
    sql = (f"SELECT {columns} FROM runs r JOIN tasks t ON t.id = r.task_id AND t.project = r.project "
           "WHERE r.seen = 0 AND r.status NOT IN ('running','queued') ")
    try:
        if project is not None:
            sql += "AND r.project = ? "
            args = (str(Path(project).resolve()), *args)
        with contextlib.closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.05)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(sql + suffix, args)]
    except (OSError, sqlite3.Error):
        return []


def unseen_automation_runs(project: Path | str | None = None, *, limit: int | None = 20,
                           preview=False) -> list[dict]:
    # A full run may contain 32k characters. The inbox needs one line only.
    result = "substr(trim(r.result), 1, 128)" if preview else "r.result"
    return _unseen_rows(
        f"r.id, r.task_id, r.name, r.status, {result} AS result, r.finished AS ended_at, r.project",
        project=project, suffix="ORDER BY r.finished DESC, r.rowid DESC LIMIT ?",
        args=(-1 if limit is None else max(0, limit),))


def automation_counts(project=None):
    counts = {}
    for row in _unseen_rows("r.status, count(*) AS n", project=project, suffix="GROUP BY r.status"):
        kind = notification_kind(row["status"])
        counts[kind] = counts.get(kind, 0) + row["n"]
    return counts


def mark_automation_runs_seen(run_ids: list[str] | set[str] | tuple[str, ...]) -> int:
    ids = [str(rid).strip() for rid in run_ids if str(rid).strip()]
    if not ids:
        return 0
    db_path = automation_home() / "tasks.sqlite3"
    if not db_path.exists():
        return 0
    updated = 0
    try:
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=1.0)) as db:
            with db:
                for start in range(0, len(ids), 500):
                    chunk = ids[start:start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = db.execute(
                        f"UPDATE runs SET seen = 1 WHERE seen = 0 AND id IN ({placeholders})",
                        tuple(chunk),
                    )
                    updated += int(cur.rowcount or 0)
        return updated
    except (OSError, sqlite3.Error):
        return 0


def mark_automation_task_runs_seen(project: Path | str, task_id: str) -> int:
    tid = str(task_id or "").strip()
    if not tid:
        return 0
    db_path = automation_home() / "tasks.sqlite3"
    if not db_path.exists():
        return 0
    try:
        proj_str = str(Path(project).resolve())
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=1.0)) as db:
            with db:
                cur = db.execute(
                    "UPDATE runs SET seen = 1 WHERE seen = 0 AND status NOT IN ('running','queued') AND project = ? AND task_id = ?",
                    (proj_str, tid),
                )
                return int(cur.rowcount or 0)
    except (OSError, sqlite3.Error):
        return 0


def awaiting_approval(window, run) -> bool:
    if getattr(run, "waiting", False):
        return True
    current = getattr(getattr(window, "_approvals", None), "current", None)
    return (current is not None and getattr(run, "controller", None) is getattr(window, "session_controller", None)
            and not current.future.done())


def _session_items(window) -> list[InboxItem]:
    dismissed: set[str] = getattr(window, "_inbox_dismissed_keys", set())
    items: list[InboxItem] = []
    now = time.time()
    mono_now = time.monotonic()

    manager = getattr(window, "session_runs", None)
    runs_map = getattr(manager, "runs", None) or {}
    for run in list(runs_map.values()):
        ctrl = getattr(run, "controller", None)
        sid = getattr(ctrl, "session_id", None) if ctrl is not None else None
        proj = getattr(ctrl, "project", None) if ctrl is not None else None
        space = Path(proj).name if proj else ""
        title = (getattr(run, "title", "") or "未命名会话").strip()
        finished_mono = getattr(run, "finished_at", None)
        ts = (now - max(0.0, mono_now - float(finished_mono))) if finished_mono is not None else now

        identity = getattr(ctrl, 'identity', None)
        turn = getattr(identity, 'turn_id', '') or id(run)
        source = (str(proj), sid, turn)
        if awaiting_approval(window, run):
            key = f"run:waiting:{source}"
            if key not in dismissed:
                items.append(InboxItem(key, "waiting", title, "等待你的授权", space, ts, "去授权", sid, Path(proj) if proj else None))
        elif not getattr(run, "running", True):
            if getattr(run, "had_error", False):
                key = f"run:error:{source}"
                if key not in dismissed:
                    items.append(InboxItem(key, "error", title, "执行失败或请求中断", space, ts, "查看", sid, Path(proj) if proj else None))
            elif not getattr(run, "was_cancelled", False):
                if getattr(run, "needs_input", False):
                    key = f"run:question:{source}"
                    if key not in dismissed:
                        items.append(InboxItem(key, "waiting", title, "等待你补充信息", space, ts,
                                               "去回答", sid, Path(proj) if proj else None))
                elif getattr(run, "blocked", False):
                    key = f"run:error:{source}"
                    if key not in dismissed:
                        items.append(InboxItem(key, "error", title, "任务受阻，请查看原因", space, ts, "查看", sid, Path(proj) if proj else None))
                elif getattr(run, "partial", False):
                    key = f"run:error:{source}"
                    if key not in dismissed:
                        items.append(InboxItem(key, "error", title, "任务部分完成，请核对验收结果", space, ts, "查看", sid, Path(proj) if proj else None))
                else:
                    key = f"run:done:{source}"
                    if key not in dismissed:
                        items.append(InboxItem(key, "done", title, "后台任务已完成", space, ts, "查看", sid, Path(proj) if proj else None))

    return items


def collect_inbox_items(window) -> list[InboxItem]:
    items = _session_items(window)
    now = time.time()
    for row in unseen_automation_runs(None, limit=None, preview=True):
        run_id = str(row.get("id") or "")
        status = str(row.get("status") or "")
        key = f"auto:{run_id}"
        title = str(row.get("name") or row.get("task_id") or "定时任务")
        proj_path = Path(row["project"]) if row.get("project") else None
        kind = notification_kind(status)
        raw_result = str(row.get("result") or "").strip()
        summary = raw_result.splitlines()
        label = RUN_STATES.get(status, "状态未知")
        subtitle = summary[0][:72] if summary else f"定时任务{label}"
        if summary and kind != "schedule":
            subtitle = f"{label} · {subtitle}"
        ts = _parse_run_timestamp(row.get("ended_at"), now)
        task_id = str(row.get("task_id") or "") or None
        items.append(InboxItem(
            key, kind, title, subtitle,
            proj_path.name if proj_path else "", ts, "查看",
            project=proj_path, is_automation=True, task_id=task_id, detail=raw_result,
        ))

    priority = {"waiting": 0, "error": 1, "schedule": 2, "done": 3}
    items.sort(key=lambda it: (priority.get(it.kind, 9), -it.timestamp))
    return items


def _badge_tone(kinds):
    if "waiting" in kinds:
        return "warning"
    if "error" in kinds:
        return "danger"
    return "accent" if kinds else None


def inbox_counts(window):
    counts = automation_counts()
    for item in _session_items(window):
        counts[item.kind] = counts.get(item.kind, 0) + 1
    return counts


def inbox_badge_tone(window, items=None) -> str | None:
    return _badge_tone(inbox_counts(window) if items is None else {it.kind for it in items})


_UNSET = object()


def automation_badge_tone(window, project: object = _UNSET, *, rows=None) -> str | None:
    if project is _UNSET:
        project = getattr(window, "project", None)
    if rows is not None:
        return _badge_tone({notification_kind(row["status"]) for row in rows})
    return _badge_tone(automation_counts(project))


def _kind_symbol(kind: str) -> str:
    if kind == "waiting":
        return "kit_bell"
    if kind == "error":
        return "kit_alert"
    if kind in {"schedule", "skipped"}:
        return "clock"
    return "compact_check"


def _kind_tone(kind: str) -> str:
    if kind == "waiting":
        return "warning"
    if kind == "error":
        return "danger"
    if kind == "done":
        return "green"
    return "blue"


class _InboxRow(ActivityRow):
    def __init__(self, item: InboxItem, on_open, on_dismiss, parent):
        super().__init__(parent, item.title, lambda: on_open(item), compact=True)
        self.item = item
        self.highlight = item.kind == "waiting"
        self.line.insertWidget(0, UsageAccentBadge(
            _kind_symbol(item.kind), tone=_kind_tone(item.kind), size=30, icon_size=17,
            radius=ui_px(9), parent=self))
        detail = " · ".join(filter(None, (item.subtitle, item.space_name)))
        self.add_text(detail)
        self.setAccessibleDescription(detail)
        if item.kind == "waiting":
            self.add_meta(item.action_label + " →", accent=True)
        else:
            self.add_meta(_format_relative(item.timestamp))
            done = _MiniIconButton("compact_check", "标记已读", self)
            done.clicked.connect(lambda: on_dismiss(item))
            self.add_action(done)


class InboxPage(WhitePopup):
    FILTERS = (("all", "全部"), ("waiting", "待处理"), ("done", "已完成"), ("skipped", "已跳过"), ("error", "异常"))
    corner_radius = 14

    def __init__(self, window) -> None:
        super().__init__(window)
        self.w = window
        self.trigger = window.left_rail.inbox_button
        PopupToggle.attach(self.trigger, self.isVisible, self.hide)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setAccessibleName("通知中心")
        self._filter = "all"
        self._signature = None
        self._page_size = 30
        self._visible_count = self._page_size
        outer = QVBoxLayout(self)
        outer.setContentsMargins(POPUP_MARGIN + 1, POPUP_MARGIN + ui_px(10),
                                 POPUP_MARGIN + 1, POPUP_MARGIN + ui_px(10))
        outer.setSpacing(ui_px(6))
        header = QHBoxLayout()
        header.setContentsMargins(ui_px(16), 0, ui_px(14), ui_px(4))
        title = QLabel("通知中心", self)
        style_usage_label(title, 16, 700, color="@ink")
        header.addWidget(title, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addStretch()
        self._filter_toggle = _MiniIconButton("clear_lines", "筛选通知", self)
        self._filter_toggle.setCheckable(True)
        self._filter_toggle.clicked.connect(self._toggle_filters)
        self._clear_btn = QPushButton("全部已读", self)
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.setFont(usage_ui_font(12, 400))
        theme.style_widget(self._clear_btn,
            "QPushButton { color:@muted; font-size:12px; background:transparent; border:0; padding:4px 6px; border-radius:6px; }"
            "QPushButton:hover, QPushButton:focus { color:@ink; background:@hover; }")
        self._clear_btn.setToolTip("将完成和异常通知标记为已读，保留待处理事项")
        self._clear_btn.clicked.connect(self._dismiss_all)
        header.addWidget(self._clear_btn)
        header.addWidget(self._filter_toggle)
        outer.addLayout(header)
        outer.addWidget(UsageRowRule(self))

        self._seg = _SegmentedTrack(self)
        self._filter_buttons = {}
        for key, label in self.FILTERS:
            btn = _PillSegmentButton(label, self._seg)
            btn.clicked.connect(lambda _c=False, k=key: self._set_filter(k))
            self._filter_buttons[key] = btn
            self._seg._row.addWidget(btn)
        filters = QHBoxLayout()
        filters.setContentsMargins(ui_px(14), 0, ui_px(14), 0)
        filters.addWidget(self._seg)
        filters.addStretch()
        outer.addLayout(filters)
        self._seg.hide()
        self._scroll = RevealScrollArea(self)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setStyleSheet("QScrollArea {background:transparent; border:0;}")
        self._scroll.viewport().setStyleSheet("background:transparent;")
        self._list_host = QWidget()
        self._list_host.setStyleSheet("background:transparent;")
        self._list_layout = QVBoxLayout(self._list_host)
        self._list_layout.setContentsMargins(ui_px(10), 0, ui_px(10), 0)
        self._list_layout.setSpacing(0)
        self._list_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._scroll.setWidget(self._list_host)
        outer.addWidget(self._scroll, 1)
        self._timer = QTimer(self)
        self._timer.setInterval(2500)
        self._timer.timeout.connect(self.refresh)

    def present(self):
        self._filter = "all"
        self._visible_count = self._page_size
        self._signature = None
        self._seg.hide()
        self._filter_toggle.setChecked(False)
        theme.refresh_widgets(self)
        self.refresh()
        self._scroll.verticalScrollBar().setValue(0)
        self.show()
        self._timer.start()
        self.w._inbox_active = True
        self.w.left_rail.sync_state()

    def hideEvent(self, event):
        self._timer.stop()
        self.w._inbox_active = False
        super().hideEvent(event)
        if not getattr(self.w, "_closing", False):
            self.w.left_rail.sync_state()

    def _toggle_filters(self):
        if self._seg.isHidden():
            self._seg.show()
            self._filter_toggle.setChecked(True)
        else:
            self._seg.hide()
            self._filter_toggle.setChecked(False)
            self._set_filter("all")
        self._place()

    def _load_more(self):
        self._visible_count += self._page_size
        self.refresh()

    def _set_filter(self, key):
        self._visible_count = self._page_size
        self._filter = key
        self.refresh()
        self._scroll.verticalScrollBar().setValue(0)

    def _dismiss_store(self) -> set[str]:
        store = getattr(self.w, "_inbox_dismissed_keys", None)
        if not isinstance(store, set):
            store = set()
            self.w._inbox_dismissed_keys = store
        return store

    @staticmethod
    def _persist_dismissed_automation(items: list[InboxItem]) -> None:
        run_ids = [
            it.key.removeprefix("auto:")
            for it in items
            if it.is_automation and it.key.startswith("auto:")
        ]
        if run_ids:
            mark_automation_runs_seen(run_ids)

    def _dismiss_item(self, item: InboxItem) -> None:
        if item.is_automation:
            self._persist_dismissed_automation([item])
        else:
            self._dismiss_store().add(item.key)
        self.refresh()
        rail = getattr(self.w, "left_rail", None)
        if rail is not None:
            rail._refresh_badges(force=True)

    def _dismiss_all(self) -> None:
        store = self._dismiss_store()
        # Freeze IDs at click time. New completions stay unread, including
        # those arriving while the chunked UPDATE is in progress.
        ids = [row["id"] for row in _unseen_rows("r.id, r.status")
               if notification_kind(row["status"]) != "waiting"]
        store.update(item.key for item in _session_items(self.w) if item.kind != "waiting")
        mark_automation_runs_seen(ids)
        self.refresh()
        rail = getattr(self.w, "left_rail", None)
        if rail is not None:
            rail._refresh_badges(force=True)

    def _open_item(self, item: InboxItem) -> None:
        close_inbox(self.w)
        if item.is_automation:
            if item.project is not None and not item.project.is_dir():
                rows = _unseen_rows("r.result", suffix="AND r.id = ?", args=(item.key.removeprefix("auto:"),))
                detail = (rows[0]["result"] if rows else item.detail) or item.subtitle
                body = f"定时任务「{item.title}」的工作目录已不存在：\n{item.project}"
                if detail:
                    body += f"\n\n{detail}"
                body += "\n\n是否将该通知标记为已读？"
                confirm = getattr(self.w, "_confirm", None)
                if callable(confirm):
                    if confirm("任务工作目录已不存在", body, "标记已读"):
                        self._dismiss_item(item)
                    return
                self._dismiss_item(item)
                return
            if item.project is not None and hasattr(self.w, "_set_project"):
                current = getattr(self.w, "project", None)
                if current is None or Path(current).resolve() != item.project.resolve():
                    self.w._set_project(item.project, opened=False, silent=True)
                    updated = getattr(self.w, "project", None)
                    if updated is None or Path(updated).resolve() != item.project.resolve():
                        return
            from codepulse.desktop.automation.desktop_automation import open_automation
            open_automation(self.w)
            page = getattr(self.w, "_automation_page", None)
            if page is not None and item.task_id:
                if page._find_task(item.task_id):
                    page.open_task(item.task_id)
                else:
                    page.pending_selection = item.task_id
            self._dismiss_item(item)
            return
        if item.session_id and hasattr(self.w, "conversation_view"):
            self.w._show_chat()
            view = self.w.conversation_view
            def opened():
                if item.kind != "waiting":
                    self._dismiss_store().add(item.key)
                rail = getattr(self.w, "left_rail", None)
                if rail is not None:
                    rail._refresh_badges(force=True)

            if item.project is None:
                view._open_session_by_id(item.session_id)
                opened()
            else:
                view._request_session_open(item.project, item.session_id, title=item.title,
                                           from_sidebar=True, interactive=True, on_opened=opened)
            return
        self.w._show_chat()

    def refresh(self) -> None:
        # Counts, filter and visible rows must come from the same snapshot.
        items = collect_inbox_items(self.w)
        counts = Counter(item.kind for item in items)
        if not items:
            self._filter = "all"
        filtered_items = [it for it in items if self._filter == "all"
                          or self._filter == ("done" if it.kind == "schedule" else it.kind)]
        page = filtered_items[:self._visible_count]
        signature = (self._filter, self._visible_count, counts,
                     [(it.key, it.kind, it.title, it.subtitle, _format_relative(it.timestamp)) for it in page])
        if self._signature == signature:
            return
        self._signature = signature
        waiting = counts.get("waiting", 0)
        total = sum(counts.values())
        self._clear_btn.setVisible(total > waiting)
        self._filter_toggle.setVisible(bool(total))
        if not total:
            self._seg.hide()
            self._filter_toggle.setChecked(False)
        for key, btn in self._filter_buttons.items():
            btn.setChecked(key == self._filter)
        filtered = len(filtered_items)
        while self._list_layout.count():
            widget = self._list_layout.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()

        def append(widget):
            self._list_layout.addWidget(widget)
            widget.show()

        if not page:
            if not total:
                artwork = ActivityArtwork(self._list_host, bell=True)
                self._list_layout.addWidget(artwork, 0, Qt.AlignmentFlag.AlignHCenter)
                artwork.show()
            empty = QLabel("暂无新通知" if not total else "这个分类下暂无通知", self._list_host)
            style_usage_label(empty, 13, 400, color="@muted")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setFixedHeight(ui_px(34 if not total else 60))
            append(empty)

        pending = [it for it in page if it.kind == "waiting"]
        recent = [it for it in page if it.kind != "waiting"]
        for title, group in (("需要处理", pending), ("最近通知", recent)):
            if not group:
                continue

            if self._filter == "all":
                count = waiting if group is pending else total - waiting
                append(SectionLabel(self._list_host, title, count, compact=True))
            for item in group:
                append(_InboxRow(item, self._open_item, self._dismiss_item, self._list_host))
        if len(page) < filtered:
            more = QPushButton(f"显示更多（剩余 {filtered - len(page)} 条）", self._list_host)
            more.clicked.connect(self._load_more)
            append(more)
        self._place()

    def refresh_typography(self) -> bool:
        changed = super().refresh_typography()
        if changed and hasattr(self, "_list_layout"):
            self._place()
        return changed

    def _place(self):
        bounds = self.trigger.screen().availableGeometry()
        margin = POPUP_MARGIN
        self._list_layout.invalidate()
        self._list_layout.activate()
        body_height = self._list_layout.sizeHint().height() + ui_px(4)
        self._scroll.setFixedHeight(min(body_height, ui_px(410), max(ui_px(80), bounds.height() - ui_px(168))))
        self.layout().invalidate()
        self.layout().activate()
        self.setFixedSize(min(ui_px(404) + 2 * margin, bounds.width() - 16), self.layout().sizeHint().height())
        anchor = QRect(self.trigger.mapToGlobal(QPoint()), self.trigger.size())
        self.move(anchored_position(self.size(), anchor.adjusted(0, -margin, 0, 0), "right",
                                    gap=ui_px(10) - margin, bounds=bounds, align="start"))


def close_inbox(window) -> None:
    page = getattr(window, "_inbox_page", None)
    if page is not None:
        page.hide()


def open_inbox(window) -> None:
    page = getattr(window, "_inbox_page", None)
    if page is not None and page.isVisible():
        page.hide()
        return
    window._dismiss_top_level_overlays(exclude="inbox")
    if page is None:
        page = window._inbox_page = InboxPage(window)
    page.present()
