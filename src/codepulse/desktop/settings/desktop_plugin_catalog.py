"""Responsive, searchable catalog for installed plugins and the plugin marketplace."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from codepulse.desktop.automation.desktop_automation_ui import button, scroll_page
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.theme.desktop_ui import ui_font


class PluginIcon(QWidget):
    def __init__(self, *, accent_dark: str = '#b9b0ff', accent_light: str = '#6f5bcb'):
        super().__init__()
        self._accent_dark = accent_dark
        self._accent_light = accent_light
        self.setFixedSize(ui_px(36), ui_px(36))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon

        dark = theme.is_dark()
        ink = QColor(self._accent_dark if dark else self._accent_light)
        gradient = QLinearGradient(0, 0, self.width(), self.height())
        base = QColor(ink)
        base.setAlpha(42 if dark else 25)
        gradient.setColorAt(0, base)
        base.setAlpha(18 if dark else 10)
        gradient.setColorAt(1, base)
        with QPainter(self) as painter:
            theme.paint_surface(painter, self.rect(), ui_px(10), fill=gradient, border=None)
            inset = ui_px(8)
            paint_icon(
                painter,
                'tool_skill',
                ink.name(),
                QRectF(self.rect()).adjusted(inset, inset, -inset, -inset),
            )


class PluginCard(QFrame):
    def __init__(self, plugin, configure, toggle, uninstall=None):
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
        version = getattr(plugin, 'version', '')
        title_text = f'{plugin.title}  v{version}' if version else plugin.title
        title = QLabel(title_text, objectName='pluginName')
        title.setFont(ui_font(15, 600))
        names.addWidget(title)
        cat_parts = [getattr(plugin, 'category', '外观与体验')]
        caps = getattr(plugin, 'capabilities', ())
        if caps:
            cat_parts.extend(caps)
        category = QLabel(' · '.join(cat_parts), objectName='pluginMuted')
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
        if uninstall is not None and getattr(plugin, 'can_uninstall', False):
            self.uninstall_btn = button('卸载', lambda: uninstall(plugin.key), 'pluginDangerAction')
            self.uninstall_btn.setObjectName('pluginUninstall_' + plugin.key)
            self.uninstall_btn.setAccessibleName('卸载' + plugin.title)
            self.uninstall_btn.setFont(ui_font(12, 500))
            footer.addWidget(self.uninstall_btn)
        self.action = button(plugin.action + '  ›', lambda: configure(plugin.key))
        self.action.setObjectName('pluginConfigure_' + plugin.key)
        self.action.setAccessibleName(plugin.action)
        self.action.setFont(ui_font(13, 500))
        footer.addWidget(self.action)
        box.addLayout(footer)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if not theme.paint_animation_surface(self, painter, self.rect(), ui_px(12)):
                theme.paint_surface(painter, self.rect(), ui_px(12), fill='wash', border='border')


class MarketplaceCard(QFrame):
    def __init__(self, entry, install_cb):
        super().__init__()
        self.setObjectName('pluginCard')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.entry = entry
        box = QVBoxLayout(self)
        box.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(12))
        box.setSpacing(ui_px(10))
        heading = QHBoxLayout()
        heading.setSpacing(ui_px(10))
        heading.addWidget(PluginIcon(accent_dark='#67c5df', accent_light='#0d9488'))
        names = QVBoxLayout()
        names.setSpacing(ui_px(2))
        title = QLabel(f'{entry.name}  v{entry.version}', objectName='pluginName')
        title.setFont(ui_font(15, 600))
        names.addWidget(title)
        meta_parts = [entry.category, entry.registry_name]
        if entry.capabilities:
            meta_parts.extend(entry.capabilities)
        meta = QLabel(' · '.join(p for p in meta_parts if p), objectName='pluginMuted')
        meta.setFont(ui_font(12, 400))
        names.addWidget(meta)
        heading.addLayout(names, 1)
        box.addLayout(heading)
        description = QLabel(entry.description, objectName='pluginDescription')
        description.setWordWrap(True)
        description.setFont(ui_font(13, 400))
        box.addWidget(description)
        footer = QHBoxLayout()
        author = QLabel(entry.author or '社区贡献', objectName='pluginMuted')
        author.setFont(ui_font(12, 400))
        footer.addWidget(author)
        footer.addStretch()
        self.install_btn = button('安装', lambda: install_cb(entry), 'pluginInstallAction')
        self.install_btn.setObjectName('marketInstall_' + entry.id)
        self.install_btn.setAccessibleName('安装' + entry.name)
        self.install_btn.setFont(ui_font(13, 500))
        footer.addWidget(self.install_btn)
        box.addLayout(footer)

    def set_installed(self, installed: bool, *, installed_version: str | None = None):
        from codepulse.plugins.marketplace import is_newer_version

        if installed and installed_version and is_newer_version(self.entry.version, installed_version):
            self.install_btn.setEnabled(True)
            self.install_btn.setText(f'更新至 v{self.entry.version}')
            self.install_btn.setObjectName('marketUpdate_' + self.entry.id)
        else:
            self.install_btn.setEnabled(not installed)
            self.install_btn.setText('已安装' if installed else '安装')
            self.install_btn.setObjectName('marketInstall_' + self.entry.id)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if not theme.paint_animation_surface(self, painter, self.rect(), ui_px(12)):
                theme.paint_surface(painter, self.rect(), ui_px(12), fill='wash', border='border')


class PluginCatalog(QWidget):
    def __init__(
        self,
        plugins,
        configure,
        toggle,
        parent,
        *,
        uninstall=None,
        market_entries=(),
        install_market=None,
        import_zip=None,
        install_url=None,
        add_registry=None,
    ):
        super().__init__(parent)
        self.setObjectName('pluginCatalog')
        self.plugins = tuple(plugins)
        self._configure = configure
        self._toggle = toggle
        self._uninstall = uninstall
        self._install_market = install_market
        self.market_entries = tuple(market_entries)
        self.controls, self.cards = {}, {}
        self.market_cards = {}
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
        intro = QLabel('按需扩展技能、子 Agent、Hooks、MCP 与外观主题。', objectName='pluginMuted')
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
        column.addSpacing(ui_px(26))

        self.toolbar_grid = QGridLayout()
        self.toolbar_grid.setContentsMargins(0, 0, 0, 0)
        self.toolbar_grid.setHorizontalSpacing(ui_px(12))
        self.toolbar_grid.setVerticalSpacing(ui_px(10))

        self.tabs_widget = QWidget()
        tabs_row = QHBoxLayout(self.tabs_widget)
        tabs_row.setContentsMargins(0, 0, 0, 0)
        tabs_row.setSpacing(ui_px(6))
        self.group = QButtonGroup(self)
        self.all_tab = button('全部插件', lambda: self._relayout(), 'pluginFilter')
        self.enabled_tab = button('已启用', lambda: self._relayout(), 'pluginFilter')
        self.market_tab = button('发现市场', lambda: self._relayout(), 'pluginFilter')
        for tab in (self.all_tab, self.enabled_tab, self.market_tab):
            tab.setFont(ui_font(13, 500))
            tab.setCheckable(True)
            self.group.addButton(tab)
            tabs_row.addWidget(tab)
        self.all_tab.setChecked(True)
        tabs_row.addStretch()
        self.toolbar_grid.addWidget(self.tabs_widget, 0, 0)

        self.actions_widget = QWidget()
        actions_row = QHBoxLayout(self.actions_widget)
        actions_row.setContentsMargins(0, 0, 0, 0)
        actions_row.setSpacing(ui_px(6))
        if import_zip is not None:
            self.import_zip_btn = button('导入 .zip', import_zip, 'pluginImportZip')
            self.import_zip_btn.setProperty('pluginToolbarAction', True)
            self.import_zip_btn.setFont(ui_font(12, 500))
            actions_row.addWidget(self.import_zip_btn)
        if install_url is not None:
            self.install_url_btn = button('URL 安装', install_url, 'pluginInstallUrl')
            self.install_url_btn.setProperty('pluginToolbarAction', True)
            self.install_url_btn.setFont(ui_font(12, 500))
            actions_row.addWidget(self.install_url_btn)
        if add_registry is not None:
            self.add_registry_btn = button('市场源', add_registry, 'pluginAddRegistry')
            self.add_registry_btn.setProperty('pluginToolbarAction', True)
            self.add_registry_btn.setFont(ui_font(12, 500))
            actions_row.addWidget(self.add_registry_btn)
        self.toolbar_grid.setColumnStretch(0, 1)
        self.toolbar_grid.addWidget(self.actions_widget, 0, 1, Qt.AlignmentFlag.AlignRight)
        column.addLayout(self.toolbar_grid)
        column.addSpacing(ui_px(24))
        section = QHBoxLayout()
        self.section_title = QLabel('已安装插件', objectName='pluginSectionTitle')
        self.section_title.setFont(ui_font(14, 600))
        section.addWidget(self.section_title)
        section.addStretch()
        self.count = QLabel(objectName='pluginMuted')
        self.count.setFont(ui_font(12, 400))
        section.addWidget(self.count)
        column.addLayout(section)
        column.addSpacing(ui_px(8))
        self.busy_banner = QLabel(objectName='pluginMuted')
        self.busy_banner.setFont(ui_font(12, 500))
        self.busy_banner.setWordWrap(True)
        self.busy_banner.hide()
        column.addWidget(self.busy_banner)
        column.addSpacing(ui_px(6))
        self.grid = QGridLayout()
        self.grid.setSpacing(ui_px(18))
        column.addLayout(self.grid)
        self._build_installed_cards()
        self._build_market_cards()

        self.empty = QWidget(objectName='pluginEmpty')
        empty_box = QVBoxLayout(self.empty)
        empty_box.setContentsMargins(16, ui_px(48), 16, ui_px(48))
        self.empty_title = QLabel('没有找到匹配的插件', objectName='pluginEmptyTitle')
        self.empty_title.setFont(ui_font(16, 500))
        empty_box.addWidget(self.empty_title, 0, Qt.AlignmentFlag.AlignHCenter)
        self.empty_hint = QLabel(objectName='pluginMuted')
        self.empty_hint.setFont(ui_font(13, 400))
        self.empty_hint.setWordWrap(True)
        empty_box.addWidget(self.empty_hint, 0, Qt.AlignmentFlag.AlignHCenter)
        self.reset_button = button('查看全部插件', self._reset, 'pluginReset')
        empty_box.addWidget(self.reset_button, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addWidget(self.empty)
        self.error = QLabel(objectName='pluginError')
        self.error.setWordWrap(True)
        self.error.hide()
        column.addSpacing(ui_px(12))
        column.addWidget(self.error)
        self.content.installEventFilter(self)
        self.scroll.viewport().installEventFilter(self)
        self._appearance = None
        theme.style_widget(
            self,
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
            'QPushButton[pluginToolbarAction="true"] { border:1px solid @border; padding:6px 12px;'
            ' border-radius:8px; font-size:12px; }'
            'QPushButton#pluginInstallAction { color:@accent; border:1px solid @border;'
            ' padding:4px 12px; border-radius:8px; }'
            'QPushButton#pluginDangerAction { color:@danger; }'
            'QPushButton:disabled { color:@muted; }'
            'QPushButton#pluginFilter { color:@muted; padding:8px 16px; border-radius:16px; }'
            'QPushButton#pluginFilter:checked { color:@ink; background:@selected; }'
            'QPushButton#pluginReset { margin-top:12px; border:1px solid @border; }',
        )

    def _clear_grid(self):
        while self.grid.count():
            self.grid.takeAt(0)

    def _build_installed_cards(self):
        for card in self.cards.values():
            card.hide()
            card.setParent(None)
            card.deleteLater()
        self.cards.clear()
        self.controls.clear()
        for plugin in self.plugins:
            card = PluginCard(plugin, self._configure, self._toggle, self._uninstall)
            self.cards[plugin.key] = card
            self.controls[plugin.key] = (card.switch, card.status, card.action)

    def _build_market_cards(self):
        for card in self.market_cards.values():
            card.hide()
            card.setParent(None)
            card.deleteLater()
        self.market_cards.clear()
        if self._install_market is None:
            return
        for entry in self.market_entries:
            card = MarketplaceCard(entry, self._install_market)
            self.market_cards[entry.id] = card

    def set_plugins(self, plugins):
        self._clear_grid()
        self.plugins = tuple(plugins)
        self._build_installed_cards()
        self._layout_key = None
        self._sync_market_installed_flags()
        self._relayout()

    def set_market_entries(self, entries):
        self._clear_grid()
        self.market_entries = tuple(entries)
        self._build_market_cards()
        self._layout_key = None
        self._sync_market_installed_flags()
        self._relayout()

    def set_busy(self, message: str | None):
        busy = bool(message)
        if busy:
            self.busy_banner.setText(str(message))
            self.busy_banner.show()
        else:
            self.busy_banner.hide()
        for attr in ('import_zip_btn', 'install_url_btn', 'add_registry_btn'):
            btn = getattr(self, attr, None)
            if btn is not None:
                btn.setEnabled(not busy)

    def _sync_market_installed_flags(self):
        installed_versions = {p.key: getattr(p, 'version', '1.0.0') for p in self.plugins}
        for eid, card in self.market_cards.items():
            if eid in installed_versions:
                card.set_installed(True, installed_version=installed_versions[eid])
            else:
                card.set_installed(False)

    def sizeHint(self):
        return QSize(ui_px(980), ui_px(580))

    def sync(self, enabled):
        self.enabled = enabled
        self.enabled_tab.setText(f'已启用 {sum(enabled.values())}')
        self._sync_market_installed_flags()
        appearance = (theme.is_dark(), theme.animation_enabled(), theme.token('muted'))
        if self._appearance != appearance:
            from codepulse.desktop.workspace.desktop_workspace import icon

            self.search_icon.setIcon(icon('search', theme.token('muted'), self.devicePixelRatioF(), 16))
            self._appearance = appearance
            for card in self.cards.values():
                card.update()
            for card in self.market_cards.values():
                card.update()
        self._relayout()

    def _reset(self):
        self.all_tab.setChecked(True)
        self.search.clear()
        self._relayout()

    def _relayout(self, *_):
        query = self.search.text().strip().casefold()
        in_market = self.market_tab.isChecked()
        width = self.content.width()
        columns = 2 if width >= ui_px(740) else 1

        if in_market:
            self.section_title.setText('发现与安装插件')
            keys = tuple(
                entry.id
                for entry in self.market_entries
                if all(
                    word in f'{entry.name} {entry.description} {entry.id} {entry.category} {" ".join(entry.capabilities)}'.casefold()
                    for word in query.split()
                )
            )
            key = ('market', keys, columns)
            if self._layout_key != key:
                self._layout_key = key
                self._clear_grid()
                for card in self.cards.values():
                    card.setVisible(False)
                for eid, card in self.market_cards.items():
                    card.setVisible(eid in keys)
                for index, eid in enumerate(keys):
                    self.grid.addWidget(self.market_cards[eid], index // columns, index % columns)
                self.grid.setColumnStretch(0, 1)
                self.grid.setColumnStretch(1, 1 if columns == 2 else 0)
            self.count.setText(f'{len(keys)} 个可安装插件')
            self.empty.setVisible(not keys)
            self.empty_title.setText('没有找到匹配的市场插件')
            self.empty_hint.setText('可以尝试其他关键词，或点击右上角「导入本地 (.zip)」/「从 URL 安装」。')
            self.reset_button.setVisible(bool(query))
        else:
            self.section_title.setText('已安装插件')
            keys = tuple(
                plugin.key
                for plugin in self.plugins
                if (not self.enabled_tab.isChecked() or self.enabled.get(plugin.key, False))
                and all(
                    word in f'{plugin.title} {plugin.description} {plugin.key}'.casefold()
                    for word in query.split()
                )
            )
            key = (keys, columns)
            if self._layout_key != key:
                self._layout_key = key
                self._clear_grid()
                for card in self.market_cards.values():
                    card.setVisible(False)
                for plugin_key, card in self.cards.items():
                    card.setVisible(plugin_key in keys)
                for index, plugin_key in enumerate(keys):
                    self.grid.addWidget(self.cards[plugin_key], index // columns, index % columns)
                self.grid.setColumnStretch(0, 1)
                self.grid.setColumnStretch(1, 1 if columns == 2 else 0)
            self.count.setText(f'{len(keys)} 个插件')
            self.empty.setVisible(not keys)
            if not self.plugins:
                self.empty_title.setText('尚未安装可选插件')
                self.empty_hint.setText('点击「发现市场」一键安装精选插件，或导入本地 .zip / URL 插件包。')
                self.reset_button.setVisible(False)
            else:
                self.empty_title.setText('没有找到匹配的插件')
                self.empty_hint.setText('试试其他关键词，或查看全部插件。' if query else '开启插件后，会显示在这里。')
                self.reset_button.setVisible(True)

        compact = width < ui_px(600)
        if getattr(self, '_compact', None) != compact:
            self._compact = compact
            self.header.removeWidget(self.search)
            self.search.setMaximumWidth(16777215 if compact else ui_px(260))
            self.header.addWidget(
                self.search,
                2 if compact else 0,
                0 if compact else 1,
                1 if compact else 2,
                1,
            )
        stacked_toolbar = width < ui_px(760)
        if getattr(self, '_stacked_toolbar', None) != stacked_toolbar:
            self._stacked_toolbar = stacked_toolbar
            self.toolbar_grid.removeWidget(self.actions_widget)
            if stacked_toolbar:
                self.toolbar_grid.addWidget(self.actions_widget, 1, 0, Qt.AlignmentFlag.AlignLeft)
            else:
                self.toolbar_grid.addWidget(self.actions_widget, 0, 1, Qt.AlignmentFlag.AlignRight)

    def eventFilter(self, watched, event):
        if watched is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            width = max(1, min(ui_px(1040), self.scroll.viewport().width() - ui_px(64)))
            self.content.setFixedWidth(width)
        if watched is self.content and event.type() == QEvent.Type.Resize:
            self._relayout()
        return super().eventFilter(watched, event)
