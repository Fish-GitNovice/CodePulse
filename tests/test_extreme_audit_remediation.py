"""Regression test suite verifying remediation of all 20 findings from extreme_test_report.md."""
from __future__ import annotations

import asyncio
import errno
import json
import os
from pathlib import Path
import threading
from typing import Any

import pytest
import yaml

from codepulse.agent import Agent
from codepulse.agent.events import ToolPhase
from codepulse.agent.progress import ToolProgress, _failure_key
from codepulse.agent.runner_stream import _LEAKED_TOOL_CALL_GUIDANCE
from codepulse.agent.types import EMPTY_REPLY_MAX_RETRIES, EMPTY_REPLY_NOTICE
from codepulse.compact import ContextManager, new_session_runtime
from codepulse.compact.layer1 import offload_and_snip
from codepulse.compact.manager import MAX_COMPACTION_ARCHIVES, auto_compact_enabled
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation, text_units
from codepulse.execution import ExecutionJournal, mutation_uncertain
from codepulse.llm import (
    Message,
    Request,
    StreamEnd,
    TextDelta,
    ToolCallComplete,
    ToolCallStart,
    ToolResultBlock,
    ToolUseBlock,
    client_options,
    stream_request,
)
from codepulse.llm.concurrency import _AdaptiveEndpointGate, _provider_gate_key, reset_concurrency_gates
from codepulse.llm.errors import UpstreamError
from codepulse.llm.openai_compat_provider import OpenAICompatProvider
from codepulse.metrics import _prune_turn_metrics
from codepulse.mutations import _LOCK_BUCKETS, file_lock
from codepulse.permission import PermissionEngine
from codepulse.request_trace import MAX_TRACE_FILE_BYTES, TurnTrace
from codepulse.runtime_services import close_provider
from codepulse.session.runtime_pool import ProjectRuntimePool, SessionBuildSpec, build_session_service
from codepulse.sessions import (
    CLIENT_DESKTOP,
    CLIENT_TERMINAL,
    Writer,
    _LAST_META,
    _effective_meta_cache_limit,
    _remember_meta,
    current_client,
    load_session,
    set_client,
)
from codepulse.sessions_codec import SessionMeta
from codepulse.task.manager import Manager as TaskManager
from codepulse.tool import Registry, Result, new_default_registry
from codepulse.tool.verification import VerifyTask
from codepulse.verification import CompletionTracker, completion_notice


class _StubProvider:
    def __init__(self, responses: list[list[Any]], *, context_window: int = 128_000, endpoint: str = "") -> None:
        self._responses = list(responses)
        self.calls = 0
        self.requests: list[Request] = []
        self.model = "stub-model"
        self.name = "stub"
        self.context_window = context_window
        self._max_output_tokens = 2048
        self._endpoint_host = endpoint
        self.closed = False

    async def stream(self, request: Request):
        self.requests.append(request)
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        for item in self._responses[idx]:
            if isinstance(item, BaseException):
                raise item
            yield item

    async def close(self) -> None:
        self.closed = True


# ── BUG-01: ProjectRuntimePool same-project concurrent isolation ───────────

def test_bug01_runtime_pool_isolates_concurrent_sessions_and_cleanup(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "config.yaml").write_text(
        yaml.safe_dump({
            "providers": [
                {"name": "prov-a", "model": "model-a", "protocol": "openai-compat", "api_key": "sk-a", "base_url": "http://127.0.0.1:9991/v1"},
                {"name": "prov-b", "model": "model-b", "protocol": "openai-compat", "api_key": "sk-b", "base_url": "http://127.0.0.1:9992/v1"},
            ]
        }),
        encoding="utf-8",
    )
    proj = tmp_path / "shared_proj"
    proj.mkdir()

    async def _run():
        pool = ProjectRuntimePool(max_projects=2)
        svc_a, cleanup_a = build_session_service(
            SessionBuildSpec(cwd=proj, model="prov-a", permission_mode="default", runtime_pool=pool, enable_subagents=True)
        )
        svc_b, cleanup_b = build_session_service(
            SessionBuildSpec(cwd=proj, model="prov-b", permission_mode="bypassPermissions", runtime_pool=pool, enable_subagents=True)
        )
        try:
            # 1) Distinct per-session AgentTool hosts (no overwrite by session B).
            tool_a = svc_a.agent.registry.get("Agent")
            tool_b = svc_b.agent.registry.get("Agent")
            assert tool_a is not tool_b
            host_a = tool_a.host()
            host_b = tool_b.host()
            assert host_a.provider.name == "prov-a"
            assert host_a.permission_engine.mode == "default"
            assert host_b.provider.name == "prov-b"
            assert host_b.permission_engine.mode == "bypassPermissions"

            # 2) Distinct per-session HookEngines so subagent_runner & _fired never collide.
            assert svc_a.agent.hook_engine is not svc_b.agent.hook_engine
            assert svc_a.agent.hook_engine.executor is not svc_b.agent.hook_engine.executor

            # 3) Closing session B must NOT close session A's provider client.
            await cleanup_b()
            assert svc_a.agent.provider._client.is_closed() is False
            assert svc_a.agent._subagent_host.provider._client.is_closed() is False
        finally:
            await cleanup_a()
            await pool.close_all()

    asyncio.run(_run())


# ── BUG-02: No silent ENOSPC data loss or silent writes to closed Writer ──

def test_bug02_enospc_fails_turn_instead_of_reporting_answered(tmp_path):
    def _enospc(_value: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    provider = _StubProvider([[TextDelta("hello"), StreamEnd("stop", 10, 5)]])
    conv = Conversation(on_append=_enospc)
    conv.add_user("hi")
    agent = Agent(provider, Registry(), "sys", cwd=str(tmp_path))

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    done = [ev for ev in events if ev.done]
    assert done, "expected terminal done event"
    assert done[-1].outcome == "failed"
    assert done[-1].stop_reason == "persistence_failed"
    assert isinstance(done[-1].err, OSError)


def test_bug02_closed_writer_raises_instead_of_silently_dropping(tmp_path):
    writer = Writer(tmp_path, "sess-closed-test")
    writer.close()
    with pytest.raises(RuntimeError, match="已关闭"):
        writer.append(Message("user", "lost?"))


# ── BUG-03: Cross-turn _uncertain_calls reset & invalid_args precondition ─

def test_bug03_reset_turn_state_clears_uncertain_calls_and_allows_invalid_args(tmp_path):
    assert mutation_uncertain(Result("bad arg", True, "invalid_args"), read_only=False) is False
    assert mutation_uncertain(Result("missing required field x", True, "tool_error"), read_only=False) is False

    class _FlakyWriteTool:
        name = "flaky_mut"
        read_only = False
        requires_permission = False
        is_system = False
        description = "mutating tool"
        parameters = {"type": "object", "properties": {"v": {"type": "integer"}}, "required": ["v"]}

        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, args: dict[str, Any]) -> Result:
            self.calls += 1
            if self.calls == 1:
                return Result("timed out waiting upstream", True, "timeout")
            return Result("ok", False, "ok")

    tool = _FlakyWriteTool()
    reg = Registry()
    reg.register(tool)
    perm = PermissionEngine(tmp_path, mode="bypassPermissions")

    provider = _StubProvider([
        [ToolCallStart("c1", "flaky_mut"), ToolCallComplete("c1", "flaky_mut", {"v": 1}), StreamEnd("tool_calls", 10, 5)],
        [TextDelta("turn1 done"), StreamEnd("stop", 10, 5)],
        [ToolCallStart("c2", "flaky_mut"), ToolCallComplete("c2", "flaky_mut", {"v": 1}), StreamEnd("tool_calls", 10, 5)],
        [TextDelta("turn2 done"), StreamEnd("stop", 10, 5)],
    ])
    agent = Agent(provider, reg, "sys", cwd=str(tmp_path), permission_engine=perm)
    conv = Conversation()
    conv.add_user("turn 1")

    async def _run():
        _ = [ev async for ev in agent.run(conv)]
        conv.add_user("turn 2")
        return [ev async for ev in agent.run(conv)]

    events2 = asyncio.run(_run())
    assert tool.calls == 2, "Turn 2 should NOT be blocked by Turn 1's _uncertain_calls"
    assert any(ev.done and ev.outcome == "answered" for ev in events2)


# ── BUG-04: Layer-1 spill failure preserves raw content & retries cleanly ──

def test_bug04_layer1_spill_failure_does_not_poison_seen_ids(tmp_path):
    runtime = new_session_runtime(tmp_path)
    blocker = tmp_path / ".codepulse"
    blocker.write_text("blocks directory creation", encoding="utf-8")
    raw = "x" * 65_000
    messages = [Message("user", "", tool_results=[ToolResultBlock("t-spill", raw)])]
    prepared, count = offload_and_snip(messages, runtime)
    assert count == 0
    assert prepared[0].tool_results[0].content == raw
    assert "t-spill" not in runtime.replacements.seen_ids

    # Once disk recovers, spill succeeds cleanly and writes archive.
    blocker.unlink()
    prepared2, count2 = offload_and_snip(messages, runtime)
    assert count2 == 1
    assert prepared2[0].tool_results[0].archive_path
    assert Path(prepared2[0].tool_results[0].archive_path).is_file()


# ── BUG-05: Malformed wire exceptions wrapped as retryable UpstreamError ──

@pytest.mark.parametrize(
    "exc",
    [
        UnicodeDecodeError("utf-8", b"\xff\xfe", 0, 1, "invalid byte"),
        json.JSONDecodeError("bad json", "{", 1),
        AttributeError("'str' object has no attribute 'choices'"),
    ],
)
def test_bug05_openai_compat_wraps_malformed_stream_as_upstream_error(exc):
    cfg = ProviderConfig(
        name="local-test",
        model="deepseek-v4.1-flash",
        protocol="openai-compat",
        api_key="sk-test",
        base_url="http://127.0.0.1:18080/v1",
    )
    provider = OpenAICompatProvider(cfg)

    class _BrokenStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise exc

    async def _fake_create(**_kwargs):
        return _BrokenStream()

    provider._client.chat.completions.create = _fake_create  # type: ignore[method-assign]

    async def _run():
        try:
            async for _ in provider.stream(Request(messages=[Message("user", "hi")])):
                pass
        finally:
            await close_provider(provider)

    with pytest.raises(UpstreamError):
        asyncio.run(_run())


# ── BUG-06: Empty reply retries and never falsely reports outcome=answered ─

def test_bug06_empty_reply_retries_then_recovers(tmp_path):
    provider = _StubProvider([
        [StreamEnd("stop", 10, 0)],
        [TextDelta("recovered answer"), StreamEnd("stop", 12, 4)],
    ])
    conv = Conversation()
    conv.add_user("hello")
    agent = Agent(provider, Registry(), "sys", cwd=str(tmp_path))
    events = asyncio.run(_collect(agent.run(conv)))
    assert provider.calls == 2
    assert any(ev.done and ev.outcome == "answered" for ev in events)
    assert conv.history[-1].content == "recovered answer"


def test_bug06_persistent_empty_reply_fails_not_answered(tmp_path):
    provider = _StubProvider([[StreamEnd("stop", 10, 0)]] * (EMPTY_REPLY_MAX_RETRIES + 2))
    conv = Conversation()
    conv.add_user("hello")
    agent = Agent(provider, Registry(), "sys", cwd=str(tmp_path))
    events = asyncio.run(_collect(agent.run(conv)))
    assert provider.calls == EMPTY_REPLY_MAX_RETRIES + 1
    done = [ev for ev in events if ev.done]
    assert done[-1].outcome == "failed"
    assert done[-1].stop_reason == "empty_reply"
    assert conv.history[-1].content == EMPTY_REPLY_NOTICE


# ── BUG-07: Fixed-bucket lock pool & nested same-bucket no-deadlock ───────

def test_bug07_bucketed_file_locks_bounded_and_reentrant(tmp_path, monkeypatch):
    lock_tmp = tmp_path / "temp_locks"
    lock_tmp.mkdir()
    monkeypatch.setenv("TEMP", str(lock_tmp))
    monkeypatch.setenv("TMP", str(lock_tmp))
    import tempfile as _tf
    monkeypatch.setattr(_tf, "gettempdir", lambda: str(lock_tmp))

    # Lock 400 distinct paths; total lock files must stay <= _LOCK_BUCKETS (256).
    for i in range(400):
        with file_lock(tmp_path / f"f_{i}.txt"):
            pass
    lock_dirs = list(lock_tmp.glob("codepulse-file-locks*"))
    assert len(lock_dirs) == 1
    files = list(lock_dirs[0].iterdir())
    assert len(files) <= _LOCK_BUCKETS
    assert all(f.name.startswith("bucket-") and f.name.endswith(".lock") for f in files)

    # Find two distinct paths hashing to the exact same bucket and nest-lock them.
    import hashlib
    by_bucket: dict[int, Path] = {}
    pair: tuple[Path, Path] | None = None
    for i in range(2000):
        p = tmp_path / f"nest_{i}.txt"
        norm = os.path.normcase(str(p.resolve()))
        b = int(hashlib.sha256(norm.encode()).hexdigest()[:8], 16) % _LOCK_BUCKETS
        if b in by_bucket:
            pair = (by_bucket[b], p)
            break
        by_bucket[b] = p
    assert pair is not None
    with file_lock(pair[0]):
        with file_lock(pair[1]):
            pass


# ── BUG-08: Loop detection (dynamic timestamps, 10-step cycle, apply_patch) ─

def test_bug08_progress_normalizes_timestamps_detects_long_cycles_and_apply_patch():
    # (a) Volatile timestamps & UUIDs collapse to the same failure key.
    c1 = ToolCallComplete("id1", "read", {"path": "a.txt"})
    r1 = ToolResultBlock("id1", "Error at 2026-12-25T10:00:01Z req_id=abc12345 123e4567-e89b-12d3-a456-426614174000", True)
    r2 = ToolResultBlock("id2", "Error at 2026-12-25T10:00:09Z req_id=xyz98765 987e6543-e21b-32d1-a654-426614174999", True)
    assert _failure_key(c1, r1) == _failure_key(c1, r2)

    # (b) 10-step periodic loop is caught because recent.maxlen >= 32.
    prog = ToolProgress()
    for cycle in range(3):
        for step in range(10):
            cid = f"c_{cycle}_{step}"
            call = ToolCallComplete(cid, "read", {"path": f"f{step}.py"})
            res = ToolResultBlock(cid, f"content {step}", False)
            prog.observe([call], [res])
    assert prog.stalled is True

    # (c) Successful apply_patch resets failure streak just like edit/write.
    prog2 = ToolProgress()
    fail_call = ToolCallComplete("f1", "run", {"command": "pytest"})
    fail_res = ToolResultBlock("f1", '{"exit_code": 1, "stderr": "AssertionError"}', True)
    prog2.observe([fail_call], [fail_res])
    patch_call = ToolCallComplete("p1", "apply_patch", {"patch": "*** Begin Patch\n*** End Patch"})
    patch_res = ToolResultBlock("p1", "patched", False)
    prog2.observe([patch_call], [patch_res])
    assert prog2._failure_edited, "apply_patch must mark failures as edited"


# ── BUG-09 & BUG-10 & BUG-17: Token units, emergency compact, per-session toggle & pruning ─

def test_bug09_dense_ascii_token_units_and_emergency_compaction(tmp_path):
    # Preserve existing prose/CJK unit contracts while weighting dense JSON/CSV higher.
    assert text_units("abcdefghij") == 2
    assert text_units("你好 world") == 2 + text_units(" world")
    prose = "the quick brown fox jumps over the lazy dog " * 100
    dense_json = '{"id":12345,"ts":1735100000,"v":[1,2,3,4,5]}' * 100
    assert text_units(dense_json) > text_units(prose) * 1.4

    # Emergency compaction relaxes tail protection so it succeeds even when auto hits start==0.
    class _SummaryStub:
        model = "sum"
        name = "sum"
        context_window = 16_000
        _max_output_tokens = 2048

        async def stream(self, _req: Request):
            yield TextDelta("<summary>\nCompact summary of prior turns.\n</summary>")
            yield StreamEnd("stop", 100, 20)

    rt = new_session_runtime(tmp_path)
    mgr = ContextManager(_SummaryStub(), rt, context_window=16_000)
    conv = Conversation()
    # 4 messages (< RECENT_MESSAGE_MINIMUM=5) so auto hits start==0, while emergency (min_messages=1) succeeds!
    conv.add_user("u1 " + ("alpha " * 800))
    conv.add_assistant("a1 " + ("beta " * 800))
    conv.add_user("u2 " + ("gamma " * 800))
    conv.add_assistant("a2 short")
    assert asyncio.run(mgr.acompact(conv, [], reason="auto")) is False
    assert asyncio.run(mgr.acompact(conv, [], reason="emergency")) is True
    assert conv.history[0].content.startswith("<context-summary>\n")


def test_bug10_per_session_auto_compact_and_archive_pruning(tmp_path):
    rt_a = new_session_runtime(tmp_path)
    rt_b = new_session_runtime(tmp_path)
    rt_a.auto_compact_enabled = False
    assert auto_compact_enabled(rt_a) is False
    assert auto_compact_enabled(rt_b) is True

    class _SumProv:
        model = "sum"
        name = "sum"
        context_window = 32_000
        _max_output_tokens = 2048

        async def stream(self, _req: Request):
            yield TextDelta("<summary>\nShort.\n</summary>")
            yield StreamEnd("stop", 50, 10)

    mgr = ContextManager(_SumProv(), rt_b, context_window=32_000)
    conv = Conversation()
    for i in range(8):
        for j in range(6):
            conv.add_user(f"turn {i}-{j} " + ("word " * 1000))
            conv.add_assistant(f"reply {i}-{j} " + ("resp " * 1000))
        rt_b.replacements.archive_hashes[f"/stale/path_{i}"] = "deadbeef"
        rt_b.replacements.archive_reads[f"/stale/path_{i}"] = 2
        rt_b.replacements.elided_image_ids.add(f"old_img_{i}")
        assert asyncio.run(mgr.acompact(conv, [], reason="manual")) is True

    comp_dir = rt_b.session_dir / "compactions"
    archives = list(comp_dir.glob("*.json"))
    assert len(archives) <= MAX_COMPACTION_ARCHIVES
    assert not any(k.startswith("/stale/") for k in rt_b.replacements.archive_hashes)
    assert not any(k.startswith("/stale/") for k in rt_b.replacements.archive_reads)
    assert not rt_b.replacements.elided_image_ids


def test_bug17_narrow_window_caps_archive_reread_chars(tmp_path):
    rt = new_session_runtime(tmp_path)
    mgr = ContextManager(_StubProvider([]), rt, context_window=12_000)
    assert mgr.runtime.archive_reread_chars <= 3_000


# ── BUG-11: Shared RW GC lock allows concurrent local begins ──────────────

def test_bug11_journal_shared_gc_lock_concurrent_sessions(tmp_path):
    journal = ExecutionJournal(tmp_path)
    entered = threading.Barrier(2, timeout=5)
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            with journal._gc_lock(exclusive=False):
                entered.wait()
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_worker, args=(1,))
    t2 = threading.Thread(target=_worker, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    journal.close()
    assert not errors, f"shared _gc_lock serialized concurrent threads: {errors}"


# ── BUG-12: Loopback base_url bypasses OS HTTP proxy (trust_env=False) ───

def test_bug12_loopback_provider_sets_trust_env_false():
    local_cfg = ProviderConfig(name="ollama", model="qwen", protocol="openai-compat", api_key="k", base_url="http://127.0.0.1:11434/v1")
    opts = client_options(local_cfg)
    client = opts.get("http_client")
    assert client is not None
    assert client._trust_env is False
    asyncio.run(client.aclose())

    remote_cfg = ProviderConfig(name="remote", model="qwen", protocol="openai-compat", api_key="k", base_url="https://api.example.com/v1")
    assert "http_client" not in client_options(remote_cfg)


# ── BUG-13 & BUG-20: Bounded metrics, trace rotation, task _done, meta cache ─

def test_bug13_and_bug20_bounded_retention_and_meta_cache(tmp_path):
    # Metrics pruning
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    for i in range(15):
        p = mdir / f"turn_{i:03d}.json"
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (1000 + i, 1000 + i))
    _prune_turn_metrics(mdir, max_files=5)
    assert len(list(mdir.glob("*.json"))) == 5

    # Trace rotation
    tdir = tmp_path / "trace_sess"
    tdir.mkdir()
    trace = TurnTrace(tdir)
    trace.path.write_bytes(b"x" * (MAX_TRACE_FILE_BYTES + 10))
    trace.write("ping", ok=True)
    trace.close()
    assert trace.path.with_name("requests.jsonl.prev").is_file()
    assert trace.path.stat().st_size < 4096

    # TaskManager _done queue bounded
    async def _check_queue():
        mgr = TaskManager(max_retained=10)
        for i in range(200):
            mgr._publish(f"task_{i}")
        assert mgr._done.qsize() <= 64

    asyncio.run(_check_queue())

    # Meta cache limit mode-aware (desktop stays 20k, headless bounded to 2048)
    prev_client = current_client()
    try:
        set_client(CLIENT_DESKTOP)
        assert _effective_meta_cache_limit() == 20000
        set_client(CLIENT_TERMINAL)
        assert _effective_meta_cache_limit() == 2048
        _LAST_META.clear()
        for i in range(2100):
            _remember_meta(str(tmp_path), f"s_{i}", SessionMeta(f"s_{i}", "t", float(i), 1, "", ""))
        assert len(_LAST_META) <= 2048
    finally:
        set_client(prev_client)


# ── BUG-14: Scoped read cache clear + DSML reminder dedup ────────────────

def test_bug14_scoped_read_cache_and_dsml_dedup(tmp_path):
    target = tmp_path / "sample.txt"
    target.write_text("line1\nline2\n", encoding="utf-8")
    reg = new_default_registry(tmp_path)
    reader = reg.get("read")
    conv_a = Conversation()
    conv_b = Conversation()
    scope_a = ("conv", conv_a.instance_id)
    scope_b = ("conv", conv_b.instance_id)
    reader._reads[(scope_a, str(target))] = {"stamp": (1, 1)}
    reader._reads[(scope_b, str(target))] = {"stamp": (1, 1)}
    reader.clear_read_cache(conversation=conv_a)
    assert (scope_a, str(target)) not in reader._reads
    assert (scope_b, str(target)) in reader._reads

    # DSML retry does not duplicate guidance text in reminder
    dsml_provider = _StubProvider([
        [TextDelta('<|DSML|function_calls><|DSML|invoke name="read"></|DSML|invoke></|DSML|function_calls>'), StreamEnd("stop", 10, 5)],
        [TextDelta("clean answer"), StreamEnd("stop", 10, 5)],
    ])
    agent = Agent(dsml_provider, reg, "sys", cwd=str(tmp_path))
    conv = Conversation()
    conv.add_user("read sample.txt")
    _ = asyncio.run(_collect(agent.run(conv)))
    assert len(dsml_provider.requests) == 2
    assert dsml_provider.requests[1].reminder.count(_LEAKED_TOOL_CALL_GUIDANCE) == 1


# ── BUG-15: AIMD concurrency gate ────────────────────────────────────────

def test_bug15_aimd_concurrency_gate_halves_on_429_and_recovers():
    reset_concurrency_gates()
    local_p = _StubProvider([], endpoint="127.0.0.1:8000")
    assert _provider_gate_key(local_p) is None

    remote_p = _StubProvider([], endpoint="api.megaseek.dev")
    assert _provider_gate_key(remote_p) is not None

    async def _run():
        gate = _AdaptiveEndpointGate(max_limit=8, min_limit=2)
        await gate.acquire()
        await gate.release(rate_limited=True, succeeded=False)
        assert gate.limit == 4
        # 4 consecutive clean completions recover +1
        for _ in range(4):
            await gate.acquire()
            await gate.release(rate_limited=False, succeeded=True)
        assert gate.limit == 5

    asyncio.run(_run())

    # End-to-end stream_request uses gate without breaking streaming
    remote_ok = _StubProvider([[TextDelta("ok"), StreamEnd("stop", 5, 2)]], endpoint="api.example.com")

    async def _stream_check():
        items = [ev async for ev in stream_request(remote_ok, Request(messages=[Message("user", "hi")]))]
        return items

    assert any(isinstance(ev, StreamEnd) for ev in asyncio.run(_stream_check()))


# ── BUG-16: Windows CRLF file_contains compatibility ─────────────────────

def test_bug16_verify_task_file_contains_normalizes_crlf(tmp_path):
    f = tmp_path / "win.txt"
    f.write_bytes(b"alpha\r\nbeta\r\ngamma\r\n")
    tool = VerifyTask(tmp_path)
    res = asyncio.run(
        tool.execute({"checks": [{"kind": "file_contains", "path": "win.txt", "contains": "alpha\nbeta\ngamma"}]})
    )
    assert res.is_error is False
    payload = json.loads(res.content)
    assert payload["status"] == "passed"
    assert payload["checks"][0]["passed"] is True


# ── BUG-18: Verification notice filters JSON fragments & internal archives ─

def test_bug18_verification_filters_json_targets_and_internal_tool_results(tmp_path):
    tracker = CompletionTracker(tmp_path)
    tracker.observe(
        ToolCallComplete("c1", "log_metric", {"metric": "cpu", "value": 99}),
        Result("logged", False, "ok"),
        read_only=False,
    )
    tracker.observe(
        ToolCallComplete("c2", "write", {"path": ".codepulse/sessions/s1/tool-results/call_5d80b9a7"}),
        Result("ok", False, "ok"),
        read_only=False,
    )
    report = tracker.assessment()
    notice = completion_notice(report)
    assert '{"metric":' not in notice
    assert "call_5d80b9a7" not in notice
    assert "log_metric" in notice
    assert not any("tool-results" in a for a in report["delivery"]["artifacts"])


# ── BUG-19: No side-effect replay after ToolPhase.END or mid-batch restart ─

def test_bug19_single_tool_persisted_before_end_and_journal_reconciles_load_session(tmp_path):
    # Part 1: Single-tool batch commits tool_result BEFORE ToolPhase.END is yielded.
    exec_count = 0

    class _SideEffectTool:
        name = "step_alpha"
        read_only = False
        requires_permission = False
        is_system = False
        description = "side effect"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, _args: dict[str, Any]) -> Result:
            nonlocal exec_count
            exec_count += 1
            return Result(f"alpha_done_{exec_count}", False, "ok")

    reg = Registry()
    reg.register(_SideEffectTool())
    writer = Writer(tmp_path, "sess-bug19-a")
    conv = Conversation(on_append=writer.append, on_replace=writer.replace_all)
    conv.on_patch = writer.patch
    conv.add_user("run alpha")
    provider = _StubProvider([
        [ToolCallStart("t_alpha", "step_alpha"), ToolCallComplete("t_alpha", "step_alpha", {}), StreamEnd("tool_calls", 10, 5)],
        [TextDelta("done"), StreamEnd("stop", 10, 5)],
    ])
    agent = Agent(provider, reg, "sys", cwd=str(tmp_path), permission_engine=PermissionEngine(tmp_path, mode="bypassPermissions"))

    async def _abort_on_end():
        async for ev in agent.run(conv):
            if ev.tool is not None and ev.tool.phase is ToolPhase.END:
                break

    asyncio.run(_abort_on_end())
    writer.close()
    assert exec_count == 1
    _meta, loaded = load_session(str(tmp_path), "sess-bug19-a")
    assert any(r.tool_use_id == "t_alpha" and "alpha_done_1" in r.content for m in loaded.history for r in m.tool_results)

    # Part 2: Even if JSONL stopped before tool_results were written, load_session
    # reconciles completed side-effect steps from executions.sqlite3 instead of dropping them!
    journal = ExecutionJournal(tmp_path)
    try:
        run_id = journal.begin([Message("user", "run beta")], {"task_goal": "run beta"})
        call = ToolCallComplete("t_beta", "step_beta", {"k": 1})
        assert journal.intent(run_id, call, read_only=False) is True
        journal.complete(run_id, call, Result("beta_committed_once", False, "ok"))

        w2 = Writer(tmp_path, "sess-bug19-b")
        w2.append(Message("user", "run beta"))
        w2.append(Message("assistant", "", tool_uses=[ToolUseBlock("t_beta", "step_beta", {"k": 1})], execution_id=run_id))
        w2.close()

        meta2, loaded2 = load_session(str(tmp_path), "sess-bug19-b")
        assert meta2.needs_recovery is False
        assert any(
            r.tool_use_id == "t_beta" and "beta_committed_once" in r.content
            for m in loaded2.history
            for r in m.tool_results
        )
    finally:
        journal.close()


async def _collect(gen):
    return [item async for item in gen]


# ── Follow-up edge cases (6 remaining polish items) ──────────────────────

def test_edge_bug06_run_to_completion_raises_on_persistent_empty_reply(tmp_path):
    provider = _StubProvider([[StreamEnd("stop", 10, 0)]] * (EMPTY_REPLY_MAX_RETRIES + 2))
    conv = Conversation()
    agent = Agent(provider, Registry(), "sys", cwd=str(tmp_path))
    with pytest.raises(UpstreamError):
        asyncio.run(agent.run_to_completion(conv, "hello"))


def test_edge_bug01_runtime_pool_cleanup_flushes_deferred_providers(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "config.yaml").write_text(
        yaml.safe_dump({
            "providers": [
                {"name": "p1", "model": "m1", "protocol": "openai-compat", "api_key": "sk-1", "base_url": "http://127.0.0.1:9993/v1"},
            ]
        }),
        encoding="utf-8",
    )
    proj = tmp_path / "proj_flush"
    proj.mkdir()

    async def _run():
        pool = ProjectRuntimePool(max_projects=2)
        svc_a, cleanup_a = build_session_service(SessionBuildSpec(cwd=proj, runtime_pool=pool))
        svc_b, cleanup_b = build_session_service(SessionBuildSpec(cwd=proj, runtime_pool=pool))
        rt = pool.get(proj)
        assert rt is not None
        # Simulate background task active while session A exits -> deferred in _resources.
        monkeypatch.setattr(rt.backend, "background_active", lambda: True)
        await cleanup_a()
        assert svc_a.agent.provider._client.is_closed() is False
        assert len(rt.backend._resources) >= 1
        # Once background completes, session B's cleanup flushes both B AND A's deferred provider!
        monkeypatch.setattr(rt.backend, "background_active", lambda: False)
        await cleanup_b()
        assert svc_a.agent.provider._client.is_closed() is True
        assert svc_b.agent.provider._client.is_closed() is True
        assert rt.backend._resources == []
        await pool.close_all()

    asyncio.run(_run())


def test_edge_bug14c_snapshot_skips_actively_leased_peer_deliverables(tmp_path):
    from codepulse.artifacts import record_workspace_deliverable, snapshot_protected_deliverables
    from codepulse.session.lease import SessionLease

    peer_file = tmp_path / "report.html"
    peer_file.write_text("<h1>peer v1</h1>", encoding="utf-8")
    record_workspace_deliverable(tmp_path, peer_file, "sess-peer")

    # Without active lease, foreign deliverable IS guarded.
    guarded_idle = snapshot_protected_deliverables(tmp_path, "sess-me", Conversation())
    assert peer_file.resolve() in guarded_idle

    # While peer session holds an active execution lease, do NOT guard/rollback its live file!
    lease = SessionLease.acquire(tmp_path, "sess-peer", client="terminal", run_id="r-peer")
    try:
        guarded_live = snapshot_protected_deliverables(tmp_path, "sess-me", Conversation())
        assert peer_file.resolve() not in guarded_live
    finally:
        lease.release()


@pytest.mark.parametrize("committed", [False, True])
def test_edge_bug11_epilogue_isolates_journal_prune_error(tmp_path, monkeypatch, committed):
    journal = ExecutionJournal(tmp_path)
    try:
        orig_checkpoint = journal.checkpoint

        def _boom(run_id, messages, *, status="running", report=None):
            if status != "running" and not committed:
                raise ValueError("commit fault")
            orig_checkpoint(run_id, messages, status=status, report=report)
            if status != "running":
                raise ValueError("retention fault after commit")

        monkeypatch.setattr(journal, "checkpoint", _boom)
        provider = _StubProvider([[TextDelta("ok"), StreamEnd("stop", 10, 5)]])
        conv = Conversation()
        conv.add_user("hi")
        agent = Agent(provider, Registry(), "sys", cwd=str(tmp_path))
        agent.execution_journal = journal
        events = asyncio.run(_collect(agent.run(conv)))
        terminal = [ev for ev in events if ev.done]
        assert len(terminal) == 1
        saved = journal.get(agent.execution_id)
        if committed:
            assert terminal[0].outcome == "answered" and terminal[0].err is None
            assert saved["status"] == "answered" and saved["report"] == agent.completion_report
        else:
            assert terminal[0].outcome == "failed" and terminal[0].err
            assert terminal[0].stop_reason == "persistence_failed"
            assert saved["status"] == "interrupted"
    finally:
        journal.close()


def test_edge_bug13_and_bug15_session_pruning_and_per_provider_max_concurrency(tmp_path):
    from codepulse.llm import generation_options
    from codepulse.llm.anthropic_provider import AnthropicProvider
    from codepulse.session.lease import SessionLease
    from codepulse.sessions import prune_old_sessions

    # 1) prune_old_sessions keeps newest + active leased session.
    for i in range(6):
        w = Writer(tmp_path, f"s-prune-{i}")
        w.append(Message("user", f"msg {i}"))
        w.close()
        os.utime(w.path, (2000 + i * 10, 2000 + i * 10))
    lease = SessionLease.acquire(tmp_path, "s-prune-0", client="terminal", run_id="r0")
    try:
        removed = prune_old_sessions(tmp_path, max_sessions=3, keep_session_id="s-prune-5")
        assert removed == 3
        # s-prune-0 survived due to active lease; s-prune-4 & s-prune-5 survived as newest.
        assert (tmp_path / ".codepulse" / "sessions" / "s-prune-0").is_dir()
        assert (tmp_path / ".codepulse" / "sessions" / "s-prune-5").is_dir()
        assert not (tmp_path / ".codepulse" / "sessions" / "s-prune-1").exists()
    finally:
        lease.release()

    # 2) params.max_concurrency wires to provider._max_concurrency and is stripped from request kwargs.
    cfg = ProviderConfig(
        name="custom",
        model="claude-sonnet-4-5",
        protocol="anthropic",
        api_key="sk-test",
        base_url="https://api.anthropic.com",
        params={"max_concurrency": 3},
    )
    assert "max_concurrency" not in generation_options(cfg)
    anth = AnthropicProvider(cfg)
    assert anth._max_concurrency == 3
    assert anth._endpoint_host == "api.anthropic.com"
    info = _provider_gate_key(anth)
    assert info is not None and info[1] == 3
    asyncio.run(close_provider(anth))


def test_edge_bug17_layer1_preview_includes_exact_omitted_line_range():
    from codepulse.compact.layer1 import _preview_head_tail

    content = "\n".join(f"line_{i:04d}: payload value {i}" for i in range(1, 601))
    preview = _preview_head_tail(content)
    assert "共 600 行" in preview
    assert "已省略第" in preview
    assert "read(offset=" in preview

