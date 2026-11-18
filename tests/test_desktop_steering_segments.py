"""插话切段（steering）时，上一段的过程区必须当场收口。

回归的是 2026-11-18 用户截图里的现象：一轮回复被补充消息切成两段后，页面上同时
出现两条「正在执行工具…」，上面那条永远在转，而且那段回复的时间/复制入口再也不
出现。根因是切段只关了 `_generating`，过程区还留着 `running=True`。
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.agent import Event, ToolPhase, ToolEvent
from codepulse.desktop import desktop_glass
from codepulse.desktop.desktop_events import Finished, ModelEvent


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model",
                                 protocol="openai", context_window=200_000)]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.show()
    qapp.processEvents()
    QTest.qWait(40)
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def start_turn(window, monkeypatch, prompt="重新生成一版脚本"):
    monkeypatch.setattr(window, "_run_turn", lambda: None)
    window.input.setPlainText(prompt)
    window.send()
    asyncio.run(window.session_controller.flush_checkpoints())
    window.busy = False
    window.busy = True


def drain(window):
    window._drain()
    row = window.transcript.current
    deadline = time.monotonic()+2
    while row is not None and (row.stream.pending() or row.stream.timer.isActive()) and time.monotonic() < deadline:
        QTest.qWait(5)
    QApplication.processEvents()


def feed(window, event, wait=60):
    window.messages.put(ModelEvent(event))
    drain(window)
    QTest.qWait(wait)
    QApplication.processEvents()


def tool_start(tool_id="t1", command="python.exe poll_video3.py"):
    return Event(tool=ToolEvent(tool_id, "shell", {"command": command}, ToolPhase.START, None))


def visible_phases(window):
    return [message.role for message in window.transcript.messages
            if message.activity is not None and message.activity.phase_label.isVisible()]


def test_steering_seals_the_previous_segment(window, monkeypatch):
    start_turn(window, monkeypatch)
    first = window.transcript.current
    assert first is not None and first.activity is not None

    feed(window, tool_start())
    label = first.activity.phase_label
    assert label.isVisible() and "执行工具" in label.text()

    feed(window, Event(user_message="不要露脸", user_history_index=1, steering_id="s1"))

    second = window.transcript.current
    assert second is not first, "切段必须另起一条消息"
    # 上一段：过程区收口、阶段行清空、动画停、页脚回到消息自己手里。
    assert not first.activity.running
    assert first.activity._finished
    assert not label.isVisible()
    assert label.text() == ""
    assert not label._timer.isActive()
    assert first.footer.isVisible()
    assert first.time_label.isVisible()
    # 上一段要和正常结束的回合长得一样：摘要行「已完成」、过程区折叠。
    assert first.activity.summary_toggle.isVisible()
    assert first.activity.summary_toggle.text().startswith("已完成")
    assert first.activity.process_content.isHidden()

    # 新段继续跑工具后，全屏只允许一条阶段行。
    feed(window, tool_start("t2"))
    assert visible_phases(window) == ["assistant"]


def test_sealed_segment_does_not_fail_a_running_tool(window, monkeypatch):
    start_turn(window, monkeypatch)
    first = window.transcript.current
    feed(window, tool_start())

    feed(window, Event(user_message="身形正常点", user_history_index=1, steering_id="s2"))

    record = first.activity.records["t1"]
    # 工具可能真的还在跑：既没有结果，也不该被写成失败，动效更不该继续呼吸。
    assert not record.failed
    assert "未收到执行结果" not in record.content.toPlainText()
    assert record._frozen and not record.dot._pulsing


def test_replayed_steering_event_does_not_duplicate_the_user_row(window, monkeypatch):
    start_turn(window, monkeypatch)
    feed(window, tool_start())
    event = Event(user_message="不要露脸", user_history_index=1, steering_id="s3")

    feed(window, event)
    users = len([m for m in window.transcript.messages if m.role == "user"])
    segments = len(window.transcript.messages)
    current = window.transcript.current

    feed(window, event)
    assert len([m for m in window.transcript.messages if m.role == "user"]) == users
    # 也不能把刚起的那一段再切一次：那会封掉正在跑的过程区并多出空消息。
    assert len(window.transcript.messages) == segments
    assert window.transcript.current is current
    assert current.activity is not None and current.activity.running


def test_any_new_assistant_message_seals_the_previous_segment(window, monkeypatch):
    """不只插话：任何"新 assistant 行接替旧行"的路径都要封段。

    失败重发（`_resume_failed_turn`）、回放、Codex 新回合都会直接
    `_start_message('assistant')`。这些路径以前各自记得收尾才不出事，漏一处就
    留下一个 `running=True` 的孤儿过程区——症状和插话那条完全一样。
    """
    start_turn(window, monkeypatch)
    first = window.transcript.current
    feed(window, tool_start())

    window._start_message("assistant")
    window.transcript.start_activity(window._turn_started)   # `_launch_turn` 里的同一步
    second = window.transcript.current
    assert second is not first
    assert not first.activity.running and first.activity._finished
    assert not first.activity.phase_label.isVisible()
    assert first.footer.isVisible()

    feed(window, tool_start("t9"))
    assert visible_phases(window) == ["assistant"]


def test_out_of_band_assistant_note_does_not_seal_the_live_segment(window, monkeypatch):
    """回合中的外挂说明行不是"接替"，不能把还在跑的段封掉。

    `AssistantMessage` 事件会插一行 assistant 说明再把 `current` 还回去（例如协作
    成员的一句话）。它走 `supersede=False`：封了就会把本轮腰斩——过程区消失、
    后续工具事件无处可落。
    """
    from codepulse.desktop.desktop_events import AssistantMessage

    start_turn(window, monkeypatch)
    reply = window.transcript.current
    feed(window, tool_start())

    window.messages.put(AssistantMessage("额外的说明。"))
    drain(window)

    assert window.transcript.current is reply
    assert reply.activity.running and not reply.activity._finished
    assert reply.activity.phase_label.isVisible()
    notes = [m for m in window.transcript.messages if m is not reply and m.role == "assistant"]
    assert notes and not notes[-1]._generating


def test_turn_end_leaves_no_live_phase(window, monkeypatch):
    start_turn(window, monkeypatch)
    feed(window, tool_start())
    window.messages.put(Finished())
    drain(window)
    QTest.qWait(60)
    QApplication.processEvents()
    assert not visible_phases(window)
    assert not any(message.activity is not None and message.activity.running
                   for message in window.transcript.messages)
