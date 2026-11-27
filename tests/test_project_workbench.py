"""Project workbench actions use real files, diffs and the existing chat draft."""
import subprocess
import threading

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette, QTextCursor
from PySide6.QtTest import QTest

from codepulse.desktop.workspace.desktop_workspace_git import working_tree_changes
from test_desktop_workspace import qapp, window, wait_until

# A Git diff starts several OS processes; allow startup contention on CI while
# retaining the shorter wait for ordinary in-process workspace operations.
GIT_WAIT_SECONDS = 15


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def init_repo(root):
    git(root, 'init', '-q')
    git(root, 'config', 'user.email', 'test@example.invalid')
    git(root, 'config', 'user.name', 'Offline Test')
    path = root / 'main.py'
    path.write_text('value = 1\n', encoding='utf-8')
    git(root, 'add', 'main.py')
    git(root, 'commit', '-qm', 'initial')
    return path


def test_worktree_includes_manual_and_untracked_changes_with_cached_reads(tmp_path, monkeypatch):
    path = init_repo(tmp_path)
    path.write_text('value = 2\n', encoding='utf-8')
    (tmp_path / '说明.md').write_text('# 文档\n', encoding='utf-8')
    cache = {}
    rows, omitted, branch = working_tree_changes(tmp_path, threading.Event(), cache)
    assert omitted == 0 and branch
    assert {row[0] for row in rows} == {'main.py', '说明.md'}
    changed = next(row for row in rows if row[0] == 'main.py')
    assert changed[1:3] == (1, 1)
    assert '-value = 1' in changed[3] and '+value = 2' in changed[3]
    import codepulse.desktop.workspace.desktop_workspace_git as module
    def unexpected(*args, **kwargs):
        raise AssertionError('Unchanged working-tree files must reuse the diff cache')
    monkeypatch.setattr(module.difflib, 'unified_diff', unexpected)
    assert working_tree_changes(tmp_path, threading.Event(), cache)[0] == rows


def test_worktree_handles_unborn_repo_and_cancellation(tmp_path):
    assert working_tree_changes(tmp_path, threading.Event()) == ([], 0, '当前项目未使用 Git')
    git(tmp_path, 'init', '-q')
    (tmp_path / 'first.py').write_text('pass\n', encoding='utf-8')
    rows, _, _ = working_tree_changes(tmp_path, threading.Event())
    assert rows[0][:3] == ('first.py', 1, 0)
    cancelled = threading.Event()
    cancelled.set()
    assert working_tree_changes(tmp_path, cancelled)[0] == []


def test_worktree_can_read_changes_at_a_detached_head(tmp_path):
    path = init_repo(tmp_path)
    git(tmp_path, 'checkout', '--detach', '-q')
    path.write_text('value = 2\n', encoding='utf-8')
    rows, omitted, label = working_tree_changes(tmp_path, threading.Event())
    assert label == '分离的 HEAD' and omitted == 0
    assert rows[0][:3] == ('main.py', 1, 1)


def test_code_selection_is_added_to_current_draft_with_real_path_and_lines(window):
    path = window.project / 'selected.py'
    path.write_text('first = 1\nsecond = 2\nthird = 3\n', encoding='utf-8')
    workspace = window.file_workspace
    window.input.setPlainText('解释这段代码')
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text')
    assert list(workspace.text.line_numbers) == [1, 2, 3, 4]
    cursor = workspace.text.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.Start)
    cursor.movePosition(QTextCursor.MoveOperation.NextBlock)
    cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
    workspace.text.setTextCursor(cursor)
    workspace.attach_button.click()
    key, content = next(iter(window._attached_files.items()))
    assert str(path) in key and 'L2–L2' in key
    assert 'second = 2' in content and 'first = 1' not in content
    assert window.input.toPlainText() == '解释这段代码'
    assert workspace.breadcrumb.text() == 'selected.py'
    workspace.code_find.open()
    workspace.code_find.query.setText('third')
    workspace.code_find.find_next()
    assert workspace.text.textCursor().selectedText() == 'third'


def test_whole_file_attach_reports_success_and_duplicates(window):
    """不选选区点 + 也要有回执：第一次说已加入，第二次说已在对话中。"""
    path = window.project / 'mcp.json'
    path.write_text('{\n  "mcpServers": {}\n}\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text' and workspace.attach_button.isEnabled())
    # 普通源码的另存为与加入对话留在 ⋯ 菜单；一级栏显示刷新与 ⋯。
    assert workspace.save_button.isHidden()
    assert not workspace.attach_button.isVisible()
    assert workspace.viewer_refresh_button.isVisible()
    assert workspace.viewer_refresh_button.isEnabled()
    assert workspace.viewer_refresh_button.property('workspaceIcon') == 'refresh'
    menu = workspace.build_file_menu()
    menu_titles = {row.text() for row in menu.rows}
    assert {'另存为…', '加入对话'} <= menu_titles
    menu.deleteLater()

    workspace.attach_button.click()
    assert list(window._attached_files) == [str(path.resolve())]
    assert window.status.text() == '已加入当前对话，输入需求后发送'
    assert window.status_toast.isVisible()
    assert window.status_toast._text == '已加入当前对话，输入需求后发送'

    workspace.attach_button.click()
    assert list(window._attached_files) == [str(path.resolve())]
    assert window.status.text() == '该文件已在当前对话中'
    assert window.status_toast._text == '该文件已在当前对话中'

    # 点击一级栏刷新按钮：立即重读最新文件内容。
    path.write_text('{\n  "mcpServers": {"updated": true}\n}\n', encoding='utf-8')
    QTest.mouseClick(workspace.viewer_refresh_button, Qt.MouseButton.LeftButton)
    wait_until(lambda: '"updated": true' in workspace.text.toPlainText())


def test_html_viewer_refresh_button_reloads_preview_without_dropping_view_mode(window, monkeypatch):
    """HTML 文件预览栏的刷新按钮触发重载并保持当前预览/代码视图模式。"""
    path = window.project / 'index.html'
    path.write_text('<!doctype html><h1>v1</h1>', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text' and workspace._html_preview_page is not None)
    assert workspace.viewer_refresh_button.isVisible()
    assert workspace.viewer_refresh_button.isEnabled()
    assert not workspace.attach_button.isVisible()

    page = workspace._html_preview_page
    reloads = []
    monkeypatch.setattr(page, 'reload', lambda: (reloads.append(page.path), True)[1])
    path.write_text('<!doctype html><h1>v2</h1>', encoding='utf-8')
    QTest.mouseClick(workspace.viewer_refresh_button, Qt.MouseButton.LeftButton)
    wait_until(lambda: len(reloads) == 1 and 'v2' in workspace.text.toPlainText())
    assert reloads == [path.resolve()]
    assert workspace.view_modes.currentIndex() == 0

    # 切到代码视图后再点刷新，仍留在代码视图，不会弹回预览页。
    workspace.view_modes.setCurrentIndex(1)
    assert workspace.pages.currentWidget() is workspace.text
    path.write_text('<!doctype html><h1>v3</h1>', encoding='utf-8')
    QTest.mouseClick(workspace.viewer_refresh_button, Qt.MouseButton.LeftButton)
    wait_until(lambda: 'v3' in workspace.text.toPlainText())
    assert workspace.view_modes.currentIndex() == 1
    assert workspace.pages.currentWidget() is workspace.text


def test_change_view_attaches_session_diff_without_sending(window):
    """变更页看的是本会话改了什么；Git 的提交进度在独立窗口里。"""
    path = window.project / 'main.py'
    path.write_text('value = 1\n', encoding='utf-8')
    history = window.file_history
    history.make_snapshot([], 'start')
    history.track_edit('main.py')
    path.write_text('value = 20\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    workspace.change_source.setCurrentIndex(0)
    wait_until(lambda: any(row[0] == 'main.py' for row in workspace.change_rows), timeout=GIT_WAIT_SECONDS)
    assert '本会话' in workspace.changes_caption.text()
    workspace.review_changed.click()
    assert any('+value = 20' in content for content in window._attached_files.values())
    assert not window.busy
    assert not window.conversation.history
    workspace.change_list.setCurrentRow(0)
    workspace.open_changed.click()
    wait_until(lambda: workspace._preview_kind == 'text')
    assert workspace.active_path == path



def test_change_view_saves_patch_and_double_click_opens_the_file(window, monkeypatch):
    import codepulse.desktop.workspace.desktop_workspace as workspace_module
    path = window.project / 'main.py'
    path.write_text('value = 1\n', encoding='utf-8')
    history = window.file_history
    history.make_snapshot([], 'start')
    history.track_edit('main.py')
    path.write_text('value = 24\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    workspace.change_source.setCurrentIndex(0)
    wait_until(lambda: any(row[0] == 'main.py' for row in workspace.change_rows), timeout=GIT_WAIT_SECONDS)
    target = window.project / 'changes.patch'
    monkeypatch.setattr(workspace_module.QFileDialog, 'getSaveFileName',
                        lambda *args, **kwargs: (str(target), ''))
    workspace.save_changes.click()
    saved = target.read_text(encoding='utf-8')
    assert '当前会话文件变更' in saved and '+value = 24' in saved
    item = next(workspace.change_list.item(index) for index in range(workspace.change_list.count())
                if workspace.change_list.item(index).text() == 'main.py')
    workspace.change_list.itemActivated.emit(item)
    wait_until(lambda: workspace._preview_kind == 'text')
    assert workspace.active_path == path



def test_markdown_preview_find_and_selection_join_the_conversation(window):
    path = window.project / 'notes.md'
    path.write_text('# 标题\n\nalpha beta gamma\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text' and
               workspace.pages.currentWidget() is workspace.document_preview)
    workspace.find_button.click()
    workspace.code_find.query.setText('beta')
    workspace.code_find.find_next()
    assert workspace.document_preview.textCursor().selectedText() == 'beta'
    workspace.attach_button.click()
    key, content = next(iter(window._attached_files.items()))
    assert '预览选区' in content and 'beta' in content and 'alpha' not in content
    assert 'notes.md' in key


def test_home_actions_are_centered_rows_with_real_targets(window, qapp):
    workspace = window.file_workspace
    workspace.set_open(True)
    qapp.processEvents()
    assert workspace.pages.currentWidget() is workspace.home
    home = workspace.home
    assert [row.text() for row in home.actions] == ['打开浏览器', '查看工作空间', '查看变更', '打开终端']
    # 一列固定宽度、水平居中，行高 46，上下留白对称。
    assert home.block.width() == home.WIDTH
    assert abs(home.block.x() + home.block.width() / 2 - home.width() / 2) <= 1
    assert all(row.height() == 46 for row in home.actions)
    home.actions[2].click()
    assert workspace.pages.currentWidget() is workspace.changes_page


def test_file_tree_drops_the_accent_focus_ring(window, qapp):
    """选中行外面的焦点框会被圆角选中底盖掉直边，只剩四个角的蓝括号。"""
    workspace = window.file_workspace
    workspace.set_open(True)
    qapp.processEvents()
    for view in (workspace.tree, workspace.results):
        assert view.palette().color(QPalette.ColorRole.Highlight).alpha() == 0


def test_new_tab_and_file_preview_have_no_directory_sidebar(window, qapp):
    path = window.project / 'README.md'
    path.write_text('# 项目说明\n', encoding='utf-8')
    window.resize(1560, 900)
    workspace = window.file_workspace
    workspace.explorer_enabled = True
    workspace.set_open(True)
    qapp.processEvents()
    assert workspace.pages.currentWidget() is workspace.home
    assert not workspace.explorer.isVisible()
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text')
    assert workspace.explorer.isHidden()
    assert workspace.tabs.currentIndex() == 1
    workspace.tabs.setCurrentIndex(0)
    qapp.processEvents()
    assert not workspace.explorer.isVisible()


def test_review_sidebar_keeps_details_when_resized(window, qapp):
    path = window.project / 'main.py'
    path.write_text('value = 1\n', encoding='utf-8')
    history = window.file_history
    history.make_snapshot([], 'start')
    history.track_edit('main.py')
    path.write_text('value = 42\n', encoding='utf-8')
    workspace = window.file_workspace
    window.resize(1920, 900)
    workspace.set_open(True)
    workspace.show_changes()
    workspace.change_source.setCurrentIndex(0)
    wait_until(lambda: workspace.change_rows, timeout=GIT_WAIT_SECONDS)
    assert workspace.change_list.parentWidget() is workspace.change_sidebar
    assert workspace.change_splitter.orientation() == Qt.Orientation.Horizontal
    workspace.change_list.setCurrentRow(0)
    qapp.processEvents()
    original = workspace.diff.toPlainText()
    assert '+value = 42' in original
    window.resize(1000, 900)
    qapp.processEvents()
    # 窄面板下也保持左右对照布局，且已经选中的 diff 不能被重排弄丢。
    assert workspace.change_splitter.orientation() == Qt.Orientation.Horizontal
    assert workspace.diff.toPlainText() == original



def test_change_selection_survives_refresh(window, qapp):
    path = window.project / 'main.py'
    path.write_text('value = 1' + chr(10), encoding='utf-8')
    history = window.file_history
    history.make_snapshot([], 'start')
    history.track_edit('main.py')
    path.write_text('value = 42' + chr(10), encoding='utf-8')
    window.resize(1920, 900)
    workspace = window.file_workspace
    workspace.explorer_enabled = True
    workspace.set_open(True)
    workspace.show_changes()
    workspace.change_source.setCurrentIndex(0)
    wait_until(lambda: workspace.change_rows, timeout=GIT_WAIT_SECONDS)
    workspace.change_list.setCurrentRow(0)
    qapp.processEvents()
    assert '+value = 42' in workspace.diff.toPlainText()
    path.write_text('value = 43' + chr(10), encoding='utf-8')
    workspace.refresh()
    wait_until(lambda: '+value = 43' in workspace.diff.toPlainText(), timeout=GIT_WAIT_SECONDS)
    assert workspace.change_list.currentItem().text() == 'main.py'
    assert workspace.change_detail.currentWidget() is workspace.change_detail_body



def test_compact_change_row_click_shows_diff(window, qapp):
    path = window.project / 'main.py'
    path.write_text('value = 1\n', encoding='utf-8')
    history = window.file_history
    history.make_snapshot([], 'start')
    history.track_edit('main.py')
    path.write_text('value = 42\n', encoding='utf-8')
    window.resize(1000, 820)
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    workspace.change_source.setCurrentIndex(0)
    wait_until(lambda: workspace.change_rows, timeout=GIT_WAIT_SECONDS)
    assert workspace.change_detail.currentWidget() is workspace.change_detail_body
    QTest.mouseClick(workspace.change_list.viewport(), Qt.MouseButton.LeftButton)
    workspace.change_list.setCurrentRow(0)
    qapp.processEvents()
    assert workspace.pages.currentWidget() is workspace.changes_page
    assert '+value = 42' in workspace.diff.toPlainText()
    assert workspace.change_source.currentIndex() == 0



def test_worktree_empty_files_renames_deletions_and_binary_omissions(tmp_path):
    path = init_repo(tmp_path)
    git(tmp_path, 'mv', 'main.py', 'renamed.py')
    (tmp_path / 'empty.txt').touch()
    (tmp_path / 'image.bin').write_bytes(b'\0\1\2')
    rows, omitted, _ = working_tree_changes(tmp_path, threading.Event())
    assert omitted == 1
    by_name = {row[0]: row for row in rows}
    assert 'rename from main.py' in by_name['renamed.py'][3]
    assert by_name['empty.txt'][1:3] == (0, 0)
    assert not path.exists()


def test_diff_gutter_uses_source_line_numbers(window):
    editor = window.file_workspace.diff
    editor.set_patch('--- a/example.py\n+++ b/example.py\n@@ -2740,2 +2740,2 @@\n old\n-removed\n+added')
    assert editor.line_numbers == [None, None, None, 2740, 2741, 2741]


def test_theme_does_not_rehighlight_the_entire_large_preview(window, monkeypatch, qapp):
    path = window.project / 'large.py'
    path.write_text('\n'.join(f'value_{i} = {i}' for i in range(3000)), encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text')
    from codepulse.desktop.theme import desktop_theme as theme
    def forbidden():
        raise AssertionError('Theme changes must not rehighlight all 3000 code lines')
    monkeypatch.setattr(workspace.text.highlighter, 'rehighlight', forbidden)
    target = 'light' if theme.is_dark() else 'dark'
    window.apply_theme(target)
    assert workspace.text.firstVisibleBlock().userState() == int(theme.is_dark())
    workspace.text.verticalScrollBar().setValue(2000)
    qapp.processEvents()
    assert workspace.text.firstVisibleBlock().userState() == int(theme.is_dark())
