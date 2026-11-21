"""产物卡片与面板：把用户要的成品展示出来、点开、定位。

「谁是产物」的判定在 :mod:`artifacts`（不依赖 Qt，后台定时任务也要用）；
这里只管界面——卡片、网格、图标、打开文件。
"""
from pathlib import Path

from PySide6.QtCore import QEvent, QRect, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPainter
from PySide6.QtWidgets import QApplication, QGridLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.artifacts import (ARTIFACT_TOOLS, IMPLICIT_ARTIFACT_TOOLS, artifact_path, history_artifact_entries,
                        history_artifacts, verification_note)
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_typography import draw_text_centred, control_font

__all__ = ['ARTIFACT_TOOLS', 'IMPLICIT_ARTIFACT_TOOLS', 'ArtifactCard', 'ArtifactPanel', 'artifact_icon',
           'artifact_note', 'artifact_path', 'event_artifact', 'file_size', 'history_artifact_entries',
           'history_artifacts', 'open_artifact', 'open_artifact_folder', 'workspace_for']


def event_artifact(event, root):
    from codepulse.agent import ToolPhase
    if event.phase != ToolPhase.END or event.result is None:
        return None
    return artifact_path(event.name, event.arguments, event.result.content, event.result.is_error, root)


def artifact_note(event):
    """Keep verification metadata for internal state and history restoration."""
    if event.result is None:
        return ''
    return verification_note(event.result.content)


def artifact_icon(path):
    # 和文件树共用一份判定：同一个 .docx 在侧栏和产物卡片上必须是同一个图标。
    from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
    return file_icon_kind(path)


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
    def __init__(self, path, parent=None, note=''):
        super().__init__(parent)
        self.path = path
        self.size_text = file_size(path)
        self.note = note
        self.setObjectName('artifactCard')
        from codepulse.desktop.theme.desktop_typography import set_ui_height
        set_ui_height(self, 80)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setToolTip(str(path))
        self.setAccessibleName(f'{path.name}，{self.size_text}')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.clicked.connect(lambda: open_artifact(self, self.path))
        self._menu = None
        self._keyboard_focus = False
        self.more_button = QPushButton('⋯', self)
        self.more_button.setObjectName('artifactMore')
        self.more_button.setFixedSize(24, 24)
        self.more_button.setFont(control_font(18))
        self.more_button.setToolTip('更多文件操作')
        self.more_button.setAccessibleName(f'{path.name}，更多文件操作')
        self.more_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        theme.style_widget(self.more_button,
            'QPushButton { background:transparent; color:@muted; border:none;'
            ' border-radius:7px; padding:0; }'
            'QPushButton:hover, QPushButton:focus { background:@hover; color:@ink; }'
            'QPushButton:pressed { background:@selected; }')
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
        self.update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._keyboard_focus = False
        self.update()
        QTimer.singleShot(0, self, self._sync_more_visibility)

    def eventFilter(self, watched, event):
        if ((watched is self.more_button and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut))
                or (watched is self._menu and event.type() == QEvent.Type.Hide)):
            QTimer.singleShot(0, self, self._sync_more_visibility)
        return super().eventFilter(watched, event)

    def build_menu(self):
        from codepulse.desktop.workspace.desktop_workspace import icon
        from codepulse.glass.controls import GlassSessionPopup
        from codepulse.desktop.theme.desktop_popup import MENU_ROW_STYLE
        menu = GlassSessionPopup(self, [('打开文件夹', lambda: open_artifact_folder(self, self.path))])
        menu.setObjectName('artifactMenu')
        from codepulse.desktop.theme.desktop_typography import ui_px
        menu.setFixedWidth(ui_px(200))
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
        # gap 按卡面到锚点的缝给：减掉弹窗自带的 POPUP_MARGIN 透明投影环。
        self._menu.move(anchored_position(self._menu.size(), anchor, 'below', align='end',
                                         gap=4-POPUP_MARGIN, bounds=screen.availableGeometry()))
        self._menu.show()

    def _close_menu(self):
        if popup_open(self._menu):
            self._menu.close()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        from codepulse.desktop.theme.desktop_typography import ui_px
        self.more_button.move(max(0, self.width() - ui_px(14) - self.more_button.width()),
                              (self.height() - self.more_button.height()) // 2)

    def hideEvent(self, event):
        self._close_menu()
        super().hideEvent(event)

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        from codepulse.desktop.theme.desktop_typography import ui_px
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            token = ('artifact_pressed' if self.isDown() else 'artifact_hover'
                     if self.underMouse() or self._keyboard_focus else 'artifact_bg')
            painter.setBrush(theme.token_color(token))
            radius = ui_px(16)
            frame = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            if not theme.paint_animation_surface(self, painter, frame, radius,
                                                  hover=self.underMouse() or self._keyboard_focus,
                                                  pressed=self.isDown()):
                painter.drawRoundedRect(frame, radius, radius)
            icon_size = ui_px(34)
            paint_icon(painter, artifact_icon(self.path), theme.token('muted'),
                       QRect(ui_px(14), (self.height()-icon_size)//2, icon_size, icon_size))
            text_left = ui_px(56)
            text_width = max(0, self.width() - text_left - self.more_button.width() - ui_px(28))
            font = control_font(15)
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(theme.token_color('ink'))
            label = painter.fontMetrics().elidedText(self.path.name, Qt.TextElideMode.ElideMiddle, text_width)
            draw_text_centred(painter, QRect(text_left, ui_px(15), text_width, ui_px(26)), label)
            painter.setFont(control_font(13))
            painter.setPen(theme.token_color('muted'))
            detail = painter.fontMetrics().elidedText(self.size_text, Qt.TextElideMode.ElideRight, text_width)
            draw_text_centred(painter, QRect(text_left, ui_px(43), text_width, ui_px(22)), detail)

    def set_note(self, note):
        if note == self.note:
            return
        self.note = note
        self.update()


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

    def add_path(self, path, note=''):
        path = Path(path)
        if path in self.paths:
            for card in self.cards:
                if card.path == path:
                    card.size_text = file_size(path)
                    card.setAccessibleName(f'{path.name}，{card.size_text}')
                    card.set_note(note or card.note)
            return
        self.paths.append(path)
        if len(self.cards) < 4:
            self.cards.append(ArtifactCard(path, self, note))
        self.all_button.setText(f'查看所有产物 ({len(self.paths)})  ›')
        self.all_button.setVisible(len(self.paths) > 4)
        self.reflow(force=True)
        self.changed.emit()

    def reset(self):
        """整批换掉（定时任务的执行记录每次刷新都重算）：卡片是重建的，别留旧路径。"""
        for card in self.cards:
            self.grid.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        self.cards, self.paths = [], []
        self.all_button.hide()
        self.changed.emit()

    def reflow(self, *, force=False):
        # One or two deliverables use the full reading lane. Only larger
        # collections split into columns when the available width allows it.
        columns = 2 if len(self.paths) > 2 and self.width() >= 440 else 1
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
