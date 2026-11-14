"""One theme action with a circular reveal over the live, updated window."""
from __future__ import annotations

import math
from dataclasses import replace

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, Qt, QVariantAnimation
from PySide6.QtGui import QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QPushButton, QWidget

from codepulse.desktop.theme import desktop_theme as theme

# 自己会动的画面（视频、网页预览）用这个鸭子类型的钩子自报家门。
LIVE_SURFACE_PROBE = 'theme_live_surface'
# 可选：声明"真正在动的是哪个子控件"。宿主控件（浏览器、HTML 预览）外面还有
# 地址栏、工具栏和留白，整块挖洞会把它们一起露给新主题。
LIVE_RECT_PROBE = 'theme_live_rect'


def live_media_rects(window):
    """屏幕上正在自己刷新的画面，返回它们在窗口里的矩形。

    主题切换的圆形揭示靠"旧帧位图"实现：整窗抓一张图盖在上面，只在圆内露出
    新界面。可这张位图是**静止**的——它会连视频一起冻住，直到 560ms 的动画放完。
    所以先把这些画面找出来，在遮罩上挖洞：洞里的内容永远由它自己实时绘制，
    既不被旧帧盖住，也不用为它的每一帧重画整个遮罩。

    洞必须只覆盖**真的在动的那块像素**：`theme_live_rect()` 能给出内层控件时就用
    它，否则退回宿主控件本身。多挖一圈地址栏/工具栏，等于让这些 chrome 在圆还没
    扫到时就按新主题重画——用户看到的就是"主题还没生效，右侧面板周边先变白了"。
    """
    rects = []
    for widget in window.findChildren(QWidget):
        probe = getattr(widget, LIVE_SURFACE_PROBE, None)
        if not callable(probe):
            continue
        try:
            if not probe():
                continue
        except RuntimeError:
            continue
        target = widget
        precise = getattr(widget, LIVE_RECT_PROBE, None)
        if callable(precise):
            try:
                inner = precise()
                # 内层可能已经跟着标签页销毁了：这时退回宿主矩形。
                if inner is not None and inner is not widget and inner.isVisible():
                    target = inner
            except RuntimeError:
                pass
        try:
            origin = target.mapTo(window, QPoint(0, 0))
            size = target.size()
        except RuntimeError:
            continue
        rect = QRect(origin, size).intersected(window.rect())
        if rect.isValid() and not rect.isEmpty():
            rects.append(rect)
    return rects


class ThemeToggleButton(QPushButton):
    def __init__(self, window):
        super().__init__(window)
        self.owner = window
        self.setObjectName('themeToggle')
        self.setFixedSize(32, 32)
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
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 5, 5)
            pen = QPen(theme.token_color('ink_soft' if self.underMouse() or self.hasFocus() else 'muted'), 1.6)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            center = QPointF(self.width() / 2, self.height() / 2)
            if theme.is_dark():
                painter.drawEllipse(center, 3.5, 3.5)
                for index in range(8):
                    angle = index * math.pi / 4
                    painter.drawLine(center + QPointF(math.cos(angle) * 6, math.sin(angle) * 6),
                                     center + QPointF(math.cos(angle) * 8, math.sin(angle) * 8))
            else:
                moon = QPainterPath()
                moon.addEllipse(QRectF(center.x() - 7, center.y() - 7, 14, 14))
                cut = QPainterPath()
                cut.addEllipse(QRectF(center.x() - 2, center.y() - 9, 13, 13))
                painter.drawPath(moon.subtracted(cut))


class ThemeReveal(QWidget):
    """Reveal a cached idle frame or the live UI through an expanding circle."""
    DURATION_MS = 560

    def __init__(self, window, snapshot, origin, *, live=False, media_rects=()):
        super().__init__(window)
        self.setObjectName('themeReveal')
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        # Idle overlays paint every pixel and avoid repainting the tree below;
        # live overlays leave the revealed circle transparent to that tree.
        self.live = live
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, not live)
        self.snapshot = snapshot
        self.target_snapshot = QPixmap()
        # 视频 / 网页预览所在的矩形：遮罩在这里留空，画面照常自己刷新。
        self.media_rects = tuple(media_rects)
        self.origin = QPointF(origin)
        self.radius = 0.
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
        window.installEventFilter(self)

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
        if not self.live:
            self.target_snapshot = self.parentWidget().grab()
        self.show()
        self.raise_()
        # Theme stylesheet polishing may reset this attribute; restore it only
        # after the new palette and the overlay's show event have settled.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, not self.live)
        self.animation.start()

    def use_live_target(self):
        # Keep the old frame outside the circle while newly revealed widgets
        # paint normally. Starting a turn must not cancel an in-flight reveal.
        self.live = True
        self.target_snapshot = QPixmap()
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        self.update()

    def set_radius(self, radius):
        self.radius = float(radius)
        self.update()

    def paintEvent(self, event):
        circle = QPainterPath()
        circle.addEllipse(self.origin, self.radius, self.radius)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.live:
                # 实时画面的矩形从遮罩里挖掉：那里的像素由画面自己负责。
                area = QPainterPath()
                area.addRect(QRectF(self.rect()))
                for rect in self.media_rects:
                    hole = QPainterPath()
                    hole.addRect(QRectF(rect))
                    area = area.subtracted(hole)
                outside = area.subtracted(circle)
                painter.setClipPath(outside)
            painter.drawPixmap(0, 0, self.snapshot)
            if not self.target_snapshot.isNull():
                painter.setClipPath(circle)
                painter.drawPixmap(0, 0, self.target_snapshot)

    def mousePressEvent(self, event):
        event.accept()

    def mouseReleaseEvent(self, event):
        event.accept()

    def eventFilter(self, watched, event):
        if event.type() in {QEvent.Type.Resize, QEvent.Type.Hide, QEvent.Type.Close}:
            self.finish()
        return False

    def finish(self):
        if self._finished:
            return
        self._finished = True
        window = self.parentWidget()
        if window is not None:
            window.removeEventFilter(self)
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
    # Active turns reveal the live tree so streaming and progress keep painting.
    transcript = getattr(window, 'transcript', None)
    activity = transcript.activity() if transcript is not None else None
    running = (getattr(window, 'busy', False) or getattr(transcript, 'busy', False)
               or activity is not None and activity.running)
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
    snapshot = window.grab() if window.isVisible() else None
    reveal = None
    if snapshot is not None and not snapshot.isNull():
        origin = window.rect().topRight()
        reveal = ThemeReveal(window, snapshot, origin, live=live, media_rects=media)
        window._theme_reveal = reveal
        reveal.show()
        reveal.raise_()
    try:
        # 有实时画面时把整树重贴切成小片（见 `apply_theme(smooth=...)`）：否则一次
        # 150–200ms 的独占会把视频帧全部堵在事件队列里，画面先冻住再跳一格。
        # 半新半旧的中间态由上面的旧帧遮罩盖着，用户看不到。
        window._theme_smooth_restyle = bool(media) or panel_open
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
