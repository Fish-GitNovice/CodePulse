"""任务概览面板（Overview Panel）：浮层卡片 + 钉住侧停靠双形态视图。

视觉与交互定位：
* 取代原先仅服务后台 Shell 进程的单一小浮层，聚合展示：
  1. 快捷工作区（审查 `+N -M` / 文件 / 终端 / 扩展 MCP & 技能 & 插件）
  2. 子智能体运行态（真实上下文占用环形进度条 + 解析后模型徽标 + 详情/停止）
  3. 后台任务（复用于 `BackgroundTaskBoard` 的 Shell 进程，支持折叠展开与取消）
  4. 任务进度（`PlanDoc` / 团队任务板 + 星轨状态图标 + 点阵进度条 + 步骤列表）
  5. 工具调用时间线与实时用时（折叠/展开带竖向连接线与真实执行耗时）
* 双形态无缝切换：
  - **浮层模式**（默认）：窗内子控件圆角卡片，挂载于 `chat_panel`，不闪烁、不穿透，
    点击外部或按 `Esc` 收起，切页自动隐藏。
  - **钉住停靠模式**：停靠在 `chat_panel` 右侧（`QHBoxLayout([stage, dock])`），绝不
    修改 `WorkspaceSplitter` 的双栏结构；窄屏或打开 `FileWorkspace` 空间不足时自动
    让位，恢复宽屏后自动复原。
"""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.shell.desktop_background_tasks import CancelTaskDialog
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.shell.desktop_overview_rows import (
    _INK_ALPHA_RE as _INK_ALPHA_RE,
    _OVERVIEW_FONT_CSS,
    _OVERVIEW_FONT_FAMILIES as _OVERVIEW_FONT_FAMILIES,
    _OVERVIEW_SVGS as _OVERVIEW_SVGS,
    _PIN_BODY_PATH as _PIN_BODY_PATH,
    _SPHERE_EDGES as _SPHERE_EDGES,
    _SPHERE_PTS as _SPHERE_PTS,
    _ArtifactItemRow,
    _CenteredTextButton,
    _CustomizeOptionRow as _CustomizeOptionRow,
    _CustomizeSectionsPopup,
    _HairlineDivider as _HairlineDivider,
    _MiniContextRing as _MiniContextRing,
    _OverviewBgTaskRow,
    _PillBadge as _PillBadge,
    _PlanStepRow,
    _PulseStatusBadge,
    _QuickActionRow,
    _SectionHeader,
    _StatusMetaLabel,
    _StatusSummaryCard,
    _StepIndicator as _StepIndicator,
    _StepProgressBar,
    _SubagentRow,
    _TimePillLabel,
    _TimelineRailDot as _TimelineRailDot,
    _ToolBreakdownBar,
    _ToolCallRow,
    _ToolFadeScrollArea,
    _ToolFilterStrip,
    _activate_layouts_bottom_up,
    _build_constellation_mesh as _build_constellation_mesh,
    _divider,
    _ov_font,
    _pill_ink_metrics as _pill_ink_metrics,
    _svg_icon,
    _svg_pixmap,
    _sync_scroll_child,
)
from codepulse.desktop.shell.desktop_overview_state import (
    ArtifactItem,
    OverviewSnapshot,
    OverviewStore,
    PlanStepItem,
    SubagentItem,
    ToolCallItem,
    _compact_parent_dir,
    classify_tool_call,
    tool_category_label,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import PopupToggle, popup_open
from codepulse.desktop.theme.desktop_scrollbars import ContainWheelMixin, RevealScrollArea
from codepulse.desktop.theme.desktop_spinner import PERIOD as SPINNER_PERIOD
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.glass.controls import flat_button
from codepulse.glass.surface import centered_label

_LOG = logging.getLogger(__name__)

PANEL_WIDTH = 272
STAGE_MIN_WIDTH = 340
CARD_RADIUS = 14
DOCK_FRAME_MARGINS = (2, 6, 10, 10)
DOCK_SCROLL_RESERVE = 14
DOCK_NAV_RAIL_RESERVE = 36


class _ContainedScrollArea(ContainWheelMixin, RevealScrollArea):
    """Scroll area that keeps wheel events from chaining into outer panels or transcript."""


class OverviewPanelContent(QWidget):
    """概览面板内部完整视图，可在浮层卡片与右侧停靠槽之间无缝复用。"""

    def __init__(self, store: OverviewStore, controller: "OverviewController", parent=None):
        super().__init__(parent)
        self.store = store
        self.controller = controller
        self._host_window = store.window
        self._pinned = False
        # 用户自定义隐藏的显示项（持久化到 QSettings）
        self._hidden_sections: set[str] = self._load_hidden_sections()
        self._customize_popup: _CustomizeSectionsPopup | None = None
        # 各可折叠分区（子智能体 / 后台任务 / 产物 / 任务进度）支持独立展开与收起；
        # 任务进度在无结构化步骤时默认收起保持紧凑单行，有步骤时自动展开。
        self._active_section: str | None = None
        self._user_picked_section = False
        self._subagents_expanded = False
        self._bg_expanded = False
        self._bg_user_toggled = False
        self._artifacts_expanded = False
        self._artifacts_user_toggled = False
        self._plan_expanded = False
        self._plan_user_toggled = False
        self._tools_expanded = False
        self._tools_user_toggled = False
        self._subagent_rows: dict[str, _SubagentRow] = {}
        self._bg_rows: dict[str, _OverviewBgTaskRow] = {}
        self._artifact_rows: dict[str, _ArtifactItemRow] = {}
        self._plan_rows: list[_PlanStepRow] = []
        self._tool_rows: list[_ToolCallRow] = []
        self._tool_rows_generation = 0
        self._tool_rows_pending: tuple[ToolCallItem, ...] = ()
        self._tool_rows_pending_start = 0
        self._tool_filter: str = "all"
        self._tool_row_hints: dict[str, str] = {}
        self._anim_started = time.monotonic()

        self.setObjectName("overviewContent")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 6, 0, 1)
        root.setSpacing(2)

        self._build_header_bar(root)
        self._build_body_scroll(root)

        # 轻量动效定时器（仅在有运行中工作且面板可见时开启，30fps 驱动旋转环与星轨球）
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self._tick_animation)

        self.sync_theme()
        self.render(self.store.snapshot)

    def _build_header_bar(self, root: QVBoxLayout) -> None:
        """构建标题行与右侧固定/更多操作按钮。"""
        header = QHBoxLayout()
        header.setContentsMargins(14, 2, 8, 2)
        header.setSpacing(2)
        self._header_layout = header
        self.title_label = centered_label("概览", "overviewHeaderTitle")
        self.title_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.title_label,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        header.addWidget(self.title_label, 1)

        self._pin_hovered = False
        self.pin_button = flat_button("", self.controller.toggle_pinned, "overviewPinButton", size=28, radius=14)
        self.pin_button.setToolTip("固定到右侧")
        self.pin_button.setAccessibleName("钉住概览面板")
        self.pin_button.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.pin_button.installEventFilter(self)
        header.addWidget(self.pin_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.more_button = flat_button("", self._open_more_menu, "overviewMoreButton", size=28, radius=14)
        self.more_button.setToolTip("显示项")
        self.more_button.setAccessibleName("自定义概览显示项")
        PopupToggle.attach(
            self.more_button,
            lambda: popup_open(self._customize_popup),
            self._close_more_menu,
        )
        header.addWidget(self.more_button, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

    def _build_body_scroll(self, root: QVBoxLayout) -> None:
        """构建概览面板滚动主体与各个业务分区。"""
        self.scroll = _ContainedScrollArea(self)
        self.scroll.setObjectName("overviewScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        theme.style_widget(self.scroll, "QScrollArea#overviewScroll { background:transparent; border:none; }")

        self.body = QWidget(self.scroll)
        self.body.setObjectName("overviewBody")
        theme.style_widget(self.body, "QWidget#overviewBody { background:transparent; }")
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        self._build_quick_section(body_layout)
        (
            self.subagent_section,
            self._subagent_div,
            self.subagent_header,
            self.subagent_list_widget,
            self.subagent_list,
            self._subagent_empty,
        ) = self._build_collapsible_list_section(
            body_layout,
            title="子智能体",
            empty_text="当前会话暂无子智能体",
            on_toggle=self._toggle_subagents,
        )
        (
            self.bg_section,
            self._bg_div,
            self.bg_header,
            self.bg_list_widget,
            self.bg_list,
            self._bg_empty,
        ) = self._build_collapsible_list_section(
            body_layout,
            title="后台任务",
            empty_text="当前会话暂无后台任务",
            on_toggle=self._toggle_bg,
            initially_expanded=False,
        )
        (
            self.artifact_section,
            self._artifact_div,
            self.artifact_header,
            self.artifact_list_widget,
            self.artifact_list,
            self._artifact_empty,
        ) = self._build_collapsible_list_section(
            body_layout,
            title="产物",
            empty_text="当前会话暂无文件产物",
            on_toggle=self._toggle_artifacts,
            initially_expanded=False,
        )
        self._build_plan_section(body_layout)
        body_layout.addStretch(1)

        self.scroll.setWidget(self.body)
        root.addWidget(self.scroll, 1)

    def _build_quick_section(self, body_layout: QVBoxLayout) -> None:
        """构建顶部快捷工作区（审查 / 文件 / 终端）。"""
        self.quick_section = QWidget(self.body)
        quick_box = QVBoxLayout(self.quick_section)
        quick_box.setContentsMargins(6, 2, 6, 6)
        quick_box.setSpacing(2)
        self.review_row = _QuickActionRow("review", "审查", self._open_review, parent=self.quick_section)
        self.files_row = _QuickActionRow("file", "文件", self._open_files, parent=self.quick_section)
        self.terminal_row = _QuickActionRow("terminal", "终端", self._open_terminal, parent=self.quick_section)
        for row in (self.review_row, self.files_row, self.terminal_row):
            quick_box.addWidget(row)
        body_layout.addWidget(self.quick_section)

    def _build_collapsible_list_section(
        self,
        body_layout: QVBoxLayout,
        *,
        title: str,
        empty_text: str,
        on_toggle: Any,
        initially_expanded: bool | None = None,
    ) -> tuple[QWidget, QWidget, _SectionHeader, QWidget, QVBoxLayout, QLabel]:
        """构建带发丝分隔线、折叠标题与空态占位的可折叠列表分区。"""
        section = QWidget(self.body)
        outer = QVBoxLayout(section)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        divider = _divider(section)
        outer.addWidget(divider)
        inner = QWidget(section)
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(3)
        header = _SectionHeader(title, collapsible=True, on_toggle=on_toggle, parent=inner)
        if initially_expanded is not None:
            header.set_expanded(initially_expanded)
        layout.addWidget(header)
        list_widget = QWidget(inner)
        list_layout = QVBoxLayout(list_widget)
        list_layout.setContentsMargins(0, 0, 0, 2)
        list_layout.setSpacing(2)
        empty_label = centered_label(empty_text, "overviewSectionEmpty")
        set_ui_height(empty_label, 24)
        empty_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            empty_label,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; padding:0 8px; background:transparent;",
        )
        list_layout.addWidget(empty_label)
        layout.addWidget(list_widget)
        list_widget.hide()
        outer.addWidget(inner)
        body_layout.addWidget(section)
        return section, divider, header, list_widget, list_layout, empty_label

    def _build_plan_section(self, body_layout: QVBoxLayout) -> None:
        """构建任务进度区与下挂的工具调用时间线区。"""
        self.plan_section = QWidget(self.body)
        plan_outer = QVBoxLayout(self.plan_section)
        plan_outer.setContentsMargins(0, 0, 0, 0)
        plan_outer.setSpacing(0)
        self._plan_div = _divider(self.plan_section)
        plan_outer.addWidget(self._plan_div)
        plan_inner = QWidget(self.plan_section)
        plan_layout = QVBoxLayout(plan_inner)
        plan_layout.setContentsMargins(6, 4, 1, 4)
        plan_layout.setSpacing(3)
        self.plan_header = _SectionHeader(
            "任务进度",
            collapsible=True,
            accent_badge=True,
            prominent=True,
            on_toggle=self._toggle_plan,
            parent=plan_inner,
        )
        self.plan_header.set_expanded(False)
        plan_layout.addWidget(self.plan_header)

        self.plan_body_widget = QWidget(plan_inner)
        plan_body = QVBoxLayout(self.plan_body_widget)
        plan_body.setContentsMargins(0, 3, 0, 2)
        plan_body.setSpacing(6)

        card_outer = QHBoxLayout()
        card_outer.setContentsMargins(6, 0, 11, 0)
        card_outer.setSpacing(0)
        self.status_card = _StatusSummaryCard(self.plan_body_widget)
        card_layout = QVBoxLayout(self.status_card)
        card_layout.setContentsMargins(11, 10, 11, 10)
        card_layout.setSpacing(9)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(10)
        self.status_orb = _PulseStatusBadge(self.status_card)
        status_row.addWidget(self.status_orb, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        head_line = QHBoxLayout()
        head_line.setContentsMargins(0, 0, 0, 0)
        head_line.setSpacing(8)
        self._status_headline_raw = "当前会话就绪"
        self.status_headline = centered_label("当前会话就绪", "overviewStatusHeadline")
        self.status_headline.setProperty("emphasis", False)
        self.status_headline.setFont(_ov_font(13, weight=400))
        self.status_headline.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_headline.installEventFilter(self)
        theme.style_widget(
            self.status_headline,
            f"QLabel#overviewStatusHeadline {{ color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent; }}"
            'QLabel#overviewStatusHeadline[emphasis="true"] { font-weight:500; }',
        )
        head_line.addWidget(self.status_headline, 1)
        self.progress_pct_label = _TimePillLabel("0%", self.status_card)
        self.progress_pct_label.setObjectName("overviewProgressPct")
        head_line.addWidget(self.progress_pct_label, 0, Qt.AlignmentFlag.AlignVCenter)
        text_col.addLayout(head_line)

        self._status_meta_raw = ""
        self.status_meta_label = _StatusMetaLabel("", self.status_card)
        self.status_meta_label.setObjectName("overviewStatusMeta")
        self.status_meta_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_meta_label.hide()
        text_col.addWidget(self.status_meta_label)
        status_row.addLayout(text_col, 1)
        card_layout.addLayout(status_row)

        self.dot_bar_wrap = QWidget(self.status_card)
        bar_wrap = QHBoxLayout(self.dot_bar_wrap)
        bar_wrap.setContentsMargins(0, 0, 0, 0)
        bar_wrap.setSpacing(0)
        self.dot_bar = _StepProgressBar(self.dot_bar_wrap)
        bar_wrap.addWidget(self.dot_bar, 1)
        card_layout.addWidget(self.dot_bar_wrap)

        self.tool_breakdown_bar = _ToolBreakdownBar(self.status_card)
        self.tool_breakdown_bar.filterRequested.connect(self._on_breakdown_filter_clicked)
        self.tool_breakdown_bar.hide()
        card_layout.addWidget(self.tool_breakdown_bar)

        card_outer.addWidget(self.status_card, 1)
        plan_body.addLayout(card_outer)

        self.plan_steps_widget = QWidget(self.plan_body_widget)
        self.plan_steps_layout = QVBoxLayout(self.plan_steps_widget)
        self.plan_steps_layout.setContentsMargins(6, 0, 11, 0)
        self.plan_steps_layout.setSpacing(2)
        plan_body.addWidget(self.plan_steps_widget)

        self._build_tools_section(plan_body)

        plan_layout.addWidget(self.plan_body_widget)
        plan_outer.addWidget(plan_inner)
        body_layout.addWidget(self.plan_section)

    def _build_tools_section(self, plan_body: QVBoxLayout) -> None:
        """构建工具调用分类筛选条、渐隐时间线与底部/顶部折叠汇总条。"""
        self.tools_section = QWidget(self.plan_body_widget)
        self._tools_layout = QVBoxLayout(self.tools_section)
        self._tools_layout.setContentsMargins(0, 0, 0, 0)
        self._tools_layout.setSpacing(3)
        self._tools_bar_on_top = False

        self.tools_filter_strip = _ToolFilterStrip(self._on_tool_filter_changed, self.tools_section)
        self.tools_filter_strip.hide()
        self._tools_layout.addWidget(self.tools_filter_strip)

        self.tools_scroll = _ToolFadeScrollArea(self.tools_section)
        self.tools_scroll.setObjectName("overviewToolsScroll")
        self.tools_scroll.setWidgetResizable(True)
        self.tools_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.tools_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tools_scroll.setMaximumHeight(ui_px(156))
        tools_sb = self.tools_scroll.verticalScrollBar()
        if hasattr(tools_sb, "HANDLE_RIGHT_GAP"):
            tools_sb.HANDLE_RIGHT_GAP = 1
        theme.style_widget(self.tools_scroll, "QScrollArea#overviewToolsScroll { background:transparent; border:none; }")

        self.tools_list_widget = QWidget(self.tools_scroll)
        theme.style_widget(
            self.tools_list_widget,
            "QWidget { background:transparent; }"
            f"QLabel#overviewToolName {{ color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent; }}"
            f"QLabel#overviewToolHint {{ color:@faint; font-family:{_OVERVIEW_FONT_CSS}; font-size:11px; font-weight:400; background:transparent; }}"
            f"QLabel#overviewToolDur {{ color:@faint; font-family:{_OVERVIEW_FONT_CSS}; font-size:11px; font-weight:400; background:transparent; }}"
            'QLabel#overviewToolDur[tone="muted"] { color:@muted; }'
            'QLabel#overviewToolDur[tone="danger_ink"] { color:@danger_ink; font-weight:500; }'
            'QLabel#overviewToolDur[tone="warning"] { color:@warning; font-weight:500; }'
            'QLabel#overviewToolDur[tone="link"] { color:@link; }'
            'QLabel#overviewToolDur[tone="accent"] { color:@accent; }',
        )
        self.tools_list = QVBoxLayout(self.tools_list_widget)
        self.tools_list.setContentsMargins(2, 0, 4, 2)
        self.tools_list.setSpacing(1)
        self.tools_scroll.setWidget(self.tools_list_widget)
        self._tools_layout.addWidget(self.tools_scroll)
        self.tools_scroll.hide()

        self.tools_bar_widget = QWidget(self.tools_section)
        set_ui_height(self.tools_bar_widget, 24)
        tools_bar = QHBoxLayout(self.tools_bar_widget)
        tools_bar.setContentsMargins(8, 0, 11, 0)
        tools_bar.setSpacing(4)

        self.tools_pill_wrap = QWidget(self.tools_bar_widget)
        self.tools_pill_wrap.setObjectName("overviewToolsPill")
        self.tools_pill_wrap.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.tools_pill_wrap.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tools_pill_wrap.mousePressEvent = lambda ev: (
            self._toggle_tools() if ev.button() == Qt.MouseButton.LeftButton else None
        )
        theme.style_widget(
            self.tools_pill_wrap,
            "QWidget#overviewToolsPill { background:transparent; border:none; }",
        )
        pill_l = QHBoxLayout(self.tools_pill_wrap)
        pill_l.setContentsMargins(0, 0, 0, 0)
        pill_l.setSpacing(4)
        self._tools_pill_layout = pill_l

        self.tools_toggle = _CenteredTextButton("工具调用 0")
        self.tools_toggle.setObjectName("overviewToolsToggle")
        self.tools_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tools_toggle.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.tools_toggle,
            f"QPushButton#overviewToolsToggle {{ background:transparent; border:none; color:@muted;"
            f" font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; padding:0px; text-align:left; }}"
            'QPushButton#overviewToolsToggle[pill="true"] { color:@ink; }'
            "QPushButton#overviewToolsToggle:hover { color:@ink; }"
            'QPushButton#overviewToolsToggle[empty="true"]:hover { color:@muted; }',
        )
        self.tools_toggle.clicked.connect(self._toggle_tools)
        pill_l.addWidget(self.tools_toggle, 0)

        self.tools_chevron = QLabel(self.tools_pill_wrap)
        self.tools_chevron.setFixedSize(ui_px(12), ui_px(12))
        self.tools_chevron.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.tools_chevron.hide()
        pill_l.addWidget(self.tools_chevron, 0, Qt.AlignmentFlag.AlignVCenter)

        tools_bar.addWidget(self.tools_pill_wrap, 0)
        tools_bar.addStretch(1)

        self.elapsed_label = centered_label("用时 0:00", "overviewElapsed")
        self.elapsed_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.elapsed_label,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        tools_bar.addWidget(self.elapsed_label, 0)
        self._tools_layout.addWidget(self.tools_bar_widget)
        plan_body.addWidget(self.tools_section)

    def set_pinned_visual(self, pinned: bool) -> None:
        self._pinned = pinned
        self._pin_hovered = self.pin_button.isVisible() and self.pin_button.underMouse()
        self.pin_button.setToolTip("取消固定" if pinned else "固定到右侧")
        self._update_pin_button()

    def _update_pin_button(self) -> None:
        dpr = self.devicePixelRatioF()
        btn_icon_sz = ui_px(16)
        pin_name = "pin_filled" if self._pinned else "pin"
        pin_color = theme.token("ink" if (self._pinned or self._pin_hovered) else "ink_soft")
        self.pin_button.setIcon(_svg_icon(pin_name, pin_color, dpr, btn_icon_sz, stroke=1.15))
        self.pin_button.setIconSize(QSize(btn_icon_sz, btn_icon_sz))
        self.pin_button.setProperty("pinned", self._pinned)
        self.pin_button.update()

    def sync_theme(self) -> None:
        dpr = self.devicePixelRatioF()
        btn_icon_sz = ui_px(16)
        self._update_pin_button()
        self.more_button.setIcon(_svg_icon("more", theme.token("ink_soft"), dpr, btn_icon_sz, stroke=1.2))
        self.more_button.setIconSize(QSize(btn_icon_sz, btn_icon_sz))
        for div in (self._subagent_div, self._bg_div, self._artifact_div, self._plan_div):
            div.update()
        for row in (self.review_row, self.files_row, self.terminal_row):
            row.sync_theme()
        self.subagent_header.sync_theme()
        self.bg_header.sync_theme()
        self.artifact_header.sync_theme()
        self.plan_header.sync_theme()
        for row in self._subagent_rows.values():
            row.sync_theme()
        for row in self._bg_rows.values():
            row.sync_theme()
        for row in self._artifact_rows.values():
            row.sync_theme()
        chev = "chevron_down" if self._tools_expanded else "chevron_right"
        self.tools_chevron.setPixmap(_svg_pixmap(chev, theme.token("muted"), dpr, ui_px(12), stroke=1.35))
        self.status_card.sync_theme()
        self.status_orb.update()
        self.progress_pct_label.update()
        self.status_meta_label.update()
        self.dot_bar.update()
        self.tool_breakdown_bar.update()
        self.tools_filter_strip.sync_theme()
        self.tools_scroll.sync_theme()
        for row in self._tool_rows:
            row.rail.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ParentChange):
            self.sync_theme()

    def _sync_status_elide(self) -> None:
        if self._status_headline_raw:
            hw = self.status_headline.width() if (self.isVisible() and self.status_headline.isVisibleTo(self)) else 0
            if hw <= 0:
                hw = ui_px(140)
            self.status_headline.setText(
                QFontMetrics(self.status_headline.font()).elidedText(
                    self._status_headline_raw, Qt.TextElideMode.ElideRight, max(64, hw)
                )
            )
        if self._status_meta_raw:
            # 保留完整纯文本供测试与无障碍读取，由 _StatusMetaLabel 内部按分段宽度优雅省略。
            self.status_meta_label.setText(self._status_meta_raw)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_status_elide()

    def eventFilter(self, obj, event):
        etype = event.type()
        if obj in (getattr(self, "status_headline", None), getattr(self, "status_meta_label", None)):
            if etype == QEvent.Type.Resize:
                self._sync_status_elide()
        if obj is getattr(self, "pin_button", None):
            if etype in (QEvent.Type.Enter, QEvent.Type.HoverEnter, QEvent.Type.HoverMove, QEvent.Type.MouseMove):
                if not self._pin_hovered:
                    self._pin_hovered = True
                    self._update_pin_button()
            elif etype in (QEvent.Type.Leave, QEvent.Type.HoverLeave, QEvent.Type.Hide, QEvent.Type.WindowDeactivate):
                if self._pin_hovered:
                    self._pin_hovered = False
                    self._update_pin_button()
        return super().eventFilter(obj, event)

    def _tick_animation(self) -> None:
        if not self.isVisible():
            self._anim_timer.stop()
            return
        snap = self.store.snapshot
        has_in_progress = any(s.status == "in_progress" for s in snap.plan.steps)
        if not snap.has_active_work and not has_in_progress:
            self._anim_timer.stop()
            return
        elapsed = time.monotonic() - self._anim_started
        spin_phase = (elapsed / SPINNER_PERIOD) % 1.0
        orb_phase = (elapsed / 9.0) % 1.0
        sweep_phase = (elapsed / 1.8) % 1.0
        plan_prog = (snap.plan.done_count / float(snap.plan.total_count)) if snap.plan.has_steps else 0.0
        has_issues, issue_tone, status_counts = self._status_issue_state(snap)
        self.status_orb.set_state(
            kind=snap.status_kind,
            active=snap.has_active_work,
            has_steps=snap.plan.has_steps,
            phase=orb_phase,
            progress=plan_prog,
            has_issues=has_issues,
            issue_tone=issue_tone,
            card_bg=self.status_card.surface_base_color(),
        )
        statuses = tuple(s.status for s in snap.plan.steps)
        self.dot_bar.set_progress(statuses, active=snap.has_active_work, phase=sweep_phase)
        if not snap.plan.has_steps and snap.tool_calls:
            self.tool_breakdown_bar.set_counts(
                **status_counts,
                active=snap.has_active_work,
                phase=sweep_phase,
            )
        for row, step in zip(self._plan_rows, snap.plan.steps):
            if step.status == "in_progress":
                row.indicator.set_status("in_progress", spin_phase, running=snap.has_active_work)
        if self.tools_scroll.isVisible():
            by_id = {c.tool_id: c for c in snap.tool_calls}
            total_rows = len(self._tool_rows)
            for idx, row in enumerate(self._tool_rows):
                item = by_id.get(row.tool_id)
                if item is not None and item.status == "running":
                    row.rail.set_state(
                        "running",
                        has_prev=(idx > 0),
                        has_next=(idx < total_rows - 1),
                        category=classify_tool_call(item.name),
                        phase=spin_phase,
                    )

    def render(self, snap: OverviewSnapshot) -> None:
        # 1. 快捷区
        show_review = self.is_section_enabled("review")
        show_files = self.is_section_enabled("files")
        show_term = self.is_section_enabled("terminal")
        self.review_row.setVisible(show_review)
        self.files_row.setVisible(show_files)
        self.terminal_row.setVisible(show_term)
        self.quick_section.setVisible(show_review or show_files or show_term)
        self.review_row.set_diff_stats(snap.diff.added, snap.diff.removed, visible=snap.diff.available)
        if snap.diff.available and snap.diff.file_count > 0:
            self.review_row.setToolTip(f"{snap.diff.file_count} 文件 +{snap.diff.added} -{snap.diff.removed}")
        else:
            self.review_row.setToolTip("查看变更")

        # 2. 子智能体区（仅在有条目且已启用时显示）
        sub_count = len(snap.subagents)
        show_sub = sub_count > 0 and self.is_section_enabled("subagents")
        self.subagent_section.setVisible(show_sub)
        if show_sub:
            self.subagent_header.set_badge(str(sub_count))
            self._sync_subagent_rows(snap.subagents)
            self._subagent_empty.setVisible(False)

        # 3. 后台任务区（Shell / 预览服务，仅在有条目且已启用时显示）
        bg_count = len(snap.background_tasks)
        show_bg = bg_count > 0 and self.is_section_enabled("bg")
        self.bg_section.setVisible(show_bg)
        if show_bg:
            self.bg_header.set_badge(str(bg_count))
            # 当用户还没手动切换过后台任务、没有计划且无运行中轮次、仅有运行中后台任务时自动展开后台任务
            if (not self._bg_user_toggled and not self._user_picked_section
                    and snap.running_background > 0
                    and not snap.is_busy and not snap.plan.has_steps):
                self._set_section_expanded("bg", True)
            self._sync_bg_rows(snap.background_tasks)
            self._bg_empty.setVisible(False)

        # 3.5 产物区（仅在有条目且已启用时显示；有产物且用户未手动折叠时自动展开，点开概览即可直达成品）
        art_count = len(snap.artifacts)
        show_art = art_count > 0 and self.is_section_enabled("artifacts")
        self.artifact_section.setVisible(show_art)
        if show_art:
            self.artifact_header.set_badge(str(art_count))
            if not self._artifacts_user_toggled and not self._artifacts_expanded:
                self._set_section_expanded("artifacts", True)
            self._sync_artifact_rows(snap.artifacts)
            self._artifact_empty.setVisible(False)
        elif not self._artifacts_user_toggled and self._artifacts_expanded:
            self._set_section_expanded("artifacts", False)

        # 4. 任务进度区（有结构化步骤且用户未手动切换过任务进度时自动展开；无步骤时保持单行状态胶囊）
        show_plan = self.is_section_enabled("plan")
        self.plan_section.setVisible(show_plan)
        if not self._plan_user_toggled:
            if snap.plan.has_steps and not self._plan_expanded:
                self._set_section_expanded("plan", True)
            elif not snap.plan.has_steps and self._plan_expanded:
                self._set_section_expanded("plan", False)

        # 仅在前面存在可见区块时才显示顶部分隔线，避免隐藏全部快捷项时顶栏下多出横线
        has_above = show_review or show_files or show_term
        for visible_flag, div in (
            (show_sub, self._subagent_div),
            (show_bg, self._bg_div),
            (show_art, self._artifact_div),
            (show_plan, self._plan_div),
        ):
            div.setVisible(visible_flag and has_above)
            if visible_flag:
                has_above = True

        # 构造右侧状态耗时胶囊（「进行中 0:27」浅蓝 / 「已完成 8:36」浅灰）
        done_prefix = {
            "failed": "已失败",
            "cancelled": "已停止",
            "needs_input": "等待你补充",
        }.get(snap.last_turn_status, "已完成")
        done_badge = f"{done_prefix} {snap.turn_elapsed_text}" if snap.turn_elapsed_sec > 0 else done_prefix

        if snap.plan.has_steps:
            if not self._plan_expanded and snap.is_busy:
                self.plan_header.set_badge(f"进行中 {snap.turn_elapsed_text}", visible=True, accent=True)
            elif not self._plan_expanded and not snap.is_busy:
                self.plan_header.set_badge(done_badge, visible=True, accent=False)
            else:
                self.plan_header.set_badge(f"{snap.plan.done_count}/{snap.plan.total_count}", visible=True, accent=snap.is_busy)
            self.progress_pct_label.setText(f"{snap.plan.progress_pct}%")
            self.progress_pct_label.setVisible(True)
            self.plan_steps_widget.setVisible(True)
            self._sync_plan_rows(snap.plan.steps, running=snap.has_active_work)
        else:
            if self._plan_expanded and len(snap.tool_calls) > 0:
                self.plan_header.set_badge(str(len(snap.tool_calls)), visible=True, accent=snap.is_busy)
            elif snap.is_busy:
                self.plan_header.set_badge(f"进行中 {snap.turn_elapsed_text}", visible=True, accent=True)
            elif snap.has_completed_turn or snap.turn_elapsed_sec > 0:
                self.plan_header.set_badge(done_badge, visible=True, accent=False)
            else:
                self.plan_header.set_badge("0/0", visible=False)
            show_elapsed_right = (snap.has_completed_turn or snap.is_busy) and snap.turn_elapsed_sec > 0
            self.progress_pct_label.setText(snap.turn_elapsed_text if show_elapsed_right else "")
            self.progress_pct_label.setVisible(show_elapsed_right)
            self.plan_steps_widget.hide()
        self.plan_body_widget.setVisible(self._plan_expanded)

        self._status_headline_raw = snap.status_headline
        self.status_headline.setToolTip(snap.status_headline)
        headline_emph = bool(snap.plan.has_steps or snap.has_completed_turn or snap.has_active_work)
        if self.status_headline.property("emphasis") != headline_emph:
            self.status_headline.setProperty("emphasis", headline_emph)
            self.status_headline.setFont(_ov_font(13, weight=500 if headline_emph else 400))
            self.status_headline.style().unpolish(self.status_headline)
            self.status_headline.style().polish(self.status_headline)
        meta_text, status_counts = self._summarize_status_meta(snap)
        self._status_meta_raw = meta_text
        if meta_text:
            self.status_meta_label.setToolTip(meta_text)
            self.status_meta_label.show()
        else:
            self.status_meta_label.clear()
            self.status_meta_label.hide()
        self._sync_status_elide()

        elapsed = time.monotonic() - self._anim_started
        plan_prog = (snap.plan.done_count / float(snap.plan.total_count)) if snap.plan.has_steps else 0.0
        tool_ok_ratio = (
            (status_counts["ok"] / float(len(snap.tool_calls)))
            if snap.tool_calls else 0.0
        )
        badge_prog = plan_prog if snap.plan.has_steps else tool_ok_ratio
        has_issues = (status_counts["error"] + status_counts["denied"] + status_counts["notice"]) > 0
        issue_tone = "error" if status_counts["error"] > 0 else "warning"
        self.status_card.set_status_tone(
            snap.status_kind,
            active=snap.has_active_work,
            has_issues=has_issues,
        )
        if snap.has_active_work:
            self.progress_pct_label.set_tone("running")
        elif snap.status_kind == "failed":
            self.progress_pct_label.set_tone("danger")
        elif snap.status_kind in ("blocked", "partial"):
            self.progress_pct_label.set_tone("warning")
        else:
            self.progress_pct_label.set_tone("neutral")
        self.status_orb.set_state(
            kind=snap.status_kind,
            active=snap.has_active_work,
            has_steps=snap.plan.has_steps,
            phase=(elapsed / 9.0) % 1.0,
            progress=badge_prog,
            has_issues=has_issues,
            issue_tone=issue_tone,
            card_bg=self.status_card.surface_base_color(),
        )
        self.dot_bar.set_progress(tuple(s.status for s in snap.plan.steps), active=snap.has_active_work, phase=(elapsed / 1.8) % 1.0)
        self.dot_bar.setVisible(snap.plan.has_steps)
        self.dot_bar_wrap.setVisible(snap.plan.has_steps)

        show_breakdown = (not snap.plan.has_steps) and len(snap.tool_calls) > 0
        self.tool_breakdown_bar.setVisible(show_breakdown)
        if show_breakdown:
            self.tool_breakdown_bar.set_counts(
                **status_counts,
                active=snap.has_active_work,
                phase=(elapsed / 1.8) % 1.0,
            )
            parts = []
            for label_txt, cnt in (
                ("成功", status_counts["ok"]),
                ("执行中", status_counts["running"]),
                ("提示", status_counts["notice"]),
                ("拒绝", status_counts["denied"]),
                ("失败", status_counts["error"]),
                ("停止", status_counts["stopped"]),
            ):
                if cnt > 0:
                    parts.append(f"{label_txt} {cnt}")
            tip = " · ".join(parts)
            if has_issues:
                tip = f"{tip}\n点击筛选异常调用" if tip else "点击筛选异常调用"
            self.tool_breakdown_bar.setToolTip(tip)

        # 5. 工具调用时间线、分类筛选与汇总条：有步骤时保留「工具调用 N」折叠胶囊；无步骤时直接展示分类时间线
        tool_count = len(snap.tool_calls)
        want_top_bar = snap.plan.has_steps
        if want_top_bar != self._tools_bar_on_top:
            self._tools_bar_on_top = want_top_bar
            self._tools_layout.removeWidget(self.tools_bar_widget)
            self._tools_layout.removeWidget(self.tools_filter_strip)
            self._tools_layout.removeWidget(self.tools_scroll)
            if want_top_bar:
                self._tools_layout.addWidget(self.tools_bar_widget)
                self._tools_layout.addWidget(self.tools_filter_strip)
                self._tools_layout.addWidget(self.tools_scroll)
            else:
                self._tools_layout.addWidget(self.tools_filter_strip)
                self._tools_layout.addWidget(self.tools_scroll)
                self._tools_layout.addWidget(self.tools_bar_widget)
        if self.tools_pill_wrap.property("pill") != want_top_bar:
            self.tools_pill_wrap.setProperty("pill", want_top_bar)
            self.tools_toggle.setProperty("pill", want_top_bar)
            self._tools_pill_layout.setContentsMargins(0, 0, 0, 0)
            for w in (self.tools_pill_wrap, self.tools_toggle):
                w.style().unpolish(w)
                w.style().polish(w)
        # 0 次调用时没有可展开的内容：不显示箭头，也不给可点击的手型与悬停变亮，
        # 否则「工具调用 0 ›」是个点了没反应的假门。
        empty_tools = tool_count == 0
        self.tools_chevron.setVisible(want_top_bar and not empty_tools)
        tools_cursor = Qt.CursorShape.ArrowCursor if empty_tools else Qt.CursorShape.PointingHandCursor
        for w in (self.tools_pill_wrap, self.tools_toggle):
            if w.cursor().shape() != tools_cursor:
                w.setCursor(tools_cursor)
        if self.tools_toggle.property("empty") != empty_tools:
            self.tools_toggle.setProperty("empty", empty_tools)
            self.tools_toggle.style().unpolish(self.tools_toggle)
            self.tools_toggle.style().polish(self.tools_toggle)

        filter_specs, filtered_calls = self._compute_tool_facets(snap.tool_calls)
        self._tool_row_hints = self._compute_dup_hints(snap.tool_calls)

        auto_expand_tools = (not self._tools_user_toggled) and (not snap.plan.has_steps) and tool_count > 0
        show_tools = (self._tools_expanded or auto_expand_tools) and tool_count > 0
        show_filter = show_tools and tool_count >= 4 and len(filter_specs) >= 3
        self.tools_filter_strip.setVisible(show_filter)
        if show_filter:
            self.tools_filter_strip.set_facets(filter_specs, self._tool_filter)

        if show_tools or tool_count <= 16:
            self._sync_tool_rows(filtered_calls)
        else:
            self._tool_rows_generation += 1
            self._tool_rows_pending = filtered_calls
        show_tools_bar = snap.plan.has_steps and (tool_count > 0 or snap.has_active_work or snap.turn_elapsed_sec > 0)
        self.tools_bar_widget.setVisible(show_tools_bar)
        self.tools_section.setVisible(show_tools or show_tools_bar)
        self.tools_toggle.setText(f"工具调用 {tool_count}")
        self.elapsed_label.setText(f"用时 {snap.turn_elapsed_text}")
        self.tools_scroll.setVisible(show_tools)
        if want_top_bar:
            dpr = self.devicePixelRatioF()
            chev = "chevron_down" if show_tools else "chevron_right"
            self.tools_chevron.setPixmap(_svg_pixmap(chev, theme.token("ink_soft"), dpr, ui_px(12), stroke=1.35))
        if show_tools:
            row_stride = ui_px(27)
            max_h = ui_px(208 if not snap.plan.has_steps else 156)
            natural_tools_h = min(max_h, max(ui_px(28), len(filtered_calls) * row_stride + ui_px(2)))
            self.tools_scroll.setFixedHeight(natural_tools_h)
            self.tools_scroll._sync_fade()

        # 驱动轻动效
        has_in_progress = any(s.status == "in_progress" for s in snap.plan.steps)
        if self.isVisible() and (snap.has_active_work or has_in_progress):
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        elif self._anim_timer.isActive():
            self._anim_timer.stop()

    def _sync_subagent_rows(self, items: tuple[SubagentItem, ...]) -> None:
        alive = {item.id for item in items}
        for tid in list(self._subagent_rows):
            if tid not in alive:
                row = self._subagent_rows.pop(tid)
                self.subagent_list.removeWidget(row)
                row.deleteLater()
        for idx, item in enumerate(items):
            row = self._subagent_rows.get(item.id)
            if row is None:
                row = _SubagentRow(item, self._open_subagent_detail, self._confirm_stop_subagent, self.subagent_list_widget)
                self._subagent_rows[item.id] = row
                self.subagent_list.insertWidget(idx, row)
            else:
                row.update_item(item)
                if self.subagent_list.indexOf(row) != idx:
                    self.subagent_list.removeWidget(row)
                    self.subagent_list.insertWidget(idx, row)

    def _sync_bg_rows(self, tasks: tuple[Any, ...]) -> None:
        board = getattr(self._host_window, "background_board", None)
        if board is None:
            return
        alive = {t.terminal_id for t in tasks}
        for tid in list(self._bg_rows):
            if tid not in alive:
                row = self._bg_rows.pop(tid)
                self.bg_list.removeWidget(row)
                row.deleteLater()
        for idx, view in enumerate(tasks):
            row = self._bg_rows.get(view.terminal_id)
            if row is None:
                row = _OverviewBgTaskRow(view, board, self.bg_list_widget)
                self._bg_rows[view.terminal_id] = row
                self.bg_list.insertWidget(idx, row)
            else:
                row.update_view(view)

    def _sync_artifact_rows(self, items: tuple[ArtifactItem, ...]) -> None:
        alive = {item.path for item in items}
        for path_str in list(self._artifact_rows):
            if path_str not in alive:
                row = self._artifact_rows.pop(path_str)
                self.artifact_list.removeWidget(row)
                row.deleteLater()
        for idx, item in enumerate(items):
            row = self._artifact_rows.get(item.path)
            if row is None:
                row = _ArtifactItemRow(item, self._open_artifact, self.artifact_list_widget)
                self._artifact_rows[item.path] = row
                self.artifact_list.insertWidget(idx, row)
            else:
                row.update_item(item)

    def _sync_plan_rows(self, steps: tuple[PlanStepItem, ...], *, running: bool = False) -> None:
        while len(self._plan_rows) > len(steps):
            row = self._plan_rows.pop()
            self.plan_steps_layout.removeWidget(row)
            row.deleteLater()
        phase = ((time.monotonic() - self._anim_started) / SPINNER_PERIOD) % 1.0
        for idx, step in enumerate(steps):
            if idx < len(self._plan_rows):
                self._plan_rows[idx].update_step(step, phase, running=running)
            else:
                row = _PlanStepRow(step, self.plan_steps_widget)
                row.update_step(step, phase, running=running)
                self._plan_rows.append(row)
                self.plan_steps_layout.addWidget(row)

    _INITIAL_TOOL_ROW_BATCH = 16
    _TOOL_ROW_SLICE = 12

    def _summarize_status_meta(self, snap: OverviewSnapshot) -> tuple[str, dict[str, int]]:
        counts = {"ok": 0, "running": 0, "notice": 0, "denied": 0, "error": 0, "stopped": 0}
        for call in snap.tool_calls:
            st = call.status if call.status in counts else "ok"
            counts[st] += 1

        if snap.plan.has_steps:
            in_prog = sum(1 for s in snap.plan.steps if s.status == "in_progress")
            if snap.plan.done_count >= snap.plan.total_count:
                return f"全部 {snap.plan.total_count} 步已完成", counts
            if in_prog > 0:
                return f"已完成 {snap.plan.done_count}/{snap.plan.total_count} 步 · 进行中 {in_prog}", counts
            return f"已完成 {snap.plan.done_count}/{snap.plan.total_count} 步", counts

        tool_count = len(snap.tool_calls)
        if tool_count > 0:
            parts = [f"{tool_count} 次调用"]
            for key, label in (
                ("running", "执行中"),
                ("error", "失败"),
                ("denied", "拒绝"),
                ("notice", "提示"),
                ("stopped", "停止"),
            ):
                if counts[key] > 0:
                    parts.append(f"{label} {counts[key]}")
            if len(parts) == 1:
                parts.append("全部成功")
            return " · ".join(parts), counts

        if snap.has_active_work:
            return "正在处理中", counts
        if snap.has_completed_turn:
            return {
                "failed": "本轮执行失败",
                "cancelled": "已按请求停止",
                "blocked": "尚有待处理问题",
                "needs_input": "等待补充信息",
            }.get(snap.last_turn_status, "本轮无工具调用"), counts
        return "发送消息开始任务", counts

    def _compute_tool_facets(
        self,
        calls: tuple[ToolCallItem, ...],
    ) -> tuple[list[tuple[str, str, str]], tuple[ToolCallItem, ...]]:
        if not calls:
            self._tool_filter = "all"
            return [], ()
        cat_counts: dict[str, int] = {}
        err_count = 0
        warn_count = 0
        for c in calls:
            cat = classify_tool_call(c.name)
            cat_counts[cat] = cat_counts.get(cat, 0) + 1
            if c.status == "error":
                err_count += 1
            elif c.status in ("denied", "notice"):
                warn_count += 1
        issue_total = err_count + warn_count
        specs: list[tuple[str, str, str]] = [("all", f"全部 {len(calls)}", "neutral")]
        order = ("read", "search", "run", "edit", "agent", "web", "other")
        for cat in sorted(cat_counts, key=lambda k: (-cat_counts[k], order.index(k) if k in order else 99)):
            specs.append((cat, f"{tool_category_label(cat)} {cat_counts[cat]}", "neutral"))
        if issue_total > 0:
            specs.append(("issues", f"异常 {issue_total}", "danger" if err_count > 0 else "warning"))

        valid_keys = {k for k, _lbl, _tone in specs}
        if self._tool_filter not in valid_keys:
            self._tool_filter = "all"

        if self._tool_filter == "all":
            return specs, calls
        if self._tool_filter == "issues":
            return specs, tuple(c for c in calls if c.status in ("error", "denied", "notice"))
        return specs, tuple(c for c in calls if classify_tool_call(c.name) == self._tool_filter)

    @staticmethod
    def _compute_dup_hints(calls: tuple[ToolCallItem, ...]) -> dict[str, str]:
        groups: dict[str, list[ToolCallItem]] = {}
        for c in calls:
            if c.summary:
                groups.setdefault(c.summary, []).append(c)
        hints: dict[str, str] = {}
        for group in groups.values():
            if len(group) < 2:
                continue
            per_item: list[tuple[str, str]] = []
            distinct_dirs: set[str] = set()
            for c in group:
                detail = getattr(c, "detail", "") or ""
                hint = _compact_parent_dir(detail) if detail else ""
                if hint:
                    distinct_dirs.add(hint)
                per_item.append((c.tool_id, hint))
            # 仅当同名文件来自至少两个不同目录时才展示父目录提示，避免同目录重复操作浪费标题宽度
            if len(distinct_dirs) < 2:
                continue
            for tid, hint in per_item:
                if hint:
                    hints[tid] = hint
        return hints

    @staticmethod
    def _status_issue_state(snap: OverviewSnapshot) -> tuple[bool, str, dict[str, int]]:
        counts = {"ok": 0, "running": 0, "notice": 0, "denied": 0, "error": 0, "stopped": 0}
        for call in snap.tool_calls:
            st = call.status if call.status in counts else "ok"
            counts[st] += 1
        has_issues = (counts["error"] + counts["denied"] + counts["notice"]) > 0
        issue_tone = "error" if counts["error"] > 0 else "warning"
        return has_issues, issue_tone, counts

    def _on_breakdown_filter_clicked(self, key: str) -> None:
        if not self.store.snapshot.tool_calls:
            return
        target = "all" if self._tool_filter == key else key
        self._on_tool_filter_changed(target)

    def _on_tool_filter_changed(self, key: str) -> None:
        if key == self._tool_filter:
            return
        self._tool_filter = key

        def _do() -> None:
            self.render(self.store.snapshot)
            self.tools_scroll.verticalScrollBar().setValue(0)
            self.tools_scroll._sync_fade()

        self._run_toggle_redraw(_do)

    def _sync_tool_rows(self, calls: tuple[ToolCallItem, ...]) -> None:
        self._tool_rows_generation += 1
        generation = self._tool_rows_generation
        self._tool_rows_pending = ()
        self._tool_rows_pending_start = 0
        total = len(calls)
        immediate = total if total <= self._INITIAL_TOOL_ROW_BATCH else self._INITIAL_TOOL_ROW_BATCH
        now = time.monotonic()
        phase = ((now - self._anim_started) / SPINNER_PERIOD) % 1.0
        hints = self._tool_row_hints
        updates = self.tools_list_widget.updatesEnabled()
        if updates:
            self.tools_list_widget.setUpdatesEnabled(False)
        try:
            with hold_typography(self.tools_list_widget, fonts=False):
                while len(self._tool_rows) > total:
                    row = self._tool_rows.pop()
                    self.tools_list.removeWidget(row)
                    row.deleteLater()
                for idx in range(immediate):
                    item = calls[idx]
                    if idx < len(self._tool_rows):
                        row = self._tool_rows[idx]
                    else:
                        row = _ToolCallRow(item, self.tools_list_widget)
                        self._tool_rows.append(row)
                        self.tools_list.addWidget(row)
                    row.update_item(
                        item,
                        has_prev=(idx > 0),
                        has_next=(idx < total - 1),
                        now=now,
                        dup_hint=hints.get(item.tool_id, ""),
                        phase=phase,
                    )
        finally:
            if updates:
                self.tools_list_widget.setUpdatesEnabled(True)
        if immediate < total:
            self._tool_rows_pending = calls
            self._tool_rows_pending_start = immediate
            if self.isVisible():
                QTimer.singleShot(0, self, lambda g=generation, start=immediate: self._append_tool_row_slice(g, start))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._tool_rows_pending and self._tool_rows_pending_start < len(self._tool_rows_pending):
            generation = self._tool_rows_generation
            start = self._tool_rows_pending_start
            QTimer.singleShot(0, self, lambda g=generation, s=start: self._append_tool_row_slice(g, s))

    def _append_tool_row_slice(self, generation: int, start: int) -> None:
        if generation != self._tool_rows_generation or not isValid(self.tools_list_widget):
            return
        calls = self._tool_rows_pending
        total = len(calls)
        if start >= total:
            self._tool_rows_pending = ()
            self._tool_rows_pending_start = 0
            return
        if not self.isVisible():
            self._tool_rows_pending_start = start
            return
        stop = min(total, start + self._TOOL_ROW_SLICE)
        now = time.monotonic()
        phase = ((now - self._anim_started) / SPINNER_PERIOD) % 1.0
        hints = self._tool_row_hints
        updates = self.tools_list_widget.updatesEnabled()
        if updates:
            self.tools_list_widget.setUpdatesEnabled(False)
        try:
            with hold_typography(self.tools_list_widget, fonts=False):
                for idx in range(start, stop):
                    item = calls[idx]
                    if idx < len(self._tool_rows):
                        row = self._tool_rows[idx]
                    else:
                        row = _ToolCallRow(item, self.tools_list_widget)
                        self._tool_rows.append(row)
                        self.tools_list.addWidget(row)
                    row.update_item(
                        item,
                        has_prev=(idx > 0),
                        has_next=(idx < total - 1),
                        now=now,
                        dup_hint=hints.get(item.tool_id, ""),
                        phase=phase,
                    )
        finally:
            if updates:
                self.tools_list_widget.setUpdatesEnabled(True)
        if stop < total:
            self._tool_rows_pending_start = stop
            QTimer.singleShot(0, self, lambda g=generation, nxt=stop: self._append_tool_row_slice(g, nxt))
        else:
            self._tool_rows_pending = ()
            self._tool_rows_pending_start = 0
            self.tools_scroll._sync_fade()

    # ── 分区独立折叠与快捷跳转 ──────────────────────────────────────

    def _section_widgets(self, section: str) -> tuple[str, _SectionHeader, QWidget]:
        if section == "subagents":
            return "_subagents_expanded", self.subagent_header, self.subagent_list_widget
        if section == "bg":
            return "_bg_expanded", self.bg_header, self.bg_list_widget
        if section == "artifacts":
            return "_artifacts_expanded", self.artifact_header, self.artifact_list_widget
        if section == "plan":
            return "_plan_expanded", self.plan_header, self.plan_body_widget
        raise ValueError(f"Unknown overview section: {section}")

    def _is_section_expanded(self, section: str) -> bool:
        attr, _header, _body = self._section_widgets(section)
        return bool(getattr(self, attr))

    def _set_section_expanded(self, section: str, expanded: bool) -> None:
        attr, header, body = self._section_widgets(section)
        flag = bool(expanded)
        setattr(self, attr, flag)
        header.set_expanded(flag)
        body.setVisible(flag)
        if flag:
            self._active_section = section
        elif self._active_section == section:
            self._active_section = next(
                (key for key in ("plan", "artifacts", "bg", "subagents") if self._is_section_expanded(key)),
                None,
            )

    def _apply_accordion(self, active: str | None) -> None:
        self._active_section = active
        for key in ("subagents", "bg", "artifacts", "plan"):
            attr, header, body = self._section_widgets(key)
            flag = (active == key)
            setattr(self, attr, flag)
            header.set_expanded(flag)
            body.setVisible(flag)

    def sync_inner_layouts(self) -> None:
        if self.tools_scroll.isVisible():
            _activate_layouts_bottom_up(self.tools_list_widget)
        _activate_layouts_bottom_up(self.body)

    def sync_layout_now(self) -> None:
        self.sync_inner_layouts()
        if self.layout() is not None:
            self.layout().activate()
        _sync_scroll_child(self.scroll, self.body)
        if self.tools_scroll.isVisible():
            _sync_scroll_child(self.tools_scroll, self.tools_list_widget)

    def _run_toggle_redraw(self, action) -> None:
        host = (
            self.controller.floating_card
            if self.controller.is_floating_visible()
            else (self.controller.dock_frame if self.controller.is_docked_visible() else None)
        )
        if host is not None:
            host.setUpdatesEnabled(False)
        try:
            action()
            # 先把嵌套分组的 sizeHint 压实，再由 controller 缩放外框，最后同步滚动内页与视口几何。
            self.sync_inner_layouts()
            self.controller.relayout()
            self.sync_layout_now()
            from codepulse.desktop.theme import desktop_ui as ui
            ui.settle_disclosure_layout(self.body, stop_at=host)
        finally:
            if host is not None:
                host.setUpdatesEnabled(True)
                host.update()

    def _toggle_section(self, section: str) -> None:
        self._user_picked_section = True

        def _do() -> None:
            self._set_section_expanded(section, not self._is_section_expanded(section))
            self.render(self.store.snapshot)

        self._run_toggle_redraw(_do)

    def _toggle_subagents(self) -> None:
        self._toggle_section("subagents")

    def _toggle_bg(self) -> None:
        self._bg_user_toggled = True
        self._toggle_section("bg")

    def _toggle_artifacts(self) -> None:
        self._artifacts_user_toggled = True
        self._toggle_section("artifacts")

    def _toggle_plan(self) -> None:
        self._plan_user_toggled = True
        self._toggle_section("plan")

    def _open_artifact(self, path_str: str) -> None:
        from pathlib import Path
        fw = getattr(self._host_window, "file_workspace", None)
        path = Path(path_str)
        if fw is not None and path.is_file():
            fw.open_file(path)
        elif hasattr(self._host_window, "_set_status"):
            self._host_window._set_status(f"产物文件不存在或已移动：{path.name}", timeout_ms=2600)
        if not self._pinned:
            self.controller.hide_floating()

    def _toggle_tools(self) -> None:
        if not self.store.snapshot.tool_calls:
            return
        self._tools_user_toggled = True

        def _do() -> None:
            self._tools_expanded = not self._tools_expanded
            tool_count = len(self.store.snapshot.tool_calls)
            show_tools = self._tools_expanded and tool_count > 0
            if show_tools:
                filter_specs, filtered_calls = self._compute_tool_facets(self.store.snapshot.tool_calls)
                self._tool_row_hints = self._compute_dup_hints(self.store.snapshot.tool_calls)
                show_filter = tool_count >= 4 and len(filter_specs) >= 3
                self.tools_filter_strip.setVisible(show_filter)
                if show_filter:
                    self.tools_filter_strip.set_facets(filter_specs, self._tool_filter)
                self._sync_tool_rows(filtered_calls)
            else:
                self.tools_filter_strip.hide()
            self.tools_scroll.setVisible(show_tools)
            if show_tools:
                row_stride = ui_px(27)
                max_h = ui_px(208 if not self.store.snapshot.plan.has_steps else 156)
                self.tools_scroll.setFixedHeight(min(max_h, max(ui_px(28), len(filtered_calls) * row_stride + ui_px(2))))
                self.tools_scroll._sync_fade()
            self.sync_theme()

        self._run_toggle_redraw(_do)

    def _open_review(self) -> None:
        fw = getattr(self._host_window, "file_workspace", None)
        if fw is not None:
            scope = self.store.snapshot.diff.scope
            fw.show_changes()
            if scope in ("session", "git") and hasattr(fw, "set_change_scope"):
                try:
                    fw.set_change_scope(scope)
                except Exception:
                    _LOG.debug("切换工作区变更视图失败", exc_info=True)
        if not self._pinned:
            self.controller.hide_floating()

    def _open_files(self) -> None:
        fw = getattr(self._host_window, "file_workspace", None)
        if fw is not None:
            fw.reveal_workspace()
        if not self._pinned:
            self.controller.hide_floating()

    def _open_terminal(self) -> None:
        fw = getattr(self._host_window, "file_workspace", None)
        if fw is not None:
            fw.open_terminal()
        if not self._pinned:
            self.controller.hide_floating()

    def _open_plugins(self) -> None:
        if not self._pinned:
            self.controller.hide_floating()
        opener = getattr(self._host_window, "_open_plugins", None)
        if callable(opener):
            opener()

    def _open_subagent_detail(self, task_id: str) -> None:
        fw = getattr(self._host_window, "file_workspace", None)
        if fw is not None and hasattr(fw, "open_subagent_detail"):
            fw.open_subagent_detail(task_id)
        if not self._pinned:
            self.controller.hide_floating()

    def _confirm_stop_subagent(self, task_id: str, title: str) -> None:
        dialog = CancelTaskDialog(self._host_window, f"子智能体：{title}")
        dialog.setWindowTitle("停止子智能体？")
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.store.stop_subagent(task_id)

    def _load_hidden_sections(self) -> set[str]:
        settings = getattr(self._host_window, "_settings", None)
        if settings is None:
            return set()
        try:
            raw = settings.value("overview/hidden_sections", "", type=str) or ""
            return {part.strip() for part in str(raw).split(",") if part.strip()}
        except Exception:
            return set()

    def _save_hidden_sections(self) -> None:
        settings = getattr(self._host_window, "_settings", None)
        if settings is None:
            return
        try:
            settings.setValue("overview/hidden_sections", ",".join(sorted(self._hidden_sections)))
        except Exception:
            _LOG.debug("保存概览折叠区域配置失败", exc_info=True)

    def is_section_enabled(self, key: str) -> bool:
        return key not in self._hidden_sections

    def set_section_enabled(self, key: str, enabled: bool) -> None:
        if enabled:
            self._hidden_sections.discard(key)
        else:
            self._hidden_sections.add(key)
            if key in ("subagents", "bg", "artifacts", "plan"):
                self._set_section_expanded(key, False)
        self._save_hidden_sections()
        self._run_toggle_redraw(lambda: self.render(self.store.snapshot))
        self.controller._sync_chrome()

    def _close_more_menu(self) -> None:
        if popup_open(self._customize_popup):
            self._customize_popup.close()
        self._customize_popup = None

    def _open_more_menu(self) -> None:
        if popup_open(self._customize_popup):
            self._close_more_menu()
            return
        popup = _CustomizeSectionsPopup(self)
        self._customize_popup = popup
        popup.destroyed.connect(lambda *_: setattr(self, "_customize_popup", None))
        popup.show_anchored(self.more_button, self._host_window)


if TYPE_CHECKING:
    from codepulse.desktop.shell.desktop_overview_controller import (
        OverviewCapsule as OverviewCapsule,
        OverviewController as OverviewController,
        OverviewDockFrame as OverviewDockFrame,
        OverviewFloatingCard as OverviewFloatingCard,
        OverviewTopbarButton as OverviewTopbarButton,
    )

_CONTROLLER_EXPORTS = (
    "OverviewCapsule",
    "OverviewController",
    "OverviewDockFrame",
    "OverviewFloatingCard",
    "OverviewTopbarButton",
)


def __getattr__(name: str) -> Any:
    if name in _CONTROLLER_EXPORTS:
        from codepulse.desktop.shell import desktop_overview_controller as _ctrl

        return getattr(_ctrl, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "OverviewCapsule",
    "OverviewController",
    "OverviewDockFrame",
    "OverviewFloatingCard",
    "OverviewPanelContent",
    "OverviewTopbarButton",
    "PANEL_WIDTH",
    "STAGE_MIN_WIDTH",
]
