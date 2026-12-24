"""Tests for Phase 1 (N-1): human-readable permission detail channel and options."""
from __future__ import annotations

import asyncio
import hashlib
import json

from codepulse.agent.headless_runtime import HeadlessProtocolServer
from codepulse.permission.detail import mask_value, plain_text, render
from codepulse.permission.engine import PermissionEngine
from codepulse.permission.models import APPROVAL_DECISIONS, PermissionDecision, PermissionRequest
from codepulse.server.app import ServerState


def _make_engine(tmp_path, *, root_only: bool = False) -> PermissionEngine:
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    engine.sandbox.root_only = root_only
    return engine


def test_run_env_is_redacted_in_detail_without_leaking_values(tmp_path):
    engine = _make_engine(tmp_path)
    args = {
        "command": "git status",
        "shell": "bash",
        "env": {"GIT_SSH_COMMAND": "sh -c x", "CUSTOM_FLAG": "super-secret-val"},
        "expected_exit_codes": [0, 2],
    }
    req = engine.request("run", args, PermissionDecision("ask", "confirm", "command_confirmation"))
    assert "GIT_SSH_COMMAND=***" in req.detail
    assert "CUSTOM_FLAG=***" in req.detail
    assert "sh -c x" not in req.detail
    assert "super-secret-val" not in req.detail
    assert "命令：git status" in req.detail
    assert "解释器：bash" in req.detail
    assert str(engine.cwd) in req.detail
    assert "接受退出码：[0, 2]" in req.detail
    assert req.created_at > 0


def test_mask_value_matches_credential_substrings_and_exec_env():
    assert mask_value("GITHUB_TOKEN", "ghp_123") == "***"
    assert mask_value("OPENAI_API_KEY", "sk-abc") == "***"
    assert mask_value("DB_PASSWORD", "pw") == "***"
    assert mask_value("AUTH_HEADER", "Bearer x") == "***"
    assert mask_value("CLIENT_SECRET", "s3cr3t") == "***"
    assert mask_value("GIT_SSH_COMMAND", "sh -c x") == "***"
    assert mask_value("NORMAL_VAR", "hello") == "hello"


def test_write_and_edit_detail_formatting(tmp_path):
    engine = _make_engine(tmp_path)
    lines = [f"line-{i}" for i in range(1, 26)]
    content = "\n".join(lines)
    write_req = engine.request(
        "write",
        {"path": "demo.txt", "content": content, "overwrite": True},
        PermissionDecision("ask", "confirm", "write_confirmation"),
    )
    assert "路径：demo.txt" in write_req.detail
    assert "操作：覆盖" in write_req.detail
    assert "line-1" in write_req.detail
    assert "line-20" in write_req.detail
    assert "line-21" not in write_req.detail
    assert f"共 25 行 / {len(content)} 字符" in write_req.detail

    edit_req = engine.request(
        "edit",
        {
            "path": "demo.txt",
            "edits": [
                {"old_string": f"old-{i}", "new_string": f"new-{i}"}
                for i in range(1, 5)
            ],
        },
        PermissionDecision("ask", "confirm", "write_confirmation"),
    )
    assert "路径：demo.txt" in edit_req.detail
    assert "- old-1" in edit_req.detail and "+ new-1" in edit_req.detail
    assert "- old-3" in edit_req.detail and "+ new-3" in edit_req.detail
    assert "old-4" not in edit_req.detail
    assert "折叠" in edit_req.detail


def test_automation_detail_for_schedule_browser_and_preview(tmp_path):
    engine = _make_engine(tmp_path)
    long_prompt = "P" * 900
    sched_req = engine.request(
        "schedule",
        {
            "action": "create",
            "name": "nightly",
            "kind": "agent",
            "trigger": "cron",
            "cron": "0 3 * * *",
            "prompt": long_prompt,
        },
        PermissionDecision("ask", "confirm", "automation_confirmation"),
    )
    assert "动作：create" in sched_req.detail
    assert "nightly（agent）" in sched_req.detail
    assert "cron=0 3 * * *" in sched_req.detail
    assert "P" * 800 in sched_req.detail
    assert "P" * 801 not in sched_req.detail

    browser_req = engine.request(
        "browser",
        {
            "action": "download",
            "url": "https://example.com/file.zip",
            "locator": {"by": "text", "value": "Download"},
            "path": "out/file.zip",
        },
        PermissionDecision("ask", "confirm", "automation_confirmation"),
    )
    assert "动作：download" in browser_req.detail
    assert "地址：https://example.com/file.zip" in browser_req.detail
    assert "定位：" in browser_req.detail
    assert "落盘：out/file.zip" in browser_req.detail

    preview_req = engine.request(
        "open_preview",
        {"url": "http://127.0.0.1:8000"},
        PermissionDecision("ask", "confirm", "automation_confirmation"),
    )
    assert "地址：http://127.0.0.1:8000" in preview_req.detail


def test_mcp_skill_and_agent_tools_render_formatted_json(tmp_path):
    engine = _make_engine(tmp_path)
    engine.register_external_tool("mcp__gh__x")
    engine.register_skill_tool("custom_skill_tool")
    engine.register_agent_tool("Agent")
    args = {"b": 2, "a": 1}
    expected_json = json.dumps(args, ensure_ascii=False, indent=2, sort_keys=True)

    mcp_req = engine.request("mcp__gh__x", args, PermissionDecision("ask", "confirm", "mcp_confirmation"))
    skill_req = engine.request("custom_skill_tool", args, PermissionDecision("ask", "confirm", "skill_confirmation"))
    agent_req = engine.request("Agent", args, PermissionDecision("ask", "confirm", "agent_confirmation"))

    assert mcp_req.detail == expected_json
    assert skill_req.detail == expected_json
    assert agent_req.detail == expected_json


def test_plain_text_strips_ansi_and_bidi_controls():
    raw = "\x1b[31mred\x1b[0m\u202esafe\u200btext"
    cleaned = plain_text(raw)
    assert cleaned == "redsafetext"
    assert "\x1b" not in cleaned
    assert "\u202e" not in cleaned
    assert "\u200b" not in cleaned


def test_request_content_is_unchanged_regression(tmp_path):
    engine = _make_engine(tmp_path)
    write_args = {"path": "a.py", "content": "print(1)\n"}
    edit_args = {"path": "a.py", "old_string": "1", "new_string": "2"}
    read_args = {"path": "README.md"}
    run_args = {"command": "echo hi", "shell": "bash"}
    sched_args = {"action": "create", "name": "n", "kind": "reminder", "prompt": "hi", "trigger": "cron", "cron": "0 9 * * *"}
    sched_digest = "sha256:" + hashlib.sha256(
        json.dumps(sched_args, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    assert engine.request("write", write_args, PermissionDecision("ask", "r")).content == "a.py"
    assert engine.request("edit", edit_args, PermissionDecision("ask", "r")).content == "a.py"
    assert engine.request("read", read_args, PermissionDecision("ask", "r")).content == "README.md"
    assert engine.request("run", run_args, PermissionDecision("ask", "r")).content == "[bash] echo hi"
    assert engine.request("schedule", sched_args, PermissionDecision("ask", "r")).content == sched_digest
    assert render("terminal_screenshot", {"command": "ls", "path": "s.png"}, cwd=tmp_path, category="command") == ""


def test_options_and_scope_hint_respect_root_only(tmp_path):
    normal = _make_engine(tmp_path, root_only=False)
    isolated = _make_engine(tmp_path, root_only=True)
    decision = PermissionDecision("ask", "confirm")

    normal_req = normal.request("write", {"path": "a.txt", "content": "x"}, decision)
    isolated_req = isolated.request("write", {"path": "a.txt", "content": "x"}, decision)

    assert normal_req.options == APPROVAL_DECISIONS
    assert "永久，仅限此次参数" in normal_req.scope_hint
    assert isolated_req.options == ("allow_once", "allow_session", "deny")
    assert "allow_always" not in isolated_req.options
    assert "永久" not in isolated_req.scope_hint


def test_server_and_headless_frames_forward_detail_and_scope_hint(tmp_path):
    req = PermissionRequest(
        tool_name="write",
        arguments={"path": "a.txt"},
        content="a.txt",
        reason="confirm",
        category="write",
        detail="路径：a.txt\n操作：新建",
        options=("allow_once", "allow_session", "deny"),
        scope_hint="本次 · 本会话内相同参数 · 拒绝",
    )

    async def check():
        state = ServerState(extra_projects=[tmp_path])
        queue: asyncio.Queue = asyncio.Queue()
        fut = state.register_permission("s1", req, queue)
        ev_name, payload = queue.get_nowait()
        assert ev_name == "permission_request"
        assert payload["detail"] == req.detail
        assert payload["scope_hint"] == req.scope_hint
        assert payload["options"] == ["allow_once", "allow_session", "deny"]
        fut.set_result("deny")

        frames: list[dict] = []

        class _DummyService:
            pass

        server = HeadlessProtocolServer(_DummyService(), frames.append)  # type: ignore[arg-type]
        task = asyncio.create_task(server.request_permission(req))
        await asyncio.sleep(0)
        assert frames[0]["type"] == "permission_request"
        assert frames[0]["detail"] == req.detail
        assert frames[0]["options"] == ["allow_once", "allow_session", "deny"]
        server._resolve_all_permissions("deny")
        assert await task == "deny"

    asyncio.run(check())
