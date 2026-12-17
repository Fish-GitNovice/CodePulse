"""窗口内视频启动动画（boot intro）回归测试。

覆盖四件事：
1. 工厂按偏好与资源可用性二选一：settings 为 None / 偏好关 / 视频缺失 →
   极简启动卡；开关开且资源在 → VideoBootSplash；
2. 开关解析对 QSettings 字符串往返的容忍（bool / "true" / "0" / 缺失）；
3. VideoBootSplash 与 SplashScreen 的接口契约：bump/set_message 是安全
   no-op，finish(window) 交棒后淡出会 show 主窗口；
4. 结束路径幂等（EndOfMedia、错误、兜底定时器先后到达只生效一次），
   Esc/点击可跳过，离屏绘制不崩，intro.mp4 资源在包里。
"""

import pytest

pytest.importorskip("codepulse_transparent_theme")

pytest.importorskip("PySide6")

from PySide6.QtCore import QElapsedTimer, QSettings, Qt
from PySide6.QtWidgets import QApplication, QLineEdit, QWidget

from codepulse_transparent_theme.boot_animation import (
    INTRO_VIDEO,
    PREFERENCE_KEY,
    EFFECTS_KEY,
    STYLE_KEY,
    VideoBootSplash,
    boot_identity,
    create_boot_splash,
    startup_animation_enabled,
    startup_animation_style,
)
from codepulse_transparent_theme.startup_process import IndependentWallpaperReveal
from codepulse.desktop.shell.desktop_splash import SplashScreen


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


class _StubWindow(QWidget):
    """finish() 的最小接收方：_reveal 只用到 show() 与 .input。"""

    def __init__(self):
        super().__init__()
        self.input = QLineEdit()


def _settings(tmp_path, name, raw):
    settings = QSettings(str(tmp_path / name), QSettings.Format.IniFormat)
    settings.setValue(EFFECTS_KEY, True)
    if raw is not None:
        settings.setValue(PREFERENCE_KEY, raw)
        settings.sync()
    return settings


def _wait_until(app, predicate, timeout_ms=5000):
    """淡出/关闭是异步动画，轮询等它到位，避免慢机器上固定延时误判。"""
    clock = QElapsedTimer()
    clock.start()
    while clock.elapsed() < timeout_ms:
        app.processEvents()
        if predicate():
            return True
        app.thread().msleep(20)
    return predicate()


# ---- 工厂与开关 ----------------------------------------------------------

def test_factory_falls_back_without_settings(app):
    splash = create_boot_splash(None)
    try:
        assert isinstance(splash, SplashScreen)
    finally:
        splash.close()


def test_factory_falls_back_when_disabled(app, tmp_path):
    for index, raw in enumerate((False, "false", "0", "no")):
        settings = _settings(tmp_path, f"disabled_{index}.ini", raw)
        try:
            splash = create_boot_splash(settings)
            assert isinstance(splash, SplashScreen), f"raw={raw!r} 应回退极简启动卡"
            splash.close()
        finally:
            settings.clear()
            settings.sync()


def test_factory_uses_video_when_style_is_video(app, tmp_path):
    settings = _settings(tmp_path, "enabled.ini", True)
    settings.setValue(STYLE_KEY, "video")
    settings.sync()
    splash = create_boot_splash(settings)
    try:
        assert isinstance(splash, VideoBootSplash)
    finally:
        splash.close()


def test_factory_defaults_to_native_sequence(app, tmp_path):
    """样式键缺失 → 原生序列（矢量，不依赖解码器）。"""
    splash = create_boot_splash(_settings(tmp_path, "default_style.ini", True))
    try:
        assert isinstance(splash, IndependentWallpaperReveal)
    finally:
        splash.close()


def test_factory_falls_back_to_sequence_when_video_missing(app, tmp_path, monkeypatch):
    """选了影片但文件不在 → 落回序列，而不是退回极简启动卡。"""
    import codepulse_transparent_theme.boot_animation as module

    monkeypatch.setattr(module, "INTRO_VIDEO", tmp_path / "missing.mp4")
    settings = _settings(tmp_path, "missing_asset.ini", True)
    settings.setValue(STYLE_KEY, "video")
    settings.sync()
    splash = create_boot_splash(settings)
    try:
        assert isinstance(splash, IndependentWallpaperReveal)
    finally:
        splash.close()


def test_startup_animation_enabled_parsing(tmp_path):
    assert startup_animation_enabled(None) is False
    # 键缺失 → 默认开启
    assert startup_animation_enabled(_settings(tmp_path, "missing_key.ini", None)) is True
    for index, (raw, expected) in enumerate((
        (True, True), ("true", True), ("1", True), ("yes", True),
        (False, False), ("false", False), ("0", False), ("no", False),
        ("junk", True),
    )):
        settings = _settings(tmp_path, f"parse_{index}.ini", raw)
        try:
            assert startup_animation_enabled(settings) is expected, f"raw={raw!r}"
        finally:
            settings.clear()
            settings.sync()


# ---- 接口契约 ------------------------------------------------------------

def test_bump_and_set_message_are_safe_noops(app):
    splash = VideoBootSplash()
    try:
        splash.bump(0.5, "正在读取设置…")
        splash.set_message("就绪")
        # 构造不开播：没有帧，也没有结束
        assert splash._image.isNull()
        assert not splash._finished
    finally:
        splash.close()


def test_show_starts_playback_immediately(app):
    """show() 立刻开播：影片要在 GUI 线程还空着的时候开始，否则开头会被吞掉。"""
    splash = VideoBootSplash()
    splash.showFullScreen = lambda: None
    try:
        splash.show()
        assert splash._playback_started, "show() 就该开播"
        assert splash._guard.isActive(), "开播同时挂上兜底定时器"
        assert splash._poster_alpha == 1.0, "首帧到达前由加载页兜着（不是黑屏）"
    finally:
        splash.close()


def test_when_ready_builds_window_at_film_end(app):
    """片尾 → 回调构造窗口 → finish(window) → 窗口垫上来并淡出。"""
    splash = VideoBootSplash()
    window = _StubWindow()
    built = []

    def build():
        built.append(True)
        splash.finish(window)

    try:
        splash.when_ready(build)
        splash._finish()  # 正常由 EndOfMedia / 跳过 / 兜底定时器触发
        assert built == [True], "片尾必须且只能触发一次构造回调"
        app.processEvents()
        assert window.isVisible(), "构造完成后主窗口要立刻垫在启动层下面"
        assert _wait_until(app, lambda: not splash.isVisible()), "淡出结束后启动层应关闭"
    finally:
        window.close()
        splash.close()


def test_when_ready_fires_only_once(app):
    splash = VideoBootSplash()
    window = _StubWindow()
    calls = []

    def build():
        calls.append(True)
        splash.finish(window)

    try:
        splash.when_ready(build)
        splash._finish()
        splash._finish()  # EndOfMedia、错误、兜底定时器可能先后到达
        assert calls == [True], "重复结束不能重复构造主窗口"
    finally:
        window.close()
        splash.close()


def test_finish_after_media_ended_shows_window_immediately(app):
    splash = VideoBootSplash()
    window = _StubWindow()
    try:
        splash._finish(fire_ready=False)  # 媒体先结束（如离屏解码失败）
        splash.finish(window)
        app.processEvents()
        assert window.isVisible(), "媒体已结束时 finish() 应立即露出主窗口"
    finally:
        window.close()
        splash.close()


def test_finish_is_idempotent(app):
    splash = VideoBootSplash()
    try:
        splash._finish()
        assert splash._finished
        splash._finish()  # EndOfMedia、错误、兜底定时器可能先后到达
        splash._finish()
        assert splash._finished
    finally:
        splash.close()


def test_escape_and_click_skip(app):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QKeyEvent, QMouseEvent

    splash = VideoBootSplash()
    try:
        esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(splash, esc)
        assert splash._finished, "Esc 应跳过动画"
    finally:
        splash.close()

    splash = VideoBootSplash()
    try:
        click = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(20, 20), QPointF(20, 20),
                            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(splash, click)
        assert splash._finished, "点击画面应跳过动画"
    finally:
        splash.close()


# ---- 绘制与资源 ------------------------------------------------------------

def test_splash_lands_on_a_real_screen(app):
    """启动小窗位于真实屏幕可用区域内，且不铺满屏幕。"""
    from PySide6.QtGui import QGuiApplication

    splash = VideoBootSplash()
    try:
        splash._place_on_screen()
        geometry = splash.geometry()
        assert any(screen.availableGeometry().contains(geometry)
                   and geometry != screen.availableGeometry() for screen in QGuiApplication.screens()), \
            f"几何 {geometry} 不在任何屏幕上"
    finally:
        splash.close()


def test_show_hides_cursor_and_takes_focus(app):
    splash = VideoBootSplash()
    opened = []
    # 旧的全屏调用不应再发生。
    splash.showFullScreen = lambda: opened.append(True)
    splash.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        splash.show()
        assert not opened, "启动动画应使用普通窗口"
        assert splash.isVisible() and not splash.isFullScreen()
        assert splash.cursor().shape() == Qt.CursorShape.BlankCursor, "播放期间指针应隐形"
    finally:
        splash.close()


def test_paint_offscreen_without_frames(app):
    """还没有视频帧时画面必须是加载页，而不是纯黑（用户会以为卡死）。"""
    splash = VideoBootSplash()
    splash.showFullScreen = lambda: None
    splash._start_playback = lambda: None  # 这条只验"没有帧"时的绘制
    try:
        splash.resize(800, 450)
        splash.show()
        app.processEvents()
        pm = splash.grab()
        assert not pm.isNull()
        image = pm.toImage()
        center = image.pixelColor(image.width() // 2, image.height() // 2)
        assert center.lightness() > 6, f"静帧页不该是纯黑（中心 {center.name()}）"
        # 静帧底色比纯黑略亮，四角同样不该是 0。
        corner = image.pixelColor(4, 4)
        assert corner.lightness() > 0, "四角应为静帧底色"
    finally:
        splash.close()


def test_poster_fades_out_only_after_first_frame(app):
    """首帧到手才淡静帧；先淡再出帧会露出黑底。"""
    from PySide6.QtGui import QImage as _QImage

    class _Frame:
        """_on_frame 只用到 isValid()/toImage()，用哑对象省掉 QVideoFrame 的映射。"""

        def __init__(self, image):
            self._image = image

        def isValid(self):
            return not self._image.isNull()

        def toImage(self):
            return self._image

    splash = VideoBootSplash()
    try:
        frame = _QImage(64, 36, _QImage.Format.Format_RGB32)
        frame.fill(Qt.GlobalColor.darkBlue)
        splash._on_frame(_Frame(frame))
        assert splash._poster_timer.isActive(), "首帧到达应启动静帧淡出"
        for _ in range(5):
            splash._tick_poster()
        assert splash._poster_alpha < 1.0, "有帧之后静帧要逐帧淡出"
        splash._poster_timer.stop()
        splash._poster_alpha = 1.0
        # 无效帧（EndOfMedia 推的那种）不该触发淡出
        splash._on_frame(_Frame(_QImage()))
        assert splash._poster_alpha == 1.0
    finally:
        splash.close()


def test_intro_asset_exists():
    assert INTRO_VIDEO.exists(), "缺少启动动画资源 assets/boot/intro.mp4"
    assert INTRO_VIDEO.stat().st_size > 500_000, "intro.mp4 疑似截断（过小）"


def test_startup_animation_style_parsing(tmp_path):
    """样式键：缺失/写错都当原生序列，大小写不敏感。"""
    assert startup_animation_style(None) == "direct"
    settings = _settings(tmp_path, "style_missing.ini", True)
    assert startup_animation_style(settings) == "direct"
    settings.setValue(STYLE_KEY, "VIDEO")
    settings.sync()
    assert startup_animation_style(settings) == "video"
    settings.setValue(STYLE_KEY, "bogus")
    settings.sync()
    assert startup_animation_style(settings) == "direct"


def test_boot_identity_uses_setting_then_system_user(tmp_path):
    settings = _settings(tmp_path, "identity.ini", True)
    fallback = boot_identity(settings)
    assert fallback and fallback == fallback.upper()
    settings.setValue("preferences/boot_identity", "joyce moore")
    settings.sync()
    assert boot_identity(settings) == "JOYCE MOORE"
