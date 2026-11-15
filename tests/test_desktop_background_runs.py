"""Navigation must not cancel or redirect another session's running turn."""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.shell import desktop_loop
from codepulse.desktop import desktop_events as events
from codepulse.agent import Event
from codepulse.desktop.shell.desktop_navigation import RUNNING_ROLE
from codepulse.sessions import load_session, save_session
from codepulse.conversation import Conversation
from test_desktop_glass import qapp, window


def pump(window, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
        window._drain()
        if predicate():
            return
    assert predicate()


@pytest.fixture
def agents(monkeypatch):
    started, releases, cancelled = {}, {}, set()

    class ControlledAgent:
        def __init__(self, *args, **kwargs):
            self.cwd = kwargs["cwd"]

        async def run(self, conversation):
            prompt = conversation.history[-1].content
            release = releases.setdefault(prompt, threading.Event())
            started[prompt] = self.cwd
            try:
                yield Event(text=f"{prompt}开始")
                while not release.is_set():
                    await asyncio.sleep(.01)
                conversation.add_assistant(f"{prompt}完成")
                yield Event(text=f"{prompt}完成")
                yield Event(done=True)
            except asyncio.CancelledError:
                cancelled.add(prompt)
                raise

    monkeypatch.setattr(desktop_loop, "Agent", ControlledAgent)
    monkeypatch.setattr(desktop_loop, "new_provider", lambda cfg: object())
    return SimpleNamespace(started=started, releases=releases, cancelled=cancelled)


def begin(window, agents, prompt):
    window._begin_turn(prompt)
    pump(window, lambda: prompt in agents.started)
    return window.session_id, window.session_controller, window.transcript


def test_switch_and_finish_in_background_preserves_page_and_draft(window, agents):
    session_id, controller, page = begin(window, agents, "会话甲")
    window.input.setPlainText("甲的草稿")
    window.sidebar_navigation.new_chat()
    assert not window.busy
    assert window.session_controller is not controller
    window.input.setPlainText("新会话的草稿")
    agents.releases["会话甲"].set()
    pump(window, lambda: not window.session_runs.find(window.project, session_id).running)
    assert window.input.toPlainText() == "新会话的草稿"
    assert "会话甲完成" not in window.transcript.toPlainText()
    assert agents.cancelled == set()
    _, saved = load_session(str(window.project), session_id)
    assert saved.history[-1].content == "会话甲完成"

    window._open_session_by_id(session_id)
    assert window.session_controller is controller
    assert window.transcript is page
    assert "会话甲完成" in page.toPlainText()
    assert window.input.toPlainText() == "甲的草稿"
    assert not window.busy
    assert not page.activity().running


def test_two_turns_and_stop_are_independent(window, agents):
    first, first_controller, _ = begin(window, agents, "会话甲")
    window.sidebar_navigation.new_chat()
    second, second_controller, _ = begin(window, agents, "会话乙")
    window._open_session_by_id(first)
    assert window.session_controller is first_controller and window.busy
    window.stop()
    pump(window, lambda: not window.busy)
    assert agents.cancelled == {"会话甲"}
    assert window.session_runs.find(window.project, second).running
    agents.releases["会话乙"].set()
    pump(window, lambda: not window.session_runs.find(window.project, second).running)
    window._open_session_by_id(second)
    assert window.session_controller is second_controller
    assert not window.busy and not window._stopped
    assert "会话乙完成" in window.transcript.toPlainText()
    assert window.total_input_tokens == 0


def test_cross_project_navigation_keeps_original_execution(window, agents, tmp_path):
    project = window.project
    session_id, controller, page = begin(window, agents, "原项目")
    other = tmp_path / "other"
    other.mkdir()
    window._set_project(other, opened=True)
    assert window.project == other and not window.busy
    begin(window, agents, "新项目")
    assert agents.started["原项目"] == str(project)
    assert agents.started["新项目"] == str(other)
    agents.releases["原项目"].set()
    pump(window, lambda: not window.session_runs.find(project, session_id).running)
    assert window.busy and window.project == other
    window._set_project(project, opened=True)
    assert window.session_controller is controller
    assert window.transcript is page
    assert "原项目完成" in page.toPlainText()
    # `_drain()` 是按 8 ms 预算走的：缓冲事件多或机器慢时，`Finished` 可能要
    # 再过一轮才落地，所以这里等 "busy 归零"，而不是切回来就断言。
    pump(window, lambda: not window.busy)


def test_existing_history_can_open_during_stream(window, agents):
    old = Conversation()
    old.add_user("历史问题")
    old.add_assistant("历史答案")
    save_session(str(window.project), "older", old)
    session_id, controller, _ = begin(window, agents, "持续执行")
    window._open_session_by_id("older")
    assert window.session_id == "older" and not window.busy
    assert "历史答案" in window.transcript.toPlainText()
    assert controller.running
    window._open_session_by_id(session_id)
    assert window.session_controller is controller and window.busy
    pump(window, lambda: "持续执行开始" in window.transcript.toPlainText())


def test_closing_from_another_page_cancels_all_turns(window, agents):
    _, controller, _ = begin(window, agents, "关闭甲")
    window.sidebar_navigation.new_chat()
    _, second, _ = begin(window, agents, "关闭乙")
    window.sidebar_navigation.new_chat()
    window.close()
    assert agents.cancelled == {"关闭甲", "关闭乙"}
    assert not controller.running and not second.running
    assert not window.session_runs.runs


def find_row(window, session_id):
    for listing in window.sidebar_navigation.session_listings():
        if listing is None:
            continue
        for row in range(listing.count()):
            item = listing.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == session_id:
                return item
    return None


def test_sidebar_rows_mark_running_sessions(window, agents):
    """切走之后，后台仍在跑的会话行要亮「运行中」点；结束即熄灭。"""
    session_id, _, _ = begin(window, agents, "标点会话")
    window.sidebar_navigation.new_chat()
    row = find_row(window, session_id)
    assert row is not None and bool(row.data(RUNNING_ROLE))
    agents.releases["标点会话"].set()
    pump(window, lambda: not window.session_runs.find(window.project, session_id).running)
    assert not row.data(RUNNING_ROLE)
