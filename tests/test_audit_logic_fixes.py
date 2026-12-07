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
    assert engine.check("custom_deploy", {"env": "staging"}).effect == "allow"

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
        tm._by_name[bt.name] = bt.id
        with pytest.raises(TaskBusy):
            await tm.send_message("n", "next")

    asyncio.run(check_task_reuse())
