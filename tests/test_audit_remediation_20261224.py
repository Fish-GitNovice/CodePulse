"""Regression tests for the 2026-12-24 full-repository audit remediation."""
from __future__ import annotations

import asyncio
import base64
import gc
import os
import re
import time
from pathlib import Path

import pytest

from codepulse.account.server import AuthDatabase
from codepulse.config import MCPServerConfig, load_mcp_servers, upsert_mcp_server
from codepulse.execution import ExecutionJournal, _owner_refs
from codepulse.git_runtime import _clean_path_segment, _extract_git_verb
from codepulse.hook.loader import _parse_bool
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.mcp.client import MCPToolInfo
from codepulse.mcp.manager import LazyMCPTool, MCPManager
from codepulse.mcp.trust import APP_ROOT, is_bundled_server
from codepulse.permission.blacklist import dangerous_command_reason
from codepulse.permission.engine import PermissionEngine
from codepulse.permission.rule import RuleSet, secret_file_reason
from codepulse.permission.sandbox import PathSandbox
from codepulse.process_guard import ProcessProtectionError, check_process_command
from codepulse.secret_guard import redact
from codepulse.session.lease import SessionLease, inspect_session_lease
from codepulse.skills.executor import align_recent_messages
from codepulse.task.manager import BackgroundTask, Manager as TaskManager, Status
from codepulse.tool.base import Result


def _b64_utf16le(text: str) -> str:
    return base64.b64encode(text.encode("utf-16-le")).decode("ascii")


def _make_user_dir(tmp_path: Path, yaml_body: str) -> Path:
    user_dir = tmp_path / "user_home"
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "permissions.yaml").write_text(yaml_body, encoding="utf-8")
    return user_dir


def test_powershell_colon_encoded_command_blocked() -> None:
    rm_payload = _b64_utf16le("rm -rf /")
    kill_payload = _b64_utf16le(f"taskkill /F /PID {os.getpid()}")
    for flag in ("-EncodedCommand:", "-ec:"):
        assert dangerous_command_reason(f"powershell {flag}{rm_payload}") is not None
        with pytest.raises(ProcessProtectionError):
            check_process_command(f"powershell {flag}{kill_payload}")


def test_permission_engine_run_deny_four_bypasses(tmp_path: Path) -> None:
    user_dir = _make_user_dir(
        tmp_path,
        'rules:\n  - rule: "run(git push*)"\n    effect: deny\n',
    )
    engine = PermissionEngine(tmp_path, "default", user_dir=user_dir, sandbox=PathSandbox(tmp_path))

    # 1. PowerShell backslash-quote escape does not swallow `; git push`
    dec = engine.check("run", {"command": 'echo "a\\"; git push origin main', "shell": "powershell"})
    assert dec.effect == "deny"

    # 2. PowerShell -ec / -EncodedCommand (both space and colon)
    enc = _b64_utf16le("git push origin main")
    assert engine.check("run", {"command": f"powershell -ec {enc}"}).effect == "deny"
    assert engine.check("run", {"command": f"powershell -EncodedCommand:{enc}"}).effect == "deny"

    # 3. Nested shell wrappers (cmd /c and powershell -Command)
    assert engine.check("run", {"command": 'cmd /c "git push origin main"'}).effect == "deny"
    assert engine.check("run", {"command": 'powershell -Command "git push origin main"'}).effect == "deny"

    # 4. Oversized chain exceeding 64 segments fails closed instead of skipping deny checks
    chain = "; ".join(["echo ok"] * 70 + ["git push origin main"])
    assert engine.check("run", {"command": chain}).effect == "deny"


def test_secret_file_config_yaml_edit_and_unresolvable_deny(tmp_path: Path) -> None:
    assert secret_file_reason("edit", str(tmp_path / ".codepulse" / "config.yaml")) is not None

    user_dir = _make_user_dir(
        tmp_path,
        'rules:\n  - rule: "read(*secret*)"\n    effect: deny\n',
    )
    rules = RuleSet(cwd=tmp_path, user_dir=user_dir)
    # Unresolvable path (contains NUL) must still trigger deny rules
    matched = rules.evaluate("read", "bad\x00secret.txt")
    assert matched is not None and matched[0] == "deny"


def test_hardlink_unverified_not_bypassed_by_allow_or_session_allow(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "note.txt"
    target.write_text("hello", encoding="utf-8")

    monkeypatch.setattr(
        "codepulse.safe_paths.check_hardlink_safety",
        lambda _p, _sb, **_kw: ("ask", "无法核验硬链接目标"),
    )
    user_dir = _make_user_dir(
        tmp_path,
        'rules:\n  - rule: "edit(*)"\n    effect: allow\n',
    )
    engine = PermissionEngine(tmp_path, "default", user_dir=user_dir, sandbox=PathSandbox(tmp_path))
    engine.allow_for_session("edit", {"path": str(target)})

    dec = engine.check("edit", {"path": str(target), "old_string": "h", "new_string": "H"})
    assert dec.effect == "ask"
    assert "硬链接" in dec.reason


def test_git_runtime_verb_extraction_and_ntfs_path_cleaning() -> None:
    assert _extract_git_verb(("-c", "protocol.file.allow=never", "fetch", "origin")) == "fetch"
    assert _extract_git_verb(("-C", "/repo", "-c", "a=b", "clone", "https://example.com/a.git")) == "clone"
    assert _extract_git_verb(("-c", "protocol.file.allow=never", "push", "origin", "main")) == "push"
    assert _clean_path_segment(".git::$DATA") == ".git"
    assert _clean_path_segment(".git.") == ".git"
    assert _clean_path_segment(".git ") == ".git"


def test_auth_database_prune_keeps_revoked_grant_for_replay_detection(tmp_path: Path) -> None:
    db = AuthDatabase(tmp_path / "auth.db")
    try:
        user = db.register_user("alice", "StrongPass!123")
        tid = db.create_ticket("a" * 43)
        db.approve_ticket(tid, user["uid"])
        delivery = db._deliveries[tid].payload
        old_refresh = delivery["refresh_token"]

        rotated = db.rotate_refresh_token(old_refresh)
        assert rotated is not None
        new_access = rotated["access_token"]
        assert db.resolve_access_token(new_access) is not None

        # Simulate routine pruning right after rotation (before refresh_expires_at)
        with db._lock, db._conn:
            db._prune_locked(time.time())

        # Replaying old_refresh MUST detect replay and revoke the active family
        assert db.rotate_refresh_token(old_refresh) is None
        assert db.resolve_access_token(new_access) is None
    finally:
        db.close()


def test_execution_journal_transitive_resumed_closure_and_owner_refs(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    journal = ExecutionJournal(project)
    try:
        # Build 3-hop chain C -> B -> A, plus extra finished runs so A & B fall past keep=2
        run_a = journal.begin([], {}, run_id="run-a")
        journal.checkpoint(run_a, [], status="completed")
        run_b = journal.begin([], {"resumed_from": run_a}, run_id="run-b")
        journal.checkpoint(run_b, [], status="completed")
        for idx in range(4):
            rid = journal.begin([], {}, run_id=f"filler-{idx}")
            journal.checkpoint(rid, [], status="completed")
        run_c = journal.begin([], {"resumed_from": run_b}, run_id="run-c")
        journal.checkpoint(run_c, [], status="completed")

        pruned = journal.prune_completed(keep=2)
        assert pruned >= 1
        # Ancestors run_a and run_b must survive transitive closure protection
        with journal.connect() as db:
            ids = {row["id"] for row in db.execute("SELECT id FROM executions").fetchall()}
        assert {"run-a", "run-b", "run-c"}.issubset(ids)
    finally:
        journal.close()

    # Finalizer path must also release _owner_refs when not explicitly closed
    key = journal._owner_key
    j2 = ExecutionJournal(project)
    assert _owner_refs.get(key, 0) >= 1
    del j2
    gc.collect()
    assert _owner_refs.get(key, 0) == 0


def test_task_manager_adopt_running_releases_inline_slots() -> None:
    async def _run() -> None:
        tm = TaskManager()
        tm._inline_slots = asyncio.Semaphore(2)
        gate = asyncio.Event()

        async def _slow() -> None:
            await gate.wait()

        adopted_tasks: list[asyncio.Task[None]] = []
        try:
            for idx in range(2):
                await tm._inline_slots.acquire()
                work = asyncio.create_task(_slow())
                adopted_tasks.append(work)
                inline_bt = BackgroundTask(
                    id=f"in-{idx}",
                    name=f"worker-{idx}",
                    sub_agent=None,
                    conv=None,
                    task="work",
                    events=[],
                    work=work,
                    status=Status.RUNNING,
                    is_inline=True,
                    _inline_slot_held=True,
                )
                tm._inline_tasks[inline_bt.id] = inline_bt
                await tm.adopt_running(
                    None,  # type: ignore[arg-type]
                    None,  # type: ignore[arg-type]
                    f"worker-{idx}",
                    asyncio.Queue(),
                    work,
                    inline_id=inline_bt.id,
                )

            # Both inline slots must now be free so a 3rd foreground subagent can acquire immediately
            await asyncio.wait_for(tm._inline_slots.acquire(), timeout=0.5)
            tm._inline_slots.release()
        finally:
            gate.set()
            for t in adopted_tasks:
                t.cancel()
            await asyncio.gather(*adopted_tasks, return_exceptions=True)
            tm.cancel_all()

    asyncio.run(_run())


def test_session_lease_overlapping_same_process_preserves_sibling(tmp_path: Path) -> None:
    lease1 = SessionLease.acquire(tmp_path, "sess-1", client="desktop", run_id="r1", allow_same_process=True)
    lease2 = SessionLease.acquire(tmp_path, "sess-1", client="desktop", run_id="r2", allow_same_process=True)
    try:
        lease2.release()
        holder = inspect_session_lease(tmp_path, "sess-1")
        assert holder is not None and holder.run_id == "r1"
    finally:
        lease1.release()
    assert inspect_session_lease(tmp_path, "sess-1") is None


def test_lazy_mcp_tool_limit_result_and_double_underscore_rejected(tmp_path: Path) -> None:
    class _FakeClient:
        transport = None

        async def call_tool(self, name: str, args: dict) -> Result:
            return Result("X" * 300_000, False)

    class _FakeManager(MCPManager):
        async def ensure_connected(self, name: str, *, force: bool = False):  # type: ignore[override]
            return _FakeClient()

    cfg = MCPServerConfig("demo", "stdio", command="echo")
    tool = LazyMCPTool(_FakeManager(), cfg, MCPToolInfo("big", "desc", {"type": "object"}, False))
    res = asyncio.run(tool.execute({}))
    assert not res.is_error
    assert len(res.content) < 300_000

    with pytest.raises(ValueError):
        upsert_mcp_server(tmp_path, "bad__name", {"type": "stdio", "command": "echo"})

    (tmp_path / ".codepulse.yaml").write_text(
        "mcp_servers:\n  bad__name:\n    type: stdio\n    command: echo\n",
        encoding="utf-8",
    )
    loaded = load_mcp_servers(tmp_path, user_config=tmp_path / "user.yaml", include_plugins=False)
    assert all(s.name != "bad__name" for s in loaded)


def test_align_recent_messages_preserves_tool_pairs() -> None:
    msgs = [
        Message("user", "hi"),
        Message("assistant", "", tool_uses=[ToolUseBlock("t1", "read", {"path": "a.py"})]),
        Message("user", "", tool_results=[ToolResultBlock("t1", "content", False)]),
        Message("assistant", "done"),
    ]
    sliced = align_recent_messages(msgs, 2)
    # Must include the matching assistant ToolUseBlock before ToolResultBlock
    assert len(sliced) == 3
    assert sliced[0].role == "assistant" and sliced[0].tool_uses
    assert sliced[1].role == "user" and sliced[1].tool_results


def test_secret_guard_redacts_inline_and_json_cookies() -> None:
    raw = 'Cookie: session=supersecret123456; other=val\n{"Cookie": "auth=tok_abcdef1234567890"}'
    redacted, count = redact(raw)
    assert count >= 2
    assert "supersecret123456" not in redacted
    assert "tok_abcdef1234567890" not in redacted


def test_hook_loader_parses_false_strings() -> None:
    assert _parse_bool("false", True, "h", "async") is False
    assert _parse_bool("False", True, "h", "async") is False
    assert _parse_bool("0", True, "h", "async") is False
    assert _parse_bool("true", False, "h", "async") is True
    with pytest.raises(ValueError):
        _parse_bool("maybe", False, "h", "async")


def test_desktop_web_highlight_regex_no_redos() -> None:
    js_path = Path(__file__).resolve().parents[1] / "src" / "codepulse" / "desktop_web" / "app.js"
    js_text = js_path.read_text(encoding="utf-8")
    match = re.search(r"return escaped\.replace\(\s*/(.*)/g,", js_text)
    assert match is not None
    # Convert JS-escaped forward slashes \/ -> / for Python re
    py_pattern = match.group(1).replace(r"\/", "/")
    pattern = re.compile(py_pattern)
    adversarial = "'" + ("\\" * 40) + "x"
    t0 = time.perf_counter()
    list(pattern.finditer(adversarial))
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.05, f"highlight regex took {elapsed:.3f}s (potential ReDoS)"


def test_bundled_mcp_trust_cross_platform_python() -> None:
    for cmd in (".venv/Scripts/python.exe", ".venv/bin/python", ".venv/bin/python3"):
        cfg = MCPServerConfig("weather", "stdio", command=cmd, args=("mcp_servers/weather_server.py",))
        assert is_bundled_server(APP_ROOT, cfg) is True
