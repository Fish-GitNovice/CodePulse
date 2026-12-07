"""Waiting shimmer lifecycle, streamed output transitions and paint-only frames."""
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QFrame

from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.agent import Event, ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.desktop.desktop_events import Finished, ModelEvent
from codepulse.desktop.chat.desktop_thinking import ThinkingLabel
from codepulse.preferences import Preferences
from codepulse.tool import Result


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def transcript(qapp):
    view = ChatTranscript()
    view.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    view.resize(520, 420)
    view.start_message("assistant")
    view.start_activity(time.monotonic())
    view.show()
    qapp.processEvents()
    yield view
    view.close()
    view.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


@pytest.mark.parametrize("output", ["text", "reasoning"])
def test_first_output_shows_streaming_phase_without_delaying_content(transcript, qapp, output):
    activity = transcript.activity()
    label = activity.phase_label
    assert label.isVisible() and label._timer.isActive()
    assert label.text() == "正在连接模型…"
    if output == "text":
        transcript.append_text("第一段响应")
        assert transcript.current.body.toPlainText() == "第一段响应"
    else:
        transcript.reasoning("推理已到达")
        thought = next(iter(activity._thought_rows.values()))
        assert thought.text == "推理已到达"
        assert thought.browser is not None and thought.browser.toPlainText() == "推理已到达"
        assert thought.toggle.isChecked()
    assert label.phase == 'model_streaming' and label._fade_started is None
    transcript.append_text("第二段响应")
    activity.set_phase("正在回复")
    activity.tick()
    assert label.phase == 'model_streaming'
    QTest.qWait(240)
    activity.set_phase("正在回复")
    assert label.isHidden() and not label._timer.isActive()
    # 顶部总耗时在流式期间一直走（只此一份计时）。
    assert activity.elapsed_label.isVisible() and activity.elapsed_label.text().startswith('已处理')


def test_hidden_parent_pauses_and_resumes_only_live_waiting(transcript, qapp):
    label = transcript.activity().phase_label
    transcript.hide()
    qapp.processEvents()
    assert not label._timer.isActive()
    transcript.show()
    qapp.processEvents()
    assert label._timer.isActive()
    transcript.append_text("响应")
    transcript.hide()
    assert not label._timer.isActive()
    transcript.activity().finish()
    transcript.show()
    qapp.processEvents()
    assert not label._timer.isActive()
    transcript.activity()._toggle_history()
    assert not label._timer.isActive()


@pytest.mark.parametrize("ending", [{}, {"error": "offline"}, {"stopped": True}])
def test_finish_stops_waiting_and_history_never_animates(transcript, ending):
    activity = transcript.activity()
    activity.finish(**ending)
    assert not activity.phase_label._timer.isActive()
    activity._toggle_history()
    activity.set_phase("正在连接模型")
    assert not activity.phase_label._timer.isActive()
    assert activity.phase_label.text() == ("请求失败" if ending.get("error") else "已停止" if ending.get("stopped") else "")


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("width", [120, 320, 960])
def test_sweep_changes_pixels_without_changing_layout(qapp, chosen, width):
    original = theme.current()
    theme.set_theme(chosen)
    label = ThinkingLabel()
    label.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    label.setStyleSheet("font-size:14px;")
    label.resize(width, 28)
    label.start("思考中 · 正在等待模型响应…")
    try:
        qapp.processEvents()
        geometry, hint = label.geometry(), label.sizeHint()
        label._started = time.monotonic()
        first = label.grab().toImage()
        label._started = time.monotonic()-label.SWEEP_SECONDS*.5
        second = label.grab().toImage()
        assert first != second
        assert label.geometry() == geometry and label.sizeHint() == hint
        assert first.width() == round(width*label.devicePixelRatioF())
        assert label.text() == "思考中 · 正在等待模型响应…"
    finally:
        label.close()
        label.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        theme.set_theme(original)


def test_animation_frames_do_not_emit_layout_changes_or_edit_document(transcript):
    message = transcript.current
    activity = transcript.activity()
    changes = []
    activity.changed.connect(lambda: changes.append(True))
    revision = message.body.document().revision()
    geometry = message.column.geometry()
    QTest.qWait(90)
    assert changes == []
    assert message.body.document().revision() == revision
    assert message.column.geometry() == geometry


def test_response_hides_generation_spinner_and_keeps_elapsed_time_above_reply(transcript, qapp):
    message = transcript.current
    activity = transcript.activity()
    transcript.tool_event(ToolEvent('execute', 'read', {'path': 'a'}, ToolPhase.START))
    transcript.append_text('正文逐步显示。')
    qapp.processEvents()
    bar = activity.phase_label
    assert bar.parentWidget() is message.footer_slot
    assert bar.isHidden() and not bar._timer.isActive()
    assert activity.header.isVisible() and activity.elapsed_label.isVisible()
    assert activity.header.mapTo(message, QPoint()).y() < message.body.mapTo(message, QPoint()).y()
    assert bar.mapTo(message, QPoint()).y() >= message.body.mapTo(message, QPoint()).y()+message.body.height()
    revision = message.body.document().revision()
    geometry = bar.geometry()
    activity.tick()
    message._refresh_footer()
    assert bar.isHidden() and bar.geometry() == geometry
    assert message.body.document().revision() == revision
    activity.finish()
    assert not bar._timer.isActive() and bar.isHidden()


@pytest.mark.parametrize('ending', [{}, {'stopped': True}, {'error': 'offline'}])
def test_live_processing_time_survives_response_and_retry_then_freezes(transcript, qapp, monkeypatch, ending):
    from codepulse.desktop.chat import desktop_chat
    clock = [1000.0]
    monkeypatch.setattr(desktop_chat.time, 'monotonic', lambda: clock[0])
    message = transcript.current
    activity = transcript.activity()
    activity.started = clock[0]
    transcript.tool_event(ToolEvent('execute', 'read', {'path': 'a'}, ToolPhase.START))
    activity.tick()
    assert activity.elapsed_label.isVisible() and activity.elapsed_label.text() == '已处理 0s'
    assert activity.header.parentWidget() is message.column
    clock[0] += 65
    activity.tick()
    assert activity.elapsed_label.text() == '已处理 1m 5s'
    transcript.append_text('模型回复保持显示。')
    message.stream.flush()
    revision = message.body.document().revision()
    clock[0] += 12
    activity.tick()
    assert activity.elapsed_label.text() == '已处理 1m 17s'
    assert message.body.isVisible() and message.body.document().revision() == revision
    activity.begin_waiting(2)
    activity.tick()
    assert activity.elapsed_label.text() == '已处理 1m 17s'
    activity.set_show_elapsed(False)
    assert activity.elapsed_label.isHidden() and activity.header.isHidden()
    activity.set_show_elapsed(True)
    assert activity.elapsed_label.isVisible()
    activity.finish(**ending)
    assert activity.elapsed_label.isHidden() and activity.summary_toggle.isVisible()
    assert message.body.isVisible()
    frozen = activity.summary_toggle.text()
    clock[0] += 120
    activity.tick()
    assert activity.summary_toggle.text() == frozen


def test_actual_reasoning_stays_in_place_and_reopens_as_markdown(transcript, qapp):
    message = transcript.current
    activity = transcript.activity()
    transcript.reasoning('**检查目录**，再核对入口。')
    thought = next(iter(activity._thought_rows.values()))
    # Live reasoning is visible; answer arrival closes only that finished block.
    assert thought.browser is not None and thought.browser.isVisible()
    assert activity.phase_label.text() == '思考中…'
    transcript.append_text('### 结果\n\n正文保持可见。')
    qapp.processEvents()
    assert thought.completed and not thought.toggle.isChecked()
    assert thought.browser.isHidden()
    assert activity.phase_label.text() == '' and activity.phase_label.isHidden()
    activity.finish()
    answer = message.body.toPlainText()
    activity.summary_toggle.click()
    activity.activities_toggle.click()
    assert thought.browser.isHidden()
    thought.toggle.click()
    assert thought.isVisible() and thought.browser.isVisible()
    assert '**' not in thought.browser.toPlainText()
    assert message.body.isVisible() and message.body.toPlainText() == answer
    cursor = QTextCursor(thought.browser.document())
    cursor.movePosition(QTextCursor.MoveOperation.NextCharacter)
    assert cursor.charFormat().fontWeight() == 400


def test_status_notices_do_not_count_as_model_output(transcript):
    label = transcript.activity().phase_label
    transcript.append_text("正在重试连接", "meta")
    assert label._shimmer and label._fade_started is None
    assert label._timer.isActive()


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
def test_streaming_process_has_no_full_width_horizontal_rule(transcript, qapp, chosen):
    original = theme.current()
    try:
        theme.set_theme(chosen)
        transcript.apply_appearance(Preferences(theme=chosen))
        transcript.set_busy(True)
        activity = transcript.activity()
        for part in ("第一段回复。\n\n", "第二段仍在逐段显示。"):
            transcript.append_text(part)
            deadline = time.monotonic()+2
            while (transcript.current.stream.pending() or transcript.current.stream.timer.isActive()) and time.monotonic() < deadline:
                QTest.qWait(5)
            qapp.processEvents()
            # A full-width 1px frame below the answer looked like a white
            # repaint artifact against the desktop's image background.
            assert not [frame for frame in activity.findChildren(QFrame)
                        if frame.isVisible() and frame.height() == 1
                        and frame.width() > transcript.width() // 2]
        assert "第一段回复。" in transcript.current.body.toPlainText()
        assert "第二段仍在逐段显示。" in transcript.current.body.toPlainText()
        activity.finish()
        QTest.qWait(300)
        assert "第二段仍在逐段显示。" in transcript.current.body.toPlainText()
    finally:
        theme.set_theme(original)


def test_top_timer_counts_the_whole_turn(transcript, monkeypatch):
    """计时只剩顶部一份：整轮总耗时，中途换段不归零。"""
    from codepulse.desktop.chat import desktop_chat
    clock = [1000.0]
    monkeypatch.setattr(desktop_chat.time, 'monotonic', lambda: clock[0])
    activity = transcript.activity()
    activity.started = clock[0]
    clock[0] += 60
    activity.tick()
    assert activity.elapsed_label.text() == '已处理 1m 0s'
    activity.begin_waiting(2)
    clock[0] += 7
    activity.tick()
    assert activity.elapsed_label.text() == '已处理 1m 7s'


def test_waiting_for_the_model_reads_as_thinking(transcript, monkeypatch):
    """「等待模型响应」是内部阶段，不该每请求一次模型就翻一次牌念给用户。"""
    from codepulse.desktop.chat import desktop_chat
    clock = [1000.0]
    monkeypatch.setattr(desktop_chat.time, 'monotonic', lambda: clock[0])
    activity = transcript.activity()
    activity.started = clock[0]
    activity.begin_waiting(1)
    assert activity.phase_label.text() == '思考中…'
    # 等首字和随后的推理是同一段：推理到了不重新计时。
    transcript.reasoning('先想一下。')
    clock[0] += 3
    activity.tick()
    assert activity.phase_label.text() == '思考中…'
    # 窗口每帧都会把内部阶段名推回来，别名不能把它翻回「等待模型响应」。
    activity.set_phase('等待模型响应')
    assert activity.phase_label.text() == '思考中…'


def test_thought_and_tool_rows_never_show_durations(transcript, qapp, monkeypatch):
    """计时只剩顶部一份：思考块和工具行不再各自挂秒数。"""
    from codepulse.desktop.chat import desktop_chat
    clock = [1000.0]
    monkeypatch.setattr(desktop_chat.time, 'monotonic', lambda: clock[0])
    activity = transcript.activity()
    activity.started = clock[0]
    transcript.reasoning('先看一眼目录。')
    qapp.processEvents()
    thought = next(iter(activity._thought_rows.values()))
    clock[0] += 4.5
    activity.tick()
    assert thought.toggle.text() == '思考过程', "耗时不拼进正文，读屏拿到的还是这句"
    assert thought.toggle.trailing == ''
    transcript.tool_event(ToolEvent('t1', 'run', {'command': 'dir'}, ToolPhase.START, None))
    transcript.tool_event(ToolEvent('t1', 'run', {'command': 'dir'}, ToolPhase.END, Result('ok', False)))
    qapp.processEvents()
    clock[0] += 30
    activity.tick()
    record = activity.records['t1']
    assert not hasattr(record, 'duration')
    assert not hasattr(thought, 'elapsed')
    activity.finish()
    assert all(row.toggle.trailing == '' for row in activity._thought_rows.values())


def test_restored_history_does_not_invent_durations(qapp):
    """会话里只存正文，没有逐块/逐次调用的时间戳，恢复后也不报秒数。"""
    from codepulse.desktop.chat import desktop_chat
    panel = desktop_chat.ActivityPanel()
    panel.add_reasoning('历史里的一段思考。')
    panel.tool_event(ToolEvent('h1', 'read', {'path': 'a'}, ToolPhase.END, Result('ok', False)))
    thought = next(iter(panel._thought_rows.values()))
    assert thought.toggle.trailing == ''
    assert not hasattr(panel.records['h1'], 'duration')
    panel.deleteLater()


@pytest.mark.parametrize('elapsed', [-1e12, 1e12])
def test_spinner_bounds_native_angles_even_when_the_clock_changes(qapp, monkeypatch, elapsed):
    from codepulse.desktop.chat import desktop_stream_widgets as stream_widgets
    from PySide6.QtGui import QPainter

    angles = []

    class RecordingPainter(QPainter):
        def rotate(self, angle):
            angles.append(angle)
            return super().rotate(angle % 360.0)

    monkeypatch.setattr(stream_widgets, 'QPainter', RecordingPainter)
    label = stream_widgets.PhaseBar()
    label.resize(300, 30)
    label.start('思考中…')
    label._started = time.monotonic() - elapsed
    try:
        label.show()
        label.grab()
        assert angles and all(0.0 <= angle <= 360.0 for angle in angles)
    finally:
        label.close()
        label.deleteLater()


def test_phase_bar_uses_conic_comet_spinner_matching_sidebar(qapp, monkeypatch):
    from PySide6.QtGui import QColor, QImage, QPainter
    from codepulse.desktop.chat import desktop_stream_widgets as stream_widgets

    monkeypatch.setattr(stream_widgets.time, "monotonic", lambda: 100.0)
    label = stream_widgets.PhaseBar()
    label.resize(120, 28)
    label.start("思考中…")
    try:
        image = QImage(label.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(0, 0, 0, 255))
        with QPainter(image) as p:
            label._paint_contents(p, muted=QColor(160, 160, 160), ink=QColor(255, 255, 255))
        # Center of the 14px spinner ring (x=1..15, y=7..21) must remain dark background (no static disk).
        cy = label.height() // 2
        assert image.pixelColor(8, cy).red() < 20
        # Top head at 12 o'clock (around x=8, y=cy-6..cy-5) and left tail are bright while clockwise 1-2 o'clock opening stays near 0.
        head_brightness = max(image.pixelColor(x, y).red() for x in (7, 8, 9) for y in (cy - 7, cy - 6, cy - 5))
        opening_brightness = max(image.pixelColor(x, cy - 4).red() for x in (13, 14))
        assert head_brightness > 150
        assert opening_brightness < 40
    finally:
        label.close()
        label.deleteLater()


def test_waiting_has_live_elapsed_without_branding_or_invented_reasoning(transcript):
    message = transcript.current
    activity = transcript.activity()
    assert message.heading.isHidden()
    assert activity.summary_toggle.isHidden()
    assert activity.phase_label.isVisible()
    assert activity._thought_rows == {}
    assert not activity.has_reasoning()
    activity.started = time.monotonic()-21
    changes = []
    activity.elapsedChanged.connect(changes.append)
    activity.tick()
    assert not activity.phase_label.show_elapsed
    assert activity.elapsed_label.text() == '已处理 21s'
    activity.tick()
    assert len(changes) == 1
    assert message.footer.isHidden()
    assert message.column_layout.itemAt(0).widget() is activity.header


@pytest.mark.parametrize('chosen', [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize('reasoning', [False, True])
@pytest.mark.parametrize('ending', [{}, {'stopped': True}, {'error': 'offline'}])
def test_chat_without_tools_keeps_the_top_timer_and_reports_total(transcript, qapp, chosen, reasoning, ending):
    """普通聊天也走顶部总耗时；过程区内部不出现任何秒数。"""
    original = theme.current()
    activity = transcript.activity()
    try:
        transcript.apply_appearance(Preferences(theme=chosen))
        activity.started = time.monotonic()-90
        activity.begin_waiting(1)
        if reasoning:
            transcript.reasoning('这是普通聊天中的思考。')
        activity.tick()
        assert activity.elapsed_label.isVisible() and not activity.header.isHidden()
        assert not activity.phase_label.show_elapsed
        assert activity.phase_label._shimmer  # 底部不数秒，等待动画仍继续。
        assert all(thought.toggle.trailing == '' for thought in activity._thought_rows.values())
        transcript.append_text('普通聊天的回答。')
        transcript.current.stream.flush()
        activity.begin_waiting(2)
        for enabled in (False, True):
            activity.set_show_elapsed(enabled)
            activity.tick()
            assert activity.elapsed_label.isVisible() == enabled
            assert not activity.phase_label.show_elapsed
        # 主题切换不会改变「显示耗时」开关下的可见性。
        transcript.apply_appearance(Preferences(theme=theme.DARK if chosen == theme.LIGHT else theme.LIGHT))
        assert activity.elapsed_label.isVisible() == activity.show_elapsed
        activity.finish(elapsed_seconds=90, **ending)
        qapp.processEvents()
        # 收尾行报整轮总耗时；摘要行 tooltip 只有一句活动摘要。
        assert '用时 1m 30s' in activity.summary_toggle.text()
        assert '用时' not in activity.activities_toggle.toolTip()
        assert '已处理' not in activity.toPlainText()
        assert all(thought.toggle.trailing == '' for thought in activity._thought_rows.values())
        assert transcript.current.body.toPlainText().startswith('普通聊天的回答。')
    finally:
        theme.set_theme(original)


def test_top_timer_runs_through_tool_rounds_and_followup_thinking(transcript, monkeypatch):
    from codepulse.desktop.chat import desktop_chat
    clock = [1000.0]
    monkeypatch.setattr(desktop_chat.time, 'monotonic', lambda: clock[0])
    activity = transcript.activity()
    activity.started = clock[0]
    transcript.tool_event(ToolEvent('execute', 'read', {'path': 'a'}, ToolPhase.REQUESTED))
    record = activity.records['execute']
    clock[0] += 30
    activity.tick()
    assert activity.elapsed_label.text() == '已处理 30s'
    assert not hasattr(record, 'duration')
    transcript.tool_event(ToolEvent('execute', 'read', {'path': 'a'}, ToolPhase.START))
    clock[0] += 2
    activity.tick()
    assert activity.elapsed_label.text() == '已处理 32s'
    transcript.tool_event(ToolEvent('execute', 'read', {'path': 'a'}, ToolPhase.END, Result('ok', False)))
    activity.begin_waiting(2)
    transcript.reasoning('根据读取结果整理答案。')
    activity.tick()
    assert activity.elapsed_label.isVisible()
    for enabled in (False, True):
        activity.set_show_elapsed(enabled)
        assert activity.elapsed_label.isVisible() == enabled
    activity.finish(elapsed_seconds=35)
    assert '用时 35s' in activity.summary_toggle.text()
    # 下一轮照常从零开始计时（新面板先收着，标签本身不再被显式隐藏）。
    transcript.start_message('assistant')
    transcript.start_activity(clock[0])
    assert not transcript.activity().elapsed_label.isHidden()


@pytest.mark.parametrize('with_tool', [False, True])
def test_lazy_history_reports_total_elapsed_for_every_turn(transcript, with_tool):
    """历史恢复：整轮总耗时每轮都报，逐条调用时长依旧不编数字。"""
    message = transcript.start_message('assistant')
    stream = message.stream
    stream.begin_history()
    stream.thinking('已存储的思考记录。')
    if with_tool:
        stream.tool(ToolEvent('history', 'read', {'path': 'a'}, ToolPhase.END, Result('ok', False)))
    stream.text('历史回答。')
    stream.replaying_history = False
    stream.flush()
    activity = message.activity
    activity.finish(elapsed_seconds=60)
    assert activity._deferred_stream is stream and not activity._records
    assert '用时 1m' in activity.summary_toggle.text()
    activity.ensure_history_details()
    assert '用时 1m' in activity.summary_toggle.text()
    assert all(thought.toggle.trailing == '' for thought in activity._thought_rows.values())
    assert all(not hasattr(record, 'duration') for record in activity._records.values())


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
def test_reasoning_uses_scrollable_upright_text_and_preserves_reading_position(transcript, qapp, chosen):
    original = theme.current()
    try:
        theme.set_theme(chosen)
        transcript.apply_appearance(Preferences(theme=chosen, chat_font_size=14))
        activity = transcript.activity()
        text = "用于检查思考区域的行距、边界和滚动行为。\n" * 40
        transcript.reasoning(text)
        for _ in range(5):
            qapp.processEvents()
        thought = next(iter(activity._thought_rows.values()))
        browser = thought.browser
        assert activity.process_content.isVisible()
        for _ in range(5):
            qapp.processEvents()
        assert thought.toggle.text() == '思考过程'
        assert not thought.toggle.toolTip()
        assert str(len(text)) in thought.toggle.accessibleDescription()
        assert browser.toPlainText() == text
        # 流式期间单块限高滚动：长思考不把过程区顶成一整屏。
        assert browser.height() <= thought.LIVE_HEIGHT and browser.verticalScrollBar().maximum() > 0
        # 思考区是"左侧竖线 + 内缩"的引用条样式，与正文拉开层级。
        assert "border-left:3px solid" in browser.styleSheet()
        cursor = QTextCursor(browser.document())
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        assert not cursor.charFormat().fontItalic()
        assert browser.font().pixelSize() == 14
        browser.verticalScrollBar().setValue(0)
        transcript.reasoning("新增的思考内容。")
        for _ in range(5):
            qapp.processEvents()
        assert browser.verticalScrollBar().value() == 0
        assert browser.toPlainText() == text+"新增的思考内容。"
        activity.set_show_elapsed(False)
        assert not activity.phase_label.show_elapsed
        assert activity.summary_toggle.isHidden()  # Live process already visible.
        activity.finish()
        # Completed reasoning remains inside the same scrollable viewport.
        assert browser.height() <= thought.LIVE_HEIGHT
        thought.toggle.click()
        for _ in range(5):
            qapp.processEvents()
        assert browser.verticalScrollBar().maximum() > 0
        browser.verticalScrollBar().setValue(browser.verticalScrollBar().maximum())
        assert browser.verticalScrollBar().value() > 0
        assert browser.toPlainText() == text + '新增的思考内容。'
        assert activity.summary_toggle.isVisible()
        activity.summary_toggle.click()
        assert activity.activities_toggle.isVisible() and activity.activities_toggle.text() == '进行了思考'
    finally:
        theme.set_theme(original)


def test_completed_reasoning_opens_at_start_and_scrolls_without_expanding(qapp):
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QWheelEvent
    from codepulse.desktop.chat.desktop_chat import ActivityThought

    thought = ActivityThought()
    thought.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    text = '\n\n'.join(f'第 {i} 段：检查文件内容，保留完整的思考记录。' for i in range(100))
    thought.append(text)
    thought.set_completed()
    thought.resize(720, 1)
    thought.show()
    thought.toggle.click()
    for _ in range(5):
        qapp.processEvents()
    browser = thought.browser
    bar = browser.verticalScrollBar()
    try:
        assert browser.height() <= thought.LIVE_HEIGHT
        assert bar.maximum() > 0 and bar.value() == 0
        assert thought.text == text
        assert browser.toPlainText().splitlines() == text.split('\n\n')
        bar.setValue(bar.maximum() // 2)
        before = bar.value()
        event = QWheelEvent(QPointF(30, 30), QPointF(30, 30), QPoint(), QPoint(0, 120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(browser.viewport(), event)
        assert bar.value() < before
        position = bar.value()
        thought.toggle.click()
        thought.toggle.click()
        assert bar.value() == position
        bar.setValue(bar.maximum())
        assert '第 99 段' in browser.toPlainText()
        assert browser.height() <= thought.LIVE_HEIGHT
        assert thought.toggle.property('persistentDisclosure')
    finally:
        thought.close()
        thought.deleteLater()


def test_busy_state_hides_new_reply_without_hiding_completed_history(transcript, qapp):
    transcript.activity().finish()
    history = transcript.start_message("assistant", "已经完成的历史回复", historical=True)
    transcript.set_busy(True)
    assert not history.footer.isHidden()
    reply = transcript.start_message("assistant")
    assert reply.footer.isHidden() and not reply.copy_button.isEnabled()
    transcript.append_text("新的流式回复")
    qapp.processEvents()
    assert reply.footer.isHidden() and history.footer.isVisible()
    transcript.set_busy(False)
    deadline = time.monotonic()+2
    while reply.stream.pending() and time.monotonic() < deadline:
        QTest.qWait(5)
    qapp.processEvents()
    assert reply.footer.isVisible() and reply.copy_button.isEnabled()


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("reasoning_first", [False, True])
def test_thinking_sits_where_it_happened_and_footer_follows_answer(transcript, qapp, chosen, reasoning_first):
    original = theme.current()
    try:
        theme.set_theme(chosen)
        transcript.apply_appearance(Preferences(theme=chosen, chat_font_size=14))
        activity = transcript.activity()
        if reasoning_first:
            transcript.reasoning("先到达的思考。")
        for index in (1, 2):
            transcript.append_text(f"第 {index} 步说明。")
            tool_id = f"read-{index}"
            transcript.tool_event(ToolEvent(tool_id, "read", {"path": "a"}, ToolPhase.START))
            transcript.tool_event(ToolEvent(tool_id, "read", {"path": "a"}, ToolPhase.END, Result("ok", False)))
            if not reasoning_first:
                transcript.reasoning("工具之后收到的思考。")
            activity.begin_waiting(index)
            if activity.process_content.isHidden():
                activity.summary_toggle.click()
            for _ in range(5):
                qapp.processEvents()
            assert activity.phase_label.isVisible()
            message = transcript.current
            if message.body.isVisible():
                assert (activity.mapTo(message, QPoint()).y()+activity.height()
                        <= message.body.mapTo(message, QPoint()).y())
        # 每段思考落在它发生的位置上，而不是全部堆到过程区顶部。
        thoughts = list(activity._thought_rows.values())
        first_tool = activity.tools.indexOf(activity.records["read-1"])
        if reasoning_first:
            assert len(thoughts) == 1
            assert activity.tools.indexOf(thoughts[0]) < first_tool
        else:
            assert len(thoughts) == 2
            second_tool = activity.tools.indexOf(activity.records["read-2"])
            assert first_tool < activity.tools.indexOf(thoughts[0]) < second_tool
            assert activity.tools.indexOf(thoughts[1]) > second_tool
        transcript.append_text("工具完成后的最终回答。")
        transcript.current.stream.flush()
        for _ in range(5):
            qapp.processEvents()
        message = transcript.current
        assert activity.mapTo(message, QPoint()).y() + activity.height() <= message.body.mapTo(message, QPoint()).y()
        assert activity.phase_label.parentWidget() is message.footer_slot
    finally:
        theme.set_theme(original)


def test_event_queue_retries_and_tool_rounds(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="offline")]
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(providers=providers))
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    window.transcript.start_message("assistant")
    window.transcript.start_activity(time.monotonic())
    window._set_chat_mode(True)
    window.busy = True
    window.transcript.set_busy(True)
    message = window.transcript.current
    activity = window.transcript.activity()
    label = activity.phase_label

    def feed(event):
        window.messages.put(ModelEvent(event))
        window._drain()
        # Production drain now schedules a 10 ms window + frame callback;
        # geometry assertions run after the catch-up presentation has drained.
        deadline = time.monotonic()+2
        while (message.stream.pending() or message.stream.timer.isActive()) and time.monotonic() < deadline:
            QTest.qWait(5)
        qapp.processEvents()
        assert message.footer.isHidden()
        assert not message.time_label.isVisible() and not message.copy_button.isVisible()

    try:
        feed(Event(iteration=1))
        # 阶段提示由下一帧刷新，此刻可能仍显示准备状态；底部不数秒。
        assert not label.show_elapsed and activity.elapsed_label.isVisible()
        feed(Event(text="第一段"))
        assert label.phase == 'model_streaming'
        feed(Event(reset_text=True))
        assert label._shimmer and label._fade_started is None
        assert window.transcript.current.body.toPlainText() == ""
        feed(Event(text="重试后的内容"))
        # Starting a tool during the fade must cancel the old fade callback.
        feed(Event(tool=ToolEvent("read-1", "read", {"path": "a"}, ToolPhase.START), iteration=1))
        assert label._timer.isActive() and "执行工具" in label.text()
        assert "思考" not in label.text()
        feed(Event(tool=ToolEvent("read-1", "read", {"path": "a"}, ToolPhase.END, Result("ok", False)), iteration=1))
        feed(Event(iteration=2))
        assert label._shimmer and label._timer.isActive()
        # Repeated usage/iteration metadata cannot restart a streaming label.
        feed(Event(text="最终回复"))
        assert activity.mapTo(message, QPoint()).y() + activity.height() <= message.body.mapTo(message, QPoint()).y()
        fade_started = label._fade_started
        feed(Event(iteration=2, output_tokens=1))
        assert label._fade_started == fade_started
        QTest.qWait(240)
        window._drain()
        assert label.isHidden() and not label._timer.isActive()
        window.messages.put(Finished())
        window._drain()
        assert not window.busy and not label._timer.isActive()
        qapp.processEvents()
        assert message.footer_slot.isVisible()
        activity.summary_toggle.click()
        assert message.footer.isVisible() and message.copy_button.isEnabled()
    finally:
        window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_long_historical_reasoning_renders_in_scrollbox_without_expand_button(qapp, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QPushButton
    from codepulse.desktop import desktop_glass
    from codepulse.history_window import ASSISTANT_PREVIEW_CHARS
    from codepulse.llm import ThinkingBlock

    providers = [SimpleNamespace(name='local', model='test-model')]
    monkeypatch.setattr(desktop_glass, 'load', lambda _path: SimpleNamespace(providers=providers))
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.user_config_path = tmp_path / 'user-config.yaml'
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        window.show_thinking = True
        window.resize(960, 720)
        window.show()
        long_thinking = ('思考步骤。\n\n' * (ASSISTANT_PREVIEW_CHARS // 6 + 100)) + '思考结尾标记。'
        assert len(long_thinking) > ASSISTANT_PREVIEW_CHARS
        window.conversation.add_user('请分析这个问题。')
        window.conversation.add_assistant('这是最终回复。', thinking_blocks=[ThinkingBlock(long_thinking)])
        window._render_conversation()
        window._set_chat_mode(True)
        window._layout_stage()
        QTest.qWait(40)

        row = window.transcript.current
        row.activity.summary_toggle.click()
        qapp.processEvents()
        row.activity.activities_toggle.click()
        qapp.processEvents()
        thought = next(iter(row.activity._thought_rows.values()))
        assert thought.findChild(QPushButton, 'expandHistoricalReasoning') is None
        thought.toggle.click()
        for _ in range(5):
            qapp.processEvents()
        QTest.qWait(30)
        qapp.processEvents()
        assert thought.findChild(QPushButton, 'expandHistoricalReasoning') is None
        assert thought.browser is not None
        assert thought.browser.height() == thought.LIVE_HEIGHT
        assert thought.browser.verticalScrollBar().maximum() > 0
        assert '思考结尾标记。' in thought.browser.toPlainText()
    finally:
        window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
