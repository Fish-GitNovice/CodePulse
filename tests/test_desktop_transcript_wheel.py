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
    from PySide6.QtWidgets import QWidget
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


def test_live_reasoning_scroll_does_not_push_outer_transcript_upward(qapp):
    """Inner auto-scroll of ActivityThought must never drift the outer transcript upward."""
    import time
    from codepulse.agent import ToolEvent, ToolPhase
    from codepulse.tool import Result

    view = ChatTranscript()
    view.resize(900, 600)
    view.show()
    try:
        for i in range(6):
            view.start_message('user', f'用户消息 {i}\n' + '内容 ' * 30)
            msg = view.start_message('assistant', f'助手回复 {i}\n' + '正文 ' * 40)
            msg.stream.flush()
        QTest.qWait(30)

        view.start_message('user', '请深度分析这个问题')
        reply = view.start_message('assistant')
        reply.set_generating(True)
        view.start_activity(time.monotonic())
        for i in range(20):
            view.tool_event(ToolEvent(f't{i}', 'read', {'path': f'file_{i}.py'}, ToolPhase.END, Result('ok', False)))
        reply.stream.flush()
        for i in range(15):
            view.reasoning(f'初始思考 {i}：检查代码结构...\n')
            reply.stream.flush()
        QTest.qWait(30)

        bar = view.verticalScrollBar()
        thought = next(iter(reply.activity._thought_rows.values()))
        assert thought.browser is not None
        assert thought.browser.verticalScrollBar().maximum() > 0

        # Leave follow_bottom slightly above the bottom while tools sit at the
        # top of the viewport and the live reasoning box sits below them.
        bar.setValue(bar.maximum() - 40)
        QTest.qWait(20)
        assert not view.follow_bottom
        before = bar.value()
        inner_before = thought.browser.verticalScrollBar().value()
        anchor = view._reading_anchor()
        assert anchor is not None and anchor[0] is not thought.browser

        for step in range(15):
            view.reasoning(f'继续思考步骤 {step}：深入追踪状态...\n' * 3)
            reply.stream.flush()
        QTest.qWait(20)

        assert thought.browser.verticalScrollBar().value() > inner_before + 300
        assert not view.follow_bottom
        assert abs(bar.value() - before) <= 1
    finally:
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_downward_wheel_near_bottom_preserves_follow_mode_during_streaming(qapp):
    """Scrolling downward near the bottom while streaming must not disable follow_bottom."""
    import time
    from codepulse.agent import ToolEvent, ToolPhase
    from codepulse.tool import Result

    view = ChatTranscript()
    view.resize(900, 600)
    view.show()
    try:
        for i in range(6):
            view.start_message('user', f'用户消息 {i}\n' + '内容 ' * 30)
            msg = view.start_message('assistant', f'助手回复 {i}\n' + '正文 ' * 40)
            msg.stream.flush()
        QTest.qWait(30)

        view.start_message('user', '继续分析')
        reply = view.start_message('assistant')
        reply.set_generating(True)
        view.start_activity(time.monotonic())
        for i in range(20):
            view.tool_event(ToolEvent(f'd{i}', 'read', {'path': f'mod_{i}.py'}, ToolPhase.END, Result('ok', False)))
        reply.stream.flush()
        for i in range(15):
            view.reasoning(f'思考 {i}...\n')
            reply.stream.flush()
        QTest.qWait(30)

        bar = view.verticalScrollBar()
        view._scroll_timer.stop()
        bar.setValue(bar.maximum() - 10)
        assert bar.value() < bar.maximum()
        assert view.follow_bottom

        assert wheel(view.viewport(), view.viewport().rect().center(), angle=-120)
        assert view.follow_bottom

        for step in range(10):
            view.reasoning(f'更多思考 {step}...\n' * 4)
            reply.stream.flush()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and (bar.value() != bar.maximum() or view._wheel_scroll.applying):
            QTest.qWait(20)

        assert view.follow_bottom
        assert bar.value() == bar.maximum()
    finally:
        view.close()
        view.deleteLater()
        qapp.processEvents()


def _dispatch_wheel_tree(receiver, point, *, angle_x=0, angle_y=-120, pixel_x=0, pixel_y=0):
    """Send a wheel event to ``receiver`` and propagate up parents until accepted, like Qt."""
    global_pos = QPointF(receiver.mapToGlobal(point))
    target = receiver
    while target is not None:
        local_pos = QPointF(target.mapFromGlobal(global_pos.toPoint()))
        event = QWheelEvent(
            local_pos, global_pos,
            QPoint(pixel_x, pixel_y), QPoint(angle_x, angle_y),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.ScrollUpdate, False,
        )
        event.setAccepted(False)
        QApplication.sendEvent(target, event)
        if event.isAccepted():
            return target
        target = target.parentWidget()
    return None


def test_scrollable_edit_preview_contains_boundary_wheel_without_scrolling_transcript(transcript, qapp):
    from codepulse.desktop.workspace.desktop_edit_preview import FileEditPreview

    old_lines = '\n'.join(f'old_{i} = {i}' for i in range(40))
    new_lines = '\n'.join(f'new_{i} = {i}' for i in range(40))
    preview = FileEditPreview('edit', {'path': 'src/demo.py', 'old_string': old_lines, 'new_string': new_lines}, transcript.content)
    transcript.rows.insertWidget(0, preview)
    transcript._scroll_timer.stop()
    QTest.qWait(40)

    code = preview.code
    inner = code.verticalScrollBar()
    outer = transcript.verticalScrollBar()
    assert inner.maximum() > 0

    for target_widget in (code.viewport(), code.gutter, code.verticalScrollBar()):
        pos = target_widget.rect().center()
        for inner_pos, angle_y, pixel_y in (
            (inner.maximum(), -120, 0),
            (inner.maximum(), 0, -24),
            (inner.minimum(), 120, 0),
            (inner.minimum(), 0, 24),
        ):
            middle = outer.maximum() // 2
            outer.setValue(middle)
            transcript._wheel_scroll.stop()
            inner.setValue(inner_pos)
            accepted_by = _dispatch_wheel_tree(target_widget, pos, angle_y=angle_y, pixel_y=pixel_y)
            QTest.qWait(40)
            assert accepted_by in (code, target_widget)
            assert inner.value() == inner_pos
            assert outer.value() == middle
            assert not transcript._wheel_scroll.timer.isActive()


def test_short_non_scrollable_edit_preview_passes_wheel_to_transcript(transcript, qapp):
    from codepulse.desktop.workspace.desktop_edit_preview import FileEditPreview

    preview = FileEditPreview('edit', {'path': 'src/small.py', 'old_string': 'a = 1', 'new_string': 'a = 2'}, transcript.content)
    transcript.rows.insertWidget(0, preview)
    transcript._scroll_timer.stop()
    QTest.qWait(40)

    code = preview.code
    assert code.verticalScrollBar().maximum() == 0
    outer = transcript.verticalScrollBar()
    middle = outer.maximum() // 2
    outer.setValue(middle)
    accepted_by = _dispatch_wheel_tree(code.viewport(), code.viewport().rect().center(), angle_y=-120)
    QTest.qWait(180)
    assert accepted_by in (transcript, transcript.viewport())
    assert outer.value() > middle


def test_nested_read_shell_and_thought_views_contain_boundary_wheel_only_when_scrollable(transcript, qapp):
    import json
    from codepulse.desktop.chat.desktop_activity_records import ActivityThought
    from codepulse.desktop.chat.desktop_tool_details import shell_tool_card
    from codepulse.desktop.workspace.desktop_file_preview import FileReadPreview

    long_read = '\n'.join(f'{i + 1}\tline_{i} = {i}' for i in range(60))
    read_card = FileReadPreview({'path': 'long.py'}, long_read, transcript.content)
    wide_read = FileReadPreview({'path': 'wide.py'}, '1\t' + ('x' * 400) + '\n2\ty', transcript.content)
    shell_output = json.dumps({'stdout': '\n'.join(f'line {i}' for i in range(50)), 'exit_code': 0})
    shell_card = shell_tool_card({'command': 'cat log.txt'}, shell_output, failed=False, state='end', parent=transcript.content)
    shell_text = shell_card.findChild(QPlainTextEdit, 'shellToolOutput')
    thought = ActivityThought(transcript.content)
    thought.append('\n\n'.join(f'第 {i} 段：思考过程。' for i in range(80)))
    thought.set_completed()
    thought.show()
    thought.toggle.click()

    for widget in (read_card, wide_read, shell_card, thought):
        transcript.rows.insertWidget(0, widget)
    msg = transcript.start_message('assistant', '普通正文回复 ' * 15)
    msg.stream.flush()
    transcript._scroll_timer.stop()
    QTest.qWait(50)

    outer = transcript.verticalScrollBar()
    # 1. Scrollable FileReadPreview, ShellOutput, and ActivityThought.browser contain boundary wheels.
    for box in (read_card.code, shell_text, thought.browser):
        inner = box.verticalScrollBar()
        assert inner.maximum() > 0
        for boundary, angle_y in ((inner.maximum(), -120), (inner.minimum(), 120)):
            middle = outer.maximum() // 2
            outer.setValue(middle)
            transcript._wheel_scroll.stop()
            inner.setValue(boundary)
            accepted_by = _dispatch_wheel_tree(box.viewport(), box.viewport().rect().center(), angle_y=angle_y)
            QTest.qWait(40)
            assert accepted_by in (box, box.viewport())
            assert outer.value() == middle

    # 2. Horizontal-only FileReadPreview lets vertical wheel scroll transcript, while containing horizontal wheel.
    assert wide_read.code.verticalScrollBar().maximum() == 0
    assert wide_read.code.horizontalScrollBar().maximum() > 0
    middle = outer.maximum() // 2
    outer.setValue(middle)
    accepted_by = _dispatch_wheel_tree(wide_read.code.viewport(), wide_read.code.viewport().rect().center(), angle_y=-120)
    QTest.qWait(180)
    assert accepted_by in (transcript, transcript.viewport())
    assert outer.value() > middle

    wide_read.code.horizontalScrollBar().setValue(wide_read.code.horizontalScrollBar().maximum())
    accepted_h = _dispatch_wheel_tree(wide_read.code.viewport(), wide_read.code.viewport().rect().center(), angle_x=-120, angle_y=0)
    assert accepted_h in (wide_read.code, wide_read.code.viewport())

    # 3. Non-scrollable ChatMessage.body passes vertical wheel to transcript.
    assert msg.body.verticalScrollBar().maximum() == 0
    outer.setValue(middle)
    accepted_msg = _dispatch_wheel_tree(msg.body.viewport(), msg.body.viewport().rect().center(), angle_y=-120)
    QTest.qWait(180)
    assert accepted_msg in (transcript, transcript.viewport())
    assert outer.value() > middle
