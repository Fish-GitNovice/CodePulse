"""概览面板（Overview Panel）的可复用行组件、图标与状态微件库。"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codepulse.desktop.shell.desktop_overview_panel import OverviewPanelContent

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFontMetrics,
    QPainter,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, WhitePopup
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_typography import (
    draw_text_centred,
    set_ui_height,
    ui_px,
)
from codepulse.glass.surface import centered_label

# Keep existing import paths for callers of the original module.
from codepulse.desktop.shell.overview_primitives import (  # noqa: F401
    _INK_ALPHA_RE, _LOG, _MiniContextRing, _ov_font, _OVERVIEW_FONT_CSS, _OVERVIEW_FONT_FAMILIES,
    _OVERVIEW_SVGS, _pill_ink_metrics, _PillBadge, _PIN_BODY_PATH, _PLAN_ICON_OPTICAL_DY, _svg_icon,
    _svg_pixmap,
)
from codepulse.desktop.shell.overview_status import (  # noqa: F401
    _blend_color, _build_constellation_mesh, _classify_meta_segment, _ov_status_color,
    _ov_tnum_font, _PulseStatusBadge, _SPHERE_EDGES, _SPHERE_PTS, _StatusMetaLabel,
    _StatusSummaryCard, _TimePillLabel,
)
from codepulse.desktop.shell.overview_filters import (  # noqa: F401
    _FILTER_CHIP_HEIGHT, _FILTER_CHIP_PAD_X, _FILTER_CHIP_PAD_Y, _ScrollFadeOverlay,
    _snap_rect_device_px, _ToolBreakdownBar, _ToolFadeScrollArea, _ToolFilterChip, _ToolFilterStrip,
)
from codepulse.desktop.shell.overview_progress import (  # noqa: F401
    _StepIndicator, _StepProgressBar, _TimelineRailDot, _TOOL_CATEGORY_ICONS,
)
from codepulse.desktop.shell.overview_tasks import (  # noqa: F401
    _OverviewBgTaskRow, _QuickActionRow, _SubagentRow,
)
from codepulse.desktop.shell.overview_items import (  # noqa: F401
    _ArtifactItemRow, _PlanStepRow, _TOOL_STATUS_META, _TOOL_STATUS_TOOLTIP, _ToolCallRow,
)


# ── 核心面板内容（浮层与停靠共用同一套内容控件） ────────────────────────


class _SectionHeader(QWidget):
    """手风琴分组标题行：背景始终纯净透明无灰块；主分组（如任务进度）保持主文字色与常显箭头。"""

    def __init__(
        self,
        title: str,
        *,
        collapsible: bool = False,
        accent_badge: bool = False,
        prominent: bool = False,
        on_toggle=None,
        parent=None,
    ):
        super().__init__(parent)
        self._collapsible = collapsible
        self._accent_badge = accent_badge
        self._prominent = prominent
        self._on_toggle = on_toggle
        self._expanded = False
        self._hovered = False
        self.setObjectName("overviewSectionHeader")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        if collapsible:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        theme.style_widget(self, "QWidget#overviewSectionHeader { background:transparent; }")
        set_ui_height(self, 28)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(6 if prominent else 7)

        self.title_label = centered_label(title, "overviewSectionTitle")
        self.title_label.setFont(_ov_font(13, weight=400))
        self.title_label.setProperty("prominent", bool(prominent))
        theme.style_widget(
            self.title_label,
            f"QLabel#overviewSectionTitle {{ color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent; }}"
            'QLabel#overviewSectionTitle[prominent="true"] { color:@ink; }'
            'QLabel#overviewSectionTitle[expanded="true"] { color:@ink; }',
        )
        layout.addWidget(self.title_label, 0)

        self.badge = _PillBadge(
            "0",
            variant="accent" if accent_badge else "neutral",
            height=18,
            weight=500,
            parent=self,
        )
        layout.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.chevron = QLabel(self)
        self.chevron.setFixedSize(ui_px(12), ui_px(12))
        self.chevron.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.chevron.hide()
        layout.addWidget(self.chevron, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.title_label, self.badge, self.chevron)
        self.sync_theme()

    def set_badge(self, text: str, *, visible: bool = True, accent: bool | None = None) -> None:
        if accent is not None:
            want = "accent" if accent else "neutral"
            if self.badge._variant != want:
                self.badge._variant = want
                self.badge.update()
        self.badge.setText(text)
        self.badge.setVisible(visible)

    def _refresh_active_visual(self) -> None:
        active = self._expanded or self._hovered
        if self.title_label.property("expanded") != active:
            self.title_label.setProperty("expanded", active)
            self.title_label.style().unpolish(self.title_label)
            self.title_label.style().polish(self.title_label)
        self.badge.set_active(active)

    def set_expanded(self, expanded: bool) -> None:
        flag = bool(expanded)
        if self._expanded != flag:
            self._expanded = flag
            self._refresh_active_visual()
            self.sync_theme()

    def enterEvent(self, event):
        super().enterEvent(event)
        if not self._hovered:
            self._hovered = True
            self._refresh_active_visual()
            self.sync_theme()

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self._refresh_active_visual()
            self.sync_theme()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        if self._hovered:
            self._hovered = False
            self._refresh_active_visual()
            self.sync_theme()

    def hideEvent(self, event):
        if self._hovered:
            self._hovered = False
            self._refresh_active_visual()
            self.sync_theme()
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self._refresh_active_visual()
                self.sync_theme()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self._refresh_active_visual()
                self.sync_theme()
        return super().event(event)

    def sync_theme(self) -> None:
        active = self._expanded or self._hovered
        self.badge.set_active(active)
        self.badge.update()
        if not self._collapsible:
            self.chevron.hide()
            return
        self.chevron.show()
        dpr = self.devicePixelRatioF()
        name = "chevron_down" if self._expanded else "chevron_right"
        color = theme.token("ink" if active else ("ink_soft" if self._prominent else "muted"))
        stroke = 1.65 if self._prominent else 1.5
        self.chevron.setPixmap(_svg_pixmap(name, color, dpr, 12, stroke=stroke))

    def mousePressEvent(self, event):
        if self._collapsible and event.button() == Qt.MouseButton.LeftButton and callable(self._on_toggle):
            self._on_toggle()
            event.accept()
            return
        super().mousePressEvent(event)


class _HairlineDivider(QWidget):
    """严格 1 物理像素通栏发丝分隔线：在 1.0 / 1.25 / 1.5 / 2.0 任意缩放下稳定占满 1 个物理像素、绝不消失发虚。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("overviewDivider")
        self.setFixedHeight(1)

    def paintEvent(self, event):
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        hair = 1.0 / dpr
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            col = QColor(255, 255, 255, 28) if theme.is_dark() else QColor(0, 0, 0, 26)
            p.fillRect(QRectF(1.0, 0.0, max(1.0, self.width() - 2.0), hair), col)


def _divider(parent=None) -> QWidget:
    return _HairlineDivider(parent)


class _CustomizeOptionRow(QWidget):
    """「自定义显示项」单行：左侧文字（开启亮色 / 关闭灰字）+ 右侧清晰对勾。"""

    def __init__(self, text: str, checked: bool, on_toggle, parent=None):
        super().__init__(parent)
        self._checked = bool(checked)
        self._on_toggle = on_toggle
        self.setObjectName("overviewCustomizeRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, 26)
        theme.style_widget(
            self,
            "QWidget#overviewCustomizeRow { background:transparent; border-radius:6px; }"
            "QWidget#overviewCustomizeRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(8)

        self.label = centered_label(text, "overviewCustomizeText")
        self.label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.label,
            f"QLabel#overviewCustomizeText {{ color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent; }}"
            'QLabel#overviewCustomizeText[checked="true"] { color:@ink; }',
        )
        layout.addWidget(self.label, 1)

        self.check_icon = QLabel(self)
        self.check_icon.setFixedSize(ui_px(14), ui_px(14))
        self.check_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.check_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.label, self.check_icon)
        self.set_checked(self._checked)

    def set_checked(self, checked: bool) -> None:
        self._checked = bool(checked)
        self.label.setProperty("checked", self._checked)
        self.label.style().unpolish(self.label)
        self.label.style().polish(self.label)
        self.sync_theme()

    def sync_theme(self) -> None:
        if self._checked:
            dpr = self.devicePixelRatioF()
            self.check_icon.setPixmap(_svg_pixmap("check", theme.token("ink_soft"), dpr, 13, stroke=1.8))
            self.check_icon.setVisible(True)
        else:
            self.check_icon.clear()
            self.check_icon.setVisible(True)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._checked = not self._checked
            self.set_checked(self._checked)
            self._on_toggle(self._checked)
            event.accept()
            return
        super().mousePressEvent(event)


class _CustomizeSectionsPopup(WhitePopup):
    """「⋯」打开的自定义显示项卡片：紧凑宽度、右对齐按钮且强制夹紧在主窗边界内，绝不溢出窗外。"""

    corner_radius = 12

    def __init__(self, owner: "OverviewPanelContent"):
        super().__init__(owner)
        self.owner = owner
        self.trigger = owner.more_button
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        with hold_typography(self):
            outer = QVBoxLayout(self)
            outer.setContentsMargins(POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN)
            outer.setSpacing(0)

            card = QFrame(self)
            theme.style_widget(card, "background:transparent; border:none;")
            layout = QVBoxLayout(card)
            layout.setContentsMargins(4, 4, 4, 4)
            layout.setSpacing(1)

            heading = centered_label("自定义显示项", "overviewCustomizeHeading")
            heading.setFont(_ov_font(11, weight=500))
            theme.style_widget(
                heading,
                f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:11px; font-weight:500;"
                " padding:2px 8px 4px 8px; background:transparent;",
            )
            layout.addWidget(heading)

            for key, title in (
                ("review", "审查"),
                ("files", "文件"),
                ("terminal", "终端"),
                ("subagents", "子智能体"),
                ("bg", "后台任务"),
                ("artifacts", "产物"),
                ("plan", "任务进度"),
            ):
                row = _CustomizeOptionRow(
                    title,
                    owner.is_section_enabled(key),
                    lambda checked, k=key: owner.set_section_enabled(k, checked),
                    card,
                )
                layout.addWidget(row)

            outer.addWidget(card)
            card_w = ui_px(140)
            self.setFixedWidth(card_w + POPUP_MARGIN * 2)
            self.adjustSize()

    def show_anchored(self, anchor_btn: QWidget, host_window: QWidget) -> None:
        anchor = QRect(anchor_btn.mapToGlobal(QPoint(0, 0)), anchor_btn.size())
        aligned = anchor.adjusted(-POPUP_MARGIN, 0, POPUP_MARGIN, 0)
        screen = self.screen()
        screen_bounds = screen.availableGeometry() if screen is not None else QRect(0, 0, 1280, 860)
        # 优先约束在主窗口矩形内（含投影环余量），确保绝不溢出窗口右缘到桌面壁纸上
        if host_window is not None and host_window.isVisible():
            win_rect = QRect(host_window.mapToGlobal(QPoint(0, 0)), host_window.size())
            bounds = win_rect.adjusted(-POPUP_MARGIN + ui_px(6), 0, POPUP_MARGIN - ui_px(6), POPUP_MARGIN).intersected(screen_bounds)
            if bounds.width() < self.width() or bounds.height() < self.height():
                bounds = screen_bounds
        else:
            bounds = screen_bounds
        pos = anchored_position(self.size(), aligned, "below", gap=6 - POPUP_MARGIN, bounds=bounds, align="end")
        self.move(pos)
        self.show()
        self.raise_()


def _activate_layouts_bottom_up(root: QWidget) -> None:
    """自底向上同步激活可见嵌套布局，避免折叠/展开首帧读取到旧 sizeHint 或旧几何。"""
    layouts: list[QLayout] = []

    def _collect(widget: QWidget) -> None:
        if widget.isHidden():
            return
        if widget is not root and isinstance(widget, RevealScrollArea):
            return
        for child in widget.children():
            if child.isWidgetType() and not child.isHidden():
                _collect(child)
        lay = widget.layout()
        if lay is not None:
            layouts.append(lay)

    _collect(root)
    for lay in layouts:
        lay.activate()


def _sync_scroll_child(area: RevealScrollArea, content_widget: QWidget) -> None:
    """将 widgetResizable 滚动容器内页立即对齐视口宽度与最新自然高度，消除延迟 LayoutRequest 裁切。"""
    _activate_layouts_bottom_up(content_widget)
    vp = area.viewport()
    if vp is not None and vp.width() > 0:
        target_w = vp.width()
        target_h = max(vp.height(), max(0, content_widget.sizeHint().height()))
        if content_widget.width() != target_w or content_widget.height() != target_h:
            content_widget.resize(target_w, target_h)
        _activate_layouts_bottom_up(content_widget)


class _CenteredTextButton(QPushButton):
    """纯文字轻量切换钮：用 draw_text_centred 居中绘制，与同排箭头及右侧耗时中心齐平。"""

    def sizeHint(self):
        fm = QFontMetrics(self.font())
        return QSize(max(ui_px(40), fm.horizontalAdvance(self.text()) + 2), ui_px(24))

    def paintEvent(self, event):
        text = self.text()
        if not text:
            return
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            p.setFont(self.font())
            p.setPen(self.palette().color(self.foregroundRole()))
            draw_text_centred(
                p,
                QRectF(self.rect()),
                text,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
            )
