"""Cross-backend SSO security parity suite between reference AuthServer and Django auth_service."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

import httpx

from codepulse.account.server import AuthServer
from codepulse.account.web_accounts import WebAuthError


def _extract_config(html: str) -> dict:
    match = re.search(r'<script id="auth-config" type="application/json">(.*?)</script>', html, re.S)
    assert match is not None
    return json.loads(match[1])


def test_sso_handoff_replay_and_enumeration_parity_against_both_backends(tmp_path):
    # 1. Verify reference AuthServer.
    with AuthServer(users_path=tmp_path / "users.sqlite3", demo_accounts=False) as server:
        server.directory.create("parity@example.com", "StrongPass_2026", username="parity")
        with httpx.Client(base_url=server.base_url, trust_env=False) as client:
            v1 = secrets.token_urlsafe(32)
            s1 = client.post("/v2/plugin/auth/state", json={"client_challenge": hashlib.sha256(v1.encode()).hexdigest()}).json()["data"]["state"]
            cfg1 = _extract_config(client.get("/sso/authorize", params={"state": s1}).text)
            assert cfg1["can_continue"] is False

            # Normal login keeps can_continue disabled.
            r_login = client.post(
                "/sso/api/login",
                json={"state": s1, "username": "parity", "password": "StrongPass_2026"},
                headers={"X-CSRF-Token": cfg1["csrf"]},
            )
            assert r_login.status_code == 200
            v2 = secrets.token_urlsafe(32)
            s2 = client.post("/v2/plugin/auth/state", json={"client_challenge": hashlib.sha256(v2.encode()).hexdigest()}).json()["data"]["state"]
            cfg2 = _extract_config(client.get("/sso/authorize", params={"state": s2, "continue": "1"}).text)
            assert cfg2["can_continue"] is False

            # browser-login sets single-use can_continue, cleared after authorize.
            r_bl = client.post(
                "/sso/api/browser-login",
                json={"state": s2, "username": "parity", "password": "StrongPass_2026"},
                headers={"X-CSRF-Token": cfg2["csrf"]},
            )
            assert r_bl.status_code == 200
            v3 = secrets.token_urlsafe(32)
            s3 = client.post("/v2/plugin/auth/state", json={"client_challenge": hashlib.sha256(v3.encode()).hexdigest()}).json()["data"]["state"]
            cfg3 = _extract_config(client.get("/sso/authorize", params={"state": s3, "continue": "1"}).text)
            assert cfg3["can_continue"] is True

            r_auth = client.post(
                "/sso/api/authorize",
                json={"state": s3, "identity_key": "personal"},
                headers={"X-CSRF-Token": cfg3["csrf"]},
            )
            assert r_auth.status_code == 200
            v4 = secrets.token_urlsafe(32)
            s4 = client.post("/v2/plugin/auth/state", json={"client_challenge": hashlib.sha256(v4.encode()).hexdigest()}).json()["data"]["state"]
            cfg4 = _extract_config(client.get("/sso/authorize", params={"state": s4, "continue": "1"}).text)
            assert cfg4["can_continue"] is False

            # Poll token (GET + X-Login-Verifier), rotate, then verify replay kills successor.
            token_res = client.get("/v2/plugin/auth/token", params={"state": s3}, headers={"X-Login-Verifier": v3}).json()
            assert token_res["code"] == 0
            pair1 = token_res["data"]
            pair2 = client.post("/v2/plugin/auth/token/refresh", headers={"X-Refresh-Token": pair1["refresh_token"]}).json()["data"]
            replay = client.post("/v2/plugin/auth/token/refresh", headers={"X-Refresh-Token": pair1["refresh_token"]})
            assert replay.status_code == 401
            after_replay = client.get("/v2/plugin/accounts", headers={"Authorization": f"Bearer {pair2['access_token']}"})
            assert after_replay.status_code == 401

        # Anti-enumeration check.
        try:
            server.directory.create("dup@example.com", "StrongPass_2026", username="parity")
        except WebAuthError as e1:
            msg_u, field_u = str(e1), e1.field
        try:
            server.directory.create("parity@example.com", "StrongPass_2026", username="uniqueuser")
        except WebAuthError as e2:
            msg_e, field_e = str(e2), e2.field
        assert (msg_u, field_u) == (msg_e, field_e)

    # 2. Verify Django auth_service matches exact same can_continue/handoff/replay parity in isolated subprocess.
    django_manage = Path("services/auth/manage.py")
    if django_manage.is_file():
        probe = (
            "import hashlib, json, os, re, secrets, sys\n"
            "sys.path.insert(0, 'services/auth')\n"
            "os.environ['AUTH_ENV'] = 'test'\n"
            "os.environ['DJANGO_SETTINGS_MODULE'] = 'auth_service.settings'\n"
            "import django; django.setup()\n"
            "from django.core.management import call_command\n"
            "from django.test import Client, override_settings\n"
            "from auth_service.tests import TEST_SETTINGS\n"
            "call_command('migrate', verbosity=0)\n"
            "uname = 'parity_' + secrets.token_hex(4)\n"
            "with override_settings(**TEST_SETTINGS):\n"
            "    c = Client()\n"
            "    def state():\n"
            "        v = secrets.token_urlsafe(32)\n"
            "        s = c.post('/v2/plugin/auth/state', json.dumps({'client_challenge': hashlib.sha256(v.encode()).hexdigest()}), content_type='application/json').json()['data']['state']\n"
            "        return s, v\n"
            "    def cfg(s, cont=False):\n"
            "        h = c.get('/sso/authorize', {'state': s, **({'continue': '1'} if cont else {})}).content.decode()\n"
            "        return json.loads(re.search(r'<script id=\"auth-config\" type=\"application/json\">(.*?)</script>', h, re.S)[1])\n"
            "    s0, _ = state(); c0 = cfg(s0)\n"
            "    assert c.post('/sso/api/register', json.dumps({'state': s0, 'username': uname, 'email': uname + '@example.com', 'password': 'StrongPass_2026'}), content_type='application/json', HTTP_X_CSRFTOKEN=c0['csrf']).status_code == 200\n"
            "    c.post('/sso/api/logout', json.dumps({'state': s0}), content_type='application/json', HTTP_X_CSRFTOKEN=cfg(s0)['csrf'])\n"
            "    s1, _ = state(); c1 = cfg(s1)\n"
            "    assert c1['can_continue'] is False\n"
            "    assert c.post('/sso/api/login', json.dumps({'state': s1, 'username': uname, 'password': 'StrongPass_2026'}), content_type='application/json', HTTP_X_CSRFTOKEN=c1['csrf']).status_code == 200\n"
            "    s2, _ = state(); c2 = cfg(s2, True)\n"
            "    assert c2['can_continue'] is False\n"
            "    assert c.post('/sso/api/browser-login', json.dumps({'state': s2, 'username': uname, 'password': 'StrongPass_2026'}), content_type='application/json', HTTP_X_CSRFTOKEN=c2['csrf']).status_code == 200\n"
            "    s3, v3 = state(); c3 = cfg(s3, True)\n"
            "    assert c3['can_continue'] is True\n"
            "    assert c.post('/sso/api/authorize', json.dumps({'state': s3, 'identity_key': 'personal'}), content_type='application/json', HTTP_X_CSRFTOKEN=c3['csrf']).status_code == 200\n"
            "    s4, _ = state(); assert cfg(s4, True)['can_continue'] is False\n"
            "    p1 = c.get('/v2/plugin/auth/token', {'state': s3}, HTTP_X_LOGIN_VERIFIER=v3).json()['data']\n"
            "    p2 = c.post('/v2/plugin/auth/token/refresh', HTTP_X_REFRESH_TOKEN=p1['refresh_token']).json()['data']\n"
            "    assert c.post('/v2/plugin/auth/token/refresh', HTTP_X_REFRESH_TOKEN=p1['refresh_token']).status_code == 401\n"
            "    assert c.get('/v2/plugin/accounts', HTTP_AUTHORIZATION='Bearer ' + p2['access_token']).status_code == 401\n"
            "    print('PARITY_OK')\n"
        )
        env = {**os.environ, "AUTH_ENV": "test", "AUTH_DB_NAME": str(tmp_path / "django_parity.sqlite3")}
        proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=60, env=env, check=False)
        if proc.returncode == 0:
            assert "PARITY_OK" in proc.stdout
        else:
            # Skip only when Django isn't installed in non-auth runtime environments.
            assert "No module named 'django'" in proc.stderr, proc.stderr
