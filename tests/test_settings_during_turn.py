"""Preferences remain usable while the chat receives and finishes a reply."""
import time

from PySide6.QtGui import QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit, QListWidget, QSpinBox
import pytest

from codepulse.agent import Agent, Event
from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.config import load, project_config_path
from codepulse.desktop.desktop_events import Finished, ModelEvent
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry
from test_desktop_model_settings import qapp, window  # noqa: F401


def start_turn(window, monkeypatch):
    # Exercise normal turn startup, but keep network execution out of UI tests.
    monkeypatch.setattr(window, "_run_turn", lambda: None)
    window._begin_turn("写一个页面")
    assert window.busy
    return window.transcript.current


def drain(window):
    window._drain()
    row = window.transcript.current
    deadline = time.monotonic() + 2
    while row.stream.pending() and time.monotonic() < deadline:
        QTest.qWait(10)
    QApplication.processEvents()


@pytest.mark.parametrize("entry", ["sidebar", "shortcut", "menu"])
def test_every_settings_entry_works_without_stopping_the_turn(window, monkeypatch, entry):
    reply = start_turn(window, monkeypatch)
    if entry == "sidebar":
        # 侧栏底部是账号胶囊，「设置」是账号面板里的一项（原来那行「设置」已并入面板）。
        chip = window.sidebar_navigation.account_chip
        chip.click()
        QApplication.processEvents()
        chip.popup.rows["设置"].click()
    elif entry == "shortcut":
        shortcut = next(item for item in window.findChildren(QShortcut) if item.key().toString() == "Ctrl+,")
        shortcut.activated.emit()
    else:
        action = next(item for item in window.window_bar.file_menu.actions() if item.text().startswith("设置"))
        action.trigger()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None and dialog.isWindow() and dialog.isVisible()
    assert window.main_stack.currentWidget() is window.chat_panel
    assert window.busy and window.transcript.current is reply
    assert not window._cancel_requested.is_set()
    # 运行中可以换模型（只对下一轮生效），所以选择器保持可点。
    assert window.provider_menu.isEnabled()
    window.open_settings()
    QApplication.processEvents()
    assert window._settings_dialog is None and window.busy
    assert window.main_stack.currentWidget() is window.chat_panel


def test_reply_keeps_streaming_under_settings_and_is_complete_on_return(window, monkeypatch):
    reply = start_turn(window, monkeypatch)
    window.messages.put(ModelEvent(Event(text="第一段回答。\n\n")))
    drain(window)
    window.open_settings()
    QApplication.processEvents()
    dialog = window._settings_dialog
    window.messages.put(ModelEvent(Event(text="第二段继续到达。")))
    drain(window)
    assert window._settings_dialog is dialog and dialog.isVisible()
    assert window.main_stack.currentWidget() is window.chat_panel
    assert window.transcript.current is reply and window.busy
    dialog.reject()
    window.messages.put(ModelEvent(Event(text="最终回复。")))
    window.conversation.add_assistant("第一段回答。\n\n第二段继续到达。最终回复。")
    window.messages.put(Finished())
    drain(window)
    assert not window.busy
    assert reply.body.toPlainText().strip() == "第一段回答。\n第二段继续到达。最终回复。"
    assert window.main_stack.currentWidget() is window.chat_panel
    assert not window._cancel_requested.is_set()


def test_reply_completion_keeps_settings_open_and_preserves_editor_focus(window, monkeypatch):
    start_turn(window, monkeypatch)
    window.open_settings()
    QApplication.processEvents()
    dialog = window._settings_dialog
    search = dialog.findChild(QLineEdit, "settingsSearch")
    search.setText("模型")
    search.setFocus()
    focus_calls = []
    monkeypatch.setattr(window.input, "setFocus", lambda *_: focus_calls.append("chat-input"))
    window.messages.put(ModelEvent(Event(text="完成。")))
    window.conversation.add_assistant("完成。")
    window.messages.put(Finished())
    drain(window)
    assert not window.busy and not focus_calls
    assert window._settings_dialog is dialog and dialog.isVisible()
    assert window.main_stack.currentWidget() is window.chat_panel
    assert search.text() == "模型"
    dialog.reject()


def test_prompt_gate_or_background_continuation_does_not_replace_settings(window):
    window.busy = True
    window.open_settings()
    QApplication.processEvents()
    dialog = window._settings_dialog
    window._set_chat_mode(True)
    assert window.showing_chat
    assert window._settings_dialog is dialog and dialog.isVisible()
    assert window.main_stack.currentWidget() is window.chat_panel
    dialog.reject()
    assert window.main_stack.currentWidget() is window.chat_panel
    window.busy = False


def test_runtime_preferences_save_for_later_turn_without_replacing_active_agent(window, monkeypatch):
    start_turn(window, monkeypatch)
    selected = window.providers[window.provider_index]
    class Provider:
        name, model, api_key = selected.name, selected.model, selected.api_key
    provider = Provider()
    registry = new_default_registry(window.project)
    registry.disable("run")
    permission = PermissionEngine(window.project, "default", user_dir=window.project / "test-home")
    agent = Agent(provider, registry, permission_engine=permission, max_iterations=10)
    window.agent, window.live_provider, window.live_registry, window.live_permission = agent, provider, registry, permission
    window.open_settings()
    QApplication.processEvents()
    dialog = window._settings_dialog
    dialog.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('models'))
    page = window._settings_builder._models_page
    page._edit(0)
    page._editor._api_key.setText("next-turn-key")
    # 模型连接沿用现有表单的显式保存；其它通用设置仍然即时保存。
    page._editor_dialog._save_button.click()
    mode = dialog.findChild(QComboBox, "settingsPermission")
    mode.setCurrentIndex(mode.findData("bypassPermissions"))
    assert dialog.findChild(QSpinBox, "settingsMaxIterations") is None
    dialog.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('tools'))
    dialog.findChild(SettingsSwitch, "settingsTool_run").setChecked(True)
    assert load(project_config_path(window.project)).providers[0].api_key == "next-turn-key"
    assert window.providers[0].api_key == "next-turn-key"
    assert window.permission_mode == "bypassPermissions" and window.max_iterations == 200
    assert "run" in window.enabled_tools
    assert window.agent is agent and agent.provider is provider and agent.registry is registry
    assert provider.api_key == selected.api_key and agent.max_iterations == 10
    assert permission.mode == "default" and registry.get("run") is None
    assert window.busy and not window._cancel_requested.is_set()
    assert window.provider_menu.isEnabled()
    dialog.reject()
