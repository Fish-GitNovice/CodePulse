"""Tests for the WebEngine-hosted HTML settings window and QWebChannel bridge."""
from __future__ import annotations

from pathlib import Path
import json
import re

import pytest
from PySide6.QtCore import QEventLoop, QPoint, QTimer
from PySide6.QtWidgets import QApplication

from codepulse.desktop.settings.desktop_settings_web import (
    render_settings_html,
    web_settings_available,
)
from codepulse.preferences import Preferences
from test_desktop_model_settings import qapp, window  # noqa: F401


@pytest.fixture(autouse=True)
def _isolate_automation(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEPULSE_AUTOMATION_HOME", str(tmp_path / "automation"))


def _wait_web_ready(view, *, timeout_ms: int = 12000):
    """Wait until QWebEngineView finishes loading and QWebChannel connects."""
    done = {"loaded": False, "ready": False}
    loop = QEventLoop()

    def _on_load(ok: bool):
        done["loaded"] = bool(ok)
        _poll_bridge()

    def _poll_bridge():
        if not done["loaded"]:
            return

        def _cb(val):
            if val:
                done["ready"] = True
                if loop.isRunning():
                    loop.quit()
            elif loop.isRunning():
                QTimer.singleShot(40, _poll_bridge)

        view.page().runJavaScript("Boolean(typeof cpBridge !== 'undefined' && cpBridge)", _cb)

    view.loadFinished.connect(_on_load)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(timeout_ms)
    # In case loadFinished already fired
    QTimer.singleShot(100, lambda: (done.__setitem__("loaded", True), _poll_bridge()) if view.url().isValid() else None)
    loop.exec()
    timer.stop()
    return done["loaded"], done["ready"]


def _run_js(view, script: str, *, timeout_ms: int = 5000):
    box = {"done": False, "val": None}
    loop = QEventLoop()

    def _cb(result):
        box["val"] = result
        box["done"] = True
        if loop.isRunning():
            loop.quit()

    view.page().runJavaScript(script, _cb)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(timeout_ms)
    loop.exec()
    timer.stop()
    return box["val"]


def test_render_settings_html_injects_embedded_state_and_escapes_script_tags():
    state = {
        "theme": "dark",
        "proxy": "http://127.0.0.1:7890</script><script>alert(1)</script>",
        "providers": [],
        "mcp": [],
    }
    html = render_settings_html(state, "dark")
    assert 'data-theme="dark" data-embedded="1"' in html
    assert 'qrc:///qtwebchannel/qwebchannel.js' in html
    assert "window.__CP_INITIAL_STATE__ =" in html
    assert "</script><script>alert(1)" not in html
    assert r"<\/script>" in html
    nonce, = set(re.findall(r'<script nonce="([^"]+)"', html))
    assert html.count(f'nonce="{nonce}"') == 3
    assert f"script-src 'nonce-{nonce}'" in html
    assert nonce not in render_settings_html(state, "dark")


def test_web_settings_bridge_persists_all_core_categories(window, tmp_path, monkeypatch):
    monkeypatch.setattr("codepulse.desktop.settings.desktop_settings_web._confirm_settings_access", lambda *_: True)
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    bridge = dialog.web_bridge
    assert bridge is not None

    # 1. Preferences: general + appearance + permissions + system
    payload = {
        "queue": "queue",
        "sendKey": "ctrl_enter",
        "notify": False,
        "nosleep": True,
        "theme": "dark",
        "font": "Microsoft YaHei UI",
        "fontSize": 17,
        "codeSize": 15,
        "usage": False,
        "thinking": False,
        "expand": True,
        "perm": "bypassPermissions",
        "confirmFull": False,
        "sandbox": False,
        "shell": "powershell",
        "proxy": "http://127.0.0.1:7890",
    }
    original = window.preferences
    def confirm(_parent, **changes):
        assert changes["full_access"]
        assert changes["disable_sandbox"] == original.os_sandbox_enabled
        return False

    gate = "codepulse.desktop.chat.desktop_full_access.confirm_access_change"
    monkeypatch.setattr(gate, confirm)
    assert not json.loads(bridge.savePreferencesWithAck(json.dumps(payload)))["ok"]
    assert window.preferences == original
    monkeypatch.setattr(gate, lambda *_a, **_kw: True)
    bridge.savePreferences(json.dumps(payload))
    QApplication.processEvents()
    prefs = window.preferences
    assert prefs.queue_send_mode == "queue"
    assert prefs.send_shortcut == "ctrl_enter"
    assert prefs.notify_on_complete is False
    assert prefs.prevent_sleep_during_turn is True
    assert prefs.theme == "dark"
    assert prefs.chat_font_family == "Microsoft YaHei UI"
    assert prefs.chat_font_size == 17
    assert prefs.code_font_size == 15
    assert prefs.show_usage is False
    assert prefs.show_thinking is False
    assert prefs.expand_activity_details is True
    assert prefs.permission_mode == "bypassPermissions"
    assert prefs.confirm_full_access is False
    assert prefs.os_sandbox_enabled is False
    assert prefs.terminal_shell == "powershell"
    assert prefs.proxy_url == "http://127.0.0.1:7890"

    # 2. Shortcuts persistence in QSettings
    custom_shortcuts = [
        {"group": "常用操作", "id": "newChat", "label": "新建对话", "keys": ["Ctrl", "Shift", "N"]},
    ]
    bridge.saveShortcuts(json.dumps(custom_shortcuts))
    reloaded = bridge._load_shortcuts()
    assert next(s for s in reloaded if s["id"] == "newChat")["keys"] == ["Ctrl", "Shift", "N"]

    # 3. Providers: add, edit (preserving key), delete
    add_res = json.loads(bridge.saveProvider(json.dumps({
        "index": -1,
        "name": "TestGateway",
        "url": "https://api.example.com/v1",
        "apiKey": "sk-secret-key-9999",
        "customModels": ["demo-model-a", "demo-model-b"],
    })))
    assert add_res["ok"] is True
    added_idx = next(i for i, p in enumerate(add_res["providers"]) if p["name"] == "TestGateway")
    assert add_res["providers"][added_idx]["models"] == ["demo-model-a", "demo-model-b"]
    assert "9999" in add_res["providers"][added_idx]["apiKey"]

    edit_res = json.loads(bridge.saveProvider(json.dumps({
        "index": added_idx,
        "name": "TestGatewayRenamed",
        "url": "https://api.example.com/v2",
        "apiKey": add_res["providers"][added_idx]["apiKey"],  # masked -> must preserve real key
        "customModels": ["demo-model-a"],
    })))
    assert edit_res["ok"] is True
    saved_cfg = next(c for c in window.providers if c.display_name == "TestGatewayRenamed")
    assert saved_cfg.api_key == "sk-secret-key-9999"
    assert saved_cfg.base_url == "https://api.example.com/v2"

    del_res = json.loads(bridge.deleteProvider(added_idx))
    assert del_res["ok"] is True
    assert all(p["name"] != "TestGatewayRenamed" for p in del_res["providers"])

    # 4. MCP: upsert, toggle, remove
    upsert_res = json.loads(bridge.upsertMcp(json.dumps({
        "oldName": "",
        "oldOrigin": "user",
        "name": "demo_mcp",
        "kind": "http",
        "endpoint": "https://mcp.example.com/endpoint",
        "kv": "Authorization=Bearer test123",
    })))
    assert upsert_res["ok"] is True
    assert any(m["name"] == "demo_mcp" and m["enabled"] for m in upsert_res["mcp"])

    toggle_res = json.loads(bridge.toggleMcp("demo_mcp", "user", False))
    assert toggle_res["ok"] is True
    assert any(m["name"] == "demo_mcp" and not m["enabled"] for m in toggle_res["mcp"])

    remove_res = json.loads(bridge.removeMcp("demo_mcp", "user"))
    assert remove_res["ok"] is True
    assert all(m["name"] != "demo_mcp" for m in remove_res["mcp"])

    # 5. Trusted directories
    extra_dir = str((tmp_path / "shared-libs").resolve())
    (tmp_path / "shared-libs").mkdir()
    dir_add = json.loads(bridge.addTrustDir(extra_dir))
    assert dir_add["ok"] is True
    assert any(Path(d).resolve() == Path(extra_dir) for d in dir_add["trustDirs"])
    assert bridge._allowed_settings_path(extra_dir) == Path(extra_dir)
    config_path = str(window._model_config_path())
    assert bridge._allowed_settings_path(config_path) == Path(config_path).resolve()
    for denied in [str(tmp_path), "relative", extra_dir + "/../shared-libs", "//server/share", r"\\host\path"]:
        with pytest.raises(ValueError):
            bridge._allowed_settings_path(denied)

    dir_del = json.loads(bridge.removeTrustDir(extra_dir))
    assert dir_del["ok"] is True
    assert all(Path(d).resolve() != Path(extra_dir) for d in dir_del["trustDirs"])
    with pytest.raises(ValueError):
        bridge._allowed_settings_path(extra_dir)

    # 6. Reset preferences keeps providers intact
    before_providers = len(window.providers)
    reset_res = json.loads(bridge.resetPreferences())
    assert reset_res["ok"] is True
    assert window.preferences.send_shortcut == Preferences().send_shortcut
    assert window.preferences.proxy_url == ""
    assert len(window.providers) == before_providers

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_web_settings_dom_interaction_updates_real_preferences(window):
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True
    assert ready is True
    assert _run_js(view, """(() => {
      const node = document.createElement('script');
      node.textContent = 'window.unapprovedSettingsScript = true';
      document.body.appendChild(node);
      return window.unapprovedSettingsScript !== true;
    })()""") is True

    # Verify all 10 nav categories rendered in DOM (including memory, tools & account)
    nav_labels = json.loads(
        _run_js(view, "JSON.stringify([...document.querySelectorAll('.nav-item .nav-label')].map(el => el.textContent))")
    )
    assert nav_labels == ["通用", "外观", "快捷键", "规则与记忆", "模型与服务", "工具", "MCP 服务", "权限与安全", "终端与网络", "账号与资料"]

    # Click "排队发送" inside the real HTML DOM and verify Python Preferences updated
    _run_js(view, "document.querySelector('#queueSeg button[data-v=\"queue\"]').click(); true")
    QApplication.processEvents()
    # Allow WebChannel async roundtrip
    loop = QEventLoop()
    QTimer.singleShot(150, loop.quit)
    loop.exec()
    assert window.preferences.queue_send_mode == "queue"

    # Programmatic category switch from Python updates active page in HTML
    assert window._settings_builder.show_named_category("mcp") is True
    loop = QEventLoop()
    QTimer.singleShot(120, loop.quit)
    loop.exec()
    active_cat = _run_js(view, "document.querySelector('.page.on')?.dataset.cat")
    assert active_cat == "mcp"

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_appearance_font_preview_and_ui_size_combo(window):
    window._open_settings_now()
    dialog = window._settings_dialog
    try:
        view = dialog.web_view
        assert _wait_web_ready(view) == (True, True)
        assert window._settings_builder.show_named_category("appearance")
        loop = QEventLoop()
        QTimer.singleShot(160, loop.quit)
        loop.exec()
        result = _run_js(view, """(() => {
            const preview = getComputedStyle(document.querySelector('.typo-prose'));
            const code = getComputedStyle(document.querySelector('.typo-code-box'));
            document.querySelector('#uiFontSizeCombo').click();
            document.querySelector('.combo-popup .opt[data-v="13"]').click();
            return JSON.stringify([parseFloat(preview.lineHeight) / parseFloat(preview.fontSize),
                                   code.fontFamily, S.uiFontSize]);
        })()""")
        line_height, mono, ui = json.loads(result)
        assert line_height == pytest.approx(1.45, abs=.01)
        assert 'Google Sans Code' in mono
        assert ui == 13
        QTimer.singleShot(450, loop.quit)
        loop.exec()
        assert window.preferences.ui_font_size == 13
    finally:
        dialog.reject()


def test_native_provider_editor_dialog_adds_and_edits_providers(window):
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    # Open native ProviderEditorPanel in "add" mode
    bridge._open_native_provider_editor(-1)
    QApplication.processEvents()
    editor_dlg = bridge._provider_dialog
    assert editor_dlg is not None and editor_dlg.isVisible()

    from codepulse.desktop.settings.desktop_provider_editor import ProviderEditorPanel

    panel = editor_dlg.findChild(ProviderEditorPanel)
    assert panel is not None
    # Switch to custom relay API mode, pick Anthropic protocol, fill endpoint/key/model, and save
    panel.set_mode("custom")
    ed = panel.editor
    ed._display_name.setText("RelayAnthropic")
    ed._base_url.setText("https://relay.example.com")
    ed._protocol.setCurrentIndex(ed._protocol.findData("anthropic"))
    ed._api_key.setText("sk-ant-relay-test-9999")
    ed._model.setCurrentText("claude-sonnet-4-6")
    ed._add_model()
    panel._save_button.click()
    QApplication.processEvents()

    saved = next((c for c in window.providers if c.display_name == "RelayAnthropic"), None)
    assert saved is not None
    assert saved.protocol == "anthropic"
    assert saved.base_url == "https://relay.example.com"
    assert saved.model == "claude-sonnet-4-6"
    assert bridge._provider_dialog is None

    # Re-open in "edit" mode and verify existing values load properly
    groups = bridge._build_provider_groups()
    edit_idx = next(i for i, g in enumerate(groups) if g["name"] == "RelayAnthropic")
    bridge._open_native_provider_editor(edit_idx)
    QApplication.processEvents()
    edit_dlg = bridge._provider_dialog
    assert edit_dlg is not None and edit_dlg.isVisible()
    edit_panel = edit_dlg.findChild(ProviderEditorPanel)
    assert edit_panel is not None
    assert edit_panel.editor._base_url.text() == "https://relay.example.com"
    assert edit_panel.editor._protocol.currentData() == "anthropic"
    edit_dlg.reject()
    QApplication.processEvents()

    dialog.reject()
    QApplication.processEvents()


def test_html_provider_editor_full_save_and_catalog_metadata(window):
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    state = bridge.build_initial_state()
    catalog = state["providerCatalog"]
    assert len(catalog["groups"]) >= 2
    all_keys = [it["key"] for g in catalog["groups"] for it in g["items"]]
    assert "deepseek" in all_keys
    assert "openai" in all_keys
    assert "anthropic" in all_keys

    meta = json.loads(bridge.resolveModelMeta("deepseek", "openai-compat", "deepseek-flash"))
    assert meta["id"] == "deepseek-flash"
    assert meta["thinking"] is True
    assert meta["vision"] is True
    assert meta["contextWindow"] == "1000000"

    # Save a custom Anthropic relay with per-model context/output/vision overrides + reasoning efforts
    res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": -1,
        "providerKey": "",
        "providerId": "my-relay",
        "displayName": "我的中转站",
        "url": "https://relay.example.com/v1/messages",
        "protocol": "anthropic",
        "apiKey": "sk-relay-secret-8888",
        "useCustomProtocol": False,
        "capabilityOverrides": {"tool_use": True, "vision": True, "thinking": True},
        "reasoningEfforts": ["low", "high"],
        "advancedChanged": True,
        "models": [
            {
                "id": "claude-custom-alias",
                "label": "Claude 定制版",
                "contextWindow": "262144",
                "contextWindowModified": True,
                "maxOutputTokens": "32768",
                "maxOutputTokensModified": True,
                "vision": True,
                "visionModified": True,
                "thinking": True,
                "thinkingModified": True,
            },
        ],
    })))
    assert res["ok"] is True
    saved = next((c for c in window.providers if c.connection_id == "my-relay"), None)
    assert saved is not None
    assert saved.display_name == "我的中转站"
    assert saved.protocol == "anthropic"
    assert saved.model == "claude-custom-alias"
    assert saved.model_label == "Claude 定制版"
    assert saved.context_window == 262144
    assert saved.max_output_tokens == 32768
    assert "vision" in saved.capabilities and "thinking" in saved.capabilities
    assert tuple(saved.reasoning_efforts) == ("low", "high")

    # Per-model reasoningDialect & reasoningEfforts fallback on a preset provider
    model_fb = json.loads(bridge.saveProviderFull(json.dumps({
        "index": -1,
        "providerKey": "dashscope",
        "providerId": "dashscope-custom",
        "displayName": "DashScope Custom",
        "url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "protocol": "openai-compat",
        "apiKey": "sk-test-valid-123456",
        "models": [
            {
                "id": "unrecognized-hybrid-v1",
                "thinking": True,
                "thinkingModified": True,
                "reasoningDialect": "budget",
                "reasoningDialectModified": True,
                "reasoningEfforts": ["low", "high", "max"],
                "reasoningEffortsModified": True,
            },
        ],
    })))
    assert model_fb["ok"] is True
    saved_fb = next((c for c in window.providers if c.model == "unrecognized-hybrid-v1"), None)
    assert saved_fb is not None
    assert saved_fb.reasoning_dialect == "budget"
    assert tuple(saved_fb.reasoning_efforts) == ("low", "high", "max")

    # Verify max_output_tokens > context_window is rejected
    bad = json.loads(bridge.saveProviderFull(json.dumps({
        "index": -1,
        "providerKey": "",
        "providerId": "bad-cap",
        "displayName": "BadCap",
        "url": "https://relay2.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": "sk-test-valid-123456",
        "models": [
            {
                "id": "m1",
                "contextWindow": "8192",
                "contextWindowModified": True,
                "maxOutputTokens": "16384",
                "maxOutputTokensModified": True,
            },
        ],
    })))
    assert bad["ok"] is False
    assert "输出上限" in bad["error"]

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_html_provider_editor_dom_workflow(window):
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True
    assert ready is True

    # Navigate to 模型与服务 and click "+ 添加模型提供商"
    assert window._settings_builder.show_named_category("models") is True
    loop = QEventLoop()
    QTimer.singleShot(120, loop.quit)
    loop.exec()

    _run_js(view, "document.querySelector('[data-act=\"providerAdd\"]').click(); true")
    QApplication.processEvents()

    info = json.loads(_run_js(view, """JSON.stringify((() => {
      const dlg = document.querySelector('#dlgLayer .dlg-pe');
      if (!dlg) return { opened: false };
      const tabs = [...dlg.querySelectorAll('.pe-tabs button')].map(b => b.textContent.trim());
      const presetText = dlg.querySelector('#pePresetBtn')?.textContent.trim() || '';
      const hasFetch = !!dlg.querySelector('#peFetchBtn');
      const hasCustomToggle = !!dlg.querySelector('#peCustomToggle');
      return { opened: true, tabs, presetText, hasFetch, hasCustomToggle };
    })())"""))
    assert info["opened"] is True
    assert info["tabs"] == ["第三方模型提供商", "自定义模型 API"]
    assert info["hasFetch"] is True
    assert info["hasCustomToggle"] is True

    # Add a model in preset mode, expand its card, verify token chips & checkboxes
    card_info = json.loads(_run_js(view, """JSON.stringify((() => {
      const inp = document.querySelector('#peModelInput');
      inp.value = 'deepseek-flash';
      document.querySelector('#peAddModelBtn').click();
      const exp = document.querySelector('[data-m-exp="0"]');
      if (exp) exp.click();
      const chips = [...document.querySelectorAll('.pe-chip')].map(c => c.textContent.trim());
      const checks = document.querySelectorAll('.pe-model-detail input[type="checkbox"]').length;
      return { chips, checks };
    })())"""))
    assert "32.8K" in card_info["chips"]
    assert "131.1K" in card_info["chips"]
    assert "1M" in card_info["chips"]
    assert "512K" in card_info["chips"]
    assert "8.2K" in card_info["chips"]
    assert card_info["checks"] == 2

    # Expanding "自定义设置" in preset mode exposes display name input
    preset_custom_info = json.loads(_run_js(view, """JSON.stringify((() => {
      document.querySelector('#peCustomToggle').click();
      const nameEl = document.querySelector('#peNameInput');
      if (nameEl) {
        nameEl.value = '百炼';
        nameEl.dispatchEvent(new Event('input', { bubbles: true }));
      }
      return {
        hasName: !!nameEl,
        hasUrl: !!document.querySelector('#peUrlInput'),
        nameVal: document.querySelector('#peNameInput')?.value || '',
      };
    })())"""))
    assert preset_custom_info == {"hasName": True, "hasUrl": True, "nameVal": "百炼"}

    # Switch to "自定义模型 API" tab and verify protocol selector & advanced section
    custom_info = json.loads(_run_js(view, """JSON.stringify((() => {
      document.querySelector('[data-pe-mode="custom"]').click();
      return {
        hasProto: !!document.querySelector('#peProtocolCombo'),
        hasAdv: !!document.querySelector('.pe-adv'),
        hasPid: !!document.querySelector('#peIdInput'),
        hasName: !!document.querySelector('#peNameInput'),
        hasUrl: !!document.querySelector('#peUrlInput'),
      };
    })())"""))
    assert custom_info == {"hasProto": True, "hasAdv": True, "hasPid": True, "hasName": True, "hasUrl": True}

    dialog.reject()
    QApplication.processEvents()


def test_web_settings_window_uses_compact_floating_dimensions(window, monkeypatch):
    from PySide6.QtCore import QRect, QSize
    from codepulse.desktop.settings import desktop_settings_window
    from codepulse.glass import dialog as glass_dialog

    # Maximized wide desktop window (e.g. 2560x1600 @ 150% -> ~1707x1019):
    # width caps at PANEL_MAX_WIDTH (1024), height scales to 80% of host height.
    box = {"rect": QRect(window.pos(), QSize(1707, 1019))}
    area = lambda _dlg: box["rect"]
    monkeypatch.setattr(glass_dialog, "visible_dialog_area", area)
    monkeypatch.setattr(desktop_settings_window, "visible_dialog_area", area)

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    assert dialog.width() == desktop_settings_window.PANEL_MAX_WIDTH
    assert dialog.height() == round(1019 * desktop_settings_window.PANEL_HEIGHT_RATIO)
    assert box["rect"].contains(dialog.frameGeometry())

    # Restored medium window (~1269x844): both axes scale to ~80% and stay centered
    box["rect"] = QRect(window.pos(), QSize(1269, 844))
    dialog._fit_to_host(force=True)
    QApplication.processEvents()
    assert dialog.width() == round(1269 * desktop_settings_window.PANEL_WIDTH_RATIO)
    assert dialog.height() == round(844 * desktop_settings_window.PANEL_HEIGHT_RATIO)
    assert box["rect"].contains(dialog.frameGeometry())
    assert abs(dialog.frameGeometry().center().x() - box["rect"].center().x()) <= 2
    assert abs(dialog.frameGeometry().center().y() - box["rect"].center().y()) <= 2

    # Typical desktop window size shrinks both axes proportionally while leaving breathing room
    box["rect"] = QRect(window.pos(), QSize(1200, 760))
    dialog._fit_to_host(force=True)
    QApplication.processEvents()
    assert dialog.width() == round(1200 * desktop_settings_window.PANEL_WIDTH_RATIO)
    assert dialog.height() == round(760 * desktop_settings_window.PANEL_HEIGHT_RATIO)
    assert box["rect"].contains(dialog.frameGeometry())

    # Smaller host window shrinks both axes monotonically while staying above comfortable minimum
    box["rect"] = QRect(window.pos(), QSize(940, 640))
    dialog._fit_to_host(force=True)
    QApplication.processEvents()
    assert desktop_settings_window.PANEL_MIN_WIDTH <= dialog.width() < round(1200 * desktop_settings_window.PANEL_WIDTH_RATIO)
    assert desktop_settings_window.PANEL_MIN_HEIGHT <= dialog.height() < round(760 * desktop_settings_window.PANEL_HEIGHT_RATIO)
    assert box["rect"].contains(dialog.frameGeometry())

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_v13_layout_and_new_bridge_slots(window):
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True
    assert ready is True

    # 1. Verify v13 pure left-right split layout + live typography preview
    layout_info = json.loads(_run_js(view, """JSON.stringify({
      hasTitlebar: !!document.querySelector('#titlebar'),
      searchInSidebar: !!document.querySelector('#sidebar #searchWrap'),
      hasRightPaneClose: !!document.querySelector('#rightPane #btnClose'),
      hasTypoPreview: !!document.querySelector('.page[data-cat="appearance"] .typo-preview'),
    })"""))
    assert layout_info == {
        "hasTitlebar": False,
        "searchInSidebar": True,
        "hasRightPaneClose": True,
        "hasTypoPreview": True,
    }

    # 2. savePreferencesWithAck + noProxy persistence
    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({
        "queue": "queue",
        "noProxy": "localhost, 127.0.0.1, internal.corp",
    })))
    assert ack["ok"] is True
    assert window.preferences.queue_send_mode == "queue"
    assert bridge.build_initial_state()["noProxy"] == "localhost, 127.0.0.1, internal.corp"

    # 3. toggleProvider persists disabled/enabled state
    t_off = json.loads(bridge.toggleProvider(0, False))
    assert t_off["ok"] is True
    assert t_off["providers"][0]["enabled"] is False
    t_on = json.loads(bridge.toggleProvider(0, True))
    assert t_on["ok"] is True
    assert t_on["providers"][0]["enabled"] is True

    # 4. testComfyui rejects invalid address cleanly
    bad_comfy = json.loads(bridge.testComfyui("not a valid url :::"))
    assert bad_comfy["ok"] is False

    # 5. Neutral dark charcoal tokens (zero blue tint), transparent smooth WebEngine surface,
    #    full 4-group shortcuts list (29 rows), and header dragging moves window
    assert dialog.native_border is False
    assert dialog.property("_codepulseWebSurface") is True
    assert view.page().backgroundColor().alpha() == 0

    sc_info = json.loads(_run_js(view, """JSON.stringify({
      groups: [...document.querySelectorAll('.page[data-cat="shortcuts"] .sec-h')].map(el => el.textContent.trim()),
      totalRows: document.querySelectorAll('.page[data-cat="shortcuts"] .shortcut-row').length,
      customRows: document.querySelectorAll('.page[data-cat="shortcuts"] .keycap-btn').length,
    })"""))
    assert sc_info["groups"] == ["常用与导航", "聊天输入", "编辑操作", "内置浏览器"]
    assert sc_info["totalRows"] == 27
    assert sc_info["customRows"] == 8

    colors = json.loads(_run_js(view, """JSON.stringify({
      winBg: getComputedStyle(document.documentElement).getPropertyValue('--win-bg').trim(),
      winBorder: getComputedStyle(document.documentElement).getPropertyValue('--win-border').trim(),
      sidebarBg: getComputedStyle(document.documentElement).getPropertyValue('--sidebar-bg').trim(),
      panelBorderTop: getComputedStyle(document.getElementById('panel')).borderTopWidth,
      panelBorderColor: getComputedStyle(document.getElementById('panel')).borderTopColor,
      panelBgColor: getComputedStyle(document.getElementById('panel')).backgroundColor,
      panelAfterShadow: getComputedStyle(document.getElementById('panel'), '::after').boxShadow,
    })"""))
    assert colors["winBg"] in {"#070708", "#feffff"}
    assert colors["winBorder"] in {"#2f3340", "#b0b0b0"}
    assert colors["sidebarBg"] in {"#111216", "#fafafa"}
    border_px = float(colors["panelBorderTop"].removesuffix("px"))
    assert 0.5 <= border_px <= 1.0
    assert colors["panelBgColor"] == colors["panelBorderColor"]
    assert colors["panelAfterShadow"] in {"none", ""}

    # Panel dragging is disabled: no grab cursors and no drag bridge slots
    cursors = json.loads(_run_js(view, """JSON.stringify({
      sidebar: getComputedStyle(document.getElementById('sidebar')).cursor,
      navlist: getComputedStyle(document.getElementById('navlist')).cursor,
      rightChrome: getComputedStyle(document.getElementById('rightChrome')).cursor,
    })"""))
    assert all(c not in {"grab", "grabbing"} for c in cursors.values())
    assert not hasattr(bridge, "startWindowDrag")
    assert not hasattr(bridge, "moveWindowDrag")
    assert not hasattr(bridge, "endWindowDrag")

    # Content text is selectable for copy while chrome and clickable controls stay non-selectable
    select_info = json.loads(_run_js(view, """JSON.stringify({
      sidebar: getComputedStyle(document.getElementById('sidebar')).userSelect,
      pageTitle: getComputedStyle(document.querySelector('.page.on .page-title')).userSelect,
      rowTitle: getComputedStyle(document.querySelector('.page.on .row-title')).userSelect,
      rowDesc: getComputedStyle(document.querySelector('.page.on .row-desc')).userSelect,
      segBtn: getComputedStyle(document.querySelector('.page.on .seg button')).userSelect,
    })"""))
    assert select_info == {
        "sidebar": "none",
        "pageTitle": "text",
        "rowTitle": "text",
        "rowDesc": "text",
        "segBtn": "none",
    }

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_web_settings_theme_switch_reveals_from_top_right_in_sync(window):
    from dataclasses import replace
    import math
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme.desktop_theme_transition import ThemeReveal

    window.show()
    window._apply_settings(replace(window.preferences, theme="dark"), changed_fields={"theme"})
    QApplication.processEvents()
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    bridge = dialog.web_bridge
    loaded, ready = _wait_web_ready(view)
    assert loaded is True
    assert ready is True

    # 切到「外观」页并点击「浅色」主题卡片
    assert window._settings_builder.show_named_category("appearance") is True
    loop = QEventLoop()
    QTimer.singleShot(120, loop.quit)
    loop.exec()

    captured_origins = []
    orig_start = ThemeReveal.start

    def _spy_start(self, *, defer_animation=False):
        captured_origins.append((self.origin.toPoint(), float(self.max_radius), bool(defer_animation)))
        return orig_start(self, defer_animation=defer_animation)

    ThemeReveal.start = _spy_start
    try:
        _run_js(view, "document.querySelector('[data-theme-v=\"light\"]').click(); true")
        # 等待 WebChannel 往返、View Transition 就绪与主窗扩散动画完成
        for _ in range(25):
            QApplication.processEvents()
            reveal_info = _run_js(view, "window.__CP_LAST_THEME_REVEAL__ ? JSON.stringify(window.__CP_LAST_THEME_REVEAL__) : ''")
            if reveal_info and window._theme_reveal is None:
                break
            wait_loop = QEventLoop()
            QTimer.singleShot(50, wait_loop.quit)
            wait_loop.exec()
    finally:
        ThemeReveal.start = orig_start

    assert window.preferences.theme == "light"
    assert theme.current() == "light"
    assert _run_js(view, "document.documentElement.dataset.theme") == "light"
    assert captured_origins, "主窗口必须触发右上角圆形扩散过渡"
    host_origin, host_max_radius, deferred = captured_origins[-1]
    assert host_origin == window.rect().topRight()
    assert deferred is True

    # 设置浮窗的 View Transition 必须与主窗口右上角同心、半径与时长一致
    raw_info = _run_js(view, "JSON.stringify(window.__CP_LAST_THEME_REVEAL__)")
    info = json.loads(raw_info)
    expected_local = view.mapFromGlobal(window.mapToGlobal(window.rect().topRight()))
    zoom = float(view.zoomFactor() or 1.0)
    assert abs(info["x"] - expected_local.x() / zoom) <= 1.5
    assert abs(info["y"] - expected_local.y() / zoom) <= 1.5
    assert info["endRadius"] >= host_max_radius / zoom - 1.0
    assert info["duration"] == ThemeReveal.DURATION_MS
    assert info["syncHost"] is True
    assert info["oldCutout"] is True
    assert window._theme_reveal is None

    # 即使 payload 带有旧版点击坐标 themeOrigin，主窗也始终从右上角扩散
    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({
        "theme": "dark",
        "themeOrigin": {"x": 80, "y": 120},
    })))
    assert ack["ok"] is True
    reveal = window._theme_reveal
    if reveal is not None:
        assert reveal.origin.toPoint() == window.rect().topRight()
        reveal.finish()
    for _ in range(60):
        QApplication.processEvents()
        if _run_js(view, "document.documentElement.dataset.theme") == "dark":
            break
        wait_loop = QEventLoop()
        QTimer.singleShot(40, wait_loop.quit)
        wait_loop.exec()
    assert window.preferences.theme == "dark"
    assert _run_js(view, "document.documentElement.dataset.theme") == "dark"

    # 设置浮窗打开状态下，点击主窗右上角主题按钮也能双端同心同步扩散
    _run_js(view, "window.__CP_LAST_THEME_REVEAL__ = null; true")
    window.theme_toggle.click()
    for _ in range(60):
        QApplication.processEvents()
        toggle_info = _run_js(view, "window.__CP_LAST_THEME_REVEAL__ ? JSON.stringify(window.__CP_LAST_THEME_REVEAL__) : ''")
        if toggle_info and window._theme_reveal is None:
            break
        wait_loop = QEventLoop()
        QTimer.singleShot(50, wait_loop.quit)
        wait_loop.exec()
    assert window.preferences.theme == "light"
    assert _run_js(view, "document.documentElement.dataset.theme") == "light"
    toggle_reveal = json.loads(_run_js(view, "JSON.stringify(window.__CP_LAST_THEME_REVEAL__)"))
    assert abs(toggle_reveal["x"] - expected_local.x() / zoom) <= 1.5
    assert abs(toggle_reveal["y"] - expected_local.y() / zoom) <= 1.5
    assert toggle_reveal["duration"] == ThemeReveal.DURATION_MS
    assert toggle_reveal["syncHost"] is True
    assert window._theme_reveal is None

    # 确认 _host_reveal_params 坐标与半径计算正确
    params = bridge._host_reveal_params()
    assert params is not None
    expected_local = view.mapFromGlobal(window.mapToGlobal(window.rect().topRight()))
    assert abs(params["x"] - expected_local.x() / zoom) <= 1.5
    assert abs(params["y"] - expected_local.y() / zoom) <= 1.5
    assert params["endRadius"] >= math.hypot(window.width(), window.height()) / zoom - 2.0

    dialog.reject()
    QApplication.processEvents()


def _wait_until(predicate, *, timeout_ms: int = 8000, step_ms: int = 20):
    import time as _time

    deadline = _time.monotonic() + timeout_ms / 1000
    while _time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        loop = QEventLoop()
        QTimer.singleShot(step_ms, loop.quit)
        loop.exec()
    return bool(predicate())


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_cached_settings_window_reopens_without_rebuilding_page(window):
    from dataclasses import replace
    from shiboken6 import isValid

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True and ready is True
    bridge = dialog.web_bridge

    # 留下一堆瞬态界面状态：搜索词、切到别的分类、打开抽屉。
    _run_js(view, """(() => {
      const s = document.querySelector('#search');
      s.value = '模型'; s.dispatchEvent(new Event('input'));
      showCategory(3);
      openMcpDrawer(0, true);
      return true;
    })()""")
    QApplication.processEvents()

    dialog.reject()
    QApplication.processEvents()
    assert window._settings_dialog is None
    cached = window._settings_cache
    assert cached is not None and cached[0] is dialog and isValid(dialog)
    assert not dialog.isVisible()

    # 关闭期间外部改了偏好：再次打开必须把最新状态推进已加载的页面。
    window.preferences = replace(window.preferences, queue_send_mode="queue", show_usage=False)
    window._open_settings_now()
    QApplication.processEvents()
    assert window._settings_dialog is dialog and window._settings_cache is None
    assert dialog.isVisible()
    assert _wait_until(lambda: _run_js(view, (
        "S.queue === 'queue' && S.usage === false"
        " && document.querySelector('#search').value === ''"
        " && document.querySelector('.page.on')?.dataset.cat === 'general'"
        " && !document.querySelector('#mcpDrawer').classList.contains('show')"
        " && !document.querySelector('#dlgLayer').classList.contains('show')"
    )) is True)
    # 没有重建页面/重载：仍是同一页面与桥接对象。
    assert dialog.web_view is view and dialog.web_bridge is bridge

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_reopen_only_patches_dependency_time_unless_results_change(window, monkeypatch):
    from codepulse.desktop.settings import optional_features

    status = {"checked": "12:00:00", "browser": "available", "ocr": "available"}
    monkeypatch.setattr(optional_features, "dependency_status", lambda: dict(status))
    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    assert _wait_until(lambda: bridge._js_ready)
    refreshes = []
    bridge.reopenSync.connect(lambda raw: refreshes.append(json.loads(raw)))
    dialog.reject()

    status["checked"] = "12:01:00"
    window._open_settings_now()
    assert not refreshes and not bridge.reopen_pending
    assert _wait_until(lambda: _run_js(
        dialog.web_view, "document.getElementById('dependencyChecked')?.textContent"
    ) == status["checked"])
    dialog.reject()

    status["ocr"] = "unavailable"
    window._open_settings_now()
    assert len(refreshes) == 1
    assert refreshes[0]["state"]["toolsCatalog"]["dependencies"] == status
    assert bridge.reopen_pending and dialog.windowOpacity() == 0
    bridge.notifyReopenSettled(refreshes[0]["seq"] - 1)
    assert bridge.reopen_pending
    assert _wait_until(lambda: dialog.windowOpacity() == 1)
    assert not bridge.reopen_pending
    assert _run_js(dialog.web_view, "S.toolsCatalog.dependencies.ocr") == status["ocr"]
    dialog.reject()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_cached_settings_window_switches_to_requested_category(window):
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    _wait_web_ready(view)
    dialog.reject()
    QApplication.processEvents()

    window.open_settings(category="models")
    QApplication.processEvents()
    assert window._settings_dialog is dialog
    assert _wait_until(lambda: _run_js(view, "document.querySelector('.page.on')?.dataset.cat") == "models")
    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_prewarmed_settings_page_opens_immediately(window):
    assert window._settings_cache is None
    assert window.warm_settings_page() is True
    cached = window._settings_cache
    assert cached is not None
    dialog, _builder = cached
    assert not dialog.isVisible()
    bridge = dialog.web_bridge
    assert _wait_until(lambda: bridge._js_ready, timeout_ms=12000)

    window.open_settings()
    QApplication.processEvents()
    assert window._settings_dialog is dialog
    assert dialog.isVisible()
    view = dialog.web_view
    assert _wait_until(lambda: _run_js(view, (
        "document.querySelectorAll('.page').length === 10"
        " && document.querySelector('.page.on')?.dataset.cat === 'general'"
    )) is True)

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_web_settings_theme_reveal_keeps_identical_radius_and_order_when_offset(window):
    """设置浮窗拖出主窗边界时，主窗与浮窗扩散半径必须完全一致，且主窗等待在消息重排之后才开始计时。"""
    from dataclasses import replace
    import math
    from codepulse.desktop.theme.desktop_theme_transition import ThemeReveal

    window.resize(960, 600)
    window.show()
    window._apply_settings(replace(window.preferences, theme="dark"), changed_fields={"theme"})
    QApplication.processEvents()
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True and ready is True

    # 把设置浮窗向左下方偏移出主窗边界，使其左下角距主窗右上角远于主窗自身对角线。
    dialog.move(window.pos() + QPoint(-180, 140))
    QApplication.processEvents()
    assert window._settings_builder.show_named_category("appearance") is True
    loop = QEventLoop()
    QTimer.singleShot(120, loop.quit)
    loop.exec()

    events = []
    captured_max_radius = []
    captured_dialog_sync = []
    orig_apply_app = window._apply_appearance
    orig_start = ThemeReveal.start
    orig_set_radius = ThemeReveal.set_radius

    def _spy_apply_app(*args, **kwargs):
        events.append("apply_appearance")
        return orig_apply_app(*args, **kwargs)

    def _spy_start(self, *, defer_animation=False):
        events.append("reveal_start")
        captured_max_radius.append(float(self.max_radius))
        return orig_start(self, defer_animation=defer_animation)

    def _spy_set_radius(self, radius):
        res = orig_set_radius(self, radius)
        if self._dialog_reveal is not None:
            host_global = window.mapToGlobal(QPoint(0, 0))
            dialog_global = dialog.mapToGlobal(QPoint(0, 0))
            captured_dialog_sync.append((
                float(self.radius),
                float(self._dialog_reveal.radius),
                (host_global.x() + self.origin.x(), host_global.y() + self.origin.y()),
                (dialog_global.x() + self._dialog_reveal.origin.x(), dialog_global.y() + self._dialog_reveal.origin.y()),
            ))
        return res

    window._apply_appearance = _spy_apply_app
    ThemeReveal.start = _spy_start
    ThemeReveal.set_radius = _spy_set_radius
    try:
        _run_js(view, "document.querySelector('[data-theme-v=\"light\"]').click(); true")
        assert _wait_until(
            lambda: bool(
                _run_js(view, "window.__CP_LAST_THEME_REVEAL__ ? true : false")
                and window._theme_reveal is None
            ),
            timeout_ms=6000,
        )
    finally:
        window._apply_appearance = orig_apply_app
        ThemeReveal.start = orig_start
        ThemeReveal.set_radius = orig_set_radius

    assert "apply_appearance" in events and "reveal_start" in events
    assert events.index("apply_appearance") < events.index("reveal_start")
    assert captured_dialog_sync, "嵌入式设置浮窗必须挂接同步的 _DialogThemeReveal 圆形遮罩"
    for r_host, r_dialog, o_host, o_dialog in captured_dialog_sync:
        assert r_host == r_dialog
        assert o_host == o_dialog

    host_max_radius = captured_max_radius[-1]
    win_diag = math.hypot(window.width(), window.height())
    assert host_max_radius > win_diag + 20.0, "主窗扩散半径必须同步放大到覆盖探出主窗的设置浮窗四角"

    info = json.loads(_run_js(view, "JSON.stringify(window.__CP_LAST_THEME_REVEAL__)"))
    zoom = float(view.zoomFactor() or 1.0)
    assert abs(info["endRadius"] - host_max_radius / zoom) <= 0.1
    assert _run_js(view, "document.documentElement.classList.contains('cp-theme-transitioning')") is False

    dialog.reject()
    QApplication.processEvents()


def test_theme_reveal_begin_animation_before_start_waits_for_target_snapshot(window):
    """Web 提前回执时，begin_animation 不得在 start() 抓新帧前抢先开跑。"""
    from PySide6.QtCore import QVariantAnimation
    from codepulse.desktop.theme.desktop_theme_transition import begin_theme_reveal

    window.show()
    QApplication.processEvents()
    reveal = begin_theme_reveal(window)
    assert reveal is not None
    try:
        reveal.begin_animation()
        assert reveal._sync_ready is True
        assert reveal.animation.state() == QVariantAnimation.State.Stopped

        reveal.start(defer_animation=True)
        assert not reveal._defer_timer.isActive()
        assert reveal.animation.state() == QVariantAnimation.State.Running
    finally:
        reveal.finish()
        QApplication.processEvents()


def test_repeated_theme_toggles_keep_settings_panel_theme_in_sync(window):
    """连续切换主题时，设置浮窗必须与主窗同拍换档，不能停在旧配色。

    旧实现把设置页的主题提交放在 View Transition 的更新回调里，Chromium 抓旧帧快照
    在 WebEngine 里会阻塞 0.2~1.7s，期间主窗已换完档、设置浮窗还是旧主题。
    """
    from dataclasses import replace

    window._apply_settings(replace(window.preferences, theme="light"), changed_fields={"theme"})
    QApplication.processEvents()
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True and ready is True
    assert _run_js(view, "document.documentElement.dataset.theme") == "light"

    for target in ("dark", "light", "dark", "light"):
        assert _wait_until(lambda: window._theme_reveal is None, timeout_ms=4000)
        window.theme_toggle.click()
        assert window.preferences.theme == target
        # The embedded page commits data-theme before the two animation frames
        # that release CSS suppression. Observe both in the same renderer tick.
        assert _wait_until(
            lambda: _run_js(
                view,
                "!document.documentElement.classList.contains('cp-theme-transitioning')"
                " && document.documentElement.dataset.theme",
            ) == target,
            timeout_ms=1500,
        ), f"设置浮窗未跟随主窗切到 {target}"
        meta = json.loads(_run_js(view, "JSON.stringify(window.__CP_LAST_THEME_REVEAL__)"))
        assert meta["nextTheme"] == target
        assert meta["syncHost"] is True
        assert _run_js(view, "document.documentElement.classList.contains('cp-theme-transitioning')") is False

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_prewarmed_settings_first_frame_and_close_button_have_no_flicker(window):
    """预热完成后首开应立即有已绘表面，且关闭叉号重开后不残留焦点、不保留原生标题栏。"""
    window.resize(1040, 640)
    window.show()
    QApplication.processEvents()

    assert window.warm_settings_page() is True
    dialog, _builder = window._settings_cache
    bridge = dialog.web_bridge
    assert dialog.window_layout.indexOf(dialog.title_bar) == -1
    assert _wait_until(lambda: bridge._js_ready, timeout_ms=12000)
    # 等待 pageReady 后的自适应离屏首帧光栅化完成并隐藏
    assert _wait_until(lambda: bool(getattr(dialog, "_prewarm_painted", False)) and not dialog.isVisible(), timeout_ms=3000)

    window._open_settings_now()
    QApplication.processEvents()
    assert window._settings_dialog is dialog
    img = dialog.grab().toImage()
    center = img.pixelColor(img.width() // 2, img.height() // 2)
    assert center.alpha() == 255, "预热完成后的首次打开应立即呈现已光栅化的面板表面"

    # 模拟点击右上角 HTML 关闭叉号：必须清除焦点且隐藏前清掉红底态，重开首帧不得闪红底或残留焦点。
    view = dialog.web_view
    _run_js(view, "document.querySelector('#btnClose').focus(); document.querySelector('#btnClose').click(); true")
    assert _wait_until(lambda: window._settings_dialog is None, timeout_ms=3000)

    window._open_settings_now()
    QApplication.processEvents()
    reopen_img = dialog.grab().toImage()
    dpr = reopen_img.devicePixelRatio() or 1.0
    # 采样右上角 #btnClose 区域像素：不应出现红色 hover 底色（R 远高于 G/B）
    bx = min(reopen_img.width() - 1, max(0, int(round((dialog.width() - 27) * dpr))))
    by = min(reopen_img.height() - 1, max(0, int(round(24 * dpr))))
    btn_px = reopen_img.pixelColor(bx, by)
    assert btn_px.red() - max(btn_px.green(), btn_px.blue()) < 30, f"重开首帧叉号残留红色 hover: {btn_px}"
    loop2 = QEventLoop()
    QTimer.singleShot(40, loop2.quit)
    loop2.exec()
    active_id = _run_js(view, "document.activeElement?.id || ''")
    assert active_id != "btnClose"

    dialog.reject()
    QApplication.processEvents()


def test_p0_1_provider_toggle_filters_runtime_and_blocks_when_all_disabled(window):
    """P0-1: 停用模型提供商必须同步到运行时列表、模型选择器与发消息前置检查。"""
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    assert len(window.providers) == 1
    assert window._require_configured_provider() is True

    res_off = json.loads(bridge.toggleProvider(0, False))
    assert res_off["ok"] is True
    assert res_off["providers"][0]["enabled"] is False
    assert window.providers == []
    assert window.provider_menu.isEnabled() is False
    assert window._require_configured_provider() is False
    assert "停用" in window.status.text()

    # Reopen / reload keeps disabled state effective
    window._reload_model_config()
    assert window.providers == []

    res_on = json.loads(bridge.toggleProvider(0, True))
    assert res_on["ok"] is True
    assert res_on["providers"][0]["enabled"] is True
    assert len(window.providers) == 1
    assert window.provider_menu.isEnabled() is True
    assert window._require_configured_provider() is True

    dialog.reject()
    QApplication.processEvents()


def test_p0_2_custom_shortcuts_apply_to_live_window_and_omit_fake_keys(window):
    """P0-2: 录制自定义快捷键应实时改写主窗 QShortcut，且移除不存在的 Ctrl+J / Ctrl+K。"""
    from codepulse.desktop.shell.desktop_shortcuts import CUSTOMIZABLE_SHORTCUTS, shortcut_map

    ids = {item["id"] for item in CUSTOMIZABLE_SHORTCUTS}
    assert "toggleTerm" not in ids
    assert "quickModel" not in ids

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    updated = [dict(item, keys=list(item["keys"])) for item in CUSTOMIZABLE_SHORTCUTS]
    for item in updated:
        if item["id"] == "newChat":
            item["keys"] = ["Ctrl", "Shift", "N"]
        elif item["id"] == "toggleSide":
            item["keys"] = ["Ctrl", "Alt", "B"]
        elif item["id"] == "openPrefs":
            item["keys"] = ["Ctrl", ";"]

    bridge.saveShortcuts(json.dumps(updated))
    QApplication.processEvents()

    assert window.shortcut_new_chat.key().toString() == "Ctrl+Shift+N"
    assert window.file_workspace.toggle_shortcut.key().toString() == "Ctrl+Alt+B"
    assert window.shortcut_open_settings.key().toString() == "Ctrl+;"
    assert dialog._close_shortcut.key().toString() == "Ctrl+;"
    assert shortcut_map(window._settings)["newChat"] == "Ctrl+Shift+N"

    dialog.reject()
    QApplication.processEvents()


def test_p0_3_mcp_no_fake_tools_and_per_tool_disable_persists_and_filters(window, tmp_path):
    """P0-3: 未缓存的 MCP 服务不伪造工具；子工具开关写入 config.yaml 且 MCPManager 运行时过滤。"""
    from codepulse.config import load_mcp_servers, upsert_mcp_server
    from codepulse.mcp.catalog_cache import load_cached_tools, resolve_catalog_path, save_cached_tools
    from codepulse.mcp.client import MCPToolInfo
    from codepulse.mcp.manager import MCPManager
    from codepulse.mcp.trust import DEFAULT_TRUST_PATH, server_fingerprint

    upsert_mcp_server(
        window.project,
        "demo-mcp",
        {"type": "stdio", "command": "python", "args": ["-m", "demo"], "enabled": True},
        user_config=window.user_config_path,
        layer="user",
    )
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    # Uncached MCP server has empty tools list (no fake xxx_tool_1)
    state = bridge.build_initial_state()
    demo = next(m for m in state["mcp"] if m["name"] == "demo-mcp")
    assert demo["tools"] == []

    # Cache real tools, then toggle one off via bridge
    servers = {s.name: s for s in load_mcp_servers(window.project, user_config=window.user_config_path)}
    cfg = servers["demo-mcp"]
    cat_path = resolve_catalog_path(getattr(window, "mcp_trust_path", None) or DEFAULT_TRUST_PATH)
    save_cached_tools(
        window.project,
        cfg,
        server_fingerprint(cfg),
        [
            MCPToolInfo(name="search_docs", description="Search docs", schema={"type": "object"}, read_only=True),
            MCPToolInfo(name="delete_all", description="Dangerous op", schema={"type": "object"}, read_only=False),
        ],
        path=cat_path,
    )

    state_cached = bridge.build_initial_state()
    demo_cached = next(m for m in state_cached["mcp"] if m["name"] == "demo-mcp")
    assert [t["name"] for t in demo_cached["tools"]] == ["search_docs", "delete_all"]

    res = json.loads(bridge.toggleMcpTool("demo-mcp", "user", "delete_all", False))
    assert res["ok"] is True
    demo_after = next(m for m in res["mcp"] if m["name"] == "demo-mcp")
    assert {t["name"]: t["enabled"] for t in demo_after["tools"]} == {
        "search_docs": True,
        "delete_all": False,
    }

    # Verify persisted in config.yaml and filtered out by MCPManager.register_lazy
    reloaded = {s.name: s for s in load_mcp_servers(window.project, user_config=window.user_config_path)}["demo-mcp"]
    assert reloaded.disabled_tools == ("delete_all",)

    cached_for_mgr = load_cached_tools(window.project, reloaded, server_fingerprint(reloaded), path=cat_path)
    assert cached_for_mgr is not None
    mgr = MCPManager([reloaded], cwd=window.project, catalog_path=cat_path)
    mgr.register_lazy(reloaded, cached_for_mgr)
    tool_names = [t.name for t in mgr.tools]
    assert "mcp__demo-mcp__search_docs" in tool_names
    assert "mcp__demo-mcp__delete_all" not in tool_names

    dialog.reject()
    QApplication.processEvents()


def test_p0_4_permissions_rules_real_persistence_and_project_policy(window):
    """P0-4: 权限规则读写 ~/.codepulse/permissions.yaml，初始不含假规则，并正确读取项目 permissions.yaml。"""
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    # No hardcoded fake rules when user has none
    init = bridge.build_initial_state()
    assert init["policyRules"] == []
    assert init["projectPolicy"]["path"].endswith("permissions.yaml")

    # Add allow and deny rules -> persisted in permissions.yaml
    added = json.loads(bridge.addPolicyRule("allow", "run", "pytest *"))
    assert added["ok"] is True
    assert any(r["rule"] == "run(pytest *)" and r["effect"] == "allow" for r in added["policyRules"])

    added2 = json.loads(bridge.addPolicyRule("deny", "run", "rm -rf *"))
    assert added2["ok"] is True
    assert len(added2["policyRules"]) == 2

    # Remove rule -> persisted
    removed = json.loads(bridge.removePolicyRule("run(pytest *)", "allow"))
    assert removed["ok"] is True
    assert len(removed["policyRules"]) == 1
    assert removed["policyRules"][0]["rule"] == "run(rm -rf *)"

    # Project .codepulse/permissions.yaml inspection via getProjectPolicy
    proj_perm = window.project / ".codepulse" / "permissions.yaml"
    proj_perm.parent.mkdir(parents=True, exist_ok=True)
    proj_perm.write_text("rules:\n  - rule: 'run(git status)'\n    effect: allow\n", encoding="utf-8")
    policy_info = json.loads(bridge.getProjectPolicy())
    assert policy_info["count"] >= 1
    assert "permissions.yaml" in policy_info["path"]

    dialog.reject()
    QApplication.processEvents()


def test_p0_5_p0_6_json_export_redacts_mcp_kv_and_import_persists_all_sections(window, monkeypatch):
    monkeypatch.setattr("codepulse.desktop.settings.desktop_settings_web._confirm_settings_access", lambda *_: True)
    """P0-5 & P0-6: 导出自动脱敏 MCP kv/cmd 与密钥，导入完整持久化全部模块并保留脱敏密钥原值。"""
    from codepulse.config import load_mcp_servers, upsert_mcp_server
    from codepulse.desktop.settings.desktop_settings_web import sanitize_snapshot_dict
    from codepulse.desktop.shell.desktop_shortcuts import shortcut_map

    upsert_mcp_server(
        window.project,
        "sec-mcp",
        {
            "type": "http",
            "url": "https://mcp.example.com/sse?api_key=supersecretquerytoken99",
            "headers": {"Authorization": "Bearer sk-mcp-header-secret-123456", "X-Env": "${PUBLIC_TAG}"},
            "enabled": True,
        },
        user_config=window.user_config_path,
        layer="user",
    )

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    # P0-6: Server-side export sanitization redacts mcp.kv, mcp.cmd, apiKey, proxy credentials
    snap = bridge.build_initial_state()
    encoded = json.dumps(snap["mcp"], ensure_ascii=False)
    assert "supersecretquerytoken99" not in encoded
    assert "sk-mcp-header-secret-123456" not in encoded
    assert "Authorization=••••" in encoded
    snap["proxy"] = "http://alice:topsecret@127.0.0.1:7890"
    for item in snap["mcp"]:
        if item["name"] == "sec-mcp":
            item["kv"] = "Authorization=Bearer sk-mcp-header-secret-123456\nX-Env=${PUBLIC_TAG}"
    redacted = sanitize_snapshot_dict(snap)
    assert "topsecret" not in redacted["proxy"]
    sec_entry = next(m for m in redacted["mcp"] if m["name"] == "sec-mcp")
    assert "supersecretquerytoken99" not in sec_entry["cmd"]
    assert "sk-mcp-header-secret-123456" not in sec_entry["kv"]
    assert "••••" in sec_entry["kv"]
    assert "${PUBLIC_TAG}" in sec_entry["kv"]

    # P0-5: Importing redacted snapshot persists prefs, shortcuts, providers, mcp, trustDirs, policyRules
    # while preserving original unmasked MCP headers/cmd secrets
    extra_dir = window.project / "trusted_extra"
    extra_dir.mkdir(exist_ok=True)
    redacted["queue"] = "queue"
    redacted["codeSize"] = 19
    redacted["trustDirs"] = [str(extra_dir)]
    redacted["policyRules"] = [{"effect": "deny", "tool": "run", "pattern": "sudo *", "rule": "run(sudo *)"}]
    for sc in redacted["shortcuts"]:
        if sc["id"] == "newChat":
            sc["keys"] = ["Ctrl", "Alt", "N"]
    redacted["providers"][0]["enabled"] = False
    for m in redacted["mcp"]:
        if m["name"] == "sec-mcp":
            m["tools"] = [{"name": "blocked_tool", "enabled": False}]

    imp = json.loads(bridge.importConfigSnapshot(json.dumps(redacted, ensure_ascii=False)))
    assert imp["ok"] is True
    assert window.preferences.queue_send_mode == "queue"
    assert window.preferences.code_font_size == 19
    assert shortcut_map(window._settings)["newChat"] == "Ctrl+Alt+N"
    assert window.providers == []
    from codepulse.permission.persist import local_directories
    assert str(extra_dir.resolve()) in [str(p.resolve()) for p in local_directories(window.project)]
    assert any(r["rule"] == "run(sudo *)" for r in bridge.build_initial_state()["policyRules"])

    # Original unmasked MCP secret must be preserved!
    reloaded_mcp = {s.name: s for s in load_mcp_servers(window.project, user_config=window.user_config_path)}["sec-mcp"]
    assert reloaded_mcp.url == "https://mcp.example.com/sse?api_key=supersecretquerytoken99"
    assert reloaded_mcp.headers["Authorization"] == "Bearer sk-mcp-header-secret-123456"
    assert reloaded_mcp.disabled_tools == ("blocked_tool",)

    dialog.reject()
    QApplication.processEvents()


def test_p0_7_p0_8_comfyui_preserves_subpath_local_http_and_writes_real_workflow(window, monkeypatch):
    """P0-7 & P0-8: ComfyUI 保留 http:// 与子路径、本机默认 http://、写入真实 workflow 节点图且不吞异常。"""
    import yaml
    from codepulse.desktop.settings.desktop_settings_web import _normalize_comfy_url

    assert _normalize_comfy_url("127.0.0.1:8188") == "http://127.0.0.1:8188"
    assert _normalize_comfy_url("localhost:8188/sub/path") == "http://localhost:8188/sub/path"
    assert _normalize_comfy_url("http://192.168.1.9:8188/5XRqVDchnfrzi6h2") == "http://192.168.1.9:8188/5XRqVDchnfrzi6h2"
    assert _normalize_comfy_url("https://comfy.example.com/5XRqVDchnfrzi6h2/") == "https://comfy.example.com/5XRqVDchnfrzi6h2"

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    # Save video config from scratch using preset -> writes full workflow node dict + preserves subpath
    res = json.loads(bridge.saveComfyui(json.dumps({
        "section": "video",
        "videoUrl": "http://127.0.0.1:8188/5XRqVDchnfrzi6h2",
        "videoEnabled": True,
        "videoMode": "preset",
        "videoPreset": "fast",
    })))
    assert res["ok"] is True
    assert res["comfyui"]["videoUrl"] == "http://127.0.0.1:8188/5XRqVDchnfrzi6h2"

    raw_cfg = yaml.safe_load(window._model_config_path().read_text(encoding="utf-8"))
    vid_sec = raw_cfg["video_generation"]
    assert vid_sec["base_url"] == "http://127.0.0.1:8188/5XRqVDchnfrzi6h2"
    assert isinstance(vid_sec.get("workflow"), dict) and len(vid_sec["workflow"]) > 0
    assert "workflow_name" not in vid_sec

    # Errors during save must NOT be swallowed
    import codepulse.desktop.settings.desktop_settings_web as dsw
    monkeypatch.setattr(dsw, "save_image_config", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")))
    err_res = json.loads(bridge.saveComfyui(json.dumps({
        "section": "image",
        "imageUrl": "http://127.0.0.1:8188/5XRqVDchnfrzi6h2",
        "imageEnabled": True,
        "imageMode": "preset",
        "imagePreset": "best",
    })))
    assert err_res["ok"] is False
    assert "disk full" in err_res["error"]

    dialog.reject()
    QApplication.processEvents()


def test_p1_no_proxy_reset_code_size_20_and_missing_provider_fields(window, monkeypatch):
    """P1-1/2/3: 重置偏好清除 NO_PROXY/no_proxy，代码字号支持 20px 不截断，缺字段 provider 不崩溃。"""
    import os
    from types import SimpleNamespace

    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    # P1-1: save NO_PROXY then reset -> env & UI value both cleared
    bridge.savePreferencesWithAck(json.dumps({"noProxy": "internal.example, 10.0.0.1"}))
    assert os.environ.get("NO_PROXY") == "internal.example, 10.0.0.1"
    assert os.environ.get("no_proxy") == "internal.example, 10.0.0.1"

    reset_res = json.loads(bridge.resetPreferences())
    assert reset_res["ok"] is True
    assert reset_res["state"]["noProxy"] == ""
    assert "NO_PROXY" not in os.environ
    assert "no_proxy" not in os.environ

    # P1-2: code_font_size = 20 survives save, build_initial_state, and external push
    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({"codeSize": 20})))
    assert ack["ok"] is True
    assert window.preferences.code_font_size == 20
    assert bridge.build_initial_state()["codeSize"] == 20

    # P1-3: minimal provider objects without context_window / max_output_tokens do not crash
    minimal = SimpleNamespace(name="minimal", model="m-1")
    monkeypatch.setattr(window, "config", SimpleNamespace(providers=[minimal]))
    monkeypatch.setattr(window, "providers", [minimal])
    groups = bridge._build_provider_groups()
    assert len(groups) == 1
    assert groups[0]["models"] == ["m-1"]

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_p2_memory_tools_categories_and_restored_preferences_roundtrip(window):
    """P2: 规则与记忆 / 工具 分类可直达，恢复的所有偏好项与内置工具开关均双向持久化。"""
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True and ready is True

    # Direct navigation to memory and tools categories (no longer aliased to general/mcp)
    assert window._settings_builder.show_named_category("memory") is True
    assert _wait_until(lambda: _run_js(view, "document.querySelector('.page.on')?.dataset.cat") == "memory")
    assert window._settings_builder.show_named_category("tools") is True
    assert _wait_until(lambda: _run_js(view, "document.querySelector('.page.on')?.dataset.cat") == "tools")

    # Roundtrip all restored P2 preferences
    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({
        "capabilityMode": "thorough",
        "customInstructions": "总是先跑单测",
        "autoMemory": False,
        "replyReview": True,
        "autoCheckpoints": False,
        "autoCompact": False,
        "defaultReasoningLevel": "high",
        "glassOpacity": 48,
        "startupAnimation": False,
        "streamAnimation": False,
        "autoScroll": False,
        "smoothScroll": False,
        "scrollbarWidth": 12,
        "codeWordWrap": False,
        "terminalScrollback": 5000,
        "enabledTools": ["read", "run", "browser"],
    })))
    assert ack["ok"] is True
    p = window.preferences
    assert p.capability_mode == "thorough"
    assert p.custom_instructions == "总是先跑单测"
    assert p.auto_memory_enabled is False
    assert p.reply_review_enabled is True
    assert p.auto_checkpoints_enabled is False
    assert p.auto_compact_enabled is False
    assert p.default_reasoning_level == "high"
    assert p.glass_opacity == 48
    assert p.startup_animation is False
    assert p.stream_animation is False
    assert p.auto_scroll_chat is False
    assert p.smooth_scroll is False
    assert p.scrollbar_width == 12
    assert p.code_word_wrap is False
    assert p.terminal_scrollback == 5000
    assert set(p.enabled_tools) == {"read", "run", "browser"}

    # Reset tools defaults restores full default built-in tools
    reset_tools = json.loads(bridge.resetToolsDefaults())
    assert reset_tools["ok"] is True
    assert len(reset_tools["enabledTools"]) > 3

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_reopening_settings_emits_no_disconnect_runtime_warning(window):
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        for _ in range(3):
            window._open_settings_now()
            QApplication.processEvents()
            dialog = window._settings_dialog
            assert dialog is not None
            dialog.reject()
            QApplication.processEvents()
    runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning) and "disconnect" in str(w.message).lower()]
    assert runtime_warnings == [], [str(w.message) for w in runtime_warnings]


def test_external_pushes_before_js_ready_are_queued_and_flushed_on_notify_ready(window):
    from codepulse.desktop.settings.desktop_settings_web import SettingsWebBridge

    class _Builder:
        def __init__(self, app_window):
            self.app_window = app_window

    bridge = SettingsWebBridge(_Builder(window), window, None, window)
    emitted = []
    bridge.externalStateSync.connect(lambda raw: emitted.append(json.loads(raw)))

    assert bridge._js_ready is False
    prefs = Preferences(
        theme="dark",
        chat_font_family=window.preferences.chat_font_family,
        chat_font_size=16,
        code_font_size=14,
        glass_opacity=60,
        scrollbar_width=10,
        wallpaper_effects_enabled=False,
    )
    bridge.push_external_appearance(prefs)
    bridge.push_external_providers()
    assert emitted == []

    bridge.notifyReady()
    assert len(emitted) == 1
    assert emitted[0]["theme"] == "dark"
    assert "providers" in emitted[0]
    assert "mcp" in emitted[0]


def test_mcp_switch_toggle_updates_in_place_without_replacing_dom(window, monkeypatch):
    """MCP 开关切换成功后就地更新节点，不重建整页 DOM，避免过渡被打断与悬停态闪烁。"""
    from codepulse.config import upsert_mcp_server

    monkeypatch.setattr("codepulse.desktop.settings.desktop_settings_web._confirm_settings_access", lambda *_: True)

    upsert_mcp_server(
        window.project,
        "alpha-mcp",
        {"type": "http", "url": "https://alpha.example.com/mcp/", "enabled": True},
        user_config=window.user_config_path,
        layer="user",
    )
    upsert_mcp_server(
        window.project,
        "beta-mcp",
        {"type": "http", "url": "https://beta.example.com/mcp/", "enabled": True},
        user_config=window.user_config_path,
        layer="user",
    )

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True and ready is True

    assert window._settings_builder.show_named_category("mcp") is True
    QApplication.processEvents()

    # 记录原始 DOM 节点与兄弟卡片的探测结果，然后点击 alpha-mcp 开关
    setup = json.loads(_run_js(view, """(() => {
      const aIdx = S.mcp.findIndex(m => m.name === 'alpha-mcp');
      const bIdx = S.mcp.findIndex(m => m.name === 'beta-mcp');
      if (aIdx < 0 || bIdx < 0) return JSON.stringify({ ok: false });
      S.mcp[bIdx].probe = { ok: true, ms: 42, msg: '' };
      syncMcpCardUi(bIdx);
      const card = document.querySelector(`.mcp-card[data-mcpcard="${aIdx}"]`);
      const sw = document.getElementById(`mcpSw_${aIdx}`);
      window.__cpTestCard = card;
      window.__cpTestSw = sw;
      sw.click();
      return JSON.stringify({ ok: true, aIdx, bIdx });
    })()"""))
    assert setup["ok"] is True
    a_idx = setup["aIdx"]
    b_idx = setup["bIdx"]

    # 等待持久化完成（bridge 回调返回）
    assert _wait_until(lambda: any(
        s["name"] == "alpha-mcp" and s["enabled"] is False
        for s in dialog.web_bridge._build_mcp_state()
    ))

    # 让 JS 事件循环完整处理 bridge 回调
    for _ in range(5):
        QApplication.processEvents()
    loop1 = QEventLoop()
    QTimer.singleShot(120, loop1.quit)
    loop1.exec()

    after = json.loads(_run_js(view, f"""(() => {{
      const card = document.querySelector('.mcp-card[data-mcpcard="{a_idx}"]');
      const sw = document.getElementById('mcpSw_{a_idx}');
      const state = document.getElementById('mcpState_{a_idx}')?.textContent || '';
      const bState = document.getElementById('mcpState_{b_idx}')?.textContent || '';
      return JSON.stringify({{
        sameCard: card === window.__cpTestCard,
        sameSw: sw === window.__cpTestSw,
        swOn: sw ? sw.classList.contains('on') : null,
        ariaChecked: sw ? sw.getAttribute('aria-checked') : null,
        cardDisabled: card ? card.classList.contains('disabled') : null,
        state,
        bState,
      }});
    }})()"""))
    assert after["sameCard"] is True
    assert after["sameSw"] is True
    assert after["swOn"] is False
    assert after["ariaChecked"] == "false"
    assert after["cardDisabled"] is True
    assert "已停用" in after["state"]
    assert "42ms" in after["bState"]

    # 再点击开启，确认同样保持同一 DOM 节点
    _run_js(view, f"document.getElementById('mcpSw_{a_idx}').click()")
    assert _wait_until(lambda: any(
        s["name"] == "alpha-mcp" and s["enabled"] is True
        for s in dialog.web_bridge._build_mcp_state()
    ))
    loop2 = QEventLoop()
    QTimer.singleShot(120, loop2.quit)
    loop2.exec()

    reopened = json.loads(_run_js(view, f"""(() => {{
      const card = document.querySelector('.mcp-card[data-mcpcard="{a_idx}"]');
      const sw = document.getElementById('mcpSw_{a_idx}');
      return JSON.stringify({{
        sameCard: card === window.__cpTestCard,
        sameSw: sw === window.__cpTestSw,
        swOn: sw ? sw.classList.contains('on') : null,
        cardDisabled: card ? card.classList.contains('disabled') : null,
        state: document.getElementById('mcpState_{a_idx}')?.textContent || '',
      }});
    }})()"""))
    assert reopened["sameCard"] is True
    assert reopened["sameSw"] is True
    assert reopened["swOn"] is True
    assert reopened["cardDisabled"] is False
    assert "就绪" in reopened["state"]

    # 抽屉内开关也应就地更新，不替换抽屉开关节点
    drawer_setup = json.loads(_run_js(view, f"""(() => {{
      openMcpDrawer({a_idx}, true);
      window.__cpTestDrSw = document.getElementById('drMcpSw_{a_idx}');
      window.__cpTestDrSw.click();
      return JSON.stringify({{ ok: !!window.__cpTestDrSw }});
    }})()"""))
    assert drawer_setup["ok"] is True
    assert _wait_until(lambda: any(
        s["name"] == "alpha-mcp" and s["enabled"] is False
        for s in dialog.web_bridge._build_mcp_state()
    ))
    # The config watcher can echo the same server list while the drawer is open.
    dialog.web_bridge.push_external_providers()
    loop3 = QEventLoop()
    QTimer.singleShot(120, loop3.quit)
    loop3.exec()

    dr_after = json.loads(_run_js(view, f"""(() => {{
      const drSw = document.getElementById('drMcpSw_{a_idx}');
      const btnText = document.getElementById('drToggleBtn')?.textContent || '';
      return JSON.stringify({{
        sameDrSw: drSw === window.__cpTestDrSw,
        drOn: drSw ? drSw.classList.contains('on') : null,
        btnText,
        state: document.getElementById('drMcpState')?.textContent || '',
      }});
    }})()"""))
    assert dr_after["sameDrSw"] is True
    assert _run_js(view, f"document.getElementById('mcpSw_{a_idx}') === window.__cpTestSw")
    assert dr_after["drOn"] is False
    assert dr_after["btnText"] == "启用"
    assert "已停用" in dr_after["state"]

    # A genuine change still needs to reach the visible drawer.
    rows = dialog.web_bridge._build_mcp_state()
    rows[a_idx]["enabled"] = True
    dialog.web_bridge.externalStateSync.emit(json.dumps({"mcp": rows}))
    assert _wait_until(lambda: _run_js(view, f"""
      document.getElementById("drMcpSw_{a_idx}") === window.__cpTestDrSw &&
      window.__cpTestDrSw.getAttribute("aria-checked") === "true"
    """))
    rows[a_idx]["cmd"] = "https://alpha.example.com/changed/"
    dialog.web_bridge.externalStateSync.emit(json.dumps({"mcp": rows}))
    assert _wait_until(lambda: _run_js(view, f"""
      document.getElementById("drMcpSw_{a_idx}") !== window.__cpTestDrSw &&
      document.getElementById("mcpDrawer").textContent.includes("alpha.example.com/changed/")
    """))
    dialog.reject()


def test_account_page_renders_provider_quota_panel_and_updates_in_place(window):
    """「账号与资料」页在「账号状态」下方展示提供商额度面板，异步返回时就地更新对应行。"""
    from dataclasses import replace

    window._apply_settings(
        replace(window.preferences, provider_quota_enabled=True),
        changed_fields={"provider_quota_enabled"},
        announce=False,
    )
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True and ready is True
    bridge = dialog.web_bridge

    assert window._settings_builder.show_named_category("account") is True
    QApplication.processEvents()

    info = json.loads(_run_js(view, """(() => {
      const page = document.querySelector('.page[data-cat="account"]');
      const secs = Array.from(page.querySelectorAll('.sec'));
      const titles = secs.map(s => s.querySelector('.sec-h')?.textContent?.trim() || '');
      const quotaRows = page.querySelectorAll('.quota-row');
      const pid = quotaRows[0]?.dataset?.quotaRow || '';
      window.__cpQuotaRow = quotaRows[0] || null;
      return JSON.stringify({ titles, rowCount: quotaRows.length, pid });
    })()"""))
    assert info["titles"][0] == "账号状态"
    assert info["titles"][1] == "提供商额度"
    assert info["rowCount"] >= 1
    pid = info["pid"]
    assert pid

    payload = {
        "providerId": pid,
        "status": "ok",
        "source": "builtin",
        "adapter": "deepseek",
        "headline": "¥88.50",
        "detail": "充值 ¥88.50",
        "estimatedTokens": 2500000,
        "consoleUrl": "https://platform.deepseek.com/usage",
        "checkedAt": 1797700000,
    }
    bridge.providerQuotaDone.emit("q_test", json.dumps(payload, ensure_ascii=False))
    assert _wait_until(lambda: _run_js(
        view,
        f"""(() => {{
          const row = Array.from(document.querySelectorAll('.quota-row')).find(el => el.dataset.quotaRow === {json.dumps(pid)});
          return row && row.querySelector('[data-quota-headline]')?.textContent === '¥88.50';
        }})()""",
    ) is True)

    after = json.loads(_run_js(view, f"""(() => {{
      const row = Array.from(document.querySelectorAll('.quota-row')).find(el => el.dataset.quotaRow === {json.dumps(pid)});
      return JSON.stringify({{
        sameNode: row === window.__cpQuotaRow,
        headline: row?.querySelector('[data-quota-headline]')?.textContent || '',
        detailTitle: row?.title || '',
        visibleDetail: row?.querySelector('[data-quota-detail]')?.innerText || '',
        scope: row?.querySelector('[data-quota-tag]')?.innerText || '',
        consoleVisible: !(row?.querySelector('[data-act="quotaConsole"]')?.classList.contains('is-placeholder')),
      }});
    }})()"""))
    assert after["sameNode"] is True
    assert after["headline"] == "¥88.50"
    assert "充值 ¥88.50" in after["detailTitle"]
    assert "服务商接口" in after["visibleDetail"] and "估算" in after["visibleDetail"]
    assert after["scope"] == "账户余额"
    assert "估算" in after["detailTitle"]
    assert after["consoleVisible"] is True

    # 打开额度设置弹窗，确认本地预算与自定义接口输入项存在
    dlg_ok = _run_js(view, f"""(() => {{
      openProviderQuotaDialog({json.dumps(pid)});
      const ok = !!document.querySelector('#qdBudgetLimit') && !!document.querySelector('#qdCustomUrl');
      return ok;
    }})()""")
    assert dlg_ok is True
    # Keep the open settings form in sync without overwriting unsaved edits.
    assert _run_js(view, """(() => {
      const el = document.createElement("div");
      el.innerHTML = quotaModelDetails({unit:"credits", scope:"Token Plan", total:100000, used:21.49,
        quotaRecords:[{model:"GLM", remaining:10000000}]});
      return el.querySelector(".qd-plan").textContent.includes("100,000.00 Credits")
        && el.querySelector(".qd-plan").textContent.includes("21.49 Credits")
        && !el.querySelector("details").open && el.textContent.includes("不计入套餐");
    })()""") is True
    bridge.providerQuotaDone.emit("q_test", json.dumps({**payload, "quotaRecords": [
        {"model": "GLM", "remaining": 10000000, "total": 10000000},
        {"model": "GLM", "remaining": 99947618, "total": 100000000},
        {"model": "SCNet-Max", "remaining": 30000000, "expiry": "2027-01-18"},
    ], "selectedRecord": 1}, ensure_ascii=False))
    assert _wait_until(lambda: _run_js(view, """(() => {
      const models = document.querySelectorAll('.qd-models details');
      if (models.length !== 2 || !models[0].open || models[1].open) return false;
      models[0].querySelector('summary').click();
      models[1].querySelector('summary').click();
      return !models[0].open && models[1].open && models[1].innerText.includes('30,000,000')
        && models[0].querySelectorAll('.qd-grant').length === 2
        && models[0].querySelectorAll('.qd-grant')[1].textContent.includes('本提供商已选')
        && models[1].textContent.includes('2027-01-18');
    })()"""))
    _run_js(view, "document.querySelector('#qdBudgetLimit').value = '4321';")
    bridge.providerQuotaDone.emit("q_test", json.dumps({**payload, "headline": "¥77.25"}, ensure_ascii=False))
    assert _wait_until(lambda: _run_js(view, """(() => {
      const strip = document.querySelector('.qd-status-strip');
      return strip?.querySelector('.qd-status-val')?.textContent === '¥77.25'
        && document.querySelector('#qdBudgetLimit')?.value === '4321'
        && !strip.querySelector('[data-act="quotaRefreshOne"]').disabled;
    })()"""))

    dialog.reject()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_settings_scrollbar_uses_custom_pill_and_clears_bottom_corner(window):
    """Settings scrollbars must not trigger Chromium's native arrowed scrollbar or clip the bottom-right corner."""
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True
    assert ready is True

    # 切换到内容较长的快捷键页并滚到最底，核对标准属性为 auto（不禁用 ::-webkit-scrollbar*）且槽宽稳定。
    info = json.loads(_run_js(view, """(() => {
      const idx = CATEGORIES.findIndex(c => c.id === 'shortcuts');
      if (idx >= 0) showCategory(idx);
      const page = document.querySelector('.page.on');
      const nav = document.getElementById('navlist');
      if (page) page.scrollTop = page.scrollHeight;
      return JSON.stringify({
        pageSw: page ? getComputedStyle(page).scrollbarWidth : null,
        pageSc: page ? getComputedStyle(page).scrollbarColor : null,
        navSw: nav ? getComputedStyle(nav).scrollbarWidth : null,
        navSc: nav ? getComputedStyle(nav).scrollbarColor : null,
        gutter: page ? (page.offsetWidth - page.clientWidth) : 0,
        scrolled: page ? page.scrollTop : 0,
        scrollable: page ? (page.scrollHeight > page.clientHeight) : false,
        theme: document.documentElement.dataset.theme || 'dark',
      });
    })()"""))
    assert info["pageSw"] == "auto"
    assert info["pageSc"] == "auto"
    assert info["navSw"] == "auto"
    assert info["navSc"] == "auto"
    assert info["scrollable"] is True
    assert info["scrolled"] > 0
    assert info["gutter"] == 10

    # 等渲染帧提交后抓图，确认滑块在圆角上方正常绘制，且右下 12px 圆角净空带内无滑块或箭头像素。
    loop = QEventLoop()
    QTimer.singleShot(250, loop.quit)
    loop.exec()
    img = view.grab().toImage()
    dpr = max(1.0, float(img.devicePixelRatio()))
    w, h = img.width(), img.height()
    bar_x = max(0, w - round(6 * dpr))
    thumb = (61, 65, 78) if info["theme"] == "dark" else (204, 204, 204)

    def _is_thumb(x: int, y: int) -> bool:
        c = img.pixelColor(x, y)
        return (
            abs(c.red() - thumb[0]) <= 6
            and abs(c.green() - thumb[1]) <= 6
            and abs(c.blue() - thumb[2]) <= 6
        )

    # 滚到底部时，距底边 16..40 CSS px 处应命中自定义胶囊滑块，证明确实绘制在画面里。
    y_thumb_top = max(0, h - round(40 * dpr))
    y_thumb_bot = max(0, h - round(16 * dpr))
    assert any(_is_thumb(bar_x, y) for y in range(y_thumb_top, y_thumb_bot)), (
        f"滚到底部后未在圆角上方检测到滑块像素 (x={bar_x}, y={y_thumb_top}..{y_thumb_bot})"
    )

    # 距底边 3..12 CSS px（13px 右下圆角弧段内）不得出现滑块或向下箭头像素。
    y_clear_top = max(0, h - round(12 * dpr))
    y_clear_bot = max(0, h - round(3 * dpr))
    for y in range(y_clear_top, y_clear_bot):
        c = img.pixelColor(bar_x, y)
        assert not _is_thumb(bar_x, y), (
            f"右下圆角净空区 (x={bar_x}, y={y}) 出现滚动条像素 rgb=({c.red()},{c.green()},{c.blue()})"
        )

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_embedded_modal_backdrop_clips_to_panel_rounded_corners(window):
    """Embedded #dlgLayer/#pickerLayer backdrops must stay clipped inside the 14px panel corners."""
    from PySide6.QtGui import QImage

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True
    assert ready is True

    styles = json.loads(_run_js(view, """(() => {
      openDialog({
        title: '额度设置 · scnet',
        hint: '圆角回归检查',
        body: '<div style="height:80px">内容</div>',
        width: 420,
        footer: [{ label: '关闭', close: true }],
      });
      const dlg = getComputedStyle(document.getElementById('dlgLayer'));
      const pk = getComputedStyle(document.getElementById('pickerLayer'));
      return JSON.stringify({
        dlgRadius: dlg.borderRadius,
        dlgOverflow: dlg.overflow,
        pkRadius: pk.borderRadius,
        pkOverflow: pk.overflow,
      });
    })()"""))
    assert styles["dlgRadius"] == "14px"
    assert styles["dlgOverflow"] == "hidden"
    assert styles["pkRadius"] == "14px"
    assert styles["pkOverflow"] == "hidden"

    def _assert_transparent_outer_corners(label: str) -> None:
        for _ in range(2):
            QApplication.processEvents()
            loop = QEventLoop()
            QTimer.singleShot(180, loop.quit)
            loop.exec()
            img = dialog.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
        w, h = img.width(), img.height()
        assert w > 40 and h > 40
        for corner_name, x, y in (
            ("top-left", 0, 0),
            ("top-right", w - 1, 0),
            ("bottom-left", 0, h - 1),
            ("bottom-right", w - 1, h - 1),
        ):
            c = img.pixelColor(x, y)
            assert c.alpha() == 0, (
                f"{label} {corner_name} corner ({x},{y}) leaked non-transparent pixel "
                f"rgba=({c.red()},{c.green()},{c.blue()},{c.alpha()})"
            )

    _assert_transparent_outer_corners("dark #dlgLayer")

    _run_js(view, """(() => {
      const pk = document.getElementById('pickerLayer');
      pk.innerHTML = '<div class="dlg dlg-pk"><div>Picker</div></div>';
      pk.classList.add('show');
      document.documentElement.setAttribute('data-theme', 'light');
      return true;
    })()""")
    _assert_transparent_outer_corners("light #pickerLayer")

    _run_js(view, "closeModal(); true;")
    dialog.reject()
    QApplication.processEvents()


def test_snapshot_checks_all_sections_and_reports_each_failure(window, monkeypatch):
    window._open_settings_now()
    QApplication.processEvents()
    bridge = window._settings_dialog.web_bridge
    applied = []
    monkeypatch.setattr(bridge, "_apply_preferences_dict", lambda data: (applied.append(data["theme"]) is None, ""))
    result = json.loads(bridge.importConfigSnapshot(json.dumps({"theme": "dark", "policyRules": [None]})))
    assert not result["ok"] and not applied
    for invalid in [
        {"unknown": 1}, {"preferences": {"theme": "dark"}},
        {"theme": "dark", "sandbox": "false"}, {"theme": "invalid"},
        {"theme": "dark", "providers": [{"enabled": "true"}]},
        {"theme": "dark", "mcp": [{"name": {}, "tools": []}]},
        {"theme": "dark", "policyRules": [{"tool": "run", "rule": "read"}]},
    ]:
        result = json.loads(bridge.importConfigSnapshot(json.dumps(invalid)))
        assert not result["ok"] and not applied
    monkeypatch.setattr(bridge, "_persist_all_provider_groups", lambda *a, **kw: (False, "disk full"))
    monkeypatch.setattr(bridge, "_apply_comfyui_dict", lambda data: (False, "offline"))
    result = json.loads(bridge.importConfigSnapshot(json.dumps({
        "theme": "dark", "comfyui": {}, "providers": [
            {"name": "local", "url": "http://localhost:8888", "models": ["sample"]},
        ],
    })))
    assert applied == ["dark"]
    assert result["ok"] and len(result["warnings"]) == 2
    assert "disk full" in result["warnings"][0] and "offline" in result["warnings"][1]
    assert [bool(s["warnings"]) for s in result["sections"]] == [False, True, True]


def test_failed_preference_import_keeps_previous_values(window, monkeypatch):
    window._open_settings_now()
    QApplication.processEvents()
    bridge = window._settings_dialog.web_bridge
    previous = bridge._preferences
    calls = []
    monkeypatch.setattr(bridge, "_save_no_proxy", calls.append)
    with monkeypatch.context() as patch:
        patch.setattr(bridge._dialog, "commit_preferences", lambda: False)
        result = json.loads(bridge.importConfigSnapshot(json.dumps({"notify": not previous.notify_on_complete,
                                                                    "noProxy": "example.org"})))
        assert not result["ok"] and not calls and bridge._preferences == previous
    result = json.loads(bridge.importConfigSnapshot('{"sandbox":false}'))
    assert result["ok"] and bridge._preferences.os_sandbox_enabled == previous.os_sandbox_enabled
    assert bool(result["warnings"]) == previous.os_sandbox_enabled


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_import_dialog_keeps_every_warning_and_allows_retry(window, monkeypatch):
    import time
    from PySide6.QtTest import QTest

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    assert _wait_web_ready(view) == (True, True)
    monkeypatch.setattr(dialog.web_bridge, "_persist_all_provider_groups", lambda *a, **kw: (False, "disk full"))
    monkeypatch.setattr(dialog.web_bridge, "_apply_comfyui_dict", lambda data: (False, "offline"))
    assert _run_js(view, """
      (() => {
        document.querySelector('[data-act="importJson"]').click();
        const area = document.querySelector('#impJsonArea');
        area.value = JSON.stringify({queue:"queue",comfyui:{},
          providers:[{name:"local",url:"http://localhost:8888",models:["sample"]}]});
        area.dispatchEvent(new Event("input"));
        const plan = document.querySelector('#impPlan').textContent;
        document.querySelector('.dlg [data-submit]').click();
        return plan.includes("模型提供商") && plan.includes("ComfyUI");
      })()
    """)
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        message = _run_js(view, "document.querySelector('#dlgErr.show')?.textContent || ''")
        if message:
            break
        QTest.qWait(25)
    assert "disk full" in message and "offline" in message
    assert window.preferences.queue_send_mode == "queue"
    assert _run_js(view, """
      (() => {
        const area = document.querySelector('#impJsonArea');
        if (!area.value.includes("sample")) return false;
        area.value = JSON.stringify({queue:"immediate"});
        document.querySelector('.dlg [data-submit]').click();
        return true;
      })()
    """)
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline and window.preferences.queue_send_mode != "immediate":
        QTest.qWait(25)
    assert window.preferences.queue_send_mode == "immediate"


def test_provider_draft_key_rejects_corrupted_or_concatenated_masks_and_preserves_implicit_env(window, monkeypatch):
    """Pasting over a masked key or deleting bullets must error explicitly instead of silently keeping the old key."""
    import yaml

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    # 1. Add a provider with a plaintext key -> bridge returns masked placeholder sk-••••••••DMFe
    add_res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": -1,
        "providerKey": "",
        "providerId": "mask-guard",
        "displayName": "MaskGuard",
        "url": "https://relay.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": "sk-original-real-secret-DMFe",
        "models": [{"id": "demo-chat"}],
    })))
    assert add_res["ok"] is True
    idx = next(i for i, p in enumerate(add_res["providers"]) if p["id"] == "mask-guard")
    masked = add_res["providers"][idx]["apiKey"]
    assert masked == "sk-••••••••DMFe"

    # 2. Concatenating a new key onto the masked placeholder must FAIL (not silently reuse the old key!)
    concat_res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": idx,
        "providerKey": "",
        "providerId": "mask-guard",
        "displayName": "MaskGuard",
        "url": "https://relay.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": masked + "sk-brand-new-secret-9999",
        "models": [{"id": "demo-chat"}],
    })))
    assert concat_res["ok"] is False
    assert "脱敏占位符" in concat_res["error"]

    # 3. Deleting bullets (e.g. 3 bullets left: sk-•••DMFe) must FAIL in save, test, and fetch
    short_bullet = "sk-•••DMFe"
    short_res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": idx,
        "providerKey": "",
        "providerId": "mask-guard",
        "displayName": "MaskGuard",
        "url": "https://relay.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": short_bullet,
        "models": [{"id": "demo-chat"}],
    })))
    assert short_res["ok"] is False
    assert "脱敏占位符" in short_res["error"]

    probe_events = []
    bridge.providerProbeDone.connect(lambda req_id, ok, ms, msg: probe_events.append((req_id, ok, msg)))
    bridge.testProviderDraft(json.dumps({
        "index": idx,
        "providerKey": "",
        "name": "MaskGuard",
        "url": "https://relay.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": short_bullet,
        "model": "demo-chat",
    }), "req_short_bullet")
    assert probe_events and probe_events[-1][0] == "req_short_bullet"
    assert probe_events[-1][1] is False
    assert "脱敏占位符" in probe_events[-1][2]

    fetch_events = []
    bridge.providerModelsFetched.connect(lambda req_id, ok, payload, err: fetch_events.append((req_id, ok, err)))
    bridge.fetchProviderModels(json.dumps({
        "index": idx,
        "providerKey": "",
        "url": "https://relay.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": short_bullet,
    }), "req_fetch_bullet")
    assert fetch_events and fetch_events[-1][0] == "req_fetch_bullet"
    assert fetch_events[-1][1] is False
    assert "脱敏占位符" in fetch_events[-1][2]

    # Non-ASCII / whitespace key in fetchProviderModels must also fail before SDK call
    bridge.fetchProviderModels(json.dumps({
        "index": idx,
        "providerKey": "",
        "url": "https://relay.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": "sk-bad key with space",
    }), "req_fetch_space")
    assert fetch_events[-1][0] == "req_fetch_space"
    assert fetch_events[-1][1] is False
    assert "ASCII" in fetch_events[-1][2]

    # 4. Snapshot import rejects corrupted 3-bullet keys instead of saving them
    imp_res = json.loads(bridge.importConfigSnapshot(json.dumps({
        "providers": [{
            "id": "brand-new",
            "name": "BrandNew",
            "url": "https://brandnew.example.com/v1",
            "protocol": "openai-compat",
            "apiKey": short_bullet,
            "models": ["m1"],
        }],
    })))
    assert imp_res["ok"] is True
    assert any("脱敏符号" in w for w in imp_res["warnings"])
    assert all(c.connection_id != "brand-new" for c in window.providers)

    # 5. Blank key on unchanged route still preserves original real key cleanly
    keep_res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": idx,
        "providerKey": "",
        "providerId": "mask-guard",
        "displayName": "MaskGuardUpdated",
        "url": "https://relay.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": "",
        "models": [{"id": "demo-chat"}],
    })))
    assert keep_res["ok"] is True
    saved_cfg = next(c for c in window.providers if c.connection_id == "mask-guard")
    assert saved_cfg.api_key == "sk-original-real-secret-DMFe"

    # 6. Implicit preset env var (use: dashscope with no api_key) must never leak plaintext when adding a 2nd model
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-env-secret-must-not-hit-disk-4321")
    user_cfg_path = window.user_config_path
    user_cfg_path.parent.mkdir(parents=True, exist_ok=True)
    user_cfg_path.write_text(
        yaml.safe_dump({"providers": [{"use": "dashscope", "model": "qwen-plus"}]}, sort_keys=False),
        encoding="utf-8",
    )
    window._reload_model_config()
    bridge._provider_versions.clear()
    rows = bridge._build_provider_groups()
    ds_idx = next(i for i, r in enumerate(rows) if r["providerKey"] == "dashscope" and r["origin"] == "user")
    assert rows[ds_idx]["apiKey"] == "${DASHSCOPE_API_KEY}"

    add_model_res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": ds_idx,
        "providerKey": "dashscope",
        "providerId": rows[ds_idx]["id"],
        "displayName": "DashScope",
        "url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "protocol": "openai-compat",
        "apiKey": "",
        "models": [{"id": "qwen-plus"}, {"id": "qwen-max"}],
    })))
    assert add_model_res["ok"] is True
    disk_text = user_cfg_path.read_text(encoding="utf-8")
    assert "sk-env-secret-must-not-hit-disk-4321" not in disk_text
    assert "${DASHSCOPE_API_KEY}" in disk_text

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_html_provider_edit_keeps_key_input_blank_and_guards_toggle_and_bullets(window):
    """Editing an existing provider leaves #peKeyInput empty with masked placeholder and disables Show until typed."""
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    bridge = dialog.web_bridge
    loaded, ready = _wait_web_ready(view)
    assert loaded is True and ready is True

    add_res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": -1,
        "providerKey": "",
        "providerId": "dom-edit-key",
        "displayName": "DomEditKey",
        "url": "https://dom-edit.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": "sk-dom-secret-value-DMFe",
        "models": [{"id": "m1"}],
    })))
    assert add_res["ok"] is True
    bridge.push_external_providers()
    assert _wait_until(lambda: _run_js(
        view, "S.providers.some(p => p.id === 'dom-edit-key')",
    ) is True)

    assert window._settings_builder.show_named_category("models") is True
    QApplication.processEvents()

    init_info = json.loads(_run_js(view, """JSON.stringify((() => {
      const idx = S.providers.findIndex(p => p.id === 'dom-edit-key');
      const btn = document.querySelector(`[data-act="providerEdit"][data-i="${idx}"]`);
      if (btn) btn.click();
      const inp = document.querySelector('#peKeyInput');
      const toggle = document.querySelector('#peKeyToggle');
      const hint = document.querySelector('#peKeyHint');
      return {
        value: inp ? inp.value : null,
        placeholder: inp ? inp.placeholder : '',
        type: inp ? inp.type : '',
        toggleDisabled: toggle ? toggle.disabled : null,
        hintText: hint ? hint.textContent : '',
      };
    })())"""))
    assert init_info["value"] == ""
    assert "sk-••••••••DMFe" in init_info["placeholder"]
    assert init_info["type"] == "password"
    assert init_info["toggleDisabled"] is True
    assert "留空将沿用原密钥" in init_info["hintText"]

    # Typing a new key enables the Show/Hide toggle; pasting a 3-bullet masked string triggers bullet warning
    typed_info = json.loads(_run_js(view, """JSON.stringify((() => {
      const inp = document.querySelector('#peKeyInput');
      const toggle = document.querySelector('#peKeyToggle');
      const hint = document.querySelector('#peKeyHint');
      inp.value = 'sk-fresh-typed-key-123456';
      inp.dispatchEvent(new Event('input', { bubbles: true }));
      const enabledAfterType = !toggle.disabled;
      toggle.click();
      const shownType = inp.type;
      const shownBtn = toggle.textContent;
      inp.value = 'sk-•••DMFe';
      inp.dispatchEvent(new Event('input', { bubbles: true }));
      const bulletWarn = hint.textContent;
      const bulletWarnCls = hint.classList.contains('warn');
      inp.value = '';
      inp.dispatchEvent(new Event('input', { bubbles: true }));
      return {
        enabledAfterType,
        shownType,
        shownBtn,
        bulletWarn,
        bulletWarnCls,
        clearedDisabled: toggle.disabled,
        clearedType: inp.type,
      };
    })())"""))
    assert typed_info["enabledAfterType"] is True
    assert typed_info["shownType"] == "text"
    assert typed_info["shownBtn"] == "隐藏"
    assert "脱敏圆点" in typed_info["bulletWarn"]
    assert typed_info["bulletWarnCls"] is True
    assert typed_info["clearedDisabled"] is True
    assert typed_info["clearedType"] == "password"

    _run_js(view, "closeModal(); true;")
    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_web_settings_mid_reveal_theme_click_defers_and_chains_without_snap(window):
    """扩散动画尚未结束时点击另一主题卡，不应打断或硬跳，应在播完后无缝衔接新扩散，且不阻塞其他设置项保存。"""
    from dataclasses import replace
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme.desktop_theme_transition import (
        ThemeReveal,
        pending_theme_switch,
    )

    window.resize(960, 600)
    window.show()
    window._apply_settings(replace(window.preferences, theme="dark"), changed_fields={"theme"})
    QApplication.processEvents()
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    bridge = dialog.web_bridge
    loaded, ready = _wait_web_ready(view)
    assert loaded is True and ready is True
    assert window._settings_builder.show_named_category("appearance") is True
    assert _wait_until(lambda: _run_js(view, "Boolean(document.querySelector('[data-theme-v=\"light\"]'))") is True)

    orig_start_now = ThemeReveal._start_animation_now
    paused_once = {"done": False}

    def _pause_first_reveal(self):
        orig_start_now(self)
        if not paused_once["done"] and not self._finished:
            paused_once["done"] = True
            self.animation.pause()

    ThemeReveal._start_animation_now = _pause_first_reveal
    try:
        _run_js(view, "document.querySelector('[data-theme-v=\"light\"]').click(); true")
        assert _wait_until(lambda: paused_once["done"] and window._theme_reveal is not None, timeout_ms=4000)
        first_reveal = window._theme_reveal
        assert window.preferences.theme == "light"
        assert _run_js(view, "document.documentElement.dataset.theme") == "light"

        # 动画暂停在中途时点击深色卡：应进入单槽排队，绝不提前改主窗或 WebView 配色
        _run_js(view, "document.querySelector('[data-theme-v=\"dark\"]').click(); true")
        assert _wait_until(lambda: pending_theme_switch(window) == "dark", timeout_ms=3000)
        assert window._theme_reveal is first_reveal
        assert window.preferences.theme == "light"
        assert theme.current() == "light"
        assert _run_js(view, "document.documentElement.dataset.theme") == "light"
        assert _run_js(view, "document.querySelector('[data-theme-v=\"light\"]').classList.contains('on')") is True

        # 过渡期间修改非主题配置（如字号），应立即落盘且不冲掉已排队的主题目标
        non_theme_ack = json.loads(bridge.savePreferencesWithAck(json.dumps({
            "theme": "light",
            "fontSize": 16,
        })))
        assert non_theme_ack["ok"] is True
        assert non_theme_ack["deferred"] is False
        assert non_theme_ack["pendingTheme"] == "dark"
        assert window.preferences.chat_font_size == 16
        assert window._theme_reveal is first_reveal
        assert pending_theme_switch(window) == "dark"

        # 放行第一段扩散收尾：主窗应自动衔接第二段完整扩散切到深色
        _run_js(view, "window.__CP_LAST_THEME_REVEAL__ = null; true")
        first_reveal.finish()
        assert _wait_until(
            lambda: (
                window.preferences.theme == "dark"
                and theme.current() == "dark"
                and window._theme_reveal is None
                and _run_js(view, "document.documentElement.dataset.theme") == "dark"
            ),
            timeout_ms=6000,
        )
        assert pending_theme_switch(window) is None
        second_meta = json.loads(_run_js(view, "JSON.stringify(window.__CP_LAST_THEME_REVEAL__)"))
        assert second_meta["nextTheme"] == "dark"
        assert second_meta["syncHost"] is True
    finally:
        ThemeReveal._start_animation_now = orig_start_now
        if window._theme_reveal is not None:
            window._theme_reveal.finish(drain_pending=False)

    dialog.reject()
    QApplication.processEvents()


@pytest.mark.skipif(not web_settings_available(), reason="QtWebEngineWidgets unavailable")
def test_web_settings_mid_reveal_theme_cancel_and_same_polarity_system_queue(window, monkeypatch):
    """中途反悔点回当前主题应取消排队；排队目标为同明暗的「跟随系统」时播完后直接切换勾选不重播动画。"""
    from dataclasses import replace
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme.desktop_theme_transition import (
        ThemeReveal,
        pending_theme_switch,
    )

    orig_resolve = theme.resolve
    monkeypatch.setattr(
        theme,
        "resolve",
        lambda name, *, app=None: theme.LIGHT if name == theme.SYSTEM else orig_resolve(name, app=app),
    )

    window.resize(960, 600)
    window.show()
    window._apply_settings(replace(window.preferences, theme="dark"), changed_fields={"theme"})
    QApplication.processEvents()
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    view = dialog.web_view
    loaded, ready = _wait_web_ready(view)
    assert loaded is True and ready is True
    assert window._settings_builder.show_named_category("appearance") is True
    assert _wait_until(lambda: _run_js(view, "Boolean(document.querySelector('[data-theme-v=\"system\"]'))") is True)

    orig_start_now = ThemeReveal._start_animation_now
    pause_state = {"armed": True, "paused": False}

    def _pause_when_armed(self):
        orig_start_now(self)
        if pause_state["armed"] and not self._finished:
            pause_state["armed"] = False
            pause_state["paused"] = True
            self.animation.pause()

    ThemeReveal._start_animation_now = _pause_when_armed
    try:
        # 1) 点浅色 -> 中途点深色排队 -> 再点回浅色取消排队
        _run_js(view, "document.querySelector('[data-theme-v=\"light\"]').click(); true")
        assert _wait_until(lambda: pause_state["paused"] and window._theme_reveal is not None, timeout_ms=4000)
        reveal1 = window._theme_reveal

        _run_js(view, "document.querySelector('[data-theme-v=\"dark\"]').click(); true")
        assert _wait_until(lambda: pending_theme_switch(window) == "dark", timeout_ms=3000)

        _run_js(view, "document.querySelector('[data-theme-v=\"light\"]').click(); true")
        assert _wait_until(lambda: pending_theme_switch(window) is None, timeout_ms=3000)

        reveal1.finish()
        QApplication.processEvents()
        loop = QEventLoop()
        QTimer.singleShot(80, loop.quit)
        loop.exec()
        assert window._theme_reveal is None
        assert window.preferences.theme == "light"

        # 2) 回到深色后：点浅色 -> 中途点「跟随系统」(同为浅色) -> 播完后无多余二段扩散，勾选平滑落到跟随系统
        window._apply_settings(replace(window.preferences, theme="dark"), changed_fields={"theme"})
        assert _wait_until(lambda: _run_js(view, "S.theme") == "dark", timeout_ms=3000)
        pause_state["armed"] = True
        pause_state["paused"] = False
        _run_js(view, "document.querySelector('[data-theme-v=\"light\"]').click(); true")
        assert _wait_until(lambda: pause_state["paused"] and window._theme_reveal is not None, timeout_ms=4000)
        reveal2 = window._theme_reveal

        _run_js(view, "document.querySelector('[data-theme-v=\"system\"]').click(); true")
        assert _wait_until(lambda: pending_theme_switch(window) == "system", timeout_ms=3000)

        reveal2.finish()
        assert _wait_until(
            lambda: (
                window.preferences.theme == "system"
                and theme.current() == "light"
                and _run_js(view, "S.theme") == "system"
                and _run_js(view, "document.querySelector('[data-theme-v=\"system\"]').classList.contains('on')") is True
            ),
            timeout_ms=4000,
        )
        assert window._theme_reveal is None
        assert pending_theme_switch(window) is None
    finally:
        ThemeReveal._start_animation_now = orig_start_now
        if window._theme_reveal is not None:
            window._theme_reveal.finish(drain_pending=False)

    dialog.reject()
    QApplication.processEvents()
