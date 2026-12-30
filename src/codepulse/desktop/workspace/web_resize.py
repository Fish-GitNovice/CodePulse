"""Live resizing and temporary snapshots of web views."""

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import QWidget

from codepulse.desktop.theme import desktop_theme as theme

from codepulse.desktop.workspace.web_backdrop import _qt_valid, _quick_widget


class LiveResizeFrame(QWidget):
    """拖动改宽的那几帧里，盖在 Chromium 上的一张"最后画面"。

    为什么需要：`QWebEngineView` 的画面由渲染进程合成，控件几何改了之后要
    等它自己再出一帧（真机几十到上百毫秒）。这段空窗里控件区域是空的——
    父控件铺的底会显出来，看上去就是"面板填不满、露出一块空白"。而 60Hz
    的指针每 16ms 就要一次新尺寸，Chromium 的合成永远追不上，逐帧真改宽
    必然踩到这个空窗。

    这里改成"一次抓图 + 每帧贴图"：拖动开始时抓一张屏幕像素，之后每帧只做
    一次位图绘制。面板宽度、标签栏、代码页仍然逐帧真排——被冻住的只有
    Chromium 那一块画面，几何停稳或松手就换回真实渲染。

    **贴图不缩放**。早先的版本是 `drawPixmap(self.rect(), pixmap)`，把那张
    截图线性拉伸到新宽度；结果同一张画面同时"变大 + 变糊"，右侧栏里的网页
    看上去就是在变形（2026-11-18 反馈）。现在按原尺寸贴在左上角：面板变宽
    时右边补一条 canvas，变窄时右边被裁掉——内容可能"被盖住"，但永远不会
    被拉扁拉长，和真浏览器在改宽时的表现一致。
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName('workspaceLiveFrame')
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        # 自己画满整块：这层存在的意义就是"下面不许透出任何东西"。
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._pixmap = QPixmap()
        self.hide()

    def set_frame(self, pixmap):
        self._pixmap = pixmap
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(event.rect(), theme.token_color('canvas'))
            if not self._pixmap.isNull():
                # 只对齐左上角、不缩放：`_pixmap` 带着抓图那一刻的 dpr，
                # `drawPixmap(QPoint, …)` 画出来就是它原本的逻辑尺寸。
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                painter.drawPixmap(QPoint(0, 0), self._pixmap)


def _opaque_snapshot_from_image(image: QImage, logical_width: int) -> QPixmap:
    """Ensure captured web frame never carries alpha=0 holes over a translucent window."""
    if image.isNull() or image.width() <= 0 or image.height() <= 0:
        return QPixmap()
    dpr = image.width() / max(1, logical_width)
    if image.hasAlphaChannel():
        w, h = image.width(), image.height()
        samples = (
            (0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1),
            (w // 2, h // 2), (max(0, w - 4), h // 2),
        )
        if any(image.pixelColor(sx, sy).alpha() < 255 for sx, sy in samples):
            backing = QImage(image.size(), QImage.Format.Format_ARGB32_Premultiplied)
            backing.fill(theme.token_color('canvas'))
            with QPainter(backing) as painter:
                painter.drawImage(0, 0, image)
            image = backing
    shot = QPixmap.fromImage(image)
    shot.setDevicePixelRatio(dpr)
    return shot


def screen_snapshot(widget):
    """抓一块网页渲染画面：优先直接从 QQuickWidget RHI 帧缓冲读取，失败再退回屏幕抓取。

    相比 `QScreen.grabWindow(0, ...)`，直接抓 `QQuickWidget.grabFramebuffer()` 既不受窗口
    部分移出屏幕、浮层遮挡或系统截屏权限限制，又能把未写满区叠回实心 `canvas` 底色，
    耗时也从 ~5ms 降到 <1ms。普通非 WebEngine 测试控件仍走 `grabWindow` 回退路径。
    """
    if widget is None or widget.width() <= 0 or widget.height() <= 0:
        return None
    qqw = _quick_widget(widget)
    if qqw is not None and qqw.width() > 0 and qqw.height() > 0:
        try:
            fb = qqw.grabFramebuffer()
        except RuntimeError:
            fb = QImage()
        if not fb.isNull() and fb.width() > 0 and fb.height() > 0:
            center_alpha = fb.pixelColor(fb.width() // 2, fb.height() // 2).alpha()
            if center_alpha > 0:
                shot = _opaque_snapshot_from_image(fb, widget.width())
                if not shot.isNull():
                    return shot
    screen = widget.screen()
    if screen is None:
        return None
    origin = widget.mapToGlobal(QPoint(0, 0))
    area = QRect(origin, widget.size())
    # 只有整块都在屏幕里才抓：缺出去的部分 grabWindow 会给黑块，糊上去比不糊更糟。
    if not screen.geometry().contains(area):
        return None
    # 0 号窗口的抓取吃**屏幕内**坐标（Windows / X11），多显示器下要减掉屏幕原点。
    local = area.translated(-screen.geometry().topLeft())
    shot = screen.grabWindow(0, local.x(), local.y(), local.width(), local.height())
    if shot.isNull() or shot.width() <= 0 or shot.height() <= 0:
        return None
    # 按实际倍数标好 dpr：150% 缩放屏上抓回来的是物理像素，不标就会被二次插值糊掉。
    shot.setDevicePixelRatio(shot.width() / widget.width())
    return shot


class ChromiumFreeze(QObject):
    """挂在持有 `QWebEngineView` 的容器上：只盖住拖动开头那一小段空窗。

    拖动一开始 Chromium 还没出过新尺寸的帧，那 1~2 帧里既没页面也没底；这张
    替身就是补这一段。之后**必须**尽快交还给真渲染：页面要跟着宽度重排，钉在
    起点的那张旧图会被裁掉一半，看起来就是"页面不跟手"（2026-11-18 录屏，与
    WorkBuddy 同一个页面对比）。所以两个出口都很短：几何停稳 `SETTLE_MS`，
    或者连续拖动时 `HAND_BACK_MS` 兜底，松手照旧立即 `end()`。
    """

    # 指针停多久之后把真实渲染换回来。Chromium 出帧是几十到上百毫秒，这里
    # 留一点余量，又短到"停下来看一眼"时感觉不到延迟。
    SETTLE_MS = 90
    # 一次拖动里冻结时长的硬上限。**必须短**：连续拖动时指针一直在动、
    # 停稳判断永远不会触发，冻久了就是"页面被钉在起点、被裁掉一半"——比
    # 拖动中右边补一条底色难看得多（2026-11-18 录屏对比 WorkBuddy）。
    # 现在的语义是"只盖住拖动开头那一两帧的空窗"，之后交给 Chromium 自己追。
    HAND_BACK_MS = 150

    def __init__(self, owner, view):
        """`view` 是取视图的回调——页面可能还没开始加载，视图也是懒建的。"""
        super().__init__(owner)
        self._owner = owner
        self._view = view
        self._frame = None
        # 只有真的冻过才还原：提示页（视图本来就藏着）不能被"还原"成弹出来。
        self._active = False
        self._pinned = False
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.timeout.connect(self._hand_back)
        self._cap = QTimer(self)
        self._cap.setSingleShot(True)
        self._cap.timeout.connect(self._hand_back)

    @property
    def frame(self):
        return self._frame

    def begin(self, *, pinned: bool = False):
        view = self._view()
        if view is None or not view.isVisible():
            return False
        from codepulse.desktop.workspace import desktop_workspace_browser
        pixmap = desktop_workspace_browser.screen_snapshot(view)
        if pixmap is None:
            return False
        frame = self._frame
        if frame is None:
            frame = self._frame = LiveResizeFrame(self._owner)
        frame.set_frame(pixmap)
        frame.setGeometry(self._owner.rect())
        frame.show()
        # 只把替身**盖在**上面，不藏视图：`hide()` 会让 Chromium 停掉这个控件
        # 的合成（后台节流），放回来时要等渲染进程恢复出图——真机上就是松手后
        # 页面还停在旧样子、也不重排（2026-11-18 录屏：右栏网页像被放大裁掉）。
        # 视图一直可见，它就会照常按新宽度重排，替身一撤就是对的。
        frame.raise_()
        self._active = True
        self._pinned = bool(pinned)
        self._owner.installEventFilter(self)
        if self._pinned:
            self._settle.stop()
            self._cap.stop()
        else:
            self._settle.start(self.SETTLE_MS)
            self._cap.start(self.HAND_BACK_MS)
        return True

    def refresh_snapshot(self):
        view = self._view()
        frame = self._frame
        if view is None or frame is None or not self._active:
            return False
        from codepulse.desktop.workspace import desktop_workspace_browser
        pixmap = desktop_workspace_browser.screen_snapshot(view)
        if pixmap is None:
            return False
        frame.set_frame(pixmap)
        frame.setGeometry(self._owner.rect())
        frame.raise_()
        return True

    def _hand_back(self):
        """把真实渲染露出来。拖动还在继续也只是"不再盖"，不重新抓图。"""
        if not self._pinned:
            self.end()

    def end(self):
        if not self._active:
            return
        self._active = False
        self._pinned = False
        self._settle.stop()
        self._cap.stop()
        self._owner.removeEventFilter(self)
        self._hide_frame()

    def _hide_frame(self):
        frame = self._frame
        if frame is not None and frame.isVisible():
            frame.hide()

    def eventFilter(self, watched, event):
        if watched is not self._owner:
            return False
        kind = event.type()
        if kind == QEvent.Type.Resize:
            self.follow()
        elif kind == QEvent.Type.Hide:
            # 面板被收起/切走：别把视图留在隐藏态，下一次显示会是一块空白。
            # 在 eventFilter 里拆过滤器不安全，推到事件循环下一轮。
            QTimer.singleShot(0, self, self.end)
        return False

    def follow(self):
        """容器尺寸变了：替身跟着铺满，别在边上留一条没盖住的。"""
        frame = self._frame
        if frame is not None and frame.isVisible():
            frame.setGeometry(self._owner.rect())
        if self._active and not self._pinned:
            # 每帧重排都重新计时：只有真的停下来才交接给 Chromium。
            self._settle.start(self.SETTLE_MS)


class _DeferredWebResize(QObject):
    """Coordinates live splitter drag and expand transitions for QWebEngineView hosts.

    During continuous movement keep the live viewport at its last size. The opaque
    parent clips or fills the difference. Only expand transitions use a frozen frame.
    """

    SETTLE_WAIT_MS = 90
    READY_POLL_MS = 56
    READY_CAP_MS = 450

    def __init__(self, owner, freeze, get_view, set_hold, sync_geometry):
        super().__init__(owner)
        self._freeze = freeze
        self._get_view = get_view
        self._set_hold = set_hold
        self._sync_geometry = sync_geometry
        self._holding = False
        self._dragging = False
        self._awaiting_ready = False
        self._await_started = 0.0
        self._last_fb_check = 0.0
        self._wait_paint_seq = 0
        self._ready_deadline = 0.0
        self._target_size = (0, 0)

        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._sync_once_during_drag)

        self._ready_timer = QTimer(self)
        self._ready_timer.setInterval(self.READY_POLL_MS)
        self._ready_timer.timeout.connect(self._check_ready)

    @property
    def holding(self):
        return self._holding

    def begin_drag(self):
        view = self._get_view()
        if view is None or not view.isVisible():
            return False
        self._ready_timer.stop()
        self._awaiting_ready = False
        self._watch_qqw_paint(None)
        self._freeze.end()
        # Do not pin a static LiveResizeFrame over live playback during drag:
        # holding view geometry keeps WebGL/video animating at full rate while parent
        # clipping (when shrinking) or opaque canvas backing (when widening) fills
        # every pixel without desktop leaks.
        self._dragging = True
        self._holding = True
        self._set_hold(True)
        self._settle_timer.stop()
        return True

    def note_resize(self, width, height):
        if self._awaiting_ready:
            self._target_size = (width, height)
        if not self._dragging:
            return
        # 只在指针停顿后跟进一次。持续移动中周期性改宽会反复重建
        # Chromium 的渲染目标，即使投递到下一轮事件循环也会卡住鼠标。
        self._settle_timer.start(self.SETTLE_WAIT_MS)

    def _sync_once_during_drag(self):
        if not self._dragging:
            return
        view = self._get_view()
        if view is None or not view.isVisible():
            return
        # Keep WebGL/video playback live and unblocked during active drag:
        # never pin a static LiveResizeFrame or stall the GUI thread with grabFramebuffer().
        # HtmlPreview/BrowserPages opaque canvas backing + clearColor cover any uncovered edge.
        self._holding = False
        self._set_hold(False)
        try:
            self._sync_geometry()
        finally:
            if self._dragging:
                self._holding = True
                self._set_hold(True)

    def end_drag(self):
        was_dragging = self._dragging
        self._dragging = False
        self._settle_timer.stop()
        if not was_dragging and self._awaiting_ready:
            return
        view = self._get_view()
        if not was_dragging or view is None or not view.isVisible():
            self._abort_hold()
            return
        self._holding = False
        self._set_hold(False)
        self._watch_qqw_paint(None)
        # 浏览器工具栏或 HTML 提示条会占高度，由各自的布局判断是否真的需要改宽。
        self._sync_geometry()
        self._freeze.end()

    def begin_expand(self):
        view = self._get_view()
        if view is None or not view.isVisible():
            return False
        self._settle_timer.stop()
        self._ready_timer.stop()
        self._dragging = False
        self._awaiting_ready = False
        started = self._freeze.begin(pinned=True)
        if not started:
            return False
        self._holding = True
        self._set_hold(True)
        return True

    def finish_expand(self):
        view = self._get_view()
        if not self._holding or view is None or not view.isVisible():
            self._abort_hold()
            return
        self._holding = False
        self._set_hold(False)
        self._sync_geometry()
        guard = getattr(view, '_backdrop_guard', None)
        self._wait_paint_seq = guard.paint_seq if guard is not None else 0
        self._await_ready()

    def cancel(self):
        self._dragging = False
        self._settle_timer.stop()
        self._abort_hold()

    def _abort_hold(self):
        self._awaiting_ready = False
        self._ready_timer.stop()
        self._watch_qqw_paint(None)
        if self._holding:
            self._holding = False
            self._set_hold(False)
            self._sync_geometry()
        self._freeze.end()

    def _watch_qqw_paint(self, callback):
        view = self._get_view()
        guard = getattr(view, '_backdrop_guard', None) if view is not None else None
        if guard is not None:
            guard.watch_paint(callback)

    def _await_ready(self):
        view = self._get_view()
        qqw = _quick_widget(view)
        if qqw is None:
            self._freeze.end()
            return
        from codepulse.desktop.workspace.desktop_workspace_browser import time
        now = time.monotonic()
        self._target_size = (view.width(), view.height())
        self._awaiting_ready = True
        self._await_started = now
        self._last_fb_check = 0.0
        self._ready_deadline = now + (self.READY_CAP_MS / 1000.0)
        self._watch_qqw_paint(self._check_ready)
        self._ready_timer.start()

    def _qqw_frame_ready(self, qqw, target_w, target_h):
        if not _qt_valid(qqw):
            return True
        try:
            if qqw.width() < max(1, target_w - 2) or qqw.height() < max(1, target_h - 2):
                return False
            fb = qqw.grabFramebuffer()
        except RuntimeError:
            return True
        if fb.isNull() or fb.width() <= 0 or fb.height() <= 0:
            return False
        try:
            dpr = qqw.devicePixelRatioF() or 1.0
        except RuntimeError:
            return True
        min_phys_w = round(max(1, target_w - 2) * dpr)
        if fb.width() < min_phys_w - 4:
            return False
        y_mid = fb.height() // 2
        x_right = max(0, fb.width() - 3)
        y_bot = max(0, fb.height() - 3)
        return (fb.pixelColor(x_right, y_mid).alpha() == 255
                and fb.pixelColor(x_right, y_bot).alpha() == 255)

    def _check_ready(self):
        if not self._awaiting_ready:
            self._ready_timer.stop()
            return
        view = self._get_view()
        qqw = _quick_widget(view)
        from codepulse.desktop.workspace.desktop_workspace_browser import time
        now = time.monotonic()
        timed_out = now >= self._ready_deadline
        if not _qt_valid(view) or not view.isVisible() or not _qt_valid(qqw):
            self._abort_hold()
            return
        target_w, target_h = self._target_size
        if not timed_out:
            if qqw.width() < max(1, target_w - 2) or qqw.height() < max(1, target_h - 2):
                return
            guard = getattr(view, '_backdrop_guard', None)
            if guard is not None and guard.paint_seq == self._wait_paint_seq and (now - self._await_started) < 0.09:
                return
            if (now - self._last_fb_check) < 0.08:
                return
            self._last_fb_check = now
            if not self._qqw_frame_ready(qqw, target_w, target_h):
                return
        self._awaiting_ready = False
        self._ready_timer.stop()
        self._watch_qqw_paint(None)
        self._freeze.end()
