"""Workspace Git changes, turn-changes, commit dropdown, and diff detail controller."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import time

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication, QFileDialog, QListWidgetItem
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, popup_open
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.workspace.desktop_diff import format_diff_stats
from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
from codepulse.desktop.workspace.desktop_workspace_data import (
    ChangeRow,
    find_git_root,
    git_uncommitted_changes,
    restore_change_file,
    session_changes,
)
from codepulse.desktop.workspace.desktop_workspace_panes import (
    SESSION_SOURCE,
    TURN_SOURCE,
    icon_pixmap,
)


class WorkspaceChangesController:
    """Coordinates FileWorkspace changes sidebar, commit actions, and diff details."""

    def __init__(self, workspace) -> None:
        self._ws = workspace

    def _active_git_branch(self) -> str:
        state = self._ws._commit_menu_state
        if not isinstance(state, dict) or self._ws._root is None:
            return ''
        if state.get('root') != str(Path(self._ws._root).resolve()):
            return ''
        return str(state.get('branch') or '')

    def _sync_topbar_density(self):
        if not isValid(self._ws) or not isValid(getattr(self._ws, '_change_topbar', None)):
            return
        if not self._ws.change_rows:
            return
        bar_w = self._ws._change_topbar.width()
        has_ratio = (self._ws._change_ratio_bar._added + self._ws._change_ratio_bar._removed) > 0
        if bar_w <= 0 or not self._ws._change_topbar.isVisible():
            self._ws._change_stats_divider.setVisible(True)
            self._ws._change_files_pill.setVisible(True)
            self._ws.change_totals.setVisible(True)
            self._ws._change_ratio_bar.setVisible(has_ratio)
            return
        scope_w = self._ws.change_scope_bar.sizeHint().width()
        commit_w = self._ws.change_commit_button.sizeHint().width()
        # margins (12+10) + scope/stats gap (10) + commit divider (1) + tools (28+2+28)
        # + right-side spacing (10+10) + min stretch breathing room (12).
        fixed = 22 + scope_w + 10 + commit_w + 1 + 58 + 20 + 12
        avail = bar_w - fixed
        div_w = 1 + 10
        files_w = self._ws._change_files_pill.sizeHint().width() + 7
        totals_w = self._ws.change_totals.sizeHint().width()
        ratio_w = (self._ws._change_ratio_bar.width() + 7) if has_ratio else 0
        # Reserve an extra 8px so metrics never crowd adjacent controls or ellipsize.
        show_totals = avail >= (div_w + totals_w + 8)
        show_files = show_totals and avail >= (div_w + files_w + totals_w + 8)
        show_ratio = has_ratio and show_files and avail >= (div_w + files_w + totals_w + ratio_w + 8)
        for widget, want in (
            (self._ws._change_stats_divider, show_totals),
            (self._ws.change_totals, show_totals),
            (self._ws._change_files_pill, show_files),
            (self._ws._change_ratio_bar, show_ratio),
        ):
            if widget.isVisible() != want:
                widget.setVisible(want)

    def _sync_change_totals_and_pill(self, rows):
        count = len(rows) if rows else 0
        if not count:
            self._ws._change_files_pill.setText('')
            self._ws.change_totals.setText('暂无文件改动')
            self._ws._change_ratio_bar.set_counts(0, 0)
            self._ws._change_ratio_bar.hide()
            self._ws._change_stats_divider.hide()
            return
        self._ws._change_files_pill.setText(f'{count} 文件')
        added = sum(row[1] for row in rows)
        removed = sum(row[2] for row in rows)
        stats = format_diff_stats(added, removed)
        self._ws.change_totals.setText(stats if stats else '0 行')
        self._ws._change_ratio_bar.set_counts(added, removed)
        self._ws._change_stats_divider.show()
        self._sync_topbar_density()

    def _apply_change_rows(self, scope: str, rows, omitted: int):
        if scope == 'turn':
            omitted += sum(isinstance(row, ChangeRow) and row.status == '?' for row in rows)
            caption = self._ws._turn_title
        elif scope == 'git':
            branch = self._active_git_branch()
            caption = f'Git 工作区未提交更改 · 相对 {branch} HEAD' if branch else 'Git 工作区未提交更改 · 相对当前 HEAD'
        else:
            caption = '本会话的文件变更 · 相对最早保留的检查点'
        if rows and isinstance(rows[0], ChangeRow):
            if scope == 'git' and not rows[0].baseline:
                caption = 'Git 工作区未提交更改 · 尚无首次提交，相对空目录'
            elif scope == 'session':
                caption = '本会话的文件变更 · 相对' + rows[0].baseline
        omitted_changed = getattr(self._ws, '_change_omitted', 0) != omitted
        self._ws._change_omitted = omitted
        self._ws.changes_caption.setText(caption + (f"\n有 {omitted} 项未能完整读取，已停用整组补丁导出" if omitted else ""))
        if rows:
            stats_summary = format_diff_stats(sum(r[1] for r in rows), sum(r[2] for r in rows), file_count=len(rows))
            base_tip = {'session': '本会话', 'git': 'Git', 'turn': self._ws._turn_title or '本轮'}.get(scope, '')
            if scope == 'git' and self._active_git_branch():
                base_tip = f'{base_tip} ({self._active_git_branch()})'
            self._ws.change_scope_bar.set_scope_tooltip(scope, f'{base_tip} · {stats_summary}')
        self._set_change_title(len(rows))
        self._sync_change_totals_and_pill(rows)
        self._sync_scope_bar()
        scope_changed = getattr(self._ws, '_rendered_scope', None) != scope
        self._ws._rendered_scope = scope
        if rows == self._ws.change_rows and not scope_changed:
            if omitted_changed or not self._ws.change_rows or self._ws.change_list.count() != len(rows):
                self._update_change_state()
            if scope != 'git' and (not self._ws._commit_menu_state
                                   or self._ws._commit_menu_state.get('root') != str(self._ws._root)):
                self._refresh_commit_menu_state()
            return
        selected = (
            None if scope_changed else
            (self._ws.change_list.currentItem().text() if self._ws.change_list.currentItem() else None)
        ) or self._ws._scope_selection.get(scope)
        self._ws.change_rows = rows
        self._ws.change_list.blockSignals(True)
        try:
            self._ws.change_list.clear()
            self._set_change_title(len(rows))
            for row in rows:
                name, added, removed, _ = row
                item = QListWidgetItem(name)
                item.setData(Qt.ItemDataRole.UserRole,
                             (getattr(row, 'status', 'M'), added, removed))
                item.setToolTip(str(Path(self._ws._root) / name) if getattr(self._ws, '_root', None) else name)
                self._ws.change_list.addItem(item)
            if rows:
                index = next((i for i, row in enumerate(rows) if row[0] == selected), 0)
                self._ws.change_list.setCurrentRow(index)
        finally:
            self._ws.change_list.blockSignals(False)
        self._update_change_state()
        if scope != 'git':
            self._refresh_commit_menu_state()
        if self._ws._showing_changes:
            self._ws._search_changed(self._ws.change_filter.text() if self._ws.change_filter.text() else self._ws.search.text())
        self._sync_change_sidebar_size()
        if not rows:
            self._ws.diff.clear()

    def on_git_mutated(self, *, refresh_changes: bool = True):
        """Invalidate git-backed scope/menu caches after commit, push, restore, or agent git tools."""
        if self._ws._closed:
            return
        self._ws._invalidate('commit_menu')
        self._ws._commit_menu_state = None
        self._ws._scope_cache.pop('git', None)
        self._ws._scope_cache.pop('session', None)
        self._ws._changes_cache = {}
        self._sync_scope_bar()
        if refresh_changes and self._ws._showing_changes and self._ws._change_scope in ('git', 'session'):
            self._ws._invalidate('changes')
            self._load_changes()
            if self._ws._change_scope == 'git':
                return
        self._refresh_commit_menu_state()

    def _activate_change_scope(self):
        self._ws._invalidate('changes')
        scope = self._ws._change_scope
        self._sync_scope_bar()
        cached = self._ws._scope_cache.get(scope)
        if cached is not None:
            rows, omitted, _repo = cached
            self._apply_change_rows(scope, list(rows), int(omitted or 0))
            if scope in ('session', 'git'):
                self._load_changes()
            return
        self._ws.change_rows = []
        self._ws.change_list.clear()
        self._ws.diff.clear()
        self._sync_change_totals_and_pill([])
        self._ws.changes_caption.setText('正在读取文件变更…')
        self._update_change_state(loading=True)
        self._load_changes()

    def _sync_scope_bar(self):
        if not hasattr(self._ws, 'change_scope_bar'):
            return
        commit_state = self._ws._commit_menu_state if (
            isinstance(self._ws._commit_menu_state, dict)
            and self._ws._root is not None
            and self._ws._commit_menu_state.get('root') == str(Path(self._ws._root).resolve())
        ) else {}
        is_git = bool(commit_state.get('is_repo')) or (
            self._ws._root is not None and find_git_root(self._ws._root) is not None
        )
        branch = str(commit_state.get('branch') or '')
        self._ws.change_scope_bar.set_git_enabled(is_git, branch=branch)
        self._ws.change_scope_bar.set_turn_state(self._ws.change_source.isTabEnabled(TURN_SOURCE), self._ws._turn_title)
        self._ws.change_scope_bar.set_scope(self._ws._change_scope)
        if hasattr(self._ws, 'change_commit_button'):
            if not is_git:
                has_dropdown = False
            elif commit_state:
                has_dropdown = bool(commit_state.get('can_amend') or commit_state.get('can_push'))
            else:
                has_dropdown = True
            self._ws.change_commit_button.set_dropdown_visible(has_dropdown)
            if not has_dropdown:
                self._close_commit_menu()
        if hasattr(self._ws, '_change_ratio_bar') and self._ws.change_rows:
            self._sync_topbar_density()

    def _remember_change_selection(self):
        if self._ws.change_list.currentItem() is not None:
            owner_scope = getattr(self._ws, '_rendered_scope', None) or self._ws._change_scope
            self._ws._scope_selection[owner_scope] = self._ws.change_list.currentItem().text()

    def set_change_scope(self, scope: str):
        if scope not in {'session', 'git', 'turn'}:
            return
        if scope == 'turn' and not self._ws.change_source.isTabEnabled(TURN_SOURCE):
            return
        self._remember_change_selection()
        self._ws._change_scope = scope
        self._sync_scope_bar()
        target_tab = TURN_SOURCE if scope == 'turn' else SESSION_SOURCE
        if self._ws.change_source.currentIndex() != target_tab:
            self._ws.change_source.setCurrentIndex(target_tab)
        else:
            self._activate_change_scope()

    def _load_changes(self):
        # 标签页可能在 sync_context 之前就被点开（「查看变更」不依赖面板已同步）。
        if self._ws._root is None or self._ws._context is None or self._ws._pending("changes"):
            return
        if self._ws.change_source.currentIndex() == TURN_SOURCE:
            self._ws._change_scope = 'turn'
            ticket = self._ws._tickets['changes']
            self._ws._change_ticket_scopes[ticket] = 'turn'
            self._ws._completed(('changes', ticket, (self._ws._turn_changes or [], 0), ''))
            return
        root, session_id, _generation = self._ws._context
        scope = 'git' if self._ws._change_scope == 'git' else 'session'
        if scope == 'git':
            self._ws._last_git_changes_at = time.monotonic()
            self._ws._invalidate('commit_menu')
            menu_ticket = self._ws._tickets['commit_menu']

            def fn(cancel):
                return (*git_uncommitted_changes(root, cancel, include_menu=True), menu_ticket)
        else:
            cache = self._ws._changes_cache

            def fn(cancel):
                return session_changes(root, session_id, cancel, cache)
        self._ws._submit("changes", fn)
        self._ws._change_ticket_scopes[self._ws._tickets["changes"]] = scope

    def _change_source(self, index, *, restore_selection=True):
        self._remember_change_selection()
        if index == TURN_SOURCE:
            self._ws._change_scope = 'turn'
        elif self._ws._change_scope == 'turn':
            self._ws._change_scope = 'session'
        self._activate_change_scope()

    def _set_change_title(self, count):
        """在标签提示中保留文件数量。"""
        for index, (kind, _) in enumerate(self._ws._tab_kinds):
            if kind == self._ws.TAB_CHANGES:
                self._ws.tabs.setTabText(index, '变更')
                self._ws.tabs.setTabToolTip(index, f'{count} 个更改' if count else '暂无更改')

    def show_changes(self):
        return self._ws._open_with_tab(
            lambda _was_open: self._ws._ensure_tab(
                self._ws.TAB_CHANGES, '变更', '变更',
                on_create=lambda: self._set_change_title(len(self._ws.change_rows)),
            )
        )

    def _close_commit_menu(self):
        if popup_open(getattr(self._ws, 'commit_menu_popup', None)):
            self._ws.commit_menu_popup.close()

    def _refresh_commit_menu_state(self):
        if self._ws._closed or self._ws._pending('commit_menu'):
            return
        if self._ws._root is None:
            self._ws.sync_context()
        if self._ws._root is None:
            return
        root = Path(self._ws._root).resolve()

        def probe(_cancel):
            import asyncio
            from codepulse.git_runtime import GitRepository
            from codepulse.permission.sandbox import PathSandbox

            async def inspect_repo():
                sandbox_root = find_git_root(root)
                if sandbox_root is None or _cancel.is_set():
                    return {'root': str(root), 'is_repo': False}
                service = GitRepository(root, PathSandbox(sandbox_root))
                state = await service.inspect_commit_actions()
                state['root'] = str(root)
                return state

            return asyncio.run(inspect_repo())

        self._ws._submit('commit_menu', probe)

    def _sync_commit_popup_rows(self, menu, state: dict):
        rows = getattr(menu, 'rows', [])
        if len(rows) < 2:
            return
        amend_row, push_row = rows[0], rows[1]
        can_amend = bool(state.get('can_amend'))
        can_push = bool(state.get('can_push')) and not self._ws._pushing
        amend_row.setEnabled(can_amend)
        push_row.setText('正在推送…' if self._ws._pushing else '推送')
        push_row.set_subtitle('正在将本地提交推送到远端' if self._ws._pushing else str(state.get('push_subtitle') or '没有可推送的提交'))
        push_row.setEnabled(can_push)

    def _commit_dropdown_menu(self, anchor_widget=None):
        from codepulse.glass.controls import GlassSessionPopup
        if popup_open(getattr(self._ws, 'commit_menu_popup', None)):
            self._ws.commit_menu_popup.close()
            self._ws.commit_menu_popup = None
            return
        button = anchor_widget or self._ws.change_commit_button
        state = self._ws._commit_menu_state if (
            isinstance(self._ws._commit_menu_state, dict)
            and self._ws._root is not None
            and self._ws._commit_menu_state.get('root') == str(Path(self._ws._root).resolve())
        ) else {}
        can_amend = bool(state.get('can_amend'))
        can_push = bool(state.get('can_push')) and not self._ws._pushing
        push_subtitle = '正在将本地提交推送到远端' if self._ws._pushing else str(state.get('push_subtitle') or '没有可推送的提交')
        entries = [
            {
                'title': '追加提交',
                'enabled': can_amend,
                'callback': lambda: self.open_commit_dialog(amend=True),
            },
            (None, None),
            {
                'title': '正在推送…' if self._ws._pushing else '推送',
                'subtitle': push_subtitle,
                'enabled': can_push,
                'callback': self.push_commits,
            },
        ]
        menu = GlassSessionPopup(self._ws, entries, width=None, compact=True)
        menu.setObjectName('workspaceCommitMenu')
        menu.trigger = self._ws.change_commit_button.dropdown_button
        self._ws.commit_menu_popup = menu
        anchor = QRect(button.mapToGlobal(button.rect().topLeft()), button.size())
        screen = QApplication.screenAt(anchor.center()) or QApplication.primaryScreen()
        ws_bounds = QRect(self._ws.mapToGlobal(QPoint(0, 0)), self._ws.size()).intersected(screen.availableGeometry())
        menu.move(anchored_position(menu.size(), anchor, 'below', align='end', gap=4 - POPUP_MARGIN,
                                    bounds=ws_bounds))
        menu.show()
        self._refresh_commit_menu_state()

    def open_commit_dialog(self, *, amend: bool = False):
        from codepulse.desktop.workspace.desktop_commit_dialog import CommitDialog

        if self._ws._closed:
            return None
        if self._ws._root is None:
            self._ws.sync_context()
        if self._ws._root is None:
            self._ws.host._set_status('还没有打开项目，无法提交', timeout_ms=2400)
            return None
        previous = getattr(self._ws, '_commit_dialog', None)
        if previous is not None and isValid(previous):
            previous.close()
        dialog = CommitDialog(self._ws, self._ws._root, self._ws.change_rows, amend=amend)
        self._ws._commit_dialog = dialog
        dialog.show()
        return dialog

    def push_commits(self):
        if self._ws._pushing:
            return
        if self._ws._root is None:
            self._ws.sync_context()
        if self._ws._root is None:
            self._ws.host._set_status('还没有打开项目，无法推送', timeout_ms=2400)
            return
        self._ws._pushing = True
        root = Path(self._ws._root).resolve()
        self._ws.host._set_status('正在推送提交…', timeout_ms=10000)

        def perform(_cancel):
            import asyncio
            from codepulse.git_runtime import GitError, GitRepository, execute_git
            from codepulse.permission.sandbox import PathSandbox

            async def run_push():
                sandbox = PathSandbox(find_git_root(root) or root)
                service = GitRepository(root, sandbox)
                state = await service.inspect_commit_actions()
                if not state.get('can_push'):
                    raise GitError('git_nothing_to_push', str(state.get('push_subtitle') or '没有可推送的提交'))
                repo = await service.root('.')
                push_args = {'remote': state['remote'] or 'origin', 'branch': state['branch']}
                if state.get('set_upstream'):
                    push_args['set_upstream'] = True
                res = await execute_git('git_push', push_args, repo, sandbox)
                if res.get('exit_code', 1) != 0:
                    detail = (res.get('stderr') or res.get('stdout') or '').strip()
                    raise GitError('git_error', detail or '推送失败')
                target = state.get('upstream') or f"{push_args['remote']}/{push_args['branch']}"
                return {'target': target, 'result': res}

            return asyncio.run(run_push())

        self._ws._submit('push', perform)

    def show_turn_changes(self, rows, *, title):
        """Show exactly the clicked card's checkpoint, including deleted files."""
        def _prepare(_was_open):
            self._ws._invalidate('changes')
            self._ws._turn_changes = rows
            self._ws._turn_title = title
            self._ws._scope_cache['turn'] = (list(rows or []), 0, ())
            self._ws._change_scope = 'turn'
            self._ws.change_source.setTabEnabled(TURN_SOURCE, True)
            self._ws.change_source.setTabVisible(TURN_SOURCE, True)
            self._sync_scope_bar()
            if self._ws.change_source.currentIndex() == TURN_SOURCE:
                self._activate_change_scope()
            else:
                self._ws.change_source.setCurrentIndex(TURN_SOURCE)
            return self._ws._ensure_tab(
                self._ws.TAB_CHANGES, '变更', '变更',
                on_create=lambda: self._set_change_title(len(self._ws.change_rows)),
            )

        return self._ws._open_with_tab(_prepare)

    def _sync_change_filter_icon(self, focused: bool = False):
        if hasattr(self._ws, '_change_filter_box'):
            self._ws._change_filter_box.sync_theme()

    def _toggle_change_filter(self):
        if self._ws._change_filter_wrap.isVisible():
            self._ws.change_filter.clear()
            self._ws._change_filter_wrap.hide()
            self._ws.change_filter_button.setChecked(False)
        else:
            self._ws._change_filter_wrap.show()
            self._ws.change_filter.show()
            self._ws.change_filter.setFocus()
            self._ws.change_filter.selectAll()
            self._ws.change_filter_button.setChecked(True)

    def _update_change_state(self, *, loading=False, error=''):
        has_rows = bool(self._ws.change_rows) and not loading and not error
        self._ws.change_sidebar.setVisible(has_rows)
        self._ws._change_files_pill.setVisible(has_rows)
        self._ws.change_totals.setVisible(has_rows)
        self._sync_change_totals_and_pill(self._ws.change_rows if has_rows else [])
        self._sync_scope_bar()
        if has_rows:
            self._sync_topbar_density()
        if not has_rows and self._ws.change_filter.text():
            self._ws.change_filter.clear()
        if not has_rows:
            self._ws._change_filter_wrap.hide()
            self._ws._change_filter_empty.hide()
            self._ws.change_filter_button.setChecked(False)
        else:
            self._ws.change_filter_button.setChecked(self._ws._change_filter_wrap.isVisible())
        prompt_text = (
            '正在读取变更…' if loading else
            '无法读取变更\n' + error if error else
            '从左侧选择文件查看差异' if has_rows else
            '部分文件未能完整读取，请检查变更范围' if getattr(self._ws, '_change_omitted', 0) else
            '暂无文件变更'
        )
        self._ws.change_prompt.set_state(prompt_text, show_header=False, tool_tip=error)
        self._ws.change_source.setToolTip(self._ws.changes_caption.text())
        self._ws.open_changed.setEnabled(has_rows)
        self._ws.review_changed.setEnabled(has_rows)
        self._ws.save_changes.setEnabled(has_rows and not getattr(self._ws, '_change_omitted', 0))
        self._ws.change_filter_button.setEnabled(has_rows)
        self._select_change(self._ws.change_list.currentRow() if has_rows else -1)
        if self._ws._showing_changes:
            for control in (self._ws.copy_artifact, self._ws.find_button):
                control.setVisible(has_rows)
        if has_rows:
            self._sync_change_sidebar_size()

    def _on_change_splitter_moved(self, *_):
        if not getattr(self._ws, '_syncing_change_splitter', False):
            sizes = self._ws.change_splitter.sizes()
            if sizes:
                self._ws._user_sized_change_splitter = True
                self._ws._change_sidebar_user_width = sizes[0]
        self._elide_change_header()

    def _sync_change_sidebar_size(self, *, force=False):
        if not hasattr(self._ws, 'change_splitter'):
            return
        self._ws._last_change_sidebar_h = None
        self._ws.change_sidebar.setMaximumHeight(16_777_215)
        total = self._ws.width() or self._ws.change_splitter.width()
        if total <= 0:
            return
        if getattr(self._ws, '_user_sized_change_splitter', False):
            sizes = self._ws.change_splitter.sizes()
            target_w = getattr(self._ws, '_change_sidebar_user_width', sizes[0] if sizes else 290)
            clamped = max(140, min(target_w, max(140, total - 160)))
            if sizes and abs(sizes[0] - clamped) > 2 and not (QApplication.mouseButtons() & Qt.MouseButton.LeftButton):
                self._ws._syncing_change_splitter = True
                try:
                    self._ws.change_splitter.setSizes([clamped, max(160, total - clamped)])
                finally:
                    self._ws._syncing_change_splitter = False
            return
        sidebar_w = min(400, max(230, round(total * 0.42))) if total >= 480 else max(150, round(total * 0.36))
        sizes = self._ws.change_splitter.sizes()
        if force or not getattr(self._ws, '_change_split_sized', False) or not sizes or abs(sizes[0] - sidebar_w) > 1:
            if total >= 300:
                self._ws._change_split_sized = True
            self._ws._syncing_change_splitter = True
            try:
                self._ws.change_splitter.setSizes([sidebar_w, max(160, total - sidebar_w)])
            finally:
                self._ws._syncing_change_splitter = False

    def _place_change_list(self):
        # Change review owns its sidebar independently of the optional file tree.
        file_view = self._ws.results if self._ws.search.text().strip() else self._ws.tree
        if self._ws.file_views.currentWidget() is not file_view:
            self._ws.file_views.setCurrentWidget(file_view)
        if hasattr(self._ws, 'change_splitter'):
            if self._ws.change_splitter.orientation() != Qt.Orientation.Horizontal:
                self._ws.change_splitter.setOrientation(Qt.Orientation.Horizontal)
            self._ws.change_detail.setMinimumWidth(160)
            self._ws.change_sidebar.setMinimumWidth(140)
            self._ws.change_splitter.setStretchFactor(0, 0)
            self._ws.change_splitter.setStretchFactor(1, 1)
            width = self._ws.width()
            if getattr(self._ws, '_last_change_split_width', None) != width:
                self._ws._last_change_split_width = width
                self._sync_change_sidebar_size()

    def _change_list_context_menu(self, point):
        from codepulse.glass.controls import GlassSessionPopup
        item = self._ws.change_list.itemAt(point)
        if item is None:
            return
        row_index = self._ws.change_list.row(item)
        if not 0 <= row_index < len(self._ws.change_rows):
            return
        self._ws.change_list.setCurrentRow(row_index)
        if popup_open(getattr(self._ws, 'change_context_menu_popup', None)):
            self._ws.change_context_menu_popup.close()
            self._ws.change_context_menu_popup = None
        entries = [
            {'title': '打开文件', 'callback': lambda r=row_index: self._open_change_row(r)},
            {'title': '在文件树中定位', 'callback': lambda r=row_index: self.reveal_selected_change(r)},
            {'title': '复制文件路径', 'callback': lambda r=row_index: self.copy_selected_change_path(r)},
            {'title': '复制文件补丁', 'callback': lambda r=row_index: self.copy_selected_change_patch(r)},
        ]
        if self._ws._change_scope in ('session', 'git'):
            entries += [
                (None, None),
                {'title': '撤销此文件更改…', 'danger': True,
                 'callback': lambda r=row_index: self.discard_selected_change(r)},
            ]
        menu = GlassSessionPopup(self._ws, entries, width=None, compact=True)
        menu.setObjectName('workspaceChangeContextMenu')
        self._ws.change_context_menu_popup = menu
        anchor = self._ws.change_list.viewport().mapToGlobal(point)
        screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
        bounds = screen.availableGeometry()
        menu.move(min(max(bounds.left() + 4 - POPUP_MARGIN, anchor.x() - POPUP_MARGIN),
                      max(bounds.left() + 4 - POPUP_MARGIN, bounds.right() + POPUP_MARGIN - 4 - menu.width())),
                  min(max(bounds.top() + 4 - POPUP_MARGIN, anchor.y() - POPUP_MARGIN),
                      max(bounds.top() + 4 - POPUP_MARGIN, bounds.bottom() + POPUP_MARGIN - 4 - menu.height())))
        menu.show()

    def reveal_selected_change(self, index=None):
        row = self._ws.change_list.currentRow() if index is None else index
        if self._ws._root is None or not 0 <= row < len(self._ws.change_rows):
            return
        target = self._ws._root / self._ws.change_rows[row][0]
        self._ws.reveal_workspace()
        tree = self._ws.workspace_page.tree
        model = self._ws.workspace_page.file_model
        tree_index = model.index(str(target))
        if not tree_index.isValid():
            tree_index = model.index(str(target.parent))
        parent = tree_index.parent()
        while parent.isValid() and parent != tree.rootIndex():
            tree.expand(parent)
            parent = parent.parent()
        if tree_index.isValid():
            tree.setCurrentIndex(tree_index)
            tree.scrollTo(tree_index)

    def copy_all_patches(self):
        patch = self._patch_text()
        if not patch:
            return
        QApplication.clipboard().setText(patch)
        self._ws.host._set_status('已复制全部变更补丁', timeout_ms=2200)

    def copy_selected_change_path(self, index=None):
        row = self._ws.change_list.currentRow() if index is None else index
        if not 0 <= row < len(self._ws.change_rows):
            return
        rel_path = self._ws.change_rows[row][0]
        QApplication.clipboard().setText(rel_path)
        self._ws.host._set_status(f'已复制路径：{rel_path}', timeout_ms=2200)

    def copy_selected_change_patch(self, index=None):
        row = self._ws.change_list.currentRow() if index is None else index
        if not 0 <= row < len(self._ws.change_rows):
            return
        patch = self._full_patch(self._ws.change_rows[row])
        if not patch:
            return
        QApplication.clipboard().setText(patch)
        self._ws.host._set_status('已复制当前文件补丁', timeout_ms=2200)

    def discard_selected_change(self, index=None):
        row = self._ws.change_list.currentRow() if index is None else index
        if self._ws._root is None or not 0 <= row < len(self._ws.change_rows):
            return
        rel_path = self._ws.change_rows[row][0]
        scope = self._ws._change_scope
        if scope not in ('session', 'git'):
            return
        selected = self._ws.change_rows[row]
        expected = selected if isinstance(selected, ChangeRow) else None
        if scope == 'git':
            scope_hint = 'Git HEAD' if expected is None or expected.baseline else '首次提交前的空目录'
        else:
            scope_hint = expected.baseline if expected else '最早保留的检查点'
        action = f'将「{rel_path}」恢复到{scope_hint}状态？'
        if expected and expected.status == 'A':
            action = f'「{rel_path}」在{scope_hint}中不存在，撤销将删除该文件。'
        elif expected and expected.status == 'R':
            action = f'将「{rel_path}」恢复为{scope_hint}中的「{expected.original_path}」？'
        if hasattr(self._ws.host, '_confirm') and not self._ws.host._confirm(
            '撤销文件更改',
            action + '未提交的修改将被丢弃。',
            '撤销更改',
        ):
            return
        root = Path(self._ws._root).resolve()
        controller = self._ws.host.session_controller
        session_id = getattr(controller.runtime, 'session_id', None) if controller is not None else None

        def restore(_cancel):
            message = restore_change_file(root, session_id, rel_path, scope=scope, expected=expected)
            return message, scope, expected

        self._ws._submit('restore', restore)

    def restored(self, result):
        """Retire only the confirmed snapshot while the authoritative refresh runs."""
        message, scope, expected = result
        if (expected is not None and self._ws._change_scope == scope
                and self._ws._rendered_scope == scope and expected in self._ws.change_rows):
            remaining = [row for row in self._ws.change_rows if row != expected]
            self._apply_change_rows(scope, remaining, self._ws._change_omitted)
        self._ws.host._set_status(message, timeout_ms=2600)

    def _open_change_item(self, item):
        row = self._ws.change_list.row(item)
        self._open_change_row(row)

    def _preview_change_item(self, item):
        self._select_change(self._ws.change_list.row(item))
        self._ws._leave_compact_explorer()

    def open_selected_change(self):
        self._open_change_row(self._ws.change_list.currentRow())

    def _open_change_row(self, index):
        if 0 <= index < len(self._ws.change_rows):
            path = self._ws._root / self._ws.change_rows[index][0]
            if path.is_file():
                self._ws.open_file(path)
            else:
                self._ws.host._set_status('该文件已删除，仍可在变更视图查看原有内容', timeout_ms=3600)

    def _attach_text(self, key, content, *, selection=False):
        host = self._ws.host
        if host.busy or host._input_locked:
            host._set_status('等待当前任务完成后可加入下一轮对话', timeout_ms=2600)
            return
        if selection:
            # The display label (notably a line span) is not a selection id.
            if content in host._attached_files.values():
                host._set_status('该选区已在当前对话中', timeout_ms=2200)
                return
            original = key
            number = 2
            while key in host._attached_files:
                key = f'{original} #{number}'
                number += 1
        other = [value for name, value in host._attached_files.items() if name != key]
        if len(other) >= 4 or len(content.encode('utf-8')) > 96_000 or sum(len(value.encode('utf-8')) for value in other) + len(content.encode('utf-8')) > 192_000:
            host._set_status('引用超出附件容量，请缩小选区或减少附件', timeout_ms=3200)
            return
        from codepulse.desktop.chat.desktop_session_cache import check_draft_budget
        growth = len(content.encode("utf-8")) - len(host._attached_files.get(key, "").encode("utf-8"))
        if growth > 0:
            try:
                check_draft_budget(host, additional_bytes=growth)
            except ValueError as exc:
                host._set_status(str(exc), timeout_ms=3200)
                return
        host._attached_files[key] = content
        host._refresh_attachments()
        host.input.setFocus()
        host._set_status('已加入当前对话，输入需求后发送', timeout_ms=2200)

    def attach_context(self):
        if self._ws.active_path is None or self._ws._preview_kind not in {"text", "image", "pdf"}:
            return
        page = self._ws.pages.currentWidget()
        editor = self._ws.active_editor()
        selected = (self._ws.paginated_preview.selected_text() if self._ws._preview_kind == 'pdf' and
                    hasattr(self._ws, 'paginated_preview') and page is self._ws.paginated_preview else
                    editor.textCursor().selectedText().replace('\u2029', '\n') if editor is self._ws.document_text else '')
        if selected:
            self._attach_text(str(self._ws.active_path) + ' (文档选区)', f'文件：{self._ws.active_path}\n\n{selected}', selection=True)
            return
        if page is self._ws.document_preview:
            cursor = self._ws.document_preview.textCursor()
            if cursor.hasSelection():
                key = str(self._ws.active_path) + ' (预览选区)'
                content = (f'文件：{self._ws.active_path}\n来源：Markdown 预览选区\n\n'
                           + cursor.selectedText().replace('\u2029', '\n'))
                self._attach_text(key, content, selection=True)
                return
        cursor = self._ws.text.textCursor()
        if self._ws._preview_kind == 'text' and page is self._ws.text and cursor.hasSelection():
            document = self._ws.text.document()
            start = document.findBlock(cursor.selectionStart()).blockNumber() + 1
            end = document.findBlock(max(cursor.selectionStart(), cursor.selectionEnd() - 1)).blockNumber() + 1
            key = str(self._ws.active_path) + f' (L{start}–L{end})'
            content = f'文件：{self._ws.active_path}\n行号：{start}–{end}\n\n' + cursor.selectedText().replace('\u2029', '\n')
            self._attach_text(key, content, selection=True)
        elif self._ws._preview_kind == 'text' and self._ws.metadata.text().endswith('仅显示前 2 MB'):
            self._ws.host._set_status('文件较大，请选取需要讨论的代码后加入对话', timeout_ms=2600)
        else:
            host = self._ws.host
            if host._input_locked:
                host._set_status('正在执行 Skill，稍候再加入对话', timeout_ms=2200)
                return
            outcome = host._add_files([str(self._ws.active_path)])
            if outcome['locked']:
                host._set_status('正在执行 Skill，稍候再加入对话', timeout_ms=2200)
            elif outcome['added']:
                host._set_status('正在读取文档，完成后可发送' if outcome['pending']
                                 else '已加入当前对话，输入需求后发送', timeout_ms=2200)
            elif outcome['duplicates'] and not outcome['errors']:
                # 不选选区时点第二次曾经完全静默：重复附件直接 continue，
                # 状态又被 _add_files 清空，用户只能看到一模一样的界面。
                host._set_status('该文件已在当前对话中', timeout_ms=2200)

    def _change_source_name(self):
        if self._ws._change_scope == 'turn':
            return '本轮'
        if self._ws._change_scope == 'git':
            return 'Git 未提交'
        return '当前会话'

    @staticmethod
    def _full_patch(row):
        if isinstance(row, ChangeRow):
            return row.patch
        text = row[3]
        return text + '\n' if text and not text.endswith('\n') else text

    def _patch_text(self, *, include_title=True):
        if not self._ws.change_rows:
            return ''
        if getattr(self._ws, '_change_omitted', 0):
            self._ws.host._set_status('部分变更无法完整读取，请刷新或单独复制可用的文件补丁', timeout_ms=4200)
            return ''
        content = ''.join(self._full_patch(row) for row in self._ws.change_rows)
        if not content:
            return ''
        return (self._change_source_name() + '文件变更\n\n' if include_title else '') + content

    def export_patch(self):
        if not self._ws.change_rows or self._ws._root is None:
            self._ws.host._set_status('当前没有可另存的变更', timeout_ms=2200)
            return
        content = self._patch_text(include_title=False)
        if not content:
            return
        name = {
            'session': 'session-changes.patch',
            'git': 'git-changes.patch',
            'turn': 'turn-changes.patch',
        }.get(self._ws._change_scope, 'session-changes.patch')
        target, _ = QFileDialog.getSaveFileName(
            self._ws.host, '另存变更补丁', str(self._ws._root / name), 'Patch (*.patch);;所有文件 (*)')
        if not target:
            return
        try:
            from codepulse.mutations import atomic_write_bytes
            atomic_write_bytes(Path(target), content.encode('utf-8'))
        except OSError as exc:
            self._ws.host._set_status('另存补丁失败：' + str(exc))
        else:
            self._ws.host._set_status('变更已另存为补丁', timeout_ms=2200)

    def attach_changes(self):
        content = self._patch_text()
        if not content:
            return
        self._attach_text(str(self._ws._root / (self._change_source_name() + '变更.patch')), content)

    def _elide_change_header(self):
        from shiboken6 import isValid

        if not isValid(self._ws) or not isValid(getattr(self._ws, 'change_actions', None)):
            return
        raw_title = getattr(self._ws, '_raw_change_title', '')
        if not raw_title:
            return
        raw_dir = getattr(self._ws, '_raw_change_dir', '')
        bar_w = self._ws.change_actions.width()
        if bar_w <= 0 or not self._ws.change_actions.isVisible():
            self._ws._change_file_title.setText(raw_title)
            self._ws._change_file_dir.setText(raw_dir)
            self._ws._change_file_dir.setVisible(bool(raw_dir))
            return
        stats_w = self._ws._change_file_stats.sizeHint().width() if self._ws._change_file_stats.text() else 0
        reserve = 12 + 12 + 16 + 6 + stats_w + 10 + 16 + 4
        avail = max(40, bar_w - reserve)
        title_fm = self._ws._change_file_title.fontMetrics()
        full_title_w = title_fm.horizontalAdvance(raw_title)
        if not raw_dir:
            next_title = title_fm.elidedText(raw_title, Qt.TextElideMode.ElideMiddle, avail)
            next_dir = ''
            show_dir = False
        elif avail <= full_title_w + 20:
            next_title = title_fm.elidedText(raw_title, Qt.TextElideMode.ElideMiddle, avail)
            next_dir = ''
            show_dir = False
        else:
            next_title = raw_title
            next_dir = raw_dir
            show_dir = True
        if self._ws._change_file_title.text() != next_title:
            self._ws._change_file_title.setText(next_title)
        if self._ws._change_file_dir.text() != next_dir:
            self._ws._change_file_dir.setText(next_dir)
        if self._ws._change_file_dir.isVisible() != show_dir:
            self._ws._change_file_dir.setVisible(show_dir)

    def _toggle_active_diff(self):
        from codepulse.desktop.theme import desktop_ui as ui
        with ui.disclosure_batch(self._ws.change_detail_body):
            expanded = not self._ws.diff.isVisible()
            self._ws._active_diff_expanded = expanded
            self._ws.diff.setVisible(expanded)
            self._ws._change_collapsed_spacer.setVisible(not expanded)
            self._ws._change_file_chevron.set_expanded(expanded)

    def _select_change(self, index):
        selected = 0 <= index < len(self._ws.change_rows)
        self._ws.change_detail.setCurrentWidget(self._ws.change_detail_body if selected else self._ws.change_prompt)
        self._ws.open_changed.setEnabled(selected)
        if selected:
            rel_path, added, removed, patch = self._ws.change_rows[index]
            owner_scope = getattr(self._ws, '_rendered_scope', self._ws._change_scope)
            self._ws._scope_selection[owner_scope] = rel_path
            rel_posix = PurePosixPath(str(rel_path).replace('\\', '/'))
            file_changed = getattr(self._ws, '_active_diff_path', None) != rel_path
            self._ws._active_diff_path = rel_path
            if file_changed:
                self._ws._active_diff_expanded = True
            self._ws._change_file_icon.setPixmap(
                icon_pixmap(file_icon_kind(rel_path), theme.token('ink_soft'), self._ws.devicePixelRatioF(), size=16)
            )
            self._ws._raw_change_title = rel_posix.name
            self._ws._raw_change_dir = '' if rel_posix.parent == PurePosixPath('.') else str(rel_posix.parent)
            self._ws._change_file_title.setToolTip(rel_path)
            self._ws._change_file_dir.setToolTip(rel_path)
            parts = ([f'+{added}'] if added else []) + ([f'-{removed}'] if removed else [])
            self._ws._change_file_stats.setText(' '.join(parts))
            self._ws._change_file_stats.updateGeometry()
            self._elide_change_header()
            if self._ws.diff.toPlainText() != patch:
                self._ws.diff.set_patch(patch)
            expanded = bool(getattr(self._ws, '_active_diff_expanded', True))
            self._ws.diff.setVisible(expanded)
            self._ws._change_collapsed_spacer.setVisible(not expanded)
            self._ws._change_file_chevron.set_expanded(expanded)
        else:
            self._ws._active_diff_path = None
            self._ws._raw_change_title = ''
            self._ws._raw_change_dir = ''
            self._ws._change_file_icon.clear()
            self._ws._change_file_title.setText('')
            self._ws._change_file_title.setToolTip('')
            self._ws._change_file_dir.setText('')
            self._ws._change_file_dir.hide()
            self._ws._change_file_stats.setText('')
            self._ws.diff.clear()

