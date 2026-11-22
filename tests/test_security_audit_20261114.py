"""2026-11-14 审计三条高危修复的回归用例。

覆盖：凭据文件的内置拒绝、工具输出的密钥脱敏、子进程环境白名单，
以及 pypdf 的修复版本下限。每条都按"能复现原缺陷"的方式构造，
不是只断言函数存在。
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from codepulse import child_env, secret_guard
from codepulse.config import _expand_api_key
from codepulse.hook import executor as hook_executor
from codepulse.mcp import client as mcp_client
from codepulse.permission import PermissionEngine
from codepulse.permission.sandbox import PathSandbox
from codepulse.tool.bash import Bash
from codepulse.tool.files import ReadFile

ROOT = Path(__file__).resolve().parents[1]
FAKE_KEY = "sk-live-0123456789abcdefghijABCDEF"


@pytest.fixture(autouse=True)
def _clean_registry():
    """密钥登记表是进程级的，用例之间必须互不影响。"""
    secret_guard.reset_registered()
    yield
    secret_guard.reset_registered()


def _engine(tmp_path: Path, user_rules: str | None = None) -> PermissionEngine:
    user_dir = tmp_path / "user"
    user_dir.mkdir(exist_ok=True)
    if user_rules is not None:
        (user_dir / "permissions.yaml").write_text(user_rules, encoding="utf-8")
    return PermissionEngine(tmp_path, user_dir=user_dir)


# --- H-1: 凭据文件的读取一律拒绝，且用户配置覆盖不了 -----------------------

@pytest.mark.parametrize("path", [
    ".codepulse/config.yaml",
    str(ROOT / ".codepulse" / "config.yaml"),
    ".codepulse\\config.yaml",
    ".codepulse/config.yaml::$DATA",
    ".codepulse/CONFIG.YAML",
])
def test_read_of_project_config_is_denied(tmp_path, path):
    decision = _engine(tmp_path).check("read", {"path": path})
    assert decision.effect == "deny", decision.reason
    assert "内置规则" in decision.reason


@pytest.mark.parametrize("path", [".env", ".env.local", "sub/.env.production", "keys/id_rsa"])
def test_read_of_secret_files_is_denied(tmp_path, path):
    assert _engine(tmp_path).check("read", {"path": path}).effect == "deny"


def test_env_template_files_stay_readable(tmp_path):
    """模板里只有键名，读它是正常需求；不能因为拦 .env 就一起拦掉。"""
    for name in (".env.example", ".env.sample", ".env.template"):
        decision = _engine(tmp_path).check("read", {"path": name})
        assert decision.effect != "deny", (name, decision.reason)


def test_allow_rule_cannot_override_builtin_deny(tmp_path):
    engine = _engine(tmp_path, "rules:\n  - rule: read(**) \n    effect: allow\n")
    assert engine.check("read", {"path": ".codepulse/config.yaml"}).effect == "deny"


def test_plaintext_api_key_is_registered_for_redaction():
    secret_guard.reset_registered()
    assert _expand_api_key(FAKE_KEY, 0, warn_plaintext=False) == FAKE_KEY
    masked, hits = secret_guard.redact(f"provider key is {FAKE_KEY} ok")
    assert hits == 1
    assert FAKE_KEY not in masked
    assert "[redacted]" in masked


def test_redact_masks_credential_shapes_without_touching_normal_text():
    text = (
        "api_key: sk-abcdefghijklmnopqrstuvwx\n"
        "aws = AKIAIOSFODNN7EXAMPLE\n"
        "token: ghp_0123456789abcdefghijklmnopqrstuvwx\n"
        "url = https://bob:hunter2pass@example.test/x\n"
        "请把 password = \"Hunter2Hunter2\" 改成强口令\n"
        "普通正文：hello world\n"
    )
    masked, hits = secret_guard.redact(text)
    assert "sk-abcdefghijklmnopqrstuvwx" not in masked
    assert "AKIAIOSFODNN7EXAMPLE" not in masked
    assert "ghp_0123456789abcdefghijklmnopqrstuvwx" not in masked
    assert "hunter2pass" not in masked
    assert "https://bob:" in masked
    assert hits >= 4
    # 键名本身已是强信号：password= 后面的 8+ 字符值一律掩码，不再要求
    # 含数字（2026-11-17 审计 H-2：`Hunter2Hunter2` 这类 12-15 位口令与
    # 纯字母口令过去全部漏网）。宁可在占位符上多掩一次，也不漏真口令。
    assert "Hunter2Hunter2" not in masked
    assert "普通正文：hello world" in masked
    # 无键名前缀的普通文本不受影响。
    plain, plain_hits = secret_guard.redact("normal prose without keys: hello world")
    assert plain_hits == 0


@pytest.mark.asyncio
async def test_read_output_redacts_and_explains(tmp_path):
    file = tmp_path / "settings.py"
    file.write_text(f'API_KEY = "{FAKE_KEY}"\nprint("ok")\n', encoding="utf-8")
    tool = ReadFile(tmp_path, sandbox=PathSandbox(tmp_path))
    result = await tool.execute({"path": str(file)})
    assert not result.is_error
    assert FAKE_KEY not in result.content
    assert "[redacted]" in result.content
    assert "[已脱敏]" in result.content


@pytest.mark.asyncio
async def test_run_output_redacts_shaped_credentials(tmp_path):
    tool = Bash(tmp_path, sandbox=PathSandbox(tmp_path))
    result = await tool.execute({"command": f"echo {FAKE_KEY}", "shell": "cmd"})
    assert not result.is_error, result.content
    assert FAKE_KEY not in result.content
    assert "[redacted]" in result.content
    payload = json.loads(result.content)
    assert payload["secrets_redacted"] >= 1


@pytest.mark.asyncio
async def test_registered_key_is_masked_without_a_known_shape(tmp_path):
    """自建网关的密钥没有 sk- 前缀：只能靠登记值兜住。"""
    arbitrary = "q7Zx3vN9tR2wL5yB8mK1pC4dF6hJ0sA2"
    secret_guard.register_secret(arbitrary)
    file = tmp_path / "notes.txt"
    file.write_text(f"gateway token: {arbitrary}\n", encoding="utf-8")
    result = await ReadFile(tmp_path, sandbox=PathSandbox(tmp_path)).execute({"path": str(file)})
    assert arbitrary not in result.content
    assert "[redacted]" in result.content


@pytest.mark.asyncio
async def test_run_output_masks_registered_key(tmp_path):
    arbitrary = "q7Zx3vN9tR2wL5yB8mK1pC4dF6hJ0sA2"
    secret_guard.register_secret(arbitrary)
    tool = Bash(tmp_path, sandbox=PathSandbox(tmp_path))
    result = await tool.execute({"command": f"echo {arbitrary}", "shell": "cmd"})
    assert arbitrary not in result.content


# --- H-3: 子进程环境不携带宿主凭据 ---------------------------------------

def test_runtime_environment_is_an_allowlist(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAIOSFODNN7EXAMPLE")
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@127.0.0.1/db")
    monkeypatch.setenv("JAVA_HOME", "C:/java")
    env = child_env.runtime_environment()
    assert "OPENAI_API_KEY" not in env
    assert "AWS_ACCESS_KEY_ID" not in env
    assert "DATABASE_URL" not in env
    # 运行时变量必须留着，否则 Node / Python 启动器直接崩。
    assert "PATH" in env
    assert env.get("JAVA_HOME") == "C:/java"


def test_filtered_environment_keeps_unrelated_variables(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("MY_PROJECT_FLAG", "1")
    env = child_env.filtered_environment()
    assert "OPENAI_API_KEY" not in env
    assert env.get("MY_PROJECT_FLAG") == "1"


@pytest.mark.asyncio
async def test_run_child_cannot_read_host_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    tool = Bash(tmp_path, sandbox=PathSandbox(tmp_path))
    # 变量不存在时 cmd 原样回显 %NAME%，据此判断它到底有没有被继承。
    result = await tool.execute({"command": "echo [%OPENAI_API_KEY%]", "shell": "cmd"})
    assert FAKE_KEY not in result.content
    assert "[%OPENAI_API_KEY%]" in result.content


@pytest.mark.asyncio
async def test_mcp_stdio_server_gets_allowlisted_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    captured: dict = {}

    async def fake_exec(*argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")
        return SimpleNamespace(stdin=None, stdout=None)

    monkeypatch.setattr(mcp_client.asyncio, "create_subprocess_exec", fake_exec)
    config = mcp_client.MCPServerConfig(name="demo", type="stdio", command="python",
                                        env={"EXPLICIT_FLAG": "1"})
    await mcp_client._StdioTransport(config, cwd=Path.cwd()).start()
    env = captured["env"]
    assert "ANTHROPIC_API_KEY" not in env
    assert env["EXPLICIT_FLAG"] == "1"  # 显式声明的覆盖仍然生效
    assert "PATH" in env


@pytest.mark.asyncio
async def test_hook_shell_gets_allowlisted_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    captured: dict = {}

    async def fake_run_process(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(timed_out=False, exit_code=0, stdout=b"", stderr=b"",
                               output_complete=True, stdout_truncated=False, stderr_truncated=False)

    monkeypatch.setattr(hook_executor, "run_process", fake_run_process)
    monkeypatch.setattr(hook_executor, "marshal_payload", lambda payload: "{}")
    executor = hook_executor.Executor()
    await executor._run_shell("echo hi", 5.0, {}, False, False)
    env = captured["env"]
    assert "OPENAI_API_KEY" not in env
    assert "PATH" in env


# --- H-2: pypdf 必须排除有解析炸弹的版本 ---------------------------------

def test_pypdf_requirement_excludes_vulnerable_versions():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "pypdf[crypto]>=6.21.4,<7" in text


def test_lockfile_pins_fixed_pypdf():
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    block = lock.split('\nname = "pypdf"\n', 1)[1].split("[[package]]", 1)[0]
    assert 'version = "6.21.4"' in block


def test_redact_masks_url_query_params_headers_and_is_idempotent():
    sample = (
        "GET https://api.example.invalid/v1/items?api_key=secret123456&page=2&token=tok987654321#sec\n"
        "X-Api-Key: headersecret9988\n"
        "signing_key = my_signing_key_12345\n"
    )
    masked, hits = secret_guard.redact(sample)
    assert hits == 4
    assert "secret123456" not in masked
    assert "tok987654321" not in masked
    assert "headersecret9988" not in masked
    assert "my_signing_key_12345" not in masked
    assert "?api_key=[redacted]&page=2&token=[redacted]#sec" in masked
    # 幂等：对已脱敏输出二次脱敏不重复计数也不破坏结构
    again, second_hits = secret_guard.redact(masked)
    assert second_hits == 0 and again == masked
