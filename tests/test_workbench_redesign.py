"""Exercise real local navigation, the file tree and a persistent native PTY."""
import os
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.workspace.desktop_workspace import default_panel_width
from codepulse.desktop.workspace.desktop_workspace_browser import browser_url
from codepulse.desktop.workspace.desktop_workspace_terminal import TerminalScreen
from test_desktop_workspace import qapp, terminal_ready, wait_until, window  # noqa: F401
from test_desktop_workspace import terminal_ready, wait_until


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
    from codepulse.tool.static_preview import previews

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
    info = previews.start(first)
    try:
        browser.open_path(info['url'])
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
    finally:
        previews.close()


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
    path = window.project / 'main.py'
    path.write_text('value = 1' + chr(10), encoding='utf-8')
    history = window.file_history
    history.make_snapshot([], 'start')
    history.track_edit('main.py')
    path.write_text('value = 42' + chr(10), encoding='utf-8')
    workspace = window.file_workspace
    window.resize(1800, 900)
    workspace.set_open(True)
    workspace.show_changes()
    wait_until(lambda: workspace.change_rows, timeout=12)
    # 变更页只有一个来源：本会话的改动。
    assert workspace.change_source.currentIndex() == 0
    assert workspace.change_list.isVisible()
    assert workspace.change_detail.currentWidget() is workspace.change_detail_body
    row = next(i for i, change in enumerate(workspace.change_rows) if change[0] == path.name)
    workspace.change_list.setCurrentRow(row)
    assert workspace.change_detail.currentWidget() is workspace.change_detail_body
    assert '+value = 42' in workspace.diff.toPlainText()
    assert workspace.viewer_bar.isHidden()
    workspace.review_changed.click()
    assert any('+value = 42' in content for content in window._attached_files.values())
    workspace.toggle_expanded()
    assert workspace.expanded and window.workspace_column.isHidden()
    splitter = window.workspace_splitter
    assert workspace.width() > 720
    workspace.toggle_expanded()
    assert not workspace.expanded and window.workspace_column.isVisible()
    # 回到展开前的分栏：没有记忆宽度时就是分割条的一半（不再是写死的 720）。
    assert workspace.width() == default_panel_width(splitter.width() - splitter.handleWidth())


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


def test_terminal_first_prompt_starts_at_the_top_with_matching_insets(window):
    terminal = window.file_workspace.terminal_page
    # Git Bash 的 PS1 先发一个换行；首条提示符不该因此空出最上面一行。
    terminal.stream.feed('\r\nadmin@host MINGW64 ~\r\n$ ')
    terminal._render()
    text = terminal.output.toPlainText()
    assert not text.startswith('\n')
    assert text.splitlines()[0] == 'admin@host MINGW64 ~'
    margins = terminal.layout().contentsMargins()
    assert margins.top() == margins.left()
    workspace = window.file_workspace
    header_margins = workspace.header.layout().contentsMargins()
    assert margins.left() == header_margins.left()
    assert margins.right() == header_margins.right()
    workspace.set_open(True)
    workspace.open_terminal()
    QApplication.processEvents()
    surface_left = terminal._surface.mapTo(workspace, QPoint(0, 0)).x()
    surface_right = terminal._surface.mapTo(workspace, QPoint(terminal._surface.width(), 0)).x()
    tab_left = workspace.tab_strip.mapTo(workspace, QPoint(0, 0)).x()
    close_right = workspace.close_panel.mapTo(workspace, QPoint(workspace.close_panel.width(), 0)).x()
    assert surface_left == tab_left
    assert surface_right == close_right

    # 输出内部和末尾的空行属于命令结果，不能一起裁掉。
    terminal.screen.erase_in_display(2)
    terminal.screen.cursor_position()
    terminal.stream.feed('first\r\n\r\nsecond')
    terminal._render()
    assert [line.rstrip() for line in terminal.output.toPlainText().splitlines()] == ['first', '', 'second']


@pytest.mark.skipif(os.name != 'nt', reason='Git Bash prompt paths on Windows')
def test_git_bash_prompt_converts_only_non_drive_mounts():
    import subprocess
    from codepulse.desktop.workspace.desktop_workspace_terminal import _GIT_BASH_PROMPT, shell_command

    bash = shell_command('git_bash')[0]
    if Path(bash).name.lower() != 'bash.exe':
        pytest.skip('Git Bash unavailable')
    script = (
        'cygpath() { printf "D:/Git/usr/bin"; }\n'
        'PWD="/c/Work Space/中文"\n' + _GIT_BASH_PROMPT + '\n'
        'PWD="/usr/bin"\n' + _GIT_BASH_PROMPT
    )
    result = subprocess.run([bash, '--noprofile', '--norc', '-c', script], check=True,
                            capture_output=True, timeout=10)
    assert result.stdout.decode('utf-8') == (
        '\x1b]7;file://localhost/c/Work Space/中文\x07'
        '\x1b]7;file://localhost/D:/Git/usr/bin\x07'
    )


def test_terminal_keeps_shell_state_handles_input_and_shutdown(window):
    if os.name != 'nt':
        pytest.importorskip('ptyprocess')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_terminal()
    terminal = workspace.terminal_page
    terminal_ready(terminal)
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
    # 不用 QTest.keyClick 送 Ctrl+C：它走平台窗口那条路，带修饰键的按键在这台机器上
    # 根本到不了 keyPressEvent（实测敲下去 shell 毫无反应），而同一段逻辑用 sendEvent
    # 直接投 QKeyEvent 就正常中断。仓库里驱动按键的用例本来也是 sendEvent 这条路。
    def interrupt():
        QApplication.sendEvent(terminal.output, QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier))

    # 打断后 shell 会重新出提示符。不拿提示符末尾的 `$` 当判据：PS1 带长路径时
    # 它会在窄终端里被折行吞掉，改成再跑一条命令，能回来就说明控制权回来了。
    #
    # 两个异步因素：`sleep 30` 的**回显**早于它真正成为前台进程，太早发 Ctrl+C
    # 会打断 bash 自己；而 Ctrl+C 又可能正好落在标记命令上把它打断成半截。所以
    # 先等一会儿再发，且每次重试都重新发一次 Ctrl+C。
    QTest.qWait(500)
    for attempt in range(3):
        interrupt()
        QTest.qWait(400)
        terminal.write("printf '\\nINTERRUPTED_OK\\n'\r")
        try:
            wait_until(lambda: '\nINTERRUPTED_OK' in terminal.output.toPlainText(), timeout=5)
            break
        except AssertionError:
            if attempt == 2:
                raise
    worker = terminal.worker
    workspace.close_tab(workspace.tabs.currentIndex())
    assert terminal.process is None
    wait_until(lambda: not process.isalive(), timeout=5)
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
    terminal_ready(terminal)
    QTest.qWait(350)
    assert terminal.worker.size == (terminal.screen.lines, terminal.screen.columns)
    assert not resize_calls[0].called
    # 「首次打开只有一个提示符」：提示符个数由起了几个 PTY 决定，所以直接数
    # `_ready` 触发次数，比数屏幕上的 `$` 可靠（PS1 里带长路径时 `$` 会被折行吞掉）。
    assert len(resize_calls) == 1
    process = terminal.process
    terminal.write("export CP_REOPEN_MARKER=old; printf '\\nOLD_TERMINAL_OUTPUT\\n'\r")
    wait_until(lambda: '\nOLD_TERMINAL_OUTPUT' in terminal.output.toPlainText())
    nested = window.project / 'previous-directory'
    nested.mkdir()
    terminal.write('cd previous-directory\r')
    wait_until(lambda: terminal.cwd.resolve() == nested.resolve())

    # Merely switching tabs must keep the current interactive session.
    terminal_index = workspace.tabs.currentIndex()
    workspace.new_tab()
    workspace.tabs.setCurrentIndex(terminal_index)
    assert terminal.process is process
    assert 'OLD_TERMINAL_OUTPUT' in terminal.output.toPlainText()
    workspace.close_tab(workspace.tabs.currentIndex())
    assert not terminal.output.toPlainText().strip()
    workspace.open_terminal()
    assert 'OLD_TERMINAL_OUTPUT' not in terminal.output.toPlainText()
    wait_until(lambda: terminal.process is not None, timeout=12)
    terminal_ready(terminal)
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


def test_terminal_reflows_soft_wrapped_prompt_when_widened(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_terminal()
    terminal = workspace.terminal_page
    terminal.shutdown()

    terminal.screen.resize(lines=12, columns=33)
    prompt = 'admin@DESKTOP-15GAUPB MINGW64 ~/.codepulse/users/0db0f91525639196/chats'
    terminal.stream.feed(prompt + '\r\n$ ')
    terminal._render()
    narrow_lines = terminal.output.toPlainText().splitlines()
    assert len(narrow_lines) == 4
    assert narrow_lines[-1].strip() == '$'

    terminal.screen.resize(lines=12, columns=90)
    terminal._render()
    wide_lines = terminal.output.toPlainText().splitlines()
    assert len(wide_lines) == 2
    assert wide_lines[0] == prompt
    assert wide_lines[1].strip() == '$'
    assert terminal.screen.cursor.y == 1
    assert terminal.screen.cursor.x == 2

    terminal.screen.resize(lines=12, columns=33)
    terminal._render()
    rewrapped_lines = terminal.output.toPlainText().splitlines()
    assert rewrapped_lines == narrow_lines
    assert terminal.screen.cursor.y == 3
    assert terminal.screen.cursor.x == 2


def test_closing_terminal_before_start_cancels_the_pending_shell(window, monkeypatch):
    from unittest.mock import Mock
    from codepulse.desktop.workspace.desktop_workspace_terminal import PtyWorker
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
    from codepulse.desktop.chat.desktop_chat import ChatTextBrowser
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
    from codepulse.desktop.shell.desktop_shell import WORKSPACE_HEADER_HEIGHT
    window.resize(width, 900)
    workspace = window.file_workspace
    workspace.set_open(True)
    qapp.processEvents()
    assert WORKSPACE_HEADER_HEIGHT == 36
    assert window.topbar.height() == workspace.header.height() == 36
    chat_edge = window.topbar.mapTo(window, QPoint(0, window.topbar.height())).y()
    workspace_edge = workspace.header.mapTo(window, QPoint(0, workspace.header.height())).y()
    assert chat_edge == workspace_edge
