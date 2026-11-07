"""Startup order, native handoff, decoder continuity and failure recovery."""
import pytest

from PySide6.QtCore import QEvent, QSettings, Qt
from PySide6.QtGui import QColor, QImage, QPalette, QPixmap
from PySide6.QtWidgets import QApplication, QLineEdit, QWidget

from codepulse.desktop.shell.desktop_boot_animation import EFFECTS_KEY, STYLE_KEY, create_boot_splash
from codepulse.desktop.theme.desktop_wallpaper_reveal import REVEAL_POSTER, WallpaperReveal
from codepulse.desktop.shell.desktop_startup_process import IndependentWallpaperReveal


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_legacy_intro_migrates_to_direct_reveal(app, tmp_path):
    settings = QSettings(str(tmp_path / "profile.ini"), QSettings.Format.IniFormat)
    settings.setValue(STYLE_KEY, "sequence")
    settings.setValue(EFFECTS_KEY, True)
    splash = create_boot_splash(settings)
    try:
        assert isinstance(splash, IndependentWallpaperReveal)
        assert callable(splash.when_ready)
        assert not splash._started
    finally:
        splash.close()


def test_reveal_tracks_window_and_never_intercepts_mouse(app, tmp_path):
    window = QWidget()
    window.input = QLineEdit(window)
    window.resize(800, 540)
    splash = WallpaperReveal()
    try:
        splash.finish(window)
        splash.finish(window)
        assert splash.parentWidget() is None  # native guard is never reparented
        assert splash._surface.parentWidget() is window
        assert splash.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert splash._surface.geometry() == window.rect()
        window.resize(940, 620)
        app.sendEvent(window, QEvent(QEvent.Type.Resize))
        assert splash._surface.geometry() == window.rect()
        splash._complete()
        app.processEvents()
        assert splash._done
        assert window.isVisible()
        assert not splash.isVisible()
        assert not splash._timer.isActive()
        splash._complete()  # decoder error and watchdog may race
    finally:
        window.close()


def test_decoder_failure_releases_overlay(app):
    splash = WallpaperReveal()
    window = QWidget()
    try:
        splash.finish(window)
        splash._complete("decoder failure")
        app.processEvents()
        assert splash._done and not splash.isVisible()
        assert not splash._timer.isActive()
        assert splash._shortcut is None
    finally:
        window.close()


def test_stalled_decoder_releases_overlay(app, monkeypatch):
    import codepulse.desktop.theme.desktop_wallpaper_reveal as module

    splash = WallpaperReveal()
    monkeypatch.setattr(module, "WATCHDOG_MS", 0)
    try:
        splash._clock.start()
        splash._tick()
        assert splash._done
    finally:
        splash.close()


def test_bundled_video_decodes_and_reveals_the_window(app):
    from PySide6.QtTest import QSignalSpy, QTest

    window = QWidget()
    window.resize(800, 540)
    splash = WallpaperReveal()
    frames = QSignalSpy(splash._sink.videoFrameChanged)
    try:
        splash.finish(window)
        for _ in range(160):
            QTest.qWait(50)
            if splash._done:
                break
        assert frames.count() > 1, "Bundled video must actually decode"
        assert splash._done and splash._alpha < .01, "Playback must finish the fade, not time out"
        assert window.isVisible() and not splash.isVisible()
    finally:
        window.close()


def test_fade_blends_the_graded_wallpaper_once(app):
    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(240, 160)
    palette = window.palette()
    palette.setColor(QPalette.ColorRole.Window, QColor(110, 120, 130))
    window.setPalette(palette)
    window.setAutoFillBackground(True)
    splash = WallpaperReveal()
    try:
        splash.finish(window)
        splash._entrance = 1.0
        splash._image = QImage(240, 160, QImage.Format.Format_RGB32)
        splash._image.fill(QColor(150, 180, 230))
        colors = []
        for alpha in (0.0, 1.0, .5):
            splash._alpha = alpha
            colors.append(window.grab().toImage().pixelColor(120, 80))
        base, opaque, halfway = colors
        for channel in (QColor.red, QColor.green, QColor.blue):
            assert abs(channel(halfway) - (channel(base) + channel(opaque)) / 2) <= 2
    finally:
        window.close()


def test_preparation_does_not_display_a_frozen_wireframe(app):
    splash = WallpaperReveal()
    try:
        splash.resize(240, 160)
        splash.bump(.35, "正在读取设置…")
        image = splash.grab().toImage()
        assert image.pixelColor(120, 40) == QColor("#030610")
        assert splash._entrance == 0 and not splash._started
    finally:
        splash.close()


def test_line_art_grows_from_empty_strokes_instead_of_fading_the_whole_image(app):
    splash = WallpaperReveal()
    splash.resize(640, 400)
    try:
        assert splash._strokes, "The shipped line tracing asset must be available"
        images = []
        for progress in (0, .35, .7, 1):
            splash._entrance = progress
            images.append(splash.grab().toImage())
        empty, early, later, full = images
        drawn, hidden, early_count, later_count = 0, 0, 0, 0
        # grab() returns device pixels; on a 150% display a fixed 640x400 grid
        # would only cover the top-left corner of the tracing.
        width, height = empty.width(), empty.height()
        step_x = max(1, round(width / 213))
        step_y = max(1, round(height / 133))
        for y in range(0, height, step_y):
            for x in range(0, width, step_x):
                baseline = empty.pixelColor(x, y).blue()
                target = full.pixelColor(x, y).blue()
                if target <= baseline + 20:
                    continue
                first = early.pixelColor(x, y).blue()
                second = later.pixelColor(x, y).blue()
                drawn += first >= target - 3  # drawn segments are already fully visible
                hidden += first <= baseline + 2  # remaining segments are still absent
                early_count += first > baseline + 10
                later_count += second > baseline + 10
        assert drawn > 10 and hidden > 10
        assert later_count > early_count > 0
    finally:
        splash.close()


def test_interface_waits_for_color_then_fades_between_video_frames(app):
    from codepulse.desktop.theme.desktop_wallpaper_reveal import FADE_START_MS, FADE_DURATION_MS

    class Clock:
        valid = False
        ms = 0

        def start(self):
            self.valid = True

        def isValid(self):
            return self.valid

        def elapsed(self):
            return self.ms

    splash = WallpaperReveal()
    try:
        splash._clock.start()
        clock = splash._fade_clock = Clock()
        splash._frame_position = FADE_START_MS - 1
        splash._tick()
        assert splash._alpha == 1 and not clock.valid
        splash._frame_position = FADE_START_MS
        splash._tick()
        assert not clock.valid  # color alone cannot expose an unpainted window
        splash._guard_released = True
        splash._tick()
        assert clock.valid and splash._alpha == 1
        clock.ms = FADE_DURATION_MS // 3
        splash._tick()
        first_alpha = splash._alpha
        clock.ms += 16  # smooth UI motion without waiting for another video frame
        splash._tick()
        assert 0 < splash._alpha < first_alpha < 1
        assert splash._frame_position == FADE_START_MS
    finally:
        splash.close()


def test_reveal_rejects_color_erase_and_stale_seek_frames(app):
    from types import SimpleNamespace
    from codepulse.desktop.theme.desktop_wallpaper_reveal import REVEAL_START_MS

    splash = WallpaperReveal()
    image = QImage(24, 16, QImage.Format.Format_RGB32)
    image.fill(QColor("#6385bd"))

    def frame(ms):
        return SimpleNamespace(isValid=lambda: True, startTime=lambda: ms * 1000,
                               toImage=lambda: image)

    try:
        splash._frame(frame(1000))  # the source is still erasing its original color
        splash._frame(frame(6500))  # an async seek from normal wallpaper playback
        assert splash._awaiting_first_frame
        splash._frame(frame(REVEAL_START_MS))
        assert not splash._awaiting_first_frame
        splash._frame(frame(REVEAL_START_MS + 100))
        splash._frame(frame(REVEAL_START_MS))  # a late frame cannot rewind the reveal
        assert splash._frame_position == REVEAL_START_MS + 100
    finally:
        splash.close()


def test_build_waits_for_color_and_native_guard_survives_construction(app):
    from PySide6.QtTest import QTest
    from codepulse.desktop.theme.desktop_wallpaper_reveal import FADE_START_MS

    splash = WallpaperReveal()
    window = QWidget()
    window.resize(600, 400)
    calls = []

    def build():
        calls.append(splash._frame_position)
        assert splash.isVisible() and splash.parentWidget() is None
        assert not splash._timer.isActive()
        splash.finish(window)
        assert splash.isVisible()  # show() is not yet proof of native exposure
        assert not splash._guard_released

    try:
        splash.when_ready(build)
        splash.show()
        app.processEvents()
        native_id = splash.winId()
        assert splash._started and not calls
        splash._frame_position = FADE_START_MS - 1
        splash._tick()
        assert not calls
        splash._frame_position = FADE_START_MS
        splash._tick()
        assert calls == [FADE_START_MS]
        assert splash.winId() == native_id
        QTest.qWait(150)
        assert splash._surface_painted and splash._guard_released
        assert not splash.isVisible() and window.isVisible()
        assert splash._entrance == 1.0  # no second dark-to-line entrance
    finally:
        window.close()
        splash.close()


@pytest.mark.parametrize("late_registration", [False, True])
def test_missing_video_launches_main_once_even_if_callback_registered_late(app, tmp_path, late_registration):
    from PySide6.QtTest import QTest

    splash = WallpaperReveal(video=tmp_path / "absent.mp4")
    window = QWidget()
    calls = []

    def build():
        calls.append(True)
        splash.finish(window)

    try:
        if not late_registration:
            splash.when_ready(build)
        splash.show()
        app.processEvents()
        if late_registration:
            splash.when_ready(build)
        QTest.qWait(200)
        assert calls == [True]
        assert window.isVisible() and splash._done
        assert not splash.isVisible() and not splash._timer.isActive()
    finally:
        window.close()
        splash.close()


def test_play_first_decoder_is_adopted_without_restart(app):
    from PySide6.QtTest import QTest
    from codepulse.desktop.theme.desktop_wallpaper_motion import WallpaperMotion

    splash = WallpaperReveal()
    windows = []
    decoder = splash._player
    sink = splash._sink
    positions = []

    def build():
        window = QWidget()
        window.resize(600, 400)
        window._wallpaper_effects_active = True
        window.background_image_path = str(REVEAL_POSTER)
        window._wallpaper_motion = WallpaperMotion(window)
        windows.append(window)
        positions.append(decoder.position())
        splash.finish(window)
        assert window._wallpaper_motion._player is decoder
        assert window._wallpaper_motion._sink is sink
        assert decoder.position() == positions[0]

    try:
        splash.when_ready(build)
        splash.show()
        for _ in range(220):
            QTest.qWait(50)
            if splash._done:
                break
        assert len(windows) == 1 and splash._done and splash._alpha < .01
        assert positions[0] >= 6200
        assert decoder.position() >= positions[0] + 750
        assert decoder.parent() is windows[0]._wallpaper_motion
    finally:
        for window in windows:
            window.close()
        splash.close()


@pytest.mark.parametrize("load_hidden", [False, True])
def test_reveal_and_live_wallpaper_share_frames_and_continue_without_seek(app, load_hidden):
    from PySide6.QtMultimedia import QMediaPlayer
    from PySide6.QtTest import QTest
    from codepulse.desktop.theme.desktop_wallpaper_motion import WallpaperMotion

    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(600, 400)
    window._wallpaper_effects_active = True
    window.background_image_path = str(REVEAL_POSTER)
    window._background_pixmap = QPixmap(str(REVEAL_POSTER))
    motion = window._wallpaper_motion = WallpaperMotion(window)
    splash = WallpaperReveal()
    saw_fade = False
    try:
        if load_hidden:
            for _ in range(100):
                if motion._player.position() >= 6500:
                    break
                QTest.qWait(50)
            assert motion._player.position() >= 6500
        splash.finish(window)
        assert splash._player is motion._player
        assert splash._sink is motion._sink
        for _ in range(180):
            QTest.qWait(50)
            if 0 < splash._alpha < 1:
                saw_fade = True
                live = window._background_pixmap.toImage()
                # Both layers must show the same eye and hair frame throughout
                # the crossfade, including the source's blink.
                for x, y in ((1100, 300), (1400, 500), (900, 100)):
                    assert live.pixelColor(x, y) == splash._image.pixelColor(x, y)
            if splash._done:
                break
        assert saw_fade and splash._done and splash._alpha < .01
        assert not motion._revealing
        before = motion._player.position()
        assert splash._frame_position >= 6900
        # Position notifications can lag the displayed frame by one 24fps
        # frame. Check continuation rather than equating these two clocks.
        assert before >= 6750
        assert motion._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        QTest.qWait(200)
        assert motion._player.position() > before
    finally:
        window.close()


@pytest.mark.parametrize("action", ["skip", "disable", "close", "decoder_failure"])
def test_early_reveal_exit_does_not_leave_an_intro_or_running_hidden_player(app, action):
    from PySide6.QtMultimedia import QMediaPlayer
    from PySide6.QtTest import QTest
    from codepulse.desktop.theme.desktop_wallpaper_motion import LOOP_START_MS, WallpaperMotion

    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window._wallpaper_effects_active = True
    window.background_image_path = str(REVEAL_POSTER)
    motion = window._wallpaper_motion = WallpaperMotion(window)
    splash = WallpaperReveal()
    try:
        splash.finish(window)
        QTest.qWait(300)
        if action == "disable":
            window._wallpaper_effects_active = False
            motion.sync_source()
        if action == "decoder_failure":
            motion._player.errorOccurred.emit(QMediaPlayer.Error.ResourceError, "decoder failure")
        if action == "close":
            window.close()
        else:
            splash._complete()
        QTest.qWait(150)
        assert splash._done and not splash.isVisible()
        assert not motion._revealing
        if action == "skip":
            assert motion._player.position() >= LOOP_START_MS
            assert motion._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        else:
            assert motion._player.playbackState() == QMediaPlayer.PlaybackState.StoppedState
        if action == "decoder_failure":
            fallback = QImage(str(REVEAL_POSTER))
            assert window._background_pixmap.toImage().pixelColor(1400, 500) == fallback.pixelColor(1400, 500)
    finally:
        window.close()


def test_continuation_keeps_background_pixels_constant_while_ui_fades(app):
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtGui import QPainter
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
    from codepulse.desktop.theme.desktop_wallpaper_reveal import WallpaperContinuation

    class Background(QWidget):
        def paintEvent(self, event):
            with QPainter(self) as painter:
                painter.drawPixmap(0, 0, self._background_scaled)
                painter.fillRect(20, 20, 80, 35, QColor("white"))

    class Motion(QObject):
        framePresented = Signal(int)

    window = Background()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(600, 400)
    composed = QPixmap(600, 400)
    with QPainter(composed) as painter:
        painter.fillRect(composed.rect(), QColor("#21477d"))
        for x in range(0, 600, 20):
            painter.fillRect(x, 0, 8, 400, QColor("#77aabb"))
    window._background_scaled = composed
    motion = window._wallpaper_motion = Motion(window)
    motion._sink, motion._player = QVideoSink(window), QMediaPlayer(window)
    motion._audio = QAudioOutput(window)
    window.show()
    continuation = WallpaperContinuation(window, lambda: True)
    continuation._timer.stop()
    try:
        continuation._surface_painted = True
        continuation._release_guard()
        backgrounds, ui = [], []
        for alpha in (1., .75, .5, .25, 0.):
            continuation._alpha = alpha
            shot = window.grab().toImage()
            backgrounds.append([shot.pixelColor(x, y).getRgb()
                                for x, y in ((250, 100), (350, 200), (450, 300))])
            ui.append(shot.pixelColor(50, 30).lightness())
        for pixels in backgrounds[1:]:
            assert all(abs(a - b) <= 1 for actual, expected in zip(pixels, backgrounds[0])
                       for a, b in zip(actual, expected))
        assert ui == sorted(ui) and ui[-1] > ui[0] + 100
        assert continuation._player is motion._player
        # A newly composed frame replaces both layers together, without any
        # dependency on frame.toImage() or a second background composition.
        changed = QPixmap(600, 400)
        changed.fill(QColor("#305b81"))
        window._background_scaled = changed
        motion.framePresented.emit(6800)
        assert continuation._pixmap.cacheKey() == changed.cacheKey()
        assert continuation._frame_position == 6800
    finally:
        continuation._complete()
        window.close()
