"""Regression guards for UI/render bottlenecks so fixed hotspots stay fast."""
from __future__ import annotations

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtTest import QTest

from codepulse.agent import ToolEvent, ToolPhase
from codepulse.desktop.chat import desktop_chat as _dc  # noqa: F401 - ensure desktop_chat initializes before desktop_activity
from codepulse.desktop.chat.desktop_chat import ToolGlyph, _PULSING_TOOL_GLYPHS
from codepulse.desktop.chat.desktop_thinking import ThinkingLabel
from codepulse.desktop.shell.desktop_shell_frames import MainPanelShell
from codepulse.glass import PromptEdit
from codepulse.desktop.chat.desktop_stream_widgets import PhaseBar
from codepulse.tool import Result
from test_message_content_layout import qapp, window, settle  # noqa: F401


def test_busy_topbar_does_not_repaint_window_or_shell_with_wallpaper(window, qapp, monkeypatch):
    """Busy top-bar must not run shimmer ticks or repaint TopBar/window/shell during turns."""
    pixmap = QPixmap(1350, 850)
    pixmap.fill(QColor("#2c3e50"))
    window._background_pixmap = pixmap
    window._background_fade_start = 0.0
    window.show()
    settle(qapp)

    window.busy = True
    settle(qapp)

    window_paints = 0
    shell_paints = 0
    topbar_paints = 0
    backdrop_renders = 0

    orig_window_paint = type(window).paintEvent
    orig_shell_paint = MainPanelShell.paintEvent
    orig_topbar_paint = type(window.topbar).paintEvent
    orig_backdrop = type(window.topbar)._paint_header_backdrop

    def count_window_paint(self, event):
        nonlocal window_paints
        window_paints += 1
        return orig_window_paint(self, event)

    def count_shell_paint(self, event):
        nonlocal shell_paints
        shell_paints += 1
        return orig_shell_paint(self, event)

    def count_topbar_paint(self, event):
        nonlocal topbar_paints
        topbar_paints += 1
        return orig_topbar_paint(self, event)

    def count_backdrop(self, *args, **kwargs):
        nonlocal backdrop_renders
        backdrop_renders += 1
        return orig_backdrop(self, *args, **kwargs)

    monkeypatch.setattr(type(window), "paintEvent", count_window_paint)
    monkeypatch.setattr(MainPanelShell, "paintEvent", count_shell_paint)
    monkeypatch.setattr(type(window.topbar), "paintEvent", count_topbar_paint)
    monkeypatch.setattr(type(window.topbar), "_paint_header_backdrop", count_backdrop)

    try:
        QTest.qWait(220)
    finally:
        window.busy = False
        settle(qapp)

    assert topbar_paints == 0, f"TopBar repainted {topbar_paints}x during idle busy state"
    assert window_paints == 0, f"TopBar busy state repainted SilverDesktopApp {window_paints}x"
    assert shell_paints == 0, f"TopBar busy state repainted MainPanelShell {shell_paints}x"
    assert backdrop_renders == 0, f"TopBar busy state rebuilt wallpaper backdrop {backdrop_renders}x"


def test_pulsing_tool_glyphs_share_one_ticker(qapp):
    """Multiple running ToolGlyph widgets must share one WeakSet ticker rather than N timers."""
    glyphs = [ToolGlyph() for _ in range(5)]
    for glyph in glyphs:
        glyph.set_pulsing(True)
    from codepulse.desktop.chat import desktop_activity as da

    assert da._TOOL_PULSE_TIMER is not None and da._TOOL_PULSE_TIMER.isActive()
    assert da._TOOL_PULSE_TIMER.timerType() == Qt.TimerType.CoarseTimer
    for glyph in glyphs:
        assert not hasattr(glyph, "_timer")
        assert glyph in _PULSING_TOOL_GLYPHS
    for glyph in glyphs:
        glyph.set_pulsing(False)
    assert not da._TOOL_PULSE_TIMER.isActive()


def test_thinking_label_and_phase_bar_cache_text_metrics(qapp):
    """30-60Hz ticker widgets must use CoarseTimer and reuse cached text metrics."""
    thinking = ThinkingLabel("正在深入分析复杂的长会话性能瓶颈与渲染路径")
    thinking.resize(180, 24)
    thinking._timer.stop()
    first = thinking._shaped_text(thinking.text(), 140)
    second = thinking._shaped_text(thinking.text(), 140)
    assert first == second
    assert thinking._text_metrics_cache is not None
    assert thinking._timer.timerType() == Qt.TimerType.CoarseTimer

    phase = PhaseBar()
    phase.resize(260, 24)
    p1 = phase._shaped_text("思考与构建复杂界面", 180)
    p2 = phase._shaped_text("思考与构建复杂界面", 180)
    assert p1 == p2
    assert phase._text_metrics_cache is not None


def test_prompt_edit_does_not_stack_redundant_app_filter_in_desktop_window(window, qapp):
    """PromptEdit in SilverDesktopApp must not add a second global QApplication eventFilter."""
    window.show()
    settle(qapp)
    window.input.setFocus()
    settle(qapp)
    assert window.input._app_filter_installed is False

    QTest.mouseClick(window.topbar, Qt.MouseButton.LeftButton, pos=QPoint(12, 12))
    settle(qapp)
    assert not window.input.hasFocus()

    standalone = PromptEdit()
    standalone.show()
    standalone.setFocus()
    settle(qapp)
    assert standalone._app_filter_installed is True
    standalone.clearFocus()
    standalone.hide()
    settle(qapp)
    assert standalone._app_filter_installed is False
    standalone.deleteLater()


def test_multi_row_relayout_disables_outer_layout_during_batch(window, qapp, monkeypatch):
    """ChatTranscript._relayout_rows must pause self.rows while resizing multiple rows."""
    view = window.transcript
    with view.restore_batch():
        for i in range(10):
            row = view.start_message("assistant", f"消息 {i} " + ("内容。" * 20))
            if i == 9:
                row.stream.tool(ToolEvent("1", "write", {"path": "a.py"}, ToolPhase.END, Result("ok")))
                row.stream.flush()
    settle(qapp)

    observed_states = []
    orig_apply = view.messages[0]._apply_width

    def record_apply(available):
        observed_states.append(view.rows.isEnabled())
        return orig_apply(available)

    monkeypatch.setattr(view.messages[0], "_apply_width", record_apply)
    view._laid_out_width = None
    view._relayout_rows(force=True)
    assert observed_states and all(state is False for state in observed_states)
    assert view.rows.isEnabled() is True
