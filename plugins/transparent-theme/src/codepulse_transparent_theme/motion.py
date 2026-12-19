"""Silent animated companion to the supplied cyber wallpaper, paused off screen."""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
import time

from PySide6.QtCore import (QCoreApplication, QElapsedTimer, QEvent, QObject, QPoint, QRect, QSize, QThread, Qt, QTimer, QUrl,
                            Signal)
from PySide6.QtGui import QImage, QPainter, QPixmap, QRegion
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_wallpaper import compose_background_image
from codepulse_transparent_theme.reveal import (LOOP_END_MS, LOOP_RESTART_MS, LOOP_START_MS,
                                       REVEAL_POSTER, REVEAL_START_MS, REVEAL_VIDEO,
                                       paint_wallpaper_shade)

_LOG = logging.getLogger(__name__)
# 空闲时跟随源帧；交互时降低发布频率，把 GUI 绘制时间留给滚动和输入。
# 24fps 源上的 90ms 门槛实际每三帧才发布一帧（约 8fps）。
# 保留 50ms 交互预算，通常每隔一帧发布；悬停和静置保持源帧率。
MOTION_INTERVAL_BUSY_MS = 50
# 最近一次用户输入落在这个窗口内，就认为交互仍在进行。
INPUT_ACTIVE_MS = 400
# 滚轮滚动期间**完全冻结**发布：阅读区/侧栏的文字都直接透在动态壁纸上，
# 每发布一帧就整窗重绘一遍，把 Qt 的滚动位块传输（scrollblit）整个打碎——
# 这是"上下滑动很卡"的主因。手势结束后 150ms 内恢复，滚动中背景短暂静止
# 在运动遮蔽下几乎不可察觉。
WHEEL_FREEZE_MS = 150
# 按住指针拖动（在右侧网页画布上旋转/拖动画布）与滚轮同等对待：发布一帧就是
# 一次整窗重绘 + 一次整视口 ground 重建，而此刻 Chromium 自己也要出帧。拖动
# 尾帧后 220ms 内恢复，松手时背景会跟上，手势本身看不到静止。
DRAG_FREEZE_MS = 220
# 屏幕上有**自己会动的画面**（内嵌网页里的 Three.js 画布、视频）时，把壁纸发布
# 压到 5fps：这些画面每 16ms 就要一次合成，壁纸 24fps 的整窗重绘会和它抢同一条
# GUI 线程。5fps 的壁纸在被网页盖住大半的窗口里看不出来，画布却拿回了帧预算。
LIVE_MEDIA_INTERVAL_MS = 200
# 巡检"自己会动的画面"的间隔。只在右侧工作区可见时才扫它自己的子树，避免每次
# 都对整窗 findChildren。
LIVE_MEDIA_SCAN_MS = 1000
_INPUT_EVENTS = frozenset({
    QEvent.Type.MouseMove,
    QEvent.Type.MouseButtonPress,
    QEvent.Type.MouseButtonRelease,
    QEvent.Type.MouseButtonDblClick,
    QEvent.Type.Wheel,
    QEvent.Type.KeyPress,
})


class _WallpaperComposer(QObject):
    """在工作线程把视频帧一路加工成"能直接贴"的三张图。

    过去 GPU 回读（toImage）、全窗构图重采样、曝光烘焙、磨砂软化、亮度采样
    全在 GUI 线程逐帧串行，一帧 15-30ms——动态壁纸模式下剩余卡顿的大头。
    这里全部离线完成；产出与旧的逐帧懒构图逐像素一致。
    """

    published = Signal(QImage, QImage, QImage, int)

    def compose(self, frame, params, serial):
        try:
            image = frame.toImage()
            if image.isNull():
                self.published.emit(QImage(), QImage(), QImage(), serial)
                return
            size = QSize(params["width"], params["height"])
            full = compose_background_image(image, size, params["fit"], params["position"],
                                            params["zoom"], params["focus_x"], params["focus_y"])
            if params["effects"]:
                shade_painter = QPainter(full)
                paint_wallpaper_shade(shade_painter, full.rect())
                shade_painter.end()
            # 动画主题使用清晰原帧；普通壁纸仍保留原有磨砂 backdrop。
            soft = full
            if not params["effects"]:
                small = full.scaled(max(1, full.width() // 4), max(1, full.height() // 4),
                                    Qt.AspectRatioMode.IgnoreAspectRatio,
                                    Qt.TransformationMode.SmoothTransformation)
                soft = small.scaled(full.size(), Qt.AspectRatioMode.IgnoreAspectRatio,
                                    Qt.TransformationMode.SmoothTransformation)
            # 供 desktop_scrim 采样亮度的小图，KeepAspectRatio 保证横纵折算一致。
            tint = full.scaled(96, 96, Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.FastTransformation)
            self.published.emit(full, soft, tint, serial)
        except Exception:
            _LOG.warning("动态壁纸帧合成失败 (serial=%s)", serial, exc_info=True)
            self.published.emit(QImage(), QImage(), QImage(), serial)


class WallpaperMotion(QObject):
    job = Signal(object, object, int)
    framePresented = Signal(int)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self._active = False
        self._closed = False
        self._seeking = False
        self._source_pending = False
        self._signature = None
        self._revealing = False
        self._reveal_pending = False
        self._frame_clock = QElapsedTimer()
        self._input_clock = QElapsedTimer()
        self._wheel_clock = QElapsedTimer()
        self._drag_clock = QElapsedTimer()
        self._live_widgets = []
        self._live_scan_at = 0.
        self._serial = 0
        self._composing = False
        self._pending = None
        self._params = None
        self._stream = None
        self._presented_clock = 0.
        self._presented_position = 0
        self._audio = QAudioOutput(self)
        self._audio.setMuted(True)
        self._sink = QVideoSink(self)
        self._sink.videoFrameChanged.connect(self._frame)
        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._audio)
        self._player.setVideoSink(self._sink)
        self._player.mediaStatusChanged.connect(self._status)
        self._player.positionChanged.connect(self._position)
        self._player.errorOccurred.connect(self._failed)
        # 逐帧加工全部离线：GUI 线程每帧只剩两次位图上传加贴图。
        self._thread = QThread(self)
        self._composer = _WallpaperComposer()
        self._composer.moveToThread(self._thread)
        self.job.connect(self._composer.compose)
        self._composer.published.connect(self._composed)
        self._thread.start()
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.stop)
        window.installEventFilter(self)
        self.sync_source()

    def sync_source(self):
        path = Path(getattr(self.window, "background_image_path", ""))
        try:
            signature = (str(path), path.stat().st_mtime_ns, path.stat().st_size)
        except OSError:
            signature = (str(path), None, None)
        enabled = bool(getattr(self.window, "_wallpaper_effects_active", False))
        signature = (*signature, enabled)
        if signature == self._signature:
            return
        self._signature = signature
        self._active = False
        self._source_pending = False
        if self._stream is not None:
            stream, self._stream = self._stream, None
            stream.stop_stream()
        self._player.stop()
        try:
            matches = (enabled and REVEAL_VIDEO.is_file() and path.is_file()
                       and path.stat().st_size == REVEAL_POSTER.stat().st_size
                       and hashlib.sha256(path.read_bytes()).digest()
                       == hashlib.sha256(REVEAL_POSTER.read_bytes()).digest())
        except OSError:
            matches = False
        if matches and not self._closed:
            self._active = True
            if QCoreApplication.instance().property("codepulse.startup_stream"):
                return  # startup already owns the decoder; attach in finish()
            self._seeking = True
            self._source_pending = True
            self._player.setSource(QUrl.fromLocalFile(str(REVEAL_VIDEO.resolve())))

    def _visible(self):
        return self.window.isVisible() and not self.window.isMinimized()

    def attach_stream(self, stream):
        self._serial += 1  # discard an old local decoder's in-flight composition
        self._player.stop()
        self._player.setSource(QUrl())
        self._source_pending = False
        self._seeking = False
        self._pending = None
        self._stream = stream

    def begin_reveal(self):
        """Rewind while hidden; finish() attaches the overlay before we play."""
        if not self._active or self._closed:
            return False
        self._revealing = True
        self._reveal_pending = True
        self._player.pause()
        self._player.setPosition(REVEAL_START_MS)
        return True

    def adopt_reveal(self, player, sink, audio):
        """Continue the splash decoder at its color frame without a second seek."""
        if not self._active or self._closed:
            return False
        self._revealing = True
        self._reveal_pending = True
        self._pending = None
        self._sink.videoFrameChanged.disconnect(self._frame)
        self._player.mediaStatusChanged.disconnect(self._status)
        self._player.positionChanged.disconnect(self._position)
        self._player.errorOccurred.disconnect(self._failed)
        self._player.stop()
        self._player.setVideoSink(None)
        self._player.deleteLater()
        self._sink.deleteLater()
        self._audio.deleteLater()
        self._player, self._sink, self._audio = player, sink, audio
        for component in (player, sink, audio):
            component.setParent(self)
        sink.videoFrameChanged.connect(self._frame)
        player.mediaStatusChanged.connect(self._status)
        player.positionChanged.connect(self._position)
        player.errorOccurred.connect(self._failed)
        self._seeking = False
        self._source_pending = False
        return True

    def start_reveal(self):
        self._reveal_pending = False
        self._sync_playback()

    def end_reveal(self):
        self._revealing = False
        self._reveal_pending = False
        if not self._active or self._closed:
            return
        # Normal completion keeps playing the exact same timeline. Only an
        # early skip needs to jump past the unfinished wireframe segment.
        if self._player.position() < LOOP_START_MS:
            self._publish_image(QImage(str(REVEAL_POSTER)))
            self._player.setPosition(LOOP_START_MS)
        self._sync_playback()

    def _sync_playback(self):
        if not self._active or self._closed or self._reveal_pending:
            return
        should_play = self._visible() and not self._live_workspace_occluded()
        if self._stream is not None:
            self._stream.set_stream_playing(should_play)
            return
        if not should_play:
            if self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self._player.pause()
        elif self._player.mediaStatus() in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferingMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.StalledMedia,
        ) and self._player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            # Seeking is asynchronous. A Show event can precede completion of
            # the initial seek; waiting for position >= LOOP_START_MS here
            # leaves a loaded video paused forever.
            self._player.play()

    def _status(self, status):
        if not self._active or self._closed:
            return
        if status == QMediaPlayer.MediaStatus.LoadedMedia:
            if self._source_pending:
                # Qt also emits LoadedMedia after a seek. Reapplying the
                # initial position there cancels loop/handoff seeks and makes
                # the wallpaper visibly hesitate or jump backwards.
                self._source_pending = False
                self._player.setPosition(REVEAL_START_MS if self._revealing else LOOP_START_MS)
                self._seeking = False
            QTimer.singleShot(0, self, self._sync_playback)
        elif status == QMediaPlayer.MediaStatus.BufferedMedia:
            QTimer.singleShot(0, self, self._sync_playback)
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._player.setPosition(LOOP_RESTART_MS)
            if self._visible():
                self._player.play()
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._failed()

    def _position(self, position):
        if self._active and not self._closed and not self._seeking and position >= LOOP_END_MS:
            self._seeking = True
            self._player.setPosition(LOOP_RESTART_MS)
            self._seeking = False

    def _frame(self, frame):
        if (not self._active or self._closed or not self._visible() or not frame.isValid()):
            return
        if self._revealing:
            # 入场动画期间，Reveal 浮层自己逐帧合成整幅画面；再把同一帧发布给
            # 被盖住的窗口和面板等于每帧做两份整窗重绘——入场发糊的根源。
            return
        if 0 <= frame.startTime() < LOOP_START_MS * 1000:
            return
        # 滚轮/拖动期间整段冻结发布，保住 Qt 的滚动位块传输；打字/点击仍有
        # 交互降帧，壁纸不至于在打字时也完全停住。
        if self._scrolling() or self._live_workspace_occluded():
            return
        transcript = getattr(self.window, 'transcript', None)
        if transcript is not None and (getattr(transcript, '_restore_depth', 0) > 0 or getattr(transcript, '_live_resize', False)):
            return
        # 网页画布、视频或对话流式输出正在自己刷新时，壁纸让出帧预算：24fps 的整窗重绘会
        # 直接吃掉大量 GUI 帧时间。
        busy = bool(getattr(self.window, 'busy', False))
        if ((busy or self._live_media_visible()) and self._frame_clock.isValid()
                and self._frame_clock.elapsed() < LIVE_MEDIA_INTERVAL_MS):
            return
        # The source is already 24 fps. Windows delivers adjacent frames in
        # ~31/47ms bursts; a 38ms wall-clock gate discards valid frames and
        # reduces idle playback to 15-17 fps. The one-job/latest-wins queue
        # bounds background work; throttle only during real interaction.
        if (self._frame_clock.isValid() and self._input_clock.isValid()
                and self._input_clock.elapsed() < INPUT_ACTIVE_MS
                and self._frame_clock.elapsed() < MOTION_INTERVAL_BUSY_MS):
            return
        self._frame_clock.start()
        if self._composing:
            # 上一帧还在加工：留最新的一帧，先到的作废（latest-wins）。
            self._pending = frame
            return
        self._dispatch(frame)

    def _scrolling(self):
        if self._wheel_clock.isValid() and self._wheel_clock.elapsed() < WHEEL_FREEZE_MS:
            return True
        if self._drag_clock.isValid() and self._drag_clock.elapsed() < DRAG_FREEZE_MS:
            return True
        view = getattr(self.window, 'transcript', None)
        if view is None:
            return False
        wheel = getattr(view, '_wheel_scroll', None)
        return view.verticalScrollBar().isSliderDown() or wheel is not None and wheel.timer.isActive()

    def _live_media_visible(self):
        """右侧工作区里有没有正在自己刷新的画面（网页画布/视频）。

        只在这个区域可见时才扫它自己的子树，并对命中的控件缓存一秒：新建标签页
        或视频控件最迟一秒后加入，而每帧都做一次整窗 `findChildren` 会把省下来的
        帧预算又还回去。
        """
        workspace = getattr(self.window, 'file_workspace', None)
        try:
            if workspace is None or not workspace.isVisible():
                return False
        except RuntimeError:
            return False
        now = time.monotonic()
        if (now - self._live_scan_at) * 1000 >= LIVE_MEDIA_SCAN_MS:
            self._live_scan_at = now
            probe = 'theme_live_surface'
            found = []
            pending = [child for child in workspace.children() if child.isWidgetType()]
            while pending:
                widget = pending.pop()
                check = getattr(widget, probe, None)
                if callable(check):
                    try:
                        if check():
                            found.append(widget)
                    except RuntimeError:
                        continue
                if widget.property('_codepulseDeferredTheme'):
                    continue
                for child in widget.children():
                    if child.isWidgetType():
                        pending.append(child)
            self._live_widgets = found
        for widget in self._live_widgets:
            try:
                if widget.isVisible():
                    return True
            except RuntimeError:
                continue
        return False

    def note_live_media_changed(self):
        """Force re-evaluation of active WebGL/video occlusion immediately on tab/expand switch."""
        self._live_scan_at = 0.0
        self._live_widgets = []
        if self._active and not self._closed:
            self._sync_playback()

    def _live_workspace_occluded(self):
        """True when an enlarged or expanded workspace with live HTML/video dominates the window."""
        workspace = getattr(self.window, 'file_workspace', None)
        try:
            if workspace is None or not workspace.isVisible():
                return False
            win_w = max(1, self.window.width()) if hasattr(self.window, 'width') else 1
            dominant = bool(getattr(workspace, 'expanded', False)) or workspace.width() >= win_w * 0.45
            if not dominant:
                return False
        except RuntimeError:
            return False
        return self._live_media_visible()

    def _exposed_window_region(self):
        """Return visible window region excluding opaque live preview rects when active."""
        window = self.window
        rect = window.rect()
        if rect.isEmpty() or not self._live_widgets:
            return None
        region = QRegion(rect)
        subtracted = False
        for widget in self._live_widgets:
            try:
                if not widget.isVisible():
                    continue
                target = widget.theme_live_rect() if hasattr(widget, 'theme_live_rect') else widget
                if target is None or not target.isVisible():
                    continue
                area = QRect(target.mapTo(window, QPoint(0, 0)), target.size()).intersected(rect)
                if not area.isEmpty():
                    region = region.subtracted(QRegion(area))
                    subtracted = True
            except RuntimeError:
                continue
        if not subtracted or region.isEmpty():
            return None
        return region

    def note_input(self, kind, *, buttons=Qt.MouseButton.NoButton):
        # Hovering is cheap input, not a reason to reduce video cadence. Both
        # the app filter and the window filter forward mouse moves here.
        if kind == QEvent.Type.MouseMove and buttons == Qt.MouseButton.NoButton:
            return
        if kind == QEvent.Type.Wheel:
            self._wheel_clock.start()
        if kind == QEvent.Type.MouseMove:
            # 指针按住移动 = 正在拖画布/滑杆。鼠标没被按下时 Chromium 也可能
            # 发带按键位的移动事件，靠释放事件把它清掉即可（150ms 后自然过期）。
            self._drag_clock.start()
        if kind in _INPUT_EVENTS:
            self._input_clock.start()

    def _dispatch(self, frame):
        window = self.window
        ratio = window.devicePixelRatioF()
        self._composing = True
        self._serial += 1
        self._params = {
            "position_ms": max(0, frame.startTime() // 1000),
            "source_clock": getattr(frame, "clock", 0.),
            "width": max(1, round(window.width() * ratio)),
            "height": max(1, round(window.height() * ratio)),
            "ratio": ratio,
            # 裸 QWidget（测试窗口）没有取景字段：缺省值与真实窗口的默认一致。
            "fit": getattr(window, "background_fit", "fit"),
            "position": getattr(window, "background_position", "center"),
            "zoom": getattr(window, "background_zoom", 1.),
            "focus_x": getattr(window, "background_focus_x", .5),
            "focus_y": getattr(window, "background_focus_y", .5),
            "effects": bool(getattr(window, "_wallpaper_effects_active", False)),
            "theme": theme.current(),
        }
        self.job.emit(frame, self._params, self._serial)

    def _composed(self, full, soft, tint, serial):
        self._composing = False
        pending, self._pending = self._pending, None
        params = self._params
        if full.isNull():
            if pending is not None and not self._closed and self._active and not self._revealing:
                self._dispatch(pending)
            return
        if serial != self._serial or self._closed or not self._active or self._revealing or params is None:
            return
        if self._scrolling() or self._live_workspace_occluded():
            # A frame already being composed when scrolling began must obey
            # the same gate. The decoder keeps running and resumes publication
            # with a fresh frame as soon as interaction finishes.
            return
        window = self.window
        # Size changes must not starve publication: a continuous native resize
        # can outrun every worker job. Paint the latest completed snapshot to
        # the current bounds; the next job picks up the latest geometry/DPR.
        pixmap = QPixmap.fromImage(full)
        pixmap.setDevicePixelRatio(params["ratio"])
        soft_pixmap = pixmap if params["effects"] else QPixmap.fromImage(soft)
        soft_pixmap.setDevicePixelRatio(params["ratio"])
        window._background_pixmap = pixmap
        window._background_scaled = pixmap
        window._glass_background_scaled = soft_pixmap
        window._background_motion_key = pixmap.cacheKey()
        # 键与 `_paint_background_image` 的懒构图键一致：首次绘制直接命中缓存，
        # GUI 线程不再构图。
        window._background_cache_key = (
            window.width(), window.height(), params["ratio"], pixmap.cacheKey(),
            params["fit"], params["position"], params["zoom"], params["focus_x"],
            params["focus_y"], params["theme"])
        window._background_tint_sample = (pixmap.cacheKey(), tint)
        self._presented_clock = params["source_clock"]
        self._presented_position = params["position_ms"]
        exposed = self._exposed_window_region() if self._live_media_visible() else None
        if exposed is not None:
            window.update(exposed)
        else:
            window.update()
        refresh = getattr(window, "_refresh_background_surfaces", None)
        if refresh is not None:
            refresh()
        composer = getattr(window, "composer", None)
        if composer is not None:
            composer.update()
        self.framePresented.emit(params["position_ms"])
        if pending is not None and not self._closed and self._active and not self._revealing:
            self._dispatch(pending)

    def _publish_image(self, image):
        """静态回退路径（海报/换图）：仍走窗口的懒构图，一次构图后长期缓存。"""
        self.window._background_pixmap = QPixmap.fromImage(image)
        self.window._background_cache_key = None
        self.window.update()
        refresh = getattr(self.window, "_refresh_background_surfaces", None)
        if refresh is not None:
            refresh()
        composer = getattr(self.window, "composer", None)
        if composer is not None:
            composer.update()

    def _failed(self, *_):
        if self._revealing and not self._closed:
            # A decoder failure during the intro must leave a usable color
            # wallpaper, rather than freezing the unfinished grid behind chat.
            self._publish_image(QImage(str(REVEAL_POSTER)))
        self._active = False
        self._player.stop()

    def stop(self) -> None:
        self._closed = True
        self._active = False
        self._player.stop()
        if self._stream is not None:
            stream, self._stream = self._stream, None
            stream.stop_stream()
        if self._thread.isRunning():
            self._thread.quit()
            self._thread.wait(2000)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QEvent.Type.Close:
            self.stop()
        elif kind in _INPUT_EVENTS:
            self.note_input(kind, buttons=event.buttons() if kind == QEvent.Type.MouseMove
                            else Qt.MouseButton.NoButton)
        elif kind in (QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.WindowStateChange):
            # Evaluate after Qt has applied the new visibility/window state.
            QTimer.singleShot(0, self, self._sync_playback)
        return False
