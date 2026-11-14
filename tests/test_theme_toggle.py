"""One persistent theme action and a reveal of the actual updated window."""
from dataclasses import replace
import math
import time
from time import perf_counter

import pytest
from PySide6.QtCore import QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_settings_widgets import FontSizeChoice
from codepulse.desktop.theme.desktop_theme_transition import ThemeReveal, ThemeToggleButton, toggle_theme
from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.agent import ToolPhase, ToolEvent
from test_desktop_redesign import app, window, settle


def complete(window, app):
    reveal = window._theme_reveal
    reveal.animation.setCurrentTime(reveal.animation.duration())
    app.processEvents()
    assert window._theme_reveal is None


def test_theme_action_is_single_and_shared_by_every_topbar_page(window, app):
    toggle, = window.findChildren(ThemeToggleButton)
    topbar = window.topbar.layout()
    assert topbar.indexOf(toggle) == topbar.indexOf(window.destination_title) + 1
    assert window.findChild(QPushButton, 'conversationMenu') is None
    assert toggle.isVisible()
    # 定时任务页藏掉会话头部后，主题切换必须仍然在顶栏上（图二缺月亮的回归）。
    window._open_automation()
    for _ in range(4):
        app.processEvents()
    assert window.destination_title.isVisible()
    assert window.theme_toggle.isVisible()
    window._open_automation()   # 已激活时再点是返回会话页
    for _ in range(4):
        app.processEvents()
    window._open_settings_now()
    page = window._settings_dialog
    assert page.findChild(QWidget, 'settingsTheme') is None
    assert window.theme_toggle.isVisible()
    assert len(window.findChildren(ThemeToggleButton)) == 1


@pytest.mark.parametrize('initial', ['light', 'dark'])
@pytest.mark.parametrize('running', [False, True])
def test_click_persists_opposite_theme_and_reveals_from_top_right_corner(window, app, initial, running):
    window._apply_settings(replace(window.preferences, theme=initial), changed_fields={'theme'})
    window.busy = running
    settle(window)
    before = window.grab().toImage()
    target = 'dark' if initial == 'light' else 'light'
    QTest.mouseClick(window.theme_toggle, Qt.MouseButton.LeftButton)
    reveal = window._theme_reveal
    assert isinstance(reveal, ThemeReveal)
    reveal.animation.pause()
    reveal.animation.setCurrentTime(0)
    expected = window.rect().topRight()
    assert reveal.origin.toPoint() == expected
    assert expected.x() > window.width() / 2 and expected.y() < window.height() / 3
    assert reveal.max_radius > math.hypot(expected.x(), window.height() - expected.y())
    assert window.preferences.theme == theme.current() == target
    assert window._settings.value('preferences/theme') == target
    assert window.theme_toggle.accessibleName() == ('切换为浅色' if target == 'dark' else '切换为深色')
    assert not toggle_theme(window), 'A second click must not race an active transition.'
    # Sample a regular grid, comparing both the old frame and the live target.
    reveal.hide()
    after = window.grab().toImage()
    reveal.show()
    reveal.raise_()
    radius = reveal.max_radius * .45
    reveal.set_radius(radius)
    mixed = window.grab().toImage()
    dpr = mixed.devicePixelRatio()
    inside = outside = 0
    for x in range(40, window.width() - 40, 100):
        for y in range(80, window.height() - 40, 90):
            point = QPoint(round(x * dpr), round(y * dpr))
            old, new = before.pixelColor(point), after.pixelColor(point)
            if old == new:
                continue
            distance = math.hypot(x - expected.x(), y - expected.y())
            if distance < radius - 8:
                assert mixed.pixelColor(point) == new
                inside += 1
            elif distance > radius + 8:
                assert mixed.pixelColor(point) == old
                outside += 1
    assert inside > 0 and outside > 0
    reveal.finish()
    app.processEvents()
    assert window._theme_reveal is None


@pytest.mark.parametrize('promote', [False, True])
def test_revealed_region_paints_live_changes_without_recapture(window, app, monkeypatch, promote):
    probe = QWidget(window)
    probe.setGeometry(window.width() - 180, 90, 60, 60)
    probe.setStyleSheet('background: #ff0000;')
    probe.show()
    window.busy = not promote
    assert toggle_theme(window)
    reveal = window._theme_reveal
    reveal.animation.pause()
    if promote:
        window.busy = True
    reveal.set_radius(reveal.max_radius * .5)
    app.processEvents()
    original_grab = window.grab
    monkeypatch.setattr(window, 'grab', lambda: pytest.fail('Live frames must not recapture the tree.'))
    for color in ('#00ff00', '#0000ff'):
        probe.setStyleSheet(f'background: {color};')
        app.processEvents()
        frame = original_grab().toImage()
        point = probe.mapTo(window, probe.rect().center())
        point = QPoint(round(point.x() * frame.devicePixelRatio()),
                       round(point.y() * frame.devicePixelRatio()))
        assert frame.pixelColor(point).name() == color
    assert window._theme_reveal is reveal
    complete(window, app)


def test_new_theme_survives_font_edit_and_closing_settings(window, app):
    window._open_settings_now()
    choice = window._settings_dialog.findChild(FontSizeChoice, 'appearance_chat_font_size')
    choice.setValue(17)
    assert window._appearance_preview is None
    window.theme_toggle.click()
    target = window.preferences.theme
    complete(window, app)
    choice.setValue(19)
    window._settings_dialog.reject()
    assert window.preferences.theme == target
    assert desktop_panels.load_window_preferences(window.project, 1, settings=window._settings).theme == target


def test_animation_reuses_cached_frames_without_recapturing_window(window, app, monkeypatch):
    window.theme_toggle.click()
    reveal = window._theme_reveal
    reveal.animation.pause()
    assert not reveal.target_snapshot.isNull()
    assert reveal.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    def unexpected_capture(*args):
        pytest.fail('Animation frames must not recapture the widget tree.')
    monkeypatch.setattr(window, 'grab', unexpected_capture)
    for index in range(1, 8):
        reveal.animation.setCurrentTime(index * reveal.animation.duration() // 8)
        app.processEvents()
    reveal.finish()


@pytest.mark.parametrize('initial', ['light', 'dark'])
@pytest.mark.parametrize('phase', ['requesting', 'reasoning', 'tool'])
def test_running_turn_reveals_theme_while_animation_keeps_advancing(window, app, monkeypatch, initial, phase):
    window._apply_settings(replace(window.preferences, theme=initial), changed_fields={'theme'})
    window._set_chat_mode(True)
    page = window.transcript
    row = page.start_message('assistant')
    window.busy = True
    page.set_busy(True)
    page.start_activity(time.monotonic())
    activity = row.activity
    if phase == 'reasoning':
        row.stream.thinking('Keep checking the source. ' * 20)
        row.stream.flush()
        window._turn_stage = '正在思考'
    elif phase == 'tool':
        row.stream.tool(ToolEvent('image', 'generate_image', {'path': 'test.png'}, ToolPhase.START), immediate=True)
        window._turn_stage = '正在执行工具'
    else:
        activity.begin_waiting(1)
        window._turn_stage = '等待模型响应'
    settle(window)
    label = activity.phase_label
    assert activity.running and label._shimmer and label._timer.isActive()
    clock = label._started
    ticks = []
    label._timer.timeout.connect(lambda: ticks.append(time.monotonic()))

    window.theme_toggle.click()
    reveal = window._theme_reveal
    assert isinstance(reveal, ThemeReveal) and reveal.live
    assert reveal.isVisible() and reveal.target_snapshot.isNull()
    assert not reveal.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    monkeypatch.setattr(window, 'grab', lambda: pytest.fail('Live animation must not recapture the window.'))
    assert theme.current() == ('dark' if initial == 'light' else 'light')
    assert window.preferences.theme == window._settings.value('preferences/theme') == theme.current()
    assert activity.running and label._shimmer and label._timer.isActive()
    assert label._started == clock, 'Changing colors must not restart the animation clock.'
    phase_before = window.topbar._busy_phase
    QTest.qWait(120)
    assert len(ticks) >= 3
    assert window.topbar._timer.isActive() and window.topbar._busy_phase != phase_before
    row.stream.thinking('A thought arriving after the theme change.')
    row.stream.flush()
    assert 'A thought arriving after the theme change.' in activity._reasoning
    assert window.busy and page.busy


@pytest.mark.parametrize('initial', ['light', 'dark'])
def test_text_reveal_keeps_advancing_across_theme_switch(window, app, monkeypatch, initial):
    window._apply_settings(replace(window.preferences, theme=initial), changed_fields={'theme'})
    window._set_chat_mode(True)
    row = window.transcript.start_message('assistant')
    window.busy = True
    window.transcript.set_busy(True)
    window.transcript.start_activity(time.monotonic())
    window._turn_stage = '正在回复'
    text = 'A reply continues while the theme changes. ' * 80
    row.stream.text(text)
    row.stream.flush(animate=True)
    before = row.body.toPlainText()
    assert row.stream.pending() and 0 < len(before) < len(text)
    window.theme_toggle.click()
    reveal = window._theme_reveal
    assert isinstance(reveal, ThemeReveal) and reveal.live
    monkeypatch.setattr(window, 'grab', lambda: pytest.fail('Streaming must not recapture the window.'))
    assert row.stream.pending() and row.stream.timer.isActive()
    QTest.qWait(120)
    after = row.body.toPlainText()
    assert len(after) > len(before) and text.startswith(after)
    assert not row.stream.adapter.stopped and window.busy


def test_starting_a_turn_during_idle_reveal_keeps_circle_and_reveals_live_ui(window, app):
    window.theme_toggle.click()
    reveal = window._theme_reveal
    assert reveal is not None
    reveal.animation.pause()
    radius = reveal.max_radius * .4
    reveal.set_radius(radius)
    window.busy = True
    assert window._theme_reveal is reveal
    assert reveal.isVisible() and reveal.live
    assert reveal.radius == radius
    assert not reveal.snapshot.isNull() and reveal.target_snapshot.isNull()
    assert not reveal.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    complete(window, app)


def test_transcript_activity_also_uses_live_circular_reveal(window, app, monkeypatch):
    window._set_chat_mode(True)
    window.transcript.start_message('assistant')
    window.transcript.start_activity(time.monotonic())
    assert not window.busy and window.transcript.activity().running
    assert toggle_theme(window)
    assert isinstance(window._theme_reveal, ThemeReveal)
    assert window._theme_reveal.live
    complete(window, app)


def test_failed_save_and_resize_remove_overlay_without_stranding_input(window, app, monkeypatch):
    before = window.preferences.theme
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError('test disk failure')
        patch.setattr(desktop_panels, 'save_window_preferences', fail)
        assert not toggle_theme(window)
    assert window._theme_reveal is None
    assert window.preferences.theme == before
    window.theme_toggle.click()
    assert window._theme_reveal is not None
    window.resize(window.width() - 20, window.height() - 20)
    settle(window)
    assert window._theme_reveal is None
    assert not any(item.isVisible() for item in window.findChildren(ThemeReveal))


@pytest.mark.parametrize('initial', ['light', 'dark'])
def test_long_history_theme_work_is_limited_to_visible_rows(window, app, monkeypatch, initial):
    window._apply_settings(replace(window.preferences, theme=initial), changed_fields={'theme'})
    window._set_chat_mode(True)
    page = window.transcript
    with page.restore_batch():
        for index in range(90):
            page.start_message('user', f'问题 {index}')
            page.start_message('assistant', '正文与 **重点**、`code`。\n\n' * 18)
    settle(window)
    rows = tuple(page.messages)
    old_style = window.styleSheet()
    bar = page.verticalScrollBar()
    old_scroll = bar.value()
    recolored = []
    original = ChatMessage._recolor_text
    def observe(row):
        recolored.append(row)
        return original(row)
    monkeypatch.setattr(ChatMessage, '_recolor_text', observe)
    began = perf_counter()
    window.theme_toggle.click()
    assert perf_counter() - began < .8
    assert window.styleSheet() == old_style
    assert 0 < len(recolored) < 8, 'Offscreen history must not be repainted on click.'
    assert len(recolored) == len(set(recolored)), 'One theme change must not recolor a row three times.'
    complete(window, app)
    assert tuple(page.messages) == rows
    assert abs(bar.value() - old_scroll) <= 2
    # Scrolling reveals old rows in the new theme, with identical text/font.
    bar.setValue(0)
    app.processEvents()
    first = rows[0]
    assert first._appearance_signature[0] == theme.current()
    assert first in recolored
    assert first.body.toPlainText() == '问题 0'
    from codepulse.desktop.theme import desktop_typography
    assert first.body.document().begin().begin().fragment().charFormat().foreground().color().name() == desktop_typography.INK


class _LiveSurface(QWidget):
    """播放中的视频替身：每帧换色，并且自报"我还在动"。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.color = QColor('#ff0000')
        self.paints = 0

    def theme_live_surface(self):
        return self.isVisible()

    def paintEvent(self, event):
        self.paints += 1
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), self.color)

    def place(self, window):
        self.setGeometry(window.width() - 360, 200, 240, 160)
        self.show()
        self.raise_()
        QApplication.processEvents()
        return self


def _pixel_at(window, widget):
    frame = window.grab().toImage()
    scale = frame.devicePixelRatio()
    point = widget.mapTo(window, widget.rect().center())
    return frame.pixelColor(round(point.x() * scale), round(point.y() * scale))


def test_playing_video_is_punched_out_of_the_theme_reveal(window, app):
    """切主题的旧帧遮罩必须给正在播放的画面留洞，否则视频被定格 560ms。"""
    window._apply_settings(replace(window.preferences, theme='light'), changed_fields={'theme'})
    surface = _LiveSurface(window).place(window)
    surface.color = QColor('#00ff00')      # 切换前的最后一帧
    app.processEvents()
    assert toggle_theme(window)
    reveal = window._theme_reveal
    assert reveal.live and reveal.media_rects
    assert QRect(surface.mapTo(window, QPoint(0, 0)), surface.size()) in reveal.media_rects
    reveal.animation.pause()
    reveal.animation.setCurrentTime(0)     # 圆还没张开：整窗本来都被旧帧盖着
    app.processEvents()
    surface.color = QColor('#0000ff')      # 遮罩挂在上面时来了新一帧
    app.processEvents()
    assert _pixel_at(window, surface).name() == '#0000ff', '正在播放的画面被主题遮罩冻住了'
    reveal.finish()


def test_live_video_restyles_the_window_in_slices(window, app, monkeypatch):
    """有实时画面时整树重贴要切片并归还事件循环，否则视频帧全堵在队列里。"""
    surface = _LiveSurface(window).place(window)
    assert surface.isVisible()
    seen = []
    original = theme.refresh_widgets

    def spy(*args, **kwargs):
        seen.append(kwargs.get('yield_ms'))
        return original(*args, **kwargs)

    monkeypatch.setattr(theme, 'refresh_widgets', spy)
    ticks = []
    timer = QTimer(window)
    timer.setInterval(1)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    try:
        assert toggle_theme(window)
    finally:
        timer.stop()
    assert seen and all(value == 8 for value in seen), seen
    assert ticks, '整树重贴必须把事件循环还回去，否则视频帧全被堵住'
    window._theme_reveal.finish()


def test_idle_window_without_motion_keeps_the_synchronous_restyle(window, app, monkeypatch):
    """没有实时画面时仍走原来的同步整树重贴（切片只在必要时开）。"""
    seen = []
    original = theme.refresh_widgets
    monkeypatch.setattr(theme, 'refresh_widgets',
                        lambda *args, **kwargs: (seen.append(kwargs.get('yield_ms')),
                                                 original(*args, **kwargs))[1])
    assert toggle_theme(window)
    assert seen == [None]
    window._theme_reveal.finish()



def _outline_colors(image, span=4):
    """窗口左缘中部那几列的颜色集合（含 1px 描边，高 dpr 下描边占两列）。"""
    y = image.height() // 2
    return {image.pixelColor(x, y).name() for x in range(span)}


@pytest.mark.parametrize('initial', ['dark', 'light'])
def test_window_outline_waits_for_the_circle_instead_of_switching_first(window, app, initial):
    """黑变白时圆还没扫到边缘，那一圈 1px 描边不能抢先变成新主题的颜色。

    描边由 `WindowBorder` 这个贴边的子控件自绘，而揭示层也是窗口的子控件：边框层
    会在 ChildAdded 后延后一拍把自己 raise 到最上层，讲得通、却把新颜色的描边画在
    旧帧遮罩**上面**——用户看到的就是"还没变完，边缘先变了"。
    """
    window.apply_theme(initial)
    settle(window)
    border = window._window_border
    assert border.isVisible()
    before = _outline_colors(window.grab().toImage())
    assert toggle_theme(window)
    reveal = window._theme_reveal
    reveal.animation.pause()
    reveal.animation.setCurrentTime(0)      # 圆还没张开，整窗还是旧帧
    border.sync()                            # 复现 ChildAdded 那一拍的自我抬升
    app.processEvents()
    during = _outline_colors(window.grab().toImage())
    reveal.animation.setCurrentTime(reveal.animation.duration())
    app.processEvents()
    assert window._theme_reveal is None
    settled = _outline_colors(window.grab().toImage())
    changed = settled - before
    assert changed, '切换完成后描边与底色应当换成新主题'
    assert during & before, '揭示期间描边仍应是旧主题的样子'
    assert not during & changed, f'圆还没扫到窗口边缘，描边就先变成了 {sorted(during & changed)}'
