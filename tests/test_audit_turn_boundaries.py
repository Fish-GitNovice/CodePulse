"""Regression checks for end-of-turn steering, paging and retry accounting."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from codepulse.agent.repair_guard import RepairGuard
from codepulse.compact import ContextCompactionError, ContextManager, new_session_runtime
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete
from codepulse.llm.errors import UpstreamError
from codepulse.tool.files import ReadFile
from codepulse.tool.search_cache import FileListCache
from codepulse.tool import Result
from codepulse.verification import CompletionTracker
from test_backend_chain import Provider, agent_for
from test_context_management import ScriptProvider, SUMMARY


@pytest.mark.parametrize("separator", ["\r", "\x0b", "\u2028", "\u2029", "\u0085"])
def test_read_pagination_follows_physical_lines(tmp_path, separator):
    (tmp_path / "input.txt").write_bytes(f"a{separator}b\r\n第二行\n第三行".encode())
    tool = ReadFile(tmp_path)
    first = asyncio.run(tool.execute({"path": "input.txt", "limit": 1}))
    second = asyncio.run(tool.execute({"path": "input.txt", "offset": 2, "limit": 1}))
    assert f"a{separator}b" in first.content and "offset=2" in first.content
    assert "第二行" in second.content and "offset=3" in second.content


@pytest.mark.parametrize("marker", ["gitdir", "commondir"])
def test_cache_skips_remote_git_metadata_before_resolution(tmp_path, monkeypatch, marker):
    path = tmp_path / ".git"
    if marker == "commondir":
        path.mkdir()
        path = path / marker
    path.write_text(("gitdir: " if marker == "gitdir" else "") + "//invalid.example/place", encoding="utf-8")
    resolve = Path.resolve

    def local_only(dest, *args, **kwargs):
        assert "invalid.example" not in str(dest)
        return resolve(dest, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", local_only)
    assert FileListCache()._watch(tmp_path, {".git"}) is None


def upstream(delay):
    error = UpstreamError("busy")
    cause = RuntimeError()
    cause.response = SimpleNamespace(headers={"retry-after": str(delay)})
    error.__cause__ = cause
    return error


def test_summary_upstream_delay_is_a_lower_bound(tmp_path, monkeypatch):
    delays = []

    async def record(delay):
        delays.append(delay)

    monkeypatch.setattr("codepulse.compact.manager.asyncio.sleep", record)
    provider = ScriptProvider([[upstream(5)], SUMMARY])
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    assert asyncio.run(manager.request_summary([Message("user", "task")]))
    assert len(provider.requests) == 2 and len(delays) == 1 and 5 <= delays[0] <= 6


def test_summary_never_retries_earlier_than_a_long_upstream_delay(tmp_path):
    provider = ScriptProvider([[upstream(90)], SUMMARY])
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    with pytest.raises(ContextCompactionError, match="90 秒"):
        asyncio.run(manager.request_summary([Message("user", "task")]))
    assert len(provider.requests) == 1


async def run(agent, conv):
    return [event async for event in agent.run(conv)]


def test_supplement_after_answer_waits_for_next_turn_without_a_false_stop(tmp_path, monkeypatch):
    provider = Provider([[TextDelta("第一次回答"), StreamEnd()], [TextDelta("第二次回答"), StreamEnd()]])
    agent = agent_for(tmp_path, provider)
    conv = Conversation.from_messages([Message("user", "你好")])
    original = agent._finalize_turn_epilogue

    async def late(*args, **kwargs):
        conv.add_user("再继续", steering_id="late-1", turn_status="steering_pending")
        await original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(agent, "_finalize_turn_epilogue", late)
        events = asyncio.run(run(agent, conv))
    assert not any(e.err for e in events)
    assert conv.history[-1].turn_status == "steering_pending"
    assert agent.completion_report["pending_steering"] == 1
    assert all("执行已停止" not in msg.content for msg in conv.history)
    asyncio.run(run(agent, conv))
    assert len(provider.requests) == 2
    assert sum("再继续" in msg.content for msg in provider.requests[1].messages) == 1
    assert not any(msg.turn_status == "steering_pending" for msg in conv.history)


def test_missing_resume_record_is_reported_without_starting_an_unrelated_task(tmp_path):
    provider = Provider([])
    agent = agent_for(tmp_path, provider)
    journal = ExecutionJournal(tmp_path)
    agent.execution_journal = journal
    agent.resume_execution_id = "missing"
    try:
        events = asyncio.run(run(agent, Conversation.from_messages([Message("user", "继续")])))
        assert any(e.err and "执行记录" in str(e.err) for e in events)
        assert not provider.requests
    finally:
        journal.close()


def test_processed_input_cache_is_bounded_and_database_retains_status(tmp_path):
    journal = ExecutionJournal(tmp_path)
    try:
        conv = Conversation.from_messages([Message("user", "hi")])
        run_id = journal.begin(conv.messages(), {})
        sid = journal.accept_steering(run_id, "more")
        conv.add_user("more", steering_id=sid)
        journal._processed_steering.update(str(i) for i in range(4096))
        journal.checkpoint(run_id, conv.messages())
        assert len(journal._processed_steering) <= 4096
        assert sid in journal._processed_steering and journal.get(run_id)["steering"][0]["status"] == "processed"
    finally:
        journal.close()


def test_bad_path_is_a_tool_error_not_a_turn_failure(tmp_path):
    guard = RepairGuard("不要修改 config.py", tmp_path)
    assert guard.block("write", {"path": "a\x00b"}).is_error
    provider = Provider([[ToolCallComplete("r", "read", {"path": "a\x00b"}), StreamEnd("tool_calls")],
                         [TextDelta("路径无效"), StreamEnd()]])
    conv = Conversation.from_messages([Message("user", "读取指定文件")])
    events = asyncio.run(run(agent_for(tmp_path, provider), conv))
    assert not any(e.err for e in events)
    assert any(result.is_error for message in conv.history for result in message.tool_results)


@pytest.mark.parametrize("passed", [False, True])
def test_invalid_verification_path_is_not_delivery_evidence(tmp_path, passed):
    tracker = CompletionTracker(tmp_path)
    condition = {"kind": "file", "path": "a\x00b"}
    report = {"checks": [{"kind": "file", "condition": condition, "passed": passed,
                          "evidence": {"path": condition["path"]} if passed else {}}]}
    tracker.observe(ToolCallComplete("v", "verify_task", {"checks": [condition]}),
                    Result(json.dumps(report), not passed), read_only=True)
    assessment = tracker.assessment()
    assert assessment["status"] != "completed"
    assert not assessment.get("delivery", {}).get("artifacts")
