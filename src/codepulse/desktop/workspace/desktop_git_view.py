"""Source control presentation built from the desktop's existing palette and icons."""
from pathlib import PurePosixPath
import asyncio

from PySide6.QtCore import Qt, QSize, QRectF, Signal, QTimer
from PySide6.QtGui import QPainter, QShortcut, QKeySequence
from PySide6.QtWidgets import QWidget, QFrame, QVBoxLayout, QHBoxLayout, QGridLayout, QPushButton, QLabel, QPlainTextEdit, QLineEdit, QSizePolicy

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import control_font, set_ui_height, ui_px, draw_text_centred
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea
from codepulse.desktop.theme.desktop_popup import PopupToggle, popup_open
from codepulse.git_runtime import GitError, GitRepository
from codepulse.permission.sandbox import PathSandbox


def glyph(name, size=18, dpr=1.0):
    from codepulse.desktop.workspace.desktop_workspace import icon
    return icon(name, theme.token('muted'), dpr, size=size)


class FileButton(QPushButton):
    activated = Signal()

    def __init__(self, path, show_directory=True):
        super().__init__()
        self.path = path
        self.show_directory = show_directory
        self.setAccessibleName(path)
        self.setToolTip(path)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.activated.emit()
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        path = PurePosixPath(self.path)
        with QPainter(self) as painter:
            side = ui_px(16)
            paint_icon(painter, file_icon_kind(path), theme.token('muted'),
                       QRectF(ui_px(2), (self.height() - side) / 2, side, side))
            painter.setFont(control_font(12.5))
            x, available = ui_px(26), max(0, self.width()-ui_px(29))
            directory = str(path.parent) if str(path.parent) != '.' else ''
            if directory and self.show_directory:
                width = min(int(available*.72), painter.fontMetrics().horizontalAdvance(path.name))
            else:
                directory, width = '', available
            title = painter.fontMetrics().elidedText(path.name, Qt.TextElideMode.ElideRight, width)
            painter.setPen(theme.token_color('ink'))
            draw_text_centred(painter, QRectF(x, 0, width, self.height()), title)
            if directory:
                x += width + ui_px(8)
                painter.setFont(control_font(11.5))
                painter.setPen(theme.token_color('muted'))
                directory = painter.fontMetrics().elidedText(directory, Qt.TextElideMode.ElideLeft, max(0, self.width()-x))
                draw_text_centred(painter, QRectF(x, 0, max(0, self.width()-x), self.height()), directory)


class FileRow(QFrame):
    def __init__(self, owner, row, staged):
        super().__init__()
        self.row, self.staged = row, staged
        self.setObjectName('gitFileRow')
        self.setProperty('selected', False)
        set_ui_height(self, 30)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 0, 5, 0)
        layout.setSpacing(4)
        untracked = row['worktree'] == '?'
        # 未跟踪的行不标状态字母、不带目录尾巴：组标题已经写着「未跟踪」，
        # 每行再挂一个 U 和一段被省略号吃掉的目录，只是噪音。
        self.preview = FileButton(row['path'], show_directory=not untracked)
        self.preview.clicked.connect(lambda: owner.preview_file(row, staged))
        self.preview.activated.connect(lambda: owner.file_activated.emit(row['path']))
        layout.addWidget(self.preview, 1)
        if not untracked:
            status = row['index'] if staged else row['worktree']
            label = QLabel(status)
            label.setObjectName('gitFileStatus')
            label.setProperty('kind', 'add' if status in {'?', 'A'} else 'delete' if status == 'D' else 'modify')
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setFixedWidth(ui_px(16))
            layout.addWidget(label)
        self.action = owner.icon_button('minus' if staged else 'plus', '取消暂存' if staged else '暂存此文件', lambda: owner.operate_file(row, staged))
        layout.addWidget(self.action)

    def select(self, selected):
        if self.property('selected') != selected:
            self.setProperty('selected', selected)
            self.style().unpolish(self)
            self.style().polish(self)


class GitView:
    UNTRACKED_PREVIEW = 6

    def build_view(self):
        self.setObjectName('gitSourceControl')
        self.setMinimumWidth(200)
        self.branches, self.remotes, self.commits, self.file_rows = [], [], [], []
        self.remote_name, self.selected, self.popup = '', None, None
        self.expand_untracked = False
        self._pending_preview = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        top = QHBoxLayout()
        top.setContentsMargins(14, 10, 10, 4)
        self.repository = QLabel('源代码管理')
        self.repository.setObjectName('gitRepositoryName')
        self.repository.setTextFormat(Qt.TextFormat.PlainText)
        self.repository.setFont(control_font(12.5))
        self.repository.setMinimumWidth(0)
        self.repository.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(self.repository, 1)
        self.refresh_button = self.icon_button('refresh', '刷新仓库状态', lambda: self.refresh(force=True))
        top.addWidget(self.refresh_button)
        self.more = self.icon_button('more', '更多 Git 操作', self.more_menu)
        top.addWidget(self.more)
        layout.addLayout(top)
        self.branch_row = QWidget()
        branch = QHBoxLayout(self.branch_row)
        branch.setContentsMargins(12, 0, 10, 10)
        self.branch = QPushButton('选择分支')
        self.branch.setObjectName('gitBranchButton')
        self.branch.setMinimumWidth(0)
        self.branch.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.branch.clicked.connect(self.branch_menu)
        self.branch.setIcon(glyph('changes'))
        set_ui_height(self.branch, 28)
        branch.addWidget(self.branch, 1)
        self.sync = QPushButton('同步')
        self.sync.setObjectName('gitQuietButton')
        self.sync.setToolTip('获取 / 拉取 / 推送')
        self.sync.clicked.connect(self.sync_menu)
        set_ui_height(self.sync, 28)
        branch.addWidget(self.sync)
        layout.addWidget(self.branch_row)
        self.commit_area = QWidget()
        commit = self.commit_layout = QGridLayout(self.commit_area)
        commit.setContentsMargins(14, 0, 14, 12)
        commit.setSpacing(8)
        self.message = QPlainTextEdit()
        self.message.setObjectName('gitCommitMessage')
        self.message.setPlaceholderText('提交说明…')
        self.message.setFixedHeight(ui_px(68))
        self.message.setFont(control_font(12.5))
        self.message.setTabChangesFocus(True)
        self.message.textChanged.connect(self._enable)
        commit.addWidget(self.message, 0, 0)
        self.commit = QPushButton('提交')
        self.commit.setObjectName('gitCommitButton')
        self.commit.setToolTip('提交暂存区 · Ctrl+Enter')
        self.commit.clicked.connect(self._commit)
        set_ui_height(self.commit, 32)
        commit.addWidget(self.commit, 1, 0)
        self.commit_shortcut = QShortcut(QKeySequence('Ctrl+Return'), self.message)
        self.commit_shortcut.activated.connect(lambda: self._commit() if self.commit.isEnabled() else None)
        layout.addWidget(self.commit_area)
        self.empty_state = QWidget()
        self.empty_state.setObjectName('gitEmptyState')
        empty = QVBoxLayout(self.empty_state)
        empty.setContentsMargins(24, 8, 24, 24)
        empty.setSpacing(0)
        empty.addStretch(1)
        heading = QLabel('这里还不是 Git 仓库')
        heading.setObjectName('gitEmptyTitle')
        heading.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        empty.addWidget(heading)
        empty.addSpacing(5)
        self.empty_hint = QLabel()
        self.empty_hint.setObjectName('gitMuted')
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        empty.addWidget(self.empty_hint)
        empty.addSpacing(14)
        self.initialize = QPushButton('初始化仓库')
        self.initialize.setObjectName('gitInitializeButton')
        self.initialize.setMinimumWidth(ui_px(96))
        self.initialize.setCursor(Qt.CursorShape.PointingHandCursor)
        self.initialize.clicked.connect(self.initialize_repository)
        empty.addWidget(self.initialize, 0, Qt.AlignmentFlag.AlignHCenter)
        empty.addStretch(1)
        self.empty_state.hide()
        layout.addWidget(self.empty_state, 1)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText('筛选更改文件…')
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self.filter_files)
        self.filter.hide()
        layout.addWidget(self.filter)
        self.scroll = RevealScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.groups = QWidget()
        self.group_layout = QVBoxLayout(self.groups)
        self.group_layout.setContentsMargins(8, 0, 8, 12)
        self.group_layout.setSpacing(2)
        self.scroll.setWidget(self.groups)
        layout.addWidget(self.scroll, 1)
        footer = QWidget()
        footer.setObjectName('gitFooter')
        foot = QVBoxLayout(footer)
        foot.setContentsMargins(14, 9, 14, 10)
        foot.setSpacing(6)
        # 底部只有一行：平时是仓库状态，操作失败时变成红色的一句话，点开才展开
        # Git 原文。原来"状态 + 结果 + 详情"三行叠着，正常操作后就永远占三行。
        self.summary = QPushButton('正在读取仓库…')
        self.summary.setObjectName('gitStatusLine')
        self.summary.setCursor(Qt.CursorShape.PointingHandCursor)
        self.summary.clicked.connect(self.toggle_details)
        foot.addWidget(self.summary)
        self.result = QPlainTextEdit()
        self.result.setObjectName('gitOperationDetails')
        self.result.setReadOnly(True)
        self.result.setFixedHeight(ui_px(90))
        self.result.setMaximumBlockCount(300)
        self.result.hide()
        foot.addWidget(self.result)
        layout.addWidget(footer)
        for button in (self.branch, self.more, self.sync):
            PopupToggle.attach(button, lambda: popup_open(self.popup), lambda: self.popup.close() if self.popup else None)
        set_ui_height(self.initialize, 30)
        self.apply_palette()
        self.render_files()

    def icon_button(self, name, title, callback):
        button = QPushButton()
        button.setObjectName('gitIconButton')
        button.setProperty('glyph', name)
        button.setFixedWidth(ui_px(26))
        set_ui_height(button, 26)
        side = ui_px(15)
        button.setIcon(glyph(name, size=side, dpr=self.devicePixelRatioF()))
        button.setIconSize(QSize(side, side))
        button.setToolTip(title)
        button.setAccessibleName(title)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(callback)
        return button

    def apply_palette(self):
        ui_sans_css = "'Segoe UI', 'Microsoft YaHei UI', 'PingFang SC', 'Resource Han Rounded CN'"
        theme.style_widget(self, f'''
            QWidget#gitSourceControl {{ background:transparent; border:0; font-family:{ui_sans_css}; }}
            #gitSourceControl QLabel {{ color:@ink; background:transparent; border:0; font-family:{ui_sans_css}; font-size:12.5px; font-weight:400; }}
            #gitSourceControl QLabel#gitRepositoryName {{ font-size:12.5px; font-weight:500; }}
            #gitSourceControl QLabel#gitMuted {{ color:@muted; font-size:12px; }}
            #gitSourceControl QPushButton {{ color:@ink; background:transparent; border:0; border-radius:6px; padding:0; font-family:{ui_sans_css}; font-size:12.5px; font-weight:400; }}
            #gitSourceControl QPushButton:hover {{ background:@hover; }}
            #gitSourceControl QPushButton:disabled {{ color:@faint; }}
            #gitSourceControl QPushButton#gitBranchButton {{ text-align:left; color:@ink_soft; padding:0 7px; }}
            #gitSourceControl QPushButton#gitQuietButton {{ color:@muted; padding:0 8px; }}
            #gitSourceControl QPushButton#gitCommitButton {{ background:@checked; color:@checked_ink; font-weight:500; border-radius:7px; }}
            #gitSourceControl QPushButton#gitCommitButton:hover {{ background:@ink_soft; }}
            #gitSourceControl QPushButton#gitCommitButton:disabled {{ background:@selected; color:@faint; }}
            #gitSourceControl QPlainTextEdit#gitCommitMessage {{ background:@field; color:@ink; border:1px solid @line; border-radius:8px; padding:7px 9px; font-family:{ui_sans_css}; font-size:12.5px; }}
            #gitSourceControl QPlainTextEdit#gitCommitMessage:focus {{ border-color:@border_strong; }}
            #gitSourceControl QLineEdit {{ color:@ink; background:@field; border:1px solid @line; border-radius:7px; padding:5px 8px; margin:0 14px 6px; font-size:12.5px; }}
            #gitSourceControl #gitFooter {{ border-top:1px solid @sidebar_border; }}
            #gitSourceControl #gitFileRow {{ border:0; border-radius:6px; background:transparent; }}
            #gitSourceControl #gitFileRow:hover {{ background:@hover; }}
            #gitSourceControl #gitFileRow[selected="true"] {{ background:@selected; }}
            #gitSourceControl #gitFileRow QPushButton:hover {{ background:transparent; }}
            #gitSourceControl #gitFileRow QPushButton#gitIconButton:hover {{ background:@border; }}
            #gitSourceControl QLabel#gitFileStatus {{ font-size:11.5px; font-weight:500; }}
            #gitSourceControl QLabel#gitFileStatus[kind="add"] {{ color:@positive; }}
            #gitSourceControl QLabel#gitFileStatus[kind="delete"] {{ color:@danger_ink; }}
            #gitSourceControl QLabel#gitFileStatus[kind="modify"] {{ color:@muted; }}
            #gitSourceControl QLabel#gitGroupTitle {{ color:@muted; font-size:12px; font-weight:500; }}
            #gitSourceControl QLabel#gitGroupCount {{ color:@muted; background:@selected; border-radius:8px; padding:1px 6px; font-size:11px; }}
            #gitSourceControl QLabel#gitEmptyTitle {{ font-size:13px; font-weight:500; }}
            #gitSourceControl QPushButton#gitInitializeButton {{ background:@checked; color:@checked_ink; border:0; border-radius:7px; font-weight:500; padding:0 16px; font-size:12.5px; }}
            #gitSourceControl QPushButton#gitInitializeButton:hover {{ background:@ink_soft; }}
            #gitSourceControl QPushButton#gitMoreFiles {{ text-align:left; color:@muted; font-size:12px; padding:6px 7px; }}
            #gitSourceControl QPushButton#gitStatusLine {{ text-align:left; color:@muted; font-size:12px; }}
            #gitSourceControl QPushButton#gitStatusLine:hover {{ color:@ink; }}
            #gitSourceControl QPushButton#gitStatusLine[failed="true"] {{ color:@danger_ink; }}
            #gitSourceControl QPlainTextEdit#gitOperationDetails {{ color:@muted; background:@field; border:1px solid @line; border-radius:6px; padding:6px; font-size:11.5px; }}
        ''')
        dpr = self.devicePixelRatioF()
        side = ui_px(15)
        self.branch.setIcon(glyph('changes', size=16, dpr=dpr))
        self.refresh_button.setIcon(glyph('refresh', size=side, dpr=dpr))
        self.more.setIcon(glyph('more', size=side, dpr=dpr))
        for row in self.file_rows:
            row.action.setIcon(glyph('minus' if row.staged else 'plus', size=side, dpr=dpr))
            row.update()
        for button, _enabled in getattr(self, 'group_actions', []):
            button.setIcon(glyph(button.property('glyph'), size=side, dpr=dpr))

    def render_files(self):
        while self.group_layout.count():
            item = self.group_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.file_rows = []
        self.group_actions = []
        files = self.state.get('files', [])
        # 未跟踪单独成组并默认折叠：刚初始化或刚指向一个大目录时，几千个未跟踪
        # 文件铺满整列，真正要处理的修改反而被挤到下面看不见。
        groups = ((True, '已暂存的更改', [row for row in files if row['index'] not in {'.', '?'}], False),
                  (False, '更改', [row for row in files if row['worktree'] not in {'.', '?'}], False),
                  (False, '未跟踪', [row for row in files if row['worktree'] == '?'], True))
        for staged, title, rows, collapsible in groups:
            if not rows:
                # 空组连标题一起省掉：三行「0 / 没有待处理的更改」只是占地方。
                continue
            total = self.state.get('untracked_count', 0) if collapsible else len(rows)
            heading = QWidget()
            line = QHBoxLayout(heading)
            line.setContentsMargins(7, 10, 5, 5)
            caption = QLabel(title)
            caption.setObjectName('gitGroupTitle')
            line.addWidget(caption)
            count = QLabel(f'{total:,}' if total >= 1000 else str(total))
            count.setObjectName('gitGroupCount')
            line.addWidget(count)
            line.addStretch(1)
            action = None
            if not collapsible:
                action = self.icon_button('minus' if staged else 'plus',
                                          '取消全部暂存' if staged else '暂存此组文件',
                                          lambda s=staged: self.operate_all(s))
                action.setEnabled(bool(rows))
                self.group_actions.append((action, bool(rows)))
                line.addWidget(action)
            self.group_layout.addWidget(heading)
            shown = rows[:self.UNTRACKED_PREVIEW] if collapsible and not self.expand_untracked else rows
            for row in shown:
                item = FileRow(self, row, staged)
                self.file_rows.append(item)
                self.group_layout.addWidget(item)
            if collapsible:
                hidden = total - len(shown)
                toggle = QPushButton(f'还有 {hidden:,} 个未跟踪文件 · 展开' if hidden > 0 else '收起未跟踪文件')
                toggle.setObjectName('gitMoreFiles')
                toggle.setCursor(Qt.CursorShape.PointingHandCursor)
                toggle.clicked.connect(self.toggle_untracked)
                self.group_layout.addWidget(toggle)
        if not self.file_rows and self.state:
            clean = QLabel('工作区干净')
            clean.setObjectName('gitMuted')
            clean.setContentsMargins(9, 12, 0, 9)
            self.group_layout.addWidget(clean)
        if self.selected:
            row, staged = self.selected
            match = next((item for item in self.file_rows if item.row['path'] == row['path'] and item.staged == staged), None)
            match = match or next((item for item in self.file_rows if item.row['path'] == row['path']), None)
            self.selected = (match.row, match.staged) if match else None
            if not match:
                self.selection_changed.emit('', False)
        for item in self.file_rows:
            item.select(self.selected == (item.row, item.staged))
        self.group_layout.addStretch(1)
        self.filter_files(self.filter.text())

    def toggle_untracked(self):
        self.expand_untracked = not self.expand_untracked
        self.render_files()

    def toggle_details(self):
        if self.result.toPlainText():
            self.result.setVisible(not self.result.isVisible())

    def filter_files(self, text):
        query = text.strip().casefold()
        for item in self.file_rows:
            item.setVisible(query in item.row['path'].casefold())

    def show_filter(self):
        self.filter.show()
        self.filter.setFocus()

    def set_compact(self, compact):
        if getattr(self, '_compact', None) == compact:
            return
        self._compact = compact
        self.commit_layout.removeWidget(self.message)
        self.commit_layout.removeWidget(self.commit)
        self.commit_layout.addWidget(self.message, 0, 0)
        self.commit_layout.addWidget(self.commit, 0 if compact else 1, 1 if compact else 0)
        self.commit_layout.setColumnStretch(0, 1)
        self.message.setFixedHeight(ui_px(36 if compact else 68))
        self.message.setPlaceholderText('提交说明…' if compact else '提交说明…\nCtrl+Enter 提交暂存区')
        self.commit.setFixedWidth(ui_px(64)) if compact else self.commit.setMaximumWidth(16_777_215)
        self.setMinimumHeight(ui_px(340) if compact else 0)
        QTimer.singleShot(0, self.reveal_selection)

    def reveal_selection(self):
        for item in self.file_rows:
            if self.selected == (item.row, item.staged):
                self.scroll.ensureWidgetVisible(item, 0, ui_px(5))
                break

    def menu(self, anchor, entries):
        from codepulse.glass.controls import GlassSessionPopup
        if popup_open(self.popup):
            self.popup.close()
            return
        self.popup = GlassSessionPopup(anchor, entries, width=236)
        self.popup.show_above(anchor)

    def branch_menu(self):
        entries = [{'title': branch['name'], 'checked': branch['name'] == self.state.get('branch'),
                    'callback': lambda name=branch['name']: self.perform('git_switch', {'name': name})}
                   for branch in self.branches if branch.get('local')]
        self.menu(self.branch, [*entries, (None, None), ('新建分支…', self._create_branch),
                                ('删除分支…', self.delete_branch_dialog)])

    def sync_menu(self):
        entries = [{'title': '远端 · '+remote, 'checked': remote == self.remote_name,
                    'callback': lambda name=remote: setattr(self, 'remote_name', name)} for remote in self.remotes]
        entries += [(None, None)] if entries else []
        entries += [{'title': title, 'enabled': bool(self.remote_name), 'callback': lambda n=name: self._network(n)}
                    for name, title in (('git_fetch', '获取远端更新'), ('git_pull', '拉取（仅快进）'), ('git_push', '推送当前分支'))]
        self.menu(self.sync, [*entries, (None, None), ('添加远端…', self._add_remote),
                              ('移除远端…', self.remove_remote_dialog)])

    def more_menu(self):
        entries = [{'title': title, 'callback': callback, 'enabled': enabled}
                   for title, callback, enabled in [
                       ('提交历史…', self.history_dialog, bool(self.commits)),
                       ('筛选更改文件…', self.show_filter, bool(self.state))]]
        if self.state and not self.state.get('head'):
            # 只在还没有任何提交时出现：这时撤销初始化不可能丢历史。
            entries.append({'title': '撤销初始化…', 'callback': self.undo_repository})
        self.menu(self.more, [*entries, (None, None), ('查看本会话变更', self.session_requested.emit)])

    # ── 历史、分支与远端：全部走表单窗，和其他桌面弹窗共用一套配色 ──────────
    def exec_dialog(self, dialog):
        """单独一层是为了测试能在不显示模态窗的前提下检查内容。"""
        dialog.exec()

    def _choice_dialog(self, title, hint, rows, empty):
        from codepulse.glass.form import FormCard, FormDialog, FormRow
        dialog = FormDialog(self, title, hint=hint, width=384)
        card = FormCard()
        for text, trail, callback in rows:
            if callback is not None:
                # 先关窗再执行：动作失败时的输出要落在面板底部的详情里，不能被
                # 弹出的模态窗盖住。
                callback = lambda run=callback: (dialog.accept(), run())
            trailing = None
            if trail:
                trailing = QLabel(trail)
                trailing.setObjectName('gitCommitHash')
                theme.style_widget(trailing, 'color:@muted; font-size:11px; background:transparent;')
            card.add_row(FormRow(text=text, muted=callback is None, trailing=trailing, on_click=callback))
        if not rows:
            card.add_row(FormRow(text=empty, muted=True))
        dialog.add_body(card)
        dialog.add_footer('取消', dialog.reject)
        self.exec_dialog(dialog)
        return dialog

    def history_dialog(self):
        self._choice_dialog(
            '提交历史', '最近 30 次提交 · 点选后在右侧查看该次改动',
            [(commit['subject'] or '(无提交说明)', commit['hash'][:7],
              lambda c=commit: self.preview_commit(c)) for commit in self.commits],
            '还没有提交')

    def delete_branch_dialog(self):
        current = self.state.get('branch')
        self._choice_dialog(
            '删除本地分支', '只删除已合并的分支；未合并会失败并保留该分支。当前分支不在此列出。',
            [(name, '', lambda n=name: self.perform('git_branch', {'action': 'delete', 'name': n}))
             for name in (branch['name'] for branch in self.branches
                          if branch.get('local') and branch['name'] != current)],
            '没有其他可删除的本地分支')

    def remove_remote_dialog(self):
        self._choice_dialog(
            '移除远端', '只删除本地记录，不会影响远端服务器上的仓库和分支。',
            [(name, '', lambda n=name: self.perform('git_remote', {'action': 'remove', 'name': n}))
             for name in self.remotes],
            '尚未配置远端')

    def _note(self, text):
        from codepulse.glass.surface import label
        note = label(text)
        note.setWordWrap(True)
        theme.style_widget(note, 'color:@muted; font-size:12px; background:transparent;')
        return note

    def _path_card(self, root):
        from codepulse.glass.form import FormCard, FormRow
        from codepulse.desktop.workspace.desktop_file_icons import FOLDER_BODY
        card = FormCard()
        card.add_row(FormRow(icon=FOLDER_BODY, text=str(root), muted=True))
        return card

    def initialize_repository(self):
        """初始化是改目录状态的动作：先说清楚会发生什么，再让人点第二下。"""
        from codepulse.glass.form import FormDialog
        root = self.root
        if root is None:
            return
        dialog = FormDialog(self, '初始化 Git 仓库', width=400,
                            hint=f'在「{root.name}」初始化 Git 仓库。')
        dialog.add_body(self._path_card(root))
        dialog.add_body(self._note('不会改动已有文件，首次提交前可撤销。'))
        dialog.footer.addStretch(1)
        dialog.add_footer('取消', dialog.reject, 'outline')
        dialog.add_footer('初始化', lambda: (dialog.accept(), self.perform('git_init', {})), 'primary')
        self.exec_dialog(dialog)

    def undo_repository(self):
        from codepulse.glass.form import FormDialog
        root = self.root
        if root is None:
            return
        dialog = FormDialog(self, '撤销初始化', width=400,
                            hint='仅删除 .git 目录，保留文件。')
        dialog.add_body(self._path_card(root))
        dialog.add_body(self._note('暂无提交记录，删除后无法恢复。'))
        dialog.footer.addStretch(1)
        dialog.add_footer('取消', dialog.reject, 'outline')
        dialog.add_footer('删除 .git', lambda: (dialog.accept(), self._submit(
            'git_discard', lambda cancel: asyncio.run(
                GitRepository(root, PathSandbox(root)).discard('.')), {})), 'dangerSolid')
        self.exec_dialog(dialog)

    def preview_commit(self, commit):
        if self.root is None or self.busy:
            return
        self.selected = None
        for item in self.file_rows:
            item.select(False)
        self.commit_requested.emit(f"{commit['hash'][:7]}  ·  {commit['subject']}")
        root = self.root

        def show(cancel):
            async def run():
                service = GitRepository(root, PathSandbox(root))
                # 只取提交头 + 补丁：`--stat` 的"文件 | 2 +-"表格在补丁视图里会被
                # 当成增删行着色，读起来是坏的，摘要留给面板底部的计数。
                result = await service.call(root, 'show', '--no-color', '--no-ext-diff', '--no-textconv',
                                            '--patch', '--format=medium', '--end-of-options',
                                            commit['hash'], limit=60000)
                if result.timed_out:
                    raise GitError('timeout', '读取提交改动超时，请稍后重试。')
                if result.exit_code != 0:
                    raise GitError('git_error', result.stderr.decode('utf-8', 'replace') or '无法读取该提交。')
                patch = result.stdout.decode('utf-8', 'replace')
                if result.stdout_truncated:
                    patch += '\n[改动过长，输出已截断]'
                return {'patch': patch, 'output_truncated': result.stdout_truncated}
            return asyncio.run(run())

        self._submit('git_diff', show, {'staged': False, 'paths': []})
        self.summary.setText('正在读取提交改动…')
