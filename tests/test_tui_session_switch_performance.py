"""会话切换性能：无论上下文多长，恢复都应只重放一屏并在预算内完成。

两端共用一个根因——"打开一个会话"曾经等于"把整段历史逐条重建成界面控件"，
于是切换耗时随上下文线性增长。桌面端的修复在
`tests/test_session_switch_performance.py` 里描述，这里覆盖终端端：

  * `_resume_session` 首屏只回放最近 `INITIAL_HISTORY_RECORDS` 条记录；
  * 顶部出现「还有 N 条更早的记录」入口，`Ctrl+O` / 点击可向上翻页；
  * 翻页补的是**更早**的一页，顺序与阅读方向一致；
  * 分页预算由 `history_window` 单一提供，两端口径不漂移。
"""

import asyncio
import pathlib

from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.history_window import (
    HISTORY_PAGE_CHARS,
    HISTORY_PAGE_RECORDS,
    INITIAL_HISTORY_RECORDS,
    history_window_start,
    record_display_chars,
)
from codepulse.sessions import first_screen_work, save_session
from codepulse.tool import new_default_registry
from codepulse.tui.app import CodePulseApp
from codepulse.tui.transcript import Transcript
from tui_wait import settle

TURNS = 200


class FakeProvider:
    def __init__(self, config):
        self.name = config.name
        self.model = config.model
        self.context_window = 10000


def _providers():
    return [ProviderConfig("one", "openai", "unused", "model-a")]


def _seeded(path: str, *, turns: int = TURNS) -> str:
    conversation = Conversation()
    for index in range(turns):
        conversation.add_user(f"问题 {index}")
        conversation.add_assistant(f"回答 {index}")
    save_session(path, "long", conversation, title="很长的一段对话")
    return "long"


def _blocks(app) -> list[str]:
    log = app.query_one("#log", Transcript)
    out = []
    for block in log.query(".transcript-block"):
        rendered = block.render()
        out.append(getattr(rendered, "plain", str(rendered)))
    return out


def test_resuming_a_long_session_replays_only_the_first_screen(monkeypatch, tmp_path):
    """首屏必须是有界的：条数不随历史长度增长，且包含最新的一轮。"""

    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(_providers(), registry=new_default_registry(tmp_path),
                           preferences_path=str(tmp_path / "settings.yaml"))
        app.cwd = str(tmp_path)
        session_id = _seeded(str(tmp_path))
        # 会话文件是真落盘的（save_session 会写出 JSONL），所以这里同时验证了
        # load_session 读回来的 history 长度与首屏窗口的关系。
        assert app.cwd == str(tmp_path)

        async with app.run_test(size=(90, 60)) as pilot:
            app._resume_session(session_id)
            log = app.query_one("#log", Transcript)
            await settle(pilot, lambda: len(log.query(".transcript-block")) >= INITIAL_HISTORY_RECORDS)
            blocks = _blocks(app)
            # 只回放一屏：至少 1 条、至多 INITIAL_HISTORY_RECORDS 条记录（块数还
            # 含头部与"已恢复"提示，所以按记录数判定而非块数）。
            assert 0 < app._history_start < len(app.conversation.history)
            rendered_records = [b for b in blocks if b.startswith("› ") or b.startswith("• ")]
            assert len(rendered_records) <= INITIAL_HISTORY_RECORDS
            # 最新一轮一定在屏内——恢复后用户要能接着聊。
            assert any(f"问题 {TURNS - 1}" in b for b in blocks)
            # 最早的一轮不落屏，它就是被分页隐藏的部分。
            assert not any(f"问题 0\n" in b for b in blocks)

    asyncio.run(check())


def test_the_earlier_marker_counts_the_hidden_records(monkeypatch, tmp_path):
    """顶部入口报告的是"还有多少条更早的记录"，与实际隐藏数一致。"""

    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(_providers(), registry=new_default_registry(tmp_path),
                           preferences_path=str(tmp_path / "settings.yaml"))
        app.cwd = str(tmp_path)
        session_id = _seeded(str(tmp_path))

        async with app.run_test(size=(90, 60)) as pilot:
            app._resume_session(session_id)
            log = app.query_one("#log", Transcript)
            await settle(pilot, lambda: log.query_one("#earlier").display)
            marker = log.query_one("#earlier")
            assert marker.display is True
            text = getattr(marker.render(), "plain", str(marker.render()))
            assert f"还有 {app._history_start} 条更早的记录" in text

    asyncio.run(check())


def test_loading_earlier_prepends_the_previous_page_in_order(monkeypatch, tmp_path):
    """向上翻页补的是更早的一页，且排在已有内容之前（不破坏阅读顺序）。"""

    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(_providers(), registry=new_default_registry(tmp_path),
                           preferences_path=str(tmp_path / "settings.yaml"))
        app.cwd = str(tmp_path)
        session_id = _seeded(str(tmp_path))

        async with app.run_test(size=(90, 60)) as pilot:
            app._resume_session(session_id)
            log = app.query_one("#log", Transcript)
            await settle(pilot, lambda: len(log.query(".transcript-block")) >= INITIAL_HISTORY_RECORDS)
            first_start = app._history_start
            first_blocks = _blocks(app)

            app._load_earlier()
            expected_start = history_window_start(app.conversation.history, first_start,
                                                  record_limit=HISTORY_PAGE_RECORDS)
            await settle(pilot, lambda: app._history_start == expected_start)
            assert 0 <= app._history_start < first_start

            after = _blocks(app)
            # 新一页补的正是缺的那一段，且**只补这一段**：旧内容原样保留，
            # 不能被重新渲染一份（重复挂载会让同一轮对话在屏上出现两次）。
            expected_new = len(app._history_blocks(expected_start, first_start))
            assert len(after) == len(first_blocks) + expected_new
            for block in first_blocks:
                if block.strip():
                    assert block in after
            # 旧的一页整体排在新的一页之后，阅读顺序才成立。品牌头固定在顶栏、
            # 不再作为转录流的第一块参与分页，所以用"原有内容的第一条"做锚点。
            anchor = after.index(next(b for b in after if f"问题 {first_start // 2}" in b))
            assert anchor > 0
            assert any(f"问题 {expected_start // 2}" in b for b in after[:anchor])

    asyncio.run(check())


def test_loading_earlier_stops_at_the_beginning(monkeypatch, tmp_path):
    """一直上翻到顶：start 归零、入口消失、不重复挂载。"""

    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(_providers(), registry=new_default_registry(tmp_path),
                           preferences_path=str(tmp_path / "settings.yaml"))
        app.cwd = str(tmp_path)
        # 用一个小会话，两次翻页即可到顶。
        conversation = Conversation()
        for index in range(INITIAL_HISTORY_RECORDS + 4):
            conversation.add_user(f"问题 {index}")
            conversation.add_assistant(f"回答 {index}")
        save_session(str(tmp_path), "short", conversation, title="短会话")

        async with app.run_test(size=(90, 60)) as pilot:
            app._resume_session("short")
            log = app.query_one("#log", Transcript)
            await settle(pilot, lambda: log.query_one("#earlier").display)
            for _ in range(4):
                app._load_earlier()
                await pilot.pause(0.05)
            assert app._history_start == 0
            assert log.query_one("#earlier").display is False
            # 到顶后再点不应重复挂载。
            before = len(log.query(".transcript-block"))
            app._load_earlier()
            await pilot.pause(0.05)
            assert len(log.query(".transcript-block")) == before

    asyncio.run(check())


def test_new_chat_clears_the_paging_window(monkeypatch, tmp_path):
    """新会话没有可上翻的历史：Ctrl+O 不能指向已废弃的会话。"""

    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(_providers(), registry=new_default_registry(tmp_path),
                           preferences_path=str(tmp_path / "settings.yaml"))
        app.cwd = str(tmp_path)
        session_id = _seeded(str(tmp_path))

        async with app.run_test(size=(90, 60)) as pilot:
            app._resume_session(session_id)
            log = app.query_one("#log", Transcript)
            await settle(pilot, lambda: log.query_one("#earlier").display)
            assert app._history_start > 0

            app._clear_and_new_session()
            await pilot.pause(0.05)
            assert app._history_start == 0
            assert app._history_conversation is None
            assert log.query_one("#earlier").display is False

    asyncio.run(check())


def test_the_earlier_page_is_reachable_by_keyboard_and_mouse(monkeypatch, tmp_path):
    """Ctrl+O 与点击顶部提示行都要能翻页——两条路径必须都通。"""

    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        app = CodePulseApp(_providers(), registry=new_default_registry(tmp_path),
                           preferences_path=str(tmp_path / "settings.yaml"))
        app.cwd = str(tmp_path)
        session_id = _seeded(str(tmp_path))

        async with app.run_test(size=(90, 60)) as pilot:
            app._resume_session(session_id)
            log = app.query_one("#log", Transcript)
            await settle(pilot, lambda: log.query_one("#earlier").display)
            first_screen_start = app._history_start
            assert first_screen_start > 0

            # 键盘路径：输入框有焦点时 Ctrl+O 也必须生效（priority 绑定）。
            app.query_one("#input").focus()
            await settle(pilot, lambda: app.focused is not None and app.focused.id == "input")
            await pilot.press("ctrl+o")
            expected = history_window_start(app.conversation.history, first_screen_start)
            await settle(pilot, lambda: app._history_start == expected)
            assert app._history_start < first_screen_start

            # 鼠标路径：滚到顶部后提示行可见且可点。
            # The history index changes before Textual finishes mounting and
            # laying out the prepended widgets. Drain that work before scrolling.
            await pilot.pause()
            log.scroll_home(animate=False, immediate=True)
            marker = log.query_one("#earlier")
            assert await settle(pilot, lambda: log.scroll_y == 0 and marker.region.height > 0
                                and marker.region.offset in log.scrollable_content_region)
            assert "更早的记录" in app.export_screenshot()
            second_start = app._history_start
            expected2 = history_window_start(app.conversation.history, second_start)
            assert await pilot.click("#earlier")
            await settle(pilot, lambda: app._history_start == expected2)
            assert app._history_start < second_start

    asyncio.run(check())


def test_the_page_budget_is_shared_by_both_endpoints():
    """分页预算只有一处定义：字符超限时两端的分页行为一致。"""
    conversation = Conversation()
    for index in range(20):
        conversation.add_user(f"问题 {index}")
        conversation.add_assistant("x" * 40_000)
    start = history_window_start(conversation.history, len(conversation.history))
    # 字符预算先于条数预算生效：一页塞不下 48 条 4 万字的回复。
    assert len(conversation.history) - start < HISTORY_PAGE_RECORDS
    cost = sum(record_display_chars(m) for m in conversation.history[start:])
    assert cost <= HISTORY_PAGE_CHARS or len(conversation.history) - start == 1


def test_first_screen_work_measures_only_the_tail(tmp_path):
    """阈值判定测的是"首屏要做多少渲染活"，不是"档案有多大"。"""
    conversation = Conversation()
    # 前 100 轮很轻，最后 10 轮极重：文件不大，但首屏成本高。
    for index in range(100):
        conversation.add_user(f"问题 {index}")
        conversation.add_assistant("短回答")
    for index in range(10):
        conversation.add_user(f"重问题 {index}")
        conversation.add_assistant("y" * 200_000)
    save_session(str(tmp_path), "heavy-tail", conversation, title="重尾巴")

    session_id = "heavy-tail"
    work = first_screen_work(str(tmp_path), session_id, records=INITIAL_HISTORY_RECORDS)
    assert work > 0
    # 首屏窗口只覆盖最新的一页；重尾巴在内，前 100 轮的轻内容不计成本。
    window = history_window_start(conversation.history, len(conversation.history))
    expected = sum(record_display_chars(m) for m in conversation.history[window:])
    assert work == expected
    # 窗口因字符预算而小于 48 条：一条 20 万字的回复按预览上限只算 1.2 万成本，
    # 所以「档案大」不等于「首屏贵」——这正是旧阈值用体积代理一切的问题。
    assert len(conversation.history) - window < INITIAL_HISTORY_RECORDS
