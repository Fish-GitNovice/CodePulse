"""Standalone window shell frames, overlay borders, and popup cascade guards."""
from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QMargins, QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPixmap, QRegion, QTransform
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

    def _device_frame(self, painter: QPainter) -> tuple[int, int, int, int, float, float, float, float]:
        """Return the widget's exact clipped backing-store pixel bounds and transform."""
        xform = painter.deviceTransform()
        if xform.isRotating() or xform.m11() <= 0 or xform.m22() <= 0:
            scale = float(self.devicePixelRatioF()) or 1.0
            sx = sy = scale
            dx = dy = 0.0
        else:
            sx = float(xform.m11())
            sy = float(xform.m22())
            dx = float(xform.dx())
            dy = float(xform.dy())
        left = math.floor(dx + 0.5)
        top = math.floor(dy + 0.5)
        right = math.floor(dx + self.width() * sx + 0.5)
        bottom = math.floor(dy + self.height() * sy + 0.5)
        return left, top, right, bottom, dx, dy, sx, sy

    def _frame_paths(
        self,
        radius_dev: float,
        left: int,
        top: int,
        dev_w: int,
        dev_h: int,
        dx: float,
        dy: float,
        sx: float,
        sy: float,
    ):
        from codepulse.desktop.shell.desktop_window_shape import (
            WINDOW_BORDER_THICKNESS,
            window_edge_path,
        )
        offset_x = (left - dx) / sx
        offset_y = (top - dy) / sy
        key = (dev_w, dev_h, radius_dev, offset_x, offset_y, sx, sy)
        cached = self._frame_path_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        bounds = QRectF(0, 0, dev_w, dev_h)
        corners = inset_outside_corners(bounds, radius_dev, ratio=1.0)
        r = min(float(radius_dev), dev_w / 2.0, dev_h / 2.0)
        edge_ring = window_edge_path(bounds, r, WINDOW_BORDER_THICKNESS, 1.0) if r > 0 else None
        to_local = QTransform()
        to_local.translate(offset_x, offset_y)
        to_local.scale(1.0 / sx, 1.0 / sy)
        mapped = (
            to_local.map(corners),
            to_local.map(edge_ring) if edge_ring is not None else None,
        )
        self._frame_path_cache = (key, mapped)
        return mapped

    def _solid_corner_pixmaps(
        self,
        dev_w: int,
        dev_h: int,
        r_dev: float,
        pm_dev: int,
        border: QColor,
        top_left_fill: QColor,
        other_fill: QColor,
    ):
        from codepulse.desktop.shell.desktop_window_shape import (
            WINDOW_BORDER_THICKNESS,
            window_edge_path,
        )
        # Normal panels only need a minimal 2*pm_dev virtual box so window
        # resizes reuse the cached 1:1 corner pixmaps without rebuilding paths.
        box_w = 2 * pm_dev if dev_w >= 2 * pm_dev else dev_w
        box_h = 2 * pm_dev if dev_h >= 2 * pm_dev else dev_h
        key = (pm_dev, r_dev, border.rgba(), top_left_fill.rgba(), other_fill.rgba(), box_w, box_h)
        cached = getattr(self, "_solid_frame_pixmap_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        bounds = QRectF(0, 0, box_w, box_h)
        corners = inset_outside_corners(bounds, r_dev, ratio=1.0)
        r = min(float(r_dev), box_w / 2.0, box_h / 2.0)
        edge_ring = window_edge_path(bounds, r, WINDOW_BORDER_THICKNESS, 1.0) if r > 0 else None
        specs = (
            (0, 0, True, False, False),
            (max(0, box_w - pm_dev), 0, False, True, False),
            (0, max(0, box_h - pm_dev), False, False, True),
            (max(0, box_w - pm_dev), max(0, box_h - pm_dev), False, True, True),
        )
        corner_maps = []
        for ox, oy, is_tl, at_right, at_bottom in specs:
            pm = QPixmap(pm_dev, pm_dev)
            pm.fill(Qt.GlobalColor.transparent)
            with QPainter(pm) as p:
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                p.translate(-ox, -oy)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(top_left_fill if is_tl else other_fill)
                p.drawPath(corners)
                if edge_ring is not None:
                    p.setBrush(border)
                    p.drawPath(edge_ring)
            corner_maps.append((at_right, at_bottom, pm))
        self._solid_frame_pixmap_cache = (key, corner_maps)
        return corner_maps

    def _stroke_straight_edges(self, painter, border, inset_px: int = 0) -> None:
        """四条直边各占一格**物理**像素，整格落在控件实际可绘边界的最外一圈。

        Qt 底层后备缓冲对小数的 `deviceTransform()` 平移 `(dx, dy)` 与尺寸
        `w * scale` 按 `qRound`（半格向上进位）裁剪控件边界。若忽略 `(dx, dy)`
        或直接对 `self.width() * scale` 向上取整，125%/150% 缩放下右/底边会落在
        裁剪区外 1 物理像素而被整条切掉，仅剩四角位图可见。
        """
        left, top, right, bottom, dx, dy, sx, sy = self._device_frame(painter)
        dev_w = max(0, right - left)
        dev_h = max(0, bottom - top)
        if dev_w <= 0 or dev_h <= 0:
            return
        pad_x = min(inset_px, dev_w // 2)
        pad_y = min(inset_px, dev_h // 2)

        def band(px, py, pw, ph):
            return QRectF((px - dx) / sx, (py - dy) / sy, pw / sx, ph / sy)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        if dev_h > 2 * pad_y:
            painter.fillRect(band(left, top + pad_y, 1, dev_h - 2 * pad_y), border)
            painter.fillRect(band(right - 1, top + pad_y, 1, dev_h - 2 * pad_y), border)
        if dev_w > 2 * pad_x:
            painter.fillRect(band(left + pad_x, top, dev_w - 2 * pad_x, 1), border)
            painter.fillRect(band(left + pad_x, bottom - 1, dev_w - 2 * pad_x, 1), border)
        painter.restore()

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
            with QPainter(self) as painter:
                painter.setClipRect(dirty)
                left, top, right, bottom, dx, dy, sx, sy = self._device_frame(painter)
                dev_w = max(0, right - left)
                dev_h = max(0, bottom - top)
                if dev_w <= 0 or dev_h <= 0:
                    return
                scale = (sx + sy) / 2.0
                r_dev = min(radius * scale, dev_w / 2.0, dev_h / 2.0)
                pm_dev = min(dev_w // 2, dev_h // 2, max(1, math.ceil(r_dev) + 1))
                if pm_dev <= 0:
                    self._stroke_straight_edges(painter, border)
                    return
                corner_maps = self._solid_corner_pixmaps(
                    dev_w, dev_h, r_dev, pm_dev, border, top_left_fill, other_fill,
                )
                self._stroke_straight_edges(painter, border, inset_px=pm_dev)
                dirty_box = QRectF(dirty).adjusted(-1.0, -1.0, 1.0, 1.0)
                src = QRectF(0, 0, pm_dev, pm_dev)
                for at_right, at_bottom, pm in corner_maps:
                    px = (right - pm_dev) if at_right else left
                    py = (bottom - pm_dev) if at_bottom else top
                    target = QRectF((px - dx) / sx, (py - dy) / sy, pm_dev / sx, pm_dev / sy)
                    if dirty_box.intersects(target):
                        painter.drawPixmap(target, pm, src)
            return
        with QPainter(self) as painter:
            painter.setClipRect(dirty)
            left, top, right, bottom, dx, dy, sx, sy = self._device_frame(painter)
            dev_w = max(0, right - left)
            dev_h = max(0, bottom - top)
            if dev_w <= 0 or dev_h <= 0:
                return
            scale = (sx + sy) / 2.0
            r_dev = min(radius * scale, dev_w / 2.0, dev_h / 2.0)
            corners, edge_ring = self._frame_paths(r_dev, left, top, dev_w, dev_h, dx, dy, sx, sy)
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

    展示长度跟随父容器（顶栏 `conversation_header`）的可用宽度动态省略，
    避免窄屏或展开右侧栏时硬裁文字，也让宽屏下能完整显示更长的标题。
    """

    HEADER_RIGHT_CUSHION = 12

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._full_text = text
        self._watched_parent = None
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._watch_parent()

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def set_full_title(self, text: str) -> None:
        self._full_text = text
        self._sync_elision()

    def _watch_parent(self) -> None:
        parent = self.parentWidget()
        if parent is self._watched_parent:
            return
        if self._watched_parent is not None:
            try:
                self._watched_parent.removeEventFilter(self)
            except RuntimeError:
                pass
        self._watched_parent = parent
        if parent is not None:
            parent.installEventFilter(self)

    def _available_width(self) -> int:
        parent = self.parentWidget()
        if parent is None or not parent.isVisible():
            return 0
        width = parent.contentsRect().width()
        layout = parent.layout()
        if layout is not None:
            margins = layout.contentsMargins()
            width -= margins.left() + margins.right()
        return max(0, width - self.HEADER_RIGHT_CUSHION)

    def _sync_elision(self) -> None:
        full = self._full_text
        avail = self._available_width()
        if avail <= 0:
            shown = full
        else:
            shown = self.fontMetrics().elidedText(full, Qt.TextElideMode.ElideRight, avail)
            if shown != full and shown.endswith("…"):
                shown = shown[:-1].rstrip("，,。.;； ") + "…"
        if self.text() != shown:
            self.setText(shown)
        tip = full if shown != full else ""
        if self.toolTip() != tip:
            self.setToolTip(tip)

    def event(self, event):
        kind = event.type()
        handled = super().event(event)
        if kind == QEvent.Type.ParentChange:
            self._watch_parent()
            self._sync_elision()
        elif kind in (QEvent.Type.FontChange, QEvent.Type.StyleChange, QEvent.Type.Show):
            self._sync_elision()
        return handled

    def eventFilter(self, watched, event):
        if watched is self._watched_parent and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
        ):
            self._sync_elision()
        return super().eventFilter(watched, event)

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
