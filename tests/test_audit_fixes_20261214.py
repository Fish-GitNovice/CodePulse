"""Regression tests for audit findings fixed on 2026-12-14."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest


def test_shell_blacklist_closes_ps_escape_wrapper_flags_and_separator_bypasses():
    from codepulse.permission.blacklist import dangerous_command_reason

    assert dangerous_command_reason(r'Write-Output "\$(Remove-Item -Recurse -Force C:\)"') is not None
    assert dangerous_command_reason(r'echo "\$(rm -rf /)"') is not None
    assert dangerous_command_reason('echo "rm -rf /" | sudo -u root sh') is not None
    assert dangerous_command_reason('echo "rm -rf /" | xargs -0 sh') is not None
    assert dangerous_command_reason('echo "rm -rf /" | env -i bash') is not None
    assert dangerous_command_reason("rm -rf .; echo hi") is not None
    assert dangerous_command_reason(r"rm -rf C:\; echo hi") is not None
    assert dangerous_command_reason(r"rm -rf C:\Windows; echo hi") is not None
    # Safe text sinks remain allowed.
    assert dangerous_command_reason('echo "rm -rf /"') is None
    assert dangerous_command_reason('echo "rm -rf /" | grep rm') is None


def test_markdown_href_rejects_control_chars_and_embedded_whitespace():
    from codepulse.public_http import is_safe_markdown_href

    assert is_safe_markdown_href("java\tscript:alert(1)") is False
    assert is_safe_markdown_href("file\n:///C:/Windows/calc.exe") is False
    assert is_safe_markdown_href("\x01file:///etc/passwd") is False
    assert is_safe_markdown_href("https://example.com/docs") is True
    assert is_safe_markdown_href("#section-1") is True


def test_stream_markdown_status_words_crlf_fences_and_stable_cut():
    from codepulse.stream_markdown import PlainLabelStream, fence_tail, plain_response_labels, stable_cut

    # 1. Inline code inside table/prose must not corrupt column index, ^ anchor, or spacing.
    table = "| 函数 | 说明 | 测试结果 |\n| --- | --- | --- |\n| `foo()` | 正常 | ✅ |\n"
    assert "| `foo()` | 正常 | 通过 |" in plain_response_labels(table)
    assert plain_response_labels("`ok` ✅ 没问题\n") == "`ok` ✅ 没问题\n"
    assert plain_response_labels("| ✅ `test_ok` 通过 |\n") == "| `test_ok` 通过 |\n"

    # 2. Single-line triple-backtick code span must not open a fence.
    single_line = "```code``` 说明\n# 🔥 标题\n"
    assert "🔥" not in plain_response_labels(single_line)

    # 3. Streaming split across CRLF boundary matches stateless rendering.
    full = "| 测试结果 |\r\n| --- |\r\n| ✅ |\r\n"
    stream = PlainLabelStream()
    stream.render("| 测试结果 |\r")
    rendered = stream.render(full)
    assert rendered == plain_response_labels(full)

    # 4. Blockquote unclosed fence does not stall stable_cut; indented fence inside list stays grouped.
    bq = "> ```python\n> x = 1\n\nNext para\n\nAnother\n"
    assert stable_cut(bq) > 0
    lst = "1. item 1\n\n  ```python\n  x = 1\n  ```\n\n2. item 2\n"
    assert stable_cut(lst) == 0

    # 5. fence_tail strips CRLF and fence indentation.
    ft = fence_tail("  ```py\r\n  x = 1\r\n  ```\r\n")
    assert ft == ("py", "x = 1", True)


def test_tool_catalog_failure_reason_handles_leading_json_scalars():
    from codepulse.tool_catalog import failure_reason

    assert failure_reason("502 Bad Gateway") == "502 Bad Gateway"
    assert failure_reason("null pointer dereference") == "null pointer dereference"
    assert failure_reason('{"error": "boom"}') == "boom"


def test_parse_retry_after_rejects_non_finite_and_falls_back():
    from codepulse.llm.errors import parse_retry_after

    err_inf = SimpleNamespace(response=SimpleNamespace(headers={"retry-after": "inf"}))
    assert parse_retry_after(err_inf) is None
    err_nan = SimpleNamespace(response=SimpleNamespace(headers={"retry-after-ms": "nan"}))
    assert parse_retry_after(err_nan) is None
    err_fallback = SimpleNamespace(response=SimpleNamespace(headers={"retry-after-ms": "bad", "retry-after": "5"}))
    assert parse_retry_after(err_fallback) == 5.0


def test_memory_manager_apply_bad_action_does_not_raise_unbound_local(tmp_path):
    from codepulse.memory.manager import MemoryManager

    mgr = MemoryManager(tmp_path, user_dir=tmp_path / "user-mem")
    saved = mgr.apply([{"action": "create", "type": ["project"], "slug": "bad", "content": "x"}])
    assert saved == []


def test_instructions_single_line_triple_backtick_does_not_suppress_include(tmp_path):
    from codepulse.memory.instructions import load_instructions

    inc = tmp_path / "extra.md"
    inc.write_text("INCLUDED_RULE", encoding="utf-8")
    doc = tmp_path / "CODEPULSE.md"
    doc.write_text("```code``` inline\n@include extra.md\n", encoding="utf-8")
    loaded = load_instructions(tmp_path)
    assert "INCLUDED_RULE" in loaded


def test_file_edit_crlf_multiple_matches_keeps_line_numbers():
    from codepulse.tool.files import _locate_unique_span

    res = _locate_unique_span("a\r\nb\r\nc\r\na\r\nb\r\n", "a\nb", "x\ny")
    assert not isinstance(res, tuple)
    assert "第 1、4 行" in res.content


def test_mutations_file_lock_honors_timeout_even_with_operation(tmp_path, monkeypatch):
    from codepulse.mutations import Operation, file_lock

    target = tmp_path / "a.txt"
    op = Operation()

    if hasattr(__import__("os"), "name") and __import__("os").name == "nt":
        import msvcrt

        def always_busy(*_a, **_kw):
            raise PermissionError("locked")

        monkeypatch.setattr(msvcrt, "locking", always_busy)
    else:
        import fcntl

        def always_busy(*_a, **_kw):
            raise BlockingIOError("locked")

        monkeypatch.setattr(fcntl, "flock", always_busy)

    with pytest.raises(TimeoutError):
        with file_lock(target, op, timeout=0.05):
            pass


def test_sessions_codec_preview_pua_and_fast_path_metadata(tmp_path):
    from codepulse.sessions_codec import _ArchiveReplay, _preview_text

    # Private-use placeholder in text must not trigger IndexError.
    preview = _preview_text("`x` and \ue010999\ue011")
    assert "x" in preview

    # Large file fast-path (>256 KB) preserves middle metadata & renamed title before compact.
    archive = tmp_path / "sess.jsonl"
    lines = [
        json.dumps({"role": "user", "content": "first question", "ts": 1.0}),
        json.dumps({"role": "assistant", "content": "a" * 80_000, "ts": 2.0}),
        json.dumps({"type": "metadata", "explicitly_created": True, "model": "m-mid", "provider": "p-mid", "ts": 3.0}),
        json.dumps({"type": "snapshot", "title": "重命名后的标题", "messages": [], "ts": 4.0}),
        json.dumps({"role": "assistant", "content": "b" * 220_000, "ts": 5.0}),
        json.dumps({"type": "compact", "messages": [{"role": "user", "content": "summary"}], "ts": 6.0}),
    ]
    archive.write_text("\n".join(lines) + "\n", encoding="utf-8")
    replay = _ArchiveReplay(keep_messages=True)
    replay.feed_file(archive)
    assert replay.saved_title == "重命名后的标题"
    assert replay.model == "m-mid"
    assert replay.provider == "p-mid"
    assert replay.explicitly_created is True


def test_task_manager_adopt_running_promotes_inline_object_in_place(tmp_path):
    from codepulse.conversation import Conversation
    from codepulse.task.manager import Manager, Status

    async def run():
        mgr = Manager(max_running=1)
        gate = asyncio.Event()
        events: asyncio.Queue = asyncio.Queue()

        class FakeAgent:
            provider = SimpleNamespace(model="m", context_window=1000)

            async def run_to_completion(self, conv, task, ev):
                await gate.wait()
                return "done"

        agent = FakeAgent()
        conv = Conversation()
        inline_bt = mgr.begin_inline(agent, conv, "worker", "task", events)
        assert inline_bt.status is Status.QUEUED

        # Acquire inline slots first so inline_bt stays QUEUED when adopted.
        await mgr._inline_slots.acquire()
        await mgr._inline_slots.acquire()
        try:
            work = asyncio.create_task(mgr.run_inline(agent, conv, "task", events, inline_bt=inline_bt))
            await asyncio.sleep(0)
            task_id = await mgr.adopt_running(agent, conv, "worker", events, work, inline_id=inline_bt.id)
            assert mgr.get(task_id) is inline_bt
            assert inline_bt.is_inline is False
        finally:
            mgr._inline_slots.release()
            mgr._inline_slots.release()

        # Slot released -> run_inline updates the SAME object to RUNNING.
        await asyncio.sleep(0.02)
        assert mgr.get(task_id).status is Status.RUNNING
        gate.set()
        await mgr.wait_all()
        assert mgr.get(task_id).status is Status.COMPLETED

    asyncio.run(run())


def test_playwright_guard_route_blocks_nested_iframe_and_3xx_ssrf(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from codepulse import public_http
    monkeypatch.setattr(public_http.socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 443))])
    response = SimpleNamespace(status_code=302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
    monkeypatch.setattr(public_http, "open_public_stream", lambda *a, **kw: nullcontext(response))
    from codepulse.automation.browser import BrowserWorker

    captured = []

    class RouteCapableContext:
        pages = []
        def set_default_timeout(self, ms): pass
        def set_default_navigation_timeout(self, ms): pass
        def on(self, ev, cb): pass
        def route(self, pattern, cb): captured.append((pattern, cb))
        def route_web_socket(self, pattern, cb): pass
        def close(self): pass

    exe = tmp_path / "chrome.exe"
    exe.write_bytes(b"")
    worker = BrowserWorker(tmp_path / "home")
    worker.playwright = SimpleNamespace(
        chromium=SimpleNamespace(
            executable_path=str(exe),
            launch_persistent_context=lambda *a, **kw: RouteCapableContext(),
        ),
        stop=lambda: None,
    )
    try:
        worker._start(str(tmp_path), None)
        guard = captured[0][1]

        # 2-level nested about:blank iframe inside public page targeting localhost -> blocked.
        top = SimpleNamespace(url="https://example.com/", parent_frame=None, page=None)
        mid = SimpleNamespace(url="about:blank", parent_frame=top, page=None)
        leaf = SimpleNamespace(url="about:blank", parent_frame=mid, page=None)
        actions = []

        class NestedRoute:
            request = SimpleNamespace(url="http://127.0.0.1:8080/secret", frame=leaf, headers={}, resource_type="fetch")
            def abort(self, reason=""): actions.append(("abort", reason))
            def continue_(self): actions.append(("continue", ""))

        guard(NestedRoute())
        assert actions == [("abort", "accessdenied")]

        # Public URL returning 302 Location to metadata IP -> blocked.
        actions2 = []

        class RedirectRoute:
            request = SimpleNamespace(url="https://example.com/jump", frame=top, headers={}, resource_type="document",
                                      all_headers=dict, method="GET", post_data_buffer=None)
            def fulfill(self, response=None): actions2.append(("fulfill", ""))
            def abort(self, reason=""): actions2.append(("abort", reason))
            def continue_(self): actions2.append(("continue", ""))

        guard(RedirectRoute())
        assert actions2 == [("abort", "accessdenied")]
    finally:
        worker.close()


def test_headless_permission_allow_compat_and_blocked_exit_code():
    from codepulse.agent.headless_runtime import HeadlessProtocolServer
    from codepulse.permission.models import PermissionRequest

    frames = []

    class FakeService:
        agent = SimpleNamespace(cwd=".")
        conversation = SimpleNamespace(history=[])
        def cancel(self): return False

    server = HeadlessProtocolServer(FakeService(), writer=frames.append)

    async def run():
        req = PermissionRequest("bash", {"command": "ls"}, "", "need approval", "shell")
        task = asyncio.create_task(server.request_permission(req))
        await asyncio.sleep(0)
        assert frames and frames[0]["type"] == "permission_request"
        assert frames[0]["command"] == "ls"
        assert "allow_once" in frames[0]["options"]
        perm_id = frames[0]["permission_id"]
        await server.handle_line(json.dumps({"id": 1, "op": "permission_reply", "permission_id": perm_id, "decision": "allow"}))
        decision = await task
        assert decision == "allow"

    asyncio.run(run())


def test_memory_manager_facade_does_not_overwrite_project_root_and_extracts_json(tmp_path):
    from codepulse.llm import Message, StreamEnd, TextDelta
    from codepulse.memory.manager import Manager

    readme = tmp_path / "README.md"
    readme.write_text("# Keep me", encoding="utf-8")
    user_mem = tmp_path / "user-mem"

    class FakeExtractProvider:
        async def stream(self, _req):
            payload = json.dumps([
                {
                    "action": "create",
                    "type": "project",
                    "slug": "coding_style",
                    "title": "Coding style",
                    "content": "Prefer strict type annotations.",
                    "evidence": "以后请严格使用类型注解",
                }
            ], ensure_ascii=False)
            yield TextDelta(payload)
            yield StreamEnd(stop_reason="end_turn")

    mgr = Manager(tmp_path, user_dir=user_mem, provider=FakeExtractProvider())
    assert mgr.project_dir == (tmp_path / ".codepulse" / "memory").resolve()
    asyncio.run(mgr.update_async([Message("user", "以后请严格使用类型注解")]))
    assert (mgr.project_dir / "project_coding_style.md").exists()
    mgr.clear("project")
    assert readme.exists()
    assert not (mgr.project_dir / "project_coding_style.md").exists()


def test_frozen_worker_allowlist_covers_internal_module_spawns():
    import scripts.launch_desktop as launcher

    for mod in (
        "codepulse.desktop.shell.desktop_splash",
        "codepulse.terminal_capture",
        "codepulse.account.server",
        "codepulse.ui_test",
        "codepulse.media.game_assets",
        "mcp_server_fetch",
        "playwright",
    ):
        assert mod in launcher.FROZEN_WORKER_MODULES


def test_completion_tracker_recovers_from_read_only_probe_miss(tmp_path):
    from codepulse.llm import ToolCallComplete
    from codepulse.tool.base import Result
    from codepulse.verification import CompletionTracker

    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete("c1", "read", {"path": "typo.py"}), Result("not found", True, "file_not_found"), read_only=True)
    assert tracker.assessment()["status"] == "partial"

    tracker.observe(ToolCallComplete("c2", "read", {"path": "real.py"}), Result("ok", False), read_only=True)
    # 成功读取别的文件不能证明先前缺失的目标已经恢复。
    assert tracker.assessment()["status"] == "partial"
    tracker.observe(ToolCallComplete("retry", "read", {"path": "typo.py"}), Result("ok"), read_only=True)
    assert tracker.assessment()["status"] == "answered"

    # Hard permission failures must stay blocked even after a later read succeeds.
    tracker.observe(ToolCallComplete("c3", "read", {"path": "/etc/secret"}), Result("denied", True, "permission_denied"), read_only=True)
    tracker.observe(ToolCallComplete("c4", "read", {"path": "real.py"}), Result("ok", False), read_only=True)
    assert tracker.assessment()["status"] == "needs_attention"


def test_session_controller_append_seeds_live_meta_with_first_message_title(tmp_path):
    from codepulse import sessions
    from codepulse.conversation import Conversation
    from codepulse.session.controller import SessionController

    controller = SessionController(tmp_path)
    conv = Conversation()
    controller.bind(tmp_path, conv, session_id="live-seed-1")
    try:
        conv.add_user("排查这个登录超时问题")
        meta = sessions._get_remembered_meta(str(tmp_path), "live-seed-1")
        assert meta is not None
        assert meta.message_count == 1
        assert "排查这个登录超时问题" in meta.title
    finally:
        controller.close()


def test_headless_resume_preserves_prior_usage_and_excludes_synthetic_timeout_answer(tmp_path, monkeypatch):
    from codepulse import headless
    from codepulse.config import project_config_path
    from codepulse.llm import StreamEnd, TextComplete, TextDelta
    from codepulse.sessions import load_session

    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    cfg_path = project_config_path(tmp_path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        "providers:\n  - name: p\n    protocol: openai\n    api_key: local\n    model: m1\n",
        encoding="utf-8",
    )

    class P:
        name = "p"
        model = "m1"
        def __init__(self, events): self._events = events
        async def stream(self, _req, **_kw):
            for ev in self._events:
                if isinstance(ev, float):
                    await asyncio.sleep(ev)
                else:
                    yield ev
        async def close(self): pass

    res1 = asyncio.run(headless.run_headless_async(
        headless.parse_args(["--cwd", str(tmp_path), "--no-mcp", "first"]),
        provider_factory=lambda _c: P([TextDelta("ok1"), TextComplete(), StreamEnd("end_turn", 100, 20)]),
        summary_factory=lambda _c: None,
    ))
    assert res1.exit_code == 0

    res2 = asyncio.run(headless.run_headless_async(
        headless.parse_args(["--cwd", str(tmp_path), "--no-mcp", "--resume", res1.session_id, "second"]),
        provider_factory=lambda _c: P([TextDelta("ok2"), TextComplete(), StreamEnd("end_turn", 50, 10)]),
        summary_factory=lambda _c: None,
    ))
    assert res2.exit_code == 0
    _, restored = load_session(str(tmp_path), res1.session_id)
    assert restored.usage[0] == 150 and restored.usage[1] == 30

    # Timeout must not leak CANCELLED_NOTICE into HeadlessResult.answer.
    res3 = asyncio.run(headless.run_headless_async(
        headless.parse_args(["--cwd", str(tmp_path), "--no-mcp", "--timeout", "0.05", "slow"]),
        provider_factory=lambda _c: P([0.5, TextDelta("never")]),
        summary_factory=lambda _c: None,
    ))
    assert res3.status == "timeout" and res3.exit_code == 124
    assert res3.answer == ""


def test_background_config_strips_residual_effort_and_thinking_and_prose_ui_quality(tmp_path):
    from codepulse.config import ProviderConfig
    from codepulse.reasoning import background_config, with_reasoning_level
    from codepulse.ui_quality import UIQuality

    claude_cfg = with_reasoning_level(
        ProviderConfig("a", "anthropic", "k", "claude-opus-4-6"),
        "high",
    )
    bg_claude = background_config(claude_cfg, reset_reasoning=False)
    assert bg_claude.thinking is False
    assert "output_config" not in bg_claude.params

    qwen_cfg = with_reasoning_level(
        ProviderConfig("q", "openai-compat", "k", "qwen3.8-plus", provider="dashscope"),
        "high",
    )
    bg_qwen = background_config(qwen_cfg, reset_reasoning=False)
    assert bg_qwen.thinking is False
    assert bg_qwen.params.get("extra_body", {}).get("enable_thinking") is False

    uq = UIQuality(tmp_path)
    uq.request("写一篇关于前端网页设计的调研报告")
    assert not uq.active


def test_frozen_command_python_does_not_execute_desktop(tmp_path, monkeypatch):
    from codepulse import python_runtime as runtime

    monkeypatch.setattr(runtime.sys, "frozen", True, raising=False)
    monkeypatch.setattr(runtime.sys, "executable", str(tmp_path / "CodePulse.exe"))
    monkeypatch.setattr(runtime.shutil, "which", lambda name: None)
    assert runtime.command_python(tmp_path) is None
    assert runtime.command_environment(tmp_path, {"PATH": "old"}) == {"PATH": "old"}
    python = tmp_path / "python.exe"
    monkeypatch.setattr(runtime.shutil, "which", lambda name: str(python))
    assert runtime.command_python(tmp_path) == python
