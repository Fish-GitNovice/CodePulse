"""Responsive, searchable catalog for the app's installed built-in plugins."""
from PySide6.QtCore import QEvent, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.automation.desktop_automation_ui import button, scroll_page
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.theme.desktop_ui import ui_font


class PluginIcon(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(ui_px(36), ui_px(36))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        dark = theme.is_dark()
        ink = QColor('#b9b0ff' if dark else '#6f5bcb')
        gradient = QLinearGradient(0, 0, self.width(), self.height())
        base = QColor(ink)
        base.setAlpha(42 if dark else 25)
        gradient.setColorAt(0, base)
        base.setAlpha(18 if dark else 10)
        gradient.setColorAt(1, base)
        with QPainter(self) as painter:
            theme.paint_surface(painter, self.rect(), ui_px(10), fill=gradient, border=None)
            inset = ui_px(8)
            paint_icon(painter, 'tool_skill', ink.name(),
                       QRectF(self.rect()).adjusted(inset, inset, -inset, -inset))


class PluginCard(QFrame):
    def __init__(self, plugin, configure, toggle):
        super().__init__()
        self.setObjectName('pluginCard')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.plugin = plugin
        box = QVBoxLayout(self)
        box.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(12))
        box.setSpacing(ui_px(10))
        heading = QHBoxLayout()
        heading.setSpacing(ui_px(10))
        heading.addWidget(PluginIcon())
        names = QVBoxLayout()
        names.setSpacing(ui_px(2))
        title = QLabel(plugin.title, objectName='pluginName')
        title.setFont(ui_font(15, 600))
        names.addWidget(title)
        category = QLabel('外观与体验', objectName='pluginMuted')
        category.setFont(ui_font(12, 400))
        names.addWidget(category)
        heading.addLayout(names, 1)
        self.switch = SettingsSwitch()
        self.switch.setObjectName('pluginSwitch_' + plugin.key)
        self.switch.setAccessibleName('启用' + plugin.title)
        self.switch.clicked.connect(lambda checked: toggle(plugin.key, checked))
        heading.addWidget(self.switch, 0, Qt.AlignmentFlag.AlignTop)
        box.addLayout(heading)
        description = QLabel(plugin.description, objectName='pluginDescription')
        description.setWordWrap(True)
        description.setFont(ui_font(13, 400))
        box.addWidget(description)
        footer = QHBoxLayout()
        self.status = QLabel(objectName='pluginMuted')
        self.status.setFont(ui_font(12, 400))
        footer.addWidget(self.status)
        footer.addStretch()
        self.action = button(plugin.action + '  ›', lambda: configure(plugin.key))
        self.action.setObjectName('pluginConfigure_' + plugin.key)
        self.action.setAccessibleName(plugin.action)
        self.action.setFont(ui_font(13, 500))
        footer.addWidget(self.action)
        box.addLayout(footer)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if not theme.paint_animation_surface(self, painter, self.rect(), ui_px(12)):
                theme.paint_surface(painter, self.rect(), ui_px(12), fill='sheet', border='border')


class PluginCatalog(QWidget):
    def __init__(self, plugins, configure, toggle, parent):
        super().__init__(parent)
        self.setObjectName('pluginCatalog')
        self.plugins = plugins
        self.controls, self.cards = {}, {}
        self.enabled = {}
        self._layout_key = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll, canvas = scroll_page()
        outer.addWidget(self.scroll)
        canvas_layout = QVBoxLayout(canvas)
        canvas_layout.setContentsMargins(ui_px(32), ui_px(36), ui_px(32), ui_px(32))
        self.content = QWidget()
        self.content.setMaximumWidth(ui_px(1040))
        self.content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        canvas_layout.addWidget(self.content, 0, Qt.AlignmentFlag.AlignHCenter)
        canvas_layout.addStretch()
        column = QVBoxLayout(self.content)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        self.header = QGridLayout()
        self.header.setHorizontalSpacing(ui_px(24))
        self.header.setVerticalSpacing(ui_px(8))
        title = QLabel('插件', objectName='pluginPageTitle')
        title.setFont(ui_font(26, 600))
        self.header.addWidget(title, 0, 0)
        intro = QLabel('按需扩展，让工作空间更顺手。', objectName='pluginMuted')
        intro.setFont(ui_font(13, 400))
        intro.setWordWrap(True)
        self.header.addWidget(intro, 1, 0)
        self.search = QLineEdit(objectName='pluginSearch')
        self.search.setPlaceholderText('搜索插件')
        self.search.setAccessibleName('搜索插件')
        self.search.setClearButtonEnabled(True)
        self.search.setFont(ui_font(13, 400))
        self.search.setMinimumWidth(ui_px(170))
        self.search_icon = self.search.addAction(QIcon(), QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(self._relayout)
        self.header.setColumnStretch(0, 1)
        column.addLayout(self.header)
        column.addSpacing(ui_px(30))
        tabs = QHBoxLayout()
        tabs.setSpacing(ui_px(6))
        self.group = QButtonGroup(self)
        self.all_tab = button('全部插件', lambda: self._relayout(), 'pluginFilter')
        self.enabled_tab = button('已启用', lambda: self._relayout(), 'pluginFilter')
        for tab in (self.all_tab, self.enabled_tab):
            tab.setFont(ui_font(13, 500))
            tab.setCheckable(True)
            self.group.addButton(tab)
            tabs.addWidget(tab)
        self.all_tab.setChecked(True)
        tabs.addStretch()
        column.addLayout(tabs)
        column.addSpacing(ui_px(28))
        section = QHBoxLayout()
        section_title = QLabel('内置插件', objectName='pluginSectionTitle')
        section_title.setFont(ui_font(14, 600))
        section.addWidget(section_title)
        section.addStretch()
        self.count = QLabel(objectName='pluginMuted')
        self.count.setFont(ui_font(12, 400))
        section.addWidget(self.count)
        column.addLayout(section)
        column.addSpacing(ui_px(14))
        self.grid = QGridLayout()
        self.grid.setSpacing(ui_px(18))
        for plugin in plugins:
            card = PluginCard(plugin, configure, toggle)
            self.cards[plugin.key] = card
            self.controls[plugin.key] = (card.switch, card.status, card.action)
        column.addLayout(self.grid)
        self.empty = QWidget(objectName='pluginEmpty')
        empty_box = QVBoxLayout(self.empty)
        empty_box.setContentsMargins(16, ui_px(48), 16, ui_px(48))
        empty_title = QLabel('没有找到匹配的插件', objectName='pluginEmptyTitle')
        empty_title.setFont(ui_font(16, 500))
        empty_box.addWidget(empty_title, 0, Qt.AlignmentFlag.AlignHCenter)
        self.empty_hint = QLabel(objectName='pluginMuted')
        self.empty_hint.setFont(ui_font(13, 400))
        self.empty_hint.setWordWrap(True)
        empty_box.addWidget(self.empty_hint, 0, Qt.AlignmentFlag.AlignHCenter)
        reset = button('查看全部插件', self._reset, 'pluginReset')
        empty_box.addWidget(reset, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addWidget(self.empty)
        self.error = QLabel(objectName='pluginError')
        self.error.setWordWrap(True)
        self.error.hide()
        column.addSpacing(ui_px(12))
        column.addWidget(self.error)
        self.content.installEventFilter(self)
        self.scroll.viewport().installEventFilter(self)
        self._appearance = None
        theme.style_widget(self,
            'QWidget#pluginCatalog, QFrame#pluginCard { background:transparent; border:0; }'
            'QLabel { color:@ink; background:transparent; border:0; }'
            'QLabel#pluginPageTitle { font-size:26px; font-weight:700; }'
            'QLabel#pluginName { font-size:15px; font-weight:500; }'
            'QLabel#pluginEmptyTitle { font-size:16px; font-weight:500; }'
            'QLabel#pluginSectionTitle { font-size:14px; font-weight:500; }'
            'QLabel#pluginMuted { color:@muted; font-size:12px; }'
            'QLabel#pluginDescription { color:@muted; font-size:13px; }'
            'QLabel#pluginError { color:@danger; }'
            'QLineEdit#pluginSearch { color:@ink; background:@field; border:1px solid @border;'
            ' border-radius:10px; padding:9px 10px; font-size:13px; }'
            'QLineEdit#pluginSearch:focus { border-color:@focus; }'
            'QPushButton { color:@ink; background:transparent; border:0; padding:8px 12px;'
            ' border-radius:8px; font-size:13px; }'
            'QPushButton:hover { background:@hover; }'
            'QFrame#pluginCard QPushButton { padding:4px 8px; }'
            'QPushButton:disabled { color:@muted; }'
            'QPushButton#pluginFilter { color:@muted; padding:8px 16px; border-radius:16px; }'
            'QPushButton#pluginFilter:checked { color:@ink; background:@selected; }'
            'QPushButton#pluginReset { margin-top:12px; border:1px solid @border; }')

    def sizeHint(self):
        return QSize(ui_px(980), ui_px(580))

    def sync(self, enabled):
        self.enabled = enabled
        self.enabled_tab.setText(f'已启用 {sum(enabled.values())}')
        appearance = (theme.is_dark(), theme.animation_enabled(), theme.token('muted'))
        if self._appearance != appearance:
            from codepulse.desktop.workspace.desktop_workspace import icon
            self.search_icon.setIcon(icon('search', theme.token('muted'), self.devicePixelRatioF(), 16))
            self._appearance = appearance
            for card in self.cards.values():
                card.update()
        self._relayout()

    def _reset(self):
        self.all_tab.setChecked(True)
        self.search.clear()
        self._relayout()

    def _relayout(self, *_):
        query = self.search.text().strip().casefold()
        keys = tuple(plugin.key for plugin in self.plugins
                     if (not self.enabled_tab.isChecked() or self.enabled.get(plugin.key, False))
                     and all(word in f'{plugin.title} {plugin.description} {plugin.key}'.casefold()
                             for word in query.split()))
        width = self.content.width()
        columns = 2 if width >= ui_px(740) else 1
        key = (keys, columns)
        if self._layout_key != key:
            self._layout_key = key
            while self.grid.count():
                self.grid.takeAt(0)
            for plugin_key, card in self.cards.items():
                card.setVisible(plugin_key in keys)
            for index, plugin_key in enumerate(keys):
                self.grid.addWidget(self.cards[plugin_key], index // columns, index % columns)
            self.grid.setColumnStretch(0, 1)
            self.grid.setColumnStretch(1, 1 if columns == 2 else 0)
        self.count.setText(f'{len(keys)} 个插件')
        self.empty.setVisible(not keys)
        self.empty_hint.setText('试试其他关键词，或查看全部插件。' if query else '开启插件后，会显示在这里。')
        compact = width < ui_px(600)
        if getattr(self, '_compact', None) != compact:
            self._compact = compact
            self.header.removeWidget(self.search)
            self.search.setMaximumWidth(16777215 if compact else ui_px(260))
            self.header.addWidget(self.search, 2 if compact else 0, 0 if compact else 1,
                                  1 if compact else 2, 1)

    def eventFilter(self, watched, event):
        if watched is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            width = max(1, min(ui_px(1040), self.scroll.viewport().width() - ui_px(64)))
            self.content.setFixedWidth(width)
        if watched is self.content and event.type() == QEvent.Type.Resize:
            self._relayout()
        return super().eventFilter(watched, event)
