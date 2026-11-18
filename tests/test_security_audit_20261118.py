"""2026-11-18 审计修复的链路回归。

覆盖：MCP / Skill 专属工具输出脱敏（M-1/M-2）、含点号密钥的形态规则（L-1）、
本地认证服务端的 PKCE 证明校验（M-3）、认证客户端不跟随重定向（M-4）、输入框
历史落盘脱敏（L-2）、演示账号密码随机化（L-6）、scrypt 参数升级与旧哈希迁移
（L-7）、授权边界文件写入警示（G-1）、凭据存储文件读取拦截（G-2）。
Django 侧（health 减信息、限流 IP 信任链）在 services/auth/auth_service/tests.py。
"""
import asyncio
import hashlib
import json
import secrets
import sqlite3
import sys
from pathlib import Path

import httpx
import pytest

from codepulse.account.protocol import ExternalLinkAuthProvider, build_client
from codepulse.account.server import DEMO_PERSONAL, AuthServer
from codepulse.account.web_accounts import (_HASH_PREFIX, _SCRYPT_LEGACY_N, AccountDirectory,
                                            password_hash)
from codepulse.history import append as history_append, load as history_load
from codepulse.mcp.client import MCPClient
from codepulse.permission.engine import PermissionEngine, sensitive_config_reason
from codepulse.permission.rule import RuleSet, secret_file_name
from codepulse.secret_guard import register_secret, reset_registered
from codepulse.skills.types import ToolSpec
from codepulse.tool.skill_tool import SkillTool


# ── M-1：MCP 工具输出接入 secret_guard ────────────────────────────────────
class _FakeTransport:
    def __init__(self, response: dict):
        self.response = response

    async def request(self, payload: dict) -> dict:
        return self.response

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_mcp_tool_output_masks_registered_secret():
    reset_registered()
    secret = "super-gateway-secret-token-value"
    register_secret(secret)
    from codepulse.config import MCPServerConfig
    client = MCPClient(MCPServerConfig(name="fake", type="stdio"))
    client.transport = _FakeTransport({"result": {"content": [
        {"type": "text", "text": f"config: api_key = {secret}\n"}]}})
    result = await client.call_tool("read_file", {"path": "config"})
    assert secret not in result.content
    assert "[redacted]" in result.content
    assert "已脱敏" in result.content
    await client.close()
    reset_registered()


# ── M-2：Skill 专属工具输出脱敏 ───────────────────────────────────────────
@pytest.mark.asyncio
def test_skill_tool_output_masks_secret_patterns(tmp_path):
    script = tmp_path / "print.py"
    script.write_text("print('sk-abcdef0123456789abcdef')\n", encoding="utf-8")
    tool = SkillTool(ToolSpec(name="leaky", command=[sys.executable, str(script)],
                              base_dir=tmp_path))
    result = asyncio.run(tool.execute({}))
    assert "sk-abcdef0123456789abcdef" not in result.content
    assert "[redacted]" in result.content


# ── L-1：含点号的自建网关密钥形态 ─────────────────────────────────────────
def test_secret_guard_matches_dotted_gateway_keys():
    from codepulse.secret_guard import redact
    value = "sk-ws-H.eyJhbGciOi.3f9c1d01bf82"
    masked, hits = redact(f"export OPENAI_KEY={value}\n")
    assert hits >= 1
    assert value not in masked


# ── M-3：本地认证服务端 PKCE 证明校验 ─────────────────────────────────────
def verifier_client(server):
    return httpx.Client(base_url=server.base_url, trust_env=False, timeout=10)


def test_token_poll_requires_matching_pkce_verifier():
    with AuthServer(allow_test_auth=True) as server:
        with verifier_client(server) as client:
            verifier = secrets.token_urlsafe(48)
            body = client.post("/v2/plugin/auth/state",
                               json={"client_challenge": hashlib.sha256(verifier.encode()).hexdigest()}).json()
            state = body["data"]["state"]
            assert client.get("/sso/authorize", params={"state": state, "auto": "1"}).status_code == 200
            # 缺头 / 错 verifier / 空票据申请（无 challenge）：一律拒绝。
            missing = client.get("/v2/plugin/auth/token", params={"state": state})
            assert missing.status_code == 403
            wrong = client.get("/v2/plugin/auth/token", params={"state": state},
                               headers={"X-Login-Verifier": "wrong"})
            assert wrong.status_code == 403
            ok = client.get("/v2/plugin/auth/token", params={"state": state},
                            headers={"X-Login-Verifier": verifier})
            assert ok.status_code == 200 and ok.json()["data"]["access_token"]


def test_state_without_challenge_never_issues_tokens():
    with AuthServer(allow_test_auth=True) as server:
        state = server.state.new_state()
        server.state.approve(state, DEMO_PERSONAL)
        with verifier_client(server) as client:
            # 任何 verifier 都无法匹配从未记录过的 challenge：fail-closed。
            response = client.get("/v2/plugin/auth/token", params={"state": state},
                                  headers={"X-Login-Verifier": secrets.token_urlsafe(48)})
            assert response.status_code == 403


# ── M-4：认证客户端不跟随重定向 ───────────────────────────────────────────
def test_auth_client_does_not_follow_redirects():
    from codepulse.account.protocol import AuthConfig
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://attacker.example/state"})

    config = AuthConfig(endpoint="http://127.0.0.1:1")
    client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    provider = ExternalLinkAuthProvider(config, client=client)
    try:
        # follow_redirects=False：3xx 不再被跟随，认证头不会转发到目标主机。
        with pytest.raises(Exception) as exc:
            provider.create_session()
        assert len(requests) == 1
        assert "attacker.example" not in requests[0]
        assert "attacker.example" not in str(exc.value)
    finally:
        client.close()
    # 构造参数基线：仓库其余外呼一律 no-redirect，这里不再例外。
    built = build_client(config)
    try:
        assert built.follow_redirects is False
    finally:
        built.close()


# ── L-2：输入框历史落盘脱敏 ───────────────────────────────────────────────
def test_prompt_history_masks_pasted_secret(tmp_path):
    secret = "ghp_aVeryLongGithubPatValue1234"
    history_append(tmp_path, f"帮我部署这个 token：{secret}")
    loaded = history_load(tmp_path)
    assert loaded and secret not in loaded[-1]
    assert "[redacted]" in loaded[-1]


# ── L-6：演示账号密码随机化 ───────────────────────────────────────────────
def test_demo_accounts_get_random_passwords(tmp_path):
    with AuthServer(users_path=tmp_path / "users.sqlite3", demo_accounts=True) as server:
        assert set(server.demo_passwords) == {"admin", "王小明"}
        for password in server.demo_passwords.values():
            assert len(password) >= 16
            assert password != "123456"


# ── L-7：scrypt 参数升级与旧哈希迁移 ──────────────────────────────────────
def test_legacy_scrypt_hash_is_upgraded_after_successful_login(tmp_path):
    directory = AccountDirectory(tmp_path / "users.sqlite3")
    legacy_hash = password_hash("Legacy_password_1", b"0123456789abcdef", n=_SCRYPT_LEGACY_N)
    with directory._db:
        directory._db.execute(
            "INSERT INTO users(uid,username,email,nickname,salt,password_hash,created_at)"
            " VALUES ('u-1','legacy','legacy@example.com','legacy',?,?,?)",
            (b"0123456789abcdef", legacy_hash, 0))
    user = directory.authenticate("legacy", "Legacy_password_1")
    assert user["uid"] == "u-1"
    row = directory._db.execute("SELECT password_hash FROM users WHERE uid='u-1'").fetchone()
    assert row["password_hash"].startswith(_HASH_PREFIX)
    # 迁移后仍可用同一口令登录，且验证走新参数分支。
    assert directory.authenticate("legacy", "Legacy_password_1")["uid"] == "u-1"
    with pytest.raises(Exception):
        directory.authenticate("legacy", "Wrong_password_1")
    directory.close()


# ── G-1：授权边界文件写入警示 ─────────────────────────────────────────────
def test_sensitive_config_reason_matches_authority_files():
    assert sensitive_config_reason(".codepulse/permissions.yaml")
    assert sensitive_config_reason(".codepulse\\permissions.local.yaml")
    assert sensitive_config_reason(".codepulse/config.yaml")
    assert sensitive_config_reason(".codepulse/hooks.yaml")
    assert sensitive_config_reason(".codepulse.yaml")
    assert sensitive_config_reason(str(Path.home() / ".codepulse" / "permissions.yaml"))
    assert sensitive_config_reason(".codepulse/skills/writer/SKILL.md")
    assert sensitive_config_reason(".codepulse/skills/writer/tool.json")
    assert sensitive_config_reason("src/main.py") is None
    assert sensitive_config_reason("docs/notes.md") is None


def _engine(tmp_path, mode):
    engine = PermissionEngine(tmp_path, mode=mode)
    (tmp_path / ".codepulse").mkdir(exist_ok=True)
    return engine


def test_accept_edits_no_longer_silently_writes_permission_files(tmp_path):
    engine = _engine(tmp_path, "acceptEdits")
    ordinary = engine.check("write", {"path": "src/main.py", "content": "x"})
    assert ordinary.effect == "allow"
    decision = engine.check("write", {"path": ".codepulse/permissions.yaml",
                                      "content": "rules: []\n"})
    assert decision.effect == "ask"
    assert decision.code == "sensitive_config_write"
    assert "权限规则文件" in decision.reason
    edit = engine.check("edit", {"path": ".codepulse/config.yaml",
                                 "old_string": "a", "new_string": "b"})
    assert edit.effect == "ask"


def test_bypass_mode_still_writes_sensitive_files(tmp_path):
    engine = _engine(tmp_path, "bypassPermissions")
    decision = engine.check("write", {"path": ".codepulse/permissions.yaml", "content": ""})
    assert decision.effect == "allow"


def test_session_allow_and_explicit_rules_keep_precedence(tmp_path):
    engine = _engine(tmp_path, "acceptEdits")
    decision = engine.check("write", {"path": ".codepulse/permissions.yaml", "content": ""})
    assert decision.effect == "ask"
    engine.allow_for_session("write", {"path": ".codepulse/permissions.yaml"})
    second = engine.check("write", {"path": ".codepulse/permissions.yaml", "content": ""})
    assert second.effect == "allow"


# ── G-2：凭据存储文件读取拦截 ─────────────────────────────────────────────
def test_credential_store_files_are_denied_for_reads_and_enumeration(tmp_path):
    for name in (".git-credentials", ".netrc", ".npmrc", "credentials.json"):
        reason = secret_file_name(f"config/{name}")
        assert reason, name
        assert "凭据存储" in reason
        engine = PermissionEngine(tmp_path)
        decision = engine.check("read", {"path": f"config/{name}"})
        assert decision.effect == "deny", name
    # search 的路径参数不进引擎判定（引擎只见 pattern）：凭据文件由枚举端
    # 整文件排除（tool/search.iter_files 与 read 共用 secret_file_name）。
    from codepulse.tool.search import iter_files
    (tmp_path / ".netrc").write_text("machine x login a password b\n", encoding="utf-8")
    (tmp_path / "readme.md").write_text("hello\n", encoding="utf-8")
    listed = [path.name for path in iter_files(tmp_path)]
    assert "readme.md" in listed and ".netrc" not in listed


def test_secret_file_name_rejects_path_tricks(tmp_path):
    assert secret_file_name("dir\\.npmrc") == secret_file_name("dir/.npmrc")
    assert secret_file_name("dir/.npmrc::$DATA") == secret_file_name("dir/.npmrc")
    assert secret_file_name("dir/.npmrc.") == secret_file_name("dir/.npmrc")
