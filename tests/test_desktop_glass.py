"""Native silver-glass UI and unchanged conversation/tool flows, without network."""
import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt, QTimer
from PySide6.QtGui import (QColor, QContextMenuEvent, QEnterEvent, QPixmap, QTextCursor)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QVBoxLayout

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_loop
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.chat.desktop_chat import ChatLineEdit, TextContextPopup, show_text_context_popup
from codepulse.desktop.theme.desktop_popup import REPLAY_GUARD_MS
from codepulse.desktop.shell.desktop_aether import NavigationButton
from codepulse.conversation import Conversation
from codepulse.hook import DispatchResult, Event as HookEvent
from codepulse.sessions import load_session, save_session
from codepulse.desktop import desktop_events


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model"), SimpleNamespace(name="other", model="other-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    # 指到一个不存在的路径：测试既不读也不写用户真实的 ~/.codepulse/config.yaml。
    client.user_config_path = tmp_path / "user-config.yaml"
    # Rendering tests use temporary, unsaved themes. Resolve pending startup
    # preferences first so the file watcher cannot undo a theme mid-assertion.
    coordinator = client._appearance_controller
    coordinator._timer.stop()
    client.show()
    qapp.processEvents()
    QTest.qWait(80)
    if coordinator._debounce.isActive():
        coordinator._debounce.stop()
        coordinator.refresh()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


@pytest.mark.parametrize('partial', [False, True])
def test_quota_failure_keeps_output_and_process_after_reopening(window, qapp, tmp_path, partial):
    from codepulse.agent import Agent
    from codepulse.llm import TextDelta, ToolCallComplete, StreamEnd
    from codepulse.llm.errors import LLMError
    from codepulse.tool import new_default_registry

    class QuotaProvider:
        name, model, context_window = 'local', 'offline', 200_000
        calls = 0

        async def stream(self, request):
            self.calls += 1
            if self.calls == 1:
                yield TextDelta('已检查项目，准备读取启动配置。')
                yield ToolCallComplete('read-config', 'read', {'path': 'startup.txt'})
                yield StreamEnd(stop_reason='tool_calls')
            else:
                if partial:
                    yield TextDelta('启动命令是 **python main.py**。')
                raise LLMError('Error code: 403 - Free quota exhausted. AllocationQuota.FreeTierOnly')

    (window.project/'startup.txt').write_text('python main.py', encoding='utf-8')
    controller = window.session_controller
    controller.conversation.add_user('帮我启动项目')
    window._render_conversation()
    window._set_chat_mode(True)
    row = window.transcript.start_message('assistant')
    window.transcript.start_activity(time.monotonic())
    provider = QuotaProvider()
    agent = Agent(provider, new_default_registry(window.project), 'system')

    async def run():
        async for event in controller.run(agent):
            window.messages.put(desktop_events.ModelEvent(event))

    asyncio.run(run())
    session_id = window.session_id
    window.busy = True
    window.messages.put(desktop_events.Finished())
    while not window.messages.empty():
        window._drain()
    qapp.processEvents()
    assert not window.busy and row.failure_card.isVisible()
    assert row.activity._outcome == '请求失败'
    assert '额度不足' in row.failure_card.details.text()
    assert row.failure_card.details.isVisible()
    assert not hasattr(row.failure_card, 'progress_label')
    assert '已完成 1 次操作' in row.failure_card.progress_prefix
    assert row.activity.summary_toggle.always_show_chevron
    if partial:
        row.activity.summary_toggle.click()
    assert row.activity.isVisible() and row.activity.process_content.isVisible()
    assert '已检查项目' in row.activity.sealed_text()
    assert row.activity.records['read-config'].state == 'end'
    assert 'python main.py' in row.activity.records['read-config'].output
    assert 'Free quota' not in row.copy_text()
    if partial:
        assert 'python main.py' in row.body.toPlainText()
    _, saved = load_session(str(window.project), session_id)
    assert saved.history[-1].turn_error and saved.history[-1].turn_status == 'failed'

    reopened = desktop_glass.SilverDesktopApp(window.project)
    reopened.user_config_path = tmp_path/'reopened-user-config.yaml'
    try:
        reopened.show()
        qapp.processEvents()
        reopened.conversation_view._request_session_open(
            window.project, session_id, title='quota failure', from_sidebar=False)
        qapp.processEvents()
        restored = reopened.transcript.messages[-1]
        assert restored.activity._outcome == '请求失败'
        assert restored.failure_card.isVisible()
        assert '额度不足' in restored.failure_card.details.text()
        assert restored.failure_card.details.isVisible()
        assert not hasattr(restored.failure_card, 'progress_label')
        assert '已完成 1 次操作' in restored.failure_card.progress_prefix
        assert 'Free quota' not in restored.copy_text()
        if partial:
            restored.activity.summary_toggle.click()
            qapp.processEvents()
        assert restored.activity.isVisible() and restored.activity.process_content.isVisible()
        assert '已检查项目' in restored.activity.sealed_text()
        assert restored.activity.records['read-config'].state == 'end'
        if partial:
            assert 'python main.py' in restored.body.toPlainText()
    finally:
        reopened.close()
        reopened.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def assert_composer_visible(window):
    QApplication.processEvents()
    assert window.composer.isVisible()
    group = window.compose_group.geometry()
    assert group.top() >= 0
    assert group.bottom() < window.stage.height()
    assert group.width() > 400
    assert window.send_button.isVisible()


@pytest.mark.parametrize("width", [940, 1280, 1920])
@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_removed_summary_stays_absent_with_saved_pin(window, width, theme_name):
    window._settings.setValue("summary/pinned", True)
    window._settings.sync()
    reopened = desktop_glass.SilverDesktopApp(window.project)
    reopened.user_config_path = window.user_config_path
    try:
        reopened.resize(width, 820)
        reopened.show()
        reopened.apply_theme(theme_name)
        QApplication.processEvents()
        reopened._layout_stage()
        assert reopened.findChild(desktop_glass.QWidget, "pinnedSummaryRail") is None
        assert reopened.findChild(desktop_glass.QWidget, "pinnedSummaryCard") is None
        assert reopened.findChild(desktop_glass.QWidget, "summaryToggle") is None
        assert reopened.main_stack.width() == reopened.main_panel.width()
        assert_composer_visible(reopened)
    finally:
        reopened.close()
        reopened.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_old_project_events_cannot_finish_or_write_into_the_current_turn(window, tmp_path):
    old_sink = window.messages.bind()
    old_backend = window.project_backend
    other = tmp_path / "second-project"
    other.mkdir()
    window._set_project(other, opened=True)
    assert window.project_backend is not old_backend
    window.busy = True
    old_sink.put(desktop_events.ModelEvent(SimpleNamespace(text="old project's reply")))
    old_sink.put(desktop_events.Finished())
    window._drain()
    assert window.busy
    assert "old project's reply" not in window.transcript.toPlainText()
    window.busy = False
    window._set_project(tmp_path, opened=True)
    assert window.project_backend is old_backend


def test_desktop_continues_a_terminal_log_and_preserves_it_on_reopen(window, monkeypatch):
    from codepulse.llm import Message, TextDelta, StreamEnd
    from codepulse.sessions import Writer
    with Writer(window.project, "terminal-log") as writer:
        writer.append(Message("user", "terminal question"))
        writer.append(Message("assistant", "terminal answer"))
    window._open_session_by_id("terminal-log")

    class Provider:
        name = model = "offline"
        context_window = 100000
        async def stream(self, request):
            assert request.messages[0].content == "terminal question"
            yield TextDelta("desktop answer")
            yield StreamEnd()
    monkeypatch.setattr(desktop_loop, "new_provider", lambda cfg: Provider())
    window.input.setPlainText("desktop question")
    window.send()
    deadline = time.monotonic() + 3
    while window.busy and time.monotonic() < deadline:
        # Release the GIL so the Python worker can finish while pumping Qt.
        time.sleep(.01)
        QApplication.processEvents()
        window._drain()
    assert not window.busy and not window._last_error
    metadata, restored = load_session(str(window.project), "terminal-log")
    assert metadata.model == window.providers[window.provider_index].model
    assert metadata.provider == window.providers[window.provider_index].name
    assert [message.content for message in restored.history] == [
        "terminal question", "terminal answer", "desktop question", "desktop answer"]


def test_scheduled_session_hook_keeps_the_original_project_binding(window, tmp_path):
    old_runtime = window.context_runtime
    calls = []
    class Engine:
        rules = [SimpleNamespace(event=HookEvent.SESSION_END)]
        async def dispatch(self, event, payload):
            await asyncio.sleep(.03)
            calls.append(payload["cwd"])
            return DispatchResult(injected_prompts=["old project reminder"])
    window.hook_engine = Engine()
    window._spawn_hook_chain((HookEvent.SESSION_END, window._hook_payload(HookEvent.SESSION_END)))
    other = tmp_path / "other-hooks"
    other.mkdir()
    window._set_project(other, opened=True)
    deadline = time.monotonic() + 2
    while not calls and time.monotonic() < deadline:
        QTest.qWait(20)
    assert calls == [str(tmp_path)]
    assert old_runtime.take_reminders() == ["old project reminder"]
    assert window.context_runtime.take_reminders() == []


def has_real_windowing() -> bool:
    """是否跑在真正的窗口平台上（离屏/最小平台没有合成器）。

    优先看 `QT_QPA_PLATFORM`：这个函数也要能在导入期（装饰器求值）调用，那时
    QApplication 还不存在，`platformName()` 可能返回空串。
    """
    forced = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
    if forced:
        return forced not in {"offscreen", "minimal", "minimalegl"}
    app = QApplication.instance()
    if app is None:
        return True
    return app.platformName() not in {"offscreen", "minimal", "minimalegl"}


def sample_until(property_owner, done, timeout=3.0, step_ms=1):
    """以毫秒级粒度采样 arrowAngle，直到 done() 成立；返回采样序列。

    中间态断言不能再靠"睡 70ms 再看一眼"——那样既可能太早（还停在 0）也可能
    太晚（已经到 180）。逐帧采样后，中间态是否存在这件事对机器速度不敏感。
    """
    samples = []

    def tick():
        samples.append(property_owner.arrowAngle)
        return done()

    wait_until(tick, timeout=timeout, step_ms=step_ms)
    return samples


def wait_until(predicate, timeout=3.0, step_ms=10) -> bool:
    """泵事件直到谓词成立（或超时），返回最后一次判定结果。

    固定 `QTest.qWait(N)` 只在"动画一定在 N 毫秒内跑到那一帧"这个假设成立时
    才可靠；机器一慢就会把"还没跑到中间态"误判成失败。改成轮询谓词后，慢
    机器只是多等一会儿。
    """
    deadline = time.monotonic() + timeout
    while True:
        QApplication.processEvents()
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return predicate()
        QTest.qWait(step_ms)


def desktop_archive(project, session_id="same-id"):
    """桌面端会话档案的路径：会话按客户端分域，桌面端落在 `sessions/desktop/`。"""
    return project / ".codepulse" / "sessions" / "desktop" / session_id / "conversation.jsonl"


def test_adding_projects_retains_each_history_and_draft_and_survives_reopen(window, tmp_path, monkeypatch):
    first = window.project
    second = tmp_path / "RiskGuard"
    second.mkdir()
    for project, title in ((first, "CodePulse 的对话"), (second, "RiskGuard 的对话")):
        conversation = Conversation()
        conversation.add_user(title)
        conversation.add_assistant(f"回答：{title}")
        save_session(str(project), "same-id", conversation, title=title)
    before = {project: desktop_archive(project).read_bytes()
              for project in (first, second)}
    def item_for(project, session_id="same-id", owner=window):
        """两个项目用了同一个 session id，只能按「项目 + 会话」精确定位条目。"""
        for index in range(owner.sessions_box.count()):
            item = owner.sessions_box.item(index)
            if (item.data(Qt.ItemDataRole.UserRole) == session_id
                    and item.data(desktop_glass.SESSION_PROJECT_ROLE) == str(project)):
                return item
        return None

    window._refresh_sessions()
    # second 还没进 project_paths：这一刻列表里只有当前项目的会话。
    assert window.sessions_box.count() == 1
    window._open_selected_session(window.sessions_box.item(0))
    window.input.setPlainText("CodePulse 的未发送草稿")
    monkeypatch.setattr(desktop_glass.QFileDialog, "getExistingDirectory", lambda *args: str(second))
    window.change_project()
    assert first in window.project_buttons and second in window.project_buttons
    assert window.project == second
    # 「最近」是跨项目的：两个项目的会话都出现在同一条列表里。
    assert window.sessions_box.count() == 2
    assert item_for(first).text() == "CodePulse 的对话"
    assert item_for(second).text() == "RiskGuard 的对话"
    window._open_selected_session(item_for(second))
    window.input.setPlainText("RiskGuard 的未发送草稿")
    window.project_buttons[first].click()
    assert window.project == second
    assert window.input.toPlainText() == "RiskGuard 的未发送草稿"
    window._open_selected_session(item_for(first))
    assert window.project == first
    assert window.session_id == "same-id"
    assert "CodePulse 的对话" in window.transcript.toPlainText()
    assert "RiskGuard 的对话" not in window.transcript.toPlainText()
    assert window.input.toPlainText() == "CodePulse 的未发送草稿"
    window.project_buttons[second].click()
    assert window.project == first
    window._open_selected_session(item_for(second))
    assert window.input.toPlainText() == "RiskGuard 的未发送草稿"
    assert "RiskGuard 的对话" in window.transcript.toPlainText()
    assert "CodePulse 的对话" not in window.transcript.toPlainText()
    window._set_project(second, opened=True)
    assert window.project_paths.count(second) == 1
    for project in (first, second):
        assert desktop_archive(project).read_bytes() == before[project]
    reopened = desktop_glass.SilverDesktopApp(first)
    try:
        assert first in reopened.project_buttons and second in reopened.project_buttons
        assert reopened.session_id is None
        assert not reopened.transcript.toPlainText()
        reopened._open_selected_session(item_for(first, owner=reopened))
        assert reopened.session_id == "same-id"
        assert "CodePulse 的对话" in reopened.transcript.toPlainText()
        reopened.project_buttons[second].click()
        assert reopened.project == first
        reopened._open_selected_session(item_for(second, owner=reopened))
        assert "RiskGuard 的对话" in reopened.transcript.toPlainText()
    finally:
        reopened.close()
        reopened.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_recent_section_collapses_and_persists(window):
    """侧栏「最近」标题可折叠：箭头随状态切换，折叠态下刷新不得弹开列表。"""
    conversation = Conversation()
    conversation.add_user("你好")
    conversation.add_assistant("在的")
    save_session(str(window.project), "recent-fold", conversation, title="可折叠的最近")
    window._refresh_sessions()
    assert window.recent_heading.isVisible()
    assert "最近 (1)" in window.recent_heading.text()
    assert window.recent_box.isVisible() and window.recent_box.count() == 1
    window.recent_heading.setChecked(False)
    deadline = time.monotonic() + 1
    while window.recent_box.isVisible() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert not window.recent_box.isVisible()
    assert window.recent_heading.isChecked() is False
    assert window._settings.value("navigation/recentExpanded", True, type=bool) is False
    window._refresh_sessions()
    assert not window.recent_box.isVisible()
    window.recent_heading.setChecked(True)
    assert window.recent_box.isVisible()
    assert window._settings.value("navigation/recentExpanded", True, type=bool) is True


def test_recent_section_stays_visible_with_empty_hint_when_no_sessions(window):
    """没有会话时「最近」标题与空态提示仍保留显示，可随折叠开关收起并在有会话后隐藏提示。"""
    window._refresh_sessions()
    assert window.recent_heading.isVisible()
    assert window.recent_heading.text() == "最近"
    assert window.recent_empty.isVisible()
    assert not window.recent_box.isVisible()

    window.recent_heading.setChecked(False)
    assert not window.recent_empty.isVisible()
    assert not window.recent_box.isVisible()

    window.recent_heading.setChecked(True)
    assert window.recent_empty.isVisible()

    conversation = Conversation()
    conversation.add_user("第一条")
    conversation.add_assistant("收到")
    save_session(str(window.project), "recent-appear", conversation, title="首条最近")
    window._refresh_sessions()
    assert window.recent_heading.isVisible()
    assert "最近 (1)" in window.recent_heading.text()
    assert not window.recent_empty.isVisible()
    assert window.recent_box.isVisible()


def test_spaces_section_collapses_and_reveals_add_on_hover(window):
    """「空间」标题同款折叠：收起整棵树、状态持久；＋只在悬停标题行时显示。"""
    assert window.project_tree_scroll.isVisible()
    assert window.projects_heading.isChecked()
    window.projects_heading.setChecked(False)
    # 折叠的 `hide()` 落在动画的 `finished` 回调里，固定等 `DURATION + 40` 会卡在
    # 边界上：机器一慢就晚一帧，实测 5 次里红 1 次。与上面「最近」那条一样改成
    # 有界等待——判的还是"折叠后不可见"，只是不再赌帧时序。
    deadline = time.monotonic() + 1
    while window.project_tree_scroll.isVisible() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert not window.project_tree_scroll.isVisible()
    assert window.projects_heading.isChecked() is False
    assert window._settings.value("navigation/spacesExpanded", True, type=bool) is False
    window.projects_heading.setChecked(True)
    assert window.project_tree_scroll.isVisible()
    row = window.spaces_heading_row
    add = window.sidebar_navigation.add_project
    assert not add.isVisible()              # 静止时＋隐藏
    row.reveal(True)
    assert add.isVisible()
    row.reveal(False)
    assert not add.isVisible()
    # 「最近」标题行只保留折叠标题，悬停也不出现新建会话按钮。
    window.recent_row.reveal(True)
    assert window.recent_row.layout().count() == 1
    assert window.recent_row.layout().itemAt(0).widget() is window.recent_heading
    window.recent_row.reveal(False)


def test_project_registry_uses_full_paths_and_unavailable_project_keeps_history(window, tmp_path):
    projects = []
    for parent in ("one", "two"):
        project = tmp_path / parent / "same-name"
        project.mkdir(parents=True)
        projects.append(project)
        window._set_project(project, opened=True)
    assert all(project in window.project_buttons for project in projects)
    assert len([path for path in window.project_paths if path in projects]) == 2
    previous = window.project
    window.conversation.add_user("还未落盘的对话")
    window._set_project(tmp_path / "missing-project", opened=True)
    assert window.project == previous
    assert window.conversation.history[-1].content == "还未落盘的对话"
    assert "目录不可用" in window.status.text()


def test_project_switch_aborts_when_current_history_cannot_be_saved(window, tmp_path, monkeypatch):
    original = window.project
    other = tmp_path / "other"
    other.mkdir()
    window.conversation.add_user("不能丢失的当前对话")
    def fail_save(*args, **kwargs):
        raise PermissionError("磁盘不能写入")
    monkeypatch.setattr(window.session_controller, "save", fail_save)
    window._set_project(other, opened=True)
    assert window.project == original
    assert other not in window.project_paths
    assert window.conversation.history[-1].content == "不能丢失的当前对话"
    assert "无法切换项目" in window.status.text()


def test_switching_to_a_project_without_config_reuses_the_current_one(window, tmp_path):
    """加一个还没配置的项目文件夹应该直接进去，而不是被 config.yaml 挡住。"""
    fresh = tmp_path / "fresh-project"
    fresh.mkdir()
    current_config = window.config
    assert not (tmp_path / "user-config.yaml").exists()     # 没有全局默认，只能沿用当前

    window.status_toast.hide()
    window._set_project(fresh, opened=True)

    assert window.project == fresh
    assert window.config is current_config           # 沿用，而不是去加载新项目的配置
    assert fresh in window.project_buttons
    assert not window.status_toast.isVisible()


def test_a_config_less_project_inherits_the_global_default(window, tmp_path, monkeypatch):
    """项目没有自己的配置时继承用户级全局默认（~/.codepulse/config.yaml），而不是沿用上一个项目。"""
    global_config = tmp_path / "user-config.yaml"
    global_config.write_text("providers: []\n", encoding="utf-8")
    loaded_from = []
    monkeypatch.setattr(
        desktop_glass, "load",
        lambda path: loaded_from.append(path)
        or SimpleNamespace(providers=[SimpleNamespace(name="g", model="gm")]),
    )
    fresh = tmp_path / "child-project"
    fresh.mkdir()

    window.status_toast.hide()
    window._set_project(fresh, opened=True)

    assert window.project == fresh
    assert loaded_from and loaded_from[-1] == global_config   # 读的是全局默认，不是新项目的路径
    assert window.providers[0].name == "g"
    assert not window.status_toast.isVisible()


def test_a_broken_config_still_blocks_the_switch(window, tmp_path, monkeypatch):
    """「没有配置」放行，「配置坏了」仍然要拦——这是两类完全不同的状态。"""
    from codepulse.config import ConfigError

    broken = tmp_path / "broken-project"
    (broken / ".codepulse").mkdir(parents=True)
    (broken / ".codepulse" / "config.yaml").write_text("providers: [", encoding="utf-8")
    previous = window.project
    draft = "还没发送的草稿"
    window.input.setPlainText(draft)

    def fake_load(path, **_kwargs):
        if "broken-project" in str(path):
            raise ConfigError("yaml 解析失败")
        return SimpleNamespace(providers=[SimpleNamespace(name="local", model="test-model")])

    monkeypatch.setattr(desktop_glass, "load", fake_load)
    window._set_project(broken, opened=True)

    assert window.project == previous
    assert "无法切换项目" in window.status.text()
    # 失败的切换不能动当前项目的状态：草稿原样保留。
    assert window.input.toPlainText() == draft


def test_project_list_prunes_nonexistent_paths_and_preserves_registered_projects(qapp, tmp_path, monkeypatch):
    """最近项目列表曾把 pytest 临时目录整批写进真实注册表（242 条全是垃圾）。

    测试设置与真实设置隔离；已消失的目录在加载时清掉，已注册的有效项目全部保留。
    用独立的 ini 文件模拟历史状态。
    """
    from PySide6.QtCore import QSettings

    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(
        providers=[SimpleNamespace(name="local", model="test-model")]))
    ini = tmp_path / "desktop.ini"
    settings = QSettings(str(ini), QSettings.Format.IniFormat)
    # 已注册项目不能因超过 12 个而失去入口。
    real = [tmp_path / f"real-{i}" for i in range(20)]
    for path in real:
        path.mkdir()
    gone = [tmp_path / f"gone-{i}" for i in range(3)]
    settings.setValue("projects/paths", [str(p) for p in real + gone])
    settings.sync()

    window = desktop_glass.SilverDesktopApp(tmp_path)
    try:
        # 不存在的目录被清掉。
        assert all(g not in window.project_paths for g in gone)
        # 当前项目被补进去，所有有效注册路径仍然在。
        assert window.project_paths == real + [tmp_path]
        # 当前项目一定在列表里。
        assert window.project in window.project_paths
    finally:
        window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_recent_list_is_global_while_storage_stays_per_project(window, tmp_path):
    """「最近」要跨项目公用（切到新项目不再是一片空白），点一条就切到它的项目。

    存储仍然是分开的：各自项目的 `.codepulse/sessions/desktop/` 里各存各的
    （桌面端与终端也各存各的，见 `test_client_session_isolation.py`）。
    """
    home_project = window.project
    other = tmp_path / "lab-agent"
    other.mkdir()
    conversation = Conversation()
    conversation.add_user("讲一下反向代理")
    conversation.add_assistant("反向代理是……")
    save_session(str(other), "cross-id", conversation, title="讲一下反向代理")
    # 真实场景里 lab-agent 已经被添加过（侧栏「项目」里能看到），所以会被扫到。
    window.project_paths.append(other)

    window._refresh_sessions()
    item = next(item for index in range(window.sessions_box.count())
                if (item := window.sessions_box.item(index)).data(Qt.ItemDataRole.UserRole) == "cross-id")
    assert item.data(desktop_glass.SESSION_PROJECT_ROLE) == str(other)
    assert "讲一下反向代理" in item.text()

    # 此刻还在 CodePulse 项目：点这条 lab-agent 的会话，要先切项目再打开。
    window._open_selected_session(item)
    assert window.project == other
    assert window.session_id == "cross-id"
    assert "讲一下反向代理" in window.transcript.toPlainText()
    # 存储没有混：这个会话只存在于 lab-agent 自己（桌面端作用域）的目录下，
    # 也不会落进当前项目的目录。
    assert desktop_archive(other, "cross-id").exists()
    assert not desktop_archive(home_project, "cross-id").exists()


def test_sidebar_navigation(window):
    """侧栏只保留可达的聊天导航和计划模式。

    原来这排导航按钮（聊天 / 项目文件 / 计划模式 …）建好即隐藏、之后永不显示，
    已整块删除（连同只挂在它们上面的 `_show_chat_nav`）。这里改成直接驱动窗口方法，
    并顺带守住"别再加回来"。
    """
    for name in ("nav_chat", "nav_files", "nav_goal", "nav_plan", "nav_feedback", "send_hint"):
        assert not hasattr(window, name), f"{name} 是死代码，别再加回来"
    assert not hasattr(window, "_show_chat_nav")

    window._toggle_plan_mode()
    assert window.plan_mode
    assert not window.permission_menu.isEnabled()


def test_composer_adds_and_removes_files_without_echoing_the_project(window, tmp_path):
    assert window.attachment_strip.isHidden()
    assert window.add_button.isVisible()
    note = tmp_path / "brief.txt"
    note.write_text("请检查这份需求", encoding="utf-8")
    window._add_files([str(note)])
    QApplication.processEvents()
    assert window.attachment_strip.isVisible()
    assert len(window.file_chip_buttons) == 1
    assert window.send_button.isEnabled()
    # 选中项目**不该**往输入框里塞项目相关的回显：输入框的内容是要发给 agent 的，
    # 而"当前项目"是系统已知的信息（侧栏「项目」区和顶栏 crumb 已经在显示它）。
    # 这三样是把项目回显进输入框的死代码，别再自动加回来。
    other = tmp_path / "workspace"
    other.mkdir()
    window._set_project(other, opened=True)
    QApplication.processEvents()
    for name in ("folder_chip", "composer_project", "remove_project_button", "_opened_folder"):
        assert not hasattr(window, name), f"{name} 会把项目回显进输入框，别再加回来"
    assert "workspace" not in window.input.toPlainText()
    # 取消项目选择的入口仍在（侧栏「＋ 打开项目文件夹」/ 项目菜单），只是不在输入框里。
    window.clear_project_selection()
    QApplication.processEvents()
    assert window.selected_project is None
    assert tmp_path in window.project_paths and other in window.project_paths
    window._remove_file(str(note.resolve()))
    QApplication.processEvents()
    assert window.attachment_strip.isHidden()
    assert not window.send_button.isEnabled()


def test_binary_attachment_is_rejected(window, tmp_path):
    image = tmp_path / "image.png"
    image.write_bytes(b"\x89PNG\x00")
    window._add_files([str(image)])
    assert not window._attached_files
    assert "暂不支持" in window.status.text()


def test_removing_last_attachment_and_clearing_text_restore_composer_height(window, tmp_path):
    """移除附件/清空文本后输入卡必须缩回原样。

    曾经只 invalidate 外层 compose_layout，composer 控件自己的 sizeHint 缓存
    不失效，`_layout_stage` 同步读到旧高度后把旧几何钉死——移除附件后输入卡
    永远停在加附件时的高度，用户报过"变不回来"。
    """
    note = tmp_path / "brief.txt"
    note.write_text("内容", encoding="utf-8")
    path = str(note.resolve())
    window._layout_stage()
    QApplication.processEvents()
    baseline = window.compose_group.geometry().height()

    window._add_files([path])
    QApplication.processEvents()
    grown = window.compose_group.geometry().height()
    assert grown > baseline

    window._remove_file(path)
    QApplication.processEvents()
    assert window.attachment_strip.isHidden()
    assert window.compose_group.geometry().height() == baseline

    # 长文本把输入框撑高再清空，输入卡同样要缩回去（这条走延后一拍的重排）。
    window.input.setPlainText("\n".join(f"第{index}行" for index in range(1, 7)))
    QTest.qWait(30)
    tall = window.compose_group.geometry().height()
    assert tall > grown
    window.input.clear()
    QTest.qWait(30)
    assert window.compose_group.geometry().height() == baseline


@pytest.mark.parametrize("area", ["editor", "edge", "toolbar"])
def test_file_drag_attaches_mixed_files_across_the_composer(window, tmp_path, area):
    from PySide6.QtCore import QMimeData, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QImage

    note = tmp_path / "需求 说明.txt"
    note.write_text("检查需求内容", encoding="utf-8")
    picture = tmp_path / "diagram.png"
    image = QImage(32, 24, QImage.Format.Format_RGB32)
    image.fill(QColor("#427da5"))
    assert image.save(str(picture))
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in (note, picture, note)])
    window.input.setPlainText("保留正在编辑的草稿")
    if area == "editor":
        target = window.input.viewport()
        point = target.rect().center()
    else:
        target = window.composer
        point = QPoint(4, target.height()//2) if area == "edge" else QPoint(28, target.height()-12)
    actions = Qt.DropAction.CopyAction | Qt.DropAction.MoveAction
    for _ in range(2):
        enter = QDragEnterEvent(QPointF(point), actions, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(target, enter)
        assert enter.isAccepted() and enter.dropAction() == Qt.DropAction.CopyAction
        assert window.composer.property("attachmentDropActive")
        move = QDragMoveEvent(QPointF(point), actions, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(target, move)
        assert move.isAccepted() and move.dropAction() == Qt.DropAction.CopyAction
        drop = QDropEvent(QPointF(point), actions, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(target, drop)
        assert drop.isAccepted() and drop.dropAction() == Qt.DropAction.CopyAction
        assert not window.composer.property("attachmentDropActive")
    assert window._attached_files == {str(note.resolve()): "检查需求内容"}
    assert list(window._attached_images) == [str(picture.resolve())]
    assert window.input.toPlainText() == "保留正在编辑的草稿"
    assert len(window.file_chip_buttons) == 2
    assert window.attachment_strip.isVisible() and window.send_button.isEnabled()
    assert note.exists() and picture.exists()


@pytest.mark.parametrize("area", ["editor", "composer"])
@pytest.mark.parametrize("gate", ["locked", "read_only"])
def test_attachment_drag_respects_input_lock_even_after_enter(window, tmp_path, area, gate):
    from PySide6.QtCore import QMimeData, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDropEvent

    path = tmp_path / "note.txt"
    path.write_text("内容", encoding="utf-8")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    target = window.input.viewport() if area == "editor" else window.composer
    point = target.rect().center()
    window.input.setPlainText("未发送的草稿")

    def set_locked(value):
        if gate == "read_only":
            window.input.setReadOnly(value)
        else:
            setattr(window, "busy" if gate == "busy" else "_input_locked", value)

    set_locked(True)
    enter = QDragEnterEvent(QPointF(point), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(target, enter)
    assert not enter.isAccepted()
    set_locked(False)
    enter = QDragEnterEvent(QPointF(point), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(target, enter)
    assert enter.isAccepted()
    set_locked(True)
    drop = QDropEvent(QPointF(point), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(target, drop)
    assert not drop.isAccepted()
    assert not window.composer.property("attachmentDropActive")
    assert not window._attached_files and not window._attached_images
    assert window.input.toPlainText() == "未发送的草稿"
    set_locked(False)


@pytest.mark.parametrize("area", ["editor", "composer"])
def test_leaving_attachment_drop_clears_composer_highlight(window, tmp_path, area):
    from PySide6.QtCore import QMimeData, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent

    path = tmp_path / "note.txt"
    path.write_text("内容", encoding="utf-8")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    target = window.input.viewport() if area == "editor" else window.composer
    enter = QDragEnterEvent(QPointF(target.rect().center()), Qt.DropAction.CopyAction, mime,
                            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(target, enter)
    assert enter.isAccepted() and window.composer.property("attachmentDropActive")
    QApplication.sendEvent(target, QDragLeaveEvent())
    assert not window.composer.property("attachmentDropActive")
    assert not window._attached_files and not window._attached_images


def test_directory_in_file_drop_does_not_prevent_valid_attachments(window, tmp_path):
    from PySide6.QtCore import QMimeData, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDropEvent

    folder = tmp_path / "folder"
    folder.mkdir()
    note = tmp_path / "note.txt"
    note.write_text("有效文件", encoding="utf-8")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in (folder, note)])
    point = window.composer.rect().center()
    enter = QDragEnterEvent(QPointF(point), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(window.composer, enter)
    drop = QDropEvent(QPointF(point), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(window.composer, drop)
    assert drop.isAccepted()
    assert window._attached_files == {str(note.resolve()): "有效文件"}
    assert "暂不支持文件夹" in window.status.text()


def test_workspace_tree_file_drag_attaches_to_composer(window, tmp_path):
    from PySide6.QtGui import QDragEnterEvent, QDropEvent
    from PySide6.QtWidgets import QAbstractItemView

    path = tmp_path / "source.py"
    path.write_text("print('hello')\n", encoding="utf-8")
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.reveal_workspace()
    page = workspace.workspace_page
    for tree in (page.tree, workspace.tree):
        assert tree.dragEnabled()
        assert tree.dragDropMode() == QAbstractItemView.DragDropMode.DragOnly
    index = page.file_model.index(str(path))
    assert index.isValid()
    mime = page.file_model.mimeData([index])
    point = QPointF(window.composer.rect().center())
    enter = QDragEnterEvent(point, Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(window.composer, enter)
    assert enter.isAccepted()
    drop = QDropEvent(point, Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(window.composer, drop)
    assert drop.isAccepted()
    assert window._attached_files == {str(path.resolve()): "print('hello')\n"}
    assert path.read_text(encoding="utf-8") == "print('hello')\n"


def test_clipboard_image_and_file_drop_are_real_persisted_attachments(window, tmp_path, monkeypatch):
    from PySide6.QtCore import QMimeData, QUrl
    from PySide6.QtGui import QImage
    from codepulse.llm.serialization import build_chat_completion_messages
    image = QImage(120, 80, QImage.Format.Format_RGB32)
    image.fill(QColor("#427da5"))
    mime = QMimeData()
    mime.setImageData(image)
    window.input.insertFromMimeData(mime)
    window.input.insertFromMimeData(mime)  # Clipboard duplicates are deduplicated.
    assert len(window._attached_images) == 1
    assert window.send_button.isEnabled()
    assert window.input.toPlainText() == ""
    assert len(window.file_chip_buttons) == 1
    path = tmp_path / "diagram.png"
    image.save(str(path))
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    window.input.insertFromMimeData(mime)
    assert len(window._attached_images) == 2
    window._remove_file(str(path.resolve()))
    assert len(window._attached_images) == 1
    mime = QMimeData()
    mime.setText("普通文字粘贴")
    window.input.insertFromMimeData(mime)
    assert window.input.toPlainText() == "普通文字粘贴"
    monkeypatch.setattr(window, "_launch_turn", lambda: None)
    window.send()
    assert not window._attached_images
    assert window.attachment_strip.isHidden()
    user = window.conversation.history[0]
    assert len(user.images) == 1
    assert window.transcript.messages[0].image_strip is not None
    save_session(str(tmp_path), window.session_id, window.conversation)
    _, restored = load_session(str(tmp_path), window.session_id)
    assert restored.history[0].images == user.images
    assert build_chat_completion_messages(restored.messages())[0]["content"][1]["type"] == "image_url"
    window.conversation = restored
    window._render_conversation()
    assert window.transcript.messages[0].image_strip is not None


def test_images_are_bounded_and_busy_paste_can_supplement_the_task(window):
    from PySide6.QtGui import QImage
    from codepulse.desktop.chat.desktop_attachments import image_pixmap
    image = QImage(3000, 1500, QImage.Format.Format_RGB32)
    image.fill(QColor("#5094ba"))
    window._paste_image(image)
    pixmap = image_pixmap(next(iter(window._attached_images.values())))
    assert (pixmap.width(), pixmap.height()) == (2048, 1024)
    window.busy = True
    image.fill(QColor("#306090"))
    window._paste_image(image)
    assert len(window._attached_images) == 2
    window.busy = False
    window._attached_images.clear()
    from codepulse.desktop.chat.desktop_attachments import MAX_IMAGES
    assert MAX_IMAGES == 8
    for number in range(MAX_IMAGES + 1):
        image.fill(QColor(number, 80, 100))
        window._paste_image(image)
    assert len(window._attached_images) == MAX_IMAGES
    assert "最多" in window.status.text()


def test_image_attachment_remove_lives_in_hover_badge(window):
    """图片附件的「×」收进悬停浮层：不再在图片旁边常驻移除按钮。

    悬停缩略图右上角出小叉号，点叉号移除附件且不触发预览；点其余区域仍是预览。
    """
    from PySide6.QtCore import QEvent, QPointF, QPoint, Qt
    from PySide6.QtGui import QColor, QMouseEvent, QImage
    from PySide6.QtWidgets import QPushButton

    from codepulse.desktop.chat.desktop_attachments import ImageAttachmentThumb

    image = QImage(40, 30, QImage.Format.Format_RGB32)
    image.fill(QColor("#417bab"))
    window._paste_image(image)
    assert len(window._attached_images) == 1
    chip = window.file_chip_buttons[-1]
    thumbs = chip.findChildren(ImageAttachmentThumb)
    assert len(thumbs) == 1
    thumb = thumbs[0]
    # 旧版在缩略图旁边常驻一枚「×」按钮，新样式芯片里只有缩略图自己。
    assert chip.findChildren(QPushButton) == [thumb]

    badge = thumb._badge_rect()
    center = badge.center().toPoint()
    assert badge.width() <= 16 and thumb.rect().contains(center)   # 小叉号，且落在图内

    def mouse(kind, pos, button):
        return QMouseEvent(kind, QPointF(pos), thumb.mapToGlobal(QPoint(pos.x(), pos.y())),
                           button, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)

    QApplication.sendEvent(thumb, mouse(QEvent.Type.MouseMove, center, Qt.MouseButton.NoButton))
    assert thumb._badge_hovered
    QApplication.sendEvent(thumb, QEvent(QEvent.Type.Leave))
    assert not thumb._badge_hovered

    QApplication.sendEvent(thumb, mouse(QEvent.Type.MouseMove, center, Qt.MouseButton.NoButton))
    clicked, removed = [], []
    thumb.clicked.connect(lambda: clicked.append(True))
    thumb.remove_requested.connect(lambda: removed.append(True))
    QApplication.sendEvent(thumb, mouse(QEvent.Type.MouseButtonPress, center, Qt.MouseButton.LeftButton))
    QApplication.sendEvent(thumb, mouse(QEvent.Type.MouseButtonRelease, center, Qt.MouseButton.LeftButton))
    assert removed and not clicked
    assert not window._attached_images
    assert window.attachment_strip.isHidden()


def test_image_chip_appears_with_grow_animation(window):
    """贴图时芯片是长出来的：缩略图从 35% 平滑长到 48×48，老图不重播。"""
    from PySide6.QtGui import QColor, QImage

    from codepulse.desktop.chat.desktop_attachments import THUMB_SIZE, ImageAttachmentThumb

    image = QImage(40, 30, QImage.Format.Format_RGB32)
    image.fill(QColor("#417bab"))
    window._paste_image(image)
    thumb = window.file_chip_buttons[-1].findChildren(ImageAttachmentThumb)[0]
    assert thumb.width() < THUMB_SIZE.width()   # 刚贴上还在长，不是瞬间撑满
    QTest.qWait(460)
    assert (thumb.width(), thumb.height()) == (THUMB_SIZE.width(), THUMB_SIZE.height())
    assert thumb.parentWidget().height() == 54  # 芯片只比缩略图大一圈

    other = QImage(40, 30, QImage.Format.Format_RGB32)
    other.fill(QColor("#ba417b"))
    window._paste_image(other)   # _refresh_attachments 重建全部芯片
    thumbs = [chip.findChildren(ImageAttachmentThumb)[0] for chip in window.file_chip_buttons]
    assert len(thumbs) == 2
    assert thumbs[0].width() == THUMB_SIZE.width()   # 在场老图不重播动画
    assert thumbs[1].width() < THUMB_SIZE.width()    # 新图在长
    QTest.qWait(460)
    assert all((t.width(), t.height()) == (THUMB_SIZE.width(), THUMB_SIZE.height())
               for t in thumbs)

    window._remove_file(next(iter(window._attached_images)))   # 删掉再贴：重新长
    window._paste_image(image)
    thumb = window.file_chip_buttons[-1].findChildren(ImageAttachmentThumb)[0]
    assert thumb.width() < THUMB_SIZE.width()
    QTest.qWait(460)


def test_remove_attached_image_allowed_while_busy(window):
    """运行中（busy）允许粘贴/添加附件草稿，也必须允许点击移除。"""
    from PySide6.QtGui import QColor, QImage

    window.busy = True
    try:
        image = QImage(32, 32, QImage.Format.Format_RGB32)
        image.fill(QColor("#228855"))
        window._paste_image(image)
        assert len(window._attached_images) == 1
        key = next(iter(window._attached_images))
        window._remove_file(key)
        assert not window._attached_images
        assert not window.attachment_strip.isVisible()

        # 仅在 _input_locked 时拦截移除（与 _paste_image / _add_files 一致）
        window._paste_image(image)
        key = next(iter(window._attached_images))
        window._input_locked = True
        window._remove_file(key)
        assert key in window._attached_images
    finally:
        window._input_locked = False
        window.busy = False
        window._attached_images.clear()
        window._refresh_attachments()


def test_paste_image_while_busy_encodes_off_gui_thread_without_blocking(window, monkeypatch):
    """会话进行中粘贴图片不得在 GUI 线程同步编码 PNG，且支持异步落账与失败回滚。"""
    import threading
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QImage

    from codepulse.desktop.chat import desktop_attachments as attachments
    from codepulse.llm import ImageBlock

    started, release = threading.Event(), threading.Event()
    real_encode = attachments.encode_image

    def slow_encode(img, name="截图.png"):
        started.set()
        release.wait(3)
        return real_encode(img, name)

    monkeypatch.setattr(attachments, "encode_image", slow_encode)
    window.conversation.add_user("你好")
    window.conversation.add_assistant("正在回答…")
    window._render_conversation()
    window._set_chat_mode(True)
    window.busy = True

    ticks = []
    timer = QTimer(window)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.setInterval(10)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    try:
        image = QImage(320, 180, QImage.Format.Format_RGB32)
        image.fill(QColor("#336699"))
        window._paste_image(image)

        assert len(window._attached_images) == 1
        assert window.attachment_strip.isVisible()
        assert window.send_button.isEnabled()
        assert started.wait(2), "后台编码线程应立即启动"

        QTest.qWait(100)
        assert len(ticks) >= 3, "后台 PNG 编码期间 GUI 定时器应持续运转，不得卡顿"

        # 编码尚未结束时也可直接触发预览（走内存 QImage）与缓存缩略图刷新。
        pix = attachments.image_pixmap(next(iter(window._attached_images.values())))
        assert (pix.width(), pix.height()) == (320, 180)

        release.set()
        deadline = time.monotonic() + 3.0
        while (any(isinstance(v, attachments.DeferredImageBlock) for v in window._attached_images.values())
               and time.monotonic() < deadline):
            QTest.qWait(10)
        resolved = next(iter(window._attached_images.values()))
        assert type(resolved) is ImageBlock
        assert resolved.data

        # 粘贴第二张图时，附件刷新走缩略图缓存，不重解第一张图的整张 PNG，
        # 且第二张图的生长动画不触发整舞台 _layout_stage 重排。
        decode_calls = []
        real_pixmap = attachments.image_pixmap
        monkeypatch.setattr(attachments, "image_pixmap",
                            lambda block: (decode_calls.append(block), real_pixmap(block))[1])
        layout_calls = []
        orig_layout = window._layout_stage
        monkeypatch.setattr(window, "_layout_stage", lambda: (layout_calls.append(1), orig_layout())[1])

        other = QImage(320, 180, QImage.Format.Format_RGB32)
        other.fill(QColor("#994466"))
        window._paste_image(other)
        assert not decode_calls, "已有图片缩略图应命中缓存，不得重新解码 PNG"
        layout_calls.clear()
        QTest.qWait(260)
        assert not layout_calls, "第二张图生长期间输入卡高度不变，不得触发整舞台重排"
    finally:
        release.set()
        timer.stop()


def test_paste_image_async_encode_failure_rolls_back_attachment(window, monkeypatch):
    """后台 PNG 编码失败（例如转换后超过 5 MB）时应自动撤销附件并提示错误。"""
    from PySide6.QtGui import QImage

    from codepulse.desktop.chat import desktop_attachments as attachments

    def fail_encode(img, name="截图.png"):
        raise ValueError("图片转换后超过 5 MB，请缩小图片后再添加")

    monkeypatch.setattr(attachments, "encode_image", fail_encode)
    image = QImage(64, 64, QImage.Format.Format_RGB32)
    image.fill(QColor("#225588"))
    window._paste_image(image)
    assert len(window._attached_images) == 1

    deadline = time.monotonic() + 3.0
    while window._attached_images and time.monotonic() < deadline:
        QTest.qWait(10)
    assert not window._attached_images
    assert window.attachment_strip.isHidden()
    assert "5 MB" in window.status.text()


def test_cancel_edit_restores_draft_images_and_resend_keeps_old_context(window, monkeypatch):
    from PySide6.QtGui import QImage
    from codepulse.desktop.chat.desktop_attachments import encode_image
    original = QImage(80, 60, QImage.Format.Format_RGB32)
    original.fill(QColor("#708090"))
    history_image = encode_image(original, "history.png")
    window.conversation.add_user("原问题", images=[history_image], attachment_context="旧文件中的需求")
    window.conversation.add_assistant("原回答")
    window._render_conversation()
    draft = QImage(80, 60, QImage.Format.Format_RGB32)
    draft.fill(QColor("#cc8844"))
    window._paste_image(draft)
    images_before = dict(window._attached_images)
    window.input.setPlainText("尚未发送的草稿")
    message = window.transcript.messages[0]
    window._edit_message(message)
    assert list(window._attached_images.values()) == [history_image]
    window._cancel_message_edit()
    assert window._attached_images == images_before
    assert window.input.toPlainText() == "尚未发送的草稿"
    window._edit_message(message)
    monkeypatch.setattr(window, "_launch_turn", lambda: None)
    window.input.setPlainText("修订后的问题")
    window.send()
    assert window.conversation.history[0].images == [history_image]
    assert "旧文件中的需求" in window.conversation.history[0].attachment_context


def test_cancel_edit_restores_composer_height(window):
    """取消编辑后输入卡要缩回原高度。

    回归：`edit_notice.hide()` 的布局失效是投递出去、等事件派发才生效的，
    同步 `_layout_stage()` 读到编辑态的旧 sizeHint，之后又无人重排，输入卡
    会永远停在编辑时的高度（用户取消编辑后发现输入框变高就是它）。
    """
    window.conversation.add_user("现在呢")
    window.conversation.add_assistant("回答")
    window._render_conversation()
    QApplication.processEvents()
    before = window.compose_group.height()
    window._edit_message(window.transcript.messages[0])
    QApplication.processEvents()
    assert window.edit_notice.isVisible()
    assert window.compose_group.height() > before
    window._cancel_message_edit()
    QTest.qWait(80)
    assert window.compose_group.height() == before


def test_appearance_controls_apply_and_persist_immediately(window):
    """外观改动即时生效并落盘——设置页已经没有「保存」这一步。

    改版前这里守的是「预览不落盘、取消回滚」；现在控件一变就 commit，
    关闭页面只关页面、不回滚。简化版设置页只暴露字号等常用项，玻璃
    不透明度、滚动条宽度、字族已从页面移除（高级项「值保留、界面不露」
    的新契约，见 test_settings_simplified）——它们经 `_apply_settings`
    驱动时照常生效并落盘。注意：页面开着时它的草稿快照会在下一次
    full apply 里生效，所以绕过页面直改必须先关页，否则会被草稿盖掉。
    """
    from dataclasses import replace
    import json
    from codepulse.preferences import load_preferences
    user = window._start_message("user", "测试文字")
    assistant = window._start_message("assistant", "**加粗**和 `代码`")
    window._apply_settings(replace(window.preferences, glass_opacity=60,
                                   chat_font_family="Microsoft YaHei UI"))
    QApplication.processEvents()
    window._open_settings_now()
    page = window._settings_dialog
    page.web_bridge.savePreferences(json.dumps({"fontSize": 16}))
    QApplication.processEvents()
    assert window.preferences.glass_opacity == 60
    assert user.body.font().pixelSize() == 16
    assert assistant.body.toPlainText() == "加粗和 代码"
    assert user.body.document().begin().begin().fragment().charFormat().foreground().color().alpha() == 255
    stored = load_preferences(window.preferences_path, 2)
    assert stored.glass_opacity == 60
    assert stored.chat_font_size == 16
    page.reject()
    # 滚动条宽度经 `_apply_settings` 直改后，重开设置页只改字号，隐藏/独立字段必须原样存活。
    window._apply_settings(replace(window.preferences, scrollbar_width=16))
    QApplication.processEvents()
    stored = load_preferences(window.preferences_path, 2)
    assert stored.scrollbar_width == 16
    assert "width:16px" in window.transcript.verticalScrollBar().styleSheet()
    window._open_settings_now()
    page = window._settings_dialog
    page.web_bridge.savePreferences(json.dumps({"fontSize": 18}))
    page.accept()
    stored = load_preferences(window.preferences_path, 2)
    assert stored.chat_font_size == 18
    assert stored.scrollbar_width == 16
    assert window.input.font().pixelSize() == 18
    assert "width:16px" in window.transcript.verticalScrollBar().styleSheet()
    streamed = window._start_message("assistant")
    streamed.append("新的流式消息")
    assert streamed.body.font().pixelSize() == 18
    # 行高由字号折算（chat_line_height），不要写死具体像素——写死就等于把
    # 排版比例也钉进测试里，改比例时会被误报成功能回归。
    from codepulse.desktop.theme.desktop_typography import chat_line_height
    assert streamed.body.document().begin().blockFormat().lineHeight() == chat_line_height(18)


def test_plugins_entry_below_new_task_opens_manager(window, monkeypatch):
    from codepulse.desktop.settings import desktop_plugins

    opened = []
    monkeypatch.setattr(desktop_plugins, "open_plugins", opened.append)
    rail_layout = window.left_rail.layout()
    button = window.plugins_button
    assert rail_layout.indexOf(button) == rail_layout.indexOf(window.schedules_button) + 1
    assert button.text() == "插件"
    assert button.geometry().top() > window.schedules_button.geometry().bottom()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    assert opened == [window]


@pytest.mark.parametrize('width', [940, 1600])
def test_schedules_workspace_preserves_navigation_and_chat(window, monkeypatch, width):
    from codepulse.desktop.automation import desktop_automation
    from PySide6.QtCore import QThreadPool

    monkeypatch.setattr(desktop_automation, 'call', lambda *_args: {'tasks': [], 'runs': []})
    window.resize(width, 820)
    window.input.setPlainText('保留当前对话草稿')
    QApplication.processEvents()
    navigation = window.navigation_sidebar
    project_tree = window.project_tree_scroll
    sidebar_geometry = navigation.geometry()
    QTest.mouseClick(window.schedules_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    page = window._automation_page
    try:
        assert window.main_stack.currentWidget() is page
        assert not page.isWindow()
        assert navigation.isVisible()
        assert navigation.geometry() == sidebar_geometry
        assert window.project_tree_scroll is project_tree
        assert window.schedules_button.isChecked()
        assert page.hub.isVisible() and page.hub.templates_section.isVisible()
        assert page.content.width() > 0
        assert page.hub.width() <= page.hub_scroll.viewport().width()
        assert page.hub.columns == (2 if width == 1600 else 1)
        assert window.destination_title.text() == '定时任务'
        window.window_bar.prepare_view()
        assert not window.window_bar.files_action.isEnabled()
        assert window.input.toPlainText() == '保留当前对话草稿'
        # A background chat update cannot replace the visible task workspace.
        window._set_chat_mode(True)
        assert window.main_stack.currentWidget() is page
        page.new_task()
        page.form.name.setText('切换后保留的任务草稿')
        QTest.mouseClick(window.schedules_button, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert window.main_stack.currentWidget() is window.chat_panel
        assert not window.schedules_button.isChecked()
        assert not page.timer.isActive()
        assert window.input.toPlainText() == '保留当前对话草稿'
        QTest.mouseClick(window.schedules_button, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert window.main_stack.currentWidget() is page
        assert window._automation_page is page
        assert window.schedules_button.isChecked()
        assert page.timer.isActive()
        assert page.form.name.text() == '切换后保留的任务草稿'
        assert page.content.currentWidget() is page.form_scroll
    finally:
        QThreadPool.globalInstance().waitForDone(5000)


def test_schedules_workspace_returns_to_saved_session_and_settings(window, monkeypatch):
    from codepulse.desktop.automation import desktop_automation
    from PySide6.QtCore import QThreadPool

    monkeypatch.setattr(desktop_automation, 'call', lambda *_args: {'tasks': [], 'runs': []})
    window.conversation.add_user('现有会话')
    window.session_controller.save()
    window._refresh_sessions()
    session_id = window.session_id
    window._open_automation()
    QApplication.processEvents()
    page = window._automation_page
    item = next(window.sessions_box.item(i) for i in range(window.sessions_box.count())
                if window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) == session_id)
    window.conversation_view._open_selected_session(item)
    QApplication.processEvents()
    assert window.main_stack.currentWidget() is window.chat_panel
    assert not window._automation_active
    window._open_automation()
    window._open_settings_now()
    QApplication.processEvents()
    try:
        assert window._settings_dialog is not None
        # Settings now use a modeless window, preserving the active workspace.
        assert window._automation_active
        assert window.main_stack.currentWidget() is page
        assert page.timer.isActive()
        assert window.navigation_sidebar.isVisible()
    finally:
        if window._settings_dialog is not None:
            window._settings_dialog.reject()
        QThreadPool.globalInstance().waitForDone(5000)


def test_add_menu_and_send_include_selected_file(window, tmp_path, monkeypatch):
    # 菜单在构造时捕获绑定方法，桩必须打在开菜单之前。
    called = []
    monkeypatch.setattr(window, "_choose_files", lambda: called.append(True))
    QTest.mouseClick(window.add_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert [row.title for row in window._add_menu.rows] == [
        "文件", "目标", "计划", "反馈"]
    assert len(window._add_menu.rules) == 1
    # 点「文件」直接进文件选择流程，不再经过「添加文件/打开文件夹」那层子菜单。
    window._add_menu.rows[0].click()
    QApplication.processEvents()
    assert called == [True]
    note = tmp_path / "task.txt"
    note.write_text("具体任务", encoding="utf-8")
    window._add_files([str(note)])
    class IdleThread:
        def __init__(self, *, target, daemon=None, **kwargs):
            self.target = target
        def start(self):
            pass
        def join(self, timeout=None):
            pass
    monkeypatch.setattr(desktop_glass.threading, "Thread", IdleThread)
    window.input.setPlainText("请处理附件")
    window.send()
    assert window._turn_attachment_context.startswith("用户添加的文件：\n")
    payload = json.loads(window._turn_attachment_context.split("用户添加的文件：\n", 1)[1])
    assert payload == [{"path": str(note.resolve()), "content": "具体任务"}]
    assert window.conversation.history[0].content == "请处理附件"
    window.busy = False


def test_goal_plan_and_feedback_menu_actions(window, monkeypatch):
    # 目标/反馈是仅有的两处**多行**输入：这里既验证文案，也钉住它们确实走多行分支。
    seen = []

    def fake_ask(title, initial, placeholder, accept, *, multiline=False, hint=""):
        seen.append((title, multiline))
        return "检查质量" if title == "长期任务目标" else "请减少冗余"

    monkeypatch.setattr(window, "_ask_text", fake_ask)
    window._edit_goal()
    assert window.goal_text == "检查质量"
    assert seen[-1] == ("长期任务目标", True)
    assert window._settings.value(window._goal_key(window.project)) == "检查质量"
    window._toggle_plan_mode()
    assert window.plan_mode and window.plan_badge.isVisible()
    assert not window.permission_menu.isEnabled()
    window._toggle_plan_mode()
    assert not window.plan_mode and not window.plan_badge.isVisible()
    assert window.permission_menu.isEnabled()
    window.conversation.add_user("你好")
    window.conversation.add_assistant("你好")
    window.input.setPlainText("保留的草稿")
    class IdleThread:
        def __init__(self, **kwargs):
            pass
        def start(self):
            pass
    monkeypatch.setattr(desktop_glass.threading, "Thread", IdleThread)
    window._send_feedback()
    assert window.conversation.history[-1].content == "关于当前会话的反馈：\n请减少冗余"
    assert "检查质量" in window._turn_attachment_context
    assert window.input.toPlainText() == "保留的草稿"
    window.busy = False
    window._settings.remove(window._goal_key(window.project))


def test_plan_menu_reaches_read_only_agent_mode(window, monkeypatch):
    modes = []
    class InspectingAgent:
        def __init__(self, *args, permission_engine, **kwargs):
            modes.append(permission_engine.mode)
        async def run(self, conv):
            conv.add_assistant("只读计划")
            yield SimpleNamespace(text="只读计划", tool=None, notice=None, err=None)
    monkeypatch.setattr(desktop_loop, "Agent", InspectingAgent)
    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: object())
    window._toggle_plan_mode()
    window.input.setPlainText("检查项目并制定计划")
    window.send()
    deadline = time.monotonic()+5
    while window.busy and time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
    assert modes == ["plan"]
    assert not window.busy


@pytest.mark.parametrize("size", [(940, 640), (1280, 820), (1660, 960)])
def test_welcome_and_chat_layout(window, size):
    window.resize(*size)
    QTest.qWait(40)
    assert_composer_visible(window)
    window._set_chat_mode(True)
    window._append("长回答。"*200)
    assert_composer_visible(window)
    assert window.transcript.isVisible()
    assert window.transcript.geometry().bottom() < window.compose_group.geometry().top()


@pytest.mark.parametrize("size", [(1045, 625), (1280, 820), (1660, 960)])
@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_composer_keeps_responsive_width_and_message_edges(window, size, appearance):
    """输入卡片居中缩放，长消息与卡片两侧对齐，滚动条位于卡片外。"""
    from dataclasses import replace
    assert window._apply_settings(replace(window.preferences, theme=appearance), changed_fields={"theme"})
    window.resize(*size)
    window._set_chat_mode(True)
    window._start_message("user", "这是一条较长的用户问题。"*100)
    window._start_message("assistant", "这是一条较长的 AI 答复。"*100)
    QApplication.processEvents()
    QTest.qWait(40)
    window._layout_stage()
    QApplication.processEvents()

    composer = window.composer.mapTo(window.stage, QPoint(0, 0))
    composer_right = window.composer.mapTo(window.stage, QPoint(window.composer.width(), 0)).x()
    stage_width = window.stage.width()
    assert window.composer.width() <= desktop_glass.COMPOSER_WIDTH
    # 输入卡右缘**不必**给滚动条让位：滚动条只铺到消息列表的底部（也就是
    # 输入卡的上边缘），两者不会真正重叠；需要避开滚动条的是消息列，阅读留白
    # 已经单独扣掉了滚动条宽度。
    bar = window.transcript.verticalScrollBar()
    bar_bottom = bar.mapTo(window.stage, QPoint(0, bar.height())).y()
    assert bar_bottom <= window.compose_group.y() + 1
    assert stage_width - composer_right >= desktop_glass.COMPOSER_COMPACT_SIDE_MARGIN - 1
    # 输入卡片严格水平居中：两侧空白相等（不再是 16% 的阅读通道）。
    assert abs(composer.x() - (stage_width - composer_right)) <= 1

    user, assistant = window.transcript.messages
    user_right = user.user_bubble.mapTo(window.stage, QPoint(user.user_bubble.width(), 0)).x()
    assistant_left = assistant.body.mapTo(window.stage, QPoint(0, 0)).x()
    # 气泡仍与输入框左右对齐（transcript 跟随 composer，因此也跟着居中）。
    assert abs(user_right - composer_right) <= 2
    assert abs(assistant_left - composer.x()) <= 2


@pytest.mark.parametrize("width", [1100, 1440, 1660])
@pytest.mark.parametrize("chat", [False, True])
def test_composer_stays_centered_after_sidebar_toggle(window, width, chat):
    """侧栏显示/隐藏改变主区域宽度后，输入框仍严格水平居中。

    这里检查默认 268px 宽度下的开关；拖拽另有专门的交互用例。
    可用宽度变了，居中不能偏。消息列仍与
    composer 对齐，而滚动区铺到舞台右缘，滚动条贴着窗口边。
    """
    window.resize(width, 960)
    window._set_chat_mode(chat)
    QApplication.processEvents()
    for visible in (True, False):
        if window.navigation_sidebar.is_collapsed() == visible:
            window._toggle_sidebar()
            QApplication.processEvents()
        QTest.qWait(40)
        assert (not window.navigation_sidebar.is_collapsed()) is visible
        left = window.composer.mapTo(window, QPoint()).x()
        right = left + window.composer.width()
        stage_left = window.stage.mapTo(window, QPoint()).x()
        stage_width = window.stage.width()
        inset = left - stage_left
        trailing = stage_width - inset - window.composer.width()
        assert abs(inset - trailing) <= 1, f"左侧 {inset} / 右侧 {trailing} 不居中"
        # 输入卡片始终落在主区域里（侧栏收起时主区域从窗口左缘开始）。
        panel_left = window.main_panel.mapTo(window, QPoint()).x()
        panel_right = panel_left + window.main_panel.width()
        assert panel_left <= left < right <= panel_right
        assert window.transcript.viewport().mapTo(window, QPoint()).x() == left
        bar = window.transcript.verticalScrollBar()
        bar_right = bar.mapTo(window, QPoint()).x() + bar.width()
        assert abs(bar_right - (stage_left + stage_width)) <= 1


@pytest.mark.parametrize("size", [(1045, 625), (1280, 820), (1660, 960)])
def test_starting_a_chat_only_moves_the_composer_down(window, size):
    """开始对话后输入框仅移到底部，宽度与居中规则与欢迎页保持一致。"""
    window.resize(*size)
    QApplication.processEvents()
    window._layout_stage()
    QApplication.processEvents()
    before = window.composer.mapTo(window.stage, QPoint(0, 0))
    width_before = window.composer.width()
    lane = window.stage.width()
    scrollbar = window.transcript.verticalScrollBar().sizeHint().width()
    gutter_before = desktop_glass.composer_gutter(
        scrollbar, min_margin=desktop_glass.COMPOSER_SIDE_MARGIN,
    )
    expected_before = min(desktop_glass.COMPOSER_EMPTY_WIDTH, lane - 2 * gutter_before)
    assert abs(before.x() - (lane - width_before) / 2) <= 1, "空会话输入框必须居中"
    assert width_before == expected_before

    window._set_chat_mode(True)
    QApplication.processEvents()
    window._layout_stage()
    QApplication.processEvents()
    after = window.composer.mapTo(window.stage, QPoint(0, 0))
    lane = window.stage.width()
    gutter_after = desktop_glass.composer_gutter(
        scrollbar, scroll_gap=window.transcript.SCROLL_GAP,
        min_margin=desktop_glass.COMPOSER_SIDE_MARGIN,
    )
    expected = min(desktop_glass.COMPOSER_WIDTH, lane - 2 * gutter_after)
    assert window.composer.width() == expected, "对话态先吃留白再收窄，宽屏封顶"
    assert window.composer.width() == width_before, "开始对话前后输入框宽度应保持一致"
    assert abs(after.x() - (lane - expected) / 2) <= 1, "对话态输入框必须居中"
    assert after.y() > before.y()


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_composer_preserves_reference_gaps_and_caps_on_wide_screens(window, appearance):
    """缩窗时输入卡先吃留白到最小侧边距再收窄，宽屏封顶，并始终居中。"""
    from dataclasses import replace
    assert window._apply_settings(replace(window.preferences, theme=appearance), changed_fields={"theme"})
    window._set_chat_mode(True)
    QApplication.processEvents()
    scrollbar = window.transcript.verticalScrollBar().sizeHint().width()
    gutter = desktop_glass.composer_gutter(
        scrollbar, scroll_gap=window.transcript.SCROLL_GAP,
        min_margin=desktop_glass.COMPOSER_SIDE_MARGIN,
    )
    widths = []
    for size in [(960, 625), (1045, 625), (1280, 820), (1706, 1020), (1920, 1080), (2560, 1440)]:
        window.resize(*size)
        QApplication.processEvents()
        window._layout_stage()
        QApplication.processEvents()
        widths.append(window.composer.width())
        lane = window.stage.width()
        expected = min(desktop_glass.COMPOSER_WIDTH, lane - 2 * gutter)
        assert abs(window.composer.width() - expected) <= 1, f"{size}: 车道 {lane} 宽度不符"
        assert window.composer.width() < window.stage.width()
        # 严格居中：宽度封顶后多出来的空间平分到两侧。
        left = window.compose_group.x()
        assert abs(left - (lane - left - window.composer.width())) <= 1
        assert min(left, lane - left - window.composer.width()) >= gutter - 1
    assert widths == sorted(widths), "窗口变宽时输入卡不许变窄"
    assert widths[0] < desktop_glass.COMPOSER_WIDTH, "窄窗口应触发先吃留白后的收窄"
    assert widths[-3:] == [desktop_glass.COMPOSER_WIDTH]*3


def test_empty_session_matches_reading_width_and_centering(window):
    """空会话（欢迎页）输入卡宽度与对话态对齐并保持居中。"""
    from dataclasses import replace
    assert desktop_glass.COMPOSER_EMPTY_WIDTH == desktop_glass.COMPOSER_WIDTH == 738
    assert window._apply_settings(replace(window.preferences, theme="light"), changed_fields={"theme"})
    assert window.showing_chat is False
    window.resize(1636, 960)
    _fix_workspace_width(window)
    scrollbar = window.transcript.verticalScrollBar().sizeHint().width()
    for opened in (False, True):
        window.file_workspace.set_open(opened)
        QApplication.processEvents()
        QTest.qWait(60)
        window._layout_stage()
        QApplication.processEvents()
        assert window.file_workspace.isVisible() is opened
        lane = window.stage.width()
        left = window.compose_group.x()
        width = window.compose_group.width()
        right = lane - left - width
        assert abs(left - right) <= 1, f"面板={opened}: 空会话必须居中（左 {left} / 右 {right}）"
        if opened:
            gutter = desktop_glass.composer_gutter(scrollbar, min_margin=desktop_glass.COMPOSER_COMPACT_SIDE_MARGIN)
            expected = min(desktop_glass.COMPOSER_PANEL_WIDTH, lane - 2 * gutter)
        else:
            gutter = desktop_glass.composer_gutter(scrollbar, min_margin=desktop_glass.COMPOSER_SIDE_MARGIN)
            expected = min(desktop_glass.COMPOSER_EMPTY_WIDTH, lane - 2 * gutter)
        assert abs(width - expected) <= 1, f"面板={opened}: 宽度 {width} ≠ {expected}"
    window.file_workspace.set_open(False)
    # 发出第一条消息进入对话态后，宽度与居中规则保持一致。
    window._set_chat_mode(True)
    QApplication.processEvents()
    window._layout_stage()
    QApplication.processEvents()
    lane = window.stage.width()
    chat_gutter = desktop_glass.composer_gutter(
        scrollbar, scroll_gap=window.transcript.SCROLL_GAP,
        min_margin=desktop_glass.COMPOSER_SIDE_MARGIN,
    )
    assert window.compose_group.width() == min(desktop_glass.COMPOSER_WIDTH, lane - 2 * chat_gutter)
    # 对话态面板关着时仍居中。
    left = window.compose_group.x()
    assert abs(left - (lane - left - window.compose_group.width())) <= 1


def test_composer_eats_the_gutter_before_it_narrows(window):
    """挤压顺序：**先吃留白，再收宽度**，全程左右留白相等。

    车道收窄时卡片先保持宽度、两侧留白一起被吃掉；留白收到 gutter 之后卡片
    才开始收窄。面板展开时封顶是 COMPOSER_PANEL_WIDTH（录屏 1174 物理
    ÷1.5 ≈ 783），不再沿用 900：参考录屏里面板一开卡片就收窄一截，而且
    左右留白始终相等（245/97 物理两种情况都是对称的）。
    """
    window.resize(1427, 988)
    window._set_chat_mode(True)
    QApplication.processEvents()
    capped = desktop_glass.COMPOSER_PANEL_WIDTH
    margin = desktop_glass.COMPOSER_COMPACT_SIDE_MARGIN
    scrollbar = window.transcript.verticalScrollBar().sizeHint().width()
    gutter = desktop_glass.composer_gutter(scrollbar, scroll_gap=window.transcript.SCROLL_GAP)
    narrow_started = False
    for panel in (360, 500, 584, 660, 800, 1026):
        _fix_workspace_width(window, panel)
        window.file_workspace.set_open(True)
        QApplication.processEvents()
        QTest.qWait(40)
        window._layout_stage()
        QApplication.processEvents()
        lane = window.stage.width()
        left = window.compose_group.x()
        width = window.compose_group.width()
        right = lane - left - width
        assert abs(left - right) <= 1, f"面板 {panel}: 左 {left} / 右 {right} 不居中"
        assert min(left, right) >= margin - 1, f"面板 {panel}: 贴住了车道边"
        expected = min(capped, lane - 2*gutter)
        if lane - 2*gutter >= capped:
            assert width == capped, f"面板 {panel}: 车道 {lane} 还宽，卡片不该变窄"
        else:
            narrow_started = True
            assert width == expected, f"面板 {panel}: 触底后宽度 {width} ≠ {expected}"
    assert narrow_started, "用例没有覆盖到'触底后收窄'这一段"
    window.file_workspace.set_open(False)


def _fix_workspace_width(window, width=360):
    """把右侧面板固定成指定宽度，避免读到本机真实记住的宽度。"""
    splitter = window.workspace_splitter
    splitter.preferred_width = width
    splitter.reflow()
    QApplication.processEvents()


def test_opening_the_workspace_narrows_the_composer_but_keeps_it_centered(window):
    """面板展开：卡片收窄一档（900→780），但左右留白始终相等。

    右侧面板是 `workspace_splitter` 的第二个 pane。参考录屏（用户 2026-11-01
    第二次给的录屏）里，面板收起时卡片 1356 物理（≈904 逻辑）、展开后同一列里
    收到 1174 物理（≈783 逻辑），两次测量左右留白都相等（422/420 与 245/97）。
    曾经把左缘钉在 gutter（"再往左靠点"），封顶后多出来的空间全留在面板一侧，
    宽窗口下变成左 43 / 右 137 的偏心——被这支录屏否掉了。
    """
    window.resize(1636, 960)
    window._set_chat_mode(True)
    _fix_workspace_width(window)
    scrollbar = window.transcript.verticalScrollBar().sizeHint().width()
    compact_gutter = desktop_glass.composer_gutter(scrollbar, scroll_gap=window.transcript.SCROLL_GAP)
    single_gutter = desktop_glass.composer_gutter(
        scrollbar, scroll_gap=window.transcript.SCROLL_GAP,
        min_margin=desktop_glass.COMPOSER_SIDE_MARGIN,
    )
    widths = {}
    for sidebar in (True, False):
        if window.navigation_sidebar.isHidden() == sidebar:
            window._toggle_sidebar()
            QApplication.processEvents()
        QTest.qWait(40)
        for opened in (False, True):
            window.file_workspace.set_open(opened)
            QApplication.processEvents()
            QTest.qWait(60)
            window._layout_stage()
            QApplication.processEvents()
            assert window.file_workspace.isVisible() is opened
            lane = window.stage.width()
            left = window.compose_group.x()
            right = lane - left - window.compose_group.width()
            cap = desktop_glass.COMPOSER_PANEL_WIDTH if opened else desktop_glass.COMPOSER_WIDTH
            gutter = compact_gutter if opened else single_gutter
            assert abs(left - right) <= 1, f"侧栏={sidebar} 面板={opened}: 左 {left} / 右 {right} 不居中"
            assert min(left, right) >= gutter - 1, f"侧栏={sidebar} 面板={opened}: 留白侵入 gutter"
            expected = min(cap, lane - 2 * gutter)
            assert window.compose_group.width() == expected
            widths[(sidebar, opened)] = (window.compose_group.width(), lane)
    # 车道够宽时，收起与展开分别按各自封顶居中；挤到触底后两者都等于 车道-2*gutter。
    closed_width, closed_lane = widths[(True, False)]
    open_width, open_lane = widths[(True, True)]
    if closed_lane - 2 * single_gutter >= desktop_glass.COMPOSER_WIDTH:
        assert closed_width == desktop_glass.COMPOSER_WIDTH
        assert open_width == min(desktop_glass.COMPOSER_PANEL_WIDTH, open_lane - 2 * compact_gutter)
    window.file_workspace.set_open(False)


def test_composer_margins_stay_within_the_gutter_when_the_lane_is_squeezed(window):
    """聊天列被挤窄时左右留白都不许归零，且始终相等。

    面板展开后封顶降到 COMPOSER_PANEL_WIDTH，车道挤到封顶以下后左右留白
    同为 gutter；无论哪一档，卡片都不贴死任何一边。
    """
    window._set_chat_mode(True)
    window.file_workspace.set_open(True)
    for size in ((1636, 960), (1280, 860), (1100, 820), (960, 780)):
        window.resize(*size)
        _fix_workspace_width(window)
        QApplication.processEvents()
        window._layout_stage()
        QApplication.processEvents()
        lane = window.stage.width()
        left = window.compose_group.x()
        right = lane - left - window.compose_group.width()
        assert abs(left - right) <= 1, f"{size}: 左 {left} / 右 {right} 不居中"
        assert min(left, right) >= desktop_glass.COMPOSER_COMPACT_SIDE_MARGIN - 1, f"{size} 贴住了车道边"


def test_prompt_input_grows_with_its_content(window):
    """输入框曾被打死在 43px：多行内容只显示一行，也不随内容长高。"""
    box = window.input
    QApplication.processEvents()
    assert box.height() == box.BASE_HEIGHT

    box.setPlainText("一\n二\n三")
    QApplication.processEvents()
    assert box.height() == box.BASE_HEIGHT + 2 * box.fontMetrics().height()


def test_prompt_input_shrinks_back_when_lines_go_away(window):
    box = window.input
    pitch = box.fontMetrics().height()

    box.setPlainText("\n".join(f"第 {index} 行" for index in range(4)))
    QApplication.processEvents()
    assert box.height() == box.BASE_HEIGHT + 3 * pitch

    box.setPlainText("只剩一行")
    QApplication.processEvents()
    assert box.height() == box.BASE_HEIGHT

    box.setPlainText("一\n二\n三")
    QApplication.processEvents()
    box.clear()
    QApplication.processEvents()
    assert box.height() == box.BASE_HEIGHT


def test_prompt_input_caps_its_height_and_falls_back_to_scrolling(window):
    box = window.input
    box.setPlainText("\n".join(f"第 {index} 行" for index in range(40)))
    QApplication.processEvents()
    assert box.height() == box._max_height()
    assert box.verticalScrollBar().maximum() > 0


def test_prompt_input_counts_soft_wrapped_lines(window):
    """自动换行折出来的行不发 textChanged，只改文档尺寸 —— 同样要长高。"""
    box = window.input
    box.setPlainText("z" * (box.viewport().width() * 3))
    QApplication.processEvents()
    assert box._visual_line_count() > 1
    assert box.height() > box.BASE_HEIGHT


PROMPT_LIKE_TEXT = "她站在风雪呼啸的雪原中，浑身覆盖着未化的积雪站住。\n" * 6 \
    + "背景是一片一望无际的冰封荒原，远处的山峦在风雪中只剩下朦胧的轮廓。"


def test_prompt_input_growth_keeps_min_max_consistent(window):
    """长 prompt 连续长高时 min/max 约束不能写岔。

    `setFixedHeight` 在 min/max 两次赋值之间会触发同步重排，重入的 resizeEvent
    曾把约束留在 min=263/max=123 的矛盾状态，布局随即把输入框排进工具栏，
    文字盖住模型按钮、末行被面板裁掉。
    """
    box = window.input
    box.setPlainText(PROMPT_LIKE_TEXT)
    QTest.qWait(60)
    assert box.minimumHeight() == box.maximumHeight() == box.height()

    toolbar = window.toolbar.geometry()
    assert not box.geometry().intersects(toolbar)
    assert box.geometry().bottom() < toolbar.top()
    group = window.compose_group.geometry()
    assert group.height() >= window.compose_layout.sizeHint().height()


def test_prompt_input_growth_pushes_the_composer_up(window):
    box = window.input
    window._set_chat_mode(True)
    QApplication.processEvents()
    window._layout_stage()
    QApplication.processEvents()
    composer_before = window.compose_group.height()
    transcript_before = window.transcript.height()

    box.setPlainText("\n".join(f"第 {index} 行" for index in range(6)))
    # The editor measures once after Qt finishes wrapping; the composer then
    # consumes that height in its own queued layout pass.
    QTest.qWait(30)

    assert window.compose_group.height() > composer_before
    assert window.transcript.height() < transcript_before


@pytest.mark.parametrize("size", [(940, 640), (1280, 820)])
def test_composer_geometry_stays_stable_through_response_and_status(window, monkeypatch, size):
    class IdleThread:
        def __init__(self, **kwargs):
            pass
        def start(self):
            pass
    monkeypatch.setattr(desktop_glass.threading, "Thread", IdleThread)
    window.resize(*size)
    window._set_chat_mode(True)
    window.conversation.add_user("问题")
    window._start_message("user", "问题")
    window._start_message("assistant")
    QTest.qWait(50)

    def bounds():
        QApplication.processEvents()
        return (
            window.composer.mapTo(window.stage, QPoint(0, 0)), window.composer.size(),
            window.permission_menu.geometry(),
            window.provider_menu.geometry(), window.capability_menu.geometry(),
            window.send_controls.geometry(),
        )
    def assert_ring_anchored(ring_rect, base_rect):
        assert ring_rect.right() == base_rect.right()
        assert abs(ring_rect.center().y() - base_rect.center().y()) <= 1
        assert window.composer.rect().contains(ring_rect)

    idle = bounds()
    idle_ring = window.context_ring.geometry()
    window._launch_turn()
    assert window.send_controls.currentWidget() is window.stop_button
    assert window.stop_button.isVisible()
    assert bounds() == idle
    assert window.context_ring.geometry() == idle_ring
    for text in ("正在回答。", "\n```python\nprint('hello')\n```\n" * 15):
        window.messages.put(("event", SimpleNamespace(text=text, tool=None, notice=None, err=None,
                                                       input_tokens=1234, output_tokens=56)))
        window._drain()
        window._layout_stage()
        assert bounds() == idle
        assert_ring_anchored(window.context_ring.geometry(), idle_ring)
    window._set_status("正在处理工具结果…")
    assert window.status.isHidden()
    assert bounds() == idle
    window._set_status("无法打开会话：[Errno 2] No such file or directory: conversation.jsonl")
    assert window.status.isHidden()
    assert bounds() == idle
    window.messages.put(("finished",))
    window._drain()
    assert window.send_controls.currentWidget() is window.send_button
    assert window.send_button.isVisible()
    assert "输入" in window.status.text()
    assert bounds() == idle
    assert_ring_anchored(window.context_ring.geometry(), idle_ring)
    window._set_status("很长的状态提示：" + "文件路径/" * 200)
    assert bounds() == idle
    window.total_input_tokens = window.total_output_tokens = 0
    window._set_status("会话已删除", timeout_ms=50)
    assert wait_until(window.status.isHidden, timeout=.5)
    assert bounds() == idle


def test_window_backdrop_and_text_opacity(window):
    assert window.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert window.windowOpacity() == 1.0
    image = window.grab().toImage()
    ratio = image.devicePixelRatio()
    # 窗口自己铺满整块底：没选壁纸时是 `page` 那张纸，选了壁纸时是那张照片。
    # 两种情况都必须 alpha=255 —— `WA_TranslucentBackground` 只负责让圆角外沿透明，
    # 窗内任何一处漏成半透明都会直接透出桌面（曾经是"玻璃"的默认档，现已改成纸张）。
    assert window._background_pixmap.isNull()
    for x, y in ((15, 220), (500, 160), (1100, 200)):
        alpha = image.pixelColor(round(x*ratio), round(y*ratio)).alpha()
        assert alpha == 255, f"窗口底色没铺满，({x}, {y}) 处 alpha={alpha}"
    # 顶栏不透明是刻意的：壁纸再花，面包屑那一条也不透出背景。
    # 顶栏只在**右侧**、不横跨整窗，所以采样点要落在它自己的几何范围内。
    top_y = round((window.topbar.height() - 6) * ratio)
    origin = window.topbar.mapTo(window, QPoint(0, 0))
    assert image.pixelColor(round((origin.x() + 40)*ratio), top_y).alpha() == 255
    assert image.pixelColor(round((origin.x() + window.topbar.width() - 40)*ratio), top_y).alpha() == 255
    if sys.platform == "win32" and has_real_windowing():
        # 主窗口不要亚克力：模糊是整块矩形铺的、不认逐像素 alpha，会在圆角外侧
        # 的透明区留下一片桌面残影。纸面不透明，模糊本来也没有露头的地方。
        assert window.acrylic_enabled is False
    assert window.input.viewport().autoFillBackground() is False
    assert "rgba" in window.styleSheet()


def test_topbar_breadcrumb_removed_and_sidebar_toggle_remains_usable(window):
    """各主题采用新版顶部布局：侧栏开关仍可用，顶栏项目面包屑已删除。"""
    assert window.side_toggle.objectName() == "shellDestination"
    assert window.side_toggle.text() == ""
    assert window.side_toggle.parent() is window.window_bar
    assert window.side_toggle.toolTip() == "导航栏 · Ctrl+\\"
    assert not hasattr(window, "crumb_project")
    assert window.chat_title.text() == "新会话"
    assert window.chat_title.isHidden()
    assert not window.busy

    window.side_toggle.click()
    QApplication.processEvents()
    assert window.navigation_sidebar.is_collapsed()   # 开关仍然有效
    assert window.left_rail.isVisible()
    window.side_toggle.click()
    QApplication.processEvents()
    assert not window.navigation_sidebar.is_collapsed()


def test_topbar_covers_only_the_right_column(window):
    """顶栏属于右侧栏：只覆盖右侧面板顶部，左侧侧栏保持整窗全高。

    这是用户明确纠正过的一条——「顶部不透明是对右侧面板说的」。
    顶栏一旦又变回全宽，或侧栏被顶栏挤下去，这条就会红。
    """
    QApplication.processEvents()
    side_origin = window.navigation_sidebar.mapTo(window, QPoint(0, 0))
    bar_origin = window.topbar.mapTo(window, QPoint(0, 0))

    # 整窗标题栏（window_bar）横跨全宽，侧栏从它下沿开始、一直到窗口底部。
    assert side_origin.y() == window.window_bar.height()
    assert window.navigation_sidebar.height() == window.height() - window.window_bar.height()
    assert bar_origin.x() >= window.navigation_sidebar.width()    # 顶栏从侧栏右缘起
    # 顶栏在整窗标题栏（window_bar）之下，不再贴窗口上沿。
    assert bar_origin.y() == window.window_bar.height()
    assert window.topbar.width() < window.width()   # 不是全宽


def test_capability_mode_is_settable_from_the_composer_dropdown(window):
    """能力模式的入口是输入栏那个下拉（顶栏的 ⚡ Spark 已删除）。"""
    assert not hasattr(window, "spark_badge")
    assert not hasattr(window, "_capability_menu_from_topbar")
    window._pick_capability("thorough")

    assert window.capability_mode == "thorough"
    assert window.capability_menu.currentData() == "thorough"   # 输入栏那侧同步
    assert window.preferences.capability_mode == "thorough"     # 落进偏好


def test_topbar_copy_full_text_hits_the_clipboard(window):
    """「复制全文」现在挂在侧栏 ⋯ 菜单里，功能仍然可用。"""
    window.conversation.add_user("第一个问题")
    window.conversation.add_assistant("第一条回复")
    window.conversation.add_user("第二个问题")
    window.conversation.add_assistant("第二条回复")

    window._copy_conversation()
    text = QApplication.clipboard().text()
    assert "你：\n第一个问题" in text
    assert "CodePulse：\n第二条回复" in text


def test_topbar_drops_the_three_icon_capsule(window):
    """三枚图标的胶囊（复制 / 回退 / 面板）已按用户要求移除。

    复制在消息悬停菜单里，回退在变更卡片上。
    """
    assert not hasattr(window, "topbar_group")
    assert not hasattr(window, "icon_copy")
    assert not hasattr(window, "icon_convert")
    assert not hasattr(window, "icon_panel")
    assert not hasattr(window, "_copy_last_reply")


def test_topbar_drops_the_dead_share_spark_more_buttons(window):
    """顶栏右侧那三枚（分享 / Spark / ⋯）与面包屑末尾的「●」已整组删除。

    它们在最近几版里一直是无条件隐藏的死件：会话动作在侧栏 ⋯ 与会话右键菜单里，
    能力模式在输入栏那个下拉里（同一份 `capability_mode`）。顶栏右侧只剩
    「● 状态 + 面板开关 + − □ ×」。
    """
    for name in ("share_button", "spark_badge", "more_button", "crumb_dot", "crumb_project"):
        assert not hasattr(window, name), f"顶栏的 {name} 是死件，别再加回来"
    assert not hasattr(window, "_share_menu") and not hasattr(window, "_more_menu")
    assert not hasattr(window, "_capability_menu_from_topbar")
    assert window.window_controls.parent() is window.window_bar


def test_wallpaper_panels_touch_and_navigation_is_whiter(window):
    from codepulse.desktop.theme import desktop_theme as theme

    window.apply_theme(theme.LIGHT)
    background = QPixmap(8, 8)
    background.fill(QColor(25, 88, 155))
    window._background_pixmap = background
    window._background_cache_key = None
    window.update()
    QTest.qWait(40)
    assert window.right_column.x() == window.navigation_sidebar.x() + window.navigation_sidebar.width()
    image = window.grab().toImage()
    ratio = image.devicePixelRatio()
    y = round(window.height() * .52 * ratio)
    side_edge = window.navigation_sidebar.x() + window.navigation_sidebar.width()
    # 右侧 8px 是新外壳的留白（`MAIN_PANEL_MARGIN`），主体卡片到那里就结束了：
    # 取样点要收进卡内，否则量到的是外壳底色而不是隔着薄纱的内容区。
    from codepulse.desktop.shell.desktop_window_shape import MAIN_PANEL_MARGIN

    colors = [image.pixelColor(round(x*ratio), y) for x in
              (side_edge-5, side_edge+5, window.width()-MAIN_PANEL_MARGIN-5)]
    # The reference gray stays opaque over wallpaper, without a blue tint leaking through.
    assert colors[0] == theme.token_color('sidebar'), colors[0].name()
    assert colors[0].red() > colors[1].red() + 20, "侧栏应当比内容区更白"
    # 内容区隔着薄纱仍然透出壁纸的色偏（这张是蓝色），这就是"贴在一起但不同层"。
    assert colors[1].blue() > colors[1].red() + 15, colors[1].name()
    assert abs(colors[1].red()-colors[2].red()) <= 2
    assert background.toImage().pixelColor(0, 0).red() == 25


def test_sidebar_keeps_default_width_and_visibility_when_window_changes(window):
    """窗口变窄或变宽均不自动改变侧栏的尺寸和显隐。"""
    assert window.navigation_sidebar.width() == 258
    window.resize(1420, 900)
    QApplication.processEvents()
    assert window.navigation_sidebar.isVisible()
    assert window.navigation_sidebar.width() == 258
    window._toggle_sidebar()
    QApplication.processEvents()
    assert window.navigation_sidebar.is_collapsed()
    window._toggle_sidebar()
    QApplication.processEvents()
    assert not window.navigation_sidebar.is_collapsed()
    window.file_workspace.set_open(True)
    window.resize(1000, 800)
    QApplication.processEvents()
    window._layout_stage()
    QApplication.processEvents()
    assert not window.navigation_sidebar.is_collapsed()
    assert window.navigation_sidebar.width() == 258
    window._toggle_sidebar()
    assert window.navigation_sidebar.is_collapsed()
    window.resize(1420, 900)
    QApplication.processEvents()
    window._layout_stage()
    QApplication.processEvents()
    assert window.navigation_sidebar.is_collapsed()
    assert window.navigation_sidebar.width() == 50


def test_reference_message_footer_stays_visible_without_pin(window):
    from dataclasses import replace
    from codepulse.llm import ToolUseBlock
    assert window._apply_settings(replace(window.preferences, theme="dark"),
                                  changed_fields={"theme"})
    window.conversation.add_user("检查这个文件")
    window.conversation.add_assistant("先读取", tool_uses=[ToolUseBlock("read", "read", {"path": "README.md"})])
    window.conversation.add_tool_result("read", "已读取")
    window.conversation.add_assistant("文件 `README.md` 已检查，**保留原有记录**。")
    original = list(window.conversation.history)
    window._render_conversation()
    window._set_chat_mode(True)
    QApplication.processEvents()
    QTest.qWait(80)
    window._layout_stage()
    QApplication.processEvents()
    user, answer = window.transcript.messages
    activity = answer.activity
    # 操作条数走无障碍描述，不挂 tooltip：摘要行是点击开关，悬停气泡会盖住
    # 正上方的对话正文。
    assert "1次操作" in activity.summary_toggle.accessibleDescription()
    assert answer.footer_slot.isVisible() and answer.body.isVisible()
    activity.summary_toggle.click()
    assert user.user_bubble.height() <= 48   # 单行高度（含上下内边距）
    assert answer.column_layout.indexOf(answer.footer_slot) >= 0
    assert answer.footer.isVisible()
    # 底框本身常驻（"固定"按钮已删，不靠它撑住），时间与复制入口都常驻。
    assert answer.time_label.isVisible() and answer.copy_button.revealed
    before = answer.geometry()
    QApplication.sendEvent(answer.column, QEnterEvent(QPointF(), QPointF(), QPointF()))
    QApplication.processEvents()
    assert answer.footer.isVisible()
    assert answer.time_label.isVisible() and answer.copy_button.revealed
    assert answer.geometry() == before
    QApplication.sendEvent(answer.column, QEvent(QEvent.Type.Leave))
    QApplication.processEvents()
    assert answer.time_label.isVisible() and answer.copy_button.revealed
    assert answer.footer_slot.y() >= answer.body.geometry().bottom()
    assert not hasattr(answer, "pin_button")
    assert activity.process_content.isVisible()
    assert "1次操作" in activity.summary_toggle.accessibleDescription()
    window._render_conversation()
    restored = window.transcript.messages[-1]
    assert not hasattr(restored, "pin_button")
    assert window.conversation.history == original
    assert window._apply_settings(replace(window.preferences, theme="light"),
                                  changed_fields={"theme"})
    assert not hasattr(restored, "pin_button")
    assert not hasattr(restored.activity, "divider"), "过程区不再画分隔线"
    assert restored.column_layout.indexOf(restored.footer_slot) >= 0


def test_reference_inline_code_wraps_and_never_paints_chips_over_fences(window):
    from dataclasses import replace
    assert window._apply_settings(replace(window.preferences, theme="dark"),
                                  changed_fields={"theme"})
    from codepulse.desktop.chat.desktop_chat import ChatMessage
    row = ChatMessage("assistant", "", window)
    row.append("检查 `release-catalog.json`。\n\n```python\nvalue = 1\n```\n\n")
    row.append("`一个很长的行内代码字段名称用于验证窄窗口下的换行` 结束。\n\n```python\na = 1\nb = 2\nc = 3\nd = 4\n```\n")
    row.set_width(230)
    row.resize(230, row.sizeHint().height())
    row.show()
    QApplication.processEvents()
    document = row.body.document()
    chips = []
    for begin, end in row.body._inline_codes:
        cursor = QTextCursor(document)
        cursor.setPosition(begin)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        chips.append(cursor.selectedText())
    assert "release-catalog.json" in chips
    # 单行围栏现在渲染成行内芯片（见 stream_markdown 的约定），所以
    # `value = ...` 这类短行出现在 chips 里是预期行为，不再排除。
    rects = row.body.inline_code_rects()
    assert len(rects) > len(chips)
    assert all(rect.height() > 0 and rect.width() > 0 for rect in rects)
    assert len(row.body._code_cards) == 1
    assert len([button for button in row._code_buttons if not button.isHidden()]) == 1
    assert "结束。" in row.body.toPlainText()
    row.close()
    row.deleteLater()


def test_inline_code_paints_subtle_pills_with_accent_emphasis_in_both_themes(window):
    from dataclasses import replace
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.chat.desktop_chat import ChatMessage
    row = ChatMessage("assistant", "", window)
    row.append("需要继续处理 `lab-agent` 项目吗？\n\n- `desktop/shell/desktop_aether.py` 的定位逻辑同步更新。")
    row.set_width(560)
    row.resize(560, row.sizeHint().height())
    row.show()
    for mode in ("light", "dark", "light"):
        assert window._apply_settings(replace(window.preferences, theme=mode),
                                      changed_fields={"theme"})
        row.apply_appearance(window.preferences)
        QApplication.processEvents()
        document = row.body.document()
        assert len(row.body._inline_codes) == 2
        accents = 0
        for begin, end in row.body._inline_codes:
            cursor = QTextCursor(document)
            cursor.setPosition(begin)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            fmt = cursor.charFormat()
            color = fmt.foreground().color()
            # 少数参考点（路径 / 入口）用 accent 蓝强调，其余保持中性灰正文色。
            assert color in (theme.token_color("inline_code"),
                             theme.token_color("inline_code_accent"))
            accents += color == theme.token_color("inline_code_accent")
            assert fmt.background().style() == Qt.BrushStyle.NoBrush
            assert not fmt.fontUnderline() and not fmt.isAnchor()
        # budget = max(1, 2//4)：`desktop/shell/desktop_aether.py` 命中路径规则拿唯一的强调名额，
        # `lab-agent` 不命中任何规则，保持正文色。
        assert accents == 1
        image = row.body.viewport().grab().toImage()
        scale = image.devicePixelRatio()
        background = image.pixelColor(1, 1)
        pad_x, pad_y = row.body.INLINE_PILL_PROSE_PAD
        for begin, end in row.body._inline_codes:
            for rect in row.body._inline_code_span_rects(
                begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=True
            ):
                sample = image.pixelColor(round((rect.left()+2)*scale),
                                          round((rect.top()+2)*scale))
                assert sample != background, "Inline code must paint a subtle pill background"
    row.close()
    row.deleteLater()


def test_inline_code_link_uses_tinted_pill_and_contains_descenders(window):
    from dataclasses import replace
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.chat.desktop_chat import ChatMessage
    row = ChatMessage("assistant", "", window)
    row.append("路径 `C:\\Users\\admin\\AppData\\Local\\Temp\\codepulse_test_cleanup_20261221_205220.log`")
    row.set_width(760)
    row.resize(760, row.sizeHint().height() + 20)
    row.show()
    for mode in ("light", "dark"):
        assert window._apply_settings(replace(window.preferences, theme=mode),
                                      changed_fields={"theme"})
        row.apply_appearance(window.preferences)
        QApplication.processEvents()
        assert len(row.body._inline_codes) == 1
        begin, end = row.body._inline_codes[0]
        cursor = QTextCursor(row.body.document())
        cursor.setPosition(begin)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        assert cursor.charFormat().isAnchor()
        assert cursor.charFormat().foreground().color() == theme.token_color("link")
        image = row.body.viewport().grab().toImage()
        scale = image.devicePixelRatio()
        background = image.pixelColor(1, 1)
        pad_x, pad_y = row.body.INLINE_PILL_PROSE_PAD
        rects = row.body._inline_code_span_rects(
            begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=True
        )
        assert rects
        pill = rects[0]
        sample = image.pixelColor(round((pill.left() + 2) * scale),
                                  round((pill.top() + 2) * scale))
        assert sample != background
        assert sample.blue() > sample.red(), "Link inline code must use a blue-tinted pill"
        # Full descenders (p, g, y, _) must stay within the pill vertical bounds.
        block = row.body.document().findBlock(begin)
        line = block.layout().lineAt(0)
        origin = row.body.document().documentLayout().blockBoundingRect(block).topLeft()
        baseline = origin.y() + line.y() + line.ascent()
        from PySide6.QtGui import QFontMetricsF
        fm = QFontMetricsF(cursor.charFormat().font().resolve(row.body.document().defaultFont()))
        ink = fm.tightBoundingRect(cursor.selectedText())
        assert pill.top() <= baseline + ink.top()
        assert pill.bottom() >= baseline + ink.bottom()
    row.close()
    row.deleteLater()


def test_streaming_keeps_manual_scroll_position(window):
    from dataclasses import replace
    assert window._apply_settings(replace(window.preferences, theme="dark"),
                                  changed_fields={"theme"})
    window._set_chat_mode(True)
    answer = window._start_message("assistant", "\n".join(f"第 {i} 行回复内容" for i in range(80)))
    QApplication.processEvents()
    window._layout_stage()
    QApplication.processEvents()
    bar = window.transcript.verticalScrollBar()
    assert bar.maximum() > 100
    bar.setValue(80)
    answer.append("\n新的流式内容")
    QApplication.processEvents()
    assert bar.value() == 80


def test_markdown_text_fonts_stay_uniform_after_code_and_stream_deltas(window):
    from PySide6.QtGui import QFont
    message = window._start_message("assistant", "")
    message.append("# 标题\n\n普通正文与 **加粗中文**，以及 `inline code`。\n\n```python\nvalue = 1\n```\n")
    message.append("\n- 列表正文\n\n代码后的普通中文。")
    fragments = []
    block = message.body.document().firstBlock()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and fragment.text().strip():
                fragments.append((fragment.text(), fragment.charFormat()))
            iterator += 1
        block = block.next()
    assert any("代码后的普通中文" in text for text, _ in fragments)
    for _text, fmt in fragments:
        if fmt.fontFixedPitch():
            assert fmt.fontFamilies()[:2] == [typography.CODE_FONT_FAMILY, "Consolas"]
        else:
            assert fmt.fontFamilies() == typography.font_families(message.font_family)
            # 粗体与正文共用同一套 raster 设置（emphasis_font 只钉原生生字面与字重，
            # hinting / 字距跟正文一致，见 test_emphasis_keeps_body_family_spacing_and_raster_settings）。
            assert fmt.fontHintingPreference() == QFont.HintingPreference.PreferFullHinting
    assert any("加粗中文" in text and fmt.fontWeight() == 700 for text, fmt in fragments)
    # The final glyph may have a separate format to leave space before 。.
    assert "inline code" in "".join(text for text, fmt in fragments if fmt.fontFixedPitch())


@pytest.mark.parametrize("photo_size,target_size", [((120, 180), (320, 180)), ((240, 120), (160, 160)),
                                                    ((120, 180), (640, 360))])
def test_wallpaper_fit_preserves_all_four_edges(qapp, photo_size, target_size):
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QPainter

    photo = QPixmap(*photo_size)
    photo.fill(QColor("#515151"))
    w, h = photo_size
    with QPainter(photo) as painter:
        painter.fillRect(0, 0, w, 12, QColor("red"))
        painter.fillRect(0, h-12, w, 12, QColor("green"))
        painter.fillRect(0, 12, 12, h-24, QColor("blue"))
        painter.fillRect(w-12, 12, 12, h-24, QColor("yellow"))
    result = desktop_glass.SilverDesktopApp._compose_background(photo, QSize(*target_size)).toImage()
    tw, th = target_size
    scale = min(tw/w, th/h)
    left, top = (tw-round(w*scale))//2, (th-round(h*scale))//2
    right, bottom = tw-left-1, th-top-1
    assert result.pixelColor(tw//2, top+2) == QColor("red")
    assert result.pixelColor(tw//2, bottom-2) == QColor("green")
    assert result.pixelColor(left+2, th//2) == QColor("blue")
    assert result.pixelColor(right-2, th//2) == QColor("yellow")
    assert result.pixelColor(0, 0).alpha() == 255
    assert result.pixelColor(0, 0) != QColor("white")
    assert photo.toImage().pixelColor(w//2, 0) == QColor("red")


def test_wallpaper_fill_can_preserve_top_or_bottom(qapp):
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QPainter

    photo = QPixmap(60, 180)
    with QPainter(photo) as painter:
        for y, color in ((0, "red"), (60, "green"), (120, "blue")):
            painter.fillRect(0, y, 60, 60, QColor(color))
    for position, color in (("top", "red"), ("center", "green"), ("bottom", "blue")):
        result = desktop_glass.SilverDesktopApp._compose_background(photo, QSize(180, 90), "fill", position)
        assert result.toImage().pixelColor(90, 45) == QColor(color)


@pytest.mark.parametrize('size', [(940, 640), (1280, 820)])
@pytest.mark.parametrize('wallpaper', [False, True])
def test_window_corners_have_filled_background(window, size, wallpaper):
    window.resize(*size)
    background = QPixmap(8, 8)
    background.fill(QColor(25, 88, 155))
    window._background_pixmap = background if wallpaper else QPixmap()
    window._background_cache_key = None
    window.update()
    QTest.qWait(40)
    image = window.grab().toImage()
    ratio = image.devicePixelRatio()
    # Sample safely inside the larger curve, rather than its alpha-blended edge.
    inset = desktop_glass.WINDOW_RADIUS // 2
    for x in (inset, window.width()-inset-1):
        for y in (inset, window.height()-inset-1):
            assert image.pixelColor(round(x*ratio), round(y*ratio)).alpha() == 255
    for x in (0, image.width()-1):
        for y in (0, image.height()-1):
            assert image.pixelColor(x, y).alpha() == 0


def _corner_inset(image):
    """每个角沿对角线走到第一个实心像素的距离（物理像素）。

    直角窗口是 0；圆角窗口约等于 radius*(1-1/√2)*dpr。四个角必须一致——
    用户报过「界面缩小后四个角不一致」，根因是侧栏用样式表的矩形底色把左下
    角盖成了直角。
    """
    width, height = image.width(), image.height()
    insets = {}
    for name, dx, dy in (('tl', 1, 1), ('tr', -1, 1), ('bl', 1, -1), ('br', -1, -1)):
        start_x, start_y = (0 if dx > 0 else width-1), (0 if dy > 0 else height-1)
        for step in range(min(width, height)//2):
            if image.pixelColor(start_x+dx*step, start_y+dy*step).alpha() >= 250:
                insets[name] = step
                break
        else:
            insets[name] = min(width, height)//2
    return insets


@pytest.mark.parametrize('size', [(940, 640), (1280, 820)])
@pytest.mark.parametrize('state', ['sidebar', 'no-sidebar', 'files', 'settings'])
def test_all_four_corners_share_one_curve(window, size, state):
    window.resize(*size)
    QTest.qWait(40)
    if state == 'no-sidebar':
        window.side_toggle.click()
    elif state == 'files':
        window.file_workspace.set_open(True)
    elif state == 'settings':
        window.open_settings()
    QTest.qWait(200 if state != 'settings' else 600)
    image = window.grab().toImage()
    ratio = image.devicePixelRatio()
    insets = _corner_inset(image)
    expected = desktop_glass.WINDOW_RADIUS*(1-1/2**.5)*ratio
    for name, inset in insets.items():
        assert abs(inset-expected) <= 2*ratio, f'{name} 圆角不圆润：{insets}（期望 {expected:.1f}）'
    assert max(insets.values())-min(insets.values()) <= 1, f'四个角不一致：{insets}'


def test_maximized_window_has_square_corners(window):
    window.showMaximized()
    QTest.qWait(120)
    image = window.grab().toImage()
    assert set(_corner_inset(image).values()) == {0}
    window.showNormal()
    QTest.qWait(120)
    assert min(_corner_inset(window.grab().toImage()).values()) > 0


def _corner_edge_runs(image):
    """从角点沿两条边走到第一个实心像素的距离（物理像素）。

    对角内缩量一样，圆弧也可能被画成不同的形状；两条边一起量，才真的证明
    四个角是同一条曲线。
    """
    width, height = image.width(), image.height()
    runs = {}
    for name, dx, dy in (('tl', 1, 1), ('tr', -1, 1), ('bl', 1, -1), ('br', -1, -1)):
        start_x, start_y = (0 if dx > 0 else width-1), (0 if dy > 0 else height-1)
        horizontal = next((step for step in range(min(width, height)//2)
                           if image.pixelColor(start_x+dx*step, start_y).alpha() >= 250), -1)
        vertical = next((step for step in range(min(width, height)//2)
                         if image.pixelColor(start_x, start_y+dy*step).alpha() >= 250), -1)
        runs[name] = (horizontal, vertical)
    return runs


def test_all_four_corners_have_the_same_arc(window):
    """四个角必须是同一条曲线：对角内缩一致，沿两条边的入弧点也一致。

    用户两次截图报「四个角没做到位」，第一次是贴边面板的矩形底色把角盖成
    直角，第二次是 GDI 区域把抗锯齿边切成了台阶。这个用例同时盯住两件事。
    """
    window.resize(940, 640)
    QTest.qWait(120)
    image = window.grab().toImage()
    runs = _corner_edge_runs(image)
    for name, (horizontal, vertical) in runs.items():
        assert horizontal > 0 and vertical > 0, f'{name} 没有圆弧：{runs}'
        assert horizontal == vertical, f'{name} 横竖两条边的入弧点不一致：{runs}'
    widths = {horizontal for horizontal, _ in runs.values()}
    assert max(widths)-min(widths) <= 1, f'四个角弧度不一致：{runs}'


def test_corner_arcs_are_antialiased_not_staircases(window):
    """圆弧边缘要有一圈半透明过渡，不能只有 0/255 两档。

    `SetWindowRgn` 是 1 位掩码，按像素中心取舍，会把抗锯齿边整列切掉——放大
    看就是楼梯，用户截图报的就是这个。主窗口因此不再设区域，外形只由
    `_window_path()` 画；这条用例守住那个决定。
    """
    window.resize(940, 640)
    QTest.qWait(120)
    image = window.grab().toImage()
    ratio = image.devicePixelRatio()
    span = round(desktop_glass.WINDOW_RADIUS*ratio) + 2
    width, height = image.width(), image.height()
    blended = {}
    for name, (left, top) in {'tl': (0, 0), 'tr': (width-span, 0),
                              'bl': (0, height-span), 'br': (width-span, height-span)}.items():
        blended[name] = sum(1 for y in range(top, top+span) for x in range(left, left+span)
                            if 0 < image.pixelColor(x, y).alpha() < 255)
    for name, count in blended.items():
        assert count >= desktop_glass.WINDOW_RADIUS*.75*ratio, f'{name} 圆角没有抗锯齿过渡（只有硬边）：{blended}'
    assert max(blended.values())-min(blended.values()) <= 2, f'四个角的过渡宽度不一致：{blended}'


def test_small_window_keeps_composer_visible_when_sidebar_is_toggled(window):
    window.resize(940, 640)
    QTest.qWait(40)
    window.side_toggle.click()
    QApplication.processEvents()
    assert window.navigation_sidebar.is_collapsed()
    assert_composer_visible(window)
    window.side_toggle.click()
    QApplication.processEvents()
    assert not window.navigation_sidebar.is_collapsed()
    assert_composer_visible(window)


def test_history_restore_and_new_chat(window):
    conv = Conversation()
    conv.add_user("之前的问题")
    conv.add_assistant("之前的回答")
    save_session(str(window.project), "saved", conv, title="已保存的会话")
    window._refresh_sessions()
    window._open_selected_session(window.sessions_box.item(0))
    assert window.session_id == "saved"
    assert window.chat_title.text() == "已保存的会话"
    assert window.chat_title.isVisible()
    assert "之前的回答" in window.transcript.toPlainText()
    assert_composer_visible(window)
    window.new_chat()
    assert window.session_id is None
    assert window.welcome.isVisible()
    assert window.transcript.isHidden()
    assert window.chat_title.text() == "新会话"
    assert window.chat_title.isHidden()
    window.sessions_box.clear()
    window._open_session_by_id("saved")
    assert window.chat_title.text() == "已保存的会话"


def test_first_prompt_sets_a_short_heading_after_assigning_the_session_id(window, monkeypatch):
    class IdleThread:
        def __init__(self, **kwargs):
            pass
        def start(self):
            pass
    monkeypatch.setattr(desktop_glass.threading, "Thread", IdleThread)
    prompt = "调整权限规则与界面行为，保留现有功能并核对所有交互细节"
    window._begin_turn(prompt)
    QApplication.processEvents()
    assert window.session_id
    assert window.chat_title.text() == prompt
    assert window.chat_title.toolTip() == ""
    heading = window.chat_title.text()
    window.busy = False
    window._begin_turn("再补充一个问题")
    assert window.chat_title.text() == heading
    window.busy = False


def _drag_select_title(title):
    """按住左键从标题左端拖到右端，模拟“长按拖选”。"""
    QTest.mousePress(title, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     QPoint(1, title.height() // 2))
    QTest.mouseMove(title, QPoint(title.width() - 1, title.height() // 2))
    QApplication.processEvents()
    QTest.mouseRelease(title, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       QPoint(title.width() - 1, title.height() // 2))
    QApplication.processEvents()


def _title_context_menu(title):
    position = title.rect().center()
    QApplication.sendEvent(title, QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, position, title.mapToGlobal(position)))
    return QApplication.activePopupWidget()


TITLE_TEXT = "这是一段可以按住拖选的会话标题"


def test_session_title_drag_selects_and_menu_copies(window):
    window._set_chat_mode(True)
    window._set_chat_title(TITLE_TEXT)
    QApplication.processEvents()
    title = window.chat_title
    assert title.isVisible()
    # 只有鼠标选区标志：带 TextSelectableByKeyboard 会在标题里画闪烁光标（白杠）。
    flags = title.textInteractionFlags()
    assert flags & Qt.TextInteractionFlag.TextSelectableByMouse
    assert not flags & Qt.TextInteractionFlag.TextSelectableByKeyboard
    title.clear_selection()
    _drag_select_title(title)
    assert title.hasSelectedText()
    assert title.selectedText() == TITLE_TEXT

    QApplication.clipboard().setText("旧内容")
    QTest.keyClick(title, Qt.Key_C, Qt.ControlModifier)
    assert QApplication.clipboard().text() == TITLE_TEXT

    menu = _title_context_menu(title)
    assert isinstance(menu, TextContextPopup)
    assert [row.title for row in menu.rows] == ["复制", "全选"]
    menu.rows[0].click()
    assert QApplication.clipboard().text() == TITLE_TEXT


def test_truncated_session_title_menu_copies_full_heading(window):
    window._set_chat_mode(True)
    prompt = "调整权限规则与界面行为，保留现有功能并核对所有交互细节，" * 4 + "并逐项验证窄屏与宽屏顶栏省略表现"
    window._set_chat_title(prompt)
    QApplication.processEvents()
    title = window.chat_title
    assert title.text() != prompt and title.toolTip() == prompt
    assert len(title.text()) > 25

    menu = _title_context_menu(title)
    assert isinstance(menu, TextContextPopup)
    # 没有选区时「复制」直接落完整标题，不再重复一条完整标题动作。
    assert [row.title for row in menu.rows] == ["复制", "全选"]
    menu.rows[0].click()
    assert QApplication.clipboard().text() == prompt

    # 截断标题里拖选出的是展示段；此时两条复制并存：选段、完整标题。
    title.clear_selection()
    _drag_select_title(title)
    assert title.hasSelectedText()
    shown = title.text()
    menu = _title_context_menu(title)
    assert [row.title for row in menu.rows] == ["复制", "复制完整标题", "全选"]
    # 文案在弹层打开时就定格了：弹层抢焦点后标题选区会归零，比较要拿定格值。
    menu.rows[0].click()
    QApplication.processEvents()
    assert QApplication.clipboard().text() == shown

    title.clear_selection()
    _drag_select_title(title)
    assert title.hasSelectedText()
    menu = _title_context_menu(title)
    assert [row.title for row in menu.rows] == ["复制", "复制完整标题", "全选"]
    menu.rows[1].click()
    assert QApplication.clipboard().text() == prompt


def test_session_title_elides_with_header_width_and_expands_back(window):
    window._set_chat_mode(True)
    window.resize(1280, 820)
    QApplication.processEvents()
    mixed_prompt = "我要开发一个单文件 HTML（`index.html`），包含完整交互与暗色主题切换"
    window._set_chat_title(mixed_prompt)
    QApplication.processEvents()
    title = window.chat_title
    assert title.text() == mixed_prompt
    assert title.toolTip() == ""

    long_prompt = "调整权限规则与界面行为，" * 8 + "确保窄屏省略且宽屏自动展开"
    window._set_chat_title(long_prompt)
    window.resize(940, 640)
    QApplication.processEvents()
    narrow_shown = title.text()
    assert narrow_shown.endswith("…")
    assert title.toolTip() == long_prompt
    assert title.width() <= window.conversation_header.width()
    assert window.theme_toggle.geometry().right() <= window.topbar.rect().right()

    window.resize(1600, 820)
    QApplication.processEvents()
    wide_shown = title.text()
    assert len(wide_shown) > len(narrow_shown)
    assert title.width() <= window.conversation_header.width()
    assert title.toolTip() == (long_prompt if wide_shown != long_prompt else "")


def test_clicking_input_clears_title_selection(window):
    window._set_chat_mode(True)
    window._set_chat_title(TITLE_TEXT)
    QApplication.processEvents()
    title = window.chat_title
    title.clear_selection()
    _drag_select_title(title)
    assert title.hasSelectedText()

    QTest.mouseClick(window.input, Qt.MouseButton.LeftButton)
    assert not title.hasSelectedText()


@pytest.mark.parametrize("approve,expected", [(True, "allow_once"), (False, "deny")])
def test_permission_dialog_returns_original_decisions(window, approve, expected):
    loop = asyncio.new_event_loop()
    try:
        future = loop.create_future()
        request = SimpleNamespace(tool_name="write", content="修改 example.py", arguments={}, reason="此操作需要授权")
        window._show_permission(request, future, loop)
        QApplication.processEvents()
        dialog = next(iter(window._permission_dialogs))
        assert dialog.parentWidget() is window.stage
        assert not dialog.isWindow()
        QTest.qWait(330)
        if approve:
            dialog.accept()
        else:
            dialog.reject()
        assert not future.done()
        QTest.qWait(330)
        loop.run_until_complete(asyncio.sleep(0))
        assert future.result() == expected
    finally:
        loop.close()


def test_enter_streams_and_saves_without_network(window, monkeypatch):
    class FakeAgent:
        def __init__(self, *args, **kwargs):
            pass
        async def run(self, conversation):
            for text in ("你好，", "银白主题已更新。"):
                yield SimpleNamespace(text=text, tool=None, notice=None, err=None)
            conversation.add_assistant("你好，银白主题已更新。")
    monkeypatch.setattr(desktop_loop, "Agent", FakeAgent)
    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: object())
    window.provider_menu.setCurrentIndex(1)
    assert window.provider_index == 1
    window.input.setPlainText("检查新界面")
    assert window.send_button.isEnabled()
    QTest.keyClick(window.input, Qt.Key.Key_Return)
    assert window.busy
    # 运行中仍然可以换模型：选择只对下一轮生效，不会打断这一轮。
    assert window.provider_menu.isEnabled()
    deadline = time.monotonic()+5
    while (window.busy or window.loop is not None) and time.monotonic() < deadline:
        QTest.qWait(20)
    assert not window.busy
    assert "你好，银白主题已更新。" in window.transcript.toPlainText()
    _, restored = load_session(str(window.project), window.session_id)
    assert restored.history[-1].content == "你好，银白主题已更新。"
    assert not window.send_button.isEnabled()
    assert window.provider_menu.isEnabled()
    assert_composer_visible(window)


def test_shift_enter_adds_newline(window):
    window.input.setPlainText("第一行")
    window.input.moveCursor(window.input.textCursor().MoveOperation.End)
    QTest.keyClick(window.input, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert "\n" in window.input.toPlainText()
    assert not window.busy


def test_switching_model_mid_turn_waits_for_the_next_turn(window, monkeypatch):
    """运行中换模型只改下一轮：这一轮继续用开轮时冻结的那份配置。"""
    monkeypatch.setattr(window, "_run_turn", lambda: None)
    window._begin_turn("先跑一轮")
    assert window.busy
    frozen = window._turn_provider_config
    running_executor = window.skill_executor.config
    assert frozen is not None and window.provider_menu.isEnabled()

    window.provider_menu.setCurrentIndex(1)

    assert window.provider_index == 1
    assert window._turn_provider_config is frozen
    # 正在跑的回合（以及它 fork 出去的子 Agent）不会被切到新模型上。
    assert window.skill_executor.config is running_executor
    assert window._provider_sync_pending

    window.messages.put(desktop_events.Finished())
    window._drain()
    assert not window.busy
    assert not window._provider_sync_pending
    assert window._turn_provider_config is None
    assert window.skill_executor.config is window.providers[1]


def test_messages_are_right_and_left_with_regular_sans_font(window):
    from PySide6.QtGui import QFont, QFontDatabase, QFontInfo
    window._start_message("user", "用户第一行\n用户第二行")
    window._start_message("assistant")
    window._append("回复第一段\n回复第二段")
    found = {}
    for message in window.transcript.messages:
        block = message.body.document().begin()
        while block.isValid():
            found[block.text()] = block.blockFormat().alignment()
            block = block.next()
    assert found["用户第一行"] & Qt.AlignmentFlag.AlignLeft
    assert found["用户第二行"] & Qt.AlignmentFlag.AlignLeft
    assert found["回复第一段"] & Qt.AlignmentFlag.AlignLeft
    assert found["回复第二段"] & Qt.AlignmentFlag.AlignLeft
    style = window.transcript.current.body.textCursor().charFormat()
    assert style.font().families()[:2] == [typography.LATIN_FONT_FAMILY, typography.FONT_FAMILY]
    assert style.font().weight() == typography.font_weight()
    assert style.font().pixelSize() == window.preferences.chat_font_size
    assert style.font().hintingPreference() == QFont.HintingPreference.PreferFullHinting
    assert style.foreground().color().name() == typography.LIGHT_INK
    assert style.foreground().color().alpha() == 255
    assert window.input.font().pixelSize() == window.preferences.chat_font_size
    if sys.platform == "win32" and typography.LATIN_FONT_FAMILY in QFontDatabase.families():
        resolved = QFontInfo(style.font())
        assert resolved.family() == typography.LATIN_FONT_FAMILY
    assert window.transcript.current.body.document().begin().blockFormat().lineHeight() == typography.chat_line_height(window.preferences.chat_font_size)
    assert window.navigation_sidebar.geometry().top() == window.window_bar.height()


def test_default_chat_uses_rounded_digits_and_preserves_other_font_choices():
    from codepulse import preferences

    assert typography.LATIN_FONT_FAMILY == typography.FONT_STACK[0]
    assert typography.FONT_FAMILY == typography.FONT_STACK[1]
    assert preferences.CHAT_FONT_CHOICES[0] == typography.FONT_FAMILY
    assert typography.font_families(typography.FONT_FAMILY)[:2] == [typography.LATIN_FONT_FAMILY, typography.FONT_FAMILY]
    assert typography.font_families(typography.BUNDLED_FAMILY)[:2] == [typography.BUNDLED_FAMILY, typography.LATIN_FONT_FAMILY]
    assert typography.font_weight() == 400
    assert typography.font_weight(typography.BUNDLED_FAMILY) == 500
    for name in preferences.CHAT_FONT_CHOICES[1:]:
        if name == typography.BUNDLED_FAMILY:
            assert typography.font_families(name)[:2] == [typography.BUNDLED_FAMILY, typography.LATIN_FONT_FAMILY]
        elif name == typography.LATIN_FONT_FAMILY:
            assert typography.font_families(name)[:2] == [typography.LATIN_FONT_FAMILY, typography.FONT_FAMILY]
        else:
            assert typography.font_families(name)[:2] == [typography.LATIN_FONT_FAMILY, name], f"{name} 没有紧随英文主字族"
        assert typography.FONT_STACK[-1] in typography.font_families(name), "回退链尾部丢了"


def test_medium_face_puts_more_ink_on_the_page_than_regular(qapp):
    """把"Medium 更清晰"钉成可回归的事实：同字号下墨量要明显更高。

    墨量 = 纸面(白)与墨色之间的覆盖率均值，直接对应"看着实不实"。
    """
    from PySide6.QtGui import QFont, QFontDatabase, QImage, QPainter

    typography.load_user_fonts()
    families = set(QFontDatabase.families())
    # Prefer the original pair on hosts with PingFang. Otherwise compare
    # real native weights of the application's default Chinese typeface.
    pingfang = {"PingFang SC Medium", "PingFang SC"} <= families
    default = typography.FONT_FAMILY
    if not pingfang and not {"Regular", "Medium"} <= set(QFontDatabase.styles(default)):
        pytest.skip("缺少可比较的中文 Regular 和 Medium 真实字面")

    def coverage(family, weight):
        dpr, width, height = 1.5, 600, 40
        image = QImage(int(width * dpr), int(height * dpr), QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(dpr)
        image.fill(QColor("#ffffff"))
        painter = QPainter(image)
        font = QFont(family)
        font.setFamilies([family, *typography.FONT_STACK])
        if not pingfang:
            typography.apply_font_weight(font, weight)
        font.setPixelSize(14)
        font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
        painter.setFont(font)
        painter.setPen(QColor("#000000"))
        painter.drawText(4, 0, width - 8, height,
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         "你看一下我这个项目和刚才的反向代理")
        painter.end()
        grey = image.convertToFormat(QImage.Format.Format_Grayscale8)
        grey.setDevicePixelRatio(1.0)
        raw = grey.constBits().tobytes()
        stride, w, h = grey.bytesPerLine(), grey.width(), grey.height()
        total = sum(255 - value for y in range(h) for value in raw[y * stride: y * stride + w])
        return total / (255 * w * h)

    heavy = coverage("PingFang SC Medium" if pingfang else default, 500)
    thin = coverage("PingFang SC" if pingfang else default, 400)
    assert heavy > thin * 1.1, f"Medium 墨量 {heavy:.4f} 未明显高于 Regular {thin:.4f}"


def test_clicking_elsewhere_clears_selected_chat_and_input_text(window):
    window._set_chat_mode(True)
    message = window._start_message("assistant", "选中这段消息后，点击别处应取消高亮。")
    QApplication.processEvents()
    cursor = message.body.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    message.body.setTextCursor(cursor)
    assert message.body.textCursor().hasSelection()

    QTest.mouseClick(window.chat_title, Qt.MouseButton.LeftButton)
    assert not message.body.textCursor().hasSelection()

    window.input.setPlainText("输入框中的选中文字")
    cursor = window.input.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    window.input.setTextCursor(cursor)
    QTest.mouseClick(window.chat_title, Qt.MouseButton.LeftButton)
    assert not window.input.textCursor().hasSelection()


def test_message_footer_copy_and_existing_edit_cancel(window, monkeypatch):
    window.conversation.add_user("原始问题\n第二行")
    window.conversation.add_assistant("回复内容")
    window._render_conversation()
    window._set_chat_mode(True)
    QApplication.processEvents()
    # Native tests share the desktop pointer; establish the non-hover state.
    QTest.mouseMove(window.input.viewport(), QPoint(8, 8))
    QApplication.processEvents()
    user, assistant = window.transcript.messages
    assert user.heading.isHidden() and assistant.heading.isHidden()
    assert user.footer.isVisible()
    geometry = user.geometry()
    QApplication.sendEvent(user.column, QEvent(QEvent.Type.Enter))
    assert not user.footer.isHidden()
    QApplication.processEvents()
    assert user.geometry() == geometry
    assert user.time_label.text()
    assert user.footer_slot.geometry().top() >= user.body.geometry().bottom()
    copied = []
    monkeypatch.setattr(QApplication, "clipboard", staticmethod(lambda: SimpleNamespace(setText=copied.append)))
    user.copy_button.click()
    assert copied == ["原始问题\n第二行"]
    assert user.copy_button.copied
    QApplication.sendEvent(user.column, QEvent(QEvent.Type.Leave))
    assert user.footer.isVisible()
    assistant.copy_button.click()
    assert copied[-1] == "回复内容"
    window.input.setPlainText("未发草稿")
    user.edit_button.click()
    assert window.edit_notice.isVisible()
    assert window.input.toPlainText() == "原始问题\n第二行"
    assert window.conversation.history[0].content == "原始问题\n第二行"
    window.cancel_edit_button.click()
    assert window.input.toPlainText() == "未发草稿"
    assert window.edit_notice.isHidden()
    window.transcript.set_busy(True)
    # 运行中撤回/编辑也开着：点下去由窗口先停下本轮，而不是把入口锁死。
    assert user.edit_button.isEnabled()
    assert user.recall_button.isEnabled()


def test_recall_button_rewinds_whole_turn_without_entering_edit(window, monkeypatch):
    window.conversation.add_user("要撤回的问题")
    window.conversation.add_assistant("对应回复")
    save_session(str(window.project), "recall-target", window.conversation)
    window.session_id = "recall-target"
    window._render_conversation()
    window._set_chat_mode(True)
    QApplication.processEvents()
    window.input.setPlainText("未发草稿")
    # 无文件差异也要先过确认框：这里直接确认。
    monkeypatch.setattr(window, "_confirm", lambda *_args, **_kwargs: True)
    user = window.transcript.messages[0]
    user.recall_button.click()
    QApplication.processEvents()
    # 整轮撤回：该轮两条消息都消失，正文不回填输入框，也不进编辑态。
    assert window.conversation.history == []
    assert window.transcript.messages == []
    assert window.edit_notice.isHidden()
    assert window.input.toPlainText() == "未发草稿"


def test_recall_confirmation_decline_keeps_the_turn(window, monkeypatch):
    window.conversation.add_user("要撤回的问题")
    window.conversation.add_assistant("对应回复")
    save_session(str(window.project), "recall-decline", window.conversation)
    window.session_id = "recall-decline"
    window._render_conversation()
    window._set_chat_mode(True)
    QApplication.processEvents()
    monkeypatch.setattr(window, "_confirm", lambda *_args, **_kwargs: False)
    window.transcript.messages[0].recall_button.click()
    QApplication.processEvents()
    # 确认框点了取消：整轮消息原样保留。
    assert [m.content for m in window.conversation.history] == ["要撤回的问题", "对应回复"]
    assert len(window.transcript.messages) == 2


def _seed_running_turn(window, session_id):
    window.conversation.add_user("运行中的问题")
    window.conversation.add_assistant("正在回复")
    save_session(str(window.project), session_id, window.conversation)
    window.session_id = session_id
    window._render_conversation()
    window._set_chat_mode(True)
    QApplication.processEvents()
    window.transcript.set_busy(True)
    window.busy = True  # 与真实开轮一致：窗口与对话区同时进入运行态


def test_recall_during_a_running_turn_waits_for_the_stop(window, monkeypatch):
    _seed_running_turn(window, "recall-running")
    stops = []
    monkeypatch.setattr(window, "stop", lambda: stops.append(True))
    monkeypatch.setattr(window, "_confirm", lambda *_args, **_kwargs: True)
    window.transcript.messages[0].recall_button.click()
    # 只发出停止并登记动作：本轮还没落账，历史一条不动。
    assert stops == [True]
    assert [m.content for m in window.conversation.history] == ["运行中的问题", "正在回复"]
    # 运行态落账（Finished 之后 busy 归 False）：下一拍执行撤回。
    window.busy = False
    QApplication.processEvents()
    assert window.conversation.history == []
    assert window.transcript.messages == []


def test_edit_during_a_running_turn_waits_for_the_stop(window, monkeypatch):
    _seed_running_turn(window, "edit-running")
    monkeypatch.setattr(window, "stop", lambda: None)
    window.input.setPlainText("未发草稿")
    window.transcript.messages[0].edit_button.click()
    assert window.edit_notice.isHidden()
    assert window.input.toPlainText() == "未发草稿"
    window.busy = False
    QApplication.processEvents()
    assert window.edit_notice.isVisible()
    assert window.input.toPlainText() == "运行中的问题"


def test_deferred_action_is_dropped_when_the_row_left_the_page(window, monkeypatch):
    _seed_running_turn(window, "deferred-dropped")
    monkeypatch.setattr(window, "stop", lambda: None)
    monkeypatch.setattr(window, "_confirm", lambda *_a, **_k: True)
    executed = []
    monkeypatch.setattr(window, "_finish_confirmed_recall", lambda *_a, **_k: executed.append(True))
    window.transcript.messages[0].recall_button.click()
    # 停止期间页面被换掉（切会话）：行已不在当前对话里，绝不按旧下标动历史。
    window.transcript.messages.clear()
    window.busy = False
    QApplication.processEvents()
    assert executed == []
    assert window._deferred_message_action is None
    assert len(window.conversation.history) == 2


def test_edit_resend_creates_branch_and_preserves_original_history(window, monkeypatch):
    from codepulse.llm import TextDelta, StreamEnd
    captured = []
    class LocalProvider:
        name, model, context_window = "local", "test-model", 32768
        async def stream(self, request):
            captured.append([message.content for message in request.messages])
            yield TextDelta("编辑后的回复")
            yield StreamEnd("end_turn")
    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: LocalProvider())
    window.conversation.add_user("原始问题")
    window.conversation.add_assistant("原始回复")
    save_session(str(window.project), "original", window.conversation)
    original_clock = window.conversation.history[0].created_at
    window.session_id = "original"
    window._render_conversation()
    window._set_chat_mode(True)
    window.transcript.messages[0].edit_button.click()
    window.input.setPlainText("修改后的问题")
    window.send()
    deadline = time.monotonic()+5
    while window.busy and time.monotonic() < deadline:
        # Let the Python worker run while continuing to deliver GUI events.
        time.sleep(.01)
        QApplication.processEvents()
    assert not window.busy and not window._last_error
    assert captured[0] == ["修改后的问题"]
    assert window.session_id != "original"
    assert [m.content for m in window.conversation.history] == ["修改后的问题", "编辑后的回复"]
    _, original = load_session(str(window.project), "original")
    assert [m.content for m in original.history] == ["原始问题", "原始回复"]
    assert original.history[0].created_at == original_clock
    _, edited = load_session(str(window.project), window.session_id)
    assert edited.history[0].created_at is not None


def test_exception_object_is_visible_and_does_not_break_queue(window):
    window.busy = True
    window.messages.put(("event", SimpleNamespace(text=None, tool=None, notice=None, err=RuntimeError("中转站返回 502"))))
    window.messages.put(("finished",))
    deadline = time.monotonic() + 3
    while window.busy and time.monotonic() < deadline:
        window._drain()
        QTest.qWait(10)
    # 接口诊断归纳成简短提示，不混进模型回答正文。
    row = window.transcript.current
    assert row is not None and not row.failure_card.isHidden()
    assert row.failure_card.details.text() == '模型服务暂时不可用，请稍后重试。'
    assert "请求失败" in window.status.text()
    assert not window.busy
    assert window.provider_menu.isEnabled()


@pytest.mark.parametrize("stop_immediately", [False, True])
def test_stop_cancels_model_wait_and_worker_is_closed_before_ready(window, monkeypatch, stop_immediately):
    class WaitingAgent:
        def __init__(self, *args, **kwargs):
            pass
        async def run(self, conv):
            await asyncio.sleep(100)
            yield SimpleNamespace(text="不会到达", tool=None, notice=None, err=None)
    monkeypatch.setattr(desktop_loop, "Agent", WaitingAgent)
    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: object())
    window.input.setPlainText("停止测试")
    window.send()
    deadline = time.monotonic()+3
    if not stop_immediately:
        while window.task is None and time.monotonic() < deadline:
            time.sleep(.01)
            QApplication.processEvents()
    window.stop()
    while window.busy and time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
    assert not window.busy
    assert window.loop is None
    assert window.task is None
    assert "已停止" in window.status.text()
    assert window.transcript.activity().phase_label.text() == "已停止"
    assert not window.transcript.activity().running


def test_actual_sdk_agent_and_desktop_stream_then_restore(window, monkeypatch):
    import json
    import httpx
    from codepulse.config import ProviderConfig
    from codepulse.llm.openai_provider import OpenAIProvider
    captured = []
    def respond(request):
        captured.append(json.loads(request.content))
        events = [
            {"type": "response.output_text.delta", "delta": "连接正常。"},
            {"type": "response.completed", "response": {"id": "resp_test", "output": [], "usage": {"input_tokens": 3, "output_tokens": 3, "total_tokens": 6}}},
        ]
        body = "".join("data: "+json.dumps(event, ensure_ascii=False)+"\n\n" for event in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())
    # This exercises SDK streaming and persistence; budget refusal has its own
    # tests. Leave room for the current built-in tool schemas and output reserve.
    cfg = ProviderConfig("test", "openai", "test-key", "test-model", context_window=128000)
    window.providers = [cfg]
    window.provider_index = 0
    def factory(_cfg):
        provider = OpenAIProvider(cfg)
        provider._client = provider._client.with_options(http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        return provider
    monkeypatch.setattr(desktop_loop, "new_provider", factory)
    window.input.setPlainText("连接测试")
    window.send()
    deadline = time.monotonic()+5
    while window.busy and time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
    assert not window.busy
    assert not window._last_error
    assert "连接正常。" in window.transcript.toPlainText()
    assert captured and captured[0]["stream"] is True
    assert any(item.get("content") == "连接测试" for item in captured[0]["input"])
    _, conv = load_session(str(window.project), window.session_id)
    assert conv.history[-1].content == "连接正常。"
    window.new_chat()
    window._open_selected_session(window.sessions_box.item(0))
    assert "连接正常。" in window.transcript.toPlainText()


def test_glass_model_popup_keyboard_selection_and_dismissal(window):
    """选择模型的弹层：半透明、悬在触发胶囊正上方、Escape 关闭。

    「模型 + 推理等级」两级弹层（ModelReasoningSelector）的键盘选择/回退完整
    矩阵在 `test_desktop_model_picker.py`——rows 语义已变（rows[1] 是推理等级
    行，不是第二个 provider），这里只守弹层自身的窗口契约。
    """
    selector = window.provider_menu
    selector.showPopup()
    QApplication.processEvents()
    popup = selector.popup
    assert popup.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert selector.screen().availableGeometry().contains(popup.frameGeometry())
    # 卡面悬在触发胶囊正上方（窗口坐标含 POPUP_MARGIN 透明投影环，2026-11-21
    # 环加宽后窗口底边会盖住胶囊顶上一截环，卡面不许压）。
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN as _ring
    assert popup.y()+popup.height()-_ring <= selector.mapToGlobal(selector.rect().topLeft()).y()
    QTest.keyClick(popup.rows[0], Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert selector.popup is None
    assert window.provider_index == 0


@pytest.mark.parametrize("button_name", ["add_button", "permission_menu", "provider_menu"])
@pytest.mark.parametrize("route", ["window", "widget"])
def test_composer_menu_trigger_click_toggles_popup(window, button_name, route):
    # capability_menu 已从参数里拿掉：composer 只暴露「模型 + 推理等级」，
    # 能力模式选择器是刻意隐藏的遗留数据契约（见 desktop_glass 创建处的注释），
    # 隐藏控件走不了真实点击路径。
    control = getattr(window, button_name)
    point = control.mapTo(window, control.rect().center())
    # Route through QWindow so Qt performs the real popup mouse grab/replay.
    def click_trigger():
        if route == "window":
            QTest.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=point)
        else:
            QTest.mouseClick(control, Qt.MouseButton.LeftButton)
    for _ in range(2):
        click_trigger()
        QApplication.processEvents()
        popup = QApplication.activePopupWidget()
        assert popup is not None and popup.isVisible()
        click_trigger()
        QApplication.processEvents()
        assert QApplication.activePopupWidget() is None
        # 收起后紧跟着的那一下按下属于"同一次手势"（弹层可能把它重放回来），
        # 触发器上那道闸门要把它吞掉；用户再点开时早过了这个窗口。
        QTest.qWait(REPLAY_GUARD_MS + 60)


@pytest.mark.parametrize("route", ["window", "widget"])
def test_topbar_menu_closes_when_anchor_is_clicked_again(window, route):
    """顶栏玻璃菜单开着时再点锚点，必须由触发器闸门收起而不是重复打开。

    （顶栏「⋯」会话操作按钮已删除；现存的顶栏菜单只剩空间选择菜单，
    锚在「添加空间」的 ＋ 上，由 Ctrl+Alt+Shift+O / 项目入口调起。
    菜单开着时点 ＋ 会被闸门吞掉，不会再弹出选目录对话框。）
    """
    control = window.sidebar_navigation.add_project
    window.sidebar_navigation.select_project_menu()
    QApplication.processEvents()
    assert window._topbar_popup is not None and window._topbar_popup.isVisible()
    QTest.qWait(30)                       # 用户两次点击之间必然过一轮事件循环
    point = control.mapTo(window, control.rect().center())
    if route == "window":
        QTest.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=point)
    else:
        QTest.mouseClick(control, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._topbar_popup is None


def test_add_button_keeps_clicked_shade_until_pointer_leaves(window, monkeypatch):
    control = window.add_button
    pointer = [control.mapToGlobal(control.rect().center())]
    from PySide6.QtGui import QCursor
    monkeypatch.setattr(QCursor, "pos", lambda: pointer[0])
    initial = control.grab().toImage().pixelColor(control.width() // 2, 4)

    QTest.mouseClick(control, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._add_menu is not None and window._add_menu.isVisible()
    # Opening a popup can send a synthetic Leave without moving the pointer.
    QApplication.sendEvent(control, QEvent(QEvent.Type.Leave))
    QTest.qWait(80)
    clicked = control.grab().toImage().pixelColor(control.width() // 2, 4)
    assert clicked.lightness() < initial.lightness()

    QTest.mouseClick(control, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._add_menu is None
    assert control.grab().toImage().pixelColor(control.width() // 2, 4) == clicked

    # Keyboard focus must not keep the clicked background after the pointer exits.
    control.setFocus()
    pointer[0] = window.input.mapToGlobal(QPoint(3, 3))
    assert wait_until(lambda: not control._clicked_hover, timeout=.5)
    assert control.grab().toImage().pixelColor(control.width() // 2, 4) == initial
    assert not control._hover_reset_timer.isActive()


def test_text_context_menus_are_readable_and_localized(window):
    message = window._start_message("assistant", "这是一条可以复制的回复。")
    QApplication.processEvents()
    position = message.body.viewport().rect().center()
    QApplication.sendEvent(message.body.viewport(), QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, position,
        message.body.viewport().mapToGlobal(position)))
    menu = QApplication.activePopupWidget()
    assert isinstance(menu, TextContextPopup)
    assert [row.title for row in menu.rows] == ["复制", "全选"]
    assert menu.rows[0].isEnabled()
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
    # 取样点按**逻辑坐标**算再乘设备比：`grab()` 出来的位图是物理像素，
    # 投影环加宽到 16 后，按逻辑点直接取会落在环里量到影子。
    image = menu.grab().toImage()
    ratio = image.devicePixelRatio()
    assert image.pixelColor(round(menu.width() / 2 * ratio),
                            round((POPUP_MARGIN + 4) * ratio)).lightness() > 180
    menu.rows[0].click()
    assert QApplication.clipboard().text() == "这是一条可以复制的回复。"

    event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, position,
                              message.body.viewport().mapToGlobal(position))
    show_text_context_popup(message.body, event, link="https://example.org/history")
    menu = QApplication.activePopupWidget()
    assert [row.title for row in menu.rows] == ["复制", "复制链接地址", "全选"]
    menu.rows[1].click()
    assert QApplication.clipboard().text() == "https://example.org/history"

    window.input.setPlainText("输入框文字")
    position = window.input.viewport().rect().center()
    QApplication.sendEvent(window.input.viewport(), QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, position,
        window.input.viewport().mapToGlobal(position)))
    menu = QApplication.activePopupWidget()
    assert isinstance(menu, TextContextPopup)
    assert [row.title for row in menu.rows] == ["撤销", "重做", "剪切", "复制", "粘贴", "全选"]
    menu.close()

    field = ChatLineEdit("会话标题", window)
    field.show()
    position = field.rect().center()
    QApplication.sendEvent(field, QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, position, field.mapToGlobal(position)))
    menu = QApplication.activePopupWidget()
    assert isinstance(menu, TextContextPopup)
    assert [row.title for row in menu.rows] == ["撤销", "重做", "剪切", "复制", "粘贴", "全选"]
    menu.close()
    field.deleteLater()


def test_recent_session_menu_targets_the_chosen_duplicate_title(window, monkeypatch, tmp_path):
    for session_id in ("one", "two"):
        conv = Conversation()
        conv.add_user("你好")
        conv.add_assistant(f"来自 {session_id} 的回复")
        save_session(str(window.project), session_id, conv)
    window._refresh_sessions()
    target = next(item for index in range(window.sessions_box.count())
                  if (item := window.sessions_box.item(index)).data(Qt.ItemDataRole.UserRole) == "one")
    position = window.sessions_box.visualItemRect(target).center()
    QApplication.sendEvent(window.sessions_box.viewport(), QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, position,
        window.sessions_box.viewport().mapToGlobal(position)))
    menu = QApplication.activePopupWidget()
    assert isinstance(menu, desktop_glass.GlassSessionPopup)
    assert menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert [row.text() for row in menu.rows] == ["置顶", "重命名", "导出", "删除"]
    monkeypatch.setattr(window, "_ask_session_title", lambda _current: "玉林天气")
    QTest.mouseClick(menu.rows[1], Qt.MouseButton.LeftButton)
    assert load_session(str(window.project), "one")[0].title == "玉林天气"
    assert load_session(str(window.project), "two")[0].title == "你好"
    export_path = tmp_path / "exported.md"
    monkeypatch.setattr(desktop_glass.QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(export_path), "Markdown (*.md)"))
    window._export_session(target)
    assert "来自 one 的回复" in export_path.read_text(encoding="utf-8")
    assert "来自 two 的回复" not in export_path.read_text(encoding="utf-8")
    window._open_selected_session(target)
    assert window.session_id == "one"
    # Opening moves the conversation in "Recent" and replaces its list items.
    target = next(window.sessions_box.item(i) for i in range(window.sessions_box.count())
                  if window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) == "one")
    window._confirm = lambda *args, **kwargs: True   # 侧栏删除要过确认门
    window._show_session_menu(window.sessions_box.visualItemRect(target).center())
    QTest.mouseClick(window._session_menu.rows[-1], Qt.MouseButton.LeftButton)
    assert QApplication.activeModalWidget() is None
    assert all(meta.session_id != "one" for meta in desktop_glass.list_sessions(str(window.project)))
    assert load_session(str(window.project), "two")[0].title == "你好"
    assert window.session_id is None and not window.transcript.messages
    assert window.status.isHidden() and window.status.text() == "会话已删除"
    assert wait_until(lambda: window.status.text() == "", timeout=4.0)
    assert_composer_visible(window)


def test_expiring_notification_does_not_clear_a_newer_error(window):
    window._set_status("会话已删除", timeout_ms=50)
    window._set_status("删除失败：会话不存在")
    QTest.qWait(100)
    assert window.status.isHidden()
    assert window.status.text() == "删除失败：会话不存在"


def test_rename_editor_uses_glass_dialog(window):
    from codepulse.glass.dialog import ModalScrim

    observed = {}

    def complete():
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, desktop_glass.GlassDialog)
        assert dialog.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        observed["scrim_open"] = bool(window.findChildren(ModalScrim))
        field = dialog.findChild(QLineEdit)
        assert "rgba(255,255,255,75)" not in field.styleSheet()
        field.setText("   ")
        assert not dialog.save_button.isEnabled()
        field.setText("新标题")
        assert dialog.save_button.isEnabled()
        dialog.accept()
    QTimer.singleShot(0, complete)
    assert window._ask_session_title("旧标题") == "新标题"
    assert observed.get("scrim_open") is True
    assert all(s._released for s in window.findChildren(ModalScrim))
    assert wait_until(lambda: not window.findChildren(ModalScrim), timeout=1.0)


def test_glass_dialog_region_matches_final_size(window):
    """对话框的圆角区域必须按布局后的最终尺寸算。

    回归：第一次裁剪发生在 `showEvent`，而原生窗口矩形比 Qt 的 `size()` 晚一拍，
    那时按旧尺寸算出的区域会把对话框永久裁成顶部一条边——用户看到的就是"点开一片
    空白、还点不动"。断言落在**实际下发的区域**上，而不是 Qt 的 `size()`：后者在裁剪
    那一刻就已经是最终值，察觉不到这个 bug。
    """
    if sys.platform != "win32" or QApplication.platformName() != 'windows':
        pytest.skip("窗口区域裁剪需要原生 Win32 平台窗口，offscreen 不创建 HWND")
    dialog = desktop_glass.GlassDialog(window)
    dialog.setFixedWidth(420)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(24, 22, 24, 22)
    layout.addWidget(desktop_glass.label("长期任务目标", font_size=20))
    dialog.show()
    QApplication.processEvents()
    QTest.qWait(80)
    shape = dialog._native_shape
    assert shape is not None, "对话框从未做过区域裁剪"
    expected = round(dialog.height() * dialog.devicePixelRatio())
    assert abs(shape[2] - expected) <= 2, f"区域高度 {shape[2]} 与最终高度 {expected} 不符"
    dialog.close()


def test_glass_dialog_is_clamped_into_the_visible_area(window):
    """GlassDialog 兜底：尺寸被撑大/顶到屏幕外时，显示时必须钳回可视区域。

    这是"界面溢出"类问题的共用闸门（「编辑模型」展开高级选项即是触发现场）：
    无边框窗不受窗口管理器约束，所以每个 GlassDialog 都保证完整落在
    `visible_dialog_area`（屏幕可用区域 ∩ 父窗口）之内，而不是各窗自己记得钳。
    """
    dialog = desktop_glass.GlassDialog(window)
    layout = QVBoxLayout(dialog)
    layout.addWidget(desktop_glass.label("随便一段内容，尺寸由下面的 resize 决定"))
    area = desktop_glass.visible_dialog_area(dialog)
    assert area is not None
    dialog.resize(area.width() + 400, area.height() + 300)
    dialog.show()
    QApplication.processEvents()
    try:
        box = dialog.frameGeometry()
        assert area.contains(box), f"弹窗越出可视区域：{box} ⊄ {area}"
        assert dialog.maximumWidth() <= area.width()
        assert dialog.maximumHeight() <= area.height()
    finally:
        dialog.close()
        dialog.deleteLater()
        QApplication.processEvents()


def test_visible_dialog_area_falls_back_to_the_screen_without_a_window(qapp):
    """父窗口不可见（无父 / 最小化 / 尚未显示）时退回屏幕可用区域。"""
    dialog = desktop_glass.GlassDialog()
    screen = dialog.screen() or QApplication.primaryScreen()
    assert desktop_glass.visible_dialog_area(dialog) == screen.availableGeometry()
    dialog.deleteLater()
    QApplication.processEvents()


def test_glass_dialog_escape_closes_without_title_bar(window):
    """无边框对话框没有关闭按钮，Esc 必须能退出——否则界面看起来就是卡死。"""
    dialog = desktop_glass.GlassDialog(window)
    dialog.setModal(True)
    layout = QVBoxLayout(dialog)
    field = desktop_glass.ChatPlainTextEdit("")
    layout.addWidget(field)
    dialog.show()
    QApplication.processEvents()
    field.setFocus()
    QTest.keyClick(field, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert not dialog.isVisible()
    dialog.close()


def test_permission_icon_renders_at_device_pixel_ratio(window):
    """权限图标必须按目标 devicePixelRatio 渲染成物理像素再标回逻辑尺寸。

    回归：在 150%/200% 缩放的屏幕上，18px 的位图若不按 dpr 渲染会被放大插值，
    三个档位图标看着是糊的（用户实测截图缩放比 1.5）。另外 dpr 要进缓存键，
    否则第二种缩放会命中第一种那份位图。
    """
    scaled = desktop_glass.permission_icon("permission-full", "#202124", 18, dpr=1.5)
    assert scaled.devicePixelRatio() == 1.5
    assert scaled.width() == 27, f"物理尺寸应为 18*1.5=27，实际 {scaled.width()}"
    unscaled = desktop_glass.permission_icon("permission-full", "#202124", 18)
    assert unscaled.width() == 18 and unscaled.devicePixelRatio() == 1.0


@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_full_access_selector_keeps_accent_while_disabled(qapp, theme_name):
    selector = desktop_glass.GlassSelector("工具权限")
    selector.setProperty("composerFlat", True)
    selector.setProperty("hideArrow", True)
    selector.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    selector.addItem("完全访问", "bypassPermissions", icon="permission-full")
    selector.resize(180, 30)
    original_theme = desktop_glass.theme.current()
    try:
        desktop_glass.theme.set_theme(theme_name)
        # `composerFlat` 的裸文字选择器直接跟随当前主题取色（`theme.accent()`），
        # 不再套「白色岛」——所以两种主题各用各的强调色，期望值也照当前主题算。
        accent = desktop_glass.theme.color(desktop_glass.theme.accent())

        def rendered_accent_counts():
            image = QPixmap(selector.size())
            image.fill(Qt.GlobalColor.transparent)
            selector.render(image)
            pixels = image.toImage()
            # 16px 图标的细线经过抗锯齿后与背景混色，按暖色像素判断；
            # 文字的实心像素则必须精确匹配当前主题的权限强调色。
            # 不再写死 x 范围：选择器内容现在按「图标 + 文字」整体居中。
            icon_pixels = sum(
                pixels.pixelColor(x, y).red() - pixels.pixelColor(x, y).blue() > 30
                and pixels.pixelColor(x, y).red() - pixels.pixelColor(x, y).green() > 15
                for x in range(pixels.width()) for y in range(pixels.height())
            )
            text_pixels = sum(pixels.pixelColor(x, y) == accent
                              for x in range(pixels.width()) for y in range(pixels.height()))
            return icon_pixels, text_pixels

        enabled_counts = rendered_accent_counts()
        assert all(count > 0 for count in enabled_counts), "图标和文字均应使用权限强调色"
        selector.setEnabled(False)
        assert rendered_accent_counts() == enabled_counts
        selector.showPopup()
        assert selector.popup is None
    finally:
        desktop_glass.theme.set_theme(original_theme)
        selector.deleteLater()


def test_reference_chrome_refreshes_only_its_own_window(window, monkeypatch):
    """`apply()` 重刷样式表时只能刷自己这棵树。

    无参 `refresh_widgets()` 等于遍历 `QApplication.allWidgets()`，也就是**进程里所有窗口**；
    而 `apply()` 在 `ReferenceChrome.__init__` 里就会被调一次，那时窗口还没构造完。
    多文件连跑时进程里还留着前面用例的窗口，逐条 `setStyleSheet`/`update` 踩到它们
    就是 `Windows fatal exception 0xc0000374`（Qt 堆损坏，崩点还会漂移）。收窄到本窗口后，
    9 个桌面测试文件连跑 287 条不再崩（原先是第 12 条必崩）。

    现在的收窄方式换成了「只重刷自己的导航树」：`apply()` 走 `refresh_navigation(自己)`
    + `sync()`，不再调用进程级的 `refresh_widgets()`。这里同时锁两件事——本窗口的
    导航树被刷到，且没有任何一次 `refresh_widgets(root=None)` 的全局扫描漏出来。
    """
    from codepulse.desktop.shell import desktop_aether

    theme = desktop_glass.theme
    window.apply_theme(theme.LIGHT)  # 浅色档才会走刷新那条分支
    refreshed = []
    monkeypatch.setattr(desktop_aether, "refresh_navigation", lambda n: refreshed.append(n))
    global_scans = []
    monkeypatch.setattr(theme, "refresh_widgets", lambda root=None: global_scans.append(root))

    window.reference_chrome.apply()

    assert refreshed == [window.sidebar_navigation], f"应当只刷本窗口的导航树，实际 {refreshed}"
    assert None not in global_scans, f"不允许出现进程级的 refresh_widgets()，实际 root={global_scans}"


def test_permission_arrow_rotates_with_popup_and_reverses_on_close(window):
    selector = window.permission_menu
    assert selector.arrowAngle == 0
    selector.click()
    assert selector.popup is not None
    # 逐帧采样替代固定 qWait：既等到终态，也保留"确实经过中间态"的断言。
    opening = sample_until(selector, lambda: selector.arrowAngle == 180)
    assert opening[-1] == 180
    assert any(0 < angle < 180 for angle in opening), opening
    selector.popup.close()
    closing = sample_until(selector, lambda: selector.arrowAngle == 0)
    assert closing[-1] == 0
    assert any(0 < angle < 180 for angle in closing), closing


@pytest.mark.parametrize("index,mode,write,command", [
    (0, "default", "ask", "ask"),
    (1, "bypassPermissions", "allow", "allow"),
])
def test_permission_selector_controls_worker_decisions(window, monkeypatch, index, mode, write, command):
    from codepulse.permission import PermissionEngine
    received = []
    class InspectingAgent:
        def __init__(self, *args, permission_engine, **kwargs):
            engine = permission_engine
            received.append((engine.mode,
                engine.check("write", {"path": "mode-check.txt", "content": "test"}).effect,
                engine.check("run", {"command": "echo permission-check"}).effect,
                engine.check("run", {"command": "git reset --hard HEAD"}).effect))
        async def run(self, conv):
            conv.add_assistant("模式检查完成")
            yield SimpleNamespace(text="模式检查完成", tool=None, notice=None, err=None)
    monkeypatch.setattr(desktop_loop, "Agent", InspectingAgent)
    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: object())
    monkeypatch.setattr(desktop_loop, "PermissionEngine", lambda cwd, **kwargs: PermissionEngine(cwd, user_dir=window.project/"test-home", **kwargs))
    assert window.permission_menu.count() == 2
    window.permission_menu.showPopup()
    QApplication.processEvents()
    window.permission_menu.popup.switch.setChecked(bool(index))
    if index:
        confirmation = window.permission_menu.confirmation_dialog
        confirmation.acknowledgement.setChecked(True)
        confirmation.allow_button.click()
    else:
        window.permission_menu._dismiss_popup()
    QApplication.processEvents()
    assert window.permission_menu.currentData() == mode
    assert window.permission_mode == mode
    window.input.setPlainText("权限模式检查")
    window.send()
    assert window.permission_menu.isEnabled()
    window.permission_menu.showPopup()
    assert window.permission_menu.popup is not None
    window.permission_menu.popup.close()
    deadline = time.monotonic()+5
    while window.busy and time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
    assert not window.busy
    assert received == [(mode, write, command, "deny")]
    assert window.permission_menu.isEnabled()


def test_inline_waiting_time_freezes_after_reply(window, monkeypatch):
    import threading
    ready = threading.Event()
    class WaitingAgent:
        def __init__(self, *args, **kwargs):
            pass
        async def run(self, conv):
            while not ready.is_set():
                await asyncio.sleep(.01)
            conv.add_assistant("完成回复")
            yield SimpleNamespace(text="完成回复", tool=None, notice=None, err=None)
    monkeypatch.setattr(desktop_loop, "Agent", WaitingAgent)
    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: object())
    window.input.setPlainText("检查处理过程")
    window.send()
    activity = window.transcript.activity()
    QApplication.processEvents()
    # 过程面板只在真有过程内容（思考 / 工具记录）时才上屏；单纯等待时用户的可见提示
    # 是脚注里的那一行相位文字，不是整块面板。
    assert activity.isHidden()
    # The live timeline can already have advanced to the waiting-for-reply phase.
    assert activity.running and activity.phase_label.text().rstrip("…") in {"正在连接模型", "正在思考"}
    assert activity.phase_label.isVisibleTo(window)
    activity.started = time.monotonic()-92
    activity.tick()
    assert activity.elapsed_label.text() == "已处理 1m 32s"
    assert window.status.isHidden()
    ready.set()
    deadline = time.monotonic()+5
    while window.busy and time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
    assert not window.busy
    assert not activity.running
    assert activity.elapsed_label.text().startswith("已完成")
    frozen = activity.elapsed_label.text()
    activity.tick()
    assert activity.elapsed_label.text() == frozen
    assert "完成回复" in window.transcript.toPlainText()
    window.new_chat()
    assert window.transcript.activity() is None


@pytest.mark.skipif(
    not has_real_windowing(),
    reason="离屏平台下真实子进程 + 事件泵轮询会触发 Qt access violation（平台插件产物，非产品缺陷）",
)
def test_real_read_and_command_records_are_expandable_and_restore(window, monkeypatch):
    from codepulse.desktop.chat.desktop_stream_widgets import span_text
    from codepulse.llm import TextDelta, ToolCallStart, ToolCallComplete, StreamEnd
    (window.project/"hello.txt").write_text("<script>literal text</script>\n工具检查内容", encoding="utf-8")
    class LocalProvider:
        name = "local-check"
        model = "test-model"
        context_window = 32768
        def __init__(self):
            self.round = 0
        async def stream(self, request):
            self.round += 1
            if self.round == 1:
                yield TextDelta("我会读取文件，并执行一条检查命令。")
                for identifier, name, args in [("read", "read", {"path":"hello.txt"}), ("shell", "run", {"command":"echo UI_TOOL_CHECK_OK"})]:
                    yield ToolCallStart(identifier, name)
                    yield ToolCallComplete(identifier, name, args)
                yield StreamEnd("tool_calls")
            else:
                yield TextDelta("文件读取和命令执行完成。")
                yield StreamEnd("end_turn")
    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: LocalProvider())
    window.permission_menu.select_mode("bypassPermissions")
    window.input.setPlainText("运行本地工具检查")
    window.send()
    deadline = time.monotonic()+8
    while window.busy and time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
    assert not window.busy
    assert not window._last_error
    activity = window.transcript.activity()
    assert activity.summary_toggle.isVisible()
    assert window.transcript.current.body.isVisible()
    activity.summary_toggle.click()
    assert activity.activities_toggle.isHidden()
    assert activity.activities_toggle.text().startswith("已")
    assert activity.process_content.isVisible()
    assert activity.records["read"].state == "end"
    assert "<script>literal text</script>" in activity.records["read"].content.toPlainText()
    shell = activity.records["shell"]
    assert shell.state == "end"
    assert "UI_TOOL_CHECK_OK" in shell.content.toPlainText()
    assert "退出码：0" in shell.content.toPlainText()
    duration = getattr(shell, "_duration_ms", None)
    expected = f"已在 {span_text(duration / 1000)} 内运行" if duration is not None and duration >= 1000 else "已运行"
    assert shell.toggle.text().startswith(expected)
    assert "echo UI_TOOL_CHECK_OK" in shell.toggle.text()
    assert "我会读取文件" in activity.sealed_text()
    assert "文件读取和命令执行完成" in window.transcript.current.body.toPlainText()
    # 过程区展开不会顺手把某条工具记录也展开：每条记录保留自己的开合状态。
    assert not shell.toggle.isChecked()
    shell.toggle.click()
    assert not shell.details.isHidden()
    shell.toggle.click()
    assert shell.details.isHidden()
    assert not activity.records["read"].toggle.isChecked()
    window.new_chat()
    window._open_selected_session(window.sessions_box.item(0))
    restored = [message.activity for message in window.transcript.messages if message.activity]
    assert len(restored) == 1
    assert restored[0].summary_toggle.isVisible()
    assert window.transcript.messages[-1].body.isVisible()
    # 页面驻留后开合状态原样带回：保存时过程区是展开的，回来还是展开的。
    assert restored[0].activities_toggle.isHidden()
    assert restored[0].process_content.isVisible()
    assert restored[0].records["shell"].state == "end"
    assert "UI_TOOL_CHECK_OK" in restored[0].records["shell"].content.toPlainText()
    assert "文件读取和命令执行完成" in window.transcript.messages[-1].body.toPlainText()
    # 折叠入口在恢复后的页面上依然双向可用。
    restored[0].summary_toggle.click()
    assert not restored[0].process_content.isVisible()
    assert not restored[0].activities_toggle.isVisible()
    restored[0].summary_toggle.click()
    assert restored[0].process_content.isVisible()
    assert restored[0].activities_toggle.isHidden()


def test_restored_multi_step_turn_keeps_one_collapsed_process_summary(window):
    from codepulse.llm import ToolUseBlock
    conv = Conversation()
    conv.add_user("帮我查资料")
    conv.add_assistant("先查询天气", tool_uses=[ToolUseBlock("weather", "mcp__weather__get_weather", {"city": "玉林"})])
    conv.add_tool_result("weather", '{"天气":"晴"}')
    conv.add_assistant("再读取文件", tool_uses=[ToolUseBlock("file", "read", {"path": "README.md"})])
    conv.add_tool_result("file", "文件内容")
    conv.add_assistant("这是最终答复。")
    for index, message in enumerate(conv.history):
        message.created_at = 100 + index*5
    window.conversation = conv
    window._render_conversation()
    assistants = [message for message in window.transcript.messages if message.role == "assistant"]
    assert len(assistants) == 1
    assistant = assistants[0]
    assert assistant.body.toPlainText() == "这是最终答复。"
    assert assistant.activity.process_content.isHidden()
    assert assistant.activity.summary_toggle.text() == "用时 25s"
    assert set(assistant.activity.records) == {"weather", "file"}


def test_long_reply_grows_inside_chat_scroll_without_clipping(window):
    window._set_chat_mode(True)
    window._start_message("assistant")
    window._append("一段较长的回复，验证换行和滚动。"*300)
    QApplication.processEvents()
    QTest.qWait(50)
    body = window.transcript.current.body
    assert body.height() >= body.document().size().height()
    assert window.transcript.verticalScrollBar().maximum() > 0
    assert window.transcript.verticalScrollBar().value() == window.transcript.verticalScrollBar().maximum()


@pytest.mark.parametrize('size', [(940, 700), (1280, 820)])
@pytest.mark.parametrize('lines', [1, 5])
def test_chat_clip_reaches_header_and_composer_edges(window, size, lines):
    window._set_chat_mode(True)
    window.resize(*size)
    window.input.setPlainText('\n'.join(['输入内容'] * lines))
    QApplication.processEvents()
    window._layout_stage()
    origin = window.transcript.viewport().mapTo(window, QPoint(0, 0))
    # 「⌁ 已回复」状态条已删除，对话区现在直接从顶栏下缘开始。
    header_end = window.topbar.mapTo(window, QPoint(0, window.topbar.height())).y()
    assert origin.y() == header_end
    assert window.transcript.geometry().bottom()+1 == window.compose_group.geometry().top()
    fade_end = window.transcript.viewport().mapTo(window.stage,
        QPoint(0, window.transcript.viewport().height())).y()
    assert fade_end == window.composer.mapTo(window.stage, QPoint()).y()


def test_project_tree_keeps_all_histories_and_pin_reorders(window, tmp_path):
    """侧栏空间树：每个空间的会话都列得出来，置顶真的会重排。

    原来这里断言的是平铺列表 `sessions_box` 的条目数和顺序。那个控件已经
    不上屏（只在后台给 Ctrl+R / 按 id 打开会话兜底），用户看到的是空间树，
    所以断言改成对准 `project_lists`。
    """
    from codepulse.desktop.theme import desktop_theme as theme
    first = Conversation()
    first.add_user("本项目的问题")
    second = Conversation()
    second.add_user("另一个项目的问题")
    third = Conversation()
    third.add_user("另一个项目的第二个问题")
    peer = tmp_path / "Lab"
    peer.mkdir()
    save_session(str(window.project), "reference-first", first)
    save_session(str(peer), "reference-second", second)
    save_session(str(peer), "reference-third", third)
    window.project_registry.add(peer)
    window.session_id = "reference-first"
    window._refresh_sessions()
    window.apply_theme(theme.DARK)
    reference = window.reference_chrome
    assert reference.active
    navigation = window.sidebar_navigation
    # 深色档那四块侧栏控件（nav / filters / grouping / pins）已被删除：它们被
    # `SidebarNavigation` 无条件隐藏，且后者覆盖了同样的需求。
    for name in ("nav", "filters", "grouping", "pins"):
        assert not hasattr(reference, name), f"深色档的 {name} 又被加回来了"
    assert window.projects_heading.isVisible(), "「空间 (N)」标题要上屏"
    assert window.new_button.text() == "新建任务"
    # 两个空间都在树里；当前空间默认展开，会话挂在它下面。
    assert window.project in window.project_buttons
    assert peer in window.project_buttons
    assert window.project_buttons[window.project].count == 1
    assert window.project_buttons[peer].count == 2
    assert navigation.project_lists[window.project].count() == 1
    # 展开另一个空间后，它的两条会话同样列出来（平铺列表时代靠 sessions_box）。
    navigation.expanded.add(peer)
    window._refresh_sessions()
    assert navigation.project_lists[peer].count() == 2
    # 置顶真的会重排：把较早的那条置顶，它移到列表第一位。
    navigation.toggle_pin("reference-third", peer)
    assert navigation.is_pinned("reference-third", peer)
    assert navigation.project_lists[peer].item(0).data(Qt.ItemDataRole.UserRole) == "reference-third"
    assert load_session(str(peer), "reference-second")[1].history[0].content == "另一个项目的问题"
    navigation.toggle_pin("reference-third", peer)
    window.apply_theme(theme.LIGHT)
    QApplication.processEvents()
    assert not reference.active
    assert window.session_search.isVisible()
    assert not hasattr(navigation, "header_search")
    assert window.new_button.isVisible()


def test_the_new_task_button_sits_on_an_elevated_surface_with_soft_contrast(qapp):
    """「新建任务」在深色/浅色下使用 `new_task_bg` 柔和抬升表面，悬停态切到 `session_selected`。"""
    from codepulse.desktop.theme import desktop_theme as theme
    previous = theme.DARK if theme.is_dark() else theme.LIGHT
    button = NavigationButton("新建任务", "new_task", elevated=True)
    try:
        theme.set_theme(theme.DARK)
        assert button.fill_token(False) == "new_task_bg"
        assert (QColor(theme.token("new_task_bg")).lightness()
                > QColor(theme.token("sidebar")).lightness()), "深色下按钮底面应略亮于侧栏"
        theme.set_theme(theme.LIGHT)
        assert button.fill_token(False) == "new_task_bg"
    finally:
        theme.set_theme(previous)
    # 悬停/聚焦仍使用高亮选中面。
    assert button.fill_token(True) == "session_selected"


def test_new_chat_button_creates_independent_project_chats_and_preserves_old_history(window, tmp_path):
    peer = tmp_path / "another-project"
    peer.mkdir()
    previous = Conversation()
    previous.add_user("原有项目的历史问题")
    previous.add_assistant("原有项目的回答")
    save_session(str(window.project), "existing-chat", previous)
    initial = window.project
    window._set_project(peer, opened=True)
    window.new_button.click()
    first = window.session_id
    assert first and not window.conversation.history
    assert window.sidebar_navigation.project_lists[peer].item(0).data(Qt.ItemDataRole.UserRole) == first
    window.conversation.add_user("这个项目的新问题")
    window.conversation.add_assistant("这条会话的回答")
    window._refresh_sessions()
    window.new_button.click()
    second = window.session_id
    assert first != second and not window.conversation.history
    assert len(load_session(str(peer), first)[1].history) == 2
    assert load_session(str(peer), second)[1].history == []
    assert len(load_session(str(initial), "existing-chat")[1].history) == 2
    children = window.sidebar_navigation.project_lists[peer]
    older = next(children.item(i) for i in range(children.count()) if children.item(i).data(Qt.ItemDataRole.UserRole) == first)
    window._open_selected_session(older)
    assert window.conversation.history[0].content == "这个项目的新问题"
    assert window.sessions_box.item(0).data(Qt.ItemDataRole.UserRole) == first
    # 空的新任务一旦被丢下就不留档案：切走那一刻它就没了（用户明确要求）。
    from codepulse.sessions import get_session_file_path
    assert not get_session_file_path(peer, second).exists()
    assert len(window.sidebar_navigation.project_lists[peer].findItems("新任务", Qt.MatchFlag.MatchExactly)) == 0
    window._remember_project_view(save=True)
    reopened = desktop_glass.SilverDesktopApp(initial)
    try:
        reopened._set_project(peer, opened=True)
        reopened._refresh_sessions()
        assert {reopened.sidebar_navigation.project_lists[peer].item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(reopened.sidebar_navigation.project_lists[peer].count())} == {first}
    finally:
        reopened.close()
        reopened.deleteLater()


def test_opening_old_cross_project_chat_moves_it_to_recent_without_modifying_archive(window, tmp_path):
    old = Conversation()
    old.add_user("早期项目的老对话")
    save_session(str(window.project), "old", old)
    original_project = window.project
    peer = tmp_path / "later-project"
    peer.mkdir()
    newer = Conversation()
    newer.add_user("另一个项目更新的对话")
    save_session(str(peer), "newer", newer)
    window.project_registry.add(peer)
    window._refresh_sessions()
    assert window.sessions_box.item(0).data(Qt.ItemDataRole.UserRole) == "newer"
    window._open_selected_session(window.sessions_box.item(0))
    old_item = next(window.sessions_box.item(i) for i in range(window.sessions_box.count())
                    if window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) == "old")
    from codepulse.sessions import get_session_file_path
    archive = get_session_file_path(original_project, "old")
    before = archive.read_bytes()
    window._open_selected_session(old_item)
    assert window.project == original_project
    # 「最近」按轮次结束时间排：点开旧对话不改列表顺序，也不改写原存档。
    assert window.sessions_box.item(0).data(Qt.ItemDataRole.UserRole) == "newer"
    assert archive.read_bytes() == before
    assert original_project in window.sidebar_navigation.project_lists
    # A background update must not count as reopening the peer conversation.
    time.sleep(.01)
    newer.add_assistant("后台补充的回答")
    save_session(str(peer), "newer", newer)
    window._refresh_sessions()
    assert window.sessions_box.item(0).data(Qt.ItemDataRole.UserRole) == "newer"


def test_project_chat_menu_survives_refresh_and_targets_its_own_project(window, tmp_path, monkeypatch):
    original = window.project
    peer = tmp_path / "peer-menu"
    peer.mkdir()
    for project in (original, peer):
        conversation = Conversation()
        conversation.add_user("相同标题")
        save_session(str(project), "same-id", conversation)
    window._set_project(peer, opened=True)
    window._refresh_sessions()
    children = window.sidebar_navigation.project_lists[peer]
    position = children.visualItemRect(children.item(0)).center()
    window.conversation_view._show_session_menu(position, source=children)
    menu = window._session_menu
    window._refresh_sessions()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    monkeypatch.setattr(window, "_ask_session_title", lambda _: "只改另一个项目")
    rename = next(row for row in menu.rows if row.text() == "重命名")
    rename.click()
    assert load_session(str(peer), "same-id")[0].title == "只改另一个项目"
    assert load_session(str(original), "same-id")[0].title == "相同标题"
    assert window.sidebar_navigation.project_lists[peer].item(0).text() == "只改另一个项目"


def test_a_blank_new_task_leaves_nothing_behind_on_launch(window):
    """没开始对话就退出的「新任务」不留档案，下次启动也不该冒出一条空会话。"""
    window.sidebar_navigation.new_chat()
    identity = window.session_id
    assert identity and not window.conversation.history
    window.close()
    reopened = desktop_glass.SilverDesktopApp(window.project)
    try:
        assert reopened.session_id is None
        assert not reopened.conversation.history
        assert not reopened.showing_chat
        from codepulse.sessions import get_session_file_path, list_sessions
        assert not get_session_file_path(reopened.project, identity).exists()
        assert identity not in {meta.session_id for meta in list_sessions(str(reopened.project))}
    finally:
        reopened.close()
        reopened.deleteLater()


def test_clearing_project_selection_preserves_project_history_and_separates_general_chats(window):
    from codepulse.desktop.theme import desktop_theme as theme
    original = window.project
    window.sidebar_navigation.new_chat()
    project_id = window.session_id
    window.conversation.add_user("属于项目的对话")
    window.conversation.add_assistant("原有回答")
    window.input.setPlainText("项目未发送草稿")
    theme_before = theme.current()
    window.clear_project_selection()
    assert window.selected_project is None
    assert window.selected_project is None
    assert theme.current() == theme_before
    assert original in window.project_paths
    assert window._general_project not in window.project_paths
    # 取消选择后没有任何**注册项目**处于高亮；「普通聊天」是伪空间，它才是当前项。
    assert not any(button.property("projectActive") for project, button in window.project_buttons.items()
                   if project != window._general_project)
    assert [m.content for m in load_session(str(original), project_id)[1].history] == ["属于项目的对话", "原有回答"]
    window.new_button.click()
    general_id = window.session_id
    window.conversation.add_user("没有项目的普通聊天")
    window._refresh_sessions()
    assert len(load_session(str(window._general_project), general_id)[1].history) == 1
    assert {window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) for i in range(window.sessions_box.count())} == {project_id, general_id}
    window._set_project(original, opened=True)
    assert window.selected_project == original
    assert window.session_id == project_id
    assert window.input.toPlainText() == "项目未发送草稿"
    assert window.selected_project is not None
    window.clear_project_selection()
    assert window.session_id == general_id
    assert window.conversation.history[0].content == "没有项目的普通聊天"


def test_unselected_project_and_both_chat_histories_survive_reopen(window):
    original = window.project
    window.new_button.click()
    project_id = window.session_id
    window.conversation.add_user("重启之前的项目聊天")
    window.clear_project_selection()
    window.new_button.click()
    general_id = window.session_id
    window.conversation.add_user("重启之前的普通聊天")
    window.close()
    reopened = desktop_glass.SilverDesktopApp(original)
    try:
        assert reopened.selected_project is None
        assert reopened.session_id is None
        assert not reopened.conversation.history
        assert not reopened.showing_chat
        reopened._open_session_by_id(general_id)
        assert reopened.session_id == general_id
        assert reopened.conversation.history[0].content == "重启之前的普通聊天"
        assert reopened._general_project not in reopened.project_paths
        reopened._set_project(original, opened=True)
        assert reopened.session_id == project_id
        assert reopened.conversation.history[0].content == "重启之前的项目聊天"
    finally:
        reopened.close()
        reopened.deleteLater()


@pytest.mark.parametrize("general", [False, True])
def test_startup_home_preserves_history_until_explicitly_opened(window, general):
    original = window.project
    if general:
        window.clear_project_selection()
    window.new_button.click()
    saved_project = window.project
    saved_id = window.session_id
    window.conversation.add_user("启动时不自动打开的历史会话")
    window.file_workspace.set_open(True)
    window.file_workspace.toggle_expanded()
    window.close()
    key = window._project_session_key(saved_project)
    assert window._settings.value(key) == saved_id

    # Closing an untouched home must not erase the last-session pointer either.
    for attempt in range(2):
        # Old versions persisted this flag; migrating users also start clean.
        window._settings.setValue("workspace/open", True)
        window._settings.sync()
        reopened = desktop_glass.SilverDesktopApp(original)
        try:
            reopened.show()
            QTest.qWait(100)
            assert reopened.project == saved_project
            assert reopened.session_id is None
            assert not reopened.conversation.history
            assert not reopened.showing_chat
            assert not reopened._session_hooks_started
            assert not reopened.sessions_box.selectedItems()
            assert reopened.file_workspace.isHidden()
            assert not reopened.file_workspace.requested_open
            assert not reopened.file_workspace.expanded
            assert not reopened.file_workspace.toggle_button.isChecked()
            assert reopened.workspace_column.isVisible()
            assert reopened._settings.value(key) == saved_id
            assert load_session(str(saved_project), saved_id)[1].history[0].content == "启动时不自动打开的历史会话"
            if attempt:
                item = next(reopened.sessions_box.item(i)
                            for i in range(reopened.sessions_box.count())
                            if reopened.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) == saved_id)
                reopened._open_selected_session(item)
                QTest.qWait(100)
                assert reopened.session_id == saved_id
                assert reopened.showing_chat
                assert reopened.conversation.history[0].content == "启动时不自动打开的历史会话"
        finally:
            reopened.close()
            reopened.deleteLater()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            QApplication.processEvents()
        assert window._settings.value(key) == saved_id


def test_clear_selection_during_reply_keeps_the_turn_running(window, monkeypatch):
    """对话进行中允许切到默认工作区：轮次归会话所有，切走不取消、不干扰。"""
    import asyncio
    import threading as _threading

    from codepulse.agent import Event

    started, release, cancelled = {}, _threading.Event(), set()

    class ControlledAgent:
        def __init__(self, *args, **kwargs):
            self.cwd = kwargs["cwd"]

        async def run(self, conversation):
            prompt = conversation.history[-1].content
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
    original = window.project
    window.input.setPlainText("继续跑的轮次")
    window.send()
    deadline = time.monotonic() + 5
    while "继续跑的轮次" not in started and time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
        window._drain()
    assert started
    session_id, controller = window.session_id, window.session_controller
    window.clear_project_selection()
    assert window.project == window._general_project
    assert not window.busy
    assert window.session_controller is not controller
    release.set()
    deadline = time.monotonic() + 5
    while window.session_runs.find(original, session_id).running and time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
        window._drain()
    assert cancelled == set()
    _, saved = load_session(str(original), session_id)
    assert saved.history[-1].content == "继续跑的轮次完成"


def test_general_recent_entry_reopens_without_becoming_a_registered_project(window):
    original = window.project
    window.clear_project_selection()
    window.new_button.click()
    identity = window.session_id
    window.conversation.add_user("从最近打开的普通聊天")
    window._set_project(original, opened=True)
    item = next(window.sessions_box.item(i) for i in range(window.sessions_box.count())
                if window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) == identity)
    window._open_selected_session(item)
    assert window.selected_project is None
    assert window.session_id == identity
    assert window._general_project in window.project_buttons
    assert window.project_buttons[window._general_project].text() == '默认工作区'
    assert window._general_project not in window.project_paths
    assert window.conversation.history[0].content == "从最近打开的普通聊天"
    item = window.sessions_box.item(0)
    window._confirm = lambda *args, **kwargs: True   # 侧栏删除现在要过确认门
    window._delete_session(item)
    assert window.selected_project is None and window.session_id is None
    assert original in window.project_buttons


def test_deleting_the_open_session_closes_its_writer_before_removing_the_archive(window):
    """回归：删「刚用过、想删掉的这一场」曾经必然失败（WinError 32）。

    Writer 用 open("ab") 常开 conversation.jsonl，Windows 不允许删除仍被打开的
    文件；旧实现在没有切换会话的前提下直接 rmtree，于是只能报「删除失败：另一个
    程序正在使用此文件」。修复要求：删前先 ``session_controller.close()`` 放掉
    句柄（只放句柄、不换身份），删成功后才 ``new_chat()`` 落到新会话。
    """
    from PySide6.QtWidgets import QListWidgetItem
    from codepulse.desktop.chat.desktop_conversations import SESSION_PROJECT_ROLE
    from codepulse.sessions import get_session_file_path

    window.new_chat()
    window.conversation.add_user("今天先聊到这里")
    window.session_controller.save()
    session_id, project = window.session_id, window.project
    archive = get_session_file_path(project, session_id)
    assert archive.exists()
    assert window.session_controller.writer is not None

    item = QListWidgetItem("今天先聊到这里")
    item.setData(Qt.ItemDataRole.UserRole, session_id)
    item.setData(SESSION_PROJECT_ROLE, project)
    window._confirm = lambda *args, **kwargs: True   # 侧栏删除现在要过确认门
    window._delete_session(item)

    assert window.session_id is None                  # 删掉当前会话后落到新会话
    assert not archive.exists() and not archive.parent.exists()
    assert window.status.text() == "会话已删除"


def test_release_closes_a_finished_run_writer_without_touching_its_archive(window):
    """被切走、但这一轮早已结束的运行轮仍攥着句柄：release 只放句柄，不删档。

    旧实现按"有没有 run"一刀切，把这类会话也挡在删除门外（提示先停止任务）；
    release 之后它们可以正常删除，仍在跑的轮才继续被拒。
    """
    from types import SimpleNamespace
    from codepulse.desktop.chat.desktop_session_cache import session_key
    from codepulse.sessions import get_session_file_path

    window.new_chat()
    window.conversation.add_user("被切走的一场对话")
    window.session_controller.save()
    controller, session_id, project = window.session_controller, window.session_id, window.project
    assert controller.writer is not None
    run = SimpleNamespace(running=True, controller=controller, page=None, pending=[])
    window.session_runs.runs[session_key(project, session_id)] = run

    assert window.session_runs.release(project, session_id) is False   # 还在跑：不放手
    assert controller.writer is not None

    run.running = False
    assert window.session_runs.release(project, session_id) is True
    assert controller.writer is None
    assert get_session_file_path(project, session_id).exists()          # 只放句柄，没删档


def test_deleting_a_current_session_with_a_finished_run_removes_it(window):
    """用户实际场景：这一场刚用完（轮次已结束）→ 点删除必须成功。

    旧实现只要 ``runs`` 里有这条记录就拒绝（提示"先停止任务"），而已经结束的轮
    仍留在里面，于是"刚刚用过的会话删不掉"。现在按 ``running`` 判定：结束的轮
    先 release 放句柄，再删档。
    """
    from types import SimpleNamespace
    from PySide6.QtWidgets import QListWidgetItem
    from codepulse.desktop.chat.desktop_conversations import SESSION_PROJECT_ROLE
    from codepulse.desktop.chat.desktop_session_cache import session_key
    from codepulse.sessions import get_session_file_path

    window.new_chat()
    window.conversation.add_user("跑完这一轮就想删掉")
    window.session_controller.save()
    controller, session_id, project = window.session_controller, window.session_id, window.project
    archive = get_session_file_path(project, session_id)
    assert archive.exists() and controller.writer is not None
    window.session_runs.runs[session_key(project, session_id)] = SimpleNamespace(
        running=False, controller=controller, page=None, pending=[])

    item = QListWidgetItem("跑完这一轮就想删掉")
    item.setData(Qt.ItemDataRole.UserRole, session_id)
    item.setData(SESSION_PROJECT_ROLE, project)
    window._confirm = lambda *args, **kwargs: True   # 侧栏删除现在要过确认门
    window._delete_session(item)

    assert window.status.text() == "会话已删除"
    assert not archive.exists() and not archive.parent.exists()
    assert window.session_runs.find(project, session_id) is None


def test_deleting_a_running_current_session_stops_and_removes_it(window):
    """确认删除正在运行的当前会话时：停止任务、废弃写入、删档并回到空闲新会话。"""
    from types import SimpleNamespace
    from PySide6.QtWidgets import QListWidgetItem
    from codepulse.desktop.chat.desktop_conversations import SESSION_PROJECT_ROLE
    from codepulse.desktop.chat.desktop_session_cache import session_key
    from codepulse.sessions import get_session_file_path

    window.new_chat()
    window.conversation.add_user("这一轮还在跑")
    window.session_controller.save()
    controller, session_id, project = window.session_controller, window.session_id, window.project
    archive = get_session_file_path(project, session_id)
    assert archive.exists() and controller.writer is not None

    cancelled = []
    rejected = []
    window.busy = True
    window.transcript.set_busy(True)
    run = SimpleNamespace(
        running=True,
        controller=controller,
        runner=SimpleNamespace(cancel=lambda: cancelled.append(True)),
        page=None,
        pending=[SimpleNamespace(reject=lambda: rejected.append(True))],
        thread=None,
    )
    window.session_runs.runs[session_key(project, session_id)] = run

    confirm_messages = []
    def confirm(title, message, button_text):
        confirm_messages.append((title, message, button_text))
        return True

    item = QListWidgetItem("这一轮还在跑")
    item.setData(Qt.ItemDataRole.UserRole, session_id)
    item.setData(SESSION_PROJECT_ROLE, project)
    window._confirm = confirm
    window._delete_session(item)

    assert len(confirm_messages) == 1
    assert "正在运行" in confirm_messages[0][1]
    assert "停止" in confirm_messages[0][1]
    assert cancelled == [True]
    assert rejected == [True]
    assert controller.discarded is True
    assert controller.writer is None
    assert window.status.text() == "会话已删除"
    assert not archive.exists() and not archive.parent.exists()
    assert window.session_runs.find(project, session_id) is None
    assert window.session_id != session_id
    assert window.session_controller is not controller
    assert window.busy is False
    assert window.send_controls.currentWidget() is window.send_button

    # 模拟旧 worker 线程在取消收尾时再次追加消息并调用 save()，绝不能把已删会话写回磁盘。
    controller.conversation.add_assistant("迟到的取消提示")
    controller.save(model="demo", provider="demo")
    assert not archive.exists() and not archive.parent.exists()


def test_deleting_a_running_background_session_keeps_current_session_intact(window):
    """删除后台正在运行的会话时，不影响当前会话，并清理其残留待回放事件。"""
    from collections import deque
    from types import SimpleNamespace
    from codepulse.conversation import Conversation
    from codepulse.desktop import desktop_events as events
    from codepulse.desktop.chat.desktop_session_cache import session_key
    from codepulse.session.controller import SessionController
    from codepulse.sessions import get_session_file_path

    window.new_chat()
    window.conversation.add_user("当前会话")
    window.session_controller.save()
    current_id = window.session_id
    current_cancel = window._cancel_requested

    bg_controller = SessionController(window.project)
    bg_conv = Conversation()
    bg_conv.add_user("后台运行中的会话")
    bg_controller.bind(window.project, bg_conv, "bg-running-del")
    bg_controller.save()
    bg_archive = get_session_file_path(window.project, "bg-running-del")
    assert bg_archive.exists()

    cancelled = []
    rejected = []
    bg_run = SimpleNamespace(
        running=True,
        controller=bg_controller,
        runner=SimpleNamespace(cancel=lambda: cancelled.append(True)),
        page=None,
        pending=[SimpleNamespace(reject=lambda: rejected.append(True))],
        thread=None,
    )
    window.session_runs.runs[session_key(window.project, "bg-running-del")] = bg_run
    window.session_runs.replay = deque([
        events.Stage("后台阶段", scope=events.EventScope.session(bg_controller.identity)),
        events.Stage("当前阶段", scope=events.EventScope.session(window.session_controller.identity)),
    ])

    assert window.conversation_view.delete_session_files(window.project, "bg-running-del") is True
    assert cancelled == [True]
    assert rejected == [True]
    assert bg_controller.discarded is True
    assert not bg_archive.exists() and not bg_archive.parent.exists()
    assert window.session_runs.find(window.project, "bg-running-del") is None
    assert len(window.session_runs.replay) == 1
    assert window.session_runs.replay[0].text == "当前阶段"
    assert window.session_id == current_id
    assert window._cancel_requested is current_cancel
    assert not current_cancel.is_set()
    assert window.status.text() == "会话已删除"
    window.session_runs.runs.pop(session_key(window.project, current_id), None)


def test_deleting_an_unsaved_running_session_succeeds_and_resets_ui(window):
    """刚点发送、档案尚未落盘的运行中会话被删除时，仍应停止并复位到空闲新会话。"""
    from types import SimpleNamespace
    from codepulse.desktop.chat.desktop_session_cache import session_key

    window.new_chat()
    window.session_id = "unsaved-running"
    window.session_controller.session_id = "unsaved-running"
    window.session_controller.runtime.session_id = "unsaved-running"
    controller, project = window.session_controller, window.project
    cancelled = []
    window.busy = True
    window.transcript.set_busy(True)
    window.session_runs.runs[session_key(project, "unsaved-running")] = SimpleNamespace(
        running=True,
        controller=controller,
        runner=SimpleNamespace(cancel=lambda: cancelled.append(True)),
        page=None,
        pending=[],
        thread=None,
    )

    assert window.conversation_view.delete_session_files(project, "unsaved-running") is True
    assert cancelled == [True]
    assert controller.discarded is True
    assert window.busy is False
    assert window.session_id != "unsaved-running"
    assert window.status.text() == "会话已删除"


def test_sidebar_delete_requires_confirmation(window):
    """侧栏「⋯ → 删除」与窗口命令删当前会话同一道确认门：取消就什么都不发生。

    旧实现从侧栏删任意历史会话一次误点直接 rmtree（连检查点一起），而删「正在
    看的这条」反而有确认——同一类不可逆操作两个入口必须口径一致。
    """
    from PySide6.QtWidgets import QListWidgetItem
    from codepulse.desktop.chat.desktop_conversations import SESSION_PROJECT_ROLE
    from codepulse.desktop.chat.desktop_session_cache import session_key
    from codepulse.sessions import get_session_file_path

    window.new_chat()
    window.conversation.add_user("删之前再想想")
    window.session_controller.save()
    session_id, project = window.session_id, window.project
    archive = get_session_file_path(project, session_id)
    assert archive.exists()

    item = QListWidgetItem("删之前再想想")
    item.setData(Qt.ItemDataRole.UserRole, session_id)
    item.setData(SESSION_PROJECT_ROLE, project)
    window._confirm = lambda *args, **kwargs: False   # 用户在确认框点了取消
    window._delete_session(item)

    assert archive.exists() and archive.parent.exists()
    assert window.session_id == session_id            # 取消后身份也不动
    window.session_runs.runs.pop(session_key(project, session_id), None)


def test_window_command_also_releases_the_writer_before_deleting(window):
    """窗口命令「删除当前会话」与侧栏菜单共用同一条流程，不能各写一份。

    旧实现里这条入口直接 ``delete_session``，当前会话的 writer 还开着，必然
    WinError 32——和侧栏菜单踩的是同一个坑。
    """
    from codepulse.sessions import get_session_file_path

    window.new_chat()
    window.conversation.add_user("从命令入口删掉这一场")
    window.session_controller.save()
    session_id, project = window.session_id, window.project
    archive = get_session_file_path(project, session_id)
    assert archive.exists() and window.session_controller.writer is not None

    window._confirm = lambda *args, **kwargs: True
    window._delete_current_session()

    assert window.status.text() == "会话已删除"
    assert not archive.exists() and not archive.parent.exists()


def test_the_reference_chrome_draws_no_window_traffic_lights(window):
    """侧栏顶部那排 macOS 红黄绿交通灯已被用户要求去掉，别再回来。

    走**控件树**而不是 `grab()` 取像素：在这个文件靠后的位置对窗口做截图会触发
    Qt 的堆损坏（Windows 0xc0000374），加了不划算。这里改为断言"侧栏里没有任何
    控件带着交通灯那三个颜色"，复制粘贴回来也会被抓到。
    视觉效果另用离线探针核对过（侧栏顶部 80px 内三色像素均为 0）。
    """
    from dataclasses import replace
    from PySide6.QtWidgets import QPushButton, QWidget
    from codepulse.desktop.theme import desktop_theme as theme

    orig_theme = window.preferences.theme
    window._apply_settings(replace(window.preferences, theme=theme.DARK))
    try:
        QApplication.processEvents()
        assert window.reference_chrome.active

        side = window.navigation_sidebar
        lights = ("#ff6058", "#ffca2f", "#2bc93b", "#ff5f57", "#febc2e", "#28c840")
        painted = [(w.objectName(), w.styleSheet()[:60])
                   for w in side.findChildren(QWidget)
                   if any(c in w.styleSheet().lower() for c in lights)]
        assert not painted, f"侧栏里又有交通灯控件：{painted}"

        named = [w for w in side.findChildren(QWidget)
                 if w.accessibleName() in {"关闭", "最小化", "最大化 / 还原"}]
        assert not named, f"侧栏里又出现窗口控制按钮：{[w.accessibleName() for w in named]}"
    finally:
        window._apply_settings(replace(window.preferences, theme=orig_theme))

    assert not [b for b in side.findChildren(QPushButton)
                if b.size().width() == 12 and b.size().height() == 12], "侧栏里又出现 12x12 的圆点"


def test_shared_chrome_keeps_the_window_buttons_and_drops_the_more_menu(window):
    """各主题顶栏右侧采用新版布局：状态灯和窗口控制始终保留。

    这里额外盯住一个**功能性**的点，不只是外观：窗口是无边框的（`FramelessWindowHint`），
    原先把 `window_controls` 和分享 / Spark 一起藏掉，深色档下屏幕上**没有任何关闭入口**。
    所以「− □ × 在深色档必须可见」是硬要求，顺带盯住它们的字色不能还是浅色档的深灰。
    """
    from codepulse.desktop.theme import desktop_theme as theme

    window.apply_theme(theme.DARK)
    QApplication.processEvents()
    reference = window.reference_chrome
    assert reference.active

    assert not hasattr(reference, "tool_group"), "「文件夹 / 终端 / 面板」胶囊又被加回来了"
    assert not hasattr(window, "more_button"), "顶栏那枚 ⋯ 是死件，2026-10-19 已删除"
    assert window.window_controls.isVisibleTo(window), "深色档必须露出 − □ ×：窗口是无边框的"
    assert window.file_workspace.toggle_button.parent() is window.topbar
    assert window.file_workspace.toggle_button.isVisibleTo(window), "面板开关要能从顶栏点到"

    def window_button_rule():
        """窗口按钮的字色规则挂在 `WindowCommandBar` / `TopBar` 的样式表上
        （按钮已重构成自绘胶囊段，窗口级样式表只剩几何）。"""
        carriers = [window, window.topbar, window.window_controls]
        for obj in carriers:
            sheet = obj.styleSheet().replace(" ", "")
            marker = "QPushButton#windowButton{"
            if marker not in sheet:
                continue
            start = sheet.index(marker) + len(marker)
            rule = sheet[start:sheet.index("}", start)]
            if "color:" in rule:
                return rule
        raise AssertionError("QPushButton#windowButton 规则丢了 color 属性")

    dark_rule = window_button_rule()
    assert "border:none" in dark_rule
    assert "background" not in dark_rule, "窗口按钮不能有底色，否则会在顶栏上画成一块方块"
    dark_glyph = QColor(dark_rule.split("color:")[1].split(";")[0])
    assert dark_glyph.lightnessF() > 0.4, f"深色顶栏上的窗口按钮字色太暗，等于隐形：{dark_glyph.name()}"

    window.apply_theme(theme.LIGHT)
    QApplication.processEvents()
    assert window.window_controls.isVisibleTo(window)
    light_rule = window_button_rule()
    assert "background" not in light_rule
    light_glyph = QColor(light_rule.split("color:")[1].split(";")[0])
    assert dark_glyph.lightnessF() > light_glyph.lightnessF(), \
        f"窗口按钮没有跟随主题换字色：深色档 {dark_glyph.name()} / 浅色档 {light_glyph.name()}"


def test_composer_and_controls_follow_the_theme(window):
    """The card, editor and placeholder switch together without a white island."""
    from PySide6.QtGui import QPalette

    from codepulse.desktop.theme import desktop_theme as theme

    for mode in (theme.DARK, theme.LIGHT, theme.DARK):
        window.apply_theme(mode)
        QApplication.processEvents()
        image = window.composer.grab().toImage()
        expected_surface = theme.token_color("sidebar" if mode == theme.DARK else "sheet")
        assert image.pixelColor(image.width() // 2,
                                round(5 * window.composer.devicePixelRatioF())) == expected_surface
        assert window.input.palette().color(QPalette.ColorRole.Text) == theme.token_color("ink")
        assert window.input.palette().color(QPalette.ColorRole.PlaceholderText) == theme.token_color("faint")
        assert not window.input.property("_codepulseLightSurface")
        for item in (window.add_button, window.send_button, window.stop_button, window.cancel_edit_button):
            assert not item.property("lightIsland")
        assert theme.current() == mode


def test_input_and_attachment_colors_survive_cross_window_theme_refresh(window, tmp_path):
    from dataclasses import replace

    from PySide6.QtCore import QMimeData
    from PySide6.QtGui import QImage, QPalette
    from PySide6.QtWidgets import QLabel, QPushButton

    from codepulse.desktop.theme import desktop_theme as theme

    assert window._apply_settings(replace(window.preferences, theme=theme.DARK),
                                  changed_fields={"theme"})
    note = tmp_path / "theme-check.txt"
    note.write_text("附件文字跟随输入卡主题", encoding="utf-8")
    window._add_files([str(note)])
    image = QImage(40, 30, QImage.Format.Format_RGB32)
    image.fill(QColor("#417bab"))
    mime = QMimeData()
    mime.setImageData(image)
    window.input.insertFromMimeData(mime)
    assert len(window.file_chip_buttons) == 2

    other_project = tmp_path / "second-window"
    other_project.mkdir()
    other = desktop_glass.SilverDesktopApp(other_project)
    other.user_config_path = tmp_path / "unused-other-config.yaml"
    other.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        other.show()
        QApplication.processEvents()
        for chosen in (theme.LIGHT, theme.DARK):
            assert other._apply_settings(replace(other.preferences, theme=chosen),
                                         changed_fields={"theme"})
            # A theme refresh from another window must recolor the editor and
            # existing attachments together, including their placeholders.
            theme.refresh_widgets()
            QApplication.processEvents()
            assert theme.current() == chosen
            for client in (window, other):
                assert not client.input.property("_codepulseLightSurface")
                template = client.input.property(theme.STYLE_TEMPLATE_PROPERTY)
                assert client.input.styleSheet() == theme.css(template)
                assert theme.token("ink") in client.input.styleSheet()
                assert client.input.palette().color(QPalette.ColorRole.PlaceholderText) == \
                    theme.token_color("faint")
            labels = [label for chip in window.file_chip_buttons
                      for label in chip.findChildren(QLabel)]
            thumbnails = [button for chip in window.file_chip_buttons
                          for button in chip.findChildren(QPushButton)
                          if not isinstance(button, desktop_glass.LiquidButton)]
            assert labels and thumbnails
            for child in [*labels, *thumbnails]:
                assert not child.property("_codepulseLightSurface")
                assert child.styleSheet() == theme.css(child.property(theme.STYLE_TEMPLATE_PROPERTY))
            assert all(theme.token("ink") in label.styleSheet() for label in labels)
    finally:
        other.close()
        other.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_scrolled_chat_fades_to_wallpaper_at_both_edges(window):
    from PySide6.QtWidgets import QFrame
    background = QPixmap(8, 8)
    background.fill(QColor("white"))
    window._background_pixmap = background
    window._background_cache_key = None
    window._set_chat_mode(True)
    chat = window.transcript
    chat.rows.setContentsMargins(0, 0, 0, 0)
    solid = QFrame()
    solid.setStyleSheet("background: black;")
    solid.setFixedHeight(3000)
    chat.rows.addWidget(solid)
    QApplication.processEvents()
    QTest.qWait(30)
    bar = chat.verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum()//2)
    QApplication.processEvents()
    image = window.grab().toImage()
    ratio = image.devicePixelRatio()
    origin = chat.viewport().mapTo(window, QPoint(0, 0))
    height = chat.viewport().height()
    x = round((origin.x()+chat.viewport().width()/2)*ratio)
    def red(y):
        return image.pixelColor(x, round((origin.y()+y)*ratio)).red()
    assert red(2) > red(12) > red(24) > red(40)
    assert red(height-3) > red(height-13) > red(height-25) > red(height-41)
    bar.setValue(bar.minimum())
    QApplication.processEvents()
    if chat.edge_fade is not None:
        stops = chat.edge_fade.opacityMask().gradient().stops()
        assert stops[0][1].alpha() == 255  # First content doesn't disappear.
    else:
        assert chat._top_fade.isHidden() and not chat._bottom_fade.isHidden()
    bar.setValue(bar.maximum())
    QApplication.processEvents()
    if chat.edge_fade is not None:
        stops = chat.edge_fade.opacityMask().gradient().stops()
        assert stops[-1][1].alpha() == 255  # Last content remains fully readable.
    else:
        assert not chat._top_fade.isHidden() and chat._bottom_fade.isHidden()


def test_activity_waits_for_real_permission_then_shows_denial(window, monkeypatch):
    from codepulse.llm import TextDelta, ToolCallStart, ToolCallComplete, StreamEnd
    from codepulse.permission import PermissionEngine
    class LocalProvider:
        name = "local"
        model = "test-model"
        context_window = 32768
        def __init__(self): self.round = 0
        async def stream(self, request):
            self.round += 1
            if self.round == 1:
                yield ToolCallStart("edit", "write")
                yield ToolCallComplete("edit", "write", {"path":"never-written.txt", "content":"test"})
                yield StreamEnd("tool_calls")
            else:
                yield TextDelta("本次修改已拒绝。")
                yield StreamEnd("end_turn")
    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: LocalProvider())
    monkeypatch.setattr(desktop_loop, "PermissionEngine", lambda cwd, **kwargs: PermissionEngine(cwd, user_dir=window.project/"test-home", **kwargs))
    window.input.setPlainText("权限界面验证")
    window.send()
    deadline = time.monotonic()+5
    while not window._permission_dialogs and time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
    assert window._permission_dialogs
    activity = window.transcript.activity()
    assert activity.records["edit"].state == "waiting"
    # 授权等待只有一句话：卡片标题、阶段行、TUI 与网页端都用「等待你的授权」。
    assert "等待你的授权" in activity.phase_label.text()
    next(iter(window._permission_dialogs)).reject()
    while window.busy and time.monotonic() < deadline:
        time.sleep(.01)
        QApplication.processEvents()
    assert not window.busy
    assert activity.records["edit"].state == "failed"
    assert "拒绝" in activity.records["edit"].content.toPlainText()
    assert not (window.project/"never-written.txt").exists()


# ── Hook 收口：SessionEnd + 异步动作的收尾窗口 ──────────────────
# 评审 P3-32：桌面端原先没有非 TUI 宿主的收口路径，退出时还在飞的异步 Hook
# 随进程消失（脚本被杀、通知发一半）。这里锁住新的收尾顺序。

class _RecordingHookEngine:
    """记录派发的事件与收尾调用，替代真实 Hook 引擎。"""

    def __init__(self, fail_session_end: bool = False) -> None:
        self.events: list[tuple] = []
        self.waited = 0
        self.cancelled = 0
        self.fail_session_end = fail_session_end

    async def dispatch(self, event, payload):
        self.events.append((event, payload))
        if self.fail_session_end and event is HookEvent.SESSION_END:
            raise RuntimeError("hook broke")
        return DispatchResult()

    async def wait_for_pending(self) -> None:
        self.waited += 1

    def cancel_pending(self) -> None:
        self.cancelled += 1


def test_close_dispatches_session_end_once_then_drains_hooks(window):
    engine = _RecordingHookEngine()
    window.hook_engine = engine
    window._session_ended = False

    asyncio.run(window._end_session_hooks())
    asyncio.run(window._end_session_hooks())   # 关闭路径可能走两遍，只派发一次

    assert [event for event, _ in engine.events] == [HookEvent.SESSION_END]
    payload = engine.events[0][1]
    assert payload["event"] == "SessionEnd" and payload["cwd"] == str(window.project)
    assert payload["session_id"] == window.context_runtime.session_id
    assert engine.waited == 1 and engine.cancelled == 1


def test_new_session_rearms_the_session_end_hook(window):
    engine = _RecordingHookEngine()
    window.hook_engine = engine
    asyncio.run(window._end_session_hooks())

    window._reset_session_resources()
    window.hook_engine = engine
    asyncio.run(window._end_session_hooks())

    assert len(engine.events) == 2


def test_session_end_failure_still_drains_and_cancels(window):
    engine = _RecordingHookEngine(fail_session_end=True)
    window.hook_engine = engine
    window._session_ended = False

    asyncio.run(window._end_session_hooks())

    # 引擎自己炸了也要把收尾走完：等一个有界窗口，再取消余下的异步动作。
    assert engine.waited == 1 and engine.cancelled == 1


def test_hook_payload_falls_back_when_session_id_is_missing(window):
    window.session_id = None
    assert window._hook_payload(HookEvent.SESSION_END)["session_id"] == window.context_runtime.session_id


# ── 会话级 Hook：SessionStart / SessionResume / UserPromptSubmit ──────────
# 桌面端原先只派发 SessionEnd，另外三个只在 TUI 触发。结果是同一份 hooks 配置
# 在两个界面上行为不同，而且用户写的「拦下这条输入」规则在主界面上静默失效。

class _GateEngine:
    """会话级 Hook 的最小替身：rules 表 + 可编程的派发结果。

    这里要锁的是「桌面宿主有没有在对的时机派发会话级事件」，引擎本身的行为由
    test_hooks.py 覆盖。
    """

    def __init__(self, rules=(), responses=None):
        self.rules = [SimpleNamespace(event=event) for event in rules]
        self.responses = dict(responses or {})
        self.events: list[tuple] = []

    async def dispatch(self, event, payload):
        self.events.append((event, payload))
        return self.responses.get(event, DispatchResult())

    def dispatched(self, event) -> list[dict]:
        return [payload for recorded, payload in self.events if recorded is event]

    def event_names(self) -> list[str]:
        return [str(recorded.value) for recorded, _ in self.events]


def _wait_idle(window, timeout=20.0):
    """泵事件直到这一轮（含判定）收尾。"""
    return wait_until(lambda: not window.busy, timeout=timeout)


def _wait_dispatched(engine, event, count=1, timeout=5.0):
    return wait_until(lambda: len(engine.dispatched(event)) >= count, timeout=timeout)


def test_submit_without_hook_rules_never_touches_the_worker_loop(window):
    """没配相关 Hook 时提交路径必须和以前完全一样，不做任何多余派发。"""
    window.hook_engine = None
    assert window._prompt_gate_events() == ()

    window.new_chat()                       # 没有引擎时不应该留下任何事件链
    assert not window._hook_chain_tasks

    # 规则表里有别的规则、但不是会话级那两条 → 同样直接跳过，不进判定。
    engine = _GateEngine(rules=[HookEvent.PRE_TOOL_USE])
    window.hook_engine = engine
    assert window._prompt_gate_events() == ()
    window._session_hooks_started = True
    window._spawn_hook_chain((HookEvent.SESSION_START, window._hook_payload(HookEvent.SESSION_START)))
    assert engine.events == []
    assert not window._hook_chain_tasks


def test_prompt_gate_blocks_before_the_prompt_enters_the_conversation(window):
    """UserPromptSubmit 是拦截类事件：判定必须在 add_user 之前，拦住就不消费草稿。"""
    window.hook_engine = _GateEngine(
        rules=[HookEvent.USER_PROMPT_SUBMIT],
        responses={HookEvent.USER_PROMPT_SUBMIT: DispatchResult(
            blocked=True, reason="blocked by policy", hook_name="warn-delete",
        )},
    )
    window.input.setPlainText("请帮我 delete 那个文件")
    window.send()

    assert _wait_idle(window)
    assert window.conversation.history == []                            # 没进对话
    assert window.input.toPlainText() == "请帮我 delete 那个文件"        # 草稿保留
    assert "[hook warn-delete] blocked by policy" in window.transcript.toPlainText()
    assert window._pending_prompt is None
    assert window.send_button.isEnabled()
    payload = window.hook_engine.dispatched(HookEvent.USER_PROMPT_SUBMIT)[0]
    assert payload["prompt"] == "请帮我 delete 那个文件"
    assert payload["cwd"] == str(window.project)


def test_prompt_gate_passes_and_the_turn_keeps_its_normal_shape(window, monkeypatch):
    from codepulse.llm import StreamEnd, TextDelta

    seen = []

    class Provider:
        name = model = "gate-check"
        context_window = 128_000

        async def stream(self, request):
            seen.append(request)
            yield TextDelta("收到")
            yield StreamEnd("end_turn")

    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: Provider())
    window.hook_engine = _GateEngine(rules=[HookEvent.USER_PROMPT_SUBMIT])   # 放行

    window.input.setPlainText("你好")
    window.send()

    assert _wait_idle(window)
    assert len(seen) == 1
    assert [m.content for m in window.conversation.history if m.role == "user"] == ["你好"]
    assert window.input.toPlainText() == ""          # 放行后照常消费草稿
    assert window._pending_prompt is None


def test_session_start_fires_once_and_its_prompt_reaches_the_first_request(window, monkeypatch):
    from codepulse.llm import StreamEnd, TextDelta

    seen = []

    class Provider:
        name = model = "gate-check"
        context_window = 128_000

        async def stream(self, request):
            seen.append(request)
            yield TextDelta("好")
            yield StreamEnd("end_turn")

    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: Provider())
    engine = _GateEngine(
        rules=[HookEvent.SESSION_START, HookEvent.USER_PROMPT_SUBMIT],
        responses={HookEvent.SESSION_START: DispatchResult(injected_prompts=["默认用 zh-CN 回复"])},
    )
    window.hook_engine = engine

    window.input.setPlainText("hi there")
    window.send()
    assert _wait_idle(window)

    assert len(seen) == 1
    assert "默认用 zh-CN 回复" in seen[0].reminder
    assert engine.event_names().count("SessionStart") == 1
    assert engine.event_names()[0] == "SessionStart"          # 先于拦截判定

    # 第二轮的提醒队列已经被第一轮取用，且 SessionStart 不再重复派发。
    window.input.setPlainText("再来一次")
    window.send()
    assert _wait_idle(window)
    assert engine.event_names().count("SessionStart") == 1
    assert len(seen) == 2


def test_new_chat_ends_the_session_and_the_next_submit_starts_a_new_one(window):
    engine = _GateEngine(rules=[HookEvent.SESSION_START, HookEvent.SESSION_END])
    window.hook_engine = engine
    window._session_hooks_started = True          # 模拟"本会话已开始"
    old_session = window._hook_payload(HookEvent.SESSION_END)["session_id"]

    window.new_chat()

    assert _wait_dispatched(engine, HookEvent.SESSION_END)
    assert engine.dispatched(HookEvent.SESSION_END)[0]["session_id"] == old_session
    assert window._session_hooks_started is False          # 新会话重新武装
    window.hook_engine = engine          # new_chat 会按新会话重新加载引擎
    assert window._prompt_gate_events() == (HookEvent.SESSION_START,)


def test_new_chat_before_any_session_does_not_invent_a_session_end(window):
    engine = _GateEngine(rules=[HookEvent.SESSION_START, HookEvent.SESSION_END])
    window.hook_engine = engine
    window._session_hooks_started = False

    window.new_chat()

    assert engine.events == []


def test_opening_a_history_session_dispatches_session_resume(window, monkeypatch):
    from codepulse.conversation import Conversation

    history = Conversation()
    history.add_user("旧会话里的一句话")
    save_session(str(window.project), "gate-old", history)

    engine = _GateEngine(
        rules=[HookEvent.SESSION_START, HookEvent.SESSION_END, HookEvent.SESSION_RESUME],
    )
    window.hook_engine = engine
    # 首次打开某个会话时，`_restore_session_state` 会从项目配置里重新加载 Hook 引擎
    # （会话级 Hook 属于项目配置，不是全局单例）。直接塞 `hook_engine` 会被这一步覆盖掉，
    # 于是会话级事件根本不会派发——这里让"重新加载"也拿到同一个替身。
    # 返回值必须是 `(引擎, 被信任门挡下的规则)` 二元组：`_restore_session_state`
    # 会拆包后分别挂到 `hook_engine` / `pending_hook_rules` 上。
    monkeypatch.setattr(window, "_load_session_hooks", lambda: (engine, ()))
    window._session_hooks_started = True
    old_session = window._hook_payload(HookEvent.SESSION_END)["session_id"]

    window._refresh_sessions()
    item = next(
        window.sessions_box.item(index) for index in range(window.sessions_box.count())
        if window.sessions_box.item(index).data(Qt.ItemDataRole.UserRole) == "gate-old"
    )
    window._open_selected_session(item)

    assert _wait_dispatched(engine, HookEvent.SESSION_RESUME), (
        f"没等到 SessionResume，实际派发：{engine.event_names()}"
    )
    assert engine.event_names() == ["SessionEnd", "SessionResume"]
    # 两个事件的 session_id 各自属于切换前后的会话，不能串。
    assert engine.dispatched(HookEvent.SESSION_END)[0]["session_id"] == old_session
    assert engine.dispatched(HookEvent.SESSION_RESUME)[0]["session_id"] == "gate-old"
    assert window._session_hooks_started is True          # 恢复过的会话不再补 SessionStart
    assert window._prompt_gate_events() == ()


def test_session_event_chain_is_drained_before_exit(window):
    """刚切完会话就退出：链上还没跑的事件必须被收尾窗口等出来，不能丢。"""
    engine = _GateEngine(rules=[HookEvent.SESSION_END])
    window.hook_engine = engine
    window._session_hooks_started = True
    window._session_ended = False

    window._spawn_hook_chain((HookEvent.SESSION_END, window._hook_payload(HookEvent.SESSION_END)))
    # 退出路径本来就在 worker 循环上跑收尾协程，所以这里也必须在同一条循环上驱动，
    # 否则就是跨事件循环 await 别人的任务。
    loop = window.worker_loop()
    future = asyncio.run_coroutine_threadsafe(window._end_session_hooks(), loop)
    future.result(timeout=10)

    assert engine.event_names() == ["SessionEnd", "SessionEnd"]




def test_the_dark_chrome_drops_the_service_card(window):
    """侧栏底部的服务卡（liwang·模型 / 输入输出 / 查看上下文用量链接）已被用户要求去掉。

    模型与用量的展示改由 composer 的上下文圆环承担（悬停弹一行气泡）。
    """
    from dataclasses import replace
    from codepulse.desktop.theme import desktop_theme as theme

    orig_theme = window.preferences.theme
    window._apply_settings(replace(window.preferences, theme=theme.DARK))
    try:
        QApplication.processEvents()
        reference = window.reference_chrome
        assert reference.active
        assert not hasattr(reference, "service"), "侧栏服务卡又被加回来了"
        assert not hasattr(reference, "service_name")
        assert not hasattr(reference, "service_usage")
    finally:
        window._apply_settings(replace(window.preferences, theme=orig_theme))


def test_the_dark_chrome_drops_the_service_card(window):
    """侧栏底部的服务卡（liwang·模型 / 输入输出 / 查看上下文用量链接）已被用户要求去掉。

    模型与用量的展示改由 composer 的上下文圆环承担（悬停弹一行气泡）。
    """
    from dataclasses import replace
    from codepulse.desktop.theme import desktop_theme as theme

    orig_theme = window.preferences.theme
    window._apply_settings(replace(window.preferences, theme=theme.DARK))
    try:
        QApplication.processEvents()
        reference = window.reference_chrome
        assert reference.active
        assert not hasattr(reference, "service"), "侧栏服务卡又被加回来了"
        assert not hasattr(reference, "service_name")
        assert not hasattr(reference, "service_usage")
    finally:
        window._apply_settings(replace(window.preferences, theme=orig_theme))


def test_composer_is_strictly_horizontally_centered(window, qapp):
    """输入卡片必须严格水平居中：左右两侧空白宽度相等。

    回归的是「输入框偏右」这个真实缺陷：原先 `_layout_stage` 用
    `round(stage.width()*.16)` 取 x，那是照着 745px 宽参考窗口调的固定比例，
    宽度一变左右间隙就不再相等（实测 1440 偏左 14px、1100 偏右 28px）。
    改成用剩余空间二分之后，任何宽度、任何模式下都必须 `左 == 右`。
    """

    def gaps():
        QApplication.processEvents()
        stage, composer = window.stage, window.composer
        left = composer.mapTo(stage, QPoint(0, 0)).x()
        return left, stage.width() - (left + composer.width())

    # 多个宽度 + 窄屏回退都要居中（左右差 1px 以内，取整允许的误差）。
    for width in (1500, 1280, 1100, 940, 820, 700):
        window.resize(width, 860)
        qapp.processEvents()
        window._layout_stage()
        left, right = gaps()
        assert abs(left - right) <= 1, f"{width}px 宽时左{left} / 右{right} 不居中"

    # 欢迎页与对话页采用各自宽度，但必须始终居中。
    window.resize(1280, 860)
    window._set_chat_mode(False)
    welcome = gaps()
    welcome_width = window.composer.width()
    window._set_chat_mode(True)
    chat = gaps()
    assert abs(welcome[0] - welcome[1]) <= 1
    assert abs(chat[0] - chat[1]) <= 1
    shift = round((window.composer.width() - welcome_width) / 2)
    assert abs((welcome[0] - chat[0]) - shift) <= 2, \
        f"两种状态的中心必须相同：左缘变化 {welcome[0] - chat[0]}，预期 {shift}"

    # 计划模式会额外预留宽度，但依然必须居中。
    window.plan_mode = True
    window._layout_stage()
    left, right = gaps()
    assert abs(left - right) <= 1, f"计划模式下左{left} / 右{right} 不居中"
    window.plan_mode = False


# ---- 顶栏：仅保留静态分割线，不渲染忙时流光条 ---------------------------


def test_topbar_has_no_busy_shimmer_animation(window, qapp):
    """对话忙碌期间顶部栏不应启动流光定时器或绘制流光条。"""
    from PySide6.QtCore import QTimer

    bar = window.topbar
    assert not bar.findChildren(QTimer)
    window.busy = True
    try:
        qapp.processEvents()
        assert not bar.findChildren(QTimer)
        assert not hasattr(bar, "_paint_busy_line")
    finally:
        window.busy = False


def test_capability_mode_persists_across_menu_and_preference_restore(window, qapp):
    """切换与恢复能力模式仍正常更新窗口的 capability_mode。"""
    from dataclasses import replace

    for mode in ("fast", "balanced", "thorough"):
        for row in range(window.capability_menu.count()):
            if window.capability_menu.itemData(row) == mode:
                window.capability_menu.setCurrentIndex(row)
                break
        qapp.processEvents()
        assert window.capability_mode == mode

    target = "thorough"
    assert window._apply_settings(replace(window.preferences, capability_mode=target),
                                  changed_fields={"capability_mode"})
    qapp.processEvents()
    assert window.capability_mode == target


def test_add_menu_reflects_plan_mode_and_goal(window):
    """菜单每次打开都按当前状态重建：计划开着要有状态点，目标要回显摘要。"""
    window.plan_mode = True
    window.goal_text = "把桌面端输入法切换做成设置项"
    QTest.mouseClick(window.add_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    rows = {row.title: row for row in window._add_menu.rows}
    assert rows["计划"].state == "on"
    assert "退出" in rows["计划"].detail
    assert rows["目标"].detail.startswith("把桌面端输入法")
    window._add_menu.close()
    QApplication.processEvents()
    # 收起后窗口不再持有菜单引用，否则下一次点「＋」会走"关掉再打开"分支。
    assert window._add_menu is None


def test_add_menu_glyphs_cover_every_row_icon():
    """六行各有自己的图案路径；未登记的名字必须返回 None，退回「只有加号」。

    联网搜索不在这次范围里（2026-11-20 定夺）：就算未来有人给它传图标名，
    这里也画不出壳。
    """
    from codepulse.glass.controls import add_glyph_path
    for name in ("file", "goal", "plan", "feedback", "skill", "connector"):
        path = add_glyph_path(name)
        assert path is not None and not path.isEmpty(), name
    assert add_glyph_path("") is None
    assert add_glyph_path("websearch") is None


def test_add_rows_paint_the_glyph_column(window, monkeypatch):
    """行内图案必须真的画进行里：把路径工厂短路成 None，整张卡必须跟着变。

    旧实现回退（图案列被摘掉）时两次抓图会完全一致，这条立刻红。
    """
    import codepulse.glass.controls as controls

    window._open_add_popup(window._add_menu_actions())
    QApplication.processEvents()
    menu = window._add_menu
    with_glyph = menu.grab().toImage()
    assert not with_glyph.isNull()
    monkeypatch.setattr(controls, "add_glyph_path", lambda name: None)
    for row in menu.rows:
        row.update()
    QApplication.processEvents()
    without_glyph = menu.grab().toImage()
    assert without_glyph != with_glyph, "图案列没有被画进行里"
    window._add_menu.close()
    QApplication.processEvents()


def test_add_rows_lead_with_a_glyph_not_a_plus(window, monkeypatch):
    """行首是图案不是「＋」：短路图案后，前导列必须完全均匀。

    2026-11-20 用户看录屏后明确撤掉段首加号。直接做颜色分类会被 ClearType 的
    文字亚像素彩边干扰（灰字边缘会滤出蓝像素），所以用结构性判据：把
    `add_glyph_path` 短路成 None 后，行首到标题之间不存在任何笔画——加号一旦
    回来（无论画成 accent 蓝还是别的颜色），这里立刻红。
    """
    import codepulse.glass.controls as controls

    window._open_add_popup(window._add_menu_actions())
    QApplication.processEvents()
    menu = window._add_menu
    monkeypatch.setattr(controls, "add_glyph_path", lambda name: None)
    for row in menu.rows:
        row.update()
    QApplication.processEvents()
    image = menu.grab().toImage()
    assert not image.isNull()
    dpr = image.devicePixelRatio() or 1.0
    for row in menu.rows:
        geo = row.geometry()
        # 行左缘到标题起点前 1px（glyph_left=9, ADD_GLYPH_COLUMN=16, ADD_GLYPH_GAP=8 → 标题在 +33），
        # 无字无图案；从 geo.left() 起扫避开紧凑卡（ADD_ROW_INSET=4）圆角外框的抗锯齿边。
        strip = image.copy(round(geo.left() * dpr), round(geo.top() * dpr),
                           round(28 * dpr), round(geo.height() * dpr))
        base = strip.pixelColor(0, strip.height() // 2)
        for y in range(strip.height()):
            for x in range(strip.width()):
                c = strip.pixelColor(x, y)
                assert (abs(c.red() - base.red()) <= 6
                        and abs(c.green() - base.green()) <= 6
                        and abs(c.blue() - base.blue()) <= 6), (
                    f"前导列里出现了笔画（回退成了「＋」？）({x},{y}) "
                    f"rgb={c.red()},{c.green()},{c.blue()}"
                )
    window._add_menu.close()
    QApplication.processEvents()


def test_add_menu_opens_without_highlighting_the_first_row(window):
    """打开态全灰：焦点在首行（键盘可达），但不许亮悬停底（2026-11-20 视频：
    鼠标不在菜单上「文件」行却亮着）。键盘走方向键时才亮（keyboard_focus 闸）。"""
    from codepulse.desktop.theme import desktop_theme as theme

    def lit_lately(image, row):
        geo = row.geometry()
        # 行左缘内 2px：行块底色覆盖得到、图案/文字画不到的地方。grab 带 DPR，
        # 坐标先换算成设备像素。
        dpr = image.devicePixelRatio() or 1.0
        pixel = image.pixelColor(int((geo.x() + 2) * dpr), int(geo.center().y() * dpr))
        sheet = theme.token_color("sheet")
        return any(abs(a - b) > 6 for a, b in
                   zip((pixel.red(), pixel.green(), pixel.blue()),
                       (sheet.red(), sheet.green(), sheet.blue())))

    window._open_add_popup(window._add_menu_actions())
    QApplication.processEvents()
    menu = window._add_menu
    row = menu.rows[0]
    assert row.hasFocus(), "首行没有焦点，键盘用户进不来"
    image = menu.grab().toImage()
    assert not lit_lately(image, row), "打开时首行亮着悬停底"
    # 键盘流程必须仍然点亮：方向键走一格后行块出现。
    menu.keyboard_focus = True
    QTest.keyClick(row, Qt.Key.Key_Down)
    QApplication.processEvents()
    focused = next(item for item in menu.rows if item.hasFocus())
    assert focused is not row
    image = menu.grab().toImage()
    assert lit_lately(image, focused), "键盘导航没有点亮行块"
    window._add_menu.close()
    QApplication.processEvents()


def _open_cascade_add_popup(window):
    """用带技能/连接器二级项的动作表打开「添加」卡，供级联弹层机制单测复用。"""
    skills = len(window._skill_catalog())
    connectors = window._connector_count()
    actions = [
        *window._add_menu_actions(),
        None,
        {"icon": "skill", "title": "技能",
         "detail": f"{skills} 个可用" if skills else "暂无技能",
         "submenu": window._show_skill_menu, "enabled": bool(skills) and not window.busy},
        {"icon": "connector", "title": "连接器",
         "detail": f"{connectors} 个工具服务" if connectors else "点击添加",
         "submenu": window._open_connector_settings},
    ]
    window._open_add_popup(actions)
    QApplication.processEvents()
    return window._add_menu


def test_cascade_survives_a_click_on_the_parent_menu(window, monkeypatch):
    """子卡抓着 grab 时点父卡行：菜单必须留着；同一行是收起、别的行是换层。

    2026-11-20 录屏：父卡与子卡是两张 Qt::Popup，子卡抓 grab 期间点父卡被 Qt
    当成"点外部"，整条弹层链一次收光（"点一次就退出"）。`_AddCascadeClickGuard`
    在应用层截下那一下、松开时把点击转交回父卡行。这里用窗口系统级点击
    （QTest 打在 QWindow 上）穿过真实 popup 分发。转交后的行为按 2026-11-20
    晚定稿的 toggle 语义走：点已展开的那一行 = 收起子卡（菜单留着），点
    别的子菜单行 = 换层重开。
    """
    class FakeSkill:
        meta = SimpleNamespace(name="demo", description="演示技能")
        tool_specs = []
        source = "project"
        source_dir = "."

    monkeypatch.setattr(window, "_skill_catalog", lambda: [FakeSkill()])
    menu = _open_cascade_add_popup(window)
    edge = menu._card_border()
    assert isinstance(edge, QColor) and edge.alpha() > 0, "卡面细亮边丢了"
    connector = next(item for item in menu.rows if item.title == "连接器")
    connector.click()
    QApplication.processEvents()
    assert window._add_panel is not None and window._add_panel.isVisible()

    # 点已展开的那一行：只收子卡，父菜单绝不能被整条收掉。
    local = connector.mapTo(menu, QPoint(connector.width() // 2, connector.height() // 2))
    QTest.mouseClick(menu.windowHandle(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, local)
    QApplication.processEvents()
    assert window._add_menu is not None and menu.isVisible(), \
        "父卡被一次点击整条收掉"
    assert window._add_panel is None, \
        "同一行再点应是 toggle 收起子卡"

    # 点另一行（技能）：转交照旧，子卡跟着那一行换层重开。
    skill = next(item for item in menu.rows if item.title == "技能")
    local = skill.mapTo(menu, QPoint(skill.width() // 2, skill.height() // 2))
    QTest.mouseClick(menu.windowHandle(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, local)
    QApplication.processEvents()
    assert window._add_menu is not None and menu.isVisible(), "换层时父卡被收掉"
    assert window._add_panel is not None and window._add_panel.isVisible(), \
        "子卡没有跟着父卡行重新打开"
    window._add_menu.close()
    QApplication.processEvents()


def test_add_button_mirrors_the_menu_open_state(window):
    """「＋」的打开态跟着菜单走：开=亮底转「×」，收=还原。

    四种收起路径（点动作 / Esc / 点外部 / 再点一次「＋」）最后都汇到
    `_add_menu_closed` 这一个出口，按钮在这里还原一次就够。
    """
    window._open_add_popup(window._add_menu_actions())
    QApplication.processEvents()
    assert window._add_menu is not None and window._add_menu.isVisible()
    assert window.add_button.property("menuOpen") is True
    window._add_menu.close()
    QApplication.processEvents()
    assert window._add_menu is None
    assert window.add_button.property("menuOpen") is False


def test_add_button_open_state_repaints_the_trigger(qapp):
    """打开态必须换来一次重绘（底色常亮 + 加号转「×」），而不是只改属性。"""
    from PySide6.QtWidgets import QWidget

    from codepulse.glass.controls import LiquidButton

    host = QWidget()
    host.setStyleSheet("background: #ffffff;")
    host.resize(44, 44)
    btn = LiquidButton("+", host)
    btn.setObjectName("addAttachment")
    btn.setGeometry(5, 5, 34, 34)
    host.show()
    qapp.processEvents()
    rest = btn.grab().toImage()
    assert not rest.isNull()
    btn.setProperty("menuOpen", True)
    btn.update()
    QTest.qWait(40)
    opened = btn.grab().toImage()
    assert opened != rest, "菜单打开态没有重绘「＋」触发器"
    btn.setProperty("menuOpen", False)
    host.hide()
    host.deleteLater()


def test_add_button_glyph_rotates_smoothly_between_plus_and_cross(qapp):
    """「＋」↔「×」必须走旋转动画：中间帧夹在 0°/45° 之间，收尾整 45°。

    2026-11-20 用户反馈：菜单开合时加号是"直接变化"，要求缓慢过渡。「＋」转
    45° 就是「×」（端点 5.5/√2 ≈ 3.9 与旧版重合），所以量的是角度，不是像素。
    """
    from codepulse.glass.controls import LiquidButton

    btn = LiquidButton("+")
    btn.setObjectName("addAttachment")
    btn.resize(34, 34)
    btn.show()
    qapp.processEvents()
    assert btn._glyph_angle == 0.0

    mid = []
    btn.setProperty("menuOpen", True)
    for _ in range(5):          # 5 × 30ms = 150ms，动画 240ms 还没走完
        QTest.qWait(30)
        mid.append(btn._glyph_angle)
    assert any(0 < a < 45 for a in mid), f"没有中间过渡帧（直接变化）：{mid}"
    QTest.qWait(300)            # 收尾后必须停在整 45°
    qapp.processEvents()
    assert btn._glyph_angle == 45.0, f"收尾角度 {btn._glyph_angle}"

    # 快速收起：从当前角度折返回 0°，同样要有过渡帧、收尾整 0°。
    btn.setProperty("menuOpen", False)
    QTest.qWait(60)
    assert 0 < btn._glyph_angle < 45, f"折返没有过渡：{btn._glyph_angle}"
    QTest.qWait(400)
    qapp.processEvents()
    assert btn._glyph_angle == 0.0, f"收起收尾角度 {btn._glyph_angle}"

    btn.hide()
    btn.deleteLater()


def test_add_menu_opens_the_skill_panel_beside_the_row(window, monkeypatch):
    """「技能」是下一层：父菜单留在原地，子卡贴在它右侧、与它垂直居中。

    2026-11-20 参考稿。旧版点「技能」先把父菜单关掉，再把子卡按"输入框上方往上
    长"摆——一屏放不下就被夹到屏幕最顶上，成了一张悬在窗口外的卡：跟它从哪一行
    点出来的毫无关系，用户也不知道自己在第几层。
    """
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

    class FakeSkill:
        meta = SimpleNamespace(name="demo", description="演示技能")
        tool_specs = []
        source = "project"
        source_dir = "."

    monkeypatch.setattr(window, "_skill_catalog", lambda: [FakeSkill()])
    menu = _open_cascade_add_popup(window)
    row = next(item for item in menu.rows if item.title == "技能")
    assert row.submenu is True, "有下一层的行要画箭头"

    row.click()
    QApplication.processEvents()

    panel = window._add_panel
    assert panel is not None and panel is not menu
    assert menu.isVisible(), "点「技能」把父菜单关掉了，下一层就成了孤儿"
    assert row.open is True, "展开的那一行没有保持高亮"

    row_top = row.mapToGlobal(QPoint(0, 0))
    row_right = row.mapToGlobal(QPoint(row.width(), 0))
    card_left = panel.x() + POPUP_MARGIN
    card_right = panel.x() + panel.width() - POPUP_MARGIN
    # 右边放得下就在右边，放不下（窗口贴右缘）才翻到左边；不许压在父卡上。
    assert card_left >= row_right.x() or card_right <= row_top.x()
    frame = window.geometry()
    # 两张卡并排、**纵向中心对齐**（参考图 2026-11-20）：子卡比父卡高时向上下
    # 两侧同时延伸。中心上下各放得下"半个最小可用卡"时才要求严格居中，否则
    # 会被边界夹住（那是 `_submenu_origin` 的夹边分支，另有用例覆盖）。
    menu_top = menu.mapToGlobal(QPoint(0, 0)).y() + POPUP_MARGIN
    menu_centre = menu_top + (menu.height() - 2 * POPUP_MARGIN) / 2
    panel_centre = panel.y() + POPUP_MARGIN + (panel.height() - 2 * POPUP_MARGIN) / 2
    half = panel.min_card_height() / 2
    if menu_centre - frame.top() - 4 >= half and frame.bottom() - 4 - menu_centre >= half:
        assert abs(panel_centre - menu_centre) <= 1, "子卡没有和父卡垂直居中"
    assert panel.y() >= frame.top()
    assert panel.y() + panel.height() <= frame.bottom() + 1

    menu.close()
    QApplication.processEvents()
    assert window._add_panel is None, "父菜单收起了，子卡还挂在屏幕上"


def _open_skill_panel(window, monkeypatch, count=3):
    class FakeSkill:
        def __init__(self, index):
            self.meta = SimpleNamespace(name=f"demo-{index}", description="演示技能")
            self.tool_specs = []
            self.source = "project"
            self.source_dir = "."

    monkeypatch.setattr(window, "_skill_catalog", lambda: [FakeSkill(i) for i in range(count)])
    menu = _open_cascade_add_popup(window)
    row = next(item for item in menu.rows if item.title == "技能")
    row.click()
    QApplication.processEvents()
    return window._add_panel, row


def test_the_card_never_leaves_the_main_window(window, monkeypatch):
    """子卡的边界是**主窗口客户区**，不是整屏。

    2026-11-20：`_fit_add_panel` / `_submenu_origin` 以前只认
    `screen().availableGeometry()`，窗口一非最大化，卡片就能长到窗口外面、漂在
    桌面上——看起来像另一个应用的窗口，也和它所属的那一行断了视觉联系。这里
    把窗口缩到明显小于屏幕，卡片的四条边都必须落在客户区里。
    """
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

    window.resize(900, 560)
    QApplication.processEvents()
    panel, row = _open_skill_panel(window, monkeypatch, count=12)
    assert panel is not None

    frame = window.geometry()
    card = QRect(panel.x() + POPUP_MARGIN, panel.y() + POPUP_MARGIN,
                 panel.width() - 2 * POPUP_MARGIN, panel.height() - 2 * POPUP_MARGIN)
    assert frame.contains(card), f"卡片越出了主窗口：card={card} frame={frame}"
    assert window.screen().availableGeometry().contains(card)
    # 缩窗口之后仍然要贴住父卡顶端（父卡在窗口里，高度也够放最小卡）。
    menu = window._add_menu
    menu_top = menu.mapToGlobal(QPoint(0, 0)).y() + POPUP_MARGIN
    menu_centre = menu_top + (menu.height() - 2 * POPUP_MARGIN) / 2
    card_centre = card.top() + card.height() / 2
    half = panel.min_card_height() / 2
    if menu_centre - frame.top() - 4 >= half and frame.bottom() - 4 - menu_centre >= half:
        assert abs(card_centre - menu_centre) <= 1, "窗口缩小时卡片没跟住父卡中心"

    window._add_menu.close()
    QApplication.processEvents()


def test_moving_the_window_carries_the_open_cards(window, monkeypatch):
    """拖动主窗时两张浮层要跟着走。

    它们是独立顶层窗口，Qt 不会替宿主搬运：不接这个的话，用户挪一下窗口，
    菜单和子卡就留在原地——像两张被丢下的窗口。
    """
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

    panel, row = _open_skill_panel(window, monkeypatch, count=3)
    menu = window._add_menu
    before_panel, before_menu = panel.pos(), menu.pos()

    window.move(window.x() - 70, window.y() - 45)
    QApplication.processEvents()

    assert panel.pos() != before_panel, "主窗移动了，子卡留在原地"
    assert menu.pos() != before_menu, "主窗移动了，「添加」卡留在原地"
    menu_top = menu.mapToGlobal(QPoint(0, 0)).y() + POPUP_MARGIN
    menu_centre = menu_top + (menu.height() - 2 * POPUP_MARGIN) / 2
    panel_centre = panel.y() + POPUP_MARGIN + (panel.height() - 2 * POPUP_MARGIN) / 2
    assert abs(panel_centre - menu_centre) <= 1, "移动后子卡没跟住父卡中心"

    window._add_menu.close()
    QApplication.processEvents()


def test_a_menu_near_the_window_bottom_shortens_the_card_instead_of_lifting_it(window, monkeypatch):
    """父卡贴着窗口底边时，变短的是列表，不是卡片往上飘。

    2026-11-20 用户截图：子卡被顶到父卡上面去，看着像一张跟这一层毫无关系的
    窗口。现在高度按"父卡顶端到窗口底边"反推（`_fit_add_panel`），卡片死守在
    父卡旁边，列表自己滚——只有下方连一张最小可用卡都放不下时，才往上借空间。
    """
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

    class FakeSkill:
        def __init__(self, index):
            self.meta = SimpleNamespace(name=f"demo-{index}", description="演示技能")
            self.tool_specs = []
            self.source = "project"
            self.source_dir = "."

    # 列表要够长：只有内容超过设计上限时，"按整屏定高"与"按剩下多少定高"才分得开
    # ——前者只能往上飘，后者只是列表变短。
    monkeypatch.setattr(window, "_skill_catalog", lambda: [FakeSkill(i) for i in range(24)])
    menu = _open_cascade_add_popup(window)
    row = next(item for item in menu.rows if item.title == "技能")
    # 边界是**主窗口客户区**（浮层不许飘到桌面上），不是整屏。
    bounds = window.geometry()
    # 把父卡整体下移，让它的卡面顶端离窗口底边只剩几十像素。
    drop = (bounds.bottom() - 60) - (menu.mapToGlobal(QPoint(0, 0)).y() + POPUP_MARGIN)
    menu.move(menu.x(), menu.y() + drop)
    QApplication.processEvents()

    row.click()
    QApplication.processEvents()

    panel = window._add_panel
    menu_top = menu.mapToGlobal(QPoint(0, 0)).y() + POPUP_MARGIN
    assert bounds.bottom() + 1 - menu_top < panel.min_card_height(), "这个位置本来就够摆整张卡，用例没测到目标场景"
    # 整张卡仍在窗口内：居中放不下时被夹边，而不是长出窗口。
    assert panel.y() >= bounds.top()
    assert panel.y() + panel.height() <= bounds.bottom() + 1
    # 压到不超过"最小可用卡"：没有长回设计上限，也没有把唯一一行削一半。
    assert panel.height() <= panel.min_card_height()
    assert panel.scroll.height() >= panel.rows[0].height()


def test_switching_submenu_rows_keeps_the_menu_and_moves_the_highlight(window, monkeypatch):
    """在「技能」和「连接器」之间换一层：父菜单不动，高亮跟着换，旧卡让位。"""
    from codepulse.glass.controls import ConnectorPanel

    class FakeSkill:
        meta = SimpleNamespace(name="demo", description="演示技能")
        tool_specs = []
        source = "project"
        source_dir = "."

    monkeypatch.setattr(window, "_skill_catalog", lambda: [FakeSkill()])
    menu = _open_cascade_add_popup(window)
    skill_row = next(item for item in menu.rows if item.title == "技能")
    connector_row = next(item for item in menu.rows if item.title == "连接器")

    skill_row.click()
    QApplication.processEvents()
    first = window._add_panel

    connector_row.click()
    QApplication.processEvents()
    assert window._add_menu is menu and menu.isVisible()
    panel = window._add_panel
    assert isinstance(panel, ConnectorPanel) and panel is not first
    assert [row.open for row in menu.rows if row.submenu] == [False, True]
    window._add_menu.close()
    QApplication.processEvents()


def test_clicking_the_open_submenu_row_again_collapses_the_panel(window):
    """子卡开着时再点同一行 = 收起子卡（toggle），父菜单留在原地。

    2026-11-20 录屏：重复点「连接器」走的是重建路径，子卡闪一下又回来，
    用户读成"再次点击无法收起"。同一行第二次点击必须收起、撤掉行高亮；
    第三次点击再展开。
    """
    from codepulse.glass.controls import ConnectorPanel

    menu = _open_cascade_add_popup(window)
    connector_row = next(item for item in menu.rows if item.title == "连接器")

    connector_row.click()
    QApplication.processEvents()
    assert isinstance(window._add_panel, ConnectorPanel)

    connector_row.click()
    QApplication.processEvents()
    assert window._add_panel is None, "同一行再点没有收起子卡"
    assert window._add_menu is menu and menu.isVisible(), "收起子卡时父菜单被牵连了"
    assert menu.open_row is None, "行高亮没撤"
    assert [row.open for row in menu.rows if row.submenu] == [False, False]

    connector_row.click()
    QApplication.processEvents()
    assert isinstance(window._add_panel, ConnectorPanel), "第三次点击没有重新展开"
    window._add_menu.close()
    QApplication.processEvents()


def test_a_real_click_on_the_open_row_collapses_without_killing_the_menu(window):
    """真实点击（窗口级、穿过 popup grab 与级联闸）重复点同一行：只收子卡。

    2026-11-20 探针复现：子卡抓 grab 期间窗口级点击同一行，走旧重建路径时
    整条弹层链被一次收光（父菜单也没了）。toggle 路径下这次点击必须只摘子卡，
    父菜单留着、grab 回到父菜单。
    """
    from codepulse.glass.controls import ConnectorPanel

    menu = _open_cascade_add_popup(window)
    connector_row = next(item for item in menu.rows if item.title == "连接器")

    connector_row.click()
    QApplication.processEvents()
    assert isinstance(window._add_panel, ConnectorPanel)

    local = connector_row.mapTo(menu, QPoint(connector_row.width() // 2, connector_row.height() // 2))
    QTest.mouseClick(menu.windowHandle(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, local)
    QApplication.processEvents()
    QTest.qWait(120)
    QApplication.processEvents()

    assert window._add_panel is None, "真实点击同一行没有收起子卡"
    assert window._add_menu is menu and menu.isVisible(), \
        "真实点击同一行把整条弹层链收光了（旧 bug 回归）"
    window._add_menu.close()
    QApplication.processEvents()


def test_switching_submenus_repaints_the_previous_row_to_rest(window, monkeypatch):
    """「技能 → 连接器」换卡后，「技能」行不得残留悬停灰底。

    2026-11-21 录屏：子卡（另一张 Qt::Popup）抓着指针的整段时间里，父卡收
    不到 enter/leave，行又直接读 `underMouse()` 画底色——换卡后旧行的灰底
    一直亮着。行底色改为按光标几何现算（`_pointer_over`）：指针不在行上，
    重绘出来就是静止态；「连接器」行则靠 `open` 常亮（它的子卡挂着）。
    """
    from PySide6.QtGui import QCursor

    from codepulse.glass.controls import ConnectorPanel

    menu = _open_cascade_add_popup(window)
    skill_row = next(item for item in menu.rows if item.title == "技能")
    connector_row = next(item for item in menu.rows if item.title == "连接器")

    elsewhere = window.input.mapToGlobal(QPoint(3, 3))
    pointer = [elsewhere]
    monkeypatch.setattr(QCursor, "pos", lambda: pointer[0])

    def shade(row):
        # 采样行块上沿（标题字之上）：悬停灰底铺满整行，这里只可能是
        # "卡面" 与 "hover 底" 两种值。
        return row.grab().toImage().pixelColor(row.width() // 2, 4).lightness()

    rest = shade(skill_row)

    # 指针落在「技能」行上：灰底要亮。enter/leave 一次都没发过也照样亮——
    # 底色认的是光标几何，不是事件缓存。
    pointer[0] = skill_row.mapToGlobal(skill_row.rect().center())
    skill_row.update()
    hovered = shade(skill_row)
    assert hovered != rest

    # 换卡：点「连接器」。旧行必须回到静止态（录屏里就是这里灰底不褪）；
    # 新行因子卡挂着而常亮——哪怕指针已经挪走。
    pointer[0] = connector_row.mapToGlobal(connector_row.rect().center())
    connector_row.click()
    QApplication.processEvents()
    assert isinstance(window._add_panel, ConnectorPanel)
    assert [row.open for row in menu.rows if row.submenu] == [False, True]
    pointer[0] = elsewhere
    assert shade(skill_row) == rest, "换卡后「技能」行的悬停灰底残留了"
    assert shade(connector_row) != rest, "「连接器」行的常亮底没画"

    window._add_menu.close()
    QApplication.processEvents()


def test_submenu_clears_stale_hover_on_sibling_when_pointer_moves_to_panel(window, monkeypatch):
    """子卡抓着指针时，父菜单邻行残留的悬停灰底必须在指针移进子卡后立刻退掉。"""
    from PySide6.QtGui import QCursor

    class FakeSkill:
        meta = SimpleNamespace(name="demo", description="演示技能")
        tool_specs = []
        source = "project"
        source_dir = "."

    monkeypatch.setattr(window, "_skill_catalog", lambda: [FakeSkill()])
    menu = _open_cascade_add_popup(window)
    skill_row = next(item for item in menu.rows if item.title == "技能")
    connector_row = next(item for item in menu.rows if item.title == "连接器")

    pointer = [skill_row.mapToGlobal(skill_row.rect().center())]
    monkeypatch.setattr(QCursor, "pos", lambda: pointer[0])

    # 1. 模拟键盘曾把焦点停在「连接器」，随后鼠标点开「技能」：只留「技能」亮。
    menu.keyboard_focus = True
    connector_row.setFocus()
    QApplication.processEvents()
    local_skill = skill_row.mapTo(menu, skill_row.rect().center())
    QTest.mouseClick(menu.windowHandle(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, local_skill)
    QApplication.processEvents()
    panel = window._add_panel
    assert panel is not None and skill_row.open and not connector_row.open
    assert not menu.keyboard_focus
    assert connector_row._lit_drawn is False

    # 2. 指针从父卡「连接器」划进子卡：子卡持 grab 期间，连接器在离开后不能留灰底。
    pointer[0] = connector_row.mapToGlobal(connector_row.rect().center())
    connector_row.repaint()
    assert connector_row._lit_drawn is True

    target = panel.rows[0]
    pointer[0] = target.mapToGlobal(target.rect().center())
    QTest.mouseMove(panel.windowHandle(), target.mapTo(panel, target.rect().center()))
    QApplication.processEvents()
    assert connector_row._lit_drawn is False
    assert skill_row._lit_drawn is True

    window._add_menu.close()
    QApplication.processEvents()


def test_closing_the_skill_panel_also_closes_the_menu(window, monkeypatch):
    """子卡自己收起（Esc / 点空白 / 点了卡里的动作）时，父菜单不能留在原地。"""
    class FakeSkill:
        meta = SimpleNamespace(name="demo", description="演示技能")
        tool_specs = []
        source = "project"
        source_dir = "."

    monkeypatch.setattr(window, "_skill_catalog", lambda: [FakeSkill()])
    _open_cascade_add_popup(window)
    next(item for item in window._add_menu.rows if item.title == "技能").click()
    QApplication.processEvents()
    panel = window._add_panel
    assert panel is not None

    panel.close()
    QApplication.processEvents()
    assert window._add_panel is None
    assert window._add_menu is None, "子卡收起了，父菜单还开着"


def test_escape_in_the_skill_panel_closes_both_cards(window, monkeypatch):
    """Esc 打在子卡的搜索框里：子卡与父菜单一起收，不留一张孤零零的卡。"""
    class FakeSkill:
        meta = SimpleNamespace(name="demo", description="演示技能")
        tool_specs = []
        source = "project"
        source_dir = "."

    monkeypatch.setattr(window, "_skill_catalog", lambda: [FakeSkill()])
    _open_cascade_add_popup(window)
    next(item for item in window._add_menu.rows if item.title == "技能").click()
    QApplication.processEvents()
    panel = window._add_panel
    assert panel is not None

    QTest.keyClick(panel.search, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert window._add_panel is None
    assert window._add_menu is None


def test_skill_panel_activates_an_installed_skill(window, monkeypatch, tmp_path):
    """技能行走的是 load_skill 那条链路：热读正文、校验预算、进 ActiveSkills。"""
    (tmp_path / "skill-demo").mkdir()
    (tmp_path / "skill-demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: 演示技能\n---\n先读代码再改。", encoding="utf-8")

    class FakeSkill:
        meta = SimpleNamespace(name="demo", description="演示技能")
        source_dir = str(tmp_path / "skill-demo")
        source = "project"
        tool_specs = []
        prompt_body = "先读代码再改。"

    monkeypatch.setattr(window, "_skill_catalog", lambda: [FakeSkill()])
    _open_cascade_add_popup(window)
    skill_row = next(row for row in window._add_menu.rows if row.title == "技能")
    assert skill_row.isEnabled()
    skill_row.click()
    QApplication.processEvents()
    menu = window._add_panel
    assert menu is not None and menu.rows[0].title == "demo"
    menu.rows[0].click()
    QApplication.processEvents()
    assert "demo" in window.active_skills.names()


def test_skill_panel_keeps_running_so_several_skills_can_be_turned_on(window, monkeypatch, tmp_path):
    """面板不收起：连着点两行＝两个都激活，再点回去＝只停用那一个。

    顺带盯住工具这一侧：Skill 声明的工具在激活时进工具表、停用时一起撤，
    不然模型会对着一份已经离开提示词的说明去调工具。
    """
    from codepulse.skills.types import ToolSpec

    class FakeSkill:
        def __init__(self, name):
            self.meta = SimpleNamespace(name=name, description=f"{name} 的说明")
            self.source_dir = str(tmp_path / name)
            self.source = "project"
            self.tool_specs = [ToolSpec(f"{name}_tool", [sys.executable, "-c", "pass"],
                                        base_dir=str(tmp_path / name))]

    for name in ("alpha", "beta"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name} 的说明\n---\n正文 {name}", encoding="utf-8")

    skills = {name: FakeSkill(name) for name in ("alpha", "beta")}
    monkeypatch.setattr(window, "_skill_catalog", lambda: list(skills.values()))

    _open_cascade_add_popup(window)
    next(row for row in window._add_menu.rows if row.title == "技能").click()
    QApplication.processEvents()
    panel = window._add_panel
    assert panel is not None and [row.title for row in panel.rows] == ["alpha", "beta"]

    panel.rows[0].click()
    QApplication.processEvents()
    assert panel.isVisible(), "点第一行后面板收起了"
    panel.rows[1].click()
    QApplication.processEvents()
    assert panel.isVisible()
    assert window.active_skills.names() == ["alpha", "beta"]
    assert panel.active_count() == 2
    assert window.skills_registry.get("alpha_tool") is not None
    # 解锁它需要真的进本轮注册表，而不只是躺在上一个 registry 里。
    assert [tool.name for tool in window.skill_tools].count("alpha_tool") == 1

    panel.rows[0].click()
    QApplication.processEvents()
    assert window.active_skills.names() == ["beta"]
    assert window.skills_registry.get("alpha_tool") is None
    assert "alpha_tool" not in [tool.name for tool in window.skill_tools]
    assert window.skills_registry.get("beta_tool") is not None

    panel.close()
    QApplication.processEvents()


def test_skill_panel_lists_every_skill_with_full_descriptions(window, monkeypatch):
    """技能必须全部展开：面板自己滚动，不在中途砍掉一批，描述也不省略。"""
    class FakeSkill:
        def __init__(self, index):
            self.meta = SimpleNamespace(
                name=f"skill-{index:02d}",
                description=f"第 {index} 个技能的完整说明，长到在 320 宽的紧凑卡里一定被截断")
            self.tool_specs = []
            self.source = "project"
            self.source_dir = "."

    monkeypatch.setattr(window, "_skill_catalog", lambda: [FakeSkill(i) for i in range(30)])
    window._show_skill_menu()
    QApplication.processEvents()
    panel = window._add_panel
    assert panel is not None
    assert len(panel.rows) == 30
    # 描述原样交给行，由行自己换行；不是提前 elide 过的半句。
    assert panel.rows[0].detail.endswith("一定被截断")
    assert panel.scroll.height() <= panel._max_list_height
    panel.close()
    QApplication.processEvents()


def test_skill_panel_search_filters_and_shrinks(window, monkeypatch):
    """搜索按名称与描述匹配；命中变少时卡片跟着收，不残留一块空白。"""
    class FakeSkill:
        def __init__(self, name, description):
            self.meta = SimpleNamespace(name=name, description=description)
            self.tool_specs = []
            self.source = "project"
            self.source_dir = "."

    monkeypatch.setattr(window, "_skill_catalog", lambda: [
        FakeSkill("commit", "分析 git diff 并生成规范的提交信息"),
        FakeSkill("documents", "读取、总结和制作 Word/PDF 等文档"),
        FakeSkill("test", "运行项目测试并分析失败原因"),
    ])
    window._show_skill_menu()
    QApplication.processEvents()
    panel = window._add_panel
    tall = panel.height()
    panel.search.setText("pdf")
    QApplication.processEvents()
    assert [row.title for row in panel.rows if not row.isHidden()] == ["documents"]
    assert panel.height() < tall
    panel.search.setText("没有这个技能")
    QApplication.processEvents()
    assert not any(not row.isHidden() for row in panel.rows)
    assert panel.height() < tall
    panel.close()
    QApplication.processEvents()


def test_add_menu_omits_skills_and_connectors(window):
    """「添加」菜单只保留文件与目标/计划/反馈，不再展示技能与连接器入口。"""
    QTest.mouseClick(window.add_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    titles = [row.title for row in window._add_menu.rows]
    assert titles == ["文件", "目标", "计划", "反馈"]
    assert "技能" not in titles
    assert "连接器" not in titles
    assert len(window._add_menu.rules) == 1
    window._add_menu.close()
    QApplication.processEvents()


def test_oversized_file_reports_why_it_was_not_attached(window, tmp_path):
    """超过 96 KB 的文本挂不上附件：不挂、并且说清楚是体积问题。"""
    big = tmp_path / "large.py"
    big.write_text("# " + "x" * 120_000, encoding="utf-8")
    outcome = window._add_files([str(big.resolve())])
    QApplication.processEvents()
    assert str(big.resolve()) not in window._attached_files
    assert outcome["errors"] and not outcome["added"] and not outcome["duplicates"]
    assert "96 KB" in window.status.text()
    assert not window.status_toast.isVisible()


def test_sidebar_expansion_survives_restart_only_if_left_expanded(window, qapp, tmp_path):
    """空间树展开态持久化：收起重启还是收起的，展开重启还是展开的。

    旧版 `SidebarNavigation.__init__` 无条件 `self.expanded = {w.project}`，
    每次启动都把当前空间撑开——用户关闭前明明收起了（2026-11-19 用户报）。
    现在首次启动（设置里还没有记录）才沿用旧种子；用户展开/收起过之后，
    重启完全尊重记录。同一测试里再建一个窗口（conftest 把 QSettings 指到
    本用例的临时 ini）即等于"重启"。
    """
    navigation = window.sidebar_navigation
    # 启动一律读记录：没有记录（首次启动、或老版本下收起过但没落盘）就收起，
    # 不再有"替用户撑开当前空间"的种子（2026-11-19 用户两轮确认）。
    assert window.project not in navigation.expanded

    # 用户收起 → 关窗（closeEvent 落盘）→ 重启：保持收起——用户报的场景。
    navigation.expanded.discard(window.project)
    navigation.save_expanded()
    window.close()
    qapp.processEvents()

    reopened = desktop_glass.SilverDesktopApp(tmp_path)
    try:
        reopened.show()
        qapp.processEvents()
        assert window.project not in reopened.sidebar_navigation.expanded

        # 用户展开（手势） → 重启：展开态回来了。
        reopened.sidebar_navigation._toggle_project(window.project)
        QTest.qWait(400)
        reopened.close()
        qapp.processEvents()

        again = desktop_glass.SilverDesktopApp(tmp_path)
        try:
            again.show()
            qapp.processEvents()
            assert window.project in again.sidebar_navigation.expanded
        finally:
            again.close()
            again.deleteLater()
    finally:
        reopened.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_startup_restore_to_default_workspace_never_expands_it(qapp, tmp_path, monkeypatch):
    """启动回位（project_unselected=true → 切回默认工作区）不是用户手势，
    不得把「默认工作区」在空间树里撑开或写回展开记录。

    用户录屏坐实的回归：每次启动这条链都把默认工作区撑开并即时落盘，
    用户收起的动作被下次启动的回位覆盖，表现为"重启永远展开"。
    """
    from PySide6.QtCore import QSettings

    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    # conftest 把 _make_settings 指到 tmp_path/desktop.ini；预置"上次在默认
    # 工作区关闭"的标志，启动项目是用户空间（tmp_path）→ 触发回位链。
    seed = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    seed.setValue("chat/project_unselected", True)
    seed.sync()

    client = desktop_glass.SilverDesktopApp(tmp_path)
    try:
        client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        client.show()
        qapp.processEvents()
        assert client.project == client._general_project, "回位应切到默认工作区"
        assert client._general_project not in client.sidebar_navigation.expanded
        assert not client.sidebar_navigation.expanded, "启动回位不该撑开任何空间"
        stored = client._settings.value("navigation/expandedProjects")
        assert not stored, f"回位不得把展开态写回记录，实际 {stored!r}"
    finally:
        client.close()
        client.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_hovering_sidebar_session_and_buttons_works_while_add_menu_is_open(window, qapp, tmp_path):
    """点击输入框「＋」打开弹层期间，鼠标移到左侧会话行或其他部件仍应亮底框。"""
    from codepulse.desktop.shell.desktop_aether import NavigationButton

    conv = Conversation()
    conv.add_user("测试会话悬停")
    conv.add_assistant("收到")
    save_session(str(window.project), "hover-during-popup", conv)
    window._refresh_sessions()
    qapp.processEvents()

    recent = window.recent_box
    item = next(
        recent.item(i)
        for i in range(recent.count())
        if recent.item(i).data(Qt.ItemDataRole.UserRole) == "hover-during-popup"
    )
    row_rect = recent.visualItemRect(item)
    scroll_vp = window.navigation_scroll.viewport()
    window.navigation_scroll.verticalScrollBar().setValue(
        max(0, recent.mapTo(window.navigation_scroll.widget(), row_rect.center()).y() - scroll_vp.height() // 2)
    )
    qapp.processEvents()

    vp = recent.viewport()
    rest_row = vp.grab(row_rect).toImage()
    session_win_pt = vp.mapTo(window, row_rect.center())

    QTest.mouseClick(window.add_button, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    menu = window._add_menu
    assert menu is not None and menu.isVisible()

    # 1. 悬停左侧会话行：应立即显示悬停底框并更新悬停状态。
    QTest.mouseMove(window.windowHandle(), session_win_pt)
    qapp.processEvents()
    assert vp.underMouse()
    assert recent._hovered_item is item
    assert vp.grab(row_rect).toImage() != rest_row

    # 2. 移到侧栏其他按钮：会话行退回静止态，按钮亮起底框。
    window.navigation_scroll.verticalScrollBar().setValue(0)
    qapp.processEvents()
    nav_btn = window.navigation_sidebar.findChild(NavigationButton)
    assert nav_btn is not None
    rest_nav = nav_btn.grab().toImage()
    QTest.mouseMove(window.windowHandle(), nav_btn.mapTo(window, nav_btn.rect().center()))
    qapp.processEvents()
    assert not vp.underMouse()
    assert nav_btn.underMouse()
    assert nav_btn.grab().toImage() != rest_nav

    # 3. 移回「＋」菜单卡面内：侧栏按钮退回静止态。
    menu_pt = menu.mapToGlobal(menu.rect().center())
    QTest.mouseMove(window.windowHandle(), window.mapFromGlobal(menu_pt))
    qapp.processEvents()
    assert not nav_btn.underMouse()

    # 4. 展开二级子卡时移到侧栏同样有效，关闭后不残留悬停态。
    menu.close()
    qapp.processEvents()
    menu = _open_cascade_add_popup(window)
    connector_row = next(r for r in menu.rows if r.title == "连接器")
    connector_row.click()
    qapp.processEvents()
    assert window._add_panel is not None and window._add_panel.isVisible()

    window.navigation_scroll.verticalScrollBar().setValue(
        max(0, recent.mapTo(window.navigation_scroll.widget(), row_rect.center()).y() - scroll_vp.height() // 2)
    )
    qapp.processEvents()
    panel = window._add_panel
    vp_win_pt = vp.mapTo(window, row_rect.center())
    vp_global = window.mapToGlobal(vp_win_pt)
    if panel.geometry().contains(vp_global):
        # 窄屏/offscreen(800x800) 下二级子卡向左翻转覆盖了会话行：确认不穿透，并验证未遮挡的侧栏按钮悬停仍有效。
        QTest.mouseMove(window.windowHandle(), vp_win_pt)
        qapp.processEvents()
        assert not vp.underMouse()
        window.navigation_scroll.verticalScrollBar().setValue(0)
        qapp.processEvents()
        QTest.mouseMove(window.windowHandle(), nav_btn.mapTo(window, nav_btn.rect().center()))
        qapp.processEvents()
        assert nav_btn.underMouse()
        assert nav_btn.grab().toImage() != rest_nav
    else:
        QTest.mouseMove(window.windowHandle(), vp_win_pt)
        qapp.processEvents()
        assert vp.underMouse()
        assert vp.grab(row_rect).toImage() != rest_row

    menu.close()
    qapp.processEvents()
    assert not vp.underMouse()
    assert not nav_btn.underMouse()

