"""Result envelopes and direct built-in calls have the same budget as registered tools."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from codepulse.agent.agent_tool import AgentTool
from codepulse.agent.context import active_agent
from codepulse.compact import new_session_runtime
from codepulse.conversation import Conversation
from codepulse.secret_guard import MASK
from codepulse.team.tools import TeamTool
from codepulse.tool.automation import BrowserSnapshot
from codepulse.tool.base import BaseTool, MAX_CONTENT, Result
from codepulse.tool.generate_image import GenerateImage
from codepulse.tool.generate_video import GenerateVideo


class Direct(BaseTool):
    parameters = {"properties": {
        "values": {"type": "array", "items": {"type": "number", "minimum": 1}},
        "mode": {"type": "string", "enum": ["one"]},
        "extra": {"type": "object"},
    }}

    async def _execute(self, args):
        return Result("ok")


@pytest.mark.parametrize("payload", [
    {"mode": "two"}, {"values": [1, True]}, {"values": [2, "3"]}, {"values": [0]},
    {"values": [float("inf")]}, {"extra": {"any": [float("nan")]}}, '{"values":[1e999]}',
])
def test_direct_validation_rejects_invalid_items_before_work(tmp_path, payload):
    assert asyncio.run(Direct(tmp_path).execute(payload)).code == "invalid_arguments"


@pytest.mark.parametrize("tool", [GenerateImage, GenerateVideo])
def test_direct_media_preset_validation_precedes_job_start(tmp_path, monkeypatch, tool):
    instance = tool(tmp_path)
    monkeypatch.setattr(instance, "_execute", lambda _: pytest.fail("work must not start"))
    result = asyncio.run(instance.execute({"prompt": "sample", "path": "output.png", "preset": "unknown"}))
    assert result.code == "invalid_arguments"


def test_valid_items_allow_numbers_and_preserve_untyped_fields(tmp_path):
    payload = {"mode": "one", "values": [2, 3.5], "extra": {"flags": [False, None]}}
    assert asyncio.run(Direct(tmp_path).execute(payload)).content == "ok"


def test_small_automation_result_masks_fields_before_json_encoding(tmp_path, monkeypatch):
    data = {"items": [{"token": 12345678, "description": "plain text"}]}
    monkeypatch.setattr("codepulse.tool.automation.call", lambda *_: data)
    result = asyncio.run(BrowserSnapshot(tmp_path).execute({}))
    assert not result.truncated and not result.is_error
    assert json.loads(result.content)["items"][0] == {"token": MASK, "description": "plain text"}


@pytest.mark.parametrize("kind", ["automation", "team", "agent"])
def test_oversized_json_is_parseable_and_complete_masked_copy_is_readable(tmp_path, monkeypatch, kind):
    runtime = new_session_runtime(tmp_path)
    actor = SimpleNamespace(context_manager=SimpleNamespace(runtime=runtime), cwd=tmp_path, is_subagent=False)
    payload = {"token": 12345678, "items": ['中文"\\' * MAX_CONTENT]}
    args = {}
    if kind == "automation":
        monkeypatch.setattr("codepulse.tool.automation.call", lambda *_: payload)
        tool = BrowserSnapshot(tmp_path)
    elif kind == "team":
        class Example(TeamTool):
            async def run(self, args):
                return payload
        tool = Example(None)
    else:
        async def large(_):
            return Result(json.dumps(payload, ensure_ascii=False))
        tool = AgentTool(None, None, lambda: None)
        monkeypatch.setattr(tool, "_run", large)
        args = {"prompt": "check", "description": "check"}

    with active_agent(actor, Conversation()):
        result = asyncio.run(tool.execute(args))
    assert result.truncated and not result.is_error
    assert result.raw_size > MAX_CONTENT > result.returned_size == len(result.content)
    envelope = json.loads(result.content)
    assert envelope["truncated"] and "12345678" not in envelope["preview"]
    assert result.archive_path == envelope["archive_path"]
    assert Path(result.archive_path).parent == runtime.tool_results_dir
    copy = json.loads(Path(result.archive_path).read_bytes())
    assert copy["token"] == MASK and copy["items"] == payload["items"]


def test_no_session_does_not_promise_a_saved_copy(tmp_path, monkeypatch):
    monkeypatch.setattr("codepulse.tool.automation.call", lambda *_: {"items": ["x" * MAX_CONTENT]})
    result = asyncio.run(BrowserSnapshot(tmp_path).execute({}))
    data = json.loads(result.content)
    assert data["truncated"] and not result.archive_path and "archive_path" not in data
