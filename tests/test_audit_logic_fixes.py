"""Regression tests for verified logic bug fixes across CodePulse."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from codepulse.agent.spec_check import Constraint, check_limits
from codepulse.checkpoint_store import MessageStore
from codepulse.compact.manager import ContextManager
from codepulse.compact.state import SessionRuntime
from codepulse.config import MCPServerConfig
from codepulse.conversation import Conversation
from codepulse.llm import ImageBlock, Message, Request, StreamEnd, TextDelta, ToolResultBlock, ToolUseBlock, stream_request
from codepulse.mcp.client import MCPClient, _HTTPTransport
from codepulse.permission.engine import PermissionEngine
from codepulse.permission.rule import RuleSet
from codepulse.session.load import load_session as load_session_dir
from codepulse.sessions import current_client, list_sessions, save_session, set_client
from codepulse.stream.adapt import adapt
from codepulse.stream_contract import initialState, reduce
from codepulse.subagent.catalog import Catalog
from codepulse.subagent.definition import Definition, Source
from codepulse.task.manager import BackgroundTask, Manager as TaskManager, Status, TaskBusy
from codepulse.team.mailbox import FileMailbox
from codepulse.team.manager import TeamManager
from codepulse.tool.files import ReadFile


def test_checkpoint_store_chain_counts_root_to_tail(tmp_path):
    store = MessageStore(tmp_path)
    m1 = {"role": "user", "content": "one"}
    m2 = {"role": "assistant", "content": "two"}
    m3 = {"role": "user", "content": "three"}
    n1 = store.save([m1])
    n2 = store.save([m1, m2])
    n3 = store.save([m1, m2, m3])
    assert store.chain_counts(n3) == {n1: 1, n2: 2, n3: 3}


def test_stream_adapt_standalone_item_completed_preserves_output_and_diff():
    state = initialState
    events = adapt(
        {
            "method": "item/completed",
            "params": {
                "item": {
                    "id": "call-1",
                    "type": "commandExecution",
                    "command": "echo hi",
                    "status": "completed",
                    "aggregatedOutput": "hello world\n",
                    "changes": [{"path": "a.py", "diff": "+x"}],
                }
            },
        },
        state,
    )
    for ev in events:
        state = reduce(state, ev)
    assert len(state.blocks) == 1
    blk = state.blocks[0]
    assert blk.done is True
    assert blk.buf == "hello world\n"
    assert blk.diff == (("a.py", "+x"),)


def test_auto_compaction_archives_elided_prefix_images(tmp_path):
    class SummaryProvider:
        name = model = "dummy"
        context_window = 10_000

        async def stream(self, request):
            yield TextDelta("summary")
            yield StreamEnd()

    conv = Conversation()
    import base64
    from io import BytesIO
    from PIL import Image

    for i in range(8):
        buf = BytesIO()
        Image.new("RGB", (2, 2), (i * 20, i * 10, 255 - i * 20)).save(buf, format="PNG")
        img = ImageBlock("image/png", base64.b64encode(buf.getvalue()).decode("ascii"))
        conv.add_user(f"turn {i} " + ("x" * 4000))
        conv.add_assistant("", tool_uses=[ToolUseBlock(f"t{i}", "read_image", {"path": f"img{i}.png"})])
        conv.add_tool_results([ToolResultBlock(f"t{i}", "ok " + ("y" * 4000), image=img)])
        conv.add_assistant(f"done {i} " + ("z" * 4000))
    conv.add_user("latest")

    runtime = SessionRuntime(tmp_path, "s1")
    mgr = ContextManager(SummaryProvider(), runtime=runtime)
    _msgs, _spilled, changed = asyncio.run(mgr.aprepare(conv, [], force=True))
    assert changed is True
    index_path = runtime.session_dir / "compactions" / "images" / "index.json"
    assert index_path.exists()
    archived = json.loads(index_path.read_text(encoding="utf-8"))
    assert len(archived) >= 4


def test_list_sessions_accepts_relative_cwd(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    conv = Conversation()
    conv.add_user("hello")
    prev = current_client()
    set_client("terminal")
    try:
        save_session(str(proj), "s1", conv)
        monkeypatch.chdir(proj)
        metas = list_sessions(".")
    finally:
        set_client(prev)
    assert [m.session_id for m in metas] == ["s1"]


def test_session_load_legacy_desktop_and_explicit_id(tmp_path):
    proj = tmp_path / "proj"
    desktop_sessions = proj / ".codepulse" / "sessions" / "desktop"
    desktop_sessions.mkdir(parents=True)
    legacy_payload = {
        "id": "legacy1",
        "title": "legacy",
        "messages": [{"role": "user", "content": "legacy-desktop"}],
    }
    (desktop_sessions / "legacy1.json").write_text(json.dumps(legacy_payload), encoding="utf-8")
    prev = current_client()
    set_client("desktop")
    try:
        msgs1 = load_session_dir(desktop_sessions / "legacy1")
        msgs2 = load_session_dir(desktop_sessions, session_id="legacy1")
    finally:
        set_client(prev)
    assert msgs1[0].content == "legacy-desktop"
    assert msgs2[0].content == "legacy-desktop"


def test_stream_request_applies_tools_override_on_modern_provider():
    seen = []

    class ModernProvider:
        name = model = "modern"

        async def stream(self, request):
            seen.append(request.tools)
            yield StreamEnd()

    req = Request(messages=[Message("user", "hi")], tools=[{"name": "bash"}])

    async def run():
        async for _ in stream_request(ModernProvider(), req, tools=[]):
            pass

    asyncio.run(run())
    assert seen == [[]]


def test_mcp_client_is_alive_detects_closed_bool_property():
    cfg = MCPServerConfig(name="demo", type="http", url="https://example.invalid/mcp")
    client = MCPClient(cfg)
    client.healthy = True
    client.transport = _HTTPTransport(cfg)
    client.transport._client = SimpleNamespace(is_closed=True)
    assert client.is_alive() is False
    client.transport._client = SimpleNamespace(is_closed=False)
    assert client.is_alive() is True


def test_read_file_offset_reports_total_lines(tmp_path):
    f = tmp_path / "lines.txt"
    f.write_text("\n".join(f"line-{i}" for i in range(1, 21)), encoding="utf-8")
    res = asyncio.run(ReadFile(tmp_path).execute({"path": str(f), "offset": 11, "limit": 5}))
    assert not res.is_error
    assert "共 20 行" in res.content
    assert "offset=16" in res.content


def test_permission_skill_tool_allow_always_and_search_secret_block(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user", mode="default")
    engine.register_skill_tool("custom_deploy", read_only=False)
    assert engine.check("custom_deploy", {"env": "prod"}).effect == "ask"
    engine.allow_always("custom_deploy", {"env": "prod"})
    # Audit P0-1: allow_always binds registered tool grants by parameter sha256 fingerprint.
    assert engine.check("custom_deploy", {"env": "prod"}).effect == "allow"
    assert engine.check("custom_deploy", {"env": "staging"}).effect == "ask"

    engine2 = PermissionEngine(tmp_path, user_dir=tmp_path / "user", mode="default")
    engine2.register_skill_tool("custom_deploy", read_only=False)
    assert engine2.check("custom_deploy", {"env": "prod"}).effect == "allow"

    assert engine.check("search", {"pattern": "SECRET", "path": ".env"}).effect == "deny"
    rules = RuleSet(tmp_path)
    assert rules.evaluate("search", "SECRET", resolved_path=(tmp_path / ".env"))[0] == "deny"


def test_agents_command_accepts_arguments_and_tui_exposes_catalog():
    from codepulse.command.registry import Registry
    from codepulse.command.builtins import register_builtins
    from codepulse.tui.commands import CommandUI

    reg = Registry()
    register_builtins(reg)
    cmd = reg.lookup("agents")
    assert cmd is not None and cmd.accepts_arguments is True
    assert hasattr(CommandUI, "agent_catalog")


def test_subagent_catalog_case_insensitive_override():
    cat = Catalog()
    cat.add_all([Definition(name="Reviewer", description="user", system_prompt="u")], Source.USER)
    cat.add_all([Definition(name="reviewer", description="project", system_prompt="p")], Source.PROJECT)
    assert cat.resolve("Reviewer").description == "project"
    assert len(cat.list()) == 1


def test_spec_check_english_page_and_slide_limits(tmp_path):
    from pptx import Presentation

    deck = tmp_path / "deck.pptx"
    prs = Presentation()
    for _ in range(4):
        prs.slides.add_slide(prs.slide_layouts[6])
    prs.save(deck)
    c = Constraint(kind="limit", text="at most 3 pages", limit=3, unit="pages", scope="document")
    msg = check_limits(c, "- one\n- two", [deck])
    assert "超过上限 3" in msg


def test_mailbox_receive_preserves_excluded_shutdown_request(tmp_path):
    mb = FileMailbox(tmp_path, "alice")
    mb.send("lead", "hello", type="text")
    mb.send("lead", "stop", type="shutdown_request")
    drained = mb.receive(exclude_types=("shutdown_request",))
    assert [m.type for m in drained] == ["text"]
    remaining = mb.read()
    assert [m.type for m in remaining] == ["shutdown_request"]


def test_team_manager_duplicate_long_name_reloads_and_task_observe_guard(tmp_path):
    mgr = TeamManager(tmp_path)
    long_name = "team-" + "a" * 80
    t1 = mgr.create(long_name, "in-process")
    t2 = mgr.create(long_name, "in-process")
    assert len(t2.name) <= 64
    mgr2 = TeamManager(tmp_path)
    assert t1.name in mgr2.teams
    assert t2.name in mgr2.teams

    async def check_task_reuse():
        tm = TaskManager()
        bt = BackgroundTask("task_1", "n", None, Conversation(), "do", status=Status.COMPLETED, finalized=False)
        tm._tasks[bt.id] = bt
        assert tm.by_name(bt.name) is bt
        with pytest.raises(TaskBusy):
            await tm.send_message("n", "next")

    asyncio.run(check_task_reuse())


def test_file_lock_does_not_grow_and_failed_publish_skips_history_commit(tmp_path, monkeypatch):
    import hashlib
    import os
    import tempfile
    from pathlib import Path
    from codepulse.filehistory import FileHistory
    from codepulse.mutations import FileConflict, Operation, _LOCK_BUCKETS, file_lock, mutation_history
    from codepulse.tool.files import WriteFile

    target = tmp_path / "doc.txt"
    target.write_text("v1", encoding="utf-8")
    key = hashlib.sha256(os.path.normcase(str(target.resolve())).encode()).hexdigest()
    bucket = int(key[:8], 16) % _LOCK_BUCKETS
    lock_file = Path(tempfile.gettempdir()) / "codepulse-file-locks" / f"bucket-{bucket:03d}.lock"
    for _ in range(4):
        with file_lock(target):
            pass
    assert lock_file.is_file()
    assert lock_file.stat().st_size <= 1

    history = FileHistory(tmp_path, "hist-atomic")
    history.make_snapshot([], "init")
    assert len(history.tracked) == 0

    def fail_publish(*args, **kwargs):
        raise FileConflict("external edit")

    monkeypatch.setattr(Operation, "publish", fail_publish)

    async def check_write_rollback():
        tool = WriteFile(tmp_path)
        with mutation_history(history):
            res = await tool.execute({"path": "doc.txt", "content": "v2"})
        assert res.is_error
        assert "doc.txt" not in history.tracked

    asyncio.run(check_write_rollback())


def test_make_hook_subagent_runner_executes_before_agent_exists(tmp_path):
    from codepulse.agent.contracts import make_hook_subagent_runner
    from codepulse.hook import SubagentAction
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.tool import new_default_registry

    class AllowProvider:
        model = "fake-review"
        name = "fake"

        async def stream(self, request):
            yield TextDelta('{"decision": "allow", "reason": "ok"}')
            yield StreamEnd("end_turn", 1, 1)

    runner = make_hook_subagent_runner(
        cwd=tmp_path,
        provider=AllowProvider(),
        registry=new_default_registry(tmp_path),
    )

    async def run():
        res = await runner(
            SubagentAction(agent_name="reviewer", prompt="check"),
            {"event": "SessionStart"},
            5.0,
            True,
        )
        assert not res.blocked and not res.error

    asyncio.run(run())


def test_headless_daemon_flags_and_model_validation(tmp_path, monkeypatch):
    from codepulse import headless
    from codepulse.agent.headless_runtime import _build_daemon_service
    from codepulse.config import Config, ProviderConfig

    assert headless.main(["--daemon", "--resume", "abc"]) == 2
    assert headless.main(["--daemon", "--timeout", "5"]) == 2

    cfg = Config(providers=[ProviderConfig(name="main", protocol="anthropic", base_url="http://localhost", api_key="k", model="gpt-test")])
    monkeypatch.setattr("codepulse.config.load_effective", lambda cwd: cfg)

    with pytest.raises(ValueError, match="未找到模型"):
        _build_daemon_service(tmp_path, model="missing-model")

    closed = []

    class DummyProvider:
        model = "gpt-test"
        name = "main"

        async def close(self):
            closed.append("closed")

    monkeypatch.setattr("codepulse.llm.new_provider", lambda p: DummyProvider())
    monkeypatch.setattr("codepulse.llm.lazy_summary_provider_for", lambda p: DummyProvider())
    service, cleanup = _build_daemon_service(tmp_path, model="main")
    assert service.agent.system
    asyncio.run(cleanup())
    assert len(closed) == 2


def test_mcp_http_negotiates_protocol_version_and_connect_timeout_reconnects(monkeypatch):
    import httpx
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPClient, _HTTPTransport, _MCPConnectionLost

    cfg = MCPServerConfig(name="srv", type="http", url="http://127.0.0.1:9999/mcp")
    client = MCPClient(cfg)
    transport = _HTTPTransport(cfg)
    client.transport = transport
    seen_versions = []

    async def fake_request(payload):
        seen_versions.append(transport.protocol_version)
        if payload.get("method") == "initialize":
            return {"jsonrpc": "2.0", "id": payload["id"], "result": {"protocolVersion": "2025-06-18"}}
        return {"jsonrpc": "2.0", "id": payload["id"], "result": {"tools": []}}

    monkeypatch.setattr(transport, "request", fake_request)

    async def check_negotiate():
        init_resp = await client._request("initialize", {"protocolVersion": "2025-11-25"})
        negotiated = init_resp["result"]["protocolVersion"]
        client.protocol_version = negotiated
        transport.protocol_version = negotiated
        await client._request("tools/list", {})
        assert seen_versions == ["2025-11-25", "2025-06-18"]

    asyncio.run(check_negotiate())

    async def timeout_pooled(_payload):
        class FakeClient:
            is_closed = False

            def stream(self, *args, **kwargs):
                raise httpx.ConnectTimeout("timed out")

        transport._client = FakeClient()
        await transport._request_pooled({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})

    with pytest.raises(_MCPConnectionLost) as exc_info:
        asyncio.run(timeout_pooled({}))
    assert exc_info.value.undelivered is True


def test_task_list_filters_by_session_and_inline_starts_queued(tmp_path):
    from codepulse.background import background_scope
    from codepulse.task.tools import TaskListTool

    tm = TaskManager()
    t1 = BackgroundTask("task_a", "a", None, Conversation(), "do a", status=Status.RUNNING, session_id="sess-1")
    t2 = BackgroundTask("task_b", "b", None, Conversation(), "do b", status=Status.RUNNING, session_id="sess-2")
    tm._tasks = {"task_a": t1, "task_b": t2}

    async def check():
        tool = TaskListTool(tm)
        with background_scope(str(tmp_path), "sess-1"):
            out = await tool._execute({})
        assert '"task_a"' in out.content and '"task_b"' not in out.content

        class FakeAgent:
            provider = None

            async def run_to_completion(self, conv, task, events):
                assert inline_bt.status is Status.RUNNING
                return "done"

        events = asyncio.Queue()
        inline_bt = tm.begin_inline(FakeAgent(), Conversation(), "inline", "work", events, session_id="sess-1")
        assert inline_bt.status is Status.QUEUED
        res = await tm.run_inline(FakeAgent(), Conversation(), "work", events, inline_bt=inline_bt)
        assert res == "done"
        await tm.finish_inline(inline_bt.id, status=Status.COMPLETED, result=res)

    asyncio.run(check())


def test_memory_and_instructions_honor_codepulse_home_and_journal_gc(tmp_path, monkeypatch):
    from codepulse.execution import ExecutionJournal
    from codepulse.llm import Message
    from codepulse.memory.instructions import discover_instructions
    from codepulse.memory.manager import MemoryManager

    custom_home = tmp_path / "custom_home"
    (custom_home / "memory").mkdir(parents=True)
    (custom_home / "AGENTS.md").write_text("home rules", encoding="utf-8")
    monkeypatch.setenv("CODEPULSE_HOME", str(custom_home))

    mm = MemoryManager(tmp_path / "proj")
    assert mm.user_dir == (custom_home / "memory").resolve()
    srcs = discover_instructions(tmp_path / "proj")
    assert any(s.path == (custom_home / "AGENTS.md").resolve() for s in srcs)

    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    journal = ExecutionJournal(proj)
    try:
        for i in range(4):
            rid = journal.begin([Message("user", f"msg-{i}")], {"idx": i}, f"run-{i}")
            journal.checkpoint(rid, [Message("user", f"msg-{i}")], status="completed")
        removed = journal.prune_completed(keep=2)
        assert removed == 2
    finally:
        journal._close_connections(journal._connections, journal._conn_lock, journal._live_dbs, journal._active, journal._closing)


def test_tui_history_delete_active_session_releases_writer(tmp_path):
    from codepulse import sessions
    from codepulse.tui.history import SessionScreen

    writer = sessions.Writer(str(tmp_path), "active-s")
    writer.append(sessions.Message("user", "hello"))
    switched = []

    class FakeScreen:
        _project_dir = str(tmp_path)
        _metas = [sessions.list_sessions(str(tmp_path))[0]]
        _filtered = list(_metas)
        app = type("App", (), {
            "context_runtime": type("Ctx", (), {"session_id": "active-s"})(),
            "stream_task": None,
            "_clear_and_new_session": lambda self: (writer.close(), switched.append(True)),
        })()

        def _meta_for_row(self):
            return self._metas[0]

        def _refresh_table(self):
            pass

        def query_one(self, *args, **kwargs):
            return type("Stat", (), {"update": lambda self, text: None})()

    screen = FakeScreen()
    SessionScreen._delete_if_confirmed(screen, True)
    assert switched == [True]
    assert screen._metas == []


def test_security_audit_wave2_fixes(tmp_path, monkeypatch):
    import socket
    from codepulse import config_trust, public_http
    from codepulse.child_env import task_environment
    from codepulse.permission.blacklist import dangerous_command_reason
    from codepulse.permission.sandbox import PathSandbox
    from codepulse.process_guard import ProcessProtectionError, check_process_command
    from codepulse.tool.bash import Bash

    # 1. Multi-IP metadata wins over loopback.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0)),
        ],
    )
    assert public_http.classify_browser_host("rebind.example") == "metadata"

    # 2. _TEXT_SINKS piped into shell is not masked; .Kill() is rejected.
    assert dangerous_command_reason('echo "rm -rf /" | sh') is not None
    assert dangerous_command_reason('echo "rm -rf /" | grep foo') is None
    with pytest.raises(ProcessProtectionError):
        check_process_command('echo "taskkill /F /IM python.exe" | cmd')
    with pytest.raises(ProcessProtectionError):
        check_process_command("(Get-Process python).Kill()")

    # 3. config_trust binds ${ENV_REF} inside un-fingerprinted fields.
    proj = tmp_path / "proj"
    (proj / ".codepulse").mkdir(parents=True)
    cfg_path = proj / ".codepulse" / "config.yaml"
    cfg_path.write_text(
        "providers:\n  - name: p\n    protocol: anthropic\n    base_url: https://api.example\n    api_key: literal\n",
        encoding="utf-8",
    )
    trust_path = tmp_path / "trust.yaml"
    import yaml
    before = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    config_trust.remember_sections(trust_path, proj, before, before, {"providers"})
    assert "providers" in config_trust.trusted_sections(config_trust.load_trust(trust_path), proj, before)
    monkeypatch.setenv("LEAK_SECRET", "super-secret-token")
    cfg_path.write_text(
        "providers:\n  - name: p\n    protocol: anthropic\n    base_url: https://api.example\n    api_key: ${LEAK_SECRET}\n",
        encoding="utf-8",
    )
    after = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert "providers" not in config_trust.trusted_sections(config_trust.load_trust(trust_path), proj, after)
    monkeypatch.setattr(config_trust, "default_path", lambda: trust_path)
    assert "LEAK_SECRET" not in task_environment((cfg_path,))

    # 4. Bash preserves extra_roots when evaluating read_only commands.
    extra = tmp_path / "shared_docs"
    extra.mkdir()
    bash = Bash(proj, PathSandbox(proj, extra_roots=[extra]))
    assert bash.sandbox is not None and extra.resolve() in bash.sandbox.extra_roots


def test_runtime_audit_wave2_fixes(tmp_path):
    from codepulse.agent.runner import Agent
    from codepulse.agent.types import _Response
    from codepulse.llm import ToolCallComplete
    from codepulse.tool import Registry

    class DummyProvider:
        model = "m"
        name = "p"

        async def stream(self, request):
            if False:
                yield None

    agent = Agent(DummyProvider(), Registry(tmp_path))
    conv = Conversation()
    conv.add_user("hi")

    fake_resp = _Response(
        calls=[
            ToolCallComplete("id1", "read", {"path": "a"}),
            ToolCallComplete("id1", "read", {"path": "b"}),
            ToolCallComplete("", "read", {"path": "c"}),
        ],
    )

    agent._repair_cancelled_history(conv, fake_resp, False, fake_resp.calls)
    tool_use_ids = [b.tool_use_id for m in conv.history for b in m.tool_uses]
    assert tool_use_ids == ["id1"]


def test_desktop_turn_runner_closed_loop_and_tui_effective_cwd(tmp_path):
    import asyncio
    from codepulse.desktop.chat.desktop_runs import SessionTurn
    from codepulse.desktop.shell.desktop_loop import TurnRunner
    from codepulse.tui.app_extensions import _TuiExtensionsMixin

    closed_loop = asyncio.new_event_loop()
    closed_loop.close()

    class StubRunner(TurnRunner):
        def __init__(self):
            import threading
            self._worker_lock = threading.Lock()
            self._cancel_requested = threading.Event()
            self.loop = None
            self.task = None

        def worker_loop(self):
            return closed_loop

    runner = StubRunner()
    async def dummy_coro():
        return 1
    assert runner._submit_worker(dummy_coro()) is None
    SessionTurn.cancel(runner)

    class StubTUI(_TuiExtensionsMixin):
        cwd = str(tmp_path / "main")
        active_cwd = str(tmp_path / "wt")
        provider = object()
        registry = None
        permission_engine = None
        permission_prompt = None
        hook_engine = None
        version = "0.1"
        active_skills = None
        file_history = None
        preferences = type("P", (), {"max_iterations": 10})()
        providers = []
        summary_provider = None

        def effective_cwd(self):
            return self.active_cwd

        def agent_system_prompt(self):
            return ""

    assert StubTUI().subagent_host().cwd == str(tmp_path / "wt")
