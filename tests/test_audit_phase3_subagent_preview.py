from __future__ import annotations

import asyncio
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from codepulse.agent.agent_tool import AgentTool
from codepulse.agent.context import active_agent
from codepulse.conversation import Conversation
from codepulse.desktop.chat.desktop_runs import DesktopRuns, session_key
from codepulse.desktop.desktop_glass_turns import _GlassTurnsMixin
from codepulse.desktop.shell.desktop_runtime_setup import RuntimeSetupController
from codepulse.permission.engine import PermissionEngine
from codepulse.task import Manager, Status
from codepulse.tool.static_preview import StaticPreviews


def test_task_manager_cancel_session_isolated(tmp_path: Path) -> None:
    async def _run() -> None:
        mgr = Manager(max_running=4, task_timeout=10.0)
        events = {k: asyncio.Event() for k in ("s1", "s2", "none")}
        releases = {k: asyncio.Event() for k in ("s1", "s2", "none")}

        class _SlowAgent:
            def __init__(self, key: str):
                self.key = key
            def permission_note(self) -> str:
                return ""
            async def run_to_completion(self, conv, task, q):
                events[self.key].set()
                try:
                    await releases[self.key].wait()
                    return f"done:{self.key}"
                except asyncio.CancelledError:
                    raise

        t1 = await mgr.launch(_SlowAgent("s1"), Conversation(), "a1", "task", session_id="s1")
        t2 = await mgr.launch(_SlowAgent("s2"), Conversation(), "a2", "task", session_id="s2")
        t0 = await mgr.launch(_SlowAgent("none"), Conversation(), "a0", "task", session_id="")
        for ev in events.values():
            await ev.wait()

        # Empty session_id must cancel nothing
        assert mgr.cancel_session("") == 0

        # DesktopRuns.release(force=True) cancels only s1
        stub_controller = SimpleNamespace(identity=None, discard=lambda: None, close=lambda: None)
        stub_run = SimpleNamespace(
            running=True,
            runner=SimpleNamespace(cancel=lambda: None),
            controller=stub_controller,
            pending=[],
            thread=None,
            page=None,
        )
        stub_win = SimpleNamespace(
            session_controller=stub_controller,
            _cancel_requested=threading.Event(),
            _stopped=False,
            _approvals=None,
            task_manager=mgr,
        )
        dr = DesktopRuns(stub_win)
        dr.runs[session_key(tmp_path, "s1")] = stub_run
        with patch("codepulse.background.background_hub", return_value=SimpleNamespace(kill_scope=lambda _s: None)):
            dr.release(tmp_path, "s1", force=True)

        await asyncio.sleep(0.05)
        assert mgr.get(t1).status is Status.CANCELLED
        assert mgr.get(t2).status is Status.RUNNING
        assert mgr.get(t0).status is Status.RUNNING

        # _GlassTurnsMixin.stop() cancels only active session_id (s2)
        fake_glass = SimpleNamespace(
            project=tmp_path,
            session_id="s2",
            _cancel_requested=threading.Event(),
            _stopped=False,
            _stage_status=lambda _s: None,
            session_runs=SimpleNamespace(current=lambda: SimpleNamespace(runner=SimpleNamespace(cancel=lambda: None))),
            _approvals=None,
            task_manager=mgr,
        )
        _GlassTurnsMixin.stop(fake_glass)
        await asyncio.sleep(0.05)
        assert mgr.get(t2).status is Status.CANCELLED
        assert mgr.get(t0).status is Status.RUNNING

        releases["none"].set()
        await asyncio.wait_for(mgr.wait_all(), timeout=2.0)
        assert mgr.get(t1).status is Status.CANCELLED
        assert mgr.get(t2).status is Status.CANCELLED
        assert mgr.get(t0).status is Status.COMPLETED

    asyncio.run(_run())


def test_subagent_nesting_and_permission_ceiling_preserved(tmp_path: Path) -> None:
    for origin in ("fork", "definition", "team"):
        fake_agent = SimpleNamespace(origin=origin, is_subagent=True)
        with active_agent(fake_agent, Conversation()):
            res = AgentTool._nested_block()
            assert res is not None and res.code == "nested_agent_blocked"
    parent = PermissionEngine(tmp_path, mode="default")
    child = PermissionEngine(tmp_path, mode="bypassPermissions", parent=parent)
    assert child.mode == "default"
    assert child.check("run", {"command": "python -c 1"}).effect == "ask"


def test_task_notification_truncated() -> None:
    big = SimpleNamespace(id="t1", name="big", status=Status.COMPLETED, result="R" * 200_000, err=None, note="")
    notif = RuntimeSetupController._task_notification(big)
    assert len(notif) <= 25 * 1024
    assert "通知正文已截断" in notif
    small = SimpleNamespace(id="t2", name="small", status=Status.COMPLETED, result="ok", err=None, note="")
    notif_small = RuntimeSetupController._task_notification(small)
    assert "ok" in notif_small and "已截断" not in notif_small


def test_inline_slot_not_starved_by_bg() -> None:
    async def _run() -> None:
        mgr = Manager(max_running=4, task_timeout=10.0)
        started = [asyncio.Event() for _ in range(3)]
        release = asyncio.Event()

        class _BgAgent:
            def __init__(self, idx: int):
                self.idx = idx
            def permission_note(self) -> str:
                return ""
            async def run_to_completion(self, conv, task, q):
                started[self.idx].set()
                await release.wait()
                return "bg"

        for i in range(3):
            await mgr.launch(_BgAgent(i), Conversation(), f"bg{i}", "task")
        for ev in started:
            await ev.wait()

        class _InlineAgent:
            def permission_note(self) -> str:
                return ""
            async def run_to_completion(self, conv, task, q):
                return "inline_ok"

        out = await asyncio.wait_for(mgr.run_inline(_InlineAgent(), Conversation(), "hi", asyncio.Queue()), timeout=0.5)
        assert out == "inline_ok"
        release.set()
        await mgr.wait_all()

    asyncio.run(_run())


def test_static_preview_close_scope_and_headers(tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (site / ".env").write_text("SECRET=1", encoding="utf-8")
    (site / "app.py").write_text("print(1)", encoding="utf-8")

    pv = StaticPreviews()
    try:
        s1 = pv.start(site / "index.html", scope=(str(site), "sess1"))
        s2 = pv.start(site / "index.html", scope=(str(site), "sess2"))
        url = s1["url"]
        assert url == s2["url"]
        port = int(url.split(":")[2].split("/")[0])
        opener = build_opener(ProxyHandler({}))

        with opener.open(Request(url), timeout=3) as r:
            assert r.status == 200
            hdrs = {k.lower(): v for k, v in r.headers.items()}
            assert hdrs.get("x-content-type-options") == "nosniff"
            assert hdrs.get("referrer-policy") == "no-referrer"
            assert "content-security-policy" in hdrs

        # Host spoofing & secret files remain 403
        try:
            opener.open(Request(url, headers={"Host": "evil.example:1234"}), timeout=3)
            raise AssertionError("expected 403")
        except HTTPError as exc:
            assert exc.code == 403
        base = url.rsplit("/", 1)[0]
        for secret in (".env", "app.py"):
            try:
                opener.open(Request(f"{base}/{secret}"), timeout=3)
                raise AssertionError(f"expected 403 for {secret}")
            except HTTPError as exc:
                assert exc.code == 403

        # Closing sess1 keeps server alive while sess2 still references root
        assert pv.close_scope(site, "sess1") == 0
        with opener.open(Request(url), timeout=3) as r:
            assert r.status == 200

        # Closing sess2 stops the HTTP server immediately
        assert pv.close_scope(site, "sess2") == 1
        time.sleep(0.1)
        sock = socket.socket()
        sock.settimeout(0.5)
        try:
            assert sock.connect_ex(("127.0.0.1", port)) != 0
        finally:
            sock.close()
    finally:
        pv.close()
