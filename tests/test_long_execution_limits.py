"""Regression checks for long turns, backpressure and scheduled execution."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from codepulse.agent.context import active_agent
from codepulse.agent.headless_runtime import serve_jsonl
from codepulse.agent.jsonl_transport import JsonlTransport
from codepulse.agent.progress import ToolProgress
from codepulse.agent.runner_helpers import extract_final_text
from codepulse.automation import client, runner
from codepulse.automation.server import AutomationService
from codepulse.automation.store import Store
from codepulse.automation.triggers import normalize_spec
from codepulse.compact.state import new_session_runtime
from codepulse.conversation import Conversation
from codepulse.llm import Message, Request, StreamEnd, ToolCallComplete, ToolResultBlock, stream_request
from codepulse.llm.usage_budget import current_budget, track_usage
from codepulse.task.manager import BackgroundTask, Manager, task_detail
from codepulse.tool.base import Result, limit_result
from codepulse.tool.files import ReadFile


@pytest.mark.asyncio
async def test_jsonl_turn_survives_backpressure(monkeypatch):
    monkeypatch.setattr(JsonlTransport, "MAX_PENDING", 2)
    writer = StringIO()
    servers = []

    class Service:
        async def stream_json_events(self, mode):
            for i in range(50):
                yield {"text": str(i)}
            yield {"done": True, "outcome": "answered", "task_status": "completed"}

    class Reader:
        first = True

        def readline(self):
            if self.first:
                self.first = False
                return '{"id":1,"op":"run_turn"}'
            return lines.get(timeout=10)

    import queue
    lines: queue.Queue[str] = queue.Queue()
    running = asyncio.create_task(serve_jsonl(Service(), Reader(), writer, on_server=servers.append))
    async with asyncio.timeout(8):
        while not servers or not servers[0]._turn_task:
            await asyncio.sleep(0.001)
        await servers[0].wait_pending_turn()
        lines.put('{"id":2,"op":"shutdown"}')
        await running
    frames = [json.loads(line) for line in writer.getvalue().splitlines()]
    assert [f["event"]["text"] for f in frames[:50]] == list(map(str, range(50)))
    assert frames[50]["event"]["done"]
    assert [(f["id"], f["ok"]) for f in frames[51:]] == [(1, True), (2, True)]


@pytest.mark.asyncio
async def test_jsonl_output_failure_is_not_silent():
    writer = Mock()
    writer.write.side_effect = BrokenPipeError()
    with pytest.raises(BrokenPipeError):
        await asyncio.wait_for(serve_jsonl(object(), StringIO('{"op":"shutdown"}\n'), writer), 3)


def test_timed_out_headless_turn_cancels_only_its_own_request():
    import threading
    from codepulse.agent.headless_runtime import HeadlessSubprocessClient

    client = SimpleNamespace(_send_frame=Mock(return_value=15), _state_lock=threading.Lock(), _inflight={})
    with pytest.raises(TimeoutError):
        HeadlessSubprocessClient.call(client, "run_turn", timeout=0)
    client._send_frame.assert_called_with("cancel", track_ignored=True, turn_id=15)


def test_answer_only_completion_requires_text_but_verified_work_does_not():
    from codepulse.verification import task_status

    assert task_status({"status": "answered"}, answer="  ") == "partial"
    assert task_status({"status": "answered"}, answer="完成") == "completed"
    assert task_status({"status": "completed"}, answer="") == "completed"


def test_final_answer_uses_turn_boundary_after_replacement():
    conv = Conversation()
    conv.add_user("yesterday")
    conv.add_assistant("old", execution_id="old")
    conv.add_user("today")
    assert not extract_final_text(conv, execution_id="now")
    before = len(conv.history)
    conv.add_assistant("current", execution_id="now")
    conv.compare_and_replace([Message("user", "<context-summary>history</context-summary>"), conv.history[-1]],
                             expected_version=conv.version)
    assert len(conv.history) < before
    assert extract_final_text(conv, execution_id="now") == "current"
    assert not extract_final_text(conv, execution_id="different")


@pytest.mark.asyncio
async def test_meter_counts_raw_reasoning_and_cache_across_requests():
    class Model:
        calls = 0

        async def stream(self, request):
            self.calls += 1
            yield StreamEnd(input_tokens=100, output_tokens=45, reasoning_tokens=40,
                            cache_creation=20, cache_write=20, cache_read=10,
                            input_includes_cache=self.calls == 2)

    model = Model()
    with track_usage(320) as budget:
        for _ in range(2):
            async for _end in stream_request(model, Request(messages=[])):
                pass
        assert budget.spent == 175 + 145 and budget.exhausted
        with pytest.raises(RuntimeError, match="Token"):
            await anext(stream_request(model, Request(messages=[])))
        assert model.calls == 2
    assert current_budget.get() is None


@pytest.mark.parametrize("tool", ["TaskGet", "TaskList"])
def test_elapsed_time_is_not_progress(tool):
    job = BackgroundTask("job", "worker", None, None, "task")
    tracker = ToolProgress()
    for i in range(23):
        job.start_time -= 1
        detail = task_detail(job)
        content = json.dumps(detail if tool == "TaskGet" else [detail])
        tracker.observe([ToolCallComplete(str(i), tool, {})], [ToolResultBlock(str(i), content)])
    assert tracker.stalled
    job.tool_count += 1
    detail = task_detail(job)
    tracker.observe([ToolCallComplete("new", tool, {})],
                    [ToolResultBlock("new", json.dumps(detail if tool == "TaskGet" else [detail]))])
    assert tracker.poll_rounds == 0


@pytest.mark.asyncio
async def test_adopted_inline_work_keeps_global_permit(monkeypatch):
    from codepulse.agent import agent_tool

    gate = asyncio.Event()
    entered = []
    manager = Manager(max_running=2)
    monkeypatch.setattr(agent_tool, "AUTO_BACKGROUND_SECONDS", .04)

    class Worker:
        async def run_to_completion(self, *args):
            entered.append(self)
            await gate.wait()
            return "ok"

    tool = agent_tool.AgentTool(None, manager, None)
    try:
        await manager.launch(Worker(), Conversation(), "background", "wait")
        for _ in range(2):
            await asyncio.gather(*(tool._run_inline(Worker(), Conversation(), "work",
                                                    agent_tool.AgentArgs(prompt="run")) for _ in range(3)))
        assert len(entered) == 2
        assert manager.metrics_snapshot()["queued_background"] == 5
    finally:
        gate.set()
        await asyncio.wait_for(manager.wait_all(), 5)
    assert len(entered) == 7


@pytest.mark.asyncio
async def test_archived_json_reassembles_on_utf8_boundaries(tmp_path):
    reader = ReadFile(tmp_path)
    runtime = new_session_runtime(tmp_path)
    with active_agent(SimpleNamespace(context_manager=SimpleNamespace(runtime=runtime)), None):
        original = {"first": "归档中的长行🐈" * 50000, "last": "EXPECTED_END"}
        result = await limit_result(Result(json.dumps(original, ensure_ascii=False)))
        assert "byte_offset=0" in json.loads(result.content)["how_to_read"]
        start = 0
        parts = []
        for _ in range(100):
            page = await reader.execute({"path": result.archive_path, "byte_offset": start})
            assert not page.is_error
            parts.append(page.content.split("\n[truncated]")[0])
            if not page.truncated:
                break
            cursor = re.search(r"byte_offset=(\d+)", page.content)
            assert cursor and int(cursor[1]) > start
            start = int(cursor[1])
        assert json.loads("".join(parts)) == original


def test_queued_job_rechecks_expiry_before_launch(tmp_path, monkeypatch):
    start = datetime.now(timezone.utc)

    class Clock(datetime):
        instant = start

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    home = tmp_path / "auto"
    store = Store(home)
    tid = "f" * 32
    spec = normalize_spec(dict(name="task", kind="agent", prompt="read", trigger="interval", seconds=60,
                               end_at=(start + timedelta(seconds=90)).isoformat(), notifications="none"), now=start)
    store.put(tid, tmp_path, spec)
    launched = Mock()
    monkeypatch.setattr(runner, "datetime", Clock)
    monkeypatch.setattr(runner.ServiceWorkers, "start", launched)

    def acquire(timeout):
        assert 0 < timeout <= 1
        assert store.runs(tmp_path, tid)[0]["status"] == "queued"
        assert not store.unseen(tmp_path)
        Clock.instant = start + timedelta(seconds=180)
        return True

    slots = SimpleNamespace(acquire=acquire, release=Mock())
    monkeypatch.setattr(runner, "_GLOBAL_AGENT_SEMAPHORE", slots)
    runner.run_task(str(home), tid)
    slots.release.assert_called_once()
    launched.assert_not_called()
    assert store.runs(tmp_path, tid)[0]["status"] == "skipped"


def test_old_run_and_completed_definitions_do_not_block_scheduling(tmp_path):
    service = AutomationService(tmp_path / "auto")
    store = service.store
    tid = "1" * 32
    spec = dict(name="reminder", kind="reminder", prompt="read", trigger="interval", seconds=60)
    try:
        store.put(tid, tmp_path, spec)
        task = store.get(tid)
        records = []
        for _ in range(31):
            rid = store.begin(task)
            store.finish(rid, "interrupted", "data")
            records.append(rid)
        assert len(store.runs(tmp_path, tid)) == 30
        assert store.runs(tmp_path, tid, run_id=records[0])[0]["id"] == records[0]
        assert not store.runs(tmp_path, "wrong-task", run_id=records[0])
        assert not store.runs(tmp_path / "other", tid, run_id=records[0])
        first = service.dispatch("schedule_list", tmp_path, dict(task_id=tid, run_limit=10))
        assert len(first["runs"]) == first["next_run_offset"] == 10
        store.state(tid, "completed")
        assert store.count_tasks(tmp_path) == 1 and store.count_tasks(tmp_path, live_only=True) == 0
        result = service.dispatch("schedule", tmp_path, dict(action="create", **spec))
        assert result["status"] == "ok"
    finally:
        service.close()


def test_large_rpc_response_is_not_misreported_as_disconnect(tmp_path, monkeypatch):
    payload = {"ok": True, "result": {"text": "x" * (9 * 1024 * 1024)}}
    opener = Mock()
    opener.open.side_effect = lambda *_a, **_kw: BytesIO(json.dumps(payload).encode())
    monkeypatch.setattr(client, "_endpoint", lambda home: {"port": 1, "token": "x" * 64})
    monkeypatch.setattr(client, "_loopback_opener", lambda: opener)
    assert client.request("schedule_list", tmp_path, home=tmp_path) == payload["result"]
    monkeypatch.setattr(client, "MAX_RESPONSE_BYTES", 1000)
    with pytest.raises(client.AutomationError, match="分页") as exc:
        client.request("schedule_list", tmp_path, home=tmp_path)
    assert exc.value.code == "response_too_large"


def test_oversized_page_keeps_whole_records_and_correct_cursor(monkeypatch):
    from codepulse.automation import server

    monkeypatch.setattr(server, "MAX_RESPONSE_BYTES", 1024)
    rows = [{"id": i, "result": "测" * 200} for i in range(4)]
    request = {"method": "schedule_list", "arguments": {"run_offset": 9}}
    payload = {"ok": True, "result": {"runs": rows, "tasks": [], "next_run_offset": None}}
    encoded = server._encode_response(payload, request)
    assert len(encoded) <= 1024
    page = json.loads(encoded)["result"]
    assert page["runs"] == rows[:1] and page["next_run_offset"] == 10
    assert len(payload["result"]["runs"]) == 4


def test_archive_rotation_preserves_shared_images_and_releases_quota(tmp_path, monkeypatch):
    from PIL import Image
    from codepulse.compact import images
    from codepulse.compact.manager import _prune_compaction_archives
    from codepulse.llm import ImageBlock

    runtime = new_session_runtime(tmp_path)
    directory = runtime.session_dir / "compactions"
    monkeypatch.setattr(images, "MAX_IMAGE_FILES", 4)
    saved = {}
    for i, color in enumerate((1, 2, 1, 3, 4, 5, 6)):
        data = BytesIO()
        Image.new("RGB", (2, 2), (color, 0, 0)).save(data, format="PNG")
        payload = base64.b64encode(data.getvalue()).decode("ascii")
        msg = Message(role="user", content="image", images=[ImageBlock(name=f"{color}.png", media_type="image/png", data=payload)])
        history = directory / f"{i}.json"
        with images.image_archive_transaction(runtime) as txn:
            images.archive_images([msg], runtime, history, txn)
            history.write_text(txn.serialize_history([msg]), encoding="utf8")
            txn.publish()
            _prune_compaction_archives(directory, keep=3)
        saved[history] = payload
        for path in sorted(directory.glob("*.json")):
            assert images.load_compaction_history(path)[0]["images"][0]["data"] == saved[path]
    assert len(list((directory / "images").glob("*.png"))) == 3
    index = json.loads((directory / "images" / "index.json").read_bytes())
    assert {entry["name"] for entry in index} == {"4.png", "5.png", "6.png"}


def test_images_reject_partial_submission():
    from codepulse.server.app import MAX_IMAGES_PER_TURN, _parse_image_attachments

    image = {"data": "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==", "media_type": "image/gif"}
    assert len(_parse_image_attachments([image] * 7)) == 7
    with pytest.raises(ValueError, match="最多"):
        _parse_image_attachments([image] * (MAX_IMAGES_PER_TURN + 1))
    with pytest.raises(ValueError, match="第 2 张"):
        _parse_image_attachments([image, {"data": "bad!"}])
