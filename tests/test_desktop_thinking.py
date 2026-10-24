"""Waiting shimmer lifecycle, streamed output transitions and paint-only frames."""
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QFrame

from codepulse import desktop_glass, desktop_theme as theme
from codepulse.agent import Event, Phase, ToolEvent
from codepulse.desktop_chat import ChatTranscript
from codepulse.desktop_events import Finished, ModelEvent
from codepulse.desktop_thinking import ThinkingLabel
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
    assert label.phase == 'model_streaming' and label._fade_started is None
    transcript.append_text("第二段响应")
    activity.set_phase("正在回复")
    activity.tick()
    assert label.phase == 'model_streaming'
    QTest.qWait(240)
    activity.set_phase("正在回复")
    assert label.isHidden() and not label._timer.isActive()
    assert activity.elapsed_label.isVisible()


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
    from codepulse import desktop_chat
    clock = [1000.0]
    monkeypatch.setattr(desktop_chat.time, 'monotonic', lambda: clock[0])
    message = transcript.current
    activity = transcript.activity()
    activity.started = clock[0]
    activity.tick()
    assert activity.elapsed_label.isVisible() and activity.elapsed_label.text() == '已处理 0分0秒'
    assert activity.header.parentWidget() is message.column
    clock[0] += 65
    activity.tick()
    assert activity.elapsed_label.text() == '已处理 1分5秒'
    transcript.append_text('模型回复保持显示。')
    message.stream.flush()
    revision = message.body.document().revision()
    clock[0] += 12
    activity.tick()
    assert activity.elapsed_label.text() == '已处理 1分17秒'
    assert message.body.isVisible() and message.body.document().revision() == revision
    activity.begin_waiting(2)
    activity.tick()
    assert activity.elapsed_label.text() == '已处理 1分17秒'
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
    # 流式中的思考就地展开：内容长在它发生的位置，不再汇总到顶部一个总块。
    assert thought.browser is not None and thought.browser.isVisible()
    assert activity.phase_label.text() == '思考中'
    transcript.append_text('### 结果\n\n正文保持可见。')
    qapp.processEvents()
    # 正文到达不折叠思考块，读者仍然能在原位看到「想过什么」。
    assert thought.browser.isVisible()
    assert activity.phase_label.text() == '' and activity.phase_label.isHidden()
    activity.finish()
    answer = message.body.toPlainText()
    activity.summary_toggle.click()
    activity.activities_toggle.click()
    assert thought.isVisible() and thought.browser.isVisible()
    assert '**' not in thought.browser.toPlainText()
    assert message.body.isVisible() and message.body.toPlainText() == answer
    cursor = QTextCursor(thought.browser.document())
    cursor.movePosition(QTextCursor.MoveOperation.NextCharacter)
    assert cursor.charFormat().fontWeight() >= 600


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
    assert activity.phase_label.elapsed_text() == '21s'
    activity.tick()
    assert len(changes) == 1
    assert message.footer.isHidden()
    assert message.column_layout.itemAt(0).widget() is activity.header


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
        assert str(len(text)) in thought.toggle.toolTip()
        assert browser.toPlainText() == text
        # 流式期间单块限高滚动：长思考不把过程区顶成一整屏。
        assert browser.height() <= thought.LIVE_HEIGHT and browser.verticalScrollBar().maximum() > 0
        # 思考区是"左侧竖线 + 内缩"的引用条样式，与正文拉开层级。
        assert "border-left:1px solid" in browser.styleSheet()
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
        # 结束后放开块内高度上限：整段思考一次读完，不再内部滚动。
        assert browser.height() > thought.LIVE_HEIGHT or browser.verticalScrollBar().maximum() == 0
        assert activity.summary_toggle.isVisible()
        activity.summary_toggle.click()
        assert activity.activities_toggle.isVisible() and activity.activities_toggle.text() == '进行了思考'
    finally:
        theme.set_theme(original)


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
            transcript.tool_event(ToolEvent(tool_id, "read", {"path": "a"}, Phase.START))
            transcript.tool_event(ToolEvent(tool_id, "read", {"path": "a"}, Phase.END, Result("ok", False)))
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
        assert "思考" not in label.text()
        feed(Event(text="第一段"))
        assert label.phase == 'model_streaming'
        feed(Event(reset_text=True))
        assert label._shimmer and label._fade_started is None
        assert window.transcript.current.body.toPlainText() == ""
        feed(Event(text="重试后的内容"))
        # Starting a tool during the fade must cancel the old fade callback.
        feed(Event(tool=ToolEvent("read-1", "read", {"path": "a"}, Phase.START), iteration=1))
        assert label._timer.isActive() and "执行工具" in label.text()
        assert "思考" not in label.text()
        feed(Event(tool=ToolEvent("read-1", "read", {"path": "a"}, Phase.END, Result("ok", False)), iteration=1))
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
