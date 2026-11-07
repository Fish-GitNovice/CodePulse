"""模型选择是会话级的：打开会话选回它自己的模型，新会话沿用上次选的。

清单（有哪些模型可选）是全局的；"用哪一个"跟着会话走。用户的原话：
"不同会话的模型是根据上次选择的模型来的，而不是统一的。"
"""
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.config import project_config_path
from codepulse.llm import Message
from codepulse.sessions import Writer, load_session
from test_desktop_redesign import app, settle  # noqa: F401

CONFIG = """
providers:
  - name: alpha
    protocol: openai-compat
    api_key: k
    model: model-a
  - name: beta
    protocol: openai-compat
    api_key: k
    model: model-b
  - name: gamma
    protocol: openai-compat
    api_key: k
    model: model-c
"""


@pytest.fixture
def client(app, tmp_path):
    (tmp_path / ".codepulse").mkdir(parents=True, exist_ok=True)
    project_config_path(tmp_path).write_text(CONFIG, encoding="utf-8")
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    settle(window)
    yield window
    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def write_session(project, session_id, model, provider):
    with Writer(project, session_id, model=model, provider=provider) as writer:
        writer.append(Message(role="user", content="你好"))
        writer.append(Message(role="assistant", content="你好，有什么可以帮你"))
        writer.save_metadata()


def current(window):
    assert window.provider_menu.currentIndex() == window.provider_index
    assert window.skill_executor.config.model == window.providers[window.provider_index].model
    return window.providers[window.provider_index].model


def test_opening_a_session_restores_its_own_model(client, tmp_path):
    write_session(tmp_path, "session-a", "model-a", "alpha")
    write_session(tmp_path, "session-c", "model-c", "gamma")

    client._open_session_by_id("session-a")
    settle(client)
    assert current(client) == "model-a"

    client._open_session_by_id("session-c")
    settle(client)
    assert current(client) == "model-c"

    client._open_session_by_id("session-a")
    settle(client)
    assert current(client) == "model-a"


def test_picking_a_model_records_it_on_the_open_session(client, tmp_path):
    write_session(tmp_path, "session-a", "model-a", "alpha")
    client._open_session_by_id("session-a")
    settle(client)

    client.provider_menu.setCurrentIndex(2)  # model-c
    settle(client)
    assert current(client) == "model-c"

    metadata, _ = load_session(str(tmp_path), "session-a")
    assert (metadata.model, metadata.provider) == ("model-c", "gamma")


def test_a_new_chat_keeps_the_last_picked_model(client, tmp_path):
    write_session(tmp_path, "session-a", "model-a", "alpha")
    client._open_session_by_id("session-a")
    settle(client)
    client.provider_menu.setCurrentIndex(1)  # model-b
    settle(client)

    client.sidebar_navigation.new_chat()
    settle(client)

    assert current(client) == "model-b"


def test_a_removed_model_does_not_blank_the_selector(client, tmp_path):
    """历史里记着的模型已经不在清单里：保持当前选择，别把下拉弄空。"""
    write_session(tmp_path, "session-old", "retired-model", "gone")
    client.provider_menu.setCurrentIndex(1)  # model-b
    settle(client)

    client._open_session_by_id("session-old")
    settle(client)

    assert current(client) == "model-b"


def test_opening_another_projects_session_restores_that_sessions_model(client, tmp_path):
    """跨工作区点开一条会话：切完空间还要选回那条会话自己的模型。

    切空间会先把选择重置成应用级默认（`_restore_preferences`），恢复会话
    必须在这之后把选择改回去，否则用户看到的就是"换个空间模型就变了"。
    """
    other = tmp_path / "other"
    (other / ".codepulse").mkdir(parents=True)
    project_config_path(other).write_text(CONFIG.replace("model: model-a", "model: other-a"), encoding="utf-8")
    write_session(other, "other-session", "model-c", "gamma")

    client.provider_menu.setCurrentIndex(0)  # 当前工作区停在 model-a
    settle(client)

    client.conversation_view._request_session_open(
        other.resolve(), "other-session", title=None, from_sidebar=True, announce=False)
    settle(client)

    assert client.project == other.resolve()
    assert current(client) == "model-c"
