"""插话切段（steering）时，上一段的过程区必须当场收口。

回归的是 2026-11-18 用户截图里的现象：一轮回复被补充消息切成两段后，页面上同时
出现两条「正在执行工具…」，上面那条永远在转，而且那段回复的时间/复制入口再也不
出现。根因是切段只关了 `_generating`，过程区还留着 `running=True`。

2026-11-19 补上另一半：切段不能等到 agent 的下一个安全步骤。长工具（视频生成
一分多钟）跑着时提交补充，页面上是「正在执行工具…」挂在插入消息上方、消息下面
一片空白——看着像这条补充没人管。现在提交那一刻就切段，没跑完的工具行整条搬到
消息下面接着转，结果也落在那一段上。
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
from codepulse.agent.steering import SteerResult
from codepulse.desktop import desktop_glass
from codepulse.desktop.desktop_events import Finished, ModelEvent
from codepulse.tool import Result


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


def tool_end(tool_id="t1", output="视频已保存：public/videos/a.mp4"):
    return Event(tool=ToolEvent(tool_id, "shell", {}, ToolPhase.END, Result(output)))


def submit_steering(window, monkeypatch, text="这个是健康的", steering_id="s-busy"):
    """像用户一样在工具执行中按回车：走 `send()` 的忙时链路。"""
    monkeypatch.setattr(window.session_runs, "steer",
                        lambda _text, **_kwargs: SteerResult(True, steering_id=steering_id))
    window.input.setPlainText(text)
    window.send()
    QTest.qWait(40)
    QApplication.processEvents()
    return window._pending_prompt_queue[-1]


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


def test_busy_submit_moves_the_running_tool_below_the_message(window, monkeypatch):
    """工具还在跑时提交补充：那一刻就切段，工具行落到消息下面继续转。

    2026-11-19 截图：视频生成跑了一分多钟，「正在执行工具…」一直挂在插入的
    消息上方，消息下面什么都没有，看着像这条补充没人管。切段以前要等 agent 在
    下一个安全步骤读到补充才发生——长工具把那段时间拉得很长。
    """
    start_turn(window, monkeypatch)
    first = window.transcript.current
    feed(window, tool_start())
    record = first.activity.records["t1"]

    submit_steering(window, monkeypatch)

    assert [message.role for message in window.transcript.messages] == [
        "user", "assistant", "user", "assistant"]
    bubble, segment = window.transcript.messages[2:]
    assert window.transcript.current is segment
    # 旧段当场收口：时间/复制入口回来，阶段行不再挂在气泡上方。
    assert not first.activity.running and first.activity._finished
    assert not first.activity.phase_label.isVisible()
    assert first.footer.isVisible()
    assert "t1" not in first.activity._records
    # 工具行整条搬到气泡下面接着转：同一个控件、没有结局、动效还在。
    assert segment.activity.records["t1"] is record
    assert record.state == "start" and not record._frozen
    assert segment.activity.running and not segment.activity._finished
    assert "执行工具" in segment.activity.phase_label.text()
    assert segment.activity.phase_label.isVisible()
    assert visible_phases(window) == ["assistant"]

    # 结果照常落到这一行上，不会在旧段里另画一条「已完成、内容为空」的。
    feed(window, tool_end())
    assert record.state == "end"
    assert "public/videos/a.mp4" in record.output
    assert list(segment.activity._records) == ["t1"]
    assert not first.activity._records


def test_steering_event_reclaims_the_segment_started_at_submit(window, monkeypatch):
    """补充被读到那一刻不再切第二刀：提交时起的段直接扶正。"""
    start_turn(window, monkeypatch)
    feed(window, tool_start())
    submit_steering(window, monkeypatch, steering_id="s9")
    segment = window.transcript.current
    count = len(window.transcript.messages)

    feed(window, Event(user_message="这个是健康的", user_history_index=1, steering_id="s9"))

    assert len(window.transcript.messages) == count, "提交时已切段，事件到达不能再切一次"
    assert window.transcript.current is segment
    assert segment.activity.running and not segment.activity._finished
    assert "执行工具" not in segment.activity.phase_label.text()
    assert len([m for m in window.transcript.messages if m.role == "user"]) == 2
    assert window._steering_rows == {}


def test_submit_does_not_cut_when_no_tool_is_running(window, monkeypatch):
    """没有在跑的工具：等的只是模型，切了会把正文劈开——照旧等安全步骤。"""
    start_turn(window, monkeypatch)
    first = window.transcript.current
    feed(window, tool_start())
    feed(window, tool_end())

    submit_steering(window, monkeypatch, steering_id="s10")

    assert window.transcript.current is first
    assert first.activity.running and not first.activity._finished
    assert [message.role for message in window.transcript.messages] == [
        "user", "assistant", "user"]
    assert window._steering_rows == {}


def test_withdrawing_the_steering_keeps_the_live_segment(window, monkeypatch):
    """撤回只摘气泡：提交时切出来的那一段正接着还在跑的工具行，不能一起丢。"""
    start_turn(window, monkeypatch)
    feed(window, tool_start())
    message = submit_steering(window, monkeypatch, steering_id="s11")
    segment = window.transcript.current

    monkeypatch.setattr(window.session_runs, "unsteer", lambda _identity: True)
    assert window._withdraw_pending_message(message) is True

    assert message.row is None
    # 气泡摘掉后剩下「封好的旧段 + 仍在跑的这一段」：本轮还没结束，工具行得留着。
    assert [row.role for row in window.transcript.messages] == ["user", "assistant", "assistant"]
    assert window.transcript.current is segment
    assert segment.activity.running
    assert segment.activity.records["t1"].state == "start"
    assert "s11" not in window._steering_rows


def test_second_steering_carries_the_tool_row_onward(window, monkeypatch):
    """连着补两句：工具行一路跟着最新的那一段，第一刀留下的空壳收掉。"""
    start_turn(window, monkeypatch)
    feed(window, tool_start())
    submit_steering(window, monkeypatch, text="第一句", steering_id="a")
    first_segment = window.transcript.current

    submit_steering(window, monkeypatch, text="第二句", steering_id="b")

    messages = window.transcript.messages
    assert [row.role for row in messages] == [
        "user", "assistant", "user", "user", "assistant"]
    assert first_segment not in messages, "空壳（没正文也没过程）不该留在对话里"
    assert not any(row.activity is not None and row.activity.running
                   for row in messages if row is not messages[-1])
    segment = messages[-1]
    assert window.transcript.current is segment
    assert list(segment.activity._records) == ["t1"]

    # 模型先读第一句：这一段的工具行正跑着，不许再被切一刀。
    feed(window, Event(user_message="第一句", user_history_index=1, steering_id="a"))
    assert window.transcript.current is segment
    assert segment.activity.running
    assert list(segment.activity._records) == ["t1"]
    assert "执行工具" in segment.activity.phase_label.text()

    # 读到第二句时这一段的工具行刚好收完，阶段行交回模型。
    feed(window, Event(user_message="第二句", user_history_index=2, steering_id="b"))
    assert window.transcript.current is segment
    assert "执行工具" not in segment.activity.phase_label.text()
    assert len([row for row in window.transcript.messages if row.role == "user"]) == 3


def test_turn_end_after_a_cut_leaves_no_live_phase(window, monkeypatch):
    """切段之后正常收尾：两段都不许留下还在转的阶段行。"""
    start_turn(window, monkeypatch)
    feed(window, tool_start())
    submit_steering(window, monkeypatch, steering_id="s12")
    feed(window, Event(user_message="这个是健康的", user_history_index=1, steering_id="s12"))
    feed(window, tool_end())

    window.messages.put(Finished())
    drain(window)
    QTest.qWait(60)
    QApplication.processEvents()

    assert not visible_phases(window)
    assert not any(message.activity is not None and message.activity.running
                   for message in window.transcript.messages)


def test_an_aborted_step_reads_as_unfinished_not_failed(window, monkeypatch):
    """被补充打断的步骤是「未完成」，不是「执行失败」：给模型的长句不能进折叠行标题。"""
    start_turn(window, monkeypatch)
    feed(window, tool_start())
    feed(window, Event(tool=ToolEvent(
        "t1", "shell", {"command": "python.exe poll_video3.py"}, ToolPhase.END,
        Result("已按用户最新补充中止此步骤：执行被中断，可能留下不完整的结果。", True,
               'user_steering_interrupted'), 'not_applied')))

    record = window.transcript.current.activity.records["t1"]
    assert record.state == 'notice'
    assert record.failure_reason() == '按你的补充中止'
    title = record.toggle.text()
    assert '按你的补充中止' in title
    assert '可能留下不完整的结果' not in title, '长句留给展开详情，不进标题'


def test_a_generation_cut_keeps_the_written_part_as_its_own_segment(window, monkeypatch):
    """模型正出字时插话：agent 停掉这次生成，界面上是「已写那段」+ 补充 + 新一段。

    模型写长回复的那几十秒原来没有插话落点：工具期有轮询、写完有续跑闸，中间这段
    只能等。现在 agent 在流里按拍看一眼缓冲，停掉这次生成、保留已写的正文。界面上
    必须真的分成两段——写过的字留在上一段（带页脚），补充下面另起一段。
    """
    start_turn(window, monkeypatch)
    first = window.transcript.current
    feed(window, Event(text="先给结论：横版更适合这个场景。"))

    submit_steering(window, monkeypatch, text="不要横版，改成竖版", steering_id="s20")
    # 提交那一刻没有在跑的工具：这里不切段，等的就是模型自己停下（agent 侧 ≤1.5s）。
    assert window.transcript.current is first
    assert first.activity is None or first.activity.running

    # agent 停流：先说一句为什么停（这一句不能走 steering 类别，界面会顺手把用户
    # 那条待读补充一起核销掉），然后是已写正文收尾、补充到达事件。
    feed(window, Event(notice="已按你的补充停下这次回复，正在按新要求重新规划。",
                       notice_kind="steering_cut"))
    feed(window, Event(text_done=True))
    feed(window, Event(user_message="不要横版，改成竖版", user_history_index=1, steering_id="s20"))

    assert [row.role for row in window.transcript.messages] == [
        "user", "assistant", "user", "assistant"]
    sealed, bubble, segment = window.transcript.messages[1:]
    assert "横版更适合" in sealed.body.toPlainText(), "写过的字不能凭空消失"
    # 这句是过程区的旁注（meta 走 stream.notice），不是正文——正文只放模型原话。
    assert "已按你的补充停下这次回复" in sealed.activity.toPlainText()
    assert not sealed._generating and sealed.footer.isVisible()
    assert bubble.pending_message is None
    assert window.transcript.current is segment
    assert segment.activity is not None and segment.activity.running
    assert window._steering_rows == {}

    # 补充之后模型继续写：新的一段照常接收正文，不回到上一段。
    feed(window, Event(text="改成竖版 9:16，正在重出。"))
    assert "竖版" in segment.body.toPlainText()
    assert "竖版" not in sealed.body.toPlainText()


def test_a_step_dropped_for_the_supplement_is_not_a_failure(window, monkeypatch):
    """补充到达时没轮到执行的步骤是「未做」，不是「做错了」：不给红色失败样式。"""
    start_turn(window, monkeypatch)
    feed(window, tool_start())
    feed(window, Event(tool=ToolEvent(
        "t1", "shell", {"command": "python.exe poll_video3.py"}, ToolPhase.END,
        Result("补充要求到达，此步骤未执行。", True, "user_steering_pending"), "not_applied")))

    record = window.transcript.current.activity.records["t1"]
    assert record.state == "notice", record.state
    assert record.failure_reason() == "补充到达前未执行"
    title = record.toggle.text()
    assert "未完成" in title and "补充到达前未执行" in title
