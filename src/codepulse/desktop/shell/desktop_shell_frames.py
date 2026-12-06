"""Standalone window shell frames, overlay borders, and popup cascade guards."""
from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QMargins, QObject, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from codepulse.desktop.chat.desktop_chat import editors_with_selection, open_text_context_popup
from codepulse.desktop.shell.desktop_window_shape import (
    MAIN_PANEL_MARGIN,
    MAIN_PANEL_RADIUS,
    inset_outside_corners,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.glass import GlassAddRow


class _AddCascadeClickGuard(QObject):
    """「添加」父卡与技能/连接器子卡是两张 Qt::Popup：子卡抓着鼠标 grab 时，
    落在父卡里的按压会被 Qt 当成"点外部"把**整条弹层链**收掉——2026-11-20
    用户录屏里"子卡开着，点一下就全没了"就是它。

    这道应用级过滤器把那一下截住：按压落在父卡窗口里时直接吞掉原生事件
    （Qt 的 popup 关闭逻辑根本不跑），等松开时把点击转交给父卡那一行自己——
    行为与参考模板一致：**点弹窗内部永不收起**；点动作行走动作，点子卡行
    重新拉起子卡，点空白留着菜单。

    只认"父卡+子卡都在、且活跃弹层是子卡"的状态：其他弹层组合（单弹层、
    顶栏菜单）不经过这里，行为照旧。
    """

    _PRESS_TYPES = (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)

    def __init__(self, window):
        super().__init__(window)
        self._window = window
        self._pressed_row = None
        self._installed = False

    def attach(self):
        if self._installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._installed = True

    def detach(self):
        if not self._installed:
            return
        self._installed = False
        self._pressed_row = None
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    @staticmethod
    def _inside(widget, ancestor):
        while widget is not None:
            if widget is ancestor:
                return True
            widget = widget.parentWidget()
        return False

    def eventFilter(self, watched, event):
        etype = event.type()
        window = self._window
        menu, panel = window._add_menu, window._add_panel
        if menu is None or panel is None:
            self._pressed_row = None
            return False
        if QApplication.activePopupWidget() is not panel:
            return False
        if etype in (QEvent.Type.MouseMove, QEvent.Type.HoverMove, QEvent.Type.Leave):
            sync = getattr(menu, "sync_hover", None)
            if callable(sync):
                sync()
            return False
        if etype not in (self._PRESS_TYPES[0], self._PRESS_TYPES[1],
                         QEvent.Type.MouseButtonRelease):
            return False
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        target = QApplication.widgetAt(event.globalPosition().toPoint())
        if not self._inside(target, menu):
            # 松开前拖出了父卡：这次点击作废，交回 Qt（父卡仍在，子卡仍在）。
            if etype == QEvent.Type.MouseButtonRelease:
                self._pressed_row = None
            return False
        if etype == QEvent.Type.MouseButtonRelease:
            row, self._pressed_row = self._pressed_row, None
            if row is not None and row.isVisible():
                row.click()
            return True
        # 按压落在父卡里：吞掉，不让 Qt 走"点外部全收"。
        if getattr(menu, "keyboard_focus", False):
            menu.keyboard_focus = False
            sync = getattr(menu, "sync_hover", None)
            if callable(sync):
                sync()
        self._pressed_row = target if isinstance(target, GlassAddRow) else None
        return True


class MainPanelShell(QWidget):
    """Outer shell framing the rounded main canvas card."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._sidebar = None
        if parent is not None:
            parent.installEventFilter(self)

    def bind_sidebar(self, sidebar):
        self._sidebar = sidebar
        if sidebar is not None:
            sidebar.installEventFilter(self)
        self.sync_margins()

    def sync_margins(self):
        layout = self.layout()
        window = self.window()
        if layout is None or window is None:
            return
        sidebar = self._sidebar or getattr(window, "navigation_sidebar", None)
        sidebar_visible = sidebar is not None and not sidebar.isHidden()
        left = 0 if sidebar_visible else MAIN_PANEL_MARGIN
        margins = (left, 0, MAIN_PANEL_MARGIN, MAIN_PANEL_MARGIN)
        if layout.getContentsMargins() != margins:
            layout.setContentsMargins(*margins)
            self.update()

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self._sidebar and kind in (QEvent.Type.Show, QEvent.Type.Hide):
            self.sync_margins()
        elif watched is self.parentWidget() and kind in (QEvent.Type.WindowStateChange, QEvent.Type.Show):
            self.sync_margins()
        return super().eventFilter(watched, event)

    def paintEvent(self, event):
        from codepulse.glass.surface import _EFFECTS_LIGHT_HEADER_VEIL, window_corner_radius, window_surface_path
        window = self.window()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            surface = window_surface_path(self)
            has_wallpaper = False
            try:
                has_wallpaper = not window._background_pixmap.isNull()
            except (AttributeError, RuntimeError):
                has_wallpaper = False
            if has_wallpaper:
                painter.save()
                painter.setClipRect(event.rect())
                painter.setClipPath(surface, Qt.ClipOperation.IntersectClip)
                origin = self.mapTo(window, QPoint(0, 0))
                painter.translate(-origin.x(), -origin.y())
                window._paint_background_image(
                    painter, soft=not getattr(window, "_wallpaper_effects_active", False))
                painter.restore()
                if getattr(window, "_wallpaper_effects_active", False):
                    if not theme.is_dark():
                        from codepulse.desktop.shell.desktop_shell import WORKSPACE_HEADER_HEIGHT
                        topbar = getattr(window, "topbar", None)
                        header_h = topbar.height() if topbar is not None else WORKSPACE_HEADER_HEIGHT
                        painter.save()
                        painter.setClipRect(event.rect())
                        painter.setClipPath(surface, Qt.ClipOperation.IntersectClip)
                        painter.fillRect(QRectF(0, 0, self.width(), header_h), QColor(*_EFFECTS_LIGHT_HEADER_VEIL))
                        painter.restore()
                else:
                    veil = QColor(theme.token("canvas_shell"))
                    veil.setAlpha(246 if theme.is_dark() else 242)
                    painter.save()
                    painter.setClipRect(event.rect())
                    painter.fillPath(surface, veil)
                    painter.restore()
                return
            painter.setClipRect(event.rect())
            painter.fillPath(surface, theme.token_color("canvas_shell"))


class MainPanelFrame(QWidget):
    """Overlay clipping the 4 corners and stroking the 1px rounded border of `main_card`."""

    def __init__(self, panel):
        super().__init__(panel)
        self.setObjectName("mainPanelFrame")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._sync_key = None
        self._frame_path_cache = None
        self._solid_frame_pixmap_cache = None
        panel.installEventFilter(self)
        window = panel.window()
        if window is not None and window is not panel:
            window.installEventFilter(self)
        self.sync()

    def sync(self):
        panel = self.parentWidget()
        if panel is None:
            return
        bounds = panel.rect()
        w, h = bounds.width(), bounds.height()
        corner = min(w, h, math.ceil(MAIN_PANEL_RADIUS) + 2) if (w > 0 and h > 0) else 0
        key = (w, h, corner)
        if key == self._sync_key:
            return
        self._sync_key = key
        self.setGeometry(bounds)
        if w > 0 and h > 0:
            edge = 2
            region = QRegion(0, 0, w, edge)
            region = region.united(QRegion(0, max(0, h - edge), w, edge))
            region = region.united(QRegion(0, 0, edge, h))
            region = region.united(QRegion(max(0, w - edge), 0, edge, h))
            for x in (0, max(0, w - corner)):
                for y in (0, max(0, h - corner)):
                    region = region.united(QRegion(x, y, corner, corner))
            self.setMask(region)
        if not self.isHidden():
            self.raise_()
            self.update()

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self.parentWidget():
            if kind in (QEvent.Type.Resize, QEvent.Type.Show,
                        QEvent.Type.DevicePixelRatioChange, QEvent.Type.PaletteChange):
                self.sync()
            elif kind == QEvent.Type.ChildAdded:
                QTimer.singleShot(0, self, self.sync)
        elif watched is self.window() and kind == QEvent.Type.WindowStateChange:
            self.sync()
        return False

    def _frame_paths(self, radius: float, scale: float):
        from codepulse.desktop.shell.desktop_window_shape import (
            WINDOW_BORDER_THICKNESS,
            snap_inside_frame,
            window_edge_path,
        )
        key = (self.width(), self.height(), radius, scale)
        cached = self._frame_path_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        bounds = self.rect()
        corners = inset_outside_corners(bounds, radius, ratio=scale)
        frame = snap_inside_frame(QRectF(bounds), scale)
        r = min(float(radius), frame.width() / 2, frame.height() / 2)
        edge_ring = window_edge_path(frame, r, WINDOW_BORDER_THICKNESS, scale) if r > 0 else None
        paths = (corners, edge_ring)
        self._frame_path_cache = (key, paths)
        return paths

    def _stroke_straight_edges(self, painter, border, inset: float = 0.0) -> None:
        """四条直边各占一格**物理**像素，整格落在控件最外一圈。

        以前直边按逻辑 1px 铺：200% 屏上是 2 根，150% 上是 1.5 根，而圆角环
        （`window_edge_path`）一直按物理像素算——同一条轮廓走到弧线结束处突然
        收细一半，看着就是一道台阶（2026-12-06 用户截图：直边 2 物理像素、
        圆角 1 物理像素）。逻辑 1/scale 也不行：控件尺寸为奇数时末行/末列正好
        落在半格上，被栅格化切掉。所以按设备格算，末行末列必然覆盖。

        画笔的逻辑坐标系就是控件本地坐标，所以"控件的第 i 个设备像素"永远
        是逻辑 [i/scale, (i+1)/scale)——deviceTransform 的平移量（控件在窗口
        backing store 里的位置）在这里**必须不计**：减掉它等于把线画到控件外
        面去，2026-12-06 第一版就因此把四条直边整条画丢（测试抓不到，grab 的
        deviceTransform 平移恰好是 0）。

        `inset` 是圆角段要留白的逻辑距离（圆角由角上的 pixmap 负责）。
        """
        xform = painter.deviceTransform()
        scale_x = float(xform.m11()) or 1.0
        scale_y = float(xform.m22()) or 1.0
        width = math.ceil(self.width() * scale_x)
        height = math.ceil(self.height() * scale_y)
        pad = round(inset * scale_y)

        def band(x, y, w, h):
            return QRectF(x / scale_x, y / scale_y, w / scale_x, h / scale_y)

        painter.fillRect(band(0, pad, 1, max(0, height - 2 * pad)), border)
        painter.fillRect(band(width - 1, pad, 1, max(0, height - 2 * pad)), border)
        painter.fillRect(band(pad, 0, max(0, width - 2 * pad), 1), border)
        painter.fillRect(band(pad, height - 1, max(0, width - 2 * pad), 1), border)

    def paintEvent(self, event):
        panel = self.parentWidget()
        window = self.window()
        if panel is None or window is None:
            return
        dirty = event.rect()
        if dirty.isEmpty():
            return
        margin = math.ceil(MAIN_PANEL_RADIUS) + 2
        inner = self.rect().adjusted(margin, margin, -margin, -margin)
        if inner.isValid() and inner.contains(dirty):
            return
        scale = self.devicePixelRatioF() or 1.0
        radius = min(float(MAIN_PANEL_RADIUS), self.width() / 2, self.height() / 2)
        if radius <= 0:
            return
        border = theme.token_color("canvas_border")
        sidebar = getattr(window, "navigation_sidebar", None)
        sidebar_visible = sidebar is not None and not sidebar.isHidden()
        has_wallpaper = False
        try:
            has_wallpaper = not window._background_pixmap.isNull()
        except (AttributeError, RuntimeError):
            has_wallpaper = False
        # TopBar divider & side-strip updates touch x=0 or x=width-1 below the
        # top corners. In solid mode, avoid rebuilding/filling the full frame
        # path unless dirty actually enters one of the 4 rounded corners.
        if not has_wallpaper:
            w, h = self.width(), self.height()
            in_corners = (
                dirty.intersects(QRect(0, 0, margin, margin))
                or dirty.intersects(QRect(max(0, w - margin), 0, margin, margin))
                or dirty.intersects(QRect(0, max(0, h - margin), margin, margin))
                or dirty.intersects(QRect(max(0, w - margin), max(0, h - margin), margin, margin))
            )
            if not in_corners:
                if self.rect().marginsRemoved(QMargins(1, 1, 1, 1)).contains(dirty):
                    return
                with QPainter(self) as painter:
                    painter.setClipRect(dirty)
                    self._stroke_straight_edges(painter, border)
                return
            top_left_fill = theme.token_color("sidebar" if sidebar_visible else "canvas_shell")
            other_fill = theme.token_color("canvas_shell")
            # Cache the 4 corner masks + border ring in solid mode so repeated
            # corner repaints blit a QPixmap instead of running 2x fillPath.
            corner_key = (w, h, radius, scale, border.rgba(), top_left_fill.rgba(), other_fill.rgba())
            cached_corner = getattr(self, "_solid_frame_pixmap_cache", None)
            if cached_corner is None or cached_corner[0] != corner_key:
                corners, edge_ring = self._frame_paths(radius, scale)
                pm_size = max(1, margin)
                corner_maps = []
                for ox, oy in ((0, 0), (max(0, w - pm_size), 0),
                               (0, max(0, h - pm_size)), (max(0, w - pm_size), max(0, h - pm_size))):
                    pm = QPixmap(math.ceil(pm_size * scale), math.ceil(pm_size * scale))
                    pm.setDevicePixelRatio(scale)
                    pm.fill(Qt.GlobalColor.transparent)
                    with QPainter(pm) as p:
                        p.setRenderHint(QPainter.RenderHint.Antialiasing)
                        p.translate(-ox, -oy)
                        p.setPen(Qt.PenStyle.NoPen)
                        p.setBrush(top_left_fill if (ox == 0 and oy == 0) else other_fill)
                        p.drawPath(corners)
                        if edge_ring is not None:
                            p.setBrush(border)
                            p.drawPath(edge_ring)
                    corner_maps.append((QRect(ox, oy, pm_size, pm_size), pm))
                cached_corner = (corner_key, corner_maps)
                self._solid_frame_pixmap_cache = cached_corner
            with QPainter(self) as painter:
                painter.setClipRect(dirty)
                self._stroke_straight_edges(painter, border, inset=margin)
                for crect, pm in cached_corner[1]:
                    if dirty.intersects(crect):
                        painter.drawPixmap(crect.topLeft(), pm)
            return
        corners, edge_ring = self._frame_paths(radius, scale)
        with QPainter(self) as painter:
            painter.setClipRect(dirty)
            if has_wallpaper:
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setClipPath(corners, Qt.ClipOperation.IntersectClip)
                origin = self.mapTo(window, QPoint(0, 0))
                painter.translate(-origin.x(), -origin.y())
                window._paint_background_image(
                    painter, soft=not getattr(window, "_wallpaper_effects_active", False))
                painter.translate(origin.x(), origin.y())
                if getattr(window, "_wallpaper_effects_active", False):
                    if not theme.is_dark():
                        from codepulse.desktop.shell.desktop_shell import WORKSPACE_HEADER_HEIGHT
                        from codepulse.glass.surface import _EFFECTS_LIGHT_HEADER_VEIL
                        topbar = getattr(window, "topbar", None)
                        header_h = topbar.height() if topbar is not None else WORKSPACE_HEADER_HEIGHT
                        painter.fillRect(QRectF(0, 0, self.width(), header_h), QColor(*_EFFECTS_LIGHT_HEADER_VEIL))
                else:
                    veil = QColor(theme.token("canvas_shell"))
                    veil.setAlpha(246 if theme.is_dark() else 242)
                    painter.fillPath(corners, veil)
                painter.restore()
            else:
                top_left_fill = theme.token_color("sidebar" if sidebar_visible else "canvas_shell")
                other_fill = theme.token_color("canvas_shell")
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                if top_left_fill == other_fill:
                    painter.fillPath(corners, other_fill)
                else:
                    mid_x = self.width() / 2.0
                    mid_y = self.height() / 2.0
                    painter.fillPath(corners, other_fill)
                    painter.setClipRect(QRectF(0, 0, mid_x, mid_y), Qt.ClipOperation.IntersectClip)
                    painter.fillPath(corners, top_left_fill)
                painter.restore()
            if edge_ring is not None:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.fillPath(edge_ring, border)


class _QueueWake(QObject):
    wake = Signal()


class SessionTitle(QLabel):
    """会话头部的标题：按住左键拖选、Ctrl+C 复制，右键给一套轻量复制菜单。

    `QLabel` 只有开了 `TextSelectableByMouse` 才肯接下鼠标去做选区（顺带把
    光标换成 I 型）。不能带 `TextSelectableByKeyboard`：那会让内部控件在
    获得焦点时画一根闪烁的光标，标题里立着白杠。键盘复制就自己接——
    `QLabel::keyPressEvent` 对只有鼠标选区的标签一律 ignore。
    选区状态还要登记进 `editors_with_selection` 的 WeakSet——QLabel 没有
    `selectionChanged` 信号，只能靠自己的鼠标事件进出；这样点聊天编辑器时
    窗口的事件过滤器才会顺手把标题选区也清掉。
    """

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Copy) and self.hasSelectedText():
            QApplication.clipboard().setText(self.selectedText())
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        editors_with_selection().discard(self)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if self.hasSelectedText():
            editors_with_selection().add(self)

    def mouseDoubleClickEvent(self, event):
        super().mouseDoubleClickEvent(event)
        if self.hasSelectedText():
            editors_with_selection().add(self)

    def clear_selection(self):
        self.setSelection(0, 0)
        editors_with_selection().discard(self)

    def contextMenuEvent(self, event):
        shown = self.text()
        full = self.toolTip() or shown
        selected = self.hasSelectedText()
        # 文案在弹层打开的那一刻定格：流式更新可能中途换掉标题。
        copy_text = self.selectedText() if selected else full
        clipboard = QApplication.clipboard()
        actions = [("复制", "Ctrl+C", lambda: clipboard.setText(copy_text), bool(shown))]
        if selected and full != shown:
            actions.append(("复制完整标题", "", lambda: clipboard.setText(full), True))
        actions.append(("全选", "Ctrl+A",
                        lambda: self.setSelection(0, len(shown)), bool(shown)))
        open_text_context_popup(self, event, actions)
