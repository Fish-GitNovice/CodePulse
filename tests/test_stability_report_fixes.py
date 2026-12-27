"""Regression tests for long-run stability and resource-leak report fixes."""
from __future__ import annotations

import asyncio
import logging
import sys
import time


from codepulse import session_cache, sessions
from codepulse.account import local_runner
from codepulse.account.server import AuthDatabase, _AuthHTTPServer, make_handler
from codepulse.automation.server import AutomationService
from codepulse.background import BackgroundTasks
from codepulse.conversation import Conversation
from codepulse.desktop.shell import desktop_logging
from codepulse.documents import document_layout
from codepulse.server.app import ServerState, create_app
from codepulse.server.turn_hub import TurnEventHub, make_turn_key
from codepulse.task.manager import Manager


def test_desktop_logging_routes_qt_separately_and_downgrades_webengine_noise(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_logging, "_HOOKS_INSTALLED", True)
    monkeypatch.setattr(desktop_logging, "_ACTIVE_LOG_PATH", None)
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    qt_logger = logging.getLogger("codepulse.qt")
    saved_qt_handlers = list(qt_logger.handlers)
    saved_qt_prop = qt_logger.propagate
    saved_qt_level = qt_logger.level
    try:
        log_file = desktop_logging.configure_desktop_logging(tmp_path, capture_qt=True)
        qt_log_file = tmp_path / desktop_logging.QT_LOG_FILENAME
        assert desktop_logging._is_qt_webengine_noise(
            "Refused to execute the redirect specified via '<meta http-equiv='refresh' content='...'>'."
        )
        assert desktop_logging._is_qt_webengine_noise(
            "Blocked script execution in 'https://www.scnet.cn/ui/console/index.html'"
        )
        assert desktop_logging._is_qt_webengine_noise("[fetch request error] /api/x")
        assert desktop_logging._is_qt_webengine_noise("Hydration completed but contains mismatches.")
        assert not desktop_logging._is_qt_webengine_noise("QObject: Cannot create children for parent")

        # Qt logger must not propagate routine warnings/errors into desktop.log.
        assert qt_logger.propagate is False
        qt_logger.error("routine qt warning")
        logging.getLogger("codepulse.app.test").warning("real app warning")
        for h in list(root.handlers) + list(qt_logger.handlers):
            h.flush()

        desktop_text = log_file.read_text(encoding="utf-8")
        qt_text = qt_log_file.read_text(encoding="utf-8")
        assert "real app warning" in desktop_text
        assert "routine qt warning" not in desktop_text
        assert "routine qt warning" in qt_text
    finally:
        for h in list(root.handlers):
            if h not in saved_handlers:
                root.removeHandler(h)
                h.close()
        root.setLevel(saved_level)
        for h in list(qt_logger.handlers):
            if h not in saved_qt_handlers:
                qt_logger.removeHandler(h)
                h.close()
        qt_logger.propagate = saved_qt_prop
        qt_logger.setLevel(saved_qt_level)


def test_background_task_releases_process_handle_after_completion(tmp_path):
    mgr = BackgroundTasks()
    try:
        view = mgr.start(
            "",
            argv=[sys.executable, "-c", "print('bg-done-ok')"],
            cwd=tmp_path,
            scope=(str(tmp_path), "s1"),
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = mgr.get(view.terminal_id)
            if cur is not None and not cur.running:
                break
            time.sleep(0.02)
        time.sleep(0.15)
        task = mgr._tasks[view.terminal_id]
        assert task.ended_at is not None
        assert task.process is None
        assert "bg-done-ok" in mgr.full_output(view.terminal_id, scope=(str(tmp_path), "s1"))
    finally:
        mgr.clear()


def test_automation_service_close_disposes_jobs_sqlite_engine(tmp_path):
    home = tmp_path / "auto"
    svc = AutomationService(home)
    svc.start()
    svc.close()
    assert svc._jobstore_engine is None
    jobs_db = home / "jobs.sqlite3"
    assert jobs_db.exists()
    # On Windows this fails with WinError 32 if SQLAlchemy still holds an open handle.
    jobs_db.unlink()
    assert not jobs_db.exists()


def test_server_lifespan_sweeps_idle_runtimes(tmp_path):
    from starlette.testclient import TestClient

    proj = tmp_path / "proj"
    proj.mkdir()
    state = ServerState(
        token="tok",
        extra_projects=[proj],
        allowed_hosts={"testserver"},
        idle_sweep_interval_seconds=0.05,
    )
    state.runtime_pool.idle_ttl_seconds = 0.01
    rt, _evicted = state.runtime_pool.acquire(proj)
    assert state.runtime_pool.size() == 1
    assert rt.is_idle()
    app = create_app(state)
    with TestClient(app):
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and state.runtime_pool.size() > 0:
            time.sleep(0.02)
        assert state.runtime_pool.size() == 0
        assert rt.closed is True


def test_document_layout_prune_removes_orphan_render_dirs_and_counts_in_cache_budget(tmp_path, monkeypatch):
    cache_root = tmp_path / "cache"
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(cache_root))
    doc_dir = cache_root / "document-layout"
    orphan = doc_dir / "render-abandoned123"
    orphan.mkdir(parents=True)
    (orphan / "source.docx").write_bytes(b"x" * 1024)
    fake_pdf = doc_dir / ("a" * 64 + ".pdf")
    fake_pdf.write_bytes(b"p" * 2048)

    sess_entry = cache_root / "sessions" / "projhash" / "s1"
    sess_entry.mkdir(parents=True)
    (sess_entry / "state.json").write_bytes(b"s" * 2048)

    # First verify orphan dir is removed while valid PDF stays within limit.
    assert document_layout.prune_cache(root=doc_dir) is True
    assert not orphan.exists()
    assert fake_pdf.exists()

    # Now tighten total session_cache budget so document-layout bytes push sessions over limit.
    monkeypatch.setattr(session_cache, "BUDGET_BYTES", 3000)
    session_cache.prune_budget(root=cache_root)
    assert not sess_entry.exists()
    assert fake_pdf.exists()


def test_turn_hub_close_turn_clears_service_and_task_refs(tmp_path):
    hub = TurnEventHub()
    key = make_turn_key(tmp_path, "s1")
    rec = hub.reserve(key)
    assert rec is not None
    rec.service = object()
    rec.task = object()
    hub.close_turn(rec, status="completed")
    assert rec.service is None
    assert rec.task is None
    assert rec.pending_permissions == {}


def test_account_log_rotation_and_disconnect_suppression(tmp_path):
    log_path = tmp_path / "server.log"
    log_path.write_bytes(b"a" * 200)
    local_runner._rotate_log_if_needed(log_path, max_bytes=100, backup_count=2)
    assert not log_path.exists()
    assert (tmp_path / "server.log.1").read_bytes() == b"a" * 200
    log_path.write_bytes(b"b" * 200)
    local_runner._rotate_log_if_needed(log_path, max_bytes=100, backup_count=2)
    assert (tmp_path / "server.log.1").read_bytes() == b"b" * 200
    assert (tmp_path / "server.log.2").read_bytes() == b"a" * 200

    db = AuthDatabase(tmp_path / "auth.db", scrypt_n=1 << 12)
    srv = _AuthHTTPServer(("127.0.0.1", 0), make_handler(db), db=db, public_base_url="")
    try:
        try:
            raise ConnectionResetError(10054, "reset")
        except ConnectionResetError:
            # Must return silently without calling BaseServer.handle_error.
            srv.handle_error(None, ("127.0.0.1", 1234))
    finally:
        srv.server_close()
        db.close()


def test_task_manager_closes_owned_provider_at_most_once(tmp_path):
    closed_calls: list[str] = []

    class _FakeProvider:
        def __init__(self, label: str) -> None:
            self.label = label

        async def close(self) -> None:
            closed_calls.append(self.label)

    class _FailingAgent:
        _owns_provider = True

        def __init__(self, label: str) -> None:
            self.provider = _FakeProvider(label)

        async def run_to_completion(self, _conv, _task, _events):
            raise RuntimeError("boom")

    async def exercise():
        mgr = Manager(max_running=4, max_pending=10, max_retained=1, storage_dir=tmp_path / "tasks")
        ids = []
        for i in range(4):
            tid = await mgr.launch(_FailingAgent(f"p-{i}"), Conversation(), f"n-{i}", "work")
            ids.append(tid)
        done_q = mgr.subscribe_done()
        for _ in range(4):
            await asyncio.wait_for(done_q.get(), timeout=5.0)
        await asyncio.sleep(0.05)
        if hasattr(mgr, "_cleanup_tasks") and mgr._cleanup_tasks:
            await asyncio.gather(*list(mgr._cleanup_tasks), return_exceptions=True)

    asyncio.run(exercise())
    assert sorted(closed_calls) == ["p-0", "p-1", "p-2", "p-3"]


def test_sessions_persistent_list_index_skips_archive_reparse_on_cold_memory(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    sessions.set_client(sessions.CLIENT_DESKTOP)
    proj = tmp_path / "proj"
    proj.mkdir()
    for i in range(5):
        conv = Conversation()
        conv.add_user(f"question {i}")
        conv.add_assistant(f"answer {i}")
        sessions.save_session(str(proj), f"sess-{i}", conv, title=f"title-{i}")

    first = sessions.list_sessions(str(proj))
    assert len(first) == 5

    # Simulate a fresh process: clear in-memory caches while keeping disk cache.
    with sessions._META_CACHE_LOCK:
        sessions._LAST_META.clear()
        sessions._LAST_META_FINGERPRINT.clear()
    sessions._listed_jsonl_meta.cache_clear()
    with sessions._META_MEMO_LOCK:
        sessions._LOADED_META_CACHE.clear()

    feeds = []
    orig_feed = sessions._ArchiveReplay.feed_file

    def spy_feed(self, path, offset=0):
        feeds.append(path)
        return orig_feed(self, path, offset)

    monkeypatch.setattr(sessions._ArchiveReplay, "feed_file", spy_feed)
    second = sessions.list_sessions(str(proj))
    assert feeds == []
    assert [m.session_id for m in second] == [m.session_id for m in first]
    assert [m.title for m in second] == [m.title for m in first]
