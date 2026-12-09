"""设置窗「模型」页 → 写盘 → 重载 的端到端链路。

前面几个文件分别测了目录、写回、探测、表单；这里只测**接线**：
用户在设置窗里改完模型并点「确定」之后，
- 配置文件真的被写了，
- 运行时的 `window.providers` 真的换成了新的，
- 其它顶层配置（MCP 等）没被顺手抹掉，
- 点「取消」则什么都没发生。

用一个**真实**的 `SettingsDialog` 和一个**真实**的 `.codepulse/config.yaml`，
不替身任何一环——这条链路的 bug 恰恰出在环节之间。
"""

from __future__ import annotations

from dataclasses import replace

import pytest
import yaml
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QPushButton, QStackedWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.config import project_config_path


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def write_config(project, providers, **extra):
    path = project_config_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"providers": providers}
    data.update(extra)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def window(qapp, tmp_path):
    project = tmp_path / "proj"
    write_config(project, [{"use": "deepseek", "api_key": "sk-test", "model": "deepseek-chat"}],
                 mcp_servers={"echo": {"command": "echo-server"}})
    client = desktop_glass.SilverDesktopApp(project)
    # 隔离：绝不读写用户真实的 ~/.codepulse/config.yaml。
    client.user_config_path = tmp_path / "global.yaml"
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def open_models_page(window):
    """打开设置窗，返回 (dialog, models_page)。"""
    window._open_settings_now()
    assert window._settings_dialog is not None
    from PySide6.QtWidgets import QListWidget
    window._settings_dialog.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('models'))
    builder = window._settings_builder
    page = builder._models_page
    assert page is not None, "设置窗应当有一页「模型」"
    return window._settings_dialog, page


def test_window_loads_the_project_config(window):
    assert window.config is not None
    assert [p.name for p in window.providers] == ["deepseek"]
    assert window.providers[0].model == "deepseek-chat"


def test_settings_has_a_models_category(qapp, window):
    from PySide6.QtWidgets import QListWidget
    from codepulse.desktop.settings.desktop_preferences_ui import CATEGORY_DEFS

    dialog, _page = open_models_page(window)
    nav = dialog.findChild(QListWidget, "settingsCategories")
    assert [nav.item(i).text() for i in range(nav.count())] == [title for _, title, _ in CATEGORY_DEFS]
    # 7 个分类页 + 1 个空状态页
    contents = dialog.findChild(QStackedWidget, "settingsContents")
    assert contents.count() == len(CATEGORY_DEFS) + 1
    dialog.done(QDialog.DialogCode.Rejected)


def test_settings_omits_the_duplicate_default_model_selector(qapp, window):
    """The composer selects models; settings only manages available connections."""
    dialog, page = open_models_page(window)
    assert dialog.findChild(QComboBox, "settingsProvider") is None
    assert page.active_combo.isHidden()
    assert window.provider_menu.count() == 1
    # 「打开工作区配置」已去掉：设置页不提供直接编辑 YAML 的入口。
    assert not any('配置' in button.text() and '打开' in button.text()
                   for button in dialog.findChildren(QPushButton))
    dialog.done(QDialog.DialogCode.Rejected)


def test_saving_the_models_page_writes_and_reloads(qapp, window, tmp_path):
    dialog, page = open_models_page(window)
    page._draft[0] = replace(page._draft[0], model="deepseek-reasoner")

    dialog.done(QDialog.DialogCode.Accepted)
    QApplication.processEvents()

    written = yaml.safe_load(project_config_path(window.project).read_text(encoding="utf-8"))
    assert written["providers"][0]["model"] == "deepseek-reasoner"
    # 运行时也换了，不只是文件变了
    assert window.providers[0].model == "deepseek-reasoner"
    # 保存成功是预期内的静默结果：状态栏不再弹「模型配置已写入 …」提示
    assert "模型配置已写入" not in window.status.text()


def test_saving_models_keeps_other_top_level_sections(qapp, window):
    dialog, page = open_models_page(window)
    page._draft[0] = replace(page._draft[0], model="deepseek-reasoner")
    dialog.done(QDialog.DialogCode.Accepted)
    QApplication.processEvents()

    written = yaml.safe_load(project_config_path(window.project).read_text(encoding="utf-8"))
    assert written["mcp_servers"] == {"echo": {"command": "echo-server"}}


def test_adding_a_provider_appends_to_the_file(qapp, window):
    from codepulse.config import ProviderConfig

    dialog, page = open_models_page(window)
    page._draft.append(ProviderConfig(name="moonshot", protocol="openai-compat",
                                      api_key="sk-moon", model="moonshot-v1-8k",
                                      provider="moonshot"))
    dialog.done(QDialog.DialogCode.Accepted)
    QApplication.processEvents()

    written = yaml.safe_load(project_config_path(window.project).read_text(encoding="utf-8"))
    assert [item.get("use") or item.get("name") for item in written["providers"]] == ["deepseek", "moonshot"]
    assert [p.name for p in window.providers] == ["deepseek", "moonshot"]


def test_cancelling_leaves_the_file_and_runtime_untouched(qapp, window):
    before = project_config_path(window.project).read_text(encoding="utf-8")
    dialog, page = open_models_page(window)
    page._draft[0] = replace(page._draft[0], model="deepseek-reasoner")

    dialog.done(QDialog.DialogCode.Rejected)
    QApplication.processEvents()

    assert project_config_path(window.project).read_text(encoding="utf-8") == before
    assert window.providers[0].model == "deepseek-chat"


def test_untouched_models_page_does_not_rewrite_the_file(qapp, window):
    """没动模型页时不该产生一次写盘（也就不会动用户的文件 mtime）。"""
    path = project_config_path(window.project)
    before = path.stat().st_mtime_ns
    dialog, _page = open_models_page(window)
    dialog.done(QDialog.DialogCode.Accepted)
    QApplication.processEvents()
    assert path.stat().st_mtime_ns == before


def test_active_model_selection_is_persisted(qapp, window):
    from codepulse.config import ProviderConfig

    dialog, page = open_models_page(window)
    page._draft.append(ProviderConfig(name="moonshot", protocol="openai-compat",
                                      api_key="sk-moon", model="moonshot-v1-8k",
                                      provider="moonshot"))
    page._refresh_active_combo()
    page.active_combo.setCurrentIndex(1)  # 切到新加的那条
    dialog.done(QDialog.DialogCode.Accepted)
    QApplication.processEvents()

    # 偏好里的 provider_index 要按**新的**列表长度钳制，不能停在越界值上
    assert window.provider_index == 1
    assert window.providers[window.provider_index].name == "moonshot"


def test_external_model_deletion_cannot_be_undone_by_stale_settings(qapp, window):
    dialog, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    editor._model.setCurrentText('deepseek-v4-pro')
    editor._add_model()
    write_config(window.project, [{"use": "deepseek", "api_key": "sk-test",
                                   "model": "deepseek-reasoner"}])

    editor._display_name.setText('stale update')
    page._editor_dialog._save_button.click()  # 弹窗模式：「保存」才尝试落盘并撞上外部改动
    QApplication.processEvents()

    assert page._editor is None
    assert [item.model for item in window.providers] == ['deepseek-reasoner']
    assert [item.model for item in page.providers()] == ['deepseek-reasoner']
    assert not page.providers_changed()
    assert [item['model'] for item in yaml.safe_load(
        project_config_path(window.project).read_text(encoding='utf-8'))['providers']] == ['deepseek-reasoner']
    assert '已被其他窗口或程序修改' in window.status.text()
