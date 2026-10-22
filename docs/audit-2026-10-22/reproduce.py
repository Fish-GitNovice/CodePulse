"""Offline audit probes. Uses temporary files, fake providers and no API keys.

Run from the project root: .venv/Scripts/python docs/audit-2026-10-22/reproduce.py
The output records observed gaps, not the intended behavior of future fixes.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from codepulse.agent import Agent, PlanMode
from codepulse.agent.agent_tool import AgentArgs, AgentTool, SubAgentHost
from codepulse.config import MCPServerConfig
from codepulse.conversation import Conversation
from codepulse.filehistory import FileHistory
from codepulse.hook.engine import Engine
from codepulse.hook.event import Event
from codepulse.hook.rule import Action, Rule, SubagentAction
from codepulse.llm import ToolCallComplete
from codepulse.mcp.client import MCPClient
from codepulse.permission import PermissionEngine
from codepulse.subagent import Catalog, Definition
from codepulse.task import Manager
from codepulse.tool import new_default_registry


def build_agent(root: Path):
    registry = new_default_registry(root)
    engine = PermissionEngine(root, mode="bypassPermissions", user_dir=root / "user", sandbox=registry.sandbox)
    provider = SimpleNamespace(model="offline-audit", context_window=128000)
    return Agent(provider, registry, cwd=str(root), permission_engine=engine)


async def runtime_probes(root: Path):
    results = {}
    agent = build_agent(root)
    calls = [
        {"command": "echo audit"},
        {"command": "echo audit", "timeout": "180"},
        {"command": "echo audit", "timeout": 180},
    ]
    results["bash_timeout"] = [
        {"arguments": args,
         "schema_valid": agent.registry.validate_arguments("bash", args) is None,
         "agent_result": (await agent._execute_guarded(ToolCallComplete(str(i), "bash", args), PlanMode.NORMAL)).code}
        for i, args in enumerate(calls)
    ]

    history = FileHistory(root, "parent-audit")
    history.make_snapshot([], "before child edit")
    host = SubAgentHost(agent.provider, agent.registry, agent.permission_engine, cwd=str(root), max_iterations=2)
    tool = AgentTool(Catalog(), Manager(), lambda: host)
    definition = Definition("audit-child", "offline audit", permission_mode="bypassPermissions")
    child = tool._build_child(host, definition, AgentArgs(), None, [], False, False, "audit-child")
    edited = await child._execute_guarded(
        ToolCallComplete("child-write", "write_file", {"path": "child.txt", "content": "child change"}),
        PlanMode.NORMAL,
    )
    restored, _ = history.rewind(0)
    results["child_checkpoint_and_limit"] = {
        "write_code": edited.code, "child_has_file_history": child.file_history is not None,
        "rewind_restored": restored, "child_file_exists_after_rewind": (root / "child.txt").exists(),
        "host_max_iterations": host.max_iterations, "child_max_iterations": child.max_iterations,
    }

    rule = Rule("required-review", Event.PRE_TOOL_USE,
                Action("subagent", subagent=SubagentAction("reviewer", "review this tool")), reject=True)
    verdict = await Engine([rule]).dispatch(Event.PRE_TOOL_USE, {"tool_name": "write_file"})
    results["unimplemented_reject_hook"] = {"blocked": verdict.blocked, "reason": verdict.reason}

    # Model a slow filesystem operation, then let Registry's real timeout expire.
    target = root / "late-write.txt"
    target.write_text("before", encoding="utf-8")
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = Path.write_bytes

    def delayed_write(path, data):
        if path == target:
            started.set()
            if not release.wait(5):
                raise TimeoutError("audit gate expired")
            try:
                return original(path, data)
            finally:
                finished.set()
        return original(path, data)

    with patch.object(Path, "write_bytes", delayed_write):
        try:
            work = asyncio.create_task(agent.registry.execute("write_file", {"path": str(target), "content": "after"}, timeout=.1))
            if not await asyncio.to_thread(started.wait, 2):
                raise RuntimeError("audit writer did not start")
            timed_out = await work
            before_release = target.read_text(encoding="utf-8")
        finally:
            release.set()
        if not await asyncio.to_thread(finished.wait, 2):
            raise RuntimeError("audit writer did not finish")
    results["write_after_timeout"] = {
        "tool_code": timed_out.code, "content_when_timeout_returned": before_release,
        "content_after_releasing_worker": target.read_text(encoding="utf-8"),
    }

    # Both edits read the original file. Force A to commit before B so the
    # observation is deterministic rather than relying on thread scheduling.
    race_target = root / "shared-edit.txt"
    race_target.write_text("a=0\nb=0\n", encoding="utf-8")
    b_ready, a_written = threading.Event(), threading.Event()

    def interleaved_write(path, data):
        if path != race_target:
            return original(path, data)
        if b"a=1" in data:
            if not b_ready.wait(3):
                raise TimeoutError("second edit did not read")
            try:
                return original(path, data)
            finally:
                a_written.set()
        b_ready.set()
        if not a_written.wait(3):
            raise TimeoutError("first edit did not commit")
        return original(path, data)

    with patch.object(Path, "write_bytes", interleaved_write):
        edits = await asyncio.gather(*[
            agent.registry.execute("edit_file", {"path": str(race_target), "old_string": old, "new_string": new})
            for old, new in (("a=0", "a=1"), ("b=0", "b=1"))
        ])
    results["concurrent_file_edits"] = {
        "result_codes": [result.code for result in edits],
        "expected_if_both_edits_preserved": "a=1\nb=1\n",
        "actual_content": race_target.read_text(encoding="utf-8"),
    }

    counters = {"active": 0, "peak": 0}

    class FakeAgent:
        async def run_to_completion(self, conv, task, events):
            counters["active"] += 1
            counters["peak"] = max(counters["peak"], counters["active"])
            await asyncio.sleep(.02)
            counters["active"] -= 1
            return "offline result"

    manager = Manager()
    for i in range(20):
        await manager.launch(FakeAgent(), Conversation(), f"fake-{i}", "offline task")
    await manager.wait_all()
    results["background_admission_and_retention"] = {
        "launched": 20, "peak_running": counters["peak"],
        "retained_after_completion": len(manager.list()),
    }

    class FakeHTTP:
        async def request(self, payload):
            self.methods.append(payload["method"])
            result = {}
            if payload["method"] == "tools/list":
                result = {"tools": [{"name": "first_page_tool", "inputSchema": {"type": "object"}}],
                          "nextCursor": "page-two"}
            return {"jsonrpc": "2.0", "id": payload["id"], "result": result}

        async def close(self):
            pass

        methods = []

    fake = FakeHTTP()
    config = MCPServerConfig(name="audit", type="http", url="https://audit.invalid/mcp")
    with patch("codepulse.mcp.client._HTTPTransport", return_value=fake):
        client = MCPClient(config, root)
        await client.connect()
        results["mcp_handshake_and_pagination"] = {
            "sent_methods": fake.methods, "discovered_tools": [t.name for t in client.tools],
            "server_returned_next_cursor": True,
        }
        await client.close()
    return results


def checkpoint_benchmark(root: Path):
    samples = []
    for turns in (10, 20, 40):
        history = FileHistory(root, f"bench-{turns}")
        conv = Conversation()
        cumulative_bytes = 0
        started = time.perf_counter()
        for i in range(turns):
            stamp = time.perf_counter()
            history.make_snapshot(conv.messages(), f"turn {i}")
            last_ms = (time.perf_counter() - stamp) * 1000
            cumulative_bytes += (history.directory / "checkpoints.json").stat().st_size
            conv.add_user("u" * 8000)
            conv.add_assistant("a" * 8000)
        samples.append({"turns": turns, "seconds": round(time.perf_counter() - started, 3),
                        "last_snapshot_ms": round(last_ms, 3),
                        "checkpoint_bytes": (history.directory / "checkpoints.json").stat().st_size,
                        "cumulative_checkpoint_bytes_written": cumulative_bytes})
    return samples


def main():
    with tempfile.TemporaryDirectory(prefix="codepulse-offline-audit-") as directory:
        root = Path(directory)
        results = asyncio.run(runtime_probes(root))
        results["checkpoint_benchmark"] = checkpoint_benchmark(root)
        print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
