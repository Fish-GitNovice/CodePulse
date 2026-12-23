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


import pytest
import yaml
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QPushButton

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
    from codepulse import config_trust

    project = tmp_path / "proj"
    path = write_config(project, [{"use": "deepseek", "api_key": "sk-test", "model": "deepseek-chat"}],
                        mcp_servers={"echo": {"command": "echo-server"}})
    # This fixture exercises editing an already configured connection.
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    config_trust.remember_sections(None, project, {}, data, {"providers"})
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
    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    assert window._settings_builder.show_named_category("models") is True
    state = dialog.web_bridge.build_initial_state()
    assert "providers" in state and len(state["providers"]) == 1
    dialog.done(QDialog.DialogCode.Rejected)


def test_settings_omits_the_duplicate_default_model_selector(qapp, window):
    """The composer selects models; settings only manages available connections."""
    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog.findChild(QComboBox, "settingsProvider") is None
    assert window.provider_menu.count() == 1
    assert not any('配置' in button.text() and '打开' in button.text()
                   for button in dialog.findChildren(QPushButton))
    dialog.done(QDialog.DialogCode.Rejected)


def test_saving_the_models_page_writes_and_reloads(qapp, window, tmp_path):
    import json

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    first = bridge._build_provider_groups()[0]
    res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": first["url"],
        "protocol": first["protocol"],
        "apiKey": "",
        "models": [{"id": "deepseek-reasoner"}],
    })))
    assert res["ok"] is True, res
    QApplication.processEvents()

    written = yaml.safe_load(project_config_path(window.project).read_text(encoding="utf-8"))
    assert written["providers"][0]["model"] == "deepseek-reasoner"
    assert window.providers[0].model == "deepseek-reasoner"
    assert "模型配置已写入" not in window.status.text()
    dialog.done(QDialog.DialogCode.Rejected)


def test_saving_models_keeps_other_top_level_sections(qapp, window):
    import json

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    first = bridge._build_provider_groups()[0]
    res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": first["url"],
        "protocol": first["protocol"],
        "apiKey": "",
        "models": [{"id": "deepseek-reasoner"}],
    })))
    assert res["ok"] is True, res
    QApplication.processEvents()

    written = yaml.safe_load(project_config_path(window.project).read_text(encoding="utf-8"))
    assert written["mcp_servers"] == {"echo": {"command": "echo-server"}}
    dialog.done(QDialog.DialogCode.Rejected)


def test_adding_a_provider_appends_to_the_file(qapp, window):
    import json

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": -1,
        "providerKey": "moonshot",
        "providerId": "moonshot",
        "displayName": "Moonshot",
        "url": "https://api.moonshot.cn/v1",
        "protocol": "openai-compat",
        "apiKey": "sk-moon-test-123456",
        "models": [{"id": "moonshot-v1-8k"}],
    })))
    assert res["ok"] is True, res
    QApplication.processEvents()

    user_written = yaml.safe_load(window.user_config_path.read_text(encoding="utf-8"))
    proj_written = yaml.safe_load(project_config_path(window.project).read_text(encoding="utf-8"))
    assert [p["model"] for p in user_written["providers"]] == ["moonshot-v1-8k"]
    assert [p["model"] for p in proj_written["providers"]] == ["deepseek-chat"]
    assert len(window.providers) == 2
    assert any(p.model == "moonshot-v1-8k" for p in window.providers)
    dialog.done(QDialog.DialogCode.Rejected)


def test_cancelling_leaves_the_file_and_runtime_untouched(qapp, window):
    before = project_config_path(window.project).read_text(encoding="utf-8")
    window._open_settings_now()
    dialog = window._settings_dialog
    dialog.done(QDialog.DialogCode.Rejected)
    QApplication.processEvents()

    assert project_config_path(window.project).read_text(encoding="utf-8") == before
    assert window.providers[0].model == "deepseek-chat"


def test_untouched_models_page_does_not_rewrite_the_file(qapp, window):
    """没动模型页时不该产生一次写盘（也就不会动用户的文件 mtime）。"""
    path = project_config_path(window.project)
    before = path.stat().st_mtime_ns
    window._open_settings_now()
    dialog = window._settings_dialog
    dialog.done(QDialog.DialogCode.Accepted)
    QApplication.processEvents()
    assert path.stat().st_mtime_ns == before


def test_active_model_selection_is_persisted(qapp, window):
    import json

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": -1,
        "providerKey": "moonshot",
        "providerId": "moonshot",
        "displayName": "Moonshot",
        "url": "https://api.moonshot.cn/v1",
        "protocol": "openai-compat",
        "apiKey": "sk-moon-test-123456",
        "models": [{"id": "moonshot-v1-8k"}],
    })))
    assert res["ok"] is True, res
    moonshot_idx = next(i for i, p in enumerate(window.providers) if p.model == "moonshot-v1-8k")
    window.provider_menu.setCurrentIndex(moonshot_idx)
    QApplication.processEvents()

    assert window.provider_index == moonshot_idx
    assert window.providers[window.provider_index].model == "moonshot-v1-8k"
    dialog.done(QDialog.DialogCode.Rejected)


def test_external_model_deletion_cannot_be_undone_by_stale_settings(qapp, window):
    window._open_settings_now()
    dialog = window._settings_dialog
    write_config(window.project, [{"use": "deepseek", "api_key": "sk-test",
                                   "model": "deepseek-reasoner"}])
    window._reload_model_config()
    QApplication.processEvents()

    assert [item.model for item in window.providers] == ['deepseek-reasoner']
    groups = dialog.web_bridge._build_provider_groups()
    assert [m for g in groups for m in g["models"]] == ['deepseek-reasoner']
    assert [item['model'] for item in yaml.safe_load(
        project_config_path(window.project).read_text(encoding='utf-8'))['providers']] == ['deepseek-reasoner']
    dialog.done(QDialog.DialogCode.Rejected)
