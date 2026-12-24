"""Phase 1 regression tests: hardlinks, path variants, TOCTOU, env hijack, secrets, Git read."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from codepulse.child_env import filtered_environment, runtime_environment
from codepulse.git_runtime import GitRepository
from codepulse.permission.engine import PermissionEngine, sensitive_config_reason
from codepulse.permission.rule import secret_file_name
from codepulse.permission.sandbox import PathSandbox, SandboxViolation
from codepulse.safe_paths import assert_no_reparse_chain, check_hardlink_safety, verify_opened_handle
from codepulse.tool.files import EditFile, ReadFile, WriteFile
from codepulse.tool.search import Glob, Grep


def _mk_junction(link: Path, target: Path) -> None:
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, encoding="oem", errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert res.returncode == 0, res.stderr or res.stdout


def _rm_junction(link: Path) -> None:
    if os.path.isjunction(link) or link.exists():
        os.rmdir(link)


def test_hardlink_outside_and_secret_blocked_across_tools(tmp_path: Path):
    ws = tmp_path / "app"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    (ws / "normal.txt").write_text("SAFE_CONTENT\n", encoding="utf-8")
    (ws / ".env").write_text("SHORT_PW=abc123\n", encoding="utf-8")
    (outside / "secret.txt").write_text("OUTSIDE_SECRET\n", encoding="utf-8")

    hl_out = ws / "innocent_out.txt"
    hl_env = ws / "innocent_env.txt"
    os.link(outside / "secret.txt", hl_out)
    os.link(ws / ".env", hl_env)

    sb = PathSandbox(ws)
    engine = PermissionEngine(ws, mode="acceptEdits", user_dir=tmp_path / "user", sandbox=sb)

    # Normal single-link file remains readable and editable.
    assert engine.check("read", {"path": str(ws / "normal.txt")}).effect == "allow"
    assert engine.check("write", {"path": str(ws / "normal.txt"), "content": "ok\n"}).effect == "allow"
    assert asyncio.run(ReadFile(ws, sb).execute({"path": "normal.txt"})).is_error is False

    # Hardlinks to outside or .env are hard-denied.
    for target in (hl_out, hl_env):
        for tool, args in (
            ("read", {"path": str(target)}),
            ("write", {"path": str(target), "content": "x"}),
            ("edit", {"path": str(target), "old_string": "a", "new_string": "b"}),
        ):
            dec = engine.check(tool, args)
            assert dec.effect == "deny" and dec.code == "hardlink_escape", (tool, target, dec)
        assert asyncio.run(ReadFile(ws, sb).execute({"path": str(target)})).code == "path_outside_project"
        assert asyncio.run(WriteFile(ws, sb).execute({"path": str(target), "content": "x"})).code == "path_outside_project"
        assert asyncio.run(EditFile(ws, sb).execute({"path": str(target), "old_string": "a", "new_string": "b"})).code == "path_outside_project"

    # Glob/Grep skip hardlinks to outside or secret files.
    glob_res = asyncio.run(Glob(ws, sb).execute({"pattern": "**/*"}))
    assert "normal.txt" in glob_res.content
    assert "innocent_out.txt" not in glob_res.content
    assert "innocent_env.txt" not in glob_res.content
    grep_res = asyncio.run(Grep(ws, sb).execute({"pattern": "OUTSIDE_SECRET|SHORT_PW"}))
    assert "OUTSIDE_SECRET" not in grep_res.content
    assert "SHORT_PW" not in grep_res.content

    # root_only worktree denies even internal hardlinks.
    hl_in = ws / "normal_link.txt"
    os.link(ws / "normal.txt", hl_in)
    sb_ro = PathSandbox(ws)
    sb_ro.root_only = True
    hl_ro = check_hardlink_safety(hl_in, sb_ro, tool="read")
    assert hl_ro is not None and hl_ro[0] == "deny"


def test_hardlink_enumeration_failure_fails_closed_to_ask(tmp_path: Path, monkeypatch):
    ws = tmp_path / "app"
    ws.mkdir()
    a = ws / "a.txt"
    b = ws / "b.txt"
    a.write_text("hello\n", encoding="utf-8")
    os.link(a, b)

    monkeypatch.setattr("codepulse.safe_paths.hardlink_paths", lambda _path: None)
    engine = PermissionEngine(ws, mode="acceptEdits", user_dir=tmp_path / "user")
    dec = engine.check("read", {"path": str(a)})
    assert dec.effect == "ask" and dec.code == "hardlink_unverified"
    dec_w = engine.check("write", {"path": str(a), "content": "x"})
    assert dec_w.effect == "ask" and dec_w.code == "hardlink_unverified"


@pytest.mark.skipif(os.name != "nt", reason="Windows path variants")
def test_windows_drive_relative_and_extended_paths(tmp_path: Path):
    ws = tmp_path / "ws"
    out = tmp_path / "out"
    ws.mkdir()
    out.mkdir()
    (ws / "ok.txt").write_text("ok", encoding="utf-8")
    (out / "s.txt").write_text("s", encoding="utf-8")
    sb = PathSandbox(ws)

    drive = ws.drive
    with pytest.raises(ValueError):
        sb.resolve(f"{drive}secret.txt")
    assert sb.contains(f"{drive}secret.txt") is False

    assert sb.contains("\\\\?\\" + str(ws / "ok.txt")) is True
    assert sb.contains("\\\\?\\" + str(out / "s.txt")) is False
    assert sb.contains("\\\\?\\UNC\\127.0.0.1\\c$\\Windows\\win.ini") is False
    assert sb.contains("\\\\.\\NUL") is False
    assert sb.contains(f"\\\\.\\{drive}\\Windows\\win.ini") is False


@pytest.mark.skipif(os.name != "nt", reason="Windows junction TOCTOU check")
def test_reparse_chain_and_opened_handle_verification(tmp_path: Path):
    ws = tmp_path / "ws"
    out = tmp_path / "out"
    ws.mkdir()
    out.mkdir()
    (out / "ext.txt").write_text("ext", encoding="utf-8")
    (ws / ".env").write_text("K=1", encoding="utf-8")
    junc = ws / "junc"
    _mk_junction(junc, out)
    try:
        sb = PathSandbox(ws)
        with pytest.raises(SandboxViolation):
            assert_no_reparse_chain(junc / "ext.txt", sb)
        with (out / "ext.txt").open("rb") as handle:
            with pytest.raises(SandboxViolation):
                verify_opened_handle(handle, sb, tool="read", check_secret=True)
        with (ws / ".env").open("rb") as handle:
            with pytest.raises(SandboxViolation):
                verify_opened_handle(handle, sb, tool="read", check_secret=True)
        with (ws / ".env").open("rb") as handle:
            # write tool may target approved sensitive file; only sandbox boundary applies
            verify_opened_handle(handle, sb, tool="write", check_secret=False)
    finally:
        _rm_junction(junc)


@pytest.mark.skipif(os.name != "nt", reason="Windows cmd.exe PATH hijack check")
def test_windows_env_strips_dot_and_prevents_cwd_hijack(tmp_path: Path, monkeypatch):
    hj = tmp_path / "hijack"
    hj.mkdir()
    (hj / "cp_audit_dummy.bat").write_text("@echo HIJACKED_BAT\r\n", encoding="utf-8")
    base = dict(os.environ)
    base["PATH"] = os.pathsep.join([".", "relative\\bin", base.get("PATH", "")])
    for factory in (filtered_environment, runtime_environment):
        env = factory(base)
        assert env["NoDefaultCurrentDirectoryInExePath"] == "1"
        entries = env["PATH"].split(os.pathsep)
        assert "." not in entries
        assert all(os.path.isabs(entry) for entry in entries if entry)
        cmd_exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
        res = subprocess.run(
            f'{cmd_exe} /c "cp_audit_dummy"',
            cwd=str(hj), env=env, capture_output=True, text=True,
            encoding="oem", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert res.returncode != 0
        assert "HIJACKED_BAT" not in res.stdout


def test_expanded_secret_files_and_safe_key_allowlist(tmp_path: Path):
    ws = tmp_path / "repo"
    ws.mkdir()
    blocked = [
        ".codepulse/settings.local.yaml",
        ".codepulse/settings.local.json",
        ".codepulse/config.json",
        ".envrc",
        ".htpasswd",
        "terraform.tfstate",
        "terraform.tfstate.backup",
        ".ssh/id_ed25519_sk",
        ".ssh/id_ecdsa_sk",
        "privkey.pem",
        "id_rsa.pem",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "secret.yaml",
        "server.key",
        "tls.key",
    ]
    allowed = [
        "public.key",
        "demo.example.key",
        "demo.sample.key",
        "demo.template.key",
        "demo.pub.key",
        "demo.mock.key",
        "demo.fake.key",
        "demo.test.key",
        "src/api.key.ts",
        ".env.example",
    ]
    engine = PermissionEngine(ws, mode="acceptEdits", user_dir=tmp_path / "user")
    for name in blocked:
        p = str(ws / name)
        assert secret_file_name(p) is not None, name
        assert engine.check("read", {"path": p}).effect == "deny", name
        assert engine.check("write", {"path": p, "content": "x"}).effect == "ask", name
        assert sensitive_config_reason(p, ws) is not None, name
    for name in allowed:
        p = str(ws / name)
        assert secret_file_name(p) is None, name
        assert engine.check("read", {"path": p}).effect == "allow", name


@pytest.mark.skipif(not shutil.which("git"), reason="Git unavailable")
def test_git_diff_and_log_block_or_omit_secret_files(tmp_path: Path):
    repo = tmp_path / "gr"
    repo.mkdir()
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True, env=env)
    (repo / ".env").write_text("CUSTOM_PW=old123\n", encoding="utf-8")
    (repo / ".env.custom").write_text("CUSTOM_TOK=old456\n", encoding="utf-8")
    (repo / ".env.example").write_text("CUSTOM_PW=\n", encoding="utf-8")
    (repo / "app.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True, env=env)

    # Empty-diff works cleanly with exclude pathspecs.
    gr = GitRepository(repo, PathSandbox(repo))
    assert asyncio.run(gr.execute("git_diff", {}))["patch"] == ""

    (repo / ".env").write_text("CUSTOM_PW=new123\n", encoding="utf-8")
    (repo / ".env.custom").write_text("CUSTOM_TOK=new456\n", encoding="utf-8")
    (repo / ".env.example").write_text("CUSTOM_PW=placeholder\n", encoding="utf-8")
    (repo / "app.txt").write_text("v2\n", encoding="utf-8")

    # Explicit secret path denied in engine and runtime.
    engine = PermissionEngine(repo, mode="default", user_dir=tmp_path / "user")
    assert engine.check("git_diff", {"paths": [".env"]}).code == "secret_file_blocked"
    assert engine.check("git_log", {"paths": [".env"]}).code == "secret_file_blocked"
    assert engine.check("git_diff", {"paths": [".env.example"]}).effect == "allow"

    # Unscoped git_diff omits secret diffs while keeping app.txt and .env.example.
    res = asyncio.run(gr.execute("git_diff", {}))
    patch = res["patch"]
    assert "new123" not in patch and "old123" not in patch
    assert "new456" not in patch and "old456" not in patch
    assert "app.txt" in patch and "v2" in patch
    assert ".env.example" in patch and "placeholder" in patch
