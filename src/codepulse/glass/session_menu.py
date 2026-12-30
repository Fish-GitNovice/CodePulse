"""Session history menu actions and popup."""
from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QCursor, QFontMetricsF, QIcon, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_popup import popup_font, POPUP_MARGIN
from codepulse.desktop.theme.desktop_typography import control_font
from .surface import label

from .control_panels import GlassPopup
from .add_menu import GlassAddPopup


_SESSION_MENU_ICONS: dict[str, str] = {
    "pin": (
        '<path d="M12 17v5"/>'
        '<path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/>'
    ),
    "unpin": (
        '<path d="M12 17v5"/>'
        '<path d="M15 9.34V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H7.89"/>'
        '<path d="m2 2 20 20"/>'
        '<path d="M9 9v1.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h11"/>'
    ),
    "rename": (
        '<path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"/>'
        '<path d="m15 5 4 4"/>'
    ),
    "export": (
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>'
        '<polyline points="17 8 12 3 7 8"/>'
        '<line x1="12" y1="3" x2="12" y2="15"/>'
    ),
    "trash": (
        '<path d="M3 6h18"/>'
        '<path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/>'
        '<path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/>'
        '<line x1="10" y1="11" x2="10" y2="17"/>'
        '<line x1="14" y1="11" x2="14" y2="17"/>'
    ),
    "folder": (
        '<path d="M3.25 7.5A2.25 2.25 0 0 1 5.5 5.25h3.35a1.8 1.8 0 0 1 1.44.72l.82 1.08'
        'h7.39a2.25 2.25 0 0 1 2.25 2.25V17.5a2.25 2.25 0 0 1-2.25 2.25h-13'
        'A2.25 2.25 0 0 1 3.25 17.5Z" fill="currentColor" fill-opacity=".08"/>'
        '<path d="M3.5 9.6h17"/>'
    ),
    "remove": (
        '<path d="M18 6 6 18"/>'
        '<path d="m6 6 12 12"/>'
    ),
}


class _SessionMenuRule(QWidget):
    """会话/文件菜单分组细线：绘制 1 物理像素分隔线，避免多段 spacer 拉开过大空隙。"""

    def __init__(self, parent=None, *, compact: bool = False):
        super().__init__(parent)
        self._compact = compact
        set_ui_height(self, 7 if compact else 11)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        from codepulse.desktop.theme.desktop_ui import draw_hairline

        inset = ui_px(6) if self._compact else ui_px(4)
        with QPainter(self) as painter:
            draw_hairline(
                painter,
                float(inset),
                self.height() / 2.0,
                max(float(inset + 1), float(self.width() - inset)),
                color=theme.token("divider"),
            )


class MenuRow(QPushButton):
    """事件驱动自绘菜单行：统一绘制悬停胶囊、主题感知矢量图标、居中文本与对勾。

    不依赖 QSS `:hover`：Windows 150% DPI 与 `Qt::Popup` 下 QSS `:hover` 易因
    Enter 丢失或分数像素边界错位而无响应；这里由显式 `_hovered` 与父弹层的
    `_sync_hover_at` 共同驱动重绘，并支持 `icon_name`（随主题与悬停变色）及
    外部传入的 `QIcon`。
    """

    def __init__(self, text="", parent=None, *, subtitle="", compact: bool = False,
                 icon_name: str = ""):
        self._title = str(text)
        self._subtitle = str(subtitle or "")
        self._compact = bool(compact)
        self._icon_name = str(icon_name or "")
        self._hovered = False
        super().__init__(self._title, parent)
        self.setProperty("keyboardFocus", False)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)

    def text(self):
        return self._title

    def setText(self, text):
        self._title = str(text)
        super().setText(self._title)
        self.update()

    def set_subtitle(self, subtitle):
        self._subtitle = str(subtitle or "")
        self.update()

    def set_icon_name(self, icon_name: str):
        self._icon_name = str(icon_name or "")
        self.update()

    def has_visual_icon(self) -> bool:
        return bool(self._icon_name and self._icon_name in _SESSION_MENU_ICONS) or not self.icon().isNull()

    def set_hovered(self, hovered: bool):
        want = bool(hovered) and self.isEnabled()
        if self._hovered != want:
            self._hovered = want
            self.update()

    def _notify_parent_hover(self, entering: bool):
        parent = self.parentWidget()
        if parent is None:
            return
        if entering:
            clear = getattr(parent, "_clear_keyboard_focus", None)
            if callable(clear):
                clear()
            setter = getattr(parent, "_set_hovered_row", None)
            if callable(setter):
                setter(self if self.isEnabled() else None)
                return
            self.set_hovered(True)
        else:
            setter = getattr(parent, "_on_row_left", None)
            if callable(setter):
                setter(self)
                return
            self.set_hovered(False)

    def enterEvent(self, event):
        self._notify_parent_hover(True)
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self._notify_parent_hover(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._notify_parent_hover(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._notify_parent_hover(True)
        elif kind == QEvent.Type.HoverLeave:
            self._notify_parent_hover(False)
        elif kind == QEvent.Type.WindowDeactivate or (kind == QEvent.Type.EnabledChange and not self.isEnabled()):
            self.set_hovered(False)
        return super().event(event)

    def paintEvent(self, event):
        from codepulse.desktop.theme import svg_icon

        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            enabled = self.isEnabled()
            danger = bool(self.property("danger"))
            kb_focus = bool(self.property("keyboardFocus")) and self.hasFocus()
            active = enabled and (self._hovered or kb_focus or self.isDown())
            pressed = enabled and self.isDown()
            dark = theme.is_dark()

            pill = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
            radius = float(ui_px(7 if self._compact else 8))
            if active:
                if danger:
                    fill = QColor(theme.token_color("danger_soft"))
                    if pressed:
                        fill.setAlpha(min(255, int(fill.alpha() * 1.35) + 12))
                    border = QColor(theme.token_color("danger_ink"))
                    border.setAlpha(42 if dark else 26)
                else:
                    if pressed:
                        fill = theme.token_color("selected")
                    else:
                        fill = theme.token_color("hover")
                    border = theme.token_color("border") if dark else QColor(0, 0, 0, 6)
                theme.paint_surface(painter, pill, radius, fill=fill, border=border)

            parent = self.parentWidget()
            has_icon_col = bool(
                parent is not None
                and getattr(parent, "_has_icon_column", None) is not None
                and parent._has_icon_column()
            )
            pad_x = float(ui_px(8 if self._compact else 11))
            icon_sz = ui_px(14 if self._compact else 16)
            icon_gap = float(ui_px(7 if self._compact else 9))

            if self.has_visual_icon():
                ix = round(pad_x)
                iy = round((self.height() - icon_sz) / 2.0)
                if self._icon_name and self._icon_name in _SESSION_MENU_ICONS:
                    if not enabled:
                        icon_color = theme.token("faint")
                    elif danger:
                        icon_color = theme.token("danger_ink")
                    elif active:
                        icon_color = theme.token("ink")
                    else:
                        icon_color = theme.token("muted")
                    pm = svg_icon.svg_pixmap(
                        _SESSION_MENU_ICONS[self._icon_name],
                        icon_color,
                        dpr=self.devicePixelRatioF(),
                        width=icon_sz,
                        height=icon_sz,
                    )
                    painter.drawPixmap(ix, iy, pm)
                else:
                    mode = QIcon.Mode.Normal if enabled else QIcon.Mode.Disabled
                    self.icon().paint(painter, QRect(ix, iy, icon_sz, icon_sz), Qt.AlignmentFlag.AlignCenter, mode)

            left = pad_x + (float(icon_sz) + icon_gap if has_icon_col else 0.0)
            right_pad = float(ui_px(22 if self._compact else 26)) if self.isCheckable() else float(ui_px(6 if self._compact else 11))
            width = max(1.0, float(self.width()) - left - right_pad)

            if not enabled:
                title_color = theme.token_color("faint")
            elif danger:
                title_color = theme.token_color("danger_ink")
            else:
                title_color = theme.token_color("ink")

            painter.setFont(self.font())
            painter.setPen(title_color)
            title_elided = QFontMetricsF(self.font()).elidedText(
                self._title, Qt.TextElideMode.ElideRight, width
            )
            if self._subtitle:
                sub_color = theme.token_color("muted" if enabled else "faint")
                typography.draw_text_centred(
                    painter,
                    QRectF(left, float(ui_px(4)), width, float(ui_px(19))),
                    title_elided,
                )
                sub_font = control_font(11)
                painter.setFont(sub_font)
                painter.setPen(sub_color)
                sub_elided = QFontMetricsF(sub_font).elidedText(
                    self._subtitle, Qt.TextElideMode.ElideRight, width
                )
                typography.draw_text_centred(
                    painter,
                    QRectF(left, float(ui_px(22)), width, float(ui_px(16))),
                    sub_elided,
                )
            else:
                typography.draw_text_centred(
                    painter,
                    QRectF(left, 0.0, width, float(self.height())),
                    title_elided,
                )

            if not self.isChecked():
                return
            pen = QPen(theme.token_color("ink" if active else "ink_soft"), 1.8 if self._compact else 1.7)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            right = self.width() - (ui_px(9) if self._compact else 13)
            middle = self.height() / 2.0
            path = QPainterPath()
            path.moveTo(right - 9.5, middle + .4)
            path.lineTo(right - 6.4, middle + 3.5)
            path.lineTo(right - 1.2, middle - 3.2)
            painter.drawPath(path)


class GlassSessionPopup(GlassAddPopup):
    # 灰底（行的悬停/焦点底色）要"比白卡小一圈"才好看：34 高 + 6px 内缩时灰块几乎
    # 糊满整张白卡，用户连提两次「灰底可以小点」。行高 28、四周留白 10px——灰块
    # 明显缩进白卡内沿，白边读起来像画框，文字上下仍各有 7px 余量不至于挤。
    # 紧凑模式（compact=True）则对齐「自定义显示项」卡片：12px 圆角、5/6px 边缘留白、
    # 26px 行高、6px 行圆角与 1px 行距。
    ROW_HEIGHT = 32
    COMPACT_ROW_HEIGHT = 25
    INSET = 8
    COMPACT_INSET = 4

    @staticmethod
    def _fit_width(actions, *, compact: bool) -> int:
        row_size = 13 if compact else 14
        row_metrics = QFontMetricsF(popup_font(row_size, 500, scaled=False))
        info_metrics = QFontMetricsF(popup_font(12 if compact else 13, 400, scaled=False))
        sub_metrics = QFontMetricsF(popup_font(11, 400, scaled=False))
        widest = 0.0
        has_icon = False
        has_check = False
        for entry in actions:
            if isinstance(entry, dict):
                title = str(entry.get('title', '') or '')
                if entry.get('info'):
                    widest = max(widest, info_metrics.horizontalAdvance(title))
                else:
                    row_w = row_metrics.horizontalAdvance(title)
                    sub = str(entry.get('subtitle', '') or '')
                    if sub:
                        row_w = max(row_w, sub_metrics.horizontalAdvance(sub))
                    widest = max(widest, row_w)
                    has_icon = has_icon or (entry.get('icon') is not None) or bool(entry.get('icon_name'))
                    has_check = has_check or (entry.get('checked') is not None)
            else:
                title, _ = entry
                if title is not None:
                    widest = max(widest, row_metrics.horizontalAdvance(str(title)))
        h_inset = GlassSessionPopup.COMPACT_INSET if compact else GlassSessionPopup.INSET
        row_pad = 8 if compact else 11
        icon_extra = (21 if compact else 25) if has_icon else 0
        check_extra = (22 if compact else 26) if has_check else 10
        needed = 2 * h_inset + 2 * row_pad + icon_extra + widest + check_extra
        floor, ceil_w = (116, 216) if compact else (176, 248)
        return int(max(floor, min(ceil_w, math.ceil(needed))))

    def __init__(self, owner, actions, width: int | None = 216, *, compact: bool = False):
        """`actions` 每项三种写法：

        * `(标题, 回调)`——最常用，`(None, None)` 是分隔线；
        * 字典——`title` + 可选 `callback` / `icon` / `icon_name` / `enabled` / `checked` / `info`，
          文件预览那种"带图标、有禁用项、有勾选态、还有一行只读信息"的菜单用；
        * 两种可以混着写。
        """
        GlassPopup.__init__(self, owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self._compact = compact
        self._hovered_row: MenuRow | None = None
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        if compact:
            self.corner_radius = 12
        if width is None:
            card_w = self._fit_width(actions, compact=compact)
            self.setFixedWidth(ui_px(card_w) + 2 * POPUP_MARGIN)
        else:
            self.setFixedWidth(ui_px(width))
        layout = QVBoxLayout(self)
        h_inset = POPUP_MARGIN + ui_px(self.COMPACT_INSET if compact else self.INSET)
        v_inset = POPUP_MARGIN + ui_px(self.COMPACT_INSET if compact else self.INSET)
        layout.setContentsMargins(h_inset, v_inset, h_inset, v_inset)
        layout.setSpacing(1 if compact else 2)
        self.rows = []
        for entry in actions:
            if isinstance(entry, dict):
                self._add_entry(layout, entry)
                continue
            title, callback = entry
            if title is None:
                self._add_rule(layout)
                continue
            self._add_row(layout, title, callback)
        self.adjustSize()

    def _has_icon_column(self) -> bool:
        return any(row.has_visual_icon() for row in self.rows)

    def _add_rule(self, layout):
        """分组细线：用单行自绘 1 物理像素 hairline，保持紧凑分组节奏。"""
        layout.addWidget(_SessionMenuRule(self, compact=self._compact))

    def _add_entry(self, layout, entry):
        if entry.get('info'):
            info = label(entry['title'], 'muted')
            if self._compact:
                set_ui_height(info, 20)
                info.setContentsMargins(ui_px(9), 0, ui_px(9), 0)
                info.setFont(control_font(12))
                theme.style_widget(info, "color:@muted; font-size:12px; font-weight:400;")
            else:
                set_ui_height(info, 24)
                info.setContentsMargins(12, 0, 12, 0)
                theme.style_widget(info, "color:@muted; font-size:13px;")
            layout.addWidget(info)
            return
        self._add_row(layout, entry['title'], entry.get('callback'), icon=entry.get('icon'),
                      icon_name=entry.get('icon_name', ''),
                      enabled=entry.get('enabled', True), checked=entry.get('checked'),
                      danger=entry.get('danger', False), subtitle=entry.get('subtitle', ''))

    def _add_row(self, layout, title, callback, icon=None, icon_name="", enabled=True, checked=None,
                 danger=False, subtitle=""):
        compact = getattr(self, "_compact", False) and not subtitle
        row = MenuRow(title, self, subtitle=subtitle, compact=compact, icon_name=icon_name)
        set_ui_height(row, (40 if getattr(self, "_compact", False) else 44) if subtitle else (self.COMPACT_ROW_HEIGHT if compact else self.ROW_HEIGHT))
        row.setFont(control_font(13 if compact else 14))
        row.setCursor(Qt.CursorShape.PointingHandCursor)
        # 自绘外观，但保留透明样式与字号声明以便 TypographyController 跟随缩放。
        font_px = 13 if compact else 14
        style = (
            f"QPushButton {{ background: transparent; border: none; padding: 0; font-size:{font_px}px; font-weight:500; }}\n"
        )
        if danger:
            row.setProperty("danger", True)
        theme.style_widget(row, style)
        if icon is not None:
            row.setIcon(icon)
            row.setIconSize(QSize(14, 14) if compact else QSize(16, 16))
        if checked is not None:
            row.setCheckable(True)
            row.setChecked(bool(checked))
        row.setEnabled(bool(enabled))
        if callback is not None:
            row.clicked.connect(lambda _checked=False, fn=callback: self.choose(fn))
        layout.addWidget(row)
        self.rows.append(row)
        return row

    def _row_at_local(self, pos: QPoint) -> MenuRow | None:
        """按局部坐标定位当前应点亮的可用菜单行，兼容 150% DPI 分数边界。"""
        for row in self.rows:
            if not row.isVisible() or not row.isEnabled():
                continue
            if row.geometry().contains(pos):
                return row
        # 150% PassThrough 下边缘 1px 可能因物理像素舍入落到父容器上：
        # 只要仍在行水平范围内且紧贴某可用行上下 1px，就归属到该行。
        for row in self.rows:
            if not row.isVisible() or not row.isEnabled():
                continue
            g = row.geometry()
            if g.left() <= pos.x() <= g.right() and (g.top() - 1) <= pos.y() <= (g.bottom() + 1):
                return row
        return None

    def _set_hovered_row(self, row: MenuRow | None) -> None:
        if row is not None and (not row.isVisible() or not row.isEnabled()):
            row = None
        if row is not None:
            self._clear_keyboard_focus()
        if self._hovered_row is not row:
            prev = self._hovered_row
            self._hovered_row = row
            if prev is not None:
                prev.set_hovered(False)
            if row is not None:
                row.set_hovered(True)
        want_cursor = Qt.CursorShape.PointingHandCursor if row is not None else Qt.CursorShape.ArrowCursor
        if self.cursor().shape() != want_cursor:
            self.setCursor(want_cursor)

    def _on_row_left(self, row: MenuRow) -> None:
        local = self.mapFromGlobal(QCursor.pos())
        if self.rect().contains(local):
            target = self._row_at_local(local)
            if target is not None:
                self._set_hovered_row(target)
                return
        if self._hovered_row is row:
            self._set_hovered_row(None)

    def _sync_hover_at(self, local_pos: QPoint) -> None:
        self._set_hovered_row(self._row_at_local(local_pos))

    def mouseMoveEvent(self, event):
        self._sync_hover_at(event.position().toPoint())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            row = self._row_at_local(event.position().toPoint())
            if row is not None and row.isEnabled():
                row.click()
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        self._set_hovered_row(None)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hovered_row(None)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._sync_hover_at(event.position().toPoint())
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self._set_hovered_row(None)
        return super().event(event)

    def _sync_keyboard_focus(self):
        active = bool(getattr(self, "keyboard_focus", False))
        for row in self.rows:
            want = active and row.hasFocus()
            if bool(row.property("keyboardFocus")) != want:
                row.setProperty("keyboardFocus", want)
                row.update()

    def _clear_keyboard_focus(self):
        if getattr(self, "keyboard_focus", False):
            self.keyboard_focus = False
            self._sync_keyboard_focus()

    def showEvent(self, event):
        self._set_hovered_row(None)
        super().showEvent(event)
        self._sync_keyboard_focus()

    def keyPressEvent(self, event):
        super().keyPressEvent(event)
        if getattr(self, "keyboard_focus", False):
            self._set_hovered_row(None)
        self._sync_keyboard_focus()

    def closeEvent(self, event):
        # 顶栏菜单的锚点状态记在窗口上（`_topbar_menu` 每次重新登记），收起时
        # 一并清掉——留着已销毁的包装对象会让锚点永远开不出菜单。
        parent = self.parentWidget()
        owner = parent.window() if parent is not None else None
        try:
            if owner is not None and getattr(owner, "_topbar_popup", None) is self:
                owner._topbar_popup = None
        except RuntimeError:      # 窗口已经销毁，没有残留可清
            pass
        super().closeEvent(event)
