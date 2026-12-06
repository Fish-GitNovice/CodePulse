import asyncio

from codepulse.compact import ContextManager, new_session_runtime
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolResultBlock, ToolUseBlock
from codepulse.compact.layer1 import offload_and_snip


class SummaryProvider:
    name = "test"
    model = "summary"
    context_window = 200_000

    def __init__(self):
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        yield TextDelta("<summary>保留了任务目标和最近工具结果。</summary>")
        yield StreamEnd()


def test_tool_result_spill_is_utf8_safe_and_idempotent(tmp_path):
    runtime = new_session_runtime(tmp_path)
    content = "中文内容\n" * 20_000
    messages = [Message(role="user", content="x", tool_results=[ToolResultBlock("call-1", content)])]

    first, count = offload_and_snip(messages, runtime)
    second, count_again = offload_and_snip(messages, runtime)

    assert count == 1
    assert count_again == 0
    assert first[0].tool_results[0].content == second[0].tool_results[0].content
    assert messages[0].tool_results[0].content == content
    path = runtime.tool_results_dir / "call-1"
    assert path.read_bytes().decode("utf-8") == content


def test_manual_compact_keeps_recovery_and_recent_tail(tmp_path):
    provider = SummaryProvider()
    runtime = new_session_runtime(tmp_path)
    conversation = Conversation()
    # 压缩必须真的变小才会替换，所以前面要有一段可被摘要掉的历史；
    # 只有末尾那几条短消息时 keep_start() 会退到 0，替换反而变长。
    for index in range(20):
        conversation.add_user(f"旧输入 {index}：" + "u" * 6000)
    conversation.add_user("任务目标")
    conversation.add_assistant("读取文件", [ToolUseBlock("read-1", "read", {"path": "missing.txt"})])
    conversation.add_tool_results([ToolResultBlock("read-1", "读取失败")])
    conversation.add_user("继续")

    async def run():
        manager = ContextManager(provider, runtime)
        await manager.acompact(conversation, [{"name": "read", "description": "读取文件"}])

    asyncio.run(run())
    assert len(provider.requests) == 1
    assert provider.requests[0].tools == []
    assert "<context-summary>" in conversation.history[0].content
    assert "当前可用工具" in conversation.history[0].content
    assert conversation.history[-1].content == "继续"
    # 最近一轮工具对必须完整保留，不能被摘要吃进历史里。
    assert conversation.history[-2].tool_results[0].tool_use_id == "read-1"


def test_compact_summary_is_stamped_with_created_at(tmp_path):
    """压缩替换消息必须带 created_at：缺了会被桌面端重放画成 "--:--"。"""
    provider = SummaryProvider()
    runtime = new_session_runtime(tmp_path)
    conversation = Conversation()
    for index in range(20):
        conversation.add_user(f"旧输入 {index}：" + "u" * 6000)
    conversation.add_user("任务目标")

    async def run():
        manager = ContextManager(provider, runtime)
        await manager.acompact(conversation, [])

    asyncio.run(run())
    assert conversation.history[0].created_at is not None


def test_read_cache_can_be_cleared_after_compaction(tmp_path):
    from codepulse.agent import Agent
    from codepulse.tool import new_default_registry

    sample = tmp_path / "app.py"
    sample.write_text("x = 1\n", encoding="utf-8")
    registry = new_default_registry(tmp_path)
    agent = Agent(SummaryProvider(), registry, "system")

    async def check():
        first = await registry.execute("read", {"path": "app.py"})
        assert "x = 1" in first.content
        second = await registry.execute("read", {"path": "app.py"})
        assert second.code == "already_read"
        agent._clear_read_cache()
        third = await registry.execute("read", {"path": "app.py"})
        assert third.code != "already_read" and "x = 1" in third.content

    asyncio.run(check())


def test_successful_compaction_counts_once(tmp_path):
    """真压缩成功才计一次：卡片标题的「已压缩 N 次」读的就是这个数。"""
    provider = SummaryProvider()
    runtime = new_session_runtime(tmp_path)
    conversation = Conversation()
    for index in range(20):
        conversation.add_user(f"旧输入 {index}：" + "u" * 6000)
    conversation.add_user("任务目标")
    assert conversation.compactions == 0

    async def run():
        manager = ContextManager(provider, runtime)
        assert await manager.acompact(conversation, []) is True

    asyncio.run(run())
    assert conversation.compactions == 1


def test_abandoned_compaction_is_not_counted(tmp_path):
    """没有可压缩的更早历史时不算压过——否则次数会凭空涨。"""
    provider = SummaryProvider()
    runtime = new_session_runtime(tmp_path)
    conversation = Conversation()
    conversation.add_user("只有这一句，没有更早的历史")

    async def run():
        manager = ContextManager(provider, runtime)
        assert await manager.acompact(conversation, []) is False

    asyncio.run(run())
    assert conversation.compactions == 0


def test_compaction_clips_oversized_attachment_and_survives_deep_paths(tmp_path):
    from codepulse.mutations import win_long_path
    from codepulse.tool import new_default_registry

    deep_project = tmp_path / ("d" * max(16, 185 - len(str(tmp_path))))
    deep_project.mkdir(parents=True)
    runtime = new_session_runtime(deep_project)
    provider = SummaryProvider()
    conversation = Conversation()
    conversation.add_user("分析大附件", attachment_context="START-" + ("A" * 40_000) + "-END")
    for index in range(20):
        conversation.add_user(f"后续问题 {index}：" + "u" * 6000)
    huge_output = "LINE\n" * 15_000
    conversation.add_user("总结前面所有结果")
    spilled, count = offload_and_snip(
        [Message(role="user", content="x", tool_results=[ToolResultBlock("call-deep", huge_output)])],
        runtime,
    )
    assert count == 1
    spilled_path = runtime.tool_results_dir / "call-deep"
    assert win_long_path(spilled_path).exists()

    registry = new_default_registry(deep_project)
    read_back = asyncio.run(registry.execute("read", {"path": str(spilled_path), "offset": 1, "limit": 5}))
    assert not read_back.is_error and "LINE" in read_back.content

    assert asyncio.run(ContextManager(provider, runtime).acompact(conversation, [])) is True
    summary_input = provider.requests[0].messages[0].content
    assert "START-" in summary_input and "-END" in summary_input and "原文共" in summary_input
    assert len(summary_input) < 160_000
