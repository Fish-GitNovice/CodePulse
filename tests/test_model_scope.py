"""模型清单范围：跟随工作区 / 所有工作区统一。

同一个窗口里不同工作区的模型数量不同，是因为每个工作区读自己的
``.codepulse/config.yaml``。「统一」档把所有人收到用户级那份文件上；
模型列表里只放模型本身，不再展示这份清单来自哪个文件。
"""
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse import model_scope
from codepulse.desktop import desktop_glass
from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.config import project_config_path
from codepulse.session.projects import ProjectRegistry
from test_desktop_redesign import app, settle  # noqa: F401

WORKSPACE_CONFIG = """
providers:
  - name: local-a
    protocol: openai
    api_key: k
    model: local-model-a
  - name: local-b
    protocol: openai
    api_key: k
    model: local-model-b
"""

GLOBAL_CONFIG = """
providers:
  - name: g-1
    protocol: openai
    api_key: k
    model: global-one
  - name: g-2
    protocol: openai
    api_key: k
    model: global-two
  - name: g-3
    protocol: openai
    api_key: k
    model: global-three
"""


@pytest.fixture
def client(app, tmp_path):
    (tmp_path / ".codepulse").mkdir(parents=True, exist_ok=True)
    project_config_path(tmp_path).write_text(WORKSPACE_CONFIG, encoding="utf-8")
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.show()
    window.activateWindow()
    settle(window)
    yield window
    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


# ── 纯逻辑 ──────────────────────────────────────────────

def test_scope_normalises_unknown_values_to_the_default():
    assert model_scope.normalize(None) == model_scope.WORKSPACE
    assert model_scope.normalize("") == model_scope.WORKSPACE
    assert model_scope.normalize("GLOBAL") == model_scope.GLOBAL
    assert model_scope.normalize("workspace") == model_scope.WORKSPACE


def test_workspace_scope_prefers_the_project_file(tmp_path):
    project = tmp_path / "proj"
    (project / ".codepulse").mkdir(parents=True)
    project_config_path(project).write_text(WORKSPACE_CONFIG, encoding="utf-8")
    shared = tmp_path / "global.yaml"
    shared.write_text(GLOBAL_CONFIG, encoding="utf-8")

    assert model_scope.catalogue_path(project, model_scope.WORKSPACE,
                                      user_config=shared) == project_config_path(project)
    assert model_scope.catalogue_path(project, model_scope.GLOBAL, user_config=shared) == shared


def test_global_scope_ignores_the_project_file(tmp_path):
    """统一档下项目自己的配置留在磁盘上，但不再参与解析。"""
    project = tmp_path / "proj"
    (project / ".codepulse").mkdir(parents=True)
    project_config_path(project).write_text(WORKSPACE_CONFIG, encoding="utf-8")
    shared = tmp_path / "global.yaml"
    shared.write_text(GLOBAL_CONFIG, encoding="utf-8")

    assert model_scope.catalogue_path(project, model_scope.GLOBAL, user_config=shared) != project_config_path(project)


def test_missing_shared_file_reports_nothing_to_load(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    assert model_scope.catalogue_path(project, model_scope.GLOBAL,
                                      user_config=tmp_path / "nope.yaml") is None


def test_save_path_follows_the_scope_when_nothing_exists(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    shared = tmp_path / "global.yaml"

    assert model_scope.save_path(project, model_scope.WORKSPACE, user_config=shared) == project_config_path(project)
    assert model_scope.save_path(project, model_scope.GLOBAL, user_config=shared) == shared


def test_describe_names_the_file_the_list_came_from(tmp_path):
    project = tmp_path / "proj"
    (project / ".codepulse").mkdir(parents=True)
    shared = tmp_path / "global.yaml"

    assert model_scope.describe(project_config_path(project), project,
                                user_config=shared) == ("工作区配置", "proj")
    assert model_scope.describe(shared, project, user_config=shared) == ("全局配置", "所有工作区共用")
    assert model_scope.describe(None, project)[0] == "尚未配置模型"


def test_prepare_ignores_project_config_in_global_scope(tmp_path):
    """切空间时也不能把项目配置顺手装进来，否则「统一」就失效了。"""
    project = tmp_path / "proj"
    (project / ".codepulse").mkdir(parents=True)
    project_config_path(project).write_text(WORKSPACE_CONFIG, encoding="utf-8")
    shared = tmp_path / "global.yaml"
    shared.write_text(GLOBAL_CONFIG, encoding="utf-8")

    _, config, origin = ProjectRegistry.prepare(project, None, shared, scope=model_scope.GLOBAL)

    assert origin == "global"
    assert [item.model for item in config.providers] == ["global-one", "global-two", "global-three"]


def test_background_source_does_not_silently_strip_untrusted_routes(tmp_path):
    from codepulse.config import ConfigError

    project = tmp_path / 'project'
    path = project_config_path(project)
    path.parent.mkdir(parents=True)
    path.write_text(WORKSPACE_CONFIG.replace('model: local-model-a',
        'model: local-model-a\n    base_url: https://unreviewed.invalid/v1'), encoding='utf-8')
    with pytest.raises(ConfigError, match='信任已失效'):
        model_scope.load_execution_config(project, {'model_scope': 'workspace', 'model_config_path': str(path)})


# ── 桌面端 ──────────────────────────────────────────────

def test_workspace_scope_lists_only_this_workspace_models(client):
    assert client.model_scope == model_scope.WORKSPACE
    assert client.provider_menu.count() == 2
    assert [client.provider_menu.items[index][0] for index in range(2)] == ["Local-Model-A", "Local-Model-B"]


def test_a_workspace_with_its_own_catalogue_never_borrows_another(app, tmp_path):
    """别处选过的模型不能把本工作区的清单顶掉——用户报的"模型老是换套"。"""
    project = tmp_path / "proj"
    (project / ".codepulse").mkdir(parents=True)
    project_config_path(project).write_text(WORKSPACE_CONFIG, encoding="utf-8")
    other = tmp_path / "other"
    (other / ".codepulse").mkdir(parents=True)
    project_config_path(other).write_text(GLOBAL_CONFIG, encoding="utf-8")

    def open_window(path):
        window = desktop_glass.SilverDesktopApp(path)
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.show()
        settle(window)
        return window

    first = open_window(other)
    try:
        first.provider_menu.setCurrentIndex(2)  # 记下 other 的模型与来源
        assert first.preferences.provider_source == str(project_config_path(other))
    finally:
        first.close()
        first.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()

    second = open_window(project)
    try:
        assert [item.model for item in second.providers] == ["local-model-a", "local-model-b"]
        assert second._model_config_path() == project_config_path(project)
    finally:
        second.close()
        second.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_model_list_shows_only_choices(client):
    """弹层里只有模型本身：没有来源条，也没有任何跳设置的入口。"""
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    QTest.mouseClick(root.rows[0], Qt.MouseButton.LeftButton)
    QApplication.processEvents()

    page = root.choice_page
    assert page is not None
    assert not hasattr(page, "header")
    assert not page.findChildren(QWidget, "modelCatalogueManage")
    assert client.provider_menu.popup is not None


def test_settings_do_not_offer_a_scope_switch(client):
    """「模型清单」范围不再出现在设置里：那是"配置从哪来"的实现细节。"""
    from PySide6.QtWidgets import QComboBox, QListWidget

    client._open_settings_now()
    client._settings_dialog.findChild(QListWidget, "settingsCategories").setCurrentRow(category_row("models"))
    assert client._settings_dialog.findChild(QComboBox, "settingsModelScope") is None
