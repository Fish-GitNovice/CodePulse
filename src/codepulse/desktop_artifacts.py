"""Files produced by successful tools, shared by replies and the workbench."""
from pathlib import Path
import json
from .toolnames import canonical_tool_name

from PySide6.QtCore import QEvent, QRect, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPainter
from PySide6.QtWidgets import QApplication, QGridLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from . import desktop_theme as theme
from .desktop_popup import PopupToggle, popup_open
from .desktop_tooltip import anchored_position
from .desktop_typography import text_font


def artifact_path(name, arguments, content, is_error, root):
    name = canonical_tool_name(name)
    if is_error or name not in {'write', 'edit', 'generate_image', 'generate_video', 'browser'}:
        return None
    arguments = arguments if isinstance(arguments, dict) else {}
    raw = arguments.get('path')
    if name == 'browser' and arguments.get('action') not in {'screenshot', 'download'}:
        return None
    if name in {'generate_image', 'generate_video', 'browser'}:
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict) or data.get('status') != 'ok':
            return None
        raw = data.get('path')
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        path = Path(raw).expanduser()
        return (path if path.is_absolute() else Path(root) / path).resolve()
    except (OSError, ValueError):
        return None


def event_artifact(event, root):
    from .agent import Phase
    if event.phase != Phase.END or event.result is None:
        return None
    return artifact_path(event.name, event.arguments, event.result.content, event.result.is_error, root)


def history_artifacts(history, root):
    calls, paths = {}, {}
    for message in history:
        for call in message.tool_uses:
            calls[call.tool_use_id] = call
        for result in message.tool_results:
            call = calls.get(result.tool_use_id)
            if call is None or canonical_tool_name(call.name) not in {'write', 'edit', 'generate_image', 'generate_video', 'browser'}:
                continue
            content, failed = result.content, result.is_error
            try:
                envelope = json.loads(content)
                if isinstance(envelope, dict) and 'content' in envelope:
                    content = envelope['content']
                    failed = failed or envelope.get('is_error', False)
            except (TypeError, ValueError):
                pass
            path = artifact_path(call.name, call.input, content, failed, root)
            if path is not None:
                paths[path] = None
    return list(paths)


def artifact_icon(path):
    from .desktop_workspace_data import IMAGE_SUFFIXES, VIDEO_SUFFIXES
    suffix = path.suffix.lower()
    return ('image_color' if suffix in IMAGE_SUFFIXES else
            'video_color' if suffix in VIDEO_SUFFIXES else
            'markdown_color' if suffix in {'.md', '.markdown'} else
            'code_color' if suffix in {'.py', '.js', '.ts', '.tsx', '.jsx', '.json',
                '.html', '.css', '.sql', '.sh', '.ps1', '.yaml', '.yml', '.toml', '.rs', '.go',
                '.c', '.h', '.cpp', '.java', '.vue', '.svelte'} else 'file_color')


def file_size(path):
    try:
        size = path.stat().st_size
    except OSError:
        return '文件已移动或删除'
    if size < 1000:
        return f'{size} B'
    return f'{size / 1_000_000:.1f} MB' if size >= 1_000_000 else f'{size / 1000:.1f} KB'


def workspace_for(widget):
    while widget is not None:
        workspace = getattr(widget, 'file_workspace', None)
        if workspace is not None:
            return workspace
        widget = widget.parentWidget()
    return None


def open_artifact(widget, path):
    workspace = workspace_for(widget)
    if workspace is None:
        return
    if path.is_file():
        workspace.open_file(path)
    else:
        workspace.host._set_status('文件已移动或删除：' + str(path))


def open_artifact_folder(widget, path):
    folder = Path(path).resolve().parent
    opened = folder.is_dir() and QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
    if not opened:
        workspace = workspace_for(widget)
        if workspace is not None:
            workspace.host._set_status('无法打开文件夹：' + str(folder))
    return bool(opened)


class ArtifactCard(QPushButton):
    def __init__(self, path, parent=None):
        super().__init__(parent)
        self.path = path
        self.size_text = file_size(path)
        self.setObjectName('artifactCard')
        self.setFixedHeight(76)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setToolTip(str(path))
        self.setAccessibleName(f'{path.name}，{self.size_text}')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(lambda: open_artifact(self, self.path))
        self._menu = None
        self._keyboard_focus = False
        self.more_button = QPushButton('⋯', self)
        self.more_button.setObjectName('artifactMore')
        self.more_button.setFixedSize(24, 24)
        self.more_button.setFont(text_font(18))
        self.more_button.setToolTip('更多文件操作')
        self.more_button.setAccessibleName(f'{path.name}，更多文件操作')
        self.more_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        theme.style_widget(self.more_button,
            'QPushButton { background:transparent; color:@muted; border:none;'
            ' border-radius:7px; padding:0; }'
            'QPushButton:hover, QPushButton:focus { background:@selected; color:@ink; }'
            'QPushButton:pressed { background:@border; }')
        self.more_button.clicked.connect(self._show_menu)
        self.more_button.installEventFilter(self)
        self.more_button.hide()
        PopupToggle.attach(self.more_button, lambda: popup_open(self._menu), self._close_menu)

    def _sync_more_visibility(self):
        self.more_button.setVisible(self.isVisible() and (
            self.underMouse() or self._keyboard_focus or self.more_button.hasFocus() or popup_open(self._menu)))

    def enterEvent(self, event):
        super().enterEvent(event)
        self.more_button.show()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._sync_more_visibility()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._keyboard_focus = event.reason() in {
            Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason, Qt.FocusReason.ShortcutFocusReason}
        self._sync_more_visibility()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._keyboard_focus = False
        QTimer.singleShot(0, self, self._sync_more_visibility)

    def eventFilter(self, watched, event):
        if ((watched is self.more_button and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut))
                or (watched is self._menu and event.type() == QEvent.Type.Hide)):
            QTimer.singleShot(0, self, self._sync_more_visibility)
        return super().eventFilter(watched, event)

    def build_menu(self):
        from .desktop_workspace import icon
        from .glass.controls import GlassSessionPopup
        from .desktop_popup import MENU_ROW_STYLE
        menu = GlassSessionPopup(self, [('打开文件夹', lambda: open_artifact_folder(self, self.path))])
        menu.setObjectName('artifactMenu')
        menu.setFixedWidth(200)
        menu.trigger = self.more_button
        row = menu.rows[0]
        row.setObjectName('artifactOpenFolder')
        row.setAccessibleName('打开文件夹')
        # Opening the menu focuses its first action; only pointer hover should
        # paint this action's background, while keyboard activation still works.
        theme.style_widget(row, MENU_ROW_STYLE.replace('QPushButton:hover, QPushButton:focus',
                                                       'QPushButton:hover'))
        row.setIcon(icon('folder_open', theme.token('ink'), self.devicePixelRatioF(), 18))
        row.setIconSize(QSize(18, 18))
        return menu

    def _show_menu(self):
        self._close_menu()
        self.more_button.show()
        self._menu = self.build_menu()
        self._menu.installEventFilter(self)
        anchor = QRect(self.more_button.mapToGlobal(self.more_button.rect().topLeft()), self.more_button.size())
        screen = QApplication.screenAt(anchor.center()) or QApplication.primaryScreen()
        self._menu.move(anchored_position(self._menu.size(), anchor, 'below',
                                         align='end', gap=4, bounds=screen.availableGeometry()))
        self._menu.show()

    def _close_menu(self):
        if popup_open(self._menu):
            self._menu.close()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.more_button.move(max(0, self.width() - 38), (self.height() - self.more_button.height()) // 2)

    def hideEvent(self, event):
        self._close_menu()
        super().hideEvent(event)

    def paintEvent(self, event):
        from .desktop_workspace import icon
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('selected' if self.isDown() else 'hover'))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 14, 14)
            icon(artifact_icon(self.path), theme.token('muted'), self.devicePixelRatioF(), 30).paint(
                painter, QRect(14, 23, 30, 30))
            font = text_font(14)
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(theme.token_color('ink'))
            label = painter.fontMetrics().elidedText(self.path.name, Qt.TextElideMode.ElideMiddle,
                                                     max(0, self.width() - 104))
            painter.drawText(QRect(56, 14, max(0, self.width() - 104), 25), Qt.AlignmentFlag.AlignVCenter, label)
            painter.setFont(text_font(12))
            painter.setPen(theme.token_color('muted'))
            painter.drawText(QRect(56, 41, max(0, self.width() - 104), 22), Qt.AlignmentFlag.AlignVCenter,
                             self.size_text)


class ArtifactPanel(QWidget):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.paths, self.cards = [], []
        self.columns = 0
        self.setMinimumWidth(0)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 10, 0, 0)
        layout.setSpacing(12)
        self.grid = QGridLayout()
        self.grid.setSpacing(10)
        layout.addLayout(self.grid)
        self.all_button = QPushButton()
        self.all_button.setObjectName('artifactShowAll')
        self.all_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.all_button.clicked.connect(self.show_all)
        layout.addWidget(self.all_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.all_button.hide()
        theme.style_widget(self,
            'QPushButton#artifactShowAll { background:transparent; border:0; color:@muted; padding:4px 0; text-align:left; }'
            'QPushButton#artifactShowAll:hover { color:@ink; }')

    def add_path(self, path):
        if path in self.paths:
            for card in self.cards:
                if card.path == path:
                    card.size_text = file_size(path)
                    card.setAccessibleName(f'{path.name}，{card.size_text}')
                    card.update()
            return
        self.paths.append(path)
        if len(self.cards) < 4:
            self.cards.append(ArtifactCard(path, self))
        self.all_button.setText(f'查看所有产物 ({len(self.paths)})  ›')
        self.all_button.setVisible(len(self.paths) > 4)
        self.reflow(force=True)
        self.changed.emit()

    def reflow(self, *, force=False):
        columns = 2 if self.width() >= 440 else 1
        if columns == self.columns and not force:
            return
        self.columns = columns
        for card in self.cards:
            self.grid.removeWidget(card)
        for index, card in enumerate(self.cards):
            self.grid.addWidget(card, index // columns, index % columns)
        self.grid.setColumnStretch(0, 1)
        self.grid.setColumnStretch(1, 1 if columns == 2 else 0)
        self.changed.emit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()

    def show_all(self):
        workspace = workspace_for(self)
        if workspace is not None:
            workspace.show_artifacts(self.paths)
