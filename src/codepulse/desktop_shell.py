"""Window commands and independent workspace headers."""
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QMenuBar,
    QListWidget,
)

from . import desktop_theme as theme
from .desktop_ui import ui_font
from .desktop_typography import set_ui_height, ui_px
from .glass.surface import window_corner_radius, window_surface_path
from shiboken6 import isValid

WINDOW_BAR_HEIGHT = 36
WORKSPACE_HEADER_HEIGHT = 56


class WindowCommandBar(QFrame):
    """A draggable window strip; menu actions operate the actual app state."""

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            # 菜单条横跨整个窗口上缘，必须沿窗口外形填充，否则左上/右上
            # 圆角会被这条直角横带盖掉。
            painter.fillPath(window_surface_path(self), theme.token_color('window_bar'))

    def __init__(self, window):
        super().__init__()
        self.w = window
        self.setObjectName('windowCommandBar')
        set_ui_height(self, WINDOW_BAR_HEIGHT)
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 0, 0, 0)
        row.setSpacing(10)
        window.side_toggle.setParent(self)
        row.addWidget(window.side_toggle)
        self.menus = QMenuBar()
        self.menus.setNativeMenuBar(False)
        self.menus.setFont(ui_font(13, 400))
        self.menus.installEventFilter(self)
        row.addWidget(self.menus)
        row.addStretch()
        row.addWidget(window.window_controls)
        self.refresh_typography()
        self.file_menu = self.menus.addMenu('文件(&F)')
        self.edit_menu = self.menus.addMenu('编辑(&E)')
        self.view_menu = self.menus.addMenu('视图(&V)')
        self.help_menu = self.menus.addMenu('帮助(&H)')
        self.file_menu.addAction('新任务', window.sidebar_navigation.new_chat)
        self.file_menu.addAction('打开项目文件夹…', window.change_project)
        self.file_menu.addAction('打开文件…', window.file_workspace.choose_files)
        self.file_menu.addSeparator()
        self.file_menu.addAction('导出当前会话…', lambda: window._export_current_session('markdown'))
        from .desktop_automation import open_automation
        self.file_menu.addAction('定时任务…', lambda: open_automation(window))
        self.file_menu.addAction('设置', window.open_settings)
        self.file_menu.addSeparator()
        self.file_menu.addAction('关闭窗口', window.close)
        self.editor = None
        QApplication.instance().focusChanged.connect(self.remember_editor)
        self.edit_actions = []
        for title, method in (('撤销\tCtrl+Z', 'undo'), ('重做\tCtrl+Y', 'redo'),
                              ('剪切\tCtrl+X', 'cut'), ('复制\tCtrl+C', 'copy'),
                              ('粘贴\tCtrl+V', 'paste'), ('全选\tCtrl+A', 'selectAll')):
            action = self.edit_menu.addAction(title, lambda _=False, key=method: self.edit(key))
            self.edit_actions.append((action, method))
        self.edit_menu.aboutToShow.connect(self.prepare_edit)
        self.navigation_action = self.view_menu.addAction('项目与会话栏\tCtrl+\\', window._toggle_sidebar)
        self.files_action = self.view_menu.addAction('右侧栏\tCtrl+B', window._toggle_file_workspace)
        self.view_menu.aboutToShow.connect(self.prepare_view)
        self.help_menu.addAction('键盘快捷键\tCtrl+/', self.shortcuts)
        for menu in (self.file_menu, self.edit_menu, self.view_menu, self.help_menu):
            menu.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
            menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.apply_palette()

    def refresh_typography(self):
        # Preserve edge-to-edge caption button hit areas at every font size.
        for button in (self.w.min_button, self.w.max_button, self.w.close_button):
            button.setFixedSize(46, ui_px(WINDOW_BAR_HEIGHT))

    def prepare_edit(self):
        self.remember_editor(None, self.w.focusWidget())
        if self.editor is not None and (not isValid(self.editor) or not self.editor.isVisible()):
            self.editor = None
        for action, method in self.edit_actions:
            allowed = callable(getattr(self.editor, method, None))
            if method in {'undo', 'redo', 'cut', 'paste'} and getattr(self.editor, 'isReadOnly', lambda: False)():
                allowed = False
            if allowed and method in {'undo', 'redo'}:
                document = self.editor.document() if hasattr(self.editor, 'document') else self.editor
                allowed = getattr(document, 'isUndoAvailable' if method == 'undo' else 'isRedoAvailable')()
            if allowed and method in {'cut', 'copy'}:
                allowed = (self.editor.textCursor().hasSelection() if hasattr(self.editor, 'textCursor')
                           else self.editor.hasSelectedText())
            if allowed and method == 'paste':
                allowed = (self.editor.canPaste() if hasattr(self.editor, 'canPaste')
                           else QApplication.clipboard().mimeData().hasText())
            action.setEnabled(allowed)

    def remember_editor(self, previous, current):
        # A native menu temporarily removes focus from the editor. Retain its
        # target rather than sending Cut/Undo to the menu or an unrelated pane.
        for candidate in (previous, current):
            if (candidate is not None and isValid(candidate) and self.w.isAncestorOf(candidate)
                    and callable(getattr(candidate, 'selectAll', None))
                    and callable(getattr(candidate, 'copy', None))):
                self.editor = candidate

    def edit(self, method):
        callback = getattr(self.editor, method, None) if self.editor is not None and isValid(self.editor) else None
        if callable(callback):
            callback()

    def prepare_view(self):
        self.files_action.setEnabled(self.w._settings_dialog is None and not getattr(self.w, '_automation_active', False))

    def shortcuts(self):
        # 模态窗挡住主窗，重复触发（菜单 / Ctrl+/）只把已开的窗提到前面。
        dialog = getattr(self, '_shortcuts_dialog', None)
        if dialog is not None and isValid(dialog) and dialog.isVisible():
            dialog.raise_()
            dialog.activateWindow()
            return
        from .desktop_shortcuts import ShortcutsDialog
        dialog = ShortcutsDialog(self.w)
        self._shortcuts_dialog = dialog
        dialog.open()

    def apply_palette(self):
        theme.style_widget(self, 'QFrame#windowCommandBar { background:transparent; border:0; }')
        theme.style_widget(self.menus,
            'QMenuBar { background:transparent; color:@muted; border:0; font-size:13px; }'
            'QMenuBar::item { background:transparent; padding:5px 10px; border-radius:8px; }'
            'QMenuBar::item:selected { background:@window_menu_hover; color:@ink; }'
            'QMenuBar::item:pressed { background:@window_menu_pressed; color:@ink; }')
        for menu in (self.file_menu, self.edit_menu, self.view_menu, self.help_menu):
            theme.style_widget(menu,
                'QMenu { background:@sheet; color:@ink; border:1px solid @border; border-radius:10px; padding:6px; font-size:13px; }'
                'QMenu::item { padding:7px 24px 7px 12px; border-radius:4px; }'
                'QMenu::item:selected { background:@hover; }'
                'QMenu::item:disabled { color:@faint; }'
                'QMenu::separator { height:1px; background:@border; margin:4px 6px; }')

    def eventFilter(self, watched, event):
        # QMenuBar consumes clicks even between its actions. Treat only those
        # blank spots as title-bar space, leaving menu actions interactive.
        if (watched is self.menus
                and event.type() in {QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick}
                and event.button() == Qt.MouseButton.LeftButton
                and self.menus.actionAt(event.position().toPoint()) is None):
            if event.type() == QEvent.Type.MouseButtonDblClick:
                self.mouseDoubleClickEvent(event)
            else:
                self.mousePressEvent(event)
            event.accept()
            return True
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.window().windowHandle():
            self.window().windowHandle().startSystemMove()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.w.toggle_maximized()
        super().mouseDoubleClickEvent(event)


def install_window_commands(window):
    """Runs once after the sidebar and real file workspace have been constructed."""
    window.window_bar = WindowCommandBar(window)
    window.layout().insertWidget(0, window.window_bar)
    # 和帮助菜单同一入口；"/" 本身留给输入框里的斜杠命令，所以用 Ctrl+/。
    window.shortcut_help = QShortcut(QKeySequence("Ctrl+/"), window,
                                     activated=window.window_bar.shortcuts)
