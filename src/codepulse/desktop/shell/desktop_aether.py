"""Native implementation of the supplied aether_agent.html presentation.

Only presentation is taken from the prototype; actions use CodePulse's real
session, project and configuration controllers.
"""
import math

from codepulse.desktop import ASSETS

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor, QFontMetricsF, QGuiApplication, QIcon, QImage, QKeySequence, QPainter, QPainterPath,
    QPalette, QPen, QPixmap, QShortcut, QTextCursor, QTextLayout,
)
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QFrame, QHBoxLayout, QLabel, QLayout, QLineEdit, QPlainTextEdit,
    QPushButton, QScrollArea, QSizePolicy, QTabBar, QToolButton, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, WhitePopup, popup_open
from codepulse.desktop.theme.desktop_ui import (
    ChevronAnimator, HoverSuppressionMixin, KeyboardFocusMixin,
    SectionHeading, draw_chevron, ui_font, elide, navigation_font,
)
from codepulse.desktop.theme.desktop_typography import (
    draw_sidebar_text, draw_text_centred, control_font, glyph_centred_baseline,
    ui_px, set_ui_height, set_ui_size, text_brush,
)
from codepulse.desktop.theme.desktop_scrollbars import PillScrollBar, RevealScrollBar, install_reveal_scrollbars
from codepulse.glass.chrome import PromptEdit
from codepulse.glass.surface import window_corner_radius, window_surface_path, paint_panel_surface
from codepulse.desktop.shell.desktop_window_shape import paint_bevel_card


SETTINGS_GEAR = (ASSETS / "settings-general.svg").read_text(encoding="utf-8").split("\n")[1]
SETTINGS_TOOLS = (ASSETS / "settings-tools.svg").read_text(encoding="utf-8").split("\n")[1]

# 侧栏底部设置栏的上下留白（保持上下对称，紧凑收边不显得厚重）。
FOOTER_PAD = 5
FOOTER_TOP_PAD = 2
FOOTER_BOTTOM_PAD = 2

# Reference model mark: preserve the open center at small navigation sizes.
SETTINGS_MODELS = (ASSETS / "settings-models.svg").read_text(encoding="utf-8").split("\n")[1]
SETTINGS_APPEARANCE = (ASSETS / "settings-appearance.svg").read_text(encoding="utf-8").split("\n")[1]
SETTINGS_WORKSPACE = (ASSETS / "settings-workspace.svg").read_text(encoding="utf-8").split("\n")[1]
SETTINGS_MEMORY = (ASSETS / "settings-memory.svg").read_text(encoding="utf-8").split("\n")[1]
SETTINGS_PERMISSIONS = (ASSETS / "settings-permissions.svg").read_text(encoding="utf-8").split("\n")[1]
SETTINGS_MCP = (ASSETS / "settings-mcp.svg").read_text(encoding="utf-8").split("\n")[1]
SETTINGS_SHORTCUTS = (ASSETS / "settings-shortcuts.svg").read_text(encoding="utf-8").split("\n")[1]
SETTINGS_DIAGNOSTICS = (ASSETS / "settings-diagnostics.svg").read_text(encoding="utf-8").split("\n")[1]

_ICONS_REGISTERED = False


def _ensure_icons_registered():
    global _ICONS_REGISTERED
    if _ICONS_REGISTERED:
        return
    from codepulse.desktop.workspace.desktop_workspace import ICONS
    # 注册只需一次：过去每次调用都重建这份七条目的 dict，侧栏每帧几十枚
    # 图标 × 视频壁纸的 30fps 重绘，纯碎的每帧浪费。
    ICONS.update({
        "more": '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
        "new_task": (
            '<path d="M12 3.5H5.8A2.3 2.3 0 0 0 3.5 5.8v12.4a2.3 2.3 0 0 0 2.3 2.3h12.4'
            'a2.3 2.3 0 0 0 2.3-2.3V12"/>'
            '<path d="M18.3 3.1a2 2 0 1 1 2.8 2.8L11.7 15.3l-3.6.9.9-3.6Z"/>'
        ),
        "chat": '<path d="M21 11.5a8.4 8.4 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.4 8.4 0 0 1-3.8-.9L3 21l1.9-5.7a8.4 8.4 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.4 8.4 0 0 1 3.8-.9h.5a8.5 8.5 0 0 1 8 8z"/>',
        "settings_general": SETTINGS_GEAR,
        "settings_appearance": SETTINGS_APPEARANCE,
        "settings_workspace": SETTINGS_WORKSPACE,
        "settings_memory": SETTINGS_MEMORY,
        "settings_permissions": SETTINGS_PERMISSIONS,
        "settings_models": SETTINGS_MODELS,
        "settings_tools": SETTINGS_TOOLS,
        "settings_mcp": SETTINGS_MCP,
        "settings_shortcuts": SETTINGS_SHORTCUTS,
        "settings_diagnostics": SETTINGS_DIAGNOSTICS,
        "settings": SETTINGS_GEAR,
    })
    _ICONS_REGISTERED = True


def glyph(name, color, dpr=1, size=18):
    from codepulse.desktop.workspace.desktop_workspace import icon
    _ensure_icons_registered()
    return icon(name, color, dpr, size=size)


def glyph_pixmap(name, color, dpr=1, size=18):
    from codepulse.desktop.workspace.desktop_workspace import icon_pixmap
    _ensure_icons_registered()
    return icon_pixmap(name, color, dpr, size=size)


# 与侧栏其他导航项（「定时任务」「插件」、空间行、会话行）共用同一行高与胶囊圆角，
# 避免底部「设置」底框显得比上方列表更厚重。
FOOTER_BUTTON_HEIGHT = theme.SIDEBAR_ROW_HEIGHT


class AccountFooter(QWidget):
    """固定在侧栏底部的设置栏，与列表共用平铺底色。

    表面与列表共用 `sidebar` 底色，不画硬分隔线（列表底端靠滚动视口自带的
    渐隐带平滑融入底部栏）；栏的锚定见 `NavigationSidebar._place_account_footer`。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("accountFooter")

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if getattr(self.window(), "_wallpaper_effects_active", False):
                paint_panel_surface(self, painter, "sidebar", divider=False)
                return
            painter.setRenderHint(
                QPainter.RenderHint.Antialiasing,
                bool(window_corner_radius(self)),
            )
            # 表面沿窗口外形铺：左下角是窗口圆角，矩形填充会把它盖成直角。
            painter.fillPath(window_surface_path(self), theme.token_color("sidebar"))


class SettingsButton(KeyboardFocusMixin, QPushButton):
    """侧栏底部的原生整行设置入口（齿轮图标 + 「设置」）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hovered = False
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, FOOTER_BUTTON_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setObjectName("settingsButton")
        self.setToolTip("设置 · Ctrl+,")
        self.setAccessibleName("设置")

    def enterEvent(self, event):
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) and not self._hovered:
            self._hovered = True
            self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._hovered = False
            self.update()
        return super().event(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            checked = self.isChecked()
            hovered = self._hovered or self.underMouse() or self.paints_keyboard_focus()
            area = QRectF(self.rect()).adjusted(
                0, theme.SIDEBAR_ROW_GAP, 0, -theme.SIDEBAR_ROW_GAP,
            )
            if checked or hovered:
                painter.setPen(Qt.PenStyle.NoPen)
                token = "session_selected" if checked else "sidebar_hover"
                painter.setBrush(theme.token_color(token))
                painter.drawRoundedRect(
                    theme.inside_stroke_rect(painter, area, 0.0), 7, 7,
                )
            icon_size = 16
            left_pad = 11
            ink = "ink" if (checked or hovered or self.isDown()) else "session_title"
            icon_y = round(area.center().y() - icon_size / 2)
            glyph("settings", theme.token(ink), self.devicePixelRatioF(), icon_size).paint(
                painter, left_pad, icon_y, icon_size, icon_size,
            )
            label_font = navigation_font(13, 500)
            painter.setFont(label_font)
            painter.setPen(theme.token_color("session_title" if not checked else "ink"))
            right_pad = 11
            text_left = left_pad + icon_size + 6
            avail = max(1, self.width() - text_left - right_pad)
            draw_sidebar_text(
                painter,
                QRectF(text_left, area.top(), avail, area.height()),
                elide("设置", label_font, avail),
            )


class NavigationSidebar(QFrame):
    # 悬浮账号栏（`AccountFooter`）：不进侧栏布局，由 resizeEvent 钉在底缘。
    account_footer = None
    content_column = None
    footer_layout = None
    account_chip = None
    settings_button = None
    _collapsed = False
    # 首次悬停时惰性查找并缓存（见 `_set_scrollbar_hover`）。
    _navigation_scroll = None

    def is_collapsed(self) -> bool:
        return bool(self._collapsed)

    def set_collapsed(self, collapsed: bool) -> None:
        collapsed = bool(collapsed)
        if collapsed == self._collapsed and (
            self.content_column is None or self.content_column.isHidden() == collapsed
        ):
            return
        self._collapsed = collapsed
        if self.content_column is not None:
            self.content_column.setVisible(not collapsed)
        if self.account_chip is not None and hasattr(self.account_chip, "set_compact"):
            self.account_chip.set_compact(collapsed)
        if self.settings_button is not None and hasattr(self.settings_button, "set_compact"):
            self.settings_button.set_compact(collapsed)
        chip_layout = self.footer_layout
        if chip_layout is not None:
            from codepulse.desktop.shell.desktop_activity_rail import CARD_LEFT, CARD_RIGHT

            if collapsed:
                chip_layout.setDirection(QBoxLayout.Direction.BottomToTop)
                chip_layout.setContentsMargins(CARD_LEFT, FOOTER_PAD, CARD_RIGHT, FOOTER_BOTTOM_PAD)
                chip_layout.setSpacing(6)
                if self.account_chip is not None:
                    chip_layout.setStretchFactor(self.account_chip, 0)
                    chip_layout.setAlignment(self.account_chip, Qt.AlignmentFlag.AlignHCenter)
                if self.settings_button is not None:
                    chip_layout.setStretchFactor(self.settings_button, 0)
                    chip_layout.setAlignment(self.settings_button, Qt.AlignmentFlag.AlignHCenter)
            else:
                chip_layout.setDirection(QBoxLayout.Direction.LeftToRight)
                chip_layout.setContentsMargins(CARD_LEFT, FOOTER_TOP_PAD, 8, FOOTER_BOTTOM_PAD)
                chip_layout.setSpacing(4)
                if self.account_chip is not None:
                    chip_layout.setStretchFactor(self.account_chip, 1)
                    chip_layout.setAlignment(self.account_chip, Qt.AlignmentFlag(0))
                if self.settings_button is not None:
                    chip_layout.setStretchFactor(self.settings_button, 0)
                    chip_layout.setAlignment(self.settings_button, Qt.AlignmentFlag.AlignVCenter)
            chip_layout.invalidate()
            chip_layout.activate()
        self._place_account_footer()
        self.updateGeometry()
        self.update()

    def _set_scrollbar_hover(self, hovered):
        # 缓存滚动区引用：进/出侧栏各查一次，不必每次都递归 findChild。
        scroll = self._navigation_scroll
        if scroll is None:
            scroll = self.findChild(QScrollArea, 'navigationScroll')
            self._navigation_scroll = scroll
            if scroll is None:
                return
        bar = scroll.verticalScrollBar()
        if bar.property('sidebarHovered') == hovered:
            return
        bar.setProperty('sidebarHovered', hovered)
        bar.style().unpolish(bar)
        bar.style().polish(bar)
        bar.sync_reveal()
        bar.update()

    def _place_account_footer(self):
        footer = self.account_footer
        if footer is None:
            return
        footer_layout = footer.layout()
        if footer_layout is not None:
            footer_layout.invalidate()
            footer_layout.activate()
        footer.adjustSize()
        hint_h = footer_layout.sizeHint().height() if footer_layout is not None else 0
        height = max(1, footer.sizeHint().height(), hint_h)
        footer.setGeometry(0, max(0, self.height() - height), self.width(), height)
        # 滚动区（视口与滚动条）止于账号栏上缘：列表和滚动把手都不再伸到
        # 底部栏的背后——参考界面里把手到栏顶就停了。
        layout = self.layout()
        if layout is not None and layout.contentsMargins().bottom() != height:
            layout.setContentsMargins(0, 0, 0, height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_account_footer()

    def enterEvent(self, event):
        self._set_scrollbar_hover(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_scrollbar_hover(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_scrollbar_hover(False)
        super().hideEvent(event)

    def paintEvent(self, event):
        # 侧栏顶到窗口左下角，底色不能交给样式表的矩形背景——那样窗口的
        # 左下圆角会被它盖成直角（用户报过「四个角不一致」）。这里沿窗口
        # 外形填充，和顶栏、阅读区走同一个形状。
        # 右缘刻意不画分割线：层次靠侧栏底色比画布深一档来分（参考稿
        # WorkBuddy 就是这么收边的），一条 1px 灰线在白底上会把侧栏
        # 框成一个硬邦邦的方块（用户 2026-11-01 报「线条太明显」）。
        with QPainter(self) as painter:
            if getattr(self.window(), "_wallpaper_effects_active", False):
                paint_panel_surface(self, painter, "sidebar", divider=False)
                return
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            painter.fillPath(window_surface_path(self), theme.token_color("sidebar"))


class StarterButton(QPushButton):
    def __init__(self, symbol, title, detail):
        super().__init__()
        self.symbol, self.title, self.detail = symbol, title, detail
        self.setFixedHeight(70)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title + " · " + detail)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            hovered = self.underMouse() or self.hasFocus()
            if not theme.paint_animation_surface(self, p, self.rect(), 10, hover=hovered):
                theme.paint_surface(p, self.rect(), 10, border="border",
                                    fill=theme.token_color("hover" if hovered else "sheet"))
            glyph(self.symbol, theme.token("accent"), self.devicePixelRatioF()).paint(p, 12, 14, 18, 18)
            p.setPen(theme.token_color("ink_soft"))
            p.setFont(ui_font(15, 500))
            draw_text_centred(p, QRectF(38, 8, self.width()-46, 28), self.title)
            p.setPen(theme.token_color("muted"))
            p.setFont(ui_font(13))
            draw_text_centred(p, QRectF(12, 38, self.width()-24, 24),
                              elide(self.detail, ui_font(13), self.width()-24))


class NavigationButton(QPushButton):
    """Icon, label and trailing metadata without whitespace-based alignment."""

    def __init__(self, title, symbol, *, elevated=False, compact=False):
        super().__init__(title)
        self.symbol, self.elevated = symbol, elevated
        self.compact = compact
        if compact:
            set_ui_height(self, theme.SIDEBAR_ROW_HEIGHT)
        else:
            self.setFixedHeight(42)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def fill_token(self, active: bool) -> str:
        """这一档该铺哪个面色。

        悬停/聚焦与会话行同一层中性灰；抬起的那一档（侧栏顶部的「新建任务」）
        使用 `new_task_bg`：深色下比侧栏略抬一档（#212124），浅色下为纯白 #ffffff。
        """
        if active:
            return "session_selected"
        if not self.elevated:
            return "sidebar"
        return "new_task_bg"

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            fill = self.fill_token(self.isChecked() or self.underMouse() or self.hasFocus())
            # 悬停/选中底一律圆角；compact 档与会话行共用同一块内缩胶囊尺寸（`sidebar_row_area`），
            # 抬起的「新建任务」采用与下方搜索框一致的 8px 圆角。
            area = theme.sidebar_row_area(self.rect()) if self.compact else QRectF(self.rect())
            radius = (8 if self.elevated else 7) if self.compact else 10
            color = theme.token_color(fill)
            if getattr(self.window(), "_wallpaper_effects_active", False):
                color.setAlpha(65 if self.elevated or fill == "session_selected" else 0)
            # 只有抬起的那一档有边线：按设备像素网格对齐外轮廓，画 1px 周身细描边 +
            # 顶部高光月牙（沿上方左右圆角平滑衰减到侧边）+ 贴边微投影，呈现柔和的
            # 顶光立体按键质感，深浅色及壁纸半透态均通过半透明叠色自然适配。
            if self.elevated:
                hover = self.underMouse() or self.hasFocus()
                pressed = self.isDown()
                if theme.is_dark():
                    border = QColor(255, 255, 255, 22 if hover else 16)
                    top_hl = QColor(255, 255, 255, 14 if pressed else (24 if hover else 18))
                    sh_bottom = QColor(0, 0, 0, 26 if pressed else (44 if hover else 38))
                    sh_ambient = QColor(0, 0, 0, 14 if pressed else (18 if hover else 16))
                else:
                    border = QColor(0, 0, 0, 34 if hover else 24)
                    top_hl = QColor(255, 255, 255, 90 if pressed else (110 if hover else 135))
                    sh_bottom = QColor(0, 0, 0, 10 if pressed else (18 if hover else 15))
                    sh_ambient = QColor(0, 0, 0, 4 if pressed else (7 if hover else 5))
                paint_bevel_card(
                    p,
                    area if self.compact else self.rect(),
                    radius,
                    fill=color,
                    border=border,
                    top_highlight=top_hl,
                    shadow_bottom=sh_bottom,
                    shadow_ambient=sh_ambient,
                    clip_bounds=self.rect() if self.compact else None,
                )
            else:
                theme.paint_surface(p, area, radius, fill=color, border=None)
            active = self.isChecked() or self.underMouse() or self.hasFocus()
            ink = "ink" if active else "session_title"
            icon_size = 16 if self.compact else 20
            glyph(self.symbol, theme.token(ink), self.devicePixelRatioF(), size=icon_size).paint(
                p, 9 if self.compact else 12, round(area.center().y() - icon_size / 2), icon_size, icon_size)
            p.setPen(theme.token_color(ink))
            p.setFont(navigation_font(13, 500) if self.compact else ui_font(15, 500))
            draw_sidebar_text(
                p,
                QRectF(31 if self.compact else 38, area.top(), self.width() - 90, area.height()),
                self.text(),
            )
            trailing = self.property("trailing") or ""
            if trailing:
                p.setPen(theme.token_color("muted"))
                p.setFont(ui_font(12))
                draw_sidebar_text(
                    p,
                    QRectF(area).adjusted(0, 0, -11 if self.compact else -12, 0),
                    str(trailing),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                )


def _paint_sidebar_plus(painter: QPainter, rect: QRectF, color: str) -> None:
    """在圆形按钮正中绘制对称加号，避免奇数像素 SVG 位图取整偏移。"""
    center = rect.center()
    arm = min(rect.width(), rect.height()) * 0.225
    pen = QPen(theme.token_color(color), 1.45)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawLine(QPointF(center.x() - arm, center.y()), QPointF(center.x() + arm, center.y()))
    painter.drawLine(QPointF(center.x(), center.y() - arm), QPointF(center.x(), center.y() + arm))
    painter.restore()


def _paint_sidebar_more(painter: QPainter, rect: QRectF, color: str) -> None:
    """在圆形按钮正中绘制三点图标，与会话行行尾「⋯」完全一致。"""
    center = rect.center()
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(theme.token_color(color))
    for offset in (-4.5, 0.0, 4.5):
        painter.drawEllipse(center + QPointF(offset, 0.0), 1.25, 1.25)
    painter.restore()


class ProjectRow(KeyboardFocusMixin, QPushButton):
    """侧栏空间行：文件夹（合着/打开）+ 名称 +（悬停时）行尾「+」。

    空间导航只有这一处：一行一个空间，点开一个空间，它下面的会话直接列在下面
    （参考界面就是这个结构）。原「空间工作区」总览页（一屏大卡片）已删除——
    侧栏树已覆盖同样的导航需求，两处入口是重复的。

    展开状态**只由文件夹本身**表达：收起是合着的文件夹，展开是掀开盖子的文件夹。
    名称后面不画折叠箭头——箭头 + 文件夹两个符号挤在一行是视觉噪音，用户要求
    整枚去掉（上面「空间 (N)」标题那枚不受影响）。

    行尾原来是会话数，现在改成悬停才出现的两个入口：普通「+」新建会话
    （``newSessionRequested``）、「⋯」打开空间菜单（``menuRequested``）。整行点击
    仍是开合，只有这两小块各吃各的。会话数只剩无障碍名里那一份——眼睛看的是
    入口，数量对日常操作没意义。
    """

    newSessionRequested = Signal()
    # 「⋯」把右键菜单搬到行内（参考图行尾就是这两枚）。参数是本行坐标系里的点。
    menuRequested = Signal(QPointF)

    HEIGHT = theme.SIDEBAR_ROW_HEIGHT
    # 图标、名称、行尾动作的横向锚点，写成一处方便对齐会话列表的缩进。
    # 参考图的胶囊比内容宽出一圈：图标退进 12px，左缘和上面那行「空间 (N)」
    # 标题的文字左缘齐平；名称接在图标后面，与上方「新建任务」图标/文字两列对齐。
    FOLDER_LEFT = 9
    TEXT_LEFT = 31
    ICON_SIZE = 16
    # 行尾动作的圆形命中区与悬停底：与标题行 `sideTool`（22×22）及会话行「⋯」
    # 保持同径且「⋯」圆心对齐；标题让出的宽度由 `_action_reserve()` 按实际动作数算。
    ACTION_SIZE = 22
    ACTION_RIGHT = 7
    ACTION_GAP = 3
    NEW_GLYPH = 17
    MORE_GLYPH = 15

    def __init__(self, title, count, *, expanded=False, symbol="folder", new_session=True):
        super().__init__(title)
        self.count = count
        self.symbol = symbol
        self._action_hover = ""
        self._action_armed = ""
        set_ui_height(self, self.HEIGHT)
        # The painter elides long names; a native button's text minimum must
        # not widen this row beyond the shared scrolling viewport.
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setObjectName("projectTreeRow")
        # 行尾动作是**能力**不是装饰：默认工作区本来就没有「+」（它自己就是新会话
        # 的兜底去处，再放一枚等于重复「新任务」），没有菜单的空间也没有「⋯」。
        # 两个属性都为空的行，悬停只铺一层胶囊底，不出现任何图标。
        self.setProperty("newAction", bool(new_session))
        self.setAccessibleName(
            f"{title}，{count} 条会话" if not new_session
            else f"{title}，{count} 条会话，行尾可新建会话或打开空间菜单")
        self.setProperty("expanded", expanded)
        # 只有真的挂了菜单的空间行才画「⋯」——默认工作区没有右键菜单。
        self.setProperty("menuAction", False)
        # 悬停态自己画，必须开 WA_Hover：否则 QPushButton 的 enter/leave 不会
        # 触发重绘，鼠标划过去整行毫无反应。
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        # 两枚动作各自判悬停（变色），得靠 mouseMove 而不是整行的 enter。
        self.setMouseTracking(True)

    def _icon_name(self):
        """默认工作区使用工作区图标，目录行跟着开合换文件夹。"""
        if self.symbol != "folder":
            return self.symbol
        return "folder_open" if self.property("expanded") else "folder_closed"

    def _action_size(self) -> float:
        return min(float(ui_px(self.ACTION_SIZE)), max(16.0, float(self.height()) - 4.0))

    def _action_rects(self):
        """行尾动作的命中区，按能力拼：先「⋯」占最右，再往前排「+」。

        没有任何能力的行返回空字典——默认工作区就是这样，它既不能新建（本身
        就是新会话的去处）也没有空间菜单，悬停时行尾必须是空的。
        """
        size = self._action_size()
        top = (self.height() - size) / 2.0
        rects = {}
        right = float(self.width() - self.ACTION_RIGHT)
        if self.property("menuAction"):
            rects["more"] = QRectF(right - size, top, size, size)
            right -= size + self.ACTION_GAP
        if self.property("newAction"):
            rects["new"] = QRectF(right - size, top, size, size)
        return rects

    def _action_reserve(self):
        """标题右侧要给动作让出的宽度；没有动作时只留右内边距。"""
        count = len(self._action_rects())
        if not count:
            return self.ACTION_RIGHT + 4
        size = self._action_size()
        return self.ACTION_RIGHT + count * size + (count - 1) * self.ACTION_GAP + 4

    def _shows_actions(self):
        """行尾动作只在鼠标悬停（或按住）时露出来。

        键盘焦点那一路已经去掉：用户要的是"鼠标放上去才显示"，Tab 停在行上
        不该把「+」「⋯」顶出来。键盘用户走的是同一份右键菜单（菜单键 /
        Shift+F10），行尾这两枚本来就是鼠标入口。

        行尾没有任何能力时（默认工作区）永远返回 False：悬停只铺胶囊底。
        """
        return bool(self._action_rects()) and (self.underMouse() or self._action_armed != "")

    def _hit_action(self, point):
        """命中判定：不看悬停。合成点击（和辅助输入）落在这一小块时也要生效。"""
        for name, rect in self._action_rects().items():
            if rect.contains(point):
                return name
        return ""

    def _hover_action(self, point):
        """只有露出来的动作才跟着鼠标变色。"""
        return self._hit_action(point) if self._shows_actions() else ""

    def enterEvent(self, event):
        self._action_hover = self._hit_action(event.position()) if self._action_rects() else ""
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event):
        self._action_hover = self._action_armed = ""
        super().leaveEvent(event)
        self.update()

    def hideEvent(self, event):
        self._action_hover = self._action_armed = ""
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._action_hover or self._action_armed:
                self._action_hover = self._action_armed = ""
                self.update()
        elif kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            hover = self._hover_action(event.position())
            if hover != self._action_hover:
                self._action_hover = hover
                self.update()
        return super().event(event)

    def mouseMoveEvent(self, event):
        hover = self._hover_action(event.position())
        if hover != self._action_hover:
            self._action_hover = hover
            self.update()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event):
        # 动作的命中判定不看悬停：合成点击（和辅助输入）落在这一小块时
        # 也应该生效，而不是把空间开合一次。
        # Clicking an already keyboard-focused row does not emit focusInEvent.
        self._keyboard_focus = False
        self.update()
        if event.button() == Qt.MouseButton.LeftButton:
            armed = self._hit_action(event.position())
            if armed:
                self._action_armed = armed
                self._action_hover = armed
                self.update()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self._action_armed:
            armed, self._action_armed = self._action_armed, ""
            inside = armed == self._hit_action(event.position())
            self._action_hover = self._hover_action(event.position())
            self.update()
            event.accept()
            if inside:
                if armed == "new":
                    self.newSessionRequested.emit()
                else:
                    self.menuRequested.emit(self._action_rects()["more"].center())
            return
        super().mouseReleaseEvent(event)

    def _paint_action(self, painter, name, kind, size, color, *, hovered=False, pressed=False):
        rect = self._action_rects()[name]
        if hovered or pressed:
            theme.paint_sidebar_action_hover(painter, rect, pressed=pressed)
        if kind == "plus":
            _paint_sidebar_plus(painter, rect, color)
            return
        if kind == "more":
            _paint_sidebar_more(painter, rect, color)
            return
        ratio = painter.device().devicePixelRatioF() or self.devicePixelRatioF() or 1.0
        pixmap = glyph_pixmap(kind, theme.token(color), ratio, size)
        width = pixmap.width() / ratio
        height = pixmap.height() / ratio
        origin = QPointF(
            round((rect.left() + (rect.width() - width) / 2.0) * ratio) / ratio,
            round((rect.top() + (rect.height() - height) / 2.0) * ratio) / ratio,
        )
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        painter.drawPixmap(origin, pixmap)
        painter.restore()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            # 胶囊和紧凑档会话行同面：行内上下各内缩 1px（`theme.sidebar_row_area`），
            # 相邻行之间留出一道缝；左右各留 1px 让圆角不相接。
            area = theme.sidebar_row_area(self.rect())
            # 空间行不跟随"当前会话"涂底色：高亮只属于被点的那一行会话，
            # 这里只剩悬停/聚焦一层反馈。这一层用会话行同款中性灰——原来的
            # `hover`(#f0f2f5) 带蓝偏，压在 #f7f7f7 的侧栏上就是"淡蓝"的一块。
            if self.underMouse() or self.paints_keyboard_focus():
                theme.paint_sidebar_row_background(p, area)
            middle = area.center().y()
            # 图标跟名称同色（参考图里文件夹是近黑的，不是淡灰）——淡灰压
            # 在浅灰胶囊上几乎看不见，整行只剩一个孤零零的名字。
            folder = glyph(self._icon_name(), theme.token("session_title"),
                           self.devicePixelRatioF(), self.ICON_SIZE)
            folder.paint(p, self.FOLDER_LEFT, round(middle - self.ICON_SIZE / 2),
                         self.ICON_SIZE, self.ICON_SIZE)
            # Project names and ordinary chats share the crisp native Regular sidebar face.
            name_font = navigation_font(13, 400)
            p.setFont(name_font)
            p.setPen(theme.token_color("session_title"))
            width = max(1, self.width() - self.TEXT_LEFT - self._action_reserve())
            draw_sidebar_text(p, QRectF(self.TEXT_LEFT, area.top(), width, area.height()),
                              elide(self.text(), name_font, width))
            if self._shows_actions():
                if self.property("newAction"):
                    new_hover = self._action_hover == "new"
                    new_pressed = self._action_armed == "new" and new_hover
                    self._paint_action(p, "new", "plus", self.NEW_GLYPH,
                                       "ink" if (new_hover or new_pressed) else "ink_soft",
                                       hovered=new_hover, pressed=new_pressed)
                if self.property("menuAction"):
                    more_hover = self._action_hover == "more"
                    more_pressed = self._action_armed == "more" and more_hover
                    self._paint_action(p, "more", "more", self.MORE_GLYPH,
                                       "ink" if (more_hover or more_pressed) else "muted",
                                       hovered=more_hover, pressed=more_pressed)


class SidebarMoreButton(KeyboardFocusMixin, QPushButton):
    """Secondary disclosure action with the same face and rendering as sidebar rows."""

    def __init__(self, title, *, left=12):
        super().__init__(title)
        self._text_left = left
        set_ui_height(self, 30)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setFont(navigation_font(12))
            active = self.underMouse() or self.paints_keyboard_focus()
            painter.setPen(theme.token_color("session_title" if active else "session_meta"))
            area = QRectF(self.rect()).adjusted(self._text_left, 0, -12, 0)
            draw_sidebar_text(painter, area, elide(self.text(), painter.font(), area.width()))


class WorkspacePicker(KeyboardFocusMixin, HoverSuppressionMixin, QPushButton):
    """输入框上方的空间选择器（只在新会话、还没开始对话时出现）。

    参考界面的形态是一枚很轻的胶囊：文件夹图标 + 空间名 + 小箭头。
    静止时只有内容、没有底色；悬停、聚焦或菜单展开时才铺一层浅灰胶囊底。
    它不参与 ``compose_layout``，由 ``SilverDesktopApp._layout_stage``
    绝对定位在问候语上方、输入卡之前——这样隐藏它时输入卡不会上下跳。

    悬停时左侧文件夹图标换成叉号，点叉号回到默认工作区；点胶囊其余位置才展开菜单。
    菜单展开期间右侧箭头旋转 180°，与项目里其它选择器保持同一套动效。

    横向节奏是「图标 → 名称 → 箭头」一串固定间距，胶囊**按内容收身**：
    名称只有一个字时箭头也紧跟着那个字，不会被钉在右边缘、把中间留成一片空白。
    名称长到 ``MAX_WIDTH`` 才封顶，此时名称省略、箭头仍在右侧同一处。
    """

    HEIGHT = 30
    MAX_WIDTH = 280
    # 图标、名称、箭头的横向锚点。名称左缘 32 = 图标 9 + 16 + 7 的呼吸位。
    ICON_LEFT = 9
    ICON_SIZE = 16
    TEXT_LEFT = 32
    # 名称末尾到箭头**墨迹**的留白，以及箭头右侧的呼吸位。
    TEXT_TO_CHEVRON = 10
    CHEVRON_HALF = 3.2
    RIGHT_PAD = 11
    # 空标题（理论上不会出现）时的兜底宽度，别让胶囊缩成一枚圆点。
    MIN_WIDTH = 64
    cleared = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._title = ""
        self._clearable = False
        self._close_armed = False
        self._hovered = False
        self.popup = None
        self.chevron = ChevronAnimator(self)
        self.chevron.changed.connect(self.update)
        set_ui_height(self, self.HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setObjectName("workspacePicker")
        self.setAccessibleName("选择空间")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        # 再点一次胶囊 = 收起菜单（`open_menu` 里那句"已存在就 close"只在按下
        # 先到触发器时生效，重放路径上会被重新打开）。
        self.popup_toggle = PopupToggle.attach(
            self, lambda: popup_open(self.popup), self.close_popup)

    def set_title(self, title):
        title = " ".join(str(title or "").split()) or "默认工作区"
        if title == self._title:
            return
        self._title = title
        self.setText(title)
        self.setAccessibleName(f"选择空间：{title}")
        self.updateGeometry()
        self.update()

    def set_clearable(self, clearable):
        """默认工作区没有可清除的对象，此时悬停不显示叉号。"""
        clearable = bool(clearable)
        if clearable == self._clearable:
            return
        self._clearable = clearable
        self._close_armed = False
        self.update()

    def _show_close(self):
        return (self._clearable and not self._hover_suppressed
                and (self._hovered or self.underMouse()) and self.popup is None)

    def _close_rect(self):
        # 叉号占用最左侧的文件夹图标位；命中区略比图标宽，方便点中。
        return QRectF(4, 0, 25, self.height())

    def _display_text_metrics(self, width=None) -> tuple[str, float]:
        """返回裁剪后的展示文本与实际绘制字宽，避免中文省略留白导致箭头悬空。"""
        font = ui_font(14, 500)
        room = self._text_room(width)
        shown = elide(self._title, font, room)
        return shown, QFontMetricsF(font).horizontalAdvance(shown)

    def _chevron_centre_x(self, width=None):
        """箭头紧跟裁剪后的标题墨迹，同时不超过右内边距安全界限。"""
        right_limit = (self.width() if width is None else width) - self.RIGHT_PAD - self.CHEVRON_HALF
        _, shown_width = self._display_text_metrics(width)
        target = self.TEXT_LEFT + shown_width + self.TEXT_TO_CHEVRON + self.CHEVRON_HALF
        return min(right_limit, target)

    @classmethod
    def _chevron_reserve(cls):
        """名称右侧的固定开销：到箭头的留白 + 箭头墨迹 + 右侧呼吸位。"""
        return cls.TEXT_TO_CHEVRON + 2 * cls.CHEVRON_HALF + cls.RIGHT_PAD

    def _text_room(self, width=None):
        """名称可用的宽度：胶囊减去左侧图标位与右侧箭头位。"""
        width = self.width() if width is None else width
        return max(1.0, width - self.TEXT_LEFT - self._chevron_reserve())

    def sizeHint(self):
        # 宽度跟着名称走：图标 + 名称 + 箭头 + 两侧呼吸位，长名称才封顶。
        font = ui_font(14, 500)
        text = QFontMetricsF(font).horizontalAdvance(self._title or "默认工作区")
        width = math.ceil(self.TEXT_LEFT + text + self._chevron_reserve())
        return QSize(min(self.MAX_WIDTH, max(self.MIN_WIDTH, width)), self.HEIGHT)

    def enterEvent(self, event):
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event):
        self._hovered = False
        self._close_armed = False
        super().leaveEvent(event)
        self.update()

    def mouseMoveEvent(self, event):
        self._hovered = True
        super().mouseMoveEvent(event)
        self.update()

    def mousePressEvent(self, event):
        # The cross is only painted while hovered, but the hit test itself does
        # not depend on hover: synthetic clicks (and assistive input) should
        # still clear instead of opening the menu.
        if (event.button() == Qt.MouseButton.LeftButton and self._clearable
                and self.popup is None and self._close_rect().contains(event.position())):
            self._close_armed = True
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self._close_armed:
            self._close_armed = False
            inside = self._close_rect().contains(event.position())
            event.accept()
            if inside:
                self.close_popup()
                self.cleared.emit()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            hover = not self._hover_suppressed and (self._hovered or self.underMouse())
            active = hover or self.paints_keyboard_focus() or self.popup is not None
            dark = theme.is_dark()
            popup_open = self.popup is not None
            if dark:
                if active:
                    fill = theme.token_color("sheet" if popup_open else "hover")
                    edge = theme.token_color("border_strong" if popup_open else "border")
                    theme.paint_surface(painter, area, area.height() / 2, fill=fill, border=edge)
                icon_token = "ink_soft" if active else "muted"
                text_token = "ink" if active else "ink_soft"
                chevron_token = "ink_soft" if active else "muted"
            else:
                painter.setPen(Qt.PenStyle.NoPen)
                if active:
                    painter.setBrush(theme.token_color("hover"))
                    painter.drawRoundedRect(area, area.height()/2, area.height()/2)
                icon_token = "muted"
                text_token = "ink_soft"
                chevron_token = "faint"
            if self._show_close():
                # 叉号接管文件夹图标的位置（最左侧），而不是挂在胶囊右端。
                pen = QPen(theme.token_color(icon_token), 1.25)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                cx, cy, arm = 16.5, self.height() / 2, 3.4
                painter.drawLine(QPointF(cx-arm, cy-arm), QPointF(cx+arm, cy+arm))
                painter.drawLine(QPointF(cx+arm, cy-arm), QPointF(cx-arm, cy+arm))
            else:
                glyph('folder_closed', theme.token(icon_token), self.devicePixelRatioF(),
                      size=self.ICON_SIZE).paint(
                    painter, self.ICON_LEFT, (self.height() - self.ICON_SIZE) // 2,
                    self.ICON_SIZE, self.ICON_SIZE)
            font = ui_font(14, 500)
            painter.setFont(font)
            painter.setPen(theme.token_color(text_token))
            room = self._text_room()
            shown, _ = self._display_text_metrics()
            draw_text_centred(painter, QRectF(self.TEXT_LEFT, 0, room, self.height()), shown)
            draw_chevron(painter, QPointF(self._chevron_centre_x(), self.height()/2),
                         size=self.CHEVRON_HALF,
                         color=theme.token_color(chevron_token), direction="down",
                         angle=self.chevron.angle)

    def _set_popup_open(self, is_open):
        self.chevron.set_open(is_open)

    def open_menu(self, entries, current, on_choose, on_add):
        """在气泡里列出所有空间；再点一次胶囊则收起。"""
        if self.popup is not None:
            self.popup.close()
            return
        self.popup = WorkspacePopup(self, entries, current, on_choose, on_add)
        anchor = self.mapToGlobal(QPoint(0, 0))
        screen = self.screen() or QApplication.primaryScreen()
        bounds = screen.availableGeometry()
        width, height = self.popup.width(), self.popup.height()
        # 卡面左缘对齐胶囊左缘、卡面缝隙 6px：坐标按窗口矩形算，先补偿弹窗
        # 自带的 POPUP_MARGIN 透明投影环，卡面才不会随环宽漂移。
        x = max(bounds.left()+8, min(anchor.x()-POPUP_MARGIN, bounds.right()-width-8))
        y = anchor.y() - height - 6 + POPUP_MARGIN
        if y < bounds.top() + 8:
            y = anchor.y() + self.height() + 6 - POPUP_MARGIN
        self.popup.move(x, y)
        self.popup.show()
        self.popup.raise_()
        self.popup.search.setFocus(Qt.FocusReason.PopupFocusReason)
        self._hovered = False
        self._close_armed = False
        self._set_popup_open(True)
        self.update()

    def close_popup(self):
        if self.popup is not None:
            self.popup.close()



class WorkspaceRow(QPushButton):
    """空间菜单的一行：文件夹图标 + 名称 +（当前空间）勾选。"""

    HEIGHT = 26

    def __init__(self, popup, title, *, checked=False, add=False):
        super().__init__(title, popup)
        self.popup = popup
        self.checked = checked
        self.add = add
        set_ui_height(self, self.HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self._hovered = False

    def _set_hovered(self, hovered: bool):
        want = bool(hovered) and self.isEnabled()
        if self._hovered != want:
            self._hovered = want
            self.update()

    def enterEvent(self, event):
        self._set_hovered(True)
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._set_hovered(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._set_hovered(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hovered(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._set_hovered(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self._set_hovered(False)
        return super().event(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            if self._hovered or self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(area, 7, 7)
            left = 9
            if self.add:
                painter.setPen(theme.token_color("muted"))
                painter.setFont(ui_font(15, 500))
                draw_text_centred(painter, QRectF(left, 0, 16, self.height()), "+",
                                  Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
                left += 21
            else:
                glyph("folder_menu", theme.token("ink_soft"), self.devicePixelRatioF(), 15).paint(
                    painter, left, (self.height() - 15) // 2, 15, 15)
                left += 21
            font = ui_font(13, 400)
            painter.setFont(font)
            painter.setPen(theme.token_color("ink"))
            draw_text_centred(painter, QRectF(left, 0, self.width()-left-26, self.height()),
                              elide(self.text(), font, max(1, self.width()-left-26)))
            if self.checked:
                pen = QPen(theme.token_color("ink_soft"), 1.5)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                x, y = self.width()-16, self.height()/2
                painter.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
                painter.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down,
                           Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_Escape}:
            self.popup.keyPressEvent(event)
        else:
            super().keyPressEvent(event)


class WorkspacePopup(WhitePopup):
    """带即时搜索的项目菜单，当前项目只用右侧勾选表示。"""

    corner_radius = 12
    MAX_VISIBLE_ROWS = 8

    def __init__(self, picker, entries, current, on_choose, on_add):
        super().__init__(picker, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.picker = picker
        self.on_choose = on_choose
        self.on_add = on_add
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+4, POPUP_MARGIN+4, POPUP_MARGIN+4, POPUP_MARGIN+4)
        layout.setSpacing(0)
        self.search = QLineEdit(self)
        self.search.setObjectName("workspaceSearch")
        self.search.setPlaceholderText("搜索项目")
        self.search.setAccessibleName("搜索项目")
        set_ui_height(self.search, 26)
        self.search.addAction(glyph("search", theme.token("muted"), self.devicePixelRatioF(), 14),
                              QLineEdit.ActionPosition.LeadingPosition)
        theme.style_widget(self.search, """
                QLineEdit { background:transparent; color:@ink; border:none;
                border-radius:0; padding:0 6px; font-size:13px; font-weight:400; }
        """)
        self.search.installEventFilter(self)
        self.search.returnPressed.connect(self.choose_first_match)
        layout.addWidget(self.search)
        self._add_rule(layout)
        layout.addSpacing(2)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBar(PillScrollBar(self.scroll))
        self.list_widget = QWidget()
        self.list_layout = QVBoxLayout(self.list_widget)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(0)
        self.scroll.setWidget(self.list_widget)
        layout.addWidget(self.scroll)
        self.rows = []
        self.project_rows = []
        for key, title in entries:
            row = WorkspaceRow(self, title, checked=(key == current))
            row.clicked.connect(lambda _checked=False, target=key: self.choose(target))
            self.list_layout.addWidget(row)
            self.rows.append(row)
            self.project_rows.append(row)
        self.empty = QLabel("未找到项目", self.list_widget)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_ui_height(self.empty, 34)
        theme.style_widget(self.empty, "color:@muted; font-size:12px; background:transparent;")
        self.list_layout.addWidget(self.empty)
        layout.addSpacing(2)
        self._add_rule(layout)
        layout.addSpacing(2)
        add = WorkspaceRow(self, "添加空间…", add=True)
        add.clicked.connect(self.add_space)
        layout.addWidget(add)
        self.rows.append(add)
        self.setFixedWidth(ui_px(216))
        self.search.textChanged.connect(self.filter_projects)
        self.filter_projects("")

    def _add_rule(self, layout):
        inset = QHBoxLayout()
        inset.setContentsMargins(7, 2, 7, 2)
        rule = QFrame(self)
        rule.setFixedHeight(1)
        theme.style_widget(rule, "background:@border; border:none;")
        inset.addWidget(rule)
        layout.addLayout(inset)

    def filter_projects(self, text):
        query = text.strip().casefold()
        visible = 0
        for row in self.project_rows:
            matches = query in row.text().casefold()
            row.setVisible(matches)
            visible += matches
        self.empty.setVisible(visible == 0)
        self.scroll.setFixedHeight(min(visible, self.MAX_VISIBLE_ROWS) * ui_px(WorkspaceRow.HEIGHT) if visible else ui_px(34))
        self.list_layout.invalidate()
        self.layout().invalidate()
        self.adjustSize()

    def choose_first_match(self):
        row = next((row for row in self.project_rows if not row.isHidden()), None)
        if row is not None:
            row.click()

    def showEvent(self, event):
        super().showEvent(event)
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)

    def eventFilter(self, watched, event):
        if watched is self.search and event.type() == QEvent.Type.KeyPress:
            if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Escape}:
                self.keyPressEvent(event)
                return True
        return super().eventFilter(watched, event)

    def choose(self, key):
        self.close()
        self.on_choose(key)

    def add_space(self):
        self.close()
        self.on_add()

    def closeEvent(self, event):
        if self.picker.popup is self:
            self.picker.popup = None
            self.picker._set_popup_open(False)
            self.picker.update()
        super().closeEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            self.picker.setFocus()
            return
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            project_rows = [row for row in self.project_rows if not row.isHidden()]
            rows = project_rows or [row for row in self.rows if not row.isHidden()]
            if not rows:
                return
            current = next((index for index, row in enumerate(rows) if row.hasFocus()),
                           -1 if event.key() == Qt.Key.Key_Down else 0)
            target = (0 if event.key() == Qt.Key.Key_Home else len(rows)-1
                      if event.key() == Qt.Key.Key_End
                      else (current + (1 if event.key() == Qt.Key.Key_Down else -1)) % len(rows))
            rows[target].setFocus()
            if rows[target] in self.project_rows:
                self.scroll.ensureWidgetVisible(rows[target])
            event.accept()
            return
        super().keyPressEvent(event)


class _SearchGlyph(QWidget):
    """Non-interactive magnifying glass overlay painted left of SessionSearchInput's viewport."""

    ICON_SIZE = 17

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedSize(self.ICON_SIZE, self.ICON_SIZE)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            glyph("search", theme.token("muted"), self.devicePixelRatioF(), size=self.ICON_SIZE).paint(
                painter, 0, 0, self.ICON_SIZE, self.ICON_SIZE,
            )


class SessionSearchInput(PromptEdit):
    """Compact rounded single-line session filter reusing PromptEdit's CaretLayer."""

    activateFirst = Signal()
    queryChanged = Signal(str)

    # Align text left edge with the "新建任务" label above
    # (margin 1 + border 1 + 27 + DOCUMENT_MARGIN 1 = 30; "搜" ink starts at 31,
    # leaving a 1px gap past the caret drawn at 29).
    DOCUMENT_MARGIN = 1.0
    LEFT_VIEWPORT_MARGIN = 27
    RIGHT_VIEWPORT_MARGIN = 7
    RIGHT_CLEAR_MARGIN = 25
    PLACEHOLDER_GAP = 0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("sessionSearch")
        self.setPlaceholderText("搜索会话")
        self.setAccessibleName("搜索会话")
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(self.DOCUMENT_MARGIN)
        self.setAcceptDrops(False)
        self.viewport().setAcceptDrops(False)
        self.setTabChangesFocus(True)
        # Keep PromptEdit's single-line fixed height controlled by set_ui_height instead of BASE_HEIGHT.
        self.setFont(navigation_font(13, 400))
        set_ui_height(self, theme.SIDEBAR_ROW_HEIGHT)
        self._search_icon = _SearchGlyph(self)
        self._clear_button = QToolButton(self)
        self._clear_button.setObjectName("sessionSearchClear")
        self._clear_button.setToolTip("清除")
        self._clear_button.setAccessibleName("清除搜索")
        self._clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._clear_button.setFixedSize(20, 20)
        self._clear_button.clicked.connect(self._clear_and_focus)
        self._clear_button.hide()
        self.textChanged.connect(self._on_text_changed)
        self.apply_style()

    def _set_app_filter(self, active: bool):
        return

    def _caret_glyph(self) -> str:
        # Keep the single-line search caret on a steady CJK midline for both
        # Chinese and lowercase ASCII queries inside the compact pill.
        return self.CARET_PROBE_GLYPH

    def _caret_height(self) -> float:
        available = max(1, self.contentsRect().height())
        ink_h = self.fontMetrics().tightBoundingRect(self.CARET_PROBE_GLYPH).height()
        if ink_h <= 0:
            ink_h = self.fontMetrics().capHeight() or self.fontMetrics().height()
        # Keep ~1px breathing room above/below CJK glyph ink without spanning the full pill.
        return float(min(max(1, available - 6), max(1, ink_h + 2)))

    def _glyph_ink_offset(self) -> float:
        available = max(1, self.contentsRect().height())
        probe_box = max(16.0, float(available))
        baseline = glyph_centred_baseline(
            self.font(), "搜", self.devicePixelRatioF(), probe_box, float(available),
        )
        # Signed distance from the text baseline to the rendered glyph ink center.
        return available / 2.0 - baseline

    def _caret_ink_center(self) -> float:
        return self._caret_line_ascent() + self._glyph_ink_offset()

    def _caret_rect(self):
        if not self._caret_should_show():
            return None
        box = self.cursorRect()
        if box.height() <= 0:
            return None
        height = self._caret_height()
        center = box.top() + self._caret_ink_center()
        if self.document().isEmpty() and self.placeholderText():
            if self._ink_key != self._ink_measure_key():
                self._schedule_ink_measure()
            elif self._ink_center is not None:
                center = self._ink_center
        return QRectF(float(box.x()), center - height / 2.0, self.CARET_WIDTH, height)

    def _caret_device_rect(self, rect: QRectF):
        # paintEvent suppresses Qt's native 1px caret, so draw strictly at the
        # measured ink center and height without stretching up to cursorRect().top().
        ratio = self.devicePixelRatioF() or 1.0
        left = max(0, round(rect.left() * ratio) - 1)
        width = max(1, round(rect.width() * ratio))
        center = (rect.top() + rect.height() / 2.0) * ratio
        height = max(1, round(rect.height() * ratio))
        if (height % 2 == 1) != (abs(center - round(center)) > 0.25):
            height += 1
        top = round(center - height / 2.0)
        return left, top, width, height, ratio

    def target_height(self):
        return self.height()

    def _update_height(self):
        self._sync_content_inset()

    def _clear_and_focus(self) -> None:
        self.clear()
        self.setFocus()

    def _right_viewport_margin(self) -> int:
        return self.RIGHT_CLEAR_MARGIN if self.toPlainText() else self.RIGHT_VIEWPORT_MARGIN

    def placeholderText(self) -> str:
        return self._idle_placeholder

    def _sync_placeholder(self) -> None:
        # Suppress Qt's built-in unshifted placeholder so paintEvent can leave a clean
        # gap after the caret while keeping placeholderText() unchanged.
        super(PromptEdit, self).setPlaceholderText("")
        self.viewport().update()

    def _sync_content_inset(self) -> None:
        available = self.contentsRect().height()
        if available <= 0:
            return
        # Center the actual CJK glyph ink (not Qt's oversized Inter/fallback line box)
        # inside the pill interior so top and bottom visual gaps stay balanced.
        probe_box = max(16.0, float(available))
        target_baseline = glyph_centred_baseline(
            self.font(), "搜", self.devicePixelRatioF(), probe_box, float(available),
        )
        ascent = self._placeholder_ascent()
        inset = max(0, round(target_baseline - self.DOCUMENT_MARGIN - ascent))
        left = self.LEFT_VIEWPORT_MARGIN
        right = self._right_viewport_margin()
        changed = inset != self._content_inset
        self._content_inset = inset
        self.setViewportMargins(left, inset, right, 0)
        self._sync_caret_layer()
        if self.hasFocus():
            self.ensureCursorVisible()
            if changed and (method := QGuiApplication.inputMethod()) is not None:
                method.update(Qt.InputMethodQuery.ImCursorRectangle)

    def paintEvent(self, event):
        # Paint directly without super().paintEvent() so Qt never draws its full-line-height
        # native 1px caret underneath our shorter, ink-centered CaretLayer bar.
        if self.document().isEmpty() and not self._is_composing:
            if not self._idle_placeholder:
                return
            box = self.cursorRect()
            x = self.document().documentMargin() + self.PLACEHOLDER_GAP
            baseline = float(box.top()) + self._placeholder_ascent()
            with QPainter(self.viewport()) as painter:
                painter.setFont(self.font())
                painter.setPen(self.palette().color(QPalette.ColorRole.PlaceholderText))
                painter.drawText(QPointF(x, baseline), self._idle_placeholder)
            return
        ctx = self.getPaintContext()
        offset = self.contentOffset()
        vp_height = self.viewport().height()
        clip = QRectF(ctx.clip) if ctx.clip.isValid() else QRectF(event.rect())
        with QPainter(self.viewport()) as painter:
            painter.setFont(self.font())
            painter.setPen(ctx.palette.color(QPalette.ColorRole.Text))
            if clip.isValid():
                painter.setClipRect(clip)
            block = self.firstVisibleBlock()
            while block.isValid():
                geom = self.blockBoundingGeometry(block).translated(offset)
                if geom.top() > vp_height:
                    break
                if block.isVisible() and geom.bottom() >= 0:
                    layout = block.layout()
                    if layout is not None:
                        block_pos = block.position()
                        block_len = block.length()
                        selections = []
                        for sel in ctx.selections:
                            sel_start = sel.cursor.selectionStart() - block_pos
                            sel_end = sel.cursor.selectionEnd() - block_pos
                            if sel_start < block_len and sel_end > 0 and sel_start != sel_end:
                                fmt_range = QTextLayout.FormatRange()
                                fmt_range.start = max(0, sel_start)
                                fmt_range.length = min(block_len, sel_end) - fmt_range.start
                                fmt_range.format = sel.format
                                selections.append(fmt_range)
                        layout.draw(painter, geom.topLeft(), selections, clip)
                block = block.next()

    def _layout_overlays(self) -> None:
        icon_top = round((self.height() - self._search_icon.height()) / 2)
        self._search_icon.move(9, icon_top)
        self._search_icon.raise_()
        clear_top = round((self.height() - self._clear_button.height()) / 2)
        self._clear_button.move(max(0, self.width() - self._clear_button.width() - 5), clear_top)
        self._clear_button.raise_()

    def text(self) -> str:
        return self.toPlainText()

    def setText(self, value: str) -> None:
        clean = " ".join(str(value or "").splitlines())
        if clean != self.toPlainText():
            self.setPlainText(clean)
            cursor = self.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self.setTextCursor(cursor)

    def insertFromMimeData(self, source):
        if source.hasText():
            clean = " ".join(source.text().splitlines())
            if clean:
                self.insertPlainText(clean)
            return
        super().insertFromMimeData(source)

    def _on_text_changed(self) -> None:
        text = self.toPlainText()
        self._clear_button.setVisible(bool(text))
        self.setViewportMargins(self.LEFT_VIEWPORT_MARGIN, self._content_inset, self._right_viewport_margin(), 0)
        self._sync_caret_layer()
        self._layout_overlays()
        self.queryChanged.emit(text)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if self.toPlainText():
                self.clear()
            else:
                self.clearFocus()
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            self.activateFirst.emit()
            self._restart_caret()
            return
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            QPlainTextEdit.keyPressEvent(self, event)
            self._restart_caret()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_overlays()

    def apply_style(self) -> None:
        dpr = self.devicePixelRatioF()
        self._clear_button.setIcon(glyph("close", theme.token("muted"), dpr, size=13))
        self._clear_button.setIconSize(QSize(13, 13))
        theme.style_widget(
            self._clear_button,
            "QToolButton#sessionSearchClear { background: transparent; border: 0; border-radius: 6px; padding: 0; }"
            "QToolButton#sessionSearchClear:hover { background: @sidebar_action_hover; }",
        )
        wallpaper_fx = bool(getattr(self.window(), "_wallpaper_effects_active", False))
        if wallpaper_fx:
            bg = "rgba(255,255,255,26)" if theme.is_dark() else "rgba(255,255,255,150)"
            bg_hover = "rgba(255,255,255,36)" if theme.is_dark() else "rgba(255,255,255,180)"
            border = "rgba(255,255,255,28)" if theme.is_dark() else "rgba(0,0,0,22)"
            border_focus = "rgba(255,255,255,68)" if theme.is_dark() else "rgba(0,0,0,58)"
        elif theme.is_dark():
            bg = theme.token("sidebar_hover")
            bg_hover = theme.token("sidebar_selected")
            border = "transparent"
            border_focus = theme.token("session_selected_border")
        else:
            bg = "#f3f3f4"
            bg_hover = "#ededef"
            border = "transparent"
            border_focus = "#d6d6da"
        self.setFont(navigation_font(13, 400))
        theme.style_widget(
            self,
            f"QPlainTextEdit#sessionSearch {{"
            f" background: {bg}; color: @ink; border: 1px solid {border};"
            f" border-radius: 8px; padding: 0; margin: 1px 1px;"
            f" font-size: 13px; font-weight: 400; }}"
            f"QPlainTextEdit#sessionSearch:hover {{ background: {bg_hover}; }}"
            f"QPlainTextEdit#sessionSearch:focus {{ background: {bg_hover}; border-color: {border_focus}; }}",
        )
        # 占位符与左侧放大镜图标同用 muted 色阶，区分于上方主操作按钮「新建任务」与已输入内容。
        self._apply_placeholder_palette()
        self._ink_key = None
        self._sync_content_inset()
        self._layout_overlays()
        self._search_icon.update()

    def _apply_placeholder_palette(self) -> None:
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.PlaceholderText, theme.token_color("muted"))
        palette.setColor(QPalette.ColorRole.Text, theme.token_color("ink"))
        self.setPalette(palette)

    def showEvent(self, event):
        self._sync_content_inset()
        self._layout_overlays()
        super().showEvent(event)
        # 首次 show 时的 QSS polish 会重写调色板，显示后再落一次占位符颜色。
        self._apply_placeholder_palette()


class SideToolButton(QPushButton):
    """侧栏标题行上的圆形图标按钮：与 `ProjectRow._paint_action` 完全同款绘制。"""

    def __init__(self, symbol: str, parent=None):
        super().__init__(parent)
        self._symbol = symbol
        self._hovered = False
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)

    def enterEvent(self, event):
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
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

    def paintEvent(self, event):
        hovered = self._hovered or self.underMouse() or self.hasFocus()
        pressed = self.isDown()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect())
            if hovered or pressed or self.isChecked():
                theme.paint_sidebar_action_hover(painter, rect, pressed=pressed)
            if self._symbol == "plus":
                _paint_sidebar_plus(painter, rect, "ink" if (hovered or pressed) else "ink_soft")
                return
            ratio = painter.device().devicePixelRatioF() or self.devicePixelRatioF() or 1.0
            color = "ink" if (hovered or pressed) else "muted"
            pixmap = glyph_pixmap(self._symbol, theme.token(color), ratio, 14)
            width = pixmap.width() / ratio
            height = pixmap.height() / ratio
            origin = QPointF(
                round((rect.left() + (rect.width() - width) / 2.0) * ratio) / ratio,
                round((rect.top() + (rect.height() - height) / 2.0) * ratio) / ratio,
            )
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawPixmap(origin, pixmap)


def side_tool(symbol, tooltip, callback, *, checkable=False):
    """侧栏标题行上的小图标按钮（添加空间）。"""
    button = SideToolButton(symbol)
    set_ui_size(button, ProjectRow.ACTION_SIZE)
    button.setObjectName("sideTool")
    theme.style_widget(button,
        "QPushButton#sideTool { border:0; border-radius:11px; padding:0; background:transparent; }"
        "QPushButton#sideTool:hover { background:@sidebar_action_hover; }"
        "QPushButton#sideTool:pressed { background:@sidebar_action_pressed; }"
        "QPushButton#sideTool:focus { background:@sidebar_action_hover; }"
        "QPushButton#sideTool:checked { background:@sidebar_action_hover; color:@ink; }")
    button.setToolTip(tooltip)
    button.setAccessibleName(tooltip)
    button.setCheckable(checkable)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setProperty("navigationGlyph", symbol)
    button.clicked.connect(callback)
    return button


class NavigationViewport(QWidget):
    """Opaque interior: sidebar animations do not invalidate the window behind it."""

    def __init__(self, parent=None):
        super().__init__(parent)
        # This rectangle stays above the footer, inside the sidebar's rounded
        # window edge. Every exposed pixel is filled, including after scrolling.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)

    def event(self, event):
        result = super().event(event)
        if event.type() in (QEvent.Type.Polish, QEvent.Type.StyleChange):
            # Ancestor styles declare transparent scroll contents. Qt clears
            # this flag during polishing, although our paintEvent fills them.
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        return result

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if getattr(self.window(), "_wallpaper_effects_active", False):
                paint_panel_surface(self, painter, "sidebar", divider=False)
                return
            painter.fillRect(event.rect(), theme.token_color('sidebar'))


class NavigationScrollBar(RevealScrollBar):
    def reveal_target(self):
        return 1.0 if self.property('sidebarHovered') or self.isSliderDown() else 0.0

    def sync_reveal(self):
        # Sidebar hover has always exposed its handle immediately; retain that
        # behavior while sharing transparent overlay geometry with other views.
        self._fade.stop()
        self._on_fade(self.reveal_target())


class NavigationEdgeFade(QWidget):
    """视口底端的渐变隐退带：在下方仍有可滚内容时，把列表行平滑融进侧栏底色。"""

    BAND = 20

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._band_key = None
        self._band = QPixmap()
        self._strip_key = None
        self._strip = QImage()
        self.hide()

    @staticmethod
    def _alpha_strip(base: QColor, pixels: int, ratio: float) -> QImage:
        """按物理行生成逐行 premultiplied 遮罩条：避免 QLinearGradient 8-bit 查表在浅底上产生 ±1 灰阶横纹。"""
        strip = QImage(1, pixels, QImage.Format.Format_ARGB32_Premultiplied)
        strip.fill(Qt.GlobalColor.transparent)
        with QPainter(strip) as painter:
            ramp = max(1.0, pixels - max(1.0, 3.0 * ratio))
            for row in range(pixels):
                if row >= ramp:
                    alpha = base.alpha()
                else:
                    t = (row + 0.5) / ramp
                    factor = t * t * (3.0 - 2.0 * t)
                    alpha = round(base.alpha() * factor)
                color = QColor(base)
                color.setAlpha(alpha)
                painter.fillRect(0, row, 1, 1, color)
        strip.setDevicePixelRatio(ratio)
        return strip

    def _solid_strip(self, color: QColor, height: int, ratio: float) -> QImage:
        pixels = max(1, round(height * ratio))
        key = (pixels, ratio, color.rgba())
        if key != self._strip_key or self._strip.isNull():
            self._strip = self._alpha_strip(color, pixels, ratio)
            self._strip_key = key
        return self._strip

    def paintEvent(self, event):
        height = max(1, self.height())
        ratio = max(1.0, float(self.devicePixelRatioF() or 1.0))
        if getattr(self.window(), "_wallpaper_effects_active", False):
            window = self.window()
            sidebar = getattr(window, "navigation_sidebar", None)
            origin = self.mapTo(window, QPoint())
            bg = getattr(window, "_background_pixmap", None)
            scaled = getattr(window, "_background_scaled", None)
            prefs = getattr(window, "_appearance_preferences", None) or getattr(window, "preferences", None)
            key = (
                self.width(), height, ratio, origin.x(), origin.y(),
                sidebar.size() if sidebar is not None else self.size(),
                theme.current(), theme.overlay_revision(),
                bg.cacheKey() if bg is not None and not bg.isNull() else 0,
                scaled.cacheKey() if scaled is not None and not scaled.isNull() else 0,
                getattr(prefs, "glass_opacity", 40),
                bool(getattr(window, "_background_fade_start", 0.0)),
            )
            if key != self._band_key or self._band.isNull() or getattr(window, "_background_fade_start", 0.0):
                pixels_w = max(1, math.ceil(self.width() * ratio))
                pixels_h = max(1, round(height * ratio))
                image = QPixmap(pixels_w, pixels_h)
                image.setDevicePixelRatio(ratio)
                image.fill(Qt.GlobalColor.transparent)
                mask = self._solid_strip(QColor(0, 0, 0, 255), height, ratio)
                target = self.parentWidget() or self
                with QPainter(image) as layer:
                    if target is not self:
                        layer.translate(0, -self.y())
                    paint_panel_surface(target, layer, "sidebar", divider=False)
                    if target is not self:
                        layer.translate(0, self.y())
                    layer.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
                    layer.drawImage(QRectF(0, 0, self.width() + 1, height), mask)
                self._band_key = key
                self._band = image
            with QPainter(self) as painter:
                painter.drawPixmap(0, 0, self._band)
            return

        strip = self._solid_strip(theme.token_color("sidebar"), height, ratio)
        with QPainter(self) as painter:
            painter.drawImage(QRectF(0, 0, self.width(), height), strip)


class NavigationScroll(QScrollArea):
    """Route wheel input over embedded lists to the one sidebar scrollbar."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setViewport(NavigationViewport(self))
        self.setVerticalScrollBar(NavigationScrollBar(self))
        install_reveal_scrollbars(self, width=RevealScrollBar.HANDLE_WIDTH + 2)
        from codepulse.desktop.chat.desktop_chat_scroll import SmoothWheelScroll
        self._wheel_scroll = SmoothWheelScroll(self, immediate_first_step=True)
        self._bottom_fade = NavigationEdgeFade(self.viewport())
        self.viewport().installEventFilter(self)
        bar = self.verticalScrollBar()
        bar.valueChanged.connect(self._update_edge_fade)
        bar.rangeChanged.connect(self._update_edge_fade)

    def setWidget(self, widget):
        super().setWidget(widget)
        self._update_edge_fade()

    def _update_edge_fade(self, *_):
        fade = getattr(self, "_bottom_fade", None)
        if fade is None:
            return
        viewport = self.viewport()
        height = viewport.height()
        width = max(0, viewport.width())
        bar = self.verticalScrollBar()
        remaining = max(0, bar.maximum() - bar.value())
        max_band = min(ui_px(NavigationEdgeFade.BAND), max(0, height // 3))
        band = min(max_band, remaining * 3) if remaining > 0 and width > 0 else 0
        if band <= 0:
            if fade.isVisible():
                fade.hide()
            return
        rect = QRect(0, height - band, width, band)
        if fade.geometry() != rect:
            fade.setGeometry(rect)
        if not fade.isVisible():
            fade.show()
        fade.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_edge_fade()

    def showEvent(self, event):
        super().showEvent(event)
        self._update_edge_fade()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange):
            fade = getattr(self, "_bottom_fade", None)
            if fade is not None:
                fade._band_key = None
            self._update_edge_fade()
            if fade is not None and fade.isVisible():
                fade.update()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self._update_edge_fade()
        fade = getattr(self, "_bottom_fade", None)
        if fade is not None and fade.isVisible():
            fade.update()

    def wheelEvent(self, event):
        if not self._wheel_scroll.wheel(event):
            super().wheelEvent(event)

    def paintEvent(self, event):
        with QPainter(self.viewport()) as painter:
            if getattr(self.window(), "_wallpaper_effects_active", False):
                paint_panel_surface(self.viewport(), painter, "sidebar", divider=False)
                return
            painter.fillRect(event.rect(), theme.token_color('sidebar'))

    def forward_wheel_from(self, viewport):
        viewport.installEventFilter(self)

    def eventFilter(self, watched, event):
        if watched is self.viewport():
            if event.type() == QEvent.Type.ChildAdded and event.child() is not self._bottom_fade:
                self._bottom_fade.raise_()
            return super().eventFilter(watched, event)
        if event.type() == QEvent.Type.Wheel:
            # Dispatch directly to smooth wheel / scrollbar: QApplication wheel routing
            # can hit the embedded viewport again and recursively forward it.
            return self._wheel_scroll.wheel(event) or self.verticalScrollBar().event(event)
        return super().eventFilter(watched, event)


class ProjectTreeScroll(QScrollArea):
    """Size the space section to its rows inside the shared sidebar viewport."""

    def sizeHint(self):
        hint = super().sizeHint()
        content = self.widget()
        if content is not None:
            hint.setHeight(content.minimumHeight())
        return hint


class DisclosureClip(QWidget):
    """Clip a fixed-height child while the disclosure animates this box.

    Resizing a nested :class:`QScrollArea` every animation tick makes it
    recalculate its viewport, scrollbars and the whole tree layout on each
    frame. The tree is already sized to its rows (the sidebar itself scrolls),
    so keep the child at its full height and only animate this clipping box.
    """

    def __init__(self, child):
        super().__init__()
        self.child = child
        self.extent = 0
        child.setParent(self)
        child.show()
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_extent(self, height):
        height = max(0, int(height))
        if height == self.extent:
            return
        self.extent = height
        self.child.setFixedHeight(height)
        self.child.setGeometry(0, 0, self.width(), height)
        self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.child.setGeometry(0, 0, self.width(), self.extent)

    def sizeHint(self):
        hint = super().sizeHint()
        hint.setHeight(self.extent)
        return hint

    def showEvent(self, event):
        super().showEvent(event)
        self.child.show()

    def hideEvent(self, event):
        self.child.hide()
        super().hideEvent(event)


class HeadingRow(QWidget):
    """侧栏分区标题行：标了 `hoverReveal` 的动作按钮只在鼠标悬停本行时显示。

    行高固定，按钮显隐不会引起布局抖动；鼠标从行内挪到按钮上不算离开
    （Qt 对父子切换不发 Leave），所以按钮亮着时能稳稳点到。
    """

    def __init__(self):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self._revealed = False
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        set_ui_height(self, 26)

    def reveal(self, shown):
        self._revealed = bool(shown)
        for index in range(self.layout().count()):
            widget = self.layout().itemAt(index).widget()
            if widget is not None and widget.property("hoverReveal"):
                widget.setVisible(shown)

    def enterEvent(self, event):
        self.reveal(True)
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self._revealed and self.rect().contains(event.position().toPoint()):
            self.reveal(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.reveal(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        if self._revealed:
            self.reveal(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._revealed:
                self.reveal(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._revealed:
                self.reveal(False)
        return super().event(event)


class _SidebarHeader(QWidget):
    """Aligns the CodePulse header with peer topbars while tucking controls closer."""

    LEFT_MARGIN = 4
    RIGHT_MARGIN = 8
    # Pull the button stack slightly into the empty lower strip of sidebar_header
    # so the whole block sits closer to "CodePulse" without crowding it, while
    # keeping sidebar_header's height aligned with the conversation/file headers.
    CONTROLS_OVERLAP = 4
    CONTROL_GAP = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        self._brand_header = None
        self._new_button = None
        self._session_search = None
        self._last_height = -1
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_items(self, brand_header, new_button, session_search):
        self._brand_header = brand_header
        self._new_button = new_button
        self._session_search = session_search
        self._arrange()

    @staticmethod
    def _item_height(widget) -> int:
        if widget is None:
            return 0
        min_h = widget.minimumHeight()
        if min_h > 0 and min_h == widget.maximumHeight():
            return min_h
        return max(0, widget.sizeHint().height())

    def _metrics(self) -> tuple[int, int, int, int, int]:
        brand_h = self._item_height(self._brand_header)
        new_h = self._item_height(self._new_button)
        search_h = self._item_height(self._session_search)
        overlap = min(ui_px(self.CONTROLS_OVERLAP), max(0, brand_h // 4))
        new_y = brand_h - overlap
        gap = ui_px(self.CONTROL_GAP)
        search_y = new_y + new_h + gap
        return brand_h, new_h, search_h, new_y, search_y + search_h

    def _arrange(self):
        if self._brand_header is None or self._new_button is None or self._session_search is None:
            return
        brand_h, new_h, search_h, new_y, total_h = self._metrics()
        left_margin = ui_px(self.LEFT_MARGIN)
        right_margin = ui_px(self.RIGHT_MARGIN)
        gap = ui_px(self.CONTROL_GAP)
        width = max(0, self.width() - left_margin - right_margin)
        self._brand_header.setGeometry(left_margin, 0, width, brand_h)
        self._new_button.setGeometry(left_margin, new_y, width, new_h)
        self._session_search.setGeometry(left_margin, new_y + new_h + gap, width, search_h)
        self._new_button.raise_()
        self._session_search.raise_()
        if total_h != self._last_height:
            self._last_height = total_h
            self.updateGeometry()

    def refresh_typography(self):
        self._arrange()

    def sizeHint(self) -> QSize:
        return QSize(0, self._metrics()[4])

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self._metrics()[4])

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def event(self, event):
        if event.type() == QEvent.Type.LayoutRequest:
            self._arrange()
        return super().event(event)


def build_navigation(n):
    w = n.w
    from codepulse.desktop.shell.desktop_activity_rail import LeftActivityRail

    side = QHBoxLayout(w.navigation_sidebar)
    # 上方按左右两栏切分（最左侧图标导航栏 + 右侧项目与会话栏），总宽维持原侧栏宽度不变；
    # 底部悬浮设置栏（AccountFooter）直接挂在 navigation_sidebar 下方并横跨整条侧栏全宽，
    # 由 `_place_account_footer` 通过 `side.setContentsMargins(0, 0, 0, height)` 给底栏让位。
    side.setContentsMargins(0, 0, 0, 0)
    side.setSpacing(0)

    w.left_rail = LeftActivityRail(w.navigation_sidebar)
    w.left_rail.bind_window(w)
    side.addWidget(w.left_rail)

    content_column = QWidget(w.navigation_sidebar)
    content_column.setObjectName("sidebarContentColumn")
    content_column.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    content_layout = QVBoxLayout(content_column)
    content_layout.setContentsMargins(0, 0, 0, 0)
    content_layout.setSpacing(0)
    side.addWidget(content_column, 1)
    w.navigation_sidebar.content_column = content_column

    # `left_rail` 内部右侧已留出 `CARD_RIGHT=4`，这里左边距取 4（4 + 4 + 胶囊内缩 1 = 9px），
    # 右边距取 8（8 + 胶囊内缩 1 = 9px），与下方 `sections` 一并保持左右视觉留白严格对称。
    # 「新建任务」与「搜索会话」间保留 4px 布局缝隙（含各 1px 内缩后胶囊间视觉缝隙 = 6px）。
    header = _SidebarHeader()
    from codepulse.desktop.shell.desktop_shell import WORKSPACE_HEADER_HEIGHT
    n.sidebar_header = QWidget(header)
    n.sidebar_header.setObjectName('sidebarHeader')
    set_ui_height(n.sidebar_header, WORKSPACE_HEADER_HEIGHT)
    brand = QHBoxLayout(n.sidebar_header)
    brand.setContentsMargins(2, 0, 0, 0)
    brand.setSpacing(8)
    brand_label = QLabel("CodePulse", objectName="brand")
    theme.style_widget(brand_label, "QLabel#brand { font-size:15px; font-weight:700; color:@ink; }")
    brand.addWidget(brand_label)
    brand.addStretch()
    w.new_button.deleteLater()
    w.new_button = NavigationButton("新建任务", "new_task", elevated=True, compact=True)
    w.new_button.setParent(header)
    w.new_button.clicked.connect(n.new_chat)
    w.new_button.setObjectName("aetherNewChat")
    theme.style_widget(w.new_button,
        "QPushButton#aetherNewChat { background:@sheet; border:1px solid @border; border-radius:11px; padding:8px 10px; font-size:13px; font-weight:500; text-align:left; }"
        "QPushButton#aetherNewChat:hover { border-color:@border_strong; }")
    w.new_button.setProperty("navigationGlyph", "new_task")
    w.session_search = SessionSearchInput(header)
    w.session_search.queryChanged.connect(n.set_search_query)
    w.session_search.activateFirst.connect(n.open_first_search_match)
    header.set_items(n.sidebar_header, w.new_button, w.session_search)
    w.chat_button = w.left_rail.chat_button
    w.search_button = w.left_rail.search_button
    w.inbox_button = w.left_rail.inbox_button
    w.runtime_button = w.left_rail.runtime_button
    w.schedules_button = w.left_rail.schedules_button
    w.plugins_button = w.left_rail.plugins_button
    w.usage_button = w.left_rail.usage_button
    content_layout.addWidget(header)
    content_layout.addSpacing(8)
    # Only this outer viewport scrolls: spaces, their chats and recent chats
    # move together. Header actions and settings remain outside it.
    w.navigation_scroll = NavigationScroll()
    w.navigation_scroll.setObjectName("navigationScroll")
    w.navigation_scroll.setFrameShape(QFrame.Shape.NoFrame)
    w.navigation_scroll.setWidgetResizable(True)
    w.navigation_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    # Overlay the narrow handle on the viewport; no separate framed gutter.
    w.navigation_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    navigation_bar = w.navigation_scroll.verticalScrollBar()
    navigation_bar.setProperty('sidebarHovered', False)
    navigation_bar.rangeChanged.connect(lambda low, high: navigation_bar.setEnabled(high > low))
    navigation_bar.setEnabled(False)
    navigation_bar.valueChanged.connect(n._hide_session_card)
    navigation_content = NavigationViewport()
    navigation_content.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    sections = QVBoxLayout(navigation_content)
    # 与 `header_layout` 共用同一左右边距（4, 0, 8, 0），保证空间/最近
    # 列表胶囊与顶部「新建任务」「搜索会话」左缘和右缘严格对齐。
    sections.setContentsMargins(4, 0, 8, 0)
    # 分区内部（标题→它下面那一列）贴得很紧，参考图里「空间 (2)」的下一行
    # 空间行只隔一条行距；区块之间才留呼吸位，靠下面补的 addSpacing 撑开。
    sections.setSpacing(2)
    sections.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
    w.navigation_scroll.setWidget(navigation_content)
    content_layout.addWidget(w.navigation_scroll, 1)
    # ── 空间树 ────────────────────────────────────────────────
    # 空间在前，点开一个空间，它下面的会话直接列在空间行下方（参考界面就是这个
    # 结构）。跨空间的「最近」区在下面单独成区；`w.sessions_box` 仍不上屏——
    # Ctrl+R 恢复、按 id 打开会话还依赖它。
    # 「空间」标题可点按折叠整棵空间树（⌄/›），添加空间的＋悬停本行才显示。
    theme.style_widget(w.projects_heading,
        'QPushButton { text-align:left; color:@muted; background:transparent; border:0; padding:0 0 0 10px;'
        ' font-size:11px; font-weight:500; letter-spacing:.3px; }'
        'QPushButton:hover { color:@ink; }')
    spaces_row = HeadingRow()
    # 右缘留出与 ProjectRow 行尾动作一致的内边距（ACTION_RIGHT=7），避开右侧滚动条并与下方空间行动作对齐。
    spaces_row.layout().setContentsMargins(0, 0, ProjectRow.ACTION_RIGHT, 0)
    w.projects_heading.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    w.projects_heading.toggled.connect(w._toggle_spaces_section)
    spaces_row.layout().addWidget(w.projects_heading, 1)
    w.project_buttons = {}
    n.add_project = side_tool("plus", "添加空间", w.open_create_project_dialog)
    n.add_project.setProperty("hoverReveal", True)
    n.add_project.hide()
    spaces_row.layout().addWidget(n.add_project)
    sections.addWidget(spaces_row)
    w.project_tree_scroll = ProjectTreeScroll()
    w.project_tree_scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    w.project_tree_scroll.setObjectName("projectTree")
    w.spaces_heading_row = spaces_row
    w.project_tree_scroll.setFrameShape(QFrame.Shape.NoFrame)
    w.project_tree_scroll.setWidgetResizable(True)
    w.project_tree_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    w.project_tree_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    w.navigation_scroll.forward_wheel_from(w.project_tree_scroll.viewport())
    tree_content = QWidget()
    # 纵向 Minimum（只长不缩）：滚动区按 qSmartMinSize 决定要不要出滚动条，
    # 而 Preferred 带 ShrinkFlag，最小高度会被算成 0——内容再高也会被压进视口，
    # 树就永远滚不动。
    tree_content.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    w.project_tree_layout = QVBoxLayout(tree_content)
    w.project_tree_layout.setContentsMargins(0, 0, 0, 0)
    w.project_tree_layout.setSpacing(0)
    w.project_tree_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
    w.project_tree_scroll.setWidget(tree_content)
    w.spaces_clip = DisclosureClip(w.project_tree_scroll)
    sections.addWidget(w.spaces_clip)
    # 空间树和下一个区块（最近）之间保持原来的 8：2 的行距 + 这 6 的补位。
    sections.addSpacing(6)
    w.spaces_clip.setVisible(w.projects_heading.isChecked())
    from codepulse.desktop.shell.desktop_navigation_animation import HeightDisclosure
    w.spaces_reveal = HeightDisclosure(w.spaces_clip, fit_height=True)
    n.empty = QLabel("还没有空间\n点右上角 ＋ 添加一个目录。", objectName="navigationEmpty")
    n.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
    n.empty.setWordWrap(True)
    sections.addWidget(n.empty)
    # ── 最近 ──────────────────────────────────────────────────
    # 跨空间的「最近会话」单独成区，排在空间树下方（参考界面同款
    # 带计数的标题）。行组件与展开空间后的会话子列表完全同款：点谁开谁、右键
    # 还是那套会话菜单、悬停有信息卡；填充与计数由 `_refresh_sessions` 负责。
    # 标题可点按折叠/展开（⌄/›），状态记进设置，重开应用保持。
    w.recent_heading = SectionHeading()
    w.recent_heading.setObjectName("recentHeading")
    w.recent_heading.setText("最近")
    w.recent_heading.setChecked(w._settings.value("navigation/recentExpanded", True, type=bool))
    w.recent_heading.setAccessibleName("最近会话")
    theme.style_widget(w.recent_heading,
        'QPushButton { text-align:left; color:@muted; background:transparent; border:0; padding:0 0 0 10px;'
        ' font-size:11px; font-weight:500; letter-spacing:.3px; }'
        'QPushButton:hover { color:@ink; }')
    w.recent_heading.toggled.connect(w._toggle_recent_section)
    recent_row = HeadingRow()
    w.recent_heading.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    recent_row.layout().addWidget(w.recent_heading, 1)
    w.recent_row = recent_row
    sections.addWidget(recent_row)
    from codepulse.desktop.shell.desktop_navigation import HEADING_TEXT_INSET, ConversationDelegate
    from codepulse.glass.chrome import SessionList
    w.recent_box = SessionList()
    w.recent_box.setObjectName("sessionList")
    w.recent_box.setProperty("compactConversation", True)
    # 行标题不跟空间名（36）对齐，而是跟上面那行「最近 (N)」的文字左缘对齐：
    # 这一区是跨空间的扁平清单，头顶紧挨着的就是分区标题，缩进对不上就会看出
    # 整列往右偏了 24px。空间树里的会话行仍按 36 对齐空间名。
    w.recent_box.setProperty("titleInset", HEADING_TEXT_INSET)
    # 纵向 Fixed：高度由 HeightDisclosure 用 min/max 钉死（fit_height），布局
    # 必须认这个高度——原先的 Ignored 让布局把列表当 0 高，它后面再排别的
    # 行（「查看更多」）就会被叠进列表里。Ignored 只有在列表后面什么都不排
    # 时才碰巧不出事。
    w.recent_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    w.recent_box.setItemDelegate(ConversationDelegate(w.recent_box))
    w.recent_box.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    w.recent_box.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    theme.style_widget(w.recent_box,
        "QListWidget { background:transparent; border:none; padding:0; }"
        "QListWidget::item { border:none; padding:0; margin:0; }")
    w.recent_box.hide()
    w.recent_box.itemClicked.connect(w._queue_selected_session)
    w.recent_box.menuRequested.connect(
        lambda pos, source=w.recent_box: w.conversation_view._show_session_menu(pos, source=source))
    n.bind_listing(w.recent_box)
    sections.addWidget(w.recent_box)
    w.recent_reveal = HeightDisclosure(w.recent_box, fit_height=True)
    w.recent_empty = QLabel("还没有最近会话", objectName="navigationEmpty")
    for label in (n.empty, w.recent_empty):
        theme.style_widget(label, "QLabel#navigationEmpty { color:@muted; font-size:13px; padding:24px 6px; }")
    w.recent_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
    w.recent_empty.setWordWrap(True)
    w.recent_empty.setVisible(w.recent_heading.isChecked())
    sections.addWidget(w.recent_empty)
    # ── 「查看更多 / 收起」行 ─────────────────────────────────
    # 最近区超出 SidebarNavigation.RECENT_VISIBLE 条时，余下的收进这一行
    # （参考界面同款）。可见性与文案由 `sync_recent_more_row` 统一刷：
    # 会话刷新与标题折叠开关都会调它；「最近」区折叠时它跟着藏。
    w.recent_more = SidebarMoreButton("查看更多", left=HEADING_TEXT_INSET)
    w.recent_more.setObjectName('recentMoreRow')
    w.recent_more.hide()
    w.recent_more.clicked.connect(n.toggle_recent_show_all)
    sections.addWidget(w.recent_more)
    sections.addStretch()
    # ── 侧栏底部账号栏与设置齿轮 ───────────────────────────────
    # 左侧：头像 + 用户名/未登录胶囊，点击弹出账号菜单（资料/切换账号/登录或退出/设置）。
    # 最右侧：紧凑齿轮按钮，直接打开设置（Ctrl+, 快捷键照旧）。
    from codepulse.desktop.shell.desktop_account import (
        AccountChip,
        GearSettingsButton,
        open_account_menu,
    )
    account_controller = w.account_controller()
    account_chip = AccountChip(account_controller.current_account())
    account_chip.clicked.connect(lambda _checked=False: open_account_menu(account_chip, w))
    n.account_chip = account_chip
    w.account_chip = account_chip

    settings_button = GearSettingsButton()
    settings_button.clicked.connect(lambda _checked=False: w.open_settings())
    n.settings_destination = settings_button
    w.settings_nav_button = settings_button
    # ── 悬浮底栏 ──────────────────────────────────────────────
    # 底栏浮在列表底缘，使用与列表同色的 `sidebar`（AccountFooter 自绘），列表底端靠
    # 滚动视口渐隐带平滑融入，不画硬分隔线。锚定交给 NavigationSidebar.resizeEvent。
    footer = AccountFooter()
    footer_layout = QVBoxLayout(footer)
    footer_layout.setContentsMargins(0, 0, 0, 0)
    footer_layout.setSpacing(0)
    chip_row = QWidget()
    chip_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, chip_row)
    chip_layout.setContentsMargins(8, FOOTER_TOP_PAD, 8, FOOTER_BOTTOM_PAD)
    chip_layout.setSpacing(4)
    chip_layout.addWidget(account_chip, 1)
    chip_layout.addWidget(settings_button, 0, Qt.AlignmentFlag.AlignVCenter)
    footer_layout.addWidget(chip_row)
    footer.setParent(w.navigation_sidebar)
    footer.raise_()
    w.navigation_sidebar.account_footer = footer
    w.navigation_sidebar.footer_layout = chip_layout
    w.navigation_sidebar.account_chip = account_chip
    w.navigation_sidebar.settings_button = settings_button
    w.navigation_sidebar._place_account_footer()
    n.scope = QTabBar(w)
    n.scope.addTab("全部会话")
    n.scope.addTab("当前项目")
    n.scope.currentChanged.connect(lambda _: w._refresh_sessions())
    n.scope.hide()
    from codepulse.desktop.theme.desktop_theme_transition import ThemeToggleButton
    w.theme_toggle = ThemeToggleButton(w)
    # 主题切换属于整个窗口：聊天、定时任务、设置页的顶栏都要有（会话头部在
    # 任务/设置页会被整体藏掉，挂那里月亮就跟着消失了）。
    topbar = w.topbar.layout()
    topbar.insertWidget(topbar.indexOf(w.destination_title) + 1, w.theme_toggle)

    w.shortcut_toggle_sidebar = QShortcut(QKeySequence("Ctrl+\\"), w, activated=w._toggle_sidebar)
    # 上次的开合状态由窗口自己恢复：没有记录时默认展开，且顺手把工具栏
    # 按钮的勾选态对齐（以前这里只 hide()，没记录时控件停在构造期的隐藏
    # 态，按钮图标会和真实状态相反）。
    w._restore_sidebar_state()
    w.side_toggle.setText("")
    w.side_toggle.setProperty("navigationGlyph", "tree")
    # 侧栏容器只保留固定规则。变色规则放在对应控件上，避免每次切换都重算整个会话列表。
    w.navigation_sidebar.setProperty("_codepulseStandaloneStyle", True)
    theme.style_widget(w.navigation_sidebar,
        "QFrame#aetherSidebar { background:transparent; border:0; }"
        "QScrollArea#projectTree { background:transparent; border:0; }"
        "QScrollArea#projectTree > QWidget > QWidget { background:transparent; }"
        "QScrollArea#navigationScroll { background:transparent; border:0; }"
        "QScrollArea#navigationScroll > QWidget > QWidget { background:transparent; }")
    refresh_navigation(n)


def refresh_navigation(n):
    w = n.w
    dpr = w.devicePixelRatioF()
    for button in w.navigation_sidebar.findChildren(QPushButton):
        name = button.property("navigationGlyph")
        if name:
            tool = button.objectName() == "sideTool"
            if tool and name == "plus":
                # 与空间行尾的「+」（ProjectRow.NEW_GLYPH = 17, ink_soft / hover ink）保持同款。
                from codepulse.desktop.workspace.desktop_workspace import icon_pixmap
                size = ProjectRow.NEW_GLYPH
                mark = QIcon()
                for scale in dict.fromkeys((round(max(1.0, dpr), 3), 1.0, 1.25, 1.5, 2.0)):
                    mark.addPixmap(icon_pixmap(name, theme.token("ink_soft"), scale, size), QIcon.Mode.Normal)
                    mark.addPixmap(icon_pixmap(name, theme.token("ink"), scale, size), QIcon.Mode.Active)
                button.setIcon(mark)
                button.setIconSize(QSize(size, size))
            else:
                size = 14 if tool else 16
                button.setIcon(glyph(name, theme.token("muted" if tool else "ink_soft"), dpr, size=size))
                button.setIconSize(QSize(size, size))
    w.side_toggle.setIcon(glyph("tree", theme.token("muted"), w.devicePixelRatioF(), size=18))
    w.side_toggle.setIconSize(QSize(18, 18))
    search_input = getattr(w, "session_search", None)
    if search_input is not None and hasattr(search_input, "apply_style"):
        search_input.apply_style()
    rail = getattr(w, "left_rail", None)
    if rail is not None:
        rail.refresh_theme()


class ThemePreview(QPushButton):
    def __init__(self, title, value):
        super().__init__(title)
        self.value = value
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setMinimumWidth(96)
        self.setFixedHeight(120)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setObjectName("themeSegment")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            area = QRectF(self.rect()).adjusted(3, 3, -3, -3)
            selected = self.isChecked()
            # 选中态不再用 5px 半透明笔描一圈"光晕"：那圈东西既不是线也不在
            # 形状边界上，看上去就是边缘糊了一层。选中由底色 + 1px 边线表达。
            # 面与线一起画：线是 1 物理像素的内描边。以前选中/聚焦用 1.2、其余
            # 0.8 逻辑像素，两种都不是整格宽，150% 上一条边摊成两列灰、一条糊掉。
            theme.paint_surface(
                p, area, 12,
                fill=theme.token_color("selected" if selected else
                                       "hover" if self.underMouse() else "canvas"),
                border="focus" if selected or self.hasFocus() else "border_strong")

            ink = theme.token_color("ink" if selected else "muted")
            pen = QPen(ink, 1.6)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            cx, cy = self.width()/2, 45
            if self.value == theme.LIGHT:
                p.drawEllipse(QPointF(cx, cy), 6, 6)
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1),
                               (.707, .707), (-.707, .707), (.707, -.707), (-.707, -.707)):
                    p.drawLine(QPointF(cx+dx*10, cy+dy*10), QPointF(cx+dx*13, cy+dy*13))
            elif self.value == theme.DARK:
                moon = QPainterPath()
                moon.addEllipse(QRectF(cx-11, cy-11, 22, 22))
                cutout = QPainterPath()
                cutout.addEllipse(QRectF(cx-2, cy-15, 21, 22))
                p.drawPath(moon.subtracted(cutout))
            else:
                p.drawRoundedRect(QRectF(cx-12, cy-10, 24, 18), 2, 2)
                p.drawLine(QPointF(cx, cy+8), QPointF(cx, cy+12))
                p.drawLine(QPointF(cx-6, cy+12), QPointF(cx+6, cy+12))
            p.setPen(QPen(text_brush(theme.token_color("ink")), 0))
            p.setFont(control_font(15))
            draw_text_centred(p, QRectF(8, 72, self.width()-16, 28),
                              elide(self.text(), p.font(), self.width()-16),
                              Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
            if selected:
                p.setPen(QPen(theme.token_color("ink_soft"), 1.6))
                x, y = self.width()-21, 21
                p.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
                p.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))
