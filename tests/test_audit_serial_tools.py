"""Tool state changes are serialized independently of read-only permissions."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import sys
from types import SimpleNamespace

import pytest

from codepulse.agent.context import active_agent
from codepulse.agent.plan import PlanStore
from codepulse.conversation import Conversation
from codepulse.skills.types import ToolSpec
from codepulse.tool import SkillTool, new_default_registry
from codepulse.tool import images, search
from codepulse.tool.ask_user import AskUser
from codepulse.tool.load_skill import LoadSkillTool


def test_parallel_batches_exclude_tools_with_conversation_side_effects(tmp_path):
    registry = new_default_registry(tmp_path)
    registry.register(LoadSkillTool(None, None, registry))
    assert registry.can_run_in_parallel("read")
    for tool in ("ask_user", "update_plan", "load_skill"):
        assert registry.is_read_only(tool)
        assert not registry.can_run_in_parallel(tool)


def test_rejected_activation_does_not_publish_or_replace_tools(tmp_path):
    registry = new_default_registry(tmp_path)

    def tool(name):
        return SkillTool(ToolSpec(name, [sys.executable], base_dir=tmp_path))

    original = tool("existing")
    registry.register_skill_tool(original)

    def fail():
        raise ValueError("activation denied")

    with pytest.raises(ValueError, match="activation denied"):
        registry.register_skill_bundle([tool("new"), tool("existing")], fail)
    assert registry.get("existing") is original and not registry.has_registered("new")
    with pytest.raises(ValueError):
        registry.register_skill_bundle([tool("new"), tool("read")], lambda: None)
    assert not registry.has_registered("new")


def test_simultaneous_plan_updates_reserve_unique_revisions(tmp_path):
    def update(_):
        return PlanStore(tmp_path, "same").update({"steps": [{"title": "read", "status": "pending"}]})

    with ThreadPoolExecutor(max_workers=4) as pool:
        saved = list(pool.map(update, range(8)))
    assert sorted(doc.revision for doc in saved) == list(range(1, 9))
    assert PlanStore(tmp_path, "same").load().revision == 8


def test_second_clarification_cannot_replace_unanswered_question():
    first = object()
    agent = SimpleNamespace(is_subagent=False, _last_user_text=lambda _: "", pending_clarification=first)
    with active_agent(agent, Conversation()):
        result = asyncio.run(AskUser().execute({
            "question": "选哪个对象？", "missing_information": "对象", "reason": "无法确定",
            "options": [{"label": v, "value": v} for v in ("第一项", "第二项")],
        }))
    assert result.code == "clarification_pending" and agent.pending_clarification is first


def test_image_decode_modes_share_lock_and_restore_setting(tmp_path, monkeypatch):
    from PIL import ImageFile

    before = ImageFile.LOAD_TRUNCATED_IMAGES
    (tmp_path / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 20)
    tool = images.ReadImage(tmp_path)
    states = []

    def decode(_):
        assert images._TRUNCATED_DECODE_LOCK.locked()
        states.append(ImageFile.LOAD_TRUNCATED_IMAGES)
        if len(states) == 1:
            raise OSError("strict failure")
        return 1, 1, 0

    monkeypatch.setattr(tool, "_decode", decode)
    result = asyncio.run(tool._execute({"path": "a.png"}))
    assert not result.is_error and states == [before, True]
    assert ImageFile.LOAD_TRUNCATED_IMAGES is before


def test_size_limit_precedes_pattern_compile(tmp_path):
    result = search.grep_sync({"pattern": "[" * 1001, "path": str(tmp_path)})
    assert result.code == "size_limit"


def test_search_rechecks_changed_parent_even_for_an_existing_file_list(tmp_path):
    root = tmp_path / "project"
    folder = root / "sub"
    folder.mkdir(parents=True)
    candidate = folder / "data.txt"
    candidate.write_text("inside", encoding="utf-8")
    files = [str(candidate)]
    assert "inside" in search.grep_sync({"path": str(root), "pattern": "inside"}, files).content
    other = tmp_path / "other"
    other.mkdir()
    (other / "data.txt").write_text("outside", encoding="utf-8")
    candidate.unlink()
    folder.rmdir()
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(other), str(folder))
    else:
        folder.symlink_to(other, target_is_directory=True)
    try:
        assert not search._clean_relative(root, candidate)
        result = search.grep_sync({"path": str(root), "pattern": "outside"}, files)
        assert not result.is_error and "outside" not in result.content
    finally:
        if sys.platform == "win32":
            folder.rmdir()
        else:
            folder.unlink()


def test_reference_search_stops_at_global_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(search, "MAX_RESULTS", 1)
    target = tmp_path / "one.py"
    target.write_text("word\nword\nword\n", encoding="utf-8")

    def files():
        yield str(target)
        pytest.fail("the reference budget was already exhausted")

    result = search.grep_sync({"pattern": "word", "references": True, "path": str(tmp_path)}, files())
    assert result.truncated and not result.is_error
