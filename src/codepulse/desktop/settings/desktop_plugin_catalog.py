"""Responsive, searchable catalog for installed plugins and the plugin marketplace."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QRectF, QSize, Qt
from PySide6.QtGui import QIcon, QPainter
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
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar, install_reveal_scrollbars
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.desktop.shell.desktop_usage_kit import (
    PillSegmentButton,
    SegmentedTrack,
    USAGE_MARGIN_BOTTOM,
    USAGE_MARGIN_H,
    USAGE_MARGIN_TOP,
    UsageAccentBadge,
    UsageCard,
    UsageKpiCard,
    UsagePillButton,
    UsageRowRule,
    paint_card_row_hover,
    paint_usage_card,
    usage_max_width,
    usage_ui_font,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.theme.desktop_ui import ui_font


def _plugin_visual(category: str, key: str = "") -> tuple[str, str]:
    blob = f"{category} {key}".casefold()
    if any(k in blob for k in ("外观", "主题", "theme", "wallpaper")):
        return "tool_skill", "blue"
    if any(k in blob for k in ("安全", "审查", "review", "audit", "guard")):
        return "kit_shield", "green"
    if any(k in blob for k in ("效率", "工作流", "agent", "mcp", "skill")):
        return "kit_bolt", "amber"
    return "tool_plugin", "blue"


class PluginIcon(UsageAccentBadge):
    """Usage-dashboard-styled tinted rounded-square badge for plugin cards."""

    def __init__(self, *, symbol: str = 'tool_skill', tone: str = 'blue'):
        super().__init__(symbol, tone=tone, size=34, icon_size=17, radius=8.0)


class _SpotlightRow(QFrame):
    """Compact marketplace recommendation row inside the UsageCard spotlight list."""

    def __init__(
        self,
        entry,
        on_install,
        *,
        show_rule: bool = False,
        round_top: bool = False,
        round_bottom: bool = False,
        card_radius: int = 12,
        parent=None,
    ):
        super().__init__(parent)
        self.entry = entry
        self._has_rule = bool(show_rule)
        self._round_top = bool(round_top)
        self._round_bottom = bool(round_bottom)
        self._card_radius = card_radius
        self._hovered = False
        self.setObjectName('pluginSpotRow')
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        wrap = QVBoxLayout(self)
        wrap.setContentsMargins(0, 0, 0, 0)
        wrap.setSpacing(0)
        if show_rule:
            wrap.addWidget(UsageRowRule(self))

        inner = QWidget(self)
        hl = QHBoxLayout(inner)
        hl.setContentsMargins(ui_px(16), ui_px(11), ui_px(14), ui_px(11))
        hl.setSpacing(ui_px(12))
        sym, tone = _plugin_visual(entry.category, entry.id)
        hl.addWidget(UsageAccentBadge(sym, tone=tone, size=30, icon_size=15, radius=8.0, parent=inner), 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        name_lbl = QLabel(f'{entry.name}  v{entry.version}', inner)
        name_lbl.setObjectName('pluginName')
        name_lbl.setFont(usage_ui_font(13, 500, tnum=True))
        title_row.addWidget(name_lbl, 0)
        if entry.category:
            cat_lbl = QLabel(entry.category, inner)
            cat_lbl.setObjectName('pluginCapPill')
            cat_lbl.setFont(usage_ui_font(11, 400))
            title_row.addWidget(cat_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)
        col.addLayout(title_row)

        desc_lbl = QLabel(entry.description, inner)
        desc_lbl.setObjectName('pluginDescription')
        desc_lbl.setFont(usage_ui_font(12, 400))
        col.addWidget(desc_lbl)
        hl.addLayout(col, 1)

        btn = UsagePillButton('安装', height=28, primary=True, parent=inner)
        btn.clicked.connect(lambda _c=False, e=entry: on_install(e))
        hl.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
        wrap.addWidget(inner)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self.update()
        return super().event(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def paintEvent(self, event):
        if self._hovered:
            top = 1 if self._has_rule else 0
            rect = QRectF(0.0, float(top), float(self.width()), max(0.0, float(self.height() - top)))
            with QPainter(self) as painter:
                paint_card_row_hover(
                    painter,
                    rect,
                    card_radius=self._card_radius,
                    round_top=self._round_top,
                    round_bottom=self._round_bottom,
                )
        super().paintEvent(event)


class PluginCard(QFrame):
    def __init__(self, plugin, configure, toggle, uninstall=None):
        super().__init__()
        self.setObjectName('pluginCard')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self._hovered = False
        self.plugin = plugin
        box = QVBoxLayout(self)
        box.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(12))
        box.setSpacing(ui_px(10))
        heading = QHBoxLayout()
        heading.setSpacing(ui_px(12))
        sym, tone = _plugin_visual(getattr(plugin, 'category', ''), getattr(plugin, 'key', ''))
        heading.addWidget(PluginIcon(symbol=sym, tone=tone))
        names = QVBoxLayout()
        names.setSpacing(ui_px(3))
        version = getattr(plugin, 'version', '')
        title_text = f'{plugin.title}  v{version}' if version else plugin.title
        title = QLabel(title_text, objectName='pluginName')
        title.setFont(usage_ui_font(13.5, 500, tnum=True))
        names.addWidget(title)
        pills_row = QHBoxLayout()
        pills_row.setSpacing(ui_px(6))
        cat_text = getattr(plugin, 'category', '外观与体验')
        if cat_text:
            c_pill = QLabel(cat_text, objectName='pluginCapPill')
            c_pill.setFont(usage_ui_font(11, 400))
            pills_row.addWidget(c_pill, 0)
        for cap in getattr(plugin, 'capabilities', ())[:3]:
            cap_pill = QLabel(str(cap), objectName='pluginCapPill')
            cap_pill.setFont(usage_ui_font(11, 400))
            pills_row.addWidget(cap_pill, 0)
        pills_row.addStretch(1)
        names.addLayout(pills_row)
        heading.addLayout(names, 1)
        self.switch = SettingsSwitch()
        self.switch.setObjectName('pluginSwitch_' + plugin.key)
        self.switch.setAccessibleName('启用' + plugin.title)
        self.switch.clicked.connect(lambda checked: toggle(plugin.key, checked))
        heading.addWidget(self.switch, 0, Qt.AlignmentFlag.AlignTop)
        box.addLayout(heading)
        description = QLabel(plugin.description, objectName='pluginDescription')
        description.setWordWrap(True)
        description.setFont(usage_ui_font(12.5, 400))
        box.addWidget(description)
        footer = QHBoxLayout()
        self.status = QLabel(objectName='pluginMuted')
        self.status.setFont(usage_ui_font(12, 400))
        footer.addWidget(self.status)
        footer.addStretch()
        if uninstall is not None and getattr(plugin, 'can_uninstall', False):
            self.uninstall_btn = button('卸载', lambda: uninstall(plugin.key), 'pluginDangerAction')
            self.uninstall_btn.setObjectName('pluginUninstall_' + plugin.key)
            self.uninstall_btn.setAccessibleName('卸载' + plugin.title)
            self.uninstall_btn.setFont(usage_ui_font(12, 500))
            footer.addWidget(self.uninstall_btn)
        self.action = button(plugin.action + ' ›', lambda: configure(plugin.key))
        self.action.setObjectName('pluginConfigure_' + plugin.key)
        self.action.setAccessibleName(plugin.action)
        self.action.setFont(usage_ui_font(12, 500))
        footer.addWidget(self.action)
        box.addLayout(footer)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            paint_usage_card(self, painter, radius=12, hovered=self._hovered)


class MarketplaceCard(QFrame):
    def __init__(self, entry, install_cb):
        super().__init__()
        self.setObjectName('pluginCard')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self._hovered = False
        self.entry = entry
        box = QVBoxLayout(self)
        box.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(12))
        box.setSpacing(ui_px(10))
        heading = QHBoxLayout()
        heading.setSpacing(ui_px(12))
        m_sym, m_tone = _plugin_visual(entry.category, entry.id)
        heading.addWidget(PluginIcon(symbol=m_sym, tone=m_tone))
        names = QVBoxLayout()
        names.setSpacing(ui_px(3))
        title = QLabel(f'{entry.name}  v{entry.version}', objectName='pluginName')
        title.setFont(usage_ui_font(13.5, 500, tnum=True))
        names.addWidget(title)
        pills_row = QHBoxLayout()
        pills_row.setSpacing(ui_px(6))
        for tag in [entry.category, entry.registry_name, *entry.capabilities[:2]]:
            if tag:
                p_lbl = QLabel(str(tag), objectName='pluginCapPill')
                p_lbl.setFont(usage_ui_font(11, 400))
                pills_row.addWidget(p_lbl, 0)
        pills_row.addStretch(1)
        names.addLayout(pills_row)
        heading.addLayout(names, 1)
        box.addLayout(heading)
        description = QLabel(entry.description, objectName='pluginDescription')
        description.setWordWrap(True)
        description.setFont(usage_ui_font(12.5, 400))
        box.addWidget(description)
        footer = QHBoxLayout()
        author = QLabel(entry.author or '社区贡献', objectName='pluginMuted')
        author.setFont(usage_ui_font(12, 400))
        footer.addWidget(author)
        footer.addStretch()
        self.install_btn = button('安装', lambda: install_cb(entry), 'pluginInstallAction')
        self.install_btn.setProperty('pluginInstallAction', True)
        self.install_btn.setObjectName('marketInstall_' + entry.id)
        self.install_btn.setAccessibleName('安装' + entry.name)
        self.install_btn.setFont(usage_ui_font(12, 500))
        self.install_btn.setFixedHeight(ui_px(26))
        footer.addWidget(self.install_btn)
        box.addLayout(footer)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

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
            paint_usage_card(self, painter, radius=12, hovered=self._hovered)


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
        install_reveal_scrollbars(self.scroll, width=RevealScrollBar.HANDLE_WIDTH + 2, bottom_inset=8)
        outer.addWidget(self.scroll)
        canvas_layout = QVBoxLayout(canvas)
        canvas_layout.setContentsMargins(ui_px(USAGE_MARGIN_H), ui_px(USAGE_MARGIN_TOP), ui_px(USAGE_MARGIN_H), ui_px(USAGE_MARGIN_BOTTOM))
        self.content = QWidget()
        self.content.setMaximumWidth(usage_max_width())
        self.content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        canvas_layout.addWidget(self.content, 0, Qt.AlignmentFlag.AlignHCenter)
        canvas_layout.addStretch()
        column = QVBoxLayout(self.content)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        self.header = QGridLayout()
        self.header.setHorizontalSpacing(ui_px(16))
        self.header.setVerticalSpacing(0)
        title = QLabel('插件', objectName='pluginPageTitle')
        title.hide()
        intro = QLabel('按需扩展技能、子 Agent、Hooks、MCP 与外观主题。', objectName='pluginMuted')
        intro.setFont(usage_ui_font(12, 400))
        intro.setWordWrap(True)
        self.header.addWidget(intro, 1, 0, Qt.AlignmentFlag.AlignVCenter)
        self.search = QLineEdit(objectName='pluginSearch')
        self.search.setPlaceholderText('搜索插件')
        self.search.setAccessibleName('搜索插件')
        self.search.setClearButtonEnabled(True)
        self.search.setFont(usage_ui_font(12, 400))
        self.search.setFixedHeight(ui_px(34))
        self.search.setMinimumWidth(ui_px(180))
        self.search_icon = self.search.addAction(QIcon(), QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(self._relayout)
        self.header.setColumnStretch(0, 1)
        column.addLayout(self.header)
        column.addSpacing(ui_px(14))

        self.toolbar_grid = QGridLayout()
        self.toolbar_grid.setContentsMargins(0, 0, 0, 0)
        self.toolbar_grid.setHorizontalSpacing(ui_px(10))
        self.toolbar_grid.setVerticalSpacing(ui_px(10))

        self.tabs_widget = QWidget()
        tabs_row = QHBoxLayout(self.tabs_widget)
        tabs_row.setContentsMargins(0, 0, 0, 0)
        tabs_row.setSpacing(0)
        self.seg_track = SegmentedTrack(self.tabs_widget)
        self.group = QButtonGroup(self)
        self.all_tab = PillSegmentButton('全部插件', self.seg_track)
        self.enabled_tab = PillSegmentButton('已启用', self.seg_track)
        self.market_tab = PillSegmentButton('发现市场', self.seg_track)
        for tab in (self.all_tab, self.enabled_tab, self.market_tab):
            tab.clicked.connect(lambda _c=False: self._relayout())
            self.group.addButton(tab)
            self.seg_track._row.addWidget(tab)
        self.all_tab.setChecked(True)
        tabs_row.addWidget(self.seg_track, 0, Qt.AlignmentFlag.AlignVCenter)
        tabs_row.addStretch()
        self.toolbar_grid.addWidget(self.tabs_widget, 0, 0)

        self.actions_widget = QWidget()
        actions_row = QHBoxLayout(self.actions_widget)
        actions_row.setContentsMargins(0, 0, 0, 0)
        actions_row.setSpacing(ui_px(8))
        if import_zip is not None:
            self.import_zip_btn = UsagePillButton('导入 .zip', height=34, parent=self.actions_widget)
            self.import_zip_btn.setObjectName('pluginImportZip')
            self.import_zip_btn.clicked.connect(import_zip)
            actions_row.addWidget(self.import_zip_btn)
        if install_url is not None:
            self.install_url_btn = UsagePillButton('URL 安装', height=34, parent=self.actions_widget)
            self.install_url_btn.setObjectName('pluginInstallUrl')
            self.install_url_btn.clicked.connect(install_url)
            actions_row.addWidget(self.install_url_btn)
        if add_registry is not None:
            self.add_registry_btn = UsagePillButton('市场源', height=34, parent=self.actions_widget)
            self.add_registry_btn.setObjectName('pluginAddRegistry')
            self.add_registry_btn.clicked.connect(add_registry)
            actions_row.addWidget(self.add_registry_btn)
        self.toolbar_grid.setColumnStretch(0, 1)
        self.toolbar_grid.addWidget(self.actions_widget, 0, 1, Qt.AlignmentFlag.AlignRight)
        column.addLayout(self.toolbar_grid)
        column.addSpacing(ui_px(14))

        # Usage-style 3-column interactive KPI summary strip
        self.kpi_row = QGridLayout()
        self.kpi_row.setContentsMargins(0, 0, 0, 0)
        self.kpi_row.setHorizontalSpacing(ui_px(12))
        self.kpi_row.setVerticalSpacing(ui_px(12))
        self.kpi_installed = UsageKpiCard(
            '已安装插件', str(len(self.plugins)), '查看全部本地与内置扩展', 'tool_plugin', 'blue',
            on_click=lambda: self.all_tab.click(),
            parent=self.content,
        )
        self.kpi_enabled = UsageKpiCard(
            '已启用', '0', '点击筛选当前启用项', 'compact_check', 'ink',
            on_click=lambda: self.enabled_tab.click(),
            parent=self.content,
        )
        self.kpi_market = UsageKpiCard(
            '发现市场', str(len(self.market_entries)), '官方精选与已订阅源', 'kit_bolt', 'blue',
            on_click=lambda: self.market_tab.click(),
            parent=self.content,
        )
        self.kpi_row.addWidget(self.kpi_installed, 0, 0)
        self.kpi_row.addWidget(self.kpi_enabled, 0, 1)
        self.kpi_row.addWidget(self.kpi_market, 0, 2)
        for c_idx in range(3):
            self.kpi_row.setColumnStretch(c_idx, 1)
        column.addLayout(self.kpi_row)
        column.addSpacing(ui_px(16))
        section = QHBoxLayout()
        self.section_title = QLabel('已安装插件', objectName='pluginSectionTitle')
        self.section_title.setFont(usage_ui_font(14, 500))
        section.addWidget(self.section_title)
        section.addStretch()
        self.count = QLabel(objectName='pluginMuted')
        self.count.setFont(usage_ui_font(12, 400, tnum=True))
        section.addWidget(self.count)
        column.addLayout(section)
        column.addSpacing(ui_px(8))
        self.busy_banner = QLabel(objectName='pluginMuted')
        self.busy_banner.setFont(usage_ui_font(12, 500))
        self.busy_banner.setWordWrap(True)
        self.busy_banner.hide()
        column.addWidget(self.busy_banner)
        column.addSpacing(ui_px(4))
        self.grid = QGridLayout()
        self.grid.setSpacing(ui_px(12))
        column.addLayout(self.grid)
        self._build_installed_cards()
        self._build_market_cards()

        self.empty = QWidget(objectName='pluginEmpty')
        empty_box = QVBoxLayout(self.empty)
        empty_box.setContentsMargins(16, ui_px(48), 16, ui_px(48))
        self.empty_title = QLabel('没有找到匹配的插件', objectName='pluginEmptyTitle')
        self.empty_title.setFont(ui_font(14, 500))
        empty_box.addWidget(self.empty_title, 0, Qt.AlignmentFlag.AlignHCenter)
        self.empty_hint = QLabel(objectName='pluginMuted')
        self.empty_hint.setFont(ui_font(13, 400))
        self.empty_hint.setWordWrap(True)
        empty_box.addWidget(self.empty_hint, 0, Qt.AlignmentFlag.AlignHCenter)
        self.reset_button = button('查看全部插件', self._reset, 'pluginReset')
        self.reset_button.setFixedHeight(ui_px(30))
        empty_box.addSpacing(ui_px(12))
        empty_box.addWidget(self.reset_button, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addWidget(self.empty)

        # Spotlight marketplace recommendations card shown on All tab when not searching
        self.spotlight_section = QWidget(self.content)
        spot_col = QVBoxLayout(self.spotlight_section)
        spot_col.setContentsMargins(0, ui_px(18), 0, 0)
        spot_col.setSpacing(ui_px(8))
        spot_hdr = QHBoxLayout()
        spot_title = QLabel('精选市场推荐', objectName='pluginSectionTitle')
        spot_title.setFont(usage_ui_font(14, 500))
        spot_hdr.addWidget(spot_title)
        spot_hdr.addStretch(1)
        spot_more = UsagePillButton('浏览全部市场 ›', height=26, parent=self.spotlight_section)
        spot_more.clicked.connect(lambda: self.market_tab.click())
        spot_hdr.addWidget(spot_more)
        spot_col.addLayout(spot_hdr)
        self.spotlight_card = UsageCard(self.spotlight_section, radius=12)
        self.spotlight_layout = QVBoxLayout(self.spotlight_card)
        self.spotlight_layout.setContentsMargins(1, 1, 1, 1)
        self.spotlight_layout.setSpacing(0)
        self._spotlight_key = None
        spot_col.addWidget(self.spotlight_card)
        column.addWidget(self.spotlight_section)
        self.spotlight_section.hide()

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
            'QLabel#pluginName { font-size:13.5px; font-weight:500; }'
            'QLabel#pluginEmptyTitle { font-size:14px; font-weight:500; }'
            'QLabel#pluginSectionTitle { font-size:14px; font-weight:500; }'
            'QLabel#pluginMuted { color:@muted; font-size:12px; }'
            'QLabel#pluginCapPill { color:@muted; background:@hover; border-radius:5px; padding:1px 6px; font-size:11px; }'
            'QFrame#pluginSpotRow { background:transparent; border:0; }'
            'QLabel#pluginDescription { color:@ink_soft; font-size:12.5px; }'
            'QLabel#pluginError { color:@danger; }'
            'QLineEdit#pluginSearch { color:@ink; background:@sheet; border:1px solid @border;'
            ' border-radius:17px; padding:4px 12px; font-size:12px; }'
            'QLineEdit#pluginSearch:focus { border-color:@focus; }'
            'QPushButton { color:@ink; background:transparent; border:0; padding:5px 10px 7px 10px;'
            ' border-radius:14px; font-size:12px; }'
            'QPushButton:hover { background:@hover; }'
            'QFrame#pluginCard QPushButton { padding:4px 10px 6px 10px; border-radius:12px; font-size:12px; }'
            'QPushButton#pluginImportZip, QPushButton#pluginImportZip:hover, QPushButton#pluginImportZip:disabled,'
            'QPushButton#pluginInstallUrl, QPushButton#pluginInstallUrl:hover, QPushButton#pluginInstallUrl:disabled,'
            'QPushButton#pluginAddRegistry, QPushButton#pluginAddRegistry:hover, QPushButton#pluginAddRegistry:disabled {'
            ' background:transparent; border:0; padding:0; }'
            'QFrame#pluginCard QPushButton[pluginInstallAction="true"] { color:@accent; border:1px solid @accent;'
            ' background:transparent; padding:0 14px 2px 14px; border-radius:13px; font-size:12px; font-weight:500; }'
            'QFrame#pluginCard QPushButton[pluginInstallAction="true"]:hover { background:@hover; }'
            'QFrame#pluginCard QPushButton[pluginInstallAction="true"]:disabled { color:@muted; border-color:@border; }'
            'QPushButton#pluginDangerAction { color:@danger; }'
            'QPushButton:disabled { color:@muted; }'
            'QPushButton#pluginReset { border:1px solid @border; border-radius:15px; padding:0 16px 2px 16px; font-size:12.5px; font-weight:500; }',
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
        self._spotlight_key = None
        self._refresh_kpis()
        self._sync_market_installed_flags()
        self._relayout()

    def set_market_entries(self, entries):
        self._clear_grid()
        self.market_entries = tuple(entries)
        self._build_market_cards()
        self._layout_key = None
        self._spotlight_key = None
        self._refresh_kpis()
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

    def _refresh_kpis(self):
        total = len(self.plugins)
        en = sum(self.enabled.values())
        mkt = len(self.market_entries)
        self.kpi_installed.set_data(str(total), '含内置与用户安装插件', tone='blue' if total else 'ink')
        self.kpi_enabled.set_data(str(en), '点击筛选已启用项' if en else '开启开关即可立即生效', tone='green' if en else 'ink_soft')
        self.kpi_market.set_data(str(mkt), '已订阅市场源插件' if mkt else '点击「市场源」添加订阅', tone='blue' if mkt else 'ink_soft')

    def _rebuild_spotlight(self, *, visible: bool):
        if not visible or self._install_market is None:
            self.spotlight_section.hide()
            return
        installed_ids = {p.key for p in self.plugins}
        recs = [e for e in self.market_entries if e.id not in installed_ids][:4]
        if not recs:
            self.spotlight_section.hide()
            return
        key = tuple((e.id, e.version) for e in recs)
        if key != self._spotlight_key:
            self._spotlight_key = key
            while self.spotlight_layout.count():
                item = self.spotlight_layout.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.hide()
                    w.deleteLater()
            for idx, entry in enumerate(recs):
                row = _SpotlightRow(
                    entry,
                    self._install_market,
                    show_rule=idx > 0,
                    round_top=(idx == 0),
                    round_bottom=(idx == len(recs) - 1),
                    parent=self.spotlight_card,
                )
                self.spotlight_layout.addWidget(row)
                row.show()
        self.spotlight_section.show()
        self.spotlight_card.updateGeometry()

    def _refresh_theme_palette(self):
        for kpi in (self.kpi_installed, self.kpi_enabled, self.kpi_market):
            kpi.refresh_theme()
        self.update()

    def sync(self, enabled):
        self.enabled = enabled
        self.enabled_tab.setText(f'已启用 {sum(enabled.values())}')
        self.enabled_tab._sync_metrics()
        self._refresh_kpis()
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
            if query:
                self.empty_title.setText('没有找到匹配的市场插件')
                self.empty_hint.setText('可以尝试其他关键词，或点击右上角「导入本地 (.zip)」/「从 URL 安装」。')
            else:
                self.empty_title.setText('暂无可安装的市场插件')
                self.empty_hint.setText('点击右上角「市场源」订阅插件市场，或通过「导入本地 (.zip)」/「从 URL 安装」添加插件。')
            self.reset_button.setVisible(bool(query))
            self._rebuild_spotlight(visible=False)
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
            self._rebuild_spotlight(visible=(self.all_tab.isChecked() and not query))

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
        stacked_toolbar = width < ui_px(620)
        if getattr(self, '_stacked_toolbar', None) != stacked_toolbar:
            self._stacked_toolbar = stacked_toolbar
            self.toolbar_grid.removeWidget(self.actions_widget)
            if stacked_toolbar:
                self.toolbar_grid.addWidget(self.actions_widget, 1, 0, Qt.AlignmentFlag.AlignLeft)
            else:
                self.toolbar_grid.addWidget(self.actions_widget, 0, 1, Qt.AlignmentFlag.AlignRight)

    def eventFilter(self, watched, event):
        if watched is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            width = max(1, min(usage_max_width(), self.scroll.viewport().width() - ui_px(USAGE_MARGIN_H * 2)))
            self.content.setFixedWidth(width)
        if watched is self.content and event.type() == QEvent.Type.Resize:
            self._relayout()
        return super().eventFilter(watched, event)
