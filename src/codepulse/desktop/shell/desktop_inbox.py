"""Cross-session Inbox page built strictly with Usage dashboard primitives and typography."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import time

from PySide6.QtCore import QEvent, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from codepulse.automation.paths import automation_home
from codepulse.desktop.shell.desktop_usage_kit import (
    PillSegmentButton as _PillSegmentButton,
    RefreshIconButton as _RefreshIconButton,
    SegmentedTrack as _SegmentedTrack,
    USAGE_MARGIN_BOTTOM,
    USAGE_MARGIN_H,
    USAGE_MARGIN_TOP,
    UsageAccentBadge,
    UsageCard as _UsageCard,
    UsageKpiCard as _UsageKpiCard,
    UsagePillButton as _UsagePillButton,
    UsageRowRule,
    UsageStatusDot,
    ensure_kit_icons as _ensure_compact_icons,
    paint_card_row_hover,
    style_usage_label,
    usage_max_width,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scaling import (
    hold_typography,
    mark_deferred_typography,
    sync_deferred_typography_on_show,
)
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.glass.surface import window_corner_radius, window_surface_path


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
            if self._hovered:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#1c1e26") if theme.is_dark() else QColor("#f1f3f7"))
                p.drawRoundedRect(QRectF(0, 0, self.width(), self.height()), 6.0, 6.0)
            ink = theme.token_color("ink" if self._hovered else "muted")
            sz = ui_px(14)
            ix = round((self.width() - sz) / 2.0)
            iy = round((self.height() - sz) / 2.0)
            glyph(self._symbol, ink.name(), self.devicePixelRatioF(), size=sz).paint(p, ix, iy, sz, sz)


@dataclass(frozen=True)
class InboxItem:
    key: str
    kind: str          # 'waiting' | 'error' | 'done' | 'schedule'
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


def unseen_automation_runs(project: Path | str | None = None, *, limit: int = 20) -> list[dict]:
    db_path = automation_home() / "tasks.sqlite3"
    if not db_path.exists():
        return []
    try:
        with contextlib.closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.05)) as db:
            db.row_factory = sqlite3.Row
            if project is not None:
                proj_str = str(Path(project).resolve())
                rows = db.execute(
                    "SELECT r.id, r.task_id, r.status, r.result, r.finished AS ended_at, t.project, t.spec "
                    "FROM runs r JOIN tasks t ON t.id = r.task_id "
                    "WHERE r.seen = 0 AND r.status != 'running' AND t.project = ? "
                    "ORDER BY r.finished DESC LIMIT ?",
                    (proj_str, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT r.id, r.task_id, r.status, r.result, r.finished AS ended_at, t.project, t.spec "
                    "FROM runs r JOIN tasks t ON t.id = r.task_id "
                    "WHERE r.seen = 0 AND r.status != 'running' "
                    "ORDER BY r.finished DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
    except (OSError, sqlite3.Error):
        return []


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
                    "UPDATE runs SET seen = 1 WHERE seen = 0 AND status != 'running' AND project = ? AND task_id = ?",
                    (proj_str, tid),
                )
                return int(cur.rowcount or 0)
    except (OSError, sqlite3.Error):
        return 0


def collect_inbox_items(window) -> list[InboxItem]:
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
        if getattr(run, "waiting", False):
            key = f"run:waiting:{source}"
            if key not in dismissed:
                items.append(InboxItem(key, "waiting", title, "等待你的授权", space, ts, "去授权", sid, Path(proj) if proj else None))
        elif getattr(run, "had_error", False) or getattr(run, 'blocked', False) or getattr(run, 'partial', False):
            key = f"run:error:{source}"
            if key not in dismissed:
                reason = (
                    "执行失败或请求中断" if getattr(run, 'had_error', False)
                    else "任务未完成，查看原因" if getattr(run, 'blocked', False)
                    else "任务部分完成，请核对验收结果"
                )
                items.append(InboxItem(key, "error", title, reason, space, ts, "查看", sid, Path(proj) if proj else None))
        elif not getattr(run, "running", True) and not getattr(run, "was_cancelled", False):
            if getattr(run, "needs_input", False):
                key = f"run:question:{source}"
                if key not in dismissed:
                    items.append(InboxItem(key, "waiting", title, "等待你补充信息", space, ts,
                                           "去回答", sid, Path(proj) if proj else None))
                continue
            key = f"run:done:{source}"
            if key not in dismissed:
                items.append(InboxItem(key, "done", title, "后台任务已完成", space, ts, "查看", sid, Path(proj) if proj else None))

    for row in unseen_automation_runs(None, limit=15):
        run_id = str(row.get("id") or "")
        status = str(row.get("status") or "")
        key = f"auto:{run_id}"
        if key in dismissed:
            continue
        title = str(row.get("task_id") or "定时任务")
        try:
            spec = json.loads(row.get("spec") or "{}")
            if isinstance(spec, dict) and (spec.get("name") or spec.get("title")):
                title = str(spec.get("name") or spec.get("title"))
        except Exception:
            pass
        proj_path = Path(row["project"]) if row.get("project") else None
        is_err = status in {"failed", "error", "interrupted"}
        raw_result = str(row.get("result") or "").strip()
        summary = raw_result.splitlines()
        subtitle = summary[0][:72] if summary else ("定时任务运行失败" if is_err else "定时任务已完成")
        ts = _parse_run_timestamp(row.get("ended_at"), now)
        task_id = str(row.get("task_id") or "") or None
        items.append(InboxItem(
            key, "error" if is_err else "schedule", title, subtitle,
            proj_path.name if proj_path else "", ts, "查看",
            project=proj_path, is_automation=True, task_id=task_id, detail=raw_result,
        ))

    priority = {"waiting": 0, "error": 1, "schedule": 2, "done": 3}
    items.sort(key=lambda it: (priority.get(it.kind, 9), -it.timestamp))
    return items


def inbox_badge_tone(window) -> str | None:
    items = collect_inbox_items(window)
    if not items:
        return None
    return "danger" if any(it.kind in {"waiting", "error"} for it in items) else "accent"


_UNSET = object()


def automation_badge_tone(window, project: object = _UNSET) -> str | None:
    if project is _UNSET:
        project = getattr(window, "project", None)
    dismissed: set[str] = getattr(window, "_inbox_dismissed_keys", set())
    rows = unseen_automation_runs(project, limit=10)
    active = [r for r in rows if f"auto:{r.get('id')}" not in dismissed]
    if not active:
        return None
    return "danger" if any(str(r.get("status") or "") in {"failed", "error", "interrupted"} for r in active) else "accent"


def _kind_symbol(kind: str) -> str:
    if kind == "waiting":
        return "kit_bell"
    if kind == "error":
        return "kit_alert"
    if kind == "schedule":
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


class _InboxRow(QFrame):
    """Usage-grade inbox row with tinted rounded-square icon badge and pill CTA."""

    def __init__(
        self,
        item: InboxItem,
        on_open,
        on_dismiss,
        *,
        show_rule: bool = False,
        round_bottom: bool = False,
        card_radius: int = 12,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.item = item
        self._has_rule = bool(show_rule)
        self._round_bottom = bool(round_bottom)
        self._card_radius = card_radius
        self._hovered = False
        self.setObjectName("inboxRow")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        wrap = QVBoxLayout(self)
        wrap.setContentsMargins(0, 0, 0, 0)
        wrap.setSpacing(0)
        if show_rule:
            wrap.addWidget(UsageRowRule(self))

        inner = QWidget(self)
        row = QHBoxLayout(inner)
        row.setContentsMargins(ui_px(16), ui_px(11), ui_px(14), ui_px(11))
        row.setSpacing(ui_px(12))

        row.addWidget(
            UsageAccentBadge(_kind_symbol(item.kind), tone=_kind_tone(item.kind), size=28, icon_size=14, radius=7.0, parent=inner),
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(ui_px(2))

        title_line = QHBoxLayout()
        title_line.setContentsMargins(0, 0, 0, 0)
        title_line.setSpacing(ui_px(7))
        title_lbl = QLabel(item.title, inner)
        style_usage_label(title_lbl, 13, 500, color="@ink")
        title_line.addWidget(title_lbl, 0)
        if item.space_name:
            space_lbl = QLabel(item.space_name, inner)
            space_lbl.setObjectName("inboxSpaceTag")
            style_usage_label(
                space_lbl,
                11,
                400,
                color="@muted",
                extra_css="background:@hover; border-radius:5px; padding:1px 6px;",
            )
            title_line.addWidget(space_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        title_line.addStretch(1)
        text_col.addLayout(title_line)

        sub_lbl = QLabel(item.subtitle, inner)
        style_usage_label(sub_lbl, 12, 400, color="@ink_soft")
        text_col.addWidget(sub_lbl)
        row.addLayout(text_col, 1)

        rel = _format_relative(item.timestamp)
        if rel:
            ts_lbl = QLabel(rel, inner)
            style_usage_label(ts_lbl, 11.5, 400, color="@muted", tnum=True)
            row.addWidget(ts_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        open_btn = _UsagePillButton(item.action_label, height=26, primary=(item.kind == "waiting"), parent=inner)
        open_btn.clicked.connect(lambda _c=False, it=item: on_open(it))
        row.addWidget(open_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        done_btn = _MiniIconButton("compact_check", "标记已读", inner)
        done_btn.clicked.connect(lambda _c=False, it=item: on_dismiss(it))
        row.addWidget(done_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        wrap.addWidget(inner)
        theme.style_widget(self, "QFrame#inboxRow { background:transparent; border:0; }")

    def event(self, event) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self.update()
        return super().event(event)

    def hideEvent(self, event) -> None:
        self._hovered = False
        super().hideEvent(event)

    def paintEvent(self, event) -> None:
        if self._hovered:
            top = 1 if self._has_rule else 0
            rect = QRectF(0.0, float(top), float(self.width()), max(0.0, float(self.height() - top)))
            with QPainter(self) as p:
                paint_card_row_hover(p, rect, card_radius=self._card_radius, round_bottom=self._round_bottom)
        super().paintEvent(event)


class InboxPage(QWidget):
    """Cross-session Inbox strictly aligned to Usage dashboard design standard."""

    FILTERS = (
        ("all", "全部"),
        ("waiting", "待回应"),
        ("error", "未完成"),
        ("done", "已完成"),
    )

    def paintEvent(self, event) -> None:
        if theme.animation_enabled():
            return
        bg = theme.token_color("canvas" if theme.is_dark() else "page")
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            painter.fillPath(window_surface_path(self), bg)

    def __init__(self, window) -> None:
        super().__init__(window)
        self.w = window
        self._filter = "all"
        self._dismissed_session_count = 0
        self.setObjectName("inboxPage")
        self.setProperty("_codepulseDeferredTheme", True)
        self._rendered_theme_key = (theme.is_dark(), theme.animation_enabled())
        self._refreshing_theme = False

        root_outer = QVBoxLayout(self)
        root_outer.setContentsMargins(0, 0, 0, 0)
        root_outer.setSpacing(0)

        self._scroll = RevealScrollArea(self, bottom_inset=8)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setStyleSheet("QScrollArea { background:transparent; border:0; }")
        self._scroll.viewport().setStyleSheet("background:transparent;")
        root_outer.addWidget(self._scroll, 1)

        canvas = QWidget(self._scroll)
        canvas.setStyleSheet("background:transparent;")
        canvas_layout = QVBoxLayout(canvas)
        canvas_layout.setContentsMargins(ui_px(USAGE_MARGIN_H), ui_px(USAGE_MARGIN_TOP), ui_px(USAGE_MARGIN_H), ui_px(USAGE_MARGIN_BOTTOM))
        canvas_layout.setSpacing(0)

        inner = QWidget(canvas)
        inner.setMaximumWidth(usage_max_width())
        inner.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        row_wrap = QHBoxLayout()
        row_wrap.setContentsMargins(0, 0, 0, 0)
        row_wrap.addStretch(1)
        row_wrap.addWidget(inner, 100)
        row_wrap.addStretch(1)
        canvas_layout.addLayout(row_wrap)
        canvas_layout.addStretch(1)
        self._scroll.setWidget(canvas)

        outer = QVBoxLayout(inner)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(ui_px(10))

        # Single-row Usage-grade toolbar (status summary on left, contextual actions on right)
        bar = QHBoxLayout()
        bar.setSpacing(ui_px(8))
        self._status_dot = UsageStatusDot("muted", inner)
        bar.addWidget(self._status_dot, 0, Qt.AlignmentFlag.AlignVCenter)

        self._summary_lbl = QLabel("暂无新通知", inner)
        style_usage_label(self._summary_lbl, 12, 400, color="@muted", tnum=True)
        bar.addWidget(self._summary_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        bar.addStretch(1)

        self._clear_btn = _UsagePillButton("全部已读", height=34, parent=inner)
        self._clear_btn.clicked.connect(self._dismiss_all)
        self._clear_btn.hide()
        bar.addWidget(self._clear_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._refresh_btn = _RefreshIconButton(inner)
        self._refresh_btn.setToolTip("刷新")
        self._refresh_btn.setAccessibleName("刷新收件箱")
        self._refresh_btn.clicked.connect(self.refresh)
        bar.addWidget(self._refresh_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(bar)

        # 4-column compact KPI summary strip aligned 1-to-1 with filter categories
        kpi_grid = QGridLayout()
        kpi_grid.setContentsMargins(0, 0, 0, 0)
        kpi_grid.setHorizontalSpacing(ui_px(10))
        kpi_grid.setVerticalSpacing(ui_px(10))
        self._kpi_all = _UsageKpiCard(
            "全部通知", "0", "跨会话与定时汇总", "kit_inbox", "muted",
            on_click=lambda: self._set_filter("all"),
            tooltip="查看全部通知",
            parent=inner,
        )
        self._kpi_waiting = _UsageKpiCard(
            "待回应", "0", "暂无授权或提问", "kit_bell", "muted",
            on_click=lambda: self._toggle_filter("waiting"),
            tooltip="筛选待回应",
            parent=inner,
        )
        self._kpi_error = _UsageKpiCard(
            "未完成", "0", "暂无异常或中断", "kit_alert", "muted",
            on_click=lambda: self._toggle_filter("error"),
            tooltip="筛选未完成",
            parent=inner,
        )
        self._kpi_done = _UsageKpiCard(
            "已完成", "0", "暂无结果回报", "compact_check", "muted",
            on_click=lambda: self._toggle_filter("done"),
            tooltip="筛选已完成",
            parent=inner,
        )
        self._kpi_cards = (self._kpi_all, self._kpi_waiting, self._kpi_error, self._kpi_done)
        for idx, card in enumerate(self._kpi_cards):
            kpi_grid.addWidget(card, 0, idx)
            kpi_grid.setColumnStretch(idx, 1)
        outer.addLayout(kpi_grid)

        # Main notifications card with card-level segmented filter (matching Usage dashboard)
        self._sheet = _UsageCard(inner, radius=12)
        sheet_col = QVBoxLayout(self._sheet)
        sheet_col.setContentsMargins(1, 1, 1, 1)
        sheet_col.setSpacing(0)

        sheet_hdr = QWidget(self._sheet)
        sheet_hdr.setMinimumHeight(ui_px(44))
        hdr_row = QHBoxLayout(sheet_hdr)
        hdr_row.setContentsMargins(ui_px(16), ui_px(8), ui_px(14), ui_px(8))
        hdr_row.setSpacing(ui_px(10))

        self._sheet_title = QLabel("通知列表", sheet_hdr)
        style_usage_label(self._sheet_title, 13, 500, color="@ink")
        hdr_row.addWidget(self._sheet_title, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr_row.addStretch(1)

        self._seg = _SegmentedTrack(sheet_hdr)
        self._filter_buttons: dict[str, _PillSegmentButton] = {}
        for key, label in self.FILTERS:
            btn = _PillSegmentButton(label, self._seg)
            btn.setChecked(key == self._filter)
            btn.clicked.connect(lambda _c=False, k=key: self._set_filter(k))
            self._filter_buttons[key] = btn
            self._seg._row.addWidget(btn)
        self._seg.hide()
        hdr_row.addWidget(self._seg, 0, Qt.AlignmentFlag.AlignVCenter)

        self._sheet_meta = QLabel("0 项", sheet_hdr)
        style_usage_label(self._sheet_meta, 11.5, 400, color="@muted", tnum=True)
        hdr_row.addWidget(self._sheet_meta, 0, Qt.AlignmentFlag.AlignVCenter)

        sheet_col.addWidget(sheet_hdr)
        sheet_col.addWidget(UsageRowRule(self._sheet))

        self._list_host = QWidget(self._sheet)
        self._list_host.setStyleSheet("background:transparent;")
        self._list_layout = QVBoxLayout(self._list_host)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(0)
        sheet_col.addWidget(self._list_host)
        outer.addWidget(self._sheet)

        self._timer = QTimer(self)
        self._timer.setInterval(3000)
        self._timer.timeout.connect(self._on_tick)

        self.refresh()
        mark_deferred_typography(self)

    def _refresh_theme_palette(self) -> None:
        if getattr(self, "_refreshing_theme", False):
            return
        self._refreshing_theme = True
        try:
            theme.refresh_widgets(self)
            for card in self._kpi_cards:
                card.refresh_theme()
            self._status_dot.update()
            self._rendered_theme_key = (theme.is_dark(), theme.animation_enabled())
            self.update()
            for child in self.findChildren(QWidget):
                child.update()
            if self.isVisible():
                self.refresh()
        finally:
            self._refreshing_theme = False

    def _on_tick(self) -> None:
        if self.isVisible():
            self.refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        sync_deferred_typography_on_show(self)
        if getattr(self, "_rendered_theme_key", None) != (theme.is_dark(), theme.animation_enabled()):
            self._refresh_theme_palette()
        self.refresh()
        self._timer.start()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        self._dismissed_session_count = 0
        super().hideEvent(event)

    def _toggle_filter(self, key: str) -> None:
        self._set_filter("all" if self._filter == key else key)

    def _set_filter(self, key: str) -> None:
        self._filter = key
        for k, btn in self._filter_buttons.items():
            btn.setChecked(k == key)
        self.refresh()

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
        self._dismiss_store().add(item.key)
        self._persist_dismissed_automation([item])
        self._dismissed_session_count += 1
        self.refresh()
        rail = getattr(self.w, "left_rail", None)
        if rail is not None:
            rail._refresh_badges(force=True)

    def _dismiss_all(self) -> None:
        store = self._dismiss_store()
        all_items = collect_inbox_items(self.w)
        for item in all_items:
            store.add(item.key)
        self._persist_dismissed_automation(all_items)
        self._dismissed_session_count += len(all_items)
        self.refresh()
        rail = getattr(self.w, "left_rail", None)
        if rail is not None:
            rail._refresh_badges(force=True)

    def _open_item(self, item: InboxItem) -> None:
        if item.is_automation:
            if item.project is not None and not item.project.is_dir():
                detail = item.detail or item.subtitle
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
            self.w._open_automation()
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
            opened = lambda: self._dismiss_store().add(item.key)
            if item.project is None:
                view._open_session_by_id(item.session_id)
                opened()
            else:
                view._request_session_open(item.project, item.session_id, title=item.title,
                                           from_sidebar=True, interactive=True, on_opened=opened)
            return
        self.w._show_chat()

    def refresh(self) -> None:
        all_items = collect_inbox_items(self.w)
        n_total = len(all_items)
        n_waiting = sum(1 for it in all_items if it.kind == "waiting")
        n_error = sum(1 for it in all_items if it.kind == "error")
        n_schedule = sum(1 for it in all_items if it.kind == "schedule")
        n_done_total = sum(1 for it in all_items if it.kind in {"done", "schedule"})

        if n_total > 0:
            self._dismissed_session_count = 0
        elif self._filter != "all":
            self._filter = "all"
            for k, btn in self._filter_buttons.items():
                btn.setChecked(k == "all")

        counts = {
            "all": n_total,
            "waiting": n_waiting,
            "error": n_error,
            "done": n_done_total,
        }
        for key, base in self.FILTERS:
            n = counts.get(key, 0)
            btn = self._filter_buttons[key]
            btn.setText(f"{base} {n}" if n and key != "all" else base)
            btn._sync_metrics()
        self._seg.updateGeometry()
        self._seg.adjustSize()

        urgent = n_waiting + n_error
        self._kpi_all.set_data(
            str(n_total),
            f"{urgent} 项需优先关注" if urgent else ("跨会话与定时汇总" if not n_total else "均为后台与定时回报"),
            tone="blue" if n_total else "muted",
        )
        self._kpi_all.set_interactive(n_total > 0)
        self._kpi_all.set_selected(False)

        self._kpi_waiting.set_data(
            str(n_waiting),
            "需要你尽快回复" if n_waiting else "暂无授权或提问",
            tone="amber" if n_waiting else "muted",
        )
        self._kpi_waiting.set_interactive(n_waiting > 0 or self._filter == "waiting")
        self._kpi_waiting.set_selected(self._filter == "waiting")

        self._kpi_error.set_data(
            str(n_error),
            "请查看失败或中断原因" if n_error else "暂无异常或中断",
            tone="red" if n_error else "muted",
        )
        self._kpi_error.set_interactive(n_error > 0 or self._filter == "error")
        self._kpi_error.set_selected(self._filter == "error")

        done_sub = (
            f"含 {n_schedule} 条定时回报" if n_schedule else ("可点击回看会话" if n_done_total else "暂无结果回报")
        )
        self._kpi_done.set_data(
            str(n_done_total),
            done_sub,
            tone="green" if n_done_total else "muted",
        )
        self._kpi_done.set_interactive(n_done_total > 0 or self._filter == "done")
        self._kpi_done.set_selected(self._filter == "done")

        if self._filter == "all":
            shown = all_items
        elif self._filter == "done":
            shown = [it for it in all_items if it.kind in {"done", "schedule"}]
        else:
            shown = [it for it in all_items if it.kind == self._filter]

        if n_total > 0:
            dot_tone = "red" if n_error else ("amber" if n_waiting else "blue")
            summary_txt = f"共 {n_total} 项通知 · {urgent} 项需优先关注" if urgent else f"共 {n_total} 项通知"
        else:
            dot_tone = "muted"
            summary_txt = (
                f"已标记 {self._dismissed_session_count} 项已读 · 暂无新通知"
                if self._dismissed_session_count > 0
                else "暂无新通知"
            )
        self._status_dot.set_tone(dot_tone)
        self._summary_lbl.setText(summary_txt)
        self._clear_btn.setEnabled(bool(all_items))
        self._clear_btn.setVisible(bool(all_items))

        filter_titles = dict(self.FILTERS)
        if n_total > 0:
            title_suffix = f" · {filter_titles.get(self._filter, '')}" if self._filter != "all" else ""
            self._sheet_title.setText(f"通知列表{title_suffix}")
            self._seg.setVisible(True)
            self._sheet_meta.setVisible(False)
        else:
            self._sheet_title.setText("通知列表")
            self._seg.setVisible(False)
            self._sheet_meta.setText("0 项")
            self._sheet_meta.setVisible(True)

        while self._list_layout.count():
            child = self._list_layout.takeAt(0)
            widget = child.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

        if not shown:
            empty_wrap = QWidget(self._list_host)
            ec = QVBoxLayout(empty_wrap)
            ec.setContentsMargins(ui_px(40), ui_px(44), ui_px(40), ui_px(46))
            ec.setSpacing(ui_px(8))
            ec.setAlignment(Qt.AlignmentFlag.AlignCenter)

            ec.addWidget(
                UsageAccentBadge("kit_inbox", tone="muted", size=38, icon_size=18, radius=10.0, parent=empty_wrap),
                0,
                Qt.AlignmentFlag.AlignHCenter,
            )
            if self._filter != "all":
                title_txt = "该分类下暂无通知"
                hint_txt = "切换到「全部」可查看其他分类的未读通知。"
            else:
                title_txt = "当前没有待处理的通知"
                hint_txt = "各会话中的授权请求、补充问题、执行异常和定时任务回报都会自动汇总在这里。"

            empty_t = QLabel(title_txt, empty_wrap)
            style_usage_label(empty_t, 13.5, 500, color="@ink")
            ec.addWidget(empty_t, 0, Qt.AlignmentFlag.AlignHCenter)

            hint_t = QLabel(hint_txt, empty_wrap)
            hint_t.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hint_t.setWordWrap(True)
            hint_t.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            style_usage_label(hint_t, 12, 400, color="@muted")
            ec.addWidget(hint_t)

            if self._filter != "all" and all_items:
                btn_row = QHBoxLayout()
                btn_row.setContentsMargins(0, ui_px(6), 0, 0)
                btn_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
                b_all = _UsagePillButton("查看全部通知", height=28, parent=empty_wrap)
                b_all.clicked.connect(lambda: self._set_filter("all"))
                btn_row.addWidget(b_all)
                ec.addLayout(btn_row)

            self._list_layout.addWidget(empty_wrap)
            empty_wrap.show()
            return

        for idx, item in enumerate(shown):
            row_widget = _InboxRow(
                item,
                self._open_item,
                self._dismiss_item,
                show_rule=idx > 0,
                round_bottom=(idx == len(shown) - 1),
                parent=self._list_host,
            )
            self._list_layout.addWidget(row_widget)
            row_widget.show()


def close_inbox(window) -> None:
    window._inbox_active = False
    page = getattr(window, "_inbox_page", None)
    if page is not None and window.main_stack.currentWidget() is page:
        window.main_stack.setCurrentWidget(window.chat_panel)


def open_inbox(window) -> None:
    window._plugin_return = False
    window._close_settings_page()
    if hasattr(window, "_close_auxiliary_pages"):
        window._close_auxiliary_pages(exclude="inbox")
    page = getattr(window, "_inbox_page", None)
    if page is None:
        with hold_typography():
            page = InboxPage(window)
            window._inbox_page = page
            window.main_stack.addWidget(page)
    window._inbox_active = True
    window.main_stack.setCurrentWidget(page)
    page.refresh()
    window.file_workspace.sync_visibility()
    window.reference_chrome.sync()
