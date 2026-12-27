"""Settings retain program-managed policy while exposing user options via SettingsWebBridge."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from codepulse.compact.manager import auto_compact_enabled
from codepulse.config import user_config_path
from codepulse.memory.manager import MemoryManager
from codepulse.permission.os_sandbox import sandbox_enabled, set_os_sandbox_enabled
from codepulse.permission.persist import list_user_rules, local_directories, persist_local_directory
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS
from test_desktop_redesign import app, settle, window  # noqa: F401


def _open_bridge(window):
    window._open_settings_now()
    settle(window)
    page = window._settings_dialog
    assert page is not None
    return page, page.web_bridge


def test_split_categories_and_expanded_appearance_options_preserve_exact_values(window):
    window._apply_settings(replace(window.preferences, scrollbar_width=15, glass_opacity=47))
    page, bridge = _open_bridge(window)
    state = bridge.build_initial_state()
    assert state["glassOpacity"] == 47
    assert state["scrollbarWidth"] == 15

    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({"fontSize": 18})))
    assert ack["ok"] is True
    settle(window)
    assert window.preferences.max_iterations == MAX_AGENT_ITERATIONS
    assert window.preferences.scrollbar_width == 15
    assert window.preferences.glass_opacity == 47

    ack2 = json.loads(bridge.savePreferencesWithAck(json.dumps({"glassOpacity": 60})))
    assert ack2["ok"] is True
    settle(window)
    assert window.preferences.glass_opacity == 60
    assert window.preferences.scrollbar_width == 15
    page.reject()


def test_iteration_limit_stays_program_managed(window):
    """执行轮次上限不再提供设置项：UI 不暴露控件，也不跟随旧配置里的值。"""
    window._apply_settings(replace(window.preferences, max_iterations=17))
    page, bridge = _open_bridge(window)
    state = bridge.build_initial_state()
    assert "maxIterations" not in state and "max_iterations" not in state
    assert window.preferences.max_iterations == MAX_AGENT_ITERATIONS
    assert MAX_AGENT_ITERATIONS >= 100
    page.reject()


def test_size_dropdown_follows_into_input_and_persists(window):
    message = window._start_message("assistant", "会话内容。")
    window.input.setPlainText("输入框内容")
    page, bridge = _open_bridge(window)
    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({"fontSize": 18})))
    assert ack["ok"] is True
    settle(window)
    assert message.body.font().pixelSize() == 18
    assert window.input.font().pixelSize() == 18
    assert window.preferences.chat_font_size == 18
    page.reject()

    page2, bridge2 = _open_bridge(window)
    assert bridge2.build_initial_state()["fontSize"] == 18
    page2.reject()


def test_independent_ui_reading_and_code_sizes_round_trip(window):
    from codepulse.desktop.theme import desktop_typography as typography

    page, bridge = _open_bridge(window)
    ws = window.file_workspace
    message = window._start_message("assistant", "正文 60 FPS")
    try:
        for reading, ui, code in [(18, 13, 17), (16, 13, 11), (16, 18, 11), (14, 0, 13)]:
            data = {"fontSize": reading, "uiFontSize": ui, "codeSize": code}
            assert json.loads(bridge.savePreferencesWithAck(json.dumps(data)))["ok"]
            settle(window)
            assert bridge.build_initial_state()["uiFontSize"] == ui
            assert window.preferences.ui_font_size == ui
            assert int(window._settings.value("preferences/ui_font_size")) == ui
            assert typography.ui_px(14) == (ui or reading)
            assert window.input.font().pixelSize() == reading
            assert message.body.font().pixelSize() == reading
            assert ws.document_text.font().pixelSize() == reading
            for editor in (ws.text, ws.diff, ws.terminal_page.output):
                editor.ensurePolished()
                assert editor.document().defaultFont().pixelSize() == code
    finally:
        page.reject()


def test_expanded_general_and_permission_controls_drive_runtime_behavior(window):
    page, bridge = _open_bridge(window)

    # 1. 发送快捷键切换：Ctrl+Enter 模式下普通 Enter 换行，Ctrl+Enter 触发发送。
    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({"sendKey": "ctrl_enter"})))
    assert ack["ok"] is True
    settle(window)
    assert window.preferences.send_shortcut == "ctrl_enter"
    assert window.input.send_shortcut == "ctrl_enter"
    submitted = []
    window.input.submitted.connect(lambda: submitted.append(True))
    window.input.setPlainText("hello")
    QApplication.sendEvent(
        window.input,
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier),
    )
    assert not submitted and "\n" in window.input.toPlainText()
    QApplication.sendEvent(
        window.input,
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier),
    )
    assert submitted == [True]

    # 2. 默认能力模式、后台完成提醒、默认展开过程详情与完全访问确认开关落盘并同步。
    ack2 = json.loads(bridge.savePreferencesWithAck(json.dumps({
        "capabilityMode": "thorough",
        "notify": False,
        "expand": True,
        "confirmFull": False,
    })))
    assert ack2["ok"] is True
    settle(window)
    assert window.preferences.capability_mode == "thorough"
    assert window.capability_mode == "thorough"
    assert window.notify_on_complete is False
    assert window.expand_activity_details is True
    assert window.confirm_full_access is False
    page.reject()


def test_expanded_workspace_memory_appearance_and_tools_controls_wire_real_behavior(window):
    page, bridge = _open_bridge(window)

    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({
        "shell": "powershell",
        "autoMemory": False,
        "enabledTools": sorted(set(window.enabled_tools) - {"git_status"}),
    })))
    assert ack["ok"] is True
    settle(window)
    assert window.preferences.terminal_shell == "powershell"
    assert window.preferences.auto_memory_enabled is False
    assert "git_status" not in window.preferences.enabled_tools

    reset_tools = json.loads(bridge.resetToolsDefaults())
    assert reset_tools["ok"] is True
    settle(window)
    assert "git_status" in window.preferences.enabled_tools
    page.reject()


def test_mature_agent_settings_controls_wire_real_runtime(window, monkeypatch):
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    page, bridge = _open_bridge(window)
    try:
        # 1. 防休眠 + 网络代理配置与清除
        ack = json.loads(bridge.savePreferencesWithAck(json.dumps({
            "nosleep": True,
            "proxy": "http://127.0.0.1:7890",
        })))
        assert ack["ok"] is True
        settle(window)
        assert window.preferences.prevent_sleep_during_turn is True
        assert window.preferences.proxy_url == "http://127.0.0.1:7890"
        assert os.environ.get("HTTPS_PROXY") == "http://127.0.0.1:7890"

        ack_clear = json.loads(bridge.savePreferencesWithAck(json.dumps({"proxy": ""})))
        assert ack_clear["ok"] is True
        assert window.preferences.proxy_url == ""

        # 2. 自定义指令与长期记忆管理
        mgr = getattr(window, "memory_manager", None) or MemoryManager(window.project)
        mgr.apply([{
            "action": "create",
            "level": "project",
            "slug": "note_test",
            "name": "测试约定",
            "description": "只改设置不改路由",
            "type": "project",
            "body": "保持最小改动。",
        }])
        assert any(m.path.name == "project_note_test.md" for m in mgr.load_all())
        extra_dir = Path(window.project) / "extra_trusted_dir"
        extra_dir.mkdir(exist_ok=True)
        persist_local_directory(window.project, str(extra_dir))

        ack_inst = json.loads(bridge.savePreferencesWithAck(json.dumps({
            "customInstructions": "请始终先运行 pytest 验证改动。",
        })))
        assert ack_inst["ok"] is True
        assert window.preferences.custom_instructions == "请始终先运行 pytest 验证改动。"
        prompt = window._agent_system_prompt(window.providers[window.provider_index])
        assert "请始终先运行 pytest 验证改动。" in prompt

        # 3. 权限与安全：OS 沙箱、规则与受信任目录
        confirmations = []

        def confirm(parent, *, full_access, disable_sandbox):
            confirmations.append((full_access, disable_sandbox))
            return len(confirmations) == 2

        monkeypatch.setattr("codepulse.desktop.chat.desktop_full_access.confirm_access_change", confirm)
        denied = json.loads(bridge.savePreferencesWithAck(json.dumps({"sandbox": False})))
        assert denied["ok"] is False
        assert window.preferences.os_sandbox_enabled is True
        assert sandbox_enabled() is True
        ack_sb = json.loads(bridge.savePreferencesWithAck(json.dumps({"sandbox": False})))
        assert confirmations == [(False, True), (False, True)]
        assert ack_sb["ok"] is True
        assert window.preferences.os_sandbox_enabled is False
        assert sandbox_enabled() is False

        added = json.loads(bridge.addPolicyRule("allow", "run", "pytest *"))
        assert added["ok"] is True
        data_dir = user_config_path(getattr(window, "user_config_path", None)).parent
        assert {"rule": "run(pytest *)", "effect": "allow"} in list_user_rules(data_dir)
        removed = json.loads(bridge.removePolicyRule("run(pytest *)", "allow"))
        assert removed["ok"] is True
        assert not list_user_rules(data_dir)

        rm_dir = json.loads(bridge.removeTrustDir(str(extra_dir)))
        assert rm_dir["ok"] is True
        assert not local_directories(window.project)

        # 4. 自动压缩上下文开关
        ack_cmp = json.loads(bridge.savePreferencesWithAck(json.dumps({"autoCompact": False})))
        assert ack_cmp["ok"] is True
        assert window.preferences.auto_compact_enabled is False
        assert auto_compact_enabled() is False
    finally:
        set_os_sandbox_enabled(None)
        bridge.savePreferencesWithAck(json.dumps({"autoCompact": True}))
        assert auto_compact_enabled() is True
        page.reject()
