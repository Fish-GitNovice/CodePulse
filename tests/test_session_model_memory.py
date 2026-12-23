"""模型选择是会话级的：打开会话选回它自己的模型，新会话沿用上次选的。

清单（有哪些模型可选）是全局的；"用哪一个"跟着会话走。用户的原话：
"不同会话的模型是根据上次选择的模型来的，而不是统一的。"
"""
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

from codepulse import bounded_yaml, config_trust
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


def write_trusted_config(project, text):
    (project / ".codepulse").mkdir(parents=True, exist_ok=True)
    project_config_path(project).write_text(text, encoding="utf-8")
    config_trust.remember_trust(None, project, config_trust.fingerprint(bounded_yaml.loads(text)))


@pytest.fixture
def client(app, tmp_path):
    write_trusted_config(tmp_path, CONFIG)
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
    write_trusted_config(other, CONFIG.replace("model: model-a", "model: other-a"))
    write_session(other, "other-session", "model-c", "gamma")

    client.provider_menu.setCurrentIndex(0)  # 当前工作区停在 model-a
    settle(client)

    client.conversation_view._request_session_open(
        other.resolve(), "other-session", title=None, from_sidebar=True, announce=False)
    settle(client)

    assert client.project == other.resolve()
    assert current(client) == "model-c"


def test_returning_to_a_running_session_restores_its_model(client, tmp_path):
    """回归：运行中的会话被切走（新会话换了新模型）后点回来，必须选回它自己的模型。

    之前 `DesktopRuns.restore` 只恢复了 `_turn_provider_config` 和 `_session_telemetry`，
    从未恢复 `provider_index` / `provider_menu`，导致「实际模型」和底部下拉不一致。
    """
    from types import SimpleNamespace
    from codepulse.desktop.chat.desktop_runs import SessionRun

    write_session(tmp_path, "session-a", "model-a", "alpha")
    client._open_session_by_id("session-a")
    settle(client)
    assert current(client) == "model-a"

    # 模拟 session-a 正在运行 model-a。
    client.busy = True
    client._turn_provider_config = client.providers[0]
    run = SessionRun(
        runner=SimpleNamespace(
            session_controller=client.session_controller,
            _cancel_requested=client._cancel_requested,
            cancel=lambda: None,
        ),
        title="Session A",
        running=True,
        model_selection=("model-a", "alpha"),
    )
    key = (tmp_path.resolve(), "session-a")
    client.session_runs.runs[key] = run

    # 开新会话并切换到新模型 model-c。
    client.sidebar_navigation.new_chat()
    settle(client)
    client.provider_menu.setCurrentIndex(2)  # model-c
    settle(client)
    assert current(client) == "model-c"
    assert client.session_runs.find(tmp_path.resolve(), "session-a") is run

    # 点回仍在运行的 session-a：下拉和运行时必须回到 model-a，且不改写新会话默认偏好。
    client._open_session_by_id("session-a")
    settle(client)
    assert current(client) == "model-a"
    assert client._turn_provider_config.model == "model-a"
    assert client._settings.value("preferences/provider_key") == (
        __import__("codepulse.desktop.chat.desktop_model_selection", fromlist=["model_key"]).model_key(client.providers[2])
    )


def test_returning_to_a_running_session_keeps_mid_turn_model_switch(client, tmp_path):
    """运行中用户改选了下一轮模型，切走换新模型再点回来，仍保留下一轮所选模型。"""
    from types import SimpleNamespace
    from codepulse.desktop.chat.desktop_runs import SessionRun

    write_session(tmp_path, "session-a", "model-a", "alpha")
    client._open_session_by_id("session-a")
    settle(client)
    client.busy = True
    client._turn_provider_config = client.providers[0]
    run = SessionRun(
        runner=SimpleNamespace(
            session_controller=client.session_controller,
            _cancel_requested=client._cancel_requested,
            cancel=lambda: None,
        ),
        title="Session A",
        running=True,
        model_selection=("model-a", "alpha"),
    )
    client.session_runs.runs[(tmp_path.resolve(), "session-a")] = run

    # 在运行中把 session-a 的下一轮模型改选为 model-b。
    client.provider_menu.setCurrentIndex(1)  # model-b
    settle(client)
    assert client._provider_sync_pending is True

    # 切到新会话并选用 model-c。
    client.sidebar_navigation.new_chat()
    settle(client)
    client.provider_menu.setCurrentIndex(2)  # model-c
    settle(client)
    assert current(client) == "model-c"

    # 点回 session-a：选择器回到 model-b，当前在跑的轮次快照仍是 model-a，且保留待同步标记。
    client._open_session_by_id("session-a")
    settle(client)
    assert client.provider_menu.currentIndex() == 1
    assert client.provider_index == 1
    assert client._turn_provider_config.model == "model-a"
    assert client._provider_sync_pending is True


def test_cached_newly_created_session_restores_its_model(client, tmp_path):
    """新创建的会话（`_view_metadata` 曾为空）缓存后切走换模型再切回，不丢失原模型。"""
    client.provider_menu.setCurrentIndex(0)  # model-a
    settle(client)
    client.sidebar_navigation.new_chat()
    settle(client)
    client.session_controller.submit_user("第一句")
    client.session_controller.conversation.add_assistant("收到")
    client.session_controller.save(model="model-a", provider="alpha")
    sid = client.session_id
    assert sid
    assert client.conversation_view._view_metadata is None

    # 切走触发 `_save_current_page()` 写入 session_cache，再在新会话切换到 model-c。
    client.sidebar_navigation.new_chat()
    settle(client)
    client.provider_menu.setCurrentIndex(2)  # model-c
    settle(client)
    assert current(client) == "model-c"

    # 点回刚创建的会话：即使命中 session_cache，也必须恢复 model-a。
    client._open_session_by_id(sid)
    settle(client)
    assert current(client) == "model-a"


def test_cached_loaded_session_keeps_switched_model_when_writer_is_none(client, tmp_path):
    """打开旧会话（writer 为空）切换模型后再切走切回命中缓存，不回退到切换前的模型。"""
    write_session(tmp_path, "session-a", "model-a", "alpha")
    client._open_session_by_id("session-a")
    settle(client)
    assert client.session_controller.writer is None
    assert current(client) == "model-a"

    client.provider_menu.setCurrentIndex(1)  # model-b
    settle(client)
    assert current(client) == "model-b"

    client.sidebar_navigation.new_chat()
    settle(client)
    client.provider_menu.setCurrentIndex(2)  # model-c
    settle(client)
    assert current(client) == "model-c"

    client._open_session_by_id("session-a")
    settle(client)
    assert current(client) == "model-b"


def test_returning_to_running_session_in_another_project_restores_its_model(client, tmp_path):
    """跨工作区点回正在运行的会话时，切空间后必须选回该运行轮的模型。"""
    from types import SimpleNamespace
    from codepulse.desktop.chat.desktop_runs import SessionRun

    other = tmp_path / "other"
    write_trusted_config(other, CONFIG)
    write_session(other, "other-run", "model-a", "alpha")

    client.conversation_view._request_session_open(
        other.resolve(), "other-run", title="Other Run", from_sidebar=True, announce=False)
    settle(client)
    assert client.project == other.resolve()
    assert current(client) == "model-a"

    client.busy = True
    client._turn_provider_config = client.providers[0]
    run = SessionRun(
        runner=SimpleNamespace(
            session_controller=client.session_controller,
            _cancel_requested=client._cancel_requested,
            cancel=lambda: None,
        ),
        title="Other Run",
        running=True,
        model_selection=("model-a", "alpha"),
    )
    client.session_runs.runs[(other.resolve(), "other-run")] = run

    # 切回原工作区并选新模型 model-c。
    client._set_project(tmp_path.resolve(), opened=True)
    settle(client)
    client.provider_menu.setCurrentIndex(2)  # model-c
    settle(client)
    assert current(client) == "model-c"

    # 点回另一工作区仍在运行的会话。
    client.conversation_view._request_session_open(
        other.resolve(), "other-run", title="Other Run", from_sidebar=True, announce=False)
    settle(client)
    assert client.project == other.resolve()
    assert current(client) == "model-a"


def test_reload_model_config_keeps_open_session_model_instead_of_global_default(client, tmp_path):
    """配置热重载时，已打开会话只要原模型仍在清单中，就不能被全局默认模型顶掉。"""
    write_session(tmp_path, "session-a", "model-a", "alpha")
    client._open_session_by_id("session-a")
    settle(client)
    assert current(client) == "model-a"

    # 先在新会话把全局默认切到 model-c。
    client.sidebar_navigation.new_chat()
    settle(client)
    client.provider_menu.setCurrentIndex(2)  # model-c
    settle(client)
    assert current(client) == "model-c"

    # 切回 session-a（model-a），再触发配置热重载。
    client._open_session_by_id("session-a")
    settle(client)
    assert current(client) == "model-a"

    client._reload_model_config()
    settle(client)
    assert current(client) == "model-a"


def test_sync_disabled_providers_keeps_open_session_model_instead_of_global_default(client, tmp_path):
    """禁用/启用其他连接时，已打开会话的模型选择不能被全局默认模型顶掉。"""
    write_session(tmp_path, "session-a", "model-a", "alpha")
    client._open_session_by_id("session-a")
    settle(client)
    assert current(client) == "model-a"

    client.sidebar_navigation.new_chat()
    settle(client)
    client.provider_menu.setCurrentIndex(2)  # model-c
    settle(client)

    client._open_session_by_id("session-a")
    settle(client)
    assert current(client) == "model-a"

    client._model_runtime.sync_disabled_providers()
    settle(client)
    assert current(client) == "model-a"


def test_finishing_turn_does_not_overwrite_mid_turn_model_selection(tmp_path):
    """运行中用户已为下一轮改选模型并写入 writer，本轮启动与结束保存时绝不能覆盖回旧模型。"""
    import asyncio
    from types import SimpleNamespace
    from codepulse.session.controller import SessionController

    ctrl = SessionController(tmp_path)
    try:
        ctrl.submit_user("你好")
        writer = ctrl.ensure_writer(model="model-a", provider="alpha")
        # 模拟运行中（或门控启动期间）用户切换到 model-b。
        writer.model, writer.provider = "model-b", "beta"
        writer.save_metadata()

        class FakeAgent:
            provider = SimpleNamespace(model="model-a", name="alpha")

        class FakeService:
            async def run_turn(self, mode=None):
                yield SimpleNamespace(text="完成")

        async def _consume():
            async for _ in ctrl.run(FakeAgent(), service=FakeService()):
                pass

        asyncio.run(_consume())
        meta, _ = load_session(str(tmp_path), ctrl.session_id)
        assert (meta.model, meta.provider) == ("model-b", "beta")
    finally:
        ctrl.close()
