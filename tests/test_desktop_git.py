"""Click through the actual Git controls against real temporary repositories."""
import os
from dataclasses import replace
from pathlib import Path
import subprocess

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QPushButton

from codepulse.desktop.workspace.desktop_git_controls import GitControls
from test_desktop_workspace import qapp, window, wait_until


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def wait_git(panel):
    wait_until(lambda: not panel.busy, timeout=40)


def test_changes_page_real_stage_review_unstage_commit(window, tmp_path):
    root = window.project
    git(root, 'init', '--initial-branch=main')
    git(root, 'config', 'user.name', 'Desktop Test')
    git(root, 'config', 'user.email', 'desktop@example.invalid')
    git(root, 'config', 'commit.gpgsign', 'false')
    path = root / '桌面.txt'
    path.write_text('actual content\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.sync_context()
    workspace.show_changes()
    panel = workspace.git_controls
    wait_until(lambda: bool(panel.state) and not panel.busy, timeout=40)
    assert panel.isVisible()
    assert not panel.commit.isEnabled()

    QTest.mouseClick(file_row(panel, path.name).action, Qt.MouseButton.LeftButton)
    wait_git(panel)
    assert panel.state['staged_count'] == 1
    assert git(root, 'diff', '--cached', '--name-only').stdout.decode('utf-8').strip()
    QTest.mouseClick(file_row(panel, path.name, True).preview, Qt.MouseButton.LeftButton)
    wait_git(panel)
    assert '+actual content' in workspace.diff.toPlainText()
    assert '暂存区' in workspace.git_diff_title.text()
    QTest.mouseClick(file_row(panel, path.name, True).action, Qt.MouseButton.LeftButton)
    wait_git(panel)
    assert panel.state['staged_count'] == 0 and path.exists()
    QTest.mouseClick(file_row(panel, path.name).action, Qt.MouseButton.LeftButton)
    wait_git(panel)
    panel.message.setPlainText('real desktop commit')
    assert panel.commit.isEnabled()
    QTest.mouseClick(panel.commit, Qt.MouseButton.LeftButton)
    wait_git(panel)
    assert panel.state['staged_count'] == 0
    assert git(root, 'log', '-1', '--format=%s').stdout.strip() == b'real desktop commit'
    assert not panel.message.toPlainText()
    assert not workspace._git_selected_path
    assert workspace.git_diff_title.isHidden()
    workspace.change_source.setCurrentIndex(0)
    assert panel.isHidden()


def test_git_panel_initialization_and_errors(qapp, tmp_path, monkeypatch):
    from types import SimpleNamespace
    clock = [100]
    monkeypatch.setattr('codepulse.desktop.workspace.desktop_git_controls.time', SimpleNamespace(monotonic=lambda: clock[0]))
    panel = GitControls()
    panel.resize(650, 400)
    panel.show()
    panel.set_root(tmp_path)
    clock[0] = 200  # Simulate a slow refresh; it must not trigger an endless poll loop.
    wait_git(panel)
    assert panel._last_refresh == 200
    panel.refresh()
    assert not panel.busy
    assert panel.initialize.isVisible()
    assert panel.more.isEnabled()
    session_requests = []
    panel.session_requested.connect(lambda: session_requests.append(True))
    click_menu(panel, panel.more, '查看本会话变更')
    assert session_requests == [True]
    # 初始化要先在确认框里点一下：直接点面板上的按钮不应该改动目录。
    click_dialog_button(panel, 'formOutline')
    QTest.mouseClick(panel.initialize, Qt.MouseButton.LeftButton)
    wait_git(panel)
    assert not (tmp_path / '.git').exists()
    click_dialog_button(panel, 'formPrimary')
    QTest.mouseClick(panel.initialize, Qt.MouseButton.LeftButton)
    wait_git(panel)
    assert (tmp_path / '.git').is_dir()
    assert panel.state['branch'] == 'main'
    assert panel.empty_state.isHidden() and panel.scroll.isVisible()
    panel.perform('git_switch', {'name': 'missing-branch'})
    wait_git(panel)
    assert panel.result.toPlainText().startswith('失败：')
    assert panel.state['branch'] == 'main'
    panel.close()


def test_branch_and_remote_buttons_use_real_git(qapp, tmp_path, monkeypatch):
    root = tmp_path / 'source'
    root.mkdir()
    git(root, 'init', '--initial-branch=main')
    git(root, 'config', 'user.name', 'Desktop Test')
    git(root, 'config', 'user.email', 'desktop@example.invalid')
    git(root, 'config', 'commit.gpgsign', 'false')
    (root / 'file.txt').write_text('initial\n', encoding='utf-8')
    git(root, 'add', 'file.txt')
    git(root, 'commit', '-m', 'initial')
    remote = tmp_path / 'remote.git'
    git(tmp_path, 'init', '--bare', '--initial-branch=main', str(remote))
    panel = GitControls()
    panel.resize(650, 400)
    panel.show()
    panel.set_root(root)
    wait_git(panel)
    answers = iter([('feature/ui', True), ('origin', True), (str(remote), True)])
    monkeypatch.setattr('codepulse.desktop.workspace.desktop_git_controls.QInputDialog.getText', lambda *_a, **_kw: next(answers))
    click_menu(panel, panel.more, '新建分支…')
    wait_git(panel)
    click_menu(panel, panel.branch, 'feature/ui')
    wait_git(panel)
    assert panel.state['branch'] == 'feature/ui'
    click_menu(panel, panel.sync, '添加远端…')
    wait_git(panel)
    assert panel.remote_name == 'origin'
    click_menu(panel, panel.sync, '推送当前分支')
    wait_git(panel)
    assert git(remote, 'rev-parse', 'refs/heads/feature/ui').stdout.strip() == panel.state['head'].encode()
    clone = tmp_path / 'other'
    git(tmp_path, 'clone', '--branch=feature/ui', str(remote), str(clone))
    git(clone, 'config', 'user.name', 'Other Test')
    git(clone, 'config', 'user.email', 'other@example.invalid')
    git(clone, 'config', 'commit.gpgsign', 'false')
    (clone / 'file.txt').write_text('from remote\n', encoding='utf-8')
    git(clone, 'add', 'file.txt')
    git(clone, 'commit', '-m', 'remote update')
    git(clone, 'push')
    click_menu(panel, panel.sync, '获取远端更新')
    wait_git(panel)
    assert panel.state['behind'] == 1
    click_menu(panel, panel.sync, '拉取（仅快进）')
    wait_git(panel)
    assert (root / 'file.txt').read_text(encoding='utf-8') == 'from remote\n'
    assert panel.state['behind'] == 0
    panel.close()


def file_row(panel, path, staged=False):
    return next(item for item in panel.file_rows if item.row['path'] == path and item.staged == staged)


def click_menu(panel, anchor, title):
    QTest.mouseClick(anchor, Qt.MouseButton.LeftButton)
    button = next(row for row in panel.popup.rows if row.text() == title)
    assert button.isEnabled()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


def click_dialog_button(panel, object_name):
    """把模态窗换成"点它自己的按钮"，这样确认逻辑走的是真实那条路。"""
    def run(dialog):
        next(child for child in dialog.findChildren(QPushButton)
             if child.objectName() == object_name).click()

    panel.exec_dialog = run


def test_integrated_source_control_themes_and_partial_staging(window, qapp):
    root = window.project / 'CodePulse'
    root.mkdir()
    window.project = root
    git(root, 'init', '--initial-branch=main')
    git(root, 'config', 'user.name', 'Desktop Test')
    git(root, 'config', 'user.email', 'desktop@example.invalid')
    git(root, 'config', 'commit.gpgsign', 'false')
    (root / '.git/info/exclude').write_text('desktop.ini\n.codepulse/\nuser-config.yaml\n', encoding='utf-8')
    (root / 'src').mkdir(exist_ok=True)
    auth = root / 'src/auth.py'
    auth.write_text('def authenticate(user):\n    return False\n', encoding='utf-8')
    settings = root / 'src/settings.py'
    settings.write_text('TIMEOUT = 10\n', encoding='utf-8')
    git(root, 'add', 'src')
    git(root, 'commit', '-m', 'initial')
    auth.write_text('def authenticate(user):\n    return user.is_active\n', encoding='utf-8')
    git(root, 'add', 'src/auth.py')
    auth.write_text('def authenticate(user):\n    return user.is_active and user.verified\n', encoding='utf-8')
    settings.write_text('TIMEOUT = 30\n', encoding='utf-8')
    (root / 'README.md').write_text('# CodePulse\n\n一个连接工具与工作空间的 AI 助手。\n', encoding='utf-8')
    window.resize(1600, 920)
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.sync_context()
    workspace.show_changes()
    panel = workspace.git_controls
    wait_until(lambda: bool(panel.state) and not panel.busy, timeout=40)
    workspace.change_splitter.setSizes([270, 0, 500])
    assert file_row(panel, 'src/auth.py', True)
    assert file_row(panel, 'src/auth.py', False)
    QTest.mouseClick(file_row(panel, 'src/auth.py', True).preview, Qt.MouseButton.LeftButton)
    wait_git(panel)
    assert '+    return user.is_active' in workspace.diff.toPlainText()
    assert 'verified' not in workspace.diff.toPlainText()
    panel.message.setPlainText('完善用户认证与工作区配置')
    proof = os.environ.get('CODEPULSE_GIT_PROOF_DIR')
    for name in ('light', 'dark'):
        window._preview_appearance(replace(window.preferences, theme=name), {'theme'})
        qapp.processEvents()
        from codepulse.desktop.theme import desktop_theme
        assert desktop_theme.current() == name
        assert workspace.open_changed.isEnabled()
        assert panel.width() >= 200
        assert panel.message.width() > 100
        assert file_row(panel, 'src/auth.py', True).preview.width() > 60
        if proof:
            target = Path(proof).resolve()
            target.mkdir(parents=True, exist_ok=True)
            window.grab().save(str(target / ('source-control-'+name+'.png')))
    workspace.toggle_expanded()
    qapp.processEvents()
    workspace.change_splitter.setSizes([300, 0, 1000])
    if proof:
        window.grab().save(str(Path(proof).resolve() / 'source-control-workbench.png'))
    workspace.toggle_expanded()
    qapp.processEvents()
    QTest.mouseClick(file_row(panel, 'README.md').preview, Qt.MouseButton.LeftButton)
    wait_git(panel)
    assert '+# CodePulse' in workspace.diff.toPlainText()
    window.resize(1000, 820)
    qapp.processEvents()
    assert workspace.change_splitter.orientation() == Qt.Orientation.Vertical
    assert panel.isVisible() and workspace.diff.isVisible()
    if proof:
        window.grab().save(str(Path(proof).resolve() / 'source-control-compact.png'))


def test_preview_queue_errors_and_source_isolation(window):
    root = window.project
    git(root, 'init', '--initial-branch=main')
    (root / 'first.txt').write_text('first preview\n', encoding='utf-8')
    (root / 'second.txt').write_text('second preview\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    panel = workspace.git_controls
    wait_until(lambda: bool(panel.state) and not panel.busy, timeout=40)
    panel.preview_file(file_row(panel, 'first.txt').row, False)
    panel.preview_file(file_row(panel, 'second.txt').row, False)
    wait_git(panel)
    assert '+second preview' in workspace.diff.toPlainText()
    assert 'first preview' not in workspace.diff.toPlainText()
    row = file_row(panel, 'second.txt').row
    (root / 'second.txt').unlink()
    panel.preview_file(row, False)
    wait_git(panel)
    assert '无法读取差异' in workspace.diff.toPlainText()
    assert panel.result.isVisible()
    workspace.change_source.setCurrentIndex(0)
    workspace._git_patch('stale background Git patch')
    assert 'stale background Git patch' not in workspace.diff.toPlainText()
    workspace._git_selection('first.txt', False)
    assert workspace.git_diff_title.isHidden()


def dialog_rows(dialog):
    from codepulse.glass.form import FormRow
    return [row for row in dialog.findChildren(FormRow) if row._full_text]


def test_history_preview_and_repository_picker_actions(qapp, tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    root.mkdir()
    git(root, 'init', '--initial-branch=main')
    git(root, 'config', 'user.name', 'Desktop Test')
    git(root, 'config', 'user.email', 'desktop@example.invalid')
    git(root, 'config', 'commit.gpgsign', 'false')
    (root / 'file.txt').write_text('first\n', encoding='utf-8')
    git(root, 'add', 'file.txt')
    git(root, 'commit', '-m', 'first commit')
    (root / 'file.txt').write_text('second\n', encoding='utf-8')
    git(root, 'commit', '-am', 'second commit')
    git(root, 'branch', 'feature/old')
    remote = tmp_path / 'remote.git'
    git(tmp_path, 'init', '--bare', str(remote))
    git(root, 'remote', 'add', 'origin', str(remote))

    panel = GitControls()
    panel.resize(650, 420)
    panel.show()
    panel.set_root(root)
    wait_git(panel)
    assert [commit['subject'] for commit in panel.commits][:2] == ['second commit', 'first commit']

    titles, patches = [], []
    panel.commit_requested.connect(titles.append)
    panel.patch_ready.connect(patches.append)
    panel.preview_commit(panel.commits[1])
    wait_git(panel)
    assert titles == ['%s  ·  first commit' % panel.commits[1]['hash'][:7]]
    assert 'diff --git a/file.txt b/file.txt' in patches[-1] and '+first' in patches[-1]
    assert not panel.selected

    dialogs = []
    monkeypatch.setattr(GitControls, 'exec_dialog', lambda self, dialog: dialogs.append(dialog))
    panel.history_dialog()
    assert [row._full_text for row in dialog_rows(dialogs[-1])] == ['second commit', 'first commit']
    panel.delete_branch_dialog()
    deletable = dialog_rows(dialogs[-1])
    assert [row._full_text for row in deletable] == ['feature/old']
    panel.remove_remote_dialog()
    assert [row._full_text for row in dialog_rows(dialogs[-1])] == ['origin']

    deletable[0]._on_click()
    wait_git(panel)
    assert not panel.summary.property('failed')
    assert panel.state['branch'] == 'main'
    assert b'feature/old' not in git(root, 'branch', '--format=%(refname:short)').stdout
    assert [branch['name'] for branch in panel.branches] == ['main']

    dialog_rows(dialogs[-1])[0]._on_click()
    wait_git(panel)
    assert not git(root, 'remote').stdout.strip()
    assert panel.remotes == []
    panel.close()


def test_source_control_history_dialogs_proof(window, qapp):
    """Proof-only: empty state, init confirmation, collapsed list and undo."""
    proof = os.environ.get('CODEPULSE_GIT_PROOF_DIR')
    if not proof:
        return
    root = window.project / 'CodePulse'
    root.mkdir()
    window.project = root
    for index in range(12):
        (root / f'shot-{index}.png').write_bytes(b'png')
    (root / 'README.md').write_text('# CodePulse\n\n一个连接工具与工作空间的 AI 助手。\n', encoding='utf-8')
    target = Path(proof).resolve()
    target.mkdir(parents=True, exist_ok=True)
    window.resize(1600, 920)
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.sync_context()
    workspace.show_changes()
    panel = workspace.git_controls
    wait_until(lambda: not panel.busy and panel.empty_state.isVisible(), timeout=40)
    workspace.change_splitter.setSizes([280, 0, 460])

    def capture(dialog, label, theme_name):
        dialog.show()
        qapp.processEvents()
        dialog.grab().save(str(target / f'git-{label}-{theme_name}.png'))
        dialog.close()

    for name in ('light', 'dark'):
        window._preview_appearance(replace(window.preferences, theme=name), {'theme'})
        qapp.processEvents()
        window.grab().save(str(target / f'git-empty-state-{name}.png'))
        panel.exec_dialog = lambda dialog, n=name: capture(dialog, 'init-confirm', n)
        panel.initialize_repository()

    click_dialog_button(panel, 'formPrimary')
    QTest.mouseClick(panel.initialize, Qt.MouseButton.LeftButton)
    wait_git(panel)
    for name in ('light', 'dark'):
        window._preview_appearance(replace(window.preferences, theme=name), {'theme'})
        qapp.processEvents()
        assert panel.state['untracked_count'] >= 12
        window.grab().save(str(target / f'git-untracked-collapsed-{name}.png'))
        panel.exec_dialog = lambda dialog, n=name: capture(dialog, 'undo-confirm', n)
        panel.undo_repository()
    del panel.exec_dialog


def test_untracked_files_start_collapsed(qapp, tmp_path, monkeypatch):
    root = tmp_path / 'messy'
    root.mkdir()
    git(root, 'init', '--initial-branch=main')
    git(root, 'config', 'user.name', 'Desktop Test')
    git(root, 'config', 'user.email', 'desktop@example.invalid')
    for index in range(9):
        (root / f'file-{index}.txt').write_text(f'{index}\n', encoding='utf-8')
    (root / 'tracked.txt').write_text('tracked\n', encoding='utf-8')
    git(root, 'add', 'tracked.txt')
    git(root, 'commit', '-m', 'tracked')
    (root / 'tracked.txt').write_text('changed\n', encoding='utf-8')

    panel = GitControls()
    panel.resize(650, 420)
    panel.show()
    panel.set_root(root)
    wait_git(panel)
    assert len([item for item in panel.file_rows if item.row['worktree'] == '?']) == panel.UNTRACKED_PREVIEW
    assert any(item.row['path'] == 'tracked.txt' for item in panel.file_rows)
    toggle = next(child for child in panel.groups.findChildren(QPushButton)
                  if child.objectName() == 'gitMoreFiles')
    assert '还有 3 个未跟踪文件' in toggle.text()
    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert len([item for item in panel.file_rows if item.row['worktree'] == '?']) == 9
    assert not any(item.findChild(QLabel, 'gitFileStatus')
                   for item in panel.file_rows if item.row['worktree'] == '?')
    panel.close()


def test_undo_initialization_restores_a_plain_directory(qapp, tmp_path, monkeypatch):
    root = tmp_path / 'plain'
    root.mkdir()
    (root / 'keep.txt').write_text('keep\n', encoding='utf-8')
    panel = GitControls()
    panel.resize(650, 420)
    panel.show()
    panel.set_root(root)
    wait_git(panel)
    click_dialog_button(panel, 'formPrimary')
    QTest.mouseClick(panel.initialize, Qt.MouseButton.LeftButton)
    wait_git(panel)
    assert (root / '.git').is_dir()

    click_dialog_button(panel, 'formOutline')
    panel.undo_repository()
    assert (root / '.git').is_dir()  # 取消不该动任何东西

    click_dialog_button(panel, 'formDangerSolid')
    panel.undo_repository()
    wait_git(panel)
    assert not (root / '.git').exists()
    assert (root / 'keep.txt').read_text(encoding='utf-8') == 'keep\n'
    assert panel.empty_state.isVisible()
    assert not panel.summary.isVisible()
    panel.close()
