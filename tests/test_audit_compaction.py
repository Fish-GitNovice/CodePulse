"""Regression tests for validating and committing context summaries."""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path

import pytest

from codepulse.compact import ContextManager, new_session_runtime
from codepulse.compact import manager as cm
from codepulse.compact.images import archive_images, image_archive_transaction, load_compaction_history
from codepulse.compact.layer1 import _result_path, offload_and_snip
from codepulse.compact.token import estimate_request, request_overhead, usage_categories
from codepulse.conversation import Conversation
from codepulse.llm import ImageBlock, Message, Request, System, ToolResultBlock, ToolUseBlock


class Provider:
    context_window = 200_000
    _max_output_tokens = 1024

    @staticmethod
    def count_tokens(text):
        return len(text) * 2


def image(name):
    data = base64.b64encode(b"\x89PNG\r\n\x1a\n" + name.encode()).decode()
    return ImageBlock("image/png", data, name)


def setup_turn(tmp_path, monkeypatch):
    manager = ContextManager(Provider(), new_session_runtime(tmp_path))
    conv = Conversation.from_messages([
        Message("user", "当前任务"),
        Message("assistant", "历史内容" * 8000, tool_uses=[ToolUseBlock("old", "read", {})]),
        Message("user", "", tool_results=[ToolResultBlock("old", "内容", image=image("old"))]),
        Message("assistant", "", tool_uses=[ToolUseBlock("new", "read", {})]),
        Message("user", "", tool_results=[ToolResultBlock("new", "x" * 100_000)]),
    ])

    async def summary(_messages):
        return "完成了首次读取。"

    monkeypatch.setattr(manager, "request_summary", summary)
    monkeypatch.setattr(cm, "keep_start", lambda *args, **kwargs: 3)
    return manager, conv, manager.runtime.session_dir / "compactions"


def test_failed_budget_projection_leaves_no_disk_or_ledger_state(tmp_path, monkeypatch):
    manager, conv, directory = setup_turn(tmp_path, monkeypatch)
    assert not asyncio.run(manager.acompact(conv, [], request=Request(messages=[Message("user", "短")])))
    assert "实际请求" in manager.last_error
    assert not list(directory.rglob("*.json"))
    assert not list(directory.rglob("*.png"))
    assert not (manager.runtime.session_dir / "tool-results").exists()
    ledger = manager.runtime.replacements
    assert not (ledger.replacements or ledger.seen_ids or ledger.archive_hashes or ledger.elided_messages)
    assert not ledger.replacement_meta and not ledger.archive_reads and len(conv.history) == 5


def test_success_keeps_original_image_position_and_defers_spill(tmp_path, monkeypatch):
    manager, conv, directory = setup_turn(tmp_path, monkeypatch)
    assert asyncio.run(manager.acompact(conv, [], request=Request(messages=conv.messages())))
    row, = json.loads((directory / "images/index.json").read_bytes())
    assert row["message"] == 3
    assert json.loads(Path(row["history"]).read_bytes())[row["message"] - 1]["tool_results"][0]["tool_use_id"] == "old"
    assert conv.history[1].content == "当前任务"
    assert not manager.runtime.replacements.seen_ids
    assert not (manager.runtime.session_dir / "tool-results").exists()
    prepared, count = manager.prepare_messages(conv)
    assert count == 1 and Path(prepared[-1].tool_results[0].archive_path).is_file()


@pytest.mark.parametrize("failure", ["conflict", "verify", "index"])
def test_abort_preserves_prior_index_and_pixels(tmp_path, monkeypatch, failure):
    manager, conv, directory = setup_turn(tmp_path, monkeypatch)
    prior = directory / "previous.json"
    prior.parent.mkdir(parents=True)
    prior.write_bytes(b"[]")
    archive_images([Message("user", "", images=[image("earlier")])], manager.runtime, prior)

    def files():
        return {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}

    original = files()
    if failure == "conflict":
        monkeypatch.setattr(conv, "compare_and_replace", lambda *args, **kwargs: False)
    elif failure == "verify":
        monkeypatch.setattr(cm, "_verify_archive_json", lambda *args: False)
    else:
        def fail(*args):
            raise OSError("index error")
        monkeypatch.setattr("codepulse.compact.images.atomic_write", fail)
    with pytest.raises(cm.ContextCompactionError):
        asyncio.run(manager.acompact(conv, []))
    assert files() == original
    assert conv.history[0].content == "当前任务" and len(conv.history) == 5


def test_concurrent_image_index_updates_accumulate(tmp_path):
    runtime = new_session_runtime(tmp_path)
    directory = runtime.session_dir / "compactions"

    def save(number):
        name = str(number)
        archive_images([Message("user", "", images=[image(name)])], runtime, directory / f"{name}.json")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(save, range(12)))
    rows = json.loads((directory / "images/index.json").read_bytes())
    assert sorted(int(row["name"]) for row in rows) == list(range(12))


def test_archive_name_and_malformed_existing_path(tmp_path):
    names = [_result_path(tmp_path, key).name.casefold() for key in ["a", "A", "a/b", "a_b", "CON", "x" * 500]]
    assert len(set(names)) == len(names) and max(map(len, names)) <= 120 and "con" not in names
    messages = [Message("user", "", tool_results=[ToolResultBlock("new", "x" * 80000, archive_path="a\0b")])]
    prepared, spilled = offload_and_snip(messages, new_session_runtime(tmp_path))
    assert spilled == 1 and Path(prepared[0].tool_results[0].archive_path).is_file()


def test_history_restores_user_and_tool_images_without_repeated_base64(tmp_path, monkeypatch):
    manager, conv, directory = setup_turn(tmp_path, monkeypatch)
    conv.history[0].images = [image("old")]
    conv.history[-1].tool_results[0].image = image("old")
    expected = [asdict(message) for message in conv.history]
    assert asyncio.run(manager.acompact(conv, []))
    path = next(directory.glob("*.json"))
    assert image("old").data not in path.read_text(encoding="utf-8")
    assert load_compaction_history(path) == expected
    files = list((directory / "images").glob("*.png"))
    assert len(files) == 1
    assert conv.history[-1].tool_results[0].image == image("old")
    files[0].write_bytes(b"changed")
    with pytest.raises(ValueError, match="校验"):
        load_compaction_history(path)


@pytest.mark.parametrize("limit,value", [("MAX_HISTORY_FILES", 1), ("MAX_ARCHIVE_BYTES", 1000),
                                         ("MAX_IMAGE_FILES", 0)])
def test_history_budget_preserves_previous_archives_and_conversation(tmp_path, monkeypatch, limit, value):
    manager, conv, directory = setup_turn(tmp_path, monkeypatch)
    original = [asdict(message) for message in conv.history]
    directory.mkdir(parents=True, exist_ok=True)
    old = directory / "previous.json"
    old.write_text("[]")
    monkeypatch.setattr("codepulse.compact.images." + limit, value)
    with pytest.raises(cm.ContextCompactionError, match="上限"):
        asyncio.run(manager.acompact(conv, []))
    assert [asdict(message) for message in conv.history] == original
    assert [p for p in directory.rglob("*") if p.is_file()] == [old]
    assert old.read_text() == "[]"


def test_legacy_history_and_noncanonical_base64_are_lossless(tmp_path):
    runtime = new_session_runtime(tmp_path)
    picture = image("a")
    picture.data += "\n"
    msg = Message("user", "photo", images=[picture])
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps([asdict(msg)]))
    assert load_compaction_history(path) == [asdict(msg)]
    with image_archive_transaction(runtime) as txn:
        assert json.loads(txn.serialize_history([msg])) == [asdict(msg)]


def test_an_invalid_source_does_not_validate_orphaned_tail():
    orphan = Message("user", "", tool_results=[ToolResultBlock("orphan", "bad")])
    assert not cm._split_preserves_tool_pairs([orphan], [], [orphan])
    assert cm._split_preserves_tool_pairs([orphan], [orphan], [])


def test_summary_includes_lifecycle_fields_and_most_recent_refs():
    messages = [Message("user", "", turn_status="cancelled", steering_id="s1", tool_results=[
        ToolResultBlock(str(i), "x", is_error=True, execution_status="failed", archive_path=f"p{i}")
    ]) for i in range(10)]
    assert cm._prefix_archive_refs(messages, 2) == ["p8", "p9"]
    assert cm._prefix_archive_refs(messages, 0) == []
    summary = cm._summary_text(messages)
    assert all(x in summary for x in ('"is_error": true', '"failed"', '"cancelled"', '"s1"'))


def test_tokenizer_budget_and_categories_include_non_history_input(tmp_path, monkeypatch):
    manager = ContextManager(Provider(), new_session_runtime(tmp_path))
    conv = Conversation.from_messages([Message("user", "hi")])
    req = Request(system=System(stable="sys", environment="project"), reminder="now",
                  tools=[{"name": "read"}], max_output_tokens=4096, messages=conv.messages())
    captured = {}

    def inspect(*args, **kwargs):
        captured.update(kwargs)
        return False

    monkeypatch.setattr(manager, "should_auto_compact", inspect)
    asyncio.run(manager.aprepare(conv, req.tools, request=req))
    tok = Provider.count_tokens
    overhead = request_overhead(req, tokenizer=tok)
    assert captured == {"overhead_tokens": overhead, "output_tokens": 4096}
    categories = usage_categories(req, conv, tokenizer=tok)
    assert sum(categories.values()) == estimate_request(req, conv, tokenizer=tok)
    assert categories["system"] == tok("sys") and categories["reminder"] > 0
    assert sum(categories.values()) - categories["history"] == overhead


def test_replacement_releases_projected_units():
    conv = Conversation.from_messages([Message("user", "before")])
    conv._sum_units([Message("user", "outside")])
    assert conv._extra_unit_by_id
    conv.replace_messages([Message("user", "after")])
    assert not conv._extra_unit_by_id
