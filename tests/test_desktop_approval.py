"""Exercise the real composer anchor, animation clock and approval queue."""
import asyncio
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QAbstractAnimation, QEasingCurve, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_approval import REVEAL_MS
from test_desktop_glass import qapp, window  # noqa: F401


@pytest.fixture
def approval_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


def show(window, loop, text='修改 example.py'):
    window._set_chat_mode(True)
    window._layout_stage()
    future = loop.create_future()
    request = SimpleNamespace(tool_name='write', content=text,
                              arguments={'path': 'example.py'}, reason='此操作需要你的确认')
    window._show_permission(request, future, loop)
    return window._approvals.current, future


def tick(loop):
    QApplication.processEvents()
    loop.run_until_complete(asyncio.sleep(0))


@pytest.mark.parametrize('width', [940, 1450])
@pytest.mark.parametrize('palette', ['light', 'dark'])
def test_reveal_anchors_above_input_without_moving_it(window, approval_loop, width, palette):
    window.resize(width, 820)
    window.apply_theme(palette)
    card, future = show(window, approval_loop)
    composer = window.composer.mapTo(window.stage, QPoint(0, 0))
    input_rect = window.compose_group.geometry()
    card.animation.pause()
    assert card.animation.easingCurve().type() == QEasingCurve.Type.InOutCubic
    card.animation.setCurrentTime(REVEAL_MS // 2)
    middle = card.geometry()
    assert 0 < middle.height() < card.body.height()
    assert middle.bottom() < composer.y()
    assert middle.x() == composer.x() and middle.width() == window.composer.width()
    card.animation.setCurrentTime(REVEAL_MS)
    assert card.y() < middle.y()
    assert card.body.height() == card.height()
    assert input_rect == window.compose_group.geometry()
    card.animation.resume()
    card.answer('allow_once')
    assert not future.done()
    assert card.animation.direction() == QAbstractAnimation.Direction.Backward
    card.animation.setCurrentTime(REVEAL_MS // 2)
    assert card.geometry() == middle
    assert input_rect == window.compose_group.geometry()
    card.animation.setCurrentTime(0)
    tick(approval_loop)
    assert future.result() == 'allow_once'
    assert not window._permission_dialogs


@pytest.mark.parametrize('answer', ['allow_once', 'allow_session', 'deny'])
def test_click_choices_and_dropdown_return_actual_decision(window, approval_loop, answer):
    card, future = show(window, approval_loop)
    card.animation.setCurrentTime(REVEAL_MS)
    if answer == 'allow_session':
        QTest.mouseClick(card.scope_button, Qt.MouseButton.LeftButton)
        assert card.popup.isVisible()
        assert [row.text() for row in card.popup.rows] == ['允许本次', '允许本会话', '始终允许']
        QTest.mouseClick(card.popup.rows[1], Qt.MouseButton.LeftButton)
    else:
        QTest.mouseClick(card.allow_button if answer == 'allow_once' else card.deny_button,
                         Qt.MouseButton.LeftButton)
    assert not future.done()
    assert not card.allow_button.isEnabled()
    card.animation.setCurrentTime(0)
    tick(approval_loop)
    assert future.result() == answer


def test_early_choice_reverses_without_jump_and_waits_for_retraction(window, approval_loop):
    card, future = show(window, approval_loop)
    card.animation.setCurrentTime(REVEAL_MS // 3)
    before = card.geometry()
    card.accept()
    assert card.geometry() == before
    assert not future.done()
    card.reject()  # Double-clicks cannot replace the choice.
    QTest.qWait(REVEAL_MS + 60)
    tick(approval_loop)
    assert future.result() == 'allow_once'


def test_queue_shows_one_request_at_a_time_and_cancel_denies_pending(window, approval_loop):
    first, f1 = show(window, approval_loop, 'first')
    _, f2 = show(window, approval_loop, 'second')
    assert len(window._permission_dialogs) == 1
    first.animation.setCurrentTime(REVEAL_MS)
    first.reject()
    first.animation.setCurrentTime(0)
    tick(approval_loop)
    assert f1.result() == 'deny'
    second = window._approvals.current
    assert second is not None and second is not first
    _, f3 = show(window, approval_loop, 'third')
    window.stop()
    tick(approval_loop)
    assert f2.result() == f3.result() == 'deny'
    assert not window._permission_dialogs
    assert window._turn_stage == '正在停止'


@pytest.mark.parametrize('abandon', ['future_cancel', 'session_switch', 'window_close'])
def test_abandoned_approval_cannot_allow_work(window, approval_loop, abandon):
    card, future = show(window, approval_loop)
    card.animation.setCurrentTime(REVEAL_MS)
    card.accept()
    if abandon == 'future_cancel':
        future.cancel()
        window._approvals._check()
    elif abandon == 'session_switch':
        window.session_controller.bind(window.project)
        window._approvals._check()
    else:
        window.close()
    tick(approval_loop)
    assert not window._permission_dialogs
    assert future.cancelled() or future.result() == 'deny'


def test_short_request_fits_compactly_without_empty_slack(window, approval_loop):
    card, future = show(window, approval_loop, '写入 src/permission_gate.py （引入 Path.resolve() 防止路径穿越）')
    card.animation.setCurrentTime(REVEAL_MS)
    assert card.height() < 150
    assert card.details.verticalScrollBar().maximum() == 0
    card.reject()
    card.animation.setCurrentTime(0)
    tick(approval_loop)
    assert future.result() == 'deny'


def test_long_plain_request_scrolls_and_follows_resized_composer(window, approval_loop):
    card, future = show(window, approval_loop, '<b>literal command</b>\n' * 200)
    card.animation.setCurrentTime(REVEAL_MS)
    assert card.height() <= 280
    assert card.details.toPlainText().count('<b>literal command</b>') == 200
    assert card.details.verticalScrollBar().maximum() > 0
    window.resize(980, 700)
    window._layout_stage()
    anchor = window.composer.mapTo(window.stage, QPoint(0, 0))
    assert card.x() == anchor.x() and card.width() == window.composer.width()
    assert card.geometry().bottom() < anchor.y()
    card.reject()
    card.animation.setCurrentTime(0)
    tick(approval_loop)
    assert future.result() == 'deny'


def test_session_switch_just_before_animation_finishes_cannot_commit_allow(window, approval_loop):
    card, future = show(window, approval_loop)
    card.animation.setCurrentTime(REVEAL_MS)
    card.accept()
    window.session_controller.bind(window.project)
    # Finish before the 50ms watchdog can observe the switch.
    card.animation.setCurrentTime(0)
    tick(approval_loop)
    assert future.result() == 'deny'


def test_session_dropdown_authorizes_real_desktop_turns_only_in_current_chat(window, monkeypatch):
    import time
    from codepulse.desktop.shell import desktop_loop
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
    from codepulse.permission import PermissionEngine
    contents = iter(['first', 'second'])
    class Provider:
        name = model = 'offline'
        def __init__(self):
            self.round = 0
        async def stream(self, request):
            self.round += 1
            if self.round == 1:
                yield ToolCallComplete('write', 'write', {'path': 'session.txt', 'content': next(contents)})
                yield StreamEnd('tool_calls')
            else:
                yield TextDelta('done')
                yield StreamEnd()
    monkeypatch.setattr(desktop_loop, 'new_provider', lambda _: Provider())
    monkeypatch.setattr(desktop_loop, 'PermissionEngine', lambda cwd, **kwargs:
                        PermissionEngine(cwd, user_dir=window.project / 'test-user', **kwargs))
    def wait_for(predicate):
        deadline = time.monotonic() + 6
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.01)
            QApplication.processEvents()
        assert predicate(), (window.busy, getattr(window, '_last_error', ''), window.transcript.toPlainText())
    window.input.setPlainText('first turn')
    window.send()
    wait_for(lambda: bool(window._permission_dialogs))
    card = window._approvals.current
    card.animation.setCurrentTime(REVEAL_MS)
    card.toggle_scope()
    QTest.mouseClick(card.popup.rows[1], Qt.MouseButton.LeftButton)
    wait_for(lambda: not window.busy)
    assert (window.project / 'session.txt').read_text() == 'first'
    window.input.setPlainText('second turn')
    window.send()
    wait_for(lambda: not window.busy or bool(window._permission_dialogs))
    assert not window._permission_dialogs
    assert (window.project / 'session.txt').read_text() == 'second'
    assert window.session_controller.permission_grants
    window.new_chat()
    assert not window.session_controller.permission_grants
