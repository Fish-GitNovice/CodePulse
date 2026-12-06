"""One theme action with a circular reveal over the live, updated window."""
from __future__ import annotations

import math
import time
from dataclasses import replace
from weakref import WeakSet

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QPushButton, QWidget
from shiboken6 import isValid

from codepulse.desktop.theme.desktop_backdrop import is_lightweight_mode
from codepulse.desktop.theme.desktop_window_geometry import snap_frame
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.svg_icon import svg_pixmap

# 自己会动的画面（视频、网页预览）用这个鸭子类型的钩子自报家门。
LIVE_SURFACE_PROBE = 'theme_live_surface'
# 可选：声明"真正在动的是哪个子控件"。宿主控件（浏览器、HTML 预览）外面还有
# 地址栏、工具栏和留白，整块挖洞会把它们一起露给新主题。
LIVE_RECT_PROBE = 'theme_live_rect'


def _iter_theme_widgets(root):
    """Yield descendant QWidgets while skipping deferred chat/panel subtrees."""
    pending = [child for child in root.children() if child.isWidgetType()]
    while pending:
        widget = pending.pop()
        yield widget
        if widget.property('_codepulseDeferredTheme'):
            continue
        for child in widget.children():
            if child.isWidgetType():
                pending.append(child)


def live_media_rects(window):
    """屏幕上正在自己刷新的画面，返回它们在窗口里的矩形。

    主题切换的圆形揭示靠"旧帧位图"实现：整窗抓一张图盖在上面，只在圆内露出
    新界面。可这张位图是**静止**的——它会连视频一起冻住，直到 560ms 的动画放完。
    所以先把这些画面找出来，在遮罩上挖洞：洞里的内容永远由它自己实时绘制，
    既不被旧帧盖住，也不用为它的每一帧重画整个遮罩。

    洞必须只覆盖**真的在动的那块像素**：`theme_live_rect()` 能给出内层控件时就用
    它，否则退回宿主控件本身。多挖一圈地址栏/工具栏，等于让这些 chrome 在圆还没
    扫到时就按新主题重画——用户看到的就是"主题还没生效，右侧面板周边先变白了"。
    内层也可以直接给一个**控件坐标系里的 QRect**（顶栏忙线只有底部 3px 在动，
    整条挖掉会把标题、开关一起提前翻色），这里统一换算成窗口坐标。
    """
    rects = []
    for widget in _iter_theme_widgets(window):
        probe = getattr(widget, LIVE_SURFACE_PROBE, None)
        if not callable(probe):
            continue
        try:
            if not probe():
                continue
        except RuntimeError:
            continue
        target = widget
        rect = None
        precise = getattr(widget, LIVE_RECT_PROBE, None)
        if callable(precise):
            try:
                inner = precise()
                # 内层可能已经跟着标签页销毁了：这时退回宿主矩形。
                if isinstance(inner, QRect):
                    origin = widget.mapTo(window, inner.topLeft())
                    rect = QRect(origin, inner.size()).intersected(window.rect())
                elif inner is not None and inner is not widget and inner.isVisible():
                    target = inner
            except RuntimeError:
                pass
        if rect is None:
            try:
                origin = target.mapTo(window, QPoint(0, 0))
                size = target.size()
            except RuntimeError:
                continue
            rect = QRect(origin, size).intersected(window.rect())
        if rect.isValid() and not rect.isEmpty():
            rects.append(rect)
    return rects


def _has_running_sidebar_spinner(window):
    """左侧栏会话列表是否有正在转动的运行中圆环。"""
    sidebar = getattr(window, 'navigation_sidebar', None)
    if sidebar is None or not sidebar.isVisible():
        return False
    from PySide6.QtWidgets import QListWidget
    for listing in sidebar.findChildren(QListWidget):
        if not listing.isVisible() or not listing.property('runningIndicator'):
            continue
        delegate = listing.itemDelegate()
        probe = getattr(delegate, 'theme_has_running_rows', None)
        if callable(probe) and probe():
            return True
    return False


def turn_animating(window):
    """本轮对话是否还在进行——流光圆环、侧栏运行圈、顶部忙线都在跑。

    两个决策共用这一份判断：

    * `toggle_theme` 据此把揭示层切成 live 模式（圆内露实时树）；
    * `apply_theme` 的默认 smooth 据此把整树重贴切片——重贴不能独占事件循环，
      否则 16ms/33ms 的动画定时器全被堵住，用户看到的就是"切主题把转圈冻住了"。
    """
    transcript = getattr(window, 'transcript', None)
    activity = transcript.activity() if transcript is not None else None
    return bool(getattr(window, 'busy', False) or getattr(transcript, 'busy', False)
                or (activity is not None and activity.running)
                or _has_running_sidebar_spinner(window))


_MOON_SVG = (
    '<path d="M20.985 12.486a9 9 0 1 1-9.473-9.472'
    'c.405-.022.617.46.402.803a6 6 0 0 0 8.268 8.268'
    'c.344-.215.825-.004.803.401"/>'
)


class ThemeToggleButton(QPushButton):
    def __init__(self, window):
        super().__init__(window)
        self.owner = window
        self.setObjectName('themeToggle')
        self.setFixedSize(28, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.clicked.connect(lambda: toggle_theme(window))
        theme.style_widget(self, 'QPushButton { background:transparent; border:0; padding:0; }')
        self.sync_theme()

    def sync_theme(self):
        self.setToolTip('切换为浅色' if theme.is_dark() else '切换为深色')
        self.setAccessibleName(self.toolTip())
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # The surface is only press feedback. Mouse hover or focus retained
            # after a click must not leave a gray tile behind the theme icon.
            if self.isDown():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color('hover'))
                painter.drawEllipse(QRectF(self.rect()))
            token = 'ink'
            if theme.is_dark():
                pen = QPen(theme.token_color(token), 1.6)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                center = QPointF(self.width() / 2, self.height() / 2)
                painter.drawEllipse(center, 3.5, 3.5)
                for index in range(8):
                    angle = index * math.pi / 4
                    painter.drawLine(center + QPointF(math.cos(angle) * 6, math.sin(angle) * 6),
                                     center + QPointF(math.cos(angle) * 8, math.sin(angle) * 8))
            else:
                # 以前用 `QPainterPath.subtracted` 做两个圆的布尔差，Qt 内部会折线化，
                # 14px 尺度下尖角发钝、弧线发毛。改为走与其他顶栏图标同口径的矢量
                # 缓存光栅（18px、1.6 线宽、按物理像素对齐），线条匀称锐利。
                ratio = painter.device().devicePixelRatioF() or 1.0
                pixmap = svg_pixmap(_MOON_SVG, theme.token(token), dpr=ratio, width=18, height=18)
                width, height = pixmap.width() / ratio, pixmap.height() / ratio
                origin = QPointF(round(((self.width() - width) / 2) * ratio) / ratio,
                                 round(((self.height() - height) / 2) * ratio) / ratio)
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
                painter.drawPixmap(origin, pixmap)


class ThemeReveal(QWidget):
    """Reveal a cached idle frame or the live UI through an expanding circle."""
    DURATION_MS = 560
    _PAINT_EVENTS = (QEvent.Type.UpdateRequest, QEvent.Type.Paint)

    def __init__(self, window, snapshot, origin, *, live=False, media_rects=()):
        super().__init__(window)
        self.setObjectName('themeReveal')
        self._host = window
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        # 整层声明不透明：遮罩外的区域由 setMask 划出去（见 `_apply_mask`），
        # 遮罩内的每个像素都由旧帧/目标帧画满。
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.live = live
        self._old_theme = theme.current()
        self.snapshot = snapshot
        self.target_snapshot = QPixmap()
        # 视频 / 网页预览所在的矩形：遮罩在这里留空，画面照常自己刷新。
        self.media_rects = tuple(media_rects)
        self.origin = QPointF(origin)
        self.radius = 0.
        self.covered = QRegion()
        self.exposed = QRegion()
        self._opaque_children = []
        self._deferred_widgets = WeakSet()
        self._cached_labels = ()
        self._cached_delegates = ()
        self._indicator_targets_ready = False
        self._outside_key = None
        self._outside_path = None
        self._last_radius_tick = 0.0
        self._finished = False
        self.setGeometry(window.rect())
        self.max_radius = max(math.hypot(corner.x() - self.origin.x(), corner.y() - self.origin.y())
                              for corner in (self.rect().topLeft(), self.rect().topRight(),
                                             self.rect().bottomLeft(), self.rect().bottomRight())) + 2
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(self.DURATION_MS)
        self.animation.setStartValue(0.)
        self.animation.setEndValue(self.max_radius)
        self.animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.animation.valueChanged.connect(self.set_radius)
        self.animation.finished.connect(self.finish)
        self._indicator_timer = QTimer(self)
        self._indicator_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._indicator_timer.setInterval(16)
        self._indicator_timer.timeout.connect(self._tick_indicators)
        # 应用级过滤器：重贴期间旧帧底下的重绘全是白画（实测一次切换里
        # 被遮住的控件要陪跑十几帧整窗重刷，这正是"切主题卡一下"的大头）。
        # 洞里的画面、揭示圆扫到的地方照常画。
        QApplication.instance().installEventFilter(self)
        self._refresh_indicator_targets()
        self._apply_mask()

    def _circle_region(self):
        """揭示圆的硬边区域；比软圆大 1px，给抗锯齿边缘留足混色的地盘。"""
        radius = math.ceil(self.radius) + 1
        center = self.origin.toPoint()
        return QRegion(center.x() - radius, center.y() - radius, radius * 2, radius * 2,
                       QRegion.RegionType.Ellipse)

    def _regions(self):
        """返回（旧帧盖住的区域，露给实时树的区域）。"""
        covered = QRegion(self.rect())
        for rect in self.media_rects:
            covered -= QRegion(rect)
        circle = self._circle_region() if self.live and self.radius > 0 else QRegion()
        covered -= circle
        return covered, QRegion(self.rect()) - covered

    def _apply_mask(self):
        if self._finished:
            return
        covered, exposed = self._regions()
        self.covered = covered
        self.exposed = exposed
        if covered.isEmpty():
            # Qt interprets setMask(QRegion()) as clearing the mask, which exposes
            # the full WA_OpaquePaintEvent overlay while paintEvent clips to
            # nothing and leaves WA_TranslucentBackground windows at alpha=0.
            self.clearMask()
            self.hide()
            return
        self.setMask(covered)

    def _refresh_opaque_children(self):
        window = self.parentWidget()
        if window is None:
            self._opaque_children = []
            return
        self._opaque_children = [
            child for child in _iter_theme_widgets(window)
            if child is not self and not child.isWindow()
            and child.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        ]

    def _expose_region(self, region):
        if self._finished or not self.live or region.isEmpty():
            return
        window = self.parentWidget()
        if window is None:
            return
        seen = set()
        for child in (*self._opaque_children, *list(self._deferred_widgets)):
            if child is self or child in seen or not isValid(child):
                continue
            seen.add(child)
            if child.isWindow() or not child.isVisible():
                continue
            is_opaque = child.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
            in_deferred = child in self._deferred_widgets
            if not is_opaque and not in_deferred:
                continue
            try:
                origin = child.mapTo(window, QPoint(0, 0))
                bounds = child.rect()
            except RuntimeError:
                continue
            local = region.translated(-origin).intersected(bounds)
            if not local.isEmpty():
                child.update(local)
            if in_deferred:
                area = QRect(origin, bounds.size()).intersected(self.rect())
                if area.isEmpty() or QRegion(area).subtracted(self.exposed).isEmpty():
                    self._deferred_widgets.discard(child)

    def start(self):
        # 面板/窗口在重贴期间重排，遮罩可能已经被 `finish()` 收掉（Resize）。
        # 那时再 start 等于唤一个正在 deleteLater 的控件：什么都不做。
        if self._finished:
            return
        # No event loop runs between hide/grab/show, so the freshly styled
        # window is captured without flashing it before the reveal starts.
        self.hide()
        if self.live:
            # 面板尺寸可能在抓图与开始动画之间变过（滚动条换档、标签页切换），
            # 洞按控件的当前几何重算，别把一个错位的洞留在屏幕上。
            window = self.parentWidget()
            if window is not None:
                self.media_rects = tuple(live_media_rects(window))
            self._refresh_opaque_children()
            self._refresh_indicator_targets()
        if not self.live:
            self.target_snapshot = self.parentWidget().grab()
        self.show()
        self.raise_()
        # Theme stylesheet polishing may reset this attribute; restore it only
        # after the new palette and the overlay's show event have settled.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._apply_mask()
        if self.live and not self.exposed.isEmpty():
            self._expose_region(self.exposed)
        if self.live and turn_animating(self.parentWidget()) and not self.covered.isEmpty():
            if not self._indicator_timer.isActive():
                self._indicator_timer.start()
        self.animation.start()

    def use_live_target(self):
        # Keep the old frame outside the circle while newly revealed widgets
        # paint normally. Starting a turn must not cancel an in-flight reveal.
        window = self.parentWidget()
        previously_covered = self.covered
        self.live = True
        self.target_snapshot = QPixmap()
        # 新回合刚起步：小圈圈、忙线是"现在才开始动"的，构造时算的洞里没有
        # 它们——现算一遍，否则转圈会被旧帧冻到揭示圆扫到为止。
        if window is not None:
            self.media_rects = tuple(live_media_rects(window))
        self._refresh_opaque_children()
        self._refresh_indicator_targets()
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._apply_mask()
        self._expose_delta(previously_covered)
        if turn_animating(window) and not self.covered.isEmpty() and not self._indicator_timer.isActive():
            self._indicator_timer.start()
        if not self.covered.isEmpty():
            self.update()

    def set_radius(self, radius):
        previously_covered = self.covered
        prev_circle = None if self.live else (self._circle_region() if self.radius > 0 else QRegion())
        self.radius = float(radius)
        self._last_radius_tick = time.monotonic()
        self._apply_mask()
        self._expose_delta(previously_covered)
        if not self.covered.isEmpty():
            if self.live:
                delta = (previously_covered ^ self.covered).intersected(self.covered)
            else:
                delta = prev_circle ^ (self._circle_region() if self.radius > 0 else QRegion())
            dirty = QRegion()
            if not delta.isEmpty():
                dirty += delta.boundingRect().adjusted(-4, -4, 4, 4)
            if self.live and self._indicator_timer.isActive():
                topbar_entry, labels, spinners = self._indicator_entries()
                if topbar_entry is not None:
                    dirty += topbar_entry[1]
                for _label, rect in labels:
                    dirty += rect
                for _delegate, _spin_win, cell, _area_right in spinners:
                    dirty += cell
            dirty = dirty.intersected(self.rect())
            if not dirty.isEmpty():
                self.update(dirty)

    def _expose_delta(self, previously_covered):
        """刚露出来的环让窗口按当前状态补画一圈。

        遮罩收缩本身不保证 Qt 会把新露出的区域判脏；下层控件的重贴重绘又被
        过滤器吃掉了（在旧帧底下本来就是白画），所以这里显式把环标脏。只有
        live 揭示需要——空闲揭示圆内画的是静态目标帧，下层不用动。
        """
        if self._finished or not self.live:
            return
        newly_exposed = previously_covered - self.covered
        if not newly_exposed.isEmpty():
            self._expose_region(newly_exposed)

    def _refresh_indicator_targets(self):
        window = self.parentWidget()
        if window is None:
            self._cached_labels = ()
            self._cached_delegates = ()
            self._indicator_targets_ready = False
            return
        from PySide6.QtWidgets import QListWidget

        transcript = getattr(window, 'transcript', None)
        self._cached_labels = tuple(
            widget for widget in transcript.findChildren(QWidget)
            if callable(getattr(widget, 'theme_shimmer_active', None))
        ) if transcript is not None else ()
        sidebar = getattr(window, 'navigation_sidebar', None)
        delegates = []
        if sidebar is not None:
            for listing in sidebar.findChildren(QListWidget):
                delegate = listing.itemDelegate()
                if delegate is not None and callable(getattr(delegate, 'theme_has_running_rows', None)):
                    delegates.append(delegate)
        self._cached_delegates = tuple(delegates)
        self._indicator_targets_ready = True

    def _sidebar_spinner_entries(self, window):
        sidebar = getattr(window, 'navigation_sidebar', None)
        if sidebar is None or not sidebar.isVisible():
            return ()
        from codepulse.desktop.theme import desktop_typography as typography

        clip_rect = QRect(sidebar.mapTo(window, QPoint(0, 0)), sidebar.size()).intersected(self.rect())
        nav_scroll = getattr(window, 'navigation_scroll', None)
        if nav_scroll is not None and nav_scroll.isVisible():
            nav_vp = nav_scroll.viewport()
            if nav_vp is not None:
                clip_rect = clip_rect.intersected(QRect(nav_vp.mapTo(window, QPoint(0, 0)), nav_vp.size()))
        if clip_rect.isEmpty():
            return ()

        spinners = []
        for delegate in self._cached_delegates:
            if not isValid(delegate) or not delegate._running_rows:
                continue
            listing = delegate.parent()
            if listing is None or not isValid(listing) or not listing.isVisible():
                continue
            if not listing.property('runningIndicator'):
                continue
            viewport = listing.viewport()
            if viewport is None or not viewport.isVisible():
                continue
            vp_origin = viewport.mapTo(window, QPoint(0, 0))
            list_clip = clip_rect.intersected(QRect(vp_origin, viewport.size()))
            if list_clip.isEmpty():
                continue
            compact = bool(listing.property('compactConversation'))
            size = delegate.SPIN_SIZE
            for row in delegate._running_rows:
                item = listing.item(row)
                if item is None:
                    continue
                item_rect = listing.visualItemRect(item)
                if not item_rect.isValid() or item_rect.isEmpty():
                    continue
                area = (theme.sidebar_row_area(item_rect) if compact
                        else QRectF(item_rect).adjusted(1, 3, -2, -3))
                top = area.top() + (0 if compact else typography.ui_px(4))
                title_height = area.height() if compact else typography.ui_px(23)
                center = QPointF(area.right() - 17, top + title_height / 2)
                spin_local = QRectF(center.x() - size / 2, center.y() - size / 2, size, size)
                spin_win = spin_local.translated(vp_origin)
                cell = QRect(
                    math.floor(spin_win.left()) - 2,
                    math.floor(spin_win.top()) - 2,
                    math.ceil(spin_win.width()) + 5,
                    math.ceil(spin_win.height()) + 5,
                ).intersected(list_clip)
                if not cell.isEmpty() and self.covered.intersects(cell):
                    win_area_right = vp_origin.x() + area.right()
                    spinners.append((delegate, spin_win, cell, win_area_right))
        return tuple(spinners)

    def _indicator_entries(self):
        """Return active turn indicator rectangles still covered by the old snapshot."""
        window = self.parentWidget()
        if window is None:
            return None, (), ()
        if not self._indicator_targets_ready:
            self._refresh_indicator_targets()
        topbar = getattr(window, 'topbar', None)
        topbar_entry = None
        if topbar is not None and topbar.isVisible() and (topbar._timer.isActive() or topbar._busy_spread > .004):
            strip = QRect(
                topbar.mapTo(window, QPoint(0, max(0, topbar.height() - 4))),
                QSize(topbar.width(), 4),
            ).intersected(self.rect())
            if not strip.isEmpty() and self.covered.intersects(strip):
                topbar_entry = (topbar, strip)

        labels = []
        transcript = getattr(window, 'transcript', None)
        if transcript is not None and transcript.isVisible():
            viewport = transcript.viewport()
            clip_rect = (
                QRect(viewport.mapTo(window, QPoint(0, 0)), viewport.size()).intersected(self.rect())
                if viewport is not None else self.rect()
            )
            stale = False
            for label in self._cached_labels:
                if not isValid(label):
                    stale = True
                    continue
                if not label.isVisible() or not label.theme_shimmer_active():
                    continue
                rect = QRect(label.mapTo(window, QPoint(0, 0)), label.size()).intersected(clip_rect)
                if not rect.isEmpty() and self.covered.intersects(rect):
                    labels.append((label, rect))
            if stale:
                self._refresh_indicator_targets()
        spinners = self._sidebar_spinner_entries(window)
        return topbar_entry, tuple(labels), spinners

    def _tick_indicators(self):
        if self._finished or not self.isVisible() or not self.live or self.covered.isEmpty():
            self._indicator_timer.stop()
            return
        if (self.animation.state() == QVariantAnimation.State.Running
                and (time.monotonic() - self._last_radius_tick) < 0.014):
            return
        topbar_entry, labels, spinners = self._indicator_entries()
        if topbar_entry is not None:
            self.update(topbar_entry[1])
        for _label, rect in labels:
            self.update(rect)
        for _delegate, _spin_win, cell, _area_right in spinners:
            self.update(cell)
        if topbar_entry is None and not labels and not spinners:
            self._indicator_timer.stop()

    def _paint_live_indicators(self, painter, dirty_rect):
        if not self.live:
            return
        topbar_entry, labels, spinners = self._indicator_entries()
        if topbar_entry is None and not labels and not spinners:
            return
        window = self._host
        old_tokens = theme.DESIGN_TOKENS.get(self._old_theme, theme.DESIGN_TOKENS[theme.LIGHT])
        old_ink = QColor(old_tokens['ink'])
        old_muted = QColor(old_tokens['muted'])
        old_topbar = QColor(old_tokens['topbar'])
        old_canvas = QColor(old_tokens['canvas'])
        old_sidebar = QColor(old_tokens['sidebar'])
        old_border = old_tokens['sidebar_border']
        bg = getattr(window, '_background_pixmap', None)
        solid = bg is None or bg.isNull()
        dpr = self.snapshot.devicePixelRatioF() or 1.0
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

        if topbar_entry is not None:
            topbar, strip = topbar_entry
            if dirty_rect.intersects(strip):
                snapped_strip = snap_frame(QRectF(strip), dpr)
                if solid:
                    painter.fillRect(snapped_strip, old_topbar)
                else:
                    src = snapped_strip.translated(0, -min(3.0, snapped_strip.top()))
                    painter.drawPixmap(
                        snapped_strip,
                        self.snapshot,
                        QRectF(src.x() * dpr, src.y() * dpr, src.width() * dpr, src.height() * dpr),
                    )
                painter.save()
                painter.setClipRect(snapped_strip, Qt.ClipOperation.IntersectClip)
                painter.translate(topbar.mapTo(window, QPoint(0, 0)))
                topbar._paint_busy_line(
                    painter,
                    divider=not topbar._shows_chat_panel(),
                    ink=old_ink,
                    divider_color=old_border,
                )
                painter.restore()

        for label, rect in labels:
            if not dirty_rect.intersects(rect):
                continue
            if solid:
                painter.fillRect(rect, old_canvas)
            else:
                sample = QRect(max(rect.left(), rect.right() - 2), rect.top(), min(2, rect.width()), rect.height())
                painter.drawPixmap(
                    QRectF(rect),
                    self.snapshot,
                    QRectF(sample.x() * dpr, sample.y() * dpr, sample.width() * dpr, sample.height() * dpr),
                )
            painter.save()
            painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
            painter.translate(label.mapTo(window, QPoint(0, 0)))
            label.theme_paint_shimmer(painter, muted=old_muted, ink=old_ink)
            painter.restore()

        if spinners:
            from codepulse.desktop.theme.desktop_spinner import paint_spinner
            now = time.monotonic()
            for delegate, spin_win, cell, win_area_right in spinners:
                if not dirty_rect.intersects(cell):
                    continue
                sample_left = math.floor(spin_win.right()) + 2
                sample_right = math.floor(win_area_right) - 3
                if sample_right >= sample_left:
                    sample_w = min(3, sample_right - sample_left + 1)
                    painter.drawPixmap(
                        QRectF(cell),
                        self.snapshot,
                        QRectF(sample_left * dpr, cell.top() * dpr, sample_w * dpr, cell.height() * dpr),
                    )
                else:
                    painter.fillRect(cell, old_sidebar)
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setClipRect(cell, Qt.ClipOperation.IntersectClip)
                paint_spinner(
                    painter,
                    spin_win,
                    old_ink,
                    delegate.theme_spin_phase(now),
                    thickness=1.3,
                )
                painter.restore()

    def _outside_clip_path(self, circle, dpr):
        key = (self.radius, self.media_rects, self.size(), dpr)
        if self._outside_key != key or self._outside_path is None:
            area = QPainterPath()
            outer = snap_frame(QRectF(self.rect()), dpr)
            if not self.media_rects:
                area.setFillRule(Qt.FillRule.OddEvenFill)
                area.addRect(outer)
                area.addPath(circle)
                self._outside_path = area
            else:
                area.addRect(outer)
                for rect in self.media_rects:
                    hole = QPainterPath()
                    hole.addRect(QRectF(rect))
                    area = area.subtracted(hole)
                self._outside_path = area.subtracted(circle)
            self._outside_key = key
        return self._outside_path

    def paintEvent(self, event):
        if self._finished or (self.live and self.covered.isEmpty()):
            return
        circle = QPainterPath()
        circle.addEllipse(self.origin, self.radius, self.radius)
        dpr = self.devicePixelRatioF() or 1.0
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # 用 Source 直接替换覆盖区像素（含四角透明像素），避免半透明圆角边缘
            # 与底层二次叠色导致四角突然变粗、多露一圈。
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            dirty = event.rect()
            if self.live:
                rad = math.ceil(self.radius) + 2
                cx = round(self.origin.x())
                cy = round(self.origin.y())
                circle_box = QRect(cx - rad, cy - rad, rad * 2, rad * 2)
                needs_clip = (
                    dirty == self.rect()
                    or dirty.isEmpty()
                    or dirty.intersects(circle_box)
                    or any(dirty.intersects(rect) for rect in self.media_rects)
                )
                if needs_clip:
                    painter.setClipPath(self._outside_clip_path(circle, dpr))
            if dirty == self.rect() or dirty.isEmpty():
                painter.drawPixmap(0, 0, self.snapshot)
            else:
                snap_dpr = self.snapshot.devicePixelRatioF() or dpr
                target = snap_frame(QRectF(dirty), snap_dpr)
                painter.drawPixmap(
                    target,
                    self.snapshot,
                    QRectF(target.x() * snap_dpr, target.y() * snap_dpr,
                           target.width() * snap_dpr, target.height() * snap_dpr),
                )
            if self.live:
                self._paint_live_indicators(painter, dirty)
            if not self.target_snapshot.isNull():
                painter.setClipPath(circle)
                if dirty == self.rect() or dirty.isEmpty():
                    painter.drawPixmap(0, 0, self.target_snapshot)
                else:
                    target_dpr = self.target_snapshot.devicePixelRatioF() or dpr
                    target = snap_frame(QRectF(dirty), target_dpr)
                    painter.drawPixmap(
                        target,
                        self.target_snapshot,
                        QRectF(target.x() * target_dpr, target.y() * target_dpr,
                               target.width() * target_dpr, target.height() * target_dpr),
                    )

    def mousePressEvent(self, event):
        event.accept()

    def mouseReleaseEvent(self, event):
        event.accept()

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self._host and kind in {QEvent.Type.Resize, QEvent.Type.Hide,
                                              QEvent.Type.Close}:
            self.finish()
            return False
        # 旧帧底下的重绘是白画：过滤器把它们吃掉，Qt 的重绘管理器就不会在每次
        # 切片 yield 里为被遮住的控件整片陪跑（实测一次切换因此省掉 100–200ms
        # 的无效绘制，这正是"切主题卡一下"的大头）。两种事件分开判断：
        # * Paint 带区域（揭示环的窗口级补画走这条）：按**事件区域**判——
        #   环片探进露面就不吃，圆扫到哪里哪里重画，露出来的像素是新鲜的；
        # * UpdateRequest 不带区域：只有控件**整体**都在旧帧底下才敢吃。
        #   与洞相交的大容器（视口等）照常画——它们每帧多画的那点，换来
        #   圆扫到时露出的每一像素都新鲜。洞里的视频/小圈圈/忙线矩形整个
        #   在露面里，天然不会被吃。
        # self 与独立顶层窗口（弹窗、设置窗）不在管辖范围；遮罩隐藏期间（例如
        # `start()` 里短暂 `hide()` 后抓新帧，或测试里临时隐藏遮罩抓底图）也不拦。
        if self._finished or not self.isVisible() or kind not in self._PAINT_EVENTS:
            return False
        if not isinstance(watched, QWidget) or watched is self or watched.isWindow():
            return False
        # 别用 watched.window()：桌面端有控件挂 `self.window = <宿主>` 属性把
        # QWidget.window() 遮蔽掉（见 glass.dialog.belongs_to 的注释）。
        if not self._host.isAncestorOf(watched):
            return False
        if kind == QEvent.Type.Paint:
            # 揭示环的窗口级补画走的就是这条：绘制区域只是环的一小片，按
            # 事件自带的区域判断——注意 Qt 的 `QRegion.contains(QRect)` 语义是
            # "相交"而非"全包含"，所以必须反过来判"不与露面相交"，否则
            # 任何跨进圆内的控件都会被整块吃掉。
            rect = event.rect()
            origin = watched.mapTo(self._host, rect.topLeft())
            area = QRect(origin, rect.size()).intersected(self.rect())
            if not area.isEmpty() and not self.exposed.intersects(area):
                self._deferred_widgets.add(watched)
                return True
            return False
        # UpdateRequest 不带区域：只有控件**整体**都在旧帧底下才敢吃。与洞相交的
        # 大容器（视口等）照常画——它们每帧多画的那点，换来的是圆扫到时
        # 露出来的每一像素都是新鲜的新主题。
        local = watched.mapTo(self._host, QPoint(0, 0))
        area = QRect(local, watched.size()).intersected(self.rect())
        if not area.isEmpty() and not self.exposed.intersects(area):
            self._deferred_widgets.add(watched)
            return True
        return False

    def finish(self):
        if self._finished:
            return
        self._finished = True
        self._indicator_timer.stop()
        self._opaque_children.clear()
        self._deferred_widgets.clear()
        self._cached_labels = ()
        self._cached_delegates = ()
        self._outside_path = None
        self._outside_key = None
        application = QApplication.instance()
        if application is not None:
            application.removeEventFilter(self)
        window = self.parentWidget()
        if window is not None:
            if getattr(window, '_theme_reveal', None) is self:
                window._theme_reveal = None
        self.animation.stop()
        self.hide()
        self.snapshot = QPixmap()
        self.target_snapshot = QPixmap()
        self.deleteLater()


def toggle_theme(window):
    if getattr(window, '_theme_reveal', None) is not None:
        return False
    target = theme.LIGHT if theme.is_dark() else theme.DARK
    window._dismiss_topbar_menu()
    if is_lightweight_mode(window):
        saved = window._apply_settings(replace(window.preferences, theme=target),
                                       changed_fields={'theme'}, announce=False)
        return bool(saved)
    # Active turns reveal the live tree so streaming and progress keep painting.
    # 一轮进行中，流光圆环（`PhaseBar`）和顶部忙线（`TopBar`）自己就是会动的
    # 画面：它们和播放中的视频一样算"活着"，重贴也必须切片（见下）。
    running = turn_animating(window)
    # 正在播放的视频 / 正在跑的网页同样算"活着"：它们的画面不能被旧帧位图盖住，
    # 否则切换的 560ms 里用户看到的是定格的一张图——这就是"切主题把视频卡住"。
    media = live_media_rects(window)
    live = bool(running) or bool(media)
    # 右侧面板开着时整树重贴重得多（面板那一大块 QSS 一次重抛光约 300ms）。
    # 这时也切片：窗口不会连着几百毫秒不处理事件（系统会把它标成"未响应"，
    # 播放中的视频/计时器也全被堵住）。遮罩本身不是 live 时就盖着旧帧，
    # 切片不会让半新半旧的状态露出来。
    workspace = getattr(window, 'file_workspace', None)
    panel_open = workspace is not None and workspace.isVisible()
    topbar = getattr(window, 'topbar', None)
    if topbar is not None:
        topbar._suppress_busy_grab = True
    try:
        snapshot = window.grab() if window.isVisible() else None
    finally:
        if topbar is not None:
            topbar._suppress_busy_grab = False
    reveal = None
    if snapshot is not None and not snapshot.isNull():
        origin = window.rect().topRight()
        reveal = ThemeReveal(window, snapshot, origin, live=live, media_rects=media)
        window._theme_reveal = reveal
        reveal.show()
        reveal.raise_()
    try:
        # 有实时画面（视频/网页）或对话正在进行（流光圆环、顶部忙线）时，把整树
        # 重贴切成小片（见 `apply_theme(smooth=...)`）：否则一次 150–200ms 的独占
        # 会把定时器和视频帧全部堵在事件队列里，画面先冻住再跳一格。
        # 半新半旧的中间态由上面的旧帧遮罩盖着，用户看不到。
        window._theme_smooth_restyle = bool(media) or panel_open or bool(running)
        saved = window._apply_settings(replace(window.preferences, theme=target),
                                       changed_fields={'theme'}, announce=False)
    except Exception:
        if reveal is not None:
            reveal.finish()
        raise
    finally:
        window._theme_smooth_restyle = False
    if not saved:
        if reveal is not None:
            reveal.finish()
        return False
    # 重贴期间窗口若重排过，遮罩已经在 `finish()` 里收掉了（它监听 Resize）。
    # 这时别再唤它：`start()` 自己会识别已结束的遮罩。
    if reveal is not None and getattr(window, '_theme_reveal', None) is reveal:
        reveal.start()
    return True
