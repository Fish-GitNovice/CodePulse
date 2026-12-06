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
import math
import time
from typing import Any

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.shell.desktop_background_tasks import CancelTaskDialog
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
    _StepIndicator as _StepIndicator,
    _StepProgressBar,
    _SubagentRow,
    _TimelineRailDot as _TimelineRailDot,
    _ToolCallRow,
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
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, paint_popup_shadow, popup_open
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea
from codepulse.desktop.theme.desktop_spinner import PERIOD as SPINNER_PERIOD
from codepulse.desktop.theme.desktop_typography import draw_text_centred, set_ui_height, ui_px
from codepulse.glass.controls import flat_button
from codepulse.glass.surface import centered_label

_LOG = logging.getLogger(__name__)

PANEL_WIDTH = 272
STAGE_MIN_WIDTH = 340
CARD_RADIUS = 14
DOCK_FRAME_MARGINS = (2, 6, 10, 10)
DOCK_SCROLL_RESERVE = 14
DOCK_NAV_RAIL_RESERVE = 36


class OverviewPanelContent(QWidget):
    """概览面板内部完整视图，可在浮层卡片与右侧停靠槽之间无缝复用。"""

    def __init__(self, store: OverviewStore, controller: "OverviewController", parent=None):
        super().__init__(parent)
        self.store = store
        self.controller = controller
        self.window = store.window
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
        self.scroll = RevealScrollArea(self)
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
        plan_body.setContentsMargins(0, 2, 0, 2)
        plan_body.setSpacing(6)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(8, 2, 13, 2)
        status_row.setSpacing(10)
        self.status_orb = _PulseStatusBadge(self.plan_body_widget)
        status_row.addWidget(self.status_orb, 0, Qt.AlignmentFlag.AlignVCenter)
        self._status_headline_raw = "当前会话就绪"
        self.status_headline = centered_label("当前会话就绪", "overviewStatusHeadline")
        self.status_headline.setFont(_ov_font(13, weight=500))
        self.status_headline.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(
            self.status_headline,
            f"QLabel#overviewStatusHeadline {{ color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent; }}"
            'QLabel#overviewStatusHeadline[emphasis="true"] { font-weight:500; }',
        )
        status_row.addWidget(self.status_headline, 1)
        self.progress_pct_label = centered_label("0%", "overviewProgressPct")
        self.progress_pct_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.progress_pct_label,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        status_row.addWidget(self.progress_pct_label, 0)
        plan_body.addLayout(status_row)

        bar_wrap = QHBoxLayout()
        bar_wrap.setContentsMargins(8, 2, 13, 2)
        bar_wrap.setSpacing(0)
        self.dot_bar = _StepProgressBar(self.plan_body_widget)
        bar_wrap.addWidget(self.dot_bar, 1)
        plan_body.addLayout(bar_wrap)

        self.plan_steps_widget = QWidget(self.plan_body_widget)
        self.plan_steps_layout = QVBoxLayout(self.plan_steps_widget)
        self.plan_steps_layout.setContentsMargins(0, 0, 5, 0)
        self.plan_steps_layout.setSpacing(2)
        plan_body.addWidget(self.plan_steps_widget)

        self._build_tools_section(plan_body)

        plan_layout.addWidget(self.plan_body_widget)
        plan_outer.addWidget(plan_inner)
        body_layout.addWidget(self.plan_section)

    def _build_tools_section(self, plan_body: QVBoxLayout) -> None:
        """构建工具调用时间线与底部/顶部折叠汇总条。"""
        self.tools_section = QWidget(self.plan_body_widget)
        self._tools_layout = QVBoxLayout(self.tools_section)
        self._tools_layout.setContentsMargins(0, 2, 0, 0)
        self._tools_layout.setSpacing(6)
        self._tools_bar_on_top = False

        self.tools_scroll = RevealScrollArea(self.tools_section)
        self.tools_scroll.setObjectName("overviewToolsScroll")
        self.tools_scroll.setWidgetResizable(True)
        self.tools_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.tools_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tools_scroll.setMaximumHeight(ui_px(136))
        tools_sb = self.tools_scroll.verticalScrollBar()
        if hasattr(tools_sb, "HANDLE_RIGHT_GAP"):
            tools_sb.HANDLE_RIGHT_GAP = 1
        theme.style_widget(self.tools_scroll, "QScrollArea#overviewToolsScroll { background:transparent; border:none; }")

        self.tools_list_widget = QWidget(self.tools_scroll)
        theme.style_widget(
            self.tools_list_widget,
            "QWidget { background:transparent; }"
            f"QLabel#overviewToolName {{ color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent; }}"
            f"QLabel#overviewToolDur {{ color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent; }}",
        )
        self.tools_list = QVBoxLayout(self.tools_list_widget)
        self.tools_list.setContentsMargins(0, 0, 7, 0)
        self.tools_list.setSpacing(0)
        self.tools_scroll.setWidget(self.tools_list_widget)
        self._tools_layout.addWidget(self.tools_scroll)
        self.tools_scroll.hide()

        self.tools_bar_widget = QWidget(self.tools_section)
        set_ui_height(self.tools_bar_widget, 24)
        tools_bar = QHBoxLayout(self.tools_bar_widget)
        tools_bar.setContentsMargins(8, 0, 13, 0)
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
        self.status_orb.update()
        self.dot_bar.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ParentChange):
            self.sync_theme()

    def eventFilter(self, obj, event):
        if obj is getattr(self, "pin_button", None):
            etype = event.type()
            if etype in (QEvent.Type.Enter, QEvent.Type.HoverEnter):
                if not self._pin_hovered:
                    self._pin_hovered = True
                    self._update_pin_button()
            elif etype in (QEvent.Type.Leave, QEvent.Type.HoverLeave, QEvent.Type.Hide):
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
        self.status_orb.set_state(kind=snap.status_kind, active=snap.has_active_work, has_steps=snap.plan.has_steps, phase=orb_phase)
        statuses = tuple(s.status for s in snap.plan.steps)
        self.dot_bar.set_progress(statuses, active=snap.has_active_work, phase=sweep_phase)
        for row, step in zip(self._plan_rows, snap.plan.steps):
            if step.status == "in_progress":
                row.indicator.set_status("in_progress", spin_phase, running=snap.has_active_work)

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

        # 3.5 产物区（仅在有条目且已启用时显示）
        art_count = len(snap.artifacts)
        show_art = art_count > 0 and self.is_section_enabled("artifacts")
        self.artifact_section.setVisible(show_art)
        if show_art:
            self.artifact_header.set_badge(str(art_count))
            self._sync_artifact_rows(snap.artifacts)
            self._artifact_empty.setVisible(False)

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
        hw = self.status_headline.width() or ui_px(160)
        self.status_headline.setText(
            QFontMetrics(self.status_headline.font()).elidedText(snap.status_headline, Qt.TextElideMode.ElideRight, max(72, hw))
        )
        elapsed = time.monotonic() - self._anim_started
        self.status_orb.set_state(kind=snap.status_kind, active=snap.has_active_work, has_steps=snap.plan.has_steps, phase=(elapsed / 9.0) % 1.0)
        self.dot_bar.set_progress(tuple(s.status for s in snap.plan.steps), active=snap.has_active_work, phase=(elapsed / 1.8) % 1.0)
        self.dot_bar.setVisible(snap.plan.has_steps)

        # 5. 工具调用时间线与汇总条：有步骤时保留「工具调用 N」折叠胶囊；无步骤时直接展示绿色时间线（对齐图三简洁样式）
        tool_count = len(snap.tool_calls)
        want_top_bar = snap.plan.has_steps
        if want_top_bar != self._tools_bar_on_top:
            self._tools_bar_on_top = want_top_bar
            self._tools_layout.removeWidget(self.tools_bar_widget)
            self._tools_layout.removeWidget(self.tools_scroll)
            if want_top_bar:
                self._tools_layout.addWidget(self.tools_bar_widget)
                self._tools_layout.addWidget(self.tools_scroll)
            else:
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

        auto_expand_tools = (not self._tools_user_toggled) and (not snap.plan.has_steps) and tool_count > 0
        show_tools = (self._tools_expanded or auto_expand_tools) and tool_count > 0
        if show_tools or tool_count <= 16:
            self._sync_tool_rows(snap.tool_calls)
        else:
            self._tool_rows_generation += 1
            self._tool_rows_pending = snap.tool_calls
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
            max_h = ui_px(180 if not snap.plan.has_steps else 136)
            natural_tools_h = min(max_h, tool_count * ui_px(26) + ui_px(2))
            self.tools_scroll.setFixedHeight(natural_tools_h)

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
        board = getattr(self.window, "background_board", None)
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

    def _sync_tool_rows(self, calls: tuple[ToolCallItem, ...]) -> None:
        self._tool_rows_generation += 1
        generation = self._tool_rows_generation
        self._tool_rows_pending = ()
        total = len(calls)
        immediate = total if total <= self._INITIAL_TOOL_ROW_BATCH else self._INITIAL_TOOL_ROW_BATCH
        now = time.monotonic()
        updates = self.tools_list_widget.updatesEnabled()
        if updates:
            self.tools_list_widget.setUpdatesEnabled(False)
        try:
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
                row.update_item(item, has_prev=(idx > 0), has_next=(idx < total - 1), now=now)
        finally:
            if updates:
                self.tools_list_widget.setUpdatesEnabled(True)
        if immediate < total:
            self._tool_rows_pending = calls
            QTimer.singleShot(0, self, lambda g=generation, start=immediate: self._append_tool_row_slice(g, start))

    def _append_tool_row_slice(self, generation: int, start: int) -> None:
        if generation != self._tool_rows_generation or not isValid(self.tools_list_widget):
            return
        calls = self._tool_rows_pending
        total = len(calls)
        if start >= total:
            self._tool_rows_pending = ()
            return
        stop = min(total, start + self._TOOL_ROW_SLICE)
        now = time.monotonic()
        updates = self.tools_list_widget.updatesEnabled()
        if updates:
            self.tools_list_widget.setUpdatesEnabled(False)
        try:
            for idx in range(start, stop):
                item = calls[idx]
                if idx < len(self._tool_rows):
                    row = self._tool_rows[idx]
                else:
                    row = _ToolCallRow(item, self.tools_list_widget)
                    self._tool_rows.append(row)
                    self.tools_list.addWidget(row)
                row.update_item(item, has_prev=(idx > 0), has_next=(idx < total - 1), now=now)
        finally:
            if updates:
                self.tools_list_widget.setUpdatesEnabled(True)
        if stop < total:
            QTimer.singleShot(0, self, lambda g=generation, nxt=stop: self._append_tool_row_slice(g, nxt))
        else:
            self._tool_rows_pending = ()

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
        self._toggle_section("artifacts")

    def _toggle_plan(self) -> None:
        self._plan_user_toggled = True
        self._toggle_section("plan")

    def _open_artifact(self, path_str: str) -> None:
        from pathlib import Path
        fw = getattr(self.window, "file_workspace", None)
        path = Path(path_str)
        if fw is not None and path.is_file():
            fw.open_file(path)
        elif hasattr(self.window, "_set_status"):
            self.window._set_status(f"产物文件不存在或已移动：{path.name}", timeout_ms=2600)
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
                self._sync_tool_rows(self.store.snapshot.tool_calls)
            self.tools_scroll.setVisible(show_tools)
            if show_tools:
                self.tools_scroll.setFixedHeight(min(ui_px(136), tool_count * ui_px(26) + ui_px(2)))
            self.sync_theme()

        self._run_toggle_redraw(_do)

    def _open_review(self) -> None:
        fw = getattr(self.window, "file_workspace", None)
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
        fw = getattr(self.window, "file_workspace", None)
        if fw is not None:
            fw.reveal_workspace()
        if not self._pinned:
            self.controller.hide_floating()

    def _open_terminal(self) -> None:
        fw = getattr(self.window, "file_workspace", None)
        if fw is not None:
            fw.open_terminal()
        if not self._pinned:
            self.controller.hide_floating()

    def _open_plugins(self) -> None:
        if not self._pinned:
            self.controller.hide_floating()
        opener = getattr(self.window, "_open_plugins", None)
        if callable(opener):
            opener()

    def _open_subagent_detail(self, task_id: str) -> None:
        fw = getattr(self.window, "file_workspace", None)
        if fw is not None and hasattr(fw, "open_subagent_detail"):
            fw.open_subagent_detail(task_id)
        if not self._pinned:
            self.controller.hide_floating()

    def _confirm_stop_subagent(self, task_id: str, title: str) -> None:
        dialog = CancelTaskDialog(self.window, f"子智能体：{title}")
        dialog.setWindowTitle("停止子智能体？")
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.store.stop_subagent(task_id)

    def _load_hidden_sections(self) -> set[str]:
        settings = getattr(self.window, "_settings", None)
        if settings is None:
            return set()
        try:
            raw = settings.value("overview/hidden_sections", "", type=str) or ""
            return {part.strip() for part in str(raw).split(",") if part.strip()}
        except Exception:
            return set()

    def _save_hidden_sections(self) -> None:
        settings = getattr(self.window, "_settings", None)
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
        popup.show_anchored(self.more_button, self.window)


# ── 双形态宿主容器与入口胶囊 ──────────────────────────────────────────


def _paint_crisp_card(widget: QWidget, painter: QPainter, surface: QRectF, radius: float) -> None:
    """绘制纯净圆角卡面 + 严格 1 物理像素同心矢量圆角外框（全缩放档位四角顺滑无毛边）。"""
    if theme.paint_animation_surface(widget, painter, surface, radius, backdrop=True):
        return
    border_col = QColor(255, 255, 255, 32) if theme.is_dark() else QColor(0, 0, 0, 28)
    theme.paint_surface(painter, surface, radius, fill=theme.token_color("sheet"), border=border_col)


class OverviewFloatingCard(QWidget):
    """未钉住时的窗内浮层卡片（轻柔环境投影 + 1 物理像素锐利圆角卡面）。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("overviewFloatingCard")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN)
        self._layout.setSpacing(0)
        self.hide()

    def set_content(self, content: QWidget) -> None:
        if self._layout.indexOf(content) == -1:
            with hold_typography():
                self._layout.addWidget(content)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(
                POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN
            )
            paint_popup_shadow(painter, surface, CARD_RADIUS, ring=POPUP_MARGIN, peak=34.0 if theme.is_dark() else 18.0)
            _paint_crisp_card(self, painter, surface, CARD_RADIUS)


_DOCK_SHADOW_PAD = 8


class _DockCardHost(QWidget):
    """右侧停靠槽内的圆角卡面（带极轻柔光晕与 1 物理像素锐利外框），高度随可见内容条数动态伸缩。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("overviewDockCard")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(_DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD)
        self._layout.setSpacing(0)

    def set_content(self, content: QWidget) -> None:
        if self._layout.indexOf(content) == -1:
            with hold_typography():
                self._layout.addWidget(content)

    def paintEvent(self, event):
        surface = QRectF(self.rect()).adjusted(
            _DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD, -_DOCK_SHADOW_PAD, -_DOCK_SHADOW_PAD
        )
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            paint_popup_shadow(painter, surface, CARD_RADIUS, ring=_DOCK_SHADOW_PAD, peak=28.0 if theme.is_dark() else 14.0)
            _paint_crisp_card(self, painter, surface, CARD_RADIUS)


class OverviewDockFrame(QWidget):
    """右侧停靠容器：占据独立右列让聊天与输入卡向左让位，内部圆角卡面贴顶按项数自适应高度。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("overviewDockFrame")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._right_reserve = ui_px(DOCK_FRAME_MARGINS[2])
        self._layout = QVBoxLayout(self)
        self._sync_margins()
        self._layout.setSpacing(0)
        self.card = _DockCardHost(self)
        self._layout.addWidget(self.card, 0)
        self._layout.addStretch(1)
        self.hide()

    def _sync_margins(self) -> None:
        left, top, _right, bottom = DOCK_FRAME_MARGINS
        # 扣除内部投影环留白，保证卡面外缘落位与原边距完全一致且投影/描边零裁切
        self._margins = (
            max(0, ui_px(left) - _DOCK_SHADOW_PAD),
            max(0, ui_px(top) - _DOCK_SHADOW_PAD),
            max(0, self._right_reserve - _DOCK_SHADOW_PAD),
            max(0, ui_px(bottom) - _DOCK_SHADOW_PAD),
        )
        self._layout.setContentsMargins(*self._margins)
        self.setFixedWidth(self.dock_total_width())

    def set_right_reserve(self, right_px: int) -> bool:
        """为停靠槽右侧的窗口边缘滚动条与消息纲要条留出安全间距。"""
        target = max(ui_px(DOCK_FRAME_MARGINS[2]), int(right_px))
        if target == self._right_reserve:
            return False
        self._right_reserve = target
        self._sync_margins()
        return True

    def dock_total_width(self) -> int:
        return ui_px(PANEL_WIDTH) + _DOCK_SHADOW_PAD * 2 + self._margins[0] + self._margins[2]

    def max_card_height(self) -> int:
        avail = self.height() or (self.parentWidget().height() if self.parentWidget() is not None else 600)
        return max(ui_px(120), avail - self._margins[1] - self._margins[3] - _DOCK_SHADOW_PAD * 2)

    def set_card_height(self, height: int) -> None:
        h = max(ui_px(76), min(int(height), self.max_card_height())) + _DOCK_SHADOW_PAD * 2
        if self.card.height() != h or self.card.minimumHeight() != h or self.card.maximumHeight() != h:
            old_rect = self.card.geometry()
            self.card.setFixedHeight(h)
            if self._layout is not None:
                self._layout.activate()
            if self.card.layout() is not None:
                self.card.layout().activate()
            new_rect = self.card.geometry()
            self.card.update()
            if old_rect.isValid() and new_rect.height() < old_rect.height():
                self.update(old_rect.united(new_rect))

    def set_content(self, content: QWidget) -> None:
        self.card.set_content(content)

    def refresh_surface(self) -> None:
        self.card.update()
        self.update()


class _OverviewPill(QPushButton):
    """抗锯齿渐变发丝描边 + 内高光微胶囊按钮，保持精细窄小轮廓。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__("", parent)
        self.setObjectName("overviewPill")
        self._hovered = False
        self._pressed = False
        self._compact = False
        self._state = "idle"  # "running" | "done" | "idle"
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        # 显式锁定微胶囊自身字号与字重，与概览行「审查 / 文件 / 终端」保持一致（13px / weight 400），
        # 并防止主窗口/舞台样式表在 Polish 时将其字体覆写为 15px。
        theme.style_widget(
            self,
            f"QPushButton#overviewPill {{ background:transparent; border:none; padding:0;"
            f" font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; }}",
        )

    def set_compact(self, compact: bool) -> None:
        if self._compact != compact:
            self._compact = compact
            self.setProperty("compact", compact)
            self.update()

    def set_state(self, state: str) -> None:
        if self._state != state:
            self._state = state
            self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        w = float(self.width())
        h = float(self.height())
        if w <= 2.0 or h <= 2.0:
            return
        dark = theme.is_dark()
        radius = float(ui_px(7)) if self._compact else (h - 1.0) * 0.5
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        # 1) 克制融于画布的微半透胶囊底色，不生硬抢眼
        if dark:
            if self._pressed:
                fill_col = QColor(44, 44, 48, 210)
            elif self._hovered:
                fill_col = QColor(36, 36, 40, 195)
            else:
                fill_col = QColor(28, 28, 32, 150)
            rim_col = QColor(255, 255, 255, 36 if self._hovered else 19)
        else:
            if self._pressed:
                fill_col = QColor(238, 238, 240, 235)
            elif self._hovered:
                fill_col = QColor(245, 245, 247, 230)
            else:
                fill_col = QColor(255, 255, 255, 195)
            rim_col = QColor(0, 0, 0, 28 if self._hovered else 15)

        p.setPen(QPen(rim_col, 1.0))
        p.setBrush(fill_col)
        p.drawRoundedRect(rect, radius, radius)

        # 2) 极简状态标识 + 视觉居中文本（静息态用 muted 低调呈现，悬停提亮）
        text = self.text()
        ink = theme.token_color("ink" if self._hovered else "muted")
        if not self._hovered and dark:
            ink = QColor(ink)
            ink.setAlpha(220)
        font = QFont(self.font())
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        p.setFont(font)
        p.setPen(ink)

        if self._compact:
            draw_text_centred(p, QRectF(0.0, 0.0, w, h), text, Qt.AlignmentFlag.AlignCenter)
            p.end()
            return

        pad_l = float(ui_px(8))
        icon_d = float(ui_px(8))
        gap = float(ui_px(5))
        pad_r = float(ui_px(9))
        cx = pad_l + icon_d * 0.5
        cy = h * 0.5

        dot_tokens = {
            "running": "running",
            "waiting": "warning",
            "failed": "danger_ink",
            "done": "positive",
            "plan": "accent_strong" if dark else "accent",
            "idle": "muted",
        }
        dot_col = QColor(theme.token_color(dot_tokens.get(self._state, "muted")))
        p.setPen(Qt.PenStyle.NoPen)
        if self._state == "running":
            halo = QColor(dot_col)
            halo.setAlpha(42)
            p.setBrush(halo)
            p.drawEllipse(QPointF(cx, cy), icon_d * 0.54, icon_d * 0.54)
            p.setBrush(dot_col)
            p.drawEllipse(QPointF(cx, cy), icon_d * 0.28, icon_d * 0.28)
        else:
            if not self._hovered:
                dot_col.setAlpha(215 if self._state != "idle" else 160)
            p.setBrush(dot_col)
            p.drawEllipse(QPointF(cx, cy), icon_d * 0.26, icon_d * 0.26)

        text_x = pad_l + icon_d + gap
        text_rect = QRectF(text_x, 0.0, max(1.0, w - text_x - pad_r), h)
        p.setPen(ink)
        draw_text_centred(p, text_rect, text, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        p.end()


class OverviewCapsule(QWidget):
    """聊天区右上角的动态运行态胶囊，替代原先单一后台任务胶囊。"""

    def __init__(self, store: OverviewStore, controller: "OverviewController", parent: QWidget):
        super().__init__(parent)
        self.store = store
        self.controller = controller
        self.compact = False
        self._full_text = ""
        self.setObjectName("overviewCapsule")

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.pill = _OverviewPill(self)
        self.pill.setObjectName("overviewPill")
        self.pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pill.setAccessibleName("任务概览")
        set_ui_height(self.pill, 24)
        self.pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.pill.setFont(self._pill_font())
        self.pill.clicked.connect(self.controller.toggle_floating)
        outer.addWidget(self.pill)
        self.hide()
        self.sync_theme()

    @staticmethod
    def _pill_font() -> QFont:
        font = _ov_font(13, weight=400)
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        return font

    @staticmethod
    def _resolve_state(snap: OverviewSnapshot) -> str:
        if snap.status_kind == "waiting":
            return "waiting"
        if snap.has_active_work:
            return "running"
        if snap.status_kind == "failed":
            return "failed"
        if len(snap.background_tasks) > 0:
            statuses = {str(getattr(t, "status", "")) for t in snap.background_tasks}
            if "failed" in statuses:
                return "failed"
            if statuses & {"completed", "historical"}:
                return "done"
            return "idle"
        if snap.plan.has_steps:
            return "done" if snap.plan.done_count >= snap.plan.total_count else "plan"
        if len(snap.subagents) > 0:
            statuses = {str(getattr(s, "status", "")) for s in snap.subagents}
            if "failed" in statuses:
                return "failed"
            if "completed" in statuses:
                return "done"
            return "idle"
        return "done" if snap.status_kind == "done" else "idle"

    def sync_theme(self) -> None:
        state = self._resolve_state(self.store.snapshot)
        self.pill.set_state(state)
        self.pill.set_compact(self.compact)
        self.pill.update()

    def _compose_text(self, snap: OverviewSnapshot) -> tuple[str, str]:
        if snap.running_subagents > 0 and snap.running_background > 0:
            full = f"{snap.running_subagents} 子智能体 · {snap.running_background} 后台"
            short = f"概览 {snap.running_subagents + snap.running_background}"
            return full, short
        if snap.running_subagents > 0:
            return f"{snap.running_subagents} 个子智能体运行中", f"子智能体 {snap.running_subagents}"
        if snap.running_background > 0:
            return f"{snap.running_background} 个后台任务运行中", f"后台 {snap.running_background}"
        if snap.is_busy:
            return f"运行中 {snap.turn_elapsed_text}", snap.turn_elapsed_text
        if snap.plan.has_steps:
            return f"进度 {snap.plan.done_count}/{snap.plan.total_count}", f"{snap.plan.done_count}/{snap.plan.total_count}"
        if len(snap.background_tasks) > 0:
            return f"{len(snap.background_tasks)} 个后台任务已完成", f"后台 {len(snap.background_tasks)}"
        if len(snap.subagents) > 0:
            return f"{len(snap.subagents)} 个子智能体", f"子智能体 {len(snap.subagents)}"
        return "", ""

    def sync(self) -> None:
        snap = self.store.snapshot
        showing_chat = bool(getattr(self.store.window, "showing_chat", False))
        # 欢迎页（未进入会话）不展示概览胶囊，除非显式存在当前作用域的后台 Shell 任务或活跃轮次
        has_work = (
            snap.has_any_capsule_activity
            if showing_chat
            else bool(snap.is_busy or snap.running_subagents > 0 or len(snap.background_tasks) > 0)
        )
        # 概览面板已展开（无论是浮层还是停靠）时自动隐藏胶囊，彻底避免“双窗叠盖露边”
        should_show = has_work and not self.controller.is_open()
        if not should_show:
            if self.isVisible():
                self.hide()
            return
        full_text, short_text = self._compose_text(snap)
        if not full_text:
            self.hide()
            return
        self._full_text = full_text
        self._short_text = short_text
        if not self.isVisible():
            self.show()
        self.place()
        self.sync_theme()

    def place(self) -> None:
        parent = self.parentWidget()
        if parent is None or not self.isVisible():
            return
        window = self.store.window
        transcript = getattr(window, "transcript", None)
        viewport = transcript.viewport() if transcript is not None else None
        viewport_right = viewport.mapTo(parent, QPoint(viewport.width(), 0)).x() if viewport is not None else 0
        gutter = max(0, parent.width() - viewport_right)
        fw = getattr(window, "file_workspace", None)

        extra_w = ui_px(31)
        fm = QFontMetricsF(self.pill.font())
        expanded_w = math.ceil(fm.horizontalAdvance(self._full_text)) + extra_w
        short_text = getattr(self, "_short_text", "概览")
        short_w = math.ceil(fm.horizontalAdvance(short_text)) + extra_w
        available = max(0, gutter - ui_px(12))
        compact = bool((fw is not None and fw.isVisible()) or short_w > available)

        if compact != self.compact:
            self.compact = compact
            self.pill.set_compact(compact)
            set_ui_height(self.pill, 22 if compact else 24)
            self.pill.setFont(self._pill_font())
            self.sync_theme()

        if self.compact:
            snap = self.store.snapshot
            badge_n = snap.running_subagents + snap.running_background or len(snap.subagents) + len(snap.background_tasks)
            text = str(badge_n) if badge_n > 0 else "概"
            width = ui_px(max(24, 12 + 7 * len(text)))
        elif expanded_w <= available:
            text = self._full_text
            width = expanded_w
        else:
            text = short_text
            width = short_w

        width = min(width, max(ui_px(24), parent.width() - ui_px(20)))
        self.pill.setText(text)
        self.pill.setToolTip(self._full_text)
        self.pill.setFixedWidth(width)
        self.setFixedSize(width, self.pill.height())

        right_edge = parent.width() - ui_px(8)
        if transcript is not None and transcript.isVisible():
            bar = transcript.verticalScrollBar() if hasattr(transcript, "verticalScrollBar") else None
            if bar is not None and bar.isVisible():
                right_edge = min(right_edge, bar.mapTo(parent, QPoint(0, 0)).x() - ui_px(8))
        self.move(max(0, right_edge - width), ui_px(8))
        self.raise_()


class OverviewTopbarButton(QPushButton):
    """顶栏常驻「概览」按钮，空闲态亦可一键打开。"""

    def __init__(self, store: OverviewStore, controller: "OverviewController", parent=None):
        super().__init__("", parent)
        self.store = store
        self.controller = controller
        self.setObjectName("overviewTopbarButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("任务概览")
        self.setAccessibleName("打开任务概览")
        self.setFixedSize(28, 28)
        theme.style_widget(
            self,
            "QPushButton#overviewTopbarButton { background:transparent; border:0; border-radius:14px; padding:0; }"
            "QPushButton#overviewTopbarButton:hover { background:@hover; }"
            "QPushButton#overviewTopbarButton:pressed, QPushButton#overviewTopbarButton[open=\"true\"] { background:@selected; }",
        )
        self.clicked.connect(self.controller.toggle)
        self.sync_theme()

    def sync_theme(self) -> None:
        dpr = round(float(self.devicePixelRatioF() or 1.0), 3)
        opened = self.controller.is_open()
        color = theme.token("ink")
        key = (color, dpr, opened)
        if getattr(self, "_last_theme_key", None) != key:
            self._last_theme_key = key
            self.setIcon(_svg_icon("overview", color, dpr, 18, stroke=1.6))
            self.setIconSize(QSize(18, 18))
            self.setProperty("open", opened)
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ParentChange):
            self.sync_theme()


class OverviewController(QObject):
    """协调浮层卡片、右侧停靠槽、动态胶囊与顶栏按钮的唯一控制器。"""

    def __init__(self, window: Any, store: OverviewStore, chat_panel: QWidget, stage: QWidget):
        super().__init__(window)
        self.window = window
        self.store = store
        self.chat_panel = chat_panel
        self.stage = stage
        # 默认采用右侧圆角分栏布局：点击顶栏概览打开时自动将对话与输入框向左居中让位，不遮挡消息；
        # 点击图钉按钮可随时切换为紧凑浮层卡片。
        self._prefer_pinned = True
        self._docked_active = False
        self._dock_suspended = False
        self._floating_open = False
        self._in_dock_sync = False
        self._last_float_geo: tuple[int, int, int, int] | None = None
        self._filter_installed = False
        self._content_dirty = True

        self.content = OverviewPanelContent(store, self, chat_panel)
        self.dock_frame = OverviewDockFrame(chat_panel)
        self.floating_card = OverviewFloatingCard(chat_panel)
        # 默认偏好钉住停靠时直接挂在 dock_frame 下，避免首次点击概览按钮时再跨容器重挂引发 QSS 全树重抛光。
        if self._prefer_pinned:
            self.dock_frame.set_content(self.content)
        else:
            self.floating_card.set_content(self.content)

        self.capsule = OverviewCapsule(store, self, stage)
        self.topbar_button = OverviewTopbarButton(store, self)
        self.topbar_button.hide()

        self.store._is_panel_open = self.is_open
        self.store.add_listener(self._on_store_changed)
        self._on_store_changed()

    def sync_chat_mode(self, active: bool) -> None:
        """进入会话才展示顶栏概览入口；回到欢迎页时隐藏入口并收起面板。"""
        if not active:
            self._dock_suspended = False
            self.hide_floating()
            self._deactivate_dock()
        self.topbar_button.setVisible(bool(active))
        self._sync_chrome()

    # ── 状态查询 ──────────────────────────────────────────────────

    def is_docked_visible(self) -> bool:
        return self._docked_active and self.dock_frame.isVisible()

    def is_floating_visible(self) -> bool:
        return self._floating_open and self.floating_card.isVisible()

    def is_open(self) -> bool:
        return self.is_docked_visible() or self.is_floating_visible()

    def is_pinned(self) -> bool:
        return self._prefer_pinned

    # ── 开关与双形态切换 ──────────────────────────────────────────

    def toggle(self) -> None:
        if self.is_open():
            self.close_panel()
        elif self._prefer_pinned:
            if self._can_dock():
                self._activate_dock()
            else:
                self._dock_suspended = True
                self._show_floating_card(pinned_visual=True)
        else:
            self.show_floating()

    def toggle_floating(self) -> None:
        if self.is_floating_visible():
            self.hide_floating()
        elif self.is_docked_visible():
            self.close_panel()
        else:
            self.show_floating()

    def toggle_pinned(self) -> None:
        if self._prefer_pinned:
            self._prefer_pinned = False
            self._dock_suspended = False
            self._deactivate_dock()
            self.show_floating()
        else:
            self._prefer_pinned = True
            self._dock_suspended = False
            if self._can_dock():
                self.hide_floating()
                self._activate_dock()
            else:
                # 空间暂不足时保留偏好：先以「已钉住暂挂」浮层保留显示，加宽后自动停靠
                self._dock_suspended = True
                self._show_floating_card(pinned_visual=True)
                setter = getattr(self.window, "_set_status", None)
                if callable(setter):
                    setter("当前窗口较窄，概览暂以浮层展示，加宽后将自动停靠", timeout_ms=2600)
        self._sync_chrome()

    def _show_floating_card(self, *, pinned_visual: bool, refresh_data: bool = True) -> None:
        if self._docked_active or self.dock_frame.isVisible():
            self._deactivate_dock(reflow=False)
        self.floating_card.set_content(self.content)
        self.content.set_pinned_visual(pinned_visual)
        self._floating_open = True
        if refresh_data:
            self.store.refresh()
            self.store.request_diff_refresh()
            self.content.render(self.store.snapshot)
            self._content_dirty = False
        elif self._content_dirty:
            self.content.render(self.store.snapshot)
            self._content_dirty = False
        self.place_floating(force=True)
        self.floating_card.show()
        self.floating_card.raise_()
        self._install_dismiss_filter()
        self._sync_chrome()

    def show_floating(self) -> None:
        self._prefer_pinned = False
        self._dock_suspended = False
        self._deactivate_dock()
        self._show_floating_card(pinned_visual=False)

    def _close_floating_widget(self) -> bool:
        self.content._close_more_menu()
        if not self._floating_open and not self.floating_card.isVisible():
            return False
        self._floating_open = False
        self.floating_card.hide()
        self._remove_dismiss_filter()
        return True

    def hide_floating(self) -> None:
        self._dock_suspended = False
        if self._close_floating_widget():
            self._sync_chrome()

    def close_panel(self) -> None:
        self._dock_suspended = False
        self._deactivate_dock()
        self.hide_floating()
        self._sync_chrome()

    def _can_dock(self) -> bool:
        avail = self.chat_panel.width()
        return avail >= self.dock_frame.dock_total_width() + ui_px(STAGE_MIN_WIDTH)

    def _activate_chat_layout(self) -> None:
        lay = self.chat_panel.layout()
        if lay is not None:
            lay.activate()

    def _reflow_stage_now(self) -> None:
        if self._in_dock_sync:
            return
        self._in_dock_sync = True
        try:
            self._activate_chat_layout()
            layout_stage = getattr(self.window, "_layout_stage", None)
            if callable(layout_stage):
                layout_stage()
        finally:
            self._in_dock_sync = False

    def _desired_right_reserve(self) -> int:
        nav = getattr(self.window, "message_navigator", None)
        if nav is not None and getattr(nav, "has_entries", False):
            return DOCK_NAV_RAIL_RESERVE
        return DOCK_SCROLL_RESERVE

    def sync_right_reserve(self) -> bool:
        changed = self.dock_frame.set_right_reserve(self._desired_right_reserve())
        if changed and self._docked_active and self.dock_frame.isVisible():
            self._reflow_stage_now()
        return changed

    def _activate_dock(self, *, reflow: bool = True) -> None:
        self.dock_frame.set_right_reserve(self._desired_right_reserve())
        self.dock_frame.setFixedWidth(self.dock_frame.dock_total_width())
        self.dock_frame.set_content(self.content)
        self.content.set_pinned_visual(True)
        self._docked_active = True
        self._dock_suspended = False
        self.dock_frame.show()
        self.store.refresh()
        self.store.request_diff_refresh()
        self.content.render(self.store.snapshot)
        self._content_dirty = False
        if reflow:
            self._reflow_stage_now()
        else:
            self._activate_chat_layout()
        self.place_docked()
        self._sync_chrome()

    def _deactivate_dock(self, *, reflow: bool = True) -> None:
        was_visible = self._docked_active or self.dock_frame.isVisible()
        self._docked_active = False
        if self.dock_frame.isVisible():
            self.content._close_more_menu()
            self.dock_frame.hide()
        if was_visible:
            if reflow:
                self._reflow_stage_now()
            else:
                self._activate_chat_layout()

    # ── 布局、窄屏让位与主题同步 ──────────────────────────────────

    def sync_dock_visibility(self, *, reflow_stage: bool = False) -> bool:
        """根据当前 chat_panel 宽度决定停靠栏是否让位或恢复；返回是否发生切换。"""
        if self._in_dock_sync or not self._prefer_pinned:
            return False
        can_dock = self._can_dock()
        if can_dock and self._dock_suspended and not self._docked_active:
            # 只有未打开其他浮层、或当前正处于因窄屏暂挂的浮层时才恢复停靠
            if not self._floating_open or self._prefer_pinned:
                self._close_floating_widget()
                self._activate_dock(reflow=reflow_stage)
                return True
        if not can_dock and self._docked_active:
            self._dock_suspended = True
            self._deactivate_dock(reflow=reflow_stage)
            # 停靠让位时保持悬浮展示，避免一拖窄右侧栏就整块消失
            self._show_floating_card(pinned_visual=True, refresh_data=False)
            return True
        return False

    def relayout(self) -> None:
        # 1. 处理停靠态窄屏自动让位 / 宽屏自动恢复（若已在 _layout_stage 顶部同步过则此处无动作）
        self.sync_dock_visibility(reflow_stage=True)
        # 2. 更新胶囊、停靠卡高度与浮层几何
        self.capsule.place()
        if self._docked_active and self.dock_frame.isVisible():
            self.place_docked()
        if self._floating_open and self.floating_card.isVisible():
            self.place_floating()

    @staticmethod
    def _leaf_height(w: QWidget) -> int:
        h = max(0, w.sizeHint().height(), w.minimumHeight())
        if w.maximumHeight() < 16777215:
            h = min(h, w.maximumHeight())
        return h

    @staticmethod
    def _measure_layout_height(layout) -> int:
        """递归精确累加当前真正可见子项的自然高度，跳过隐藏子项及其冗余间距。"""
        if layout is None:
            return 0
        is_horiz = isinstance(layout, QHBoxLayout)
        total = 0
        visible_n = 0
        for i in range(layout.count()):
            item = layout.itemAt(i)
            if item is None or item.spacerItem() is not None:
                continue
            w = item.widget()
            child_h = 0
            if w is not None:
                if w.isHidden():
                    continue
                if isinstance(w, RevealScrollArea):
                    child_h = OverviewController._leaf_height(w)
                elif w.layout() is not None and not isinstance(w, (_QuickActionRow, _SectionHeader, _SubagentRow, _OverviewBgTaskRow, _ArtifactItemRow, _PlanStepRow, _ToolCallRow)):
                    child_h = OverviewController._measure_layout_height(w.layout())
                else:
                    child_h = OverviewController._leaf_height(w)
                visible_n += 1
            elif item.layout() is not None:
                child_h = OverviewController._measure_layout_height(item.layout())
                if child_h > 0:
                    visible_n += 1
            if child_h > 0:
                total = max(total, child_h) if is_horiz else (total + child_h)
        if visible_n == 0:
            return 0
        m = layout.contentsMargins()
        sp = 0 if is_horiz else max(0, layout.spacing())
        return total + m.top() + m.bottom() + max(0, visible_n - 1) * sp

    def _compute_card_height(self, max_h: int) -> int:
        root = self.content.layout()
        rm = root.contentsMargins()
        hm = self.content._header_layout.contentsMargins()
        header_h = max(
            ui_px(26),
            self.content.title_label.sizeHint().height(),
            self.content.pin_button.height(),
            self.content.more_button.height(),
        ) + hm.top() + hm.bottom()
        visible_body_h = self._measure_layout_height(self.content.body.layout())
        return min(
            max_h,
            max(ui_px(76), rm.top() + header_h + max(0, root.spacing()) + visible_body_h + rm.bottom()),
        )

    def place_docked(self) -> None:
        if not self._docked_active or not self.dock_frame.isVisible():
            return
        self.content.sync_inner_layouts()
        self.dock_frame.set_card_height(self._compute_card_height(self.dock_frame.max_card_height()))
        self.content.sync_layout_now()

    def place_floating(self, *, force: bool = False) -> None:
        parent = self.chat_panel
        if parent is None:
            return
        self.content.sync_inner_layouts()
        card_w = min(ui_px(PANEL_WIDTH), max(ui_px(252), parent.width() - ui_px(24)))
        max_h = max(ui_px(220), parent.height() - ui_px(18))

        # 精确求和当前真正可见内容高度（标题行 + 可见分区 + 精确边距），底部严丝合缝贴齐最后一行
        card_h = self._compute_card_height(max_h)

        total_w = card_w + POPUP_MARGIN * 2
        total_h = card_h + POPUP_MARGIN * 2

        card_top = ui_px(8)
        card_bottom = card_top + card_h
        right_edge = parent.width() - ui_px(10)
        transcript = getattr(self.window, "transcript", None)
        if transcript is not None and transcript.isVisible():
            bar = transcript.verticalScrollBar() if hasattr(transcript, "verticalScrollBar") else None
            if bar is not None and bar.isVisible():
                bar_right = bar.mapTo(parent, QPoint(bar.width(), 0)).x()
                handle_w = getattr(bar, "HANDLE_WIDTH", 5) + getattr(bar, "HANDLE_RIGHT_GAP", 2)
                bar_visual_left = bar_right - handle_w
                if bar_visual_left > card_w:
                    right_edge = min(right_edge, bar_visual_left - ui_px(6))

        # 窄栏/右侧工作区展开时，消息与气泡右缘贴近边沟，浮层卡片直接对齐对话阅读列最右侧边缘，
        # 避免正文从卡片右侧探出；宽窗下仍保留右上角贴边落位。
        compose = getattr(self.window, "compose_group", None)
        if (
            compose is not None
            and compose.isVisible()
            and compose.width() > 0
            and getattr(self.window, "showing_chat", False)
        ):
            compose_right = compose.mapTo(parent, QPoint(compose.width(), 0)).x()
            if card_w < compose_right and 0 < (parent.width() - compose_right) <= ui_px(56):
                right_edge = min(right_edge, compose_right)

        # 仅当消息纲要条在纵向上与浮层卡片重叠时才为其让出可见短横线宽度
        nav = getattr(self.window, "message_navigator", None)
        if nav is not None and nav.isVisible():
            nav_top = nav.mapTo(parent, QPoint(0, 0)).y()
            nav_bottom = nav_top + nav.height()
            if nav_top < card_bottom + ui_px(4) and nav_bottom > card_top:
                nav_right = nav.mapTo(parent, QPoint(nav.width(), 0)).x()
                nav_visual_left = nav_right - ui_px(18)
                if nav_visual_left > card_w:
                    right_edge = min(right_edge, nav_visual_left - ui_px(4))

        x = max(-POPUP_MARGIN + ui_px(6), right_edge - card_w - POPUP_MARGIN)
        y = max(-POPUP_MARGIN + ui_px(6), card_top - POPUP_MARGIN)
        geo = (int(x), int(y), int(total_w), int(total_h))
        if not force and geo == self._last_float_geo:
            self.content.sync_layout_now()
            return
        self._last_float_geo = geo
        old_rect = self.floating_card.geometry()
        new_rect = QRect(*geo)
        self.floating_card.setGeometry(new_rect)
        if self.floating_card.layout() is not None:
            self.floating_card.layout().activate()
        self.content.sync_layout_now()
        self.floating_card.raise_()
        self.floating_card.update()
        if old_rect.isValid() and (new_rect.height() < old_rect.height() or new_rect.width() < old_rect.width()):
            parent.update(old_rect.united(new_rect))

    def refresh_theme(self) -> None:
        self.content.sync_theme()
        self.capsule.sync_theme()
        self.topbar_button.sync_theme()
        self.floating_card.update()
        self.dock_frame.refresh_surface()

    def _on_store_changed(self) -> None:
        snap = self.store.snapshot
        docked = self._docked_active and self.dock_frame.isVisible()
        floating = self._floating_open and self.floating_card.isVisible()
        tick_only = bool(getattr(self.store, "_last_change_tick_only", False))
        session_switch = bool(getattr(self.store, "_last_change_session_switch", False))
        if docked or floating or (not tick_only and not session_switch):
            self.content.render(snap)
            self._content_dirty = False
        else:
            self._content_dirty = True
        self.capsule.sync()
        self.topbar_button.sync_theme()
        if docked:
            self.place_docked()
        if floating:
            self.place_floating()

    def _sync_chrome(self) -> None:
        self.capsule.sync()
        self.topbar_button.sync_theme()

    # ── 点击外部 / Esc 收起浮层 ───────────────────────────────────

    def _install_dismiss_filter(self) -> None:
        if self._filter_installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._filter_installed = True

    def _remove_dismiss_filter(self) -> None:
        if not self._filter_installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._filter_installed = False

    def eventFilter(self, obj, event):
        if not self._floating_open or not self.floating_card.isVisible():
            return False
        etype = event.type()
        if etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.hide_floating()
            return True
        if etype == QEvent.Type.MouseButtonPress:
            # 钉住态只是因空间不足临时悬浮时，点击聊天区/工作台或拖动分隔条不应把概览收掉
            if self._prefer_pinned and self._dock_suspended:
                return False
            # 点击卡片内、触发按钮、弹出菜单/对话框或任何面板拖拽分隔条时绝不收起
            if QApplication.activePopupWidget() is not None or QApplication.activeModalWidget() is not None:
                return False
            fw = getattr(self.window, "file_workspace", None)
            guards = (
                self.floating_card,
                self.capsule,
                self.topbar_button,
                getattr(fw, "divider", None),
                getattr(self.window, "navigation_resize", None),
                getattr(self.window, "window_resize", None),
            )
            gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            for guard in guards:
                if guard is not None and guard.isVisible():
                    local = guard.mapFromGlobal(gpos)
                    if guard.rect().contains(local):
                        return False
            self.hide_floating()
        return False

    def shutdown(self) -> None:
        self.content._close_more_menu()
        self._remove_dismiss_filter()
        self.store.remove_listener(self._on_store_changed)
        self.content._anim_timer.stop()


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
