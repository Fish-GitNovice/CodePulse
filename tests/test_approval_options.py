"""Tests for Phase 5 (option alignment across clients) plus P1 UI edge checks."""
from __future__ import annotations

import asyncio

from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_approval import ApprovalCard
from codepulse.permission.engine import PermissionEngine
from codepulse.permission.models import APPROVAL_DECISIONS, PermissionDecision, PermissionRequest
from codepulse.server.app import ServerState
from codepulse.tui.settings import InlinePermission
from test_desktop_glass import qapp, window  # noqa: F401


def test_engine_approval_options_for_normal_and_root_only(tmp_path):
    normal = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    isolated = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    isolated.sandbox.root_only = True
    decision = PermissionDecision("ask", "confirm")

    assert normal.approval_options("write", decision) == APPROVAL_DECISIONS
    assert isolated.approval_options("write", decision) == ("allow_once", "allow_session", "deny")


def test_desktop_approval_card_renders_mcp_options_tooltip_and_preserves_reason(window):  # noqa: F811
    loop = asyncio.new_event_loop()
    try:
        window._set_chat_mode(True)
        window._layout_stage()
        req = PermissionRequest(
            tool_name="demo_mcp",
            arguments={"type": "stdio", "target": "srv"},
            content="项目：/x\n服务：demo_mcp",
            reason="重要安全提示",
            category="mcp_server",
            detail="服务详情：demo_mcp",
            options=APPROVAL_DECISIONS,
            scope_hint="永久信任该服务的当前配置",
        )
        card = ApprovalCard(window, req, loop.create_future(), loop, lambda _c: None)
        assert "重要安全提示" in card.details.toPlainText()
        assert "服务详情：demo_mcp" in card.details.toPlainText()

        card.toggle_scope()
        allow_count = sum(1 for opt in req.options if opt.startswith("allow_"))
        assert len(card.popup.rows) == allow_count
        assert [row.text() for row in card.popup.rows] == ["允许本次", "允许本会话", "始终允许"]
        assert card.popup.rows[2].toolTip() == "永久信任该服务的当前配置"
        card.close_popup()
        card.dispose(cancel=True)
        QApplication.processEvents()
    finally:
        loop.close()


def test_tui_inline_permission_supports_allow_session_and_expand_toggle():
    async def check():
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        long_detail = "first line\n" + ("X" * 4200)
        req = PermissionRequest(
            tool_name="write",
            arguments={"path": "a.txt"},
            content="a.txt",
            reason="confirm",
            category="write",
            detail=long_detail,
            options=("allow_once", "allow_session", "deny"),
            scope_hint="本次 · 本会话内相同参数 · 拒绝",
        )
        prompt = InlinePermission(req, future=future)
        assert [opt for opt, _ in prompt._options] == ["allow_once", "allow_session", "deny"]
        compact = prompt._build_view().plain
        assert "first line" in compact
        assert "已省略" not in compact

        prompt._expanded = True
        expanded = prompt._build_view().plain
        assert "✂ 已省略 211 字符" in expanded
        assert "范围：" in expanded

        prompt.resolve("allow_session")
        assert await future == "allow_session"

    asyncio.run(check())


def test_web_register_permission_preserves_option_order():
    async def check():
        state = ServerState()
        queue: asyncio.Queue = asyncio.Queue()
        opts = ("allow_once", "allow_session", "deny")
        req = PermissionRequest("write", {"path": "a"}, "a", "r", "write", detail="d", options=opts)
        fut = state.register_permission("s1", req, queue)
        _name, payload = queue.get_nowait()
        assert payload["options"] == list(opts)
        fut.set_result("deny")

    asyncio.run(check())
