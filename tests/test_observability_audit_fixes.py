"""Regression tests for observability and fault-localization audit fixes (F-01..F-11)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from types import SimpleNamespace

import pytest

from codepulse.agent.agent_tool import AgentTool, SubAgentHost
from codepulse.agent.context import active_agent
from codepulse.conversation import Conversation
from codepulse.desktop.theme.desktop_settings_io import prune_appearance_logs
from codepulse.execution import policy_for
from codepulse.llm import Message, Request, StreamEnd, TextDelta, ThinkingDelta, ToolCallComplete, ToolCallStart
from codepulse.llm.concurrency import concurrency_stats, provider_slot, reset_concurrency_gates
from codepulse.llm.errors import NetworkError, RateLimitError, RequestTimeoutError, UpstreamError
from codepulse.metrics import report as metrics_report
from codepulse.observability import emit_alert, format_prometheus_metrics, reset_alert_state, runtime_metrics_snapshot
from codepulse.request_trace import TurnTrace, error_metadata, record_transport
from codepulse.runtime_logging import DedupRateLimitFilter, _StderrLoggerStream, classify_stderr_level
from codepulse.session_telemetry import load_session_telemetry
from codepulse.sessions import SessionMeta, _reconcile_trailing_tools_from_journal
from codepulse.subagent import Catalog
from codepulse.task import Manager as TaskManager
from codepulse.tool import Registry
from codepulse.tool.base import BaseTool
from test_backend_chain import Provider, agent_for


def test_f01_payload_trace_redacts_nested_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_TRACE_PAYLOAD", "1")
    trace = TurnTrace(tmp_path, turn_id="f01-turn", session_id="sess-1")
    req = Request()
    trace.begin(req, 1)
    record_transport(
        req,
        {
            "input": "hello",
            "password": "top_level_password_value",
            "nested": {
                "nested_password": "plain-password-123",
                "nested_client_secret": "plain-client-secret-456",
                "nested_access_token": "plain-access-token-789",
                "safe_field": "visible-ok",
                "headers": {"Authorization": "Bearer sk-abc123456789012345"},
            },
        },
        "openai",
    )
    payload_path = tmp_path / "payload-trace.jsonl"
    raw = payload_path.read_text(encoding="utf-8")
    for secret in (
        "top_level_password_value",
        "plain-password-123",
        "plain-client-secret-456",
        "plain-access-token-789",
        "sk-abc123456789012345",
    ):
        assert secret not in raw
    row = json.loads(raw.splitlines()[0])
    assert row["session_id"] == "sess-1"
    assert row["trace_id"] == "f01-turn"
    assert row["payload"]["nested"]["safe_field"] == "visible-ok"
    assert row["payload"]["nested"]["nested_password"] == "[redacted]"
    assert row["payload"]["nested"]["nested_client_secret"] == "[redacted]"
    assert row["payload"]["nested"]["nested_access_token"] == "[redacted]"
    assert row["payload"]["nested"]["headers"]["Authorization"] == "<redacted>"


def test_f02_parent_child_trace_and_policy_linkage(tmp_path):
    parent_provider = Provider([])
    parent_agent = agent_for(tmp_path, parent_provider)
    parent_agent.turn_id = "parent-turn-1"
    parent_agent.execution_id = "parent-exec-1"
    parent_agent._trace = parent_agent._init_turn_trace()
    parent_agent._trace.execution_id = "parent-exec-1"

    parent_conv = Conversation()
    parent_conv.add_user("delegate")

    tool = AgentTool(
        Catalog(),
        TaskManager(),
        lambda: SubAgentHost(provider=parent_provider, registry=parent_agent.registry, cwd=str(tmp_path)),
    )
    defn = tool.catalog.fork_definition()
    with active_agent(parent_agent, parent_conv):
        child = tool._build_child(
            tool.host(),
            defn,
            SimpleNamespace(prompt="check", model="", name="", description="d", subagent_type="", isolation=""),
            ["read"],
            [],
            True,
            True,
            "child",
        )
    assert child.trace_context["parent_turn_id"] == "parent-turn-1"
    assert child.trace_context["parent_execution_id"] == "parent-exec-1"
    assert child.trace_context["parent_session_id"] == parent_agent.context_manager.runtime.session_id
    assert child.trace_context["trace_id"] == "parent-turn-1"

    child_policy = policy_for(child, include_runtime=True)
    assert child_policy["parent_turn_id"] == "parent-turn-1"
    assert child_policy["parent_execution_id"] == "parent-exec-1"
    assert child_policy["trace_id"] == "parent-turn-1"

    # Metrics separate direct vs delegated tool timings.
    metrics_dir = tmp_path / "metrics"
    parent_trace = TurnTrace(tmp_path / "p_sess", turn_id="parent-turn-1", metrics_directory=metrics_dir)
    parent_trace.write("tool_result", tool_name="Agent", is_error=False)
    parent_trace.write("tool_timing", tool_name="Agent", run_ms=500.0)
    parent_trace.write("tool_result", tool_name="read", is_error=False)
    parent_trace.write("tool_timing", tool_name="read", run_ms=20.0)
    parent_trace.write("outcome", outcome="answered", completion_status="completed", duration_ms=600.0, iterations=2)

    child_trace = TurnTrace(
        tmp_path / "c_sess",
        turn_id="child-turn-1",
        origin="fork",
        parent_turn_id="parent-turn-1",
        trace_id="parent-turn-1",
        metrics_directory=metrics_dir,
    )
    child_trace.write("tool_result", tool_name="read", is_error=False)
    child_trace.write("tool_timing", tool_name="read", run_ms=40.0)
    child_trace.write("outcome", outcome="answered", completion_status="completed", duration_ms=450.0, iterations=1)

    rep = metrics_report(metrics_dir)
    assert rep["top_level_turns"] == 1
    assert rep["subagent_turns"] == 1
    assert rep["top_level_totals"]["delegated_tool_ms"] == 500.0
    assert rep["top_level_totals"]["direct_tool_ms"] == 20.0
    assert rep["by_tool"]["read"]["calls"] == 2
    assert rep["by_tool"]["read"]["run_ms"] == 60.0


def test_f03_corrupt_journal_reconciliation_warns_and_flags_recovery(tmp_path, caplog):
    from codepulse.llm import ToolUseBlock
    from codepulse.sessions import _message_to_dict

    db_dir = tmp_path / ".codepulse"
    db_dir.mkdir()
    (db_dir / "executions.sqlite3").write_bytes(b"NOT A SQLITE DATABASE")
    session_file = tmp_path / "conversation.jsonl"
    msg = Message("assistant", "", tool_uses=[ToolUseBlock("call-1", "write", {"path": "a.txt"})])
    session_file.write_text(
        json.dumps(_message_to_dict(msg), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    meta = SessionMeta(
        session_id="s-corrupt",
        title="t",
        updated_at=2.0,
        message_count=1,
        model="m",
        provider="p",
        preview="p",
        needs_recovery=True,
    )
    conv = Conversation()
    with caplog.at_level(logging.WARNING, logger="codepulse.sessions"):
        updated = _reconcile_trailing_tools_from_journal(str(tmp_path), session_file, meta, conv)
    assert updated.needs_recovery is True
    assert any("executions.sqlite3" in rec.getMessage() for rec in caplog.records)


def test_f04_timeout_http_status_compaction_and_tool_traceback(tmp_path, caplog):
    class FakeAPITimeout(Exception):
        pass

    timeout_err = RequestTimeoutError("request timed out api_key=sk-secret9999999999999")
    timeout_err.__cause__ = FakeAPITimeout("read timeout")
    meta = error_metadata(timeout_err)
    assert meta["error_type"] == "RequestTimeoutError"
    assert meta["error_code"] == "timeout"
    assert meta["is_timeout"] is True
    assert meta["cause_type"] == "FakeAPITimeout"
    assert "sk-secret9999999999999" not in meta["error_message_redacted"]
    assert "[redacted]" in meta["error_message_redacted"]

    up_err = UpstreamError("bad gateway", status_code=502, error_code="bad_gateway")
    assert isinstance(up_err, NetworkError)
    up_meta = error_metadata(up_err)
    assert up_meta["http_status"] == 502
    assert up_meta["error_code"] == "bad_gateway"

    # Registry & BaseTool log redacted tracebacks on unexpected errors.
    class BoomTool(BaseTool):
        name = "boom"
        description = "boom"
        parameters = {"type": "object", "properties": {}, "additionalProperties": False}

        async def _execute(self, args):
            raise RuntimeError("boom token=sk-toolsecret1234567890")

    reg = Registry(tmp_path)
    reg.register(BoomTool(tmp_path))
    with caplog.at_level(logging.WARNING):
        res = asyncio.run(reg.execute("boom", {}))
    assert res.is_error and res.code == "execution_error"
    combined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "Traceback" in combined
    assert "sk-toolsecret1234567890" not in combined

    # Emergency compaction records ok=False and redacted error.
    class FailingCM:
        context_window = 1000
        last_error = "summary endpoint HTTP 503 api_key=sk-compactsecret123456"
        runtime = SimpleNamespace(replacements=SimpleNamespace(projection_counts={}))

        def _tokenizer(self):
            return None

        async def aprepare(self, conv, tool_defs, force=False, request=None):
            return conv.messages(), 0, False

    agent = agent_for(tmp_path, Provider([]))
    agent.context_manager = FailingCM()
    agent._trace = TurnTrace(tmp_path / "compact_trace", turn_id="c-1")
    conv = Conversation()
    conv.add_user("hello")
    req = Request(messages=conv.messages())

    async def run_em():
        out = []
        with pytest.raises(Exception, match="无法通过压缩腾出空间"):
            async for ev in agent._prepare_emergency_compaction(conv, req, [], "", 100, 100, RuntimeError("too long"), False):
                out.append(ev)

    asyncio.run(run_em())
    comp_rows = [json.loads(line) for line in agent._trace.path.read_text(encoding="utf-8").splitlines() if '"compaction"' in line]
    assert len(comp_rows) == 1
    assert comp_rows[0]["ok"] is False
    assert comp_rows[0]["status"] == "failed"
    assert "503" in comp_rows[0]["error_message_redacted"]
    assert "sk-compactsecret123456" not in comp_rows[0]["error_message_redacted"]


def test_f05_outcome_completion_status_persistence_failed_and_crash_metrics(tmp_path):
    metrics_dir = tmp_path / "metrics"

    # 1) failed / interrupted normalize completion_status & keep persistence_failed/timeout stop_reasons.
    t_fail = TurnTrace(tmp_path / "s1", turn_id="t-fail", metrics_directory=metrics_dir)
    t_fail.write("outcome", outcome="failed", stop_reason="persistence_failed", completion_status="answered", iterations=1)
    t_timeout = TurnTrace(tmp_path / "s1b", turn_id="t-timeout", metrics_directory=metrics_dir)
    t_timeout.write("outcome", outcome="failed", stop_reason="timeout", completion_status="answered", iterations=1)
    t_int = TurnTrace(tmp_path / "s2", turn_id="t-int", metrics_directory=metrics_dir)
    t_int.write("outcome", outcome="interrupted", stop_reason="cancelled", completion_status="answered", iterations=1)

    # 2) mid-turn crash (no outcome emitted) still leaves an in_progress metrics snapshot.
    t_crash = TurnTrace(tmp_path / "s3", turn_id="t-crash", metrics_directory=metrics_dir)
    t_crash.begin(Request(), 1)("response", input_tokens=50, output_tokens=10, usage_available=True, elapsed_ms=12.0)

    fail_doc = json.loads((metrics_dir / t_fail.metrics.filename).read_text(encoding="utf-8"))
    timeout_doc = json.loads((metrics_dir / t_timeout.metrics.filename).read_text(encoding="utf-8"))
    int_doc = json.loads((metrics_dir / t_int.metrics.filename).read_text(encoding="utf-8"))
    assert fail_doc["stop_reason"] == "persistence_failed"
    assert fail_doc["completion_status"] == "failed"
    assert timeout_doc["stop_reason"] == "timeout"
    assert timeout_doc["completion_status"] == "failed"
    assert int_doc["completion_status"] == "interrupted"

    rep = metrics_report(metrics_dir)
    assert rep["turns"] == 3
    assert rep["incomplete_turns"] == 1
    assert rep["skipped_files"] == 0
    assert rep["stop_reasons"]["persistence_failed"] == 1
    assert rep["stop_reasons"]["timeout"] == 1
    assert rep["stop_rates"]["persistence_failed"] == round(1 / 3, 4)
    assert rep["incomplete_totals"]["input_tokens"] == 50


def test_f06_aimd_observability_telemetry_errors_and_alert_dedup(tmp_path, caplog, monkeypatch):
    reset_concurrency_gates()
    fake_provider = SimpleNamespace(_max_concurrency=8, _endpoint_host="api.example.com", _client=SimpleNamespace(api_key="k"))

    async def exercise():
        with caplog.at_level(logging.INFO, logger="codepulse.llm.concurrency"):
            with pytest.raises(RateLimitError):
                async with provider_slot(fake_provider):
                    raise RateLimitError("429")
            stats = concurrency_stats()
            assert stats["gate_count"] == 1
            assert stats["total_throttled"] == 1
            assert stats["endpoints"][0]["limit"] == 4
            assert stats["endpoints"][0]["endpoint"] == "api.example.com"

            for _ in range(4):
                async with provider_slot(fake_provider):
                    pass
            stats2 = concurrency_stats()
            assert stats2["total_recoveries"] == 1
            assert stats2["endpoints"][0]["limit"] == 5

            snap = runtime_metrics_snapshot(extra={"active_runs": 2})
            prom = format_prometheus_metrics(snap)
            assert "codepulse_llm_throttled_total 1" in prom
            assert "codepulse_llm_recoveries_total 1" in prom
            assert "codepulse_active_runs 2" in prom

    asyncio.run(exercise())
    assert any("AIMD 限流降级" in r.getMessage() for r in caplog.records)
    assert any("AIMD 限流恢复" in r.getMessage() for r in caplog.records)

    # SessionTelemetry exposes error_count & cancel_count.
    sdir = tmp_path / "sess"
    sdir.mkdir()
    (sdir / "requests.jsonl").write_text(
        "\n".join([
            json.dumps({"event": "request_error", "request_id": "r1", "error_type": "RequestTimeoutError", "elapsed_ms": 100.0}),
            json.dumps({"event": "request_error", "request_id": "r2", "error_type": "CancelledError", "elapsed_ms": 50.0}),
        ])
        + "\n",
        encoding="utf-8",
    )
    tel = load_session_telemetry(sdir)
    assert tel.error_count == 1
    assert tel.cancel_count == 1

    # Opt-in webhook alert deduplicates within cooldown window.
    reset_alert_state()
    sent = []
    monkeypatch.setenv("CODEPULSE_ALERT_WEBHOOK_URL", "http://127.0.0.1:1/hook")
    monkeypatch.setenv("CODEPULSE_ALERT_COOLDOWN_SECONDS", "60")
    monkeypatch.setattr("codepulse.observability.threading.Thread", lambda target, args, daemon, name: SimpleNamespace(start=lambda: sent.append(args)))
    assert emit_alert("db_error", "locked", key="sqlite-lock") is True
    assert emit_alert("db_error", "locked", key="sqlite-lock") is False
    assert len(sent) == 1


def test_f07_f08_stderr_levels_dedup_appearance_prune_and_payload_oversize(tmp_path, caplog, monkeypatch):
    # Stderr severity classification.
    assert classify_stderr_level("INFO: started") == logging.INFO
    assert classify_stderr_level("CRITICAL: fatal failure") == logging.CRITICAL
    assert classify_stderr_level("[ERROR]: disk full") == logging.ERROR
    assert classify_stderr_level("[config] warning: plaintext") == logging.WARNING

    emitted = []
    stream = _StderrLoggerStream("test.stderr.levels")
    handler = logging.Handler()
    handler.emit = lambda rec: emitted.append((rec.levelno, rec.getMessage()))
    logger = logging.getLogger("test.stderr.levels")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        stream.write("INFO: boot complete\nCRITICAL: exploded\n")
    finally:
        logger.removeHandler(handler)
    assert emitted == [(logging.INFO, "INFO: boot complete"), (logging.CRITICAL, "CRITICAL: exploded")]

    # Dedup filter suppresses repeated identical spam after burst limit.
    filt = DedupRateLimitFilter(window_seconds=60.0, burst_limit=2)
    rec = logging.LogRecord("codepulse.qt", logging.ERROR, "", 1, "same error", (), None)
    assert [filt.filter(rec) for _ in range(5)] == [True, True, False, False, False]

    # Appearance log pruning removes stale files and enforces max_files.
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    now = time.time()
    for i in range(10):
        f = logs_dir / f"appearance-{1000 + i}.jsonl"
        f.write_text("{}\n", encoding="utf-8")
        os.utime(f, (now - i * 3600, now - i * 3600))
    old_file = logs_dir / "appearance-9999.jsonl"
    old_file.write_text("{}\n", encoding="utf-8")
    os.utime(old_file, (now - 30 * 86400, now - 30 * 86400))
    removed = prune_appearance_logs(logs_dir, max_files=3, max_age_days=14, now=now)
    assert removed == 8
    assert not old_file.exists()
    assert len(list(logs_dir.glob("appearance-*.jsonl"))) == 3

    # Oversize payload trace rotates to .prev, warns once, and keeps recording.
    monkeypatch.setenv("CODEPULSE_TRACE_PAYLOAD", "1")
    trace = TurnTrace(tmp_path / "ov", turn_id="ov-1")
    trace.path.parent.mkdir(parents=True, exist_ok=True)
    payload_file = trace.path.parent / "payload-trace.jsonl"
    payload_file.write_bytes(b"x" * (10 * 1024 * 1024))
    with caplog.at_level(logging.WARNING, logger="codepulse.request_trace"):
        trace.begin(Request(), 1)
        record_transport(Request(audit=trace.begin(Request(), 2)), {"input": "hi"}, "openai")
    backup_file = trace.path.parent / "payload-trace.jsonl.prev"
    assert backup_file.is_file() and backup_file.stat().st_size == 10 * 1024 * 1024
    assert payload_file.is_file() and "hi" in payload_file.read_text(encoding="utf-8")
    assert any("已轮转至" in r.getMessage() and "payload-trace.jsonl.prev" in r.getMessage() for r in caplog.records)

    # Failed TurnTrace write includes path and exc_info.
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    bad_trace = TurnTrace(blocker, turn_id="bad-1")
    with caplog.at_level(logging.WARNING, logger="codepulse.request_trace"):
        bad_trace.write("outcome", outcome="answered")
    bad_recs = [r for r in caplog.records if "requests.jsonl" in r.getMessage()]
    assert bad_recs and bad_recs[-1].exc_info is not None


def test_f11_outcome_stop_reason_first_output_flag_and_phase_timings(tmp_path):
    agent = agent_for(
        tmp_path,
        Provider([
            [
                ThinkingDelta("thinking..."),
                ToolCallStart("c1", "read"),
                ToolCallComplete("c1", "read", {"path": "missing.txt"}),
                StreamEnd(stop_reason="tool_calls", input_tokens=20, output_tokens=5, usage_available=True),
            ],
            [
                TextDelta("done"),
                StreamEnd(stop_reason="stop", input_tokens=25, output_tokens=4, usage_available=True),
            ],
        ]),
    )
    conv = Conversation()
    conv.add_user("check missing.txt")

    async def run_turn():
        return [ev async for ev in agent.run(conv)]

    asyncio.run(run_turn())
    rows = [
        json.loads(line)
        for line in (agent.context_manager.runtime.session_dir / "requests.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    iter1_first = [r for r in rows if r["event"] == "first_output" and r.get("iteration") == 1]
    assert iter1_first
    assert iter1_first[0]["is_first"] is True
    assert all(r["is_first"] is False for r in iter1_first[1:])

    outcome = next(r for r in reversed(rows) if r["event"] == "outcome")
    assert outcome["stop_reason"] == "stop"
    assert set(outcome["timings_ms"]) == {"prepare", "model_stream", "tool_batch", "finalize", "unattributed"}


def test_f06_f09_server_metrics_endpoints_and_config_warning_dedup(tmp_path, capsys):
    from starlette.testclient import TestClient

    from codepulse.config import _expand_api_key
    from codepulse.server.app import ServerState, create_app

    # /api/health returns aggregate non-sensitive counters; /api/metrics requires auth and supports Prometheus.
    state = ServerState(extra_projects=[tmp_path], allowed_hosts={"testserver"})
    client = TestClient(create_app(state))
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    hbody = health_resp.json()
    assert hbody["status"] == "ok"
    assert "uptime_s" in hbody and "llm_in_flight" in hbody and "llm_queued" in hbody

    assert client.get("/api/metrics").status_code == 401
    headers = {"Authorization": f"Bearer {state.token}"}
    metrics_resp = client.get("/api/metrics", headers=headers)
    assert metrics_resp.status_code == 200
    mbody = metrics_resp.json()
    assert "llm_concurrency" in mbody and "event_loop_lag_ms" in mbody and "thread_count" in mbody
    assert "tasks" in mbody and "queued_background" in mbody["tasks"]
    prom_resp = client.get("/api/metrics?format=prometheus", headers=headers)
    assert prom_resp.status_code == 200
    assert "codepulse_uptime_seconds" in prom_resp.text
    assert "codepulse_tasks_queued_background" in prom_resp.text

    # Plaintext key warning prints once per process per (index, key hash), while warnings_out always records it.
    warnings_1: list[str] = []
    warnings_2: list[str] = []
    _expand_api_key("unique-test-plain-key-abc123456", 99, warnings_out=warnings_1)
    _expand_api_key("unique-test-plain-key-abc123456", 99, warnings_out=warnings_2)
    err_out = capsys.readouterr().err
    assert err_out.count("providers[99].api_key") == 1
    assert len(warnings_1) == 1 and len(warnings_2) == 1


def test_complete_trace_log_context_percentiles_window_and_usage_status(tmp_path):
    from codepulse.observability import (
        open_handle_count,
        record_request_outcome,
        reset_request_window,
        sliding_window_request_stats,
    )
    from codepulse.runtime_logging import RedactingFormatter, bind_log_context, update_log_context
    from codepulse.usage_stats import (
        UsageDataset,
        UsageEvent,
        _event_from_row,
        _event_to_row,
        summarize_usage,
    )

    # 1) Log formatter embeds trace/span/turn/session/exec/parent context and still redacts secrets.
    fmt = RedactingFormatter("%(levelname)s %(message)s")
    rec = logging.LogRecord("test.ctx", logging.INFO, "", 1, "call api_key=sk-logsecret1234567890", (), None)
    with bind_log_context(trace_id="tr-1", span_id="sp-1", turn_id="tu-1", session_id="se-1", parent_turn_id="pt-0"):
        update_log_context(execution_id="ex-1")
        line = fmt.format(rec)
    assert "sk-logsecret1234567890" not in line
    assert "trace_id=tr-1" in line and "span_id=sp-1" in line and "execution_id=ex-1" in line and "parent_turn_id=pt-0" in line

    # 2) Sliding-window request telemetry and OS handle count.
    reset_request_window()
    record_request_outcome(ok=True, elapsed_ms=100.0)
    record_request_outcome(ok=True, elapsed_ms=200.0)
    record_request_outcome(ok=False, elapsed_ms=500.0, is_timeout=True, http_status=504)
    w = sliding_window_request_stats(window_seconds=60.0)
    assert w["requests"] == 3 and w["errors"] == 1 and w["timeouts"] == 1
    assert w["errors_by_status"] == {"504": 1}
    assert w["latency_ms"]["p99"] == 500.0
    handles = open_handle_count()
    assert handles is None or handles > 0

    # 3) Per-turn metrics report request latency/TTFT/queue p50/p95/p99 and error rates.
    mdir = tmp_path / "metrics_pct"
    tr = TurnTrace(tmp_path / "s_pct", turn_id="pct-1", metrics_directory=mdir)
    rec_fn = tr.begin(Request(), 1)
    rec_fn("first_output", kind="thinking", is_first=True)
    rec_fn("first_output", kind="tool", is_first=False)
    rec_fn("response", elapsed_ms=320.0, input_tokens=10, output_tokens=5, usage_available=True)
    tr.write("tool_timing", tool_name="read", queue_ms=1.5, run_ms=12.0)
    tr.write("tool_result", tool_name="read", is_error=True)
    tr.write("outcome", outcome="answered", completion_status="answered", duration_ms=400.0, iterations=1)
    rep = metrics_report(mdir)
    assert rep["request_distribution"]["elapsed_ms"]["p99"] == 320.0
    assert rep["request_distribution"]["ttft_ms"]["samples"] == 1
    assert rep["request_distribution"]["tool_queue_ms"]["p50"] == 1.5
    assert rep["tool_error_rate"] == 1.0
    assert rep["error_rate"] == 0.0

    # 4) UsageEvent round-trips 20-col rows and summarizes timeout_requests / error_by_status.
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    ev_ok = UsageEvent(now, day, 12, str(tmp_path), "p", "s1", "m1", "prov", 10, 5, 0, 0, elapsed_ms=80.0)
    ev_504 = UsageEvent(now, day, 12, str(tmp_path), "p", "s1", "m1", "prov", 0, 0, 0, 0, is_error=True, error_type="RequestTimeoutError", http_status=504, error_code="timeout", is_timeout=True)
    row = _event_to_row(ev_504)
    assert len(row) == 20
    assert _event_from_row(row) == ev_504
    assert _event_from_row(row[:17]) is not None  # legacy 17-col compatibility
    ds = UsageDataset((ev_ok, ev_504), now, 15, 15, 15, 15, 1, 1, 1, day, {day: 15}, {})
    summary = summarize_usage(ds, range_key="all")
    assert summary.timeout_requests == 1
    assert summary.error_by_status == (("504", 1),)
    assert summary.models[0].timeout_requests == 1
    assert summary.models[0].error_by_status == (("504", 1),)


