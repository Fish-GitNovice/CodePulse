"""Exercise real local navigation, the file tree and a persistent native PTY."""
import os
import re
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from codepulse.desktop_workspace_browser import browser_url
from codepulse.desktop_workspace_terminal import TerminalScreen
from test_desktop_workspace import qapp, window, wait_until
from test_project_workbench import init_repo


def test_full_project_tree_opens_files_and_tracks_disk_changes(window):
    folder = window.project / '.hidden'
    folder.mkdir()
    path = folder / 'source.py'
    path.write_text('value = 1\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.reveal_workspace()
    page = workspace.workspace_page
    assert workspace.tabs.tabText(workspace.tabs.currentIndex()) == '文件'
    assert page.isVisible() and workspace.explorer.isHidden()
    wait_until(lambda: page.file_model.index(str(folder)).isValid())
    page.tree.expand(page.file_model.index(str(folder)))
    wait_until(lambda: page.file_model.index(str(path)).isValid())
    page.tree.clicked.emit(page.file_model.index(str(path)))
    wait_until(lambda: workspace._preview_kind == 'text')
    assert workspace.text.toPlainText() == 'value = 1\n'
    workspace.reveal_workspace()
    other = window.project / 'added.txt'
    other.write_text('live', encoding='utf-8')
    wait_until(lambda: page.file_model.index(str(other)).isValid())
    other.unlink()
    wait_until(lambda: not page.file_model.index(str(other)).isValid())


def test_browser_local_pages_execute_javascript_and_navigate_history(window):
    first = window.project / 'first.html'
    first.write_text('<title>First</title><script>window.answer=6*7</script><a href="second.html">Next</a>', encoding='utf-8')
    second = window.project / 'second.html'
    second.write_text('<title>Second</title><h1>Local page</h1>', encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_in_browser()
    browser = workspace.browser_page
    assert browser.view is None
    assert browser.pages.currentWidget() is browser.empty
    browser.open_path(first)
    wait_until(lambda: browser.view.title() == 'First' and not browser._loading, timeout=12)
    result = []
    browser.view.page().runJavaScript('window.answer', lambda value: result.append(value))
    wait_until(lambda: result)
    assert result == [42]
    browser.view.page().runJavaScript('document.querySelector("a").click()')
    wait_until(lambda: browser.view.title() == 'Second' and not browser._loading)
    assert browser.back_button.isEnabled()
    browser.back_button.click()
    wait_until(lambda: browser.view.title() == 'First' and not browser._loading)
    assert browser.forward_button.isEnabled()
    browser.forward_button.click()
    wait_until(lambda: browser.view.title() == 'Second' and not browser._loading)
    browser.reload_button.click()
    wait_until(lambda: not browser._loading)
    assert browser.url.text().endswith('second.html')


def test_browser_resolves_relative_files_hosts_and_search(tmp_path):
    path = tmp_path / '测试.html'
    path.touch()
    assert Path(browser_url('测试.html', tmp_path).toLocalFile()) == path
    assert Path(browser_url(str(path), tmp_path).toLocalFile()) == path
    assert browser_url('localhost:8080/test', tmp_path).toString() == 'http://localhost:8080/test'
    assert browser_url('example.org', tmp_path).toString() == 'https://example.org'
    assert '/search?q=' in browser_url('Python 怎么用', tmp_path).toString()
    with pytest.raises(ValueError):
        browser_url('javascript:alert(1)', tmp_path)


def test_changes_have_independent_sidebar_and_explicit_selection(window):
    path = init_repo(window.project)
    path.write_text('value = 42\n', encoding='utf-8')
    workspace = window.file_workspace
    window.resize(1800, 900)
    workspace.set_open(True)
    workspace.show_changes()
    wait_until(lambda: workspace.change_rows)
    assert workspace.change_source.currentIndex() == 1
    assert workspace.change_list.isVisible()
    assert workspace.change_detail.currentWidget() is workspace.change_prompt
    workspace.change_list.setCurrentRow(0)
    assert workspace.change_detail.currentWidget() is workspace.change_detail_body
    assert '+value = 42' in workspace.diff.toPlainText()
    assert workspace.viewer_bar.isHidden()
    workspace.review_changed.click()
    assert any('+value = 42' in content for content in window._attached_files.values())
    workspace.toggle_expanded()
    assert workspace.expanded and window.workspace_column.isHidden()
    assert workspace.width() > 720
    workspace.toggle_expanded()
    assert not workspace.expanded and window.workspace_column.isVisible()
    assert workspace.width() <= 720


def test_terminal_screen_preserves_ansi_and_alternate_buffer():
    import pyte
    replies = []
    screen = TerminalScreen(80, 24, replies.append)
    stream = pyte.Stream(screen)
    stream.feed('primary\x1b[31mRED\x1b[0m')
    assert screen.buffer[0][7].fg == 'red'
    stream.feed('\x1b[?1049hother\x1b[?1049l')
    assert screen.display[0].startswith('primaryRED')
    stream.feed('\x1b[6n')
    assert replies and replies[-1].endswith('R')


def test_terminal_keeps_shell_state_handles_input_and_shutdown(window):
    if os.name != 'nt':
        pytest.importorskip('ptyprocess')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_terminal()
    terminal = workspace.terminal_page
    wait_until(lambda: terminal.process is not None and '$' in terminal.output.toPlainText(), timeout=12)
    process = terminal.process
    terminal.write("export CP_TEST_STATE='persisted'\r")
    terminal.write("printf '\\nSTATE=%s\\n' \"$CP_TEST_STATE\"\r")
    wait_until(lambda: 'STATE=persisted' in terminal.output.toPlainText())
    nested = window.project / '中文目录'
    nested.mkdir()
    terminal.write("cd '中文目录'\r")
    wait_until(lambda: terminal.cwd.resolve() == nested.resolve())
    terminal.write("read -r answer; printf '\\nANSWER=%s\\n' \"$answer\"\r")

    def prompt_tail():
        # 命令比终端宽度长时会被软折行，断在引号中间；拼回一行再比。
        return terminal.output.toPlainText().replace('\r', '').replace('\n', '').rstrip()

    wait_until(lambda: prompt_tail().endswith('"$answer"'))
    QTest.keyClicks(terminal.output, 'interactive-ok')
    QTest.keyClick(terminal.output, Qt.Key.Key_Return)
    wait_until(lambda: 'ANSWER=interactive-ok' in terminal.output.toPlainText())
    assert terminal.process is process and process.isalive()
    terminal.write('sleep 30\r')
    wait_until(lambda: terminal.output.toPlainText().rstrip().endswith('sleep 30'))
    QTest.keyClick(terminal.output, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    wait_until(lambda: terminal.output.toPlainText().rstrip().endswith('$'), timeout=10)
    terminal.write("printf '\\nINTERRUPTED_OK\\n'\r")
    wait_until(lambda: '\nINTERRUPTED_OK' in terminal.output.toPlainText())
    worker = terminal.worker
    workspace.close_tab(workspace.tabs.currentIndex())
    assert terminal.process is None
    assert not process.isalive()
    # read 需要被强制关闭的句柄唤醒；高负载下多给几秒，不要求瞬间退出。
    wait_until(lambda: not worker.thread.is_alive(), timeout=5)


@pytest.mark.parametrize('width', [1000, 1920])
def test_terminal_first_open_has_one_prompt_and_reopen_is_clean(window, monkeypatch, width):
    from unittest.mock import Mock
    window.resize(width, 900)
    workspace = window.file_workspace
    source = window.project / 'before-terminal.txt'
    source.write_text('A preview with a different panel layout', encoding='utf-8')
    workspace.open_file(source)
    wait_until(lambda: workspace._preview_kind == 'text')
    terminal = workspace.terminal_page
    ready = terminal._ready
    resize_calls = []
    def record_ready(worker, process):
        process.setwinsize = Mock(wraps=process.setwinsize)
        resize_calls.append(process.setwinsize)
        ready(worker, process)
    monkeypatch.setattr(terminal, '_ready', record_ready)
    workspace.open_terminal()
    # Starting waits for the final layout instead of spawning at the old size.
    assert terminal.worker is None
    wait_until(lambda: terminal.process is not None and '$' in terminal.output.toPlainText(), timeout=12)
    QTest.qWait(350)
    assert terminal.worker.size == (terminal.screen.lines, terminal.screen.columns)
    assert not resize_calls[0].called
    assert len(re.findall(r'(?m)^\$', terminal.output.toPlainText())) == 1
    process = terminal.process
    terminal.write("export CP_REOPEN_MARKER=old; printf '\\nOLD_TERMINAL_OUTPUT\\n'\r")
    wait_until(lambda: '\nOLD_TERMINAL_OUTPUT' in terminal.output.toPlainText())
    nested = window.project / 'previous-directory'
    nested.mkdir()
    terminal.write('cd previous-directory\r')
    wait_until(lambda: terminal.cwd.resolve() == nested.resolve())

    # Merely switching tabs must keep the current interactive session.
    workspace.new_tab()
    workspace.open_terminal()
    assert terminal.process is process
    assert 'OLD_TERMINAL_OUTPUT' in terminal.output.toPlainText()
    workspace.close_tab(workspace.tabs.currentIndex())
    assert not terminal.output.toPlainText().strip()
    workspace.open_terminal()
    assert 'OLD_TERMINAL_OUTPUT' not in terminal.output.toPlainText()
    wait_until(lambda: terminal.process is not None and '$' in terminal.output.toPlainText(), timeout=12)
    assert terminal.process is not process
    assert terminal.cwd.resolve() == window.project.resolve()
    terminal.write("printf '\\nNEW_STATE=%s\\n' \"${CP_REOPEN_MARKER-unset}\"\r")
    wait_until(lambda: '\nNEW_STATE=unset' in terminal.output.toPlainText())
    assert 'OLD_TERMINAL_OUTPUT' not in terminal.output.toPlainText()


def test_terminal_resizes_only_when_its_cell_dimensions_change(window):
    from unittest.mock import Mock
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_terminal()
    terminal = workspace.terminal_page
    # Exercise the resize protocol without starting another shell.
    terminal.shutdown()
    process = Mock()
    terminal.process = process
    try:
        terminal._resize_pty()
        assert process.setwinsize.call_count == 1
        for _ in range(4):
            terminal._resize_pty()
        assert process.setwinsize.call_count == 1
        terminal.resize(terminal.width() + 80, terminal.height())
        terminal.layout().activate()
        terminal._resize_pty()
        assert process.setwinsize.call_count == 2
    finally:
        terminal.process = None


def test_closing_terminal_before_start_cancels_the_pending_shell(window, monkeypatch):
    from unittest.mock import Mock
    from codepulse.desktop_workspace_terminal import PtyWorker
    spawn = Mock()
    monkeypatch.setattr(PtyWorker, 'start', spawn)
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_terminal()
    terminal = workspace.terminal_page
    assert terminal.start_timer.isActive()
    workspace.close_tab(workspace.tabs.currentIndex())
    QTest.qWait(100)
    assert not spawn.called
    assert terminal.worker is None and terminal.process is None
    assert not terminal.output.toPlainText().strip()


def test_conversation_links_open_in_the_embedded_browser(window, monkeypatch):
    from codepulse.desktop_chat import ChatTextBrowser
    opened = []
    monkeypatch.setattr(window.file_workspace, 'open_url', opened.append)
    browser = ChatTextBrowser(window)
    from PySide6.QtCore import QUrl
    browser.anchorClicked.emit(QUrl('https://example.org'))
    assert opened == ['https://example.org']


def test_closing_a_new_tab_uses_its_own_identity(window):
    from PySide6.QtWidgets import QTabBar
    workspace = window.file_workspace
    workspace.set_open(True)
    second = workspace.new_tab()
    third = workspace.new_tab()
    third_payload = workspace._tab_payload(third)
    workspace.tabs.tabButton(second, QTabBar.ButtonPosition.RightSide).click()
    assert workspace.tabs.count() == 2
    assert workspace._tab_payload(workspace.tabs.currentIndex()) == third_payload


@pytest.mark.parametrize('width', [1000, 1560, 1920])
def test_conversation_and_workbench_dividers_align_at_midpoint(window, qapp, width):
    from PySide6.QtCore import QPoint
    from codepulse.desktop_shell import WORKSPACE_HEADER_HEIGHT
    window.resize(width, 900)
    workspace = window.file_workspace
    workspace.set_open(True)
    qapp.processEvents()
    assert WORKSPACE_HEADER_HEIGHT == 56
    assert window.topbar.height() == workspace.header.height() == 56
    chat_edge = window.topbar.mapTo(window, QPoint(0, window.topbar.height())).y()
    workspace_edge = workspace.header.mapTo(window, QPoint(0, workspace.header.height())).y()
    assert chat_edge == workspace_edge
