"""One theme action with a circular reveal over the live, updated window."""
from __future__ import annotations

import math
import time
from dataclasses import replace
from weakref import WeakSet

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QPushButton, QWidget
from shiboken6 import isValid

from codepulse.desktop.theme.desktop_backdrop import is_lightweight_mode
from codepulse.desktop.theme.desktop_window_geometry import MAIN_PANEL_RADIUS, snap_frame
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.svg_icon import svg_pixmap

# 自己会动的画面（视频、网页预览）用这个鸭子类型的钩子自报家门。
LIVE_SURFACE_PROBE = 'theme_live_surface'
# 可选：声明"真正在动的是哪个子控件"。宿主控件（浏览器、HTML 预览）外面还有
# 地址栏、工具栏和留白，整块挖洞会把它们一起露给新主题。
LIVE_RECT_PROBE = 'theme_live_rect'


def _iter_theme_widgets(root):
    """Yield non-hidden descendant QWidgets, keeping visible deferred subtrees."""
    pending = [child for child in root.children() if child.isWidgetType()]
    while pending:
        widget = pending.pop()
        yield widget
        if widget.isHidden():
            continue
        for child in widget.children():
            if child.isWidgetType():
                pending.append(child)


def live_media_rects(window):
    """屏幕上正在自己刷新的画面，返回它们在窗口里的矩形。

    主题切换的圆形揭示靠"旧帧位图"实现：整窗抓一张图盖在上面，只在圆内露出
    新界面。可这张位图是**静止**的——它会连视频一起冻住，直到动画放完。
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


def _rounded_rect_region(rect: QRect, radius: int) -> QRegion:
    """构造圆角矩形的整数像素 QRegion，用于从媒体洞中保留外框圆角与描边。"""
    if not rect.isValid() or rect.isEmpty():
        return QRegion()
    r = min(max(0, int(radius)), rect.width() // 2, rect.height() // 2)
    if r <= 0:
        return QRegion(rect)
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    d = r * 2
    region = QRegion(x + r, y, w - d, h)
    region += QRegion(x, y + r, w, h - d)
    region += QRegion(x, y, d, d, QRegion.RegionType.Ellipse)
    region += QRegion(x + w - d, y, d, d, QRegion.RegionType.Ellipse)
    region += QRegion(x, y + h - d, d, d, QRegion.RegionType.Ellipse)
    region += QRegion(x + w - d, y + h - d, d, d, QRegion.RegionType.Ellipse)
    return region


def _overlay_frame_chrome_region(window) -> QRegion:
    """返回浮在内容区之上的圆角/描边装饰层（MainPanelFrame / WindowBorder / WorkspaceEdge）区域。

    HTML 预览或内嵌浏览器紧贴主卡片的右边与底边（展开态还贴左边），分屏态下其左缘
    也正贴着右侧工作台的 1px 分隔竖线（`FileWorkspace.divider`）。直接按视图外接
    矩形在遮罩上挖洞会把 `MainPanelFrame` 的 1px 描边、右下 12px 圆角以及这条分隔
    竖线一起露出来——点击切主题瞬间、扩散圆还没扫到前，右下角、右/底边与分隔竖线
    就会抢先翻成新主题色。把这些装饰边区从媒体洞里扣掉，它们就继续由旧帧盖着，
    直到揭示圆真正扫过时再同步翻色。
    """
    chrome = QRegion()
    if window is None or not isValid(window):
        return chrome
    # 2 逻辑像素覆盖 100%–200% DPI 下的 1 物理像素直边描边与圆角抗锯齿边缘。
    inset = 2
    frame = getattr(window, 'main_panel_frame', None)
    if frame is not None and isValid(frame) and frame.isVisible():
        try:
            bounds = QRect(frame.mapTo(window, QPoint(0, 0)), frame.size()).intersected(window.rect())
        except RuntimeError:
            bounds = QRect()
        if bounds.isValid() and not bounds.isEmpty():
            inner = bounds.adjusted(inset, inset, -inset, -inset)
            chrome += QRegion(bounds) - _rounded_rect_region(inner, max(0, math.ceil(MAIN_PANEL_RADIUS) - inset))
    border = getattr(window, '_window_border', None)
    if border is not None and isValid(border) and border.isVisible():
        try:
            bounds = QRect(border.mapTo(window, QPoint(0, 0)), border.size()).intersected(window.rect())
        except RuntimeError:
            bounds = QRect()
        if bounds.isValid() and not bounds.isEmpty():
            corner_fn = getattr(window, '_window_corner_radius', None)
            win_radius = math.ceil(corner_fn()) if callable(corner_fn) else 0
            inner = bounds.adjusted(inset, inset, -inset, -inset)
            chrome += QRegion(bounds) - _rounded_rect_region(inner, max(0, win_radius - inset))
    workspace = getattr(window, 'file_workspace', None)
    divider = getattr(workspace, 'divider', None) if workspace is not None and isValid(workspace) else None
    if divider is not None and isValid(divider) and divider.isVisible():
        try:
            bounds = QRect(divider.mapTo(window, QPoint(0, 0)), divider.size()).intersected(window.rect())
        except RuntimeError:
            bounds = QRect()
        if bounds.isValid() and not bounds.isEmpty():
            strip_w = min(inset, bounds.width())
            chrome += QRegion(bounds.x(), bounds.y(), strip_w, bounds.height())
    return chrome


def _media_hole_region(window, media_rects) -> QRegion:
    """将实时画面矩形合成遮罩洞，并扣掉压在其上的主卡片/窗口外框圆角与描边。"""
    hole = QRegion()
    for rect in media_rects:
        if rect.isValid() and not rect.isEmpty():
            hole += QRegion(rect)
    if hole.isEmpty() or window is None:
        return hole
    chrome = _overlay_frame_chrome_region(window)
    if not chrome.isEmpty():
        hole -= chrome
    return hole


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


class _DialogThemeReveal(QWidget):
    """与主窗 ThemeReveal 共享同一半径的透明同步遮罩，盖在可见 Web 设置浮窗之上。

    在主题切换前截取设置浮窗旧帧，待 Web 页同步切完新主题并提交新帧后，
    随主窗 `ThemeReveal.set_radius(r)` 按完全相同的圆心与半径实时抠出圆形透明区，
    露出底层已切换完成的新主题 WebEngine 画面——消除双进程动画时钟差、Chromium
    View Transition 抓帧阻塞以及浮窗瞬切撕裂。
    """

    def __init__(self, host_window, dialog, snapshot: QPixmap, origin_in_host: QPointF):
        super().__init__(
            dialog,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput,
        )
        self.setObjectName('dialogThemeReveal')
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._dialog = dialog
        self.snapshot = snapshot
        self.radius = 0.0
        self._finished = False
        self._fully_revealed = False
        self._target_dark = False
        self._sample_rect = QRect(max(12, dialog.width() - 72), 14, 8, 8).intersected(dialog.rect())
        self._old_sample_luma = self._pixmap_luma(snapshot, self._sample_rect)
        self.setGeometry(dialog.geometry())
        host_origin_global = host_window.mapToGlobal(QPoint(0, 0))
        local_offset = dialog.mapFromGlobal(host_origin_global)
        self.origin = QPointF(local_offset.x() + origin_in_host.x(), local_offset.y() + origin_in_host.y())
        rect = self.rect()
        self.max_radius = max(
            math.hypot(corner.x() - self.origin.x(), corner.y() - self.origin.y())
            for corner in (rect.topLeft(), rect.topRight(), rect.bottomLeft(), rect.bottomRight())
        ) + 2.0
        dialog.installEventFilter(self)

    @staticmethod
    def _pixmap_luma(pixmap: QPixmap, rect: QRect) -> float | None:
        if pixmap.isNull() or not rect.isValid() or rect.isEmpty():
            return None
        img = pixmap.toImage()
        dpr = pixmap.devicePixelRatioF() or 1.0
        cx = min(max(0, int(round((rect.x() + rect.width() / 2) * dpr))), img.width() - 1)
        cy = min(max(0, int(round((rect.y() + rect.height() / 2) * dpr))), img.height() - 1)
        color = img.pixelColor(cx, cy)
        if color.alpha() < 16:
            return None
        return 0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()

    def surface_ready_for_theme(self, target_dark: bool) -> bool:
        """探测底层 QWebEngineView 是否已把新主题像素提交到 Qt 表面。"""
        if self._finished or self._dialog is None or not isValid(self._dialog):
            return True
        if not self._sample_rect.isValid() or self._sample_rect.isEmpty():
            return True
        try:
            probe = self._dialog.grab(self._sample_rect)
        except RuntimeError:
            return True
        luma = self._pixmap_luma(probe, QRect(0, 0, self._sample_rect.width(), self._sample_rect.height()))
        if luma is None:
            return True
        if self._old_sample_luma is not None and abs(luma - self._old_sample_luma) >= 48.0:
            return True
        return (luma < 96.0) if target_dark else (luma > 160.0)

    def set_radius(self, radius: float):
        if self._finished:
            return
        self.radius = float(radius)
        if self.radius >= self.max_radius:
            if not self._fully_revealed:
                self._fully_revealed = True
                self.hide()
            return
        if self._fully_revealed:
            self._fully_revealed = False
            self.show()
        self.update()

    def paintEvent(self, event):
        if self._finished or self._fully_revealed or self.snapshot.isNull():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.radius > 0:
                area = QPainterPath()
                area.setFillRule(Qt.FillRule.OddEvenFill)
                area.addRect(QRectF(self.rect()))
                circle = QPainterPath()
                circle.addEllipse(self.origin, self.radius, self.radius)
                area.addPath(circle)
                painter.setClipPath(area)
            painter.drawPixmap(0, 0, self.snapshot)

    def eventFilter(self, watched, event):
        if watched is self._dialog and event.type() in {
            QEvent.Type.Move,
            QEvent.Type.Resize,
            QEvent.Type.Hide,
            QEvent.Type.Close,
        }:
            self.finish()
        return False

    def finish(self):
        if self._finished:
            return
        self._finished = True
        if self._dialog is not None and isValid(self._dialog):
            try:
                self._dialog.removeEventFilter(self)
            except RuntimeError:
                pass
        self.hide()
        self.snapshot = QPixmap()
        self.deleteLater()


def _create_dialog_theme_reveal(window, origin_in_host: QPointF):
    """存在可见 Web 设置浮窗时抓取其旧帧并创建与主窗同心同步的透明遮罩。"""
    bridge = _active_web_reveal_bridge(window)
    if bridge is None:
        return None
    dialog = getattr(bridge, '_dialog', None)
    if dialog is None or not isValid(dialog) or not dialog.isVisible():
        return None
    try:
        snap = dialog.grab()
    except RuntimeError:
        return None
    if snap.isNull() or snap.width() <= 0 or snap.height() <= 0:
        return None
    return _DialogThemeReveal(window, dialog, snap, origin_in_host)


class ThemeReveal(QWidget):
    """Reveal a cached idle frame or the live UI through an expanding circle."""
    DURATION_MS = 560
    INITIAL_RADIUS_FRACTION = 0.10
    _PAINT_EVENTS = (QEvent.Type.UpdateRequest, QEvent.Type.Paint)

    def __init__(self, window, snapshot, origin, *, live=False, media_rects=()):
        super().__init__(window)
        self.setObjectName('themeReveal')
        self.setProperty('_codepulseStandaloneStyle', True)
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
        self._media_hole = QRegion()
        self.origin = QPointF(origin)
        self.radius = 0.
        self.covered = QRegion()
        self.exposed = QRegion()
        self._opaque_children = []
        self._deferred_widgets = WeakSet()
        self._cached_labels = ()
        self._cached_delegates = ()
        # 只有实时绘制才需要查找运行指示器，空闲切换无需扫描整段聊天记录。
        self._indicator_targets_ready = False
        self._outside_key = None
        self._outside_path = None
        self._last_radius_tick = 0.0
        self._finished = False
        self._started = False
        self._sync_ready = False
        self._dialog_reveal = _create_dialog_theme_reveal(window, self.origin)
        self.setGeometry(window.rect())
        self.max_radius = _reveal_max_radius(window, self.rect(), self.origin)
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(self.DURATION_MS)
        self.animation.setStartValue(self.max_radius * self.INITIAL_RADIUS_FRACTION)
        self.animation.setEndValue(self.max_radius)
        # 第一帧就让右上角明显变色，接近窗口边缘时再减速。
        self.animation.setEasingCurve(QEasingCurve.Type.OutQuad)
        self.animation.valueChanged.connect(self.set_radius)
        self.animation.finished.connect(self.finish)
        self._defer_timer = QTimer(self)
        self._defer_timer.setSingleShot(True)
        # 嵌入式设置浮窗只需提交新主题 DOM 并等 Chromium 呈现首帧（约 30–80ms），
        # 350ms 兜底既确保底层 WebEngine 已完成翻色，又防止异常时主窗久等。
        self._defer_timer.setInterval(350)
        self._defer_timer.timeout.connect(self._force_begin_animation)
        self._surface_poll_timer = QTimer(self)
        self._surface_poll_timer.setInterval(16)
        self._surface_poll_timer.timeout.connect(self._poll_dialog_surface)
        self._surface_wait_deadline = 0.0
        self._indicator_timer = QTimer(self)
        self._indicator_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._indicator_timer.setInterval(16)
        self._indicator_timer.timeout.connect(self._tick_indicators)
        # 空闲时同步换色，只需监听主窗的关闭和尺寸变化。此时安装全局过滤器
        # 会让每个控件的样式事件都绕进 Python。实时画面有分片重绘，需从一开始拦截。
        self._filter_target = QApplication.instance() if live else window
        self._filter_target.installEventFilter(self)
        self._refresh_media_hole()
        self._apply_mask()

    def _refresh_media_hole(self):
        window = self.parentWidget() or self._host
        self._media_hole = _media_hole_region(window, self.media_rects)

    def _circle_region(self):
        """揭示圆的硬边区域；比软圆大 1px，给抗锯齿边缘留足混色的地盘。"""
        radius = math.ceil(self.radius) + 1
        center = self.origin.toPoint()
        return QRegion(center.x() - radius, center.y() - radius, radius * 2, radius * 2,
                       QRegion.RegionType.Ellipse)

    def _regions(self):
        """返回（旧帧盖住的区域，露给实时树的区域）。"""
        covered = QRegion(self.rect())
        if not self._media_hole.isEmpty():
            covered -= self._media_hole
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

    def start(self, *, defer_animation: bool = False):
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
            self._refresh_media_hole()
            self._refresh_opaque_children()
            self._refresh_indicator_targets()
        if not self.live:
            self.target_snapshot = self.parentWidget().grab()
        if self._filter_target is self._host:
            self._host.removeEventFilter(self)
            self._filter_target = QApplication.instance()
            self._filter_target.installEventFilter(self)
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
        self._started = True
        if defer_animation and not self._sync_ready:
            self._defer_timer.start()
        else:
            self.begin_animation()

    def _start_animation_now(self):
        if self._finished:
            return
        if self._defer_timer.isActive():
            self._defer_timer.stop()
        if self._surface_poll_timer.isActive():
            self._surface_poll_timer.stop()
        if self.animation.state() == QVariantAnimation.State.Stopped:
            # 新帧就绪后立刻露出右上角，再用完整的动画时长扩散到窗口边缘。
            self.set_radius(self.animation.startValue())
            self.animation.start()

    def _force_begin_animation(self):
        if self._finished:
            return
        self._sync_ready = True
        if not self._started:
            return
        self._start_animation_now()

    def _poll_dialog_surface(self):
        if self._finished or not self._started:
            self._surface_poll_timer.stop()
            return
        dialog_reveal = self._dialog_reveal
        if (
            dialog_reveal is None
            or dialog_reveal._finished
            or time.monotonic() >= self._surface_wait_deadline
            or dialog_reveal.surface_ready_for_theme(theme.is_dark())
        ):
            self._start_animation_now()

    def begin_animation(self):
        """释放同步等待并启动揭示动画（幂等；已结束或已启动则跳过）。"""
        if self._finished:
            return
        self._sync_ready = True
        if not self._started:
            return
        if self._defer_timer.isActive():
            self._defer_timer.stop()
        if self.animation.state() != QVariantAnimation.State.Stopped:
            return
        dialog_reveal = self._dialog_reveal
        if (
            dialog_reveal is not None
            and not dialog_reveal._finished
            and not dialog_reveal.surface_ready_for_theme(theme.is_dark())
        ):
            if not self._surface_poll_timer.isActive():
                self._surface_wait_deadline = time.monotonic() + 0.16
                self._surface_poll_timer.start()
            return
        self._start_animation_now()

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
        self._refresh_media_hole()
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
        if self._dialog_reveal is not None:
            self._dialog_reveal.set_radius(self.radius)
        if self.live:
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
                labels, spinners = self._indicator_entries()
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
            return (), ()
        if not self._indicator_targets_ready:
            self._refresh_indicator_targets()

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
        return tuple(labels), spinners

    def _tick_indicators(self):
        if self._finished or not self.isVisible() or not self.live or self.covered.isEmpty():
            self._indicator_timer.stop()
            return
        if (self.animation.state() == QVariantAnimation.State.Running
                and (time.monotonic() - self._last_radius_tick) < 0.014):
            return
        labels, spinners = self._indicator_entries()
        for _label, rect in labels:
            self.update(rect)
        for _delegate, _spin_win, cell, _area_right in spinners:
            self.update(cell)
        if not labels and not spinners:
            self._indicator_timer.stop()

    def _paint_live_indicators(self, painter, dirty_rect):
        if not self.live:
            return
        labels, spinners = self._indicator_entries()
        if not labels and not spinners:
            return
        window = self._host
        old_tokens = theme.DESIGN_TOKENS.get(self._old_theme, theme.DESIGN_TOKENS[theme.LIGHT])
        old_ink = QColor(old_tokens['ink'])
        old_muted = QColor(old_tokens['muted'])
        old_canvas = QColor(old_tokens['canvas'])
        old_sidebar = QColor(old_tokens['sidebar'])
        bg = getattr(window, '_background_pixmap', None)
        solid = bg is None or bg.isNull()
        dpr = self.snapshot.devicePixelRatioF() or 1.0
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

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
        # 媒体洞已经由 `setMask(covered)` 在设备像素网格上精确抠除；这里不再对
        # 媒体洞做抗锯齿路径裁剪，避免小数 DPI（125%/150%/225%）下与
        # `CompositionMode_Source` 叠加把洞边缘覆写成 alpha<255 的半透明镂空缝。
        key = (self.radius, self.size(), dpr)
        if self._outside_key != key or self._outside_path is None:
            area = QPainterPath()
            outer = snap_frame(QRectF(self.rect()), dpr)
            area.setFillRule(Qt.FillRule.OddEvenFill)
            area.addRect(outer)
            area.addPath(circle)
            self._outside_path = area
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
            if self.live and self.radius > 0:
                rad = math.ceil(self.radius) + 2
                cx = round(self.origin.x())
                cy = round(self.origin.y())
                circle_box = QRect(cx - rad, cy - rad, rad * 2, rad * 2)
                needs_clip = (
                    dirty == self.rect()
                    or dirty.isEmpty()
                    or dirty.intersects(circle_box)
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
            if kind == QEvent.Type.Close:
                clear_pending_theme_switch(self._host)
                self.finish(drain_pending=False)
            else:
                self.finish(drain_pending=True, animate_pending=False)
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
        # 只拦**宿主窗口自己**的控件。浮在遮罩上方的独立顶层窗口（浮动设置页、
        # 各类弹窗）不在遮罩底下，它们的重绘被吃掉只会留下旧帧残影——比如主题
        # 卡片"两张同时选中"卡在屏幕上一整秒，正是旧帧没被放行重画。
        # 别用 watched.window()：桌面端有控件挂 `self.window = <宿主>` 属性把
        # QWidget.window() 遮蔽掉（见 glass.dialog.belongs_to 的注释），沿
        # parentWidget 链走到最近的顶层窗口再比较。
        top = watched
        while not top.isWindow():
            parent = top.parentWidget()
            if parent is None:
                break
            top = parent
        if top is not self._host:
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

    def finish(self, *, drain_pending: bool = True, animate_pending: bool = True):
        if self._finished:
            return
        self._finished = True
        self._defer_timer.stop()
        self._surface_poll_timer.stop()
        self._indicator_timer.stop()
        if self._dialog_reveal is not None:
            self._dialog_reveal.finish()
            self._dialog_reveal = None
        self._opaque_children.clear()
        self._deferred_widgets.clear()
        self._cached_labels = ()
        self._cached_delegates = ()
        self._outside_path = None
        self._outside_key = None
        if isValid(self._filter_target):
            self._filter_target.removeEventFilter(self)
        window = self.parentWidget()
        was_active = False
        if window is not None:
            if getattr(window, '_theme_reveal', None) is self:
                window._theme_reveal = None
                was_active = True
        self.animation.stop()
        self.hide()
        self.snapshot = QPixmap()
        self.target_snapshot = QPixmap()
        self.deleteLater()
        if was_active and drain_pending and window is not None:
            _schedule_pending_theme_drain(window, animate=animate_pending)


_VALID_THEME_MODES = frozenset({theme.LIGHT, theme.DARK, theme.SYSTEM})


def is_theme_transition_active(window) -> bool:
    """主窗是否正处于主题重贴或圆形扩散过渡期。"""
    if window is None:
        return False
    if bool(getattr(window, '_applying_theme', False)):
        return True
    reveal = getattr(window, '_theme_reveal', None)
    return reveal is not None and isValid(reveal) and not getattr(reveal, '_finished', False)


def pending_theme_switch(window) -> str | None:
    """返回当前挂在宿主窗口上的待切换主题目标（至多 1 个）。"""
    if window is None:
        return None
    target = getattr(window, '_pending_theme_switch', None)
    return target if target in _VALID_THEME_MODES else None


def clear_pending_theme_switch(window) -> None:
    """清空宿主窗口上的待切换主题队列与排程状态。"""
    if window is None:
        return
    if hasattr(window, '_pending_theme_switch'):
        window._pending_theme_switch = None
    if hasattr(window, '_pending_theme_drain_animate'):
        window._pending_theme_drain_animate = None


def queue_theme_switch(window, target: str) -> str | None:
    """过渡期内合并记录最后一次主题意图；若与当前已提交主题一致则清空排队槽。"""
    if window is None or target not in _VALID_THEME_MODES:
        return pending_theme_switch(window)
    prefs = getattr(window, 'preferences', None)
    current_mode = getattr(prefs, 'theme', None)
    if target == current_mode:
        clear_pending_theme_switch(window)
        return None
    window._pending_theme_switch = target
    return target


def _schedule_pending_theme_drain(window, *, animate: bool = True) -> None:
    if window is None or not isValid(window) or getattr(window, '_closing', False):
        clear_pending_theme_switch(window)
        return
    if pending_theme_switch(window) is None:
        return
    prev_animate = getattr(window, '_pending_theme_drain_animate', None)
    window._pending_theme_drain_animate = (
        bool(animate) if prev_animate is None else bool(prev_animate and animate)
    )
    if getattr(window, '_pending_theme_drain_scheduled', False):
        return
    window._pending_theme_drain_scheduled = True

    def _run():
        if not isValid(window):
            return
        window._pending_theme_drain_scheduled = False
        if is_theme_transition_active(window):
            return
        should_animate = bool(getattr(window, '_pending_theme_drain_animate', True))
        window._pending_theme_drain_animate = None
        _drain_pending_theme_switch(window, animate=should_animate)

    QTimer.singleShot(0, window, _run)


def _drain_pending_theme_switch(window, *, animate: bool = True) -> bool:
    if window is None or not isValid(window) or getattr(window, '_closing', False):
        clear_pending_theme_switch(window)
        return False
    if is_theme_transition_active(window):
        return False
    target = pending_theme_switch(window)
    clear_pending_theme_switch(window)
    if target is None:
        return False
    prefs = getattr(window, 'preferences', None)
    apply_settings = getattr(window, '_apply_settings', None)
    if prefs is None or not callable(apply_settings):
        return False
    if getattr(prefs, 'theme', None) == target:
        return False
    use_reveal = bool(animate and window.isVisible() and not is_lightweight_mode(window))
    if use_reveal:
        window._ui_theme_switch_pending = True
        window._ui_theme_switch_origin = None
    try:
        saved = bool(apply_settings(replace(prefs, theme=target), changed_fields={'theme'}, announce=False))
    except Exception:
        window._ui_theme_switch_pending = False
        window._ui_theme_switch_origin = None
        raise
    finally:
        window._ui_theme_switch_pending = False
        window._ui_theme_switch_origin = None
    if saved:
        builder = getattr(window, '_settings_builder', None)
        bridge = getattr(builder, '_web_bridge', None) if builder is not None else None
        if bridge is not None:
            bridge._last_state_json = None
    return saved


def begin_theme_reveal(window, *, origin=None):
    """切主题前的公共入口：抓旧帧、罩上揭示遮罩，返回遮罩（或 None）。

    右上角按钮、设置页主题卡片、系统配色联动——任何一条路要换主题都该走
    这里，否则重贴的那几百毫秒里用户看到的是冻结的半新半旧画面。遮罩必须在
    **任何控件状态改变之前**罩下：选中态这类小重绘总是先于大重贴上屏，
    不先罩住就会出现"两张卡片同时选中"的中间态。
    """
    if getattr(window, '_theme_reveal', None) is not None:
        return None
    if not window.isVisible():
        return None
    snapshot = window.grab()
    if snapshot.isNull():
        return None
    # Active turns reveal the live tree so streaming and progress keep painting.
    # 一轮进行中，流光圆环（`PhaseBar`）和顶部忙线（`TopBar`）自己就是会动的
    # 画面：它们和播放中的视频一样算"活着"，重贴也必须切片（见下）。
    running = turn_animating(window)
    # 正在播放的视频 / 正在跑的网页同样算"活着"：它们的画面不能被旧帧位图盖住，
    # 否则过渡期间用户看到的是定格的一张图。
    media = live_media_rects(window)
    live = bool(running) or bool(media)
    if origin is None:
        origin = window.rect().topRight()
    reveal = ThemeReveal(window, snapshot, origin, live=live, media_rects=media)
    window._theme_reveal = reveal
    # 有实时画面（视频/网页）或对话正在进行（流光圆环、顶部忙线）时，把整树
    # 重贴切成小片（见 `apply_theme(smooth=...)`）：否则独占会把定时器和视频帧
    # 堵在事件队列里。空闲窗口（含静态打开的工作区面板）走同步重贴，避免 4ms
    # 切片反复 `processEvents` 触发额外事件派发把切换拖慢一倍以上。
    # 半新半旧的中间态由上面的旧帧遮罩盖着，用户看不到。
    window._theme_smooth_restyle = bool(media) or bool(running)
    reveal.show()
    reveal.raise_()
    if reveal._dialog_reveal is not None:
        reveal._dialog_reveal.show()
        reveal._dialog_reveal.raise_()
    return reveal


def _reveal_max_radius(window, rect: QRect, origin: QPointF) -> float:
    """计算覆盖主窗口与可见 Web 设置浮窗四角的统一结束半径，保证双窗扩散速率完全一致。"""
    radius = max(
        math.hypot(corner.x() - origin.x(), corner.y() - origin.y())
        for corner in (rect.topLeft(), rect.topRight(), rect.bottomLeft(), rect.bottomRight())
    ) + 2.0
    bridge = _active_web_reveal_bridge(window)
    if bridge is not None:
        view = getattr(bridge, '_web_view', None)
        if view is not None and isValid(view) and view.isVisible():
            try:
                vr = view.rect()
                web_corners = (vr.topLeft(), vr.topRight(), vr.bottomLeft(), vr.bottomRight())
                web_max = max(
                    math.hypot(pt.x() - origin.x(), pt.y() - origin.y())
                    for pt in (window.mapFromGlobal(view.mapToGlobal(c)) for c in web_corners)
                ) + 4.0
                if web_max > radius:
                    radius = web_max
            except RuntimeError:
                pass
    return radius


def _active_web_reveal_bridge(window):
    """存在可见且已就绪的 Web 设置浮窗时返回其桥接对象，用于同步启动扩散圆。"""
    builder = getattr(window, '_settings_builder', None)
    bridge = getattr(builder, '_web_bridge', None) if builder is not None else None
    if bridge is None or not getattr(bridge, '_alive', False) or not getattr(bridge, '_js_ready', False):
        return None
    dialog = getattr(bridge, '_dialog', None)
    view = getattr(bridge, '_web_view', None)
    if dialog is None or view is None or not isValid(dialog) or not isValid(view):
        return None
    if not dialog.isVisible() or not view.isVisible():
        return None
    return bridge


def complete_theme_reveal(window, reveal, *, ok=True):
    """重贴收尾：成功则让揭示圆扫开新帧，失败/短路就把遮罩直接收掉。

    `reveal` 为 None 说明这次切换没装遮罩（遮罩已在别的路线上，或窗口不可见），
    那就只把切片标记放掉，不碰 `window._theme_reveal`——它属于先来的那趟切换。
    """
    window._theme_smooth_restyle = False
    if reveal is None:
        return
    if not ok or getattr(window, '_theme_reveal', None) is not reveal:
        reveal.finish(drain_pending=False)
        return
    # 重贴期间窗口若重排过，遮罩已经在 `finish()` 里收掉了（它监听 Resize）。
    # 这时别再唤它：`start()` 自己会识别已结束的遮罩。
    reveal.start(defer_animation=_active_web_reveal_bridge(window) is not None)


def toggle_theme(window):
    if is_theme_transition_active(window):
        return False
    clear_pending_theme_switch(window)
    target = theme.LIGHT if theme.is_dark() else theme.DARK
    window._dismiss_topbar_menu()
    if is_lightweight_mode(window):
        saved = window._apply_settings(replace(window.preferences, theme=target),
                                       changed_fields={'theme'}, announce=False)
        return bool(saved)
    reveal = begin_theme_reveal(window)
    try:
        saved = window._apply_settings(replace(window.preferences, theme=target),
                                       changed_fields={'theme'}, announce=False)
    except Exception:
        if reveal is not None:
            reveal.finish(drain_pending=False)
        raise
    finally:
        window._theme_smooth_restyle = False
    if not saved:
        if reveal is not None:
            reveal.finish(drain_pending=False)
        return False
    complete_theme_reveal(window, reveal)
    return True
