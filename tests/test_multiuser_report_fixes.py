"""Regression tests for fixes from multiuser_security_report.md (F-02..F-08)."""
from __future__ import annotations

import asyncio
import io
import json
import subprocess
import threading
from types import SimpleNamespace

import httpx
import pytest
import yaml
from starlette.testclient import TestClient

from codepulse import sessions
from codepulse.account.protocol import generate_pkce
from codepulse.account.server import ACCESS_TTL_SECONDS, create_server, validate_avatar_url
from codepulse.agent.types import Event
from codepulse.automation.runner import _pump_bounded_output
from codepulse.background import BackgroundTasks, _Task, background_scope, scope_key
from codepulse.compact import new_session_runtime
from codepulse.compact.images import image_archive_transaction
from codepulse.conversation import Conversation
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.request_trace import TurnTrace, _write_payload_trace
from codepulse.secret_guard import redact
from codepulse.server import ServerState, create_app
from codepulse.task.manager import BackgroundTask, Manager as TaskManager, Status


# ── F-02: secret_guard underscore prefix boundary + payload-trace ────────
@pytest.mark.parametrize(
    "sample,leaked",
    [
        ("SECRET_sk-abcd1234efgh5678ijkl9012", "sk-abcd1234efgh5678ijkl9012"),
        ("TOK_cpa_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123", "cpa_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"),
        ("TOK_cpr_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123", "cpr_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"),
        ("GIT_ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123", "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"),
        ("AWS_AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
        ("VAR_hf_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123", "hf_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"),
        ("pref_sk-pref-1234567890abcdef", "sk-pref-1234567890abcdef"),
    ],
)
def test_f02_secret_guard_masks_underscore_prefixed_tokens(sample: str, leaked: str) -> None:
    masked, hits = redact(sample)
    assert hits >= 1
    assert leaked not in masked
    assert "[redacted]" in masked


def test_f02_secret_guard_does_not_false_positive_words_ending_in_sk() -> None:
    text = "task-1234567890abcdef disk-1234567890abcdef flask-1234567890abcdef"
    masked, hits = redact(text)
    assert hits == 0
    assert masked == text


def test_f02_payload_trace_redacts_underscore_prefixed_key(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CODEPULSE_TRACE_PAYLOAD", "1")
    trace = TurnTrace(tmp_path, provider="demo", model="deepseek-v4.1-flash-1214")
    try:
        _write_payload_trace(
            trace,
            "openai-compat",
            SimpleNamespace(routine_continuation=False),
            {"messages": [{"role": "user", "content": "pref_sk-pref-1234567890abcdef"}]},
        )
    finally:
        trace.close()
    raw = (tmp_path / "payload-trace.jsonl").read_text(encoding="utf-8")
    assert "sk-pref-1234567890abcdef" not in raw
    assert "[redacted]" in raw


# ── F-03 / F-05 / F-07: Web server scope, bypass, redaction, auth, paths ─
def _make_dual_project_state(tmp_path, *, service_builder=None, allow_bypass=False):
    pa = tmp_path / "proj_A"
    pb = tmp_path / "proj_B"
    pa.mkdir()
    pb.mkdir()
    (pa / "notes.txt").write_text(
        "key=sk-webfile-SECRET-1234567890abcdef\nDB_PASSWORD=SuperSecretPass99!\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "user-config.yaml"
    cfg.write_text(
        yaml.safe_dump({
            "providers": [
                {
                    "name": "demo",
                    "model": "m1",
                    "protocol": "openai-compat",
                    "base_url": "https://relay.example.com/v1?api_key=sk-baseurl-SECRET-1234",
                    "api_key": "sk-prov-SECRET-9876543210",
                }
            ],
            "mcp_servers": {
                "remote": {
                    "type": "http",
                    "url": "https://u:pw@mcp.example.com/sse?api_key=sk-mcpurl-SECRET-5555&mode=ok",
                    "enabled": True,
                }
            },
        }),
        encoding="utf-8",
    )
    state = ServerState(
        token="secret-web-tok",
        extra_projects=[pa, pb],
        allowed_hosts={"testserver"},
        user_config_file=cfg,
        service_builder=service_builder,
        allow_bypass_permissions=allow_bypass,
    )
    return state, pa.resolve(), pb.resolve()


def test_f03_f05_f07_web_server_hardening(tmp_path) -> None:
    seen_steers: list[str] = []
    entered = threading.Event()
    release = threading.Event()

    class HoldService:
        def __init__(self, perm_prompt):
            self.conversation = Conversation()
            self._perm_prompt = perm_prompt

        async def run_turn(self, _mode):
            entered.set()
            await self._perm_prompt(SimpleNamespace(tool_name="run", reason="check", command="echo 1"))
            while not release.is_set():
                await asyncio.sleep(0.01)
            yield Event(text="ok", done=True)

        def cancel(self):
            release.set()
            return True

        def steer(self, text):
            seen_steers.append(text)
            return "queued"

    state, pa, pb = _make_dual_project_state(
        tmp_path,
        service_builder=lambda _cwd, permission_prompt=None, **_kw: (HoldService(permission_prompt), lambda: None),
    )
    # Prepare git repo in proj_A with secret diff
    subprocess.run(["git", "init"], cwd=pa, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=pa, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=pa, check=True)
    (pa / "diffme.txt").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "add", "diffme.txt"], cwd=pa, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=pa, check=True, capture_output=True)
    (pa / "diffme.txt").write_text("clean\ntok=sk-gitdiff-SECRET-1234567890abcdef\nDB_PASSWORD=DiffPass!123\n", encoding="utf-8")

    # Prepare session with secret text
    w = sessions.Writer(str(pa), "sess-sec-1")
    w.append(Message("user", "my key is sk-sess-SECRET-1234567890abcdef"))
    w.close()

    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer secret-web-tok"}

    # WEB-02: query ?token= rejected
    assert client.get("/api/bootstrap", params={"token": "secret-web-tok"}).status_code == 401
    boot = client.get("/api/bootstrap", headers=auth)
    assert boot.status_code == 200
    assert "bypassPermissions" not in boot.json()["permission_modes"]

    # WEB-03: bypassPermissions rejected by default
    bypass = client.post(
        "/api/sessions/sess-bypass/messages",
        json={"project": str(pa), "prompt": "hi", "permission_mode": "bypassPermissions"},
        headers=auth,
    )
    assert bypass.status_code == 403

    # SEC-02: files/content, git/diff, and sessions/{id} redact secrets
    fresp = client.get("/api/files/content", params={"project": str(pa), "rel": "notes.txt"}, headers=auth)
    assert fresp.status_code == 200
    assert "sk-webfile-SECRET-1234567890abcdef" not in fresp.json()["content"]
    assert "SuperSecretPass99!" not in fresp.json()["content"]
    assert fresp.json()["secrets_redacted"] >= 2

    dresp = client.get("/api/git/diff", params={"project": str(pa), "path": "diffme.txt"}, headers=auth)
    assert dresp.status_code == 200
    assert "sk-gitdiff-SECRET-1234567890abcdef" not in dresp.json()["diff"]
    assert "DiffPass!123" not in dresp.json()["diff"]

    sresp = client.get("/api/sessions/sess-sec-1", params={"project": str(pa)}, headers=auth)
    assert sresp.status_code == 200
    assert "sk-sess-SECRET-1234567890abcdef" not in sresp.text

    # SEC-03: settings hides absolute config path and redacts URL credentials
    settings = client.get("/api/settings", headers=auth).json()
    assert str(tmp_path) not in settings["config_path"]
    assert "sk-baseurl-SECRET-1234" not in settings["providers"][0]["base_url"]
    target = settings["mcp_servers"][0]["target"]
    assert "sk-mcpurl-SECRET-5555" not in target
    assert "u:pw@" not in target
    assert "mode=ok" in target

    # SEC-04: error responses do not expose absolute paths
    unreg = tmp_path / "unregistered_dir"
    unreg.mkdir()
    err_unreg = client.get("/api/files", params={"project": str(unreg)}, headers=auth)
    assert err_unreg.status_code == 403
    assert str(unreg) not in err_unreg.text
    err_sess = client.get("/api/sessions/no-such-session", params={"project": str(pa)}, headers=auth)
    assert err_sess.status_code == 404
    assert str(pa) not in err_sess.text

    # WEB-04 / WEB-STEER / WEB-05: omitting scope params rejected (400)
    assert client.post("/api/sessions/s-live/cancel", headers=auth).status_code == 400
    assert client.post("/api/sessions/s-live/steer", json={"text": "x"}, headers=auth).status_code == 400
    assert client.post("/api/permissions/perm-x", json={"decision": "allow_once"}, headers=auth).status_code == 400
    assert client.post(
        "/api/permissions/perm-x",
        json={"decision": "allow_once", "project": str(pb), "session_id": "s-live"},
        headers=auth,
    ).status_code == 400
    assert seen_steers == []


def test_f03_bypass_permissions_allowed_when_enabled(tmp_path) -> None:
    class OkService:
        def __init__(self):
            self.conversation = Conversation()

        async def run_turn(self, _mode):
            yield Event(text="ok", done=True)

        def cancel(self):
            return True

    state, pa, _pb = _make_dual_project_state(
        tmp_path,
        service_builder=lambda *_a, **_kw: (OkService(), lambda: None),
        allow_bypass=True,
    )
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer secret-web-tok"}
    assert "bypassPermissions" in client.get("/api/bootstrap", headers=auth).json()["permission_modes"]
    with client.stream(
        "POST",
        "/api/sessions/sess-ok/messages",
        json={"project": str(pa), "prompt": "hi", "permission_mode": "bypassPermissions"},
        headers=auth,
    ) as stream:
        assert stream.status_code == 200


# ── F-04 / F-07 / F-08: account.server hardening ─────────────────────────
def test_f04_f07_f08_account_server_hardening(tmp_path) -> None:
    server = create_server(host="127.0.0.1", port=0, db_path=tmp_path / "auth.db")
    base = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert ACCESS_TTL_SECONDS <= 3600

        with httpx.Client(base_url=base, trust_env=False) as api, \
                httpx.Client(base_url=base, trust_env=False) as alice_browser, \
                httpx.Client(base_url=base, trust_env=False) as bob_browser, \
                httpx.Client(base_url=base, trust_env=False) as attacker_browser:

            def new_ticket():
                v, c = generate_pkce()
                r = api.post("/api/auth/tickets", json={"code_challenge": c})
                assert r.status_code == 200
                data = r.json()
                return data["ticket_id"], data["authorize_url"], v

            # Register Alice via browser SSO
            t1, u1, v1 = new_ticket()
            assert alice_browser.get(u1).status_code == 200
            csrf_a = alice_browser.cookies["cp_csrf"]
            reg_a = alice_browser.post(
                "/sso/api/register",
                headers={"Origin": base, "X-CSRF-Token": csrf_a},
                json={"ticket": t1, "username": "alice_sec", "password": "password123"},
            )
            assert reg_a.status_code == 200
            csrf_a = reg_a.json()["csrf"]
            poll_a = api.get(f"/api/auth/tickets/{t1}", headers={"X-Code-Verifier": v1}).json()
            acc_a, ref_a = poll_a["access_token"], poll_a["refresh_token"]

            # AUTH-05: register with invalid ticket creates NO orphan user
            orphan = alice_browser.post(
                "/sso/api/register",
                headers={"Origin": base, "X-CSRF-Token": csrf_a},
                json={"ticket": "invalid-ticket-id", "username": "orphan_sec", "password": "password123"},
            )
            assert orphan.status_code == 400
            assert server.db.authenticate_user("orphan_sec", "password123") is None

            # Register Bob
            t2, u2, v2 = new_ticket()
            assert bob_browser.get(u2).status_code == 200
            csrf_b = bob_browser.cookies["cp_csrf"]
            reg_b = bob_browser.post(
                "/sso/api/register",
                headers={"Origin": base, "X-CSRF-Token": csrf_b},
                json={"ticket": t2, "username": "bob_sec", "password": "password123"},
            )
            assert reg_b.status_code == 200
            csrf_b = reg_b.json()["csrf"]
            poll_b = api.get(f"/api/auth/tickets/{t2}", headers={"X-Code-Verifier": v2}).json()
            acc_b, ref_b = poll_b["access_token"], poll_b["refresh_token"]

            # AUTH-09: attacker with own CSRF cannot deny Bob's pending ticket
            t_victim, u_victim, v_victim = new_ticket()
            _ta, ua, _va = new_ticket()
            assert attacker_browser.get(ua).status_code == 200
            csrf_att = attacker_browser.cookies["cp_csrf"]
            deny_att = attacker_browser.post(
                "/sso/api/deny",
                headers={"Origin": base, "X-CSRF-Token": csrf_att},
                json={"ticket": t_victim},
            )
            assert deny_att.status_code == 403
            assert api.get(f"/api/auth/tickets/{t_victim}", headers={"X-Code-Verifier": v_victim}).json()["status"] == "pending"

            # Visiting authorize URL without nonce must not grant cancel capability
            no_nonce = attacker_browser.get(f"/sso/authorize?ticket={t_victim}")
            assert no_nonce.status_code == 200
            deny_no_nonce = attacker_browser.post(
                "/sso/api/deny",
                headers={"Origin": base, "X-CSRF-Token": attacker_browser.cookies["cp_csrf"]},
                json={"ticket": t_victim},
            )
            assert deny_no_nonce.status_code == 403

            # Legitimate owner who opened full authorize_url can deny
            assert bob_browser.get(u_victim).status_code == 200
            assert bob_browser.post(
                "/sso/api/deny",
                headers={"Origin": base, "X-CSRF-Token": csrf_b},
                json={"ticket": t_victim},
            ).status_code == 200
            assert api.get(f"/api/auth/tickets/{t_victim}", headers={"X-Code-Verifier": v_victim}).json()["status"] == "denied"

            # AUTH-12: mixing Alice Bearer + Bob refresh_token returns 403 and preserves Bob
            mix = api.post(
                "/api/auth/logout",
                headers={"Authorization": f"Bearer {acc_a}"},
                json={"refresh_token": ref_b},
            )
            assert mix.status_code == 403
            assert api.get("/api/auth/me", headers={"Authorization": f"Bearer {acc_b}"}).status_code == 200

            # AUTH-10: API logout also invalidates linked browser session
            assert api.post(
                "/api/auth/logout",
                headers={"Authorization": f"Bearer {acc_a}"},
                json={"refresh_token": ref_a},
            ).status_code == 200
            t_after, u_after, _v_after = new_ticket()
            # Old session CSRF is rejected immediately (403).
            assert alice_browser.post(
                "/sso/api/approve",
                headers={"Origin": base, "X-CSRF-Token": csrf_a},
                json={"ticket": t_after},
            ).status_code == 403
            # Even after fetching a fresh cp_csrf cookie, the deleted session returns 401.
            assert alice_browser.get(u_after).status_code == 200
            fresh_csrf_a = alice_browser.cookies["cp_csrf"]
            assert alice_browser.post(
                "/sso/api/approve",
                headers={"Origin": base, "X-CSRF-Token": fresh_csrf_a},
                json={"ticket": t_after},
            ).status_code == 401

            # AUTH-11: SSO logout also revokes linked Bearer grants
            assert bob_browser.post(
                "/sso/api/logout",
                headers={"Origin": base, "X-CSRF-Token": csrf_b},
                json={},
            ).status_code == 200
            assert api.get("/api/auth/me", headers={"Authorization": f"Bearer {acc_b}"}).status_code == 401

            # AUTH-13: change_password clears in-memory _deliveries immediately
            t_pw, _u_pw, v_pw = new_ticket()
            bob_acct = server.db.get_user(poll_b["account"]["uid"])
            assert bob_acct is not None
            server.db.approve_ticket(t_pw, bob_acct["uid"])
            server.db.change_password(bob_acct["uid"], "newpassword456")
            assert api.get(f"/api/auth/tickets/{t_pw}", headers={"X-Code-Verifier": v_pw}).status_code == 404
    finally:
        server.shutdown()
        server.server_close()
        server.db.close()


def test_f08_validate_avatar_url_strict() -> None:
    assert validate_avatar_url("") == ""
    assert validate_avatar_url("https://example.com/avatar.png") == "https://example.com/avatar.png"
    assert validate_avatar_url("data:image/png;base64,iVBORw0KGgo=").startswith("data:image/png;base64,")
    for bad in (
        "javascript:alert(1)",
        "http://169.254.169.254/latest/meta-data/",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/avatar.png",
        "https://user:pass@example.com/a.png",
        "https://intranet/a.png",
        "data:image/png;base64,aGVsbG8=",
        "data:image/jpeg;base64,iVBORw0KGgo=",
    ):
        with pytest.raises(ValueError):
            validate_avatar_url(bad)


# ── F-06: persisted output redaction ─────────────────────────────────────
def test_f06_automation_pump_redacts_split_secret(tmp_path) -> None:
    # Force a secret (with underscore prefix) to span the 65536-byte chunk boundary,
    # both with a newline shortly after and inside a >70 KiB single line without newline.
    secret = "sk-autolog-SECRET-1234567890abcdef"
    raw = (
        "x" * (65536 - 11) + "_" + secret + "\n"
        + "y" * 65536 + " " + secret + " " + "z" * 4096 + "\n"
        + "DB_PASSWORD=AutoRunnerPass!\n"
    ).encode("utf-8")
    logfile = tmp_path / "run.log"
    _pump_bounded_output(io.BytesIO(raw), logfile)
    content = logfile.read_text(encoding="utf-8")
    assert secret not in content
    assert "AutoRunnerPass!" not in content
    assert content.count("[redacted]") >= 3


def test_f06_task_manager_persist_redacts_secrets(tmp_path) -> None:
    tm = TaskManager(storage_dir=tmp_path)
    secret = "sk-subtask-SECRET-1234567890abcdef"
    conv = Conversation.from_messages([Message("user", f"token={secret}")])
    bt = BackgroundTask(
        id="task_sec1",
        name="worker",
        sub_agent=None,
        conv=conv,
        task=f"run with {secret}",
        result=f"done {secret}",
        status=Status.COMPLETED,
    )
    asyncio.run(tm._persist(bt))
    stored = (tmp_path / "task_sec1.json").read_text(encoding="utf-8")
    assert secret not in stored
    assert "[redacted]" in stored


def test_f06_compaction_archive_redacts_secrets_and_preserves_ids(tmp_path) -> None:
    rt = new_session_runtime(tmp_path)
    secret = "sk-compact-SECRET-1234567890abcdef"
    msgs = [
        Message("user", f"secret is {secret}"),
        Message("assistant", "", tool_uses=[ToolUseBlock("tu_1", "read", {"api_key": secret, "path": "a.py"})]),
        Message("user", "", tool_results=[ToolResultBlock("tu_1", f"out={secret}", False)]),
    ]
    with image_archive_transaction(rt) as archive:
        serialized = archive.serialize_history(msgs)
    assert secret not in serialized
    parsed = json.loads(serialized)
    assert parsed[1]["tool_uses"][0]["tool_use_id"] == "tu_1"
    assert parsed[2]["tool_results"][0]["tool_use_id"] == "tu_1"


def test_f07_server_main_does_not_print_token_to_stdout(tmp_path, monkeypatch, capsys) -> None:
    from codepulse.server import __main__ as server_main

    captured_ready = tmp_path / "ready.json"

    class _FakeServer:
        def __init__(self, config):
            self.config = config
            self.should_exit = False

        def run(self):
            return None

    monkeypatch.setattr(server_main.uvicorn, "Server", _FakeServer)
    rc = server_main.main([
        "--port", "0",
        "--ready-file", str(captured_ready),
        "--print-ready-json",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "#token=" not in out
    stdout_json = json.loads(out.strip())
    assert "token" not in stdout_json
    ready_json = json.loads(captured_ready.read_text(encoding="utf-8"))
    assert ready_json["token"] and ready_json["token"] not in out


# ── F-08: background scoped helpers ──────────────────────────────────────
def test_f08_background_output_and_cancel_enforce_scope(tmp_path) -> None:
    pa = tmp_path / "projA"
    pb = tmp_path / "projB"
    scope_a = scope_key(pa, "sessA")
    scope_b = scope_key(pb, "sessB")
    hub = BackgroundTasks()
    task = _Task("bg1", "test", "", "", scope_a)
    task.head.extend(b"ALPHA_SECRET_OUT")
    task.total_bytes = len(task.head)
    task.drained.set()
    hub._tasks["bg1"] = task

    assert hub.output_text("bg1", scope=scope_b) == ("", 0)
    assert hub.full_output("bg1", scope=scope_b) == ""
    assert hub.cancel("bg1", scope=scope_b) == "not_found"
    assert hub.cancel_async("bg1", scope=scope_b) == "not_found"

    with background_scope(pb, "sessB"):
        assert hub.output_text("bg1") == ("", 0)
        assert hub.full_output("bg1") == ""
        assert hub.cancel("bg1") == "not_found"

    with background_scope(pa, "sessA"):
        assert "ALPHA_SECRET_OUT" in hub.full_output("bg1")


# ── F-01 / AUTH-02 / MEM-01 / TASK-01 / TOOL-03 / SEC-07 ─────────────────
def test_f01_account_rbac_tenant_and_role_revocation(tmp_path) -> None:
    server = create_server(host="127.0.0.1", port=0, db_path=tmp_path / "rbac.db")
    base = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        alice = server.db.register_user("alice_r", "password123", role="user", tenant_id="tenant_a")
        bob = server.db.register_user("bob_r", "password123", role="user", tenant_id="tenant_b")
        admin_a = server.db.register_user("admin_a", "password123", role="admin", tenant_id="tenant_a")

        def issue_token(uid: str) -> str:
            v, c = generate_pkce()
            tid = server.db.create_ticket(c)
            server.db.approve_ticket(tid, uid)
            code, payload = server.db.poll_ticket(tid, v)
            assert code == 200
            return payload["access_token"]

        tok_alice = issue_token(alice["uid"])
        tok_bob = issue_token(bob["uid"])
        tok_admin_a = issue_token(admin_a["uid"])

        with httpx.Client(base_url=base, trust_env=False) as client:
            # PATCH /api/auth/me must ignore client role/tenant_id injection
            patch = client.patch(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={"nickname": "AliceNew", "role": "admin", "tenant_id": "tenant_b"},
            )
            assert patch.status_code == 200
            acct = patch.json()["account"]
            assert acct["role"] == "user" and acct["tenant_id"] == "tenant_a"

            # Non-admin denied admin endpoints
            assert client.get("/api/admin/users", headers={"Authorization": f"Bearer {tok_alice}"}).status_code == 403
            assert client.patch(
                f"/api/admin/users/{bob['uid']}/role",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={"role": "admin"},
            ).status_code == 403

            # Admin in tenant_a sees only tenant_a users and cannot touch tenant_b
            users_resp = client.get("/api/admin/users", headers={"Authorization": f"Bearer {tok_admin_a}"})
            assert users_resp.status_code == 200
            uids = {u["uid"] for u in users_resp.json()["users"]}
            assert alice["uid"] in uids and admin_a["uid"] in uids and bob["uid"] not in uids
            assert client.patch(
                f"/api/admin/users/{bob['uid']}/role",
                headers={"Authorization": f"Bearer {tok_admin_a}"},
                json={"role": "admin"},
            ).status_code == 404

            # Promoting alice bumps auth_version and immediately revokes her old token
            promo = client.patch(
                f"/api/admin/users/{alice['uid']}/role",
                headers={"Authorization": f"Bearer {tok_admin_a}"},
                json={"role": "admin"},
            )
            assert promo.status_code == 200 and promo.json()["account"]["role"] == "admin"
            assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_alice}"}).status_code == 401
            assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_bob}"}).status_code == 200
    finally:
        server.shutdown()
        server.server_close()
        server.db.close()


def test_f01_web_server_multi_user_isolation(tmp_path) -> None:
    from codepulse.account.server import AuthDatabase

    db = AuthDatabase(tmp_path / "web_auth.db", scrypt_n=1024)
    try:
        alice = db.register_user("alice_w", "password123", role="user", tenant_id="t1")
        bob = db.register_user("bob_w", "password123", role="user", tenant_id="t1")
        admin = db.register_user("admin_w", "password123", role="admin", tenant_id="t1")

        def token_for(uid: str) -> str:
            v, c = generate_pkce()
            tid = db.create_ticket(c)
            db.approve_ticket(tid, uid)
            return db.poll_ticket(tid, v)[1]["access_token"]

        tok_alice = token_for(alice["uid"])
        tok_bob = token_for(bob["uid"])
        tok_admin = token_for(admin["uid"])

        class OkService:
            def __init__(self):
                self.conversation = Conversation()

            async def run_turn(self, _mode):
                yield Event(text="ok", done=True)

            def cancel(self):
                return True

        shared_proj = tmp_path / "shared_admin_proj"
        shared_proj.mkdir()
        state = ServerState(
            token="legacy-shared-token",
            extra_projects=[shared_proj],
            allowed_hosts={"testserver"},
            user_config_file=tmp_path / "admin-config.yaml",
            service_builder=lambda *_a, **_kw: (OkService(), lambda: None),
            allow_bypass_permissions=True,
            auth_db=db,
            workspaces_root=tmp_path / "workspaces",
        )
        client = TestClient(create_app(state))
        h_alice = {"Authorization": f"Bearer {tok_alice}"}
        h_bob = {"Authorization": f"Bearer {tok_bob}"}
        h_admin = {"Authorization": f"Bearer {tok_admin}"}

        # Process-wide shared token MUST be rejected in multi-user mode
        assert client.get("/api/bootstrap", headers={"Authorization": "Bearer legacy-shared-token"}).status_code == 401
        assert client.get("/api/health").json()["auth_mode"] == "multi_user"
        assert client.get("/api/auth/me", headers=h_alice).json()["user_id"] == alice["uid"]

        boot_a = client.get("/api/bootstrap", headers=h_alice).json()
        boot_b = client.get("/api/bootstrap", headers=h_bob).json()
        ws_a = boot_a["active_project"]
        ws_b = boot_b["active_project"]
        assert ws_a != ws_b
        assert "bypassPermissions" not in boot_a["permission_modes"]
        assert "bypassPermissions" in client.get("/api/bootstrap", headers=h_admin).json()["permission_modes"]

        # Alice cannot access Bob's workspace or admin shared project
        assert client.get("/api/files", params={"project": ws_b}, headers=h_alice).status_code == 403
        assert client.get("/api/files", params={"project": str(shared_proj)}, headers=h_alice).status_code == 403
        assert client.get("/api/files", params={"project": str(shared_proj)}, headers=h_admin).status_code == 200

        # Non-admin denied bypassPermissions, /api/metrics, and /api/shutdown
        assert client.post(
            "/api/sessions/sa/messages",
            json={"project": ws_a, "prompt": "hi", "permission_mode": "bypassPermissions"},
            headers=h_alice,
        ).status_code == 403
        assert client.get("/api/metrics", headers=h_alice).status_code == 403
        assert client.post("/api/shutdown", headers=h_alice).status_code == 403
        assert client.get("/api/metrics", headers=h_admin).status_code == 200

        # Admin can use bypassPermissions when server enables it
        with client.stream(
            "POST",
            "/api/sessions/sadmin/messages",
            json={"project": str(shared_proj), "prompt": "hi", "permission_mode": "bypassPermissions"},
            headers=h_admin,
        ) as stream:
            assert stream.status_code == 200

        # Per-user settings isolation
        assert client.post(
            "/api/settings/provider",
            json={"name": "alice_p", "model": "m1", "protocol": "openai-compat", "base_url": "https://a.example/v1", "api_key": "sk-alice-key-1234567890"},
            headers=h_alice,
        ).status_code == 200
        bob_settings = client.get("/api/settings", headers=h_bob).json()
        assert bob_settings["providers"] == []
        alice_settings = client.get("/api/settings", headers=h_alice).json()
        assert len(alice_settings["providers"]) == 1
        assert "sk-alice-key-1234567890" not in json.dumps(alice_settings)
    finally:
        db.close()


def test_f01_shared_project_cross_user_turn_perm_terminal_isolation(tmp_path) -> None:
    from codepulse.account.server import AuthDatabase

    db = AuthDatabase(tmp_path / "shared_auth.db", scrypt_n=1024)
    try:
        alice = db.register_user("alice_sh", "password123", role="user", tenant_id="t1")
        bob = db.register_user("bob_sh", "password123", role="user", tenant_id="t1")

        def token_for(uid: str) -> str:
            v, c = generate_pkce()
            tid = db.create_ticket(c)
            db.approve_ticket(tid, uid)
            return db.poll_ticket(tid, v)[1]["access_token"]

        tok_alice = token_for(alice["uid"])
        tok_bob = token_for(bob["uid"])
        shared = (tmp_path / "shared_ws").resolve()
        shared.mkdir()

        async def _run() -> None:
            entered = asyncio.Event()
            release = asyncio.Event()
            steered: list[str] = []

            class HoldService:
                def __init__(self, perm_prompt):
                    self.conversation = Conversation()
                    self._perm_prompt = perm_prompt

                async def run_turn(self, _mode):
                    entered.set()
                    await self._perm_prompt(SimpleNamespace(tool_name="run", reason="check", command="echo ok"))
                    await release.wait()
                    yield Event(text="done", done=True)

                def cancel(self):
                    release.set()
                    return True

                def steer(self, text):
                    steered.append(text)
                    return "queued"

            state = ServerState(
                allowed_hosts={"testserver"},
                service_builder=lambda *_a, permission_prompt=None, **_kw: (HoldService(permission_prompt), lambda: None),
                auth_db=db,
                user_projects_resolver=lambda _scope: [shared],
                workspaces_root=tmp_path / "workspaces",
            )
            app = create_app(state)
            from starlette.requests import Request as _Request

            def _route(path: str, method: str):
                for r in app.routes:
                    if getattr(r, "path", None) == path and method in getattr(r, "methods", ()):
                        return r.endpoint
                raise KeyError((method, path))

            def _req(method: str, path: str, *, token: str, body: dict | None = None, query: str = "", path_params=None):
                raw = json.dumps(body or {}).encode("utf-8")
                sent = False

                async def receive():
                    nonlocal sent
                    if not sent:
                        sent = True
                        return {"type": "http.request", "body": raw, "more_body": False}
                    await asyncio.sleep(3600)
                    return {"type": "http.disconnect"}

                req = _Request(
                    {
                        "type": "http",
                        "asgi": {"version": "3.0"},
                        "http_version": "1.1",
                        "method": method,
                        "scheme": "http",
                        "path": path,
                        "raw_path": path.encode(),
                        "query_string": query.encode(),
                        "headers": [
                            (b"host", b"testserver"),
                            (b"authorization", f"Bearer {token}".encode()),
                            (b"content-type", b"application/json"),
                        ],
                        "client": ("127.0.0.1", 12345),
                        "server": ("testserver", 80),
                    },
                    receive,
                )
                if path_params:
                    req.scope["path_params"] = path_params
                return req

            post_ep = _route("/api/sessions/{session_id}/messages", "POST")
            cancel_ep = _route("/api/sessions/{session_id}/cancel", "POST")
            steer_ep = _route("/api/sessions/{session_id}/steer", "POST")
            perm_ep = _route("/api/permissions/{permission_id}", "POST")
            term_spawn_ep = _route("/api/terminal", "POST")
            term_in_ep = _route("/api/terminal/{terminal_id}/input", "POST")
            term_del_ep = _route("/api/terminal/{terminal_id}", "DELETE")

            resp = await post_ep(_req(
                "POST",
                "/api/sessions/shared-live/messages",
                token=tok_bob,
                body={"project": str(shared), "prompt": "bob task"},
                path_params={"session_id": "shared-live"},
            ))
            assert resp.status_code == 200
            perm_info: dict[str, str] = {}
            async for chunk in resp.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
                ev = ""
                for line in text.splitlines():
                    if line.startswith("event:"):
                        ev = line[6:].strip()
                    elif line.startswith("data:") and ev == "permission_request":
                        data = json.loads(line[5:].strip())
                        perm_info["perm_id"] = data["permission_id"]
                        perm_info["run_id"] = data["run_id"]
                        # Cross-user attacks from Alice while Bob's turn waits on permission
                        c_res = await cancel_ep(_req(
                            "POST",
                            "/api/sessions/shared-live/cancel",
                            token=tok_alice,
                            body={"project": str(shared)},
                            path_params={"session_id": "shared-live"},
                        ))
                        assert c_res.status_code == 200 and json.loads(c_res.body)["cancelled"] is False
                        s_res = await steer_ep(_req(
                            "POST",
                            "/api/sessions/shared-live/steer",
                            token=tok_alice,
                            body={"project": str(shared), "text": "INJECTED"},
                            path_params={"session_id": "shared-live"},
                        ))
                        assert s_res.status_code == 409
                        p_res = await perm_ep(_req(
                            "POST",
                            f"/api/permissions/{perm_info['perm_id']}",
                            token=tok_alice,
                            body={
                                "decision": "allow_once",
                                "project": str(shared),
                                "session_id": "shared-live",
                                "run_id": perm_info["run_id"],
                            },
                            path_params={"permission_id": perm_info["perm_id"]},
                        ))
                        assert p_res.status_code == 403
                        # Bob approves his own permission cleanly
                        ok_res = await perm_ep(_req(
                            "POST",
                            f"/api/permissions/{perm_info['perm_id']}",
                            token=tok_bob,
                            body={
                                "decision": "allow_once",
                                "project": str(shared),
                                "session_id": "shared-live",
                                "run_id": perm_info["run_id"],
                            },
                            path_params={"permission_id": perm_info["perm_id"]},
                        ))
                        assert ok_res.status_code == 200 and json.loads(ok_res.body)["ok"] is True
                        release.set()

            assert perm_info.get("perm_id")
            assert steered == []

            # Terminal ownership isolation on shared project
            from urllib.parse import quote
            term_resp = await term_spawn_ep(_req(
                "POST",
                "/api/terminal",
                token=tok_bob,
                body={"project": str(shared), "cols": 80, "rows": 24},
            ))
            assert term_resp.status_code == 200
            tid = json.loads(term_resp.body)["terminal_id"]
            try:
                assert (await term_in_ep(_req(
                    "POST",
                    f"/api/terminal/{tid}/input",
                    token=tok_alice,
                    body={"project": str(shared), "data": "echo hi\r\n"},
                    path_params={"terminal_id": tid},
                ))).status_code == 403
                assert (await term_del_ep(_req(
                    "DELETE",
                    f"/api/terminal/{tid}",
                    token=tok_alice,
                    query=f"project={quote(str(shared))}",
                    path_params={"terminal_id": tid},
                ))).status_code == 403
            finally:
                assert (await term_del_ep(_req(
                    "DELETE",
                    f"/api/terminal/{tid}",
                    token=tok_bob,
                    query=f"project={quote(str(shared))}",
                    path_params={"terminal_id": tid},
                ))).status_code == 200

        asyncio.run(_run())
    finally:
        db.close()


def test_f01_memory_sessions_cache_runtime_pool_automation_and_browser_isolation(tmp_path, monkeypatch) -> None:
    from codepulse import session_cache
    from codepulse.automation.browser import BrowserWorker
    from codepulse.automation.store import Store
    from codepulse.memory.manager import MemoryManager
    from codepulse.session.runtime_pool import ProjectRuntimePool
    from codepulse.user_scope import UserScope, bind_user_scope

    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "cp_home"))
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cp_cache"))

    proj = tmp_path / "shared_repo"
    proj.mkdir()
    alice = UserScope(user_id="u-alice", tenant_id="t1", role="user")
    bob = UserScope(user_id="u-bob", tenant_id="t1", role="user")

    # MEM-01: Long-term user memory strictly isolated
    with bind_user_scope(alice):
        mm_a = MemoryManager(proj)
        mm_a.apply([{
            "action": "create",
            "type": "user",
            "slug": "secret_note",
            "title": "Alice Note",
            "content": "ALICE_PRIVATE_MEMORY_TOKEN_777",
        }])
        assert "ALICE_PRIVATE_MEMORY_TOKEN_777" in mm_a.build_system_reminder()

    with bind_user_scope(bob):
        mm_b = MemoryManager(proj)
        assert "ALICE_PRIVATE_MEMORY_TOKEN_777" not in mm_b.build_system_reminder()

    # ProjectRuntimePool creates distinct runtimes & MemoryManagers per user
    pool = ProjectRuntimePool(max_projects=4)
    with bind_user_scope(alice):
        rt_a, _ = pool.acquire(proj, enable_worktree=False)
    with bind_user_scope(bob):
        rt_b, _ = pool.acquire(proj, enable_worktree=False)
    assert rt_a is not rt_b
    assert rt_a.memory_manager.user_dir != rt_b.memory_manager.user_dir

    # Sessions & session_cache isolated per user even with identical session_id
    with bind_user_scope(alice):
        wa = sessions.Writer(str(proj), "shared-sid")
        wa.append(Message("user", "ALICE_SESSION_DATA"))
        wa.close()
        dir_a = sessions.sessions_dir(proj)
        cache_a = session_cache.entry_dir(str(dir_a), "shared-sid")
    with bind_user_scope(bob):
        assert sessions.list_sessions(str(proj)) == []
        wb = sessions.Writer(str(proj), "shared-sid")
        wb.append(Message("user", "BOB_SESSION_DATA"))
        wb.close()
        dir_b = sessions.sessions_dir(proj)
        cache_b = session_cache.entry_dir(str(dir_b), "shared-sid")
    assert dir_a != dir_b and cache_a != cache_b

    # TASK-01: Automation store strictly isolated by (tenant_id, user_id)
    store = Store(tmp_path / "auto_home")
    spec = {"name": "check", "prompt": "do", "kind": "reminder", "trigger": "date", "run_at": "2099-01-01T00:00:00+00:00"}
    with bind_user_scope(alice):
        store.put("t_alice", proj, spec)
        assert len(store.tasks(proj)) == 1
        assert store.count_tasks(proj) == 1
        run_id = store.begin(store.get("t_alice", proj))
        assert run_id is not None
        store.finish(run_id, "completed", "ALICE_RESULT")
    with bind_user_scope(bob):
        assert store.tasks(proj) == []
        assert store.count_tasks(proj) == 0
        assert store.runs(proj) == []
        assert store.unseen(proj) == []
        with pytest.raises(ValueError):
            store.get("t_alice", proj)
        with pytest.raises(ValueError):
            store.state("t_alice", "paused")
        store.delete("t_alice")
    with bind_user_scope(alice):
        assert store.get("t_alice", proj)["state"] == "active"

    # TOOL-03: Browser context key isolated per user
    with bind_user_scope(alice):
        key_a = BrowserWorker._context_key(str(proj), "interactive", "default")
    with bind_user_scope(bob):
        key_b = BrowserWorker._context_key(str(proj), "interactive", "default")
    assert key_a != key_b


def test_sec07_secret_guard_masks_chinese_credential_keys() -> None:
    sample = '密码=MyPlainPassword123!\n口令: SecretPass123!\n数据库密钥="MyApiKey123456"'
    masked, hits = redact(sample)
    assert hits >= 3
    assert "MyPlainPassword123!" not in masked
    assert "SecretPass123!" not in masked
    assert "MyApiKey123456" not in masked

    prose = "密码: 至少需要 8 个字符"
    masked_prose, hits_prose = redact(prose)
    assert hits_prose == 0 and masked_prose == prose

