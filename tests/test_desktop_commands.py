"""Slash commands, usage display, session search and prompt recall on the desktop."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat import desktop_commands
from codepulse.desktop import desktop_glass
from codepulse.agent import Event
from codepulse.compact.manager import CompactEvent
from codepulse.conversation import Conversation
from codepulse.hook.trust import is_trusted, load_trust, rule_fingerprint
from codepulse.prompt import EXECUTE_DIRECTIVE
from codepulse.sessions import new_session_id, save_session
from codepulse.tool import new_default_registry


class IdleThread:
    """Same stub the existing desktop tests use: never runs the worker."""

    def __init__(self, *, target, daemon, **kwargs):
        self.target = target

    def start(self):
        pass


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model"),
                 SimpleNamespace(name="other", model="other-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    # 用户级技能目录指向空目录：测试机装了额外技能时会把提示词目录预算吃满，
    # 字母序靠后的内置技能被 render 截断，断言随机器漂移。
    monkeypatch.setattr("codepulse.skills.catalog.Path.home", lambda: tmp_path / "home")
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.show()
    qapp.processEvents()
    QTest.qWait(60)
    yield client
    client.close()
    client.deleteLater()
    # 立刻冲刷延迟删除，避免窗口在后续用例里被异步析构（偶发崩溃）。
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def run(window, text):
    """Run one command on this thread and apply its queued intents."""
    desktop_commands.run_command(text, window.command_registry, window.command_ui)
    assert wait_until(window, lambda: window.messages.empty())


def transcript(window):
    return window.transcript.toPlainText()


def wait_until(window, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        window._drain()
        if predicate():
            return True
        time.sleep(.01)
    return False


def saved_session(window, title, question):
    conversation = Conversation()
    conversation.add_user(question)
    session_id = new_session_id()
    save_session(str(window.project), session_id, conversation, title=title)
    return session_id


# ── 斜杠命令 ──────────────────────────────────────────────────

def test_slash_input_runs_a_command_instead_of_the_model(window):
    started = []
    window._run_turn = lambda: started.append("turn")
    window.input.setPlainText("/help")
    window.send()
    assert wait_until(window, lambda: "/status" in transcript(window))
    assert started == []
    assert window.conversation.history == []
    assert window.input.toPlainText() == ""


def test_unknown_command_reports_without_consuming_a_turn(window):
    run(window, "/nope")
    assert "未知命令" in transcript(window)
    assert window.conversation.history == []


def test_command_rejects_unexpected_arguments(window):
    run(window, "/session 多余参数")
    assert "不接受参数" in transcript(window)


def test_status_command_reports_mode_usage_and_directory(window):
    window.total_input_tokens = 1200
    window.total_output_tokens = 340
    run(window, "/status")
    output = transcript(window)
    assert "Tokens" in output
    assert "1,200" in output and "340" in output
    assert "Test-Model" in output
    assert str(window.project) in output


def test_permission_command_switches_the_selector(window, monkeypatch):
    gate = "codepulse.desktop.chat.desktop_full_access.confirm_access_change"
    window.confirm_full_access = True
    monkeypatch.setattr(gate, lambda *_a, **_kw: False)
    run(window, "/permission mode bypassPermissions")
    assert window.permission_mode == window.permission_menu.currentData() == "default"
    monkeypatch.setattr(gate, lambda *_a, **_kw: True)
    run(window, "/permission mode bypassPermissions")
    assert window.permission_mode == "bypassPermissions"
    assert window.permission_menu.currentData() == "bypassPermissions"
    run(window, "/permission")
    assert "bypassPermissions" in transcript(window)
    run(window, "/permission reload")
    assert "重新读取权限规则" in transcript(window)


def test_plan_and_do_commands_drive_the_lifecycle(window):
    started = []
    window._run_turn = lambda: started.append("turn")
    run(window, "/plan")
    assert window.plan_mode is True
    assert window.plan_badge.isVisible()
    assert not window.permission_menu.isEnabled()
    run(window, "/do")
    assert window.plan_mode is False
    assert window.permission_mode == "default"
    assert window.conversation.history[0].content == EXECUTE_DIRECTIVE
    assert wait_until(window, lambda: started == ["turn"])
    window.busy = False


def test_do_without_plan_is_refused(window):
    run(window, "/do")
    assert "当前不在规划模式" in transcript(window)
    assert window.conversation.history == []


def test_clear_command_starts_a_new_session(window):
    window.conversation.add_user("旧内容")
    window.conversation.add_assistant("旧回复")
    window.session_id = new_session_id()
    run(window, "/clear")
    assert window.conversation.history == []
    assert window.session_id is None
    assert window.showing_chat is False
    assert not window.status_toast.isVisible()
    assert "已开始新会话" in window.status.text()


def test_teams_command_opens_the_team_window(window):
    """`/teams` 曾经只会回一句"终端版独占"的占位提示，现在真的开团队窗口。

    窗口是非模态的：`exec()` 会嵌一层事件循环，把后面的命令和测试一起卡住。
    """
    from PySide6.QtWidgets import QLabel

    run(window, "/teams")
    QApplication.processEvents()
    dialog = getattr(window, "teams_dialog", None)
    assert dialog is not None
    assert dialog.isVisible()
    assert "Agent Teams" in [item.text() for item in dialog.findChildren(QLabel)]
    # 开窗不产生对话历史，也不吃用户输入。
    assert window.conversation.history == []
    dialog.reject()
    QApplication.processEvents()
    assert window.teams_dialog is None


def test_mcp_command_accepts_add_and_remove(window, tmp_path):
    """`/mcp` 过去只能看不能改；现在能增删，且探测失败也不吞掉配置。"""
    from codepulse.config import load_mcp_servers

    window.mcp_trust_path = tmp_path / "trust.yaml"
    user_config = tmp_path / "no-user-config.yaml"      # 隔离真实 ~/.codepulse/config.yaml

    def output_since(mark):
        return transcript(window)[mark:]

    mark = len(transcript(window))
    run(window, "/mcp add demo not-a-real-binary -e TOKEN=abc")
    assert wait_until(window, lambda: "demo" in output_since(mark))
    servers = load_mcp_servers(window.project, user_config=user_config)
    assert [item.name for item in servers] == ["demo"]
    assert servers[0].command == "not-a-real-binary"
    assert servers[0].env == {"TOKEN": "abc"}
    # 连不上也要留下配置，并明确告诉用户"配置已保留"。
    assert wait_until(window, lambda: "配置已保留" in output_since(mark), timeout=60)
    assert window.mcp_trust_path.exists()               # 指纹落到了隔离路径，而非用户目录

    mark = len(transcript(window))
    run(window, "/mcp")
    assert wait_until(window, lambda: "demo" in output_since(mark))
    assert "未连接" in output_since(mark)

    run(window, "/mcp remove demo")
    assert load_mcp_servers(window.project, user_config=user_config) == []
    assert "移除 demo" in transcript(window)[mark:]


def test_mcp_command_reports_usage_on_bad_input(window, tmp_path):
    window.mcp_trust_path = tmp_path / "trust.yaml"
    mark = len(transcript(window))
    run(window, "/mcp bogus")
    assert "用法" in transcript(window)[mark:]
    mark = len(transcript(window))
    run(window, "/mcp add")
    assert "用法" in transcript(window)[mark:]


# ── Worktree ──────────────────────────────────────────────────

def _git(args, cwd):
    import subprocess

    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


@pytest.fixture
def git_window(qapp, monkeypatch, tmp_path):
    """项目根就是一个真实 git 仓库：Worktree 是 git 的能力，mock 掉就测不到行为。"""
    _git(["init", "-q"], tmp_path)
    _git(["config", "user.email", "tester@example.com"], tmp_path)
    _git(["config", "user.name", "tester"], tmp_path)
    (tmp_path / "main.txt").write_text("main", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-qm", "init"], tmp_path)

    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    # 用户级技能目录指向空目录：测试机装了额外技能时会把提示词目录预算吃满，
    # 字母序靠后的内置技能被 render 截断，断言随机器漂移。
    monkeypatch.setattr("codepulse.skills.catalog.Path.home", lambda: tmp_path / "home")
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def test_worktree_command_drives_the_isolation_lifecycle(git_window):
    """`/worktree` 曾经是"终端版独占"的占位提示；现在是完整生命周期。

    关键是 `enter` 之后主 Agent 的工作目录真的换成副本——不然界面说进了副本，
    工具调用却还写在主仓库上。
    """
    window = git_window
    assert window.worktree_accessor() is not None
    assert window.effective_cwd() == str(window.project)

    run(window, "/worktree create probe")
    assert "Worktree 已创建" in transcript(window)

    mark = len(transcript(window))
    run(window, "/worktree list")
    listing = transcript(window)[mark:]
    assert "probe" in listing and "[manual]" in listing

    run(window, "/worktree enter probe")
    assert window.active_cwd != ""
    assert window.effective_cwd() == window.active_cwd
    assert "已进入 probe" in transcript(window)

    run(window, "/worktree exit --remove")
    assert window.active_cwd == ""
    assert window.effective_cwd() == str(window.project)
    assert "副本已删除" in transcript(window)


def test_worktree_command_explains_itself_outside_a_repo(window):
    """非 git 目录：给出原因，而不是一句"功能未启用"了事。"""
    assert window.worktree_accessor() is None
    run(window, "/worktree list")
    assert "Worktree 功能未启用" in transcript(window)


def test_worktree_command_reports_usage_on_bad_input(git_window):
    mark = len(transcript(git_window))
    run(git_window, "/worktree bogus")
    assert "用法" in transcript(git_window)[mark:]


# ── Skill ─────────────────────────────────────────────────────

def test_skill_command_lists_the_catalog(window):
    run(window, "/skill")
    output = transcript(window)
    assert "/commit" in output and "/review" in output and "/test" in output


def test_skill_slash_commands_are_registered(window):
    for name in ("commit", "review", "test"):
        command = window.command_registry.lookup(name)
        assert command is not None and command.is_skill


def test_skill_tools_join_the_turn_registry(window):
    registry = new_default_registry(window.project)
    window.register_extra_tools(registry)
    assert registry.get("load_skill") is not None
    assert registry.get("install_skill") is not None


def test_system_prompt_lists_the_skill_catalog(window):
    prompt = window._agent_system_prompt(window.providers[0])
    assert "commit" in prompt and "review" in prompt


def test_inline_skill_sends_its_body(window, monkeypatch):
    monkeypatch.setattr(desktop_glass.threading, "Thread", IdleThread)
    run(window, "/commit")
    assert window.conversation.history
    assert "git" in window.conversation.history[0].content.lower()


# ── 子 Agent 与后台任务 ───────────────────────────────────────

def test_agents_command_lists_builtin_roles(window):
    run(window, "/agents")
    output = transcript(window)
    assert "Explore" in output and "general-purpose" in output


def test_agent_and_task_tools_join_the_turn_registry(window):
    registry = new_default_registry(window.project)
    window.register_extra_tools(registry)
    for name in ("Agent", "TaskList", "TaskGet", "TaskStop", "SendMessage"):
        assert registry.get(name) is not None, name


def test_agent_tool_description_lists_the_roles(window):
    registry = new_default_registry(window.project)
    window.register_extra_tools(registry)
    assert "Explore" in registry.get("Agent").description


def test_tasks_command_reports_no_tasks_yet(window):
    run(window, "/tasks")
    assert transcript(window).strip()


def test_turns_reuse_http_connection_without_sharing_generation_state(window, monkeypatch):
    from codepulse.reasoning import output_budget
    from codepulse.desktop.shell import desktop_loop
    from codepulse.config import ProviderConfig
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider
    created = []
    seen = []
    def provider_factory(cfg):
        provider = OpenAICompatProvider(cfg)
        created.append(provider)
        async def stream(request):
            seen.append((provider._client._client, provider._max_output_tokens, request.output_contract is not None))
            yield TextDelta('{"suffix":""}' if request.output_contract is not None else
                            'offline reply. If you need more, let me know.')
            yield StreamEnd()
        provider.stream = stream
        return provider
    monkeypatch.setattr(desktop_loop, 'new_provider', provider_factory)
    window.providers = [ProviderConfig('offline', 'openai-compat', 'offline-key', 'offline-model')]
    window.provider_index = 0
    window.capability_mode = 'fast'
    window.conversation.add_user('first')
    window._run_turn()
    window.capability_mode = 'balanced'
    window.conversation.add_user('second')
    window._run_turn()
    main = [item for item in seen if not item[2]]
    reviews = [item for item in seen if item[2]]
    assert len(main) == 2 and main[0][0] is main[1][0]
    assert created[0] is not created[2]
    assert main[0][1] == 1024
    assert main[1][1] == output_budget(window.providers[0]) > main[0][1]
    assert len(reviews) == 2 and all(item[1] == 1024 for item in reviews)


def test_subagent_host_needs_a_running_turn(window):
    assert window._subagent_host() is None
    window.live_provider = object()
    window.live_registry = new_default_registry(window.project)
    window.live_permission = None
    host = window._subagent_host()
    assert host is not None
    assert host.cwd == str(window.project)
    assert "commit" in host.system_prompt


# ── 偏好记忆 ────────────────────────────────────────

def test_preferences_restore_model_and_permission(window):
    from codepulse.preferences import Preferences

    window.preferences = Preferences(
        provider_index=1,
        show_usage=False,
        max_iterations=7,
        show_elapsed=False,
        enabled_tools=("read", "run"),
        permission_mode="acceptEdits",
    )
    window._restore_preferences()
    assert window.provider_index == 1
    # An explicit in-session selection is distinct from an untrusted project setting.
    assert window.permission_mode == "acceptEdits"
    assert window.permission_menu.currentData() == "acceptEdits"
    assert window.max_iterations == 200
    assert window.enabled_tools == {"read", "run"}
    assert window.show_usage is False


def test_settings_loader_clamps_bad_values(tmp_path):
    from codepulse.desktop.shell import desktop_panels
    from codepulse.runtime_policy import MAX_AGENT_ITERATIONS

    (tmp_path / ".codepulse").mkdir()
    (tmp_path / ".codepulse" / "settings.yaml").write_text(
        "version: 2\nprovider_index: 99\npermission_mode: nonsense\nmax_iterations: 99999\nenabled_tools: [bogus]\n",
        encoding="utf-8",
    )
    preferences = desktop_panels.load_window_preferences(tmp_path, 2)
    assert preferences.provider_index == 0
    assert preferences.permission_mode == "default"
    assert preferences.max_iterations == MAX_AGENT_ITERATIONS
    assert preferences.enabled_tools == ()


def test_saved_execution_knobs_are_ignored_in_application_profile(tmp_path):
    from PySide6.QtCore import QSettings
    from codepulse.desktop.shell import desktop_panels
    from codepulse.runtime_policy import MAX_AGENT_ITERATIONS

    settings = QSettings(str(tmp_path / "migrate.ini"), QSettings.Format.IniFormat)
    settings.setValue("preferences/max_iterations", 25)
    settings.setValue("preferences/auto_expand_artifacts", False)
    settings.setValue("preferences/theme", "dark")
    settings.sync()
    for _ in range(2):
        preferences = desktop_panels.load_window_preferences(tmp_path, 1, settings=settings)
        assert preferences.max_iterations == MAX_AGENT_ITERATIONS
        assert preferences.auto_expand_artifacts is True
        assert preferences.theme == "dark"
        settings.setValue("preferences/max_iterations", 99999)
        settings.sync()


def test_worker_loop_is_shared_and_survives_a_turn(window):
    loop = window.worker_loop()
    assert window.worker_loop() is loop

    async def noop():
        return "done"

    assert window._submit_worker(noop()) == "done"
    assert not loop.is_closed()
    assert window.worker_loop() is loop


def test_background_task_notification_reaches_reminders(window):
    from codepulse.task import BackgroundTask, Status

    manager = window.task_manager
    task = BackgroundTask(id="task-1", name="demo", sub_agent=None,
                          conv=Conversation(), task="检查代码")
    task.status = Status.COMPLETED
    task.result = "后台结果文本"
    manager._tasks["task-1"] = task
    window.worker_loop().call_soon_threadsafe(manager._publish, "task-1")

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        QApplication.processEvents()
        window._drain()
        if any("task-notification" in text for text in window.context_runtime.pending_reminders):
            break
        time.sleep(0.02)
    reminders = window.context_runtime.pending_reminders
    assert any("后台结果文本" in text for text in reminders)
    assert "后台任务" in transcript(window) or "后台任务" in window.status.text()


def test_task_notification_text_matches_the_terminal_format(window):
    from codepulse.task import BackgroundTask, Status

    task = BackgroundTask(id="t9", name="审计", sub_agent=None, conv=Conversation(), task="x")
    task.status = Status.COMPLETED
    task.result = "没有发现问题"
    text = window._task_notification(task)
    assert text.startswith("<task-notification>")
    assert "t9" in text and 'name="审计"' in text and "没有发现问题" in text


def test_fork_skill_result_returns_to_the_conversation(window):
    from codepulse.llm import StreamEnd, TextDelta

    class FakeProvider:
        name = model = "offline-test"

        async def stream(self, request):
            yield TextDelta("审查完成：没有发现问题。")
            yield StreamEnd()

    window.skill_executor._provider_factory = lambda config: FakeProvider()
    window.conversation.add_user("检查一下代码")
    run(window, "/review")
    window._drain()
    assert any("审查完成" in message.content for message in window.conversation.history)
    assert not window._input_locked


def test_commands_are_blocked_while_the_model_is_busy(window):
    window.busy = True
    try:
        run(window, "/clear")
    finally:
        window.busy = False
    assert "请等待当前任务完成" in transcript(window)


def test_local_query_still_works_while_busy(window):
    window.busy = True
    try:
        run(window, "/status")
    finally:
        window.busy = False
    assert "Tokens" in transcript(window)


def test_mcp_command_lists_configured_servers(window, monkeypatch):
    monkeypatch.setattr(
        desktop_glass,
        "configured_mcp_servers",
        lambda _project: [("weather", "stdio", ".venv/Scripts/python.exe mcp_servers/weather_server.py")],
    )
    window.mcp_summary = [("weather", "已连接 · 1 个工具")]
    run(window, "/mcp")
    output = transcript(window)
    assert "weather" in output and "已连接 · 1 个工具" in output


def test_settings_command_opens_the_window(window):
    run(window, "/settings")
    QApplication.processEvents()   # the window is deferred to the next loop turn
    assert window._settings_dialog is not None
    window._settings_dialog.close()
    QApplication.processEvents()
    assert window._settings_dialog is None


# ── 补全与输入历史 ────────────────────────────────────────────

def test_slash_completion_hint_and_tab(window):
    window.input.setPlainText("/comp")
    window._input_changed()
    assert "/compact" in window.status.text()
    QTest.keyClick(window.input, Qt.Key.Key_Tab)
    assert window.input.toPlainText() == "/compact "
    window.input.setPlainText("")
    window._input_changed()
    assert not window.status.text().startswith("命令：")


def test_prompt_history_recall_and_draft_restore(window, monkeypatch):
    monkeypatch.setattr(desktop_glass.threading, "Thread", IdleThread)
    window.input.setPlainText("第一个问题")
    window.send()
    window.input.setPlainText("未发送的草稿")
    QTest.keyClick(window.input, Qt.Key.Key_Up)
    assert window.input.toPlainText() == "第一个问题"
    QTest.keyClick(window.input, Qt.Key.Key_Down)
    assert window.input.toPlainText() == "未发送的草稿"


# ── 用量与压缩 ────────────────────────────────────────────────

def test_model_usage_reaches_the_status_line(window):
    window.messages.put(("event", Event(input_tokens=1200, output_tokens=340, cache_read=800)))
    window._drain()
    text = window.status.text()
    assert "输入 1,200" in text and "输出 340" in text and "缓存读 800" in text


def test_context_compaction_is_visible(window):
    window.messages.put(("event", Event(compact=CompactEvent("auto", "before", 12000))))
    window._drain()
    assert "压缩上下文" in window.status.text()
    window.messages.put(("event", Event(compact=CompactEvent("auto", "after", 12000, 3000))))
    window._drain()
    assert "12,000 → 3,000" in window.status.text()
    window.messages.put(("event", Event(compact=CompactEvent("auto", "failed", 12000, error="摘要失败"))))
    window._drain()
    assert "压缩失败：摘要失败" in transcript(window)


def test_manual_compact_failure_does_not_corrupt_previous_reply(window):
    from codepulse.desktop import desktop_events as events

    row = window._start_message("assistant")
    row.append("上一轮正常完成的回复。")
    row.stream.finish()
    row.stream.flush()
    window.messages.put(
        events.ModelEvent(Event(compact=CompactEvent("manual", "failed", 12000, error="没有可压缩的更早历史")))
    )
    window._drain()
    assert not hasattr(row, "failure_card")
    assert "手动压缩失败：没有可压缩的更早历史" in transcript(window)


# ── 会话恢复 ─────────────────────────────────────────────────

def test_resume_command_opens_a_saved_session(window):
    session_id = saved_session(window, "历史会话", "历史问题")
    window._refresh_sessions()
    run(window, f"/resume {session_id}")
    assert window.session_id == session_id
    assert window.conversation.history[0].content == "历史问题"


def test_resume_with_unknown_id_reports(window):
    run(window, "/resume 20260101-010101-ffff")
    assert "无法打开会话" in window.status.text() or "无法打开会话" in transcript(window)


# ── 运行时装配（记忆 / 指令 / Hook / 检查点）──────────────────

def test_turn_binds_runtime_session_and_takes_a_checkpoint(window, monkeypatch):
    monkeypatch.setattr(window, "_launch_turn", lambda: setattr(window, "busy", True))
    window.input.setPlainText("第一轮")
    window.send()
    assert window.session_id == window.context_runtime.session_id
    assert len(window.file_history.snapshots) == 0
    asyncio.run(window.session_controller.flush_checkpoints())
    assert len(window.file_history.snapshots) == 1
    window.busy = False
    window.input.setPlainText("第二轮")
    window.send()
    asyncio.run(window.session_controller.flush_checkpoints())
    assert len(window.file_history.snapshots) == 2


def test_resuming_a_session_rebinds_the_runtime(window):
    session_id = saved_session(window, "历史会话", "历史问题")
    run(window, f"/resume {session_id}")
    assert window.context_runtime.session_id == session_id
    assert window.file_history.directory.parent.name == session_id


def test_system_prompt_carries_project_instructions(window, tmp_path):
    from codepulse.memory import context_trust

    instruction = "项目约定：导出文件放入 weather_report_v1 目录。"
    (tmp_path / "CODEPULSE.md").write_text(instruction, encoding="utf-8")
    window._reset_session_resources()
    assert "weather_report_v1" not in window._agent_system_prompt(window.providers[0])
    manager = window.memory_manager
    context_trust.accept(manager, context_trust.review(manager))
    prompt = window._agent_system_prompt(window.providers[0])
    assert "项目与用户指令" in prompt
    assert instruction in prompt
    (tmp_path / "CODEPULSE.md").write_text(instruction.replace("_v1", "_v2"), encoding="utf-8")
    assert "weather_report_v2" not in window._agent_system_prompt(window.providers[0])


def _install_project_hooks(window, tmp_path):
    """写一条项目级 shell hook，并用窗口自己的加载器装进信任门流程。

    信任库指到 tmp_path，避免污染真实的 ~/.codepulse/hook_trust.yaml。
    """
    (tmp_path / ".codepulse").mkdir(exist_ok=True)
    (tmp_path / ".codepulse" / "hooks.yaml").write_text(
        "hooks:\n  - name: 记录工具\n    event: PostToolUse\n"
        "    action:\n      type: shell\n      command: echo done\n",
        encoding="utf-8",
    )
    window.hook_trust_path = tmp_path / ".codepulse" / "hook_trust.yaml"
    window.hook_engine, window.pending_hook_rules = window._load_session_hooks()
    return window.pending_hook_rules


def test_hooks_command_lists_project_rules(window, tmp_path):
    pending = _install_project_hooks(window, tmp_path)
    # 信任门：shell 动作来自项目配置，确认前不进引擎、只进未确认区。
    assert [rule.name for rule in pending] == ["记录工具"]
    assert [rule.name for rule in window.hook_engine.rules] == []
    run(window, "/hooks")
    assert "记录工具" in transcript(window)
    assert "未确认" in transcript(window)
    assert "将执行命令：echo done" in transcript(window)


def test_hooks_allow_rejects_changed_command_before_success(window, tmp_path):
    _install_project_hooks(window, tmp_path)
    config = tmp_path / ".codepulse" / "hooks.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("echo done", "echo changed"),
                      encoding="utf-8")
    run(window, "/hooks allow 记录工具")
    assert "已确认并激活" not in transcript(window)
    assert "重新查看 /hooks" in transcript(window)
    assert not window.hook_trust_path.exists()
    assert not window.hook_engine.rules
    assert window.pending_hook_rules[0].action.shell.command == "echo changed"


def test_queued_hook_confirmation_rejects_new_pending_rule(window, tmp_path, monkeypatch):
    from codepulse.desktop.chat.desktop_commands import DesktopCommandUI

    _install_project_hooks(window, tmp_path)
    ui = DesktopCommandUI(window)
    intents = []
    monkeypatch.setattr(ui, "extension", lambda name, args: intents.append(args))
    assert ui.allow_hook("记录工具") == ""
    config = tmp_path / ".codepulse" / "hooks.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("echo done", "echo changed"),
                      encoding="utf-8")
    window.hook_engine, window.pending_hook_rules = window._load_session_hooks()
    window._hooks_allow_command(intents[0])
    assert "重新查看 /hooks" in transcript(window)
    assert not window.hook_trust_path.exists()
    assert not window.hook_engine.rules


def test_hooks_allow_activates_project_rule(window, tmp_path):
    _install_project_hooks(window, tmp_path)
    run(window, "/hooks allow 记录工具")
    # GUI 线程落地：写信任库 → 重载引擎 → 规则转正。
    assert [rule.name for rule in window.hook_engine.rules] == ["记录工具"]
    assert window.pending_hook_rules == []
    assert "已确认并激活 hook「记录工具」" in transcript(window)
    trust = load_trust(window.hook_trust_path)
    assert is_trusted(trust, str(tmp_path.resolve()), "记录工具",
                      rule_fingerprint(window.hook_engine.rules[0]))


def test_compact_command_starts_a_compaction_turn(window):
    started = []
    window._run_compact = lambda provider_cfg: started.append(provider_cfg)
    window.conversation.add_user("需要压缩的历史")
    run(window, "/compact")
    assert wait_until(window, lambda: bool(started))
    assert started[0] is window.providers[window.provider_index]
    assert window.busy is True
    assert "正在压缩" in window.status.text()
    window.busy = False


def test_compact_without_history_is_refused(window):
    run(window, "/compact")
    assert "没有可压缩" in transcript(window)
    assert window.busy is False


def test_rewind_lists_and_restores_checkpoints(window, monkeypatch):
    monkeypatch.setattr(window, "_launch_turn", lambda: setattr(window, "busy", True))
    window.input.setPlainText("第一轮")
    window.send()
    asyncio.run(window.session_controller.flush_checkpoints())
    window.busy = False
    window.input.setPlainText("第二轮")
    window.send()
    asyncio.run(window.session_controller.flush_checkpoints())
    window.busy = False
    run(window, "/rewind")
    assert "第一轮" in transcript(window) and "第二轮" in transcript(window)
    monkeypatch.setattr(window, "_confirm", lambda *args, **kwargs: True)
    run(window, "/rewind 1")
    assert "已回滚到检查点 1" in transcript(window)
    assert window.showing_chat is True
    assert window.transcript.messages[-1].suppress_footer is True
    assert window.transcript.messages[-1].footer.isHidden()

    run(window, "/rewind 0")
    assert transcript(window) == ""
    assert window.showing_chat is False
    assert not window.status_toast.isVisible()
    assert "已回滚到检查点 0" in window.status.text()
    assert window.conversation.history == []
    assert window.session_id is not None
    assert window.chat_title.text() == "新会话"

    window.input.setPlainText("你好")
    window.send()
    window.busy = False
    window._refresh_sessions()
    assert "已回滚到检查点 0" not in transcript(window)
    assert window.chat_title.text() == "你好"
    sidebar_titles = [
        window.sessions_box.item(i).text()
        for i in range(window.sessions_box.count())
        if window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) == window.session_id
    ]
    assert sidebar_titles == ["你好"]


def test_rewind_without_checkpoints_reports(window):
    run(window, "/rewind")
    assert "没有可回滚的检查点" in transcript(window)


# ── 工具服务状态与工具计数 ────────────────────────────────────

def test_turn_records_mcp_status_and_tool_count(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from codepulse.desktop.shell import desktop_loop
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.tool import new_default_registry

    class FakeManager:
        servers = ["weather", "fetch"]
        clients = ["weather"]
        errors = {"fetch": "启动失败"}

        def tools_of(self, name):
            return ["tool"] if name == "weather" else []

    class FakeMCP:
        def __init__(self, *args, **kwargs):
            self.manager = FakeManager()

        async def connect(self):
            return ["tool"]

        async def close(self):
            pass

    class Provider:
        name = model = "offline-test"

        async def stream(self, request):
            yield TextDelta("好的")
            yield StreamEnd()

    monkeypatch.setattr(desktop_loop, "DesktopMCP", FakeMCP)
    monkeypatch.setattr(desktop_loop, "new_provider", lambda cfg: Provider())
    worker = NS(project=tmp_path, providers=[NS(name="test", model="test")], provider_index=0,
                conversation=Conversation(), session_id="mcp-status-test",
                messages=__import__("queue").Queue(), permission_mode="default",
                _ask_permission=lambda request: None,
                _submit_worker=lambda coro: __import__("asyncio").run(coro))
    worker.conversation.add_user("你好")
    desktop_loop.TurnRunner._run_turn(worker)
    status = dict(worker.mcp_summary)
    assert status["weather"].startswith("已连接")
    assert "连接失败" in status["fetch"]
    # The fake connector does not register tools; the real DesktopMCP does
    # (covered by tests/test_desktop_mcp.py), so the count is the builtin set
    # plus the OpenPreview tool that TurnRunner registers for the desktop.
    assert worker.tool_count == len(new_default_registry(tmp_path).definitions()) + 1


# ── Markdown 渲染 ─────────────────────────────────────────────

def test_assistant_markdown_is_rendered(window):
    window._start_message("assistant")
    window._append("**加粗** 与 `代码`\n\n- 列表一\n- 列表二\n\n```python\nprint(1)\nprint(2)\n```")
    body = window.transcript.current.body
    text = body.toPlainText()
    assert "**" not in text and "```" not in text
    assert "加粗" in text and "列表一" in text and "print(2)" in text
    families, weights = [], []
    block = body.document().begin()
    while block.isValid():
        fragment = block.begin()
        while not fragment.atEnd():
            char = fragment.fragment().charFormat()
            families.append(char.font().family())
            weights.append(char.font().weight())
            fragment += 1
        block = block.next()
    assert any("Google Sans Code" in name or "Consolas" in name or name == "monospace" for name in families)
    assert max(weights) >= 700


def test_single_newlines_keep_their_own_lines(window):
    window._start_message("assistant")
    window._append("第一行\n第二行")
    blocks = []
    block = window.transcript.current.body.document().begin()
    while block.isValid():
        blocks.append(block.text())
        block = block.next()
    assert blocks == ["第一行", "第二行"]


def test_command_output_and_notices_stay_literal(window):
    window._command_output("**原样**  `命令`")
    text = window.transcript.current.body.toPlainText()
    assert "**原样**" in text and "`命令`" in text
    window._notice("**提示**")
    assert "**提示**" in window.status.text()
    assert window.transcript.current.body.toPlainText() == text


def test_user_messages_are_not_markdown_rendered(window):
    window._start_message("user", "**用户原文**")
    text = window.transcript.current.body.toPlainText()
    assert "**用户原文**" in text


def test_markdown_streams_across_deltas(window):
    window._start_message("assistant")
    for delta in ("**加", "粗** 与 ", "`代", "码`", "\n\n- 项"):
        window._append(delta)
    body = window.transcript.current.body
    assert body.toPlainText() == "加粗 与 代码\n项"
    weights, families = [], []
    block = body.document().begin()
    while block.isValid():
        fragment = block.begin()
        while not fragment.atEnd():
            char = fragment.fragment().charFormat()
            weights.append(char.font().weight())
            families.append(char.font().family())
            fragment += 1
        block = block.next()
    assert max(weights) >= 700
    assert any("Google Sans Code" in name or "Consolas" in name or name == "monospace" for name in families)


def test_notice_does_not_replace_the_markdown_reply(window):
    window._start_message("assistant")
    window._append("**第一段**")
    window._notice("工具服务连接失败")
    assert window.transcript.current.literal is False
    text = transcript(window)
    assert "第一段" in text and "工具服务连接失败" in text
    assert "**" not in text


def test_meta_tag_keeps_notice_outside_the_markdown_reply(window):
    window._start_message("assistant")
    window._append("**第一段**")
    row = window.transcript.current
    row.append("\n提示\n", "meta")
    row.append("`第二段`")
    text = row.body.toPlainText()
    assert "第一段" in text and "提示" not in text and "第二段" in text
    assert '提示' in row.activity.toPlainText()
    assert "**" not in text and "`" not in text


def test_doctor_command_prints_self_check_report(window):
    run(window, "/doctor quick")
    assert wait_until(window, lambda: "CodePulse 自检报告" in transcript(window))
    output = transcript(window)
    assert "【运行环境】" in output
    assert "【配置与日志】" in output
    assert "【MCP 工具服务" in output
    run(window, "/doctor invalid-arg")
    assert "用法：/doctor" in transcript(window)


def test_rewind_command_warns_on_external_tools_and_refreshes_workspace(window, monkeypatch):
    from codepulse.llm import Message, ToolUseBlock

    target = window.project / "note.txt"
    target.write_text("before\n", encoding="utf-8")
    window.conversation.add_user("改文件并跑命令")
    window.file_history.make_snapshot(window.conversation.messages(), "before")
    window.file_history.track_edit(str(target))
    target.write_text("after\n", encoding="utf-8")
    window.conversation.history.append(
        Message("assistant", "", tool_uses=[ToolUseBlock("t1", "run", {"command": "echo hi"})])
    )
    prompts = []
    refreshed = []
    monkeypatch.setattr(window, "_confirm", lambda title, detail, accept_text="确认": prompts.append((title, detail)) or True)
    monkeypatch.setattr(window.file_workspace, "refresh", lambda: refreshed.append(True))

    window._rewind_command("0")
    assert prompts and "不在检查点内" in prompts[0][1]
    assert target.read_text(encoding="utf-8") == "before\n"
    assert refreshed == [True]
    assert "命令行 / 外部工具副作用需手动确认" in transcript(window)
