"""Regression tests for workspace explorer typography and Figure 1/3 changes layout."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontInfo

from test_desktop_workspace import qapp, window  # noqa: F401
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_workspace_widgets import WorkspaceCode, workbench_ui_font
from codepulse.font_catalog import BUNDLED_FAMILY, LATIN_FONT_FAMILY, UI_FONT_STACK


def test_workspace_tree_and_workbench_font_use_rounded_medium_grayscale_strategy(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    tree = workspace.workspace_page.tree
    title = workspace.workspace_page.project_title
    tree.ensurePolished()
    title.ensurePolished()

    for font in (tree.font(), title.font(), workbench_ui_font(12.5)):
        assert font.families()[0] == LATIN_FONT_FAMILY == UI_FONT_STACK[0]
        assert BUNDLED_FAMILY in font.families()
        assert int(font.weight()) == 500
        assert font.styleStrategy() & QFont.StyleStrategy.NoSubpixelAntialias
        assert QFontInfo(font).family() == LATIN_FONT_FAMILY


def test_workspace_file_tree_scales_once_across_ui_font_sizes(window, qapp):
    from dataclasses import replace
    from PySide6.QtWidgets import QStyleOptionViewItem
    from codepulse.desktop.theme import desktop_typography as typography

    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.pages.setCurrentWidget(workspace.workspace_page)
    qapp.processEvents()
    wp = workspace.workspace_page
    original = window.preferences
    heights = {}
    try:
        for ui_size in (13, 14, 16, 18, 14):
            window._apply_appearance(replace(original, ui_font_size=ui_size), fields={'ui_font_size'})
            workspace.apply_palette()
            qapp.processEvents()
            expected = typography.ui_px(13)
            assert wp.project_title.font().pixelSize() == expected
            assert wp.tree.font().pixelSize() == expected
            assert workspace.tree.font().pixelSize() == expected
            opt = QStyleOptionViewItem()
            opt.widget = wp.tree
            assert wp.tree.itemDelegate()._resolved_font(opt).pixelSize() == expected
            root_idx = wp.tree.rootIndex()
            if wp.file_model.rowCount(root_idx) > 0:
                heights[ui_size] = wp.tree.sizeHintForIndex(wp.file_model.index(0, 0, root_idx)).height()
        if {13, 14, 18}.issubset(heights):
            assert heights[13] <= heights[14] < heights[18]
            assert heights[14] == 30
        workspace.set_open(False)
        qapp.processEvents()
        window._apply_appearance(replace(original, ui_font_size=18), fields={'ui_font_size'})
        qapp.processEvents()
        window._apply_appearance(replace(original, ui_font_size=13), fields={'ui_font_size'})
        qapp.processEvents()
        workspace.set_open(True)
        workspace.pages.setCurrentWidget(wp)
        qapp.processEvents()
        assert wp.project_title.font().pixelSize() == typography.ui_px(13) == 12
        assert wp.tree.font().pixelSize() == typography.ui_px(13) == 12
        assert workspace.tree.font().pixelSize() == typography.ui_px(13) == 12
    finally:
        window._apply_appearance(original, fields={'ui_font_size'})
        workspace.apply_palette()
        qapp.processEvents()


def test_workspace_code_diff_bands_hide_markers_while_preserving_raw_patch():
    patch = (
        '--- a/src/demo.py\n'
        '+++ b/src/demo.py\n'
        '@@ -10,2 +10,2 @@\n'
        ' context = 1\n'
        '-old_val = 2\n'
        '+new_val = 3'
    )
    editor = WorkspaceCode()
    editor.set_diff_bands(True)
    editor.set_patch(patch)
    assert editor.toPlainText() == patch
    assert editor.line_numbers == [None, None, None, 10, 11, 11]
    doc = editor.document()
    assert not doc.findBlockByNumber(0).isVisible()
    assert not doc.findBlockByNumber(1).isVisible()
    assert not doc.findBlockByNumber(2).isVisible()
    assert doc.findBlockByNumber(3).text() == 'context = 1'
    assert doc.findBlockByNumber(4).text() == 'old_val = 2'
    assert doc.findBlockByNumber(5).text() == 'new_val = 3'
    removed_fill, removed_bar = editor.diff_row_band('old_val = 2', 4)
    added_fill, added_bar = editor.diff_row_band('new_val = 3', 5)
    assert removed_fill is not None and removed_bar is not None
    assert added_fill is not None and added_bar is not None
    assert editor.document().documentMargin() == 0.0
    assert editor.DIFF_CODE_LEFT_PAD > 0
    assert 4 in editor._inline_ranges and 5 in editor._inline_ranges

    original = theme.current()
    theme.set_theme(theme.LIGHT)
    try:
        pal = editor._band_palette()
        assert pal['added_bar'].name() == '#0ab778'
        assert pal['removed_bar'].name() == '#ef295e'
        assert pal['added_base'].name() == '#eefcf1'
        assert pal['added_emph'].name() == '#cff9d6'
        assert pal['removed_base'].name() == '#feeae6'
        assert pal['removed_emph'].name() == '#fad3cc'
        pure_add = WorkspaceCode()
        pure_add.set_diff_bands(True)
        pure_add.set_patch('--- /dev/null\n+++ b/pom.xml\n@@ -0,0 +1,2 @@\n+<project>\n+</project>')
        assert pure_add.diff_row_band('<project>', 3)[0].name() == '#cff9d6'
    finally:
        theme.set_theme(original)


def test_changes_page_matches_right_sidebar_layout_and_band_highlighter(window, qapp):
    workspace = window.file_workspace
    workspace.set_open(True)
    patch = (
        '--- a/src/codepulse/agent/__init__.py\n'
        '+++ b/src/codepulse/agent/__init__.py\n'
        '@@ -1,2 +1,2 @@\n'
        ' base = 0\n'
        '-def old_fn():\n'
        '+def new_fn(): return "ok"\n'
    )
    workspace.show_turn_changes([('src/codepulse/agent/__init__.py', 1, 1, patch)], title='本轮代码变更')
    qapp.processEvents()

    assert workspace.change_splitter.widget(0) is workspace.change_sidebar
    assert workspace.change_splitter.widget(1) is workspace.change_detail
    assert workspace.change_scope_bar.isVisible()
    assert workspace.change_commit_button.isVisible()
    assert not hasattr(workspace, 'change_attach_button')
    assert not hasattr(workspace, 'change_menu')
    assert workspace.change_filter_button.isVisible()
    assert not workspace.open_changed.isVisible()
    assert not workspace.review_changed.isVisible()
    assert not workspace.save_changes.isVisible()
    assert workspace.change_actions.isVisible()
    assert workspace.diff.isVisible()
    assert workspace.diff.font().pixelSize() == workspace.diff.DIFF_FONT_SIZE
    blk = workspace.diff.document().firstBlock()
    while blk.isValid() and not blk.isVisible():
        blk = blk.next()
    assert blk.isValid()
    expected_pad = workspace.diff.DIFF_ROW_PAD_TOP + workspace.diff.DIFF_ROW_PAD_BOTTOM
    assert workspace.diff.blockBoundingGeometry(blk).height() >= workspace.diff.fontMetrics().lineSpacing() + expected_pad - 1
    assert workspace._change_file_title.text() == '__init__.py'
    assert workspace._raw_change_dir == 'src/codepulse/agent'

    workspace._toggle_active_diff()
    qapp.processEvents()
    assert not workspace.diff.isVisible()
    assert workspace._change_collapsed_spacer.isVisible()
    assert workspace.change_actions.y() == 0

    # User-dragged splitter width and collapsed diff state must survive 1.8s poll refreshes.
    workspace.change_splitter.setSizes([180, 520])
    workspace.change_splitter.splitterMoved.emit(180, 1)
    qapp.processEvents()
    workspace._completed(('changes', workspace._tickets['changes'], (workspace.change_rows, 0), ''))
    workspace._place_change_list()
    qapp.processEvents()
    assert not workspace.diff.isVisible()
    assert workspace._change_collapsed_spacer.isVisible()
    assert abs(workspace.change_splitter.sizes()[0] - 180) <= 2

    workspace._toggle_active_diff()
    qapp.processEvents()
    assert workspace.diff.isVisible()
    assert not workspace._change_collapsed_spacer.isVisible()

    # Shrinking the splitter to minimum width must elide cleanly with no right-edge overlap.
    workspace.resize(700, 500)
    qapp.processEvents()
    workspace.change_splitter.setSizes([540, 160])
    qapp.processEvents()
    assert workspace.change_detail.width() <= 170
    assert workspace._change_file_stats.geometry().right() < workspace._change_file_chevron.geometry().left()
    assert workspace._change_file_chevron.geometry().right() <= workspace.change_actions.width()

    formats = workspace.diff.document().findBlockByNumber(5).layout().formats()
    colors = {fmt.format.foreground().color().name() for fmt in formats}
    if theme.is_dark():
        assert '#e6edf3' in colors
        assert '#87c4c9' in colors
        assert '#a3be6c' in colors
    else:
        assert '#1f2328' in colors

    # Narrow panel width (~434px like screenshot) keeps horizontal left-right layout.
    workspace.resize(434, 680)
    qapp.processEvents()
    assert workspace.change_splitter.orientation() == Qt.Orientation.Horizontal
    assert workspace.change_detail.currentWidget() is workspace.change_detail_body
    # Verify XML closing tags mid-line and XML comments are syntax-highlighted too.
    xml_patch = '--- a/pom.xml\n+++ b/pom.xml\n@@ -0,0 +1,2 @@\n+<?xml version="1.0"?>\n+parent</artifactId>\n'
    workspace.show_turn_changes([('pom.xml', 2, 0, xml_patch)], title='xml')
    qapp.processEvents()
    assert workspace.diff.document().findBlockByNumber(3).layout().formats()
    assert workspace.diff.document().findBlockByNumber(4).layout().formats()
    workspace.show_turn_changes([], title='本轮代码变更')
    qapp.processEvents()
    assert workspace.change_detail.currentWidget() is workspace.change_prompt
    assert workspace.change_prompt.title_label.text() == '暂无文件变更'
    assert workspace.change_prompt.title_label.width() >= 180


def test_commit_button_opens_compact_commit_dialog_not_git_window(window, qapp):
    from codepulse.desktop.workspace.desktop_commit_dialog import CommitDialog, auto_commit_message

    assert auto_commit_message([('src/app.py', 3, 0, '+x=1')]) == 'Add app.py'
    assert auto_commit_message([
        ('a.py', 1, 1, ''),
        ('b.py', 2, 0, ''),
        ('c.py', 1, 0, ''),
    ]) == 'Update a.py, b.py and 1 more files'

    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_turn_changes([('src/app.py', 3, 1, '+x=1\n-x=0\n')], title='本轮代码变更')
    qapp.processEvents()

    assert workspace.change_commit_button.primary_button.text() == '提交'
    workspace.change_commit_button.click()
    qapp.processEvents()

    dialog = getattr(workspace, '_commit_dialog', None)
    assert isinstance(dialog, CommitDialog)
    assert dialog.isVisible()
    assert dialog.include_unstaged.isChecked()
    assert dialog.message.placeholderText() == '描述您的更改，或留空以自动生成'
    assert not hasattr(workspace, 'open_git')
    dialog.reject()


def test_commit_dropdown_menu_amend_and_push_end_to_end(window, qapp, tmp_path):
    import subprocess
    from test_desktop_workspace import wait_until
    from codepulse.desktop.workspace.desktop_commit_dialog import CommitDialog
    from codepulse.glass.controls import popup_open

    remote = tmp_path / 'remote.git'
    subprocess.run(['git', 'init', '--bare', '--initial-branch=main', str(remote)], check=True)
    repo = window.project
    subprocess.run(['git', '-C', str(repo), 'init', '--initial-branch=main'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test User'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'test@example.com'], check=True)
    subprocess.run(['git', '-C', str(repo), 'remote', 'add', 'origin', str(remote)], check=True)

    target = repo / 'app.py'
    target.write_text('print("v1")\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', 'app.py'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'initial commit'], check=True)

    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    workspace.change_commit_button.dropdown_button.click()
    wait_until(
        lambda: popup_open(getattr(workspace, 'commit_menu_popup', None))
        and workspace._commit_menu_state is not None
        and workspace.commit_menu_popup.rows[0].isEnabled(),
        timeout=6,
    )
    menu = workspace.commit_menu_popup
    amend_row, push_row = menu.rows
    assert amend_row.text() == '追加提交'
    assert amend_row.isEnabled()
    assert push_row.text() == '推送'
    assert push_row.isEnabled()
    assert 'origin' in push_row._subtitle

    # Trigger amend flow and verify real git commit --amend updates HEAD without adding a second commit.
    target.write_text('print("v2")\n', encoding='utf-8')
    amend_row.click()
    wait_until(lambda: isinstance(getattr(workspace, '_commit_dialog', None), CommitDialog) and workspace._commit_dialog.isVisible())
    dialog = workspace._commit_dialog
    wait_until(lambda: dialog.message.toPlainText() == 'initial commit', timeout=6)
    assert dialog.title_label.text() == '追加提交'
    dialog.message.setPlainText('amended commit')
    dialog.submit_button.click()
    wait_until(lambda: not dialog.isVisible(), timeout=6)

    log_count = subprocess.run(['git', '-C', str(repo), 'rev-list', '--count', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
    head_msg = subprocess.run(['git', '-C', str(repo), 'log', '-1', '--pretty=%s'], check=True, capture_output=True, text=True).stdout.strip()
    assert log_count == '1'
    assert head_msg == 'amended commit'
    assert 'v2' in target.read_text(encoding='utf-8')

    # Open dropdown again and trigger real git push to bare remote.
    workspace.change_commit_button.dropdown_button.click()
    wait_until(lambda: popup_open(getattr(workspace, 'commit_menu_popup', None)) and workspace.commit_menu_popup.rows[1].isEnabled(), timeout=6)
    workspace.commit_menu_popup.rows[1].click()
    wait_until(
        lambda: not workspace._pushing
        and isinstance(workspace._commit_menu_state, dict)
        and workspace._commit_menu_state.get('upstream') == 'origin/main',
        timeout=8,
    )

    remote_msg = subprocess.run(['git', '-C', str(remote), 'log', '-1', '--pretty=%s'], check=True, capture_output=True, text=True).stdout.strip()
    assert remote_msg == 'amended commit'

    # After pushing, dropdown shows "没有可推送的提交" and disables push.
    workspace.change_commit_button.dropdown_button.click()
    wait_until(lambda: popup_open(getattr(workspace, 'commit_menu_popup', None)), timeout=6)
    menu = workspace.commit_menu_popup
    assert menu.rows[0].isEnabled()
    assert not menu.rows[1].isEnabled()
    assert menu.rows[1]._subtitle == '没有可推送的提交'
    menu.close()


def test_change_scope_switcher_and_overflow_menu_end_to_end(window, qapp, monkeypatch):
    import subprocess
    from PySide6.QtWidgets import QApplication
    from test_desktop_workspace import wait_until
    from codepulse.glass.controls import popup_open

    repo = window.project
    subprocess.run(['git', '-C', str(repo), 'init', '--initial-branch=main'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test User'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'test@example.com'], check=True)
    tracked = repo / 'tracked.py'
    tracked.write_text('x = 1\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', 'tracked.py'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'init'], check=True)

    # Modify tracked file outside session checkpoints + create an untracked file.
    tracked.write_text('x = 2\ny = 3\n', encoding='utf-8')
    extra = repo / 'extra.txt'
    extra.write_text('hello\n', encoding='utf-8')

    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    wait_until(lambda: not workspace._pending('changes') and not workspace._pending('commit_menu'), timeout=6)

    # Segmented scope bar gives instant 1-click switching between 本会话 and 未提交.
    git_btn = workspace.change_scope_bar.buttons['git']
    assert workspace.change_scope_bar.buttons['session'].isChecked()
    assert git_btn.isEnabled()
    git_btn.click()

    wait_until(lambda: workspace._change_scope == 'git' and not workspace._pending('changes'), timeout=6)
    assert workspace._change_scope == 'git'
    assert git_btn.isChecked()
    names = [row[0] for row in workspace.change_rows]
    assert {'extra.txt', 'tracked.py'}.issubset(names), (names, workspace.changes_caption.text())
    assert workspace._change_files_pill.isVisible()
    assert f'{len(workspace.change_rows)} 文件' == workspace._change_files_pill.text()

    # Select tracked.py and check per-file context menu.
    tracked_row = names.index('tracked.py')
    workspace.change_list.setCurrentRow(tracked_row)
    qapp.processEvents()

    # Right-click context menu on the change list provides per-file actions.
    item = workspace.change_list.item(tracked_row)
    pos = workspace.change_list.visualItemRect(item).center()
    workspace._change_list_context_menu(pos)
    wait_until(lambda: popup_open(getattr(workspace, 'change_context_menu_popup', None)), timeout=4)
    ctx_menu = workspace.change_context_menu_popup
    assert [r.text() for r in ctx_menu.rows] == [
        '打开文件',
        '在文件树中定位',
        '复制文件路径',
        '复制文件补丁',
        '撤销此文件更改…',
    ]
    ctx_menu.rows[2].click()
    assert QApplication.clipboard().text() == 'tracked.py'
    workspace.copy_selected_change_patch(tracked_row)
    assert '+x = 2' in QApplication.clipboard().text()

    # Filter button toggles checkable state cleanly.
    workspace.change_filter_button.click()
    assert workspace._change_filter_wrap.isVisible()
    assert workspace.change_filter_button.isChecked()
    workspace.change_filter_button.click()
    assert not workspace._change_filter_wrap.isVisible()
    assert not workspace.change_filter_button.isChecked()

    # Discard tracked.py change restores it to HEAD.
    monkeypatch.setattr(window, '_confirm', lambda *_args: True)
    workspace.discard_selected_change()
    wait_until(lambda: 'tracked.py' not in [row[0] for row in workspace.change_rows], timeout=6)
    assert tracked.read_text(encoding='utf-8') == 'x = 1\n'
    assert 'extra.txt' in [row[0] for row in workspace.change_rows]


def test_format_diff_stats_find_git_root_and_empty_untracked(tmp_path, monkeypatch):
    import subprocess
    import threading
    from codepulse.desktop.workspace.desktop_diff import format_diff_stats
    from codepulse.desktop.workspace.desktop_workspace_data import find_git_root, git_uncommitted_changes

    assert format_diff_stats(1212, 0) == '+1212'
    assert format_diff_stats(1212, 0, file_count=22) == '22 个文件  +1212'
    assert format_diff_stats(4, 2) == '+4 -2'
    assert format_diff_stats(0, 5, file_count=1) == '1 个文件  -5'
    assert format_diff_stats(0, 0, file_count=3) == '3 个文件'
    assert format_diff_stats(0, 0) == ''

    outside = tmp_path / 'plain'
    outside.mkdir()
    assert find_git_root(outside) is None

    repo = tmp_path / 'monorepo'
    sub = repo / 'packages' / 'app'
    sub.mkdir(parents=True)
    subprocess.run(['git', '-C', str(repo), 'init', '--initial-branch=main'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test User'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'test@example.com'], check=True)
    base_file = sub / 'main.py'
    base_file.write_text('a = 1\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'init'], check=True)

    assert find_git_root(sub) == repo.resolve()
    (sub / 'empty.py').write_text('', encoding='utf-8')
    base_file.write_text('a = 1\nb = 2\n', encoding='utf-8')

    rows, omitted = git_uncommitted_changes(sub, threading.Event())
    by_name = {name: (added, removed, patch) for name, added, removed, patch in rows}
    assert omitted == 0
    assert by_name['main.py'][:2] == (1, 0)
    assert by_name['empty.py'][:2] == (0, 0)
    assert '+++ b/empty.py' in by_name['empty.py'][2]

    from codepulse.git_runtime import GitRepository

    calls = []
    original_call = GitRepository.call

    async def record_call(service, root, command, *args, **kwargs):
        calls.append(command)
        return await original_call(service, root, command, *args, **kwargs)

    monkeypatch.setattr(GitRepository, 'call', record_call)
    combined, skipped, menu = git_uncommitted_changes(sub, threading.Event(), include_menu=True)
    assert (combined, skipped) == (rows, omitted)
    assert menu['branch'] == 'main' and menu['can_amend'] and menu['root'] == str(sub.resolve())
    assert calls == ['rev-parse', 'status', 'diff', 'remote']
    base_file.write_text('a = 1\n', encoding='utf-8')
    calls.clear()
    untracked, _ = git_uncommitted_changes(sub, threading.Event())
    assert [row[0] for row in untracked] == ['empty.py']
    assert calls == ['rev-parse', 'status']
    calls.clear()
    cancelled = threading.Event()
    cancelled.set()
    assert git_uncommitted_changes(sub, cancelled) == ([], 0)
    assert not calls


def test_scope_pipeline_cache_selection_and_git_mutation_invalidation(window, qapp, monkeypatch):
    import subprocess
    from test_desktop_workspace import wait_until

    repo = window.project
    subprocess.run(['git', '-C', str(repo), 'init', '--initial-branch=main'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test User'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'test@example.com'], check=True)
    alpha = repo / 'alpha.py'
    beta = repo / 'beta.py'
    alpha.write_text('a = 1\n', encoding='utf-8')
    beta.write_text('b = 1\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'init'], check=True)

    alpha.write_text('a = 1\n' + ''.join(f'x{i} = {i}\n' for i in range(12)), encoding='utf-8')
    beta.write_text('b = 1\nb = 2\n', encoding='utf-8')

    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    wait_until(lambda: not workspace._pending('changes') and not workspace._pending('commit_menu'), timeout=6)

    # Additions-only totals omit noisy -0, and commit_menu enriches git scope tooltip with branch.
    workspace.change_scope_bar.buttons['git'].click()
    wait_until(lambda: workspace._change_scope == 'git' and not workspace._pending('changes'), timeout=6)
    assert workspace._change_files_pill.text() == '2 文件'
    assert workspace.change_totals.text() == '+13'
    assert '-0' not in workspace.change_totals.text()
    assert 'main' in workspace.change_scope_bar.buttons['git'].toolTip()

    submitted = []
    submit = workspace._submit

    def record_submit(kind, fn):
        submitted.append(kind)
        return submit(kind, fn)

    monkeypatch.setattr(workspace, '_submit', record_submit)
    workspace.refresh()
    wait_until(lambda: not workspace._pending('changes'), timeout=6)
    assert submitted.count('changes') == 1 and 'commit_menu' not in submitted
    assert workspace._commit_menu_state['branch'] == 'main'
    assert workspace._commit_menu_state['can_amend']

    # Selecting beta.py in git scope must be restored after round-tripping through turn scope.
    beta_idx = [r[0] for r in workspace.change_rows].index('beta.py')
    workspace.change_list.setCurrentRow(beta_idx)
    qapp.processEvents()
    assert workspace._scope_selection['git'] == 'beta.py'

    workspace.show_turn_changes([('turn_only.py', 4, 1, '--- a/turn_only.py\n+++ b/turn_only.py\n@@ -1 +1,4 @@\n')], title='本轮变更')
    qapp.processEvents()
    assert workspace._change_scope == 'turn'
    assert workspace.change_totals.text() == '+4 -1'
    assert workspace.change_scope_bar.buttons['turn'].isVisible()

    # Switching back to git scope uses cached snapshot immediately without clearing to empty prompt.
    workspace.change_scope_bar.buttons['git'].click()
    qapp.processEvents()
    assert workspace._change_scope == 'git'
    assert workspace.change_list.currentItem().text() == 'beta.py'
    wait_until(lambda: not workspace._pending('changes'), timeout=6)

    # Stale async payload from another scope ticket must be ignored.
    stale_ticket = workspace._tickets['changes']
    workspace._change_ticket_scopes[stale_ticket - 1] = 'git'
    workspace._completed(('changes', stale_ticket - 1, None, ''))
    assert stale_ticket - 1 not in workspace._change_ticket_scopes
    workspace._change_ticket_scopes[stale_ticket] = 'session'
    workspace._completed(('changes', stale_ticket, ([('stale.py', 9, 9, '')], 0), ''))
    assert [r[0] for r in workspace.change_rows] == ['alpha.py', 'beta.py']

    # Commit + on_git_mutated invalidates stale git scope cache and refreshes to clean state.
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'second'], check=True)
    workspace.on_git_mutated(refresh_changes=True)
    assert 'git' not in workspace._scope_cache
    wait_until(lambda: not workspace._pending('changes') and len(workspace.change_rows) == 0, timeout=6)
    assert not workspace.change_filter_button.isEnabled()


def test_changes_sidebar_single_line_rows_and_filter_empty(window, qapp):
    from codepulse.desktop.workspace.desktop_workspace_widgets import WorkbenchChangeDelegate

    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_turn_changes(
        [
            ('pom.xml', 89, 0, '--- /dev/null\n+++ b/pom.xml\n@@ -0,0 +1 @@\n+<project/>\n'),
            ('src/main/java/com/library/model/Book.java', 42, 3, '--- a/Book.java\n+++ b/Book.java\n@@ -1 +1 @@\n-a\n+b\n'),
        ],
        title='本轮变更',
    )
    qapp.processEvents()

    # Sidebar blends into the canvas surface without a gray slab or redundant count banner.
    assert '#workspaceChangeSidebar { border:0; background:transparent; }' in workspace.styleSheet()
    assert not hasattr(workspace, '_change_sidebar_title')
    assert not hasattr(workspace, '_change_count_badge')

    delegate = workspace.change_list.itemDelegate()
    assert isinstance(delegate, WorkbenchChangeDelegate)
    root = workspace.change_list.visualItemRect(workspace.change_list.item(0))
    nested = workspace.change_list.visualItemRect(workspace.change_list.item(1))
    assert root.height() == nested.height() == 29
    assert nested.top() == root.bottom() + 1
    assert workspace.change_actions.height() == 34

    # Filtering with no matching files displays the inline empty hint and hides it on clear.
    workspace.change_filter_button.click()
    workspace.change_filter.setText('nonexistent_xyz_file')
    qapp.processEvents()
    assert workspace._change_filter_empty.isVisible()
    workspace.change_filter.setText('Book')
    qapp.processEvents()
    assert not workspace._change_filter_empty.isVisible()
    workspace.change_filter_button.click()
    qapp.processEvents()
    assert not workspace._change_filter_wrap.isVisible()
    assert not workspace._change_filter_empty.isVisible()


def test_non_git_hides_unusable_scope_and_commit_dropdown_and_diff_has_no_dark_hairlines(window, qapp):
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    qapp.processEvents()

    # Non-Git project must not show a dead disabled 未提交 segment or dead commit dropdown chevron.
    assert not workspace.change_scope_bar.buttons['git'].isVisible()
    assert not workspace.change_scope_bar._segmented
    assert not workspace.change_commit_button.dropdown_button.isVisible()
    assert workspace.change_commit_button.primary_button._full_pill

    # When 2+ scopes are shown (e.g. turn snapshot), inner segment buttons stay centered with equal top/bottom insets.
    patch = '--- /dev/null\n+++ b/index.html\n@@ -0,0 +1,4 @@\n+<html>\n+<body>\n+<p>hello</p>\n+</body>\n'
    workspace.show_turn_changes([('index.html', 4, 0, patch)], title='本轮变更')
    qapp.processEvents()
    assert workspace.change_scope_bar._segmented
    bar = workspace.change_scope_bar
    session_geo = bar.buttons['session'].geometry()
    assert session_geo.top() == bar.height() - session_geo.bottom() - 1 == 3

    # Dark diff bands must paint seamlessly with no dark horizontal hairline stripes between consecutive added rows.
    original = theme.current()
    theme.set_theme(theme.DARK)
    workspace.apply_palette()
    qapp.processEvents()
    try:
        img = workspace.diff.viewport().grab().toImage()
        expected = workspace.diff._band_palette()['added_emph'].getRgb()[:3]
        # Sample near the right side of the first 3 added rows where there is no code text.
        sample_x = max(10, img.width() - 16)
        b0 = workspace.diff.document().findBlockByNumber(3)
        b2 = workspace.diff.document().findBlockByNumber(5)
        y_start = round(workspace.diff.blockBoundingGeometry(b0).translated(workspace.diff.contentOffset()).top()) + 2
        y_end = round(workspace.diff.blockBoundingGeometry(b2).translated(workspace.diff.contentOffset()).bottom()) - 2
        row_colors = {img.pixelColor(sample_x, y).getRgb()[:3] for y in range(y_start, y_end)}
        assert row_colors == {expected}
    finally:
        theme.set_theme(original)
        workspace.apply_palette()


def test_changes_page_engages_and_releases_live_resize_cleanly(window, qapp):
    workspace = window.file_workspace
    workspace.set_open(True)
    patch = '--- /dev/null\n+++ b/demo.py\n@@ -0,0 +1,2 @@\n+x = 1\n+y = 2\n'
    workspace.show_turn_changes([('demo.py', 2, 0, patch)], title='本轮变更')
    qapp.processEvents()

    assert workspace.begin_live_resize() is True
    assert workspace._live_resizing is True
    assert workspace.diff._live_resize is True

    workspace.end_live_resize()
    assert workspace._live_resizing is False
    assert workspace.diff._live_resize is False


def test_change_splitter_has_no_gap_between_divider_and_accordion_header(window, qapp):
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtCore import QEvent

    workspace = window.file_workspace
    workspace.set_open(True)
    patch = '--- /dev/null\n+++ b/list.html\n@@ -0,0 +1,2 @@\n+<div>ok</div>\n'
    workspace.show_turn_changes([('src/main/resources/templates/books/list.html', 1, 0, patch)], title='本轮变更')
    qapp.processEvents()

    assert workspace.change_splitter.handleWidth() == 0
    assert workspace.change_detail.x() == workspace.change_sidebar.x() + workspace.change_sidebar.width()
    grip = workspace.change_splitter._grip
    assert grip.isVisible()

    # Hovering the accordion header must paint flush against the vertical divider with no blank gap
    # for both the hover background and the bottom hairline.
    original = theme.current()
    theme.set_theme(theme.LIGHT)
    workspace.apply_palette()
    workspace.change_actions._hovered = True
    workspace.change_actions.update()
    qapp.processEvents()
    try:
        img = workspace.change_data.grab().toImage()
        dpr = workspace.change_data.devicePixelRatioF() or 1.0
        seam_px = round(workspace.change_detail.x() * dpr)
        canvas_rgb = theme.token_color('canvas').getRgb()[:3]
        # Sample across the seam at middle height (hover fill) and bottom hairline row.
        mid_y = round(workspace.change_actions.height() * 0.5 * dpr)
        bottom_y = round((workspace.change_actions.height() - 1) * dpr)
        for y in (mid_y, bottom_y):
            row_rgbs = [img.pixelColor(x, y).getRgb()[:3] for x in range(max(0, seam_px - 2), seam_px + 4)]
            # Once past the divider (on the detail side), there must be zero canvas-white pixels.
            assert canvas_rgb not in row_rgbs[2:], (y, seam_px, row_rgbs)

        # Dragging the overlay grip moves the splitter cleanly.
        before_w = workspace.change_sidebar.width()
        center = grip.rect().center()
        global_start = grip.mapToGlobal(center)
        press = QMouseEvent(QEvent.Type.MouseButtonPress, center, global_start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        move = QMouseEvent(QEvent.Type.MouseMove, center + QPoint(30, 0), global_start + QPoint(30, 0), Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        release = QMouseEvent(QEvent.Type.MouseButtonRelease, center + QPoint(30, 0), global_start + QPoint(30, 0), Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
        grip.mousePressEvent(press)
        grip.mouseMoveEvent(move)
        grip.mouseReleaseEvent(release)
        qapp.processEvents()
        assert workspace.change_sidebar.width() > before_w
    finally:
        workspace.change_actions._hovered = False
        theme.set_theme(original)
        workspace.apply_palette()


def test_change_splitter_grip_stays_aligned_after_resize_and_set_sizes(window, qapp):
    workspace = window.file_workspace
    workspace.set_open(True)
    patch = '--- /dev/null\n+++ b/index.html\n@@ -0,0 +1,2 @@\n+<div>ok</div>\n'
    workspace.show_turn_changes([('525639196/spaces/55/index.html', 2, 0, patch)], title='本轮变更')
    qapp.processEvents()

    splitter = workspace.change_splitter
    grip = splitter._grip
    assert workspace.change_sidebar in splitter._watched_panes
    assert workspace.change_detail in splitter._watched_panes

    # Resizing the window and calling setSizes programmatically must keep the overlay grip
    # locked to change_detail.x() instead of leaving a stray vertical line over the file list.
    window.resize(1200, 800)
    qapp.processEvents()
    assert grip.x() + grip._seam_offset == workspace.change_detail.x()

    window.resize(840, 800)
    qapp.processEvents()
    assert grip.x() + grip._seam_offset == workspace.change_detail.x()

    splitter.setSizes([180, max(160, splitter.width() - 180)])
    qapp.processEvents()
    assert grip.x() + grip._seam_offset == workspace.change_detail.x()

    # With handleWidth() == 0, the fallback QSplitterHandle must not paint a second line.
    handle = splitter.handle(1)
    assert handle is not None
    handle_img = handle.grab().toImage()
    assert all(
        handle_img.pixelColor(x, handle_img.height() // 2).alpha() == 0
        for x in range(handle_img.width())
    ) or handle.width() == 0


def test_filter_capsule_keeps_crisp_pill_proportions_and_clear_button(window, qapp):
    """变更筛选胶囊锁定紧凑字号与饱满胶囊留白，即使调大聊天字号也不撑爆高度，且自带清晰清除钮。"""
    from dataclasses import replace

    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_turn_changes([('alpha.py', 2, 0, '--- /dev/null\n+++ b/alpha.py\n@@ -0,0 +1,2 @@\n+a = 1\n+b = 2\n')], title='本轮变更')
    qapp.processEvents()

    orig_prefs = window.preferences
    orig_theme = theme.current()
    try:
        window._apply_settings(replace(orig_prefs, chat_font_size=20), changed_fields={'chat_font_size'})
        workspace.change_filter_button.click()
        qapp.processEvents()

        box = workspace._change_filter_box
        edit = workspace.change_filter
        assert box.isVisible()
        assert workspace._change_filter_wrap.height() == workspace.change_actions.height() == 34
        assert box.height() == 30
        assert edit.font().pixelSize() == 12
        assert box.height() - edit.fontMetrics().height() >= 10

        # 输入内容时出现矢量清除钮，点击后清空并保留焦点
        assert not box.clear_button.isVisible()
        edit.setText('alpha')
        qapp.processEvents()
        assert box.clear_button.isVisible()
        box.clear_button.click()
        qapp.processEvents()
        assert edit.text() == ''
        assert not box.clear_button.isVisible()

        # 深浅主题下胶囊外四角均为透明（由矢量 paint_surface 绘制纯正胶囊轮廓）
        for mode in (theme.DARK, theme.LIGHT):
            theme.set_theme(mode)
            workspace.apply_palette()
            qapp.processEvents()
            img = box.grab().toImage()
            assert img.pixelColor(0, 0).alpha() == 0
            assert img.pixelColor(img.width() - 1, 0).alpha() == 0
    finally:
        if workspace._change_filter_wrap.isVisible():
            workspace.change_filter_button.click()
        window._apply_settings(orig_prefs, changed_fields={'chat_font_size'})
        theme.set_theme(orig_theme)
        workspace.apply_palette()

