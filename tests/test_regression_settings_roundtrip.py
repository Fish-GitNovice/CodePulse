import json

import pytest
from test_desktop_model_settings import qapp, window  # noqa: F401

from codepulse.desktop.settings import desktop_settings_web as web


@pytest.fixture(autouse=True)
def clean_settings(_isolate_codepulse_home, monkeypatch, tmp_path):
    (_isolate_codepulse_home / "desktop.ini").write_text("[storage]\nversion=1\n", encoding="utf8")
    monkeypatch.setattr(web, "_confirm_settings_access", lambda *a: True)
    monkeypatch.setattr(web.QFileDialog, "getSaveFileName", lambda *a: (str(tmp_path / "backup.json"), ""))
    for key in ("NO_PROXY", "no_proxy", "http_proxy", "HTTP_PROXY", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("case", ["normal", "proxy", "quota"])
def test_settings_roundtrip(tmp_path, qapp, window, case):
    window._open_settings_now()
    qapp.processEvents()
    b = window._settings_dialog.web_bridge
    proxy = "http://localuser:exampleonly@127.0.0.1:23456" if case == "proxy" else "http://127.0.0.1:23456"
    perm = "default"
    result = json.loads(b.savePreferencesWithAck(json.dumps(dict(proxy=proxy, perm=perm, queue="queue"))))
    assert result["ok"]
    snap = b.build_initial_state()
    assert snap["proxy"] == proxy and snap["perm"] == perm
    exported = {k: v for k, v in snap.items() if k not in ("providerCatalog", "toolsCatalog", "fontChoices")}
    out = json.loads(b.exportConfigSnapshot(json.dumps(exported, ensure_ascii=False)))
    assert out["ok"]
    text = (tmp_path / "backup.json").read_text(encoding="utf8")
    assert "exampleonly" not in text
    if case == "quota":
        expected = snap["quotaEnabled"]
        from codepulse.desktop.plugins.builtin_quota import set_provider_quota_enabled

        assert set_provider_quota_enabled(window, not expected)
        assert b.build_initial_state()["quotaEnabled"] != expected
    pref = json.loads(b.savePreferencesWithAck(json.dumps(dict(queue="immediate"))))
    assert pref["ok"] and window.preferences.queue_send_mode == "immediate"
    reply = json.loads(b.importConfigSnapshot(text))
    assert reply["ok"] and window.preferences.queue_send_mode == "queue"
    assert window.preferences.proxy_url == proxy
    actual = window.preferences.provider_quota_enabled
    if case == "quota":
        assert set_provider_quota_enabled(window, expected)
    assert actual == snap["quotaEnabled"]
