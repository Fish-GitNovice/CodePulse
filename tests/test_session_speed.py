"""Tests for real-time model throughput telemetry, SpeedMeter badge, and '会话统计' popup."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.agent.runner import Agent
from codepulse.agent.types import Event
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_glass
from codepulse.llm import StreamEnd, TextDelta, ThinkingDelta, ToolCallDelta, ToolCallStart
from codepulse.session_telemetry import (
    SessionTelemetry,
    format_duration_cn,
    format_speed_recent,
    format_speed_tps,
    format_ttft_cn,
    load_session_telemetry,
)
from codepulse.tool import Registry


# ── Pure telemetry & archive parsing ─────────────────────────────────────────

def test_fallback_carries_partial_units_per_channel_and_per_step():
    tel = SessionTelemetry()
    tel.note_stream_delta(text="abc", thinking="xyz")
    assert tel.active_stream_tokens == 0
    other = tel.clone()
    for current in (other, tel):
        current.note_stream_delta(text="d", thinking="w")
        assert current.active_stream_tokens == 2
        current.reset_active_step()
        current.note_stream_delta(text="abc", thinking="xyz")
        assert current.active_stream_tokens == 0


def test_session_telemetry_live_streaming_and_step_aggregation():
    tel = SessionTelemetry()
    assert tel.current_speed_tps() == 0.0

    tel.begin_step(started_mono=10.0)
    # First output arrives at 10.5s (TTFT = 500ms); generation elapsed is 0ms so wait >=80ms.
    changed = tel.note_stream_delta(
        text="Hello world",
        stream_output_tokens=20,
        stream_elapsed_ms=500.0,
        ttft_ms=500.0,
        now_mono=10.5,
    )
    assert changed is True
    assert tel.is_streaming_live() is True
    assert tel.current_speed_tps(now_mono=10.5) == 0.0

    # More streaming tokens at 12.0s (gen_ms = 1500ms) -> 300 / 1.5 = 200.0 tok/s
    tel.note_stream_delta(
        text=" more",
        stream_output_tokens=300,
        stream_elapsed_ms=2000.0,
        ttft_ms=500.0,
        now_mono=12.0,
    )
    live_snap = tel.snapshot(turns=1, fallback_model="gemini-4-hydrogen", now_mono=12.0)
    assert live_snap.is_streaming is True
    assert live_snap.latest_tps == pytest.approx(200.0)
    assert live_snap.last_output_tokens == 300
    assert live_snap.last_ttft_ms == pytest.approx(500.0)
    assert live_snap.steps == 1

    # Step 1 finishes: 600 tokens in 3000ms total with 500ms TTFT -> gen=2500ms -> 240.0 tok/s
    tel.finish_step(
        model="gemini-4-hydrogen",
        input_tokens=1000,
        output_tokens=600,
        cache_read=9000,
        cache_write=0,
        input_includes_cache=False,
        elapsed_ms=3000.0,
        ttft_ms=500.0,
        now_mono=13.0,
    )
    assert tel.is_streaming_live() is False
    assert tel.current_speed_tps() == pytest.approx(240.0)

    # Tool timing deduplicates by tool_id
    assert tel.note_tool_end("tool-1", 1200.0) is True
    assert tel.note_tool_end("tool-1", 1200.0) is False
    assert tel.tool_ms == pytest.approx(1200.0)

    # Step 2: 900 tokens in 3000ms total with 500ms TTFT -> gen=2500ms -> 360.0 tok/s
    tel.begin_step(started_mono=15.0)
    tel.finish_step(
        model="gemini-4-hydrogen",
        input_tokens=500,
        output_tokens=900,
        cache_read=9500,
        cache_write=0,
        elapsed_ms=3000.0,
        ttft_ms=500.0,
        now_mono=18.0,
    )

    snap = tel.snapshot(turns=1)
    assert snap.steps == 2
    assert snap.actual_model == "gemini-4-hydrogen"
    # Weighted avg over pure generation time: (600 + 900) / (2.5 + 2.5) = 300.0 tok/s
    assert snap.avg_tps == pytest.approx(300.0)
    assert snap.peak_tps == pytest.approx(360.0)
    assert snap.latest_tps == pytest.approx(360.0)
    assert snap.avg_ttft_ms == pytest.approx(500.0)
    assert snap.model_ms == pytest.approx(6000.0)
    assert snap.tool_ms == pytest.approx(1200.0)
    assert snap.cache_hit_rate == pytest.approx((9000 + 9500) / (1000 + 500 + 9000 + 9500))
    assert snap.cost_usd is not None and snap.cost_usd > 0.0


def test_load_session_telemetry_from_requests_jsonl_skips_reply_review(tmp_path):
    sdir = tmp_path / "sess-1"
    sdir.mkdir()
    records = [
        {"event": "request", "request_id": "r1", "model": "gemini-4-hydrogen"},
        {"event": "first_output", "request_id": "r1", "elapsed_ms": 2600.0, "kind": "thinking"},
        {
            "event": "response",
            "request_id": "r1",
            "response_model": "gemini-4-hydrogen",
            "input_tokens": 1200,
            "output_tokens": 1500,
            "cache_read": 40000,
            "cache_write": 0,
            "input_includes_cache": False,
            "usage_available": True,
            "elapsed_ms": 5618.0,
        },
        # Internal reply_review micro-check should not overwrite real model speed or TTFT
        {
            "event": "response",
            "request_id": "r2",
            "response_model": "gemini-4-hydrogen",
            "input_tokens": 300,
            "output_tokens": 6,
            "usage_available": True,
            "elapsed_ms": 1150.0,
            "purpose": "reply_review",
        },
        {"event": "tool_timing", "request_id": "r1", "tool_id": "t1", "run_ms": 3400.0},
    ]
    (sdir / "requests.jsonl").write_text(
        "\n".join(json.dumps(r) for r in records) + "\n",
        encoding="utf-8",
    )

    tel = load_session_telemetry(sdir)
    snap = tel.snapshot(turns=1)
    assert snap.steps == 1
    assert snap.actual_model == "gemini-4-hydrogen"
    assert snap.latest_tps == pytest.approx(1500 / (5.618 - 2.600), rel=1e-3)
    assert snap.avg_ttft_ms == pytest.approx(2600.0)
    assert snap.tool_ms == pytest.approx(3400.0)
    assert snap.model_ms == pytest.approx(5618.0 + 1150.0)


def test_telemetry_formatting_helpers():
    assert format_speed_tps(0.0) == "-- tok/s"
    assert format_speed_tps(267.04) == "267.0 tok/s"
    assert format_speed_recent(267.0) == "267 tok/s"
    assert format_speed_recent(267.4) == "267.4 tok/s"
    assert format_duration_cn(0) == "0秒"
    assert format_duration_cn(2700) == "2.7秒"
    assert format_duration_cn((8 * 60 + 7) * 1000) == "8分7秒"
    assert format_ttft_cn(0) == "-"
    assert format_ttft_cn(2600) == "2.6秒"


# ── Agent stream emits live token/timing metadata without breaking Event eq ──

def test_event_equality_ignores_telemetry_fields():
    assert Event(text="hello") == Event(
        text="hello",
        stream_output_tokens=12,
        stream_elapsed_ms=250.0,
        ttft_ms=100.0,
    )


def test_agent_stream_once_emits_live_speed_and_ttft(tmp_path):
    class _StreamingProvider:
        name = "mock"
        model = "gemini-4-hydrogen"
        context_window = 200_000
        _max_output_tokens = 8192

        async def stream(self, request):
            await asyncio.sleep(0.02)
            yield ThinkingDelta("thinking step ")
            await asyncio.sleep(0.02)
            yield TextDelta("hello world response")
            yield ToolCallStart("tc1", "write")
            yield ToolCallDelta('{"path":"a.py","content":"x"}', "tc1")
            await asyncio.sleep(0.02)
            yield StreamEnd(
                stop_reason="end_turn",
                input_tokens=100,
                output_tokens=42,
                cache_read=500,
                usage_available=True,
                response_model="gemini-4-hydrogen",
            )

    agent = Agent(_StreamingProvider(), Registry(str(tmp_path)), cwd=str(tmp_path))
    conv = Conversation()
    conv.add_user("hi")

    async def collect():
        out = []
        async for ev in agent.run(conv):
            out.append(ev)
        return out

    events = asyncio.run(collect())
    text_events = [e for e in events if e.text]
    usage_events = [e for e in events if e.output_tokens > 0]
    assert text_events
    assert text_events[0].stream_output_tokens > 0
    assert text_events[0].stream_elapsed_ms > 0.0
    assert text_events[0].ttft_ms > 0.0
    assert usage_events
    assert usage_events[-1].elapsed_ms > 0.0
    assert usage_events[-1].ttft_ms > 0.0
    assert usage_events[-1].response_model == "gemini-4-hydrogen"


# ── Desktop UI tests ─────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [
        SimpleNamespace(name="local", model="gemini-4-hydrogen"),
        SimpleNamespace(name="other", model="other-model"),
    ]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.show()
    qapp.processEvents()
    QTest.qWait(50)
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def test_speed_meter_shows_as_soon_as_chat_starts_and_updates_live(window, qapp):
    meter = window.speed_meter
    assert meter.isHidden()

    # Starting a conversation immediately reveals the speed badge in toolbar.
    window._set_chat_mode(True)
    qapp.processEvents()
    assert not meter.isHidden()
    assert meter._text == "-- tok/s"

    # Streaming deltas immediately update live tok/s before StreamEnd arrives.
    view = window.conversation_view
    view._handle_model_event(Event(iteration=1))
    view._handle_model_event(
        Event(
            text="正在生成回复内容",
            stream_output_tokens=160,
            stream_elapsed_ms=680.0,
            ttft_ms=180.0,
        )
    )
    qapp.processEvents()
    assert meter._text == "320.0 tok/s"
    assert meter._streaming is True

    # StreamEnd finalizes exact tok/s (267 / (1180 - 180)/1000 = 267.0).
    view._handle_model_event(
        Event(
            input_tokens=500,
            output_tokens=267,
            cache_read=15000,
            elapsed_ms=1180.0,
            ttft_ms=180.0,
            response_model="gemini-4-hydrogen",
            stop_reason="end_turn",
        )
    )
    qapp.processEvents()
    assert meter._text == "267.0 tok/s"
    assert meter._streaming is False
    wide_w = meter.width()

    # Shorter speeds hug the text symmetrically without excess trailing gap.
    view._handle_model_event(Event(iteration=2))
    view._handle_model_event(
        Event(
            input_tokens=100,
            output_tokens=5,
            cache_read=15000,
            elapsed_ms=1100.0,
            ttft_ms=100.0,
            response_model="gemini-4-hydrogen",
            stop_reason="end_turn",
        )
    )
    qapp.processEvents()
    assert meter._text == "5.0 tok/s"
    assert meter.width() < wide_w


def test_speed_meter_popup_displays_compact_session_stats(window, qapp):
    window.conversation.add_user("帮我看下模型速度")
    window._set_chat_mode(True)
    view = window.conversation_view
    view._handle_model_event(Event(iteration=1))
    view._handle_model_event(
        Event(
            input_tokens=800,
            output_tokens=1500,
            cache_read=30000,
            elapsed_ms=5618.0,
            ttft_ms=2600.0,
            response_model="gemini-4-hydrogen",
            stop_reason="end_turn",
        )
    )
    qapp.processEvents()

    meter = window.speed_meter
    QTest.mouseClick(meter, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    popup = meter.popup
    assert popup.isVisible()
    assert popup.parentWidget() is window
    assert not popup.isWindow()
    assert popup._turns_val.text() == "1 / 1"
    assert popup._model_val.text() == "gemini-4-hydrogen"
    assert "tok/s" in popup._avg_speed_val.text()
    assert "tok/s" in popup._peak_speed_val.text()
    assert "tok/s" in popup._recent_speed_val.text()
    assert "%" in popup._cache_hit_val.text()
    assert popup._ttft_val.text() == "2.6秒"
    assert not hasattr(popup, "_chart_card")
    assert not hasattr(popup, "_more_btn")
    assert "font-size:11px" in popup._turns_val.styleSheet()

    # Opening ContextRing popup dismisses SpeedMeter popup (mutual exclusion).
    window.context_ring.show_popup()
    qapp.processEvents()
    assert not popup.isVisible()
    window.context_ring.hide_popup()


def test_speed_meter_resets_on_new_chat_and_supports_compact_mode(window, qapp):
    window.conversation.add_user("第一条")
    window._set_chat_mode(True)
    window.conversation_view._handle_model_event(
        Event(
            input_tokens=200,
            output_tokens=200,
            elapsed_ms=1000.0,
            ttft_ms=300.0,
            response_model="gemini-4-hydrogen",
        )
    )
    qapp.processEvents()
    assert window.speed_meter._text == "285.7 tok/s"

    # Compact mode shrinks smoothly to square icon-only pill.
    window.speed_meter.set_compact(True)
    qapp.processEvents()
    assert window.speed_meter.width() == window.speed_meter.height()
    assert "285.7 tok/s" in window.speed_meter.toolTip()
    window.speed_meter.set_compact(False)

    # New chat resets telemetry and hides badge on welcome screen.
    window.new_chat()
    qapp.processEvents()
    assert window.speed_meter.isHidden()
    assert window.speed_meter._text == "-- tok/s"


def test_speed_popup_does_not_jitter_when_numbers_change(window, qapp):
    from PySide6.QtGui import QFontMetricsF

    window.conversation.add_user("测试抖动")
    window._set_chat_mode(True)
    meter = window.speed_meter
    view = window.conversation_view

    # Open popup at single-digit speed.
    view._handle_model_event(
        Event(
            input_tokens=100,
            output_tokens=52,
            elapsed_ms=10000.0,
            response_model="glm-5.3-flash",
            stop_reason="end_turn",
        )
    )
    qapp.processEvents()
    meter.show_popup()
    qapp.processEvents()
    popup = meter.popup
    assert popup.isVisible()
    initial_geo = popup.geometry()

    # Transition across digit counts: 5.2 -> 36.7 -> 267.0 -> 111.1 -> 9.9 tok/s.
    for out_tok in (367, 2670, 1111, 99):
        view._handle_model_event(
            Event(
                input_tokens=100,
                output_tokens=out_tok,
                elapsed_ms=10000.0,
                response_model="glm-5.3-flash",
                stop_reason="end_turn",
            )
        )
        qapp.processEvents()
        assert popup.x() == initial_geo.x()
        assert popup.y() == initial_geo.y()
        assert popup.width() == initial_geo.width()

    # Tabular numerals keep narrow ('1') and wide ('8') digits at identical advance.
    popup._recent_speed_val.ensurePolished()
    fm = QFontMetricsF(popup._recent_speed_val.font())
    assert fm.horizontalAdvance("11.1 tok/s") == fm.horizontalAdvance("88.8 tok/s")
    assert fm.horizontalAdvance("2分11秒") == fm.horizontalAdvance("2分56秒")


def test_session_telemetry_stalled_stream_freezes_rate_and_marks_stalled(window, qapp):
    tel = SessionTelemetry()
    tel.begin_step(started_mono=10.0)
    tel.note_stream_delta(
        text="hello",
        stream_output_tokens=200,
        stream_elapsed_ms=2500.0,
        ttft_ms=500.0,
        now_mono=12.5,
    )
    assert tel.is_streaming_stalled(now_mono=15.0) is False
    assert tel.live_speed_tps(now_mono=12.5) == pytest.approx(100.0)

    # Past stall window with no new delta: flag stalled and stop diluting the live rate.
    assert tel.is_streaming_stalled(now_mono=20.0) is True
    assert tel.live_speed_tps(now_mono=20.0) == pytest.approx(100.0)

    # Receiving a new delta clears stalled state immediately.
    tel.note_stream_delta(
        stream_output_tokens=300,
        stream_elapsed_ms=10500.0,
        ttft_ms=500.0,
        now_mono=20.5,
    )
    assert tel.is_streaming_stalled(now_mono=20.5) is False
    assert tel.live_speed_tps(now_mono=20.5) == pytest.approx(30.0)

    # UI badge dims and explains stalled state via tooltip.
    window._set_chat_mode(True)
    window._session_telemetry = tel
    tel.active_last_delta_mono = tel.active_last_delta_mono - 10.0
    window.speed_meter.refresh()
    qapp.processEvents()
    assert window.speed_meter._stalled is True
    assert "等待模型新输出" in window.speed_meter.toolTip()
