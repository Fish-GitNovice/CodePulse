"""Regression tests for the three major optimization pillars."""
from __future__ import annotations

import asyncio
import gc
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent, PlanMode, ToolCallComplete
from codepulse.compact.layer1 import EDIT_ELIDE_MIN_CHARS, _elide_edit_payloads
from codepulse.conversation import Conversation
from codepulse.editstat import edit_stats
from codepulse.llm import Message, StreamEnd, TextDelta, ToolResultBlock, ToolUseBlock
from codepulse.permission.engine import PermissionEngine
from codepulse.tool import Result, new_default_registry
from codepulse.tool.symbols import extract_symbols
from codepulse.ui_metrics import judge
from codepulse.ui_quality import UIQuality
from codepulse.ui_test import _serve_local_html, run_plan


def _run(registry, name: str, args: dict):
    return asyncio.run(registry.execute(name, args))


def test_read_outline_extracts_python_and_typescript_symbols(tmp_path):
    py_file = tmp_path / "service.py"
    py_file.write_text(
        "class Engine:\n"
        "    def start(self, port: int) -> bool:\n"
        "        return True\n\n"
        "async def run_batch(items: list[str]) -> int:\n"
        "    return len(items)\n",
        encoding="utf-8",
    )
    ts_file = tmp_path / "widget.ts"
    ts_file.write_text(
        "export interface ChartProps {\n"
        "  width: number;\n"
        "}\n"
        "export const renderChart = (props: ChartProps) => {\n"
        "  return props.width;\n"
        "};\n"
        "export class Panel {\n"
        "  update(force: boolean) {\n"
        "    return force;\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    registry = new_default_registry(tmp_path)

    py_res = _run(registry, "read", {"path": "service.py", "outline": True})
    assert not py_res.is_error
    assert "[class] class Engine" in py_res.content
    assert "[method] def start(self, port) -> bool" in py_res.content
    assert "[async_fn] async def run_batch(items) -> int" in py_res.content

    ts_res = _run(registry, "read", {"path": "widget.ts", "outline": True})
    assert not ts_res.is_error
    assert "[interface] interface ChartProps" in ts_res.content
    assert "[function] const renderChart" in ts_res.content
    assert "[class] class Panel" in ts_res.content
    assert "[method] Panel.update(force: boolean)" in ts_res.content


def test_search_symbols_filters_declarations_only(tmp_path):
    (tmp_path / "mod.py").write_text(
        "class PelicanRider:\n"
        "    pass\n\n"
        "def build_pelican():\n"
        "    return PelicanRider()\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "from mod import PelicanRider, build_pelican\n"
        "# PelicanRider usage\n"
        "obj = PelicanRider()\n",
        encoding="utf-8",
    )
    registry = new_default_registry(tmp_path)

    raw = _run(registry, "search", {"pattern": "PelicanRider"})
    assert "caller.py" in raw.content

    sym = _run(registry, "search", {"pattern": "PelicanRider", "symbols": True})
    assert not sym.is_error
    assert "mod.py:1:class PelicanRider:" in sym.content
    assert "caller.py" not in sym.content
    assert "return PelicanRider()" not in sym.content


def test_edit_batch_edits_is_atomic_and_permission_checked(tmp_path):
    target = tmp_path / "app.py"
    target.write_text("ALPHA = 1\nMIDDLE = 2\nBETA = 3\n", encoding="utf-8")
    engine = PermissionEngine(tmp_path, mode="acceptEdits")

    ok_decision = engine.check("edit", {
        "path": "app.py",
        "edits": [
            {"old_string": "ALPHA = 1", "new_string": "ALPHA = 10"},
            {"old_string": "BETA = 3", "new_string": "BETA = 30"},
        ],
    })
    assert ok_decision.effect == "allow"

    bad_decision = engine.check("edit", {"path": "app.py", "edits": []})
    assert bad_decision.effect == "deny"

    registry = new_default_registry(tmp_path)
    failed = _run(registry, "edit", {
        "path": "app.py",
        "edits": [
            {"old_string": "ALPHA = 1", "new_string": "ALPHA = 10"},
            {"old_string": "MISSING = 9", "new_string": "MISSING = 90"},
        ],
    })
    assert failed.is_error and failed.code == "match_count"
    assert target.read_text(encoding="utf-8") == "ALPHA = 1\nMIDDLE = 2\nBETA = 3\n"

    applied = _run(registry, "edit", {
        "path": "app.py",
        "edits": [
            {"old_string": "ALPHA = 1", "new_string": "ALPHA = 10\nEXTRA = 11"},
            {"old_string": "BETA = 3", "new_string": "BETA = 30"},
        ],
    })
    assert not applied.is_error
    assert target.read_text(encoding="utf-8") == "ALPHA = 10\nEXTRA = 11\nMIDDLE = 2\nBETA = 30\n"
    assert edit_stats("edit", {
        "path": "app.py",
        "edits": [
            {"old_string": "ALPHA = 1", "new_string": "ALPHA = 10\nEXTRA = 11"},
            {"old_string": "BETA = 3", "new_string": "BETA = 30"},
        ],
    }) == (3, 2)


def test_vector_metrics_and_svg_artwork_quality_gate(tmp_path):
    svg_html = tmp_path / "pelican.html"
    svg_html.write_text(
        "<svg viewBox='0 0 400 300'><circle cx='120' cy='220' r='40'/>"
        "<circle cx='280' cy='220' r='40'/><path d='M120 220 L280 220'/>"
        "<ellipse cx='200' cy='130' rx='35' ry='22'/></svg>",
        encoding="utf-8",
    )
    quality = UIQuality(tmp_path)
    quality.observe(
        ToolCallComplete("w1", "write", {"path": "pelican.html", "content": svg_html.read_text(encoding="utf-8")}),
        Result("written", False),
    )
    assert quality.active

    bad_clip = judge({
        "dark_ratio": 0.1, "bright_ratio": 0.1, "contrast": 0.5,
        "saturation": 0.4, "sharpness": 0.2,
        "vector": {
            "has_viewbox": True, "primitive_count": 6, "rendered_primitives": 6,
            "in_viewbox_primitives": 5, "collapsed_primitives": 0,
            "severe_clips": ["path#beak 越出 viewBox 边界"], "invisible": False,
        },
    })
    assert bad_clip["passed"]
    assert any("viewBox" in msg for msg in bad_clip["warnings"])

    all_out = judge({
        "dark_ratio": 0.1, "bright_ratio": 0.1, "contrast": 0.5,
        "saturation": 0.4, "sharpness": 0.2,
        "vector": {
            "has_viewbox": True, "primitive_count": 6, "rendered_primitives": 6,
            "in_viewbox_primitives": 0, "collapsed_primitives": 0, "invisible": False,
        },
    })
    assert not all_out["passed"]
    assert any("viewBox" in msg for msg in all_out["failures"])

    clean = judge({
        "dark_ratio": 0.1, "bright_ratio": 0.1, "contrast": 0.5,
        "saturation": 0.4, "sharpness": 0.2,
        "vector": {"primitive_count": 6, "collapsed_primitives": 0, "severe_clips": [], "text_overlaps": 1, "invisible": False},
    })
    assert clean["passed"]
    assert any("重叠" in w for w in clean["warnings"])


def test_scroll_gc_hold_restores_gc_state_and_wallpaper_skips_occluded_stage():
    from PySide6.QtWidgets import QApplication, QScrollArea, QWidget
    from codepulse.desktop.chat.desktop_chat_scroll import (
        SmoothWheelScroll,
        _acquire_scroll_gc_hold,
        _release_scroll_gc_hold,
    )
    from codepulse.desktop.theme.desktop_wallpaper_host import refresh_background_surfaces

    QApplication.instance() or QApplication([])
    was_enabled = gc.isenabled()
    gc.enable()
    try:
        area = QScrollArea()
        area.setWidget(QWidget())
        area.verticalScrollBar().setRange(0, 500)
        scroller = SmoothWheelScroll(area)
        _acquire_scroll_gc_hold(id(scroller))
        assert not gc.isenabled()
        scroller.stop()
        assert gc.isenabled()
        _release_scroll_gc_hold(id(scroller))

        updates: list[str] = []

        class StubWidget:
            def __init__(self, name: str, *, live: bool = False):
                self.name = name
                self.live = live
                self._visible = True

            def isHidden(self):
                return not self._visible

            def isVisible(self):
                return self._visible

            def theme_live_surface(self):
                return self.live

            def update(self):
                updates.append(self.name)

        live_page = StubWidget("live_page", live=True)
        ws = StubWidget("file_workspace")
        ws.expanded = True
        ws.pages = SimpleNamespace(currentWidget=lambda: live_page)
        window = SimpleNamespace(
            BACKGROUND_SURFACES=("navigation_sidebar", "stage", "main_panel", "file_workspace"),
            navigation_sidebar=StubWidget("navigation_sidebar"),
            stage=StubWidget("stage"),
            main_panel=StubWidget("main_panel"),
            file_workspace=ws,
            transcript=None,
            navigation_scroll=None,
            _animation_backdrops=(),
        )
        refresh_background_surfaces(window)
        assert updates == ["navigation_sidebar"]
    finally:
        if was_enabled:
            gc.enable()
        else:
            gc.disable()


def test_agent_batch_edits_verification_compaction_preview_and_ui_quality(tmp_path):
    from codepulse.desktop.workspace.desktop_edit_preview import edit_rows

    target = tmp_path / "module.py"
    target.write_text("ONE = 1\nTWO = 2\nTHREE = 3\n", encoding="utf-8")

    # Reject mixed top-level + batch edits at both permission and tool boundaries.
    engine = PermissionEngine(tmp_path, mode="acceptEdits")
    mixed_args = {
        "path": "module.py",
        "old_string": "ONE = 1",
        "new_string": "ONE = 10",
        "edits": [{"old_string": "TWO = 2", "new_string": "TWO = 20"}],
    }
    assert engine.check("edit", mixed_args).effect == "deny"
    registry = new_default_registry(tmp_path)
    assert _run(registry, "edit", mixed_args).is_error

    # End-to-end Agent.run() verifying check_write handles batch edits without KeyError.
    class ScriptProvider:
        name = model = "offline"
        context_window = 128_000

        def __init__(self, scripts):
            self.scripts = iter(scripts)

        async def stream(self, request):
            for event in next(self.scripts):
                yield event

    scripts = [
        [ToolCallComplete("c1", "read", {"path": "module.py"}), StreamEnd(stop_reason="tool_calls")],
        [
            ToolCallComplete(
                "c2",
                "edit",
                {
                    "path": "module.py",
                    "edits": [
                        {"old_string": "ONE = 1", "new_string": "ONE = 100"},
                        {"old_string": "THREE = 3", "new_string": ""},
                    ],
                },
            ),
            StreamEnd(stop_reason="tool_calls"),
        ],
        [TextDelta("updated"), StreamEnd()],
    ]
    conv = Conversation([Message("user", "update module.py")])
    agent = Agent(ScriptProvider(scripts), registry, cwd=tmp_path, permission_mode="bypassPermissions")
    events = asyncio.run(_collect_agent_events(agent, conv))
    assert not any(ev.err for ev in events)
    assert target.read_text(encoding="utf-8") == "ONE = 100\nTWO = 2\n\n"
    edit_result = next(b for m in conv.history for b in m.tool_results if b.tool_use_id == "c2")
    assert not edit_result.is_error
    assert "程序已读回核验" in edit_result.content

    # Desktop diff preview handles batch edits.
    rows, kinds, added, removed, after = edit_rows(
        "edit",
        {
            "path": "module.py",
            "edits": [
                {"old_string": "ONE = 1", "new_string": "ONE = 100\nONE_B = 101"},
                {"old_string": "THREE = 3", "new_string": "THREE = 300"},
            ],
        },
    )
    assert (added, removed) == (3, 2)
    assert "ONE_B = 101" in after and "added" in kinds and "removed" in kinds

    # Layer-1 elides older large batch edits payloads while keeping recent ones.
    big_old = "a" * (EDIT_ELIDE_MIN_CHARS + 50)
    big_new = "b" * (EDIT_ELIDE_MIN_CHARS + 50)
    history = []
    for idx in range(4):
        cid = f"batch_{idx}"
        history.append(Message("assistant", "", tool_uses=[ToolUseBlock(cid, "edit", {"path": "f.py", "edits": [{"old_string": big_old, "new_string": big_new}]})]))
        history.append(Message("user", "", tool_results=[ToolResultBlock(cid, "ok")]))
    elided = _elide_edit_payloads(history)
    first_edits = elided[0].tool_uses[0].input["edits"]
    assert "已应用的 edit" in first_edits[0]["old_string"]
    assert elided[2].tool_uses[0].input["edits"][0]["new_string"] == big_new

    # UIQuality observes graphics markers inside edit(edits=[...]).
    quality = UIQuality(tmp_path)
    quality.observe(
        ToolCallComplete("c3", "edit", {"path": "scene.js", "edits": [{"old_string": "// todo", "new_string": "const renderer = new THREE.WebGLRenderer();"}]}),
        Result("ok", False),
    )
    assert quality.active and quality.graphics


async def _collect_agent_events(agent: Agent, conv: Conversation) -> list:
    return [ev async for ev in agent.run(conv, mode=PlanMode.NORMAL)]


def test_symbol_brace_span_ignores_comments_strings_and_rust_lifetimes(tmp_path):
    ts_code = (
        "export class Box {\n"
        "  render() {\n"
        "    // stray } in comment\n"
        "    /* block } comment */\n"
        '    const s = "}";\n'
        "    const tpl = `hello }`;\n"
        "    return s + tpl;\n"
        "  }\n"
        "}\n"
    )
    ts_syms = {sym.name: sym for sym in extract_symbols(tmp_path / "box.ts", ts_code)}
    assert (ts_syms["Box"].start_line, ts_syms["Box"].end_line) == (1, 9)
    assert (ts_syms["Box.render"].start_line, ts_syms["Box.render"].end_line) == (2, 8)

    rs_code = (
        "pub fn borrow<'a>(s: &'a str) -> usize {\n"
        "    s.len()\n"
        "}\n"
    )
    rs_syms = {sym.name: sym for sym in extract_symbols(tmp_path / "lib.rs", rs_code)}
    assert (rs_syms["borrow"].start_line, rs_syms["borrow"].end_line) == (1, 3)


def test_scroll_gc_hold_expires_under_continuous_scroll(monkeypatch):
    from PySide6.QtWidgets import QApplication, QScrollArea, QWidget
    from codepulse.desktop.chat import desktop_chat_scroll as scroll_mod

    QApplication.instance() or QApplication([])
    clock = [100.0]
    monkeypatch.setattr(scroll_mod, "monotonic", lambda: clock[0])
    was_enabled = gc.isenabled()
    gc.enable()
    try:
        area = QScrollArea()
        area.setWidget(QWidget())
        area.verticalScrollBar().setRange(0, 1000)
        scroller = scroll_mod.SmoothWheelScroll(area)
        scroll_mod._acquire_scroll_gc_hold(id(scroller))
        assert not gc.isenabled()
        clock[0] += scroll_mod.MAX_GC_HOLD_SECONDS + 0.1
        scroller.started = clock[0] - 0.05
        scroller.target = 200.0
        scroller.advance()
        assert gc.isenabled()
    finally:
        scroll_mod._release_scroll_gc_hold(id(scroller))
        if was_enabled:
            gc.enable()
        else:
            gc.disable()


def test_ui_test_vector_facts_and_auto_region_end_to_end(tmp_path):
    good_html = tmp_path / "good_pelican.html"
    good_html.write_text(
        "<!doctype html><html><body style='margin:0;background:#102542'>"
        "<svg id='scene' viewBox='0 0 600 400' style='width:min(100%,600px);aspect-ratio:3/2;display:block'>"
        "<rect x='0' y='0' width='600' height='300' fill='#dff3ff'/>"
        "<rect x='0' y='300' width='600' height='100' fill='#1d3557'/>"
        "<circle cx='200' cy='260' r='45' fill='none' stroke='#1d3557' stroke-width='8'/>"
        "<circle cx='390' cy='260' r='45' fill='none' stroke='#1d3557' stroke-width='8'/>"
        "<path d='M200 260 L280 190 L365 190 L390 260 Z' fill='none' stroke='#e76f51' stroke-width='8'/>"
        "<ellipse cx='300' cy='135' rx='56' ry='34' fill='#ffffff' stroke='#1d3557' stroke-width='4'/>"
        "</svg></body></html>",
        encoding="utf-8",
    )
    smoke = [{"action": "wait", "ms": 100}]
    with _serve_local_html(good_html, root=tmp_path) as url:
        report = run_plan(url, {"steps": smoke, "mobile_steps": smoke}, tmp_path / "ui_out")
    desktop = report["viewports"][0]
    visual = next(c for c in desktop["checks"] if c["kind"] == "visual")
    assert visual["passed"]
    assert visual["metrics"]["vector"]["primitive_count"] == 6
    assert any(cap["name"] == "主图形区域" and cap["kind"] == "region" for cap in desktop["screenshots"])

    clipped_html = tmp_path / "clipped.html"
    clipped_html.write_text(
        "<!doctype html><html><body style='margin:0'>"
        "<svg viewBox='0 0 200 200' style='width:min(100%,520px);aspect-ratio:4/3;display:block'>"
        "<circle cx='350' cy='350' r='40' fill='#264653'/>"
        "<rect x='320' y='320' width='30' height='30' fill='#e76f51'/>"
        "<rect x='340' y='340' width='30' height='30' fill='#2a9d8f'/>"
        "<path d='M350 350 L420 420' stroke='#e76f51' stroke-width='10'/>"
        "</svg></body></html>",
        encoding="utf-8",
    )
    with _serve_local_html(clipped_html, root=tmp_path) as url:
        with pytest.raises(AssertionError, match="viewBox"):
            run_plan(url, {"steps": smoke, "mobile_steps": smoke}, tmp_path / "ui_out_bad")


def test_multiline_signatures_and_js_regex_braces(tmp_path):
    ts_code = (
        "export class ApiClient {\n"
        "  async fetchItems(\n"
        "    tenantId: string,\n"
        "    limit: number,\n"
        "  ): Promise<string[]> {\n"
        "    const re = /}/;\n"
        "    return [tenantId, String(limit), String(re)];\n"
        "  }\n"
        "}\n"
    )
    ts_syms = {s.name: s for s in extract_symbols(tmp_path / "client.ts", ts_code)}
    assert (ts_syms["ApiClient"].start_line, ts_syms["ApiClient"].end_line) == (1, 9)
    assert (ts_syms["ApiClient.fetchItems"].start_line, ts_syms["ApiClient.fetchItems"].end_line) == (2, 8)

    cpp_code = (
        "int Engine::compute(\n"
        "    int alpha,\n"
        "    int beta) const\n"
        "{\n"
        "    return alpha + beta;\n"
        "}\n"
    )
    cpp_syms = {s.name: s for s in extract_symbols(tmp_path / "engine.cpp", cpp_code)}
    assert (cpp_syms["Engine::compute"].start_line, cpp_syms["Engine::compute"].end_line) == (1, 6)


def test_blank_canvas_region_inside_styled_page_and_tiny_svg_scale_fail(tmp_path):
    # Blank canvas inside a high-contrast page navbar/card must be caught via artwork_region.
    blank_canvas_page = tmp_path / "blank_canvas.html"
    blank_canvas_page.write_text(
        "<!doctype html><html><body style='margin:0;background:#ffffff;color:#111111;font-family:sans-serif'>"
        "<div style='background:#111111;color:#ffffff;padding:42px 24px;font-weight:700'>HEADER</div>"
        "<div style='padding:16px'>"
        "<canvas id='art' width='960' height='520' style='width:100%;max-width:960px;height:520px;background:#f8f9fa;display:block'></canvas>"
        "</div></body></html>",
        encoding="utf-8",
    )
    smoke = [{"action": "wait", "ms": 100}]
    with _serve_local_html(blank_canvas_page, root=tmp_path) as url:
        with pytest.raises(AssertionError, match="主图形区域"):
            run_plan(url, {"steps": smoke, "mobile_steps": smoke}, tmp_path / "ui_out_blank_canvas")

    # SVG whose shapes sit in a 0..20 corner inside a 0..1000 viewBox fails content_fill check.
    crushed_svg = judge({
        "dark_ratio": 0.1, "bright_ratio": 0.1, "contrast": 0.5,
        "saturation": 0.4, "sharpness": 0.2,
        "vector": {"primitive_count": 6, "collapsed_primitives": 0, "severe_clips": [], "content_fill": 0.004, "invisible": False},
    })
    assert not crushed_svg["passed"]
    assert any("坐标系" in msg for msg in crushed_svg["failures"])


def test_chat_transcript_sync_appearance_skips_redundant_scroll_scans():
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.chat.desktop_chat import ChatTranscript
    from codepulse.preferences import Preferences

    QApplication.instance() or QApplication([])
    transcript = ChatTranscript()
    prefs = Preferences()
    transcript.apply_appearance(prefs)
    transcript.start_message("user", "hello")
    transcript.start_message("assistant", "world")
    transcript._sync_visible_appearance()

    visible_calls = 0
    orig_visible = transcript._visible_messages

    def tracked_visible():
        nonlocal visible_calls
        visible_calls += 1
        return orig_visible()

    transcript._visible_messages = tracked_visible
    transcript._sync_visible_appearance()
    transcript._sync_visible_appearance()
    assert visible_calls == 0
