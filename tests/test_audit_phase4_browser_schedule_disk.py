from __future__ import annotations

import io
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codepulse import public_http
from codepulse.automation import browser as browser_mod, runner as auto_runner, store as auto_store
from codepulse.automation.browser import (
    BrowserWorker,
    http_url,
    protected_target_reason,
)
from codepulse.automation.errors import AutomationError
from codepulse.automation.runner import ServiceWorkers, _pump_bounded_output, _prune_result_logs
from codepulse.automation.server import AutomationService, _configure_daemon_logging
from codepulse.tool.base import _prune_tool_results


def test_browser_host_split_and_noncanonical_ips() -> None:
    # Backward compatibility when split_local=False
    assert public_http.classify_browser_host("127.0.0.1", resolve=False) == "local"
    assert public_http.classify_browser_host("10.0.0.1", resolve=False) == "local"
    assert public_http.classify_browser_host("169.254.169.254", resolve=False) == "metadata"
    assert public_http.classify_browser_host("8.8.8.8", resolve=False) == "public"

    # Split classification when split_local=True
    assert public_http.classify_browser_host("127.0.0.1", resolve=False, split_local=True) == "loopback"
    assert public_http.classify_browser_host("localhost", resolve=False, split_local=True) == "loopback"
    assert public_http.classify_browser_host("10.0.0.1", resolve=False, split_local=True) == "private_lan"
    assert public_http.classify_browser_host("192.168.1.1", resolve=False, split_local=True) == "private_lan"
    assert public_http.classify_browser_host("fc00::1", resolve=False, split_local=True) == "private_lan"
    assert public_http.classify_browser_host("100.64.0.1", resolve=False, split_local=True) == "metadata"

    # Interactive mode allows loopback preview, rejects private LAN and noncanonical IPs
    assert http_url("http://127.0.0.1:8080/index.html") == "http://127.0.0.1:8080/index.html"
    assert http_url("http://10.0.0.1/admin", allowed_lan_hosts=("10.0.0.1",)) == "http://10.0.0.1/admin"
    for blocked in (
        "file:///etc/passwd",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/",
        "http://2852039166/",
        "http://0xa9fea9fe/",
        "http://0251.0376.0251.0376/",
        "http://127.1/",
        "http://10.0.0.1/admin",
        "http://192.168.1.1/",
        "http://[fc00::1]/",
    ):
        try:
            http_url(blocked)
            raise AssertionError(f"expected block for {blocked}")
        except ValueError:
            pass

    # Scheduled mode blocks loopback by default
    try:
        http_url("http://127.0.0.1:8080/", owner="scheduled")
        raise AssertionError("expected scheduled loopback block")
    except ValueError as exc:
        assert "回环" in str(exc)


def test_browser_download_cap_removes_partial(tmp_path: Path) -> None:
    target = tmp_path / "dl.bin"
    big_src = tmp_path / "src.bin"
    big_src.write_bytes(b"X" * 2048)

    bw = BrowserWorker(tmp_path)
    try:
        class _FakeDownload:
            suggested_filename = "dl.bin"
            def path(self): return str(big_src)
            def failure(self): return None

        class _FakeDownloadCtx:
            value = _FakeDownload()
            def __enter__(self): return self
            def __exit__(self, *a): return False

        class _FakePage:
            def expect_download(self, timeout=25000): return _FakeDownloadCtx()

        class _FakeLocator:
            def click(self): pass

        bw._page = lambda *_a, **_k: ("p1", _FakePage())  # type: ignore[method-assign]
        bw._locator = lambda *_a, **_k: _FakeLocator()  # type: ignore[method-assign]
        with patch.object(browser_mod, "MAX_DOWNLOAD_BYTES", 1024):
            try:
                bw._dispatch(("proj", "interactive", "default"), "browser", {
                    "action": "download",
                    "locator": {"by": "text", "value": "get"},
                    "path": str(target),
                })
                raise AssertionError("expected download cap error")
            except ValueError as exc:
                assert "上限" in str(exc)
        assert not target.exists()

        # Protected target rules preserved
        assert protected_target_reason(Path(r"C:\Windows\System32\evil.dll")) is not None
    finally:
        bw.close()


def test_browser_idle_ttl_owner_close_and_timeout_recovery(tmp_path: Path) -> None:
    bw = BrowserWorker(tmp_path)
    try:
        closed_keys: list[tuple] = []

        class _FakeCtx:
            def __init__(self, key):
                self.key = key
                self.browser = None
            def close(self):
                closed_keys.append(self.key)

        k_inter = ("projA", "interactive", "s1")
        k_sched = ("projA", "scheduled", "s1")
        k_old = ("projB", "interactive", "s2")
        for k in (k_inter, k_sched, k_old):
            bw.contexts[k] = _FakeCtx(k)
            bw.pages[k] = {}
            bw.headless[k] = True
            bw.last_used[k] = time.monotonic()
            pdir = tmp_path / "browser-profiles" / f"prof_{k[0]}_{k[1]}_{k[2]}"
            pdir.mkdir(parents=True)
            bw.profile_dirs[k] = pdir

        # Stale profile gets pruned; active profile preserved
        stale_dir = tmp_path / "browser-profiles" / "stale_old"
        stale_dir.mkdir(parents=True)
        (stale_dir / "f").write_bytes(b"123")
        old_ts = time.time() - (31 * 86400)
        os.utime(stale_dir, (old_ts, old_ts))

        bw.last_used[k_old] = time.monotonic() - (browser_mod.IDLE_TTL_SECONDS + 10)
        bw._reap_idle_and_profiles()
        assert k_old not in bw.contexts
        assert k_inter in bw.contexts
        assert k_sched in bw.contexts
        assert not stale_dir.exists()
        assert bw.profile_dirs[k_inter].exists()

        # close_all(interactive_only=True) closes interactive only
        res = bw.close_all(interactive_only=True)
        assert res["closed"] == 1
        assert k_inter not in bw.contexts
        assert k_sched in bw.contexts

        # Timeout kills driver process tree and clears poisoned state cleanly
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        bw._pw_proc = proc
        gate = threading.Event()

        def stuck_call(key, tool, args, policy=None):
            gate.wait(5.0)
            raise RuntimeError("unblocked after kill")

        bw._call = stuck_call  # type: ignore[method-assign]
        orig_future = bw.executor.submit

        class _FastTimeoutFuture:
            def __init__(self, real):
                self._real = real
            def result(self, timeout=None):
                return self._real.result(timeout=0.15)
            def done(self):
                return self._real.done()
            def add_done_callback(self, cb):
                self._real.add_done_callback(cb)

        def spy_submit(fn, *a, **kw):
            fut = orig_future(fn, *a, **kw)
            return _FastTimeoutFuture(fut) if fn == stuck_call else fut

        with patch.object(bw.executor, "submit", side_effect=spy_submit):
            try:
                bw.call("projX", "browser", {"action": "open"})
                raise AssertionError("expected timeout AutomationError")
            except AutomationError as exc:
                assert "超时" in str(exc)
        gate.set()
        time.sleep(0.3)
        assert proc.poll() is not None
        assert bw._poisoned is False
    finally:
        bw.close()


def test_schedule_delete_stops_running_concurrency_and_risk(tmp_path: Path) -> None:
    home = tmp_path / "auto"
    home.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    st = auto_store.Store(home)
    task_id = "b" * 32
    spec = {
        "name": "t",
        "kind": "agent",
        "prompt": "hi",
        "trigger": "interval",
        "seconds": 60,
        "timeout_seconds": 30,
        "notifications": "none",
        "revision": "r1",
        "execution": {"permission_mode": "bypassPermissions"},
    }
    st.put(task_id, str(proj), spec, "active")

    # ServiceWorkers.stop_task terminates the running subprocess tree
    sw = ServiceWorkers(home, register=False)
    proc = sw.start("run1", [sys.executable, "-c", "import time; time.sleep(30)"], env=os.environ.copy(), task_id=task_id)
    assert proc is not None
    svc = object.__new__(AutomationService)
    svc.home = home
    svc.store = st
    svc.lock = threading.RLock()
    svc.workers = sw
    svc.scheduler = SimpleNamespace(get_jobs=list, get_job=lambda _j: None, remove_job=lambda _j: None)

    listed = svc.dispatch("schedule_list", str(proj), {})
    assert listed["tasks"][0]["risk_level"] == "high"
    # Default mcp_tool_scope is 'tools', legacy 'servers' remains accepted
    assert svc._execution_policy({"permission_mode": "default"})["mcp_tool_scope"] == "tools"
    assert svc._execution_policy({"permission_mode": "default", "mcp_tool_scope": "servers"})["mcp_tool_scope"] == "servers"

    del_res = svc.dispatch("schedule", str(proj), {"action": "delete", "task_id": task_id})
    assert del_res["terminated_runs"] == 1
    assert proc.poll() is not None
    sw.release("run1")
    sw.close()

    # FileLock concurrent re-entry still records 'skipped'
    task2 = "c" * 32
    st.put(task2, str(proj), {**spec, "execution": {"permission_mode": "default"}}, "active")

    class _FakeProc:
        returncode = 0
        stdout = None
        def wait(self, timeout=None):
            time.sleep(0.4)
            return 0

    fake_workers = SimpleNamespace(stopping=False, start=lambda *a, **k: _FakeProc(), release=lambda _r: None)
    with patch.object(auto_runner.ServiceWorkers, "lookup", return_value=fake_workers), \
         patch("codepulse.automation.runner.Store", return_value=st), \
         patch("codepulse.automation.runner.notify", lambda *a, **k: None), \
         patch("codepulse.automation.runner.task_environment", lambda *a, **k: {}):
        t1 = threading.Thread(target=auto_runner.run_task, args=(str(home), task2, True, "r1"))
        t2 = threading.Thread(target=auto_runner.run_task, args=(str(home), task2, True, "r1"))
        t1.start()
        time.sleep(0.1)
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
    statuses = [r["status"] for r in st.runs(str(proj), task2)]
    assert "skipped" in statuses

    # Global concurrency semaphore caps parallel agent runs at <= 2
    active = 0
    max_active = 0
    lock = threading.Lock()

    class _CountingProc:
        returncode = 0
        stdout = None
        def wait(self, timeout=None):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.2)
            with lock:
                active -= 1
            return 0

    cw = SimpleNamespace(stopping=False, start=lambda *a, **k: _CountingProc(), release=lambda _r: None)
    threads = []
    with patch.object(auto_runner.ServiceWorkers, "lookup", return_value=cw), \
         patch("codepulse.automation.runner.Store", return_value=st), \
         patch("codepulse.automation.runner.notify", lambda *a, **k: None), \
         patch("codepulse.automation.runner.task_environment", lambda *a, **k: {}):
        for i in range(5):
            tid = f"{i:032x}"
            st.put(tid, str(proj), {**spec, "execution": {"permission_mode": "default"}}, "active")
            th = threading.Thread(target=auto_runner.run_task, args=(str(home), tid, True, "r1"))
            threads.append(th)
            th.start()
        for th in threads:
            th.join(timeout=5.0)
    assert max_active <= 2


def test_disk_quotas_and_service_log_rotation(tmp_path: Path) -> None:
    # 1. Daemon RotatingFileHandler rotates service.log cleanly on Windows
    log_home = tmp_path / "svc_log"
    log_home.mkdir()
    orig_out, orig_err = sys.stdout, sys.stderr
    import logging
    handler = _configure_daemon_logging(log_home)
    try:
        chunk = "L" * 10000
        for _ in range(260):  # ~2.6 MiB > 2 MiB
            logging.getLogger("audit.test").info(chunk)
        handler.flush()
    finally:
        sys.stdout, sys.stderr = orig_out, orig_err
        logging.getLogger().removeHandler(handler)
        handler.close()
    assert (log_home / "service.log").exists()
    assert (log_home / "service.log.1").exists()

    # 2. results/*.log streaming cap & total-byte prune
    res_dir = tmp_path / "results"
    res_dir.mkdir()
    capped = res_dir / "cap.log"
    _pump_bounded_output(io.BytesIO(b"A" * 5000), capped, limit=1024)
    data = capped.read_bytes()
    assert b"log truncated at 10 MiB" in data
    assert len(data) < 1200

    for idx in range(3):
        p = res_dir / f"r{idx}.log"
        p.write_bytes(b"B" * 600)
        os.utime(p, (time.time() - (100 - idx), time.time() - (100 - idx)))
    with patch.object(auto_runner, "MAX_RESULT_LOGS_TOTAL_BYTES", 1500):
        _prune_result_logs(res_dir)
    assert sum(p.stat().st_size for p in res_dir.glob("*.log")) <= 1500

    # 3. tool-results/raw-* age & byte prune
    tr_dir = tmp_path / "tool-results"
    tr_dir.mkdir()
    old_f = tr_dir / "raw-old"
    old_f.write_bytes(b"X" * 100)
    old_ts = time.time() - (15 * 86400)
    os.utime(old_f, (old_ts, old_ts))
    new_f = tr_dir / "raw-new"
    new_f.write_bytes(b"Y" * 100)
    _prune_tool_results(tr_dir)
    assert not old_f.exists()
    assert new_f.exists()


def test_execute_agent_max_tokens_budget_cancels_and_reports(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from codepulse.automation import store as store_mod
    from codepulse.automation.runner import execute_agent

    home = tmp_path / "auto_budget"
    home.mkdir()
    proj = tmp_path / "proj_budget"
    proj.mkdir()
    st = store_mod.Store(home)
    tid = "d" * 32
    spec = {
        "name": "budget-test",
        "kind": "agent",
        "prompt": "work",
        "trigger": "interval",
        "seconds": 60,
        "timeout_seconds": 30,
        "max_tokens": 10_000,
        "notifications": "none",
        "revision": "r1",
        "execution": {"permission_mode": "default"},
    }
    st.put(tid, str(proj), spec, "active")
    run_id = st.begin(st.get(tid, str(proj)), scheduled=False)
    assert run_id is not None

    cancelled: list[bool] = []
    seen_owner: list[str] = []

    class _FakeAgent:
        def __init__(self, *_a, **_k):
            self.execution_journal = None
            self.requested_execution_id = None
            self.resume_execution_id = None
            self.completion_report = {"unverified_operations": []}

        def cancel(self):
            cancelled.append(True)

        async def run(self, conv):
            seen_owner.append(os.environ.get("CODEPULSE_AUTOMATION_OWNER", ""))
            from codepulse.llm import StreamEnd
            from codepulse.llm.usage_budget import current_budget
            budget = current_budget.get()
            assert budget is not None
            budget.charge(StreamEnd(input_tokens=6000, output_tokens=6000))
            yield SimpleNamespace(err=None, outcome="answered", tool=None)

    class _FakeRegistry:
        sandbox = None
        def register(self, _tool): pass
        def external_permission_tools(self): return ()
        def get(self, _name): return None

    async def _fake_connect_mcp(*_a, **_k):
        return None, []

    async def _fake_close_res(*_a, **_k):
        return None

    class _FakeLease:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    fake_pcfg = SimpleNamespace(name="p", model="m")
    monkeypatch.delenv("CODEPULSE_AUTOMATION_OWNER", raising=False)
    with patch("codepulse.agent.Agent", _FakeAgent), \
         patch("codepulse.model_scope.validate_execution_source", return_value={}), \
         patch("codepulse.model_scope.load_execution_config", return_value=SimpleNamespace(providers=[fake_pcfg])), \
         patch("codepulse.reasoning.with_reasoning_level", return_value=fake_pcfg), \
         patch("codepulse.llm.new_provider", return_value=fake_pcfg), \
         patch("codepulse.llm.summary_provider_for", return_value=None), \
         patch("codepulse.tool.new_default_registry", return_value=_FakeRegistry()), \
         patch("codepulse.runtime_services.connect_background_mcp", side_effect=_fake_connect_mcp), \
         patch("codepulse.automation.runner._close_resources", side_effect=_fake_close_res), \
         patch("codepulse.execution.ExecutionJournal", return_value=SimpleNamespace(claim=lambda *_a, **_k: _FakeLease(), restore=lambda *_a, **_k: None)), \
         patch("codepulse.hook.load_with_pending", return_value=(None, [])), \
         patch("codepulse.skills.load_catalog_with_pending", return_value=(SimpleNamespace(to_prompt_records=list), [])), \
         patch("codepulse.memory.manager.MemoryManager", return_value=SimpleNamespace(build_system_reminder=lambda: "")), \
         patch("codepulse.memory.context_trust.prompt_instructions", return_value=""), \
         patch("codepulse.prompt.build_system_prompt", return_value=""), \
         patch("codepulse.prompt.render_skills_catalog", return_value=""), \
         patch("codepulse.permission.PermissionEngine", return_value=object()):
        # Ensure clean env restoration after test
        try:
            asyncio.run(execute_agent(home, tid, run_id))
        finally:
            monkeypatch.delenv("CODEPULSE_AUTOMATION_OWNER", raising=False)

    assert seen_owner == ["scheduled"]
    assert cancelled == [True]
    run_row = next(r for r in st.runs(str(proj), tid) if r["id"] == run_id)
    assert run_row["status"] == "needs_attention"
    assert "Token 预算" in run_row["result"]

