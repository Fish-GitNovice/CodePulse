"""Tests for Phase 4 (P2-1): approval audit columns, reuse events, migration, and recovery."""
from __future__ import annotations

import asyncio
import json
import sqlite3

from codepulse.agent import AgentOptions
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from test_backend_chain import Provider, agent_for


def test_steps_record_allow_always_deny_and_expired(tmp_path):
    answers = iter(["allow_always", "deny"])

    async def prompt(_req):
        ans = next(answers, None)
        if ans is None:
            await asyncio.sleep(5)
            return "allow_once"
        return ans

    provider = Provider([
        [
            ToolCallComplete("c1", "write", {"path": "one.txt", "content": "1"}),
            ToolCallComplete("c2", "write", {"path": "two.txt", "content": "2"}),
            ToolCallComplete("c3", "write", {"path": "three.txt", "content": "3"}),
            StreamEnd("tool_calls"),
        ],
        [TextDelta("done"), StreamEnd()],
    ])
    agent = agent_for(
        tmp_path,
        provider,
        permission_prompt=prompt,
        options=AgentOptions(approval_ttl_seconds=0.05),
    )
    agent.permission_engine.set_mode("default")
    journal = ExecutionJournal(tmp_path)
    agent.execution_journal = journal
    conv = Conversation()
    conv.add_user("do three writes")

    async def run():
        return [ev async for ev in agent.run(conv)]

    asyncio.run(asyncio.wait_for(run(), 5))
    run_data = journal.get(agent.execution_id)
    steps = {step["tool_id"]: step for step in run_data["steps"]}
    assert steps["c1"]["approval"] == "allow_always"
    assert steps["c2"]["approval"] == "deny" and steps["c2"]["status"] == "denied"
    assert steps["c3"]["approval"] == "expired" and steps["c3"]["status"] == "denied"
    assert steps["c1"]["approved_at"] <= steps["c2"]["approved_at"] <= steps["c3"]["approved_at"]
    assert (tmp_path / "one.txt").exists()
    assert not (tmp_path / "two.txt").exists()
    assert not (tmp_path / "three.txt").exists()

    # Recovery must not be blocked by denied or expired rows.
    with journal.connect() as db:
        db.execute("UPDATE executions SET status='interrupted' WHERE id=?", (agent.execution_id,))
    restored_conv, _ = journal.restore(agent.execution_id)
    assert restored_conv.history

    records = [json.loads(line) for line in agent._trace.path.read_text(encoding="utf-8").splitlines()]
    approvals = [r for r in records if r["event"] == "tool_approval" and r.get("decision")]
    assert any(r["decision"] == "allow_always" and r.get("code") for r in approvals)
    assert any(r["decision"] == "deny" and r.get("code") for r in approvals)
    assert any(r["decision"] == "expired" and r.get("code") for r in approvals)
    journal.close()


def test_parallel_lock_reuse_records_session_and_reuse_rows(tmp_path):
    prompts = []

    async def prompt(req):
        prompts.append(req)
        await asyncio.sleep(0.02)
        return "allow_session"

    provider = Provider([
        [
            ToolCallComplete("m1", "mcp__test__read", {"q": "same"}),
            ToolCallComplete("m2", "mcp__test__read", {"q": "same"}),
            StreamEnd("tool_calls"),
        ],
        [TextDelta("done"), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider, permission_prompt=prompt)
    from codepulse.tool.base import Result

    class DummyMCP:
        name = "mcp__test__read"
        description = "dummy"
        read_only = True
        requires_permission = True
        parameters = {"type": "object", "properties": {"q": {"type": "string"}}}

        async def execute(self, args):
            return Result(f"ok:{args['q']}")

    agent.registry.register(DummyMCP())
    agent.permission_engine.register_external_tool("mcp__test__read", read_only=True)
    agent.permission_engine.set_mode("default")
    journal = ExecutionJournal(tmp_path)
    agent.execution_journal = journal
    conv = Conversation()
    conv.add_user("call twice")

    async def run():
        return [ev async for ev in agent.run(conv)]

    asyncio.run(asyncio.wait_for(run(), 5))
    assert len(prompts) == 1
    steps = {step["tool_id"]: step for step in journal.get(agent.execution_id)["steps"]}
    assert steps["m1"]["approval"] == "allow_session"
    assert steps["m2"]["approval"] == "reuse"
    assert steps["m2"]["approval_code"] == "lock_reuse"

    records = [json.loads(line) for line in agent._trace.path.read_text(encoding="utf-8").splitlines()]
    reuse_events = [r for r in records if r["event"] == "tool_approval" and r["status"] == "reuse"]
    assert reuse_events and reuse_events[0]["code"] == "lock_reuse"
    journal.close()


def test_legacy_sqlite_database_migrates_with_null_approval_columns(tmp_path):
    db_dir = tmp_path / ".codepulse"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "executions.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE executions (
            id TEXT PRIMARY KEY, project TEXT NOT NULL, status TEXT NOT NULL,
            messages TEXT NOT NULL, policy TEXT NOT NULL, report TEXT NOT NULL,
            updated TEXT NOT NULL
        );
        CREATE TABLE steps (
            run_id TEXT NOT NULL, tool_id TEXT NOT NULL, name TEXT NOT NULL,
            fingerprint TEXT NOT NULL, read_only INTEGER NOT NULL,
            status TEXT NOT NULL, result TEXT, updated TEXT NOT NULL,
            PRIMARY KEY(run_id, tool_id)
        );
        INSERT INTO executions VALUES ('old', 'p', 'completed', '[]', '{}', '{}', '2026-01-01');
        INSERT INTO steps VALUES ('old', 't1', 'read', 'fp', 1, 'completed', NULL, '2026-01-01');
    """)
    conn.commit()
    conn.close()

    journal = ExecutionJournal(tmp_path)
    with journal.connect() as db:
        row = dict(db.execute("SELECT * FROM steps WHERE run_id='old' AND tool_id='t1'").fetchone())
    assert row["approval"] is None
    assert row["approval_code"] is None
    assert row["approved_at"] is None
    journal.close()
