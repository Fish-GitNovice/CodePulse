"""The edit receipt must cover deletion and unrelated bytes, including CRLF."""

import asyncio
import hashlib

import pytest

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry


@pytest.mark.parametrize("count", [1, 2, 8, 30])
def test_join_matches_reverse_replacement(count):
    from codepulse.tool.files import _apply_edit_spans

    original = "\ufeff首行\r\n" + "AB中文\n" * 8
    spans = [(i, i + 1, "" if i % 3 else "多字节") for i in range(count - 1)]
    spans.append((len(original) - 1, len(original), "末尾"))
    expected = original
    for start, end, new in reversed(spans):
        expected = expected[:start] + new + expected[end:]
    assert _apply_edit_spans(original, spans) == expected


class Provider:
    name = model = "offline"
    context_window = 128000

    def __init__(self, args):
        self.args = args
        self.step = 0

    async def stream(self, request):
        self.step += 1
        if self.step == 1:
            yield ToolCallComplete("r", "read", {"path": "config.txt"})
        elif self.step == 2:
            yield ToolCallComplete("e", "edit", {"path": "config.txt", **self.args})
        else:
            yield TextDelta("已记录结果。")
            yield StreamEnd()
            return
        yield StreamEnd(stop_reason="tool_calls")


@pytest.mark.parametrize("tamper", [False, True])
@pytest.mark.parametrize("deletion", [True, False])
def test_edit_receipt_checks_entire_published_file(tmp_path, monkeypatch, tamper, deletion):
    target = tmp_path / "config.txt"
    before = b"\xef\xbb\xbfMAX=5\r\nNOTE=keep\r\nOLD=1\r\n"
    target.write_bytes(before)
    args = {"old_string": "OLD=1", "new_string": ""}
    if not deletion:
        args = {"edits": [args, {"old_string": "MAX=5", "new_string": "MAX=12"}]}
    expected = before.replace(b"OLD=1", b"")
    if not deletion:
        expected = expected.replace(b"MAX=5", b"MAX=12")
    registry = new_default_registry(tmp_path)
    original = registry.execute

    async def intercept(name, arguments, **kwargs):
        result = await original(name, arguments, **kwargs)
        if name == "edit" and tamper:
            target.write_bytes(target.read_bytes().replace(b"keep", b"changed"))
        return result

    monkeypatch.setattr(registry, "execute", intercept)
    agent = Agent(
        Provider(args),
        registry,
        cwd=str(tmp_path),
        permission_engine=PermissionEngine(tmp_path, mode="acceptEdits", user_dir=tmp_path / "empty"),
    )
    conv = Conversation()
    conv.add_user("编辑 config.txt，删除 OLD=1。")

    async def collect():
        return [e async for e in agent.run(conv)]

    events = asyncio.run(collect())
    assert not any(e.err for e in events)
    receipt = next(e.tool.result for e in events if e.tool and e.tool.name == "edit" and e.tool.result)
    assert receipt.expected_edit_sha256 == hashlib.sha256(expected).hexdigest()
    assert receipt.verification["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert receipt.is_error is tamper
    if tamper:
        assert receipt.code == "verification_failed"
        assert receipt.verification["status"] == "failed"
        assert "读回内容与预期不符" in receipt.content
        assert "程序已读回核验" not in receipt.content
    else:
        assert target.read_bytes() == expected
        assert receipt.verification["status"] == "passed"
        assert "逐字节一致" in receipt.content
        assert "功能测试" in receipt.content
