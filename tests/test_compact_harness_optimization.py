"""Acceptance tests for the Harness L0-L4 context compaction optimizations."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path

import pytest

from codepulse.agent import Agent
from codepulse.compact import ContextCompactionError, ContextManager, new_session_runtime
from codepulse.compact import layer1 as layer1_module
from codepulse.compact import manager as compact_module
from codepulse.compact.layer1 import (
    ARCHIVE_REREAD_LIMIT,
    deduplicate_results,
    offload_and_snip,
)
from codepulse.conversation import Conversation
from codepulse.llm import (
    ImageBlock,
    Message,
    StreamEnd,
    TextDelta,
    ToolResultBlock,
    ToolUseBlock,
)
from codepulse.llm.errors import NetworkError, RateLimitError
from codepulse.sessions import Writer, _load_jsonl
from codepulse.tool import new_default_registry


class ScriptProvider:
    name = model = "offline"
    context_window = 200_000
    _max_output_tokens = 4096

    def __init__(self, scripts):
        self.scripts = iter(scripts)
        self.requests = []

    async def stream(self, request):
        self.requests.append(deepcopy(request))
        for item in next(self.scripts):
            if isinstance(item, BaseException):
                raise item
            yield item


def test_l0_tool_results_record_truncation_and_sizes(tmp_path):
    big_file = tmp_path / "big.txt"
    big_file.write_text("\n".join(f"line-{i:04d}-" + ("x" * 60) for i in range(1200)), encoding="utf-8")
    registry = new_default_registry(tmp_path)

    res = asyncio.run(registry.execute("read", {"path": "big.txt"}))
    assert not res.is_error
    assert res.truncated is True
    assert res.raw_size is not None and res.raw_size > 0
    assert res.returned_size == len(res.content)
    assert res.raw_size >= res.returned_size


def test_l2_spill_preserves_middle_error_excerpt(tmp_path):
    content = (
        "START OK\n"
        + ("normal progress line\n" * 4000)
        + "Traceback (most recent call last):\n"
        + "ValueError: critical middle failure code E_42\n"
        + ("more tail padding line\n" * 4000)
        + "END STATUS"
    )
    runtime = new_session_runtime(tmp_path)
    msgs = [Message("user", "", tool_results=[ToolResultBlock("err-mid", content)])]
    prepared, count = offload_and_snip(msgs, runtime)
    assert count == 1
    body = prepared[0].tool_results[0].content
    assert "关键错误信息摘录" in body
    assert "ValueError: critical middle failure code E_42" in body
    assert "完整内容已保存到：" in body


def test_1_archive_failure_never_loses_original(tmp_path, monkeypatch):
    runtime = new_session_runtime(tmp_path)
    raw_text = "原文不能丢失\n" * 15_000
    msgs = [Message("user", "", tool_results=[ToolResultBlock("c1", raw_text)])]

    # Simulate readback verification mismatch on disk write.
    monkeypatch.setattr(layer1_module, "atomic_write_bytes", lambda path, data, **_: Path(path).write_bytes(b"corrupted"))
    prepared, count = offload_and_snip(msgs, runtime)
    assert count == 0
    assert prepared[0].tool_results[0].content == raw_text
    assert not (runtime.tool_results_dir / "c1").exists()

    # L4 archive verification failure preserves original conversation.
    conv = Conversation([Message("user", f"turn-{i} " + ("u" * 6000)) for i in range(20)])
    conv.add_user("最新目标")
    before = deepcopy(conv.history)
    monkeypatch.setattr(compact_module, "_verify_archive_json", lambda *_: False)
    provider = ScriptProvider([[TextDelta("<summary>完整摘要。</summary>"), StreamEnd()]])
    with pytest.raises(ContextCompactionError, match="校验失败"):
        asyncio.run(ContextManager(provider, runtime).acompact(conv, []))
    assert conv.history == before


def test_2_dedup_respects_env_version_mutations_and_archive_verification(tmp_path):
    payload = "数据行\n" * 2000
    # Different env_key must not deduplicate.
    m_env = [
        Message("assistant", "", tool_uses=[ToolUseBlock("r1", "read", {"path": "a.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock("r1", payload, env_key="/ws1")]),
        Message("assistant", "", tool_uses=[ToolUseBlock("r2", "read", {"path": "a.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock("r2", payload, env_key="/ws2")]),
    ]
    assert deduplicate_results(m_env) == m_env

    # Different data_version must not deduplicate.
    m_ver = [
        Message("assistant", "", tool_uses=[ToolUseBlock("r1", "read", {"path": "a.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock("r1", payload, data_version="100:10")]),
        Message("assistant", "", tool_uses=[ToolUseBlock("r2", "read", {"path": "a.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock("r2", payload, data_version="200:10")]),
    ]
    assert deduplicate_results(m_ver) == m_ver

    # Mutation between reads prevents unsafe deduplication.
    m_mut = [
        Message("assistant", "", tool_uses=[ToolUseBlock("r1", "read", {"path": "a.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock("r1", payload)]),
        Message("assistant", "", tool_uses=[ToolUseBlock("w1", "write", {"path": "a.txt", "content": "x"})]),
        Message("user", "", tool_results=[ToolResultBlock("w1", "ok")]),
        Message("assistant", "", tool_uses=[ToolUseBlock("r2", "read", {"path": "a.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock("r2", payload)]),
    ]
    assert deduplicate_results(m_mut) == m_mut

    # L1.3: spilled first result missing on disk must block folding duplicate.
    missing_path = tmp_path / "missing-archive"
    m_missing_archive = [
        Message("assistant", "", tool_uses=[ToolUseBlock("r1", "read", {"path": "a.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock(
            "r1",
            f"<persisted-output>\n完整内容已保存到：{missing_path}\n</persisted-output>",
            raw_hash="abc123",
            archive_path=str(missing_path),
        )]),
        Message("assistant", "", tool_uses=[ToolUseBlock("r2", "read", {"path": "a.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock(
            "r2",
            payload,
            raw_hash="abc123",
        )]),
    ]
    assert deduplicate_results(m_missing_archive) == m_missing_archive

    # Once first archive exists and matches hash, duplicate folds cleanly.
    real_archive = tmp_path / "real-archive"
    real_archive.write_bytes(payload.encode("utf-8"))
    import hashlib
    real_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    m_valid_archive = [
        Message("assistant", "", tool_uses=[ToolUseBlock("r1", "read", {"path": "a.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock(
            "r1",
            f"<persisted-output>\n完整内容已保存到：{real_archive}\n</persisted-output>",
            raw_hash=real_hash,
            archive_path=str(real_archive),
        )]),
        Message("assistant", "", tool_uses=[ToolUseBlock("r2", "read", {"path": "a.txt"})]),
        Message("user", "", tool_results=[ToolResultBlock("r2", payload, raw_hash=real_hash)]),
    ]
    deduped = deduplicate_results(m_valid_archive)
    assert "[重复工具结果]" in deduped[3].tool_results[0].content


def test_3_images_preserved_and_restorable_via_archive_index(tmp_path):
    import base64
    from io import BytesIO
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (8, 8), (20, 120, 220)).save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    user_img = ImageBlock("image/png", b64, "user-ref.png")

    runtime = new_session_runtime(tmp_path)
    conv = Conversation([Message("user", "参考这张原图" + ("a" * 6000), images=[user_img])])
    for i in range(12):
        conv.add_user(f"step-{i} " + ("u" * 6000))
    conv.add_user("最后一步保持对照")

    provider = ScriptProvider([[TextDelta("<summary>保留原图参考与目标。</summary>"), StreamEnd()]])
    assert asyncio.run(ContextManager(provider, runtime).acompact(conv, [])) is True

    index_file = runtime.session_dir / "compactions" / "images" / "index.json"
    assert index_file.exists()
    records = json.loads(index_file.read_text(encoding="utf-8"))
    assert len(records) == 1 and Path(records[0]["path"]).exists()
    assert "历史图片恢复" in conv.history[0].content


def test_4_and_5_targeted_archive_reads_never_rearchived_or_banned(tmp_path):
    runtime = new_session_runtime(tmp_path)
    archive = runtime.tool_results_dir / "orig"
    archive.write_text(("line content\n" * 5000), encoding="utf-8")

    # 5 targeted reads with offset/limit, each > ARCHIVE_REREAD_CHARS (8000).
    chunk = "x" * 10_000
    messages = []
    for idx in range(ARCHIVE_REREAD_LIMIT + 2):
        messages.append(Message("assistant", "", tool_uses=[
            ToolUseBlock(f"r{idx}", "read", {"path": str(archive), "offset": idx * 200 + 1, "limit": 200})
        ]))
        messages.append(Message("user", "", tool_results=[ToolResultBlock(f"r{idx}", chunk)]))

    prepared, spilled = offload_and_snip(messages, runtime)
    assert spilled == 0
    assert [p.name for p in runtime.tool_results_dir.iterdir()] == ["orig"]
    for msg in prepared:
        if msg.tool_results:
            assert msg.tool_results[0].content == chunk
            assert "已停止回传正文" not in msg.tool_results[0].content


def test_6_summary_rejects_missing_explicit_user_constraints(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "legacy")
    runtime = new_session_runtime(tmp_path)
    conv = Conversation()
    conv.add_user("请生成核查报告，必须包含 `CHECK-9921` 并保存为 final_audit.md，不超过 5 条要点。")
    for i in range(15):
        conv.add_user(f"补充上下文 {i}：" + ("u" * 6000))
    conv.add_user("继续执行下一步")
    before = deepcopy(conv.history)

    # First summary drops all explicit constraints -> must reject replacement!
    bad_provider = ScriptProvider([[TextDelta("<summary>讨论了生成核查报告。</summary>"), StreamEnd()]])
    manager = ContextManager(bad_provider, runtime)
    changed = asyncio.run(manager.acompact(conv, [], reason="auto"))
    assert changed is False
    assert conv.history == before
    assert "CHECK-9921" in manager.last_error or "final_audit.md" in manager.last_error

    # Summary preserving constraints succeeds.
    good_provider = ScriptProvider([[
        TextDelta("<summary>目标：生成核查报告，必须包含 CHECK-9921，保存为 final_audit.md，不超过 5 条要点。下一步：继续执行。</summary>"),
        StreamEnd(),
    ]])
    changed2 = asyncio.run(ContextManager(good_provider, runtime).acompact(conv, [], reason="manual"))
    assert changed2 is True
    assert "CHECK-9921" in conv.history[0].content


def test_7_tool_call_and_result_pairs_never_split(tmp_path):
    runtime = new_session_runtime(tmp_path)
    conv = Conversation()
    for i in range(10):
        conv.add_user(f"old-{i} " + ("x" * 6000))
    conv.add_assistant("calling", [ToolUseBlock("t1", "read", {"path": "a.py"})])
    conv.add_tool_results([ToolResultBlock("t1", "result-1 " + ("y" * 30_000))])
    conv.add_user("after")

    provider = ScriptProvider([[TextDelta("<summary>已总结前面内容。</summary>"), StreamEnd()]])
    assert asyncio.run(ContextManager(provider, runtime).acompact(conv, [])) is True
    kept = conv.history[1:]
    assert compact_module._validate_tool_pairs(kept)
    assert any(u.tool_use_id == "t1" for m in kept for u in m.tool_uses)
    assert any(r.tool_use_id == "t1" for m in kept for r in m.tool_results)


def test_8_concurrent_history_mutation_during_compaction_never_lost(tmp_path):
    runtime = new_session_runtime(tmp_path)
    conv = Conversation([Message("user", f"old-{i} " + ("x" * 6000)) for i in range(15)])
    conv.add_user("当前请求")

    class MutatingSummaryProvider:
        name = model = "offline"
        context_window = 200_000
        _max_output_tokens = 4096
        calls = 0

        async def stream(self, request):
            self.calls += 1
            if self.calls == 1:
                # Simulate concurrent user message arriving mid-compaction!
                conv.add_user("并发插入的新要求：千万别丢")
            yield TextDelta("<summary>已完成旧历史摘要。</summary>")
            yield StreamEnd()

    provider = MutatingSummaryProvider()
    changed = asyncio.run(ContextManager(provider, runtime).acompact(conv, []))
    assert changed is True
    assert provider.calls == 2
    assert any("并发插入的新要求：千万别丢" in m.content for m in conv.history)


def test_9_crash_recovery_from_truncated_jsonl_and_uncommitted_archive(tmp_path):
    session_dir = tmp_path / "sess"
    with Writer(session_dir) as writer:
        writer.append(Message("user", "第一轮问题"), sync=True)
        writer.append(Message("assistant", "第一轮回答"), sync=True)
    # Simulate sudden crash leaving a half-written JSON line at EOF.
    jsonl = session_dir / "conversation.jsonl"
    with jsonl.open("ab") as handle:
        handle.write(b'{"role": "user", "content": "half-written')

    _, restored = _load_jsonl(jsonl, "sess")
    assert [m.content for m in restored.messages()] == ["第一轮问题", "第一轮回答"]


def test_10_transient_errors_do_not_trip_auto_compact_fuse(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_module, "SUMMARY_MAX_RETRIES", 0)
    monkeypatch.setattr(compact_module, "SUMMARY_TIMEOUT", 0.05)

    runtime = new_session_runtime(tmp_path)
    conv = Conversation([Message("user", f"old-{i} " + ("x" * 6000)) for i in range(15)])
    conv.add_user("继续")

    # 1. NetworkError x3 must NOT trip fuse.
    for _ in range(3):
        p_net = ScriptProvider([[NetworkError("conn reset")]])
        with pytest.raises(ContextCompactionError):
            asyncio.run(ContextManager(p_net, runtime).acompact(conv, [], reason="auto"))
    assert runtime.auto_compact.consecutive_failures == 0
    assert not runtime.auto_compact.tripped()

    # 2. Long RateLimitError (wrapped into ContextCompactionError) must NOT trip fuse.
    for _ in range(3):
        p_rl = ScriptProvider([[RateLimitError("429", retry_after=3600)]])
        with pytest.raises(ContextCompactionError):
            asyncio.run(ContextManager(p_rl, runtime).acompact(conv, [], reason="auto"))
    assert runtime.auto_compact.consecutive_failures == 0
    assert not runtime.auto_compact.tripped()


def test_l1_l2_shrinking_below_limit_skips_l3_summary(tmp_path):
    # Two identical large reads push total over threshold before dedup,
    # but after L1 dedup (+ L2) total drops well below threshold -> L3 must NOT run!
    payload = "重复只读正文\n" * 6000  # ~42k chars (~16k tokens each)
    conv = Conversation()
    conv.add_user("任务")
    conv.add_assistant("", [ToolUseBlock("r1", "read", {"path": "a.txt"})])
    conv.add_tool_results([ToolResultBlock("r1", payload)])
    conv.add_assistant("", [ToolUseBlock("r2", "read", {"path": "a.txt"})])
    conv.add_tool_results([ToolResultBlock("r2", payload)])
    conv.add_assistant("", [ToolUseBlock("r3", "read", {"path": "a.txt"})])
    conv.add_tool_results([ToolResultBlock("r3", payload)])
    conv.add_user("总结")

    class CountingProvider:
        name = model = "offline"
        context_window = 100_000
        _max_output_tokens = 4096
        summary_calls = 0
        main_calls = 0

        async def stream(self, request):
            if request.system.stable == compact_module.SUMMARY_SYSTEM_PROMPT:
                self.summary_calls += 1
                yield TextDelta("<summary>unexpected</summary>")
            else:
                self.main_calls += 1
                yield TextDelta("done")
            yield StreamEnd()

    provider = CountingProvider()
    runtime = new_session_runtime(tmp_path)
    # Without dedup: 3 * ~24k units = ~72k >= auto_threshold(67k).
    # With L1 dedup: ~24k < 67k -> L3 summary must be skipped!
    events = asyncio.run(_run_agent(provider, tmp_path, conv, runtime))
    assert not any(ev.err for ev in events)
    assert provider.summary_calls == 0
    assert provider.main_calls == 1


async def _run_agent(provider, tmp_path, conv, runtime):
    agent = Agent(provider, new_default_registry(tmp_path), context_runtime=runtime)
    return [event async for event in agent.run(conv)]


def test_l0_oversized_basetool_result_records_archive_path(tmp_path):
    from codepulse.agent.context import active_agent
    from codepulse.tool.base import BaseTool, MAX_CONTENT, Result

    class HugeTool(BaseTool):
        name = "huge"
        read_only = True
        parameters = {"type": "object", "properties": {}, "required": []}

        async def _execute(self, args):
            return Result("A" * (MAX_CONTENT + 5000))

    runtime = new_session_runtime(tmp_path)
    registry = new_default_registry(tmp_path)
    agent = Agent(ScriptProvider([]), registry, context_runtime=runtime)
    tool = HugeTool(tmp_path)
    with active_agent(agent, Conversation()):
        res = asyncio.run(tool.execute({}))
    assert res.truncated is True
    assert res.raw_size == MAX_CONTENT + 5000
    assert res.returned_size == len(res.content)
    assert res.archive_path and Path(res.archive_path).exists()
    assert len(Path(res.archive_path).read_text(encoding="utf-8")) == MAX_CONTENT + 5000

    # L2 must reuse BaseTool's full raw-<digest> archive instead of writing a second truncated file.
    msgs = [Message("user", "", tool_results=[ToolResultBlock("huge-1", res.content, archive_path=res.archive_path)])]
    projected, spilled = offload_and_snip(msgs, runtime)
    assert spilled == 1
    assert res.archive_path in projected[0].tool_results[0].content
    assert [p.name for p in runtime.tool_results_dir.iterdir()] == [Path(res.archive_path).name]


def test_l0_provider_tokenizer_is_wired_into_summary_and_overhead(tmp_path):
    calls = []

    class TokenizerProvider(ScriptProvider):
        def tokenizer(self, text: str) -> int:
            calls.append(len(text))
            return max(1, len(text) // 2)

    provider = TokenizerProvider([[TextDelta("<summary>ok</summary>"), StreamEnd()]])
    runtime = new_session_runtime(tmp_path)
    conv = Conversation([Message("user", f"old-{i} " + ("u" * 6000)) for i in range(15)])
    conv.add_user("latest")
    asyncio.run(ContextManager(provider, runtime).aprepare(conv, [{"name": "read", "description": "x"}]))
    assert calls


def test_l3_no_fixed_875_percent_ceiling_on_large_windows(tmp_path):
    class LargeProvider(ScriptProvider):
        context_window = 1_000_000
        _max_output_tokens = 4096

    runtime = new_session_runtime(tmp_path)
    conv = Conversation([Message("user", f"old-{i} " + ("u" * 6000)) for i in range(15)])
    conv.add_user("latest")
    # 900,000 > 875,000 (old 87.5%), yet >90K headroom remains -> must NOT compact!
    conv.update_usage(900_000)
    provider = LargeProvider([])
    manager = ContextManager(provider, runtime)
    assert manager.should_auto_compact(conv, conv.messages()) is False
    _, _, changed = asyncio.run(manager.aprepare(conv, []))
    assert changed is False and not provider.requests

    # Once usage reaches dynamic budget limit, L3 triggers cleanly.
    conv.update_usage(manager.input_limit(4096))
    assert manager.should_auto_compact(conv, conv.messages()) is True


