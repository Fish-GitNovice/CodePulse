"""工具页 MCP 区：按来源分组、信任持久化、增删改与连接探测（SettingsWebBridge）。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
import yaml
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.desktop.settings.desktop_mcp import (
    mcp_definition_from_form as _definition_from_form,
    mcp_server_rows,
    parse_kv_lines as _parse_kv,
)


def write_project_servers(project, servers):
    path = project / ".codepulse.yaml"
    path.write_text(yaml.safe_dump({"mcp_servers": servers}, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")
    return path


def project_servers(project):
    data = yaml.safe_load((project / ".codepulse.yaml").read_text(encoding="utf-8")) or {}
    return data.get("mcp_servers", {})


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr("codepulse.desktop.settings.desktop_settings_web._confirm_settings_access", lambda *_: True)
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(providers=[
        SimpleNamespace(name="local", model="m")]))
    project = tmp_path / "proj"
    project.mkdir(parents=True)
    write_project_servers(project, {
        "echo": {"type": "stdio", "command": "echo-server"},
        "web": {"type": "http", "url": "https://example.invalid/mcp"},
    })
    user = tmp_path / "global.yaml"
    user.write_text(yaml.safe_dump({"mcp_servers": {
        "shared": {"type": "http", "url": "https://user.invalid/mcp"}}}), encoding="utf-8")
    w = desktop_glass.SilverDesktopApp(project)
    w.user_config_path = user
    w.mcp_trust_path = tmp_path / "trust.yaml"
    w.show()
    QTest.qWait(50)
    yield w
    w.close()
    QApplication.processEvents()


def open_mcp_bridge(window):
    window._open_settings_now()
    QApplication.processEvents()
    page = window._settings_dialog
    assert page is not None
    return page, page.web_bridge


# ---------------------------------------------------------------- 纯逻辑层

def test_rows_split_by_origin_and_track_trust(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    write_project_servers(project, {"echo": {"type": "stdio", "command": "echo-server"}})
    user = tmp_path / "global.yaml"
    user.write_text(yaml.safe_dump({"mcp_servers": {
        "shared": {"type": "http", "url": "https://user.invalid/mcp"}}}), encoding="utf-8")
    trust = tmp_path / "trust.yaml"

    rows = {row["name"]: row for row in mcp_server_rows(project, user_config=user, trust_path=trust)}
    assert rows["echo"]["origin"] == "project" and rows["echo"]["tone"] == "warning"
    assert rows["shared"]["origin"] == "user" and rows["shared"]["tone"] == "muted"
    assert rows["shared"]["storage"] == user
    assert rows["echo"]["storage"] == (project / ".codepulse.yaml").resolve()

    write_project_servers(project, {"shared": {"type": "stdio", "command": "local-echo"}})
    rows = {row["name"]: row for row in mcp_server_rows(project, user_config=user, trust_path=trust)}
    assert rows["shared"]["origin"] == "project"

    from codepulse.mcp.trust import remember_trust, server_fingerprint
    remember_trust(trust, str(project.resolve()), "shared", server_fingerprint(rows["shared"]["config"]))
    rows = {row["name"]: row for row in mcp_server_rows(project, user_config=user, trust_path=trust)}
    assert rows["shared"]["tone"] == "positive"
    rows = {row["name"]: row for row in mcp_server_rows(project, user_config=user, trust_path=trust,
                                                        live={"shared": "连接失败 · 超时"})}
    assert rows["shared"]["tone"] == "danger" and "连接失败" in rows["shared"]["status"]


def test_bundled_servers_get_their_own_origin(monkeypatch, tmp_path):
    from codepulse.desktop.settings import desktop_mcp
    write_project_servers(tmp_path, {"weather": {"type": "stdio", "command": "python", "args": ["weather.py"]}})
    monkeypatch.setattr(desktop_mcp, "is_bundled_server",
                        lambda project, config: config.name == "weather")
    row = next(row for row in mcp_server_rows(tmp_path) if row["name"] == "weather")
    assert row["origin"] == "bundled" and row["tone"] == "muted"
    assert "无需确认" in row["status"]


def test_form_definition_parsing_matches_mcp_add_semantics():
    assert _parse_kv("A=1\n\nB = 2") == {"A": "1", "B": "2"}
    with pytest.raises(ValueError):
        _parse_kv("没有等号")
    definition = _definition_from_form("stdio", 'npx -y "some server"', "KEY=1")
    assert definition == {"type": "stdio", "command": "npx", "args": ["-y", "some server"],
                          "env": {"KEY": "1"}}
    assert _definition_from_form("http", "https://x.invalid/mcp", "Authorization=Bearer t") == {
        "type": "http", "url": "https://x.invalid/mcp", "headers": {"Authorization": "Bearer t"}}
    with pytest.raises(ValueError):
        _definition_from_form("stdio", "   ", "")


# ---------------------------------------------------------------- SettingsWebBridge 层

def test_tools_page_groups_servers_by_origin_with_badges(window):
    page, bridge = open_mcp_bridge(window)
    items = {m["name"]: m for m in bridge.build_initial_state()["mcp"]}
    assert items["echo"]["origin"] == "project" and items["echo"]["trusted"] is False
    assert items["web"]["origin"] == "project"
    assert items["shared"]["origin"] == "user"
    assert items["echo"]["fp"]
    page.reject()


def test_native_refusal_preserves_mcp_permissions_and_snapshot(window, monkeypatch, tmp_path):
    from codepulse.mcp.trust import load_trust

    page, bridge = open_mcp_bridge(window)
    prompts = []
    monkeypatch.setattr("codepulse.desktop.settings.desktop_settings_web._confirm_settings_access",
                        lambda parent, title, detail: prompts.append(detail) or False)
    before = window.user_config_path.read_bytes()
    assert not json.loads(bridge.trustMcp("echo"))["ok"]
    assert not json.loads(bridge.upsertMcp(json.dumps({
        "name": "new", "kind": "http", "endpoint": "https://example.invalid/mcp",
        "kv": "Authorization=private-test-value",
    })))["ok"]
    assert not json.loads(bridge.addTrustDir(str(tmp_path)))["ok"]
    assert not json.loads(bridge.importConfigSnapshot(json.dumps({
        "trustDirs": [str(tmp_path)], "mcp": [{"name": "new", "cmd": "echo hello"}],
    })))["ok"]
    assert len(prompts) == 4 and "private-test-value" not in "".join(prompts)
    assert window.user_config_path.read_bytes() == before and not load_trust(window.mcp_trust_path)
    assert not bridge._build_trust_dirs()
    page.reject()


def test_import_changed_http_endpoint_stays_disabled_until_confirmation(window, monkeypatch):
    page, bridge = open_mcp_bridge(window)
    result = json.loads(bridge.importConfigSnapshot(json.dumps({
        "mcp": [{"name": "shared", "origin": "user", "type": "http", "cmd": "https://other.invalid/mcp"}],
    })))
    assert result["ok"] and result["warnings"]
    assert not next(row for row in result["state"]["mcp"] if row["name"] == "shared")["enabled"]
    monkeypatch.setattr("codepulse.desktop.settings.desktop_settings_web._confirm_settings_access", lambda *_: False)
    assert not json.loads(bridge.toggleMcp("shared", "user", True))["ok"]
    assert not next(row for row in bridge._build_mcp_state() if row["name"] == "shared")["enabled"]

    def replace_during_prompt(*args):
        import os
        path = window.user_config_path
        before = path.stat()
        path.write_bytes(path.read_bytes().replace(b"other.invalid", b"third.invalid"))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        return True

    monkeypatch.setattr("codepulse.desktop.settings.desktop_settings_web._confirm_settings_access", replace_during_prompt)
    assert not json.loads(bridge.toggleMcp("shared", "user", True))["ok"]
    item = next(row for row in bridge._build_mcp_state() if row["name"] == "shared")
    assert not item["enabled"] and "third.invalid" in item["cmd"]
    page.reject()


def test_trust_button_flips_badge_and_persists_trust(window):
    from codepulse.mcp.trust import load_trust

    page, bridge = open_mcp_bridge(window)
    res = json.loads(bridge.trustMcp("echo"))
    assert res["ok"] is True
    echo = next(m for m in res["mcp"] if m["name"] == "echo")
    assert echo["trusted"] is True
    trust = load_trust(window.mcp_trust_path)
    assert any("echo" in entries for entries in trust.values())
    page.reject()


def test_remove_updates_project_yaml_and_leaves_siblings(window):
    page, bridge = open_mcp_bridge(window)
    res = json.loads(bridge.removeMcp("web", "project"))
    assert res["ok"] is True
    assert "web" not in project_servers(window.project)
    assert "echo" in project_servers(window.project)
    assert not any(m["name"] == "web" for m in res["mcp"])
    page.reject()


def test_user_layer_removal_targets_user_config(window):
    page, bridge = open_mcp_bridge(window)
    res = json.loads(bridge.removeMcp("shared", "user"))
    assert res["ok"] is True
    user_servers = yaml.safe_load(window.user_config_path.read_text(encoding="utf-8"))["mcp_servers"]
    assert "shared" not in user_servers
    assert "shared" not in project_servers(window.project)
    page.reject()


def test_saving_changed_project_command_does_not_grant_trust(window):
    page, bridge = open_mcp_bridge(window)
    try:
        assert json.loads(bridge.trustMcp("echo"))["ok"]
        result = json.loads(bridge.upsertMcp(json.dumps({
            "oldName": "echo", "oldOrigin": "project", "name": "echo",
            "kind": "stdio", "endpoint": "different-server", "kv": "",
        })))
        assert result["ok"], result
        row = next(item for item in result["mcp"] if item["name"] == "echo")
        assert not row["trusted"] and row["cmd"] == "different-server"
    finally:
        page.reject()


def test_add_form_writes_user_global_layer(window):
    page, bridge = open_mcp_bridge(window)
    res = json.loads(bridge.upsertMcp(json.dumps({
        "name": "weather2",
        "kind": "stdio",
        "endpoint": "npx -y weather-mcp",
        "kv": "",
    })))
    assert res["ok"] is True
    user_servers = yaml.safe_load(window.user_config_path.read_text(encoding="utf-8"))["mcp_servers"]
    assert user_servers["weather2"] == {"type": "stdio", "command": "npx", "args": ["-y", "weather-mcp"]}
    assert "weather2" not in project_servers(window.project)
    added = next(m for m in res["mcp"] if m["name"] == "weather2")
    assert added["origin"] == "user"
    page.reject()


def test_empty_mcp_list_can_add_and_remove_last_service(window):
    write_project_servers(window.project, {})
    window.user_config_path.write_text("mcp_servers: {}\n", encoding="utf-8")
    page, bridge = open_mcp_bridge(window)
    assert bridge.build_initial_state()["mcp"] == []

    res = json.loads(bridge.upsertMcp(json.dumps({
        "name": "first",
        "kind": "stdio",
        "endpoint": "example-server",
        "kv": "",
    })))
    assert res["ok"] is True
    assert [m["name"] for m in res["mcp"]] == ["first"]

    rm = json.loads(bridge.removeMcp("first", "user"))
    assert rm["ok"] is True
    assert rm["mcp"] == []
    page.reject()


def test_mcp_probe_passes_project_trust_path_and_emits_result(window, monkeypatch):
    import codepulse.desktop.settings.desktop_settings_web as dsw

    seen_trust_paths = []

    async def fake_probe(config, cwd, *, trust_path=None, allow_untrusted=False):
        seen_trust_paths.append(trust_path)
        if config.name == "echo":
            return True, "已连接 · 2 个工具", "echo 连接成功，提供 2 个工具：a、b"
        return False, "连接失败 · bad gateway", "web 连接失败：bad gateway"

    monkeypatch.setattr(dsw, "probe_mcp_server", fake_probe)
    page, bridge = open_mcp_bridge(window)
    assert json.loads(bridge.trustMcp("echo"))["ok"] is True

    done = []
    bridge.mcpProbeDone.connect(lambda *args: done.append(args))
    bridge.probeMcp("echo")
    deadline = time.monotonic() + 5.0
    while not done and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)

    assert done, "probeMcp did not emit mcpProbeDone"
    name, ok, _ms, tool_count, detail = done[0]
    assert name == "echo" and ok is True and tool_count == 2
    assert "提供 2 个工具" in detail
    assert seen_trust_paths == [window.mcp_trust_path]
    page.reject()


def test_many_mcp_servers_expose_compact_single_line_summary(window):
    long_cmd = r"C:\Users\admin\Desktop\CodePulse\.venv\Scripts\uvx.exe"
    write_project_servers(window.project, {})
    window.user_config_path.write_text(
        yaml.safe_dump({
            "mcp_servers": {
                "svc1": {"type": "stdio", "command": long_cmd, "args": ["--from", "pkg-one"]},
                "svc_off": {"type": "http", "url": "https://example.invalid/mcp", "enabled": False},
            }
        }),
        encoding="utf-8",
    )
    page, bridge = open_mcp_bridge(window)
    items = {m["name"]: m for m in bridge.build_initial_state()["mcp"]}
    assert items["svc1"]["type"] == "stdio"
    assert "uvx.exe" in items["svc1"]["brief"] and "\n" not in items["svc1"]["brief"]
    assert items["svc_off"]["enabled"] is False
    page.reject()
