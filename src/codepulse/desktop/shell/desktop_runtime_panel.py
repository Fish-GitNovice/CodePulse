"""Runtime & Diagnostics console built strictly with Usage dashboard primitives and typography."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import platform
import time

from PySide6.QtCore import QEvent, QRectF, QThread, QUrl, Qt, QTimer, Signal
from PySide6.QtGui import QDesktopServices, QPainter
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from codepulse.background_registry import pending_records
from codepulse.desktop.shell.desktop_logging import desktop_log_path
from codepulse.desktop.shell.desktop_task_center import TaskFilter, render_tasks, task_snapshot, update_clocks
from codepulse.desktop.shell.desktop_usage_kit import (
    PillSegmentButton as _PillSegmentButton,
    RefreshIconButton as _RefreshIconButton,
    SegmentedTrack as _SegmentedTrack,
    USAGE_MARGIN_BOTTOM,
    USAGE_MARGIN_H,
    USAGE_MARGIN_TOP,
    UsageCard as _UsageCard,
    UsageKpiCard as _RuntimeKpiCard,
    UsageMiniSparkline,
    UsagePillButton as _UsagePillButton,
    UsageRowRule as _RowRule,
    UsageStatusDot as _StatusDot,
    green_accent as _green_accent,
    paint_card_row_hover,
    style_usage_label,
    usage_card_header as _card_header,
    usage_max_width,
    usage_tone_color as _usage_tone_color,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scaling import (
    hold_typography,
    mark_deferred_typography,
    sync_deferred_typography_on_show,
)
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea
from codepulse.desktop.theme.desktop_typography import ui_px, workspace_mono_font
from codepulse.tool.static_preview import previews


_DETACHED_DOCTOR_WORKERS: set[QThread] = set()


@dataclass(frozen=True)
class RecentErrorSample:
    session_id: str
    model: str
    error_type: str
    elapsed_ms: float
    timestamp: float


@dataclass(frozen=True)
class RecentRequestSample:
    session_id: str
    model: str
    status: str        # 'ok' | 'error' | 'cancelled'
    error_type: str
    elapsed_ms: float
    ttft_ms: float
    output_tokens: int
    tps: float
    timestamp: float
    project_path: str = ""


def _session_roots(project: Path | str | None) -> list[Path]:
    seen: set[Path] = set()
    roots: list[Path] = []
    candidates: list[Path] = []
    if project is not None:
        candidates.append(Path(project) / ".codepulse" / "sessions" / "desktop")
    candidates.append(Path.home() / ".codepulse" / "chats" / ".codepulse" / "sessions" / "desktop")
    for c in candidates:
        try:
            key = c.resolve()
        except OSError:
            key = c
        if key not in seen and c.exists():
            seen.add(key)
            roots.append(c)
    return roots


def scan_recent_requests(
    project: Path | str | None,
    *,
    limit_sessions: int = 10,
    limit_items: int = 8,
    errors_only: bool = False,
) -> tuple[list[RecentRequestSample], list[RecentErrorSample]]:
    files: list[Path] = []
    for root in _session_roots(project):
        try:
            files.extend(root.glob("*/requests.jsonl"))
        except OSError:
            continue
    files.sort(key=lambda fp: fp.stat().st_mtime if fp.exists() else 0.0, reverse=True)
    files = files[:limit_sessions]

    requests_out: list[RecentRequestSample] = []
    errors_out: list[RecentErrorSample] = []
    for fp in files:
        sid = fp.parent.name
        proj_str = str(fp.parents[3]) if len(fp.parents) >= 4 else ""
        try:
            size = fp.stat().st_size
            with fp.open("rb") as handle:
                if size > 96 * 1024:
                    handle.seek(size - 96 * 1024)
                raw = handle.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        first_by_req: dict[str, float] = {}
        for line in raw.splitlines():
            if '"event"' not in line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("event")
            req_id = str(ev.get("request_id") or "")
            if kind == "first_output" and req_id and req_id not in first_by_req:
                em = float(ev.get("elapsed_ms") or 0.0)
                if em > 0:
                    first_by_req[req_id] = em
            elif kind == "request_error":
                etype = str(ev.get("error_type") or "Error")
                ts = float(ev.get("time") or 0.0)
                em = float(ev.get("elapsed_ms") or 0.0)
                model = str(ev.get("model") or "")
                errors_out.append(RecentErrorSample(sid, model, etype, em, ts))
                is_cancel = etype in {"CancelledError", "KeyboardInterrupt"}
                requests_out.append(
                    RecentRequestSample(sid, model, "cancelled" if is_cancel else "error", etype, em, first_by_req.get(req_id, 0.0), 0, 0.0, ts, proj_str)
                )
            elif kind == "response" and ev.get("purpose") != "reply_review":
                if errors_only:
                    continue
                ts = float(ev.get("time") or 0.0)
                em = float(ev.get("elapsed_ms") or 0.0)
                out_tok = int(ev.get("output_tokens") or 0)
                ttft = first_by_req.get(req_id, 0.0)
                gen_ms = (em - ttft) if (0.0 < ttft < em and (em - ttft) >= 80.0) else em
                tps = (out_tok / (gen_ms / 1000.0)) if (out_tok > 0 and gen_ms >= 80.0) else 0.0
                model = str(ev.get("response_model") or ev.get("model") or "")
                requests_out.append(
                    RecentRequestSample(sid, model, "ok", "", em, ttft, out_tok, tps, ts, proj_str)
                )
    if errors_only:
        requests_out = [r for r in requests_out if r.status == "error"]
    requests_out.sort(key=lambda r: -r.timestamp)
    errors_out.sort(key=lambda r: -r.timestamp)
    return requests_out[:limit_items], errors_out[:12]


def scan_recent_request_errors(project: Path | str | None, *, limit_sessions: int = 8, limit_errors: int = 12) -> list[RecentErrorSample]:
    _reqs, errs = scan_recent_requests(project, limit_sessions=limit_sessions, limit_items=limit_errors)
    return errs[:limit_errors]


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _read_log_tail(max_lines: int = 120, max_bytes: int = 64 * 1024, *, warnings_only: bool = False) -> tuple[str, int, float]:
    log_path = desktop_log_path(None)
    if not log_path.exists():
        return "", 0, 0.0
    try:
        st = log_path.stat()
        with log_path.open("rb") as handle:
            if st.st_size > max_bytes:
                handle.seek(st.st_size - max_bytes)
            raw = handle.read().decode("utf-8", errors="replace")
        lines = raw.splitlines()
        if warnings_only:
            lines = [ln for ln in lines if any(k in ln for k in ("[WARNING]", "[ERROR]", "[CRITICAL]", "Traceback", "Error:"))]
        return "\n".join(lines[-max_lines:]), st.st_size, st.st_mtime
    except OSError:
        return "", 0, 0.0


class _DoctorWorker(QThread):
    completed = Signal(str, object)
    failed = Signal(str)

    def __init__(self, project: Path, log_dir: Path | None, model_name: str, parent=None) -> None:
        super().__init__(parent)
        self._project = project
        self._log_dir = log_dir
        self._model_name = model_name

    def run(self) -> None:
        try:
            from codepulse.desktop.chat.desktop_doctor import run_doctor_check

            summary, rows = asyncio.run(
                run_doctor_check(
                    self._project,
                    log_dir=self._log_dir,
                    active_cwd=self._project,
                    model_name=self._model_name,
                    probe_mcp=True,
                )
            )
            self.completed.emit(summary, rows)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc) or type(exc).__name__)


class _ClickableRow(QFrame):
    def __init__(self, on_click, parent=None, *, round_bottom: bool = False, card_radius: int = 12) -> None:
        super().__init__(parent)
        self._on_click = on_click
        self._round_bottom = bool(round_bottom)
        self._card_radius = card_radius
        self._hovered = False
        if callable(on_click):
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setObjectName("rtInteractiveRow")
            self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
            theme.style_widget(self, "QFrame#rtInteractiveRow { background:transparent; border:0; }")
        else:
            self.setStyleSheet("background:transparent;")

    def event(self, event) -> bool:
        if callable(self._on_click):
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
        if self._hovered and callable(self._on_click):
            with QPainter(self) as p:
                paint_card_row_hover(p, QRectF(self.rect()), card_radius=self._card_radius, round_bottom=self._round_bottom)
        super().paintEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if callable(self._on_click) and event.button() == Qt.MouseButton.LeftButton:
            if self.rect().contains(event.position().toPoint()):
                self._on_click()
        super().mouseReleaseEvent(event)


def _add_kv_row(
    layout: QVBoxLayout,
    parent: QWidget,
    key: str,
    val: str,
    *,
    tone: str = "ink_soft",
    dot_tone: str = "muted",
    show_rule: bool = False,
    on_click=None,
    tooltip: str = "",
    round_bottom: bool = False,
) -> None:
    if show_rule:
        layout.addWidget(_RowRule(parent))
    row = _ClickableRow(on_click, parent, round_bottom=round_bottom)
    if tooltip:
        row.setToolTip(tooltip)
    hl = QHBoxLayout(row)
    hl.setContentsMargins(ui_px(16), ui_px(8), ui_px(16), ui_px(8))
    hl.setSpacing(ui_px(10))
    hl.addWidget(_StatusDot(dot_tone, row), 0, Qt.AlignmentFlag.AlignVCenter)
    k = QLabel(key, row)
    style_usage_label(k, 13, 500, color="@ink")
    hl.addWidget(k, 1)
    v = QLabel(val, row)
    style_usage_label(v, 11.5, 400, color=_usage_tone_color(tone).name(), tnum=True)
    hl.addWidget(v, 0, Qt.AlignmentFlag.AlignVCenter)
    if callable(on_click):
        chev = QLabel("›", row)
        style_usage_label(chev, 13, 400, color="@muted")
        hl.addWidget(chev, 0, Qt.AlignmentFlag.AlignVCenter)
    layout.addWidget(row)


def _request_table_header(parent: QWidget) -> QWidget:
    row = QWidget(parent)
    hl = QHBoxLayout(row)
    hl.setContentsMargins(ui_px(16), 0, ui_px(16), ui_px(5))
    hl.setSpacing(ui_px(10))
    dot_sp = QWidget(row)
    dot_sp.setFixedWidth(ui_px(10))
    hl.addWidget(dot_sp, 0)

    def _lbl(text: str, width: int | None = None, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter) -> QLabel:
        l = QLabel(text, row)
        style_usage_label(l, 11, 400, color="@muted")
        if width is not None:
            l.setFixedWidth(ui_px(width))
        l.setAlignment(align)
        return l

    hl.addWidget(_lbl("模型", None, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), 1)
    hl.addWidget(_lbl("首字", 54), 0)
    hl.addWidget(_lbl("耗时", 54), 0)
    hl.addWidget(_lbl("速度", 64), 0)
    hl.addWidget(_lbl("时间", 50), 0)
    return row


class _RequestRow(QFrame):
    def __init__(
        self,
        sample: RecentRequestSample,
        on_open,
        *,
        show_rule: bool = False,
        round_bottom: bool = False,
        card_radius: int = 12,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.sample = sample
        self._on_open = on_open
        self._has_rule = bool(show_rule)
        self._round_bottom = bool(round_bottom)
        self._card_radius = card_radius
        self._hovered = False
        self.setObjectName("rtReqRow")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        tip_parts = [f"会话：{sample.session_id[:16]}…"]
        if sample.output_tokens > 0:
            tip_parts.append(f"输出：{sample.output_tokens:,} tokens")
        if sample.status == "error":
            tip_parts.append(f"异常：{sample.error_type}")
        self.setToolTip("\n".join(tip_parts))

        wrap = QVBoxLayout(self)
        wrap.setContentsMargins(0, 0, 0, 0)
        wrap.setSpacing(0)
        if show_rule:
            wrap.addWidget(_RowRule(self))

        inner = QWidget(self)
        hl = QHBoxLayout(inner)
        hl.setContentsMargins(ui_px(16), ui_px(8), ui_px(16), ui_px(8))
        hl.setSpacing(ui_px(10))

        dot_tone = "green" if sample.status == "ok" else ("amber" if sample.status == "error" else "muted")
        hl.addWidget(_StatusDot(dot_tone, inner), 0, Qt.AlignmentFlag.AlignVCenter)

        model_text = sample.model or "unknown"
        if sample.status == "error":
            model_text = f"{model_text} · {sample.error_type}"
        elif sample.status == "cancelled":
            model_text = f"{model_text} · 已取消"
        m_lbl = QLabel(model_text, inner)
        style_usage_label(m_lbl, 13, 500, color="@ink")
        hl.addWidget(m_lbl, 1)

        ttft_lbl = QLabel(f"{sample.ttft_ms / 1000:.1f}s" if sample.ttft_ms > 0 else "-", inner)
        style_usage_label(ttft_lbl, 11.5, 400, color="@ink_soft", tnum=True)
        ttft_lbl.setFixedWidth(ui_px(54))
        ttft_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hl.addWidget(ttft_lbl, 0)

        dur_lbl = QLabel(f"{sample.elapsed_ms / 1000:.1f}s" if sample.elapsed_ms > 0 else "-", inner)
        style_usage_label(dur_lbl, 11.5, 400, color="@ink", tnum=True)
        dur_lbl.setFixedWidth(ui_px(54))
        dur_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hl.addWidget(dur_lbl, 0)

        tps_lbl = QLabel(f"{sample.tps:.0f} t/s" if sample.tps > 0 else "-", inner)
        tps_col = _green_accent().name() if sample.tps >= 25 else _usage_tone_color("ink_soft").name()
        style_usage_label(tps_lbl, 11.5, 500, color=tps_col, tnum=True)
        tps_lbl.setFixedWidth(ui_px(64))
        tps_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hl.addWidget(tps_lbl, 0)

        when = time.strftime("%H:%M", time.localtime(sample.timestamp)) if sample.timestamp else ""
        t_lbl = QLabel(when, inner)
        style_usage_label(t_lbl, 11.5, 400, color="@muted", tnum=True)
        t_lbl.setFixedWidth(ui_px(50))
        t_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hl.addWidget(t_lbl, 0)

        wrap.addWidget(inner)
        theme.style_widget(self, "QFrame#rtReqRow { background:transparent; border:0; }")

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

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self._on_open(self.sample.session_id)
        super().mouseReleaseEvent(event)


class RuntimePage(QWidget):
    """Runtime & Diagnostics page strictly aligned to Usage dashboard design standard."""

    TASK_TABS = (("tasks", "全部任务"), ("sessions", "AI 会话"), ("commands", "后台进程"), ("previews", "预览服务"))
    TABS = (
        ("overview", "概览"),
        ("processes", "进程"),
        ("logs", "日志"),
    )

    def __init__(self, window) -> None:
        super().__init__(window)
        self.w = window
        self._tab = "tasks"
        self._last_task_tab = "tasks"
        self._task_snapshot = None
        self.task_clocks = []
        self.history_expanded = None
        self.command_rows = []
        self.expanded_commands = set()
        self.ring_timer = QTimer(self)
        self.ring_timer.setInterval(75)
        self._errors_only = False
        self._log_warnings_only = False
        self._doctor_worker: _DoctorWorker | None = None
        self._doctor_summary = ""
        self._doctor_rows: list[tuple[str, str]] = []
        self._doctor_running = False
        self._doctor_error_count = 0
        self.setObjectName("runtimePage")
        self.setProperty("_codepulseDeferredTheme", True)
        self._rendered_theme_key = (theme.is_dark(), theme.overlay_revision())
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
        outer.setSpacing(0)

        # The compact diagnostic controls reuse the same toolbar as the task tabs.
        bar = QHBoxLayout()
        bar.setSpacing(ui_px(10))
        self._seg = _SegmentedTrack(inner)
        self._seg.hide()
        self._tab_buttons = {}
        tabs = QHBoxLayout()
        tabs.setSpacing(ui_px(10))
        for key, label in self.TASK_TABS:
            btn = TaskFilter(label, inner)
            btn.setChecked(key == self._tab)
            btn.clicked.connect(lambda _c=False, k=key: self._set_tab(k))
            self._tab_buttons[key] = btn
            tabs.addWidget(btn)
        bar.addLayout(tabs)
        for key, label in self.TABS:
            btn = _PillSegmentButton(label, self._seg)
            btn.setChecked(key == self._tab)
            btn.clicked.connect(lambda _c=False, k=key: self._set_tab(k))
            self._tab_buttons[key] = btn
            self._seg._row.addWidget(btn)
        bar.addWidget(self._seg, 0, Qt.AlignmentFlag.AlignVCenter)
        bar.addStretch(1)

        self._mode_btn = _UsagePillButton("系统诊断", height=34, parent=inner)
        self._mode_btn.clicked.connect(self._toggle_mode)
        bar.addWidget(self._mode_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._doctor_btn = _UsagePillButton("深度体检", height=34, primary=True, parent=inner)
        self._doctor_btn.hide()
        self._doctor_btn.clicked.connect(self.run_doctor)
        bar.addWidget(self._doctor_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._log_dir_btn = _UsagePillButton("日志目录", height=34, parent=inner)
        self._log_dir_btn.hide()
        self._log_dir_btn.clicked.connect(self._open_log_dir)
        bar.addWidget(self._log_dir_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._refresh_btn = _RefreshIconButton(inner)
        self._refresh_btn.setToolTip("刷新")
        self._refresh_btn.setAccessibleName("刷新状态")
        self._refresh_btn.clicked.connect(self.refresh)
        bar.addWidget(self._refresh_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(bar)
        self._rule = _RowRule(inner)
        outer.addWidget(self._rule)

        self._host = QWidget(inner)
        self._host.setStyleSheet("background:transparent;")
        self._layout = QVBoxLayout(self._host)
        self._layout.setContentsMargins(0, ui_px(12), 0, 2)
        self._layout.setSpacing(ui_px(16))
        self._layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        outer.addWidget(self._host)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._on_tick)

        mark_deferred_typography(self)

    def paintEvent(self, event):
        if not theme.animation_enabled():
            with QPainter(self) as p:
                p.fillRect(self.rect(), theme.token_color("page"))
        super().paintEvent(event)

    @property
    def in_diagnostics(self):
        return self._tab in dict(self.TABS)

    def _toggle_mode(self):
        self._set_tab(self._last_task_tab if self.in_diagnostics else "overview")

    def _set_tab(self, key: str) -> None:
        self._tab = key
        tasks = not self.in_diagnostics
        if tasks:
            self._last_task_tab = key
        self._mode_btn.setText("系统诊断" if tasks else "返回任务")
        self._seg.setVisible(not tasks)
        self._rule.setVisible(tasks)
        self._layout.setSpacing(ui_px(16 if tasks else 8))
        self._doctor_btn.setVisible(not tasks)
        self._log_dir_btn.setVisible(not tasks)
        self._timer.setInterval(1000 if tasks else 5000)
        for k, btn in self._tab_buttons.items():
            btn.setVisible((k in dict(self.TASK_TABS)) == tasks)
            btn.setChecked(k == key)
        self._scroll.verticalScrollBar().setValue(0)
        if self.isVisible():
            self.refresh()
            self.w.reference_chrome.sync()

    def _toggle_errors_only(self) -> None:
        self._errors_only = not self._errors_only
        self.refresh()

    def _toggle_log_warnings(self) -> None:
        self._log_warnings_only = not self._log_warnings_only
        self.refresh()

    def _refresh_theme_palette(self) -> None:
        if getattr(self, "_refreshing_theme", False):
            return
        self._refreshing_theme = True
        try:
            theme.refresh_widgets(self)
            self._rendered_theme_key = (theme.is_dark(), theme.overlay_revision())
            self.update()
            for child in self.findChildren(QWidget):
                child.update()
            if self.isVisible():
                self.refresh()
        finally:
            self._refreshing_theme = False

    def _on_tick(self) -> None:
        if self.isVisible() and self._tab != "logs":
            if self._task_snapshot is not None and task_snapshot(self) == self._task_snapshot:
                update_clocks(self)
            else:
                self.refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        sync_deferred_typography_on_show(self)
        if getattr(self, "_rendered_theme_key", None) != (theme.is_dark(), theme.overlay_revision()):
            self._refresh_theme_palette()
        self.refresh()
        self._timer.start()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        self.ring_timer.stop()
        super().hideEvent(event)

    def shutdown(self, timeout_ms: int = 1500) -> None:
        """Stop polling and safely wait/detach any running _DoctorWorker so Qt never aborts."""
        self._closed = True
        if isValid(self._timer):
            self._timer.stop()
        if isValid(self.ring_timer):
            self.ring_timer.stop()
        worker = getattr(self, "_doctor_worker", None)
        self._doctor_worker = None
        if worker is None or not isValid(worker):
            return
        for sig in (worker.completed, worker.failed):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
        if worker.isRunning():
            worker.requestInterruption()
            if not worker.wait(timeout_ms) and worker.isRunning():
                worker.setParent(None)
                _DETACHED_DOCTOR_WORKERS.add(worker)
                worker.finished.connect(
                    lambda w=worker: (_DETACHED_DOCTOR_WORKERS.discard(w), w.deleteLater())
                )
                return
        worker.deleteLater()

    def closeEvent(self, event) -> None:
        self.shutdown()
        super().closeEvent(event)

    def _open_log_dir(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(desktop_log_path(None).parent)))

    def _open_config_dir(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path.home() / ".codepulse")))

    def _open_session(self, session_id: str) -> None:
        if session_id and hasattr(self.w, "conversation_view"):
            self.w._show_chat()
            self.w.conversation_view._open_session_by_id(session_id)

    def run_doctor(self) -> None:
        if self._doctor_running:
            return
        self._doctor_running = True
        self._doctor_btn.setEnabled(False)
        self._doctor_btn.setText("探测中…")
        project = Path(getattr(self.w, "project", Path.cwd()))
        model_name = ""
        providers = getattr(self.w, "providers", None) or ()
        p_idx = int(getattr(self.w, "provider_index", 0) or 0)
        if 0 <= p_idx < len(providers):
            model_name = str(getattr(providers[p_idx], "model", "") or "")
        worker = _DoctorWorker(project, None, model_name, self)
        self._doctor_worker = worker
        worker.completed.connect(self._on_doctor_done)
        worker.failed.connect(self._on_doctor_failed)
        worker.start()

    def _on_doctor_done(self, summary: str, rows: object) -> None:
        if getattr(self, "_closed", False) or not isValid(self):
            return
        self._doctor_running = False
        self._doctor_btn.setEnabled(True)
        self._doctor_btn.setText("重新体检")
        self._doctor_summary = summary
        self._doctor_rows = list(rows) if isinstance(rows, list) else []
        self._doctor_error_count = sum(
            1 for _k, v in self._doctor_rows if any(t in str(v) for t in ("失败", "错误", "缺失"))
        )
        self.refresh()

    def _on_doctor_failed(self, error: str) -> None:
        if getattr(self, "_closed", False) or not isValid(self):
            return
        self._doctor_running = False
        self._doctor_btn.setEnabled(True)
        self._doctor_btn.setText("重新体检")
        self._doctor_summary = f"体检失败：{error}"
        self._doctor_rows = []
        self._doctor_error_count = 1
        self.refresh()

    def _current_model_label(self) -> str:
        providers = getattr(self.w, "providers", None) or ()
        p_idx = int(getattr(self.w, "provider_index", 0) or 0)
        if 0 <= p_idx < len(providers):
            cfg = providers[p_idx]
            name = getattr(cfg, "name", "") or ""
            model = getattr(cfg, "model", "") or ""
            return f"{model} ({name})" if name and model else (model or name or "未配置")
        return "未配置"

    def _render_overview(
        self,
        procs: list,
        active_previews: list,
        reqs: list[RecentRequestSample],
        real_errors: list[RecentErrorSample],
    ) -> None:
        _log_text, log_bytes, log_mtime = _read_log_tail(max_lines=1)
        live_count = len(procs) + len(active_previews)
        if self._doctor_running:
            doc_val, doc_tone, doc_sub = "探测中", "blue", "正在检查环境…"
        elif self._doctor_summary or self._doctor_rows:
            doc_val = f"{self._doctor_error_count} 异常" if self._doctor_error_count else "正常"
            doc_tone = "red" if self._doctor_error_count else "green"
            doc_sub = f"已检查 {len(self._doctor_rows)} 项" if self._doctor_rows else "体检已完成"
        else:
            doc_val, doc_tone, doc_sub = "待探测", "ink_soft", "点击运行 /doctor"

        kpi_host = QWidget(self._host)
        kpi_host.setStyleSheet("background:transparent;")
        kpi_grid = QGridLayout(kpi_host)
        kpi_grid.setContentsMargins(0, 0, 0, 0)
        kpi_grid.setHorizontalSpacing(ui_px(10))
        kpi_grid.setVerticalSpacing(ui_px(10))
        cards = [
            ("活跃进程", str(live_count), f"{len(procs)} 后台 · {len(active_previews)} 预览", "kit_cpu", "blue" if live_count else "ink", lambda: self._set_tab("processes"), "查看进程"),
            ("近期异常", str(len(real_errors)), "近 10 次会话扫描", "kit_alert", "amber" if real_errors else "ink", self._toggle_errors_only, "筛选异常"),
            ("日志体积", _format_bytes(log_bytes) if log_bytes else "0 B", time.strftime("%m-%d %H:%M", time.localtime(log_mtime)) if log_mtime else "desktop.log", "kit_doc", "ink", lambda: self._set_tab("logs"), "查看日志"),
            ("环境体检", doc_val, doc_sub, "kit_shield", doc_tone, self.run_doctor, "运行 /doctor"),
        ]
        for idx, (lbl, val, sub, sym, tone, cb, tip) in enumerate(cards):
            kpi_grid.addWidget(_RuntimeKpiCard(lbl, val, sub, sym, tone, cb, tip, kpi_host), 0, idx)
            kpi_grid.setColumnStretch(idx, 1)
        self._layout.addWidget(kpi_host)

        # Recent model requests card with Usage-style inline throughput sparkline
        req_card = _UsageCard(self._host, radius=12)
        req_layout = QVBoxLayout(req_card)
        req_layout.setContentsMargins(1, 1, 1, 1)
        req_layout.setSpacing(0)
        avg_tps = 0.0
        tps_samples = [r for r in reqs if r.tps > 0]
        if tps_samples:
            avg_tps = sum(r.tps for r in tps_samples) / len(tps_samples)
        req_title = "近期异常请求" if self._errors_only else (f"最近模型请求 · 均速 {avg_tps:.0f} t/s" if avg_tps > 0 else "最近模型请求")
        spark: UsageMiniSparkline | None = None
        if tps_samples and not self._errors_only and len(tps_samples) >= 2:
            spark = UsageMiniSparkline(height=24, tone="green", parent=req_card)
            spark.setFixedWidth(ui_px(150))
            chronological = list(reversed(tps_samples))
            spark.set_series([
                (f"{r.model or 'model'} · {time.strftime('%H:%M', time.localtime(r.timestamp)) if r.timestamp else ''}", r.tps, f"{r.tps:.0f} t/s")
                for r in chronological
            ])
        req_layout.addWidget(
            _card_header(
                req_title,
                "显示全部" if self._errors_only else "仅看异常",
                req_card,
                right_action=self._toggle_errors_only,
                middle_widget=spark,
            )
        )
        if not reqs:
            msg = "近期无异常请求记录" if self._errors_only else "暂无本地请求记录"
            _add_kv_row(req_layout, req_card, msg, "正常" if self._errors_only else "-", tone="ink_soft", dot_tone="muted")
        else:
            req_layout.addWidget(_request_table_header(req_card))
            for idx, sample in enumerate(reqs):
                req_layout.addWidget(
                    _RequestRow(
                        sample,
                        self._open_session,
                        show_rule=True,
                        round_bottom=(idx == len(reqs) - 1),
                        parent=req_card,
                    )
                )
        self._layout.addWidget(req_card)

        # Environment snapshot card
        env_card = _UsageCard(self._host, radius=12)
        env_layout = QVBoxLayout(env_card)
        env_layout.setContentsMargins(1, 1, 1, 1)
        env_layout.setSpacing(0)
        env_layout.addWidget(
            _card_header(
                "运行环境",
                "/doctor 已完成" if (self._doctor_summary or self._doctor_rows) else "本地即时快照",
                env_card,
            )
        )
        _add_kv_row(env_layout, env_card, "运行时", f"Python {platform.python_version()} · {platform.system()}", dot_tone="blue")
        _add_kv_row(env_layout, env_card, "当前模型", self._current_model_label(), dot_tone="blue", show_rule=True)
        cfg_path = Path.home() / ".codepulse" / "config.yaml"
        cfg_text = f"已就绪 ({_format_bytes(cfg_path.stat().st_size)})" if cfg_path.exists() else "未找到"
        _add_kv_row(
            env_layout, env_card, "全局配置", cfg_text,
            dot_tone="green" if cfg_path.exists() else "amber",
            show_rule=True, on_click=self._open_config_dir, tooltip="打开 ~/.codepulse",
        )
        log_meta = time.strftime("%m-%d %H:%M", time.localtime(log_mtime)) if log_mtime else "暂无"
        _add_kv_row(
            env_layout, env_card, "桌面日志", f"desktop.log · {log_meta}",
            dot_tone="muted", show_rule=True,
            on_click=lambda: self._set_tab("logs"), tooltip="查看日志",
            round_bottom=not self._doctor_rows,
        )
        for label, value in self._doctor_rows[:14]:
            val_s = str(value)[:64]
            is_err = any(t in val_s for t in ("失败", "错误", "缺失"))
            _add_kv_row(
                env_layout, env_card, str(label), val_s,
                tone="red" if is_err else "ink_soft",
                dot_tone="red" if is_err else "green",
                show_rule=True,
            )
        self._layout.addWidget(env_card)

    def _render_processes(self, procs: list, active_previews: list) -> None:
        p_card = _UsageCard(self._host, radius=12)
        p_layout = QVBoxLayout(p_card)
        p_layout.setContentsMargins(1, 1, 1, 1)
        p_layout.setSpacing(0)
        p_layout.addWidget(_card_header("跨会话后台进程", f"{len(procs)} 项", p_card))
        if not procs:
            _add_kv_row(p_layout, p_card, "当前无托管中的后台进程", "空闲", tone="muted", dot_tone="muted")
        else:
            for i, item in enumerate(procs[:20]):
                cmd = str(item.get("command") or "background process")[:80]
                _add_kv_row(p_layout, p_card, cmd, f"PID {item.get('pid', '?')}", tone="blue", dot_tone="blue", show_rule=i > 0)
        self._layout.addWidget(p_card)

        s_card = _UsageCard(self._host, radius=12)
        s_layout = QVBoxLayout(s_card)
        s_layout.setContentsMargins(1, 1, 1, 1)
        s_layout.setSpacing(0)
        s_layout.addWidget(_card_header("本地静态预览服务", f"{len(active_previews)} 项", s_card))
        if not active_previews:
            _add_kv_row(s_layout, s_card, "当前无运行中的预览服务", "空闲", tone="muted", dot_tone="muted")
        else:
            for i, prev in enumerate(active_previews[:10]):
                _add_kv_row(s_layout, s_card, prev.command, "预览中", tone="blue", dot_tone="blue", show_rule=i > 0)
        self._layout.addWidget(s_card)

    def _render_logs(self) -> None:
        tail_text, log_bytes, log_mtime = _read_log_tail(max_lines=120, warnings_only=self._log_warnings_only)
        when = time.strftime("%H:%M:%S", time.localtime(log_mtime)) if log_mtime else "-"
        card = _UsageCard(self._host, radius=12)
        col = QVBoxLayout(card)
        col.setContentsMargins(1, 1, 1, ui_px(10))
        col.setSpacing(ui_px(4))

        hdr = QWidget(card)
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(ui_px(16), ui_px(12), ui_px(16), ui_px(6))
        hl.setSpacing(ui_px(8))
        title = QLabel("desktop.log", hdr)
        style_usage_label(title, 13, 500, color="@ink")
        hl.addWidget(title)
        meta = QLabel(f"{_format_bytes(log_bytes)} · 更新于 {when}", hdr)
        style_usage_label(meta, 11.5, 400, color="@muted", tnum=True)
        hl.addWidget(meta)
        hl.addStretch(1)

        filter_btn = _UsagePillButton("显示全部" if self._log_warnings_only else "仅警告/错误", height=26, parent=hdr)
        filter_btn.clicked.connect(self._toggle_log_warnings)
        hl.addWidget(filter_btn)

        copy_btn = _UsagePillButton("复制日志", height=26, parent=hdr)
        copy_btn.clicked.connect(lambda _c=False, txt=tail_text: QApplication.clipboard().setText(txt))
        hl.addWidget(copy_btn)
        col.addWidget(hdr)

        view = QPlainTextEdit(card)
        view.setReadOnly(True)
        view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        view.setFont(workspace_mono_font(11.5))
        view.setMinimumHeight(ui_px(380))
        empty_msg = "（没有匹配的警告或错误日志）" if self._log_warnings_only else "（desktop.log 暂无内容）"
        view.setPlainText(tail_text or empty_msg)
        view.verticalScrollBar().setValue(view.verticalScrollBar().maximum())
        theme.style_widget(
            view,
            "QPlainTextEdit { background:transparent; color:@ink_soft; border:0; border-top:1px solid @divider; padding:10px 16px; }",
        )
        col.addWidget(view)
        self._layout.addWidget(card)

    def refresh(self) -> None:
        while self._layout.count():
            child = self._layout.takeAt(0)
            widget = child.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

        self.ring_timer.stop()
        self.task_clocks.clear()
        self.command_rows.clear()
        if not self.in_diagnostics:
            self._task_snapshot = task_snapshot(self)
            render_tasks(self, self._task_snapshot)
        else:
            self._task_snapshot = None
            self._render_diagnostics()

        for i in range(self._layout.count()):
            child = self._layout.itemAt(i).widget()
            if child is not None:
                child.show()

        rail = getattr(self.w, "left_rail", None)
        if rail is not None:
            rail._refresh_badges(force=True)

    def _render_diagnostics(self):
        try:
            procs = list(pending_records())
        except Exception:
            procs = []
        try:
            active_previews = [v for v in previews.snapshots() if v.running]
        except Exception:
            active_previews = []
        reqs, errs = scan_recent_requests(
            getattr(self.w, "project", None),
            limit_items=5,
            errors_only=self._errors_only,
        )
        self.w._runtime_cached_errors = errs
        real_errors = [e for e in errs if e.error_type not in {"CancelledError", "KeyboardInterrupt"}]

        live_count = len(procs) + len(active_previews)
        p_btn = self._tab_buttons["processes"]
        p_btn.setText(f"进程 {live_count}" if live_count else "进程")
        p_btn._sync_metrics()

        if self._tab == "overview":
            self._render_overview(procs, active_previews, reqs, real_errors)
        elif self._tab == "processes":
            self._render_processes(procs, active_previews)
        else:
            self._render_logs()


def close_runtime(window) -> None:
    window._runtime_active = False
    page = getattr(window, "_runtime_page", None)
    if page is not None and window.main_stack.currentWidget() is page:
        window.main_stack.setCurrentWidget(window.chat_panel)


def open_runtime(window) -> None:
    window._plugin_return = False
    window._close_settings_page()
    if hasattr(window, "_close_auxiliary_pages"):
        window._close_auxiliary_pages(exclude="runtime")
    page = getattr(window, "_runtime_page", None)
    if page is None:
        with hold_typography():
            page = RuntimePage(window)
            window._runtime_page = page
            window.main_stack.addWidget(page)
    window._runtime_active = True
    if page._tab != "tasks":
        page._set_tab("tasks")
    window.main_stack.setCurrentWidget(page)
    window.file_workspace.sync_visibility()
    window.reference_chrome.sync()
