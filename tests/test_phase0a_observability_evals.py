"""Phase 0A verification: full auxiliary LLM observability, prefix hashes, dual accounting, and repo eval fixtures."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import runpy
from pathlib import Path
from types import SimpleNamespace

from codepulse.compact import new_session_runtime
from codepulse.compact.manager import ContextManager
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile, harness_profile_scope, is_legacy, is_slim
from codepulse.llm import Message, Request, StreamEnd, System, TextDelta, ToolCallComplete
from codepulse.memory.automatic import AutomaticMemory
from codepulse.memory.extractor import MemoryExtractor
from codepulse.memory.manager import MemoryManager
from codepulse.metrics import report as metrics_report
from codepulse.request_trace import TurnTrace, active_trace, record_transport
from codepulse.session_telemetry import load_session_telemetry
from codepulse.tool.ui_review import ReviewUI
from test_backend_chain import Provider, agent_for


def test_harness_profile_scope_isolates_concurrent_tasks_without_mutating_env(monkeypatch):
    monkeypatch.delenv("CODEPULSE_HARNESS_PROFILE", raising=False)
    seen: dict[str, tuple[str, bool, bool]] = {}

    async def worker(name: str, prof: str, delay: float) -> None:
        with harness_profile_scope(prof):
            await asyncio.sleep(delay)
            seen[name] = (harness_profile(), is_slim(), is_legacy())

    async def run_both() -> None:
        await asyncio.gather(
            worker("slim_task", "slim", 0.02),
            worker("legacy_task", "baseline", 0.01),
            worker("minimal_task", "minimal", 0.015),
        )

    asyncio.run(run_both())
    assert seen["slim_task"] == ("slim", True, False)
    assert seen["legacy_task"] == ("legacy", False, True)
    assert seen["minimal_task"] == ("minimal", True, False)
    assert "CODEPULSE_HARNESS_PROFILE" not in os.environ
    assert harness_profile() == "slim"


def test_trace_three_segment_hashes_and_auxiliary_calls_do_not_clobber_main_prefix(tmp_path):
    trace = TurnTrace(tmp_path, turn_id="t-prefix", metrics_directory=tmp_path / "metrics")
    req1 = Request(
        messages=[Message("user", "hello")],
        system=System(stable="SYS-STABLE"),
        tools=[{"name": "read", "input_schema": {"type": "object"}}],
    )
    rec1 = trace.begin(req1, 1)
    payload1 = {
        "system": "SYS-STABLE",
        "tools": [{"name": "read"}],
        "messages": [{"role": "user", "content": "hello"}],
    }
    record_transport(req1, payload1, "anthropic")
    rec1("response", input_tokens=100, output_tokens=20, usage_available=True, elapsed_ms=50.0)

    # Interleaved auxiliary compact request must not reset main turn's prefix continuity.
    aux_req = Request(messages=[Message("user", "summarize")], system=System(stable="SUMMARY-SYS"), tools=[])
    aux_rec = trace.begin(aux_req, 0, purpose="compact", model="summary-mini", provider="test")
    record_transport(aux_req, {"system": "SUMMARY-SYS", "tools": [], "messages": [{"role": "user", "content": "summarize"}]}, "anthropic")
    aux_rec("response", input_tokens=40, output_tokens=10, usage_available=True, elapsed_ms=25.0)

    # Next main turn request appends one message; shared_input_items should still be 1 (not 0).
    req2 = Request(
        messages=[Message("user", "hello"), Message("assistant", "ok")],
        system=System(stable="SYS-STABLE"),
        tools=[{"name": "read", "input_schema": {"type": "object"}}],
    )
    rec2 = trace.begin(req2, 2)
    payload2 = {
        **payload1,
        "messages": [*payload1["messages"], {"role": "assistant", "content": "ok"}],
    }
    record_transport(req2, payload2, "anthropic")
    rec2("response", input_tokens=120, output_tokens=15, cache_read=80, input_includes_cache=True,
         usage_available=True, cache_read_available=True, elapsed_ms=40.0)
    trace.write("outcome", outcome="answered", iterations=2, duration_ms=150.0)
    trace.close()

    # Late auxiliary write after close() succeeds without leaking open handles.
    trace.write("response", purpose="memory", input_tokens=30, output_tokens=5, usage_available=True, elapsed_ms=12.0)

    records = [json.loads(line) for line in trace.path.read_text(encoding="utf-8").splitlines()]
    main_transports = [r for r in records if r["event"] == "transport" and not r.get("purpose")]
    assert len(main_transports) == 2
    assert main_transports[0]["tools_hash"] == main_transports[1]["tools_hash"]
    assert main_transports[0]["system_stable_hash"] == main_transports[1]["system_stable_hash"]
    assert "history_prefix_hash" in main_transports[1]
    assert main_transports[1]["shared_input_items"] == 1

    # Dual accounting reconciliation between metrics.py and session_telemetry.py.
    m_report = metrics_report(tmp_path / "metrics")
    assert m_report["main_totals"]["input_tokens"] == 220
    assert m_report["main_totals"]["output_tokens"] == 35
    assert m_report["auxiliary_totals"]["input_tokens"] == 40
    assert m_report["auxiliary_totals"]["output_tokens"] == 10
    assert m_report["totals"]["input_tokens"] == 260
    assert m_report["totals"]["output_tokens"] == 45

    tel = load_session_telemetry(tmp_path)
    snap = tel.snapshot(turns=1)
    assert snap.steps == 2
    assert snap.main_tokens == 220 + 35
    # Telemetry reads full requests.jsonl including the late memory record (30 + 5).
    assert snap.auxiliary_tokens == (40 + 10) + (30 + 5)
    assert snap.billable_total_tokens == snap.main_tokens + snap.auxiliary_tokens
    assert snap.auxiliary_requests == 2

    analyze = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "analyze_requests.py"))["analyze"]
    analyzed = analyze(records)
    assert analyzed["prefix_stability"]["adjacent_main_pairs"] == 1
    assert analyzed["prefix_stability"]["tools_hash_changes"] == 0
    assert analyzed["prefix_stability"]["system_stable_hash_changes"] == 0
    assert analyzed["prefix_stability"]["zero_shared_inputs"] == 0
    assert set(analyzed["tokens_by_purpose"]) == {"main", "compact", "memory"}
    assert analyzed["tokens_by_purpose"]["compact"]["input_tokens"] == 40


def test_compaction_summary_records_compact_purpose_in_trace(tmp_path):
    class FakeSummaryProvider:
        context_window = 200_000
        model = "summary-fast"
        name = "test-prov"

        async def stream(self, req):
            yield TextDelta("<summary>保留关键事实 TOKEN-991。</summary>")
            yield StreamEnd(
                stop_reason="end_turn",
                input_tokens=500,
                output_tokens=60,
                cache_read=100,
                input_includes_cache=False,
                usage_available=True,
                cache_read_available=True,
            )

    runtime = new_session_runtime(tmp_path)
    conv = Conversation()
    conv.add_user("请记住关键事实 TOKEN-991")
    for i in range(12):
        conv.add_user(f"step-{i} " + ("x" * 6000))
    conv.add_user("继续")

    mgr = ContextManager(FakeSummaryProvider(), runtime)
    with harness_profile_scope("slim"):
        ok = asyncio.run(mgr.acompact(conv, [], reason="manual"))
    assert ok is True

    req_file = runtime.session_dir / "requests.jsonl"
    assert req_file.is_file()
    rows = [json.loads(line) for line in req_file.read_text(encoding="utf-8").splitlines()]
    compact_responses = [r for r in rows if r["event"] == "response" and r.get("purpose") == "compact"]
    assert len(compact_responses) == 1
    assert compact_responses[0]["input_tokens"] == 500
    assert compact_responses[0]["output_tokens"] == 60
    assert "TOKEN-991" not in req_file.read_text(encoding="utf-8")


def test_ui_review_records_usage_into_active_turn_trace(tmp_path, monkeypatch):
    # Tiny valid 1x1 PNG
    png_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2f0AAAAASUVORK5CYII="
    )
    img = tmp_path / "shot.png"
    img.write_bytes(png_bytes)

    class FakeVisionProvider:
        name = "vision-prov"
        model = "vision-mini"

        async def stream(self, req):
            yield TextDelta('{"status":"reviewed","summary":"布局清晰","issues":[]}')
            yield StreamEnd(
                stop_reason="end_turn",
                input_tokens=320,
                output_tokens=40,
                usage_available=True,
            )

    fake_cfg = SimpleNamespace(
        name="vision-prov",
        model="vision-mini",
        max_output_tokens=2048,
        timeout=30,
        max_retries=0,
        capabilities=frozenset({"vision"}),
        supports=lambda cap: cap == "vision",
    )

    monkeypatch.setattr("codepulse.tool.ui_review.resolve_config_path", lambda *a, **kw: tmp_path / "config.yaml")
    monkeypatch.setattr("codepulse.tool.ui_review.load_effective", lambda *a, **kw: SimpleNamespace(providers=[fake_cfg]))
    monkeypatch.setattr("codepulse.tool.ui_review.background_config", lambda cfg, **kw: cfg)
    monkeypatch.setattr("codepulse.tool.ui_review.replace", lambda cfg, **kw: cfg)
    monkeypatch.setattr("codepulse.tool.ui_review.new_provider", lambda cfg: FakeVisionProvider())

    trace = TurnTrace(tmp_path / "sess", turn_id="t-ui", metrics_directory=tmp_path / "metrics")
    tool = ReviewUI(tmp_path)
    with active_trace(trace):
        result = asyncio.run(tool.execute({"path": str(img), "goal": "检查排版"}))
    trace.close()

    assert not result.is_error
    rows = [json.loads(line) for line in trace.path.read_text(encoding="utf-8").splitlines()]
    ui_resps = [r for r in rows if r["event"] == "response" and r.get("purpose") == "ui_review"]
    assert len(ui_resps) == 1
    assert ui_resps[0]["input_tokens"] == 320
    assert ui_resps[0]["output_tokens"] == 40


def test_memory_extractor_and_automatic_memory_record_memory_purpose(tmp_path):
    class FakeMemProvider:
        name = "mem-prov"
        model = "mem-mini"

        async def stream(self, req):
            yield TextDelta("[]")
            yield StreamEnd(
                stop_reason="end_turn",
                input_tokens=210,
                output_tokens=8,
                usage_available=True,
            )

    mgr = MemoryManager(tmp_path)
    sess_dir = tmp_path / "sess-mem"
    extractor = MemoryExtractor(FakeMemProvider(), mgr, trace_dir=sess_dir, turn_id="t-mem")
    payload = json.dumps([{"role": "user", "content": "请记住我偏好简洁回复"}], ensure_ascii=False)
    asyncio.run(extractor.extract(payload, raise_errors=True))

    rows = [json.loads(line) for line in (sess_dir / "requests.jsonl").read_text(encoding="utf-8").splitlines()]
    mem_resps = [r for r in rows if r["event"] == "response" and r.get("purpose") == "memory"]
    assert len(mem_resps) == 1
    assert mem_resps[0]["input_tokens"] == 210
    assert mem_resps[0]["output_tokens"] == 8

    # AutomaticMemory forwards session_dir on submit()
    fake_cfg = ProviderConfig(
        name="mem-prov",
        protocol="openai-compat",
        model="mem-mini",
        api_key="test-key",
        summary_model="mem-mini",
    )
    sess_dir2 = tmp_path / "sess-auto"
    conv = Conversation()
    conv.add_user("请记住以后默认使用中文")

    async def run_auto() -> None:
        svc = AutomaticMemory(mgr, fake_cfg, provider_factory=lambda _c: FakeMemProvider())
        task = svc.submit(conv, session_dir=sess_dir2, turn_id="t-auto")
        assert task is not None
        await task
        await svc.close()

    asyncio.run(run_auto())
    rows2 = [json.loads(line) for line in (sess_dir2 / "requests.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(r["event"] == "response" and r.get("purpose") == "memory" for r in rows2)


def test_runner_traces_tool_progress_stall_and_spec_repair(tmp_path):
    # 1) ToolProgress stall event is written to requests.jsonl
    from codepulse.agent.progress import StallPolicy

    repeated_calls = [
        [ToolCallComplete(f"c{i}", "read", {"path": "missing.txt"}), StreamEnd(stop_reason="tool_use")]
        for i in range(4)
    ] + [[TextDelta("放弃。"), StreamEnd(stop_reason="end_turn")]]

    agent = agent_for(tmp_path, Provider(repeated_calls))
    agent.stall_policy = StallPolicy.with_limits(failure_rounds=2, failure_warning=1)
    conv = Conversation()
    conv.add_user("读取 missing.txt")

    async def run_stall() -> None:
        async for _ in agent.run(conv):
            pass

    asyncio.run(run_stall())
    rows = [json.loads(line) for line in (agent.context_manager.runtime.session_dir / "requests.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(r["event"] == "tool_progress_warning" for r in rows)
    assert any(r["event"] == "tool_progress_stalled" for r in rows)

    # 2) Legacy spec_repair_triggered event is written without leaking user text
    agent2 = agent_for(tmp_path, Provider([
        [TextDelta("已完成。"), StreamEnd(stop_reason="end_turn")],
        [TextDelta("已完成，包含 SECRET-MARK-99。"), StreamEnd(stop_reason="end_turn")],
    ]))
    conv2 = Conversation()
    conv2.add_user("请回复并必须包含 `SECRET-MARK-99`")

    async def run_spec() -> None:
        with harness_profile_scope("legacy"):
            async for _ in agent2.run(conv2):
                pass

    asyncio.run(run_spec())
    raw2 = (agent2.context_manager.runtime.session_dir / "requests.jsonl").read_text(encoding="utf-8")
    rows2 = [json.loads(line) for line in raw2.splitlines()]
    spec_events = [r for r in rows2 if r["event"] == "spec_repair_triggered"]
    assert len(spec_events) == 1
    assert spec_events[0]["violation_count"] >= 1
    assert "SECRET-MARK-99" not in raw2


def test_repo_coding_eval_suite_fixtures_are_valid_git_repos_and_fail_before_fix(tmp_path):
    from evals.harness.repo_coding import TASKS as REPO_TASKS

    assert len(REPO_TASKS) >= 8
    assert len({t.id for t in REPO_TASKS}) == len(REPO_TASKS)
    for task in REPO_TASKS:
        work = tmp_path / task.id / "work"
        work.mkdir(parents=True)
        task.setup(work)
        assert (work / ".git").is_dir(), f"{task.id} 必须初始化真实 Git 仓库"
        passed, reason = task.check(work, "尚未修复", [], {"permission_requests": 0, "tool_errors": 0})
        assert passed is False, f"{task.id} 初始未修复状态不应通过：{reason}"
