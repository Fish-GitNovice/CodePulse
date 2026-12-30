import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest


@pytest.fixture(scope="module")
def qt():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize("case", ["clear_idle", "clear_pending", "ready", "starting", "same_tail", "different_tail"])
def test_term(tmp_path, qt, case, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from codepulse.desktop.workspace.desktop_workspace_terminal import WorkspaceTerminal

    first = tmp_path / "source" / "app"
    second = tmp_path / "other" / ("app" if case == "same_tail" else "backend")
    for root in [first, second]:
        root.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    term = WorkspaceTerminal(NS(host=NS(project=first)))
    events = []
    worker = NS(size=(24, 80), cleanup_done=NS(is_set=lambda: True), stop_async=lambda: None)
    proc = NS(write=events.append, setwinsize=lambda *a: None)
    try:
        if case.endswith("_tail"):
            assert term._cwd_label.toolTip() == str(first)
            term.reset(second)
            assert term.cwd == second and term._cwd_label.toolTip() == str(second)
            return
        term.worker = worker
        if case == "starting":
            QTest.keyClicks(term.output, "echo ")
        term._ready(worker, proc)
        if case.startswith("clear"):
            term._receive("OLD_LOG")
            if case == "clear_idle":
                term._flush()
                assert "OLD_LOG" in term.output.toPlainText()
            term.clear_button.click()
            term._receive("NEW_LOG")
            QTest.qWait(95)
            text = term.output.toPlainText()
            assert "NEW_LOG" in text and "OLD_LOG" not in text
        else:
            if case == "ready":
                QTest.keyClicks(term.output, "echo ")
            QTest.keyClicks(term.output, "demo")
            QTest.keyClick(term.output, Qt.Key.Key_Return)
            assert "".join(events) == "echo demo\r"
    finally:
        term.shutdown()
        term.close()
        term.deleteLater()


@pytest.mark.parametrize("case", ["markdown", "plain", "json"])
def test_export(tmp_path, case):
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolUseBlock
    from codepulse.sessions import export_session
    from codepulse.tui.view import CodePulseMarkdown

    conv = Conversation()
    conv.add_user("列出说明文档的示例")
    conv.add_assistant("", [ToolUseBlock("read-1", "read", dict(path="README.md"))])
    payload = (
        "example\n~~~python\nprint(123)\n~~~\nend" if case == "plain" else "example\n@@@python\nprint(123)\n@@@\nend"
    )
    payload = payload.replace("@@@", chr(96) * 3)
    conv.add_tool_result("read-1", payload)
    conv.add_assistant("FINAL_COMMENT")
    conv.add_user("FOLLOW_UP")
    dest = tmp_path / ("out.json" if case == "json" else "out.md")
    export_session(tmp_path, "auditdemo", dest, live=conv, format="json" if case == "json" else "markdown")
    raw = dest.read_text(encoding="utf-8")
    if case == "json":
        msgs = json.loads(raw)["messages"]
        assert len(msgs) == 5 and msgs[-1]["content"] == "FOLLOW_UP"
        return
    tokens = CodePulseMarkdown(raw).parsed
    fenced = [item.content for item in tokens if item.type == "fence"]
    assert any(t.type == "inline" and t.content == "FOLLOW_UP" for t in tokens)
    assert any(payload in f for f in fenced)
