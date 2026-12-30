"""Build the usage page widget tree in display order."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QGridLayout, QHBoxLayout, QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme.desktop_scrollbars import install_reveal_scrollbars, RevealScrollBar
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px

from codepulse.desktop.shell.usage_surface import _SurfaceCard
from codepulse.desktop.shell.usage_calendar import _CustomDatePillButton, _CustomRangePopover
from codepulse.desktop.shell.usage_ranges import _RangeDropdownButton, _RangeMenuPopover
from codepulse.desktop.shell.usage_metrics import _ElidedLabel, _KpiSparklineCard, _RefreshIconButton
from codepulse.desktop.shell.usage_charts import BlueUsageHeatmap, _DonutChartWidget, ModelHealthTimeline


def build_usage_layout(page, outer: QVBoxLayout) -> None:
    page.scroll = QScrollArea(page)
    page.scroll.setObjectName("usageScroll")
    page.scroll.setWidgetResizable(True)
    page.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
    page.scroll.viewport().setAutoFillBackground(False)
    page.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    install_reveal_scrollbars(page.scroll, width=RevealScrollBar.HANDLE_WIDTH + 2, bottom_inset=8)
    outer.addWidget(page.scroll, 1)

    canvas = QWidget()
    canvas.setObjectName("usageCanvas")
    page.scroll.setWidget(canvas)

    page._canvas_layout = QVBoxLayout(canvas)
    page._canvas_layout.setContentsMargins(ui_px(28), ui_px(18), ui_px(28), ui_px(24))
    page._canvas_layout.setSpacing(0)

    page.inner = QWidget(canvas)
    page.inner.setMaximumWidth(min(1520, ui_px(1280)))
    page.inner.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    row_wrap = QHBoxLayout()
    row_wrap.setContentsMargins(0, 0, 0, 0)
    row_wrap.addStretch(1)
    row_wrap.addWidget(page.inner, 1000)
    row_wrap.addStretch(1)
    page._canvas_layout.addLayout(row_wrap)
    page._canvas_layout.addStretch(1)

    col = QVBoxLayout(page.inner)
    col.setContentsMargins(0, 0, 0, 0)
    col.setSpacing(ui_px(12))
    add_range_controls(page, col)
    add_summary_charts(page, col)
    add_project_card(page, col)
    add_model_table(page, col)


def add_range_controls(page, col: QVBoxLayout) -> None:
    # ── 0. Top Controls Bar ('全部时间 v' + optional '🕒 YYYY/MM/DD - YYYY/MM/DD' + '↻') ───
    top_bar = QHBoxLayout()
    top_bar.setSpacing(ui_px(10))

    page.range_dropdown_btn = _RangeDropdownButton("全部时间", page.inner)
    page.range_dropdown_btn.clicked.connect(page._open_range_menu)
    top_bar.addWidget(page.range_dropdown_btn)

    page.custom_date_btn = _CustomDatePillButton(page._custom_date_pill_text(), page.inner)
    page.custom_date_btn.clicked.connect(page._open_custom_calendar)
    page.custom_date_btn.hide()
    top_bar.addWidget(page.custom_date_btn)

    page.subtitle = _ElidedLabel("", objectName="usageFaint", parent=page.inner)
    top_bar.addWidget(page.subtitle, 1)

    page.refresh_button = _RefreshIconButton(page.inner)
    page.refresh_button.clicked.connect(page.refresh)
    top_bar.addWidget(page.refresh_button)
    col.addLayout(top_bar)

    # Popovers
    page.range_menu = _RangeMenuPopover(page)
    page.range_menu.choiceSelected.connect(page._on_range_menu_choice)
    page.range_menu.closed.connect(page._sync_dropdown_open_state)
    page.custom_popover = _CustomRangePopover(page)
    page.custom_popover.rangeChanged.connect(page._on_custom_dates_changed)
    page.custom_popover.dismissed.connect(page._sync_dropdown_open_state)


def add_summary_charts(page, col: QVBoxLayout) -> None:
    # ── Row 1: Responsive KPI Grid (3-col wide -> 1-col horizontal narrow) ──
    page.kpi_grid = QGridLayout()
    page.kpi_grid.setContentsMargins(0, 0, 0, 0)
    page.kpi_grid.setSpacing(ui_px(12))
    page.kpi_requests = _KpiSparklineCard("请求次数", "requests", page.inner)
    page.kpi_tokens = _KpiSparklineCard("累计 Token", "tokens", page.inner)
    page.kpi_cost = _KpiSparklineCard("费用", "cost", page.inner)
    col.addLayout(page.kpi_grid)

    # ── Row 2: Responsive Middle Grid (2x2 wide -> 4x1 stacked narrow) ──
    page.mid_grid = QGridLayout()
    page.mid_grid.setContentsMargins(0, 0, 0, 0)
    page.mid_grid.setSpacing(ui_px(12))

    page.heatmap_card = _SurfaceCard(page.inner)
    page.heatmap_card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    set_ui_height(page.heatmap_card, 208)
    hm_col = QVBoxLayout(page.heatmap_card)
    hm_col.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(10))
    hm_col.setSpacing(ui_px(8))

    hm_head = QHBoxLayout()
    hm_head.addWidget(QLabel("用量热力图", objectName="usageSectionTitle"))
    hm_head.addStretch(1)
    page.hm_track, page.hm_buttons = page._make_metric_toggle(
        page.heatmap_card, page.set_heatmap_metric
    )
    hm_head.addWidget(page.hm_track)
    hm_col.addLayout(hm_head)

    page.heatmap = BlueUsageHeatmap(page.heatmap_card)
    hm_col.addWidget(page.heatmap)

    page.health_card = _SurfaceCard(page.inner)
    page.health_card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    set_ui_height(page.health_card, 208)
    hl_col = QVBoxLayout(page.health_card)
    hl_col.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(10))
    hl_col.setSpacing(ui_px(8))

    hl_head = QHBoxLayout()
    hl_head.addWidget(QLabel("模型健康时间线", objectName="usageSectionTitle"))
    hl_head.addStretch(1)
    page.health_rate_label = QLabel("100% 成功", objectName="usageFaint")
    hl_head.addWidget(page.health_rate_label)
    hl_col.addLayout(hl_head)

    page.health_timeline = ModelHealthTimeline(page.health_card)
    hl_col.addWidget(page.health_timeline)

    page.token_dist_card, page.token_donut, page.token_legend = page._make_donut_card(
        "Token 分布", parent=page.inner
    )
    page.cost_dist_card, page.cost_donut, page.cost_legend = page._make_donut_card(
        "费用分布", parent=page.inner
    )
    col.addLayout(page.mid_grid)


def add_project_card(page, col: QVBoxLayout) -> None:
    # ── Row 3: Responsive Project Usage Card (side-by-side wide -> donut-on-top narrow) ──
    page.project_card = _SurfaceCard(page.inner)
    pr_col = QVBoxLayout(page.project_card)
    pr_col.setContentsMargins(ui_px(18), ui_px(14), ui_px(18), ui_px(14))
    pr_col.setSpacing(ui_px(12))

    pr_head = QHBoxLayout()
    pr_head.addWidget(QLabel("项目用量统计", objectName="usageSectionTitle"))
    pr_head.addStretch(1)
    page.proj_track, page.proj_buttons = page._make_metric_toggle(
        page.project_card, page.set_project_metric
    )
    pr_head.addWidget(page.proj_track)
    pr_col.addLayout(pr_head)

    page.proj_grid = QGridLayout()
    page.proj_grid.setContentsMargins(0, 0, 0, 0)
    page.proj_grid.setHorizontalSpacing(ui_px(20))
    page.proj_grid.setVerticalSpacing(ui_px(14))

    page.proj_donut_holder = QWidget(page.project_card)
    donut_wrap = QHBoxLayout(page.proj_donut_holder)
    donut_wrap.setContentsMargins(0, 0, 0, 0)
    donut_wrap.setAlignment(Qt.AlignmentFlag.AlignCenter)
    page.project_donut = _DonutChartWidget(146, page.proj_donut_holder)
    donut_wrap.addWidget(page.project_donut)

    page.proj_list_holder = QWidget(page.project_card)
    page.proj_list_holder.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    proj_right = QVBoxLayout(page.proj_list_holder)
    proj_right.setContentsMargins(0, 0, 0, 0)
    proj_right.setSpacing(ui_px(8))
    page.project_rows_layout = QVBoxLayout()
    page.project_rows_layout.setContentsMargins(0, 0, 0, 0)
    page.project_rows_layout.setSpacing(ui_px(10))
    proj_right.addLayout(page.project_rows_layout)

    axis_row = QHBoxLayout()
    axis_row.setContentsMargins(ui_px(15), 0, ui_px(15), 0)
    page.proj_axis_left = QLabel("", objectName="usageFaint")
    page.proj_axis_mid = QLabel("", objectName="usageFaint")
    page.proj_axis_mid.setAlignment(Qt.AlignmentFlag.AlignCenter)
    page.proj_axis_right = QLabel("", objectName="usageFaint")
    page.proj_axis_right.setAlignment(Qt.AlignmentFlag.AlignRight)
    axis_row.addWidget(page.proj_axis_left, 1)
    axis_row.addWidget(page.proj_axis_mid, 1)
    axis_row.addWidget(page.proj_axis_right, 1)
    proj_right.addLayout(axis_row)
    proj_right.addStretch(1)

    pr_col.addLayout(page.proj_grid)
    col.addWidget(page.project_card)


def add_model_table(page, col: QVBoxLayout) -> None:
    # ── Row 4: Model Performance Table with Edge-to-Edge Rules & Horizontal Scroll ──
    page.table_card = _SurfaceCard(page.inner)
    tb_col = QVBoxLayout(page.table_card)
    tb_col.setContentsMargins(1, ui_px(16), 1, 1)
    tb_col.setSpacing(ui_px(8))

    tb_head = QHBoxLayout()
    tb_head.setContentsMargins(ui_px(19), 0, ui_px(19), 0)
    tb_head.addWidget(QLabel("模型数据", objectName="usageSectionTitle"))
    tb_head.addStretch(1)
    tb_col.addLayout(tb_head)

    page.table_hscroll = QScrollArea(page.table_card)
    page.table_hscroll.setObjectName("usageTableScroll")
    page.table_hscroll.setWidgetResizable(True)
    page.table_hscroll.setFrameShape(QScrollArea.Shape.NoFrame)
    page.table_hscroll.viewport().setAutoFillBackground(False)
    page.table_hscroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    page.table_hscroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    tb_col.addWidget(page.table_hscroll)

    page.table_inner = QWidget()
    page.table_inner.setObjectName("usageCanvas")
    page.table_inner.setMinimumWidth(page._table_metrics()[3])
    page.table_hscroll.setWidget(page.table_inner)

    page.table_container = QVBoxLayout(page.table_inner)
    page.table_container.setContentsMargins(0, 0, 0, 0)
    page.table_container.setSpacing(0)
    col.addWidget(page.table_card)
