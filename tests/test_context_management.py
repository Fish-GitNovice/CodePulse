"""Context compaction failure, budget and Agent integration regressions."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from codepulse.agent import Agent
from codepulse.compact import ContextCompactionError, ContextManager, new_session_runtime
from codepulse.compact.layer1 import offload_and_snip
from codepulse.compact.manager import keep_start
from codepulse.compact.recovery import build_recovery_attachment
from codepulse.compact.const import SUMMARY_MAX_RETRIES
from codepulse.command import parse
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.llm.errors import NetworkError, PromptTooLongError, RateLimitError, ResponseIncompleteError
from codepulse.llm.validator import resolve_context_window
from codepulse.tool import new_default_registry
from codepulse.tui.commands import new_command_registry


class ScriptProvider:
    name = "test"
    model = "test"
    context_window = 100_000

    def __init__(self, scripts):
        self.scripts = scripts
        self.requests = []

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            if isinstance(event, BaseException):
                raise event
            yield event


SUMMARY = [TextDelta("<analysis>不要保留分析</analysis><summary>任务目标、约束与待办。</summary>"), StreamEnd()]


def test_usage_anchor_includes_anthropic_cache_and_avoids_openai_double_count():
    conv = Conversation()
    conv.add_user("旧输入")
    conv.add_assistant("旧回答")
    conv.update_usage(100, 20, 300, 40)
    assert conv.estimate_tokens() == 460
    conv.add_user("x" * 35)
    assert conv.estimate_tokens() == 470
    conv.update_usage(400, 20, 300, input_includes_cache=True)
    assert conv.estimate_tokens() == 420
    conv.replace_messages([Message("user", "x" * 35)])
    assert conv.estimate_tokens() == 10


def test_layer1_aggregate_budget_freezes_decisions(tmp_path):
    runtime = new_session_runtime(tmp_path)
    blocks = [ToolResultBlock(str(i), "x" * 45_000) for i in range(5)]
    original = [Message("user", "", tool_results=blocks)]
    first, count = offload_and_snip(original, runtime)
    assert count == 2
    assert sum(len(b.content.encode()) for b in first[0].tool_results) < 200_000
    repeated, count = offload_and_snip(original, runtime)
    assert count == 0 and repeated == first
    assert repeated[0].tool_results[0].content is first[0].tool_results[0].content
    assert all(b.content == "x" * 45_000 for b in original[0].tool_results)


def test_failed_spill_retries_without_losing_raw_result(tmp_path):
    runtime = new_session_runtime(tmp_path)
    (tmp_path / ".codepulse").write_text("blocks directory creation")
    messages = [Message("user", "", tool_results=[ToolResultBlock("a", "x" * 64_001)])]
    prepared, count = offload_and_snip(messages, runtime)
    assert count == 0 and prepared == messages
    assert not runtime.replacements.seen_ids
    (tmp_path / ".codepulse").unlink()
    assert offload_and_snip(messages, runtime)[1] == 1


def test_concurrent_spill_has_one_stable_decision(tmp_path):
    runtime = new_session_runtime(tmp_path)
    messages = [Message("user", "", tool_results=[ToolResultBlock("a", "中" * 64_001)])]
    with ThreadPoolExecutor(max_workers=8) as pool:
        outputs = list(pool.map(lambda _: offload_and_snip(messages, runtime), range(20)))
    assert sum(count for _, count in outputs) == 1
    previews = [items[0].tool_results[0].content for items, _ in outputs]
    assert all(text is previews[0] for text in previews)


def test_unsafe_tool_ids_cannot_collide_or_escape(tmp_path):
    runtime = new_session_runtime(tmp_path)
    messages = [Message("user", "", tool_results=[ToolResultBlock("a/b", "x" * 65_000), ToolResultBlock("a_b", "y" * 65_000)])]
    _, count = offload_and_snip(messages, runtime)
    assert count == 2
    files = list(runtime.tool_results_dir.iterdir())
    assert len(files) == 2 and all(path.parent == runtime.tool_results_dir for path in files)
    assert {path.read_text() for path in files} == {"x" * 65_000, "y" * 65_000}


def test_recent_tail_keeps_both_minima_and_call_owner():
    messages = [Message("user", "old"), Message("assistant", "old"), Message("user", "read"),
                Message("assistant", "", tool_uses=[ToolUseBlock("a", "read")]),
                Message("user", "", tool_results=[ToolResultBlock("a", "x" * 35_000)]),
                Message("assistant", "ok"), Message("user", "continue"), Message("assistant", "ok"), Message("user", "latest")]
    assert keep_start(messages) == 3
    assert len(messages[keep_start(messages):]) >= 5


@pytest.mark.parametrize("events", [[TextDelta("partial")], [TextDelta("<analysis>unfinished") , StreamEnd()], [StreamEnd()], [ToolCallComplete("a", "run"), StreamEnd()]])
def test_bad_summary_preserves_history_and_manual_does_not_trip_fuse(tmp_path, events):
    provider = ScriptProvider([events])
    runtime = new_session_runtime(tmp_path)
    # start == 0（无可压缩前缀）时新语义直接放弃、不发摘要请求；坏摘要要在
    # 有可压缩前缀的样本上才会发生，所以补一段旧历史。
    conv = Conversation([Message("user", "task")]
                        + [Message("user", f"旧输入 {i}：" + "u" * 14000) for i in range(6)])
    before = deepcopy(conv.messages())
    with pytest.raises(ContextCompactionError):
        asyncio.run(ContextManager(provider, runtime).acompact(conv, []))
    assert conv.messages() == before
    assert runtime.auto_compact.consecutive_failures == 0


def test_auto_failure_fuse_manual_bypass_and_reset(tmp_path):
    provider = ScriptProvider([[RuntimeError("offline")]] * 3 + [SUMMARY])
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)
    # 压缩必须真的能变小才会替换，所以样本要有可被摘要替换掉的历史头；
    # 用单条短消息时 keep_start() 会退到 0，压缩恒等于「原历史 + 摘要」。
    conv = Conversation([Message("user", "task")] + [Message("user", f"旧输入 {i}：" + "u" * 6000) for i in range(10)])
    before_all = deepcopy(conv.messages())
    conv.update_usage(70_000)
    async def run():
        for _ in range(4):
            _, _, changed = await manager.aprepare(conv, [])
            assert not changed
        assert len(provider.requests) == 3 and runtime.auto_compact.tripped()
        assert conv.messages() == before_all
        assert await manager.acompact(conv, [], reason="manual")
    asyncio.run(run())
    assert runtime.auto_compact.consecutive_failures == 0
    assert "不要保留分析" not in conv.history[0].content


def test_summary_ptl_partitions_complete_turns_without_discarding_oldest(tmp_path):
    provider = ScriptProvider([[PromptTooLongError("too long")], SUMMARY, SUMMARY])
    messages = []
    for i in range(10):
        messages.extend([Message("user", f"turn-{i}"), Message("assistant", "", tool_uses=[ToolUseBlock(f"call-{i}", "read")]),
                         Message("user", "", tool_results=[ToolResultBlock(f"call-{i}", "ok")])])
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    asyncio.run(manager.request_summary(messages))
    assert [request.messages[0].content.count("tool_use ") for request in provider.requests] == [10, 5, 5]
    covered = ''.join(request.messages[0].content for request in provider.requests[1:])
    assert all(f'turn-{index}' in covered for index in range(10))
    assert all(not request.tools for request in provider.requests)
    for request in provider.requests:
        assert request.messages[0].content.count("tool_use ") == request.messages[0].content.count("tool_result ")


def test_ptl_exhaustion_counts_as_one_auto_failure(tmp_path):
    from codepulse.compact.const import SUMMARY_MAX_REDUCTIONS
    provider = ScriptProvider([[PromptTooLongError("too long")]] * (SUMMARY_MAX_REDUCTIONS + 1))
    runtime = new_session_runtime(tmp_path)
    # 新语义下 keep_start() 会保护最近窗口、start == 0 时直接放弃（不再白跑摘要），
    # 所以样本必须有可被摘要的前缀：5 个旧轮 + 最近用户轮，start 落在第 6 条。
    conv = Conversation([Message("user", f"旧输入 {i}：" + "u" * 14000) if i % 2 == 0
                         else Message("assistant", "a" * 14000)
                         for i in range(10)] + [Message("user", "two")])
    before = deepcopy(conv.history)
    with pytest.raises(ContextCompactionError):
        asyncio.run(ContextManager(provider, runtime).acompact(conv, [], reason="auto"))
    assert len(provider.requests) == SUMMARY_MAX_REDUCTIONS + 1
    assert conv.history == before
    assert runtime.auto_compact.consecutive_failures == 1


def test_real_reduction_retains_latest_request_and_archives_raw_history(tmp_path):
    provider = ScriptProvider([SUMMARY])
    runtime = new_session_runtime(tmp_path)
    conv = Conversation()
    for i in range(20):
        conv.add_user(f"request-{i}:" + "u" * 6000)
        conv.add_assistant("a" * 6000)
    before = conv.estimate_tokens()
    raw = deepcopy(conv.messages())
    _, _, changed = asyncio.run(ContextManager(provider, runtime).aprepare(conv, []))
    assert changed and conv.estimate_tokens() < before // 2
    assert conv.history[-2].content == raw[-2].content
    assert len(conv.history[1:]) >= 5
    archives = list((runtime.root / ".codepulse" / "sessions" / runtime.session_id / "compactions").glob("*.json"))
    assert len(archives) == 1 and len(json.loads(archives[0].read_text(encoding="utf-8"))) == len(raw)


@pytest.mark.parametrize("second_failure", [False, True])
def test_agent_emergency_retries_only_once(tmp_path, second_failure):
    provider = ScriptProvider([[TextDelta("partial"), PromptTooLongError("too long")], SUMMARY,
                               [PromptTooLongError("again")] if second_failure else [TextDelta("finished"), StreamEnd()]])
    # 新语义保护最近用户轮：单条消息的 start == 0 会直接放弃压缩。给一段旧
    # 历史让 start > 0，摘要只替换旧前缀，最近轮原样保留参与重试。
    conv = Conversation([Message("user", f"旧输入 {i}：" + "o" * 14000) if i % 2 == 0
                         else Message("assistant", "a" * 14000)
                         for i in range(6)] + [Message("user", "latest request")])
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path)).run(conv)]
    events = asyncio.run(run())
    assert len(provider.requests) == 3
    assert any(event.reset_text for event in events)
    assert [event.compact.phase for event in events if event.compact] == ["before", "after"]
    assert provider.requests[-1].messages[-1].content == "latest request"
    assert all("partial" not in m.content for m in conv.messages())
    assert bool(events[-1].err) == second_failure


def test_emergency_summary_precheck_preserves_oversized_single_turn(tmp_path, monkeypatch):
    provider = ScriptProvider([[PromptTooLongError("too long")], SUMMARY])
    # Simulate an underestimated initial request to exercise server-side recovery;
    # known oversized requests are now rejected before transport.
    from codepulse import agent as agent_module
    estimate = agent_module.estimate_request
    monkeypatch.setattr(agent_module, 'estimate_request',
                        lambda request, conversation: estimate(request, conversation) if provider.requests else 0)
    conv = Conversation([Message("user", "x" * int(97_000 * 3.5))])
    # Suppress automatic trigger to test the emergency post-compression guard.
    runtime = new_session_runtime(tmp_path)
    runtime.auto_compact.consecutive_failures = 3
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path), context_runtime=runtime).run(conv)]
    events = asyncio.run(run())
    assert len(provider.requests) == 1  # Summary precheck also cannot fit one turn.
    assert isinstance(events[-1].err, ContextCompactionError)


def test_emergency_guard_rejects_oversized_summary_before_committing(tmp_path, monkeypatch):
    provider = ScriptProvider([[PromptTooLongError("too long")], SUMMARY])
    from codepulse import agent as agent_module
    estimate = agent_module.estimate_request
    monkeypatch.setattr(agent_module, 'estimate_request',
                        lambda request, conversation: estimate(request, conversation) if provider.requests else 0)
    # 新语义下最近用户轮永不被摘要，样本要有可压缩的旧前缀（能装进摘要输入
    # 预算）+ 巨大的最近窗口（替换后仍然撞安全预算，守卫路径才触发）。
    conv = Conversation([Message("user", "old " + "o" * 50_000)]
                        + [Message("user", f"turn {i}:" + "x" * 70_000) for i in range(5)])
    original = deepcopy(conv.history)
    runtime = new_session_runtime(tmp_path)
    runtime.auto_compact.consecutive_failures = 3
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path), context_runtime=runtime).run(conv)]
    events = asyncio.run(run())
    assert len(provider.requests) == 2  # Main request + successful summary, no retry.
    assert [event.compact.phase for event in events if event.compact] == ["before", "failed"]
    assert conv.history[:-1] == original and conv.compactions == 0
    assert conv.history[-1].role == "assistant" and "安全预算" in conv.history[-1].turn_error
    assert isinstance(events[-1].err, ContextCompactionError)
    assert "安全预算" in str(events[-1].err)


def test_agent_automatic_status_is_separate_from_saved_reply_and_tool_defs_match(tmp_path):
    provider = ScriptProvider([SUMMARY, [TextDelta("final reply"), StreamEnd(input_tokens=8000, output_tokens=30)]])
    runtime = new_session_runtime(tmp_path)
    registry = new_default_registry(tmp_path)
    conv = Conversation()
    for i in range(20):
        conv.add_user("u" * 6000)
        conv.add_assistant("a" * 6000)
    async def run():
        return [event async for event in Agent(provider, registry, context_runtime=runtime).run(conv)]
    events = asyncio.run(run())
    assert [event.compact.phase for event in events if event.compact] == ["before", "after"]
    assert conv.history[-1].content == "final reply"
    attachment = provider.requests[-1].messages[0].content
    for definition in provider.requests[-1].tools:
        assert definition['name'] in attachment
    assert 'input_schema' not in attachment
    assert conv.estimate_tokens(provider.requests[-1].messages + [conv.history[-1]]) == 8030


def test_legacy_provider_receives_spilled_request_copy(tmp_path):
    class LegacyProvider:
        name = model = "test"
        context_window = 200_000
        seen = None
        async def stream(self, conversation, system="", tools=None):
            self.seen = conversation.messages()
            yield TextDelta("ok")
            yield StreamEnd()
    provider = LegacyProvider()
    raw = "大" * 65_000
    conv = Conversation([Message("user", "task"), Message("assistant", "", tool_uses=[ToolUseBlock("call", "read")]),
                         Message("user", "", tool_results=[ToolResultBlock("call", raw)])])
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path)).run(conv)]
    events = asyncio.run(run())
    assert events[-1].done
    assert "<persisted-output>" in provider.seen[2].tool_results[0].content
    assert conv.history[2].tool_results[0].content == raw


def test_legacy_provider_can_generate_summary(tmp_path):
    class LegacyProvider:
        context_window = 100_000
        async def stream(self, conversation, system="", tools=None):
            assert isinstance(conversation, Conversation) and tools == []
            yield TextDelta("<summary>legacy summary</summary>")
            yield StreamEnd()
    conv = Conversation([Message("user", f"旧输入 {i}：" + "u" * 6000) for i in range(10)])
    assert asyncio.run(ContextManager(LegacyProvider(), new_session_runtime(tmp_path)).acompact(conv, []))


def test_read_snapshots_are_exact_successful_bounded_and_restored_with_schema(tmp_path):
    (tmp_path / "source.txt").write_bytes("中文原文\nsecond line".encode("utf-8"))
    provider = ScriptProvider([[ToolCallComplete("read", "read", {"path": "source.txt"}),
                                ToolCallComplete("failed", "read", {"path": "missing.txt"}), StreamEnd("tool_calls")],
                               [TextDelta("done"), StreamEnd(input_tokens=100, output_tokens=20)]])
    runtime = new_session_runtime(tmp_path)
    registry = new_default_registry(tmp_path)
    conv = Conversation([Message("user", "read")])
    async def run():
        return [event async for event in Agent(provider, registry, context_runtime=runtime).run(conv)]
    events = asyncio.run(run())
    assert events[-1].done
    records = runtime.recovery.recent_files()
    assert len(records) == 1 and records[0].content == "中文原文\nsecond line"
    for index in range(7):
        runtime.recovery.record_file(str(index), "x" * 20_000)
    records = runtime.recovery.recent_files()
    assert [item.path for item in records] == ["6", "5", "4", "3", "2"]
    assert all(item.content.endswith("(content truncated)") and len(item.content) < 17_550 for item in records)
    attachment = build_recovery_attachment(runtime.recovery, registry.definitions(read_only_only=True))
    assert 'input_schema' not in attachment
    assert '工具名称：' in attachment and '、run、' not in attachment


def test_agent_usage_anchor_saved_after_reply(tmp_path):
    provider = ScriptProvider([[TextDelta("x" * 350), StreamEnd(input_tokens=100, output_tokens=20)]])
    conv = Conversation([Message("user", "task")])
    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path)).run(conv)]
    asyncio.run(run())
    assert conv.estimate_tokens() == 120  # Output must not be counted again as a delta.
    conv.add_user("x" * 35)
    assert conv.estimate_tokens() == 130


def test_protocol_defaults_and_command_registry():
    assert resolve_context_window(None, "unknown", "anthropic") == 128_000
    assert resolve_context_window(None, "unknown", "openai") == 128_000
    assert resolve_context_window(100_000, "unknown", "openai") == 100_000
    # 断言真实 registry 索引：别名归一化与"是否接受参数"由它决定，
    # normalize_command 包装层无生产调用者，已删除。
    registry = new_command_registry()
    assert parse("/compact")[0] == "compact"
    assert registry.lookup("config").name == "settings"
    assert registry.lookup("history").name == "resume"
    assert not registry.lookup("compact").accepts_arguments
    assert registry.lookup("permission").accepts_arguments
    assert registry.lookup("unknown-command") is None


# ── 摘要请求的稳定性：输出预算、瞬时重试、截断降级 ──────────────

def test_summary_request_carries_a_real_output_budget(tmp_path):
    """摘要必须把输出预算真的下发下去。

    回归点：SUMMARY_OUTPUT_RESERVE 此前只用来扣减输入，摘要请求吃 provider 的
    max_output_tokens（默认 4096）；长历史写不完就被截断，而 openai-compat 遇到
    length 是直接抛异常，连续三次就把整个会话的自动压缩停掉。
    """
    provider = ScriptProvider([SUMMARY])
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    asyncio.run(manager.request_summary([Message("user", "task")]))
    assert provider.requests[0].max_output_tokens == manager.summary_output_budget
    assert manager.summary_output_budget > 4096


def test_repeated_compaction_does_not_stack_previous_summary_or_send_empty_prefix(tmp_path):
    """多次压缩时旧 <context-summary> 不能被当作用户锚点叠在下一轮摘要前，也不允许把空 prefix 发给摘要模型。"""
    provider = ScriptProvider([SUMMARY])
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)

    # 1. 上一轮压缩产物后紧跟长工具链（中间没有新的纯用户文本）：旧摘要应被并入新摘要，而不是被当成 anchor。
    conv = Conversation([
        Message("user", "<context-summary>\n" + "旧摘要" * 200 + "\n</context-summary>\n\n## 边界提示"),
        Message("assistant", "step1", tool_uses=[ToolUseBlock("c1", "read", {})]),
        Message("user", "", tool_results=[ToolResultBlock("c1", "data " * 8000)]),
        Message("assistant", "step2", tool_uses=[ToolUseBlock("c2", "read", {})]),
        Message("user", "", tool_results=[ToolResultBlock("c2", "data " * 8000)]),
        Message("assistant", "step3", tool_uses=[ToolUseBlock("c3", "read", {})]),
        Message("user", "", tool_results=[ToolResultBlock("c3", "data " * 8000)]),
    ])
    assert asyncio.run(manager.acompact(conv, [], reason="manual"))
    assert len(provider.requests) == 1
    assert "旧摘要" in provider.requests[0].messages[0].content
    assert sum("<context-summary>" in m.content for m in conv.history) == 1

    # 2. start == 1 且唯一前置消息是用户锚点（prefix 为空）：应直接放弃压缩，不发空摘要请求。
    empty_prefix_conv = Conversation([
        Message("user", "最初任务"),
        Message("assistant", "", tool_uses=[ToolUseBlock("u1", "read", {})]),
        Message("user", "", tool_results=[ToolResultBlock("u1", "x" * 35_000)]),
        Message("assistant", "", tool_uses=[ToolUseBlock("u2", "read", {})]),
        Message("user", "", tool_results=[ToolResultBlock("u2", "ok")]),
        Message("assistant", "", tool_uses=[ToolUseBlock("u3", "read", {})]),
        Message("user", "", tool_results=[ToolResultBlock("u3", "ok")]),
    ])
    calls_before = len(provider.requests)
    assert not asyncio.run(manager.acompact(empty_prefix_conv, [], reason="auto"))
    assert len(provider.requests) == calls_before


def test_emergency_compaction_retried_stream_still_recovers_from_transient_error(tmp_path):
    conv = Conversation()
    for i in range(12):
        conv.add_user(f"turn {i}: " + "u" * 6000)
        conv.add_assistant("a" * 6000)
    conv.add_user("最后一句")

    provider = ScriptProvider([
        [PromptTooLongError("too long")],
        [TextDelta("<summary>压缩后摘要</summary>"), StreamEnd()],
        [NetworkError("transient blip after emergency compact")],
        [TextDelta("恢复成功"), StreamEnd()],
    ])
    runtime = new_session_runtime(tmp_path)
    events = asyncio.run(_collect(Agent(provider, new_default_registry(tmp_path), context_runtime=runtime), conv))
    assert not any(event.err for event in events)
    assert conv.history[-1].content == "恢复成功"


async def _collect(agent, conv):
    return [event async for event in agent.run(conv)]


def test_summary_budget_shrinks_with_a_small_window(tmp_path):
    """小窗口模型不能收到超过窗口的输出预算。"""
    manager = ContextManager(ScriptProvider([SUMMARY]), new_session_runtime(tmp_path), context_window=8_000)
    assert manager.summary_output_budget == 2_000


def test_transient_errors_are_retried_before_counting_a_failure(tmp_path, monkeypatch):
    """限流 / 网络抖动在内部退避重试：三次抖动不该停掉整个会话的自动压缩。"""
    monkeypatch.setattr("codepulse.compact.manager.SUMMARY_RETRY_MAX_DELAY", 0.01)
    provider = ScriptProvider([[RateLimitError("429", 0.01)], [NetworkError("reset")], SUMMARY])
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)
    asyncio.run(manager.request_summary([Message("user", "task")]))
    assert len(provider.requests) == 3
    assert runtime.auto_compact.consecutive_failures == 0


def test_transient_exhaustion_counts_as_exactly_one_failure(tmp_path):
    provider = ScriptProvider([[RateLimitError("429", 0.01)]] * (SUMMARY_MAX_RETRIES + 1))
    runtime = new_session_runtime(tmp_path)
    # start == 0 不再发起摘要请求，限流重试要在有可压缩前缀的样本上验证。
    conv = Conversation([Message("user", f"旧输入 {i}：" + "u" * 14000) if i % 2 == 0
                         else Message("assistant", "a" * 14000)
                         for i in range(10)] + [Message("user", "task")])
    with pytest.raises(ContextCompactionError):
        asyncio.run(ContextManager(provider, runtime).acompact(conv, [], reason="auto"))
    assert len(provider.requests) == SUMMARY_MAX_RETRIES + 1
    assert runtime.auto_compact.consecutive_failures == 0


def test_truncated_summary_shrinks_the_input_instead_of_failing(tmp_path):
    """输出被截断时缩小输入重试：同样的输入再试只会再截断一次。"""
    provider = ScriptProvider([[ResponseIncompleteError("length")], SUMMARY, SUMMARY])
    messages = [Message("user", f"turn-{i}") for i in range(6)]
    asyncio.run(ContextManager(provider, new_session_runtime(tmp_path)).request_summary(messages))
    assert [request.messages[0].content.count("turn-") for request in provider.requests] == [6, 3, 3]
    assert all(f'turn-{i}' in ''.join(request.messages[0].content for request in provider.requests[1:]) for i in range(6))


def test_truncated_summary_reports_the_real_cause(tmp_path):
    provider = ScriptProvider([[ResponseIncompleteError("length")]] * 8)
    messages = [Message("user", f"turn-{i}") for i in range(6)]
    with pytest.raises(ContextCompactionError, match="截断"):
        asyncio.run(ContextManager(provider, new_session_runtime(tmp_path)).request_summary(messages))


def test_auto_path_counts_a_refused_compaction_toward_the_fuse(tmp_path):
    """无可压缩前缀是确定性失败。

    同样的输入下一轮还会得到同样的结论。早退已经省掉了白跑的摘要请求（那是
    全应用最贵的一次请求），但确定性失败仍要计入熔断，否则每个 turn 都会重复
    一次压缩失败事件且永不停止。手动路径不计数（由调用方直接看到原因）。
    """
    provider = ScriptProvider([SUMMARY] * 4)
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)
    conv = Conversation([Message("user", "hi"), Message("assistant", "ok")])
    conv.update_usage(90_000)  # 越过自动阈值，但历史短到 keep_start() 退化成 0

    async def run():
        for _ in range(3):
            _, _, changed = await manager.aprepare(conv, [])
            assert not changed
            assert "没有可压缩" in manager.last_error

    asyncio.run(run())
    assert len(provider.requests) == 0  # 早退路径连摘要请求都不发。
    assert runtime.auto_compact.tripped()


def test_fixed_overhead_alone_never_triggers_proactive_compaction(tmp_path):
    """窗口小到「系统提示 + 工具 schema」就超过 input_limit 时，不要压缩。

    这时历史只有一句话，keep_start() == 0，摘要结果必然是「原历史 + 摘要」，
    压缩只增不减。旧逻辑仍然会先发一次摘要请求（全应用最贵的请求），失败后计入
    熔断；小窗口模型上每轮重试，最后把整个会话的自动压缩停掉。
    """
    provider = ScriptProvider([[TextDelta("hi"), StreamEnd()]])
    provider.context_window = 10_000
    conv = Conversation([Message("user", "hello")])

    async def run():
        return [event async for event in Agent(provider, new_default_registry(tmp_path)).run(conv)]

    events = asyncio.run(run())
    # 固定开销本身已超预算：请求注定失败，预算守卫在发出任何请求（包括主请求）
    # 之前就报错，让用户换更大窗口的模型，而不是烧一次注定 400 的 API 调用。
    assert len(provider.requests) == 0
    assert not any(event.compact for event in events)
    assert events[-1].outcome == "failed" and "安全预算" in str(events[-1].err)


def test_auto_compact_fuse_self_heals_after_cooldown_and_below_threshold(tmp_path, monkeypatch):
    from codepulse.compact import state as state_module

    now = [100.0]
    monkeypatch.setattr(state_module.time, "monotonic", lambda: now[0])
    runtime = new_session_runtime(tmp_path)
    for _ in range(3):
        runtime.auto_compact.failed()
    assert runtime.auto_compact.tripped() is True

    # 冷却期未过保持熔断；越过冷却期后放行一次半开试探。
    now[0] += 100.0
    assert runtime.auto_compact.tripped() is True
    now[0] += runtime.auto_compact.cooldown_seconds
    assert runtime.auto_compact.tripped() is False

    # 试探仍失败则重新进入冷却熔断；若上下文已回落到阈值以下也应自动复位。
    runtime.auto_compact.failed()
    assert runtime.auto_compact.tripped() is True
    manager = ContextManager(ScriptProvider([SUMMARY]), runtime)
    small_conv = Conversation([Message("user", "hi"), Message("assistant", "ok")])
    assert manager.should_auto_compact(small_conv, small_conv.messages()) is False
    assert runtime.auto_compact.consecutive_failures == 0
    assert runtime.auto_compact.tripped() is False
