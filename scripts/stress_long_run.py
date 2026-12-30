"""Long-running stability and memory stress benchmark for CodePulse.

Runs realistic multi-turn, multi-session, streaming, switching, and background-task
workloads inside isolated temporary directories (never touching ~/.codepulse or the
repository workspace) and reports latency trends, process private memory, handle
counts, tracemalloc growth, Qt object retention, and module cache sizes.

Usage::

    python scripts/stress_long_run.py
    python scripts/stress_long_run.py --scenario desktop_session_switching --switches 500 --no-trace
    python scripts/stress_long_run.py --scenario desktop_session_switching
    python scripts/stress_long_run.py --scale heavy --json-out report.json
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import gc
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace
import weakref

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def process_metrics() -> dict[str, int]:
    """Return current process memory (bytes) and open handle count."""
    from codepulse import observability

    result: dict[str, int] = {"rss_bytes": 0, "private_bytes": 0, "handles": 0}
    mem = observability._windows_memory_counters()
    if mem is not None:
        result["rss_bytes"], result["private_bytes"] = int(mem[0]), int(mem[1])
    handles = observability.open_handle_count()
    if handles is not None:
        result["handles"] = int(handles)
    return result


def summarize_latencies(samples_ms: list[float]) -> dict[str, float]:
    if not samples_ms:
        return {"count": 0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0,
                "early_p50_ms": 0.0, "late_p50_ms": 0.0, "degradation_ratio": 1.0}
    ordered = sorted(samples_ms)
    n = len(ordered)
    p95_idx = min(n - 1, max(0, int(n * 0.95)))
    chunk = max(1, n // 4)
    early = statistics.median(samples_ms[:chunk])
    late = statistics.median(samples_ms[-chunk:])
    ratio = round(late / max(early, 0.05), 2)
    return {
        "count": n,
        "p50_ms": round(statistics.median(ordered), 2),
        "p95_ms": round(ordered[p95_idx], 2),
        "max_ms": round(ordered[-1], 2),
        "early_p50_ms": round(early, 2),
        "late_p50_ms": round(late, 2),
        "degradation_ratio": ratio,
    }


def _allocation_snapshot() -> tracemalloc.Snapshot | None:
    return tracemalloc.take_snapshot() if tracemalloc.is_tracing() else None


def top_tracemalloc_diffs(snap_before: tracemalloc.Snapshot | None, snap_after: tracemalloc.Snapshot | None,
                          limit: int = 8) -> list[dict[str, object]]:
    if snap_before is None or snap_after is None:
        return []
    diffs = snap_after.compare_to(snap_before, "lineno")
    rows: list[dict[str, object]] = []
    for stat in diffs[:limit]:
        if stat.size_diff <= 0:
            continue
        frame = stat.traceback[0]
        rows.append({
            "location": f"{Path(frame.filename).name}:{frame.lineno}",
            "size_diff_kib": round(stat.size_diff / 1024, 1),
            "count_diff": stat.count_diff,
            "total_kib": round(stat.size / 1024, 1),
        })
    return rows


def collect_cache_sizes() -> dict[str, int]:
    """Inspect known module-level caches without importing heavy optional modules prematurely."""
    targets = [
        ("sessions_codec._LOADED_META_CACHE", "codepulse.sessions_codec", "_LOADED_META_CACHE"),
        ("session_telemetry._ARCHIVE_CACHE", "codepulse.session_telemetry", "_ARCHIVE_CACHE"),
        ("session.projects._resolved_cache", "codepulse.session.projects", "_resolved_cache"),
        ("config._MCP_LAYER_CACHE", "codepulse.config", "_MCP_LAYER_CACHE"),
        ("config._WARNED_PLAINTEXT_KEYS", "codepulse.config", "_WARNED_PLAINTEXT_KEYS"),
        ("skills.catalog._DIR_SKILLS_CACHE", "codepulse.skills.catalog", "_DIR_SKILLS_CACHE"),
        ("skills.parser._SKILL_DIR_CACHE", "codepulse.skills.parser", "_SKILL_DIR_CACHE"),
        ("mcp.catalog_cache._DOC_CACHE", "codepulse.mcp.catalog_cache", "_DOC_CACHE"),
        ("metrics._METRICS_WRITE_COUNTERS", "codepulse.metrics", "_METRICS_WRITE_COUNTERS"),
        ("request_trace._PAYLOAD_OVERSIZE_WARNED", "codepulse.request_trace", "_PAYLOAD_OVERSIZE_WARNED"),
        ("automation.paths._RESTRICTED_PATHS", "codepulse.automation.paths", "_RESTRICTED_PATHS"),
        ("provider_quota._QUOTA_CACHE", "codepulse.provider_quota", "_QUOTA_CACHE"),
        ("provider_quota._USAGE_DATASET_CACHE", "codepulse.provider_quota", "_USAGE_DATASET_CACHE"),
        ("desktop_chat_code._NORMALIZED_FORMAT_CACHE", "codepulse.desktop.chat.desktop_chat_code", "_NORMALIZED_FORMAT_CACHE"),
        ("desktop_chat_code._ASYNC_RELATIVE_CACHE", "codepulse.desktop.chat.desktop_chat_code", "_ASYNC_RELATIVE_CACHE"),
        ("desktop_chat_widgets._INLINE_PILL_V_BOUNDS", "codepulse.desktop.chat.desktop_chat_widgets", "_INLINE_PILL_V_BOUNDS"),
        ("desktop_chat_widgets._ACTION_ICON_CACHE", "codepulse.desktop.chat.desktop_chat_widgets", "_ACTION_ICON_CACHE"),
        ("desktop_chat_widgets._CACHED_BROWSER_REFS", "codepulse.desktop.chat.desktop_chat_widgets", "_CACHED_BROWSER_REFS"),
        ("desktop_activity_items._ROW_OPTICAL_CACHE", "codepulse.desktop.chat.desktop_activity_items", "_ROW_OPTICAL_CACHE"),
        ("desktop_clarification._TAG_PILL_CACHE", "codepulse.desktop.chat.desktop_clarification", "_TAG_PILL_CACHE"),
        ("desktop_typography._SIDEBAR_TEXT_CACHE", "codepulse.desktop.theme.desktop_typography", "_SIDEBAR_TEXT_CACHE"),
        ("desktop_typography._font_bases", "codepulse.desktop.theme.desktop_typography", "_font_bases"),
        ("desktop_config_watch._RESOLVED", "codepulse.desktop.shell.desktop_config_watch", "_RESOLVED"),
        ("desktop_ui._FONT_CACHE", "codepulse.desktop.theme.desktop_ui", "_FONT_CACHE"),
        ("desktop_ui._OVERLAY_CACHE", "codepulse.desktop.theme.desktop_ui", "_OVERLAY_CACHE"),
    ]
    out: dict[str, int] = {}
    for label, mod_name, attr in targets:
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        obj = getattr(mod, attr, None)
        if obj is not None:
            try:
                out[label] = len(obj)
            except TypeError:
                pass
    return out


def _flush_qt_deletions(qapp) -> None:
    from PySide6.QtCore import QEvent

    for _ in range(3):
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
    gc.collect()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _qt_object_counts() -> dict[str, int]:
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QTextDocument
    from PySide6.QtWidgets import QApplication, QWidget
    from shiboken6 import isValid

    counts: Counter[str] = Counter()
    all_widgets = QApplication.allWidgets()
    counts["allWidgets"] = len(all_widgets)
    for w in all_widgets:
        if not isValid(w):
            continue
        name = type(w).__name__
        if name in {
            "ChatTranscript", "ChatMessage", "ActivityPanel", "ChatTextBrowser",
            "CodeCardOverlay", "ToolRecordRow", "ExploreGroupRow",
            "MessageAction", "SessionSearchInput", "ProjectRow",
        }:
            counts[name] += 1
    gc.collect()
    for obj in gc.get_objects():
        t = type(obj)
        if t is QTextDocument:
            counts["QTextDocument"] += 1
        elif t is QTimer:
            try:
                if isValid(obj):
                    counts["QTimer_total"] += 1
                    if obj.isActive():
                        counts["QTimer_active"] += 1
            except RuntimeError:
                pass
        elif isinstance(obj, QWidget) and t.__name__ in {"ChatTranscript", "ChatMessage", "ActivityPanel"}:
            counts[f"gc_{t.__name__}"] += 1
    return dict(sorted(counts.items()))


class _StressProvider:
    """Deterministic local provider emitting realistic tool calls, thinking, and markdown."""

    name = "stress-local"
    model = "stress-model"
    context_window = 28_000
    reasoning_label = "medium"
    capabilities = frozenset({"thinking"})

    def __init__(self, *, tool_every: int = 2, summary: bool = False) -> None:
        self.summary = summary
        self.reads = 0
        self._tool_every = tool_every
        self.turn_counter = 0
        self.calls = 0

    async def stream(self, request):
        from codepulse.llm import StreamEnd, TextDelta, ThinkingDelta, ToolCallComplete

        self.calls += 1
        msgs = request.messages
        last = msgs[-1] if msgs else None
        if self.summary:
            yield TextDelta("## Summary\nPreserved state across compaction.\n")
            yield StreamEnd(stop_reason="end_turn", input_tokens=800, output_tokens=120)
            return

        is_after_tool = bool(last and last.role == "user" and last.tool_results)
        if is_after_tool and any(result.is_error for result in last.tool_results):
            raise RuntimeError(f"Workspace read failed at turn {self.turn_counter}")
        if not is_after_tool and (self.turn_counter % self._tool_every == 0):
            self.reads += 1
            idx = self.turn_counter % 10
            yield ThinkingDelta(f"Checking workspace file notes_{idx}.py before answering.\n")
            yield ToolCallComplete(
                f"call_{self.calls}",
                "read",
                {"path": f"notes_{idx}.py"},
            )
            yield StreamEnd(
                stop_reason="tool_calls",
                input_tokens=1200 + len(msgs) * 180, output_tokens=90,
            )
            return

        self.turn_counter += 1
        n = self.turn_counter
        yield ThinkingDelta(f"Synthesizing findings for turn {n}.\n")
        body = (
            f"### Turn {n} Analysis\n\n"
            f"Checked `notes_{n % 10}.py` and verified `handler_{n}` against the active invariants.\n\n"
            f"| Metric | Value | Note |\n"
            f"| --- | --- | --- |\n"
            f"| Turn | `{n}` | steady |\n"
            f"| Window | `{len(msgs)}` msgs | active |\n\n"
            f"```python\n"
            f"def step_{n}(items: list[int]) -> int:\n"
            f"    return sum(x * 2 for x in items if x > {n % 5})\n"
            f"```\n\n"
            + (f"Detail paragraph {n}: " + "continuous runtime verification payload. " * 14 + "\n\n") * 2
        )
        for offset in range(0, len(body), 160):
            yield TextDelta(body[offset:offset + 160])
        yield StreamEnd(
            stop_reason="end_turn",
            input_tokens=1400 + len(msgs) * 200, output_tokens=240,
        )


def scenario_core_long_session(scale: str) -> dict[str, object]:
    """Single long session with tool calls, checkpoints, journal, trace, and auto-compaction."""
    from codepulse import sessions
    from codepulse.session.controller import SessionController
    from codepulse.tool import new_default_registry

    turns = 120 if scale == "standard" else 240
    with tempfile.TemporaryDirectory(prefix="cp_stress_core_") as tmp:
        root = Path(tmp)
        proj = root / "proj"
        proj.mkdir()
        for i in range(10):
            (proj / f"notes_{i}.py").write_text(
                f"# module {i}\n" + "\n".join(f"VAL_{j} = {i * 100 + j}  # sample line" for j in range(120)) + "\n",
                encoding="utf-8",
            )

        old_home = os.environ.get("CODEPULSE_HOME")
        old_cache = os.environ.get("CODEPULSE_CACHE_DIR")
        os.environ["CODEPULSE_HOME"] = str(root / "home")
        os.environ["CODEPULSE_CACHE_DIR"] = str(root / "cache")
        sessions.set_client(sessions.CLIENT_TERMINAL)
        try:
            async def _allow(_req):
                return "allow_once"

            async def run_all():
                ctrl = SessionController(proj)
                provider = _StressProvider(tool_every=2)
                summary_provider = _StressProvider(summary=True)
                registry = new_default_registry(proj)
                latencies: list[float] = []
                compactions = 0
                snap_mid = None
                mem_samples: list[dict[str, int]] = []

                ctrl.ensure_writer(model=provider.model, provider=provider.name)
                try:
                    for turn in range(turns):
                        if turn == 15:
                            gc.collect()
                            snap_mid = _allocation_snapshot()
                            mem_samples.append({"turn": turn, **process_metrics()})
                        t0 = time.perf_counter()
                        ctrl.submit_user(f"Inspect notes_{turn % 10}.py and summarize turn {turn}.")
                        agent = ctrl.create_agent(
                            provider,
                            registry,
                            "You are a concise engineering assistant.",
                            permission_prompt=_allow,
                            permission_mode="bypassPermissions",
                            summary_provider=summary_provider,
                        )
                        answered = False
                        async for ev in ctrl.run(agent):
                            if ev.err:
                                raise RuntimeError(f"Turn {turn} failed: {ev.err}")
                            if ev.compact is not None and ev.compact.phase == "after":
                                compactions += 1
                            if ev.done:
                                answered = ev.outcome == "answered"
                        if not answered:
                            raise RuntimeError(f"Turn {turn} did not produce an answer")
                        ctrl.save()
                        latencies.append((time.perf_counter() - t0) * 1000.0)
                        if turn in (turns // 2, turns - 1):
                            gc.collect()
                            mem_samples.append({"turn": turn + 1, **process_metrics()})
                    gc.collect()
                    snap_end = _allocation_snapshot()
                    if provider.turn_counter != turns or not provider.reads or not compactions:
                        raise RuntimeError(f"Missing coverage: {provider.turn_counter=} {provider.reads=} {compactions=}")
                    archive_path = sessions.get_session_file_path(proj, ctrl.session_id)
                    archive_bytes = archive_path.stat().st_size if archive_path.exists() else 0
                    history_len = len(ctrl.conversation.history)
                    checkpoints = len(ctrl.file_history.snapshots) if ctrl.file_history else 0
                finally:
                    ctrl.close(close_journals=True)

                return {
                    "turns": turns,
                    "compactions": compactions,
                    "read_calls": provider.reads,
                    "final_history_messages": history_len,
                    "archive_bytes": archive_bytes,
                    "checkpoints": checkpoints,
                    "latency": summarize_latencies(latencies),
                    "memory_samples": mem_samples,
                    "tracemalloc_growth": top_tracemalloc_diffs(snap_mid, snap_end),
                    "caches": collect_cache_sizes(),
                }

            return asyncio.run(run_all())
        finally:
            if old_home is None:
                os.environ.pop("CODEPULSE_HOME", None)
            else:
                os.environ["CODEPULSE_HOME"] = old_home
            if old_cache is None:
                os.environ.pop("CODEPULSE_CACHE_DIR", None)
            else:
                os.environ["CODEPULSE_CACHE_DIR"] = old_cache


def scenario_runtime_pool_churn(scale: str) -> dict[str, object]:
    """Multi-project SessionService / ProjectRuntimePool / ServerState / usage scan churn."""
    import yaml
    from starlette.testclient import TestClient

    from codepulse import sessions, usage_stats
    from codepulse.conversation import Conversation
    from codepulse.server import ServerState, create_app
    from codepulse.session.runtime_pool import ProjectRuntimePool, SessionBuildSpec, build_session_service

    cycles = 50 if scale == "standard" else 100
    n_projects = 8
    with tempfile.TemporaryDirectory(prefix="cp_stress_pool_") as tmp:
        root = Path(tmp)
        cp_home = root / "home"
        cp_home.mkdir()
        projects = []
        for i in range(n_projects):
            p = root / f"proj_{i}"
            p.mkdir()
            (p / "demo.py").write_text(f"X = {i}\n", encoding="utf-8")
            projects.append(p)
        cfg = {
            "providers": [{
                "name": "local",
                "protocol": "openai-compat",
                "model": "demo-model",
                "base_url": "http://127.0.0.1:9/v1",
                "api_key": "sk-test-placeholder-123456",
                "timeout": 5,
            }],
            "default_provider": "local",
        }
        cfg_file = cp_home / "config.yaml"
        cfg_file.write_text(yaml.safe_dump(cfg), encoding="utf-8")

        old_home = os.environ.get("CODEPULSE_HOME")
        old_cache = os.environ.get("CODEPULSE_CACHE_DIR")
        os.environ["CODEPULSE_HOME"] = str(cp_home)
        os.environ["CODEPULSE_CACHE_DIR"] = str(root / "cache")
        sessions.set_client(sessions.CLIENT_TERMINAL)
        try:
            async def run_pool():
                pool = ProjectRuntimePool(max_projects=4, idle_ttl_seconds=60.0)
                leaked_counts: Counter[str] = Counter()
                latencies: list[float] = []
                mem_samples: list[dict[str, int]] = []
                snap_mid = None
                try:
                    for idx in range(cycles):
                        if idx == 10:
                            gc.collect()
                            snap_mid = _allocation_snapshot()
                            mem_samples.append({"cycle": idx, **process_metrics()})
                        proj = projects[idx % n_projects]
                        t0 = time.perf_counter()
                        conv = Conversation()
                        conv.add_user(f"Cycle {idx} prompt")
                        conv.add_assistant(f"Cycle {idx} reply " + "data " * 40)
                        svc, cleanup = build_session_service(
                            SessionBuildSpec(
                                cwd=proj,
                                model="local",
                                conversation=conv,
                                enable_subagents=True,
                                enable_mcp=False,
                                runtime_pool=pool,
                            )
                        )
                        svc.controller.ensure_writer(model="demo-model", provider="local")
                        for m in conv.messages():
                            svc.controller.append(m)
                        svc.controller.save()
                        refs = {
                            "svc": weakref.ref(svc),
                            "agent": weakref.ref(svc.agent),
                            "ctrl": weakref.ref(svc.controller),
                            "prov": weakref.ref(svc.agent.provider),
                            "reg": weakref.ref(svc.agent.registry),
                        }
                        sid = svc.controller.session_id
                        del conv, svc
                        await cleanup()
                        del cleanup
                        gc.collect()
                        for name, ref in refs.items():
                            if ref() is not None:
                                leaked_counts[name] += 1
                        sessions.list_sessions(str(proj))
                        sessions.load_session(str(proj), sid)
                        latencies.append((time.perf_counter() - t0) * 1000.0)
                        if idx in (cycles // 2, cycles - 1):
                            gc.collect()
                            mem_samples.append({"cycle": idx + 1, **process_metrics()})
                finally:
                    await pool.close_all()

                # Exercise server state endpoints & usage scan over accumulated sessions
                state = ServerState(
                    token="stress-tok",
                    extra_projects=projects,
                    allowed_hosts={"testserver"},
                    user_config_file=cfg_file,
                )
                client = TestClient(create_app(state))
                headers = {"Authorization": "Bearer stress-tok"}
                for proj in projects:
                    r = client.get("/api/sessions", params={"project": str(proj)}, headers=headers)
                    assert r.status_code == 200
                health = client.get("/api/health").json()
                client.close()

                usage_t0 = time.perf_counter()
                scan = usage_stats.scan_usage_dataset([(p, p.name) for p in projects])
                usage_ms = round((time.perf_counter() - usage_t0) * 1000.0, 2)

                gc.collect()
                snap_end = _allocation_snapshot()
                return {
                    "cycles": cycles,
                    "projects": n_projects,
                    "weakref_leaks": dict(leaked_counts),
                    "latency": summarize_latencies(latencies),
                    "usage_scan_ms": usage_ms,
                    "usage_sessions": len(scan.dataset.session_titles),
                    "server_health": {
                        "runtime_pool_size": health.get("runtime_pool_size"),
                        "open_handles": health.get("open_handles"),
                    },
                    "memory_samples": mem_samples,
                    "tracemalloc_growth": top_tracemalloc_diffs(snap_mid, snap_end),
                    "caches": collect_cache_sizes(),
                }

            return asyncio.run(run_pool())
        finally:
            if old_home is None:
                os.environ.pop("CODEPULSE_HOME", None)
            else:
                os.environ["CODEPULSE_HOME"] = old_home
            if old_cache is None:
                os.environ.pop("CODEPULSE_CACHE_DIR", None)
            else:
                os.environ["CODEPULSE_CACHE_DIR"] = old_cache


def _ensure_offscreen_qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        app.setStyle("Fusion")
        app.setQuitOnLastWindowClosed(False)
    return app


def _make_desktop_window(qapp, root: Path):
    from PySide6.QtCore import Qt
    from codepulse import sessions as session_store
    from codepulse.desktop import desktop_glass

    session_store.set_client(session_store.CLIENT_DESKTOP)
    orig_load = desktop_glass.load
    desktop_glass.load = lambda _path: SimpleNamespace(
        providers=[SimpleNamespace(name="local", model="stress-model")]
    )
    try:
        win = desktop_glass.SilverDesktopApp(root)
    finally:
        desktop_glass.load = orig_load
    win.user_config_path = root / "unused-config.yaml"
    win._appearance_controller._timer.stop()
    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    win.resize(1280, 820)
    win.show()
    qapp.processEvents()
    return win


def scenario_desktop_streaming_session(scale: str) -> dict[str, object]:
    """Sustained rich streaming (thinking + tools + tables + code blocks) in one desktop chat."""
    from codepulse.agent import Event, ToolEvent, ToolPhase
    from codepulse.desktop import desktop_events
    from codepulse.tool import Result

    turns = 45 if scale == "standard" else 90
    qapp = _ensure_offscreen_qapp()
    with tempfile.TemporaryDirectory(prefix="cp_stress_stream_") as tmp:
        root = Path(tmp)
        old_home = os.environ.get("CODEPULSE_HOME")
        old_cache = os.environ.get("CODEPULSE_CACHE_DIR")
        os.environ["CODEPULSE_HOME"] = str(root / "home")
        os.environ["CODEPULSE_CACHE_DIR"] = str(root / "cache")
        win = _make_desktop_window(qapp, root)
        try:
            win._set_chat_mode(True)
            turn_latencies: list[float] = []
            scroll_latencies: list[float] = []
            mem_samples: list[dict[str, int]] = []
            qt_samples: list[dict[str, int]] = []
            snap_mid = None

            for turn in range(turns):
                if turn == 8:
                    _flush_qt_deletions(qapp)
                    snap_mid = _allocation_snapshot()
                    mem_samples.append({"turn": turn, **process_metrics()})
                    qt_samples.append({"turn": turn, **_qt_object_counts()})

                t0 = time.perf_counter()
                win.conversation.add_user(f"Explain module_{turn} and provide code + table.")
                win.transcript.start_message("user", f"Explain module_{turn} and provide code + table.")
                win.transcript.start_message("assistant")
                win.transcript.start_activity(time.monotonic())
                win.busy = True
                scope = desktop_events.EventScope.session(win.session_controller.identity)

                # Emit thinking + 3 tool calls + rich markdown in small chunks
                win.messages.put(desktop_events.ModelEvent(Event(thinking=f"Inspecting module_{turn}... "), scope=scope))
                for k in range(3):
                    cid = f"t-{turn}-{k}"
                    win.messages.put(desktop_events.ModelEvent(
                        Event(tool=ToolEvent(cid, "read", {"path": f"src/mod_{turn}_{k}.py"}, ToolPhase.REQUESTED)),
                        scope=scope,
                    ))
                    win.messages.put(desktop_events.ModelEvent(
                        Event(tool=ToolEvent(cid, "read", {"path": f"src/mod_{turn}_{k}.py"}, ToolPhase.END,
                                             result=Result(content=f"line 1..40 of mod_{turn}_{k}\n" * 6))),
                        scope=scope,
                    ))
                payload = (
                    f"### Module {turn} Summary\n\n"
                    f"Uses `engine_{turn}`, `cache_{turn}`, and `worker_{turn}` to keep memory bounded.\n\n"
                    f"| Stage | Latency | Status |\n"
                    f"| --- | --- | --- |\n"
                    f"| Parse | `{turn + 1}ms` | OK |\n"
                    f"| Paint | `{turn + 2}ms` | OK |\n\n"
                    f"```python\n"
                    f"def process_{turn}(records: list[dict]) -> int:\n"
                    f"    total = 0\n"
                    f"    for item in records:\n"
                    f"        total += int(item.get('weight', {turn}))\n"
                    f"    return total\n"
                    f"```\n\n"
                    f"Verified invariants for batch {turn} across `desktop_transcript` and `desktop_chat`.\n"
                )
                for offset in range(0, len(payload), 72):
                    win.messages.put(desktop_events.ModelEvent(
                        Event(text=payload[offset:offset + 72]), scope=scope
                    ))
                    win._drain()
                    qapp.processEvents()
                win.messages.put(desktop_events.ModelEvent(Event(done=True, outcome="answered"), scope=scope))
                win.messages.put(desktop_events.Finished(scope=scope))
                while not win.messages.empty():
                    win._drain()
                qapp.processEvents()
                win.busy = False
                turn_latencies.append((time.perf_counter() - t0) * 1000.0)

                if turn % 10 == 9:
                    print(f"  [stream] {turn + 1}/{turns} last={turn_latencies[-1]:.1f}ms", flush=True)
                    st0 = time.perf_counter()
                    bar = win.transcript.verticalScrollBar()
                    bar.setValue(0)
                    qapp.processEvents()
                    bar.setValue(bar.maximum() // 2)
                    qapp.processEvents()
                    bar.setValue(bar.maximum())
                    qapp.processEvents()
                    scroll_latencies.append((time.perf_counter() - st0) * 1000.0)

                if turn in (turns // 2, turns - 1):
                    _flush_qt_deletions(qapp)
                    mem_samples.append({"turn": turn + 1, **process_metrics()})
                    qt_samples.append({"turn": turn + 1, **_qt_object_counts()})

            _flush_qt_deletions(qapp)
            snap_end = _allocation_snapshot()
            result = {
                "turns": turns,
                "transcript_messages": len(win.transcript.messages),
                "turn_latency": summarize_latencies(turn_latencies),
                "scroll_latency": summarize_latencies(scroll_latencies),
                "memory_samples": mem_samples,
                "qt_samples": qt_samples,
                "tracemalloc_growth": top_tracemalloc_diffs(snap_mid, snap_end),
                "caches": collect_cache_sizes(),
            }
        finally:
            win.close()
            win.deleteLater()
            _flush_qt_deletions(qapp)
            if old_home is None:
                os.environ.pop("CODEPULSE_HOME", None)
            else:
                os.environ["CODEPULSE_HOME"] = old_home
            if old_cache is None:
                os.environ.pop("CODEPULSE_CACHE_DIR", None)
            else:
                os.environ["CODEPULSE_CACHE_DIR"] = old_cache
        return result


def scenario_desktop_session_switching(scale: str, *, switches: int | None = None) -> dict[str, object]:
    """Exercise session page eviction across three projects."""
    from PySide6.QtCore import QEvent

    from codepulse import sessions as session_store
    from codepulse.conversation import Conversation

    n_sessions = 28 if scale == "standard" else 48
    if switches is None:
        switches = 70 if scale == "standard" else 140
    qapp = _ensure_offscreen_qapp()

    with tempfile.TemporaryDirectory(prefix="cp_stress_switch_") as tmp:
        root = Path(tmp)
        old_home = os.environ.get("CODEPULSE_HOME")
        old_cache = os.environ.get("CODEPULSE_CACHE_DIR")
        os.environ["CODEPULSE_HOME"] = str(root / "home")
        os.environ["CODEPULSE_CACHE_DIR"] = str(root / "cache")
        session_store.set_client(session_store.CLIENT_DESKTOP)

        projects = [root / f"proj_{i}" for i in range(3)]
        for p in projects:
            p.mkdir()
        seeded: list[tuple[Path, str]] = []
        for idx in range(n_sessions):
            proj = projects[idx % len(projects)]
            sid = f"sess-{idx:03d}"
            conv = Conversation()
            for t in range(10):
                conv.add_user(f"[{sid}] Question {t} about `symbol_{idx}_{t}`")
                conv.add_assistant(
                    f"[{sid}] Answer {t}\n\n"
                    f"Details referencing `file_{idx}_{t}.py`.\n\n"
                    f"```python\ndef fn_{idx}_{t}():\n    return {idx * 10 + t}\n```\n"
                )
            session_store.save_session(str(proj), sid, conv, title=f"Session {idx:03d}")
            seeded.append((proj, sid))

        win = _make_desktop_window(qapp, projects[0])
        try:
            for p in projects[1:]:
                win.project_registry.add(p)
            win._refresh_sessions()
            qapp.processEvents()

            latencies: list[float] = []
            mem_samples: list[dict[str, int]] = []
            qt_samples: list[dict[str, int]] = []
            snap_mid = None

            for step in range(switches):
                if step == 12:
                    _flush_qt_deletions(qapp)
                    snap_mid = _allocation_snapshot()
                    mem_samples.append({"switch": step, **process_metrics()})
                    qt_samples.append({"switch": step, **_qt_object_counts()})

                proj, sid = seeded[step % n_sessions]
                t0 = time.perf_counter()
                win.conversation_view._request_session_open(proj, sid, title=sid, from_sidebar=True)
                deadline = time.monotonic() + 10.0
                while win.session_id != sid and time.monotonic() < deadline:
                    qapp.processEvents()
                    time.sleep(0.002)
                if win.session_id != sid:
                    raise TimeoutError(f"Timed out switching to {sid} at step {step}")
                qapp.processEvents()
                if step % 5 == 0:
                    win.input.setPlainText(f"draft note for {sid} step {step}")
                latencies.append((time.perf_counter() - t0) * 1000.0)
                # The manual event pump never returns to QApplication.exec().
                # Give evicted pages the same opportunity to die between actions
                # as in a running desktop, independently of the sample cadence.
                qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)

                if step % 15 == 14:
                    print(f"  [switch] {step + 1}/{switches} last={latencies[-1]:.1f}ms", flush=True)
                if step in (switches // 2, switches - 1) or (step + 1) % 100 == 0:
                    _flush_qt_deletions(qapp)
                    mem_samples.append({"switch": step + 1, **process_metrics()})
                    qt_samples.append({"switch": step + 1, **_qt_object_counts()})

            _flush_qt_deletions(qapp)
            snap_end = _allocation_snapshot()
            view = win.conversation_view
            result = {
                "seeded_sessions": n_sessions,
                "switches": switches,
                "cached_pages": len(view.session_cache.pages),
                "cached_states": len(view.session_states),
                "evicted_drafts": len(view._evicted_drafts),
                "latency": summarize_latencies(latencies),
                "memory_samples": mem_samples,
                "qt_samples": qt_samples,
                "tracemalloc_growth": top_tracemalloc_diffs(snap_mid, snap_end),
                "caches": collect_cache_sizes(),
            }
        finally:
            win.close()
            win.deleteLater()
            _flush_qt_deletions(qapp)
            if old_home is None:
                os.environ.pop("CODEPULSE_HOME", None)
            else:
                os.environ["CODEPULSE_HOME"] = old_home
            if old_cache is None:
                os.environ.pop("CODEPULSE_CACHE_DIR", None)
            else:
                os.environ["CODEPULSE_CACHE_DIR"] = old_cache
        return result


def scenario_background_and_telemetry_churn(scale: str) -> dict[str, object]:
    """High-volume background tasks + incremental output reads + telemetry refreshes."""
    from codepulse import session_telemetry, sessions
    from codepulse.background import background_scope
    from codepulse.conversation import Conversation
    from codepulse.task.manager import Manager

    n_tasks = 80 if scale == "standard" else 160
    with tempfile.TemporaryDirectory(prefix="cp_stress_bg_") as tmp:
        root = Path(tmp)
        old_home = os.environ.get("CODEPULSE_HOME")
        old_cache = os.environ.get("CODEPULSE_CACHE_DIR")
        os.environ["CODEPULSE_HOME"] = str(root / "home")
        os.environ["CODEPULSE_CACHE_DIR"] = str(root / "cache")
        sessions.set_client(sessions.CLIENT_TERMINAL)
        try:
            class _FastWorker:
                async def run_to_completion(self, _conv, task, _events):
                    return f"completed {task.id} " + ("payload " * 200)

            async def run_tasks():
                mgr = Manager(storage_dir=root / "tasks")
                latencies: list[float] = []
                mem_samples: list[dict[str, int]] = []
                snap_mid = None
                for i in range(n_tasks):
                    if i == 15:
                        gc.collect()
                        snap_mid = _allocation_snapshot()
                        mem_samples.append({"task": i, **process_metrics()})
                    t0 = time.perf_counter()
                    sid = f"bg-sess-{i % 4}"
                    with background_scope(root, sid):
                        await mgr.launch(_FastWorker(), Conversation(), f"job-{i}", f"work {i}")
                    if i % 8 == 7:
                        await mgr.wait_all()
                    latencies.append((time.perf_counter() - t0) * 1000.0)
                await mgr.wait_all()
                gc.collect()
                mem_samples.append({"task": n_tasks, **process_metrics()})
                snap_end = _allocation_snapshot()

                # Also exercise session_telemetry incremental updates over 4000 appended records
                req_path = root / "requests.jsonl"
                telemetry_ms: list[float] = []
                with req_path.open("w", encoding="utf-8") as fh:
                    for i in range(2000):
                        fh.write(json.dumps({
                            "event": "response",
                            "time": 1700000000.0 + i,
                            "model": "demo-model",
                            "usage_available": True,
                            "input_tokens": 500 + i,
                            "output_tokens": 50,
                        }) + "\n")
                for round_idx in range(20):
                    with req_path.open("a", encoding="utf-8") as fh:
                        for j in range(100):
                            fh.write(json.dumps({
                                "event": "response",
                                "time": 1700005000.0 + round_idx * 100 + j,
                                "model": "demo-model",
                                "usage_available": True,
                                "input_tokens": 800 + j,
                                "output_tokens": 60,
                            }) + "\n")
                    tt0 = time.perf_counter()
                    session_telemetry.load_session_telemetry(root)
                    telemetry_ms.append((time.perf_counter() - tt0) * 1000.0)

                return {
                    "tasks_launched": n_tasks,
                    "retained_tasks": len(mgr.snapshots()),
                    "task_latency": summarize_latencies(latencies),
                    "telemetry_refresh_latency": summarize_latencies(telemetry_ms),
                    "memory_samples": mem_samples,
                    "tracemalloc_growth": top_tracemalloc_diffs(snap_mid, snap_end),
                    "caches": collect_cache_sizes(),
                }

            return asyncio.run(run_tasks())
        finally:
            if old_home is None:
                os.environ.pop("CODEPULSE_HOME", None)
            else:
                os.environ["CODEPULSE_HOME"] = old_home
            if old_cache is None:
                os.environ.pop("CODEPULSE_CACHE_DIR", None)
            else:
                os.environ["CODEPULSE_CACHE_DIR"] = old_cache


SCENARIOS = {
    "core_long_session": scenario_core_long_session,
    "runtime_pool_churn": scenario_runtime_pool_churn,
    "desktop_streaming_session": scenario_desktop_streaming_session,
    "desktop_session_switching": scenario_desktop_session_switching,
    "background_and_telemetry_churn": scenario_background_and_telemetry_churn,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scenario",
        choices=["all", *SCENARIOS.keys()],
        default="all",
        help="Scenario to run (default: all)",
    )
    parser.add_argument(
        "--scale",
        choices=["standard", "heavy"],
        default="standard",
        help="Workload scale (standard or heavy)",
    )
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON report path")
    parser.add_argument("--no-trace", action="store_true",
                        help="Measure process memory and latency without Python allocation tracing")
    parser.add_argument("--switches", type=int, help="Override desktop switch count for longer runs")
    args = parser.parse_args()
    if args.switches is not None:
        if args.switches < 1 or args.scenario not in ("all", "desktop_session_switching"):
            parser.error("--switches needs a positive count and a desktop switching scenario")

    if not args.no_trace:
        tracemalloc.start(4)
    selected = list(SCENARIOS.keys()) if args.scenario == "all" else [args.scenario]
    results: dict[str, object] = {"scale": args.scale, "tracing": tracemalloc.is_tracing(), "scenarios": {}}
    for name in selected:
        t0 = time.perf_counter()
        print(f"=== Running scenario: {name} ({args.scale}) ===", flush=True)
        if name == "desktop_session_switching" and args.switches is not None:
            res = scenario_desktop_session_switching(args.scale, switches=args.switches)
        else:
            res = SCENARIOS[name](args.scale)
        res["wall_seconds"] = round(time.perf_counter() - t0, 2)
        results["scenarios"][name] = res
        print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved JSON report to {args.json_out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
