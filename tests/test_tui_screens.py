"""tui 里此前没有任何测试引用的四个模块。

`select.py` / `rewind.py` / `tasks.py` / `worktree_adapter.py` 都直接挂在命令链路上
（P1-1 的 rewind 崩溃就落在最后一跳），但全仓没有一个测试碰过它们。这里补上：

* select / rewind 走真实 ModalScreen（用 run_test 驱动按键），而不是只调函数；
* tasks / worktree_adapter 是纯逻辑，用假对象把边界条件钉住。
"""

import asyncio
from types import SimpleNamespace

from textual.app import App
from textual.widgets import OptionList, Static

from codepulse.config import ProviderConfig
from codepulse.task import BackgroundTask, Status
from codepulse.tool import new_default_registry
from codepulse.tui.app import CodePulseApp
from codepulse.tui.rewind import RewindScreen
from codepulse.tui.select import ProviderSelectScreen
from codepulse.tui.teams import TeamsScreen
from codepulse.tui.tasks import build_task_notification, consume_task_done
from codepulse.tui.worktree_adapter import WorktreeAdapter
from codepulse.worktree import ExitAction


def _providers(*names):
    return [ProviderConfig(name, "openai", "unused", f"model-{name}") for name in names]


def _labels(screen):
    options = screen.query_one(OptionList)
    return [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]


# ── select.py：多 provider 启动选择屏 ──────────────────────────

def test_provider_select_lists_every_provider_and_returns_the_chosen_index():
    async def check():
        app = App()
        picked = []
        async with app.run_test() as pilot:
            app.push_screen(ProviderSelectScreen(_providers("one", "two", "three")), picked.append)
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ProviderSelectScreen)
            assert _labels(screen) == ["model-one", "model-two", "model-three"]
            await pilot.press("down", "enter")          # 第二个
            await pilot.pause()
        return picked

    assert asyncio.run(check()) == [1]


def test_provider_select_enter_on_the_first_option_picks_zero():
    async def check():
        app = App()
        picked = []
        async with app.run_test() as pilot:
            app.push_screen(ProviderSelectScreen(_providers("one", "two")), picked.append)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
        return picked

    assert asyncio.run(check()) == [0]


def test_provider_select_treats_a_missing_option_id_as_cancel():
    """option_id 为 None 时代表取消；有 id 时按序号返回。"""

    class Probe(ProviderSelectScreen):
        def __init__(self, providers):
            super().__init__(providers)
            self.dismissed = []

        def dismiss(self, result=None):        # 不真的推屏，只记录出口
            self.dismissed.append(result)

    probe = Probe(_providers("one"))
    probe.on_option_list_option_selected(SimpleNamespace(option_id=None))
    probe.on_option_list_option_selected(SimpleNamespace(option_id="1"))
    assert probe.dismissed == [None, 1]


def test_provider_select_without_providers_shows_how_to_configure_and_escape_exits():
    """空列表也要有出路：提示怎么配置，Esc 能退出——不能晾成一个"卡死"的空面板。"""

    async def check():
        app = App()
        picked = []
        async with app.run_test() as pilot:
            app.push_screen(ProviderSelectScreen([]), picked.append)
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ProviderSelectScreen)
            texts = " ".join(str(static.render()) for static in screen.query(Static))
            assert "尚未配置任何 provider" in texts
            assert "config.yaml" in texts
            await pilot.press("escape")
            await pilot.pause()
        return picked

    assert asyncio.run(check()) == [None]


# ── teams.py：团队面板必须能被 Esc 关掉 ─────────────────────────

def test_teams_screen_escape_closes_the_screen():
    """回归：TeamsScreen 缺 action_cancel 时，主应用的 priority Esc 委派会
    把按键整个吞掉，用户被困在琥珀色面板里。Esc 必须能关掉它。"""

    async def check():
        app = App()
        async with app.run_test() as pilot:
            app.push_screen(TeamsScreen(manager=None))
            await pilot.pause()
            assert isinstance(app.screen, TeamsScreen)
            # 契约：主应用 action_cancel_turn 只会调 screen.action_cancel，
            # 这个动作缺失 = Esc 被吞。
            assert callable(getattr(TeamsScreen, "action_cancel", None))
            await pilot.press("escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1, "Esc 之后团队面板应当已关闭"

    asyncio.run(check())


def test_teams_screen_lists_placeholder_when_there_are_no_members():
    async def check():
        app = App()
        async with app.run_test() as pilot:
            app.push_screen(TeamsScreen(manager=None))
            await pilot.pause()
            labels = _labels(app.screen)
            assert labels == ["当前没有队员；让 Agent 创建团队并派发任务。"]

    asyncio.run(check())


# ── rewind.py：两步回滚选单 ────────────────────────────────────

def _snapshot(label):
    return SimpleNamespace(label=label)


def test_rewind_screen_returns_checkpoint_and_scope():
    async def check():
        app = App()
        picked = []
        async with app.run_test() as pilot:
            app.push_screen(RewindScreen([_snapshot("第一轮"), _snapshot("第二轮")]), picked.append)
            await pilot.pause()
            screen = app.screen
            assert _labels(screen) == ["1. 第一轮", "2. 第二轮"]

            # 第一次选择：记下检查点，把选项换成"恢复范围"
            await pilot.press("down", "enter")
            await pilot.pause()
            assert screen.selected == 1
            assert "选择恢复范围" in str(screen.query_one("#rewind-title", Static).content)
            assert _labels(screen) == ["恢复代码和对话", "仅恢复对话", "仅恢复代码", "取消"]

            # 第二次选择：第 3 项 = 仅恢复代码
            await pilot.press("down", "down", "enter")
            await pilot.pause()
        return picked

    assert asyncio.run(check()) == [(1, "code")]


def test_rewind_screen_cancel_option_and_escape_both_yield_none():
    async def dismiss_with(*keys):
        app = App()
        picked = []
        async with app.run_test() as pilot:
            app.push_screen(RewindScreen([_snapshot("唯一")]), picked.append)
            await pilot.pause()
            for key in keys:
                await pilot.press(key)
                await pilot.pause()
        return picked

    assert asyncio.run(dismiss_with("enter", "down", "down", "down", "enter")) == [None]
    assert asyncio.run(dismiss_with("escape")) == [None]


def test_rewind_screen_maps_every_scope_in_order():
    """三个 scope 的顺序不能错：both / conversation / code。"""
    async def pick(index):
        app = App()
        picked = []
        async with app.run_test() as pilot:
            app.push_screen(RewindScreen([_snapshot("唯一")]), picked.append)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            for _ in range(index):
                await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
        return picked

    assert asyncio.run(pick(0)) == [(0, "both")]
    assert asyncio.run(pick(1)) == [(0, "conversation")]
    assert asyncio.run(pick(2)) == [(0, "code")]


# ── /rewind 端到端：P1-1 崩溃点 ────────────────────────────────

class FakeProvider:
    def __init__(self, config):
        self.name = config.name
        self.model = config.model
        self.context_window = 10000


def _tui_app(monkeypatch, tmp_path):
    monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
    app = CodePulseApp(
        _providers("one"),
        registry=new_default_registry(tmp_path),
        preferences_path=str(tmp_path / "settings.yaml"),
    )
    app.cwd = str(tmp_path)
    return app


def test_slash_rewind_without_checkpoints_says_so(monkeypatch, tmp_path):
    async def check():
        app = _tui_app(monkeypatch, tmp_path)
        async with app.run_test(size=(90, 28)) as pilot:
            assert not app.file_history.snapshots
            app.query_one("#input").text = "/rewind"
            await pilot.press("enter")
            await pilot.pause()
            assert "没有可回滚的检查点" in app.export_screenshot()

    asyncio.run(check())


def test_slash_rewind_restores_code_only(monkeypatch, tmp_path):
    """真跑一遍 /rewind → 选「仅恢复代码」：文件回到检查点，界面不崩。"""
    note = tmp_path / "note.txt"
    note.write_text("原始内容\n", encoding="utf-8")

    async def check():
        app = _tui_app(monkeypatch, tmp_path)

        async with app.run_test(size=(90, 28)) as pilot:
            # 造一个检查点：先记录基线，再改文件
            app.file_history.track_edit("note.txt")
            app.file_history.make_snapshot(app.conversation.messages(), "改一下 note.txt")
            note.write_text("改后内容\n", encoding="utf-8")
            assert app.file_history.snapshots

            app.query_one("#input").text = "/rewind"
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, RewindScreen)

            await pilot.press("enter")                 # 选中第一个检查点
            await pilot.pause()
            await pilot.press("down", "down")          # 仅恢复代码
            await pilot.press("enter")
            # 文件写回早于后台任务结束，等终端显示完成提示再检查结果。
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 5
            while True:
                await pilot.pause()
                screen = app.export_screenshot()
                if "已回滚到检查点" in screen or loop.time() >= deadline:
                    break

            assert note.read_text(encoding="utf-8") == "原始内容\n"
            assert "已回滚到检查点" in screen

    asyncio.run(check())


# ── tasks.py：后台任务 → reminder ──────────────────────────────

def test_task_notification_covers_every_terminal_state():
    completed = BackgroundTask(id="t1", name="扫描", sub_agent=None, conv=None, task="扫描依赖")
    completed.status = Status.COMPLETED
    completed.result = "没有发现问题"
    text = build_task_notification(completed)
    assert text.startswith("<task-notification>")
    assert 'Task t1 (name="扫描")' in text
    assert "Result: 没有发现问题" in text
    assert text.endswith("</task-notification>")

    empty = BackgroundTask(id="t2", name="", sub_agent=None, conv=None, task="x")
    empty.status = Status.COMPLETED
    empty.result = ""
    text = build_task_notification(empty)
    assert "Task t2:" in text                      # 无名不带 name= 后缀
    assert "（子 Agent 没有返回文本）" in text

    failed = BackgroundTask(id="t3", name="跑测试", sub_agent=None, conv=None, task="x")
    failed.status = Status.FAILED
    failed.err = ValueError("boom")
    assert "ValueError: boom" in build_task_notification(failed)

    cancelled = BackgroundTask(id="t4", name="长任务", sub_agent=None, conv=None, task="x")
    cancelled.status = Status.CANCELLED
    assert "（任务已取消）" in build_task_notification(cancelled)


def test_consume_task_done_turns_results_into_reminders():
    """完成的后台任务进 reminder 队列；team: 前缀的交给 mailbox，不重复投递。"""
    class Manager:
        """只实现 consume_task_done 用到的那两个方法；队列是 asyncio.Queue。"""

        def __init__(self):
            self.q = asyncio.Queue()
            self.tasks = {}

        def subscribe_done(self):
            return self.q

        def get(self, task_id):
            return self.tasks.get(task_id)

    delivered = []

    async def check():
        manager = Manager()
        done = BackgroundTask(id="t1", name="扫描", sub_agent=None, conv=None, task="x")
        done.status = Status.COMPLETED
        done.result = "完成"
        team = BackgroundTask(id="t2", name="team:lead", sub_agent=None, conv=None, task="x")
        team.status = Status.COMPLETED
        team.result = "队内结果"
        manager.tasks.update({"t1": done, "t2": team})
        app = SimpleNamespace(
            task_mgr=manager,
            context_runtime=SimpleNamespace(
                append_reminders=lambda items: delivered.append(list(items))
            ),
        )

        consumer = asyncio.create_task(consume_task_done(app))
        await asyncio.sleep(0)
        manager.q.put_nowait("missing")     # 已被清掉的任务：静默跳过
        manager.q.put_nowait("t1")
        manager.q.put_nowait("t2")
        for _ in range(100):                # 消费者是常驻协程：投递到位就收工
            await asyncio.sleep(0)
            if delivered:
                break
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)

    asyncio.run(check())
    assert len(delivered) == 1
    assert len(delivered[0]) == 1
    assert delivered[0][0].startswith("<task-notification>")
    assert "完成" in delivered[0][0]
    assert "队内结果" not in delivered[0][0]


def test_consume_task_done_is_a_noop_without_a_task_manager():
    async def check():
        await consume_task_done(SimpleNamespace())   # 没有 task_mgr 直接返回，不挂死
    asyncio.run(check())


# ── worktree_adapter.py：命令层窄接口 ──────────────────────────

class FakeManager:
    def __init__(self):
        self.worktrees = {
            "alpha": SimpleNamespace(name="alpha", path="/repo/.wt/alpha", branch="wt/alpha", manual=True),
            "beta": SimpleNamespace(name="beta", path="/repo/.wt/beta", branch="wt/beta", manual=False),
        }
        self.session = None
        self.calls = []

    async def create(self, name, ref, manual=False):
        self.calls.append(("create", name, ref, manual))
        created = SimpleNamespace(name=name, path=f"/repo/.wt/{name}", branch=f"wt/{name}", manual=manual)
        self.worktrees[name] = created
        return created

    def list(self):
        return list(self.worktrees.values())

    def current_session(self):
        return self.session

    async def enter(self, name):
        self.calls.append(("enter", name))
        self.session = SimpleNamespace(worktree_path=self.worktrees[name].path, worktree_name=name)
        return self.session

    async def exit(self, name, action, options):
        self.calls.append(("exit", name, action, options))
        self.session = None
        return SimpleNamespace(removed=action is ExitAction.REMOVE)

    async def remove(self, name, options):
        self.calls.append(("remove", name, options))
        self.worktrees.pop(name, None)


def test_worktree_adapter_lists_with_active_flag():
    manager = FakeManager()
    adapter = WorktreeAdapter(manager, lambda _cwd: None)
    summaries = adapter.list()
    assert [s.name for s in summaries] == ["alpha", "beta"]
    assert not any(s.active for s in summaries)

    asyncio.run(adapter.enter("alpha"))
    assert manager.calls[-1] == ("enter", "alpha")
    assert [s.active for s in adapter.list()] == [True, False]


def test_worktree_adapter_syncs_active_cwd_on_enter_and_exit():
    manager = FakeManager()
    seen = []
    adapter = WorktreeAdapter(manager, seen.append)

    async def check():
        await adapter.enter("beta")
        assert seen == ["/repo/.wt/beta"]
        removed = await adapter.exit("remove", discard=True)
        assert removed is True
        assert seen[-1] == ""                    # 退出后主 Agent 回到项目根
        assert manager.calls[-1][2] is ExitAction.REMOVE
        assert manager.calls[-1][3].discard_changes is True

    asyncio.run(check())


def test_worktree_adapter_exit_without_session_raises():
    adapter = WorktreeAdapter(FakeManager(), lambda _cwd: None)

    async def check():
        try:
            await adapter.exit("keep", discard=False)
        except ValueError as exc:
            assert "没有进入任何 Worktree" in str(exc)
        else:
            raise AssertionError("没有会话时应当报错")

    asyncio.run(check())


def test_worktree_adapter_create_uses_head_and_marks_manual():
    manager = FakeManager()
    adapter = WorktreeAdapter(manager, lambda _cwd: None)

    async def check():
        path, branch = await adapter.create("gamma")
        assert (path, branch) == ("/repo/.wt/gamma", "wt/gamma")
        assert manager.calls[-1] == ("create", "gamma", "HEAD", True)

    asyncio.run(check())


def test_worktree_adapter_remove_clears_active_cwd_only_when_idle():
    manager = FakeManager()
    seen = []
    adapter = WorktreeAdapter(manager, seen.append)

    async def check():
        await adapter.remove("alpha", discard=True)
        assert seen == [""]                      # 当前没有会话 → 清空 active_cwd
        seen.clear()
        await adapter.enter("beta")
        seen.clear()
        await adapter.remove("alpha", discard=False)
        assert seen == []                        # 还在 beta 里，别把 cwd 抹掉

    asyncio.run(check())
