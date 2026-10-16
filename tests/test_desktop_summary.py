"""Pinned summary uses session data and its controls perform real actions."""
import json
import threading
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QTimer
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse import desktop_glass
from codepulse.conversation import Conversation
from codepulse.desktop_attachments import encode_image
from codepulse.desktop_summary import SourceButton, SummaryData
from codepulse.llm import ToolUseBlock
from codepulse.task import BackgroundTask, Status
from codepulse.sessions import get_session_file_path


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="offline", context_window=200_000)]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def pin(window):
    window.pinned_summary.toggle.click()
    QApplication.processEvents()
    window._layout_stage()
    window.pinned_summary.refresh()
    return window.pinned_summary


def test_toggle_pins_hides_and_remembers_summary_without_old_dock(window):
    summary = window.pinned_summary
    assert summary.rail.isHidden()
    assert not summary.timer.isActive()
    pin(window)
    assert summary.rail.isVisible() and summary.timer.isActive()
    assert window._settings.value("summary/pinned", type=bool)
    assert not hasattr(window, "dock")
    summary.open_menu()
    window._topbar_popup.rows[-1].click()
    QApplication.processEvents()
    assert summary.rail.isHidden()
    assert not summary.timer.isActive()
    assert not window._settings.value("summary/pinned", type=bool)


@pytest.mark.parametrize("width", [940, 1280, 1920])
def test_summary_fits_window_and_keeps_input_usable(window, width):
    window.resize(width, 820)
    summary = pin(window)
    QTest.qWait(30)
    window._layout_stage()
    origin = summary.rail.mapTo(window, QPoint())
    assert origin.x() >= window.side.width()
    assert origin.x() + summary.rail.width() <= window.width()
    assert summary.card.width() <= summary.rail.width()
    assert window.composer.width() >= 400
    assert window.topbar.mapTo(window, QPoint()).x() + window.topbar.width() == window.width()
    if not summary._floating:
        assert window.workspace_column.mapTo(window, QPoint(window.workspace_column.width(), 0)).x() <= origin.x()


def test_settings_temporarily_hides_summary_and_restores_pin(window):
    summary = pin(window)
    window._open_settings_now()
    QApplication.processEvents()
    assert summary.toggle.isChecked()
    assert summary.rail.isHidden() and not summary.timer.isActive()
    window._settings_dialog.reject()
    QApplication.processEvents()
    assert summary.rail.isVisible() and summary.timer.isActive()


def test_new_window_restores_saved_pin_and_close_stops_refresh(window):
    pin(window)
    restored = desktop_glass.SilverDesktopApp(window.project)
    restored.user_config_path = window.user_config_path
    try:
        restored.show()
        QApplication.processEvents()
        assert restored.pinned_summary.toggle.isChecked()
        assert restored.pinned_summary.rail.isVisible()
        restored._open_settings_now()
        restored.close()
        QApplication.processEvents()
        assert not restored.pinned_summary.timer.isActive()
    finally:
        restored.close()
        restored.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_session_diff_uses_first_checkpoint_and_updates_after_rewind(window, tmp_path):
    target = tmp_path / "demo.txt"
    target.write_text("base\n", encoding="utf-8")
    history = window.file_history
    history.make_snapshot([], "first")
    history.track_edit("demo.txt")
    target.write_text("base\nfirst\n", encoding="utf-8")
    history.make_snapshot([], "second")
    history.track_edit("demo.txt")
    target.write_text("base\nfirst\nsecond\n", encoding="utf-8")
    summary = pin(window)
    assert summary.data.rows == [("demo.txt", 2, 0)]
    summary.change_button.click()
    QApplication.processEvents()
    viewer = window._viewers[-1]
    text = viewer.findChild(desktop_glass.ChatPlainTextEdit).toPlainText()
    assert "+first" in text and "+second" in text
    viewer.close()
    history.rewind(0)
    summary.refresh()
    assert summary.data.rows == []
    assert not summary.change_button.isEnabled()


def test_sources_survive_submission_restore_and_preview_plain_text(window, monkeypatch):
    context = json.dumps([{"path": "report.txt", "content": "<b>literal source</b>"}])
    window.conversation.add_user("read it", attachment_context=context)
    window._attached_files["draft.txt"] = "unsent"
    summary = pin(window)
    assert [source.name for source in summary.sources] == ["report.txt", "draft.txt"]
    assert summary.sources[-1].draft
    summary.show_sources()
    QApplication.processEvents()
    sources_dialog = window._viewers[-1]
    buttons = sources_dialog.findChildren(SourceButton)
    buttons[0].click()
    QApplication.processEvents()
    preview = window._viewers[-1]
    assert preview.findChild(desktop_glass.ChatPlainTextEdit).toPlainText() == "<b>literal source</b>"
    preview.close()
    sources_dialog.close()
    calls = []
    monkeypatch.setattr(desktop_glass.QFileDialog, "getOpenFileNames", lambda *a, **kw: (calls.append(1) or [], ""))
    summary.add_source.click()
    assert calls == [1]
    window.conversation = Conversation()
    window._attached_files.clear()
    window.new_chat()
    summary.refresh()
    assert summary.sources == ()
    assert not summary.all_sources.isEnabled()


def test_image_sources_are_deduplicated_and_remain_after_sending(window, monkeypatch):
    picture = QImage(16, 16, QImage.Format.Format_RGB32)
    picture.fill(QColor("blue"))
    block = encode_image(picture, "long-source-name.png")
    window.conversation.add_user("one", images=[block])
    window.conversation.add_user("two", images=[block])
    summary = pin(window)
    assert len(summary.sources) == 1
    import codepulse.desktop_summary as module
    calls = []
    monkeypatch.setattr(module, "preview_image", lambda image, parent: calls.append(image))
    summary.card.findChild(SourceButton).click()
    assert calls == [block]


def test_agents_include_inline_and_referenced_background_only(window):
    window.conversation.add_assistant("", tool_uses=[
        ToolUseBlock("inline", "Agent", {"name": "审查", "prompt": "review"}),
        ToolUseBlock("async", "Agent", {"name": "扫描", "prompt": "scan"}),
    ])
    window.conversation.add_tool_result("inline", "all clear")
    window.conversation.add_tool_result("async", '{"task_id":"mine","status":"async_launched"}')
    mine = BackgroundTask("mine", "扫描", None, Conversation(), "scan")
    unrelated = BackgroundTask("other-session", "另一个会话", None, Conversation(), "other")
    window.task_manager._tasks.update(mine=mine, other=unrelated)
    summary = pin(window)
    assert summary.agent_text.text() == "1 进行中 · 1 完成"
    mine.status = Status.FAILED
    summary.refresh()
    assert summary.agent_text.text() == "1 完成 · 1 失败"
    summary.agent_button.click()
    QApplication.processEvents()
    dialog = window._viewers[-1]
    text = dialog.findChild(desktop_glass.ChatPlainTextEdit).toPlainText()
    assert "审查 · 完成" in text and "扫描 · 失败" in text
    assert "另一个会话" not in text
    dialog.close()
    window.new_chat()
    summary.refresh()
    assert not summary.agents


def test_hidden_summary_does_not_load_checkpoints_or_poll(window, monkeypatch):
    monkeypatch.setattr(SummaryData, "changes", lambda _self: pytest.fail("hidden summary loaded checkpoints"))
    window._layout_stage()
    window._refresh_attachments()
    QTest.qWait(650)
    assert not window.pinned_summary.timer.isActive()


def test_large_checkpoints_load_without_blocking_and_discard_old_session(window, monkeypatch):
    import codepulse.desktop_summary as module

    data = window.pinned_summary.data
    old_key = data._session_key()
    checkpoint = get_session_file_path(window.project, old_key[1]).parent / "file-history" / "checkpoints.json"
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    checkpoint.write_bytes(b" " * 2_000_001)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def slow_load(project, session_id):
        started.set()
        release.wait(3)
        finished.set()
        return SimpleNamespace(snapshots=[], tracked={})

    monkeypatch.setattr(module, "FileHistory", slow_load)
    summary = pin(window)
    try:
        assert started.wait(1)
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(1))
        QApplication.processEvents()
        assert ticks == [1]
        assert summary.data.loading
        assert summary.totals.text() == "正在读取…"
        window.new_chat()
        summary.refresh()
        release.set()
        assert finished.wait(1)
        QTest.qWait(30)
        assert summary.data._loaded_key != old_key
        assert summary.data.rows == []
        assert not summary.data.loading
    finally:
        release.set()
