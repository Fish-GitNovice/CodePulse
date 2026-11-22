"""独立 Git 窗口：把项目进度提交到远端仓库。

「变更」页只负责看改动（本会话改了哪些文件 + 逐文件 diff），提交这件事单独
开一扇窗：这里才有初始化仓库、暂存、提交、远端、分支、历史和推送。

窗口是 `GlassDialog`（非模态、可从属主窗拖走），左侧是现成的 `GitControls`，
右侧补上它原来靠工作区提供的 diff 视图——面板自己只发 `patch_ready`，原先
那段「显示补丁」的逻辑长在 `FileWorkspace` 里，搬到独立窗口后必须由窗口自己
承担，否则点文件没反应。
"""
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPlainTextEdit,
                               QPushButton, QSplitter, QVBoxLayout, QWidget)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import (control_font, set_ui_height,
                                                        text_font)
from codepulse.desktop.workspace.desktop_git_controls import GitControls
from codepulse.glass.dialog import DIALOG_EDGE, GlassDialog, fit_dialog_to_screen

WINDOW_MIN_WIDTH = 640
WINDOW_MIN_HEIGHT = 460
WINDOW_WIDTH = 920
WINDOW_HEIGHT = 640
PANEL_WIDTH = 340


class GitTitleBar(QFrame):
    """窗口自己的标题条：项目名 + 关闭。拖动整条都能挪窗口。"""

    def __init__(self, window):
        super().__init__(window)
        self.setObjectName('gitTitleBar')
        set_ui_height(self, 40)
        self._drag_origin = None
        self._window_origin = None
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 0, 8, 0)
        row.setSpacing(8)
        title = QLabel('Git')
        title.setObjectName('gitTitleText')
        row.addWidget(title)
        divider = QLabel('·')
        divider.setObjectName('gitProjectText')
        row.addWidget(divider)
        self.project = QLabel()
        self.project.setObjectName('gitProjectText')
        self.project.setTextFormat(Qt.TextFormat.PlainText)
        row.addWidget(self.project, 1)
        self.close_button = QPushButton('×')
        self.close_button.setObjectName('gitClose')
        self.close_button.setFixedSize(30, 30)
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setToolTip('关闭 Git 窗口 · Esc')
        self.close_button.setAccessibleName('关闭 Git 窗口')
        self.close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_button.setAutoDefault(False)
        self.close_button.clicked.connect(window.reject)
        row.addWidget(self.close_button)

    def set_project(self, name):
        self.project.setText(name or '')

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.globalPosition().toPoint()
            self._window_origin = self.window().pos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            delta = event.globalPosition().toPoint() - self._drag_origin
            fit_dialog_to_screen(self.window(), position=self._window_origin + delta)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = self._window_origin = None
            event.accept()
            return
        super().mouseReleaseEvent(event)


class GitWindow(GlassDialog):
    """非模态、可复用的 Git 窗口；同一个项目只开一扇。"""

    corner_radius = 12

    def __init__(self, host, *, open_file=None):
        super().__init__(host, acrylic=False)
        self.setObjectName('gitWindow')
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.set_responsive_size(WINDOW_WIDTH, WINDOW_HEIGHT, scale_ui_px=False,
                                 min_floor_w=360, min_floor_h=280)
        self._keep_centered = False
        QShortcut(QKeySequence('Esc'), self, activated=self.reject)
        self._host = host.window()
        self._open_file = open_file
        self._root = None
        self._placed = False
        self.dark = theme.is_dark()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(1, 1, 1, 1)
        outer.setSpacing(0)
        self.title_bar = GitTitleBar(self)
        outer.addWidget(self.title_bar)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setHandleWidth(1)
        self.splitter.setChildrenCollapsible(False)
        self.controls = GitControls(self.splitter)
        self.controls.setMinimumWidth(180)
        self.splitter.addWidget(self.controls)

        detail = QWidget()
        detail.setObjectName('gitDetail')
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(0)
        self.detail_title = QLabel('选择一个文件查看改动')
        self.detail_title.setObjectName('gitDetailTitle')
        self.detail_title.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_title.setMinimumWidth(0)
        self.detail_title.setContentsMargins(14, 9, 14, 9)
        detail_layout.addWidget(self.detail_title)
        self.diff = QPlainTextEdit()
        self.diff.setObjectName('gitDiff')
        self.diff.setReadOnly(True)
        self.diff.setFont(text_font(13, mono=True))
        self.diff.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.diff.setPlaceholderText('暂存或提交之后，这里会显示逐行改动')
        detail_layout.addWidget(self.diff, 1)
        self.splitter.addWidget(detail)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([PANEL_WIDTH, WINDOW_WIDTH - PANEL_WIDTH])
        outer.addWidget(self.splitter, 1)

        self.controls.changed.connect(self._sync_title)
        self.controls.patch_ready.connect(self.show_patch)
        self.controls.selection_changed.connect(self._selection)
        self.controls.commit_requested.connect(self._commit_title)
        self.controls.file_activated.connect(self._activate)
        self.apply_palette()

    # ── 生命周期 ────────────────────────────────────────────────
    def set_root(self, root):
        self._root = root
        self.title_bar.set_project(getattr(root, 'name', '') or str(root or ''))
        self.title_bar.project.setToolTip(str(root or ''))
        self.detail_title.setText('选择一个文件查看改动')
        self.diff.clear()
        self.controls.set_root(root)

    def apply_palette(self):
        self.dark = theme.is_dark()
        theme.style_widget(self, '''
            QWidget#gitWindow { background:@sheet; }
            QWidget#gitWindow QFrame#gitTitleBar { background:transparent; border:0; border-bottom:1px solid @divider; }
            QLabel#gitTitleText { color:@ink; font-weight:700; font-size:13px; }
            QLabel#gitProjectText { color:@muted; font-size:12px; }
            QPushButton#gitClose { background:transparent; border:0; border-radius:7px; color:@muted; font-size:16px; }
            QPushButton#gitClose:hover { background:@hover; color:@ink; }
            QWidget#gitDetail { background:transparent; }
            QLabel#gitDetailTitle { color:@muted; font-size:12px; border-bottom:1px solid @divider; }
            QPlainTextEdit#gitDiff { background:transparent; border:0; padding:10px 12px; color:@ink; }
            QSplitter::handle { background:@divider; }
        ''')
        self.controls.apply_palette()
        self.diff.setFont(text_font(13, mono=True))
        self.title_bar.close_button.setFont(control_font(15))

    def showEvent(self, event):
        super().showEvent(event)
        if self.dark != theme.is_dark():
            self.apply_palette()
        if not self._placed:
            host = self._host
            if host is not None and host.isVisible():
                center = host.frameGeometry().center()
            else:
                screen = self.screen()
                center = screen.availableGeometry().center() if screen is not None else QPoint(0, 0)
            self.move(center - QPoint(self.width() // 2, self.height() // 2))
            fit_dialog_to_screen(self, edge=DIALOG_EDGE)
            self._placed = True
        self.controls.refresh(force=True)

    # ── 右侧 diff ───────────────────────────────────────────────
    def show_patch(self, patch):
        self.splitter.widget(1).show()
        self.diff.setPlainText(patch)

    def _commit_title(self, title):
        self.detail_title.setText(title or '提交改动')
        self.detail_title.setToolTip(title or '')
        self.diff.clear()

    def _selection(self, path, staged):
        if not path:
            self.detail_title.setText('选择一个文件查看改动')
            self.detail_title.setToolTip('')
            self.diff.clear()
            return
        label = path + ('  ·  暂存区' if staged else '  ·  工作区')
        self.detail_title.setText(label)
        self.detail_title.setToolTip(path)
        self.diff.clear()

    def _activate(self, path):
        if self._open_file is not None and self._root is not None:
            target = self._root / path
            if target.is_file():
                self._open_file(target)

    def _sync_title(self):
        name = getattr(self._root, 'name', '') if self._root is not None else ''
        count = self.controls.state.get('staged_count', 0) + self.controls.state.get(
            'unstaged_count', 0) + self.controls.state.get('untracked_count', 0)
        self.title_bar.set_project(f'{name} · {count} 个文件待处理' if count else name)


def open_git_window(workspace, root):
    """工作区共用的入口：一个项目只留一扇窗，重复打开只把它提到前面。"""
    window = getattr(workspace, '_git_window', None)
    try:
        alive = window is not None and window.isVisible()
    except RuntimeError:
        alive = False
    if not alive:
        window = GitWindow(workspace.window(), open_file=lambda path: workspace.open_file(path))
        workspace._git_window = window
    window.set_root(root)
    window.show()
    window.raise_()
    window.activateWindow()
    return window
