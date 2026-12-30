"""产物卡片与面板：把用户要的成品展示出来、点开、定位。

「谁是产物」的判定在 :mod:`artifacts`（不依赖 Qt，后台定时任务也要用）；
这里只管界面——卡片、网格、图标、打开文件。
"""
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFontMetricsF, QPainter
from PySide6.QtWidgets import QApplication, QGridLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from codepulse.artifacts import (
    ARTIFACT_TOOLS, IMPLICIT_ARTIFACT_TOOLS, artifact_path, artifact_snapshot, artifact_summary,
    history_artifact_entries, history_artifact_records, history_artifacts,
    checked_artifact_source, resolve_artifact_source, verification_note,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_typography import control_font, draw_text_centred, ui_px

__all__ = [
    'ARTIFACT_TOOLS', 'IMPLICIT_ARTIFACT_TOOLS', 'ArtifactCard', 'ArtifactPanel',
    'artifact_icon', 'artifact_note', 'artifact_path', 'artifact_snapshot', 'artifact_summary',
    'event_artifact', 'event_artifact_snapshot', 'event_artifact_summary', 'file_size',
    'history_artifact_entries', 'history_artifact_records', 'history_artifacts',
    'open_artifact', 'open_artifact_folder', 'resolve_artifact_source', 'workspace_for',
]


def event_artifact(event, root):
    from codepulse.agent.contracts import ToolPhase
    if event.phase != ToolPhase.END or event.result is None:
        return None
    return artifact_path(event.name, event.arguments, event.result.content, event.result.is_error, root)


def event_artifact_snapshot(event):
    from codepulse.agent.contracts import ToolPhase
    if event.phase != ToolPhase.END or event.result is None:
        return None
    return artifact_snapshot(event.result.content)


def event_artifact_summary(event) -> str:
    from codepulse.agent.contracts import ToolPhase
    if event.phase != ToolPhase.END or event.result is None:
        return ''
    return artifact_summary(event.name, event.arguments, event.result.content)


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


class _ArtifactMoreButton(QPushButton):
    """产物卡片右侧「更多」按钮：严格 1 物理像素同心细描边 + 像素居中三点图标。"""

    def __init__(self, parent=None, *, is_open=None):
        super().__init__('', parent)
        self._is_open = is_open
        self.setObjectName('artifactMore')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def paintEvent(self, event):
        opened = bool(self._is_open and self._is_open())
        hovered = self.underMouse() or self.hasFocus() or opened
        pressed = self.isDown()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if pressed or hovered:
                radius = self.height() / 2.0
                fill = theme.token_color('artifact_pressed' if pressed else 'artifact_pill_hover')
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(fill)
                painter.drawRoundedRect(self.rect(), radius, radius)
            dot_color = theme.token_color('ink' if (hovered or pressed) else 'muted')
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(dot_color)
            ratio = painter.device().devicePixelRatioF() or 1.0
            cx = round((self.width() / 2.0) * ratio) / ratio
            cy = round((self.height() / 2.0) * ratio) / ratio
            dot_r = max(0.95, 1.1 * typography.ui_scale())
            step = ui_px(4.2)
            for dx in (-step, 0.0, step):
                painter.drawEllipse(QPointF(cx + dx, cy), dot_r, dot_r)


class ArtifactCard(QPushButton):
    COMPACT_HEIGHT = 48

    def __init__(self, path, parent=None, note='', snapshot=None, *, summary='', root=None, digest=''):
        super().__init__(parent)
        self.path = Path(path)
        self.snapshot = snapshot
        self.resolved_path = self.path
        self.is_snapshot = False
        self.size_text = ''
        self._delivery_note = note
        self.digest = digest
        self.summary = ' '.join(str(summary or '').split()).strip()
        self.root = Path(root) if root is not None else None
        self.setObjectName('artifactCard')
        from codepulse.desktop.theme.desktop_typography import set_ui_height
        set_ui_height(self, self.COMPACT_HEIGHT)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._refresh_source()
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.clicked.connect(self._open_card)
        self._menu = None
        self._keyboard_focus = False
        self._controls_key = None

        self.more_button = _ArtifactMoreButton(self, is_open=lambda: popup_open(self._menu))
        self.more_button.setToolTip('更多')
        self.more_button.setAccessibleName(f'{self.path.name}，更多文件操作')
        self.more_button.clicked.connect(self._show_menu)
        self.more_button.installEventFilter(self)
        self.more_button.hide()
        PopupToggle.attach(self.more_button, lambda: popup_open(self._menu), self._close_menu)
        self._sync_controls()

    def _refresh_source(self):
        target, is_snapshot, matches = checked_artifact_source(self.path, self.snapshot, digest=self.digest)
        self.note = self._delivery_note if matches else '原始交付副本不可用，当前文件未经核验'
        self.resolved_path = target
        self.is_snapshot = is_snapshot
        new_size = file_size(target)
        if new_size != self.size_text:
            self.size_text = new_size
            self.update()
        self.setAccessibleName(f'{self.path.name}，{self.size_text}')
        tooltip_lines = [str(self.path)]
        if self.summary:
            tooltip_lines.append(self.summary)
        if not matches:
            tooltip_lines.append(self.note)
        if is_snapshot:
            tooltip_lines.append('原文件已变动，打开交付快照')
        self.setToolTip('\n'.join(tooltip_lines))
        return target, is_snapshot

    def _open_card(self):
        target, _is_snapshot = self._refresh_source()
        open_artifact(self, target)

    def _is_hovered(self):
        return (self.underMouse() or self.more_button.underMouse()
                or self._keyboard_focus
                or self.more_button.hasFocus() or popup_open(self._menu))

    def _sync_more_visibility(self):
        self.more_button.setVisible(self.isVisible() and self._is_hovered())
        self.update()

    def _sync_controls(self):
        from codepulse.desktop.workspace.desktop_workspace import icon
        pill_h = min(ui_px(28), max(22, self.height() - ui_px(16)))
        self.more_button.setFixedSize(pill_h, pill_h)
        more_px = ui_px(15)
        dpr = self.devicePixelRatioF()
        key = (theme.current(), theme.overlay_revision(), more_px, dpr)
        if key != self._controls_key:
            self._controls_key = key
            self.more_button.setIcon(icon('more', theme.token('muted'), dpr, more_px))
            self.more_button.setIconSize(QSize(more_px, more_px))
        more_x = max(ui_px(10), self.width() - (self.height() - pill_h) // 2 - pill_h)
        self.more_button.move(more_x, (self.height() - pill_h) // 2)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.PaletteChange, QEvent.Type.FontChange):
            self._controls_key = None
            self._sync_controls()

    def enterEvent(self, event):
        super().enterEvent(event)
        self._sync_more_visibility()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        QTimer.singleShot(0, self, self._sync_more_visibility)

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
        if watched is self.more_button and event.type() in (
                QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            QTimer.singleShot(0, self, self._sync_more_visibility)
        elif watched is self._menu and event.type() == QEvent.Type.Hide:
            QTimer.singleShot(0, self, self._sync_more_visibility)
        return super().eventFilter(watched, event)

    def build_menu(self):
        from codepulse.desktop.theme.desktop_popup import MENU_ROW_STYLE
        from codepulse.desktop.workspace.desktop_workspace import icon
        from codepulse.glass.controls import GlassSessionPopup
        target, is_snapshot = self._refresh_source()
        folder_target = self.path if self.path.parent.is_dir() else target
        actions = [
            ('打开文件夹', lambda: open_artifact_folder(self, folder_target)),
            ('复制文件路径', lambda: QApplication.clipboard().setText(str(self.path))),
        ]
        icons = [
            ('artifactOpenFolder', '打开文件夹', 'folder_open'),
            ('artifactCopyPath', '复制文件路径', 'copy'),
        ]
        if is_snapshot and self.path.is_file():
            actions.append(('打开当前磁盘文件', lambda: open_artifact(self, self.path)))
            icons.append(('artifactOpenCurrent', '打开当前磁盘文件', 'open_file'))
        menu = GlassSessionPopup(self, actions, width=168 if len(actions) > 2 else 156, compact=True)
        menu.setObjectName('artifactMenu')
        menu.trigger = self.more_button
        hover_only_style = (
            MENU_ROW_STYLE
            .replace('QPushButton:hover, QPushButton:focus', 'QPushButton:hover')
            .replace('padding: 0 12px;', 'padding: 0 8px;')
            + 'QPushButton { font-size:13px; border-radius:6px; }\n'
        )
        for row, (obj_name, label, icon_kind) in zip(menu.rows, icons):
            row.setObjectName(obj_name)
            row.setAccessibleName(label)
            # Opening the menu focuses its first action; only pointer hover should
            # paint this action's background, while keyboard activation still works.
            theme.style_widget(row, hover_only_style)
            row.setIcon(icon(icon_kind, theme.token('ink'), self.devicePixelRatioF(), 15))
            row.setIconSize(QSize(15, 15))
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
                                          gap=4 - POPUP_MARGIN, bounds=screen.availableGeometry()))
        self._menu.show()

    def _close_menu(self):
        if popup_open(self._menu):
            self._menu.close()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_controls()

    def hideEvent(self, event):
        self._close_menu()
        super().hideEvent(event)

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        hovered = self._is_hovered()
        pressed = self.isDown()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            radius = self.height() / 2.0
            if hovered or pressed:
                if not theme.paint_animation_surface(self, painter, self.rect(), radius,
                                                     hover=hovered, pressed=pressed):
                    fill_token = 'artifact_pressed' if pressed else 'artifact_hover'
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.token_color(fill_token))
                    painter.drawRoundedRect(self.rect(), radius, radius)
            icon_size = ui_px(20)
            paint_icon(painter, artifact_icon(self.path), theme.token('muted'),
                       QRect(ui_px(18), (self.height() - icon_size) // 2, icon_size, icon_size))
            reserved_right = self.more_button.width() + ui_px(20)
            text_left = ui_px(46)
            avail_width = max(0, self.width() - text_left - reserved_right)
            name_font = control_font(14)
            size_font = control_font(13)
            size_metrics = QFontMetricsF(size_font)
            size_w = size_metrics.horizontalAdvance(self.size_text)
            name_metrics = QFontMetricsF(name_font)
            show_size = avail_width >= size_w + ui_px(48)
            gap = ui_px(8)
            name_max = max(0, avail_width - size_w - gap) if show_size else avail_width
            label = name_metrics.elidedText(self.path.name, Qt.TextElideMode.ElideMiddle, name_max)
            label_w = min(name_max, name_metrics.horizontalAdvance(label))
            painter.setFont(name_font)
            painter.setPen(theme.token_color('ink'))
            draw_text_centred(painter, QRect(text_left, 0, max(0, round(label_w) + 2), self.height()), label)
            if show_size:
                size_x = text_left + label_w + gap
                name_shift = typography._shift_for_text(name_font, label)
                baseline_y = (self.height() / 2.0
                              + (name_metrics.ascent() - name_metrics.descent()) / 2.0
                              - name_shift)
                painter.setFont(size_font)
                painter.setPen(theme.token_color('muted'))
                painter.drawText(QPointF(size_x, baseline_y), self.size_text)

    def set_note(self, note):
        self._delivery_note = note
        self._refresh_source()
        self.update()


class ArtifactPanel(QWidget):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.paths, self.cards = [], []
        self._snapshots = {}
        self._digests = {}
        self.root = None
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
        theme.style_widget(
            self,
            'QPushButton#artifactShowAll { background:transparent; border:0; color:@muted; padding:4px 0; text-align:left; }'
            'QPushButton#artifactShowAll:hover { color:@ink; }',
        )

    def add_path(self, path, note='', snapshot=None, *, summary='', root=None, verification_only=False, digest=''):
        path = Path(path)
        if root is not None:
            self.root = Path(root)
        if not verification_only:
            self._digests[path] = digest
        if snapshot is not None:
            self._snapshots[path] = snapshot
        elif not verification_only:
            self._snapshots.pop(path, None)
        clean_summary = ' '.join(str(summary or '').split()).strip()
        if path in self.paths:
            for card in self.cards:
                if card.path == path:
                    if not verification_only:
                        card.snapshot = snapshot
                        card.digest = digest
                        card.summary = clean_summary
                    if root is not None:
                        card.root = Path(root)
                    card.set_note(note if not verification_only else note or card._delivery_note)
            return
        self.paths.append(path)
        if len(self.cards) < 4:
            self.cards.append(
                ArtifactCard(
                    path, self, note, snapshot=snapshot,
                    summary=clean_summary, root=root or self.root, digest=digest,
                )
            )
        self.all_button.setText(f'查看所有产物 ({len(self.paths)}) ›')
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
        self._snapshots = {}
        self._digests = {}
        self.all_button.hide()
        self.changed.emit()

    def reflow(self, *, force=False):
        # Single deliverable uses the full reading lane; 2+ deliverables split
        # into two half-width columns per row when the available width allows it.
        columns = 2 if len(self.paths) > 1 and self.width() >= 440 else 1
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
            resolved = [resolve_artifact_source(p, self._snapshots.get(p))[0] for p in self.paths]
            workspace.show_artifacts(resolved)
