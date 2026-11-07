"""Nested disclosures must publish final geometry and scroll in one frame."""
import time

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.preferences import Preferences


@pytest.fixture(scope="module")
def app():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    return app


@pytest.fixture(params=["light", "dark"])
def view(app, request):
    previous = theme.current()
    theme.set_theme(request.param)
    view = ChatTranscript()
    view.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    view.resize(760, 480)
    view.apply_appearance(Preferences(theme=request.param))
    view.show()
    with view.restore_batch():
        view.start_message("assistant", "Earlier answer.\n\n" * 45, historical=True)
        row = view.start_message("assistant")
        row.add_activity(time.monotonic())
        row.stream.thinking("Thinking before the image tool.\n\n" * 30)
        row.stream.flush()
        row.stream.text("I will generate a test image.")
        row.stream.tool(ToolEvent("image", "generate_image", {
            "prompt": "A simple test image with a long descriptive prompt. " * 16,
            "path": "test-image.png", "size": "512x512",
        }, ToolPhase.START), immediate=True)
    for _ in range(5):
        app.processEvents()
    yield view
    view.close()
    view.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    theme.set_theme(previous)


@pytest.mark.parametrize("kind", ["tool", "thought"])
@pytest.mark.parametrize("at_bottom", [False, True])
@pytest.mark.parametrize("activation", ["mouse", "keyboard"])
def test_collapse_commits_geometry_before_paint_without_later_scroll(view, app, kind, at_bottom, activation):
    activity = view.current.activity
    record = activity.records["image"]
    thought = next(iter(activity._thought_rows.values()))
    control = record.toggle if kind == "tool" else thought.toggle
    details = record.details if kind == "tool" else thought.browser
    if not control.isChecked():
        control.click()
    # Leave enough content below the thought to preserve its visible position.
    if kind == "thought" and not record.toggle.isChecked():
        record.toggle.click()
    if not at_bottom:
        with view.relayout_batch():
            view.start_message("assistant", "Later context.\n\n" * 25, historical=True)
    assert control.isVisible()
    for _ in range(5):
        app.processEvents()
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() if at_bottom else control.mapTo(view.content, QPoint()).y() - 100)
    view.follow_bottom = at_bottom
    old_y = control.mapTo(view.viewport(), QPoint()).y()

    def snapshot():
        return (view.content.height(), bar.maximum(), bar.value(),
                control.mapTo(view.viewport(), QPoint()).y(), details.isHidden())

    frames = []

    class Probe(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Paint and not control.isChecked():
                frames.append(snapshot())
            return False

    probe = Probe(view)
    control.installEventFilter(probe)
    if activation == "mouse":
        QTest.mouseClick(control, Qt.MouseButton.LeftButton,
                         pos=control.interactive_rect().center())
    else:
        QTest.keyClick(control, Qt.Key.Key_Space)
    immediate = snapshot()
    for _ in range(8):
        app.processEvents()
        control.repaint()
        QTest.qWait(5)
    settled = snapshot()
    assert immediate == settled, "collapse must settle before another event-loop/layout pass"
    assert frames and all(frame == settled for frame in frames), "no intermediate geometry may paint"
    assert details.isHidden()
    # The disclosure stays under the pointer, unless the smaller scroll range
    # cannot keep it there; then it moves once to the nearest possible position.
    expected = max(0, min(control.mapTo(view.content, QPoint()).y() - old_y, bar.maximum()))
    assert bar.value() == expected
    if not at_bottom:
        assert abs(control.mapTo(view.viewport(), QPoint()).y() - old_y) <= 1
    assert not view.follow_bottom and not view._scroll_timer.isActive()
    # A progress tick after a manual collapse must not pull the view down again.
    activity.tick()
    app.processEvents()
    assert snapshot() == settled


def test_automatic_thought_expansion_keeps_following_live_output(view, app):
    row = view.current
    view.follow_latest()
    app.processEvents()
    row.stream.feed([{
        "t": "thought.delta", "itemId": "later-thought", "text": "A later live thought. " * 60,
    }])
    row.stream.flush()
    for _ in range(5):
        app.processEvents()
    thought = next(reversed(row.activity._thought_rows.values()))
    assert thought.toggle.isChecked() and thought.browser.isVisible()
    assert view.follow_bottom
    assert view.verticalScrollBar().value() == view.verticalScrollBar().maximum()



def test_expand_commits_geometry_before_paint_without_later_scroll(view, app):
    """展开方向与收起同契约：一帧定稿，不画中间态。

    工具详情卡片是首次展开才构建的：新增子件 → 行高 → 滚动条范围要分几轮
    事件循环才稳。不进 relayout_batch 时，中间几帧会被画出来——用户看到的
    就是"对话闪一下"。用户此时通常正跟着底部直播（follow_bottom），展开
    还必须保持跟随，不能把视线钉死在旧行上。
    """
    record = view.current.activity.records["image"]
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum())
    view.follow_bottom = True

    def snapshot():
        return (view.content.height(), bar.maximum(), bar.value(),
                record.toggle.mapTo(view.viewport(), QPoint()).y(), record.details.isHidden())

    frames = []

    class Probe(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Paint and record.toggle.isChecked():
                frames.append(snapshot())
            return False

    probe = Probe(view)
    record.toggle.installEventFilter(probe)
    try:
        record.toggle.click()
        immediate = snapshot()
        for _ in range(8):
            app.processEvents()
            record.toggle.repaint()
            QTest.qWait(5)
        settled = snapshot()
        assert immediate == settled, "expand must settle before another event-loop/layout pass"
        assert frames and all(frame == settled for frame in frames), "no intermediate geometry may paint"
        assert not record.details.isHidden()
        assert view.follow_bottom, "在底部展开工具详情不得中断底部跟随"
        assert bar.value() == bar.maximum()
    finally:
        record.toggle.removeEventFilter(probe)
