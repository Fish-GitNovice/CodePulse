"""工具页的分层展示与分组开关必须落到同一份真实偏好配置（SettingsWebBridge）。"""
from __future__ import annotations

from dataclasses import replace
import json

from codepulse.config import project_config_path
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS
from codepulse.desktop.settings.desktop_tools_settings import CAPABILITIES
from codepulse.preferences import preferences_from_mapping
from test_desktop_model_settings import qapp, window  # noqa: F401


def open_tools_bridge(window):
    window._open_settings_now()
    page = window._settings_dialog
    assert page is not None
    assert window._settings_builder.show_named_category("tools") is True
    return page, page.web_bridge


def test_tools_page_starts_with_capabilities_and_builtin_catalog(window):
    page, bridge = open_tools_bridge(window)
    catalog = bridge.build_initial_state()["toolsCatalog"]
    assert {c["key"] for c in catalog["capabilities"]} == {key for key, *_ in CAPABILITIES}
    all_tools = {t["id"] for g in catalog["groups"] for t in g["items"]}
    assert all_tools == set(BUILTIN_TOOLS)
    titles = {t["title"] for g in catalog["groups"] for t in g["items"]}
    assert "创建与写入文件" in titles and "修改文件内容" in titles
    page.reject()


def test_capability_changes_save_and_survive_reopening_without_changing_permissions(window):
    page, bridge = open_tools_bridge(window)
    permission = window.preferences.permission_mode
    before = set(window.enabled_tools)
    names = {"web_search", "web_fetch", "get_weather"}
    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({"enabledTools": sorted(before - names)})))
    assert ack["ok"] is True
    assert set(window.enabled_tools) == before - names
    assert window.preferences.permission_mode == permission
    page.reject()

    page, bridge = open_tools_bridge(window)
    assert set(bridge.build_initial_state()["enabledTools"]) == before - names
    assert set(window.enabled_tools) == before - names
    page.reject()


def test_existing_partial_group_is_preserved_and_cannot_save_empty_set(window):
    initial = ("read", "web_search")
    window._apply_settings(replace(window.preferences, enabled_tools=initial))
    page, bridge = open_tools_bridge(window)
    assert set(bridge.build_initial_state()["enabledTools"]) == set(initial)

    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({"enabledTools": ["read", "web_search", "web_fetch", "get_weather"]})))
    assert ack["ok"] is True
    assert {"web_search", "web_fetch", "get_weather"} <= window.enabled_tools

    ack2 = json.loads(bridge.savePreferencesWithAck(json.dumps({"enabledTools": ["read"]})))
    assert ack2["ok"] is True
    assert window.enabled_tools == {"read"}

    # 空工具集不得被保存为全空（至少保底保留 read 或有效内置工具）
    bridge.savePreferencesWithAck(json.dumps({"enabledTools": []}))
    assert bool(window.enabled_tools)
    page.reject()


def test_advanced_changes_preserve_other_settings_and_project_config(window):
    page, bridge = open_tools_bridge(window)
    config_path = project_config_path(window.project)
    configuration = config_path.read_bytes()
    permission = window.preferences.permission_mode

    updated = sorted((set(window.enabled_tools) - {"web_fetch"}) | {"start_preview"})
    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({"enabledTools": updated})))
    assert ack["ok"] is True
    assert "web_fetch" not in window.enabled_tools
    assert "start_preview" in window.enabled_tools
    assert "start_preview" in preferences_from_mapping(
        {"enabled_tools": list(window.preferences.enabled_tools)}, 1
    ).enabled_tools
    assert window.preferences.permission_mode == permission
    assert config_path.read_bytes() == configuration
    page.reject()


def test_failed_group_save_keeps_existing_enabled_tools(window, monkeypatch):
    from codepulse.desktop.shell import desktop_panels

    page, bridge = open_tools_bridge(window)
    before = set(window.enabled_tools)
    monkeypatch.setattr(
        desktop_panels,
        "save_window_preferences",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({"enabledTools": ["read"]})))
    assert ack["ok"] is False
    assert set(window.enabled_tools) == before
    page.reject()
