"""The entire reading surface scrolls, including its centered side margins."""
import pytest
from types import SimpleNamespace
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit, QTextBrowser

from codepulse.desktop_chat import ChatTranscript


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
    from codepulse import desktop_glass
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
            assert bar.value() > before
            assert window.composer.geometry() == composer
            assert bar.mapTo(window, QPoint()) == scrollbar_position
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
