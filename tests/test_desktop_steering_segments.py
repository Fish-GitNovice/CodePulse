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


def test_steering_keeps_the_same_continuous_turn(window, monkeypatch):
    """插话后保持同一轮连续对话：上一段不出现「已完成」分割线，全屏只有一条阶段行。"""
    start_turn(window, monkeypatch)
    first = window.transcript.current
    assert first is not None and first.activity is not None

    feed(window, tool_start())
    label = first.activity.phase_label
    assert label.isHidden()
    assert first.activity.timeline.batches[0].button.text() == "正在执行 1 项操作"

    feed(window, Event(user_message="不要露脸", user_history_index=1, steering_id="s1"))

    second = window.transcript.current
    assert second is not first
    assert second.turn_head is first
    # 上一段继续作为同一回合的头部：保留「已处理」状态，不提前出现「已完成」或单独页脚。
    assert first.activity.running and not first.activity._finished
    assert not label.isVisible()
    assert not first.footer.isVisible()
    batch, = first.activity.timeline.batches
    assert first.activity.header.isHidden() and first.activity.summary_toggle.isHidden()
    assert first.activity.elapsed_label.isHidden()
    assert batch.button.isVisible() and batch.button.text() == "正在执行 1 项操作"
    # 续接段隐藏顶部头，仅在末尾显示阶段行。
    assert second.activity.suppress_header
    assert not second.activity.header.isVisible()

    # 新段的进展由本段操作行表示，避免尾部又重复当前动作。
    feed(window, tool_start("t2"))
    assert second.activity.timeline.batches[0].button.isVisible()
    assert visible_phases(window) == []

    # 整轮结束时：只有头部显示一次「已完成」，只有尾段显示页脚。
    window.messages.put(Finished())
    drain(window)
    QTest.qWait(40)
    QApplication.processEvents()
    assert first.activity.summary_toggle.isVisible()
    assert first.activity.summary_toggle.text().startswith("已完成")
    assert not second.activity.header.isVisible()
    assert not first.footer.isVisible()
    assert second.footer.isVisible()


def test_running_tool_above_steering_receives_completion_in_place(window, monkeypatch):
    """插话前的工具仍在跑时，结果落回原位置，不被假写成失败。"""
    start_turn(window, monkeypatch)
    first = window.transcript.current
    feed(window, tool_start())

    feed(window, Event(user_message="身形正常点", user_history_index=1, steering_id="s2"))

    record = first.activity.records["t1"]
    assert not record.failed
    assert "未收到执行结果" not in record.content.toPlainText()
    feed(window, tool_end())
    assert record.state == "end"
    assert "public/videos/a.mp4" in record.output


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
    assert reply.activity.phase_label.isHidden()
    batch, = reply.activity.timeline.batches
    assert batch.button.isVisible() and batch.button.text() == "正在执行 1 项操作"
    feed(window, tool_end())
    assert batch.button.text() == "已完成 1 项操作"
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


def test_busy_submit_keeps_running_tool_above_and_phase_below(window, monkeypatch):
    """工具还在跑时提交补充：工具行留在气泡上方，运行阶段行立即切到气泡下方继续转。"""
    start_turn(window, monkeypatch)
    first = window.transcript.current
    feed(window, tool_start())
    record = first.activity.records["t1"]

    submit_steering(window, monkeypatch)

    assert [message.role for message in window.transcript.messages] == [
        "user", "assistant", "user", "assistant"]
    bubble, segment = window.transcript.messages[2:]
    assert window.transcript.current is segment
    assert segment.turn_head is first
    # 头部保持同一连续回合运行态；旧段不提前写「已完成」、阶段行只留在气泡下方。
    assert first.activity.running and not first.activity._finished
    assert not first.activity.phase_label.isVisible()
    assert not first.footer.isVisible()
    assert first.activity.records["t1"] is record
    assert record.state == "start" and not record._frozen
    assert segment.activity.running and not segment.activity._finished
    assert segment.activity.suppress_header and not segment.activity.header.isVisible()
    assert "执行工具" in segment.activity.phase_label.text()
    assert segment.activity.phase_label.isVisible()
    assert visible_phases(window) == ["assistant"]

    # 结果照常落回同一条工具行上，并在当前气泡下方结束执行阶段。
    feed(window, tool_end())
    assert record.state == "end"
    assert "public/videos/a.mp4" in record.output
    assert list(first.activity._records) == ["t1"]
    assert not segment.activity._records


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


def test_submit_while_waiting_places_phase_below_the_message(window, monkeypatch):
    """等待模型期间提交补充：阶段行同样立刻挪到补充气泡下面，且保持同一回合。"""
    start_turn(window, monkeypatch)
    first = window.transcript.current
    feed(window, tool_start())
    feed(window, tool_end())

    submit_steering(window, monkeypatch, steering_id="s10")

    segment = window.transcript.current
    assert segment is not first and segment.turn_head is first
    assert [message.role for message in window.transcript.messages] == [
        "user", "assistant", "user", "assistant"]
    assert visible_phases(window) == ["assistant"]
    assert not first.activity.phase_label.isVisible()
    assert segment.activity.phase_label.isVisible()


def test_withdrawing_the_steering_restores_the_live_segment(window, monkeypatch):
    """撤回气泡时，若临时续接段还是空的则一并收掉，阶段行回到上一段继续运行。"""
    start_turn(window, monkeypatch)
    first = window.transcript.current
    feed(window, tool_start())
    message = submit_steering(window, monkeypatch, steering_id="s11")

    monkeypatch.setattr(window.session_runs, "unsteer", lambda _identity: True)
    assert window._withdraw_pending_message(message) is True

    assert message.row is None
    assert [row.role for row in window.transcript.messages] == ["user", "assistant"]
    assert window.transcript.current is first
    assert first.activity.running
    assert first.activity.records["t1"].state == "start"
    assert "执行工具" in first.activity.phase_label.text()
    assert "s11" not in window._steering_rows


def test_second_steering_keeps_single_turn_header_and_cleans_blank_shell(window, monkeypatch):
    """连着补两句：只有最上面一个回合头，中间空壳自动收掉，阶段行跟在最后。"""
    start_turn(window, monkeypatch)
    head = window.transcript.current
    feed(window, tool_start())
    submit_steering(window, monkeypatch, text="第一句", steering_id="a")
    first_segment = window.transcript.current

    submit_steering(window, monkeypatch, text="第二句", steering_id="b")

    messages = window.transcript.messages
    assert [row.role for row in messages] == [
        "user", "assistant", "user", "user", "assistant"]
    assert first_segment not in messages, "空壳（没正文也没过程）不该留在对话里"
    assert visible_phases(window) == ["assistant"]
    segment = messages[-1]
    assert window.transcript.current is segment
    assert segment.turn_head is head
    assert list(head.activity._records) == ["t1"]

    feed(window, Event(user_message="第一句", user_history_index=1, steering_id="a"))
    assert window.transcript.current is segment
    assert segment.activity.running
    assert visible_phases(window) == ["assistant"]

    feed(window, Event(user_message="第二句", user_history_index=2, steering_id="b"))
    assert window.transcript.current is segment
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


def test_a_generation_cut_keeps_the_written_part_in_same_turn(window, monkeypatch):
    """模型正出字时插话：停掉这次生成、保留已写正文，补充之后仍在同一连续回合里继续。"""
    start_turn(window, monkeypatch)
    first = window.transcript.current
    feed(window, Event(text="先给结论：横版更适合这个场景。"))

    submit_steering(window, monkeypatch, text="不要横版，改成竖版", steering_id="s20")
    assert window.transcript.current is first
    assert first.activity is None or first.activity.running

    feed(window, Event(text_done=True))
    feed(window, Event(user_message="不要横版，改成竖版", user_history_index=1, steering_id="s20"))

    assert [row.role for row in window.transcript.messages] == [
        "user", "assistant", "user", "assistant"]
    head, bubble, segment = window.transcript.messages[1:]
    assert segment.turn_head is head
    assert "横版更适合" in head.body.toPlainText(), "写过的字不能凭空消失"
    assert not head._generating and not head.footer.isVisible()
    assert not head.activity.summary_toggle.isVisible()
    assert bubble.pending_message is None
    assert window.transcript.current is segment
    assert segment.activity is not None and segment.activity.running
    assert not segment.activity.header.isVisible()
    assert window._steering_rows == {}

    # 补充之后模型继续写，整轮结束后只在头部显示一次「已完成」。
    feed(window, Event(text="改成竖版 9:16，正在重出。"))
    assert "竖版" in segment.body.toPlainText()
    assert "竖版" not in head.body.toPlainText()
    window.messages.put(Finished())
    drain(window)
    QTest.qWait(40)
    QApplication.processEvents()
    assert head.activity.summary_toggle.isVisible()
    assert head.activity.summary_toggle.text() == "已完成" or head.activity.summary_toggle.text().startswith("用时 ")
    assert not segment.activity.header.isVisible()
    assert segment.footer.isVisible()


def test_history_restore_preserves_single_unified_turn_for_steering_and_clarification(window):
    """从存档重新打开会话时，插话与提问回答仍保持同一连续回合，只显示一个顶部「已完成」。"""
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolResultBlock, ToolUseBlock
    from codepulse.sessions import save_session

    conv = Conversation()
    conv.add_user("接入 D:\\REA")
    conv.history[-1].created_at = 1000.0
    conv.add_assistant("", tool_uses=[ToolUseBlock("q1", "ask_user", {
        "question": "怎么接入？", "missing_information": "方式", "reason": "需确认",
        "options": [{"label": "MCP", "value": "MCP"}, {"label": "目录", "value": "目录"}],
    })])
    conv.history[-1].created_at = 1005.0
    conv.add_tool_results([ToolResultBlock("q1", '{"status":"needs_input"}')])
    conv.add_assistant("", turn_status="needs_input")
    conv.history[-1].created_at = 1006.0
    conv.add_user("加入到连接器中")
    conv.history[-1].created_at = 1010.0
    conv.add_assistant("", tool_uses=[ToolUseBlock("r1", "read", {"path": "README.md"})])
    conv.history[-1].created_at = 1012.0
    conv.add_tool_results([ToolResultBlock("r1", "ok")])
    conv.add_user("顺便校验一下", steering_id="steer-hist")
    conv.history[-1].created_at = 1015.0
    conv.add_assistant("已完成接入并校验。", turn_status="answered")
    conv.history[-1].created_at = 1030.0

    save_session(window.project, "unified-turn", conv, title="unified")
    window._open_session_by_id("unified-turn")
    QApplication.processEvents()

    assistants = [m for m in window.transcript.messages if m.role == "assistant"]
    assert len(assistants) == 3
    head, mid, tail = assistants
    assert mid.turn_head is head and tail.turn_head is head
    assert head.activity.header.isVisible()
    assert head.activity.summary_toggle.text() == "用时 30s"
    assert "等待你回答" not in head.activity.summary_toggle.text()
    assert not mid.activity.header.isVisible()
    assert not tail.activity.header.isVisible()
    assert not head.footer.isVisible() and not mid.footer.isVisible()
    assert tail.footer.isVisible()
    assert "已完成接入并校验。" in tail.body.toPlainText()

    users = [m for m in window.transcript.messages if m.role == "user"]
    assert len(users) == 3
    initial_user, clarif_user, steer_user = users
    assert initial_user.footer.isVisible()
    assert initial_user.time_label.isVisible()
    assert initial_user.edit_button.isVisible()
    assert initial_user.copy_button.isVisible()
    for continuation in (clarif_user, steer_user):
        assert not continuation.footer_slot.isVisible()
        assert not continuation.footer.isVisible()
        assert not continuation.time_label.isVisible()
        assert not continuation.edit_button.isVisible()
        assert not continuation.copy_button.isVisible()


def test_live_steering_bubble_hides_time_edit_and_copy(window, monkeypatch):
    """对话中提交的补充消息不显示时间、编辑、复制：未读时只留撤回，读完后整条页脚收起。"""
    start_turn(window, monkeypatch)
    QApplication.processEvents()
    initial_user = window.transcript.messages[0]
    assert initial_user.time_label.isVisible()
    assert initial_user.edit_button.isVisible()
    assert initial_user.copy_button.isVisible()

    feed(window, tool_start())
    submit_steering(window, monkeypatch, text="补充一条要求", steering_id="s-footer")
    bubble = [m for m in window.transcript.messages if m.role == "user"][-1]
    assert bubble.withdraw_button is not None and bubble.withdraw_button.isVisible()
    assert not bubble.time_label.isVisible()
    assert not bubble.edit_button.isVisible()
    assert not bubble.copy_button.isVisible()

    feed(window, Event(user_message="补充一条要求", user_history_index=1, steering_id="s-footer"))
    assert bubble.withdraw_button is None
    assert not bubble.footer_slot.isVisible()
    assert not bubble.footer.isVisible()
    assert not bubble.time_label.isVisible()
    assert not bubble.edit_button.isVisible()
    assert not bubble.copy_button.isVisible()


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


def test_cancelled_turn_keeps_body_clean_and_shows_stopped_header(window, monkeypatch):
    """取消任务时只在活动栏头部标「已停止」，不往正文硬塞占位语或「已中断，可随时继续」。"""
    from codepulse.agent import CANCELLED_NOTICE

    start_turn(window, monkeypatch)
    reply = window.transcript.current
    feed(window, Event(text=CANCELLED_NOTICE, done=True, outcome="interrupted", stop_reason="cancelled"))
    window.messages.put(Finished())
    drain(window)
    QTest.qWait(40)
    QApplication.processEvents()

    body = reply.body.toPlainText().strip()
    assert body == ""
    assert not reply.body.isVisible()
    assert not reply.footer.isVisible()
    assert reply.activity is not None and reply.activity._outcome == "已停止"
    assert "paintEvent" not in type(reply.activity.header).__dict__, "收尾行与正文之间不再画分隔线"


def test_restored_cancelled_turn_suppresses_synthetic_notice(window):
    """从存档重新打开被取消的会话时，同样不渲染冗余正文，仅保留活动栏「已停止」。"""
    from codepulse.agent import CANCELLED_NOTICE
    from codepulse.conversation import Conversation
    from codepulse.sessions import save_session

    conv = Conversation()
    conv.add_user("打开浏览器")
    conv.add_assistant(CANCELLED_NOTICE, turn_status="cancelled")
    save_session(window.project, "cancelled-turn", conv, title="cancelled")
    window._open_session_by_id("cancelled-turn")
    QApplication.processEvents()

    reply = [m for m in window.transcript.messages if m.role == "assistant"][-1]
    body = reply.body.toPlainText().strip()
    assert body == ""
    assert not reply.body.isVisible()
    assert not reply.footer.isVisible()
    assert reply.activity is not None and reply.activity._outcome == "已停止"
    assert "paintEvent" not in type(reply.activity.header).__dict__, "收尾行与正文之间不再画分隔线"


def test_recall_while_busy_does_not_stop_when_cancelled_and_stops_when_confirmed(window, monkeypatch):
    """回复进行中点撤回：点取消绝不打断运行中的任务；点确认后才停止并在停稳后完成撤回。"""
    window.conversation.add_user("启动项目")
    row = window._start_message("user", "启动项目", history_index=0)
    window.file_history = None
    window.busy = True

    stopped = []
    monkeypatch.setattr(window, "stop", lambda: stopped.append(True))

    # 1) 点撤回后选择「取消」：不调用 stop()，任务继续跑，消息还在。
    monkeypatch.setattr(window, "_confirm", lambda *args, **kwargs: False)
    window._recall_message(row)
    assert stopped == []
    assert window.busy is True
    assert window._deferred_message_action is None
    assert len(window.conversation.history) == 1

    # 2) 点撤回后选择「确认」：此时才调用 stop()，停稳后自动截断且不再二次弹窗。
    confirm_calls = []
    def accept_once(*args, **kwargs):
        confirm_calls.append(True)
        return True
    monkeypatch.setattr(window, "_confirm", accept_once)
    window._recall_message(row)
    assert stopped == [True]
    assert confirm_calls == [True]
    assert window._deferred_message_action is not None

    window.busy = False
    QApplication.processEvents()
    assert confirm_calls == [True], "停稳后执行已确认的撤回不该二次弹窗"
    assert window.conversation.history == []
