"""Tests for the built-in optional provider-quota desktop plugin."""
from __future__ import annotations

from dataclasses import replace
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEventLoop, QSettings, QTimer
from PySide6.QtWidgets import QApplication, QPushButton

from codepulse import quota_feature
from codepulse.config import ProviderConfig
from codepulse.desktop.plugins import builtin_quota, registry
from codepulse.desktop.settings.desktop_plugins import installed_plugins, open_plugin_configuration
from codepulse.desktop.settings.desktop_settings_web import SettingsWebBridge
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.desktop.shell import desktop_panels
from codepulse.preferences import Preferences, load_preferences, save_preferences
from test_desktop_model_settings import qapp, window  # noqa: F401


@pytest.fixture(autouse=True)
def _reset_quota_flag():
    quota_feature.reset_for_tests(False)
    yield
    quota_feature.reset_for_tests(False)


def _wait_web_ready(view, *, timeout_ms: int = 12000):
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


def _wait_until(predicate, *, timeout_ms: int = 5000) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        loop = QEventLoop()
        QTimer.singleShot(30, loop.quit)
        loop.exec()
    return bool(predicate())


# ── 1. quota_feature flag ──────────────────────────────────────────────────


def test_quota_feature_flag_round_trip():
    assert quota_feature.is_enabled() is False
    quota_feature.set_enabled(True)
    assert quota_feature.is_enabled() is True
    quota_feature.reset_for_tests()
    assert quota_feature.is_enabled() is False


# ── 2. has_legacy_quota_data ───────────────────────────────────────────────


def test_has_legacy_quota_data_detection(monkeypatch, tmp_path):
    from codepulse import userdirs

    monkeypatch.setattr(userdirs, "path", lambda *parts: tmp_path.joinpath(*parts))
    assert quota_feature.has_legacy_quota_data() is False

    # Empty directories / empty JSON objects must NOT trigger migration
    (tmp_path / "quota_browser_profiles").mkdir()
    (tmp_path / "provider_quotas.json").write_text('{"budgets": {}, "customEndpoints": {}}', encoding="utf-8")
    (tmp_path / "quota_vault").mkdir()
    (tmp_path / "quota_vault" / "quota_cookies.v1.json").write_text("{}", encoding="utf-8")
    assert quota_feature.has_legacy_quota_data() is False

    # Non-empty budgets triggers True
    (tmp_path / "provider_quotas.json").write_text('{"budgets": {"p1": {"limit": 100}}, "customEndpoints": {}}', encoding="utf-8")
    assert quota_feature.has_legacy_quota_data() is True
    (tmp_path / "provider_quotas.json").unlink()

    # Non-empty cookie vault triggers True
    (tmp_path / "quota_vault" / "quota_cookies.v1.json").write_text('{"p1": {"domain": "example.com"}}', encoding="utf-8")
    assert quota_feature.has_legacy_quota_data() is True
    (tmp_path / "quota_vault" / "quota_cookies.v1.json").unlink()

    # Non-empty browser profile subdir triggers True
    (tmp_path / "quota_browser_profiles" / "abc123").mkdir()
    assert quota_feature.has_legacy_quota_data() is True


# ── 3. Preferences round-trip & migration without overwriting other prefs ──


def test_legacy_quota_migration_preserves_other_preferences_when_qsettings_empty(monkeypatch, tmp_path):
    from codepulse import userdirs

    monkeypatch.setattr(userdirs, "path", lambda *parts: tmp_path.joinpath(*parts))
    (tmp_path / "provider_quotas.json").write_text('{"budgets": {"p1": {"limit": 500}}}', encoding="utf-8")

    # Case A: QSettings empty + seed=True (project has custom preferences)
    ini_seed = QSettings(str(tmp_path / "empty_seed.ini"), QSettings.Format.IniFormat)
    proj_prefs = Preferences(theme="dark", show_usage=False, code_font_size=16, provider_quota_enabled=False)
    migrated = desktop_panels._apply_stored_preferences(proj_prefs, ini_seed, 1, persist=True, seed=True)
    assert migrated.provider_quota_enabled is True
    # Project preferences MUST NOT be overwritten with Preferences() defaults!
    assert migrated.theme == "dark"
    assert migrated.show_usage is False
    assert migrated.code_font_size == 16
    assert ini_seed.value(desktop_panels._preference_key("provider_quota_enabled")) in (True, "true")

    # Explicit opt-out in QSettings must NOT re-migrate even with legacy data on disk
    ini_seed.setValue(desktop_panels._preference_key("provider_quota_enabled"), False)
    opted_out = desktop_panels._apply_stored_preferences(proj_prefs, ini_seed, 1, persist=True, seed=True)
    assert opted_out.provider_quota_enabled is False

    # Case B: QSettings empty + seed=False -> persists ONLY provider_quota_enabled, not unrelated defaults
    ini_noseed = QSettings(str(tmp_path / "empty_noseed.ini"), QSettings.Format.IniFormat)
    migrated_ns = desktop_panels._apply_stored_preferences(proj_prefs, ini_noseed, 1, persist=True, seed=False)
    assert migrated_ns.provider_quota_enabled is True
    assert migrated_ns.theme == "dark"
    assert ini_noseed.contains(desktop_panels._preference_key("provider_quota_enabled")) is True
    assert ini_noseed.contains(desktop_panels._preference_key("show_usage")) is False

    # YAML save/load round-trip
    yaml_path = tmp_path / "settings.yaml"
    save_preferences(yaml_path, Preferences(provider_quota_enabled=True))
    assert load_preferences(yaml_path, 1).provider_quota_enabled is True


# ── 4. Plugin registration & real click on pluginSwitch_provider-quota ─────


def test_plugin_registered_and_real_switch_click_in_plugins_page(window):
    registry.ensure_discovered()
    plugin = registry.get_plugin("provider-quota")
    assert plugin is not None
    assert getattr(plugin, "can_uninstall", True) is False
    assert any(p.key == "provider-quota" for p in installed_plugins())

    window._apply_settings(
        replace(window.preferences, provider_quota_enabled=False),
        changed_fields={"provider_quota_enabled"},
        announce=False,
    )
    assert plugin.is_enabled(window) is False
    assert quota_feature.is_enabled() is False

    window._open_plugins()
    QApplication.processEvents()
    page = window._plugins_page
    assert page is not None
    sw = page.findChild(SettingsSwitch, "pluginSwitch_provider-quota")
    assert sw is not None
    assert sw.isChecked() is False

    # Real UI switch click to enable
    sw.click()
    QApplication.processEvents()
    assert window.preferences.provider_quota_enabled is True
    assert quota_feature.is_enabled() is True
    assert plugin.is_enabled(window) is True

    # Real UI switch click to disable
    sw.click()
    QApplication.processEvents()
    assert window.preferences.provider_quota_enabled is False
    assert quota_feature.is_enabled() is False


# ── 5. Bridge gating & zero-cost disabled build_initial_state ──────────────


def test_disabled_bridge_gates_slots_and_skips_usage_and_import(window, monkeypatch):
    window._apply_settings(
        replace(window.preferences, provider_quota_enabled=False),
        changed_fields={"provider_quota_enabled"},
        announce=False,
    )
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    bridge = dialog.web_bridge
    assert bridge is not None

    usage_calls = {"n": 0}
    monkeypatch.setattr(
        bridge,
        "_usage_projects_for_quota",
        lambda: (usage_calls.__setitem__("n", usage_calls["n"] + 1) or []),
    )

    # Track whether build_initial_state tries to import codepulse.provider_quota
    orig_mod = sys.modules.pop("codepulse.provider_quota", None)
    try:
        state = bridge.build_initial_state()
        assert state["quotaEnabled"] is False
        assert state["providerQuotas"] == {}
        assert usage_calls["n"] == 0
        assert "codepulse.provider_quota" not in sys.modules
    finally:
        if orig_mod is not None:
            sys.modules["codepulse.provider_quota"] = orig_mod

    # Slots must reject when disabled
    for raw in (
        bridge.saveProviderQuotaConfig(json.dumps({"providerId": "p1"})),
        bridge.openQuotaConsole("https://platform.deepseek.com/usage"),
        bridge.openQuotaLogin("p1"),
        bridge.clearQuotaLogin("p1"),
    ):
        res = json.loads(raw)
        assert res["ok"] is False
        assert "未启用" in res["error"]

    # Refresh slots must be no-ops without calling query_provider_quota
    q_calls = {"n": 0}
    from codepulse import provider_quota as pq

    monkeypatch.setattr(pq, "query_provider_quota", lambda *_a, **_kw: q_calls.__setitem__("n", q_calls["n"] + 1))
    bridge.refreshProviderQuota("any", True, "q_off_1")
    bridge.refreshAllProviderQuotas(True, "q_off_2")
    time.sleep(0.05)
    assert q_calls["n"] == 0

    dialog.reject()


# ── 6. Lazy import in fresh subprocess & deleteProvider cleanup exception ──


def test_lazy_import_and_delete_provider_cleans_assets_when_disabled(monkeypatch, tmp_path):
    # A) Subprocess check: importing desktop_settings_web does NOT import provider_quota*
    probe = (
        "import sys; "
        "import codepulse.desktop.settings.desktop_settings_web; "
        "assert 'codepulse.provider_quota' not in sys.modules; "
        "assert 'codepulse.provider_quota_cookie' not in sys.modules; "
        "assert 'codepulse.desktop.settings.desktop_quota_login' not in sys.modules; "
        "print('OK')"
    )
    run = subprocess.run(
        [sys.executable, "-c", probe],
        text=True,
        capture_output=True,
        check=False,
    )
    assert run.returncode == 0, f"Lazy import failed: {run.stderr}"

    # B) Even when plugin is OFF, deleteProvider MUST still purge cookies, profile & budgets
    from codepulse import provider_quota as pq
    from codepulse import provider_quota_cookie as pqc
    from codepulse import userdirs

    monkeypatch.setattr(userdirs, "path", lambda *parts: tmp_path.joinpath(*parts))

    cfg_a = ProviderConfig(name="prov-a", protocol="openai-compat", api_key="sk-a", model="m1", base_url="https://a.example/v1", connection_id="prov-a")
    cfg_b = ProviderConfig(name="prov-b", protocol="openai-compat", api_key="sk-b", model="m2", base_url="https://b.example/v1", connection_id="prov-b")
    groups_state = [
        {"id": "prov-a", "items": [cfg_a], "raw_key": "sk-a", "masked_key": "sk-a", "origin": "user", "untrusted": False},
        {"id": "prov-b", "items": [cfg_b], "raw_key": "sk-b", "masked_key": "sk-b", "origin": "user", "untrusted": False},
    ]

    pqc.save_provider_cookies("prov-a", "sid=old", domain="a.example")
    prof_dir = tmp_path / "quota_browser_profiles" / pqc.safe_profile_dirname("prov-a")
    prof_dir.mkdir(parents=True)
    (prof_dir / "Cookies").write_text("db", encoding="utf-8")
    pq.save_provider_budget("prov-a", 100_000)

    bridge = SimpleNamespace(
        _provider_groups=groups_state,
        _open_quota_dialogs={},
        _window=SimpleNamespace(_model_runtime=None, preferences=Preferences(provider_quota_enabled=False)),
        _quota_enabled=lambda: False,
        _load_disabled_providers=lambda: set(),
        _save_disabled_providers=lambda _s: None,
        _persist_all_provider_groups=lambda new_groups, *, origins=None: (groups_state.__setitem__(slice(None), new_groups) or (True, "")),
        _build_provider_groups=lambda: [{"id": g["id"], "url": g["items"][0].base_url or "", "enabled": True} for g in groups_state],
        _build_provider_quotas_state=lambda _rows: {},
    )
    bridge._close_quota_login_dialog = lambda pid, *, clear_profile=False: SettingsWebBridge._close_quota_login_dialog(
        bridge, pid, clear_profile=clear_profile
    )
    bridge._invalidate_quota_if_loaded = lambda pid=None, extra_rate_limit_keys=(): SettingsWebBridge._invalidate_quota_if_loaded(
        bridge, pid, extra_rate_limit_keys=extra_rate_limit_keys
    )

    res = json.loads(SettingsWebBridge.deleteProvider(bridge, 0))
    assert res["ok"] is True
    assert pqc.load_provider_cookie_session("prov-a") is None
    assert not prof_dir.exists()
    assert "prov-a" not in pq.load_quota_settings().budgets


def test_clear_all_quota_logins_removes_orphaned_profiles_and_closes_dialogs(monkeypatch, tmp_path):
    from codepulse import provider_quota_cookie as pqc
    from codepulse import userdirs
    from codepulse.desktop.plugins.builtin_quota import clear_all_quota_logins

    monkeypatch.setattr(userdirs, "path", lambda *parts: tmp_path.joinpath(*parts))

    pqc.save_provider_cookies("prov-cookie", "sid=1", domain="example.com")
    orphan_dir = tmp_path / "quota_browser_profiles" / pqc.safe_profile_dirname("prov-orphan")
    orphan_dir.mkdir(parents=True)
    (orphan_dir / "Cookies").write_text("stale", encoding="utf-8")

    closed: list[tuple[str, bool]] = []
    pushed: list[bool] = []
    bridge = SimpleNamespace(
        _open_quota_dialogs={"prov-cookie": object()},
        _close_quota_login_dialog=lambda pid, *, clear_profile=False: (
            closed.append((pid, clear_profile))
            or bridge._open_quota_dialogs.pop(pid, None)
        ),
        push_external_quota_state=lambda: pushed.append(True),
    )
    win = SimpleNamespace(_settings_dialog=SimpleNamespace(web_bridge=bridge))

    removed = clear_all_quota_logins(win)
    assert removed >= 2
    assert closed == [("prov-cookie", True)]
    assert pushed == [True]
    assert pqc.load_provider_cookie_session("prov-cookie") is None
    assert not orphan_dir.exists()
    assert not list((tmp_path / "quota_browser_profiles").iterdir())


# ── 7. LLM header hook ─────────────────────────────────────────────────────


def test_llm_stream_header_hook_respects_feature_flag(monkeypatch):
    # Subprocess check: calling record_stream_headers_if_enabled while off does NOT import provider_quota
    probe = (
        "import sys; "
        "from types import SimpleNamespace; "
        "from codepulse import quota_feature; "
        "quota_feature.reset_for_tests(False); "
        "quota_feature.record_stream_headers_if_enabled(SimpleNamespace(), 'conn1', include_host=False); "
        "assert 'codepulse.provider_quota' not in sys.modules; "
        "print('OK')"
    )
    run = subprocess.run([sys.executable, "-c", probe], text=True, capture_output=True, check=False)
    assert run.returncode == 0, f"Hook imported provider_quota while off: {run.stderr}"

    # When enabled, delegates to record_stream_response_headers
    from codepulse import provider_quota as pq

    recorded: list[tuple] = []
    monkeypatch.setattr(
        pq,
        "record_stream_response_headers",
        lambda stream, *keys, include_host=True: recorded.append((stream, keys, include_host)),
    )
    fake_stream = SimpleNamespace(response=SimpleNamespace(headers={"x-ratelimit-remaining-tokens": "100"}))
    quota_feature.set_enabled(False)
    quota_feature.record_stream_headers_if_enabled(fake_stream, "c1", "n1", include_host=False)
    assert recorded == []

    quota_feature.set_enabled(True)
    quota_feature.record_stream_headers_if_enabled(fake_stream, "c1", "n1", include_host=False)
    assert len(recorded) == 1
    assert recorded[0] == (fake_stream, ("c1", "n1"), False)


# ── 8. External toggle syncs bridge._preferences & emits externalStateSync ─


def test_external_toggle_syncs_bridge_preferences_and_emits_patch(window):
    window._apply_settings(
        replace(window.preferences, provider_quota_enabled=False),
        changed_fields={"provider_quota_enabled"},
        announce=False,
    )
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    bridge = dialog.web_bridge
    assert bridge is not None
    loaded, ready = _wait_web_ready(dialog.web_view)
    assert loaded is True and ready is True

    patches: list[dict] = []
    bridge.externalStateSync.connect(lambda raw: patches.append(json.loads(raw)))

    # Enable via plugin runtime helper while Web settings dialog is open
    assert builtin_quota.set_provider_quota_enabled(window, True) is True
    QApplication.processEvents()
    assert bridge.current_preferences().provider_quota_enabled is True
    assert window.preferences.provider_quota_enabled is True
    assert any(p.get("quotaEnabled") is True and "providerQuotas" in p for p in patches)

    # Disable again -> bridge._preferences stays in sync and quotaEnabled=False is pushed
    patches.clear()
    assert builtin_quota.set_provider_quota_enabled(window, False) is True
    QApplication.processEvents()
    assert bridge.current_preferences().provider_quota_enabled is False
    assert window.preferences.provider_quota_enabled is False
    assert any(p.get("quotaEnabled") is False and p.get("providerQuotas") == {} for p in patches)

    dialog.reject()


# ── 9. Config page & reopening cached Web settings page after toggle ───────


def test_config_page_toggle_updates_reopened_cached_web_settings(window):
    window._apply_settings(
        replace(window.preferences, provider_quota_enabled=False),
        changed_fields={"provider_quota_enabled"},
        announce=False,
    )
    # 1) Open Web settings first and close it so it enters _settings_cache
    window._open_settings_now()
    QApplication.processEvents()
    dialog1 = window._settings_dialog
    assert dialog1 is not None
    loaded, ready = _wait_web_ready(dialog1.web_view)
    assert loaded is True and ready is True
    assert window._settings_builder.show_named_category("account") is True
    QApplication.processEvents()
    has_sec_off = _run_js(dialog1.web_view, "Boolean(document.querySelector('#quotaSec'))")
    assert has_sec_off is False
    dialog1.reject()
    QApplication.processEvents()

    # 2) Open native Qt plugin config page for provider-quota & toggle ON
    open_plugin_configuration(window, "provider-quota")
    QApplication.processEvents()
    cfg_page = window._settings_dialog
    assert cfg_page is not None
    assert getattr(cfg_page, "_plugin_id", None) == "provider-quota"
    sw = cfg_page.findChild(SettingsSwitch, "quotaPluginSwitch")
    refresh_btn = cfg_page.findChild(QPushButton, "quotaPluginRefreshAll")
    assert sw is not None and refresh_btn is not None
    assert sw.isChecked() is False
    assert refresh_btn.isEnabled() is False

    sw.click()
    QApplication.processEvents()
    assert window.preferences.provider_quota_enabled is True
    assert refresh_btn.isEnabled() is True

    # 3) Close plugin config page and reopen cached Web settings -> #quotaSec appears!
    cfg_page.reject()
    QApplication.processEvents()
    window._open_settings_now()
    QApplication.processEvents()
    dialog2 = window._settings_dialog
    assert dialog2 is not None
    assert window._settings_builder.show_named_category("account") is True
    assert _wait_until(lambda: _run_js(dialog2.web_view, "Boolean(document.querySelector('#quotaSec'))") is True)

    # 4) Close Web settings, toggle OFF in config page, reopen cached Web settings -> #quotaSec removed!
    dialog2.reject()
    QApplication.processEvents()
    open_plugin_configuration(window, "provider-quota")
    QApplication.processEvents()
    cfg_page2 = window._settings_dialog
    sw2 = cfg_page2.findChild(SettingsSwitch, "quotaPluginSwitch")
    assert sw2 is not None and sw2.isChecked() is True
    sw2.click()
    QApplication.processEvents()
    assert window.preferences.provider_quota_enabled is False
    cfg_page2.reject()
    QApplication.processEvents()

    window._open_settings_now()
    QApplication.processEvents()
    dialog3 = window._settings_dialog
    assert dialog3 is not None
    assert window._settings_builder.show_named_category("account") is True
    assert _wait_until(lambda: _run_js(dialog3.web_view, "Boolean(document.querySelector('#quotaSec'))") is False)
    dialog3.reject()


# ── 10. In-flight worker dropped when plugin disabled mid-flight ───────────


def test_inflight_worker_does_not_emit_after_plugin_disabled(monkeypatch):
    from codepulse import provider_quota as pq

    started = threading.Event()
    release = threading.Event()
    emitted: list[str] = []
    enabled_state = {"on": True}

    def slow_query(*_a, **_kw):
        started.set()
        release.wait(timeout=3)
        return {"providerId": "p_inflight", "status": "ok", "headline": "¥20.00"}

    monkeypatch.setattr(pq, "query_provider_quota", slow_query)

    dummy = SimpleNamespace(
        providerQuotaDone=object(),
        _quota_enabled=lambda: enabled_state["on"],
        _resolve_quota_api_key=SettingsWebBridge._resolve_quota_api_key,
        _load_disabled_providers=lambda: set(),
        _usage_projects_for_quota=lambda: [],
        _emit_if_alive=lambda _sig, req_id, _raw: emitted.append(req_id),
    )
    grp = {
        "id": "p_inflight",
        "items": [ProviderConfig(name="ds", protocol="openai-compat", api_key="sk-key", model="deepseek-chat")],
        "raw_key": "sk-key",
    }
    SettingsWebBridge._spawn_quota_query(dummy, grp, force=True, req_id="q_mid")
    assert started.wait(timeout=3)

    # Disable plugin mid-flight
    enabled_state["on"] = False
    builtin_quota.sync_provider_quota_runtime(SimpleNamespace(_settings_dialog=None), False)
    release.set()
    time.sleep(0.15)
    assert emitted == []


# ── 11. clear_all_provider_quota_settings preserves file & unknown keys ────


def test_clear_all_provider_quota_settings_preserves_file_and_unknown_schema(tmp_path):
    from codepulse import provider_quota as pq

    cfg_path = tmp_path / "provider_quotas.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "budgets": {"p1": {"limit": 1000, "unit": "tokens", "period": "month"}},
                "customEndpoints": {"p1": {"url": "https://api.example.com/bal", "jsonPath": "data.bal"}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    pq._store_cache("p1", {"providerId": "p1", "status": "ok"}, 60.0)

    assert pq.clear_all_provider_quota_settings(path=cfg_path) is True
    assert cfg_path.is_file()
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw["schemaVersion"] == 2
    assert raw["budgets"] == {}
    assert raw["customEndpoints"] == {}
    assert pq.get_cached_quota("p1") is None
    # Calling again when already empty returns False
    assert pq.clear_all_provider_quota_settings(path=cfg_path) is False


def _wait_for_initial_page(dlg):
    loop = QEventLoop()
    loaded = []
    dlg._web_view.loadFinished.connect(lambda ok: (loaded.append(ok), loop.quit()))
    QTimer.singleShot(8000, loop.quit)
    loop.exec()
    assert loaded == [True]


def test_quota_picker_filters_and_confirms_same_record(qapp, tmp_path, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile, resolve_recipe_value

    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path)
    chosen = []
    dlg = login.QuotaLoginDialog(
        None, provider_id="test-picker", provider_name="测试",
        profile_cfg=ConsoleProfile(login_url="about:blank", cookie_domains=("example.com",)),
        model="qwen-plus",
    )
    dlg._poll_timer.stop()
    _wait_for_initial_page(dlg)
    dlg._auto_opened = True
    dlg._captured_cookies = {"test": "fixture"}
    monkeypatch.setattr(dlg, "_persist_and_finish", lambda **kwargs: chosen.append(kwargs))
    dlg.resize(1024, 690)
    dlg.show()
    payload = {
        "coupons": [
            {"couponNo": f"1234{i:04}", "voucherBalance": i, "model": "qwen-plus-max",
             "currency": "CNY", "status": "active"} for i in range(1, 26)
        ] + [{"couponNo": "12349876", "voucherBalance": 105.814, "model": "qwen-plus",
              "isInUse": True, "productName": "推理抵扣券", "currency": "CNY"}],
        "cashBalance": "80.12", "currency": "CNY",
        "apiKeys": [{"id": "key-1", "limit_remaining": 3.5, "currency": "USD"}],
    }

    def refresh():
        dlg._ingest_captures(json.dumps([{
            "url": "https://test.example.com/fees", "method": "GET", "body": json.dumps(payload),
        }]))
        dlg._show_confirm_bar("{}", list(dlg._api_candidates.values()))
        QApplication.processEvents()

    picker = dlg._picker
    try:
        refresh()
        assert picker.save.isEnabled() and picker.list.currentRow() == 0
        assert not picker.search.isVisible() and picker.list.count() == 3
        assert not picker.manual.isVisible()
        assert "使用中" in picker.list.item(0).text()
        assert "推理抵扣券" in picker.list.item(0).text()
        assert "使用中" not in picker.list.item(1).text()
        picker.expand.click()
        assert picker.search.isVisible() and not picker.save.isEnabled()
        picker.matched.click()
        assert picker.list.count() == 1
        QTest.mouseClick(picker.list.viewport(), Qt.MouseButton.LeftButton,
                         pos=picker.list.visualItemRect(picker.list.item(0)).center())
        assert picker.save.isEnabled()
        picker.search.setText("no-match")
        assert not picker.save.isEnabled() and picker.empty.isVisible()
        picker.search.clear()
        picker.matched.click()
        tabs = {b.text(): b for b in picker.group.buttons()}
        tabs["密钥"].click()
        assert picker.list.count() == 1 and "$3.50" in picker.list.item(0).text()
        tabs["账户"].click()
        assert picker.list.count() == 1 and "80.12" in picker.list.item(0).text()
        tabs["套餐与券"].click()
        picker.search.setText("9876")
        assert picker.list.count() == 1
        picker.list.setCurrentRow(0)
        picker.save.click()
        assert dlg._saved_snapshot["amount"] == 105.814
        assert dlg._saved_snapshot["selection"] == "binding"
        recipe = chosen[0]["auto_recipes"][0]
        payload["coupons"].reverse()
        assert resolve_recipe_value(payload, recipe) == (105.814, "ok")
        payload["coupons"][0]["expired"] = True
        assert resolve_recipe_value(payload, recipe) == (None, "not_found")
        refresh()
        assert not picker.save.isEnabled() and not picker.visible_records
        dlg._menu.actions()[0].trigger()
        assert picker.input.isVisible()
        picker.input.setText("2026-01-01")
        assert not picker.save.isEnabled()
        picker.input.setText("$10")
        assert picker.save.isEnabled()
        picker.save.click()
        assert dlg._saved_snapshot["selection"] == "snapshot"
        assert chosen[-1]["auto_recipes"] == []
        picker.manual.click()
        picker.expand.click()
        assert not picker.save.isEnabled()
        assert not picker.search.isVisible()
    finally:
        dlg.reject()
        QApplication.processEvents()


def test_picker_rejects_changed_account_and_duplicate_record_before_save(qapp, tmp_path, monkeypatch):
    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile

    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path)
    dlg = login.QuotaLoginDialog(
        None, provider_id="test-quota-switch", provider_name="测试",
        profile_cfg=ConsoleProfile(login_url="about:blank", cookie_domains=("example.com",)),
        model="qwen-plus",
    )
    dlg._poll_timer.stop()
    dlg.show()
    saved = []
    monkeypatch.setattr(dlg, "_persist_and_finish", lambda **kwargs: saved.append(kwargs))

    def update(account, number, repeat=1):
        row = {"couponNo": number, "voucherBalance": 5, "model": "qwen-plus", "isInUse": True}
        dlg._ingest_captures(json.dumps([{
            "url": f"https://test.example.com/fees?account={account}",
            "method": "GET", "body": json.dumps({"coupons": [row] * repeat}),
        }]))

    try:
        _wait_for_initial_page(dlg)
        dlg._auto_opened = True
        dlg._captured_cookies = {"test": "fixture"}
        update("a", "101")
        dlg._show_confirm_bar("{}", list(dlg._api_candidates.values()))
        assert dlg._selected["matchValue"] == "101"
        update("b", "202")
        dlg._picker.save.click()
        assert not saved and not dlg._picker.save.isEnabled()
        dlg._show_confirm_bar("{}", list(dlg._api_candidates.values()))
        assert len(dlg._picker.records) == 1 and dlg._selected["matchValue"] == "202"
        update("b", "202", repeat=2)
        dlg._picker.save.click()
        assert not saved and dlg._picker.error.isVisible()
    finally:
        dlg.reject()
        QApplication.processEvents()


def test_quota_navigation_timeout_and_manual_save(qapp, tmp_path, monkeypatch):
    from codepulse import provider_quota as quota
    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile

    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path)
    pid = "test-quota-lifecycle"
    dlg = login.QuotaLoginDialog(
        None, provider_id=pid, provider_name="测试",
        profile_cfg=ConsoleProfile(login_url="about:blank", cookie_domains=("example.com",), adapter="fixture"),
        model="qwen-plus",
    )
    dlg._poll_timer.stop()
    completed = []
    dlg.completed.connect(completed.append)
    dlg.show()
    picker = dlg._picker
    try:
        _wait_for_initial_page(dlg)
        dlg._auto_opened = True
        dlg._ingest_captures(json.dumps([{
            "url": "https://test.example.com/fees", "body": '{"cashBalance":45,"currency":"CNY"}',
        }]))
        dlg._show_confirm_bar("{}", list(dlg._api_candidates.values()))
        assert picker.list.count() == 1
        picker.expand.click()
        picker.search.setText("45")
        picker.list.setCurrentRow(0)
        assert picker.save.isEnabled()
        pending = []
        monkeypatch.setattr(dlg._web_page, "runJavaScript", lambda script, callback: pending.append(callback))
        dlg._choose.click()
        assert dlg._reading and not dlg._auto_button.isEnabled()
        pending.pop()("[]")
        previous_page = pending.pop()
        dlg._web_view.loadStarted.emit()
        previous_page('{"candidates":[{"headline":"¥45","amount":45}]}')
        assert not dlg._reading and not dlg._api_candidates and not dlg._raw_captures
        assert dlg._selected is None and not picker.save.isEnabled() and not picker.isVisible()
        assert not picker.search.text() and not picker.expand.isChecked()
        dlg._choose.click()
        assert dlg._read_timer.isActive()
        dlg._read_timer.timeout.emit()
        assert dlg._choose.isEnabled() and dlg._auto_button.isEnabled()
        assert dlg._clear_button.isEnabled() and not picker.save.isEnabled()
        pending.pop()("[]")
        assert not pending and not picker.isVisible()
        dlg._menu.actions()[0].trigger()
        picker.input.setText("10 次")
        picker.cancel.click()
        assert not picker.manual.isChecked() and not picker.input.text()
        dlg._menu.actions()[0].trigger()
        picker.input.setText("500 次")
        picker.save.click()
        picker.save.click()
        assert completed == [pid], picker.error.text()
        quota.invalidate_quota_cache(pid)
        result = quota.query_provider_quota(
            pid, provider_key="deepseek", base_url="https://api.deepseek.com", api_key="fixture",
            settings_path=tmp_path / "config.json", vault_dir=tmp_path, force=True,
            http_get=lambda *_: pytest.fail("manual snapshot must survive without a network request"),
        )
        assert result["source"] == "cookie_snapshot"
        assert result["remaining"] == 500 and result["unit"] == "calls"
    finally:
        quota.invalidate_quota_cache(pid)
        if not dlg._closing:
            dlg.reject()
        QApplication.processEvents()


def test_quota_picker_never_preselects_incomplete_or_ambiguous_matches(qapp):
    from codepulse.desktop.settings.quota_picker import QuotaPicker, matches_model

    picker = QuotaPicker("qwen-plus")
    record = {
        "headline": "¥80", "kind": "voucher", "label": "抵扣券",
        "meta": {"inUse": True, "models": ["qwen-plus"]},
    }
    excluded = {**record, "meta": {"inUse": True, "scope": "不适用于 qwen-plus"}}
    assert not matches_model(excluded, "qwen-plus")
    qualified = {"meta": {"models": ["vendor-a/qwen-plus"]}}
    assert not matches_model(qualified, "vendor-b/qwen-plus")
    assert matches_model(qualified, "vendor-a/qwen-plus")
    assert matches_model(qualified, "qwen-plus")
    for candidates in (
        [excluded],
        [{**record, "meta": {"inUse": True, "scope": "qwen-plus 通用券"}}],
        [record, {**record, "headline": "¥50"}],
        [{**record, "partialResults": True}],
    ):
        picker.populate(candidates)
        assert picker.list.currentRow() == -1
    assert "仅显示部分结果" in picker.context.text()
    picker.populate([record])
    assert picker.list.currentRow() == 0 and "仅显示部分结果" not in picker.context.text()
    picker.close()


def test_scnet_visible_table_survives_401(qapp, tmp_path, monkeypatch):
    from PySide6.QtTest import QTest

    from codepulse import provider_quota as quota
    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile

    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path)
    pid = "scnet-visible"
    dlg = login.QuotaLoginDialog(
        None, provider_id=pid, provider_name="测试",
        model="GLM-5.3-Flash",
        profile_cfg=ConsoleProfile(login_url="about:blank", cookie_domains=("scnet.cn",), adapter="scnet_cookie"),
    )
    dlg._poll_timer.stop()
    dlg.show()
    done = []
    dlg.completed.connect(done.append)
    try:
        _wait_for_initial_page(dlg)
        dlg._captured_cookies = {"fixture": "1"}
        html = """<p>免费额度 有可用额度条数 4 条</p><table>
            <tr><th>序号</th><th>可用模型</th><th>额度余量</th><th>状态</th></tr>"""
        for i, (name, left, total) in enumerate([
            ("GLM-5.3-Flash", 10000000, 10000000), ("SCNet-Max", 30000000, 30000000),
            ("SCNet-Max", 30000000, 30000000), ("GLM-5.3-Flash", 99947618, 100000000),
        ], 1):
            html += (f"<tr><td>{i}</td><td>{name}</td><td>剩余 100%<br>剩 {left:,} / 共 {total:,}</td>"
                     "<td>2027-01-18 剩余 29 天</td><td>生效中</td></tr>")
        for count in (5, 4):
            dlg._web_view.setHtml(html.replace("4 条", f"{count} 条") + "</table>")
            _wait_for_initial_page(dlg)
            dlg._api_candidates[("other", "balance")] = {"label": "OCR", "headline": "¥200.00"}
            dlg._choose.click()
            for _ in range(200):
                if not dlg._reading:
                    break
                QTest.qWait(20)
            if count == 5:
                assert not dlg._picker.records and not dlg._picker.save.isEnabled()
            else:
                assert [(c["meta"]["scope"], c["amount"]) for c in dlg._picker.visible_records] == [
                    ("GLM-5.3-Flash", 109947618), ("SCNet-Max", 60000000),
                ]
                dlg._picker.list.setCurrentRow(0)
                assert "109,947,618" in dlg._picker.help.text()
            dlg._auto_button.click()
            for _ in range(200):
                if not dlg._reading:
                    break
                QTest.qWait(20)
            if count == 5:
                assert not done and dlg._auto_button.isEnabled()
        assert done == [pid]
        quota.invalidate_quota_cache(pid)
        result = quota.query_provider_quota(
            pid, base_url="https://api.scnet.cn/api/llm/v1", api_key="fixture", model="GLM-5.3-Flash",
            settings_path=tmp_path / "config.json", vault_dir=tmp_path, force=True,
            http_get=lambda *_: (404, None, {}, ""), http_post=lambda *_: (401, None, {}, ""),
        )
        assert result["source"] == "cookie_snapshot" and "401" in result["refreshWarning"]
        assert result["remaining"] == 109947618 and result["accountQuota"]["remaining"] == 169947618
    finally:
        quota.invalidate_quota_cache(pid)
        if not dlg._closing:
            dlg.reject()
        QApplication.processEvents()


def test_real_quota_page_keeps_labels_signs_and_units_separate(qapp, tmp_path, monkeypatch):
    from PySide6.QtTest import QTest

    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile

    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path)
    dlg = login.QuotaLoginDialog(
        None, provider_id="test-quota-page", provider_name="测试",
        profile_cfg=ConsoleProfile(login_url="about:blank", cookie_domains=("example.com",)),
    )
    dlg._poll_timer.stop()
    dlg.show()
    try:
        _wait_for_initial_page(dlg)
        dlg._web_view.setHtml("""
            <p>剩余积分 1,200 积分</p><p>现金余额</p><p>-$12.34</p>
            <p>账户余额 12,34 元</p><p>已过期代金券 ¥888</p>
            <p>Remaining balance: €9.25</p><p>剩余次数 1.5 次</p>
            <p>代金券</p><p>赠送金 ¥0.000002</p>
        """)
        _wait_for_initial_page(dlg)
        dlg._choose.click()
        for _ in range(200):
            if not dlg._reading:
                break
            QTest.qWait(20)
        assert not dlg._reading and dlg._picker.isVisible()
        records = dlg._picker.records
        assert {(c["label"], c["headline"]) for c in records} == {
            ("剩余积分", "1,200 积分"), ("现金余额", "$-12.34"),
            ("Remaining balance", "€9.25"), ("赠送金", "¥0.000002"),
        }
        assert all(not c["replayable"] for c in records)
        dlg._picker.list.setCurrentRow(0)
        assert dlg._picker.save.isEnabled()
        dlg._web_view.setHtml("<p>账户余额 ¥27.50</p>")
        _wait_for_initial_page(dlg)
        assert not dlg._picker.records and not dlg._picker.save.isEnabled()
    finally:
        dlg.reject()
        QApplication.processEvents()
