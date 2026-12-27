"""Comprehensive tests for the Route 3 decoupled backend server (codepulse.server)."""
from __future__ import annotations

import base64
import json
import subprocess
from types import SimpleNamespace
from urllib.request import urlopen

import pytest
import yaml
from starlette.testclient import TestClient

from codepulse.agent.types import Event
from codepulse.conversation import Conversation
from codepulse.server import ServerState, create_app
from codepulse.tool.static_preview import (
    DESKTOP_PREVIEW_CSP,
    PREVIEW_CSP,
    _effective_desktop_csp,
    previews,
)


@pytest.fixture(autouse=True)
def _cleanup_previews():
    yield
    previews.close()


def _make_state(tmp_path, *, service_builder=None) -> ServerState:
    proj = tmp_path / "demo_proj"
    proj.mkdir(exist_ok=True)
    (proj / "index.html").write_text("<!doctype html><h1>Hello</h1>", encoding="utf-8")
    (proj / "app.js").write_text("console.log('hi');", encoding="utf-8")
    (proj / ".env").write_text("SECRET=1", encoding="utf-8")
    cfg = tmp_path / "user-config.yaml"
    cfg.write_text(
        yaml.safe_dump({
            "providers": [
                {"name": "demo", "model": "gpt-demo", "protocol": "openai", "api_key": "sk-super-secret-9876"},
            ],
            "mcp_servers": {
                "fetch": {"command": "uvx mcp-server-fetch", "enabled": True},
            },
        }),
        encoding="utf-8",
    )
    return ServerState(
        token="test-token-123",
        extra_projects=[proj],
        allowed_hosts={"testserver", "127.0.0.1:8000", "localhost:8000"},
        user_config_file=cfg,
        service_builder=service_builder,
    )


def test_server_auth_host_origin_and_sandbox_guards(tmp_path):
    state = _make_state(tmp_path)
    proj = str((tmp_path / "demo_proj").resolve())
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer test-token-123"}

    assert client.get("/api/health").status_code == 200
    assert client.get("/api/bootstrap").status_code == 401
    assert client.get("/api/bootstrap", headers={"Authorization": "Bearer bad"}).status_code == 401
    assert client.get("/api/health", headers={"Host": "evil.example"}).status_code == 403
    assert client.get("/api/bootstrap", headers={**auth, "Origin": "https://evil.example"}).status_code == 403

    spa = client.get("/")
    assert spa.status_code == 200 and "CodePulse" in spa.text
    assert spa.headers["x-frame-options"] == "DENY"

    listing = client.get("/api/files", params={"project": proj}, headers=auth)
    assert listing.status_code == 200
    names = [e["name"] for e in listing.json()["entries"]]
    assert "index.html" in names and "app.js" in names and ".env" not in names

    assert client.get("/api/files/content", params={"project": proj, "rel": ".env"}, headers=auth).status_code == 403
    assert client.get("/api/files/content", params={"project": proj, "rel": "../outside"}, headers=auth).status_code == 403
    outside = tmp_path / "other"
    outside.mkdir()
    assert client.get("/api/files", params={"project": str(outside)}, headers=auth).status_code == 403


def test_file_write_sandbox_and_atomic_save(tmp_path):
    state = _make_state(tmp_path)
    proj_path = (tmp_path / "demo_proj").resolve()
    proj = str(proj_path)
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer test-token-123"}

    res = client.put(
        "/api/files/content",
        json={"project": proj, "rel": "app.js", "content": "console.log('updated');"},
        headers=auth,
    )
    assert res.status_code == 200 and res.json()["ok"] is True
    assert (proj_path / "app.js").read_text(encoding="utf-8") == "console.log('updated');"

    # Refuse hidden/secret/traversal writes.
    assert client.put("/api/files/content", json={"project": proj, "rel": ".env", "content": "x"}, headers=auth).status_code == 403
    assert client.put("/api/files/content", json={"project": proj, "rel": "../escape.txt", "content": "x"}, headers=auth).status_code == 403


def test_preview_csp_and_frame_ancestor_cleanup(tmp_path):
    state = _make_state(tmp_path)
    proj = str((tmp_path / "demo_proj").resolve())
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer test-token-123"}

    # Use explicit loopback Host to test ancestor registration.
    resp = client.post(
        "/api/preview/start",
        json={"project": proj, "rel": "index.html"},
        headers={**auth, "Host": "127.0.0.1:8000"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "_cp_preview=" in data["url"]
    assert "http://127.0.0.1:8000" in _effective_desktop_csp()

    with urlopen(data["url"], timeout=3) as r_desk:
        assert r_desk.status == 200
        assert "http://127.0.0.1:8000" in r_desk.headers["Content-Security-Policy"]
    with urlopen(data["direct_url"], timeout=3) as r_bare:
        assert r_bare.status == 200
        assert r_bare.headers["Content-Security-Policy"] == PREVIEW_CSP

    # Shutdown removes registered ancestor cleanly.
    import asyncio
    asyncio.run(state.shutdown())
    assert "http://127.0.0.1:8000" not in _effective_desktop_csp()
    assert _effective_desktop_csp() == DESKTOP_PREVIEW_CSP


def test_settings_mask_secrets_and_preserve_on_blank_update(tmp_path):
    state = _make_state(tmp_path)
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer test-token-123"}

    got = client.get("/api/settings", headers=auth)
    assert got.status_code == 200
    body = got.json()
    assert "sk-super-secret-9876" not in got.text
    assert body["providers"][0]["api_key_set"] is True
    assert body["providers"][0]["api_key_masked"].endswith("9876")
    assert body["mcp_servers"][0]["name"] == "fetch"

    # Blank api_key preserves original key in YAML.
    upd = client.post(
        "/api/settings/provider",
        json={"name": "demo", "model": "gpt-demo-v2", "protocol": "openai", "api_key": ""},
        headers=auth,
    )
    assert upd.status_code == 200
    raw = yaml.safe_load(state.user_config_file.read_text(encoding="utf-8"))
    assert raw["providers"][0]["model"] == "gpt-demo-v2"
    assert raw["providers"][0]["api_key"] == "sk-super-secret-9876"

    # Delete provider works cleanly.
    assert client.delete("/api/settings/provider/demo", headers=auth).status_code == 200
    raw_after = yaml.safe_load(state.user_config_file.read_text(encoding="utf-8"))
    assert raw_after["providers"] == []


def test_settings_provider_validation_and_preset_use_entries(tmp_path):
    state = _make_state(tmp_path)
    state.user_config_file.write_text(
        yaml.safe_dump({
            "providers": [
                {"use": "moonshot", "model": "kimi-k2", "api_key": "sk-moon-secret-4321"},
                {
                    "name": "relay",
                    "protocol": "openai-compat",
                    "base_url": "https://relay.example.com/v1",
                    "model": "m1",
                    "api_key": "sk-relay-secret-7777",
                },
            ],
        }, sort_keys=False),
        encoding="utf-8",
    )
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer test-token-123"}

    # Updating a `use:`-only preset entry updates in place without duplicating it.
    upd = client.post(
        "/api/settings/provider",
        json={"name": "moonshot", "model": "kimi-k3", "api_key": ""},
        headers=auth,
    )
    assert upd.status_code == 200
    raw = yaml.safe_load(state.user_config_file.read_text(encoding="utf-8"))
    assert len(raw["providers"]) == 2
    assert raw["providers"][0]["use"] == "moonshot"
    assert raw["providers"][0]["model"] == "kimi-k3"
    assert raw["providers"][0]["api_key"] == "sk-moon-secret-4321"

    # Rejects masked bullet placeholders and non-ASCII keys.
    assert client.post(
        "/api/settings/provider",
        json={"name": "relay", "model": "m1", "api_key": "sk-•••7777"},
        headers=auth,
    ).status_code == 400
    assert client.post(
        "/api/settings/provider",
        json={"name": "relay", "model": "m1", "api_key": "sk-bad key"},
        headers=auth,
    ).status_code == 400

    # Rejects changing endpoint origin or protocol while leaving api_key blank.
    assert client.post(
        "/api/settings/provider",
        json={"name": "relay", "model": "m1", "base_url": "https://other.example.com/v1", "api_key": ""},
        headers=auth,
    ).status_code == 400
    assert client.post(
        "/api/settings/provider",
        json={"name": "relay", "model": "m1", "protocol": "anthropic", "api_key": ""},
        headers=auth,
    ).status_code == 400

    # Normalizes /chat/completions suffix and allows deleting `use:`-only entry.
    norm = client.post(
        "/api/settings/provider",
        json={
            "name": "relay",
            "model": "m2",
            "protocol": "openai-compat",
            "base_url": "https://relay.example.com/v1/chat/completions",
            "api_key": "",
        },
        headers=auth,
    )
    assert norm.status_code == 200
    raw2 = yaml.safe_load(state.user_config_file.read_text(encoding="utf-8"))
    assert raw2["providers"][1]["base_url"] == "https://relay.example.com/v1"
    assert raw2["providers"][1]["api_key"] == "sk-relay-secret-7777"

    assert client.delete("/api/settings/provider/moonshot", headers=auth).status_code == 200
    raw3 = yaml.safe_load(state.user_config_file.read_text(encoding="utf-8"))
    assert len(raw3["providers"]) == 1 and raw3["providers"][0]["name"] == "relay"


def test_git_status_and_diff_endpoints(tmp_path):
    proj_path = tmp_path / "demo_proj"
    proj_path.mkdir()
    subprocess.run(["git", "init"], cwd=proj_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=proj_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=proj_path, check=True)
    (proj_path / "a.txt").write_text("line1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=proj_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=proj_path, check=True, capture_output=True)
    (proj_path / "a.txt").write_text("line1\nline2\n", encoding="utf-8")

    state = _make_state(tmp_path)
    proj = str(proj_path.resolve())
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer test-token-123"}

    st = client.get("/api/git/status", params={"project": proj}, headers=auth)
    assert st.status_code == 200 and st.json()["is_repo"] is True
    assert any(f["path"] == "a.txt" for f in st.json()["files"])

    diff = client.get("/api/git/diff", params={"project": proj, "path": "a.txt"}, headers=auth)
    assert diff.status_code == 200 and "+line2" in diff.json()["diff"]


def test_sse_turn_streams_events_images_permission_and_session_crud(tmp_path):
    seen_decision = []
    seen_images = []

    class FakeService:
        def __init__(self, permission_prompt):
            self.conversation = Conversation()
            self._permission_prompt = permission_prompt

        async def run_turn(self, _mode):
            last = self.conversation.messages()[-1]
            for img in getattr(last, "images", ()) or ():
                if getattr(img, "media_type", None):
                    assert isinstance(img.data, str) and len(img.data) > 0
                    seen_images.append(img.media_type)
            yield Event(thinking="analyzing")
            decision = await self._permission_prompt(SimpleNamespace(
                tool_name="run",
                reason="need command",
                command="echo hi",
                options=("allow_once", "deny"),
            ))
            seen_decision.append(decision)
            yield Event(text=f"done:{decision}")
            yield Event(done=True, outcome="completed")

        def cancel(self):
            return True

    def builder(_project, *, permission_prompt=None, **_kwargs):
        return FakeService(permission_prompt), lambda: None

    state = _make_state(tmp_path, service_builder=builder)
    proj = str((tmp_path / "demo_proj").resolve())
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer test-token-123"}

    sid = client.post("/api/sessions", json={"project": proj}, headers=auth).json()["session_id"]
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")

    events = []
    with client.stream(
        "POST",
        f"/api/sessions/{sid}/messages",
        json={"project": proj, "prompt": "hi", "images": [{"media_type": "image/png", "data": png_b64}]},
        headers=auth,
    ) as stream:
        assert stream.status_code == 200
        ev_name = ""
        for line in stream.iter_lines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                payload = json.loads(line[5:].strip())
                events.append((ev_name, payload))
                if ev_name == "permission_request":
                    rep = client.post(
                        f"/api/permissions/{payload['permission_id']}",
                        json={
                            "decision": "allow_once",
                            "project": proj,
                            "session_id": sid,
                            "run_id": payload["run_id"],
                        },
                        headers=auth,
                    )
                    assert rep.status_code == 200 and rep.json()["ok"] is True

    assert seen_decision == ["allow_once"]
    assert seen_images == ["image/png"]

    # Rename & delete persisted session.
    ren = client.patch(f"/api/sessions/{sid}", json={"project": proj, "title": "新标题"}, headers=auth)
    assert ren.status_code == 200 and ren.json()["title"] == "新标题"
    dele = client.delete(f"/api/sessions/{sid}", params={"project": proj}, headers=auth)
    assert dele.status_code == 200 and dele.json()["ok"] is True


def test_terminal_spawn_write_stream_and_close(tmp_path):
    state = _make_state(tmp_path)
    proj = str((tmp_path / "demo_proj").resolve())
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer test-token-123"}

    spawned = client.post("/api/terminal", json={"project": proj, "cols": 80, "rows": 24}, headers=auth)
    assert spawned.status_code == 200
    tid = spawned.json()["terminal_id"]
    try:
        assert client.post(f"/api/terminal/{tid}/resize", json={"cols": 100, "rows": 30}, headers=auth).json()["ok"] is True
        marker = "CP_TERM_SMOKE_42"
        assert client.post(f"/api/terminal/{tid}/input", json={"data": f"echo {marker}\r\n"}, headers=auth).json()["ok"] is True
        import time
        from codepulse.server.terminal import strip_ansi
        deadline = time.monotonic() + 18.0
        next_resend = time.monotonic() + 3.0
        buf = ""
        while time.monotonic() < deadline:
            session = state.terminals._sessions.get(tid)
            if session is not None:
                with session.history_lock:
                    buf = strip_ansi("".join(session.history))
                if marker in buf:
                    break
            if time.monotonic() >= next_resend:
                # Under heavy parallel CPU load on Windows, PowerShell cold start can
                # drop input written before PSReadLine initializes; retry once ready.
                client.post(f"/api/terminal/{tid}/input", json={"data": f"echo {marker}\r\n"}, headers=auth)
                next_resend = time.monotonic() + 3.0
            time.sleep(0.15)
        assert marker in buf, repr(buf[:400])
    finally:
        assert client.delete(f"/api/terminal/{tid}", headers=auth).json()["ok"] is True


def test_session_id_traversal_open_external_token_and_git_unicode(tmp_path, monkeypatch):
    proj_path = tmp_path / "demo_proj"
    proj_path.mkdir()
    subprocess.run(["git", "init"], cwd=proj_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=proj_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=proj_path, check=True)
    cn_file = proj_path / "中文测试.txt"
    cn_file.write_text("alpha\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=proj_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=proj_path, check=True, capture_output=True)
    cn_file.write_text("alpha\nbeta\n", encoding="utf-8")

    state = _make_state(tmp_path)
    proj = str(proj_path.resolve())
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer test-token-123"}

    # Invalid session_id values rejected at boundary.
    assert client.get("/api/sessions/..secret", params={"project": proj}, headers=auth).status_code == 400
    assert client.patch("/api/sessions/bad..id", json={"project": proj, "title": "x"}, headers=auth).status_code == 400
    assert client.delete("/api/sessions/..bad", params={"project": proj}, headers=auth).status_code == 400

    # Unicode filename returned unescaped by git status and diff.
    st = client.get("/api/git/status", params={"project": proj}, headers=auth)
    assert st.status_code == 200 and any(f["path"] == "中文测试.txt" for f in st.json()["files"])
    diff = client.get("/api/git/diff", params={"project": proj, "path": "中文测试.txt"}, headers=auth)
    assert diff.status_code == 200 and "+beta" in diff.json()["diff"]

    # Standalone --app launch always replaces spoofed/missing _cp_preview token.
    prev = client.post("/api/preview/start", json={"project": proj, "rel": "index.html"}, headers=auth).json()
    launched = []
    monkeypatch.setattr("codepulse.server.app._find_chromium_executable", lambda: "chrome.exe")
    monkeypatch.setattr("codepulse.server.app.subprocess.Popen", lambda argv, **kw: launched.append(argv))
    ext = client.post("/api/preview/open-external", json={"url": prev["direct_url"]}, headers=auth)
    assert ext.status_code == 200
    assert "_cp_preview=" in ext.json()["url"]
    assert launched and "_cp_preview=" in launched[0][1]
    spoofed = client.post(
        "/api/preview/open-external",
        json={"url": prev["direct_url"] + "?_cp_preview=spoofed"},
        headers=auth,
    )
    assert spoofed.status_code == 200 and "_cp_preview=spoofed" not in spoofed.json()["url"]
    assert client.post("/api/preview/open-external", json={"url": "https://evil.example"}, headers=auth).status_code == 400
    assert client.get("/favicon.ico").status_code == 204
