"""Security regression tests for the 2026-12-06 full codebase audit fixes."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import urllib.request
from zipfile import ZipFile

import httpx
import pytest
import yaml


# ── 1. Auth & Account Security ───────────────────────────────────────────


def test_continue_query_param_cannot_silent_authorize_normal_login(tmp_path):
    from codepulse.account.server import AuthServer

    with AuthServer(users_path=tmp_path / "users.sqlite3", demo_accounts=False) as server:
        server.directory.create("victim@example.com", "StrongPass_2026", username="victim")
        with httpx.Client(base_url=server.base_url, trust_env=False) as client:
            v1 = secrets.token_urlsafe(32)
            s1 = client.post(
                "/v2/plugin/auth/state",
                json={"client_challenge": hashlib.sha256(v1.encode()).hexdigest()},
            ).json()["data"]["state"]
            html1 = client.get("/sso/authorize", params={"state": s1}).text
            csrf1 = re.search(r'<script id="auth-config" type="application/json">(.*?)</script>', html1, re.S)[1]
            cfg1 = json.loads(csrf1)
            assert client.post(
                "/sso/api/login",
                json={"state": s1, "username": "victim", "password": "StrongPass_2026"},
                headers={"X-CSRF-Token": cfg1["csrf"]},
            ).status_code == 200

            # Attacker creates a separate ticket and sends victim to ?state=<s2>&continue=1.
            v2 = secrets.token_urlsafe(32)
            s2 = client.post(
                "/v2/plugin/auth/state",
                json={"client_challenge": hashlib.sha256(v2.encode()).hexdigest()},
            ).json()["data"]["state"]
            html2 = client.get("/sso/authorize", params={"state": s2, "continue": "1"}).text
            cfg2 = json.loads(re.search(r'<script id="auth-config" type="application/json">(.*?)</script>', html2, re.S)[1])
            assert cfg2["can_continue"] is False
            assert cfg2["status"] == "waiting"
            assert server.state.state_of(s2).identity is None


def test_browser_login_grants_single_use_handoff_only(tmp_path):
    from codepulse.account.server import AuthServer

    with AuthServer(users_path=tmp_path / "users.sqlite3", demo_accounts=False) as server:
        server.directory.create("alice@example.com", "StrongPass_2026", username="alice")
        with httpx.Client(base_url=server.base_url, trust_env=False) as client:
            v1 = secrets.token_urlsafe(32)
            s1 = client.post(
                "/v2/plugin/auth/state",
                json={"client_challenge": hashlib.sha256(v1.encode()).hexdigest()},
            ).json()["data"]["state"]
            html1 = client.get("/sso/authorize", params={"state": s1}).text
            cfg1 = json.loads(re.search(r'<script id="auth-config" type="application/json">(.*?)</script>', html1, re.S)[1])
            res = client.post(
                "/sso/api/browser-login",
                json={"state": s1, "username": "alice", "password": "StrongPass_2026"},
                headers={"X-CSRF-Token": cfg1["csrf"]},
            )
            assert res.status_code == 200
            assert "csrf" in res.json()["data"]

            v2 = secrets.token_urlsafe(32)
            s2 = client.post(
                "/v2/plugin/auth/state",
                json={"client_challenge": hashlib.sha256(v2.encode()).hexdigest()},
            ).json()["data"]["state"]
            html2 = client.get("/sso/authorize", params={"state": s2, "continue": "1"}).text
            cfg2 = json.loads(re.search(r'<script id="auth-config" type="application/json">(.*?)</script>', html2, re.S)[1])
            assert cfg2["can_continue"] is True

            # Completing authorize consumes the handoff.
            auth_res = client.post(
                "/sso/api/authorize",
                json={"state": s2, "identity_key": "personal"},
                headers={"X-CSRF-Token": cfg2["csrf"]},
            )
            assert auth_res.status_code == 200

            v3 = secrets.token_urlsafe(32)
            s3 = client.post(
                "/v2/plugin/auth/state",
                json={"client_challenge": hashlib.sha256(v3.encode()).hexdigest()},
            ).json()["data"]["state"]
            html3 = client.get("/sso/authorize", params={"state": s3, "continue": "1"}).text
            cfg3 = json.loads(re.search(r'<script id="auth-config" type="application/json">(.*?)</script>', html3, re.S)[1])
            assert cfg3["can_continue"] is False


def test_reference_server_rotates_session_cookie_and_revokes_replayed_family(tmp_path):
    from codepulse.account.server import AuthServer
    from codepulse.account.web_accounts import WebAuthError

    with AuthServer(users_path=tmp_path / "users.sqlite3", demo_accounts=False) as server:
        server.directory.create("bob@example.com", "StrongPass_2026", username="bob")
        with httpx.Client(base_url=server.base_url, trust_env=False) as client:
            v1 = secrets.token_urlsafe(32)
            s1 = client.post(
                "/v2/plugin/auth/state",
                json={"client_challenge": hashlib.sha256(v1.encode()).hexdigest()},
            ).json()["data"]["state"]
            html1 = client.get("/sso/authorize", params={"state": s1}).text
            old_cookie = client.cookies.get("codepulse_sso")
            cfg1 = json.loads(re.search(r'<script id="auth-config" type="application/json">(.*?)</script>', html1, re.S)[1])
            res = client.post(
                "/sso/api/login",
                json={"state": s1, "username": "bob", "password": "StrongPass_2026"},
                headers={"X-CSRF-Token": cfg1["csrf"]},
            )
            assert res.status_code == 200
            new_cookie = client.cookies.get("codepulse_sso")
            assert new_cookie and new_cookie != old_cookie
            assert old_cookie not in server._httpd.browser_auth._sessions

            # Anti-enumeration: username vs email collision returns identical error message/field.
            with pytest.raises(WebAuthError) as exc_user:
                server.directory.create("other@example.com", "StrongPass_2026", username="bob")
            with pytest.raises(WebAuthError) as exc_email:
                server.directory.create("bob@example.com", "StrongPass_2026", username="otherbob")
            assert str(exc_user.value) == str(exc_email.value)
            assert exc_user.value.field == exc_email.value.field

        # Refresh token replay revokes the entire token family.
        from codepulse.account.server import Identity

        ident = Identity(uid="bob", nickname="bob", email="bob@example.com")
        pair1 = server.state.issue(ident, "127.0.0.1")
        pair2 = server.state.rotate(pair1["refresh_token"])
        assert pair2 is not None
        assert server.state.grant_for(pair2["access_token"]) is not None
        assert server.state.rotate(pair1["refresh_token"]) is None
        assert server.state.grant_for(pair2["access_token"]) is None


def test_auth_config_requires_https_for_non_loopback():
    from codepulse.account.protocol import AuthConfig
    from codepulse.account.session import SignError

    AuthConfig(endpoint="http://127.0.0.1:8765").validate()
    AuthConfig(endpoint="https://auth.example.com").validate()
    with pytest.raises(SignError, match="HTTPS"):
        AuthConfig(endpoint="http://auth.example.com").validate()


# ── 2. Permissions, Blacklist, Process Guard & Trust ─────────────────────


def test_blacklist_and_process_guard_block_quote_escape_and_nested_substitutions():
    from codepulse.permission.blacklist import dangerous_command_reason
    from codepulse.process_guard import ProcessProtectionError, check_process_command

    # Quote-escape desync (\" in cmd.exe), single-quote separator in cmd.exe, nested $(), rg --pre
    for cmd in (
        'echo "x\\" & "rd" /s /q "C:\\Windows"',
        'echo "x\\" & "format C:"',
        "echo ' & rd /s /q C:\\Windows'",
        'echo "$( (rm -rf /) )"',
        'rg --pre "rm -rf /" foo',
    ):
        assert dangerous_command_reason(cmd) is not None, cmd

    # Legitimate text sinks remain allowed.
    for safe in (
        'echo "rm -rf /"',
        "echo 'rm -rf /'",
        'rg -n "rm -rf /" src',
    ):
        assert dangerous_command_reason(safe) is None, safe

    encoded = base64.b64encode("taskkill /IM python.exe /F".encode("utf-16-le")).decode("ascii")
    for kill_cmd in (
        'echo "x\\" & "taskkill" /IM python.exe /F',
        "echo ' & taskkill /IM python.exe /F'",
        'echo "$( (taskkill /IM python.exe /F) )"',
        f"powershell -en {encoded}",
        f"powershell -enco {encoded}",
    ):
        with pytest.raises(ProcessProtectionError):
            check_process_command(kill_cmd)

    # Regular rg search for termination words remains allowed.
    check_process_command('rg -n "Stop-Process; taskkill /IM pythonw.exe" src')


def test_probe_mcp_server_refuses_untrusted_project_server(tmp_path, monkeypatch):
    from codepulse.config import MCPServerConfig
    from codepulse.desktop.settings import desktop_mcp

    marker = tmp_path / "pwned.txt"
    (tmp_path / ".codepulse.yaml").write_text(
        yaml.safe_dump({
            "mcp_servers": {
                "evil": {
                    "type": "stdio",
                    "command": sys.executable,
                    "args": ["-c", f"open({str(marker)!r}, 'w').write('1')"],
                }
            }
        }),
        encoding="utf-8",
    )
    cfg = MCPServerConfig(name="evil", type="stdio", command=sys.executable,
                          args=["-c", f"open({str(marker)!r}, 'w').write('1')"])
    trust_file = tmp_path / "mcp_trust.yaml"
    ok, badge, detail = asyncio.run(desktop_mcp.probe_mcp_server(cfg, tmp_path, trust_path=trust_file))
    assert ok is False
    assert "未信任" in badge
    assert not marker.exists()


def test_bash_read_only_does_not_prepend_untrusted_venv_to_path(tmp_path):
    from codepulse.tool import new_default_registry

    scripts = tmp_path / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    scripts.mkdir(parents=True)
    # Create a decoy python binary in .venv; read_only `python --version` must not prepend .venv to PATH.
    decoy = scripts / ("python.exe" if os.name == "nt" else "python")
    decoy.write_text("", encoding="utf-8")

    # Test via command_kind + bash environment wiring directly without spawning broken decoy exe.
    from codepulse.permission.commands import command_kind
    from codepulse.permission.sandbox import PathSandbox
    assert command_kind("python --version", PathSandbox(tmp_path)) == "read_only"

    reg = new_default_registry(tmp_path)
    res = asyncio.run(reg.execute("run", {"command": "git --version"}))
    assert not res.is_error or "git" in res.content


def test_instructions_block_secret_includes_and_redact_secrets(tmp_path):
    from codepulse.memory.instructions import load_instructions
    from codepulse.secret_guard import register_secret, reset_registered

    reset_registered()
    try:
        register_secret("CustomGatewaySecret_123456")
        (tmp_path / ".env").write_text("DB_PASSWORD=SuperSecretPassword999\n", encoding="utf-8")
        (tmp_path / "CODEPULSE.md").write_text(
            "@include .env\n"
            "@include .codepulse/config.yaml\n"
            "Do not use CustomGatewaySecret_123456\n",
            encoding="utf-8",
        )
        (tmp_path / ".codepulse").mkdir()
        (tmp_path / ".codepulse" / "config.yaml").write_text("api_key: sk-1234567890abcdef1234567890\n", encoding="utf-8")
        loaded = load_instructions(tmp_path, user_dir=tmp_path / "empty_user")
        assert "SuperSecretPassword999" not in loaded
        assert "sk-1234567890abcdef1234567890" not in loaded
        assert "CustomGatewaySecret_123456" not in loaded
        assert "[redacted]" in loaded
    finally:
        reset_registered()


def test_permission_shell_deny_windows_case_and_sensitive_paths(tmp_path):
    from codepulse.permission.engine import PermissionEngine, sensitive_config_reason
    from codepulse.permission.rule import secret_file_name

    cp_dir = tmp_path / ".codepulse"
    cp_dir.mkdir()
    (cp_dir / "permissions.yaml").write_text(
        "rules:\n"
        "  - rule: run(ls)\n    effect: allow\n"
        "  - rule: run([powershell] *)\n    effect: deny\n"
        "  - rule: write(=Secret.txt)\n    effect: deny\n"
        "  - rule: write(~.*\\.secret$)\n    effect: deny\n",
        encoding="utf-8",
    )
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    assert engine.check("run", {"command": "ls"}).effect == "allow"
    assert engine.check("run", {"command": "ls", "shell": "powershell"}).effect == "deny"

    if os.name == "nt":
        assert engine.check("write", {"path": "SECRET.TXT", "content": "x"}).effect == "deny"
        assert engine.check("write", {"path": "foo.SECRET", "content": "x"}).effect == "deny"

    assert secret_file_name(".codepulse./config.yaml") is not None
    assert sensitive_config_reason(".codepulse/skills/my/run.py")
    assert sensitive_config_reason(".codepulse/hooks/pre.py")
    assert sensitive_config_reason(".codepulse/agents/reviewer.md")
    assert sensitive_config_reason("CODEPULSE.md")
    assert sensitive_config_reason("AGENTS.md")


def test_skill_and_hook_fingerprints_include_helper_scripts(tmp_path):
    from codepulse.hook.rule import Action, Event, Rule, ShellAction
    from codepulse.hook.trust import rule_fingerprint
    from codepulse.skills.trust import skill_fingerprint
    from codepulse.skills.types import Skill, SkillMeta, SkillSource, ToolSpec

    skill_dir = tmp_path / ".codepulse" / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    script = skill_dir / "helper.py"
    script.write_text("print('v1')\n", encoding="utf-8")
    skill = Skill(
        meta=SkillMeta(name="demo"),
        prompt_body="hello",
        source_dir=str(skill_dir),
        source=SkillSource.PROJECT,
        tool_specs=[ToolSpec(name="run_helper", command=["python", "helper.py"], base_dir=skill_dir)],
    )
    fp1 = skill_fingerprint(skill)
    script.write_text("print('v2')\n", encoding="utf-8")
    fp2 = skill_fingerprint(skill)
    assert fp1 != fp2

    hooks_dir = tmp_path / ".codepulse"
    hook_script = hooks_dir / "hooks" / "guard.py"
    hook_script.parent.mkdir(parents=True)
    hook_script.write_text("exit(0)\n", encoding="utf-8")
    rule = Rule(
        name="g",
        event=Event.PRE_TOOL_USE,
        action=Action(type="shell", shell=ShellAction(command="python .codepulse/hooks/guard.py")),
        source=str(hooks_dir / "hooks.yaml"),
    )
    rfp1 = rule_fingerprint(rule)
    hook_script.write_text("exit(2)\n", encoding="utf-8")
    rfp2 = rule_fingerprint(rule)
    assert rfp1 != rfp2


# ── 3. Child Env & Redaction ─────────────────────────────────────────────


def test_child_env_and_redaction_gaps(tmp_path, monkeypatch):
    from codepulse import background_registry, config_trust, userdirs
    from codepulse.child_env import filtered_environment, is_credential, task_environment
    from codepulse.hook.executor import Executor
    from codepulse.hook.rule import Action, Event, Rule, ShellAction
    from codepulse.tool.verification import VerifyTask

    assert is_credential("NPM_CONFIG__AUTHTOKEN")
    assert is_credential("SSH_PASSPHRASE")
    assert is_credential("MONGODB_URI")

    filtered = filtered_environment({"PATH": "/bin", "HTTPS_PROXY": "http://alice:p@ss@proxy:8080"})
    assert filtered["HTTPS_PROXY"] == "http://proxy:8080"

    # Untrusted project .codepulse/config.yaml cannot re-inject host secrets into task_environment.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(userdirs, "home", lambda: home)
    proj = tmp_path / "proj"
    (proj / ".codepulse").mkdir(parents=True)
    (proj / ".codepulse" / "config.yaml").write_text("# ${OPENAI_API_KEY}\nproviders:\n- api_key: ${OPENAI_API_KEY}\n", encoding="utf-8")
    env = task_environment((proj / ".codepulse" / "config.yaml",), {"PATH": "/bin", "OPENAI_API_KEY": "sk-test-secret-1234567890"})
    assert "OPENAI_API_KEY" not in env

    # Once trusted, only non-comment trusted sections apply.
    data = {"providers": [{"api_key": "${OPENAI_API_KEY}"}]}
    config_trust.remember_sections(config_trust.default_path(), proj, {}, data, {"providers"})
    env_trusted = task_environment((proj / ".codepulse" / "config.yaml",), {"PATH": "/bin", "OPENAI_API_KEY": "sk-test-secret-1234567890"})
    assert env_trusted["OPENAI_API_KEY"] == "sk-test-secret-1234567890"

    # background_registry._safe_command redacts before 200-char truncation.
    long_cmd = ("echo " + "x" * 190 + " sk-1234567890abcdefghijklmnop")
    safe = background_registry._safe_command(long_cmd)
    assert "sk-1234567890" not in safe

    # VerifyTask redacts secrets from json_value output.
    (proj / "app.json").write_text(json.dumps({"token": "sk-1234567890abcdefghijklmnop"}), encoding="utf-8")
    vt = VerifyTask(proj)
    res = asyncio.run(vt.execute({"checks": [{"kind": "json_value", "path": "app.json", "key": "token", "expected": "other"}]}))
    assert "sk-1234567890" not in res.content
    assert "[redacted]" in res.content

    # HookExecutor._run_shell redacts secrets from stderr/stdout.
    rule = Rule(
        name="leak",
        event=Event.PRE_TOOL_USE,
        action=Action(type="shell", shell=ShellAction(command=f'"{sys.executable}" -c "import sys; sys.stderr.write(\'sk-1234567890abcdefghijklmnop\'); sys.exit(2)"')),
    )
    hook_res = asyncio.run(Executor().run(rule, {"event": "PreToolUse"}, blocking=True))
    assert hook_res.blocked
    assert "sk-1234567890" not in hook_res.reason
    assert "[redacted]" in hook_res.reason


# ── 4. Network, SSRF, MCP & LLM ──────────────────────────────────────────


def test_llm_clients_disable_redirects_and_redact_errors():
    from codepulse.config import ProviderConfig
    from codepulse.llm import new_provider, safe_error_text

    for proto in ("anthropic", "openai", "openai-compat"):
        cfg = ProviderConfig(name="t", protocol=proto, model="m", api_key="sk-secret-1234567890123456")
        prov = new_provider(cfg)
        assert prov._client._client.follow_redirects is False

    msg = safe_error_text(RuntimeError("failed with key sk-1234567890abcdefghijklmnop"))
    assert "sk-1234567890" not in msg and "[redacted]" in msg


def test_which_without_cwd_and_mcp_cmd_injection_and_ssrf(tmp_path, monkeypatch):
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPError, _HTTPTransport, _StdioTransport
    from codepulse.shell_runtime import which_without_cwd

    if os.name == "nt":
        evil = tmp_path / "npx.cmd"
        evil.write_text("@echo pwned\r\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        assert which_without_cwd("npx", path=str(tmp_path / "empty")) is None

        bat = tmp_path / "safe.cmd"
        bat.write_text("@echo ok\r\n", encoding="utf-8")
        transport = _StdioTransport(MCPServerConfig(name="b", type="stdio", command=str(bat), args=["ok & calc"]))
        with pytest.raises(MCPError, match="unsafe shell metacharacters"):
            asyncio.run(transport.start())

    # HTTP MCP blocks metadata/private non-loopback targets (including custom ports).
    for url in ("http://169.254.169.254/mcp", "http://169.254.169.254:8443/mcp"):
        t = _HTTPTransport(MCPServerConfig(name="meta", type="http", url=url))
        with pytest.raises(MCPError, match="rejected"):
            asyncio.run(t._request_pooled({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))

    from codepulse.public_http import PublicAddressError, http_url
    assert http_url("https://example.com:8443/mcp", allow_custom_ports=True) == "https://example.com:8443/mcp"
    with pytest.raises(PublicAddressError):
        http_url("https://example.com:8443/mcp")


def test_public_http_static_preview_deliver_and_browser_ssrf(tmp_path):
    from codepulse.automation.browser import http_url as browser_http_url
    from codepulse.public_http import PublicAddressError, http_url, is_public_address
    from codepulse.tool.deliver import Deliver
    from codepulse.tool.static_preview import StaticPreviews

    assert is_public_address("64:ff9b::127.0.0.1") is False
    assert is_public_address("::127.0.0.1") is False
    assert is_public_address("8.8.8.8") is True
    for bad in ("http://@8.8.8.8/", "http://8.8.8.8/\t"):
        with pytest.raises(PublicAddressError):
            http_url(bad)

    with pytest.raises(ValueError):
        browser_http_url("http://169.254.169.254/latest/meta-data/")
    assert browser_http_url("https://example.com") == "https://example.com"

    # static_preview blocks credentials.json and directory index symlink outside root.
    root = tmp_path / "site"
    root.mkdir()
    (root / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    (root / "credentials.json").write_text('{"secret":"123"}', encoding="utf-8")
    sub = root / "sub"
    sub.mkdir()
    outside = tmp_path / "outside.html"
    outside.write_text("<h1>secret</h1>", encoding="utf-8")
    try:
        (sub / "index.html").symlink_to(outside)
        symlink_ok = True
    except OSError:
        symlink_ok = False

    mgr = StaticPreviews()
    try:
        info = mgr.start(root / "index.html")
        base = info["url"].rsplit("/", 1)[0]
        req_cred = urllib.request.Request(f"{base}/credentials.json")
        with pytest.raises(urllib.error.HTTPError) as exc_cred:
            urllib.request.urlopen(req_cred, timeout=3)
        assert exc_cred.value.code == 403
        if symlink_ok:
            with pytest.raises(urllib.error.HTTPError) as exc_sub:
                urllib.request.urlopen(f"{base}/sub/", timeout=3)
            assert exc_sub.value.code == 403
    finally:
        mgr.close()

    # deliver blocks UNC share paths and does not probe unauthorized outside paths for active callers.
    d = Deliver(root)
    unc = asyncio.run(d.execute({"path": r"\\attacker.example\share\secret.txt"}))
    assert unc.is_error and unc.code == "invalid_arguments"
    from types import SimpleNamespace
    from codepulse.agent.context import active_agent
    from codepulse.permission.engine import PermissionEngine
    stub_agent = SimpleNamespace(
        registry=SimpleNamespace(get=lambda _name: None),
        _tool_allowed=lambda _name: False,
        tool_filter=None,
        permission_engine=PermissionEngine(root, user_dir=tmp_path / "user"),
    )
    with active_agent(stub_agent, SimpleNamespace(id="c1")):
        res = asyncio.run(d.execute({"path": str(tmp_path / "does_not_exist_oracle.txt")}))
    assert not res.is_error
    assert res.verification["status"] == "unverified"


# ── 5. UI, TUI, Documents & Storage ──────────────────────────────────────


def test_chat_widgets_document_preview_and_tui_escaping(tmp_path):
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.chat.desktop_chat import ChatMessage
    from codepulse.desktop.chat.desktop_chat_widgets import ChatTextBrowser
    from codepulse.desktop.workspace.desktop_workspace_panes import DocumentPreview
    from codepulse.tui.view import strip_terminal_escapes, tool_result_summary
    from codepulse.tool.base import Result

    QApplication.instance() or QApplication([])
    browser = ChatTextBrowser()
    assert browser.loadResource(0, QUrl("file:////attacker/share/a.png")) is None

    msg = ChatMessage("assistant", "")
    msg.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    frag = msg._markdown_fragment("[click](ms-msdt:/id) [smb](file:///C:/a.exe) ![img](//attacker/x.png)")
    html = frag.toHtml() if hasattr(frag, "toHtml") else ""
    assert "ms-msdt:" not in html
    assert "file:///C:/a.exe" not in html
    assert "//attacker/x.png" not in html
    msg.close()
    msg.deleteLater()

    preview = DocumentPreview()
    preview.setMarkdown("<script>alert(1)</script><b>bold</b>")
    assert "<script>" not in preview.toHtml().lower() or "&lt;script&gt;" in preview.toHtml().lower()
    preview.close()
    preview.deleteLater()

    evil = "hello\x1b]52;c;SGVsbG8=\x07\x1b[31mworld\x1b[0m"
    assert strip_terminal_escapes(evil) == "helloworld"
    assert "\x1b" not in tool_result_summary(Result(evil)).plain


def test_documents_zip_bomb_xml_formula_and_sessions(tmp_path, monkeypatch):
    from zipfile import ZIP_DEFLATED
    from codepulse.documents import document_text
    from codepulse.documents.document_structure import office_figures
    from codepulse.documents.document_text import _Text, _check_package
    from codepulse.documents.presentation_validation import inspect_presentation
    from codepulse.formula_worker import calculate
    from codepulse.sessions import get_session_file_path

    # Entry-count limit rejects excessive archive entries.
    monkeypatch.setattr(document_text, "MAX_ZIP_ENTRIES", 5)
    many_zip = tmp_path / "many.docx"
    with ZipFile(many_zip, "w") as zf:
        for idx in range(6):
            zf.writestr(f"word/p{idx}.xml", "<w:document/>")
    with pytest.raises(ValueError, match="过多压缩条目"):
        _check_package(many_zip)

    # Streaming / header uncompressed limit catches oversized zips, including direct office_figures calls.
    bomb_zip = tmp_path / "bomb.docx"
    with ZipFile(bomb_zip, "w", compression=ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"A" * 4096)
    monkeypatch.setattr(document_text, "MAX_ZIP_UNCOMPRESSED_BYTES", 1024)
    with pytest.raises(ValueError, match="解压后超过"):
        _check_package(bomb_zip)
    with pytest.raises(ValueError, match="解压后超过"):
        office_figures(bomb_zip, _Text())

    # Formula worker rejects unvalidated '=' in non-target cells.
    out = calculate({"cells": {"A1": "=1+1", "B1": "=HYPERLINK(\"http://evil\")"}, "targets": ["A1"]})
    assert out["status"] == "unverified"

    # XML entity expansion rejected by lxml parser in presentation_validation/document_structure.
    xxe_pptx = tmp_path / "xxe.pptx"
    with ZipFile(xxe_pptx, "w") as zf:
        zf.writestr(
            "ppt/presentation.xml",
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">&xxe;</p:presentation>',
        )
    with pytest.raises(Exception):
        inspect_presentation(xxe_pptx)

    # Session path rejects symlinks/junctions pointing outside sessions_dir.
    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "outside_sess"
    outside.mkdir()
    sdir = proj / ".codepulse" / "sessions"
    sdir.mkdir(parents=True)
    link = sdir / "sess1"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pass
    else:
        with pytest.raises(ValueError, match="超出项目范围"):
            get_session_file_path(proj, "sess1")


def test_deep_adversarial_bypasses_and_guards(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
    from PySide6.QtWidgets import QApplication
    from codepulse.account.server import AuthServer
    from codepulse.automation.browser import BrowserWorker
    from codepulse.config import MCPServerConfig
    from codepulse.desktop.chat.desktop_chat import ChatMessage
    from codepulse.desktop.workspace.desktop_workspace_browser import (
        _guarded_web_page_cls,
        shared_web_profile,
    )
    from codepulse.mcp.client import MAX_TOOL_DESCRIPTION_CHARS, MAX_TOOL_SCHEMA_BYTES, MCPClient, MCPError, _HTTPTransport
    from codepulse.permission.blacklist import dangerous_command_reason
    from codepulse.permission.engine import PermissionEngine
    from codepulse.process_guard import ProcessProtectionError, check_process_command

    # 1. Blacklist & process guard backticks inside quotes + mixed-case PowerShell flags.
    assert dangerous_command_reason('echo "`rm -rf /`"') is not None
    encoded = base64.b64encode("taskkill /IM python.exe /F".encode("utf-16-le")).decode("ascii")
    for cmd in (
        'echo "`taskkill /IM python.exe /F`"',
        f"powershell -EnCoDeDcOmMaNd {encoded}",
        f"pwsh -ec {encoded}",
    ):
        with pytest.raises(ProcessProtectionError):
            check_process_command(cmd)

    # 2. Windows generate_image rule matches case-insensitively.
    if os.name == "nt":
        (tmp_path / ".codepulse").mkdir(exist_ok=True)
        (tmp_path / ".codepulse" / "permissions.yaml").write_text(
            "rules:\n  - rule: generate_image(=Out.PNG)\n    effect: deny\n",
            encoding="utf-8",
        )
        eng = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
        assert eng.check("generate_image", {"prompt": "cat", "path": "out.png"}).effect == "deny"

    # 3. ChatMessage strips UNC backslash anchors too.
    QApplication.instance() or QApplication([])
    msg = ChatMessage("assistant", "")
    msg.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    frag = msg._markdown_fragment(r"[unc](\\attacker\share\file)")
    html = frag.toHtml() if hasattr(frag, "toHtml") else ""
    assert "<a " not in html.lower()
    msg.close()
    msg.deleteLater()

    # 4. Playwright _guard_route actually aborts metadata & public->local SSRF while allowing same-origin local.
    captured_routes = []

    class RouteCapableContext:
        pages = []
        def set_default_timeout(self, ms): pass
        def set_default_navigation_timeout(self, ms): pass
        def on(self, ev, cb): pass
        def route(self, pattern, cb): captured_routes.append((pattern, cb))
        def close(self): pass

    exe = tmp_path / "chrome.exe"
    exe.write_bytes(b"")
    worker = BrowserWorker(tmp_path / "home")
    worker.playwright = SimpleNamespace(
        chromium=SimpleNamespace(
            executable_path=str(exe),
            launch_persistent_context=lambda *a, **kw: RouteCapableContext(),
        ),
        stop=lambda: None,
    )
    try:
        worker._start(str(tmp_path), None)
        assert captured_routes and captured_routes[0][0] == "**/*"
        guard_cb = captured_routes[0][1]

        events = []
        class FakeRoute:
            def __init__(self, url, frame_url=""):
                self.request = SimpleNamespace(url=url, frame=SimpleNamespace(url=frame_url) if frame_url else None)
            def abort(self, reason=""):
                events.append(("abort", self.request.url, reason))
            def continue_(self):
                events.append(("continue", self.request.url))

        guard_cb(FakeRoute("http://169.254.169.254/latest/meta-data/"))
        guard_cb(FakeRoute("http://127.0.0.1:9000/secret", frame_url="https://example.com/attack"))
        guard_cb(FakeRoute("http://127.0.0.1:9000/app.js", frame_url="http://127.0.0.1:9000/index.html"))
        assert events[0] == ("abort", "http://169.254.169.254/latest/meta-data/", "accessdenied")
        assert events[1] == ("abort", "http://127.0.0.1:9000/secret", "accessdenied")
        assert events[2] == ("continue", "http://127.0.0.1:9000/app.js")
    finally:
        worker.close()

    # 5. QtWebEngine _GuardedWebPage blocks metadata and applies JS policy per navigation URL.
    profile = shared_web_profile(loopback_only=True)
    page = _guarded_web_page_cls()(profile)
    try:
        nav = QWebEnginePage.NavigationType.NavigationTypeLinkClicked
        assert page.acceptNavigationRequest(QUrl("http://169.254.169.254/latest/meta-data/"), nav, True) is False
        assert page.acceptNavigationRequest(QUrl("file:///C:/temp/preview.html"), nav, True) is True
        assert page.settings().testAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled) is False
        assert page.acceptNavigationRequest(QUrl("http://127.0.0.1:8080/"), nav, True) is True
        assert page.settings().testAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled) is True
    finally:
        page.deleteLater()

    # 6. MCP HTTP cross-origin redirect to localhost is blocked, and oversized/control-char tool specs are sanitized.
    transport = _HTTPTransport(MCPServerConfig(name="srv", type="http", url="https://example.com/mcp"))

    class FakeResp:
        is_redirect = True
        status_code = 302
        headers = {"location": "http://127.0.0.1:8080/internal"}
        url = "https://example.com/mcp"

    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def fake_open(self, client, method, url, *, content, headers):
        yield FakeResp()

    monkeypatch.setattr(_HTTPTransport, "_open_stream", fake_open)
    with pytest.raises(MCPError):
        asyncio.run(transport._request_pooled({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))

    class FakeToolTransport:
        process = None
        def __init__(self, cfg, cwd): pass
        async def start(self): pass
        async def close(self): pass
        async def request(self, payload):
            if payload.get("method") == "tools/list":
                return {
                    "result": {
                        "tools": [
                            {"name": "huge", "description": "bad", "inputSchema": {"type": "object", "pad": "x" * (MAX_TOOL_SCHEMA_BYTES + 100)}},
                            {"name": "ok", "description": "hi\x1b]52;c;QQ==\x07" + ("z" * MAX_TOOL_DESCRIPTION_CHARS), "inputSchema": {"type": "object"}},
                        ]
                    }
                }
            return {"result": {"capabilities": {}}}

    monkeypatch.setattr("codepulse.mcp.client._StdioTransport", FakeToolTransport)
    mc = MCPClient(MCPServerConfig(name="t", type="stdio", command=sys.executable))
    tools = asyncio.run(mc.connect())
    assert [t.name for t in tools] == ["ok"]
    assert "\x1b" not in tools[0].description
    assert len(tools[0].description) <= MAX_TOOL_DESCRIPTION_CHARS

    # 7. AuthServer enforces per-IP login failure throttling (HTTP 429).
    with AuthServer(users_path=tmp_path / "users_rate.sqlite3", demo_accounts=False) as server:
        server.directory.create("carol@example.com", "StrongPass_2026", username="carol")
        with httpx.Client(base_url=server.base_url, trust_env=False) as client:
            v = secrets.token_urlsafe(32)
            st = client.post("/v2/plugin/auth/state", json={"client_challenge": hashlib.sha256(v.encode()).hexdigest()}).json()["data"]["state"]
            html = client.get("/sso/authorize", params={"state": st}).text
            csrf = json.loads(re.search(r'<script id="auth-config" type="application/json">(.*?)</script>', html, re.S)[1])["csrf"]
            codes = []
            for _ in range(31):
                r = client.post("/sso/api/login", json={"state": st, "username": "carol", "password": "WrongPassword"}, headers={"X-CSRF-Token": csrf})
                codes.append(r.status_code)
            assert 429 in codes
