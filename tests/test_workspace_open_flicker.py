"""Regression tests guarding right-panel (FileWorkspace) flicker-free opening and switching."""


from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from codepulse.desktop.shell.desktop_background_tasks import BackgroundTaskDetail
from codepulse.desktop.workspace.desktop_subagent_detail import SubagentDetail
from codepulse.desktop.workspace.desktop_workspace import FileWorkspace
from test_desktop_redesign import app, settle, window  # noqa: F401


def _wait_until(predicate, *, timeout_ms: int = 5000) -> bool:
    elapsed = 0
    while elapsed < timeout_ms:
        QApplication.processEvents()
        if predicate():
            return True
        QTest.qWait(25)
        elapsed += 25
    return bool(predicate())


def _spy_first_reveal(workspace):
    """Record tab/page state the exact instant FileWorkspace.setVisible(True) runs."""
    states = []
    orig_set_visible = workspace.setVisible

    def tracked(visible):
        if visible and workspace.isHidden():
            idx = workspace.tabs.currentIndex()
            states.append(
                (
                    workspace._tab_kind(idx),
                    workspace.pages.currentWidget(),
                    workspace.empty.text(),
                )
            )
        return orig_set_visible(visible)

    return tracked, states


def test_open_file_from_closed_and_after_html_unload_never_flashes_home_or_loading(
    window, monkeypatch, tmp_path
):
    ws = window.file_workspace
    py_file = tmp_path / "app.py"
    py_file.write_text("print('hello')\n", encoding="utf-8")
    md_file = tmp_path / "notes.md"
    md_file.write_text("# Title\n\nBody\n", encoding="utf-8")
    html_file = tmp_path / "scene.html"
    html_file.write_text(
        "<!DOCTYPE html><html><body style='background:#223'><h1>Scene</h1></body></html>",
        encoding="utf-8",
    )

    ws.set_open(False)
    settle(window)

    tracked, states = _spy_first_reveal(ws)
    monkeypatch.setattr(ws, "setVisible", tracked)

    # 1) Code file from closed state.
    ws.open_file(py_file)
    assert states[-1][0] == FileWorkspace.TAB_FILE
    assert states[-1][1] is ws.text
    assert "正在读取" not in states[-1][2]
    assert "hello" in ws.text.toPlainText()

    # 2) Close tab and open markdown file from closed state.
    ws.close_tab(ws.tabs.currentIndex())
    assert not ws.requested_open
    ws.open_file(md_file)
    assert states[-1][0] == FileWorkspace.TAB_FILE
    assert states[-1][1] is ws.document_preview
    assert "正在读取" not in states[-1][2]

    # 3) Open HTML, close its tab (triggering HtmlPreview.unload), then reopen from closed.
    ws.close_tab(ws.tabs.currentIndex())
    ws.open_file(html_file)
    hp = ws._html_preview_page
    assert hp is not None
    assert states[-1][0] == FileWorkspace.TAB_FILE
    assert states[-1][1] is hp
    assert hp.path == html_file.resolve()

    ws.close_tab(ws.tabs.currentIndex())
    assert hp._unloaded is True
    assert not ws.requested_open

    ws.open_file(html_file)
    assert states[-1][0] == FileWorkspace.TAB_FILE
    assert states[-1][1] is hp
    assert hp._unloaded is False
    assert hp.path == html_file.resolve()
    assert ws.pages.currentWidget() is hp


def test_switching_html_files_uses_loading_cover_until_loaded(window, tmp_path):
    ws = window.file_workspace
    first = tmp_path / "one.html"
    second = tmp_path / "two.html"
    first.write_text("<!DOCTYPE html><html><body>One</body></html>", encoding="utf-8")
    second.write_text("<!DOCTYPE html><html><body>Two</body></html>", encoding="utf-8")

    ws.open_file(first)
    hp = ws._html_preview_page
    assert hp is not None and hp.view is not None
    assert _wait_until(
        lambda: not hp.view.page().isLoading() and hp.path == first.resolve()
    )

    ws.open_file(second)
    assert ws.pages.currentWidget() is hp
    assert hp._loading_cover.isVisible() is True
    assert _wait_until(
        lambda: not hp._loading_cover.isVisible() and hp.path == second.resolve()
    )


def test_reopening_collapsed_panel_keeps_unchanged_html_without_reloading(
    window, monkeypatch, tmp_path
):
    ws = window.file_workspace
    html_file = tmp_path / "keep.html"
    html_file.write_text("<!DOCTYPE html><html><body>Keep</body></html>", encoding="utf-8")

    ws.open_file(html_file)
    hp = ws._html_preview_page
    assert hp is not None
    assert _wait_until(lambda: not hp.view.page().isLoading())

    calls = []
    monkeypatch.setattr(ws, "_load_preview", lambda *a, **kw: calls.append((a, kw)))
    monkeypatch.setattr(hp, "load", lambda *a, **kw: calls.append(("hp.load", a)))

    ws.set_open(False)
    settle(window)
    ws.set_open(True)
    settle(window)

    assert calls == []
    assert ws.pages.currentWidget() is hp


def test_closing_expanded_panel_does_not_repaint_intermediate_split(window, monkeypatch):
    ws = window.file_workspace
    ws.set_open(True)
    settle(window)
    ws.toggle_expanded()
    assert ws.expanded is True

    calls = []
    monkeypatch.setattr(ws, "toggle_expanded", lambda *a, **kw: calls.append("toggle_expanded"))
    monkeypatch.setattr(ws, "repaint", lambda *a, **kw: calls.append("repaint"))

    ws.set_open(False)
    settle(window)

    assert ws.expanded is False
    assert not ws.requested_open
    assert ws.isHidden()
    assert calls == []


def test_other_tab_openers_prepare_target_tab_before_reveal(window, monkeypatch, tmp_path):
    ws = window.file_workspace
    tracked, states = _spy_first_reveal(ws)
    monkeypatch.setattr(ws, "setVisible", tracked)

    # Start clean/closed before each opener.
    ws.set_open(False)
    settle(window)
    ws.reveal_workspace()
    assert states[-1][0] == FileWorkspace.TAB_WORKSPACE
    assert states[-1][1] is ws.workspace_page

    ws.set_open(False)
    settle(window)
    ws.show_changes()
    assert states[-1][0] == FileWorkspace.TAB_CHANGES
    assert states[-1][1] is ws.changes_page

    ws.set_open(False)
    settle(window)
    ws.open_in_browser()
    assert states[-1][0] == FileWorkspace.TAB_BROWSER
    assert states[-1][1] is ws.browser_page

    ws.set_open(False)
    settle(window)
    ws.open_terminal()
    assert states[-1][0] == FileWorkspace.TAB_TERMINAL
    assert states[-1][1] is ws.terminal_page

    ws.set_open(False)
    settle(window)
    sample = tmp_path / "artifact.txt"
    sample.write_text("ok", encoding="utf-8")
    ws.show_artifacts([sample])
    assert states[-1][0] == FileWorkspace.TAB_HOME
    assert states[-1][1] is ws.home


def test_cached_tab_switching_hits_preview_cache_without_loading_flash(window, tmp_path):
    ws = window.file_workspace
    file_a = tmp_path / "a.py"
    file_b = tmp_path / "b.md"
    file_a.write_text("x = 1\n", encoding="utf-8")
    file_b.write_text("# Heading\n", encoding="utf-8")

    ws.open_file(file_a)
    ws.open_file(file_b)

    shown_empty = []
    orig_set_text = ws.empty.setText
    ws.empty.setText = lambda txt: (shown_empty.append(txt), orig_set_text(txt))[-1]

    # Switching back and forth between cached tabs must stay synchronous with zero loading text.
    idx_a = ws._find_tab(FileWorkspace.TAB_FILE, file_a)
    idx_b = ws._find_tab(FileWorkspace.TAB_FILE, file_b)
    ws.tabs.setCurrentIndex(idx_a)
    assert ws.pages.currentWidget() is ws.text
    ws.tabs.setCurrentIndex(idx_b)
    assert ws.pages.currentWidget() is ws.document_preview
    # Clicking already-active file tab again also must not reload or flash.
    ws.open_file(file_b)
    assert shown_empty == []


def test_workspace_and_detail_viewports_keep_transparent_base(window):
    ws = window.file_workspace
    for w in (ws.text, ws.diff, ws.document_preview, ws.document_text, ws.tree, ws.results, ws.change_list):
        assert not w.viewport().autoFillBackground()
        assert w.viewport().palette().color(QPalette.ColorRole.Base).alpha() == 0

    bg = BackgroundTaskDetail(ws, "bg-1")
    sd = SubagentDetail(ws, "sub-1")
    for detail in (bg, sd):
        assert not detail.output.viewport().autoFillBackground()
        assert detail.output.viewport().palette().color(QPalette.ColorRole.Base).alpha() == 0
    bg.deleteLater()
    sd.deleteLater()


def test_closing_last_foreign_or_deleted_session_tab_keeps_workspace_open(window):
    from codepulse.sessions import get_session_file_path

    ws = window.file_workspace
    window._adopt_session("sess-a")
    session_file = get_session_file_path(window.project, "sess-a").parent / "notes.md"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text("# Session A\n", encoding="utf-8")

    ws.open_file(session_file)
    settle(window)
    assert ws.requested_open is True
    assert not ws.isHidden()
    assert ws.tabs.count() == 1

    # Switching to another session closes sess-a's internal file tab, but must keep the right panel open.
    window._adopt_session("sess-b")
    ws.sync_context(force=True)
    assert ws.requested_open is True
    assert not ws.isHidden()
    assert ws.tabs.count() == 1
    assert ws._tab_kind(0) == FileWorkspace.TAB_HOME

    # Deleting a session whose internal file is the only open tab must also keep the right panel open.
    ws.close_tab(0)
    assert ws.requested_open is False
    ws.open_file(session_file)
    settle(window)
    assert ws.requested_open is True
    assert not ws.isHidden()

    ws.close_session_paths(session_file.parent)
    assert ws.requested_open is True
    assert not ws.isHidden()
    assert ws.tabs.count() == 1
    assert ws._tab_kind(0) == FileWorkspace.TAB_HOME
