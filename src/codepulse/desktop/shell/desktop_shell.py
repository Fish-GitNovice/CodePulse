"""Window commands and independent workspace headers."""
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QFontMetricsF, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QMenuBar,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_menu import RoundedMenu, menu_style
from codepulse.desktop.theme.desktop_popup import white_palette
from codepulse.desktop.theme.desktop_ui import ui_font
from codepulse.desktop.theme.desktop_typography import glyph_centred_baseline, set_ui_height, ui_px
from codepulse.glass.surface import paint_effects_header, window_corner_radius, window_surface_path
from shiboken6 import isValid

WINDOW_BAR_HEIGHT = 30
WORKSPACE_HEADER_HEIGHT = 36
# 菜单栏下拉的菜单行：左侧不放图标，缩进比右键菜单小一档。
MENU_BAR_ITEMS = (
    'QMenu::item { padding:4px 18px 4px 10px; border-radius:7px; }'
    'QMenu::item:selected { background:@hover; }'
    'QMenu::item:disabled { color:@faint; }'
    'QMenu::separator { height:1px; background:@divider; margin:3px 6px; }'
)
# 菜单项（文件/编辑/视图/帮助）的左右基准留白。实际生效的左右值由
# `WindowCommandBar._menu_item_padding` 从字体度量里算出，两者之和恒为
# `2 * MENU_ITEM_PAD`——只挪字、不改项宽。
MENU_ITEM_PAD = 5
# 菜单项间距：由 9 收到 5 后同步补齐（保持约 55px 中心距），并配合
# `padding-left: -spacing` 抵消 QMenuBar 首项前自带的间距，使「文件」左缘
# 与下方「CodePulse」对齐。
MENU_ITEM_SPACING = 14


class _WindowMenuBar(QMenuBar):
    """QMenuBar subclass that paints crisp rounded pills with true ink-centred labels."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pressed = False
        self._baseline_cache: dict[tuple, float] = {}
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def _pill_rect(self, action_rect, dpr: float) -> QRectF:
        fm = QFontMetricsF(self.font())
        pill_h_logical = min(float(self.height()) - 6.0, max(22.0, round(fm.height()) + 8.0))
        pill_h_px = max(2, round(pill_h_logical * dpr))
        bar_h_px = max(pill_h_px, round(self.height() * dpr))
        pill_top_px = (bar_h_px - pill_h_px) // 2
        return QRectF(
            float(action_rect.x()),
            pill_top_px / dpr,
            float(action_rect.width()),
            pill_h_px / dpr,
        )

    def _shared_baseline(self, titles: list[str], dpr: float, box_w: float, box_h: float) -> float:
        font = self.font()
        key = (font.key(), tuple(titles), round(dpr, 2), round(box_w, 1), round(box_h, 2))
        hit = self._baseline_cache.get(key)
        if hit is not None:
            return hit
        baselines = [glyph_centred_baseline(font, title, dpr, box_w, box_h) for title in titles]
        baseline = sorted(baselines)[len(baselines) // 2] if baselines else box_h / 2.0
        self._baseline_cache[key] = baseline
        return baseline

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self._pressed:
            self._pressed = False
            self.update()
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        self._pressed = False
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event):
        actions = [action for action in self.actions() if action.isVisible()]
        if not actions:
            return
        dpr = self.devicePixelRatioF() or 1.0
        font = self.font()
        fm = QFontMetricsF(font)
        titles = [action.text().replace("&", "") for action in actions]
        active = self.activeAction()
        hover_bg = theme.token_color('window_menu_hover')
        pressed_bg = theme.token_color('window_menu_pressed')
        ink_color = theme.token_color('ink')
        muted_color = theme.token_color('muted')

        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            painter.setFont(font)
            for action, title in zip(actions, titles):
                rect = self.actionGeometry(action)
                if rect.isEmpty():
                    continue
                pill = self._pill_rect(rect, dpr)
                menu = action.menu()
                menu_open = menu is not None and menu.isVisible()
                is_active = action is active
                if menu_open or (is_active and self._pressed):
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(pressed_bg)
                    painter.drawRoundedRect(pill, 6.0, 6.0)
                    painter.setPen(ink_color)
                elif is_active:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(hover_bg)
                    painter.drawRoundedRect(pill, 6.0, 6.0)
                    painter.setPen(ink_color)
                else:
                    painter.setPen(muted_color)
                baseline = self._shared_baseline(titles, dpr, pill.width(), pill.height())
                text_x = pill.left() + (pill.width() - fm.horizontalAdvance(title)) / 2.0
                painter.drawText(QPointF(text_x, pill.top() + baseline), title)


class WindowCommandBar(QFrame):
    """A draggable window strip; menu actions operate the actual app state."""

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if getattr(self.window(), "_wallpaper_effects_active", False):
                paint_effects_header(self, painter)
            else:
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
        row.setContentsMargins(13, 0, 8, 0)
        row.setSpacing(10)
        window.side_toggle.setParent(self)
        row.addWidget(window.side_toggle)
        self.menus = _WindowMenuBar()
        self.menus.setNativeMenuBar(False)
        self.menus.setFont(ui_font(13, 400))
        self.menus.installEventFilter(self)
        row.addWidget(self.menus, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch()
        row.addWidget(window.window_controls)
        self.refresh_typography()
        self.file_menu = self._add_menu('文件')
        self.edit_menu = self._add_menu('编辑')
        self.view_menu = self._add_menu('视图')
        self.help_menu = self._add_menu('帮助')
        self.new_chat_action = self.file_menu.addAction('新任务\tCtrl+N', window.sidebar_navigation.new_chat)
        self.file_menu.addAction('打开项目文件夹…', window.change_project)
        self.file_menu.addAction('打开文件…', window.file_workspace.choose_files)
        self.file_menu.addSeparator()
        self.file_menu.addAction('导出当前会话…', lambda: window._export_current_session('markdown'))
        self.file_menu.addAction('定时任务…', window._open_automation)
        self.file_menu.addAction('插件…', window._open_plugins)
        self.settings_action = self.file_menu.addAction('设置\tCtrl+,', window.open_settings)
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
        self.view_menu.addSeparator()
        self.command_palette_action = self.view_menu.addAction('搜索与命令…\tCtrl+K', window._open_command_palette)
        self.view_menu.aboutToShow.connect(self.prepare_view)
        self.shortcuts_action = self.help_menu.addAction('键盘快捷键\tCtrl+/', self.shortcuts)
        sidebar = getattr(window, 'navigation_sidebar', None)
        if sidebar is not None:
            sidebar.installEventFilter(self)
        self.apply_palette()

    def _add_menu(self, title):
        """菜单栏下拉：同样走 `RoundedMenu`，别让「文件/编辑」回到直角方窗。"""
        menu = RoundedMenu(self.menus)
        menu.setTitle(title)
        self.menus.addMenu(menu)
        return menu

    def refresh_typography(self):
        bar_h = ui_px(WINDOW_BAR_HEIGHT)
        # Keep caption buttons compact (34px) and aligned with the topbar's 34px icon pitch.
        for button in (self.w.min_button, self.w.max_button, self.w.close_button):
            button.setFixedSize(34, bar_h)
        if hasattr(self, 'menus') and self.menus is not None:
            self.menus.setFixedHeight(bar_h)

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
        # 连接挂在 QApplication.focusChanged 上，它比窗口活得久：窗口销毁后
        # 只要还有一次焦点变化，这里就会被调用，而 self.w 的 C++ 对象已经没了，
        # `isAncestorOf` 会抛 RuntimeError 并把进程带崩在退出阶段。
        # 先确认窗口还活着，再碰任何 Qt 对象。
        if not isValid(self.w):
            return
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
        has_aux = (
            self.w._has_auxiliary_page()
            if callable(getattr(self.w, "_has_auxiliary_page", None))
            else (getattr(self.w, '_automation_active', False)
                  or getattr(self.w, '_plugins_active', False)
                  or getattr(self.w, '_usage_active', False)
                  or getattr(self.w, '_inbox_active', False)
                  or getattr(self.w, '_runtime_active', False))
        )
        self.files_action.setEnabled(self.w._settings_dialog is None and not has_aux)

    def shortcuts(self):
        # 重复触发（菜单 / Ctrl+/）只把已开的窗提到前面；新开前先收起其他同级浮层。
        dialog = getattr(self, '_shortcuts_dialog', None)
        if dialog is not None and isValid(dialog) and dialog.isVisible():
            dialog.raise_()
            dialog.activateWindow()
            return
        dismiss = getattr(self.w, '_dismiss_top_level_overlays', None)
        if callable(dismiss):
            dismiss(exclude='shortcuts', close_settings=True)
        from codepulse.desktop.shell.desktop_shortcuts import ShortcutsDialog
        dialog = ShortcutsDialog(self.w)
        self._shortcuts_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _menu_item_padding(self):
        """菜单项左右留白：让**墨迹**居中，而不是让字符串的打字宽度居中。

        QMenuBar 是按 advance 居中排字的。可「文件(F)」这类标签首字是齐边的
        汉字（左边距≈0.5px），末字却是半角的「)」（右边距≈2px）；两头一让，
        墨迹看起来就往左偏——150% 缩放下约 2~3 物理像素，用户 2026-11-02 截图
        报的「底色左右留白不对」就是这个，而不是框本身没居中。

        这里按字体度量把差值补到左边、从右边减掉，使**墨迹**落在胶囊正中。
        左右之和恒为 `2 * MENU_ITEM_PAD`，所以项宽和项间距都不变，字号或
        字体换掉时也会跟着重算，不用手调魔数。
        """
        metrics = QFontMetricsF(self.menus.font())
        shifts = []
        for name in ("file_menu", "edit_menu", "view_menu", "help_menu"):
            menu = getattr(self, name, None)
            if menu is None:
                continue
            title = menu.title().replace("&", "")
            ink = metrics.boundingRect(title)
            shifts.append((metrics.horizontalAdvance(title) - ink.right() - ink.left()) / 2)
        shift = int(round(sum(shifts) / len(shifts))) if shifts else 0
        return MENU_ITEM_PAD + shift, MENU_ITEM_PAD - shift

    def apply_palette(self):
        theme.style_widget(self, 'QFrame#windowCommandBar { background:transparent; border:0; }')
        pad_left, pad_right = self._menu_item_padding()
        theme.style_widget(self.menus,
            'QMenuBar { background:transparent; color:@muted; border:0; font-size:13px;'
            f' spacing:{MENU_ITEM_SPACING}px;'
            f' padding-left:-{MENU_ITEM_SPACING}px; padding-right:{MENU_ITEM_SPACING}px; }}'
            'QMenuBar::item { background:transparent;'
            # 5px vertical padding covers the full hover pill while keeping actionGeometry <= bar height.
            f' padding:5px {pad_right}px 5px {pad_left}px; border-radius:6px; }}'
            'QMenuBar::item:selected { background:@window_menu_hover; color:@ink; }'
            'QMenuBar::item:pressed { background:@window_menu_pressed; color:@ink; }')
        for menu in (self.file_menu, self.edit_menu, self.view_menu, self.help_menu):
            # 样式表会把 `QPalette::Window` 写成透明（面板背景本来就是透明的），
            # 所以调色板随后再贴一次，供勾选框、滚动箭头这些 Qt 自绘部分取色。
            theme.style_widget(menu, menu_style(MENU_BAR_ITEMS, font_size=13))
            white_palette(menu)
        self.update()


    def eventFilter(self, watched, event):
        sidebar = getattr(self.w, 'navigation_sidebar', None)
        if watched is sidebar and event.type() in (QEvent.Type.Show, QEvent.Type.Hide):
            self.update()
            return False
        # QMenuBar consumes clicks even between its actions. Treat only those
        # blank spots as title-bar space, leaving menu actions interactive.
        if (watched is self.menus
                and event.type() in {QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick}
                and event.button() == Qt.MouseButton.LeftButton):
            pos = event.position().toPoint()
            action = self.menus.actionAt(pos)
            in_pill = False
            if action is not None and hasattr(self.menus, '_pill_rect'):
                dpr = self.menus.devicePixelRatioF() or 1.0
                in_pill = self.menus._pill_rect(self.menus.actionGeometry(action), dpr).contains(event.position())
            elif action is not None:
                in_pill = True
            if not in_pill:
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
