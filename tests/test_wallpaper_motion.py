"""Exercise real decoding across the initial seek and window visibility race."""
import pytest

pytest.importorskip("codepulse_transparent_theme")
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse_transparent_theme.motion import LOOP_END_MS, LOOP_RESTART_MS, LOOP_START_MS, WallpaperMotion
from codepulse_transparent_theme.reveal import REVEAL_POSTER


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait_until(predicate, timeout=6000):
    for _ in range(timeout // 50):
        if predicate():
            return
        QTest.qWait(50)
    assert predicate()


@pytest.mark.parametrize("load_hidden", [False, True])
def test_video_advances_after_show_and_resumes_after_hide(app, load_hidden):
    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window._wallpaper_effects_active = True
    window.background_image_path = str(REVEAL_POSTER)
    window._background_pixmap = QPixmap(str(REVEAL_POSTER))
    motion = WallpaperMotion(window)
    try:
        if load_hidden:
            wait_until(lambda: motion._player.position() >= LOOP_START_MS)
        window.show()
        wait_until(lambda: motion._player.position() > LOOP_START_MS + 400)
        before = window._background_pixmap.cacheKey()
        wait_until(lambda: window._background_pixmap.cacheKey() != before)
        window.hide()
        wait_until(lambda: motion._player.playbackState() == QMediaPlayer.PlaybackState.PausedState)
        paused = motion._player.position()
        QTest.qWait(200)
        assert abs(motion._player.position() - paused) < 100
        window.show()
        wait_until(lambda: motion._player.position() > paused + 250)
        window._wallpaper_effects_active = False
        motion.sync_source()
        assert not motion._active
        assert motion._player.playbackState() == QMediaPlayer.PlaybackState.StoppedState
    finally:
        window.close()


def test_calm_video_wraps_to_open_eyes_and_keeps_decoding(app):
    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window._wallpaper_effects_active = True
    window.background_image_path = str(REVEAL_POSTER)
    motion = WallpaperMotion(window)
    presented = []
    motion.framePresented.connect(presented.append)
    try:
        window.show()
        wait_until(lambda: bool(presented))
        assert abs(motion._player.duration() - LOOP_END_MS) <= 2
        assert motion._player.playbackRate() == 1.0
        presented.clear()
        motion._player.setPosition(LOOP_END_MS - 250)
        wait_until(lambda: any(ms >= LOOP_END_MS - 300 for ms in presented))
        wait_until(lambda: any(LOOP_RESTART_MS <= ms < LOOP_RESTART_MS + 500 for ms in presented))
        assert all(ms >= LOOP_START_MS for ms in presented), "A loop must never replay the startup"
        before = len(presented)
        wait_until(lambda: len(presented) >= before + 3)
        assert motion._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
    finally:
        window.close()


def test_windows_delivery_jitter_keeps_adjacent_frames_but_input_still_throttles(app, monkeypatch):
    from types import SimpleNamespace

    window = QWidget()
    window._wallpaper_effects_active = True
    window.background_image_path = str(REVEAL_POSTER)
    motion = WallpaperMotion(window)
    delivered = []
    try:
        monkeypatch.setattr(motion, "_visible", lambda: True)
        monkeypatch.setattr(motion, "_dispatch", lambda frame: delivered.append(frame.startTime()))
        # On Windows, consecutive 24fps frames can arrive only 31ms apart.
        motion._frame_clock = SimpleNamespace(isValid=lambda: True, elapsed=lambda: 31,
                                               start=lambda: None)
        for position in (6500000, 6541666):
            motion._frame(SimpleNamespace(isValid=lambda: True, startTime=lambda: position))
        assert delivered == [6500000, 6541666]
        motion._input_clock = SimpleNamespace(isValid=lambda: True, elapsed=lambda: 0)
        motion._frame(SimpleNamespace(isValid=lambda: True, startTime=lambda: 6583333))
        assert delivered == [6500000, 6541666]
    finally:
        window.close()


def test_scroll_gate_covers_child_wheel_easing_drag_and_inflight_frames(app, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QScrollBar

    window = QWidget()
    window._wallpaper_effects_active = False  # No decoder needed for this gate.
    motion = WallpaperMotion(window)
    bar = QScrollBar(window)
    easing = SimpleNamespace(isActive=lambda: False)
    window.transcript = SimpleNamespace(verticalScrollBar=lambda: bar,
                                        _wheel_scroll=SimpleNamespace(timer=easing))
    try:
        motion._active = True
        assert not motion._scrolling()
        motion.note_input(QEvent.Type.Wheel)
        assert motion._scrolling()
        assert motion._input_clock.isValid()
        motion._wheel_clock.invalidate()
        easing.isActive = lambda: True
        assert motion._scrolling()
        easing.isActive = lambda: False
        bar.setSliderDown(True)
        assert motion._scrolling()
        motion._composing = True
        motion._params = {'ratio': 1.}
        publish = Mock()
        monkeypatch.setattr(motion, '_dispatch', publish)
        # An in-flight frame must not repaint the whole window mid-drag.
        motion._composed(QImage(), QImage(), QImage(), motion._serial)
        assert not motion._composing
        assert not hasattr(window, '_background_pixmap')
        publish.assert_not_called()
        bar.setSliderDown(False)
        assert not motion._scrolling()
        monkeypatch.setattr(motion, '_visible', lambda: True)
        frame = SimpleNamespace(isValid=lambda: True, startTime=lambda: LOOP_START_MS * 1000)
        motion._frame(frame)
        publish.assert_called_once_with(frame)
    finally:
        window.close()


def test_frame_conversion_runs_in_worker_and_publication_returns_to_gui(app):
    from threading import Event
    from PySide6.QtCore import QThread
    from PySide6.QtGui import QImage

    window = QWidget()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(96, 96)
    motion = WallpaperMotion(window)
    converted = []
    delivered = []
    finished = Event()

    class Frame:
        def startTime(self):
            return LOOP_START_MS * 1000

        def toImage(self):
            converted.append(QThread.currentThread())
            image = QImage(16, 16, QImage.Format.Format_RGB32)
            image.fill(0)
            return image

    def presented(_position):
        delivered.append(QThread.currentThread())
        finished.set()

    # Direct observation records the thread running the real publication
    # callback, rather than introducing a queued test receiver of its own.
    motion.framePresented.connect(presented, Qt.ConnectionType.DirectConnection)
    try:
        window.show()
        motion._active = True
        motion._dispatch(Frame())
        wait_until(finished.is_set)
        assert converted == [motion._thread]
        assert converted[0] != app.thread()
        assert delivered == [app.thread()]
    finally:
        window.close()


def test_hover_preserves_video_cadence_but_drag_and_typing_mark_activity(app):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent

    window = QWidget()
    window.setMouseTracking(True)
    motion = WallpaperMotion(window)
    try:
        assert not motion._input_clock.isValid()
        def move(buttons):
            event = QMouseEvent(QEvent.Type.MouseMove, QPointF(5, 5), QPointF(5, 5),
                                Qt.MouseButton.NoButton, buttons, Qt.KeyboardModifier.NoModifier)
            app.sendEvent(window, event)
        move(Qt.MouseButton.NoButton)
        assert not motion._input_clock.isValid()
        move(Qt.MouseButton.LeftButton)
        assert motion._input_clock.isValid()
        motion._input_clock.invalidate()
        motion.note_input(QEvent.Type.KeyPress)
        assert motion._input_clock.isValid()
        motion._input_clock.invalidate()
        motion.note_input(QEvent.Type.MouseMove)
        assert not motion._input_clock.isValid()
    finally:
        window.close()


def test_canvas_drag_freezes_publication_and_live_media_gives_up_the_frame(app, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from PySide6.QtCore import QEvent

    window = QWidget()
    window._wallpaper_effects_active = False  # No decoder needed for these gates.
    motion = WallpaperMotion(window)
    published = Mock()
    frame = SimpleNamespace(isValid=lambda: True, startTime=lambda: LOOP_START_MS * 1000)
    try:
        motion._active = True
        monkeypatch.setattr(motion, '_visible', lambda: True)
        monkeypatch.setattr(motion, '_dispatch', published)
        monkeypatch.setattr(motion, '_live_media_visible', lambda: False)
        # 按住指针在右侧画布上拖动：这一帧必须让出去，否则每帧整窗重绘会和
        # Chromium 的出帧一起抢同一条 GUI 线程。
        motion.note_input(QEvent.Type.MouseMove, buttons=Qt.MouseButton.LeftButton)
        assert motion._scrolling()
        motion._frame(frame)
        published.assert_not_called()
        # 松手 150ms 后自动恢复，不需要额外的释放事件。
        monkeypatch.setattr(motion, '_drag_clock', SimpleNamespace(isValid=lambda: True, elapsed=lambda: 400))
        assert not motion._scrolling()
        motion._frame(frame)
        published.assert_called_once_with(frame)

        # 屏幕上还有自己刷新的网页画布时，壁纸发布降到 5fps。
        published.reset_mock()
        monkeypatch.setattr(motion, '_live_media_visible', lambda: True)
        motion._frame_clock = SimpleNamespace(isValid=lambda: True, elapsed=lambda: 16, start=lambda: None)
        motion._frame(frame)
        published.assert_not_called()
        motion._frame_clock = SimpleNamespace(isValid=lambda: True, elapsed=lambda: 240, start=lambda: None)
        motion._frame(frame)
        published.assert_called_once_with(frame)
    finally:
        window.close()


def test_live_media_probe_only_scans_a_visible_workspace(app):
    window = QWidget()
    workspace = QWidget(window)
    window.file_workspace = workspace

    class Surface(QWidget):
        live = True

        def theme_live_surface(self):
            return self.live

    surface = Surface(workspace)
    motion = WallpaperMotion(window)
    try:
        # 工作区没打开时不去遍历它的子树，也不认为有实时画面。
        assert not motion._live_media_visible()
        window.show()
        assert motion._live_media_visible()
        surface.live = False
        motion._live_scan_at = 0.  # 下一次调用重新巡检
        assert not motion._live_media_visible()
    finally:
        window.close()


def test_composer_logs_warning_and_emits_empty_images_on_failure(app, caplog):
    import logging
    from codepulse_transparent_theme.motion import _WallpaperComposer

    composer = _WallpaperComposer()
    emitted = []
    composer.published.connect(lambda full, soft, tint, serial: emitted.append((full.isNull(), soft.isNull(), tint.isNull(), serial)))

    class BrokenFrame:
        def toImage(self):
            raise RuntimeError("boom")

    with caplog.at_level(logging.WARNING, logger="codepulse_transparent_theme.motion"):
        composer.compose(BrokenFrame(), {}, 42)

    assert emitted == [(True, True, True, 42)]
    assert any("动态壁纸帧合成失败" in rec.message and "42" in rec.message for rec in caplog.records)


