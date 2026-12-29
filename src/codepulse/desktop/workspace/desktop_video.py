"""Local video surface with a retained poster and controls over the picture."""
from pathlib import Path
import time

from PySide6.QtCore import (QEasingCurve, QElapsedTimer, QEvent, QPoint, QPropertyAnimation, Property,
                            QRect, QRectF, QSize, Qt, QTimer, QUrl, Signal)
from PySide6.QtGui import QColor, QGuiApplication, QImage, QLinearGradient, QPainter, QPainterPath, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaMetaData, QMediaPlayer, QVideoSink
from PySide6.QtWidgets import (QGraphicsOpacityEffect, QHBoxLayout, QLabel, QPushButton, QSlider, QStyle,
                               QStyleOptionSlider, QVBoxLayout, QWidget)


def _time(milliseconds):
    seconds = max(0, milliseconds // 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


# 画面/图片到预览面板边缘的留白（设计像素）。图片页 `_size_image()` 的 `+16`
# 也是左右各 8：两个媒体页切来切去时，四周留白必须是同一档，不能一张贴边、
# 一张缩进。24 试过太散、16 用户仍嫌远，收到 8——卡片靠圆角和描边跟画布分开，
# 不需要靠留白"托起来"。
STAGE_MARGIN = 8
# 控制条整体高度。旧版 88 太厚，画面被吃掉一条；80 刚好放下
# 「按钮行(32) + 间距(6) + 进度条(14) + 上下内边距」。
CONTROLS_HEIGHT = 80
# 控制条上的圆形按钮：32 是拇指友好的下限，圆角取半径即为正圆。
BUTTON_SIZE = 32
# 音量滑杆展开后的总宽（按钮 + 滑杆）。
REVEAL_WIDTH = 104


def _outline_color():
    """卡片边缘的一像素描边：浅色档压暗、深色档提亮，与灯箱同一口径。"""
    from codepulse.desktop.theme import desktop_theme as theme
    return QColor(255, 255, 255, 30) if theme.is_dark() else QColor(0, 0, 0, 26)


class VideoSurface(QWidget):
    frameReady = Signal()
    clicked = Signal()
    _DRAG_FRAME_INTERVAL = 1.0 / 30
    # 画面四角做圆角；控制条盖在底部，它的渐变要用同半径裁掉底角。
    CORNER_RADIUS = 12

    def __init__(self, parent):
        super().__init__(parent)
        self.image = QImage()
        self.outline = _outline_color()
        self._live_resize = False
        self._next_decode_at = 0.0
        self._clip_cache = None
        self._scaled_cache = None
        self.sink = QVideoSink(self)
        self.sink.videoFrameChanged.connect(self._frame)

    def set_live_resize(self, active: bool):
        active = bool(active)
        if active == self._live_resize:
            return
        self._live_resize = active
        self._next_decode_at = 0.0
        if not active:
            self._scaled_cache = None
            self.update()

    def _frame(self, frame):
        # EndOfMedia sends an invalid frame. Keep the last picture on screen.
        if not frame.isValid():
            return
        if self._live_resize:
            now = time.monotonic()
            if now < self._next_decode_at:
                return
            # 以目标节拍限流，给解码回调留四分之一帧的抖动余量。直接从每次
            # 到达时间再等 40ms 会把 30fps 的源固定丢成 15fps。
            interval = self._DRAG_FRAME_INTERVAL
            self._next_decode_at = max(self._next_decode_at + interval, now + interval * .75)
        image = frame.toImage()
        if not image.isNull():
            self._scaled_cache = None
            self.image = image
            self.update()
            self.frameReady.emit()

    def _rounded_path(self):
        size = (self.width(), self.height())
        cached = self._clip_cache
        if cached is not None and cached[0] == size:
            return cached[1]
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), self.CORNER_RADIUS, self.CORNER_RADIUS)
        self._clip_cache = (size, path)
        return path

    def _scaled_pixmap(self, dpr: float):
        if self.image.isNull() or self.width() <= 0 or self.height() <= 0:
            return None
        phys_w = max(1, round(self.width() * dpr))
        phys_h = max(1, round(self.height() * dpr))
        scaled_phys = self.image.size().scaled(phys_w, phys_h, Qt.AspectRatioMode.KeepAspectRatio)
        key = (self.image.cacheKey(), scaled_phys.width(), scaled_phys.height())
        cached = self._scaled_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        if scaled_phys.width() < self.image.width() or scaled_phys.height() < self.image.height():
            scaled_img = self.image.scaled(
                scaled_phys, Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation)
            pix = QPixmap.fromImage(scaled_img)
        else:
            pix = QPixmap.fromImage(self.image)
        pix.setDevicePixelRatio(dpr)
        self._scaled_cache = (key, pix)
        return pix

    def paintEvent(self, event):
        dpr = self.devicePixelRatioF() or 1.0
        with QPainter(self) as painter:
            path = self._rounded_path()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setClipPath(path)
            if self._live_resize and not self.image.isNull():
                # 不透明画面铺满时不必先把整块涂黑；保留透明帧和黑边的底色。
                size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
                if size != self.size() or self.image.hasAlphaChannel():
                    painter.fillRect(self.rect(), QColor("#111111"))
                target = QRectF((self.width()-size.width())/2, (self.height()-size.height())/2,
                                size.width(), size.height())
                painter.drawImage(target, self.image)
            else:
                painter.fillRect(self.rect(), QColor("#111111"))
                if not self.image.isNull():
                    pix = self._scaled_pixmap(dpr)
                    if pix is not None:
                        logical_w = pix.width() / dpr
                        logical_h = pix.height() / dpr
                        size = QSize(round(logical_w), round(logical_h)).scaled(
                            self.size(), Qt.AspectRatioMode.KeepAspectRatio)
                        target = QRectF((self.width()-size.width())/2, (self.height()-size.height())/2,
                                        size.width(), size.height())
                        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                        painter.drawPixmap(target, pix, QRectF(0, 0, pix.width(), pix.height()))
            painter.setClipping(False)
            # 描边走形状内侧：黑卡片压在浅色画布上时，这一像素就是它的边界。
            from codepulse.desktop.theme import desktop_theme as theme
            theme.paint_outline(painter, QRectF(self.rect()), self.CORNER_RADIUS, self.outline)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class VideoControls(QWidget):
    def paintEvent(self, event):
        with QPainter(self) as painter:
            # 控制条贴着画面底部：渐变只裁掉两个底角，与画面的圆角对齐。
            radius = VideoSurface.CORNER_RADIUS
            rect = QRectF(self.rect())
            path = QPainterPath()
            path.moveTo(rect.left(), rect.top())
            path.lineTo(rect.left(), rect.bottom()-radius)
            path.quadTo(rect.left(), rect.bottom(), rect.left()+radius, rect.bottom())
            path.lineTo(rect.right()-radius, rect.bottom())
            path.quadTo(rect.right(), rect.bottom(), rect.right(), rect.bottom()-radius)
            path.lineTo(rect.right(), rect.top())
            path.closeSubpath()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setClipPath(path)
            gradient = QLinearGradient(0, 0, 0, self.height())
            gradient.setColorAt(0, QColor(0, 0, 0, 0))
            gradient.setColorAt(.55, QColor(0, 0, 0, 72))
            gradient.setColorAt(1, QColor(0, 0, 0, 190))
            painter.fillRect(self.rect(), gradient)


class ScrubSlider(QSlider):
    """时间轴滑杆：点轨道任意处直接跳到该处，按住可拖动刮擦。

    QSlider 默认点击只是“朝点击方向翻一页”，对播放器来说等于不可用；
    这里改成像成熟播放器那样按下即定位、拖动连续跟随，并给出悬浮时间提示。
    键盘（方向键/PgUp/PgDn/Home/End）和滚轮也按步长跳转，走同一个 sliderMoved
    通道，供上层做节流定位。
    """

    def __init__(self, parent=None, *, tooltip=True):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self._bubble = QLabel(self) if tooltip else None
        if self._bubble is not None:
            self._bubble.setStyleSheet(
                "color:white; background:rgba(0,0,0,180); border-radius:4px; padding:3px 7px; font-size:12px;")
            self._bubble.hide()

    def _value_at(self, x):
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        style = self.style()
        groove = style.subControlRect(QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderGroove, self)
        handle = style.subControlRect(QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, self)
        span = groove.width() - handle.width()
        if span <= 0:
            return self.value()
        offset = min(max(x - groove.left() - handle.width()/2, 0.0), float(span))
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), round(offset), span)

    def _seek_to(self, x):
        value = self._value_at(x)
        self.setValue(value)
        self.sliderMoved.emit(value)
        return value

    def _step_to(self, value):
        value = min(max(value, self.minimum()), self.maximum())
        self.setValue(value)
        self.sliderMoved.emit(value)

    def _update_bubble(self, x, value=None):
        if self._bubble is None:
            return
        if value is None:
            value = self._value_at(x)
        text = _time(value)
        if text != self._bubble.text():
            self._bubble.setText(text)
            self._bubble.adjustSize()
        left = min(max(round(x - self._bubble.width()/2), 0), max(0, self.width() - self._bubble.width()))
        pos = QPoint(left, -self._bubble.height() - 6)
        if self._bubble.pos() != pos:
            self._bubble.move(pos)
        if not self._bubble.isVisible():
            self._bubble.show()
            self._bubble.raise_()

    def _set_hover(self, hovered):
        if self.property("hover") == hovered:
            return
        self.setProperty("hover", hovered)
        self.style().unpolish(self)
        self.style().polish(self)

    def enterEvent(self, event):
        self._set_hover(True)
        self._update_bubble(event.position().x())
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_hover(False)
        if self._bubble is not None:
            self._bubble.hide()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.maximum() > self.minimum():
            self.setSliderDown(True)
            self.sliderPressed.emit()
            value = self._seek_to(event.position().x())
            self._update_bubble(event.position().x(), value)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.isSliderDown():
            value = self._seek_to(event.position().x())
            event.accept()
        else:
            super().mouseMoveEvent(event)
            value = None
        self._update_bubble(event.position().x(), value)

    def mouseReleaseEvent(self, event):
        if self.isSliderDown() and event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(False)
            self.sliderReleased.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta and self.maximum() > self.minimum():
            self._step_to(self.value() + (1 if delta > 0 else -1) * self.singleStep())
            event.accept()
            return
        super().wheelEvent(event)

    def keyPressEvent(self, event):
        key = event.key()
        if self.maximum() > self.minimum():
            if key in (Qt.Key.Key_Left, Qt.Key.Key_Down):
                self._step_to(self.value() - self.singleStep())
            elif key in (Qt.Key.Key_Right, Qt.Key.Key_Up):
                self._step_to(self.value() + self.singleStep())
            elif key == Qt.Key.Key_PageDown:
                self._step_to(self.value() - self.pageStep())
            elif key == Qt.Key.Key_PageUp:
                self._step_to(self.value() + self.pageStep())
            elif key == Qt.Key.Key_Home:
                self._step_to(self.minimum())
            elif key == Qt.Key.Key_End:
                self._step_to(self.maximum())
            else:
                super().keyPressEvent(event)
                return
            event.accept()
            return
        super().keyPressEvent(event)


class VolumeControl(QWidget):
    """Reveal the slider to the left while keeping the speaker anchored."""

    def __init__(self, button, slider, parent):
        super().__init__(parent)
        self.button, self.slider = button, slider
        button.setParent(self)
        slider.setParent(self)
        self.setFixedSize(BUTTON_SIZE, BUTTON_SIZE)
        self.slider.hide()
        self.animation = QPropertyAnimation(self, b"revealWidth", self)
        self.animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.animation.finished.connect(self._settled)
        self.close_timer = QTimer(self)
        self.close_timer.setSingleShot(True)
        self.close_timer.setInterval(150)
        self.close_timer.timeout.connect(self._close_if_outside)
        button.installEventFilter(self)
        slider.installEventFilter(self)
        slider.sliderReleased.connect(self.close_timer.start)

    def _set_width(self, width):
        self.setFixedWidth(width)

    revealWidth = Property(int, QWidget.width, _set_width)

    def _reveal(self, expanded):
        self.close_timer.stop()
        self.animation.stop()
        target = REVEAL_WIDTH if expanded else BUTTON_SIZE
        if expanded:
            self.slider.show()
        self.animation.setDuration(
            max(1, round(300 * abs(target - self.width()) / (REVEAL_WIDTH - BUTTON_SIZE))))
        self.animation.setStartValue(self.width())
        self.animation.setEndValue(target)
        self.animation.start()

    def _settled(self):
        if self.width() == BUTTON_SIZE:
            self.slider.hide()

    def _close_if_outside(self):
        if not self.underMouse() and not self.slider.isSliderDown():
            self._reveal(False)

    def enterEvent(self, event):
        self._reveal(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.close_timer.start()
        super().leaveEvent(event)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.FocusIn:
            self._reveal(True)
        elif event.type() == QEvent.Type.FocusOut:
            self.close_timer.start()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        self.button.setGeometry(self.width()-BUTTON_SIZE, 0, BUTTON_SIZE, BUTTON_SIZE)
        self.slider.setGeometry(self.width()-REVEAL_WIDTH, 6, REVEAL_WIDTH-BUTTON_SIZE-6, 20)
        super().resizeEvent(event)

    def hideEvent(self, event):
        self.animation.stop()
        self.close_timer.stop()
        self.setFixedWidth(BUTTON_SIZE)
        self.slider.hide()
        super().hideEvent(event)


class VideoPreview(QWidget):
    SEEK_INTERVAL_MS = 160   # 刮擦时节流：播放器最多每 160ms 落一次定位，松手补一次终值。
    IDLE_HIDE_MS = 2500      # 播放中鼠标静止这么久后隐藏控制条。
    LEAVE_HIDE_MS = 600      # 鼠标离开画面后更快隐藏。

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("workspaceVideoPreview")
        from codepulse.desktop.theme import desktop_theme as theme
        # 背景透明：图片页也是透出 FileWorkspace 的 canvas/壁纸，视频页自己再铺一层
        # 实色会在切页时变成"一块突然出现的白板"，动画主题下还会把壁纸挡掉。
        theme.style_widget(self, "QWidget#workspaceVideoPreview { background:transparent; }")
        self.setMinimumWidth(0)
        self.path = None
        self._priming = False
        self._pending_seek = None
        self._layout_signature = None
        self._live_resize = False
        self._overlays_raised = False
        self._meta_size = QSize()
        self.video = VideoSurface(self)
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setVolume(.6)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoSink(self.video.sink)
        self.video.frameReady.connect(self._frame_ready)
        self.video.clicked.connect(self.toggle)
        self.controls = VideoControls(self.video)
        layout = QVBoxLayout(self.controls)
        layout.setContentsMargins(14, 18, 14, 8)
        layout.setSpacing(6)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.play_button = self._button("play", "播放", self.toggle)
        row.addWidget(self.play_button)
        self.clock = QLabel("0:00 / 0:00")
        self.clock.setObjectName("videoClock")
        row.addWidget(self.clock)
        row.addStretch()
        self.mute_button = self._button("volume", "静音", self._mute)
        self.volume = ScrubSlider(tooltip=False)
        self.volume.setRange(0, 100)
        self.volume.setSingleStep(5)
        self.volume.setPageStep(10)
        self.volume.setValue(60)
        self.volume.setAccessibleName("视频音量")
        self.volume.valueChanged.connect(self._volume)
        self.volume_control = VolumeControl(self.mute_button, self.volume, self.controls)
        row.addWidget(self.volume_control)
        layout.addLayout(row)
        self.position = ScrubSlider()
        self.position.setRange(0, 0)
        self.position.setAccessibleName("视频进度")
        self.position.setSingleStep(5000)
        self.position.setPageStep(10000)
        self.position.sliderMoved.connect(self._scrub)
        self.position.sliderReleased.connect(self._flush_seek)
        layout.addWidget(self.position)
        self.status = QLabel(self.video)
        self.status.setWordWrap(True)
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status.setStyleSheet("color:white; background:rgba(0,0,0,150); border-radius:8px; padding:12px;")
        self.status.hide()
        self.controls.setStyleSheet(
            "QWidget { background:transparent; color:white; border:none; }"
            "QPushButton { padding:0; border-radius:16px; }"
            "QPushButton:hover, QPushButton:focus { background:rgba(255,255,255,38); }"
            "QLabel { font-size:12px; }"
            "QLabel#videoClock { color:rgba(255,255,255,208); }"
            "QSlider::groove:horizontal { height:4px; background:rgba(255,255,255,70); border-radius:2px; }"
            "QSlider::sub-page:horizontal { background:rgba(255,255,255,235); border-radius:2px; }"
            "QSlider::handle:horizontal { width:10px; margin:-3px 0; background:white; border-radius:5px; }"
            "QSlider[hover=\"true\"]::groove:horizontal { height:6px; border-radius:3px; }"
            "QSlider[hover=\"true\"]::handle:horizontal { width:12px; margin:-3px 0; border-radius:6px; }"
            "QSlider::groove:horizontal:disabled { background:rgba(255,255,255,45); }"
            "QSlider::handle:horizontal:disabled { background:rgba(255,255,255,80); }")
        self._setup_autohide()
        self.player.durationChanged.connect(self._duration)
        self.player.positionChanged.connect(self._position)
        self.player.playbackStateChanged.connect(self._state)
        self.player.seekableChanged.connect(self.position.setEnabled)
        self.player.metaDataChanged.connect(self._on_metadata_changed)
        self.player.errorOccurred.connect(self._error)
        self._seek_clock = QElapsedTimer()
        self._seek_clock.start()
        self.seek_timer = QTimer(self)
        self.seek_timer.setSingleShot(True)
        self.seek_timer.setInterval(self.SEEK_INTERVAL_MS)
        self.seek_timer.timeout.connect(self._flush_seek)

    def _button(self, symbol, title, callback):
        button = QPushButton(self.controls)
        button.setFixedSize(BUTTON_SIZE, BUTTON_SIZE)
        button.setIconSize(QSize(20, 20))
        button.setToolTip(title)
        button.setAccessibleName(title)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(callback)
        self._icon(button, symbol)
        return button

    def _icon(self, button, symbol):
        from codepulse.desktop.workspace.desktop_workspace import svg_icon
        paths = {
            "play": '<path d="m8 5 11 7-11 7Z" fill="white" stroke="none"/>',
            "pause": '<path d="M8 5v14M16 5v14" stroke-width="4"/>',
            "volume": '<path d="M11 4 6 8H3v8h3l5 4Z"/><path d="M15 8a6 6 0 0 1 0 8m3-11a10 10 0 0 1 0 14"/>',
            "muted": '<path d="M11 4 6 8H3v8h3l5 4Z"/><path d="m16 9 6 6m0-6-6 6"/>',
        }
        button.setIcon(svg_icon(paths[symbol], "#ffffff", self.devicePixelRatioF(), 20))

    def _setup_autohide(self):
        """播放中空闲自动隐藏控制条；画面里一动鼠标或暂停就立刻恢复。

        淡出靠临时挂上的 QGraphicsOpacityEffect，淡完或唤醒就摘掉：
        效果常驻时控制条**每次重绘都要先整条画进一张位图**，拖进度条时
        小圆点会被这份开销拖得卡顿，平时必须保持零效果的直绘路径。
        """
        self.controls_fade = None
        self.idle_timer = QTimer(self)
        self.idle_timer.setSingleShot(True)
        self.idle_timer.timeout.connect(self._fade_controls_out)
        self.video.setMouseTracking(True)
        self.controls.setMouseTracking(True)
        self.video.installEventFilter(self)
        for child in self.video.findChildren(QWidget):
            child.installEventFilter(self)

    def eventFilter(self, watched, event):
        etype = event.type()
        if etype in (QEvent.Type.Enter, QEvent.Type.MouseMove):
            self._wake_controls()
        elif etype == QEvent.Type.Leave and self._playing():
            self.idle_timer.start(self.LEAVE_HIDE_MS)
        return super().eventFilter(watched, event)

    def _playing(self):
        return not self._priming and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState

    def apply_theme(self):
        """主题切换后重取描边色并重绘。

        `FileWorkspace` 是延后刷新的边界，面板不可见时整棵子树不会被重新贴模板；
        描边色是逐帧现取的，这里只需要把画面标脏一次。
        """
        self.video.outline = _outline_color()
        self.video.update()

    def theme_live_surface(self):
        """播放中的画面会被主题切换的旧帧遮罩冻住，必须自报家门让遮罩挖洞。"""
        return self.isVisible() and self._playing()

    def paintEvent(self, event):
        """只画卡片外圈的投影。

        画面是子控件、每一帧都在重绘，投影要是画进 VideoSurface 就等于按帧率
        重算十层圆角矩形；画在父层则只在尺寸/主题变化时刷一次。
        """
        if self._live_resize or not self.video.geometry().isValid():
            return
        from codepulse.desktop.theme import desktop_theme as theme
        with QPainter(self) as painter:
            theme.paint_media_shadow(painter, QRectF(self.video.geometry()),
                                     VideoSurface.CORNER_RADIUS)

    def begin_live_resize(self):
        self._live_resize = True
        self.video.set_live_resize(True)
        return True

    def end_live_resize(self):
        if not self._live_resize:
            return
        self._live_resize = False
        self.video.set_live_resize(False)
        self.update()

    def _drop_fade(self):
        if self.controls_fade is not None:
            self.controls_fade.stop()
            self.controls_fade.deleteLater()
            self.controls_fade = None
        # setGraphicsEffect(None) 会顺带删除并摘下旧效果。
        if self.controls.graphicsEffect() is not None:
            self.controls.setGraphicsEffect(None)

    def _wake_controls(self):
        self.idle_timer.stop()
        self._drop_fade()
        if not self.controls.isVisible():
            self.controls.show()
        if self._playing():
            self.idle_timer.start(self.IDLE_HIDE_MS)

    def _fade_controls_out(self):
        # 拖动时按住不动不产生任何鼠标事件；此刻淡出会藏掉控制条、吞掉
        # 鼠标释放，sliderDown 从此卡在 True，圆点就再也不跟播放走了。
        if not self._playing() or self.position.isSliderDown() or self.volume.isSliderDown():
            return
        effect = QGraphicsOpacityEffect(self.controls)
        effect.setOpacity(1.0)
        self.controls.setGraphicsEffect(effect)
        self.controls_fade = QPropertyAnimation(effect, b"opacity", self)
        self.controls_fade.setDuration(220)
        self.controls_fade.finished.connect(self._fade_finished)
        self.controls_fade.setStartValue(1.0)
        self.controls_fade.setEndValue(0.0)
        self.controls_fade.start()

    def _fade_finished(self):
        effect = self.controls.graphicsEffect()
        if effect is not None and effect.opacity() <= 0.001:
            self.controls.hide()

    def load(self, path):
        self._finish_poster()
        self.player.stop()
        self.path = Path(path).resolve()
        self._meta_size = QSize()
        self.video.image = QImage()
        self.video.update()
        self.status.clear()
        self.status.hide()
        self.clock.setText("0:00 / 0:00")
        self.play_button.setEnabled(True)
        self.position.setRange(0, 0)
        self.position.setEnabled(False)
        self.position.setSliderDown(False)
        self._pending_seek = None
        self.seek_timer.stop()
        self._wake_controls()
        # Decode one muted frame for the poster, then pause at the beginning.
        self._muted_before_prime = self.audio.isMuted()
        self._priming = True
        self.audio.setMuted(True)
        self.player.setSource(QUrl.fromLocalFile(str(self.path)))
        self.player.play()

    def _frame_ready(self):
        image = self.video.image
        sig = (self.width(), self.height(),
               image.width() if not image.isNull() else 0,
               image.height() if not image.isNull() else 0)
        if sig != self._layout_signature:
            self._layout_video()
        if self._priming:
            QTimer.singleShot(0, self, self._finish_poster)

    def _finish_poster(self):
        if not self._priming:
            return
        self._priming = False
        self.player.pause()
        self.player.setPosition(0)
        self.audio.setMuted(self._muted_before_prime)
        self._state(self.player.playbackState())

    def toggle(self):
        if self._priming:
            self._finish_poster()
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            if self.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia:
                self.player.setPosition(0)
            self.player.play()

    def _scrub(self, value):
        if self._priming:
            return
        if self._seek_clock.elapsed() >= self.SEEK_INTERVAL_MS:
            self._apply_seek(value)
        else:
            self._pending_seek = value
            self.seek_timer.start()

    def _apply_seek(self, value):
        self._pending_seek = None
        self.seek_timer.stop()
        self._seek_clock.restart()
        self.player.setPosition(value)

    def _flush_seek(self):
        if self._pending_seek is not None and not self._priming:
            self._apply_seek(self._pending_seek)
        # 拖动全程没有鼠标移动也会让空闲计时过期；松手后重新给满宽限期。
        if self._playing():
            self.idle_timer.start(self.IDLE_HIDE_MS)

    def _duration(self, duration):
        self.position.setMaximum(duration)
        self._position(self.player.position())

    def _position(self, position):
        # 兜底：释放事件偶尔会被吞（拖动中控制条被隐藏、焦点切换等），
        # sliderDown 就卡在 True，圆点永远不动。对照全局按键状态还原物理现实。
        if self.position.isSliderDown() and not QGuiApplication.mouseButtons() & Qt.MouseButton.LeftButton:
            self.position.setSliderDown(False)
        if not self.position.isSliderDown():
            self.position.setValue(position)
        self.clock.setText(f"{_time(position)} / {_time(self.player.duration())}")

    def _state(self, state):
        playing = self._playing()
        self._icon(self.play_button, "pause" if playing else "play")
        self.play_button.setToolTip("暂停" if playing else "播放")
        if playing:
            self.idle_timer.start(self.IDLE_HIDE_MS)
        else:
            self.idle_timer.stop()
            self._wake_controls()

    def _mute(self):
        self.audio.setMuted(not self.audio.isMuted())
        muted = self.audio.isMuted()
        self._icon(self.mute_button, "muted" if muted else "volume")
        self.mute_button.setToolTip("取消静音" if muted else "静音")

    def _volume(self, value):
        self.audio.setVolume(value/100)
        muted = value == 0
        self.audio.setMuted(muted)
        self._icon(self.mute_button, "muted" if muted else "volume")
        self.mute_button.setToolTip("取消静音" if muted else "静音")

    def _error(self, *_):
        self._priming = False
        self.audio.setMuted(getattr(self, "_muted_before_prime", False))
        self.play_button.setEnabled(False)
        self.status.setText("无法解码视频，请打开文件夹后用系统播放器打开。")
        self.status.show()

    def _on_metadata_changed(self):
        meta = self.player.metaData()
        res = meta.value(QMediaMetaData.Key.Resolution)
        if isinstance(res, QSize) and res.width() > 0 and res.height() > 0:
            if res != self._meta_size:
                self._meta_size = res
                if self.video.image.isNull():
                    self._layout_video()

    def _layout_video(self):
        """按可用区等比适配，卡片居中、四周留白与图片页一致。

        旧版把画面宽度钉成整页宽，只在高度上按比例缩，于是卡片左右直接贴住
        面板边缘——切到图片页（左右各 24 留白）时整块画面会"跳"一下。
        """
        image = self.video.image
        if not image.isNull():
            img_w, img_h = image.width(), image.height()
        elif self._meta_size.width() > 0 and self._meta_size.height() > 0:
            img_w, img_h = self._meta_size.width(), self._meta_size.height()
        else:
            img_w, img_h = 0, 0
        self._layout_signature = (self.width(), self.height(), img_w, img_h)
        ratio = img_h / img_w if img_w else 9 / 16
        margin = STAGE_MARGIN
        # 面板比两倍留白还窄时不能算出负数宽高。
        margin = min(margin, max(0, (min(self.width(), self.height()) - 2) // 2))
        available_w = max(1, self.width() - 2 * margin)
        available_h = max(1, self.height() - 2 * margin)
        width = available_w
        height = round(width * ratio)
        if height > available_h:
            height = available_h
            width = max(1, round(height / ratio))
        left = (self.width() - width) // 2
        top = (self.height() - height) // 2
        video_rect = QRect(left, top, width, height)
        controls_height = min(height, CONTROLS_HEIGHT)
        controls_rect = QRect(0, height - controls_height, width, controls_height)
        status_rect = QRect(16, max(0, height // 2 - 40), max(1, width - 32), 80)
        geo_changed = self.video.geometry() != video_rect
        if geo_changed:
            self.video.setGeometry(video_rect)
        if self.controls.geometry() != controls_rect:
            self.controls.setGeometry(controls_rect)
        if self.status.geometry() != status_rect:
            self.status.setGeometry(status_rect)
        if not self._overlays_raised:
            self.controls.raise_()
            self.status.raise_()
            self._overlays_raised = True
        if geo_changed:
            # 投影跟着卡片走：只有视频矩形真正变化时才重画父层投影。
            self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_video()

    def hideEvent(self, event):
        self._finish_poster()
        self.player.pause()
        self.idle_timer.stop()
        self._drop_fade()
        self.controls.show()
        super().hideEvent(event)
