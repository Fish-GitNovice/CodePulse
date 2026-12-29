"""Centered modal dialog for creating a space by name and/or binding a local folder."""
from __future__ import annotations

import re
import uuid
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from codepulse import userdirs
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import draw_sidebar_text, set_ui_height, ui_px
from codepulse.desktop.theme.desktop_ui import navigation_font
from codepulse.glass.dialog import DIALOG_EDGE, GlassDialog, ModalScrim, fit_dialog_to_screen

DIALOG_WIDTH = 480

_INVALID_DIR_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WINDOWS_RESERVED_NAMES = frozenset({
    'CON', 'PRN', 'AUX', 'NUL',
    *(f'COM{i}' for i in range(1, 10)),
    *(f'LPT{i}' for i in range(1, 10)),
})

_FOLDER_PLUS_SVG = (
    '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>'
    '<path d="M12 10.5v5"/><path d="M9.5 13h5"/>'
)
_FOLDER_CHECK_SVG = (
    '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>'
    '<path d="m9.2 13.2 2 2 3.8-4"/>'
)


def _safe_space_dirname(name: str) -> str:
    """Turn an arbitrary space display name into a safe single-segment directory name."""
    cleaned = _INVALID_DIR_CHARS.sub('-', name.strip())
    cleaned = re.sub(r'\s+', ' ', cleaned).strip(' .-')
    cleaned = cleaned[:60].strip(' .-')
    if not cleaned:
        return 'space'
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f'{cleaned}-space'
    return cleaned


def create_managed_space_dir(name: str, *, base_dir: Path | None = None) -> Path:
    """Allocate and create a fresh workspace directory for a name-only space."""
    root = (Path(base_dir).expanduser() if base_dir is not None else userdirs.path('spaces')).resolve()
    root.mkdir(parents=True, exist_ok=True)
    stem = _safe_space_dirname(name)
    for suffix in ('', *(f'-{i}' for i in range(2, 1000))):
        candidate = root / f'{stem}{suffix}'
        if candidate.parent.resolve() != root:
            continue
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate.resolve()
        except FileExistsError:
            continue
    fallback = root / f'{stem}-{uuid.uuid4().hex[:8]}'
    fallback.mkdir(parents=False, exist_ok=False)
    return fallback.resolve()


class _FolderDropCard(QWidget):
    """Dashed drop/click zone matching the reference folder picker card."""

    clicked = Signal()
    cleared = Signal()
    folderDropped = Signal(Path)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('createProjectDropCard')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAcceptDrops(True)
        set_ui_height(self, 152)
        self._hovered = False
        self._drag_active = False
        self._invalid = False
        self._folder: Path | None = None

        self.clear_button = QPushButton(self)
        self.clear_button.setObjectName('createProjectDropClear')
        self.clear_button.setFixedSize(24, 24)
        self.clear_button.setIconSize(QSize(12, 12))
        self.clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_button.setToolTip('清除')
        self.clear_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clear_button.clicked.connect(self._on_clear_clicked)
        self.clear_button.hide()

    def _on_clear_clicked(self):
        self.set_folder(None)
        self.cleared.emit()

    def apply_palette(self):
        from codepulse.desktop.workspace.desktop_workspace import icon

        hover = theme.token('hover')
        theme.apply_stylesheet(self.clear_button, f'''
            QPushButton {{ background:transparent; border:0; border-radius:12px; padding:0; }}
            QPushButton:hover {{ background:{hover}; }}
        ''')
        self.clear_button.setIcon(icon('close', theme.token('muted'), self.devicePixelRatioF(), size=12))
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.clear_button.move(max(0, self.width() - self.clear_button.width() - 8), 8)

    def set_folder(self, folder: Path | None):
        self._folder = Path(folder).resolve() if folder is not None else None
        if self._folder is not None:
            self._invalid = False
        self.clear_button.setVisible(self._folder is not None)
        self.update()

    def set_invalid(self, invalid: bool):
        invalid = bool(invalid)
        if self._invalid != invalid:
            self._invalid = invalid
            self.update()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.update()
        super().mouseMoveEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) and not self._hovered:
            self._hovered = True
            self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._hovered = False
            self.update()
        return super().event(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    @staticmethod
    def _first_dir_from_mime(mime) -> Path | None:
        if mime is None or not mime.hasUrls():
            return None
        for url in mime.urls():
            if url.isLocalFile():
                candidate = Path(url.toLocalFile())
                if candidate.is_dir():
                    return candidate.resolve()
        return None

    def dragEnterEvent(self, event):
        if self._first_dir_from_mime(event.mimeData()) is not None:
            self._drag_active = True
            self.update()
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event):
        self._drag_active = False
        self.update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self._drag_active = False
        self.update()
        folder = self._first_dir_from_mime(event.mimeData())
        if folder is not None:
            self.folderDropped.emit(folder)
            event.acceptProposedAction()
            return
        event.ignore()

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import svg_pixmap

        dark = theme.is_dark()
        rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        radius = 14.0
        selected = self._folder is not None

        if self._drag_active:
            bg = QColor(77, 107, 254, 26) if dark else QColor(37, 99, 235, 16)
            border_color = theme.token_color('accent')
            dashed = True
        elif self._invalid:
            bg = QColor(237, 135, 144, 18) if dark else QColor(196, 71, 80, 12)
            border_color = theme.token_color('danger')
            dashed = True
        elif selected:
            if self._hovered:
                bg = theme.token_color('selected') if dark else QColor('#f0f0f2')
                border_color = QColor('#454b5c') if dark else QColor('#c4c4ca')
            else:
                bg = theme.token_color('hover') if dark else QColor('#f5f5f7')
                border_color = theme.token_color('border_strong') if dark else QColor('#d4d4d8')
            dashed = False
        elif self._hovered:
            bg = theme.token_color('hover') if dark else QColor('#f2f2f2')
            border_color = QColor('#3a3f4f') if dark else QColor('#c8c8c8')
            dashed = True
        else:
            bg = theme.token_color('sheet_alt') if dark else QColor('#f8f8f9')
            border_color = theme.token_color('border') if dark else QColor('#dcdce0')
            dashed = True

        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setBrush(bg)
            pen = QPen(border_color, 1.15)
            if dashed:
                pen.setStyle(Qt.PenStyle.CustomDashLine)
                pen.setDashPattern([4.0, 3.5])
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawRoundedRect(rect, radius, radius)

            cx = rect.center().x()
            badge_d = float(ui_px(44))
            title_h = float(ui_px(22))
            gap_title = float(ui_px(12))
            sub_h = float(ui_px(18))
            gap_sub = float(ui_px(4))
            content_h = badge_d + gap_title + title_h + gap_sub + sub_h
            badge_top = rect.center().y() - content_h / 2.0
            badge_rect = QRectF(cx - badge_d / 2.0, badge_top, badge_d, badge_d)
            if selected:
                badge_bg = theme.token_color('sidebar_action_hover') if dark else QColor('#e4e4e7')
                badge_border = theme.token_color('border_strong') if dark else QColor('#d4d4d8')
                icon_color = theme.token('ink')
                svg = _FOLDER_CHECK_SVG
            else:
                badge_bg = theme.token_color('hover') if dark else QColor('#eceef1')
                badge_border = theme.token_color('border') if dark else QColor('#dcdce0')
                icon_color = theme.token('ink_soft')
                svg = _FOLDER_PLUS_SVG
            painter.setBrush(badge_bg)
            painter.setPen(QPen(badge_border, 1.0))
            painter.drawRoundedRect(badge_rect, 12.0, 12.0)

            ratio = painter.device().devicePixelRatioF() or 1.0
            ico_size = ui_px(20)
            pix = svg_pixmap(svg, icon_color, ratio, ico_size, ico_size)
            pw, ph = pix.width() / ratio, pix.height() / ratio
            painter.drawPixmap(
                QPoint(round(badge_rect.center().x() - pw / 2.0),
                       round(badge_rect.center().y() - ph / 2.0)),
                pix,
            )

            pad_x = float(ui_px(20))
            text_w = max(40.0, rect.width() - pad_x * 2.0)
            title_top = badge_rect.bottom() + gap_title
            title_rect = QRectF(rect.left() + pad_x, title_top, text_w, title_h)

            primary = (self._folder.name or str(self._folder)) if selected else '选择文件夹'
            painter.setFont(navigation_font(14, 600))
            painter.setPen(theme.token_color('ink'))
            primary_text = painter.fontMetrics().elidedText(
                primary, Qt.TextElideMode.ElideMiddle, int(text_w)
            )
            draw_sidebar_text(
                painter, title_rect, primary_text,
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
            )

            sub_rect = QRectF(rect.left() + pad_x, title_rect.bottom() + gap_sub, text_w, sub_h)
            painter.setFont(navigation_font(12, 400))
            painter.setPen(theme.token_color('muted'))
            sub_raw = str(self._folder) if selected else '点击浏览，或将文件夹拖放到此处'
            sub_text = painter.fontMetrics().elidedText(
                sub_raw, Qt.TextElideMode.ElideMiddle, int(text_w)
            )
            draw_sidebar_text(
                painter, sub_rect, sub_text,
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
            )


class CreateProjectDialog(GlassDialog):
    """Centered modal supporting two ways to create a space:

    1. Pick an existing local source folder (with optional custom name).
    2. Enter only a space name (allocates a clean managed folder under ``userdirs.path('spaces')``).
    """

    corner_radius = 16
    projectCreated = Signal(Path, str)

    def __init__(self, host, *, initial_dir: Path | None = None, spaces_root: Path | None = None):
        super().__init__(host, acrylic=False)
        self.setProperty(theme.STYLE_TEMPLATE_PROPERTY, None)
        self.setObjectName('createProjectDialog')
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.set_responsive_width(DIALOG_WIDTH, scale_ui_px=False, min_floor=360)
        self._keep_centered = False
        self._initial_dir = Path(initial_dir).resolve() if initial_dir is not None else Path.home()
        self._spaces_root = Path(spaces_root).resolve() if spaces_root is not None else None
        self._selected_folder: Path | None = None
        self._auto_filled_name: str = ''
        self.created_managed: bool = False
        self._placed = False
        self._scrim = None

        QShortcut(QKeySequence('Esc'), self, activated=self.reject)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(0)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 18)
        head.setSpacing(8)
        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(3)
        self.title_label = QLabel('创建空间', self)
        self.title_label.setObjectName('createProjectTitle')
        self.title_label.setFont(navigation_font(15, 600))
        title_col.addWidget(self.title_label)
        self.subtitle_label = QLabel('关联本地文件夹，或直接输入名称新建工作空间', self)
        self.subtitle_label.setObjectName('createProjectSubtitle')
        self.subtitle_label.setFont(navigation_font(12, 400))
        title_col.addWidget(self.subtitle_label)
        head.addLayout(title_col, 1)
        self.close_button = QPushButton(self)
        self.close_button.setObjectName('createProjectClose')
        self.close_button.setFixedSize(28, 28)
        self.close_button.setIconSize(QSize(14, 14))
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setToolTip('关闭 · Esc')
        self.close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_button.clicked.connect(self.reject)
        head.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(head)

        self.name_label = QLabel('空间名称', self)
        self.name_label.setObjectName('createProjectFieldLabel')
        self.name_label.setFont(navigation_font(12.5, 500))
        outer.addWidget(self.name_label)
        outer.addSpacing(8)

        self.name_input = QLineEdit(self)
        self.name_input.setObjectName('createProjectNameInput')
        self.name_input.setFont(navigation_font(13.5, 400))
        self.name_input.setPlaceholderText('新空间')
        set_ui_height(self.name_input, 40)
        self.name_input.textChanged.connect(self._on_name_changed)
        self.name_input.returnPressed.connect(self._on_name_return)
        outer.addWidget(self.name_input)

        outer.addSpacing(18)

        self.folder_label = QLabel('源文件夹', self)
        self.folder_label.setObjectName('createProjectFieldLabel')
        self.folder_label.setFont(navigation_font(12.5, 500))
        outer.addWidget(self.folder_label)
        outer.addSpacing(8)

        self.folder_card = _FolderDropCard(self)
        self.folder_card.clicked.connect(self._browse_folder)
        self.folder_card.cleared.connect(self._on_folder_cleared)
        self.folder_card.folderDropped.connect(self.set_folder)
        outer.addWidget(self.folder_card)

        self.error_label = QLabel('', self)
        self.error_label.setObjectName('createProjectError')
        self.error_label.setFont(navigation_font(12, 400))
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        outer.addWidget(self.error_label)

        outer.addSpacing(20)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(10)
        footer.addStretch(1)

        self.cancel_button = QPushButton('取消', self)
        self.cancel_button.setObjectName('createProjectCancelBtn')
        self.cancel_button.setFont(navigation_font(13, 500))
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self.cancel_button, 32)
        self.cancel_button.clicked.connect(self.reject)
        footer.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.create_button = QPushButton('创建空间', self)
        self.create_button.setObjectName('createProjectSubmitBtn')
        self.create_button.setFont(navigation_font(13, 500))
        self.create_button.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self.create_button, 32)
        self.create_button.clicked.connect(self._submit)
        footer.addWidget(self.create_button, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(footer)

        QShortcut(QKeySequence('Ctrl+Return'), self, activated=self._submit)
        QShortcut(QKeySequence('Ctrl+Enter'), self, activated=self._submit)

        self.apply_palette()

    def selected_folder(self) -> Path | None:
        return self._selected_folder

    def project_name(self) -> str:
        return ' '.join(self.name_input.text().split())[:80]

    def set_folder(self, folder: Path | str | None):
        if folder is None or folder == '':
            self._selected_folder = None
            self.folder_card.set_folder(None)
            return
        resolved = Path(folder).expanduser().resolve()
        if not resolved.is_dir():
            self._show_error('所选路径不是有效文件夹，请重新选择')
            return
        self._selected_folder = resolved
        self.folder_card.set_folder(resolved)
        self._clear_error()
        current_text = self.name_input.text().strip()
        if not current_text or current_text == self._auto_filled_name:
            auto_name = resolved.name or str(resolved)
            self._auto_filled_name = auto_name
            self.name_input.setText(auto_name)

    def _on_folder_cleared(self):
        self._selected_folder = None
        if self.name_input.text().strip() == self._auto_filled_name:
            self.name_input.clear()
        self._auto_filled_name = ''

    def _on_name_changed(self, _text: str):
        if self.project_name():
            self.folder_card.set_invalid(False)
            self._clear_error()

    def _browse_folder(self):
        start = str(self._selected_folder or self._initial_dir)
        selected = QFileDialog.getExistingDirectory(self, '选择源文件夹', start)
        if selected:
            self.set_folder(selected)

    def _on_name_return(self):
        self._submit()

    def _show_error(self, text: str):
        self.error_label.setText(text)
        self.error_label.show()
        self.adjustSize()

    def _clear_error(self):
        if self.error_label.isVisible():
            self.error_label.hide()
            self.error_label.clear()
            self.adjustSize()

    def _submit(self):
        name = self.project_name()
        folder = self._selected_folder
        if folder is None and not name:
            self.folder_card.set_invalid(True)
            self._show_error('请输入空间名称，或选择源文件夹')
            self.name_input.setFocus()
            return
        if folder is None:
            try:
                target = create_managed_space_dir(name, base_dir=self._spaces_root)
            except OSError as exc:
                self._show_error(f'无法创建空间目录：{exc}')
                return
            self.created_managed = True
            self._selected_folder = target
        else:
            if not folder.is_dir():
                self.folder_card.set_invalid(True)
                self._show_error('所选文件夹已不存在，请重新选择')
                return
            target = folder
            self.created_managed = False
        self.projectCreated.emit(target, name)
        self.accept()

    def apply_palette(self):
        from codepulse.desktop.workspace.desktop_workspace import icon

        dark = theme.is_dark()
        sheet = theme.token('sheet')
        ink = theme.token('ink')
        ink_soft = theme.token('ink_soft')
        border = theme.token('border')
        hover = theme.token('hover')
        text_selection = theme.token('text_selection')
        text_selection_ink = theme.token('text_selection_ink')
        danger_ink = theme.token('danger_ink')
        field_bg = theme.token('sheet_alt') if dark else '#f7f7f8'
        field_border = theme.token('border_strong') if dark else '#dcdce0'
        field_focus = '#52586b' if dark else '#a1a1aa'
        submit_bg = '#f4f4f5' if dark else '#18181b'
        submit_hover = '#ffffff' if dark else '#27272a'
        submit_pressed = '#e4e4e7' if dark else '#09090b'
        submit_fg = '#0b0d12' if dark else '#ffffff'
        muted = theme.token('muted')
        theme.apply_stylesheet(self, f'QDialog#createProjectDialog {{ background:{sheet}; border:1px solid {border}; border-radius:18px; }}')
        theme.apply_stylesheet(self.title_label, f'QLabel {{ background:transparent; color:{ink}; font-size:15px; font-weight:700; }}')
        theme.apply_stylesheet(self.subtitle_label, f'QLabel {{ background:transparent; color:{muted}; font-size:12px; font-weight:400; }}')
        field_label_css = f'QLabel {{ background:transparent; color:{ink_soft}; font-size:12.5px; font-weight:500; }}'
        theme.apply_stylesheet(self.name_label, field_label_css)
        theme.apply_stylesheet(self.folder_label, field_label_css)
        theme.apply_stylesheet(self.error_label, f'QLabel {{ background:transparent; color:{danger_ink}; font-size:12px; padding-top:8px; }}')
        theme.apply_stylesheet(self.close_button, f'''
            QPushButton {{ background:transparent; border:0; border-radius:8px; padding:0; }}
            QPushButton:hover {{ background:{hover}; }}
        ''')
        theme.apply_stylesheet(self.name_input, f'''
            QLineEdit {{
                background:{field_bg}; color:{ink}; border:1px solid {field_border};
                border-radius:10px; padding:0 14px; font-size:13.5px;
                selection-background-color:{text_selection}; selection-color:{text_selection_ink};
            }}
            QLineEdit:focus {{ border:1px solid {field_focus}; }}
        ''')
        theme.apply_stylesheet(self.cancel_button, f'''
            QPushButton {{
                background:transparent; color:{ink_soft}; border:1px solid {border}; border-radius:10px;
                padding:0 16px 2px 16px; font-size:13px; font-weight:500;
            }}
            QPushButton:hover {{ background:{hover}; color:{ink}; }}
        ''')
        theme.apply_stylesheet(self.create_button, f'''
            QPushButton {{
                background:{submit_bg}; color:{submit_fg}; border:0; border-radius:10px;
                padding:0 18px 2px 18px; font-size:13px; font-weight:500;
            }}
            QPushButton:hover {{ background:{submit_hover}; }}
            QPushButton:pressed {{ background:{submit_pressed}; }}
        ''')
        self.close_button.setIcon(icon('close', theme.token('muted'), self.devicePixelRatioF(), size=14))
        self.folder_card.apply_palette()

    def _release_scrim(self):
        if self._scrim is not None:
            self._scrim.release()
            self._scrim = None

    def showEvent(self, event):
        if self._scrim is None:
            host = self.parentWidget().window() if self.parentWidget() is not None else None
            self._scrim = ModalScrim.attach(host)
        if not self._placed:
            if not self.testAttribute(Qt.WidgetAttribute.WA_Resized):
                self.adjustSize()
            host = self.parentWidget().window() if self.parentWidget() is not None else None
            if host is not None and host.isVisible():
                center = host.frameGeometry().center()
            else:
                screen = self.screen()
                center = screen.availableGeometry().center() if screen is not None else QPoint(0, 0)
            self.move(center - QPoint(self.width() // 2, self.height() // 2))
            fit_dialog_to_screen(self, edge=DIALOG_EDGE)
            self._placed = True
        super().showEvent(event)
        self.name_input.setFocus()

    def closeEvent(self, event):
        self._release_scrim()
        super().closeEvent(event)

    def done(self, result):
        self._release_scrim()
        super().done(result)
