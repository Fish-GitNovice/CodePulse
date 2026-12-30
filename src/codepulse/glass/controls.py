"""液态玻璃控件：面板、按钮、权限/模型弹窗与下拉选择器。"""
from __future__ import annotations

import math

from PySide6.QtCore import (
    QEvent, QPoint, QPointF, Property, QRectF,
    QSize, Qt, Signal,
)
from PySide6.QtGui import (
    QFontMetricsF, QPainter, QPen,
)
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import ui_px, set_ui_height
from codepulse.desktop.theme.desktop_popup import (
    POPUP_MARGIN, POPUP_MAX_WIDTH, POPUP_ROW_HEIGHT, PopupToggle, popup_font, popup_open,
)
from codepulse.desktop.theme.desktop_tooltip import TIP_SIDE_PROPERTY
from codepulse.desktop.theme.desktop_typography import control_font
from codepulse.desktop.theme.desktop_ui import (
    ChevronAnimator, HoverSuppressionMixin, KeyboardFocusMixin, elide, ui_font,
)
from .surface import centered_label, label, paint_lens, permission_icon

# Keep existing import paths for callers of the original module.
from .control_paint import (  # noqa: F401
    _blend_color, composer_outline, composer_outline_brush, COMPOSER_OUTLINE_DARK,
    COMPOSER_OUTLINE_DARK_BOTTOM, COMPOSER_OUTLINE_LIGHT, COMPOSER_OUTLINE_LIGHT_BOTTOM,
    _concentric_circle_ring, FLAT_PILL_HEIGHT, FLAT_SELECTOR_ARROW, FLAT_SELECTOR_ICON,
    FLAT_SELECTOR_ICON_GAP, FLAT_SELECTOR_PAD, FLAT_SELECTOR_SLACK, _paint_circle_ambient,
    _paint_circle_rim, _paint_send_arrow, SEND_FILL, send_fill, SEND_FILL_DARK,
    SEND_FILL_DARK_HOVER, SEND_FILL_DARK_PRESSED, SEND_FILL_HOVER, SEND_FILL_PRESSED,
    SEND_IDLE_DARK, SEND_IDLE_LIGHT, SEND_QUEUE_DARK, SEND_QUEUE_DARK_HOVER,
    SEND_QUEUE_DARK_PRESSED, SEND_QUEUE_LIGHT, SEND_QUEUE_LIGHT_HOVER, SEND_QUEUE_LIGHT_PRESSED,
    SEND_ROUND_BUTTON, _snap_stroke_center, _SQUIRCLE_UNIT_STOP_CORE, _superellipse_path,
    _unit_superellipse_points, _widget_device_bounds,
)
from .control_panels import (  # noqa: F401
    CaptionButton, GlassPopup, LiquidPanel, _paint_glow_layers,
)
from .liquid_button import (  # noqa: F401
    LiquidButton,
)
from .add_menu import (  # noqa: F401
    ADD_CARD_MIN_WIDTH, ADD_CARD_WIDTH, ADD_CHEVRON_HEIGHT, ADD_CHEVRON_WIDTH, ADD_GLYPH_COLUMN,
    ADD_GLYPH_GAP, add_glyph_path, ADD_GLYPH_SIZE, ADD_GLYPH_STROKE, ADD_ROW_HEIGHT, ADD_ROW_INSET,
    ADD_ROW_RADIUS, ADD_RULE_HEIGHT, ADD_RULE_MARGIN, ADD_STATE_DOT, ADD_SUBMENU_GAP, ADD_TITLE_PAD,
    AddMenuRule, GlassAddPopup, GlassAddRow, _pointer_over,
)
from .skill_menu import (  # noqa: F401
    _list_chrome_height, _owner_panel, _paint_row_glyph, PanelSearch, SKILL_ACTION_GAP,
    SKILL_ACTION_HEIGHT, _skill_badge_colors, SKILL_BADGE_GAP, SKILL_BADGE_SIZE,
    _SKILL_BADGE_TOKENS, SKILL_CARD_MIN_WIDTH, SKILL_CARD_WIDTH, SKILL_LIST_MAX_HEIGHT,
    SKILL_ROW_GAP, SKILL_ROW_HEIGHT, SKILL_ROW_PAD_X, SKILL_TITLE_HEIGHT, SkillPanel, SkillRow,
    SUB_SEARCH_HEIGHT, SUB_SEARCH_ICON, SUB_SEARCH_ICON_INSET, SUB_SEARCH_RADIUS,
    _whole_rows_height,
)
from .connector_menu import (  # noqa: F401
    CONNECTOR_BADGE_SIZE, CONNECTOR_CARD_MIN_WIDTH, CONNECTOR_CARD_WIDTH, CONNECTOR_LIST_MAX_HEIGHT,
    CONNECTOR_ROW_GAP, CONNECTOR_ROW_HEIGHT, _CONNECTOR_STATE_TEXT, CONNECTOR_SWITCH_HEIGHT,
    CONNECTOR_SWITCH_INSET, CONNECTOR_SWITCH_WIDTH, ConnectorPanel, ConnectorRow,
)
from .session_menu import (  # noqa: F401
    GlassSessionPopup, MenuRow, _SESSION_MENU_ICONS, _SessionMenuRule,
)


def button(text, callback, name="", width=None):
    item = LiquidButton(text)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    if name:
        item.setObjectName(name)
    if width:
        item.setFixedWidth(width)
    item.clicked.connect(callback)
    return item


def flat_button(text, callback, name, *, size=None, focus_policy=Qt.FocusPolicy.NoFocus, radius=6):
    """顶栏和面板工具栏共用的扁平按钮（普通 QPushButton）。

    顶栏是不透明实体条：``LiquidButton`` 那套 paint_lens 玻璃透镜压上去会显脏，
    所以这里交给样式表画（描边胶囊 / 悬停块），主题切换由 ``style_widget`` 负责。
    """
    if name in {"windowButton", "closeButton"}:
        item = CaptionButton(text)
    else:
        item = QPushButton(text)
    item.setObjectName(name)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    item.setFocusPolicy(focus_policy)
    if name not in {"windowButton", "closeButton"}:
        # Toolbars share the ordinary button states. A checked action keeps
        # its behavior without leaving a selected tile behind the icon.
        theme.style_widget(item,
            f'QPushButton {{ background:transparent; border:0; border-radius:{radius}px; padding:0; color:@muted; }}'
            'QPushButton:hover, QPushButton:focus { background:@hover; color:@ink; }'
            'QPushButton:pressed { background:@selected; }'
            'QPushButton:disabled { background:transparent; color:@faint; }')
    if size is not None:
        item.setFixedSize(size, size)
    if callback is not None:
        item.clicked.connect(callback)
    return item


class GlassChoiceRow(QPushButton):
    def __init__(self, popup, index, title, description, icon=""):
        super().__init__(popup)
        self.popup, self.index = popup, index
        self.title, self.description = title, description
        self.icon = icon
        self._hovered = False
        self.title_font = popup_font(13, 500)
        self.selected_title_font = popup_font(13, 500)
        self.detail_font = popup_font(13)
        self.setFont(self.title_font)
        width = popup.choice_width - 2*(POPUP_MARGIN+4) - 20
        bounds = QFontMetricsF(self.detail_font).boundingRect(
            QRectF(0, 0, width, 1000), int(Qt.TextFlag.TextWordWrap), description)
        self.setFixedHeight(max(ui_px(48), ui_px(32) + round(bounds.height())) if description else ui_px(POPUP_ROW_HEIGHT))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(title)
        self.setAccessibleDescription(description)
        self.clicked.connect(lambda: popup.choose(index))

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
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            selected = self.popup.selector.currentIndex() == self.index
            hovered = self._hovered or self.underMouse()
            if selected or hovered or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover" if hovered or self.hasFocus() else "selected"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 7, 7)
            # 强调色只留给「完全访问权限」这一档（高风险提示）：选中它整行走橙色，
            # 其余档位无论是否选中一律普通黑，选中与否只靠右侧的勾选标记区分。
            selected = self.popup.selector.currentIndex() == self.index
            highlight = selected and self.popup.selector.itemData(self.index) == "bypassPermissions"
            accent = theme.token_color("warning" if highlight else "ink")
            title_color = accent
            left = 10
            if self.icon:
                painter.drawPixmap(left + 1, ui_px(4) + (ui_px(24)-18)//2 if self.description else (self.height()-18)//2,
                                   permission_icon(self.icon,
                                                   theme.accent() if highlight else typography.INK,
                                                   dpr=self.devicePixelRatioF()))
                left += 24
            painter.setFont(self.selected_title_font if selected else self.title_font)
            painter.setPen(title_color)
            typography.draw_text_centred(
                painter,
                QRectF(left, ui_px(4) if self.description else 0, self.width()-left-33,
                       ui_px(24) if self.description else self.height()),
                self.title)
            if self.description:
                painter.setFont(self.detail_font)
                painter.setPen(theme.token_color("muted"))
                # 说明与图标左缘对齐，不缩进到标题那一列（参考图就是这个排布），
                # 顺带把整行宽度都让给长句，避免「可不受限制地访问…」被截断。
                painter.drawText(QRectF(10, ui_px(28), self.width()-20, self.height()-ui_px(30)),
                                 int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop) | int(Qt.TextFlag.TextWordWrap),
                                 self.description)
            if selected:
                x, y = self.width()-22, ui_px(18) if self.description else self.height()/2
                painter.setPen(QPen(accent, 1.5))
                painter.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
                painter.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_Escape}:
            self.popup.keyPressEvent(event)
        elif event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.popup.choose(self.index)
        else:
            super().keyPressEvent(event)


class GlassChoicePopup(GlassPopup):
    corner_radius = 12

    def __init__(self, selector):
        super().__init__(selector, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.selector = selector
        detail_metrics = QFontMetricsF(popup_font(13))
        content_width = max((detail_metrics.horizontalAdvance(item[2]) for item in selector.items), default=0)
        minimum = 232 if selector.heading == "工具权限" else 212
        self.choice_width = min(ui_px(POPUP_MAX_WIDTH), max(ui_px(minimum), round(content_width)+2*(POPUP_MARGIN+4)+20))
        self.setFont(control_font(14))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+4, POPUP_MARGIN+4, POPUP_MARGIN+4, POPUP_MARGIN+4)
        layout.setSpacing(3)
        heading = label(selector.heading, "muted")
        heading.setContentsMargins(8, 0, 0, 0)
        theme.style_widget(heading, "color:@muted; font-size:11px; font-weight:500;")
        layout.addWidget(heading)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        choices = QVBoxLayout(content)
        choices.setContentsMargins(0, 0, 0, 0)
        choices.setSpacing(2)
        self.rows = []
        for index, (title, _data, description, icon, _short) in enumerate(selector.items):
            row = GlassChoiceRow(self, index, title, description, icon)
            self.rows.append(row)
            choices.addWidget(row)
        self.scroll.setWidget(content)
        content.setAutoFillBackground(False)
        row_height = sum(row.height() for row in self.rows)+2*max(0, len(self.rows)-1)
        self.scroll.setFixedHeight(min(ui_px(300), row_height))
        layout.addWidget(self.scroll)
        self.setFixedWidth(self.choice_width)
        self.adjustSize()

    def showEvent(self, event):
        super().showEvent(event)
        if self.rows:
            self.rows[max(0, self.selector.currentIndex())].setFocus()

    def choose(self, index):
        self.selector.setCurrentIndex(index)
        self.close()
        self.selector.setFocus()

    def keyPressEvent(self, event):
        current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), max(0, self.selector.currentIndex()))
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            self.selector.setFocus()
            return
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            target = 0 if event.key() == Qt.Key.Key_Home else len(self.rows)-1 if event.key() == Qt.Key.Key_End else (current+(1 if event.key() == Qt.Key.Key_Down else -1)) % len(self.rows)
            self.rows[target].setFocus()
            self.scroll.ensureWidgetVisible(self.rows[target])
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        if self.selector.popup is self:
            self.selector.popup = None
            self.selector._set_popup_open(False)
        super().closeEvent(event)


class GlassSelector(KeyboardFocusMixin, HoverSuppressionMixin, QPushButton):
    currentIndexChanged = Signal(int)

    def __init__(self, heading):
        super().__init__()
        self.heading = heading
        self.hover_tip = {
            "工具权限": "更改权限",
            "选择模型": "更改模型",
            "能力模式": "更改能力模式",
        }.get(heading, heading)
        self.items = []
        self._current = -1
        self._icon = ""
        self.compact = False
        self.popup = None
        self._chevron = ChevronAnimator(self)
        self._chevron.changed.connect(self.update)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(heading)
        # 气泡固定在胶囊**正上方**（用户给的参考图四）。不写这一句的话走默认规则
        # （下半部弹上方），结果是同一件事——但显式声明让"这个组件固定在哪儿"变成
        # 代码里读得出来的事实，而不是靠锚点位置倒推出来的巧合。
        self.setProperty(TIP_SIDE_PROPERTY, "above")
        self.clicked.connect(self.showPopup)
        # 「再点一次就收起」交给 PopupToggle：键盘/重放/直接投递三种路径行为一致。
        self.popup_toggle = PopupToggle.attach(
            self, lambda: popup_open(self.popup), self._dismiss_popup)
        self._sync_selector_height()

    def _dismiss_popup(self):
        if self.popup is not None:
            self.popup.close()

    def addItem(self, title, data=None, description="", icon="", short=""):
        """登记一个候选项。`short` 是折叠态胶囊上的短名，缺省与标题相同。"""
        self.items.append((title, data, description, icon, short or title))
        if self._current < 0:
            self.setCurrentIndex(0)

    def count(self):
        return len(self.items)

    def currentIndex(self):
        return self._current

    def currentData(self):
        return self.items[self._current][1] if self._current >= 0 else None

    def itemData(self, index):
        return self.items[index][1]

    def clear(self):
        """Drop every item so the selector can be refilled.

        Used when the workspace changes and the provider list is rebuilt.
        """
        if self.popup is not None:
            self.popup.close()
            self.popup = None
        self.items.clear()
        self._current = -1
        self._icon = ""
        self.setText("")
        self.setToolTip("")
        self.setAccessibleDescription("")
        self.updateGeometry()
        self.update()

    def setCurrentIndex(self, index):
        if not 0 <= index < len(self.items) or index == self._current:
            return
        self._current = index
        title, _data, description, icon, short = self.items[index]
        self._icon = icon
        self.setText(short)
        self._update_selection_tip()
        self.updateGeometry()
        self.update()
        self.currentIndexChanged.emit(index)

    def _sync_selector_height(self):
        """Keep fixed height aligned with the current compact/flat pill design height."""
        flat = bool(self.property("composerFlat") or getattr(self, "_composer_pill", False))
        design_height = FLAT_PILL_HEIGHT if flat else (32 if self.compact else 30)
        self.setProperty("_typographyControlHeight", design_height)
        self.setFixedHeight(typography.ui_px(design_height))

    def set_compact(self, compact):
        """Change presentation without changing selection or popup behavior."""
        compact = bool(compact)
        if compact == self.compact:
            return
        self.compact = compact
        self._sync_selector_height()
        self._update_selection_tip()
        self.updateGeometry()
        self.update()

    def _update_selection_tip(self):
        """悬停提示只说这个胶囊**干什么**，不把当前值拼进去。

        拼值的那版是「更改模型：DeepSeek-V4.1-Flash · Max」——图标态下锚点只有
        32px，气泡却有一整行那么长，被窗口左边缘一夹就横贯整张输入卡（用户截图
        反馈"悬浮窗口太长了"）。当前值仍在 `accessibleDescription` 里，读屏照拿。
        """
        self.setToolTip(self.hover_tip)
        self.setAccessibleDescription(self.text())

    def sizeHint(self):
        if self.compact:
            flat = bool(self.property("composerFlat") or getattr(self, "_composer_pill", False))
            return QSize(ui_px(32), ui_px(FLAT_PILL_HEIGHT if flat else 32))
        return self.expanded_size_hint()

    def expanded_size_hint(self):
        """Measure labels independently of the current responsive state."""
        if self.property("composerFlat"):
            # 宽度用实际绘制字体（12.5px）计算，并按与上下文胶囊相同的 8px 对称留白。
            font = ui_font(12.5, 500)
            text = math.ceil(QFontMetricsF(font).horizontalAdvance(self.text()))
            pad = ui_px(FLAT_SELECTOR_PAD)
            icon_sz = ui_px(FLAT_SELECTOR_ICON)
            icon = icon_sz + ui_px(FLAT_SELECTOR_ICON_GAP) if self._icon else 0
            if self.property("composerSuffix"):
                # 能力档位是模型名后的灰色后缀：不画箭头，左右留白对称。
                extra = pad * 2
                minimum = ui_px(52)
            elif self.property("hideArrow"):
                extra = pad * 2 + icon
                minimum = ui_px(78)
            else:
                extra = pad * 2 + icon + ui_px(FLAT_SELECTOR_ARROW)
                minimum = ui_px(78)
            return QSize(min(ui_px(300), max(minimum, text + extra)), ui_px(FLAT_PILL_HEIGHT))
        # 带图标时左侧要多留图标与间距；箭头那侧本来就含在余量里。
        label_font = ui_font(14, 500)
        text = math.ceil(QFontMetricsF(label_font).horizontalAdvance(self.text()))
        extra = ui_px(66 if self._icon else 44)
        return QSize(min(ui_px(300), max(ui_px(85), text + extra)), ui_px(30))

    @Property(float)
    def arrowAngle(self):
        return self._chevron.angle

    def _set_popup_open(self, is_open):
        self._chevron.set_open(is_open)

    def paintEvent(self, event):
        """Selectors share the editing surface semantic palette."""
        self._paint_selector(event)

    def _paint_selector(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            flat = bool(self.property("composerFlat"))
            suffix = bool(self.property("composerSuffix"))
            hover = self.hover_is_visible()
            active = hover or self.paints_keyboard_focus() or self.popup is not None
            if not flat:
                paint_lens(painter, self.rect(), 8, strength=1.08 if hover else .94,
                           hover=self.paints_keyboard_focus())
            elif active:
                # 与上下文用量胶囊、模型选择器共用同一款 28px 紧凑圆角胶囊悬停底色。
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("composer_hover", theme.token("hover")))
                area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
                painter.drawRoundedRect(area, area.height() / 2.0, area.height() / 2.0)
            # 带图标的选择器（权限档位）只在「完全访问权限」档走强调色，与弹层规则一致；
            # 其余档位普通黑，避免用户误以为橙=选中态。
            # 计划模式禁用切换仅锁定操作，当前权限档位的强调色仍需保留。
            accent = self.currentData() == "bypassPermissions"
            hide_arrow = bool(self.property("hideArrow"))
            label_font = ui_font(12.5 if flat else 14, 500)
            painter.setFont(label_font)
            metrics = QFontMetricsF(label_font)
            if accent:
                ink = theme.color(theme.accent())
            elif suffix or self.property("mutedLabel"):
                ink = theme.token_color("ink_soft" if active else "muted")
            else:
                ink = theme.token_color("ink" if self.isEnabled() else "muted")
            painter.setPen(ink)

            icon_sz = ui_px(FLAT_SELECTOR_ICON)
            if self.compact:
                if self._icon:
                    painter.drawPixmap((self.width() - icon_sz) // 2,
                                       (self.height() - icon_sz) // 2,
                                       permission_icon(self._icon, ink.name(), icon_sz,
                                                       dpr=self.devicePixelRatioF()))
                return

            pad = ui_px(FLAT_SELECTOR_PAD)
            icon_space = icon_sz + ui_px(FLAT_SELECTOR_ICON_GAP) if self._icon else 0
            arrow_space = 0 if (suffix or hide_arrow) else ui_px(FLAT_SELECTOR_ARROW)
            if flat:
                # 先在可用的文字宽度里做省略，再把「图标 + 文字」这个整体
                # 放进胶囊中央。短标签（如「均匀」）不会再被挤到左边。
                available = self.width() - pad * 2 - icon_space - arrow_space
                text = elide(self.text(), label_font, available)
                shown = metrics.horizontalAdvance(text)
                if suffix:
                    if self._icon:
                        group = icon_space + shown
                        icon_left = max(pad, round((self.width() - group) / 2))
                        text_left = icon_left + icon_space
                    else:
                        icon_left = text_left = max(pad, round((self.width() - shown) / 2))
                    text_width = self.width() - text_left
                elif hide_arrow:
                    group = icon_space + shown
                    icon_left = max(pad, round((self.width() - group) / 2))
                    text_left = icon_left + icon_space
                    text_width = self.width() - text_left
                else:
                    icon_left = pad
                    text_left = icon_left + icon_space
                    text_width = self.width() - text_left - pad - arrow_space
            else:
                left = ui_px(4 if suffix else 6)
                icon_left = left
                if self._icon:
                    left += ui_px(22)
                trailing = ui_px(4 if suffix else 6 if hide_arrow else 22)
                text_left = left
                text_width = self.width() - left - trailing
                text = elide(self.text(), label_font, text_width)
            if self._icon:
                painter.drawPixmap(icon_left, (self.height() - icon_sz) // 2,
                                   permission_icon(self._icon,
                                                   theme.accent() if accent else theme.token("muted"),
                                                   icon_sz, dpr=self.devicePixelRatioF()))
            typography.draw_text_centred(painter, QRectF(text_left, 0, max(1, text_width), self.height()), text)
            if suffix or hide_arrow:
                return
            x = self.width() - pad - 4.5 * typography.ui_scale() if flat else self.width() - ui_px(13)
            y = self.height() / 2
            from codepulse.desktop.theme.desktop_ui import draw_chevron

            draw_chevron(painter, QPointF(x, y), size=2.8 if flat else 3.2,
                         color=theme.token_color("faint"), direction="down",
                         angle=self._chevron.angle)

    def _create_popup(self):
        return GlassChoicePopup(self)

    def showPopup(self):
        if not self.isEnabled() or not self.items:
            return
        if self.popup is not None:
            self.popup.close()
            return
        self.popup = self._create_popup()
        anchor = self.mapToGlobal(QPoint(0, 0))
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            x = anchor.x() if self.heading == "工具权限" else anchor.x()+self.width()-self.popup.width()
            x = max(available.left()+8, min(x, available.right()-self.popup.width()-8))
            y = anchor.y()-self.popup.height()-8
            if y < available.top()+8:
                y = anchor.y()+self.height()+8
            y = max(available.top()+8, min(y, available.bottom()-self.popup.height()-8))
        else:
            x = anchor.x() if self.heading == "工具权限" else anchor.x()+self.width()-self.popup.width()
            y = anchor.y()-self.popup.height()-8
        self.popup.move(x, y)
        self.popup.show()
        self._set_popup_open(True)

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.showPopup()
        else:
            super().keyPressEvent(event)

    def event(self, event):
        handled = super().event(event)
        if event.type() == QEvent.Type.DynamicPropertyChange and bytes(event.propertyName()) == b"composerFlat":
            self._sync_selector_height()
            self.updateGeometry()
        return handled

    def changeEvent(self, event):
        if not self.isEnabled() and self.popup is not None:
            self.popup.close()
        super().changeEvent(event)


class EditNoticeBar(QFrame):
    """输入卡上方的独立「编辑消息」提示条：白底圆角条 + 提示文案 + 描边取消按钮。"""

    _FULL_TEXT = "正在编辑此条消息（发送后将从此处重新生成）"
    _SHORT_TEXT = "正在编辑此条消息"

    def __init__(self, *, on_cancel, parent=None):
        super().__init__(parent)
        self.setObjectName("editNotice")
        set_ui_height(self, 36)

        row = QHBoxLayout(self)
        row.setContentsMargins(ui_px(14), 0, ui_px(6), 0)
        row.setSpacing(ui_px(8))

        self.title_label = centered_label(self._FULL_TEXT, "editNoticeTitle")
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(self.title_label, 1)

        self.cancel_button = LiquidButton("取消", self)
        self.cancel_button.setObjectName("cancelEdit")
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self.cancel_button, 24)
        self.cancel_button.setToolTip("取消编辑 · Esc")
        self.cancel_button.clicked.connect(on_cancel)
        row.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.sync_theme()

    def _sync_text(self):
        avail = self.title_label.width()
        if avail <= 0:
            self.title_label.setText(self._FULL_TEXT)
            return
        fm = QFontMetricsF(self.title_label.font())
        if fm.horizontalAdvance(self._FULL_TEXT) <= avail:
            self.title_label.setText(self._FULL_TEXT)
        elif fm.horizontalAdvance(self._SHORT_TEXT) <= avail:
            self.title_label.setText(self._SHORT_TEXT)
        else:
            self.title_label.setText(fm.elidedText(self._SHORT_TEXT, Qt.TextElideMode.ElideRight, max(24, avail)))

    def sync_theme(self):
        theme.style_widget(
            self.title_label,
            "QLabel#editNoticeTitle { color: @muted; font-size: 13px; font-weight: 400;"
            " border: none; background: transparent; }",
        )
        theme.style_widget(
            self.cancel_button,
            "QPushButton#cancelEdit { background: transparent; border: none;"
            " font-size: 12px; padding: 0 11px; }",
        )
        self._sync_text()
        self.cancel_button.update()
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_text()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if not theme.paint_animation_surface(self, painter, self.rect(), ui_px(12)):
                border = "border_strong" if theme.is_dark() else "border"
                theme.paint_surface(painter, self.rect(), ui_px(12), fill="sheet", border=border)
