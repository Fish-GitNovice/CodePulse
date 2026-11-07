"""Real, asynchronous Git controls for the existing workspace changes page."""
from __future__ import annotations

import asyncio
from pathlib import Path
import time

from PySide6.QtCore import QThreadPool, Signal, Slot, Qt
from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QLineEdit, QComboBox, QInputDialog, QPlainTextEdit

from codepulse.desktop.workspace.desktop_git_view import GitView
from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob
from codepulse.git_runtime import GitRepository, execute_git, GitError
from codepulse.git_specs import GIT_TITLES
from codepulse.permission.sandbox import PathSandbox


class GitControls(GitView, QWidget):
    changed = Signal()
    patch_ready = Signal(str)
    selection_changed = Signal(str, bool)
    commit_requested = Signal(str)
    session_requested = Signal()
    file_activated = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.root = None
        self.busy = False
        self.state = {}
        self._jobs = {}
        self._serial = 0
        self._last_refresh = 0
        self.build_view()
        self._enable()

    def set_root(self, root):
        root = Path(root).resolve()
        if root != self.root:
            self.root = root
            self.state = {}
            self.message.clear()
            self.result.clear()
            self.result.hide()
            self.selected = self._pending_preview = None
            self.filter.clear()
            self.branches, self.remotes, self.remote_name = [], [], ''
            self.commits = []
            self.expand_untracked = False
            self.repository.setText(root.name)
            self.repository.setToolTip(str(root))
            self.empty_hint.setText(f'在「{root.name}」创建本地仓库后，就能逐文件暂存、提交和同步。')
            self.render_files()
            self._last_refresh = 0
        self.refresh()

    def refresh(self, *, force=False):
        if self.root is None or self.busy or (not force and time.monotonic() - self._last_refresh < 10):
            return
        self._last_refresh = time.monotonic()
        root = self.root

        async def read():
            service = GitRepository(root, PathSandbox(root))
            repository = await service.root('.')
            state = await service.status(repository)
            branches = await service._execute(repository, 'git_branches', {})
            remotes = await service.text(repository, 'remote')
            history = await service._execute(repository, 'git_log', {'limit': 30})
            return {'state': state, 'branches': branches['branches'], 'remotes': remotes.splitlines(),
                    'commits': history.get('commits', [])}

        self._submit('refresh', lambda cancel: asyncio.run(read()), {})

    def _submit(self, name, function, args):
        if self.busy or self.root is None:
            return
        self.busy = True
        self._serial += 1
        ticket = self._serial
        self._jobs[ticket] = (self.root, name, args, WorkspaceJob(name, ticket, function))
        job = self._jobs[ticket][3]
        job.signals.completed.connect(self._completed)
        self._status('正在读取 Git 状态…' if name == 'refresh' else GIT_TITLES.get(name, '撤销初始化') + '…')
        self._enable()
        QThreadPool.globalInstance().start(job)

    def perform(self, name, args):
        if self.root is None or self.busy:
            return
        root = self.root
        arguments = dict(args)
        self._submit(name, lambda cancel: asyncio.run(execute_git(name, arguments, root, PathSandbox(root))), arguments)

    @Slot(object)
    def _completed(self, payload):
        _kind, ticket, value, error = payload
        root, name, args, _job = self._jobs.pop(ticket)
        self.busy = False
        if root != self.root:
            self.refresh(force=True)
            return
        if name == 'refresh':
            self._last_refresh = time.monotonic()
            if error:
                self.state = {}
                missing = '不是 Git 工作仓库' in error
                self.empty_state.setVisible(missing)
                self.scroll.setVisible(not missing)
                self.branch_row.setVisible(not missing)
                self.commit_area.hide()
                if missing:
                    # 空状态已经把话说完了，底部再重复一句就是噪音。
                    self.summary.hide()
                else:
                    self.summary.show()
                    self._status(error, failed=True)
                self.render_files()
            else:
                self.empty_state.hide()
                self.scroll.show()
                self.branch_row.show()
                self.commit_area.show()
                self.summary.show()
                self.branches, self.remotes = value['branches'], value['remotes']
                self.commits = value.get('commits', [])
                if self.remote_name not in self.remotes:
                    self.remote_name = 'origin' if 'origin' in self.remotes else next(iter(self.remotes), '')
                self._set_state(value['state'])
                if self.selected and not self._pending_preview:
                    self._pending_preview = self.selected
        else:
            failed = bool(error or value.get('timed_out') or value.get('exit_code', 0) != 0)
            detail = error or value.get('stderr') or value.get('stdout') or ''
            title = GIT_TITLES.get(name, '撤销初始化')
            self.result.setPlainText(('失败：' if failed else '已完成：') + title + ('\n'+detail[-8000:] if detail else ''))
            self.result.setVisible(failed)
            if name == 'git_diff':
                if not self._pending_preview:
                    self.patch_ready.emit(('无法读取差异：\n' + detail) if failed else
                                          value['patch'] + ('\n[差异过长，输出已截断]' if value.get('output_truncated') else ''))
                self._summary()
                if failed:
                    self.result.setVisible(True)
                    self._status('无法读取差异', failed=True)
            else:
                if name == 'git_commit' and not failed and self.message.toPlainText() == args['message']:
                    self.message.clear()
                if name == 'git_commit' and not failed and value.get('commit'):
                    # 新提交直接进历史列表：用户紧接着点「提交历史…」时不必等下一轮刷新。
                    subject = args['message'].strip().splitlines()
                    self.commits = [{'hash': value['commit'], 'author': '', 'date': '',
                                     'subject': subject[0] if subject else ''}, *self.commits][:30]
                if value and value.get('status'):
                    self._set_state(value['status'])
                if failed:
                    # 成功不写任何话：计数和分支/同步徽标已经变了，多一行字只是噪音。
                    self.summary.show()
                    self._status(f'操作失败 · {title}，点开查看 Git 原文', failed=True)
                if value and value.get('status') and name in {'git_stage', 'git_unstage', 'git_commit'}:
                    self._last_refresh = time.monotonic()
                    self.changed.emit()
                    if self.selected:
                        self._pending_preview = self.selected
                else:
                    self._last_refresh = 0
                    self.changed.emit()
                    self.refresh(force=True)
        self._enable()
        if self._pending_preview and not self.busy:
            row, staged = self._pending_preview
            self._pending_preview = None
            self.preview_file(row, staged)

    def _status(self, text, *, failed=False):
        """底部那一行：平时是仓库计数，失败时换成一句红字。"""
        self.summary.setText(text)
        self.summary.setProperty('failed', failed)
        self.summary.style().unpolish(self.summary)
        self.summary.style().polish(self.summary)

    def _set_state(self, state):
        changed = self.state.get('files') != state.get('files') or not self.file_rows
        self.state = state
        self.branch.setText(state['branch'])
        self.branch.setToolTip('切换分支 · ' + state['branch'])
        self.sync.setText(f"↓{state['behind']}  ↑{state['ahead']}" if state['upstream'] else '同步')
        self.sync.setToolTip((state['upstream'] or self.remote_name or '尚未配置远端') + ' · 获取 / 拉取 / 推送')
        if changed:
            self.render_files()
        self._summary()

    def _summary(self):
        if not self.state:
            return
        staged = self.state['staged_count']
        pending = self.state['unstaged_count'] + self.state['untracked_count']
        text = '工作区干净' if not (staged + pending) else f'{staged} 已暂存 · {pending} 待处理'
        if self.state['conflict_count']:
            text += f" · {self.state['conflict_count']} 个冲突"
        self._status(text)

    def _enable(self, *_args):
        enabled = not self.busy and bool(self.state)
        for button in (self.branch, self.sync):
            button.setEnabled(enabled)
        self.more.setEnabled(not self.busy and self.root is not None)
        self.refresh_button.setEnabled(not self.busy and self.root is not None)
        self.initialize.setEnabled(not self.busy and self.root is not None)
        self.message.setEnabled(bool(self.state))
        self.commit.setEnabled(enabled and bool(self.message.toPlainText().strip()) and bool(self.state.get('staged_count')) and not self.state.get('conflict_count'))
        for item in self.file_rows:
            item.action.setEnabled(enabled)
            item.preview.setEnabled(bool(self.state))
        for action, has_rows in self.group_actions:
            action.setEnabled(enabled and has_rows)

    def operate_file(self, row, staged):
        paths = [row['path']] + ([row['original_path']] if staged and row.get('original_path') else [])
        self.perform('git_unstage' if staged else 'git_stage', {'paths': paths})

    def operate_all(self, staged):
        paths = []
        for item in self.file_rows:
            if item.staged == staged:
                paths.extend([item.row['path']] + ([item.row['original_path']] if staged and item.row.get('original_path') else []))
        if paths:
            self.perform('git_unstage' if staged else 'git_stage', {'paths': list(dict.fromkeys(paths))[:200]})

    def preview_file(self, row, staged):
        self.selected = row, staged
        for item in self.file_rows:
            item.select(item.row == row and item.staged == staged)
        self.reveal_selection()
        self.selection_changed.emit(row['path'], staged)
        if self.busy:
            self._pending_preview = row, staged
            return
        args = {'staged': staged, 'paths': [row['path']] + ([row['original_path']] if row.get('original_path') else [])}
        if not staged and row['worktree'] == '?':
            root = self.root
            def untracked(cancel):
                import difflib
                from itertools import islice
                service = GitRepository(root, PathSandbox(root))
                path = root / service.paths(root, [row['path']])[0]
                with path.open('rb') as stream:
                    raw = stream.read(120001)
                truncated = len(raw) > 120000
                if b'\0' in raw:
                    patch = '二进制文件 · 可打开文件查看内容'
                elif not raw:
                    patch = '新增空文件'
                else:
                    text = raw[:120000].decode('utf-8-sig', 'replace')
                    lines = list(islice(difflib.unified_diff([], text.splitlines(), fromfile='/dev/null', tofile='b/'+row['path'], lineterm=''), 2001))
                    truncated = truncated or len(lines) > 2000
                    patch = '\n'.join(lines[:2000])
                return {'patch': patch, 'output_truncated': truncated}
            self._submit('git_diff', untracked, args)
        else:
            self.perform('git_diff', args)

    def _commit(self):
        self.perform('git_commit', {'message': self.message.toPlainText()})

    def _network(self, name):
        self.perform(name, {'remote': self.remote_name, **({'set_upstream': True} if name == 'git_push' else {})})

    def _create_branch(self):
        name, accepted = QInputDialog.getText(self, '新建 Git 分支', '分支名称（创建后可点击切换）')
        if accepted and name.strip():
            self.perform('git_branch', {'action': 'create', 'name': name.strip()})

    def _add_remote(self):
        name, accepted = QInputDialog.getText(self, '添加 Git 远端', '远端名称', text='origin')
        if not accepted or not name.strip():
            return
        url, accepted = QInputDialog.getText(self, '添加 Git 远端', '远端地址（使用系统 Git 凭据，不在地址中填写密码）')
        if accepted and url.strip():
            self.perform('git_remote', {'action': 'add', 'name': name.strip(), 'url': url.strip()})
