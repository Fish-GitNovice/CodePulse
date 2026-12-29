"""Phase 3 tests: execution_id reconciliation, TrustRegistry, context diff, TaskScope, POSIX sandbox/hooks, 0 Qt leaks, bridge split."""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path
import tomllib

import pytest

from codepulse import config_trust, sessions, trust_store
from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal, latest_execution_id, reconcile_session_execution
from codepulse.hook.executor import Executor
from codepulse.hook.rule import Payload
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete
from codepulse.memory import context_trust
from codepulse.memory.manager import MemoryManager
from codepulse.permission import PermissionEngine, os_sandbox
from codepulse.permission.sandbox import PathSandbox
from codepulse.permission.scope import TASK_SCOPE_ENV, scope_for_turn
from codepulse.permission.trust import PolicyTrust
from codepulse.process_runtime import ProcessResult
from codepulse.tool import new_default_registry
from codepulse.trust_registry import TrustRegistry


# ───────────────────────── 3.1 execution_id & reconciliation ─────────────────────────


def test_execution_id_roundtrips_in_conversation_jsonl(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    sid = sessions.new_session_id()
    conv = Conversation()
    conv.add_user("hello")
    conv.add_assistant("world", execution_id="exec-abc-123")
    conv.add_assistant("no-exec")

    sessions.save_session(str(project), sid, conv)
    _meta, loaded_conv = sessions.load_session(str(project), sid)
    loaded = loaded_conv.messages()
    assert loaded[0].execution_id == ""
    assert loaded[1].execution_id == "exec-abc-123"
    assert loaded[2].execution_id == ""
    assert latest_execution_id(loaded) == "exec-abc-123"


def test_reconcile_session_execution_reports_interrupted_and_uncertain_without_merging_cas(
    tmp_path: Path,
) -> None:
    project = tmp_path / "repo"
    project.mkdir()

    # No execution_id -> None (and does not create executions.sqlite3)
    assert reconcile_session_execution(project, [Message("user", "hi")]) is None
    assert not (project / ".codepulse" / "executions.sqlite3").exists()

    # Missing journal file -> found=False, needs_recovery=False
    missing = reconcile_session_execution(project, [Message("assistant", "ok", execution_id="exec-missing")])
    assert missing is not None
    assert missing["found"] is False
    assert missing["journal_status"] == "missing"
    assert missing["needs_recovery"] is False

    # Interrupted execution with an uncertain mutating step
    journal = ExecutionJournal(project)
    try:
        run_id = journal.begin([Message("user", "deploy")], {"permission_mode": "default"}, run_id="exec-run-1")
        call = ToolCallComplete("call-1", "write", {"path": "a.txt", "content": "x"})
        assert journal.intent(run_id, call, read_only=False) is True
        journal.interrupt(run_id)
    finally:
        journal.close()

    msgs = [Message("user", "deploy"), Message("assistant", "working", execution_id="exec-run-1")]
    report = reconcile_session_execution(project, msgs)
    assert report is not None
    assert report["found"] is True
    assert report["execution_id"] == "exec-run-1"
    assert report["journal_status"] == "interrupted"
    assert report["interrupted"] is True
    assert report["needs_recovery"] is True
    assert report["uncertain_steps"] == ["call-1"]
    # Physical CAS stores stay separate; reconciliation never creates/merges file-history
    assert (project / ".codepulse" / "execution-history").is_dir()
    assert not (project / ".codepulse" / "file-history").exists()


def test_agent_save_attaches_execution_id_to_assistant_turns(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    journal = ExecutionJournal(project)

    class _Provider:
        name = "offline"
        model = "test-model"

        async def stream(self, request):
            yield TextDelta("done")
            yield StreamEnd()

    conv = Conversation()
    conv.add_user("say done")
    agent = Agent(
        _Provider(),
        new_default_registry(project),
        permission_engine=PermissionEngine(project, mode="default", user_dir=tmp_path / "home"),
    )
    agent.execution_journal = journal

    async def _run():
        return [ev async for ev in agent.run(conv)]

    try:
        asyncio.run(_run())
        assert agent.execution_id
        assistant_msgs = [m for m in conv.messages() if m.role == "assistant"]
        assert assistant_msgs and assistant_msgs[-1].execution_id == agent.execution_id
        report = reconcile_session_execution(project, conv.messages())
        assert report is not None
        assert report["found"] is True
        assert report["needs_recovery"] is False
    finally:
        journal.close()


# ───────────────────────── 3.2 TrustRegistry, context diff, TaskScope, Desktop acceptEdits ─────────────────────────


def test_trust_registry_inspects_and_revokes_separate_files(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "proj"
    project.mkdir()

    trust_store.remember(home / "mcp_trust.yaml", project, "srv1", "fp-mcp")
    trust_store.remember(home / "hook_trust.yaml", project, "hook1", "fp-hook")
    trust_store.remember(home / "plugin-trust.yaml", home / "plugins" / "installed", "plugA", "fp-plug")
    config_trust.remember_trust(home / "config_trust.yaml", project, "fp-cfg")
    PolicyTrust(project, user_dir=home).remember("project", fingerprint="fp-perm")

    reg = TrustRegistry(user_dir=home)
    by_domain = {item.domain: item for item in reg.inspect_project(project)}
    assert by_domain["mcp"].entries == ("srv1",)
    assert by_domain["hooks"].entries == ("hook1",)
    assert by_domain["config"].count >= 1
    assert by_domain["permissions"].entries == ("project",)
    assert by_domain["plugins"].entries == ("plugA",)
    assert "项目信任概览" in reg.format_report(project)

    # Separate files remain separate on disk
    assert (home / "mcp_trust.yaml").is_file()
    assert (home / "hook_trust.yaml").is_file()
    assert (home / "config_trust.yaml").is_file()
    assert (home / "permission_trust.yaml").is_file()
    assert (home / "plugin-trust.yaml").is_file()

    # Revoke single domain without touching others
    assert reg.revoke_domain("mcp", project, entry="srv1") is True
    after_mcp = {item.domain: item for item in reg.inspect_project(project)}
    assert after_mcp["mcp"].count == 0
    assert after_mcp["hooks"].entries == ("hook1",)

    # Revoke all project domains keeps global plugin trust intact
    revoked = reg.revoke_all_project(project)
    assert revoked["hooks"] is True
    assert revoked["config"] is True
    assert revoked["permissions"] is True
    after_all = {item.domain: item for item in reg.inspect_project(project)}
    assert after_all["hooks"].count == 0
    assert after_all["config"].count == 0
    assert after_all["permissions"].count == 0
    assert after_all["plugins"].entries == ("plugA",)


def test_context_trust_shows_line_diff_on_change_and_never_auto_trusts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    project = tmp_path / "repo"
    project.mkdir()
    inst = project / "CODEPULSE.md"
    inst.write_text("line1\nkeep me\nold rule\n", encoding="utf-8")

    manager = MemoryManager(project)
    seen = context_trust.review(manager)
    assert seen.pending is True
    assert "差异预览" not in seen.preview()
    assert "已确认" in context_trust.accept(manager, seen)
    assert context_trust.review(manager).pending is False

    # Edit one line -> MUST remain untrusted (no auto-trust), preview shows line-level diff
    inst.write_text("line1\nkeep me\nnew rule\n", encoding="utf-8")
    changed = context_trust.review(manager)
    assert changed.pending is True
    preview = changed.preview()
    assert "差异预览" in preview
    assert "-old rule" in preview
    assert "+new rule" in preview

    # Revoke clears both trust entry and baseline
    context_trust.revoke(manager)
    after_revoke = context_trust.review(manager)
    assert after_revoke.pending is True
    assert "差异预览" not in after_revoke.preview()


def test_task_scope_ergonomics_env_opt_out_and_session_unlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Coding prompts with python / node / 代码 must not trigger doc-only TaskScope
    assert scope_for_turn("用 python 生成实验报告", tmp_path) is None
    assert scope_for_turn("用 node 脚本汇总周报", tmp_path) is None
    assert scope_for_turn("整理代码并写实验报告", tmp_path) is None

    # Pure doc request activates scope, unless CODEPULSE_TASK_SCOPE=0
    active = scope_for_turn("帮我完成实验报告", tmp_path)
    assert active is not None and active.active is True

    monkeypatch.setenv(TASK_SCOPE_ENV, "0")
    assert scope_for_turn("帮我完成实验报告", tmp_path) is None
    monkeypatch.delenv(TASK_SCOPE_ENV, raising=False)

    # Session unlock via PermissionEngine disables further task_scope blocks
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u")
    engine.set_scope(active)
    assert engine.check("write", {"path": str(tmp_path / "a.py"), "content": "x"}).code == "task_scope"
    engine.unlock_scope_for_session()
    assert engine.check("write", {"path": str(tmp_path / "a.py"), "content": "x"}).effect == "allow"


def test_desktop_permissions_keeps_two_modes_and_falls_back_accept_edits() -> None:
    from codepulse.desktop.chat import desktop_permissions as dp

    modes = [item[1] for item in dp.PERMISSION_CHOICES]
    assert modes == ["default", "bypassPermissions"]
    assert "acceptEdits" in dp.LEGACY_PERMISSION_MODES
    assert dp.desktop_permission_mode("acceptEdits") == "default"
    assert "允许编辑" in dp.legacy_permission_notice("acceptEdits")
    assert "acceptEdits" not in dp.PERMISSION_HINTS


# ───────────────────────── 3.3 POSIX sandbox net policy & hook wrapping ─────────────────────────


def test_posix_sandbox_network_policy_default_deny_and_tiered_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(os_sandbox.OS_SANDBOX_NET_ENV, raising=False)
    os_sandbox.set_os_sandbox_network_allowed(None)
    assert os_sandbox.sandbox_network_allowed() is False

    # Linux bwrap
    monkeypatch.setattr(os_sandbox, "_is_nt", lambda: False)
    monkeypatch.setattr(os_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(os_sandbox, "_bwrap_available", lambda: "/usr/bin/bwrap")
    sb = PathSandbox(tmp_path)

    denied_cmd = os_sandbox.wrap_posix_command(["echo", "hi"], sandbox=sb, cwd=str(tmp_path))
    assert "--unshare-net" in denied_cmd
    assert "--unshare-pid" in denied_cmd

    monkeypatch.setenv(os_sandbox.OS_SANDBOX_NET_ENV, "allow")
    assert os_sandbox.sandbox_network_allowed() is True
    allowed_cmd = os_sandbox.wrap_posix_command(["echo", "hi"], sandbox=sb, cwd=str(tmp_path))
    assert "--unshare-net" not in allowed_cmd
    assert "--unshare-pid" in allowed_cmd
    assert "--bind" in allowed_cmd

    # macOS sandbox-exec
    monkeypatch.setattr(os_sandbox.sys, "platform", "darwin")
    monkeypatch.setattr(Path, "is_file", lambda self: str(self).replace("\\", "/") == "/usr/bin/sandbox-exec")
    monkeypatch.setenv(os_sandbox.OS_SANDBOX_NET_ENV, "deny")
    mac_deny = os_sandbox.wrap_posix_command(["echo", "hi"], sandbox=sb, cwd=str(tmp_path))
    assert "(deny network*)" in mac_deny[2]
    assert "(deny file-write*)" in mac_deny[2]

    mac_allow = os_sandbox.wrap_posix_command(["echo", "hi"], sandbox=sb, cwd=str(tmp_path), allow_network=True)
    assert "(allow network*)" in mac_allow[2]
    assert "(deny file-write*)" in mac_allow[2]


def test_hook_executor_wraps_posix_project_shell_hooks_with_os_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import codepulse.hook.executor as hook_exec

    captured_calls: list[dict[str, object]] = []

    async def _fake_run_process(**kwargs):
        captured_calls.append(kwargs)
        return ProcessResult(b"", b"", 0, False, True, False, False, True)

    monkeypatch.setattr(hook_exec, "_is_posix", lambda: True)
    monkeypatch.setattr(hook_exec, "sandbox_enabled", lambda: True)
    monkeypatch.setattr(
        hook_exec,
        "wrap_posix_command",
        lambda argv, *, sandbox, cwd, **_kw: ["/usr/bin/bwrap", "--", *argv],
    )
    monkeypatch.setattr(hook_exec, "run_process", _fake_run_process)

    executor = Executor()
    payload = Payload(event="PreToolUse", session_id="s1", cwd=str(tmp_path))
    result = asyncio.run(executor._run_shell("echo ok", 5.0, payload, False, False, cwd=str(tmp_path)))
    assert not result.error
    assert len(captured_calls) == 1
    assert captured_calls[0].get("command") is None
    assert captured_calls[0].get("argv") == ["/usr/bin/bwrap", "--", "sh", "-c", "echo ok"]


# ───────────────────────── 3.4 Zero Qt leaks in core & pyproject extras ─────────────────────────


def test_core_packages_have_zero_qt_imports() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    core_pkgs = (
        "agent",
        "tool",
        "permission",
        "compact",
        "llm",
        "stream",
        "session",
        "prompt",
        "render",
        "automation",
        "hook",
        "skills",
        "mcp",
        "memory",
        "worktree",
        "task",
        "team",
    )
    forbidden = ("PySide6", "PyQt5", "PyQt6", "shiboken6")
    leaks: list[str] = []
    for pkg in core_pkgs:
        pkg_dir = repo_root / "src" / "codepulse" / pkg
        assert pkg_dir.is_dir(), pkg
        for py in sorted(pkg_dir.rglob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if any(alias.name == f or alias.name.startswith(f + ".") for f in forbidden):
                            leaks.append(f"{py.relative_to(repo_root)}:{node.lineno}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if any(mod == f or mod.startswith(f + ".") for f in forbidden):
                        leaks.append(f"{py.relative_to(repo_root)}:{node.lineno}: from {mod}")
    assert not leaks, f"Found Qt leaks in core packages: {leaks}"


def test_frame_batcher_compat_facade_and_pyproject_extras() -> None:
    from codepulse.desktop.chat.frame_batcher import FrameBatcher as DesktopFrameBatcher
    from codepulse.render.batcher import FrameBatcher as CompatFrameBatcher

    assert CompatFrameBatcher is DesktopFrameBatcher

    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pyproject["project"]["optional-dependencies"]
    assert "treesitter" in extras
    assert any("tree-sitter" in dep for dep in extras["treesitter"])


# ───────────────────────── 3.5 SettingsWebBridge modularization ─────────────────────────


def test_settings_web_bridge_modularized_preserves_all_qt_meta_methods() -> None:
    from codepulse.desktop.settings.desktop_settings_bridge_comfyui_mcp import ComfyUIMcpPolicyBridgeMixin
    from codepulse.desktop.settings.desktop_settings_bridge_providers import ProvidersBridgeMixin
    from codepulse.desktop.settings.desktop_settings_bridge_quota import QuotaBridgeMixin
    from codepulse.desktop.settings.desktop_settings_bridge_snapshot import SnapshotAccountBridgeMixin
    from codepulse.desktop.settings.desktop_settings_web import SettingsWebBridge

    assert issubclass(SettingsWebBridge, QuotaBridgeMixin)
    assert issubclass(SettingsWebBridge, ProvidersBridgeMixin)
    assert issubclass(SettingsWebBridge, ComfyUIMcpPolicyBridgeMixin)
    assert issubclass(SettingsWebBridge, SnapshotAccountBridgeMixin)

    mo = SettingsWebBridge.staticMetaObject
    sigs = [mo.method(i).methodSignature().data().decode() for i in range(mo.methodCount())]
    assert len(sigs) == 80
    for expected in (
        "refreshProviderQuota(QString,bool,QString)",
        "saveProviderFull(QString)",
        "saveComfyui(QString)",
        "upsertMcp(QString)",
        "exportConfigSnapshot(QString)",
        "accountStartLogin(bool)",
    ):
        assert expected in sigs

    src_lines = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "codepulse"
        / "desktop"
        / "settings"
        / "desktop_settings_web.py"
    ).read_text(encoding="utf-8").splitlines()
    assert len(src_lines) < 2500
