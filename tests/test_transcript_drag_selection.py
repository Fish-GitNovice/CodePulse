"""对话区左键拖选越过视口上下缘时，外层 ChatTranscript 自动跟随滚动。

消息正文（ChatTextBrowser）在 ChatTranscript 里关闭自身滚动条并按全文撑高，
Qt 自带的 QTextEdit 自动滚动只作用于内层零范围滚动条，不会驱动外层对话区。
本组用例覆盖：向下拖过输入框区域、向上拖过顶缘、拖回视口内精准停步、多消息
防滚飞、真实主窗拖进输入卡与双击拖选/内嵌可滚动思考区兼容性。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QCursor, QMouseEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import ChatTranscript
from test_desktop_glass import wait_until


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


def _settle(ms: int = 30) -> None:
    QTest.qWait(ms)
    QApplication.processEvents()


def _point_at(browser, position: int) -> QPoint:
    cursor = QTextCursor(browser.document())
    cursor.setPosition(position)
    return browser.cursorRect(cursor).center()


def _long_markdown_reply(paragraphs: int = 45) -> str:
    lines = ["真正做得好的地方", ""]
    for index in range(paragraphs):
        lines.append(
            f"{index + 1}. 第 {index + 1} 条评估明细：这是足够长的一段分析说明，"
            f"包含行内代码 `service_{index}` 与完整边界校验，确保消息高度远超单屏视口。"
        )
    lines.append("")
    lines.append("最后一行收尾结论 END_MARKER")
    return "\n".join(lines)


def _make_transcript(qapp, height: int = 420) -> ChatTranscript:
    view = ChatTranscript()
    view.resize(780, height)
    view.set_reading_inset(40, 40)
    view.show()
    _settle()
    return view


def test_drag_below_viewport_autoscrolls_long_assistant_reply_and_copies(qapp):
    view = _make_transcript(qapp)
    try:
        view.start_message("user", "给我评估一下这个项目，实话实说不要吹我")
        reply = view.start_message("assistant", _long_markdown_reply(50))
        reply.stream.finish()
        _settle(40)
        view._scroll_timer.stop()
        bar = view.verticalScrollBar()
        assert bar.maximum() > 800
        bar.setValue(0)
        _settle(20)

        body = reply.body
        body_vp = body.viewport()
        doc_text = body.document().toPlainText()
        start_pos = doc_text.index("真正做得好的地方")
        start_pt = _point_at(body, start_pos)
        below_vp = QPoint(view.viewport().width() // 2, view.viewport().height() + 70)
        below_local = body_vp.mapFrom(view.viewport(), below_vp)

        prev_cursor = QCursor.pos()
        QTest.mousePress(body_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start_pt)
        try:
            QCursor.setPos(body_vp.mapToGlobal(below_local))
            QTest.mouseMove(body_vp, below_local)
            QApplication.processEvents()

            assert wait_until(lambda: bar.value() > 0, timeout=1.5)
            assert wait_until(lambda: bar.value() == bar.maximum(), timeout=5.0)
            max_pos = body.document().characterCount() - 1
            assert wait_until(lambda: body.textCursor().selectionEnd() == max_pos, timeout=1.5)
        finally:
            release_local = body_vp.mapFrom(view.viewport(), below_vp)
            QTest.mouseRelease(body_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, release_local)
            QCursor.setPos(prev_cursor)
        _settle()

        assert not body._drag_timer.isActive()
        assert not view._drag_scrolling
        cursor = body.textCursor()
        assert cursor.hasSelection()
        assert cursor.selectionStart() <= start_pos + 1
        assert cursor.selectionEnd() == body.document().characterCount() - 1
        selected = cursor.selectedText().replace("\u2029", "\n")
        assert "真正做得好的地方" in selected
        assert "END_MARKER" in selected

        QApplication.clipboard().clear()
        QTest.keyClick(body, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        QApplication.processEvents()
        copied = QApplication.clipboard().text()
        assert "真正做得好的地方" in copied
        assert "END_MARKER" in copied
    finally:
        QApplication.clipboard().clear()
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_drag_above_viewport_autoscrolls_upward_and_leaves_follow_bottom(qapp):
    view = _make_transcript(qapp)
    try:
        reply = view.start_message("assistant", _long_markdown_reply(50))
        reply.stream.finish()
        _settle(40)
        view._scroll_timer.stop()
        bar = view.verticalScrollBar()
        assert bar.maximum() > 800
        bar.setValue(bar.maximum())
        _settle(20)
        assert view.follow_bottom

        body = reply.body
        body_vp = body.viewport()
        end_pos = body.document().toPlainText().index("END_MARKER")
        start_pt = _point_at(body, end_pos)
        above_vp = QPoint(view.viewport().width() // 2, -65)
        above_local = body_vp.mapFrom(view.viewport(), above_vp)

        prev_cursor = QCursor.pos()
        QTest.mousePress(body_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start_pt)
        try:
            QCursor.setPos(body_vp.mapToGlobal(above_local))
            QTest.mouseMove(body_vp, above_local)
            QApplication.processEvents()

            assert wait_until(lambda: bar.value() < bar.maximum(), timeout=1.5)
            assert not view.follow_bottom
            assert wait_until(lambda: bar.value() == bar.minimum(), timeout=5.0)
            assert wait_until(lambda: body.textCursor().selectionStart() == 0, timeout=1.5)
        finally:
            release_local = body_vp.mapFrom(view.viewport(), above_vp)
            QTest.mouseRelease(body_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, release_local)
            QCursor.setPos(prev_cursor)
        _settle()

        assert not body._drag_timer.isActive()
        assert not view._drag_scrolling
        assert not view.follow_bottom
        assert body.textCursor().selectionStart() == 0
        assert "真正做得好的地方" in body.textCursor().selectedText()
    finally:
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_drag_back_inside_viewport_stops_autoscroll_and_preserves_anchor(qapp):
    view = _make_transcript(qapp)
    try:
        reply = view.start_message("assistant", _long_markdown_reply(60))
        reply.stream.finish()
        _settle(40)
        view._scroll_timer.stop()
        bar = view.verticalScrollBar()
        assert bar.maximum() > 1200
        bar.setValue(0)
        _settle(20)

        body = reply.body
        body_vp = body.viewport()
        start_pos = body.document().toPlainText().index("真正做得好的地方")
        start_pt = _point_at(body, start_pos)
        below_vp = QPoint(view.viewport().width() // 2, view.viewport().height() + 45)
        below_local = body_vp.mapFrom(view.viewport(), below_vp)

        prev_cursor = QCursor.pos()
        QTest.mousePress(body_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start_pt)
        try:
            QCursor.setPos(body_vp.mapToGlobal(below_local))
            QTest.mouseMove(body_vp, below_local)
            QApplication.processEvents()
            assert wait_until(lambda: bar.value() >= 120, timeout=2.0)
            assert bar.value() < bar.maximum()

            inside_vp = QPoint(view.viewport().width() // 2, view.viewport().height() // 2)
            inside_local = body_vp.mapFrom(view.viewport(), inside_vp)
            QCursor.setPos(body_vp.mapToGlobal(inside_local))
            QTest.mouseMove(body_vp, inside_local)
            QApplication.processEvents()

            stopped_at = bar.value()
            assert not body._drag_timer.isActive()
            assert not view._drag_scrolling
            QTest.qWait(90)
            assert bar.value() == stopped_at
        finally:
            end_local = body_vp.mapFrom(
                view.viewport(),
                QPoint(view.viewport().width() // 2, view.viewport().height() // 2),
            )
            QTest.mouseRelease(body_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end_local)
            QCursor.setPos(prev_cursor)
        _settle()

        cursor = body.textCursor()
        assert cursor.hasSelection()
        assert cursor.selectionStart() <= start_pos + 1
        assert cursor.selectionEnd() < body.document().characterCount() - 1
    finally:
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_middle_message_autoscroll_stops_at_own_bounds_without_scrolling_offscreen(qapp):
    view = _make_transcript(qapp, height=400)
    try:
        short_msg = view.start_message("assistant", "短消息第一行\n短消息第二行")
        short_msg.stream.finish()
        long_mid = view.start_message("assistant", _long_markdown_reply(30))
        long_mid.stream.finish()
        tail_msg = view.start_message("assistant", _long_markdown_reply(40))
        tail_msg.stream.finish()
        _settle(40)
        view._scroll_timer.stop()
        bar = view.verticalScrollBar()
        assert bar.maximum() > 1500
        bar.setValue(0)
        _settle(20)

        # 1. 完全可见的短消息：拖到视口下方不应把对话区滚走，但选区要到本消息末尾。
        short_body = short_msg.body
        short_vp = short_body.viewport()
        start_pt = _point_at(short_body, 0)
        below_vp = QPoint(view.viewport().width() // 2, view.viewport().height() + 50)
        below_local = short_vp.mapFrom(view.viewport(), below_vp)
        prev_cursor = QCursor.pos()
        QTest.mousePress(short_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start_pt)
        try:
            QCursor.setPos(short_vp.mapToGlobal(below_local))
            QTest.mouseMove(short_vp, below_local)
            _settle(80)
            assert bar.value() == 0
            assert short_body.textCursor().selectionEnd() == short_body.document().characterCount() - 1
            assert not short_body._drag_timer.isActive()
        finally:
            QTest.mouseRelease(short_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, below_local)
            QCursor.setPos(prev_cursor)
        _settle()

        # 2. 跨屏的中间消息：拖到视口下方应滚到该消息底端完整可见即停，不能一路滚进下一条消息。
        mid_body = long_mid.body
        mid_vp = mid_body.viewport()
        mid_start = _point_at(mid_body, 0)
        mid_below = mid_vp.mapFrom(view.viewport(), below_vp)
        prev_cursor = QCursor.pos()
        QTest.mousePress(mid_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, mid_start)
        try:
            QCursor.setPos(mid_vp.mapToGlobal(mid_below))
            QTest.mouseMove(mid_vp, mid_below)
            QApplication.processEvents()
            assert wait_until(lambda: bar.value() > 0, timeout=1.5)
            assert wait_until(lambda: not mid_body._drag_timer.isActive(), timeout=5.0)
            bottom_in_vp = mid_vp.mapTo(view.viewport(), QPoint(0, mid_vp.height())).y()
            assert bottom_in_vp <= view.viewport().height()
            assert bar.value() < bar.maximum() - 200
            assert mid_body.textCursor().selectionEnd() == mid_body.document().characterCount() - 1
        finally:
            release_local = mid_vp.mapFrom(view.viewport(), below_vp)
            QTest.mouseRelease(mid_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, release_local)
            QCursor.setPos(prev_cursor)
        _settle()
    finally:
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_double_click_drag_and_inner_scrollable_thought_remain_intact(qapp):
    from codepulse.desktop.chat.desktop_activity_records import ActivityThought

    view = _make_transcript(qapp)
    try:
        reply = view.start_message("assistant", "alpha beta gamma\n\n" + _long_markdown_reply(40))
        reply.stream.finish()
        thought = ActivityThought(view.content)
        thought.append("\n\n".join(f"第 {i} 段推理细节。" for i in range(60)))
        thought.set_completed()
        thought.show()
        thought.toggle.click()
        view.rows.insertWidget(0, thought)
        _settle(50)
        view._scroll_timer.stop()

        # 自带滚动条的思考区不能被外层接管。
        assert thought.browser is not None
        assert thought.browser.verticalScrollBar().maximum() > 0
        assert thought.browser._drag_scroll_area() is None

        # 双击选词后不松手拖到视口下沿：外层照常滚动，且初始词首保留在选区里。
        bar = view.verticalScrollBar()
        body = reply.body
        body_vp = body.viewport()
        bar.setValue(max(0, body.mapTo(view.content, QPoint(0, 0)).y() - 20))
        _settle(20)
        word_pos = body.document().toPlainText().index("beta")
        word_pt = _point_at(body, word_pos + 2)
        below_vp = QPoint(view.viewport().width() // 2, view.viewport().height() + 65)
        below_local = body_vp.mapFrom(view.viewport(), below_vp)
        prev_cursor = QCursor.pos()
        dbl = QMouseEvent(
            QEvent.Type.MouseButtonDblClick,
            QPointF(word_pt),
            QPointF(body_vp.mapToGlobal(word_pt)),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(body_vp, dbl)
        QApplication.processEvents()
        assert body.textCursor().selectedText() == "beta"
        assert body._drag_initial_span == (word_pos, word_pos + 4)
        try:
            QCursor.setPos(body_vp.mapToGlobal(below_local))
            move = QMouseEvent(
                QEvent.Type.MouseMove,
                QPointF(below_local),
                QPointF(body_vp.mapToGlobal(below_local)),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            QApplication.sendEvent(body_vp, move)
            QApplication.processEvents()
            assert wait_until(lambda: bar.value() == bar.maximum(), timeout=5.0)
            assert body.textCursor().selectionStart() == word_pos
            assert body.textCursor().selectionEnd() == body.document().characterCount() - 1
        finally:
            release_local = body_vp.mapFrom(view.viewport(), below_vp)
            rel = QMouseEvent(
                QEvent.Type.MouseButtonRelease,
                QPointF(release_local),
                QPointF(body_vp.mapToGlobal(release_local)),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            QApplication.sendEvent(body_vp, rel)
            QCursor.setPos(prev_cursor)
    finally:
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_real_window_drag_into_composer_autoscrolls_and_keeps_selection_for_copy(qapp, monkeypatch, tmp_path):
    from codepulse.desktop import desktop_glass

    providers = [SimpleNamespace(name="local", model="offline")]
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(providers=providers))
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.user_config_path = tmp_path / "user-config.yaml"
    try:
        win.resize(1100, 720)
        win.show()
        win._set_chat_mode(True)
        win._start_message("user", "给我评估一下这个项目")
        reply = win._start_message("assistant", _long_markdown_reply(50))
        reply.stream.finish()
        qapp.processEvents()
        win._layout_stage()
        _settle(50)

        view = win.transcript
        view._scroll_timer.stop()
        bar = view.verticalScrollBar()
        assert bar.maximum() > 600
        bar.setValue(0)
        _settle(20)

        body = reply.body
        body_vp = body.viewport()
        start_pos = body.document().toPlainText().index("真正做得好的地方")
        start_pt = _point_at(body, start_pos)
        composer_center_global = win.composer.mapToGlobal(win.composer.rect().center())
        composer_local = body_vp.mapFromGlobal(composer_center_global)
        assert view.viewport().mapFromGlobal(composer_center_global).y() >= view.viewport().height()

        prev_cursor = QCursor.pos()
        QTest.mousePress(body_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start_pt)
        try:
            QCursor.setPos(composer_center_global)
            QTest.mouseMove(body_vp, composer_local)
            QApplication.processEvents()
            assert wait_until(lambda: bar.value() > 0, timeout=1.5)
            assert wait_until(lambda: bar.value() == bar.maximum(), timeout=5.0)
            assert wait_until(
                lambda: body.textCursor().selectionEnd() == body.document().characterCount() - 1,
                timeout=1.5,
            )
        finally:
            release_local = body_vp.mapFromGlobal(composer_center_global)
            QTest.mouseRelease(body_vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, release_local)
            QCursor.setPos(prev_cursor)
        _settle()

        # 在输入卡上方松手后，选区不得被清掉，且 Ctrl+C 应完整复制。
        assert body.textCursor().hasSelection()
        assert "END_MARKER" in body.textCursor().selectedText()
        assert not win.input.hasFocus()
        QApplication.clipboard().clear()
        QTest.keyClick(body, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        QApplication.processEvents()
        assert "END_MARKER" in QApplication.clipboard().text()
    finally:
        QApplication.clipboard().clear()
        win.close()
        win.deleteLater()
        qapp.processEvents()
