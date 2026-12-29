"""One persistent theme action and a reveal of the actual updated window."""
from dataclasses import replace
import math
import time
from time import perf_counter

import pytest
from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_theme_transition import ThemeReveal, ThemeToggleButton, toggle_theme
from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.agent import ToolPhase, ToolEvent
from test_desktop_redesign import app, window, settle  # noqa: F401
from test_desktop_redesign import settle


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
    # 揭示环的补画是排队的（window.update(ring)）：真实应用里每个动画帧都会
    # 跑一次事件循环把它兑现，这里同样要还一次事件循环再抓帧。
    app.processEvents()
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


@pytest.mark.parametrize('entry', ['account', 'topbar'])
def test_quick_theme_actions_reveal_immediately_without_restyling_sidebar(window, app, entry):
    from PySide6.QtWidgets import QLabel

    sidebar = window.navigation_sidebar
    sidebar_style = sidebar.styleSheet()
    brand = sidebar.findChild(QLabel, 'brand')
    target = theme.LIGHT if theme.is_dark() else theme.DARK
    if entry == 'account':
        window.account_chip.click()
        name = 'accountThemeLight' if target == theme.LIGHT else 'accountThemeDark'
        button = window._account_popup.findChild(QPushButton, name)
    else:
        button = window.theme_toggle

    before = button.grab().toImage()
    QTest.mousePress(button, Qt.MouseButton.LeftButton)
    assert button.grab().toImage() != before
    assert window._theme_reveal is None and theme.current() != target
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
    if entry == 'account':
        app.processEvents()  # Run the queued switch after the popup closes.

    assert theme.current() == window.preferences.theme == target
    assert sidebar.styleSheet() == sidebar_style
    assert theme.token('ink') in brand.styleSheet()
    reveal = window._theme_reveal
    reveal.animation.pause()
    # 首帧立刻有反馈，扩散仍保留完整时长，不能用缩短过渡代替点击响应。
    assert reveal.animation.duration() == 560
    assert reveal.radius == pytest.approx(reveal.max_radius * .1)
    reveal.animation.setCurrentTime(180)
    assert .4 < reveal.radius / reveal.max_radius < .8
    complete(window, app)


@pytest.mark.parametrize('with_message', [False, True])
def test_theme_only_switch_reuses_profile_and_refreshes_chat_once(window, app, monkeypatch, with_message):
    from unittest.mock import Mock

    page = window.transcript
    if with_message:
        window._set_chat_mode(True)
        page.start_message('assistant', '正文与 **重点**')
    assert window._apply_settings(replace(window.preferences, theme='light'), changed_fields={'theme'})
    settle(window)
    read_yaml = Mock(wraps=desktop_panels.load_preferences)
    sync_code = Mock(wraps=window.file_workspace.sync_code_preferences)
    refresh_chat = Mock(wraps=page.apply_appearance)
    monkeypatch.setattr(desktop_panels, 'load_preferences', read_yaml)
    monkeypatch.setattr(window.file_workspace, 'sync_code_preferences', sync_code)
    monkeypatch.setattr(page, 'apply_appearance', refresh_chat)

    window.theme_toggle.click()
    assert page.appearance.theme == window.preferences.theme == theme.DARK
    read_yaml.assert_not_called()
    sync_code.assert_not_called()
    refresh_chat.assert_called_once()
    complete(window, app)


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
    import json

    window._open_settings_now()
    bridge = window._settings_dialog.web_bridge
    bridge.savePreferences(json.dumps({'fontSize': 17}))
    assert window._appearance_preview is None
    window.theme_toggle.click()
    target = window.preferences.theme
    complete(window, app)
    bridge.savePreferences(json.dumps({'fontSize': 18}))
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
    if phase == 'reasoning':
        assert activity.running and label.isHidden() and not label._shimmer
        clock = None
        ticks = []
    else:
        assert activity.running and label._shimmer and label._timer.isActive()
        clock = label._started
        ticks = []
        label._timer.timeout.connect(lambda: ticks.append(time.monotonic()))

    window.theme_toggle.click()
    reveal = window._theme_reveal
    assert isinstance(reveal, ThemeReveal) and reveal.live
    assert reveal.isVisible() and reveal.target_snapshot.isNull()
    # 对话进行中切主题不提前给阶段条/顶栏挖反色洞，圆还没扫到左上角前保持旧帧。
    assert reveal.mask().contains(QPoint(20, 20)), '左上角此刻仍应被旧帧盖着'
    monkeypatch.setattr(window, 'grab', lambda: pytest.fail('Live animation must not recapture the window.'))
    assert theme.current() == ('dark' if initial == 'light' else 'light')
    assert window.preferences.theme == window._settings.value('preferences/theme') == theme.current()
    if phase == 'reasoning':
        assert activity.running and label.isHidden() and not label._shimmer
        QTest.qWait(120)
    else:
        assert activity.running and label._shimmer and label._timer.isActive()
        assert label._started == clock, 'Changing colors must not restart the animation clock.'
        QTest.qWait(120)
        assert len(ticks) >= 3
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
    # 转成 live 后，露面 = 揭示圆（此刻还没有会动的小控件可挖洞）。
    inside_circle = reveal.origin.toPoint() + QPoint(-12, 12)
    assert reveal.exposed.contains(inside_circle)
    assert not reveal.exposed.contains(QPoint(20, window.height() - 20))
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


class _PaintCounter(QWidget):
    """数自己被重绘了几次：摆在揭示圆最后才扫到的角落。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.paints = 0

    def paintEvent(self, event):
        self.paints += 1


def test_covered_widgets_skip_paints_during_the_reveal(window, app):
    """旧帧底下的重绘是白画：遮罩层把它们吃掉，整树不许陪跑。

    一次切主题里被遮住的控件原本要陪跑十几帧整窗重刷（实测 100–200ms，
    这正是"切主题卡一下"的大头）。计数器摆在揭示圆最后才扫到的左下角：
    圆没扫到之前一次都不许画；圆扫到之后必须真正重绘，露出来的像素是
    新鲜的新主题。
    """
    window._apply_settings(replace(window.preferences, theme='light'), changed_fields={'theme'})
    counter = _PaintCounter(window)
    counter.setGeometry(30, window.height() - 260, 160, 120)
    counter.show()
    counter.raise_()
    app.processEvents()
    assert toggle_theme(window)
    # 抓旧帧的 window.grab() 会正当渲染一次（旧帧里得有这颗按钮的像素）。
    after_toggle = counter.paints
    reveal = window._theme_reveal
    reveal.animation.pause()
    reveal.set_radius(0)
    app.processEvents()
    assert counter.paints == after_toggle, '圆还没张开，被旧帧盖住的控件不该陪跑重绘'
    QTest.qWait(150)
    assert counter.paints == after_toggle, '揭示环扫到左下角之前仍不该陪跑重绘'
    complete(window, app)
    app.processEvents()
    assert counter.paints > after_toggle, '圆扫到之后必须真正重绘（露出的像素是新鲜的）'


def test_reveal_leaves_no_stale_pixels_behind(window, app):
    """被吃掉的旧帧底下重绘，必须在揭示收尾时兑现成新主题。

    遮罩收掉的一瞬 Qt 会把露出的整片区域判脏重画。验证收尾后的窗口与
    稳定后的窗口逐像素一致——不会留下"迟到的旧色残影"。
    """
    flash_before = app.cursorFlashTime()
    app.setCursorFlashTime(0)
    try:
        window._apply_settings(replace(window.preferences, theme='light'), changed_fields={'theme'})
        settle(window)
        before = window.grab()
        window.theme_toggle.click()
        complete(window, app)
        settle(window)
        after = window.grab()
        assert before.toImage() != after.toImage(), '主题应当真的翻档'
        QTest.qWait(120)
        assert window.grab().toImage() == after.toImage(), '收尾后不得再有像素变化（迟到残影）'
    finally:
        app.setCursorFlashTime(flash_before)


@pytest.mark.parametrize('initial', ['light', 'dark'])
def test_target_snapshot_renders_sidebar_and_child_widgets_without_holes(window, app, initial):
    """`start()` 隐去遮罩抓目标帧时，事件过滤器不得继续吃掉子控件重绘。

    回归保护：遮罩在 `hide()` 期间仍拦截 `Paint` 会导致 `target_snapshot` 只剩
    窗口底色、右侧主界面全白/全黑，而自带 `WA_OpaquePaintEvent` 的侧栏滚区
    (`navigation_scroll`) 更会留下 alpha=0 透明洞，切主题时整块卡在旧主题里。
    """
    window._apply_settings(replace(window.preferences, theme=initial), changed_fields={'theme'})
    settle(window)
    assert toggle_theme(window)
    reveal = window._theme_reveal
    assert not reveal.live and not reveal.target_snapshot.isNull()
    reveal.animation.pause()
    target_image = reveal.target_snapshot.toImage()
    dpr = target_image.devicePixelRatio()
    # 侧栏滚区与底部输入区在目标帧中必须实际绘出新主题像素（既不透明也不退化成纯窗口底）。
    scroll = window.navigation_scroll
    scroll_center = scroll.mapTo(window, scroll.rect().center())
    scroll_pixel = target_image.pixelColor(round(scroll_center.x() * dpr),
                                           round(scroll_center.y() * dpr))
    assert scroll_pixel.alpha() == 255
    assert scroll_pixel == theme.token_color('sidebar')
    composer_center = window.composer.mapTo(window, window.composer.rect().center())
    composer_pixel = target_image.pixelColor(round(composer_center.x() * dpr),
                                             round(composer_center.y() * dpr))
    assert composer_pixel == theme.token_color('sidebar' if theme.is_dark() else 'sheet')
    complete(window, app)
    settle(window)
    settled = window.grab().toImage()
    assert settled.pixelColor(round(scroll_center.x() * dpr),
                              round(scroll_center.y() * dpr)) == scroll_pixel
    assert settled.pixelColor(round(composer_center.x() * dpr),
                              round(composer_center.y() * dpr)) == composer_pixel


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
    """切主题的旧帧遮罩必须给正在播放的画面留洞，否则视频会在过渡期间定格。"""
    window._apply_settings(replace(window.preferences, theme='light'), changed_fields={'theme'})
    surface = _LiveSurface(window).place(window)
    surface.color = QColor('#00ff00')      # 切换前的最后一帧
    app.processEvents()
    assert toggle_theme(window)
    reveal = window._theme_reveal
    assert reveal.live and reveal.media_rects
    assert QRect(surface.mapTo(window, QPoint(0, 0)), surface.size()) in reveal.media_rects
    reveal.animation.pause()
    reveal.set_radius(0)                   # 圆还没张开：整窗本来都被旧帧盖着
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
    assert seen and all(value == 4 for value in seen), seen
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


def _start_running_turn(window, app):
    """搭一个"对话正在进行"的最小现场：等待响应相位，圆环与忙线都在跑。"""
    window._set_chat_mode(True)
    row = window.transcript.start_message('assistant')
    window.busy = True
    window.transcript.set_busy(True)
    window.transcript.start_activity(time.monotonic())
    activity = row.activity
    activity.begin_waiting(1)
    settle(window)
    return row, activity


def test_turn_indicators_do_not_punch_inverted_holes_into_unrevealed_chrome(window, app):
    """进行中切主题时，未揭示区不得挖洞反色，同时阶段条小圈继续平滑动画。"""
    window._apply_settings(replace(window.preferences, theme='light'), changed_fields={'theme'})
    row, activity = _start_running_turn(window, app)
    label = activity.phase_label
    assert label._shimmer and label._timer.isActive()
    assert toggle_theme(window)
    reveal = window._theme_reveal
    reveal.animation.pause()
    reveal.animation.setCurrentTime(0)
    label_rect = QRect(label.mapTo(window, QPoint(0, 0)), label.size())
    assert not reveal.exposed.intersects(label_rect)

    def crop(image, rect):
        scale = image.devicePixelRatio()
        return image.copy(round(rect.x() * scale), round(rect.y() * scale),
                          round(rect.width() * scale), round(rect.height() * scale))

    during = window.grab().toImage()
    # 未揭示区背景保持旧浅色主题，不会提前翻成深色整行反色条
    label_bg = during.pixelColor(round((label_rect.right() - 4) * during.devicePixelRatio()),
                                 round(label_rect.center().y() * during.devicePixelRatio()))
    assert label_bg.red() > 240 and label_bg.green() > 240 and label_bg.blue() > 240

    QTest.qWait(180)
    after = window.grab().toImage()
    assert crop(after, label_rect) != crop(during, label_rect), '遮罩下阶段条小圈/闪光应继续转动'
    reveal.finish()
    assert window.busy and row.activity.running


def test_sidebar_running_spinner_keeps_spinning_under_reveal_without_inverting(window, app):
    """启用 runningIndicator 的左侧栏会话列表在切主题遮罩下保持旧底色并继续转动。"""
    from PySide6.QtWidgets import QListWidgetItem
    from codepulse.desktop.shell.desktop_navigation import ConversationDelegate, RUNNING_ROLE

    window._apply_settings(replace(window.preferences, theme='light'), changed_fields={'theme'})
    window.recent_box.clear()
    previous_flag = window.recent_box.property('runningIndicator')
    previous_delegate = window.recent_box.itemDelegate()
    window.recent_box.setProperty('runningIndicator', True)
    delegate = ConversationDelegate(window.recent_box)
    window.recent_box.setItemDelegate(delegate)
    item = QListWidgetItem('Running session')
    item.setData(RUNNING_ROLE, True)
    window.recent_box.addItem(item)
    window.recent_heading.show()
    window.recent_box.show()
    height = max(34, window.recent_box.sizeHintForRow(0) + 4)
    window.recent_box.setFixedHeight(height)
    window.recent_reveal.set_expanded(True, height)
    settle(window)

    assert delegate._running_rows and delegate._spin_timer.isActive()
    reveal = None
    try:
        assert toggle_theme(window)
        reveal = window._theme_reveal
        reveal.animation.pause()
        reveal.animation.setCurrentTime(0)

        viewport = window.recent_box.viewport()
        item_rect = window.recent_box.visualItemRect(item)
        spinner_rect = QRect(viewport.mapTo(window, QPoint(max(0, item_rect.right() - 28), item_rect.top())),
                             QSize(26, item_rect.height()))
        assert not reveal.exposed.intersects(spinner_rect)

        def crop(image, rect):
            scale = image.devicePixelRatio()
            return image.copy(round(rect.x() * scale), round(rect.y() * scale),
                              round(rect.width() * scale), round(rect.height() * scale))

        during = window.grab().toImage()
        bg_px = during.pixelColor(round((spinner_rect.right() - 3) * during.devicePixelRatio()),
                                  round(spinner_rect.center().y() * during.devicePixelRatio()))
        assert bg_px.red() > 235 and bg_px.green() > 235 and bg_px.blue() > 235
        QTest.qWait(160)
        after = window.grab().toImage()
        assert crop(after, spinner_rect) != crop(during, spinner_rect), '遮罩下左侧栏运行小圈圈应继续转动'
    finally:
        if reveal is not None:
            reveal.finish()
        window.recent_box.setProperty('runningIndicator', previous_flag)
        window.recent_box.setItemDelegate(previous_delegate)
        delegate.deleteLater()


def test_running_turn_restyles_the_window_in_slices(window, app, monkeypatch):
    """进行中的一轮没有视频也要切片：整树重贴不能独占事件循环。

    独占的那 150–280ms 里 16ms/33ms 的动画定时器一个都进不来——这正是
    "小圈圈和顶部流动条一起卡死"的第二条根因。
    """
    _start_running_turn(window, app)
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
    assert seen and all(value == 4 for value in seen), seen
    assert ticks, '整树重贴必须把事件循环还回去，否则圆环和忙线全被堵住'
    window._theme_reveal.finish()


def test_apply_theme_during_a_running_turn_slices_even_without_the_toggle(window, app, monkeypatch):
    """不经过按钮的路径（系统配色、设置页落账）在轮次进行中同样切片。

    `apply_theme` 的默认 smooth 要自己认出"有一轮在跑"，不能只依赖
    `toggle_theme` 留下的标记。
    """
    window._apply_settings(replace(window.preferences, theme='light'), changed_fields={'theme'})
    window.busy = True
    seen = []
    original = theme.refresh_widgets

    def spy(*args, **kwargs):
        seen.append(kwargs.get('yield_ms'))
        return original(*args, **kwargs)

    monkeypatch.setattr(theme, 'refresh_widgets', spy)
    try:
        window.apply_theme('dark')
        assert seen == [4]
        window.busy = False
        seen.clear()
        window.apply_theme('light')
        assert seen == [None], '空闲窗口仍走同步全量重贴'
    finally:
        window.busy = False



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
    reveal.set_radius(0)                    # 圆还没张开，整窗还是旧帧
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


def _backing_pixel(window, widget, local_point):
    store = window.backingStore()
    device = store.paintDevice() if store is not None else None
    assert hasattr(device, 'pixelColor'), 'Expected raster QImage backing store'
    dpr = device.devicePixelRatio()
    point = widget.mapTo(window, local_point)
    return device.pixelColor(round(point.x() * dpr), round(point.y() * dpr))


@pytest.mark.parametrize('initial', ['light', 'dark'])
def test_live_reveal_repaints_opaque_viewports_and_never_blanks_window(window, app, initial):
    """进行中切主题：不透明视口（对话区/侧栏）必须随揭示圆重绘，且收尾帧不得整窗透明闪黑。

    回归两条实拍故障：
    1. `_expose_delta` 只调 `window.update()`，Qt 会跳过带 `WA_OpaquePaintEvent`
       的 `TranscriptViewport` 和 `NavigationViewport`，整片对话区与侧栏列表
       在整个过渡期间停在旧主题，甚至出现新色文字压旧底色（黑字压黑底）；
    2. 圆扫满窗口时 `covered` 变空，`setMask(QRegion())` 反而把遮罩清掉，
       `WA_OpaquePaintEvent` 覆盖层空绘一帧把 `WA_TranslucentBackground` 窗口
       整个冲成 alpha=0（录屏里整窗消失 1–3 帧）。
    """
    window._apply_settings(replace(window.preferences, theme=initial), changed_fields={'theme'})
    window._set_chat_mode(True)
    from codepulse.desktop.chat.desktop_chat_widgets import UserBubble

    user_msg = window.transcript.start_message('user', '第一条用户提问')
    row = window.transcript.start_message('assistant')
    window.busy = True
    window.transcript.set_busy(True)
    window.transcript.start_activity(time.monotonic())
    row.activity.begin_waiting(1)
    row.stream.text('正在流式输出内容用于验证主题揭示。' * 6)
    row.stream.flush(animate=False)
    settle(window)

    target = 'dark' if initial == 'light' else 'light'
    expected_canvas = theme.DESIGN_TOKENS[target]['canvas']
    expected_user_bg = theme.DESIGN_TOKENS[target]['user_bg']
    expected_sidebar = theme.DESIGN_TOKENS[target]['sidebar']
    tx_vp = window.transcript.viewport()
    nav_vp = window.navigation_scroll.viewport()
    bubble = user_msg.findChild(UserBubble)
    assert bubble is not None
    tx_canvas_point = QPoint(40, 40)
    tx_bubble_point = bubble.mapTo(tx_vp, QPoint(bubble.width() - 8, 8))
    nav_point = nav_vp.rect().center()

    assert toggle_theme(window)
    reveal = window._theme_reveal
    assert isinstance(reveal, ThemeReveal) and reveal.live
    reveal.animation.pause()

    # 圆扫过右上角后的对话视口与用户气泡：不能继续停在旧主题色。
    reveal.animation.setCurrentTime(round(reveal.animation.duration() * 0.65))
    app.processEvents()
    tx_mid = _backing_pixel(window, tx_vp, tx_canvas_point)
    bubble_mid = _backing_pixel(window, tx_vp, tx_bubble_point)
    assert tx_mid.alpha() == 255 and tx_mid.name() == expected_canvas
    assert bubble_mid.alpha() == 255 and bubble_mid.name() == expected_user_bg

    # 圆扫过全窗（包括最后几帧 `covered` 变空）：侧栏和对话区都已翻新且窗口不得透明消失。
    for frac in (0.85, 0.99):
        reveal.animation.setCurrentTime(round(reveal.animation.duration() * frac))
        app.processEvents()
        tx_px = _backing_pixel(window, tx_vp, tx_canvas_point)
        nav_px = _backing_pixel(window, nav_vp, nav_point)
        assert tx_px.alpha() == 255 and tx_px.name() == expected_canvas
        assert nav_px.alpha() == 255 and nav_px.name() == expected_sidebar

    complete(window, app)
    tx_done = _backing_pixel(window, tx_vp, tx_canvas_point)
    nav_done = _backing_pixel(window, nav_vp, nav_point)
    assert tx_done.alpha() == 255 and tx_done.name() == expected_canvas
    assert nav_done.alpha() == 255 and nav_done.name() == expected_sidebar


def test_theme_toggle_and_sidebar_add_button_use_circular_surfaces(window, app):
    window._apply_settings(replace(window.preferences, theme='dark'), changed_fields={'theme'})
    settle(window)

    toggle = window.theme_toggle
    toggle.setDown(True)
    app.processEvents()
    toggle_img = toggle.grab().toImage()
    dpr = toggle_img.devicePixelRatio()
    assert toggle_img.pixelColor(1, 1).alpha() == 0, '主题按钮按下反馈四角必须是透明正圆'
    assert toggle_img.pixelColor(round(toggle.width() / 2 * dpr), round(4 * dpr)).alpha() > 0
    toggle.setDown(False)
    app.processEvents()

    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QStyle, QStyleOptionButton

    add_space = window.navigation_sidebar.findChild(QPushButton, 'sideTool')
    assert add_space is not None and add_space.width() == add_space.height() == 22
    option = QStyleOptionButton()
    add_space.initStyleOption(option)
    option.state = QStyle.StateFlag.State_Enabled | QStyle.StateFlag.State_MouseOver
    side_img = QImage(add_space.size(), QImage.Format.Format_ARGB32_Premultiplied)
    side_img.fill(Qt.GlobalColor.transparent)
    with QPainter(side_img) as painter:
        add_space.style().drawControl(QStyle.ControlElement.CE_PushButton, option, painter, add_space)
    assert side_img.pixelColor(1, 1).alpha() == 0, '侧栏 + 按钮四角必须是透明正圆'
    assert side_img.pixelColor(add_space.width() // 2, 3).alpha() > 0


def test_settings_theme_card_switch_runs_the_top_right_reveal(window, app):
    """设置页切换主题必须走右上角扩散过渡并保持设置页与主窗状态同步。"""
    import json

    window._apply_settings(replace(window.preferences, theme='light'), changed_fields={'theme'})
    settle(window)
    window._open_settings_now()
    app.processEvents()
    page = window._settings_dialog
    bridge = page.web_bridge
    assert bridge.build_initial_state()['theme'] == 'light'

    bridge.savePreferences(json.dumps({'theme': 'dark'}))
    reveal = window._theme_reveal
    assert isinstance(reveal, ThemeReveal), '设置页换主题也要有扩散过渡'
    reveal.animation.pause()
    assert reveal.origin.toPoint() == window.rect().topRight()
    complete(window, app)
    assert window.preferences.theme == theme.current() == 'dark'
    assert bridge.build_initial_state()['theme'] == 'dark'

    # 反向再切一次：走同一条路，不出双过渡。
    bridge.savePreferences(json.dumps({'theme': 'light'}))
    assert isinstance(window._theme_reveal, ThemeReveal)
    complete(window, app)
    assert window.preferences.theme == 'light'
    assert bridge.build_initial_state()['theme'] == 'light'
    page.reject()


def test_reveal_never_eats_repaints_of_floating_windows(window, app):
    """遮罩的事件过滤器只管宿主窗口自己的控件。

    浮动设置页、各类弹窗是独立顶层窗口，浮在遮罩**上方**：它们的重绘被吃掉
    只会留下旧主题残影（选中态、卡片底色全都停在旧帧），主题切完也不刷新。
    内嵌页（走 main_stack 的形态）仍在宿主树里，必须照旧被遮罩管辖。
    """
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtWidgets import QLabel, QWidget

    update = QEvent(QEvent.Type.UpdateRequest)

    # 浮动窗口（独立顶层）：重绘必须放行。
    floater = QWidget(window, Qt.WindowType.Window)
    floater.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    floater.setStyleSheet('background:#202020;')
    floater.resize(120, 60)
    floater.move(window.rect().topRight() - QPoint(60, 0))
    float_child = QLabel(floater)
    floater.show()
    app.processEvents()

    QTest.mouseClick(window.theme_toggle, Qt.MouseButton.LeftButton)
    reveal = window._theme_reveal
    assert isinstance(reveal, ThemeReveal)
    assert not reveal.eventFilter(floater, update), '浮动窗口的重绘不得被吃'
    assert not reveal.eventFilter(float_child, update), '浮动窗口的子控件同样放行'
    # 宿主自己的控件：在旧帧底下，照旧吃掉（重贴期间画了也是白画）。
    assert reveal.eventFilter(window.composer, update)
    complete(window, app)
    floater.deleteLater()


@pytest.mark.parametrize('initial', ['dark', 'light'])
@pytest.mark.parametrize('expanded', [False, True])
def test_workspace_live_media_hole_preserves_main_panel_frame_corners_and_borders(
    window, app, initial, expanded,
):
    """右侧栏内嵌实时网页/视频视图切主题时，媒体洞不得把 MainPanelFrame 的圆角和描边抠空。

    回归视频故障：HTML 预览的 `QWebEngineView` 紧贴主卡片右边与底边（展开态还贴左边），
    遮罩按视图外接矩形直接挖洞会把压在上面的 `MainPanelFrame` 1px 描边与 12px 右下
    圆角一起露出来；点击切主题瞬间、扩散圆还没启动前，右下角和右/底边就抢先翻成新主题
    色，呈现明显的亮/暗色镂空缺口；且小数 DPI 下重复路径裁剪还会留下一圈 alpha<255
    的半透明缝。
    """
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QVBoxLayout

    class _WorkspaceLivePreview(QWidget):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
            self.color = QColor('#122944')
            lay = QVBoxLayout(self)
            lay.setContentsMargins(0, 0, 0, 0)
            self.view = QWidget(self)
            self.view.paintEvent = self._paint_view
            lay.addWidget(self.view)

        def _paint_view(self, event):
            with QPainter(self.view) as painter:
                painter.fillRect(event.rect(), self.color)

        def paintEvent(self, event):
            with QPainter(self) as painter:
                painter.fillRect(event.rect(), theme.token_color('canvas'))

        def theme_live_surface(self):
            return self.isVisible() and self.view.isVisible()

        def theme_live_rect(self):
            return self.view

    window._apply_settings(replace(window.preferences, theme=initial), changed_fields={'theme'})
    window.file_workspace.set_open(True)
    preview = _WorkspaceLivePreview(window.file_workspace.pages)
    window.file_workspace.pages.addWidget(preview)
    window.file_workspace.pages.setCurrentWidget(preview)
    if window.file_workspace.expanded != expanded:
        window.file_workspace.toggle_expanded()
    settle(window)

    frame = window.main_panel_frame
    assert frame.isVisible()
    fo = frame.mapTo(window, QPoint(0, 0))
    br_pt = QPoint(fo.x() + frame.width() - 2, fo.y() + frame.height() - 2)
    bl_pt = QPoint(fo.x() + 1, fo.y() + frame.height() - 2)
    right_edge_pt = QPoint(fo.x() + frame.width() - 1, fo.y() + frame.height() // 2)
    bottom_edge_pt = QPoint(fo.x() + frame.width() - 100, fo.y() + frame.height() - 1)
    interior_pt = preview.view.mapTo(window, preview.view.rect().center())

    before = window.grab().toImage()
    dpr = before.devicePixelRatio()

    def sample(img, pt):
        return img.pixelColor(round(pt.x() * dpr), round(pt.y() * dpr))

    old_br = sample(before, br_pt)
    old_bl = sample(before, bl_pt)
    old_right = sample(before, right_edge_pt)
    old_bottom = sample(before, bottom_edge_pt)

    assert toggle_theme(window)
    reveal = window._theme_reveal
    assert isinstance(reveal, ThemeReveal) and reveal.live and reveal.media_rects
    reveal.animation.pause()
    reveal.set_radius(0)
    # 洞内实时画面仍须在 r=0 时立即刷新，不能被旧帧冻住。
    preview.color = QColor('#00cc66')
    preview.view.update()
    app.processEvents()

    # r=0：主卡片外框右下角（及展开态左下角）与右/底描边必须仍在旧帧遮罩之下。
    assert reveal.covered.contains(br_pt)
    assert reveal.covered.contains(right_edge_pt)
    assert reveal.covered.contains(bottom_edge_pt)
    if expanded:
        assert reveal.covered.contains(bl_pt)

    at_zero = window.grab().toImage()
    assert sample(at_zero, interior_pt).name() == '#00cc66', '洞内实时画面在 r=0 必须照常刷新'
    assert sample(at_zero, br_pt) == old_br, '切主题瞬间右下圆角不得提前翻成新主题色'
    assert sample(at_zero, right_edge_pt) == old_right, '切主题瞬间右边线不得提前翻色'
    assert sample(at_zero, bottom_edge_pt) == old_bottom, '切主题瞬间底边线不得提前翻色'
    if expanded:
        assert sample(at_zero, bl_pt) == old_bl, '展开态左下圆角不得提前翻色'

    # 扩散圆扫过右下角后，外框与圆角翻为新主题，且 backing store 不留任何半透明镂空像素。
    target = 'light' if initial == 'dark' else 'dark'
    expected_shell = theme.DESIGN_TOKENS[target]['canvas_shell']
    for frac in (0.45, 0.90):
        reveal.set_radius(reveal.max_radius * frac)
        app.processEvents()
        store = window.backingStore().paintDevice().convertToFormat(QImage.Format.Format_ARGB32)
        sdpr = store.devicePixelRatio()
        x0 = round(fo.x() * sdpr)
        y0 = round(fo.y() * sdpr)
        x1 = round((fo.x() + frame.width()) * sdpr)
        y1 = round((fo.y() + frame.height()) * sdpr)
        # 抽样扫描主卡片全区与媒体洞四周边界，确认无 alpha < 255 缝隙。
        for x in range(x0, x1, 4):
            assert store.pixelColor(x, y0 + 1).alpha() == 255
            assert store.pixelColor(x, y1 - 2).alpha() == 255
        for rect in reveal.media_rects:
            ry = round(rect.top() * sdpr)
            for x in range(round(rect.left() * sdpr), round(rect.right() * sdpr), 4):
                assert store.pixelColor(x, max(0, ry - 1)).alpha() == 255
                assert store.pixelColor(x, ry).alpha() == 255

    assert _backing_pixel(window, frame, QPoint(frame.width() - 2, frame.height() - 2)).name() == expected_shell
    complete(window, app)
    window.file_workspace.pages.removeWidget(preview)
    preview.deleteLater()
    if window.file_workspace.expanded:
        window.file_workspace.toggle_expanded()


@pytest.mark.parametrize('initial', ['dark', 'light'])
def test_workspace_divider_follows_circular_reveal_with_live_media(window, app, initial):
    """分屏态打开实时网页预览切主题时，右侧栏左缘分隔线必须随扩散圆逐段翻色而非瞬间变色。

    回归截图故障：`FileWorkspace.divider`（`WorkspaceEdge`）在工作台左缘 x=0 处绘制
    1 物理像素竖线，正贴着 `HtmlPreview` / `WorkspaceBrowser` 视口的左缘。分屏态下
    它位于主卡片中部，不在 `MainPanelFrame` 外圈内；媒体洞若未把这条分隔线扣出，
    点击切主题瞬间、扩散圆还没扫到前，整段预览区旁的分隔线就会直接跳变成新主题色。
    """
    from PySide6.QtWidgets import QVBoxLayout

    class _WorkspaceLivePreview(QWidget):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
            self.color = QColor('#040812')
            lay = QVBoxLayout(self)
            lay.setContentsMargins(0, 0, 0, 0)
            self.view = QWidget(self)
            self.view.paintEvent = self._paint_view
            lay.addWidget(self.view)

        def _paint_view(self, event):
            with QPainter(self.view) as painter:
                painter.fillRect(event.rect(), self.color)

        def paintEvent(self, event):
            with QPainter(self) as painter:
                painter.fillRect(event.rect(), theme.token_color('canvas'))

        def theme_live_surface(self):
            return self.isVisible() and self.view.isVisible()

        def theme_live_rect(self):
            return self.view

    window._apply_settings(replace(window.preferences, theme=initial), changed_fields={'theme'})
    window.file_workspace.set_open(True)
    if window.file_workspace.expanded:
        window.file_workspace.toggle_expanded()
    preview = _WorkspaceLivePreview(window.file_workspace.pages)
    window.file_workspace.pages.addWidget(preview)
    window.file_workspace.pages.setCurrentWidget(preview)
    settle(window)

    target = 'light' if initial == 'dark' else 'dark'
    old_divider = theme.DESIGN_TOKENS[initial]['canvas_border']
    new_divider = theme.DESIGN_TOKENS[target]['canvas_border']
    divider = window.file_workspace.divider
    assert divider.isVisible()

    dx = divider.mapTo(window, QPoint(0, 0)).x()
    view_top = preview.view.mapTo(window, QPoint(0, 0)).y()
    view_bottom = view_top + preview.view.height()
    pt_header = QPoint(dx, divider.mapTo(window, QPoint(0, 20)).y())
    pt_upper = QPoint(dx, view_top + 40)
    pt_lower = QPoint(dx, view_bottom - 40)
    pt_inside = preview.view.mapTo(window, preview.view.rect().center())

    def sample(img, pt):
        scale = img.devicePixelRatio()
        return img.pixelColor(round(pt.x() * scale), round(pt.y() * scale)).name()

    try:
        assert toggle_theme(window)
        reveal = window._theme_reveal
        assert isinstance(reveal, ThemeReveal) and reveal.live and reveal.media_rects
        reveal.animation.pause()
        reveal.set_radius(0)
        preview.color = QColor('#00cc66')
        preview.view.update()
        app.processEvents()

        # r=0：整条分隔线（顶栏段、预览区上段、预览区下段）都必须仍在旧帧遮罩之下。
        assert reveal.covered.contains(pt_header)
        assert reveal.covered.contains(pt_upper)
        assert reveal.covered.contains(pt_lower)
        at_zero = window.grab().toImage()
        assert sample(at_zero, pt_inside) == '#00cc66', '预览区内部实时画面在 r=0 必须照常刷新'
        assert sample(at_zero, pt_header) == old_divider
        assert sample(at_zero, pt_upper) == old_divider, '扩散圆未到时预览区旁分隔线不得抢先变色'
        assert sample(at_zero, pt_lower) == old_divider, '扩散圆未到时预览区旁分隔线不得抢先变色'

        # 扩散圆扫过上段、尚未扫到下段：上段翻为新主题色，下段仍保持旧主题色。
        ox, oy = reveal.origin.x(), reveal.origin.y()
        d_upper = math.hypot(pt_upper.x() - ox, pt_upper.y() - oy)
        d_lower = math.hypot(pt_lower.x() - ox, pt_lower.y() - oy)
        assert d_lower > d_upper + 24
        reveal.set_radius((d_upper + d_lower) / 2.0)
        app.processEvents()
        mid_grab = window.grab().toImage()
        mid_store = window.backingStore().paintDevice()
        assert sample(mid_grab, pt_upper) == new_divider
        assert sample(mid_grab, pt_lower) == old_divider
        assert sample(mid_store, pt_upper) == new_divider
        assert sample(mid_store, pt_lower) == old_divider

        complete(window, app)
        settled = window.grab().toImage()
        assert sample(settled, pt_upper) == new_divider
        assert sample(settled, pt_lower) == new_divider
    finally:
        if window._theme_reveal is not None:
            window._theme_reveal.finish()
        window.file_workspace.pages.removeWidget(preview)
        preview.deleteLater()


