"""Optional startup surfaces selected by the wallpaper-effects master switch.

Effects off uses the original splash. The default direct style draws and plays
in an independent process while the host loads its UI, then fades into the
transparent window after color completion and its first exposure.
The explicitly selected legacy video style uses VideoBootSplash below.
The direct renderer notifies when its first blank frame is painted; legacy video
notifies at its end. Legacy sequence values migrate to direct. This module keeps
preference keys local to avoid loading the UI.
"""
from __future__ import annotations

from pathlib import Path

from codepulse_transparent_theme import ASSETS

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, QRectF, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
from PySide6.QtWidgets import QWidget

from codepulse.desktop.shell.desktop_splash import SplashScreen
from codepulse.desktop.shell.desktop_startup_geometry import prepare_startup_geometry
from codepulse.desktop.shell.desktop_window_shape import ANIMATION_BORDER_COLOR, paint_window_frame

INTRO_VIDEO = ASSETS / "boot" / "intro.mp4"

# 正常片长只有几秒；从**开播**算起超过它还没等到 EndOfMedia 就当媒体管线挂了。
MAX_PLAYBACK_MS = 15_000
FADE_MS = 320
# 静帧品牌页 → 视频首帧的交叉淡出：影片开头是黑底线稿，硬切会像闪一下。
POSTER_FADE_MS = 220
POSTER_BG = "#0a0a0c"
POSTER_ACCENT = "#4d6bfe"
# 静帧页的进度线只做"在动"的心理暗示：爬到 86% 就停，剩下交给影片。
POSTER_CREEP_MAX = 0.86
POSTER_CREEP_STEP = 0.006

# 与 desktop_panels._preference_key("startup_animation") 同键名，见模块 docstring。
PREFERENCE_KEY = "preferences/startup_animation"
STYLE_KEY = "preferences/startup_animation_style"
EFFECTS_KEY = "preferences/wallpaper_effects_enabled"


def _stored(settings, key: str) -> str:
    """QSettings 往返会把 bool/number 变成字符串，启动路径统一走这里解析。"""
    if settings is None:
        return ""
    raw = settings.value(key, None)
    if raw is None:
        return ""
    return str(raw).strip().lower()


def startup_animation_style(settings) -> str:
    """Direct wallpaper reveal by default, including the former intro setting."""
    value = _stored(settings, STYLE_KEY)
    return value if value in {"direct", "video"} else "direct"


def boot_identity(settings) -> str:
    """揭幕那行「欢迎 X 访问」里的名字；空 = 用系统用户名。"""
    value = _stored(settings, "preferences/boot_identity")
    if value:
        return value.upper()
    try:
        import getpass
        name = getpass.getuser()
    except Exception:  # noqa: BLE001 - 取不到就用占位符，不能因此启动失败
        name = ""
    return (name or "OPERATOR").upper()


def startup_animation_enabled(settings) -> bool:
    """读启动动画开关；键缺失视为开启。

    QSettings 往返会把 bool 变成字符串（``desktop_panels._normalise_stored``
    处理的就是这个问题），这里对启动路径做同样的容忍解析。
    """
    if settings is None:
        return False
    raw = settings.value(PREFERENCE_KEY, None)
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    value = str(raw).strip().lower()
    if value in {"1", "true", "yes"}:
        return True
    if value in {"0", "false", "no"}:
        return False
    return True


def create_boot_splash(settings) -> QWidget:
    """按偏好选启动画面。

    特效或启动动画关闭时使用原有启动卡；开启后默认播放线稿揭幕。
    ``video`` 为用户显式选择的影片；资源缺失时回退到直接揭幕。
    """
    if (_stored(settings, EFFECTS_KEY) not in {"1", "true", "yes"}
            or not startup_animation_enabled(settings)):
        return SplashScreen()
    style = startup_animation_style(settings)
    if style == "video" and INTRO_VIDEO.exists():
        return VideoBootSplash(INTRO_VIDEO, settings=settings)
    from codepulse_transparent_theme.startup_process import IndependentWallpaperReveal

    return IndependentWallpaperReveal(settings)


class VideoBootSplash(QWidget):
    """窗口内视频启动层，播放结束或跳过后淡出露出主窗口。"""

    def __init__(self, path: Path = INTRO_VIDEO, parent=None, *, settings=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.SplashScreen
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._path = path
        self._settings = settings
        self.resize(1280, 820)
        self._image = QImage()
        self._window = None
        self._finished = False
        self._playback_started = False
        # 片尾/跳过时通知宿主"该构造主窗口了"；只在主窗口没提前构造时用得上。
        self._on_ready = None

        # 静帧品牌页：show() 到开播之间（主窗口构造那一两秒）铺满屏幕的东西。
        # 没有它这段时间就是纯黑——实测用户会以为程序卡死了。
        self._poster_alpha = 1.0
        self._poster_phase = 0.0
        self._poster_ticks = 0
        self._mark = SplashScreen._load_svg("brand-mark.svg")
        self._poster_timer = QTimer(self)
        self._poster_timer.setInterval(16)
        self._poster_timer.timeout.connect(self._tick_poster)

        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(FADE_MS)
        self._fade.setEasingCurve(QEasingCurve.OutCubic)
        self._fade.finished.connect(self._reveal)

        self._audio = QAudioOutput(self)
        self._audio.setMuted(True)
        self._sink = QVideoSink(self)
        self._sink.videoFrameChanged.connect(self._on_frame)
        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._audio)
        self._player.setVideoSink(self._sink)
        self._player.mediaStatusChanged.connect(self._on_status)
        self._player.errorOccurred.connect(self._on_error)

        self._guard = QTimer(self)
        self._guard.setSingleShot(True)
        self._guard.setInterval(MAX_PLAYBACK_MS)
        self._guard.timeout.connect(self._finish)

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    # ---- 对外接口（与 SplashScreen 对齐） -----------------------------

    def show(self) -> None:
        """上屏并**立刻开播**；开播前那零点几秒由静帧页兜着（免得闪黑）。"""
        self._place_on_screen()
        # 播放期间指针隐形，窗口关掉后
        # 指针由下层窗口的 cursor 接管，不用手动还原。
        self.setCursor(Qt.CursorShape.BlankCursor)
        super().show()
        # 首帧要 300~400ms 才到，这期间画静帧页（不是黑屏）。
        self._poster_timer.start()
        # 窗口抢到焦点，Esc/空格/回车才真能跳过；点一下画面同样有效。
        self.raise_()
        self.activateWindow()
        self.setFocus()
        self._start_playback()

    def set_message(self, text: str) -> None:
        """与 ``SplashScreen.set_message`` 同签名的 no-op：视频没有状态行。"""

    def bump(self, to: float, message: str | None = None) -> None:
        """与 ``SplashScreen.bump`` 同签名的 no-op：视频没有进度条。"""

    def finish(self, window, *, minimum_ms: int = 0) -> None:
        """主窗口已就绪：垫在启动层下面、淡出、关闭。

        ``minimum_ms`` 只为与 ``SplashScreen.finish`` 签名兼容（视频自带时长，
        不需要最短展示保障）。正常流程里它由 ``when_ready`` 的回调在构造完成后
        调用；直接调用也安全（幂等）。
        """
        self._window = window
        if self._finished:
            # 影片已经结束（回调里就会走到这）：直接露出，淡出由外层 _finish 收尾。
            self._reveal_window()
            return
        self._finish(fire_ready=False)

    def when_ready(self, callback) -> None:
        """注册"该构造主窗口了"的回调：片尾、跳过、媒体报错时触发一次。

        视频动画要 GUI 线程空着才播得动，所以主窗口**不能**在它播的时候构造。
        宿主把构造逻辑交进来，片尾再跑——构造那几秒屏幕上冻着影片最后一帧，
        比先摆一张静态启动页更像"片子放完了"。
        """
        self._on_ready = callback
        if self._finished:
            # 媒体已经提前结束（解码失败之类），补触发一次。
            self._fire_ready()

    # ---- 播放与交棒 ---------------------------------------------------

    def _start_playback(self) -> None:
        if self._playback_started or self._finished:
            return
        self._playback_started = True
        self._player.setSource(QUrl.fromLocalFile(str(self._path)))
        self._player.play()
        self._guard.start()

    def _place_on_screen(self) -> None:
        """与主界面一样使用居中的普通窗口，优先放在鼠标所在屏。"""
        prepare_startup_geometry(self, self._settings)

    def _on_frame(self, frame):
        if not frame.isValid():
            # EndOfMedia 会推一帧无效帧：保留最后一帧画面直到淡出。
            return
        image = frame.toImage()
        if image.isNull():
            return
        self._image = image
        # 首帧到手才开始把静帧淡掉：早于首帧淡出会露出黑底。
        if self._poster_alpha > 0 and not self._poster_timer.isActive():
            self._poster_timer.start()
        self.update()

    def _tick_poster(self) -> None:
        """静帧页的心跳：有帧就交叉淡出，没帧就让徽标呼吸、进度线继续爬。"""
        self._poster_ticks += 1
        if not self._image.isNull():
            self._poster_alpha = max(0.0, self._poster_alpha - self._poster_timer.interval() / POSTER_FADE_MS)
            if self._poster_alpha <= 0:
                self._poster_timer.stop()
        else:
            self._poster_phase = min(POSTER_CREEP_MAX, self._poster_phase + POSTER_CREEP_STEP)
        self.update()

    def _on_status(self, status):
        if status in (QMediaPlayer.MediaStatus.EndOfMedia,
                      QMediaPlayer.MediaStatus.InvalidMedia):
            # 打不开/解码失败同播完一样处理：绝不卡在黑屏。
            self._finish()

    def _on_error(self, _error, _message=None):
        self._finish()

    def _fire_ready(self) -> None:
        callback, self._on_ready = self._on_ready, None
        if callback is not None:
            callback()

    def _finish(self, *, fire_ready: bool = True) -> None:
        """结束播放并淡出；EndOfMedia、错误、兜底定时器可能先后到达，只生效一次。"""
        if self._finished:
            return
        self._finished = True
        self._guard.stop()
        self._player.stop()
        if fire_ready:
            # 构造主窗口（阻塞几秒，画面冻在影片最后一帧），完成后 finish()
            # 会把窗口垫上来，再走下面的淡出。
            self._fire_ready()
        # 先把主窗口垫在启动层下面再淡出：否则淡出过程露出的是桌面，
        # 用户会看到"桌面闪一下 → 主窗口才出现"（实测 2 帧，很明显）。
        self._reveal_window()
        self._fade.stop()
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(0.0)
        self._fade.start()

    def _reveal_window(self) -> None:
        window = self._window
        if window is None:
            return
        window.show()
        window.input.setFocus()

    def _reveal(self) -> None:
        # 淡出结束：主窗口此时已经在下面亮着了，只需收掉启动层。
        self._reveal_window()
        self.close()

    # ---- 跳过 ---------------------------------------------------------

    def closeEvent(self, event):
        # 窗口没了就别再让定时器空转（预览脚本与测试会反复开关它）。
        self._poster_timer.stop()
        self._guard.stop()
        super().closeEvent(event)

    def mousePressEvent(self, event):
        self._finish()
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Space, Qt.Key.Key_Return):
            self._finish()
            return
        super().keyPressEvent(event)

    # ---- 绘制 ---------------------------------------------------------

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), QColor("#000000"))
            if not self._image.isNull():
                self._paint_frame(painter)
            if self._poster_alpha > 0:
                painter.setOpacity(self._poster_alpha)
                self._paint_poster(painter)
            paint_window_frame(painter, self.rect(), color=QColor(ANIMATION_BORDER_COLOR),
                               ratio=self.devicePixelRatioF())

    def _paint_frame(self, painter: QPainter) -> None:
        # 铺满（cover）：等比放大到盖住整窗，溢出部分裁掉——黑边比裁边
        # 更像"没做好"，所以贴边优先。
        frame = self._image.size()
        scale = max(self.width() / frame.width(), self.height() / frame.height())
        width = frame.width() * scale
        height = frame.height() * scale
        target = QRectF((self.width() - width) / 2, (self.height() - height) / 2,
                        width, height)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(target, self._image)

    def _paint_poster(self, painter: QPainter) -> None:
        """加载态：深底 + 呼吸的 C 环徽标 + 一条细进度线。

        刻意**不写**字标、不写"正在启动…"：品牌时刻留给影片，这页只负责
        证明"程序在动"。也刻意用深色而不是浅色启动卡——紧接着播的是黑底
        短片，浅色页切过去会像闪了一下白。
        """
        painter.fillRect(self.rect(), QColor(POSTER_BG))
        height = self.height()
        mark = max(72, min(190, int(height * 0.09)))
        track_width = mark * 1.9
        track_height = max(2.0, mark * 0.022)
        gap = mark * 0.42
        block = mark + gap + track_height
        top = (height - block) / 2
        center_x = self.width() / 2

        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # 呼吸：2 秒完全静止的画面会被当成卡死，让徽标轻轻起伏（0.85~1.0）。
        wave = abs((self._poster_ticks % 96) / 48.0 - 1.0)
        painter.setOpacity(self._poster_alpha * (0.85 + 0.15 * wave))
        if self._mark is not None and self._mark.isValid():
            self._mark.render(painter, QRectF(center_x - mark / 2, top, mark, mark))
        painter.setOpacity(self._poster_alpha)

        # 进度线：不做真实进度（这里确实没有可报告的进度），只证明程序在动。
        track_x = center_x - track_width / 2
        track_y = top + mark + gap
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#1d1e24"))
        painter.drawRoundedRect(QRectF(track_x, track_y, track_width, track_height),
                                track_height / 2, track_height / 2)
        painter.setBrush(QColor(POSTER_ACCENT))
        painter.drawRoundedRect(QRectF(track_x, track_y, track_width * self._poster_phase, track_height),
                                track_height / 2, track_height / 2)


__all__ = ["VideoBootSplash", "create_boot_splash", "startup_animation_enabled",
           "startup_animation_style", "boot_identity", "INTRO_VIDEO", "PREFERENCE_KEY",
           "STYLE_KEY"]
