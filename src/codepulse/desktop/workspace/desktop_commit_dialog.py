"""Compact commit dialog triggered from the Workspace Changes bar."""
from __future__ import annotations

import asyncio
from pathlib import Path, PurePosixPath

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, QThreadPool, Slot
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPainterPath, QPen, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QSizePolicy, QVBoxLayout,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import draw_sidebar_text, set_ui_height, ui_px
from codepulse.desktop.theme.desktop_ui import draw_chevron, navigation_font
from codepulse.desktop.workspace.desktop_diff import DiffStatsLabel, format_diff_stats
from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob, find_git_root
from codepulse.font_catalog import UI_FONT_STACK_CSS
from codepulse.git_runtime import GitError, GitRepository, execute_git
from codepulse.glass.dialog import DIALOG_EDGE, GlassDialog, ModalScrim, fit_dialog_to_screen
from codepulse.permission.sandbox import PathSandbox, SandboxViolation

DIALOG_WIDTH = 440
_COMMIT_BLUE = '#2f75c3'
_COMMIT_BLUE_HOVER = '#3a82d1'
_COMMIT_BLUE_PRESSED = '#2663a8'
_COMMIT_DIVIDER = QColor(0, 0, 0, 22)


def _pill_half_path(rect: QRectF, *, side: str) -> QPainterPath:
    r = min(rect.width(), rect.height() / 2.0)
    path = QPainterPath()
    if side == 'left':
        path.moveTo(rect.left() + r, rect.top())
        path.lineTo(rect.right(), rect.top())
        path.lineTo(rect.right(), rect.bottom())
        path.lineTo(rect.left() + r, rect.bottom())
        path.arcTo(QRectF(rect.left(), rect.top(), 2.0 * r, rect.height()), 270.0, -180.0)
    else:
        path.moveTo(rect.left(), rect.top())
        path.lineTo(rect.right() - r, rect.top())
        path.arcTo(QRectF(rect.right() - 2.0 * r, rect.top(), 2.0 * r, rect.height()), 90.0, -180.0)
        path.lineTo(rect.left(), rect.bottom())
    path.closeSubpath()
    return path


def _mono_cta_colors(*, hovered: bool = False, pressed: bool = False, enabled: bool = True):
    dark = theme.is_dark()
    if not enabled:
        return theme.token_color('selected'), theme.token_color('faint'), QColor(0, 0, 0, 0)
    if dark:
        if pressed:
            fill = QColor('#d8d9de')
        elif hovered:
            fill = QColor('#ffffff')
        else:
            fill = QColor('#f0f0f2')
        ink = QColor('#111216')
        divider = QColor(0, 0, 0, 40)
    else:
        if pressed:
            fill = QColor('#0e0f11')
        elif hovered:
            fill = QColor('#2d3036')
        else:
            fill = QColor('#1a1c1f')
        ink = QColor('#ffffff')
        divider = QColor(255, 255, 255, 56)
    return fill, ink, divider


class _PillTextButton(QPushButton):
    """Primary monochrome pill button half rendered with grayscale AA text."""

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self._full_pill = False

    def set_full_pill(self, full_pill: bool):
        full_pill = bool(full_pill)
        if self._full_pill != full_pill:
            self._full_pill = full_pill
            self.update()

    def paintEvent(self, event):
        rect = QRectF(self.rect())
        fill, ink, _ = _mono_cta_colors(
            hovered=self.underMouse(),
            pressed=self.isDown(),
            enabled=self.isEnabled(),
        )
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self.isDown() or self.underMouse():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(fill)
                if self._full_pill:
                    radius = rect.height() / 2.0
                    painter.drawRoundedRect(rect, radius, radius)
                else:
                    painter.drawPath(_pill_half_path(rect, side='left'))
            painter.setFont(self.font())
            painter.setPen(ink)
            text_rect = rect if self._full_pill else rect.adjusted(2.0, 0.0, 0.0, 0.0)
            draw_sidebar_text(
                painter,
                text_rect,
                self.text(),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine,
            )


class _PillChevronButton(QPushButton):
    """Right dropdown half of the monochrome split commit pill."""

    def paintEvent(self, event):
        rect = QRectF(self.rect())
        fill, ink, divider = _mono_cta_colors(
            hovered=self.underMouse(),
            pressed=self.isDown(),
            enabled=self.isEnabled(),
        )
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self.isDown() or self.underMouse():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(fill)
                painter.drawPath(_pill_half_path(rect, side='right'))
            painter.fillRect(QRectF(0.0, 7.0, 1.0, max(0.0, rect.height() - 14.0)), divider)
            draw_chevron(
                painter,
                QPointF(rect.center().x() - 1.0, rect.center().y()),
                direction='down',
                size=2.9,
                color=ink,
            )


class CommitSplitButton(QFrame):
    """High-contrast monochrome split pill (`提交 | ⌄`) aligned with CodePulse's minimal chrome."""

    def __init__(self, on_commit, on_menu, parent=None):
        super().__init__(parent)
        self.setObjectName('workspaceCommitBtn')
        set_ui_height(self, 28)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)

        self.primary_button = _PillTextButton('提交', self)
        self.primary_button.setFont(navigation_font(12, 500))
        self.primary_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.primary_button.setToolTip('提交更改')
        self.primary_button.setFixedWidth(ui_px(48))
        self.primary_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.primary_button.clicked.connect(on_commit)
        row.addWidget(self.primary_button)

        self.dropdown_button = _PillChevronButton('', self)
        self.dropdown_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dropdown_button.setToolTip('更多操作')
        self.dropdown_button.setFixedWidth(ui_px(24))
        self.dropdown_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.dropdown_button.clicked.connect(on_menu)
        row.addWidget(self.dropdown_button)
        self._dropdown_visible = True

    def set_dropdown_visible(self, visible: bool):
        visible = bool(visible)
        if self._dropdown_visible == visible:
            return
        self._dropdown_visible = visible
        self.dropdown_button.setVisible(visible)
        self.primary_button.set_full_pill(not visible)
        self.primary_button.setFixedWidth(ui_px(48) if visible else ui_px(58))
        self.updateGeometry()
        self.update()

    def paintEvent(self, event):
        rect = QRectF(self.rect())
        radius = rect.height() / 2.0
        fill, _, _ = _mono_cta_colors(enabled=self.isEnabled())
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(rect, radius, radius)

    def click(self):
        self.primary_button.click()


class _BlueCheckBox(QCheckBox):
    """Checkbox with a crisp rounded indicator matching the commit dialog design."""

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(navigation_font(12.5, 500))

    def sizeHint(self):
        fm = self.fontMetrics()
        return QSize(ui_px(24) + round(fm.horizontalAdvance(self.text())) + 6, ui_px(24))

    def paintEvent(self, event):
        box_size = float(ui_px(15))
        box_y = (self.height() - box_size) / 2.0
        box_rect = QRectF(1.0, box_y, box_size, box_size)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self.isChecked():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(_COMMIT_BLUE))
                painter.drawRoundedRect(box_rect, 4.0, 4.0)
                check = QPainterPath()
                check.moveTo(box_rect.left() + box_size * 0.24, box_rect.top() + box_size * 0.52)
                check.lineTo(box_rect.left() + box_size * 0.43, box_rect.top() + box_size * 0.72)
                check.lineTo(box_rect.left() + box_size * 0.77, box_rect.top() + box_size * 0.30)
                pen = QPen(QColor('#ffffff'), max(1.5, box_size * 0.13))
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPath(check)
            else:
                painter.setPen(QPen(theme.token_color('border_strong'), 1.2))
                painter.setBrush(theme.token_color('field'))
                painter.drawRoundedRect(box_rect, 4.0, 4.0)

            painter.setFont(self.font())
            painter.setPen(theme.token_color('ink_soft' if self.isEnabled() else 'faint'))
            text_left = box_rect.right() + float(ui_px(8))
            draw_sidebar_text(
                painter,
                QRectF(text_left, 0.0, max(0.0, self.width() - text_left), float(self.height())),
                self.text(),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine,
            )


def auto_commit_message(change_rows) -> str:
    """Generate a concise fallback commit message when the input box is left blank."""
    names = [PurePosixPath(str(row[0]).replace('\\', '/')).name for row in (change_rows or []) if row and row[0]]
    if not names:
        return 'Update workspace changes'
    if len(names) == 1:
        added = int(change_rows[0][1] or 0)
        removed = int(change_rows[0][2] or 0)
        verb = 'Add' if added and not removed else 'Remove' if removed and not added else 'Update'
        return f'{verb} {names[0]}'
    preview = ', '.join(names[:2])
    if len(names) > 2:
        return f'Update {preview} and {len(names) - 2} more files'
    return f'Update {preview}'


class CommitDialog(GlassDialog):
    """Minimal, high-craft modal commit dialog with branch pill and diff summary."""

    corner_radius = 16

    def __init__(self, workspace, root: Path, change_rows, *, amend: bool = False):
        host = workspace.window()
        super().__init__(host, acrylic=False)
        self.setObjectName('commitDialog')
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.set_responsive_width(DIALOG_WIDTH, scale_ui_px=False, min_floor=340)
        self._keep_centered = False
        self._workspace = workspace
        self._root = Path(root).resolve()
        self._change_rows = list(change_rows or [])
        self._amend = bool(amend)
        self._busy = False
        self._dismissed = False
        self._serial = 0
        self._jobs = {}
        self._branch_name = 'main'
        self._is_repo = False
        self._has_head = False
        self._placed = False
        self._scrim = None

        QShortcut(QKeySequence('Esc'), self, activated=self.reject)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 18)
        outer.setSpacing(0)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 8)
        head.setSpacing(8)
        self.title_label = QLabel('追加提交' if self._amend else '提交更改', self)
        self.title_label.setObjectName('commitDialogTitle')
        self.title_label.setFont(navigation_font(15, 500))
        head.addWidget(self.title_label, 1)
        self.close_button = QPushButton(self)
        self.close_button.setObjectName('commitDialogClose')
        self.close_button.setFixedSize(26, 26)
        self.close_button.setIconSize(QSize(14, 14))
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setToolTip('关闭 · Esc')
        self.close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_button.clicked.connect(self.reject)
        head.addWidget(self.close_button)
        outer.addLayout(head)

        from codepulse.desktop.workspace.desktop_workspace_widgets import CrispTextLabel
        summary = QHBoxLayout()
        summary.setContentsMargins(0, 0, 0, 14)
        summary.setSpacing(10)
        branch_pill = QFrame(self)
        branch_pill.setObjectName('commitBranchPill')
        branch_pill.setFixedHeight(ui_px(22))
        branch_row = QHBoxLayout(branch_pill)
        branch_row.setContentsMargins(8, 0, 9, 0)
        branch_row.setSpacing(5)
        self._branch_icon = QLabel(branch_pill)
        self._branch_icon.setFixedSize(13, 13)
        branch_row.addWidget(self._branch_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self.branch_label = CrispTextLabel('main', branch_pill, role='ink_soft')
        self.branch_label.setObjectName('commitBranchLabel')
        self.branch_label.setFont(navigation_font(12, 500))
        branch_row.addWidget(self.branch_label, 0, Qt.AlignmentFlag.AlignVCenter)
        summary.addWidget(branch_pill, 0, Qt.AlignmentFlag.AlignVCenter)

        count = len(self._change_rows)
        added = sum(int(row[1] or 0) for row in self._change_rows)
        removed = sum(int(row[2] or 0) for row in self._change_rows)
        stats_text = format_diff_stats(added, removed, file_count=count)
        if not stats_text:
            stats_text = '修改最近一次提交' if self._amend else '暂无待提交变更'
        self.stats_label = DiffStatsLabel(stats_text, self)
        self.stats_label.setObjectName('commitStatsLabel')
        self.stats_label.setFont(navigation_font(12, 500))
        self.stats_label.setFixedHeight(ui_px(22))
        summary.addWidget(self.stats_label, 0, Qt.AlignmentFlag.AlignVCenter)
        summary.addStretch(1)
        outer.addLayout(summary)

        self.message = QPlainTextEdit(self)
        self.message.setObjectName('commitMessageInput')
        self.message.setFont(navigation_font(13, 400))
        self.message.setPlaceholderText('描述您的更改，或留空以自动生成')
        self.message.setFixedHeight(ui_px(96))
        self.message.setTabChangesFocus(True)
        outer.addWidget(self.message)

        self.error_label = QLabel('', self)
        self.error_label.setObjectName('commitErrorLabel')
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        outer.addWidget(self.error_label)

        outer.addSpacing(14)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(8)
        self.include_unstaged = _BlueCheckBox('包含未暂存的更改', self)
        self.include_unstaged.setObjectName('commitIncludeUnstaged')
        self.include_unstaged.setChecked(True)
        footer.addWidget(self.include_unstaged, 0, Qt.AlignmentFlag.AlignVCenter)
        footer.addStretch(1)

        self.cancel_button = QPushButton('取消', self)
        self.cancel_button.setObjectName('commitCancelBtn')
        self.cancel_button.setFont(navigation_font(12.5, 500))
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self.cancel_button, 32)
        self.cancel_button.clicked.connect(self.reject)
        footer.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.submit_button = QPushButton('追加提交' if self._amend else '提交', self)
        self.submit_button.setObjectName('commitSubmitBtn')
        self.submit_button.setFont(navigation_font(12.5, 500))
        self.submit_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.submit_button.setToolTip('提交 · Ctrl+Enter')
        set_ui_height(self.submit_button, 32)
        self.submit_button.clicked.connect(self._submit)
        footer.addWidget(self.submit_button, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(footer)

        shortcut = QShortcut(QKeySequence('Ctrl+Return'), self.message)
        shortcut.activated.connect(self._submit)
        enter_shortcut = QShortcut(QKeySequence('Ctrl+Enter'), self.message)
        enter_shortcut.activated.connect(self._submit)

        self.apply_palette()
        self._review = None
        self.include_unstaged.toggled.connect(self._refresh_review_stats)
        self.submit_button.setEnabled(False)
        self._probe_repository()

    def apply_palette(self):
        from codepulse.desktop.workspace.desktop_workspace import icon, icon_pixmap

        dark = theme.is_dark()
        sheet = theme.token('sheet')
        ink = theme.token('ink')
        ink_soft = theme.token('ink_soft')
        border = theme.token('border')
        hover = theme.token('hover')
        selected = theme.token('selected')
        text_selection = theme.token('text_selection')
        text_selection_ink = theme.token('text_selection_ink')
        faint = theme.token('faint')
        danger_ink = theme.token('danger_ink')
        field_bg = theme.token('sheet_alt') if dark else '#f7f7f7'
        field_border = theme.token('border_strong') if dark else '#dfdfdf'
        field_focus = 'rgba(91, 141, 239, 0.58)' if dark else 'rgba(47, 117, 195, 0.62)'
        pill_bg = theme.token('hover') if dark else '#f3f3f3'
        pill_border = theme.token('border') if dark else '#e4e4e4'
        cancel_bg = theme.token('hover') if dark else '#f3f3f3'
        cancel_hover = theme.token('sidebar_action_hover') if dark else '#ececec'
        ui_sans_css = UI_FONT_STACK_CSS
        theme.apply_stylesheet(self, f'''
            QDialog#commitDialog {{ background:{sheet}; border:1px solid {border}; border-radius:16px; font-family:{ui_sans_css}; }}
            #commitDialog QLabel {{ background:transparent; color:{ink}; font-family:{ui_sans_css}; }}
            #commitDialog QLabel#commitDialogTitle {{ font-size:15px; font-weight:500; color:{ink}; }}
            #commitDialog QFrame#commitBranchPill {{ background:{pill_bg}; border:1px solid {pill_border}; border-radius:7px; }}
            #commitDialog QLabel#commitBranchLabel {{ font-size:12px; font-weight:500; color:{ink_soft}; }}
            #commitDialog QLabel#commitErrorLabel {{ font-size:12px; color:{danger_ink}; padding-top:8px; }}
            #commitDialog QPushButton#commitDialogClose {{ background:transparent; border:0; border-radius:13px; padding:0; }}
            #commitDialog QPushButton#commitDialogClose:hover {{ background:{hover}; }}
            #commitDialog QPlainTextEdit#commitMessageInput {{
                background:{field_bg}; color:{ink}; border:1px solid {field_border};
                border-radius:10px; padding:10px 12px; font-family:{ui_sans_css}; font-size:13px;
                selection-background-color:{text_selection}; selection-color:{text_selection_ink};
            }}
            #commitDialog QPlainTextEdit#commitMessageInput:focus {{
                border:1px solid {field_focus};
            }}
            #commitDialog QPushButton#commitCancelBtn {{
                background:{cancel_bg}; color:{ink_soft}; border:1px solid {pill_border}; border-radius:9px; padding:0 14px;
            }}
            #commitDialog QPushButton#commitCancelBtn:hover {{ background:{cancel_hover}; color:{ink}; }}
            #commitDialog QPushButton#commitSubmitBtn {{
                background:{_COMMIT_BLUE}; color:#ffffff; border:0; border-radius:9px; padding:0 16px; font-weight:500;
            }}
            #commitDialog QPushButton#commitSubmitBtn:hover {{ background:{_COMMIT_BLUE_HOVER}; }}
            #commitDialog QPushButton#commitSubmitBtn:pressed {{ background:{_COMMIT_BLUE_PRESSED}; }}
            #commitDialog QPushButton#commitSubmitBtn:disabled {{ background:{selected}; color:{faint}; }}
        ''')
        dpr = self.devicePixelRatioF()
        self.close_button.setIcon(icon('close', theme.token('muted'), dpr, size=14))
        self._branch_icon.setPixmap(icon_pixmap('changes', theme.token('muted'), dpr, size=13))

    def showEvent(self, event):
        if self._scrim is None:
            host = self.parentWidget().window() if self.parentWidget() is not None else None
            self._scrim = ModalScrim.attach(host)
        super().showEvent(event)
        if not self._placed:
            host = self.parentWidget().window() if self.parentWidget() is not None else None
            if host is not None and host.isVisible():
                center = host.frameGeometry().center()
            else:
                screen = self.screen()
                center = screen.availableGeometry().center() if screen is not None else QPoint(0, 0)
            self.move(center - QPoint(self.width() // 2, self.height() // 2))
            fit_dialog_to_screen(self, edge=DIALOG_EDGE)
            self._placed = True
        self.message.setFocus()

    def _cancel_jobs(self):
        self._dismissed = True
        for job in self._jobs.values():
            job.cancelled.set()
        self._jobs.clear()
        if self._scrim is not None:
            self._scrim.release()
            self._scrim = None

    def done(self, result):
        self._cancel_jobs()
        super().done(result)

    def closeEvent(self, event):
        self._cancel_jobs()
        super().closeEvent(event)

    def _run_job(self, kind: str, fn):
        if self._dismissed:
            return
        self._serial += 1
        ticket = self._serial
        job = WorkspaceJob(kind, ticket, fn)
        self._jobs[ticket] = job
        job.signals.completed.connect(self._completed)
        QThreadPool.globalInstance().start(job)

    def _probe_repository(self):
        root = self._root
        want_message = self._amend

        async def probe():
            sandbox_root = find_git_root(root) or root
            service = GitRepository(root, PathSandbox(sandbox_root))
            try:
                repo = await service.root('.')
            except (GitError, SandboxViolation):
                return {'is_repo': False, 'branch': 'main', 'has_head': False, 'last_message': ''}
            state = await service.status(repo, review=True)
            has_head = bool(state.get('head'))
            last_message = ''
            if want_message and has_head:
                try:
                    last_message = (await service.text(repo, 'log', '-1', '--pretty=%B', state['head'])).rstrip('\n')
                except GitError:
                    last_message = ''
            return {
                'is_repo': True,
                'branch': state.get('branch') or 'main',
                'has_head': has_head,
                'review': state['review'],
                'last_message': last_message,
            }

        self._run_job('probe', lambda _cancel: asyncio.run(probe()))

    def _review_rows(self):
        if self._review is None:
            return self._change_rows
        _, staged, working = self._review
        names = dict.fromkeys(item[1] for item in staged)
        if self.include_unstaged.isChecked():
            names.update(dict.fromkeys(item[0] for item in working))
        known = {str(row[0]).replace('\\', '/'): row for row in self._change_rows}
        return [known.get(name, (name, 0, 0)) for name in names]

    def _refresh_review_stats(self):
        if self._review is None:
            return
        rows = self._review_rows()
        # Workspace line counts may include unstaged edits or only one session.
        # Show them only when they cover exactly the selected scope.
        original = {str(row[0]).replace('\\', '/') for row in self._change_rows}
        exact = self.include_unstaged.isChecked() and original == {str(row[0]).replace('\\', '/') for row in rows}
        added = sum(int(row[1] or 0) for row in rows) if exact else 0
        removed = sum(int(row[2] or 0) for row in rows) if exact else 0
        self.stats_label.setText(format_diff_stats(added, removed, file_count=len(rows)) or
                                 ('修改最近一次提交' if self._amend else '0 个文件'))

    def _submit(self):
        if self._busy or self._dismissed or not self.submit_button.isEnabled():
            return
        review = self._review
        self._busy = True
        self.error_label.hide()
        self.submit_button.setEnabled(False)
        self.submit_button.setText('正在追加提交…' if self._amend else '正在提交…')
        root = self._root
        include_unstaged = self.include_unstaged.isChecked()
        amend = self._amend
        raw_message = self.message.toPlainText().strip()
        commit_msg = raw_message or auto_commit_message(self._review_rows())

        async def perform():
            sandbox = PathSandbox(find_git_root(root) or root)
            service = GitRepository(root, sandbox)
            try:
                repo = await service.root('.')
            except GitError as exc:
                if exc.code != 'not_a_repository' or amend or review is not None:
                    raise
                init_res = await execute_git('git_init', {'path': '.', 'branch': 'main'}, root, sandbox)
                if init_res.get('exit_code', 1) != 0:
                    raise GitError('git_error', init_res.get('stderr') or '初始化 Git 仓库失败') from exc
                repo = await service.root('.')
            else:
                if review is None:
                    raise GitError('git_changed', '仓库已变化，请重新打开提交窗口。')
            service._exclude_internal_paths(repo)
            state = await service.status(repo, review=True)
            if state['conflict_count']:
                raise GitError('git_conflict', '请先解决合并冲突并手动暂存已解决的文件。')
            current = state['review']
            if review is not None and (review[:2] != current[:2] or (include_unstaged and review[2] != current[2])):
                raise GitError('git_changed', '分支、提交或文件已变化，请重新打开提交窗口核对。')
            if include_unstaged and current[2]:
                # A literal path list excludes files created after the comparison.
                names = [name for name, _, _ in current[2]]
                if any(path.endswith('/') for path in names):
                    raise GitError('git_changed', '无法逐项核对未跟踪文件，请手动暂存后提交。')
                await service.text(repo, 'add', '--pathspec-from-file=-', '--pathspec-file-nul',
                                   literal_pathspecs=True, read_only=False, allow_hooks=False,
                                   stdin=('\0'.join(names) + '\0').encode('utf-8'), timeout=60)
            if amend:
                commit_res = await service.amend_commit(repo, commit_msg, expected_ref=current[0])
            else:
                commit_res = await service.execute('git_commit', {'message': commit_msg}, expected_ref=current[0])
            if commit_res.get('exit_code', 1) != 0:
                detail = (commit_res.get('stderr') or commit_res.get('stdout') or '').strip()
                raise GitError('git_error', detail or ('追加提交失败' if amend else '提交失败'))
            return commit_res

        self._run_job('commit', lambda _cancel: asyncio.run(perform()))

    @Slot(object)
    def _completed(self, payload):
        kind, ticket, value, error = payload
        self._jobs.pop(ticket, None)
        if self._dismissed or not isValid(self):
            return
        if kind == 'probe':
            if error:
                self.error_label.setText(str(error))
                self.error_label.show()
                return
            if isinstance(value, dict):
                self._review = value.get('review')
                self._refresh_review_stats()
                self.submit_button.setEnabled(True)
                self._is_repo = bool(value.get('is_repo'))
                self._has_head = bool(value.get('has_head'))
                self._branch_name = str(value.get('branch') or 'main')
                self.branch_label.setText(self._branch_name)
                if self._amend:
                    if not (self._is_repo and self._has_head):
                        self.submit_button.setEnabled(False)
                        self.error_label.setText('当前分支尚无提交记录，无法追加提交')
                        self.error_label.show()
                    elif value.get('last_message') and not self.message.toPlainText().strip():
                        self.message.setPlainText(str(value['last_message']))
                elif not self._is_repo:
                    self.branch_label.setToolTip('将初始化 Git')
            return

        self._busy = False
        self.submit_button.setEnabled(True)
        self.submit_button.setText('追加提交' if self._amend else '提交')
        if error:
            self.error_label.setText(str(error))
            self.error_label.show()
            return
        status = (value or {}).get('status') if isinstance(value, dict) else None
        branch = (status or {}).get('branch') or self._branch_name
        if hasattr(self._workspace, 'on_git_mutated'):
            self._workspace.on_git_mutated()
        else:
            self._workspace.refresh()
            if hasattr(self._workspace, '_refresh_commit_menu_state'):
                self._workspace._refresh_commit_menu_state()
        host = getattr(self._workspace, 'host', None)
        if host is not None and hasattr(host, '_set_status'):
            verb = '已追加提交到 ' if self._amend else '已提交到 '
            host._set_status(verb + branch, timeout_ms=2600)
        self.accept()
