"""Navigation must not cancel or redirect another session's running turn."""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.shell import desktop_loop
from codepulse.agent import Event
from codepulse.desktop.shell.desktop_navigation import RUNNING_ROLE
from codepulse.sessions import load_session, save_session
from codepulse.conversation import Conversation
from test_desktop_glass import qapp, window  # noqa: F401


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


@pytest.mark.parametrize("action", ["submit", "cancel", "switch"])
def test_contended_archive_keeps_gui_free_and_preserves_submission(window, agents, action):
    from codepulse.mutations import file_lock

    session_id, controller, _ = begin(window, agents, "first")
    agents.releases["first"].set()
    pump(window, lambda: not window.busy)
    held, unblock = threading.Event(), threading.Event()

    def hold():
        with file_lock(controller.writer.path):
            held.set()
            unblock.wait(5)

    worker = threading.Thread(target=hold)
    worker.start()
    assert held.wait(3)
    try:
        window._attached_files["note.txt"] = "kept"
        assert window._submit("second", "second")
        assert window.busy and window._pending_prompt is not None
        assert "second" not in agents.started
        assert not any(m.content == "second" for m in controller.conversation.history)
        if action == "cancel":
            window.stop()
        elif action == "switch":
            window.sidebar_navigation.new_chat()
            window.input.setPlainText("separate draft")
    finally:
        unblock.set()
        worker.join()
    if action == "cancel":
        pump(window, lambda: not window.busy)
        assert "second" not in agents.started
        assert not any(m.content == "second" for m in controller.conversation.history)
        assert window.input.toPlainText() == "second"
        assert window._attached_files["note.txt"] == "kept"
    else:
        pump(window, lambda: "second" in agents.started)
        agents.releases["second"].set()
        if action == "switch":
            pump(window, lambda: not window.session_runs.find(window.project, session_id).running)
            assert window.input.toPlainText() == "separate draft"
            assert not window.conversation.history
        else:
            pump(window, lambda: not window.busy)
        _, saved = load_session(str(window.project), session_id)
        messages = [m for m in saved.history if m.content == "second"]
        assert len(messages) == 1 and "note.txt" in messages[0].attachment_context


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


def test_compaction_and_steering_follow_detached_session(window, agents):
    first, _, _ = begin(window, agents, "压缩前")
    window._compacting = True
    window._steering_segments.add("first")
    window.sidebar_navigation.new_chat()
    assert not window._compacting
    assert window._steering_segments == set()
    window._steering_segments.add("second")
    window._open_session_by_id(first)
    assert window._compacting
    assert window._steering_segments == {"first"}
    window._compacting = False
    agents.releases["压缩前"].set()
    pump(window, lambda: not window.busy)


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


def test_running_session_without_saved_page_still_restores_live_without_finished_footer(window, agents):
    """A running turn whose cached page was dropped (e.g. after compaction/history replace)
    must still restore live streaming and never render a stale finished timestamp footer."""
    session_id, controller, _ = begin(window, agents, "不冻结运行态")
    # Simulate history replacement (like compaction) before switching away.
    controller.conversation.replace_messages(list(controller.conversation.history))
    window.sidebar_navigation.new_chat()
    run = window.session_runs.find(window.project, session_id)
    assert run is not None and run.running
    # Even if run.page were cleared (e.g. parked during gate), reopening must reattach live.
    run.page = None
    window._open_session_by_id(session_id)
    assert window.session_controller is controller
    assert window.busy is True
    assert window.send_controls.currentWidget() is window.stop_button
    tail = window.transcript.current
    assert tail is not None and tail.role == "assistant"
    assert tail._generating is True and tail.footer.isHidden()
    agents.releases["不冻结运行态"].set()
    pump(window, lambda: not window.busy)
    assert "不冻结运行态完成" in window.transcript.toPlainText()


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


def test_finished_background_runs_release_resources_beyond_the_retained_window(window, agents):
    """跑完的后台会话只给最近几份保留「原样秒开」的重资源，其余只留收件箱记录。

    页面、内存里的整段对话、待回放事件都按会话长度计，不设上限的话，一天里切来切去
    跑后台任务，它们就一直在内存里堆着。被回收的会话切回去照常从档案恢复，内容不丢。
    """
    from codepulse.desktop.shell.desktop_inbox import collect_inbox_items

    keep = window.session_runs.FINISHED_RETAINED
    sessions = []
    for index in range(keep + 3):
        if index:
            window.sidebar_navigation.new_chat()
        sessions.append(begin(window, agents, f"后台{index}")[0])
    # 最后一个留在前台，其余都已切走。按起跑顺序依次放行：最先跑完的两份最旧。
    for index, session_id in enumerate(sessions):
        agents.releases[f"后台{index}"].set()
        if index == len(sessions) - 1:
            pump(window, lambda: not window.busy)
        else:
            pump(window, lambda: not window.session_runs.find(window.project, session_id).running)
    parked = sessions[:-1]

    runs = window.session_runs
    assert [s for s in parked if runs.find(window.project, s) is None] == parked[:2]
    by_session = {run.controller.session_id: run for run in runs.runs.values()}
    for session_id in parked[:2]:
        run = by_session[session_id]
        assert run.released and run.page is None and not run.pending
        assert run.controller.writer is None and not run.controller.conversation.history
    for session_id in parked[2:]:
        run = by_session[session_id]
        assert not run.released and run.page is not None

    done = {item.session_id for item in collect_inbox_items(window) if item.kind == "done"}
    assert set(parked) <= done, "回收资源不该让「已完成」从收件箱里消失"

    window._open_session_by_id(sessions[0])
    pump(window, lambda: window.session_id == sessions[0] and not window.busy
         and "后台0完成" in window.transcript.toPlainText())
    assert "后台0完成" in window.transcript.toPlainText()
    assert window.session_runs.find(window.project, sessions[0]) is None


def recent_order(window):
    """「最近」列表自上而下的会话 id。"""
    return [window.recent_box.item(row).data(Qt.ItemDataRole.UserRole)
            for row in range(window.recent_box.count())]


def pump_turn_end(window, *leading):
    """等这一轮结束，且「最近」已按结束时刻重排（最前面依次是 ``leading``）。

    轮次结束后的侧栏刷新不再和回复收尾挤在同一帧：它等正文的逐字揭示走完再做，
    所以「谁先跑完谁置顶」要等那次刷新落下来才能断言。
    """
    pump(window, lambda: (not window.busy)
         and recent_order(window)[:len(leading)] == list(leading))


def test_background_turn_finishing_moves_its_row_to_the_top(window, agents):
    """谁先跑完谁置顶：「最近」按轮次结束时间排。

    会话甲先起跑但按住不放；会话乙后起跑却先跑完——甲虽先开始，也要停在乙的
    下面（开始不算活动）。等甲结束的那一刻，它才越过乙跳到最前。
    """
    jia, _, _ = begin(window, agents, "会话甲")
    window.sidebar_navigation.new_chat()
    second, _, _ = begin(window, agents, "会话乙")
    agents.releases["会话乙"].set()
    pump_turn_end(window, second)
    order = recent_order(window)
    assert order.index(second) < order.index(jia), order

    agents.releases["会话甲"].set()
    pump_turn_end(window, jia)
    order = recent_order(window)
    assert order[0] == jia, order
    assert order.index(jia) < order.index(second), order


def test_foreground_turn_finishing_moves_its_row_to_the_top(window, agents):
    """前台正在看的会话跑完也置顶：结束那一刻盖活动时间戳。

    会话丙跑完压住会话乙之后，点开乙不应改变顺序；乙里再跑完一轮，乙才到最前。
    """
    first, _, _ = begin(window, agents, "会话乙")
    agents.releases["会话乙"].set()
    pump_turn_end(window, first)
    window.sidebar_navigation.new_chat()
    second, _, _ = begin(window, agents, "会话丙")
    agents.releases["会话丙"].set()
    pump_turn_end(window, second)
    assert recent_order(window)[0] == second, recent_order(window)

    window._open_session_by_id(first)
    assert recent_order(window)[0] == second, recent_order(window)  # 点开乙：顺序不动

    begin(window, agents, "乙的第二轮")
    agents.releases["乙的第二轮"].set()
    pump_turn_end(window, first)
    assert recent_order(window)[0] == first, recent_order(window)
