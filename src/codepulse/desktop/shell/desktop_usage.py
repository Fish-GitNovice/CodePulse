"""PowerTools-inspired Token Usage, Health, Cost & Speed analytics dashboard."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import os
from pathlib import Path
import time

from PySide6.QtCore import QEvent, QThreadPool, QTimer, Qt, Slot
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QButtonGroup, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scaling import (
    hold_typography, mark_deferred_typography, sync_deferred_typography_on_show,
)
from codepulse.desktop.theme.desktop_typography import (
    control_font, set_ui_height, ui_px, ui_scale,
)
from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob
from codepulse.glass.surface import window_corner_radius, window_surface_path
from codepulse import userdirs
from codepulse.usage_stats import (
    RANGE_CHOICES,
    UsageDataset,
    UsageEvent,
    UsageScanResult,
    UsageSummary,
    load_usage_snapshot,
    save_usage_snapshot,
    scan_usage_dataset,
    summarize_usage,
)

# Keep existing import paths for callers of the original module.
from codepulse.desktop.shell.usage_surface import (  # noqa: F401
    _blue_accent, _card_row_path, _green_accent, _paint_card, _paint_card_row_hover, _red_accent,
    _series_color, _SERIES_COLORS_DARK, _SERIES_COLORS_LIGHT, _SurfaceCard,
)
from codepulse.desktop.shell.usage_calendar import (  # noqa: F401
    _add_months, _CN_MONTHS, _CustomDatePillButton, _CustomRangePopover, _date_minutes_to_ts,
    _SingleMonthCalendar,
)
from codepulse.desktop.shell.usage_ranges import (  # noqa: F401
    _PillSegmentButton, _RangeDropdownButton, _RangeMenuItem, _RangeMenuPopover, _SegmentedTrack,
)
from codepulse.desktop.shell.usage_metrics import (  # noqa: F401
    _ColorDot, _ElidedLabel, _ExternalLinkIconButton, _KpiIconBadge, _KpiSparklineCard,
    _RefreshIconButton, _SparklineWidget,
)
from codepulse.desktop.shell.usage_charts import (  # noqa: F401
    BlueUsageHeatmap, _DonutChartWidget, ModelHealthTimeline,
)
from codepulse.desktop.shell.usage_projects import (  # noqa: F401
    _ProjectActivityStrip, _ProjectRowCard, _TableRowWidget,
)
from codepulse.desktop.shell.usage_layout import (  # noqa: F401
    add_model_table, add_project_card, add_range_controls, add_summary_charts, build_usage_layout,
)
from codepulse.desktop.shell.usage_render import (  # noqa: F401
    add_model_table_row, populate_legend, render_donuts, render_model_table, render_projects,
    render_summary,
)


_USAGE_SNAPSHOT_NAME = "usage_snapshot.json"


def collect_usage_projects(window) -> list[tuple[Path, str]]:
    registry = getattr(window, "project_registry", None)
    projects: list[tuple[Path, str]] = []
    if registry is not None:
        general = getattr(registry, "general_project", None)
        if general is not None:
            projects.append((Path(general), "默认工作区"))
        for path in registry.ordered_projects():
            if general is not None and Path(path) == Path(general):
                continue
            projects.append((Path(path), registry.display_name(path)))
    current = getattr(window, "project", None)
    if current is not None:
        name = (
            "默认工作区"
            if registry is not None and Path(current) == Path(getattr(registry, "general_project", ""))
            else (registry.display_name(current) if registry is not None else Path(current).name)
        )
        projects.append((Path(current), name))
    return projects


def _snapshot_path() -> Path | None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    return userdirs.path(_USAGE_SNAPSHOT_NAME)


# ── Main PowerTools UsagePage ────────────────────────────────────────────────


class UsagePage(QWidget):
    """PowerTools-inspired Token Usage, Health, Cost & Speed analytics page."""

    def paintEvent(self, event) -> None:
        if theme.animation_enabled():
            return
        bg = theme.token_color("canvas" if theme.is_dark() else "page")
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            painter.fillPath(window_surface_path(self), bg)

    def __init__(self, window) -> None:
        super().__init__(window)
        self.host = window
        self.setObjectName("usagePage")
        self.setProperty("_codepulseDeferredTheme", True)
        self.setProperty("_codepulseStandaloneStyle", True)
        self._rendered_theme_key = None
        self._refreshing_theme = False
        self.setFont(control_font(14))
        self._dataset: UsageDataset | None = None
        self._dataset_fingerprint: tuple[object, ...] | None = None
        self._session_cache: dict[
            tuple[str, str],
            tuple[tuple[str, tuple[tuple[int, int] | None, ...]], tuple[UsageEvent, ...], str],
        ] = {}
        self._summary: UsageSummary | None = None
        self._summary_key: tuple[object, ...] | None = None
        self._summary_cache_dataset: UsageDataset | None = None
        self._summary_cache: dict[tuple[object, ...], UsageSummary] = {}
        self._range_key = "all"
        self._heatmap_metric = "tokens"  # "tokens" | "requests" | "cost"
        self._project_metric = "tokens"  # "tokens" | "requests" | "cost"
        today = date.today()
        self._custom_start_date: date = today - timedelta(days=1)
        self._custom_end_date: date = today
        self._custom_start_minutes: int = 0
        self._custom_end_minutes: int = 1440
        self._custom_exact_ts: tuple[float, float] | None = None
        self._ticket = 0
        self._jobs: dict[int, WorkspaceJob] = {}
        self._loading = False
        self._scan_failed = False
        self._closed = False
        self._layout_mode: tuple[bool, bool, bool] | None = None
        self._table_row_count = 0
        self._last_table_row: _TableRowWidget | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        with hold_typography(self, fonts=False):
            build_usage_layout(self, outer)

            self._apply_responsive_layout(force=True)
            self._apply_styles()
            self._restore_snapshot()
            self.scroll.viewport().installEventFilter(self)
            self.table_hscroll.viewport().installEventFilter(self)

        mark_deferred_typography(self)

    def _make_metric_toggle(self, parent: QWidget, callback) -> tuple[_SegmentedTrack, dict[str, QPushButton]]:
        track = _SegmentedTrack(parent)
        group = QButtonGroup(self)
        buttons: dict[str, QPushButton] = {}
        for key, label in (("tokens", "Token"), ("requests", "请求"), ("cost", "费用")):
            btn = _PillSegmentButton(label, track)
            btn.clicked.connect(lambda _=False, k=key: callback(k))
            group.addButton(btn)
            track.layout().addWidget(btn)
            buttons[key] = btn
        buttons["tokens"].setChecked(True)
        return track, buttons

    def _make_donut_card(self, title: str, *, parent: QWidget | None = None) -> tuple[_SurfaceCard, _DonutChartWidget, QVBoxLayout]:
        card = _SurfaceCard(parent or self.inner)
        card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        set_ui_height(card, 214)
        col = QVBoxLayout(card)
        col.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(14))
        col.setSpacing(ui_px(10))
        col.addWidget(QLabel(title, objectName="usageSectionTitle"))

        body = QHBoxLayout()
        body.setSpacing(ui_px(14))
        donut = _DonutChartWidget(112, card)
        body.addWidget(donut, 0, Qt.AlignmentFlag.AlignVCenter)

        legend = QVBoxLayout()
        legend.setContentsMargins(0, 0, 0, 0)
        legend.setSpacing(ui_px(5))
        legend.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        body.addLayout(legend, 1)
        col.addLayout(body, 1)
        return card, donut, legend

    def _theme_key(self) -> tuple[bool, bool, float]:
        return (theme.is_dark(), theme.overlay_revision(), round(float(ui_scale()), 3))

    def _apply_styles(self) -> None:
        strong_ink = theme.token("ink") if theme.is_dark() else "#18181b"
        soft_muted = theme.token("muted") if theme.is_dark() else "#71717a"
        hbar_bg = "#3f4453" if theme.is_dark() else "#c4c6cc"
        hbar_hover = "#5b6275" if theme.is_dark() else "#9ca3af"
        hbar_h = ui_px(14)
        hbar_pad_v = ui_px(4)
        hbar_pad_h = ui_px(12)
        hbar_radius = max(2, (hbar_h - hbar_pad_v * 2) // 2)
        raw_qss = (
            "QWidget#usagePage, QWidget#usageCanvas { background:transparent; }"
            "QScrollArea#usageScroll, QScrollArea#usageTableScroll { background:transparent; border:0; }"
            "QScrollArea#usageTableScroll QScrollBar:horizontal {"
            f" background:transparent; height:{hbar_h}px; margin:{hbar_pad_v}px {hbar_pad_h}px {hbar_pad_v}px {hbar_pad_h}px; }}"
            "QScrollArea#usageTableScroll QScrollBar::handle:horizontal {"
            f" background:{hbar_bg}; border-radius:{hbar_radius}px; min-width:{ui_px(36)}px; }}"
            f"QScrollArea#usageTableScroll QScrollBar::handle:horizontal:hover {{ background:{hbar_hover}; }}"
            "QScrollArea#usageTableScroll QScrollBar::add-line:horizontal,"
            "QScrollArea#usageTableScroll QScrollBar::sub-line:horizontal { width:0px; }"
            "QScrollArea#usageTableScroll QScrollBar::add-page:horizontal,"
            "QScrollArea#usageTableScroll QScrollBar::sub-page:horizontal { background:transparent; }"
            f"QLabel#usageSectionTitle {{ color:{strong_ink}; font-size:14px; font-weight:500; background:transparent; }}"
            f"QLabel#usageKpiNumber {{ color:{strong_ink}; font-size:26px; font-weight:700; background:transparent; letter-spacing:-0.4px; }}"
            "QLabel#usageSubRich { color:@muted; font-size:12px; font-weight:400; background:transparent; }"
            f"QLabel#usageMuted {{ color:{soft_muted}; font-size:12px; font-weight:400; background:transparent; }}"
            f"QLabel#usageFaint {{ color:{soft_muted}; font-size:11.5px; font-weight:400; background:transparent; }}"
            "QLabel#usageCell { color:@ink_soft; font-size:12.5px; font-weight:400; background:transparent; }"
            "QLabel#usageCellStrong { color:@ink; font-size:13px; font-weight:500; background:transparent; }"
            f"QLabel#usageProjectName {{ color:{strong_ink}; font-size:13px; font-weight:500; background:transparent; }}"
            f"QLabel#usageProjectValue {{ color:{strong_ink}; font-size:13px; font-weight:500; background:transparent; }}"
            "QFrame#usageRowRule { background:@divider; border:0; }"
        )
        # 不把随暗色三元式变化的字符串挂到 STYLE_TEMPLATE_PROPERTY 上，避免
        # refresh_widgets 先套旧模板、_refresh_theme_palette 再重写触发双倍重抛光。
        self.setProperty(theme.STYLE_TEMPLATE_PROPERTY, None)
        theme.apply_stylesheet(self, theme.css(raw_qss))
        self._rendered_theme_key = self._theme_key()
        self.range_menu.apply_theme()
        self.custom_popover.apply_theme()

    def _refresh_theme_palette(self) -> None:
        if getattr(self, "_refreshing_theme", False):
            return
        self._refreshing_theme = True
        try:
            self._apply_styles()
            theme.refresh_widgets(self)
            if self._dataset is not None:
                self._render_summary()
            self.update()
            for child in self.findChildren(QWidget):
                child.update()
        finally:
            self._refreshing_theme = False

    def showEvent(self, event) -> None:
        sync_deferred_typography_on_show(self)
        if getattr(self, "_rendered_theme_key", None) != self._theme_key():
            self._refresh_theme_palette()
        self._apply_responsive_layout()
        self._sync_table_scroll_height()
        super().showEvent(event)
        self.refresh()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive_layout()
        self._sync_table_scroll_height()

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Type.Resize:
            if watched is self.scroll.viewport():
                self._apply_responsive_layout()
                self._sync_table_scroll_height()
            elif watched is self.table_hscroll.viewport():
                self._sync_table_scroll_height()
        return super().eventFilter(watched, event)

    def _apply_responsive_layout(self, *, force: bool = False) -> None:
        avail_w = self.scroll.viewport().width()
        if avail_w <= 0:
            if self.testAttribute(Qt.WidgetAttribute.WA_Resized) and self.width() > 0:
                avail_w = self.width()
            else:
                host_stack = getattr(self.host, "main_stack", None) if self.host is not None else None
                if host_stack is not None and host_stack.width() > 0:
                    avail_w = host_stack.width()
                elif self.width() > 0:
                    avail_w = self.width()
                else:
                    avail_w = ui_px(1000)
        kpi_compact = avail_w < ui_px(920)
        mid_stacked = avail_w < ui_px(960)
        proj_stacked = avail_w < ui_px(820)
        mode = (kpi_compact, mid_stacked, proj_stacked)
        if not force and mode == self._layout_mode:
            return
        self._layout_mode = mode

        # 1. KPI Cards: 3-column wide vs 1-column horizontal-sparkline narrow
        kpis = (self.kpi_requests, self.kpi_tokens, self.kpi_cost)
        for card in kpis:
            self.kpi_grid.removeWidget(card)
            card.set_compact(kpi_compact)
        for c in range(3):
            self.kpi_grid.setColumnStretch(c, 0)
        if kpi_compact:
            for r, card in enumerate(kpis):
                self.kpi_grid.addWidget(card, r, 0)
            self.kpi_grid.setColumnStretch(0, 1)
        else:
            for c, card in enumerate(kpis):
                self.kpi_grid.addWidget(card, 0, c)
                self.kpi_grid.setColumnStretch(c, 1)

        # 2. Middle 4 Cards: 2x2 wide vs 4x1 full-width stacked narrow
        mids = (self.heatmap_card, self.health_card, self.token_dist_card, self.cost_dist_card)
        for card in mids:
            self.mid_grid.removeWidget(card)
        self.mid_grid.setColumnStretch(0, 0)
        self.mid_grid.setColumnStretch(1, 0)
        if mid_stacked:
            for r, card in enumerate(mids):
                self.mid_grid.addWidget(card, r, 0)
            self.mid_grid.setColumnStretch(0, 1)
        else:
            self.mid_grid.addWidget(self.heatmap_card, 0, 0)
            self.mid_grid.addWidget(self.health_card, 0, 1)
            self.mid_grid.addWidget(self.token_dist_card, 1, 0)
            self.mid_grid.addWidget(self.cost_dist_card, 1, 1)
            self.mid_grid.setColumnStretch(0, 1)
            self.mid_grid.setColumnStretch(1, 1)

        # 3. Project Usage Card: donut-left wide vs donut-on-top narrow
        self.proj_grid.removeWidget(self.proj_donut_holder)
        self.proj_grid.removeWidget(self.proj_list_holder)
        self.proj_grid.setColumnStretch(0, 0)
        self.proj_grid.setColumnStretch(1, 0)
        if proj_stacked:
            self.proj_donut_holder.setMinimumWidth(0)
            self.proj_grid.addWidget(self.proj_donut_holder, 0, 0, Qt.AlignmentFlag.AlignHCenter)
            self.proj_grid.addWidget(self.proj_list_holder, 1, 0)
            self.proj_grid.setColumnStretch(0, 1)
        else:
            self.proj_donut_holder.setMinimumWidth(ui_px(240))
            self.proj_grid.addWidget(self.proj_donut_holder, 0, 0, Qt.AlignmentFlag.AlignVCenter)
            self.proj_grid.addWidget(self.proj_list_holder, 0, 1)
            self.proj_grid.setColumnStretch(0, 0)
            self.proj_grid.setColumnStretch(1, 1)

    def _table_metrics(self) -> tuple[tuple[int, ...], int, int, int]:
        num_widths = (
            0,
            ui_px(58),  # 请求次数
            ui_px(66),  # Token
            ui_px(58),  # 缓存命中
            ui_px(64),  # 费用
            ui_px(58),  # 平均耗时
            ui_px(80),  # 平均速度
            ui_px(80),  # 峰值速度
        )
        margin_h = ui_px(19)
        spacing = ui_px(12)
        min_model_w = ui_px(176)
        min_w = margin_h * 2 + spacing * (len(num_widths) - 1) + sum(num_widths[1:]) + min_model_w
        return num_widths, margin_h, spacing, min_w

    def _sync_table_scroll_height(self) -> None:
        header_h = ui_px(34) + 1
        if self._table_row_count > 0:
            rows_h = self._table_row_count * ui_px(44) + max(0, self._table_row_count - 1)
        else:
            rows_h = ui_px(64)
        needs_hbar = self.table_hscroll.viewport().width() < self.table_inner.minimumWidth()
        extra = (ui_px(14) + 2 * ui_px(4)) if needs_hbar else 0
        self.table_hscroll.setFixedHeight(header_h + rows_h + extra)
        last_row = getattr(self, "_last_table_row", None)
        if last_row is not None and isValid(last_row):
            last_row.set_round_bottom(not needs_hbar)

    def _cancel_pending_jobs(self) -> None:
        for job in self._jobs.values():
            job.cancelled.set()
        self._jobs.clear()
        if self._loading:
            self._ticket += 1
        self._loading = False
        self.refresh_button.setEnabled(True)

    def hideEvent(self, event) -> None:
        self.range_menu.close()
        self.custom_popover.close()
        self._cancel_pending_jobs()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._closed = True
        self.range_menu.close()
        self.custom_popover.close()
        self._cancel_pending_jobs()
        super().closeEvent(event)

    def _collect_projects(self) -> list[tuple[Path, str]]:
        return collect_usage_projects(self.host)

    def _restore_snapshot(self) -> None:
        snap_path = _snapshot_path()
        if snap_path is not None:
            projects = self._collect_projects()
            snap = load_usage_snapshot(
                snap_path,
                allowed_projects=[p for p, _ in projects],
                now=time.time(),
            )
            if snap is not None:
                self._dataset = snap
                self._render_summary()
                return
        self._show_loading_state()

    def _show_loading_state(self) -> None:
        self.subtitle.setText("正在扫描本地 Token 用量…")
        for card in (self.kpi_requests, self.kpi_tokens, self.kpi_cost):
            card.value_label.setText("—")
            card.line1_label.setText("")
            card.line2_label.setText("")
            card.sparkline.set_series([])
        self.health_rate_label.setText("加载中")
        self.health_timeline.set_loading(True)
        self.token_donut.set_data([], "—", "加载中")
        self.cost_donut.set_data([], "—", "加载中")
        self.project_donut.set_data([], "—", "加载中")
        for legend in (self.token_legend, self.cost_legend):
            self._clear_layout(legend)
            lbl = QLabel("正在加载…", objectName="usageFaint")
            legend.addWidget(lbl)
            lbl.show()
        self._clear_layout(self.project_rows_layout)
        proj_lbl = QLabel("正在加载项目空间用量…", objectName="usageFaint")
        proj_lbl.setContentsMargins(0, ui_px(24), 0, ui_px(24))
        self.project_rows_layout.addWidget(proj_lbl)
        proj_lbl.show()
        self._last_table_row = None
        self._clear_layout(self.table_container)
        self._add_model_table_row(
            ("模型", "请求次数", "Token", "缓存命中", "费用", "平均耗时", "平均速度", "峰值速度"),
            header=True,
            show_rule=True,
        )
        self._table_row_count = 0
        tbl_lbl = QLabel("正在加载模型数据…", objectName="usageFaint")
        tbl_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tbl_lbl.setContentsMargins(0, ui_px(24), 0, ui_px(14))
        self.table_container.addWidget(tbl_lbl)
        tbl_lbl.show()
        self._sync_table_scroll_height()

    def refresh(self) -> None:
        if self._closed or self.isHidden():
            return
        for existing in self._jobs.values():
            existing.cancelled.set()
        self._ticket += 1
        ticket = self._ticket
        self._loading = True
        self.refresh_button.setEnabled(False)
        if self._dataset is None:
            self._show_loading_state()
        projects = self._collect_projects()
        cached_ds = self._dataset if self._dataset_fingerprint is not None else None
        cached_fp = self._dataset_fingerprint
        session_cache = dict(self._session_cache)
        snap_path = _snapshot_path()

        def _worker(
            cancelled,
            items=projects,
            ds=cached_ds,
            fp=cached_fp,
            sc=session_cache,
            sp=snap_path,
        ):
            res = scan_usage_dataset(
                items,
                cached_dataset=ds,
                cached_fingerprint=fp,
                session_cache=sc,
                cancelled=cancelled,
            )
            if isinstance(res, UsageScanResult) and res.changed and sp is not None and not cancelled.is_set():
                save_usage_snapshot(sp, res.dataset)
            return res

        job = WorkspaceJob("usage", ticket, _worker)
        self._jobs[ticket] = job
        job.signals.completed.connect(self._on_job_completed)
        QThreadPool.globalInstance().start(job)

    @Slot(object)
    def _on_job_completed(self, payload: object) -> None:
        _kind, ticket, result, error = payload
        self._jobs.pop(ticket, None)
        if self._closed or not isValid(self) or ticket != self._ticket:
            return
        self._loading = False
        self.refresh_button.setEnabled(True)
        if error:
            self._scan_failed = True
            self.subtitle.setText(f"读取用量失败：{error}")
            if self._dataset is None:
                self.health_rate_label.setText("—")
                self.health_timeline.set_loading(False)
            return
        if isinstance(result, UsageScanResult):
            had_error = self._scan_failed
            self._scan_failed = False
            self._dataset_fingerprint = result.fingerprint
            self._session_cache = result.session_cache
            if (
                had_error
                or result.changed
                or self._dataset is not result.dataset
                or self._summary is None
                or self._summary_key != self._summary_cache_key()
            ):
                self._dataset = result.dataset
                self._render_summary()
                rail = getattr(self.host, "left_rail", None)
                if rail is not None and hasattr(rail, "_refresh_badges"):
                    rail._refresh_badges(force=True)
        elif isinstance(result, UsageDataset):
            self._scan_failed = False
            self._dataset = result
            self._render_summary()
            rail = getattr(self.host, "left_rail", None)
            if rail is not None and hasattr(rail, "_refresh_badges"):
                rail._refresh_badges(force=True)

    def _sync_dropdown_open_state(self) -> None:
        self.range_dropdown_btn.set_open(self.range_menu.isVisible())
        self.custom_date_btn.set_open(self.custom_popover.isVisible())

    def _open_range_menu(self) -> None:
        if self.range_menu.isVisible():
            self.range_menu.close()
            return
        if self.custom_popover.isVisible():
            self.custom_popover.close()
        now_m = time.monotonic()
        if (now_m - self.range_menu.closed_at) < 0.18:
            return
        self.range_dropdown_btn.set_open(True)
        self.range_menu.open_for(self.range_dropdown_btn, self._range_key)

    def _open_custom_calendar(self) -> None:
        if self.custom_popover.isVisible():
            self.custom_popover.close()
            return
        if self.range_menu.isVisible():
            self.range_menu.close()
        now_m = time.monotonic()
        if (now_m - self.custom_popover.closed_at) < 0.18:
            return
        self.custom_date_btn.set_open(True)
        self.custom_popover.open_for(self.custom_date_btn, self._custom_start_date, self._custom_end_date)

    @Slot(str)
    def _on_range_menu_choice(self, key: str) -> None:
        if key == "custom":
            self.set_range("custom")
            QTimer.singleShot(0, self, self._open_custom_calendar)
            return
        self.set_range(key)

    def set_range(self, range_key: str) -> None:
        alias = {"week": "this_week", "month": "last_30d"}.get(range_key, range_key)
        valid = {k for k, _, _ in RANGE_CHOICES}
        if alias not in valid:
            return
        self._range_key = alias
        label = dict((k, t) for k, t, _ in RANGE_CHOICES).get(alias, "全部时间")
        self.range_dropdown_btn.setText(label)
        is_custom = alias == "custom"
        self.custom_date_btn.setText(self._custom_date_pill_text())
        self.custom_date_btn.setVisible(is_custom)
        if not is_custom and self.custom_popover.isVisible():
            self.custom_popover.close()
        if self._dataset is not None:
            self._render_summary()

    @Slot(object, object)
    def _on_custom_dates_changed(self, start_d: date, end_d: date) -> None:
        lo, hi = (start_d, end_d) if start_d <= end_d else (end_d, start_d)
        self._custom_start_date = lo
        self._custom_end_date = hi
        self._custom_start_minutes = 0
        self._custom_end_minutes = 1440
        self._custom_exact_ts = None
        self.custom_date_btn.setText(self._custom_date_pill_text())
        if self._range_key != "custom":
            self.set_range("custom")
        elif self._dataset is not None:
            self._render_summary()

    def set_custom_range(self, start_dt: datetime, end_dt: datetime) -> None:
        """Programmatically set custom start/end datetimes and activate custom view."""
        lo, hi = (start_dt, end_dt) if start_dt <= end_dt else (end_dt, start_dt)
        self._custom_start_date = lo.date()
        self._custom_start_minutes = ((lo.hour * 60 + lo.minute) // 30) * 30
        if hi.hour == 0 and hi.minute == 0 and hi.date() > lo.date():
            self._custom_end_date = hi.date() - timedelta(days=1)
            self._custom_end_minutes = 1440
        else:
            self._custom_end_date = hi.date()
            rounded = ((hi.hour * 60 + hi.minute + 29) // 30) * 30
            self._custom_end_minutes = min(1440, max(30, rounded))
        self._custom_exact_ts = (lo.timestamp(), hi.timestamp())
        self.set_range("custom")

    def _custom_timestamps(self) -> tuple[float, float]:
        if self._custom_exact_ts is not None:
            return self._custom_exact_ts
        s_ts = _date_minutes_to_ts(self._custom_start_date, self._custom_start_minutes)
        e_ts = _date_minutes_to_ts(self._custom_end_date, self._custom_end_minutes)
        return min(s_ts, e_ts), max(s_ts, e_ts)

    def _custom_date_pill_text(self) -> str:
        return f"{self._custom_start_date.strftime('%Y/%m/%d')} - {self._custom_end_date.strftime('%Y/%m/%d')}"

    def refresh_typography(self) -> None:
        self._canvas_layout.setContentsMargins(ui_px(28), ui_px(18), ui_px(28), ui_px(24))
        self.inner.setMaximumWidth(min(1520, ui_px(1280)))
        for card in (self.kpi_requests, self.kpi_tokens, self.kpi_cost):
            card.refresh_typography()
        set_ui_height(self.heatmap_card, 208)
        set_ui_height(self.health_card, 208)
        self.heatmap.refresh_typography()
        self.health_timeline.refresh_typography()
        set_ui_height(self.token_dist_card, 214)
        set_ui_height(self.cost_dist_card, 214)
        if not self._layout_mode or not self._layout_mode[2]:
            self.proj_donut_holder.setMinimumWidth(ui_px(240))
        self.table_inner.setMinimumWidth(self._table_metrics()[3])
        self._apply_styles()
        self._apply_responsive_layout(force=True)
        self._sync_table_scroll_height()
        if self._dataset is not None:
            self._render_summary()

    def set_heatmap_metric(self, metric: str) -> None:
        if metric not in {"tokens", "requests", "cost"}:
            return
        if metric == self._heatmap_metric and self.hm_buttons[metric].isChecked():
            return
        self._heatmap_metric = metric
        for k, btn in self.hm_buttons.items():
            btn.setChecked(k == metric)
        self.heatmap.set_metric(metric)

    def set_project_metric(self, metric: str) -> None:
        if metric not in {"tokens", "requests", "cost"}:
            return
        if metric == self._project_metric and self.proj_buttons[metric].isChecked():
            return
        self._project_metric = metric
        for k, btn in self.proj_buttons.items():
            btn.setChecked(k == metric)
        if self._summary is not None:
            self._render_projects(self._summary)

    def _clear_layout(self, layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

    def _summary_cache_key(self) -> tuple[object, ...]:
        if self._range_key == "custom":
            s_ts, e_ts = self._custom_timestamps()
            return ("custom", s_ts, e_ts)
        return (self._range_key,)

    def _summarize_cached(self, ds: UsageDataset) -> tuple[tuple[object, ...], UsageSummary]:
        if self._summary_cache_dataset is not ds:
            self._summary_cache.clear()
            self._summary_cache_dataset = ds
        key = self._summary_cache_key()
        cached = self._summary_cache.get(key)
        if cached is not None:
            return key, cached
        if self._range_key == "custom":
            _, s_ts, e_ts = key
            summary = summarize_usage(ds, "custom", start_ts=float(s_ts), end_ts=float(e_ts))
        else:
            summary = summarize_usage(ds, self._range_key)
        if len(self._summary_cache) >= 32:
            oldest = next(iter(self._summary_cache))
            self._summary_cache.pop(oldest, None)
        self._summary_cache[key] = summary
        return key, summary

    def _render_summary(self) -> None:
        return render_summary(self)

    def _populate_legend(
        self,
        layout: QVBoxLayout,
        parent_card: QWidget,
        rows: list[tuple[QColor, str, str, str]],
    ) -> None:
        return populate_legend(self, layout, parent_card, rows)

    def _render_donuts(self, summary: UsageSummary) -> None:
        return render_donuts(self, summary)

    def _render_projects(self, summary: UsageSummary) -> None:
        return render_projects(self, summary)

    def _open_project_space(self, project_path: str) -> None:
        w = self.host
        target = Path(project_path)
        if not target.exists():
            return
        close_usage(w)
        w.reference_chrome.sync()
        switcher = getattr(w, "_switch_project", None)
        if callable(switcher):
            switcher(target)

    def _open_model_settings(self) -> None:
        opener = getattr(self.host, "open_settings", None)
        if callable(opener):
            opener("models")

    def _add_model_table_row(
        self,
        columns: tuple[str, ...],
        *,
        header: bool = False,
        dot_color: QColor | None = None,
        model_id: str = "",
        green_col_idx: int = -1,
        tooltip: str = "",
        show_rule: bool = True,
    ) -> _TableRowWidget:
        return add_model_table_row(
            self, columns, header=header, dot_color=dot_color,
            model_id=model_id, green_col_idx=green_col_idx, tooltip=tooltip, show_rule=show_rule,
        )

    def _render_model_table(self, summary: UsageSummary) -> None:
        return render_model_table(self, summary)


def close_usage(window) -> None:
    window._usage_active = False
    page = getattr(window, "_usage_page", None)
    if page is not None and window.main_stack.currentWidget() is page:
        window.main_stack.setCurrentWidget(window.chat_panel)
    topbar = getattr(window, "topbar", None)
    if topbar is not None:
        topbar.update()


def open_usage(window) -> None:
    window._plugin_return = False
    window._close_settings_page()
    if hasattr(window, "_close_auxiliary_pages"):
        window._close_auxiliary_pages(exclude="usage")
    else:
        from codepulse.desktop.automation.desktop_automation import close_automation
        from codepulse.desktop.settings.desktop_plugins import close_plugins

        close_automation(window)
        close_plugins(window)
    page = getattr(window, "_usage_page", None)
    if page is None:
        with hold_typography():
            page = UsagePage(window)
            window._usage_page = page
            window.main_stack.addWidget(page)
    window._usage_active = True
    window.main_stack.setCurrentWidget(page)
    window.file_workspace.sync_visibility()
    window.reference_chrome.sync()
    topbar = getattr(window, "topbar", None)
    if topbar is not None:
        topbar.update()
