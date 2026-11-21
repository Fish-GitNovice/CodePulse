"""The entire reading surface scrolls, including its centered side margins."""
import pytest
from types import SimpleNamespace
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit, QTextBrowser

from codepulse.desktop.chat.desktop_chat import ChatTranscript


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    yield app


@pytest.fixture
def transcript(qapp):
    view = ChatTranscript()
    view.resize(1100, 650)
    view.set_reading_inset(220, 200)
    for index in range(25):
        row = QLabel(f'message {index}', view.content)
        row.setFixedHeight(90)
        view.rows.addWidget(row)
    view.show()
    QTest.qWait(30)
    view._scroll_timer.stop()
    assert view.verticalScrollBar().maximum() > 500
    yield view
    view.close()
    view.deleteLater()
    qapp.processEvents()


def wheel(receiver, point, *, angle=-120, pixels=0, inverted=False):
    event = QWheelEvent(QPointF(point), QPointF(receiver.mapToGlobal(point)),
                        QPoint(0, pixels), QPoint(0, angle), Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.ScrollUpdate, inverted)
    QApplication.sendEvent(receiver, event)
    return event.isAccepted()


@pytest.mark.parametrize('angle', [-120, 120])
@pytest.mark.parametrize('side', ['left', 'right'])
def test_blank_side_margins_scroll_like_the_message_viewport(transcript, angle, side):
    bar = transcript.verticalScrollBar()
    middle = bar.maximum() // 2
    bar.setValue(middle)
    wheel(transcript.viewport(), transcript.viewport().rect().center(), angle=angle)
    QTest.qWait(180)
    native_value = bar.value()
    assert native_value != middle
    bar.setValue(middle)
    viewport = transcript.viewport().geometry()
    point = QPoint(viewport.left() // 2 if side == 'left'
                   else (viewport.right() + transcript.verticalScrollBar().parentWidget().x()) // 2,
                   viewport.center().y())
    assert transcript.rect().contains(point) and not viewport.contains(point)
    assert transcript.childAt(point) is None  # This is a frame margin, not a child scroll area.
    assert wheel(transcript, point, angle=angle)
    QTest.qWait(180)
    assert bar.value() == native_value
    assert not transcript.follow_bottom


@pytest.mark.parametrize('inverted', [False, True])
def test_trackpad_delta_and_inversion_keep_native_scrolling(transcript, inverted):
    bar = transcript.verticalScrollBar()
    middle = bar.maximum() // 2
    bar.setValue(middle)
    accepted = wheel(transcript.viewport(), transcript.viewport().rect().center(),
                     angle=0, pixels=-37, inverted=inverted)
    native_value = bar.value()
    bar.setValue(middle)
    assert wheel(transcript, QPoint(50, 200), angle=0, pixels=-37, inverted=inverted) == accepted
    assert bar.value() == native_value


@pytest.mark.parametrize('editor', [QTextBrowser, QPlainTextEdit])
def test_nested_tool_output_or_input_keeps_its_own_scroll(transcript, qapp, editor):
    output = editor(transcript.content)
    output.setFixedHeight(130)
    output.setPlainText('\n'.join(f'output line {i}' for i in range(200)))
    transcript.rows.insertWidget(0, output)
    QTest.qWait(30)
    transcript._scroll_timer.stop()
    outer = transcript.verticalScrollBar()
    inner = output.verticalScrollBar()
    outer.setValue(0)
    inner.setValue(inner.maximum() // 2)
    before = inner.value()
    assert wheel(output.viewport(), output.viewport().rect().center())
    assert inner.value() > before
    assert outer.value() == 0


@pytest.mark.parametrize('width', [1280, 2000])
def test_real_window_side_margins_scroll_without_moving_composer(qapp, monkeypatch, tmp_path, width):
    from codepulse.desktop import desktop_glass
    providers = [SimpleNamespace(name='local', model='offline')]
    monkeypatch.setattr(desktop_glass, 'load', lambda _: SimpleNamespace(providers=providers))
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.user_config_path = tmp_path / 'user-config.yaml'
    try:
        window.resize(width, 850)
        window.show()
        window._set_chat_mode(True)
        window._start_message('assistant', '\n\n'.join(f'对话内容 {i}' for i in range(80)))
        qapp.processEvents()
        window._layout_stage()
        QTest.qWait(40)
        view = window.transcript
        view._scroll_timer.stop()
        bar = view.verticalScrollBar()
        assert bar.maximum() > 500
        bounds = view.viewport().geometry()
        composer = window.composer.geometry()
        scrollbar_position = bar.mapTo(window, QPoint())
        for x in (bounds.left() // 2, (bounds.right() + view.width() - bar.width()) // 2):
            point = QPoint(x, bounds.center().y())
            receiver = window.childAt(window.mapFromGlobal(view.mapToGlobal(point)))
            assert receiver is view
            bar.setValue(bar.maximum() // 2)
            before = bar.value()
            assert wheel(receiver, point)
            QTest.qWait(180)
            assert bar.value() > before
            assert window.composer.geometry() == composer
            assert bar.mapTo(window, QPoint()) == scrollbar_position
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_wheel_moves_in_multiple_frames_and_reverses_without_old_tail(transcript):
    bar = transcript.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    before = bar.value()
    values = []
    bar.valueChanged.connect(values.append)
    try:
        wheel(transcript.viewport(), transcript.viewport().rect().center())
        assert bar.value() == before  # Do not jump a whole notch synchronously.
        QTest.qWait(55)
        assert before < bar.value() < transcript._wheel_scroll.target
        reverse_at = bar.value()
        wheel(transcript.viewport(), transcript.viewport().rect().center(), angle=120)
        QTest.qWait(180)
        assert bar.value() < reverse_at
        assert len(set(values)) >= 5
        assert not transcript._wheel_scroll.timer.isActive()
    finally:
        bar.valueChanged.disconnect(values.append)


def test_drag_and_programmatic_navigation_cancel_pending_wheel_motion(transcript):
    bar = transcript.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    wheel(transcript.viewport(), transcript.viewport().rect().center())
    bar.setSliderDown(True)
    assert not transcript._wheel_scroll.timer.isActive()
    bar.setValue(300)
    bar.setSliderDown(False)
    QTest.qWait(180)
    assert bar.value() == 300
    wheel(transcript.viewport(), transcript.viewport().rect().center())
    bar.setValue(450)
    QTest.qWait(180)
    assert bar.value() == 450


def test_upward_easing_leaves_follow_mode_before_the_bottom_tolerance(transcript):
    from time import monotonic
    bar = transcript.verticalScrollBar()
    bar.setValue(bar.maximum())
    assert transcript.follow_bottom
    wheel(transcript.viewport(), transcript.viewport().rect().center(), angle=120)
    controller = transcript._wheel_scroll
    # Advance just the first small frame, while still inside the old follow
    # threshold. A streaming layout commit must not schedule a jump back down.
    controller.started = monotonic() - .01
    controller.advance()
    assert 0 < bar.maximum() - bar.value() < 24
    assert not transcript.follow_bottom
    transcript._schedule_scroll()
    assert not transcript._scroll_timer.isActive()
    QTest.qWait(180)
    assert not transcript.follow_bottom
    assert bar.value() < bar.maximum()


def test_wheel_notches_accumulate_and_touchpad_stops_wheel_easing(transcript):
    bar = transcript.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    before = bar.value()
    point = transcript.viewport().rect().center()
    for _ in range(3):
        wheel(transcript.viewport(), point)
    target = transcript._wheel_scroll.target
    assert target - before == 3 * QApplication.wheelScrollLines() * bar.singleStep()
    QTest.qWait(180)
    assert bar.value() == target
    wheel(transcript.viewport(), point)
    wheel(transcript.viewport(), point, angle=0, pixels=-20)
    assert not transcript._wheel_scroll.timer.isActive()
    touchpad_at = bar.value()
    QTest.qWait(180)
    assert bar.value() == touchpad_at


def test_accepted_child_wheel_notifies_wallpaper_activity(qapp, monkeypatch, tmp_path):
    from unittest.mock import Mock
    from codepulse.desktop import desktop_glass
    providers = [SimpleNamespace(name='local', model='offline')]
    monkeypatch.setattr(desktop_glass, 'load', lambda _: SimpleNamespace(providers=providers))
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.user_config_path = tmp_path / 'user-config.yaml'
    try:
        window.show()
        window._set_chat_mode(True)
        window._start_message('assistant', 'Long reply.\n\n' * 150)
        QTest.qWait(40)
        note_input = Mock()
        window._wallpaper_motion = SimpleNamespace(note_input=note_input)
        view = window.transcript
        view._scroll_timer.stop()
        view.verticalScrollBar().setValue(300)
        assert wheel(view.viewport(), view.viewport().rect().center())
        assert any(call.args == (QEvent.Type.Wheel,) for call in note_input.call_args_list)
    finally:
        window.__dict__.pop('_wallpaper_motion', None)
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_continuous_wheel_notches_progress_monotonically_without_overshoot(transcript):
    bar = transcript.verticalScrollBar()
    bar.setValue(bar.maximum() // 3)
    point = transcript.viewport().rect().center()
    observed = [bar.value()]
    bar.valueChanged.connect(observed.append)
    try:
        for _ in range(4):
            assert wheel(transcript.viewport(), point, angle=-120)
            QTest.qWait(35)
        target = transcript._wheel_scroll.target
        QTest.qWait(180)
        assert bar.value() == target
        assert all(b >= a for a, b in zip(observed, observed[1:]))
        assert observed[-1] == target
    finally:
        bar.valueChanged.disconnect(observed.append)


def test_range_shrink_clamps_active_wheel_target(transcript):
    bar = transcript.verticalScrollBar()
    bar.setValue(bar.maximum())
    point = transcript.viewport().rect().center()
    assert wheel(transcript.viewport(), point, angle=120)
    assert transcript._wheel_scroll.timer.isActive()
    # Shrink content below the previous scroll position so rangeChanged fires.
    while transcript.rows.count() > 10:
        item = transcript.rows.takeAt(transcript.rows.count() - 1)
        if item.widget() is not None:
            item.widget().hide()
            item.widget().deleteLater()
    QTest.qWait(180)
    assert not transcript._wheel_scroll.timer.isActive()
    assert transcript._wheel_scroll.target <= bar.maximum()
    assert bar.minimum() <= bar.value() <= bar.maximum()


def test_reveal_scroll_area_and_settings_use_smooth_wheel(qapp):
    from PySide6.QtWidgets import QVBoxLayout, QWidget
    from codepulse.desktop.settings.desktop_settings_widgets import CenteredSettingsPage
    from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea

    area = RevealScrollArea()
    content = QWidget()
    content.setFixedHeight(2000)
    area.setWidget(content)
    area.setWidgetResizable(True)
    area.resize(400, 300)
    area.show()

    settings = CenteredSettingsPage('general')
    spacer = QWidget()
    spacer.setFixedHeight(2000)
    settings.content_layout.addWidget(spacer)
    settings.resize(500, 300)
    settings.show()
    QTest.qWait(30)
    try:
        for widget in (area, settings):
            bar = widget.verticalScrollBar()
            assert bar.maximum() > 500
            bar.setValue(0)
            assert wheel(widget.viewport(), widget.viewport().rect().center(), angle=-120)
            immediate = bar.value()
            assert 0 < immediate < widget._wheel_scroll.target
            QTest.qWait(180)
            assert bar.value() == widget._wheel_scroll.target
    finally:
        for widget in (area, settings):
            widget.close()
            widget.deleteLater()
        qapp.processEvents()
