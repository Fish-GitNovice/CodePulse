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
from PySide6.QtCore import QEventLoop, QSettings, QTimer, QUrl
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
    quota_feature.note_scnet_call("off")
    assert quota_feature.take_scnet_call("off") is None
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


def test_scnet_plan_checks_credits_and_keeps_free_tokens_separate():
    from codepulse.desktop.settings.desktop_quota_login import _scnet_plan_snapshot
    from codepulse.provider_quota import _format_cookie_snapshot

    raw = "100,000.00 Credits 99,978.51 Credits 99,978.51 Credits 21.49 Credits"
    plan = _scnet_plan_snapshot(raw)
    assert plan and plan["amount"] == 99978.51
    assert _scnet_plan_snapshot(raw.replace("21.49", "21.34")) is None
    assert _scnet_plan_snapshot(raw.replace("99,978.51", "99,978.66", 1)) is None
    plan["quotaRecords"] = [{"model": "GLM-5.3-Flash", "remaining": 10000000}]
    result = _format_cookie_snapshot("event", plan, "")
    assert result["headline"] == "99,978.51 Credits"
    assert result["remaining"] == 99978.51 and result["unit"] == "credits"
    assert result["quotaRecords"] == plan["quotaRecords"]
    assert _scnet_plan_snapshot("summary 0.00 0.00") is None
    assert _scnet_plan_snapshot("summary 100,000.00 100,000.01") is None
    assert _scnet_plan_snapshot("summary 100,000.00 0.00")["used"] == 100000


def _allow_fixture_html(monkeypatch):
    # setHtml uses a data URL. Scope that exception to local DOM rendering tests.
    from codepulse.desktop.settings import desktop_quota_login as login
    original = login._console_url_allowed
    monkeypatch.setattr(login, "_console_url_allowed",
                        lambda url, domains: url.startswith("data:text/html") or original(url, domains))


def test_scnet_plan_animated_credits_and_background_refresh(qapp, tmp_path, monkeypatch):
    _allow_fixture_html(monkeypatch)
    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile

    saved = dict(syncPlan=True, pageSync=True, quotaRecords=[{"remaining": 10000000}], capturedAt=101)
    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path)
    monkeypatch.setattr(login, "scnet_page_snapshot", lambda pid: saved.copy())
    monkeypatch.setattr(login, "update_scnet_page_snapshot", lambda pid, old, page: saved.update(page) is None)
    dlg = login.QuotaLoginDialog(
        None, provider_id="plan", provider_name="活动",
        profile_cfg=ConsoleProfile(login_url="about:blank", cookie_domains=("scnet.cn",), adapter="scnet_cookie"),
    )
    dlg._poll_timer.stop()
    try:
        _wait_for_initial_page(dlg)
        dlg._web_view.setHtml("""
            <p>GLM-5.3-Flash精品1亿 生效中</p>
            <div><div>套餐 Credits 用量</div>
              套餐总额 <span aria-label="100,000.00">0 1 2 3 4 5 6 7 8 9</span> Credits
              <span aria-label="99,978.51">0 1 2 3 4 5 6 7 8 9</span> Credits 剩余
              <div aria-valuenow="0" title="99%">剩余 0 1 2 3 4 5 6 7 8 9 Credits</div>
              <div>已用 0 1 2 3 4 5 6 7 8 9 Credits</div>
            </div><div>消耗统计</div>
        """)
        _wait_for_initial_page(dlg)
        dlg.resume_scnet()
        dlg._restore_ready(True)
        assert _wait_until(lambda: dlg._sync_timer.isActive())
        assert saved["headline"] == "99,978.51 Credits" and saved["used"] == 21.49
        assert saved["freeCapturedAt"] == 101 and saved["quotaRecords"] == [{"remaining": 10000000}]
        quota_feature.set_enabled(True)
        quota_feature.note_scnet_call("regular")
        dlg._poll_captures()
        assert dlg._sync_timer.isActive() and quota_feature.take_scnet_call("regular") is not None
        quota_feature.note_scnet_call("plan")
        quota_feature.note_scnet_call("plan")
        # The outgoing document may still return a valid, outdated balance.
        monkeypatch.setattr(dlg._web_view, "reload", lambda: None)
        dlg._poll_captures()
        assert quota_feature.take_scnet_call("plan") is None
        assert dlg._sync_loading
        dlg._poll_captures()
        dlg._sync_scnet("summary 100,000.00 99,999.99")
        assert not dlg._sync_timer.isActive() and saved["used"] == 21.49
        dlg._sync_load_finished(True)
        dlg._sync_scnet("summary 100,000.00 99,978.51")
        assert saved["checkingAfterCall"] and dlg._sync_timer.interval() == login._SCNET_RECHECK_MS
        dlg._sync_timer.stop()
        dlg._sync_scnet("summary 100,000.00 99,978.48")
        assert dlg._sync_timer.isActive() and saved["used"] == 21.52
        assert not saved["checkingAfterCall"] and dlg._sync_timer.interval() == login._SCNET_NORMAL_MS
        # A delayed or zero-cost call must not cause perpetual rapid polling.
        dlg._sync_timer.stop()
        dlg._check_until = time.monotonic() - 1
        dlg._sync_scnet("summary 100,000.00 99,978.48")
        assert not saved["checkingAfterCall"] and dlg._sync_timer.interval() == login._SCNET_NORMAL_MS
        dlg.show()
        dlg._toggle_scnet()
        assert not saved["resumeSync"]
        dlg._sync_scnet("summary 100,000.00 99,978.50", once=True)
        assert saved["used"] == 21.50 and saved["freeCapturedAt"] == 101
        assert not saved["resumeSync"] and not dlg._sync_timer.isActive()
    finally:
        dlg._finalize_close()
        dlg.close()
        QApplication.processEvents()


def test_scnet_resume_only_enabled_saved_groups(monkeypatch):
    from types import SimpleNamespace

    from codepulse import provider_quota_cookie as store
    from codepulse.desktop.plugins.builtin_quota import resume_scnet_sync
    from codepulse.desktop.settings import desktop_quota_login as login

    restored = []
    signal = SimpleNamespace(connect=lambda cb: None)
    monkeypatch.setattr(login, "QuotaLoginDialog", lambda parent, provider_id, **kw: SimpleNamespace(
        completed=signal, destroyed=signal, resume_scnet=lambda: restored.append(provider_id)))
    saved = {"regular": {"pageSync": True}, "event": {"pageSync": True, "resumeSync": True},
             "stopped": {"pageSync": True, "resumeSync": False}, "manual": {}}
    monkeypatch.setattr(store, "scnet_page_snapshot", saved.get)
    window = SimpleNamespace(preferences=SimpleNamespace(provider_quota_enabled=False), providers=[
        SimpleNamespace(base_url="https://api.scnet.cn/api/llm/v1", connection_id=name, display_name=name,
                        model="GLM-5.3-Flash") for name in [*saved, "regular"]
    ])
    resume_scnet_sync(window)
    assert not restored
    window.preferences.provider_quota_enabled = True
    resume_scnet_sync(window)
    resume_scnet_sync(window)
    other = SimpleNamespace(preferences=window.preferences, providers=window.providers)
    resume_scnet_sync(other)
    assert other._open_quota_dialogs is window._open_quota_dialogs
    assert restored == ["regular", "event"]


def test_shared_sync_can_be_retried_and_disabled_from_a_new_window(tmp_path, monkeypatch):
    from codepulse import provider_quota_cookie as store, userdirs
    from codepulse.desktop.settings import desktop_quota_login as login

    monkeypatch.setattr(userdirs, "path", lambda *parts: tmp_path.joinpath(*parts))
    monkeypatch.setattr(store, "scnet_page_snapshot", lambda pid: {"pageSync": True})
    closed = []
    signal = SimpleNamespace(connect=lambda cb: None)

    def resume():
        if not closed:
            raise RuntimeError("startup interrupted")

    def dialog(*args, **kwargs):
        return SimpleNamespace(completed=signal, destroyed=signal, resume_scnet=resume,
                               _finalize_close=lambda: None, close=lambda: closed.append(True))

    monkeypatch.setattr(login, "QuotaLoginDialog", dialog)
    cfg = SimpleNamespace(base_url="https://api.scnet.cn/api/llm/v1", connection_id="test",
                          display_name="test", model="sample")
    first = SimpleNamespace(preferences=SimpleNamespace(provider_quota_enabled=True), providers=[cfg])
    builtin_quota.resume_scnet_sync(first)
    assert not first._open_quota_dialogs and len(closed) == 1
    builtin_quota.resume_scnet_sync(first)
    assert "test" in first._open_quota_dialogs
    builtin_quota.sync_provider_quota_runtime(SimpleNamespace(), False)
    assert not first._open_quota_dialogs and len(closed) == 2


@pytest.fixture
def scnet_background(qapp, tmp_path, monkeypatch):
    """Real Qt timers with a controlled web view and a disposable snapshot."""
    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile

    saved = dict(login._scnet_plan_snapshot("summary 100,000.00 99,978.51"),
                 pageSync=True, resumeSync=True, quotaRecords=[{"remaining": 10000000}])
    writes, loads = [], []

    def commit(pid, old, new):
        assert old == saved
        saved.clear()
        saved.update(new)
        writes.append(new)
        return True

    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path)
    monkeypatch.setattr(login, "scnet_page_snapshot", lambda pid: saved.copy())
    monkeypatch.setattr(login, "update_scnet_page_snapshot", commit)
    dlg = login.QuotaLoginDialog(
        None, provider_id="offline-fixture", provider_name="测试",
        profile_cfg=ConsoleProfile(login_url="about:blank", cookie_domains=("scnet.cn",), adapter="scnet_cookie"),
    )
    dlg._poll_timer.stop()
    try:
        _wait_for_initial_page(dlg)
        monkeypatch.setattr(dlg._web_view, "url", lambda: QUrl("https://www.scnet.cn/ui/mall/"))
        monkeypatch.setattr(dlg._web_view, "load", loads.append)
        monkeypatch.setattr(dlg._web_view, "reload", lambda: loads.append("reload"))
        dlg.resume_scnet()
        yield dlg, saved, writes, loads
    finally:
        if not dlg._closing:
            dlg._finalize_close()
            dlg.close()
        QApplication.processEvents()


def test_quota_login_limits_navigation_and_discards_scnet_request_data(scnet_background, monkeypatch):
    from PySide6.QtWebEngineCore import QWebEngineSettings
    from codepulse.desktop.settings import desktop_quota_login as login

    dlg, _, _, _ = scnet_background
    page = dlg._web_page
    assert page.acceptNavigationRequest(QUrl("https://www.scnet.cn/ui/mall/"), None, True)
    for url in ("file:///tmp/sample", "javascript:void(0)", "data:text/html,x", "https://www.scnet.cn.other.test/",
                "https://admin@www.scnet.cn/", "https://www.scnet.cn:444/", "http://www.scnet.cn/"):
        assert not page.acceptNavigationRequest(QUrl(url), None, True)
        assert not page.acceptNavigationRequest(QUrl(url), None, False)
    for name in ("JavascriptCanOpenWindows", "JavascriptCanAccessClipboard", "LocalContentCanAccessFileUrls"):
        assert not page.settings().testAttribute(getattr(QWebEngineSettings.WebAttribute, name))
    assert all(field not in login._OBSERVER_JS for field in ("reqBody", "init.body", "__cpBody", "SCNET_SKIP_HDRS"))
    stats = "/acx/charge/account/llmapi/resource/list/statistics"
    parsed = []

    def parse(data):
        parsed.append(data)
        return None

    monkeypatch.setattr(login, "parse_scnet_free_quota", parse)
    entry = {"method": "POST", "status": 200, "body": '{"remaining":13}',
             "headers": {"Authorization": "forbidden", "x-subject-id": "test"}, "reqBody": '{"private":true}'}
    for base in ("https://elsewhere.test", "https://other.scnet.cn", "https://www.scnet.cn/unrelated"):
        dlg._ingest_captures(json.dumps([dict(entry, url=base + stats)]))
    assert not parsed and not dlg._extra and not dlg._raw_captures
    dlg._ingest_captures(json.dumps([dict(entry, url="https://www.scnet.cn" + stats)]))
    assert parsed == [{"remaining": 13}]
    assert "scnetHeaders" not in dlg._extra and "scnetBody" not in dlg._extra
    assert "forbidden" not in str(dlg._raw_captures)


def test_scnet_outage_backoff_then_recovery(scnet_background, monkeypatch):
    from codepulse.provider_quota import _format_cookie_snapshot

    dlg, saved, writes, loads = scnet_background
    original = saved["capturedAt"]
    for seconds in (15, 30, 60, 120, 240, 300, 300, 300):
        dlg._sync_load_finished(False)
        assert not dlg.isVisible() and dlg._keep_syncing()
        assert dlg._sync_timer.isActive() and dlg._sync_timer.interval() == seconds * 1000
        dlg._poll_captures()
        assert saved["capturedAt"] == original and saved["amount"] == 99978.51
        assert _format_cookie_snapshot("offline-fixture", saved, "")["syncIssue"] == "retry"
        dlg._sync_timer.stop()
        dlg._reload_scnet()
        assert dlg._restoring
    assert len(loads) == 8 and len(writes) == 1
    monkeypatch.setattr(dlg, "_run_page_script", lambda script, cb: cb("summary 100,000.00 99,978.41"))
    dlg._restore_ready(True)
    assert not saved.get("syncIssue") and saved["amount"] == 99978.41
    assert dlg._sync_timer.interval() == 60000 and dlg._sync_failures == 0
    dlg._sync_timer.stop()
    dlg._reload_scnet()
    dlg._sync_load_finished(False)
    assert dlg._sync_timer.interval() == 15000
    dlg.show()
    dlg._toggle_scnet()
    assert not dlg._sync_timer.isActive() and not saved["resumeSync"]
    dlg._reload_scnet()
    assert len(loads) == 9 and not dlg._restoring


def test_scnet_browser_recovers_after_connection_drop(scnet_background, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from codepulse.desktop.settings import desktop_quota_login as login

    dlg, saved, _, _ = scnet_background
    online = threading.Event()
    expired = threading.Event()

    class Console(BaseHTTPRequestHandler):
        def do_GET(self):
            if not online.is_set():
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("""<p>GLM-5.3-Flash 生效中</p>
                <section><div>套餐 Credits 用量</div>总额 100,000.00 Credits
                剩余 99,978.30 Credits 已用 21.70 Credits</section>""".encode())
            if expired.is_set():
                self.wfile.write("<div>消耗统计</div><div>登录已过期，请重新登录</div>".encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Console) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            address = QUrl(f"http://127.0.0.1:{server.server_port}/")
            original = login._console_url_allowed
            monkeypatch.setattr(login, "_console_url_allowed",
                                lambda url, domains: url == address.toString() or original(url, domains))
            monkeypatch.setattr(dlg._web_view, "load", lambda _: dlg._web_page.load(address))
            dlg._web_page.load(address)
            assert _wait_until(lambda: dlg._sync_pause == "retry")
            assert saved["syncIssue"] == "retry" and saved["amount"] == 99978.51
            online.set()
            # Accelerate only the timers. Qt handles the network, document and callbacks.
            dlg._sync_timer.start(5)
            dlg._poll_timer.start(150)
            assert _wait_until(lambda: saved["amount"] == 99978.30)
            assert not saved.get("syncIssue") and dlg._sync_timer.isActive()
            stamp = saved["capturedAt"]
            expired.set()
            monkeypatch.setattr(dlg._web_view, "reload", lambda: dlg._web_page.load(address))
            dlg._sync_timer.start(5)
            assert _wait_until(lambda: saved.get("syncIssue") == "login")
            assert not dlg._sync_timer.isActive() and saved["capturedAt"] == stamp
            dlg.show()
            expired.clear()
            dlg._web_page.load(address)
            assert _wait_until(lambda: not saved.get("syncIssue") and saved["capturedAt"] > stamp)
            assert dlg._sync_timer.isActive()
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_scnet_login_pause_and_return(scnet_background, monkeypatch):
    from codepulse.provider_quota import _format_cookie_snapshot

    dlg, saved, writes, loads = scnet_background
    stamp = saved["capturedAt"]
    dlg._restore_ready("login")
    for _ in range(250):
        dlg._poll_captures()
    assert not loads and len(writes) == 1 and not dlg._sync_timer.isActive()
    result = _format_cookie_snapshot("offline-fixture", saved, "")
    assert result["syncIssue"] == "login" and result["checkedAt"] == stamp
    assert result["remaining"] == 99978.51
    dlg.show()
    monkeypatch.setattr(dlg._web_view, "url", lambda: QUrl("https://www.scnet.cn/#/login"))
    dlg._use_builtin()
    assert not loads and dlg._sync_pause == "login"
    monkeypatch.setattr(dlg._web_view, "url", lambda: QUrl("https://www.scnet.cn/ui/mall/"))
    monkeypatch.setattr(dlg, "_run_page_script", lambda script, cb: cb(
        True if "服务导航" in script else "summary 100,000.00 99,978.39"))
    dlg._sync_load_finished(True)
    assert saved["amount"] == 99978.39 and not saved.get("syncIssue")
    assert dlg._sync_timer.isActive()
    dlg.reject()
    assert dlg._keep_syncing() and not dlg.isVisible()


def test_scnet_hung_read_and_late_result(scnet_background, monkeypatch):
    dlg, saved, writes, loads = scnet_background
    pending = []
    monkeypatch.setattr(dlg._web_page, "runJavaScript", lambda script, cb: pending.append(cb))
    dlg._restore_ready(True)
    for _ in range(15):
        dlg._poll_captures()
    assert dlg._sync_pause == "retry" and dlg._sync_timer.isActive()
    for cb in pending:
        cb("summary 100,000.00 20.00")
    assert len(writes) == 1 and saved["amount"] == 99978.51
    assert not loads


def test_scnet_clear_without_settings_bridge_stops_retry(scnet_background, monkeypatch):
    from codepulse import provider_quota_cookie as store

    dlg, saved, _, loads = scnet_background
    dlg._sync_load_finished(False)
    assert dlg._sync_timer.isActive()
    win = SimpleNamespace(_open_quota_dialogs={dlg._provider_id: dlg})
    monkeypatch.setattr(store, "list_cookie_meta", lambda: {})
    monkeypatch.setattr(store, "clear_all_browser_profiles", lambda: 0)
    builtin_quota.clear_all_quota_logins(win)
    assert not win._open_quota_dialogs and dlg._closing and not dlg._sync_timer.isActive()
    dlg._reload_scnet()
    assert not loads


def test_scnet_long_run_recovers_repeated_interruptions(scnet_background, monkeypatch):
    dlg, saved, writes, loads = scnet_background
    monkeypatch.setattr(dlg, "_run_page_script", lambda script, cb: cb("summary 100,000.00 99,978.50"))
    dlg._restore_ready(True)
    for tick in range(1440):
        dlg._sync_timer.stop()
        dlg._reload_scnet()
        if tick % 90 == 0:
            dlg._sync_load_finished(False)
            dlg._sync_timer.stop()
            dlg._reload_scnet()
            dlg._restore_ready(True)
        else:
            dlg._sync_load_finished(True)
            dlg._poll_captures()
        assert dlg._keep_syncing() and dlg._sync_timer.isActive() and not dlg.isVisible()
        assert not saved.get("syncIssue") and dlg._sync_failures == 0
    assert len(loads) == 1440 + 16 and len(writes) == 1441 + 16
    assert saved["amount"] == 99978.50 and saved["quotaRecords"] == [{"remaining": 10000000}]


def test_scnet_background_close_reopen_and_stop(qapp, tmp_path, monkeypatch):
    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile

    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path)
    dlg = login.QuotaLoginDialog(
        None, provider_id="scnet-background", provider_name="测试",
        profile_cfg=ConsoleProfile(login_url="about:blank", cookie_domains=("scnet.cn",), adapter="scnet_cookie"),
    )
    dlg.show()
    try:
        _wait_for_initial_page(dlg)
        dlg._sync_url = "https://www.scnet.cn/"
        dlg._background.show()
        dlg._sync_timer.start(60000)
        dlg.close()
        assert not dlg.isVisible() and not dlg._closing and dlg._sync_timer.isActive()
        dlg.show()
        dlg.reject()
        assert not dlg.isVisible() and dlg._poll_timer.isActive()
        dlg.show()
        dlg._sync_button.click()
        assert not dlg._sync_url and not dlg._sync_timer.isActive()
        dlg.close()
        assert dlg._closing and not dlg._poll_timer.isActive()
    finally:
        if not dlg._closing:
            dlg._finalize_close()
            dlg.close()
        QApplication.processEvents()


def test_scnet_refresh_preserves_grant_when_rows_move():
    from codepulse import provider_quota as quota

    small = dict(model="GLM-5.3-Flash", total=10000000, remaining=10000000, expiry="2027-01-18")
    large = dict(small, total=100000000, remaining=99947618)
    saved = dict(selectedRecord=1, quotaRecords=[small, large])
    changed = dict(large, remaining=99947491)
    assert quota._match_scnet_grant(saved, [changed, small]) == 0
    assert quota._match_scnet_grant(saved, [small]) is None
    assert quota._match_scnet_grant(saved, [changed, changed]) is None
    assert quota._match_scnet_grant(saved, [dict(changed, expiry="2027-02-01")]) is None


def test_scnet_visible_table_survives_401(qapp, tmp_path, monkeypatch):
    from codepulse import provider_quota as quota

    for pick in (None, 0, 1):
        _save_scnet_visible_table(qapp, tmp_path, monkeypatch, pick)
    # Re-read both providers after the second selection, with identical URL and model.
    for pick, expected in enumerate((10000000, 99947618)):
        pid = f"scnet-visible-{pick}"
        try:
            result = quota.query_provider_quota(
                pid, base_url="https://api.scnet.cn/api/llm/v1", api_key="fixture", model="GLM-5.3-Flash",
                settings_path=tmp_path / "config.json", vault_dir=tmp_path, force=True,
                http_get=lambda *_: (404, None, {}, ""), http_post=lambda *_: (401, None, {}, ""),
            )
            # The picker groups by model, while records retain the console's row order.
            selected = result["quotaRecords"][result["selectedRecord"]]
            assert selected["model"] == "GLM-5.3-Flash"
            assert selected["remaining"] == result["remaining"] == expected
            assert sum(r["model"] == "SCNet-Max" for r in result["quotaRecords"]) == 2
            from codepulse.provider_quota_cookie import scnet_page_snapshot, update_scnet_page_snapshot

            old = scnet_page_snapshot(pid, vault_dir=tmp_path)
            updated = dict(old, pageSync=True, amount=expected - 1,
                           headline=f"{expected - 1} tok", capturedAt=old["capturedAt"] + 1)
            updated["quotaRecords"] = [dict(row) for row in old["quotaRecords"]]
            updated["quotaRecords"][updated["selectedRecord"]]["remaining"] = expected - 1
            assert update_scnet_page_snapshot(pid, old, updated, vault_dir=tmp_path)
            assert not update_scnet_page_snapshot(pid, old, old, vault_dir=tmp_path)
            quota.invalidate_quota_cache(pid)
            fresh = quota.query_provider_quota(
                pid, base_url="https://api.scnet.cn/api/llm/v1", api_key="fixture", model="GLM-5.3-Flash",
                settings_path=tmp_path / "config.json", vault_dir=tmp_path, force=True,
                http_post=lambda *_: pytest.fail("page sync must not call the console API"),
            )
            assert fresh["remaining"] == expected - 1 and not fresh.get("refreshWarning")
            assert fresh["headline"] == f"{expected - 1:,} tok"
        finally:
            quota.invalidate_quota_cache(pid)


def _save_scnet_visible_table(qapp, tmp_path, monkeypatch, pick):
    _allow_fixture_html(monkeypatch)
    from PySide6.QtTest import QTest

    from codepulse import provider_quota as quota
    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile

    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path)
    pid = f"scnet-visible-{pick}"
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
        html = """<p>免费额度</p><div><span>有可用额度条数</span>
            <div aria-label="4"><ul><li>0 1 2 3 4 5 6 7 8 9</li></ul></div>条</div><table>
            <tr><th>序号</th><th>可用模型</th><th>额度余量</th><th>状态</th></tr>"""
        for i, (name, left, total) in enumerate([
            ("GLM-5.3-Flash", 10000000, 10000000), ("SCNet-Max", 30000000, 30000000),
            ("SCNet-Max", 30000000, 30000000), ("GLM-5.3-Flash", 99947618, 100000000),
        ], 1):
            html += (f"<tr><td>{i}</td><td>{name}<button>复制</button></td><td>100 剩余 100%<br>剩 {left:,} / 共 {total:,}</td>"
                     "<td>2027-01-18 剩余 29 天</td><td>生效中</td></tr>")
        for count in (5, 4):
            dlg._web_view.setHtml(html.replace('aria-label="4"', f'aria-label="{count}"') + "</table>")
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
                    ("GLM-5.3-Flash", 10000000), ("GLM-5.3-Flash", 99947618),
                    ("SCNet-Max", 30000000), ("SCNet-Max", 30000000),
                ]
                dlg._picker.list.setCurrentRow(1)
                assert "99,947,618" in dlg._picker.help.text()
                if pick is not None:
                    dlg._picker.list.setCurrentRow(pick)
                    dlg._picker.save.click()
                    break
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
        assert result["source"] == "cookie_snapshot"
        assert len(result["quotaRecords"]) == 4
        if pick is None:
            assert "401" in result["refreshWarning"]
            assert result["remaining"] is None and result["headline"] == "2 个模型 · 4 条"
        else:
            assert result["remaining"] == [10000000, 99947618][pick]
            assert result["quotaRecords"][result["selectedRecord"]]["remaining"] == result["remaining"]
    finally:
        quota.invalidate_quota_cache(pid)
        if not dlg._closing:
            dlg.reject()
        QApplication.processEvents()


def test_real_quota_page_keeps_labels_signs_and_units_separate(qapp, tmp_path, monkeypatch):
    _allow_fixture_html(monkeypatch)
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


def test_scnet_first_plan_without_free_grant(qapp, tmp_path, monkeypatch):
    from codepulse.desktop.settings import desktop_quota_login as login
    from codepulse.provider_quota_cookie import ConsoleProfile

    monkeypatch.setattr(login.userdirs, "path", lambda *args: tmp_path.joinpath(*args))
    for first in (True, False):
        dlg = login.QuotaLoginDialog(
            None, provider_id="first", provider_name="套餐",
            profile_cfg=ConsoleProfile(login_url="about:blank", cookie_domains=("scnet.cn",), adapter="scnet_cookie"),
        )
        dlg._poll_timer.stop()
        try:
            _wait_for_initial_page(dlg)
            if first:
                assert not dlg._plan_sync
                dlg._switch_source.click()
                dlg._sync_scnet("summary 100,000.00 99,978.51", once=True)
                saved = login.scnet_page_snapshot("first")
                assert saved["syncPlan"] and saved["amount"] == 99978.51
                assert not saved.get("quotaRecords")
            else:
                dlg._sync_scnet("summary 100,000.00 99,900.00", once=True)
                assert login.scnet_page_snapshot("first")["amount"] == 99900
            assert dlg._plan_sync
            dlg._switch_source.click()
            assert not dlg._plan_sync
        finally:
            dlg._finalize_close()
            dlg.close()
            qapp.processEvents()
