"""离屏页只建尾部窗口：编辑重试 fork 不再整档同步重放。

背景：`SessionRuns._accept_background_prompt` 在编辑一条消息、所属会话又在后台
跑时，会 fork 出一个新会话并重建离屏页。旧实现从 0 开始把整段历史同步重放，
300 条约 6 s 全在 GUI 线程里（用户看不到任何进度）。尾部窗口 + `earlier_count`
与正常打开会话用的是同一套分页口径，这里把这套口径连同"激活后还能继续往前翻"
一起钉住。
"""
from types import SimpleNamespace

from codepulse.agent import Message
from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.desktop.chat.desktop_conversations import INITIAL_VIEWPORT_RECORDS
from codepulse.desktop.chat.desktop_session_cache import SessionPage, history_version, session_key
from codepulse.desktop.theme import desktop_theme as theme
from test_message_content_layout import qapp, window, settle  # noqa: F401


def _history(turns):
    messages = []
    for index in range(turns):
        messages.append(Message(role="user", content=f"第 {index} 个问题"))
        messages.append(Message(role="assistant", content=f"第 {index} 个回答。\n\n" * 20))
    return messages


def _tail_page(window, turns=30):
    conversation = window.conversation
    conversation.replace_messages(_history(turns))
    page = ChatTranscript(window.stage)
    page.hide()
    page.setGeometry(window.transcript.geometry())
    page.apply_appearance(window._appearance_preferences)
    start = window.conversation_view.replay_tail_page(
        page, conversation, record_limit=INITIAL_VIEWPORT_RECORDS)
    return conversation, page, start


def _session_page(window, conversation, page, start):
    key = session_key(window.project, window.session_id or "s0")
    return SessionPage(
        key, conversation, page, SimpleNamespace(title="尾部窗口"), (0, 0, 0),
        history_version(conversation), start, 0, True, theme.current(), 0, "", {}, {},
        (0, 0, 0, 0))


def test_replay_tail_page_builds_only_the_newest_window(window, qapp):
    conversation, page, start = _tail_page(window)
    total = len(conversation.history)

    assert 0 < start < total
    assert page._earlier_count == start
    # 只建了尾部：行数明显少于历史条数。
    assert len(page.messages) < total
    # 起点落在轮次边界上：第一行必须是 user 行，否则它所属那一轮的头就丢了。
    assert page.messages[0].role == "user"
    assert page.messages[0].history_index == start
    # 尾部必须真的铺满视口：离屏页没有可见性，不会有翻页来"补白"。
    assert (page.rows.minimumSize().height() > page.viewport().height()
            or start == 0), "尾部窗口比视口还矮，恢复后底部会留白"
    page.deleteLater()


def test_replay_window_starts_at_a_turn_boundary(window, qapp):
    """窗口字符预算会切在轮中间：起点必须回退到这一轮的 user 行。"""
    conversation = window.conversation
    messages = []
    for index in range(20):
        messages.append(Message(role="user", content=f"问 {index}"))
        # 长回答把字符预算压在轮次内部
        messages.append(Message(role="assistant", content="答" * 4000))
    conversation.replace_messages(messages)
    page = ChatTranscript(window.stage)
    page.hide()
    page.setGeometry(window.transcript.geometry())
    page.apply_appearance(window._appearance_preferences)
    start = window.conversation_view.replay_tail_page(
        page, conversation, record_limit=INITIAL_VIEWPORT_RECORDS)

    first = conversation.history[start]
    assert first.role == "user"
    assert not first.tool_results
    page.deleteLater()


def test_tail_window_is_no_bigger_than_the_open_budget(window, qapp):
    """尾部窗口的规模跟打开会话同一个量级，不随历史长度线性增长。"""
    small = _tail_page(window, turns=8)
    small_rows = len(small[1].messages)
    small[1].deleteLater()

    big = _tail_page(window, turns=120)
    big_rows = len(big[1].messages)
    big[1].deleteLater()

    # 8 轮与 120 轮：窗口按"铺满视口"走，不该跟着翻 15 倍。
    assert big_rows <= small_rows * 4, f"窗口随历史增长：{small_rows} -> {big_rows}"


def test_restored_tail_page_still_pages_backwards(window, qapp):
    """激活离屏页（session_runs.restore 的路径）之后，往前翻必须还能接上。"""
    conversation, page, start = _tail_page(window)
    adapter = window.conversation_view
    window.conversation = conversation
    settle(qapp)

    adapter._activate_page(conversation, _session_page(window, conversation, page, start).key,
                           _session_page(window, conversation, page, start))
    assert adapter._history_start == start
    assert adapter._history_conversation is conversation
    rows_after_activate = len(window.transcript.messages)

    # 触发一次"更早"的翻页，并把它推进到收尾（计时器驱动的分片）。
    adapter._load_earlier_messages()
    job = adapter._earlier_restore
    assert job is not None, "激活后的页面没有接上翻页"
    for _ in range(2000):
        if adapter._earlier_restore is None:
            break
        adapter._advance_earlier_restore()
    assert adapter._earlier_restore is None
    assert adapter._history_start < start
    assert len(window.transcript.messages) > rows_after_activate


def test_restored_tail_page_still_pages_backwards_through_restore(window, qapp):
    """真正走 `session_runs.restore`（不是直接调 `_activate_page`）也要能往前翻。"""
    from collections import deque

    from codepulse.conversation import Conversation
    from codepulse.session.controller import SessionController

    conversation = Conversation()
    conversation.replace_messages(_history(60))
    page = ChatTranscript(window.stage)
    page.hide()
    page.apply_appearance(window._appearance_preferences)
    start = window.conversation_view.replay_tail_page(
        page, conversation, record_limit=INITIAL_VIEWPORT_RECORDS)
    assert 0 < start < len(conversation.history)
    # 页面没有自己定过尺寸也必须铺满：`replay_tail_page` 内部会按聊天栏量一次。
    assert (page.rows.minimumSize().height() > page.viewport().height()
            or start == 0), "调用方没给尺寸时尾部没铺满视口"

    controller = SessionController(window.project)
    controller.bind(window.project, conversation, "tail-restore")
    session_page = SessionPage(
        session_key(window.project, "tail-restore"), conversation, page,
        SimpleNamespace(title="尾部页"), (0, 0, 0), history_version(conversation),
        start, 0, True, theme.current(), 0, "", {}, {}, (0, 0, 0, 0))
    run = SimpleNamespace(
        controller=controller, page=session_page, state=None, fields={}, pending=deque(),
        runner=SimpleNamespace(_cancel_requested=__import__("threading").Event()),
        title="尾部页", running=True)
    assert window.session_runs.restore(run, "尾部页") is True

    adapter = window.conversation_view
    assert window.conversation is conversation
    assert adapter._history_start == start
    assert adapter._history_conversation is conversation
    adapter._load_earlier_messages()
    assert adapter._earlier_restore is not None, "恢复后的尾部页接不上翻页"


def test_fork_rebuild_only_builds_tail_and_keeps_view_version(window, qapp):
    """编辑重试 fork 的重建步骤：只建尾部，且不动"当前正在看的那一页"的版本号。"""
    from codepulse.conversation import Conversation

    runs = window.session_runs
    conversation = Conversation()
    conversation.replace_messages(_history(120))
    total = len(conversation.history)

    page = ChatTranscript(window.stage)
    page.hide()
    page.apply_appearance(window._appearance_preferences)
    session_page = SessionPage(
        session_key(window.project, "fork-source"), conversation, page,
        SimpleNamespace(title="fork"), (0, 0, 0), history_version(conversation),
        0, 0, True, theme.current(), 0, "", {}, {}, (0, 0, 0, 0))

    # 用户此刻看的是别的会话：这个字段描述的是"当前页"，fork 不许覆盖它。
    other = Conversation()
    other.add_user("别的会话")
    view = window.conversation_view
    view._view_conversation, view._view_key = other, ("other", "other")
    view._view_history_version = history_version(other)
    before = view._view_history_version

    start = runs._rebuild_fork_page(session_page, conversation)

    assert start > 0, "fork 仍然整档重放"
    assert session_page.history_start == start
    # 构建是 6 ms 分片的：`_rebuild_fork_page` 返回时页里还一行都没有，剩下的
    # 由 `_tail_timer` 推进（否则一次跑完 12 行 ≈ 230 ms 会卡在点击那一帧）。
    assert view._tail_restore is not None, "fork 重建退回了同步构建"
    assert page.messages == [], "分片还没跑就先把行画完了"

    for _ in range(2000):
        if view._tail_restore is None:
            break
        view._advance_tail_restore()
    assert view._tail_restore is None, "分片没有跑完"

    assert len(page.messages) < total
    # 扩页会让起点往前退，`history_start` 必须跟着走，否则翻页会漏一段。
    assert page._earlier_count == session_page.history_start
    assert 0 < page._earlier_count <= start
    assert session_page.history_version == history_version(conversation)
    assert view._view_history_version == before, "fork 覆盖了当前页的历史版本"


def test_replay_tail_page_handles_an_empty_fork(window, qapp):
    """编辑第一条消息：fork 出来的会话是空的，不能因此建出半页或报错。"""
    conversation = window.conversation
    conversation.replace_messages([])
    page = ChatTranscript(window.stage)
    page.hide()
    page.apply_appearance(window._appearance_preferences)

    start = window.conversation_view.replay_tail_page(
        page, conversation, record_limit=INITIAL_VIEWPORT_RECORDS)
    assert start == 0
    assert page.messages == []
    assert page._earlier_count == 0
    page.deleteLater()


def test_activating_a_slicing_page_settles_it_first(window, qapp):
    """分片中途用户点开这个会话：显示前必须先补完，不能让人看着页面往上长。"""
    from codepulse.conversation import Conversation

    conversation = Conversation()
    conversation.replace_messages(_history(60))
    page = ChatTranscript(window.stage)
    page.hide()
    page.apply_appearance(window._appearance_preferences)

    view = window.conversation_view
    start = view.begin_tail_page(page, conversation, record_limit=INITIAL_VIEWPORT_RECORDS)
    assert view._tail_restore is not None
    # 只推一片：此时页里只有开头那部分行。
    view._advance_tail_restore()
    assert view._tail_restore is not None, "一片就建完了，这条用例测不到中途激活"
    partial = len(page.messages)

    window.conversation = conversation
    settle(qapp)
    session_page = _session_page(window, conversation, page, start)
    view._activate_page(conversation, session_page.key, session_page)

    assert view._tail_restore is None, "激活后分片还在跑，读者会看到页面继续长"
    assert len(window.transcript.messages) > partial
    # 补齐后的真实起点要落到 `_earlier_count` 与页面记录上（扩页可能比
    # `begin_tail_page` 返回时更靠前）。
    assert window.transcript._earlier_count > 0
    assert view._history_start == window.transcript._earlier_count
    assert session_page.history_start == view._history_start
    # 补齐的页仍然是"铺满视口"的完整一页。
    assert (window.transcript.rows.minimumSize().height()
            > window.transcript.viewport().height())


def test_edit_fork_defers_launch_until_the_page_is_ready(window, qapp, monkeypatch):
    """编辑重试：页在分片时**不能**立刻画行/启动 turn（会被下一片 `clear()` 抹掉）。"""
    from collections import deque

    from codepulse.conversation import Conversation
    from codepulse.desktop.chat import desktop_runs

    conversation = window.conversation
    conversation.replace_messages(_history(40))
    total = len(conversation.history)

    runs = window.session_runs
    order = []
    pending_ready = {}

    def fake_rebuild(page, conv, *, on_ready=None):
        order.append("rebuild")
        pending_ready["fn"] = on_ready
        return 0

    monkeypatch.setattr(runs, "_rebuild_fork_page", fake_rebuild)
    monkeypatch.setattr(runs, "_launch_accepted_turn",
                        lambda *a, **k: order.append("launch"))
    # 真的 SessionController 会自带 asyncio worker 线程，teardown 时和 Qt 销毁抢跑；
    # 这里只验时序，所以换成一个够用的替身。
    def fake_submit(prompt, **_kwargs):
        conversation.add_user(prompt)

    monkeypatch.setattr(desktop_runs, "SessionController",
                        lambda _project: SimpleNamespace(
                            bind=lambda *a, **k: None, prepare_turn=lambda: None,
                            submit_user=fake_submit, close=lambda: None,
                            project=window.project, session_id="fork",
                            conversation=conversation, runtime=SimpleNamespace(session_id="fork-s")))

    controller = SimpleNamespace(project=window.project, session_id="source",
                                 conversation=conversation, close=lambda: None)
    run = SimpleNamespace(
        controller=controller, page=_session_page(window, conversation, ChatTranscript(window.stage), 0),
        state=SimpleNamespace(files={}, images={}), fields={}, pending=deque(),
        runner=SimpleNamespace(active_skills=None, hook_engine=None,
                               session_controller=controller),
        title="编辑重试", running=True, thread=None,
        gate={"prompt": "改严格一点", "draft": "", "include_attachments": True,
              "files": {}, "images": [], "goal": "", "edit": total - 2,
              "staged_message": False})
    runs.runs[session_key(window.project, "source")] = run

    runs._accept_background_prompt(run)

    assert order == ["rebuild"], "页面还没建完就启动 turn 了（会被 clear 抹掉）"
    assert run.gate is not None
    assert callable(pending_ready["fn"]), "重建没有挂上完成回调，turn 永远不会启动"

    pending_ready["fn"]()
    assert order == ["rebuild", "launch"]

    # 这一页与 run 都是替身造出来的：留在 `session_runs` 里会在 `window.close()`
    # 时被当成真 run 处理（访问已销毁的 Qt 对象 → access violation）。
    runs.runs.clear()
    run.page.transcript.deleteLater()
