"""Contracts at the raw Agent -> public projection -> SSE boundary."""
import asyncio
import json
import sys

from codepulse.agent.headless_runtime import event_to_dict
from codepulse.agent.types import Event
from codepulse.llm import Message, ThinkingBlock, ToolResultBlock
from codepulse.server.app import serialize_message
from codepulse.server.turn_hub import TurnEventHub, make_turn_key
from codepulse.tool.bash import Bash
from codepulse.turn_presentation import TurnPresentation, WebTurn


def tool(key, phase="start", name="read", args=None, **kwargs):
    return dict(tool_id=key, name=name, phase=phase, arguments=args or {}, **kwargs)


def test_signed_reasoning_stays_private_in_replay_live_and_snapshot():
    raw = event_to_dict(Event(thinking="private", stream_output_tokens=3, stream_elapsed_ms=10))
    display = WebTurn("检查文件", ())
    assert not display.project(raw)
    assert raw["thinking"] == "private"
    msg = Message("assistant", "answer", thinking_blocks=[ThinkingBlock("private", "signature")])
    assert "private" not in json.dumps(serialize_message(msg))
    assert msg.thinking_blocks[0].signature == "signature"
    assert "private" not in json.dumps(display.snapshot())
    assert display.project({"text": "public", "thinking": "private"}) == {"text": "public"}


def test_concurrent_calls_are_stable_and_never_regress():
    p = TurnPresentation()
    first = p.observe(tool("a", "requested", args={"path": "a.py"}))
    assert p.observe(tool("a", "requested", args={"path": "a.py"})) is None
    assert p.observe(tool("a"))["status"] == "running"
    assert p.observe(tool("a", "requested")) is None
    assert p.observe(tool("b"))["phase_id"] == first["phase_id"]
    p.observe(tool("b", "end", result={"is_error": True}))
    assert list(p.pending) == ["a"] and "完成" not in p.stage
    final = p.observe(tool("a", "end", result={"is_error": False}, duration_ms=32))
    assert final["arguments"]["path"] == "a.py"
    assert p.observe(tool("a")) is None
    assert p.observe(tool("a", "end", result={"is_error": True})) is None
    assert "1 项未确认成功" in p.stage and not p.pending
    assert p.observe(tool("c", name="edit"))["phase_id"] > first["phase_id"]
    assert "正在修改" in p.stage and "测试通过" not in p.stage


def test_recovery_keeps_receipts_and_cancels_only_unresolved():
    d = WebTurn("检查项目", ())
    d.project({"text": "first"})
    for key in ("a", "b", "c"):
        d.project({"tool": tool(key)})
    d.project({"text": "obsolete"})
    d.project({"reset_text": True})
    d.project({"text": "final"})
    history = [Message("user", "question"), Message("user", "", tool_results=[
        ToolResultBlock("a", "read result"),
        ToolResultBlock("b", '{"code":"cancelled","is_error":true}', True),
    ])]
    updates = list(d.close_pending(history, cancelled=True))
    assert [u["tool"]["status"] for u in updates] == ["completed", "cancelled", "cancelled"]
    assert list(d.close_pending(history, cancelled=True)) == []
    snap = d.snapshot()
    assert snap["text"] == "final" and snap["notes"] == [{"commentary": "first"}]
    assert snap["tools"][0]["result"]["content"] == "read result"
    assert snap["tools"][2].get("result") is None


def test_coalesced_frames_cover_exact_cursor_ranges_and_obey_byte_cap(tmp_path):
    hub = TurnEventHub()
    turn = hub.reserve(make_turn_key(tmp_path, "s"))
    sub = hub.subscribe_new_turn(turn)
    for _ in range(10000):
        hub.publish(turn, "agent", {"text": "测"})
    assert len(sub.items) < 10
    cursor = 0
    chunks = []
    for frame in sub.items:
        assert frame.payload.get("first_seq", frame.seq) == cursor + 1
        cursor = frame.seq
        chunks.append(frame.payload["text"])
    assert cursor == 10000 and "".join(chunks) == "测" * 10000
    hub.subscriber_max_bytes = sub.total_bytes + 1
    hub.publish(turn, "agent", {"text": "字"})
    assert sub.evicted and sub not in turn.subscribers
    hub.close_turn(turn)
    assert not hub.all_active()


def test_real_command_timeout_and_accepted_nonzero_are_not_test_passes(tmp_path):
    result = asyncio.run(Bash(tmp_path).execute({
        "command": f'"{sys.executable}" -c "import time; time.sleep(6)"', "timeout": 1,
    }))
    assert result.is_error and result.code == "timeout", result.content
    p = TurnPresentation()
    timeout = p.observe(tool("x", "end", "run", result={"is_error": True, "code": result.code,
                                                        "content": result.content}))
    assert timeout["status"] == "timeout"
    accepted = p.observe(tool("y", "end", "run", {"command": "python -m pytest"},
                              result={"is_error": False, "content": '{"exit_code":1,"exit_code_accepted":true}'}))
    assert accepted["status"] == "nonzero" and accepted["exit_code"] == 1
    assert "退出码为 1" in p.stage and "通过" not in p.stage


def test_history_surfaces_coverage_without_publishing_private_report():
    msg = Message("assistant", "answer", turn_status="answered", completion_report={
        "status": "partial", "unverified_operations": [{"target": "private command"}],
    })
    payload = serialize_message(msg)
    assert payload["turn_status"] == "partial"
    assert payload["verification_hint"] == "独立验收尚未覆盖 1 项操作。"
    assert "private command" not in json.dumps(payload)


def test_repair_replaces_obsolete_text_and_explains_only_measured_limit():
    turn = WebTurn("task", ())
    turn.project({"text": "obsolete"})
    turn.project({"reset_text": True})
    step = turn.project({"notice_kind": "repair_retry", "notice": "checking"})
    assert step["stage"] == turn.snapshot()["stage"]
    assert not turn.snapshot()["text"]
    msg = Message("assistant", "replacement", turn_status="answered", completion_report={
        "status": "partial", "spec_violations": ["private 当前正文共 431 字，超过上限 300字，retry"],
    })
    assert serialize_message(msg)["verification_hint"] == "回答共 431 字，超过要求的 300 字。"


def test_approval_has_priority_over_sibling_progress_until_a_decision():
    p = TurnPresentation()
    p.observe(tool("write", name="edit"))
    p.observe(tool("write", "requested", "edit", approval_status="awaiting_approval"))
    p.observe(tool("read"))
    assert "等待你的授权" in p.stage
    p.observe(tool("read", "end", result={"is_error": False}))
    assert "等待你的授权" in p.stage
    p.observe(tool("write", "requested", "edit", approval_status="allow_once"))
    assert p.tools["write"]["status"] == "running" and "正在修改" in p.stage
    p.observe(tool("write", "end", "edit", result={"is_error": False}))
    assert not p.pending and not p.waiting
    p.observe(tool("other", "requested", "edit", approval_status="denied"))
    assert "授权未通过" in p.stage and "正在修改" not in p.stage
    p.observe(tool("other", "end", "edit", result={"is_error": True}))
    assert p.tools["other"]["status"] == "failed"
