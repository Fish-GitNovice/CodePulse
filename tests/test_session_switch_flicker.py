"""跨项目切换会话不该闪一下空会话。

缺陷：`_open_selected_session` 在跨项目时先调 `_set_project()`，而后者内部会
`new_chat()`——`new_chat()` 会把消息清空、切到欢迎页、把标题改成「新会话」。
紧接着目标会话才被加载出来，于是用户看到「内容 → 空白欢迎页 → 新内容」的闪屏
（用户报的"每次切换对话整个界面闪一下"）。修法：给 `new_chat` 加 `silent`，
跨项目切换时只重置会话状态、不动可见界面。
"""
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat import desktop_conversations
from codepulse.desktop import desktop_glass
from codepulse import sessions as session_store
from codepulse.conversation import Conversation
from codepulse.sessions import save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def _seed(project, session_id, turns):
    # 会话记录按客户端分域：这些档案是给桌面端窗口用的，必须写进桌面端的作用域
    # （`sessions/desktop/`），否则窗口的列表里根本看不到它们。
    session_store.set_client(session_store.CLIENT_DESKTOP)
    conv = Conversation()
    for i in range(turns):
        conv.add_user(f"问题 {i}")
        conv.add_assistant(f"回答 {i}。" * 6)
    save_session(str(project), session_id, conv, title=f"会话 {session_id}")


@pytest.fixture
def two_projects(qapp, monkeypatch, tmp_path):
    """两个项目，各一个会话；窗口停在 proj-a 的会话上。"""
    from types import SimpleNamespace

    monkeypatch.setattr(
        desktop_glass, "load",
        lambda _path: SimpleNamespace(providers=[SimpleNamespace(name="local", model="test-model")]),
    )
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()
    _seed(proj_a, "alpha", 3)
    _seed(proj_b, "beta", 5)

    client = desktop_glass.SilverDesktopApp(proj_a)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    client.show()
    qapp.processEvents()

    client.project_registry.add(proj_b)
    client.project_registry.touch_activity(proj_a, "alpha")
    client.project_registry.touch_activity(proj_b, "beta")
    client._refresh_projects()
    client._refresh_sessions()
    qapp.processEvents()

    def item_for(session_id):
        for row in range(client.sessions_box.count()):
            entry = client.sessions_box.item(row)
            if entry.data(Qt.ItemDataRole.UserRole) == session_id:
                return entry
        raise AssertionError(f"列表里没有 {session_id}")

    client.item_for = item_for
    client._open_selected_session(item_for("alpha"))
    qapp.processEvents()
    assert client.session_id == "alpha"

    yield client

    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def test_a_cross_project_switch_never_shows_the_empty_welcome_state(two_projects, qapp):
    window = two_projects
    seen = []

    original_mode = desktop_glass.SilverDesktopApp._set_chat_mode
    original_title = desktop_glass.SilverDesktopApp._set_chat_title

    def mode(self, active):
        seen.append(("mode", active))
        return original_mode(self, active)

    def title(self, text):
        seen.append(("title", text))
        return original_title(self, text)

    desktop_glass.SilverDesktopApp._set_chat_mode = mode
    desktop_glass.SilverDesktopApp._set_chat_title = title
    try:
        window._open_selected_session(window.item_for("beta"))
        qapp.processEvents()
    finally:
        desktop_glass.SilverDesktopApp._set_chat_mode = original_mode
        desktop_glass.SilverDesktopApp._set_chat_title = original_title

    assert window.project.name == "proj-b"
    assert window.session_id == "beta"
    assert len(window.transcript.messages) > 0

    # 中途绝不能切回欢迎页。
    assert ("mode", False) not in seen, f"切换过程中闪回了欢迎页：{seen}"
    # 也不能把标题先改成「新会话」再改回来。
    assert ("title", "新会话") not in seen, f"切换过程中标题闪了一下：{seen}"
    # 最后必须停在"有内容"这一档（标题可能在 mode 之后才设，所以只看 mode 序列）。
    modes = [value for kind, value in seen if kind == "mode"]
    assert modes == [True], f"mode 序列应为 [True]，实际 {modes}"


def test_an_ordinary_new_chat_still_shows_the_welcome_screen(two_projects, qapp):
    """silent 只给跨项目切换用；点「新任务」该有的欢迎页不能少。"""
    window = two_projects
    assert len(window.transcript.messages) > 0

    window.new_chat()
    qapp.processEvents()

    assert window.transcript.messages == []
    assert not window.transcript.isVisible()
    assert window.welcome.isVisible()
    assert window.chat_title.text() == "新会话"


def test_a_failed_load_keeps_the_current_project_and_conversation(two_projects, qapp, monkeypatch):
    """目标读不出来时不清空当前对话，也不留下项目与消息不一致的界面。"""
    window = two_projects
    previous = window.conversation
    previous_text = window.transcript.toPlainText()

    def boom(*_args, **_kwargs):
        raise OSError("模拟读取失败")

    monkeypatch.setattr(desktop_conversations, "load_session", boom)
    window._open_selected_session(window.item_for("beta"))
    qapp.processEvents()

    assert window.project.name == "proj-a"
    assert window.session_id == "alpha"
    assert window.conversation is previous
    assert window.transcript.toPlainText() == previous_text
    assert window.transcript.isVisible()
    assert not window.welcome.isVisible()
    assert "模拟读取失败" in window.status.text()


@pytest.mark.parametrize("remembered", ["view", "settings"])
def test_cross_project_switch_loads_only_the_requested_history(two_projects, qapp, monkeypatch, remembered):
    window = two_projects
    other_project = window.project.parent / "proj-b"
    _seed(other_project, "gamma", 9)
    window._refresh_sessions()
    window._open_selected_session(window.item_for("beta"))
    window._open_selected_session(window.item_for("alpha"))
    if remembered == "settings":
        window.project_registry.views.pop(other_project, None)
    renders = []
    modes = []
    render = window._render_conversation
    mode = window._set_chat_mode

    def record_render():
        renders.append(window.session_id)
        render()

    def record_mode(active):
        modes.append(active)
        mode(active)

    monkeypatch.setattr(window, "_render_conversation", record_render)
    monkeypatch.setattr(window, "_set_chat_mode", record_mode)
    window._open_selected_session(window.item_for("gamma"))
    qapp.processEvents()
    assert renders == ["gamma"], "Opening a chat must not first render the project's previous chat."
    assert modes == [True]
    assert window.session_id == "gamma"
    assert len(window.transcript.messages) == 18
    bar = window.transcript.verticalScrollBar()
    assert bar.value() == bar.maximum() > 0
