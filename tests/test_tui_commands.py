import asyncio
import json

import pytest
from textual.widgets import Static

from codepulse import sessions
from codepulse.config import ProviderConfig
from codepulse.llm import StreamEnd, TextDelta
from codepulse.memory import MemoryManager
from codepulse.tool import new_default_registry
from codepulse.tui.app import InputArea, CodePulseApp
from codepulse.tui.settings import HelpScreen

from tui_wait import settle


class OfflineProvider:
    name = model = "offline"
    context_window = 100_000

    def __init__(self):
        self.requests = []
        self.release = asyncio.Event()
        self.release.set()

    async def stream(self, request):
        self.requests.append(request)
        await self.release.wait()
        yield TextDelta("审查完成")
        yield StreamEnd(input_tokens=123, output_tokens=17)


def make_app(monkeypatch, tmp_path):
    provider = OfflineProvider()
    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: provider)
    app = CodePulseApp([ProviderConfig("offline", "openai", "unused", "offline")], new_default_registry(tmp_path))
    app.memory_manager = MemoryManager(tmp_path, tmp_path / "isolated-user-memory")
    return app, provider


async def submit(app, pilot, text):
    app.query_one("#input", InputArea).load_text(text)
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()


def test_local_queries_review_persistence_and_clear_recovery(monkeypatch, tmp_path):
    async def check():
        app, provider = make_app(monkeypatch, tmp_path)
        app.memory_manager.project_dir.mkdir(parents=True)
        (app.memory_manager.project_dir / "note.md").write_text("private body", encoding="utf-8")
        # 帮助面板是整块 Static、不滚动：高度要够放下全部命令（含 8 个 Skill）。
        async with app.run_test(size=(120, 46)) as pilot:
            for command in ("/Help", "/status", "/memory", "/permission", "/session", "/unknown", "/session extra"):
                await submit(app, pilot, command)
            assert not provider.requests and not app.conversation.history
            assert app.writer is None
            screenshot = app.export_screenshot()
            assert "Mode" in screenshot and "Directory" in screenshot
            assert "note.md" in screenshot and "private body" not in screenshot
            assert "未知命令" in screenshot
            # Both help surfaces read the active registry.
            app.push_screen(HelpScreen(app.cmd_registry))
            await pilot.pause()
            # 这里断言的是"帮助屏列出了注册表里的命令"。两点要注意：
            # 一是必须等到帮助内容真的排完版（单个 pause() 会在渲染前返回，
            # 截到的还是上一屏），所以走 settle 的条件轮询；
            # 二是要挑注册表里的命令——`review` 不注册（由内置 review Skill 以
            # fork 模式接管，见 command/builtins.py 的同名注释），它在帮助文本里
            # 出现是因为 Skill 那一段，属于另一件事。
            assert await settle(pilot, lambda: "worktree" in app.export_screenshot())
            await pilot.press("escape")
            # /review 是 fork 型 Skill：子 Agent 在隔离上下文里收到 SOP，
            # 主对话只回流一条 assistant 结果消息。
            await submit(app, pilot, "/review")
            for _ in range(10):
                if provider.requests:
                    break
                await pilot.pause()
            assert len(provider.requests) == 1
            assert "代码审查" in provider.requests[0].messages[0].content
            assert app.conversation.history[0].role == "assistant"
            assert app.conversation.history[0].content == "审查完成"
            assert app.total_input_tokens == 123 and app.total_output_tokens == 17
            old_id = app.session_id
            old_writer = app.writer
            rows = [json.loads(line) for line in old_writer.path.read_text(encoding="utf-8").splitlines()]
            assert any("审查完成" in json.dumps(row, ensure_ascii=False) for row in rows)
            app.context_runtime.recovery.record_file("old-file", "old-content")
            app.context_runtime.auto_compact.consecutive_failures = 3
            await submit(app, pilot, "/clear")
            assert old_writer._file.closed
            assert not app.conversation.history and app.turn_count == 0
            assert app.total_input_tokens == app.total_output_tokens == 0
            assert app.input_tokens == app.output_tokens == 0
            assert app.session_id != old_id and app.writer.path.exists()
            assert not app.context_runtime.recovery.recent_files()
            assert app.context_runtime.auto_compact.consecutive_failures == 0
            assert not app.file_history.snapshots
            assert old_id in {meta.session_id for meta in sessions.list_sessions(tmp_path)}
            assert "审查完成" not in app.export_screenshot()
            await submit(app, pilot, "/session")
            assert app.session_id in app.export_screenshot()
            await submit(app, pilot, f"/resume {old_id}")
            assert app.conversation.history[0].content == "审查完成"
            assert len(provider.requests) == 1
    asyncio.run(check())


def test_completion_keyboard_navigation_esc_tab_unknown_and_multiline(monkeypatch, tmp_path):
    async def check():
        app, provider = make_app(monkeypatch, tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            input_area = app.query_one("#input", InputArea)
            input_area.load_text("/")
            await pilot.pause()
            assert app.completion.active and app.query_one("#completion", Static).display
            assert app.query_one("#completion", Static).size.height <= 8
            input_area.load_text("/s")
            await pilot.pause()
            assert [cmd.name for cmd in app.completion.items] == ["schedules", "session", "settings", "skill", "spreadsheets", "status"]
            await pilot.press("down", "down", "down", "down", "down")
            assert app.completion.selected().name == "status"
            assert input_area.text == "/s", "菜单方向键不能切换输入历史"
            await pilot.press("tab")
            await pilot.pause()
            assert not input_area.text and not app.completion.active
            assert await settle(pilot, lambda: "Directory" in app.export_screenshot())
            input_area.load_text("/s")
            await pilot.pause()
            await pilot.press("escape")
            assert not app.completion.active and input_area.text == "/s"
            assert app.focused is input_area
            input_area.load_text("/foobar")
            await pilot.pause()
            await pilot.press("tab")
            assert not app.completion.active and input_area.text == "/foobar"
            await pilot.press("enter")
            await pilot.pause()
            assert await settle(pilot, lambda: "未知命令" in app.export_screenshot())
            input_area.load_text("/help\nextra")
            await pilot.pause()
            assert not app.completion.active
            await pilot.press("enter")
            await pilot.pause()
            assert not provider.requests and not app.conversation.history
            input_area.load_text("/help")
            await pilot.pause()
            input_area.clear()
            await pilot.pause()
            assert not app.completion.active
            # Uppercase aliases and raw argument tails use the dispatcher.
            await submit(app, pilot, "/?")
            assert await settle(pilot, lambda: "review" in app.export_screenshot())
    asyncio.run(check())


def test_busy_local_commands_read_only_and_mutations_rejected(monkeypatch, tmp_path):
    async def check():
        app, provider = make_app(monkeypatch, tmp_path)
        provider.release.clear()
        async with app.run_test(size=(100, 32)) as pilot:
            await submit(app, pilot, "held request")
            task = app.stream_task
            assert task is not None
            # 首轮请求要等 Agent 的 gather_environment（git status 子进程）跑完
            # 才会到达 provider；固定次数的 pause 在这台机器上快不过它。
            assert await settle(pilot, lambda: len(provider.requests) == 1), "首轮请求没有到达 provider"
            original = app.conversation.messages()
            old_id = app.session_id
            for command in ("/help", "/status", "/memory", "/permission", "/session"):
                await submit(app, pilot, command)
            assert len(provider.requests) == 1 and app.conversation.messages() == original
            for command in ("/clear", "/plan", "/review", "/permission mode plan", "/memory rebuild"):
                await submit(app, pilot, command)
            assert app.stream_task is task and app.session_id == old_id
            assert app.permission_engine.mode == "default"
            assert app.conversation.messages() == original
            assert "请等待当前任务完成" in app.export_screenshot()
            provider.release.set()
            assert await settle(pilot, lambda: app.stream_task is None), "这一轮没有收尾"
    asyncio.run(check())


def test_exit_cancels_background_work_and_closes_writer(monkeypatch, tmp_path):
    async def check():
        app, _ = make_app(monkeypatch, tmp_path)
        async def held():
            await asyncio.Event().wait()
        async with app.run_test(size=(100, 30)) as pilot:
            memory_task = asyncio.create_task(held())
            background_task = asyncio.create_task(held())
            app.memory_tasks.add(memory_task)
            app._background_tasks.add(background_task)
            writer = app._ensure_writer()
            await pilot.pause()
            await submit(app, pilot, "/exit")
        assert memory_task.cancelled() and background_task.cancelled()
        assert writer._file.closed
    asyncio.run(check())


def test_unready_model_local_commands_work_prompt_commands_fail_locally(monkeypatch, tmp_path):
    async def check():
        app, provider = make_app(monkeypatch, tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            app.provider = None
            await submit(app, pilot, "/status")
            await submit(app, pilot, "/review")
            assert "模型尚未就绪" in app.export_screenshot()
            assert not provider.requests and not app.conversation.history
    asyncio.run(check())


@pytest.mark.parametrize("compacting", [False, True])
def test_unmount_cancels_active_stream_without_writing_removed_widgets(monkeypatch, tmp_path, caplog, compacting):
    async def check():
        app, provider = make_app(monkeypatch, tmp_path)
        provider.release.clear()
        async with app.run_test(size=(100, 30)) as pilot:
            if compacting:
                # keep_start 保护最近窗口：无可压缩旧前缀时 /compact 秒拒、没有
                # 可取消的任务。补足旧历史让摘要请求真正挂起。
                for prefix, answer in (("历", "史"), ("记", "录"), ("前", "缀")):
                    app.conversation.add_user(f"旧话题 " + prefix * 8000)
                    app.conversation.add_assistant(f"旧回答 " + answer * 8000)
                app.conversation.add_user("summarize this")
                await submit(app, pilot, "/compact")
            else:
                await submit(app, pilot, "held request")
            task, writer = app.stream_task, app.writer
            assert task is not None
            app.exit()
            await pilot.pause()
        assert task.done() and writer._file.closed
        assert not [record for record in caplog.records if record.levelname == "ERROR"]
    asyncio.run(check())


@pytest.mark.parametrize("files", [[], ["MEMORY.md"], ["b.md", "a.md", "MEMORY.md"], ["a.md", "ignore.txt"]])
def test_memory_list_files_sorted_without_index_side_effects(tmp_path, files):
    manager = MemoryManager(tmp_path, tmp_path / "user")
    if files:
        manager.project_dir.mkdir(parents=True)
        for name in files:
            (manager.project_dir / name).write_text("body", encoding="utf-8")
    assert manager.list_files() == (sorted(name for name in files if name.endswith(".md")), [])
    assert not manager.user_dir.exists()
