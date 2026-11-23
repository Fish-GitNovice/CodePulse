"""One theme action with a circular reveal over the live, updated window."""
from __future__ import annotations

import math
from dataclasses import replace
from weakref import WeakSet

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, Qt, QVariantAnimation
from PySide6.QtGui import QPainter, QPainterPath, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QPushButton, QWidget
from shiboken6 import isValid

from codepulse.desktop.shell.desktop_window_shape import snap_frame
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
    内层也可以直接给一个**控件坐标系里的 QRect**（顶栏忙线只有底部 3px 在动，
    整条挖掉会把标题、开关一起提前翻色），这里统一换算成窗口坐标。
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


def turn_animating(window):
    """本轮对话是否还在进行——流光圆环、顶部忙线这些"自己会动"的指示器都在跑。

    两个决策共用这一份判断：

    * `toggle_theme` 据此把揭示层切成 live 模式（圆内露实时树）；
    * `apply_theme` 的默认 smooth 据此把整树重贴切片——重贴不能独占事件循环，
      否则 16ms/33ms 的动画定时器全被堵住，用户看到的就是"切主题把转圈冻住了"。
    """
    transcript = getattr(window, 'transcript', None)
    activity = transcript.activity() if transcript is not None else None
    return bool(getattr(window, 'busy', False) or getattr(transcript, 'busy', False)
                or activity is not None and activity.running)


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
        # 应用级过滤器：重贴期间旧帧底下的重绘全是白画（实测一次切换里
        # 被遮住的控件要陪跑十几帧整窗重刷，这正是"切主题卡一下"的大头）。
        # 洞里的画面、揭示圆扫到的地方照常画。
        QApplication.instance().installEventFilter(self)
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
            child for child in window.findChildren(QWidget)
            if child is not self and not child.isWindow()
            and child.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        ]

    def _expose_region(self, region):
        if self._finished or not self.live or region.isEmpty():
            return
        window = self.parentWidget()
        if window is None:
            return
        window.update(region)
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
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._apply_mask()
        self._expose_delta(previously_covered)
        if not self.covered.isEmpty():
            self.update()

    def set_radius(self, radius):
        previously_covered = self.covered
        self.radius = float(radius)
        self._apply_mask()
        self._expose_delta(previously_covered)
        if not self.covered.isEmpty():
            self.update()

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

    def paintEvent(self, event):
        if self._finished or (self.live and self.covered.isEmpty()):
            return
        circle = QPainterPath()
        circle.addEllipse(self.origin, self.radius, self.radius)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # 用 Source 直接替换覆盖区像素（含四角透明像素），避免半透明圆角边缘
            # 与底层二次叠色导致四角突然变粗、多露一圈。
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            if self.live:
                # 实时画面的矩形从遮罩里挖掉：那里的像素由画面自己负责。
                # 外框先按设备像素向外取整，避免奇数逻辑尺寸在 150% DPI 下底边/右边
                # 被抗锯齿裁剪劈成 50% 半透明。
                area = QPainterPath()
                area.addRect(snap_frame(QRectF(self.rect()), self.devicePixelRatioF() or 1.0))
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
        self._opaque_children.clear()
        self._deferred_widgets.clear()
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
    snapshot = window.grab() if window.isVisible() else None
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
