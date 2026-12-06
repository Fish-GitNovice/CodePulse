"""Regression tests for prompt-cache stability, incremental caches, and loop overhead fixes."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import codepulse.conversation as conv_module
from codepulse.compact import ContextManager, new_session_runtime
from codepulse.compact.layer1 import WRITE_ELIDE_MIN_CHARS
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.session.controller import SessionController
from codepulse.tool import Result, new_default_registry
from codepulse.verification import CompletionTracker


def test_conversation_estimate_tokens_reuses_unit_cache_for_projected_messages(monkeypatch):
    conv = Conversation()
    for i in range(5):
        conv.add_user(f"历史消息 {i}：" + "中" * 100)
    # Prime incremental cache
    base = conv.units()
    assert base > 0

    spy = Mock(wraps=conv_module._message_units_detailed)
    monkeypatch.setattr(conv_module, "_message_units_detailed", spy)

    # Shifted projection (e.g. prepended active skill block) + one replaced tail message
    prepended = Message("user", "skill block")
    projected = [prepended, *conv.history[:-1], Message("user", "replaced tail")]

    est = conv.estimate_tokens(projected)
    assert est > 0
    # Only the 2 brand-new Message objects should be scanned; the 4 shared history messages hit cache.
    assert spy.call_count == 2


def test_session_controller_reuses_execution_journal_and_prefix_cache(tmp_path, monkeypatch):
    controller = SessionController(tmp_path)
    try:
        registry = new_default_registry(tmp_path)
        provider = SimpleNamespace(name="offline", model="offline", context_window=128000)
        a1 = controller.create_agent(provider, registry, "sys")
        a2 = controller.create_agent(provider, registry, "sys")
        assert a1.execution_journal is a2.execution_journal

        journal: ExecutionJournal = a1.execution_journal
        conv = Conversation()
        for i in range(4):
            conv.add_user(f"msg-{i}")
        run1 = journal.begin(conv.messages(), {"task_goal": "g1"})
        journal.checkpoint(run1, conv.messages(), status="completed")

        put_spy = Mock(wraps=journal.messages._put)
        monkeypatch.setattr(journal.messages, "_put", put_spy)

        conv.add_user("msg-4")
        journal.begin(conv.messages(), {"task_goal": "g2"})
        # Only the final shared entry (index 3) and new entry (index 4) are re-hashed (2 * 2 puts = 4),
        # instead of hashing all 5 messages (10 puts).
        assert put_spy.call_count == 4
    finally:
        controller.close()


def test_context_manager_defers_write_elision_under_low_pressure_to_keep_prompt_cache(tmp_path):
    body = "x" * (WRITE_ELIDE_MIN_CHARS + 200)
    conv = Conversation()
    for i in range(4):
        raw = json.dumps({"path": f"f{i}.py", "content": body}, ensure_ascii=False)
        conv.history.append(Message("assistant", "", tool_uses=[ToolUseBlock(f"w{i}", "write", {"path": f"f{i}.py", "content": body}, raw)]))
        conv.history.append(Message("user", "", tool_results=[ToolResultBlock(f"w{i}", "ok", False)]))

    # Large window -> low context pressure -> keep write payloads verbatim for Prompt Cache stability
    provider_large = SimpleNamespace(context_window=200_000)
    runtime_large = new_session_runtime(tmp_path)
    mgr_large = ContextManager(provider_large, runtime_large)
    projected_low, _ = mgr_large.prepare_messages(conv)
    writes_low = [m.tool_uses[0] for m in projected_low if m.tool_uses]
    assert writes_low[0].input["content"] == body

    # Small window -> high context pressure (>= auto_threshold // 2) -> elide older writes
    provider_small = SimpleNamespace(context_window=4_000)
    runtime_small = new_session_runtime(tmp_path)
    mgr_small = ContextManager(provider_small, runtime_small)
    projected_high, _ = mgr_small.prepare_messages(conv)
    writes_high = [m.tool_uses[0] for m in projected_high if m.tool_uses]
    assert "已写入" in writes_high[0].input["content"]
    assert runtime_small.replacements.mutations_elided is True


def test_completion_tracker_caches_assessment_and_isolates_caller_mutations(tmp_path):
    tracker = CompletionTracker(tmp_path)
    call = ToolCallComplete("c1", "write", {"path": "a.py"})
    tracker.observe(call, Result("ok", False), read_only=False)

    first = tracker.assessment()
    first["goal"] = {"original": "mutated-by-caller"}
    second = tracker.assessment()
    assert "goal" not in second
    assert second["status"] == first["status"]

    # Invalidation must recompute after state changes
    tracker.invalidate_restored_evidence()
    third = tracker.assessment()
    assert third["status"] == "partial"


def test_proactive_hierarchical_summary_runs_halves_in_parallel(tmp_path):
    active = 0
    peak = 0

    async def run():
        gate = asyncio.Event()

        class ParallelSummaryProvider:
            name = model = "offline"
            context_window = 16_000

            async def stream(self, request):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                if active >= 2:
                    gate.set()
                try:
                    await asyncio.wait_for(gate.wait(), timeout=0.5)
                except TimeoutError:
                    pass
                active -= 1
                yield TextDelta("<summary>chunk summary</summary>")
                yield StreamEnd(stop_reason="stop")

        provider = ParallelSummaryProvider()
        manager = ContextManager(provider, new_session_runtime(tmp_path))
        # Exceeds single-request summary budget (~10k) -> proactive split (error is None)
        messages = [Message("user", f"turn-{i} " + "中" * 4_000) for i in range(4)]
        return await manager.request_summary(messages)

    result = asyncio.run(run())
    assert "chunk summary" in result
    assert peak >= 2


def test_read_cache_isolates_parent_and_subagent_conversations(tmp_path):
    from codepulse.agent.context import active_agent
    from codepulse.permission.sandbox import PathSandbox
    from codepulse.tool.files import ReadFile

    target = tmp_path / "shared.py"
    target.write_text("print('hello')\n", encoding="utf-8")
    reader = ReadFile(tmp_path, sandbox=PathSandbox(tmp_path))

    parent_agent = SimpleNamespace(context_manager=SimpleNamespace(runtime=new_session_runtime(tmp_path)))
    child_agent = SimpleNamespace(context_manager=SimpleNamespace(runtime=new_session_runtime(tmp_path)))
    parent_conv = Conversation([Message("user", "parent")])
    child_conv = Conversation([Message("user", "child")])

    async def run():
        with active_agent(child_agent, child_conv):
            r_child_1 = await reader.execute({"path": str(target)})
            r_child_2 = await reader.execute({"path": str(target)})
        with active_agent(parent_agent, parent_conv):
            r_parent_1 = await reader.execute({"path": str(target)})
            r_parent_2 = await reader.execute({"path": str(target)})
        return r_child_1, r_child_2, r_parent_1, r_parent_2

    c1, c2, p1, p2 = asyncio.run(run())
    assert c1.code == "ok" and "hello" in c1.content
    assert c2.code == "already_read"
    # Parent conversation has never read shared.py -> must NOT be blocked by child's cache!
    assert p1.code == "ok" and "hello" in p1.content
    assert p2.code == "already_read"


def test_usage_categories_reuses_conversation_unit_cache(monkeypatch):
    from codepulse.compact.token import usage_categories
    from codepulse.llm import Request, System

    conv = Conversation()
    for i in range(6):
        conv.add_user(f"历史 {i}：" + "测" * 80)
    conv.units()

    spy = Mock(wraps=conv_module._message_units_detailed)
    monkeypatch.setattr(conv_module, "_message_units_detailed", spy)

    req = Request(messages=list(conv.history), system=System(stable="sys", environment="env"))
    cats = usage_categories(req, conv)
    assert cats["history"] > 0
    assert spy.call_count == 0


def test_scoped_instructions_caches_by_stat_and_invalidates_on_change(tmp_path, monkeypatch):
    import codepulse.memory.instructions as instr_mod
    from codepulse.prompt.scoped import ScopedInstructions

    sub = tmp_path / "pkg" / "mod"
    sub.mkdir(parents=True)
    f1 = sub / "a.py"
    f2 = sub / "b.py"
    f1.write_text("x = 1\n", encoding="utf-8")
    f2.write_text("y = 2\n", encoding="utf-8")

    scoped = ScopedInstructions(tmp_path)
    spy = Mock(wraps=instr_mod.load_instructions)
    monkeypatch.setattr(instr_mod, "load_instructions", spy)

    first = scoped.load(str(f1))
    second = scoped.load(str(f2))
    assert first == second and first[1] == ""
    assert spy.call_count == 1

    # Adding a directory-level CODEPULSE.md must immediately invalidate the cache.
    rule = sub / "CODEPULSE.md"
    rule.write_text("只允许纯函数\n", encoding="utf-8")
    third = scoped.load(str(f1))
    assert "只允许纯函数" in third[1]
    assert spy.call_count == 2

    # Unchanged rule hits cache on second file in same directory.
    fourth = scoped.load(str(f2))
    assert fourth == third
    assert spy.call_count == 2


def test_lazy_review_provider_defers_client_creation_until_stream(monkeypatch):
    from codepulse.config import ProviderConfig
    from codepulse.desktop.shell import desktop_loop

    created = []

    class FakeRaw:
        name = model = "fake"
        context_window = 128000

        async def stream(self, request):
            yield TextDelta('{"suffix":""}')
            yield StreamEnd(stop_reason="stop")

        async def aclose(self):
            pass

    def fake_new_provider(cfg):
        created.append(cfg)
        return FakeRaw()

    async def fake_pool(raw, cfg, pool, leases):
        return False

    monkeypatch.setattr(desktop_loop, "new_provider", fake_new_provider)
    monkeypatch.setattr(desktop_loop, "pool_provider_client", fake_pool)

    cfg = ProviderConfig("t", "openai-compat", "k", "m1", max_output_tokens=1024)
    lazy = desktop_loop._LazyReviewProvider(cfg, pool=None, leases=[])
    assert created == []

    async def run():
        # Closing an unused lazy provider must not instantiate a client.
        await lazy.aclose()
        assert created == []
        # Streaming materializes it once and reuses it.
        chunks = [ev async for ev in lazy.stream(SimpleNamespace())]
        assert len(created) == 1 and chunks
        await lazy.aclose()

    asyncio.run(run())


def test_desktop_turn_streams_immediately_without_blocking_reply_review_by_default(tmp_path, monkeypatch):
    import queue
    from codepulse.config import ProviderConfig
    from codepulse.conversation import Conversation
    from codepulse.desktop.shell import desktop_loop
    from codepulse.permission import PermissionEngine

    monkeypatch.delenv("CODEPULSE_REPLY_REVIEW", raising=False)
    created_configs = []

    class FakeProvider:
        name = model = "qwen3.6-flash"
        context_window = 128000
        _max_output_tokens = 4096

        async def stream(self, request):
            yield TextDelta("已为你修复并验证完成。")
            yield StreamEnd(stop_reason="end_turn")

        async def aclose(self):
            pass

    def fake_new_provider(cfg):
        created_configs.append(cfg)
        return FakeProvider()

    monkeypatch.setattr(desktop_loop, "new_provider", fake_new_provider)
    monkeypatch.setattr(desktop_loop, "PermissionEngine", lambda cwd, **kw: PermissionEngine(cwd, user_dir=tmp_path / "home", **kw))
    monkeypatch.setattr(desktop_loop, "DesktopMCP", lambda *a, **k: SimpleNamespace(
        manager=SimpleNamespace(servers=[], clients={}, errors={}),
        connection_key=lambda: "offline",
        can_reuse=lambda r: True,
        reuse=lambda r: None,
        connect=lambda: asyncio.sleep(0),
        close=lambda: asyncio.sleep(0),
    ))
    cfg = ProviderConfig("test", "openai-compat", "k", "qwen3.6-flash")
    worker = SimpleNamespace(
        project=tmp_path,
        providers=[cfg],
        provider_index=0,
        conversation=Conversation(),
        session_id="no-review-stall",
        messages=queue.Queue(),
        permission_mode="default",
        _ask_permission=lambda _r: None,
    )
    worker.conversation.add_user("你好")
    desktop_loop.TurnRunner._run_turn(worker)
    # Ordinary replies skip _LazyReviewProvider & _LazySummaryProvider, so only 1 client is built.
    assert len(created_configs) == 1
    model_texts = [ev[1].text for ev in list(worker.messages.queue) if ev[0] == "event" and ev[1].text]
    assert "".join(model_texts) == "已为你修复并验证完成。"

    # Explicit opt-out CODEPULSE_REPLY_REVIEW=0 never invokes review even on TAIL_RISK suffixes.
    monkeypatch.setenv("CODEPULSE_REPLY_REVIEW", "0")
    created_configs.clear()

    class PoliteProvider(FakeProvider):
        async def stream(self, request):
            yield TextDelta("有需要随时告诉我。")
            yield StreamEnd(stop_reason="end_turn")

    monkeypatch.setattr(desktop_loop, "new_provider", lambda cfg: (created_configs.append(cfg) or PoliteProvider()))
    worker2 = SimpleNamespace(
        project=tmp_path,
        providers=[cfg],
        provider_index=0,
        conversation=Conversation(),
        session_id="no-review-opt-out",
        messages=queue.Queue(),
        permission_mode="default",
        _ask_permission=lambda _r: None,
    )
    worker2.conversation.add_user("你好")
    desktop_loop.TurnRunner._run_turn(worker2)
    assert len(created_configs) == 1
    model_texts2 = [ev[1].text for ev in list(worker2.messages.queue) if ev[0] == "event" and ev[1].text]
    assert "".join(model_texts2) == "有需要随时告诉我。"


def test_lazy_summary_provider_defers_client_until_compaction_stream(monkeypatch):
    from codepulse.config import ProviderConfig
    from codepulse.desktop.shell import desktop_loop

    created = []
    shared = SimpleNamespace(timeout=600.0, max_retries=0)

    class FakeRaw:
        name = model = "qwen3.6-flash"
        context_window = 128000
        _client = shared

        async def stream(self, request):
            yield TextDelta("summary")
            yield StreamEnd(stop_reason="stop")

    monkeypatch.setattr(desktop_loop, "summary_provider_for", lambda cfg: (created.append(cfg) or FakeRaw()))
    monkeypatch.setattr(desktop_loop, "pool_provider_client", lambda raw, cfg, pool, leases: asyncio.sleep(0, result=False))

    cfg = ProviderConfig("test", "openai-compat", "k", "qwen3.6-flash", summary_model="qwen3.6-flash-lite")
    lazy = desktop_loop._LazySummaryProvider(cfg, cfg, pool=None, leases=[], shared_client=shared)
    assert created == []
    assert lazy._client is shared

    async def check():
        await lazy.aclose()
        assert created == []
        chunks = [ev async for ev in lazy.stream(SimpleNamespace())]
        assert len(created) == 1 and chunks

    asyncio.run(check())


def test_desktop_tool_loading_chooses_full_for_normal_sets_and_adaptive_for_bloated(tmp_path, monkeypatch):
    from codepulse.desktop.shell.desktop_loop import _desktop_tool_loading
    from codepulse.tool import BaseTool, Result, new_default_registry

    monkeypatch.delenv("CODEPULSE_TOOL_LOADING", raising=False)
    reg = new_default_registry(tmp_path)
    wide_prov = SimpleNamespace(context_window=128_000)
    narrow_prov = SimpleNamespace(context_window=32_000)
    assert _desktop_tool_loading(reg, wide_prov) == "full"
    assert _desktop_tool_loading(reg, narrow_prov) == "adaptive"

    monkeypatch.setenv("CODEPULSE_TOOL_LOADING", "adaptive")
    assert _desktop_tool_loading(reg, wide_prov) == "adaptive"
    monkeypatch.delenv("CODEPULSE_TOOL_LOADING", raising=False)

    class FatTool(BaseTool):
        def __init__(self, idx: int):
            self.name = f"mcp__rea__fn_{idx:03}"
            self.description = "heavy schema tool " * 5
            self.parameters = {"type": "object", "properties": {"p": {"type": "string", "description": "x" * 1800}}}

        async def execute(self, **kwargs):
            return Result("ok")

    for i in range(25):
        reg.register(FatTool(i))
    assert _desktop_tool_loading(reg, wide_prov) == "adaptive"


