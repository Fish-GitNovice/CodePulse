"""Responsive, searchable catalog for installed plugins and the plugin marketplace."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QIcon, QPainter, QPalette, QPen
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
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar, install_reveal_scrollbars
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.desktop.shell.desktop_usage_kit import (
    PillSegmentButton,
    RefreshIconButton,
    SegmentedTrack,
    USAGE_MARGIN_BOTTOM,
    USAGE_MARGIN_H,
    USAGE_MARGIN_TOP,
    UsageAccentBadge,
    UsageCard,
    UsagePillButton,
    UsageRowRule,
    UsageStatusDot,
    blue_accent,
    paint_card_row_hover,
    paint_usage_card,
    style_usage_label,
    usage_max_width,
    usage_ui_font,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import draw_text_centred, ui_px
from codepulse.glass.controls import GlassSessionPopup


def _plugin_visual(category: str, key: str = "") -> tuple[str, str]:
    blob = f"{category} {key}".casefold()
    if any(k in blob for k in ("外观", "主题", "theme", "wallpaper")):
        return "tool_skill", "blue"
    if any(k in blob for k in ("模型", "额度", "成本", "quota", "billing", "cost")):
        return "kit_bolt", "blue"
    if any(k in blob for k in ("安全", "审查", "review", "audit", "guard")):
        return "kit_shield", "green"
    if any(k in blob for k in ("效率", "工作流", "agent", "mcp", "skill")):
        return "kit_bolt", "amber"
    return "tool_plugin", "blue"


class PluginIcon(UsageAccentBadge):
    """Usage-dashboard-styled tinted rounded-square badge for plugin cards."""

    def __init__(self, *, symbol: str = 'tool_skill', tone: str = 'blue', size: int = 30, icon_size: int = 15, parent=None):
        super().__init__(symbol, tone=tone, size=size, icon_size=icon_size, radius=8.0, parent=parent)


class _InstallMenuButton(UsagePillButton):
    """Primary pill CTA with a crisp vector dropdown chevron matching UsagePage's range button."""

    def _sync_metrics(self) -> None:
        font = usage_ui_font(12, 500)
        self.setFont(font)
        self.setProperty('_typographyControlHeight', self._base_h)
        self.setFixedHeight(ui_px(self._base_h))
        fm = QFontMetricsF(font)
        self.setFixedWidth(max(ui_px(96), int(round(fm.horizontalAdvance(self.text()))) + ui_px(38)))

    def paintEvent(self, event) -> None:
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            r = rect.height() / 2.0
            active = self._hovered and self.isEnabled()
            dark = theme.is_dark()
            if self._primary and self.isEnabled():
                accent = blue_accent()
                fill = QColor(accent)
                fill.setAlpha(46 if active else 34) if dark else fill.setAlpha(38 if active else 26)
                border = QColor(accent)
                border.setAlpha(150 if active else 110) if dark else border.setAlpha(140 if active else 96)
                col = QColor('#dbe7ff') if dark else QColor('#1d4ed8')
            elif dark:
                fill = QColor('#1c1e26') if active else QColor('#131418')
                border = QColor('#363a47') if active else QColor('#252832')
                col = theme.token_color('ink' if active else 'ink_soft') if self.isEnabled() else theme.token_color('faint')
            else:
                fill = QColor('#f1f3f7') if active else QColor('#ffffff')
                border = QColor('#cbd1dc') if active else QColor('#dfe3eb')
                col = (QColor('#18181b') if active else QColor('#3f4451')) if self.isEnabled() else theme.token_color('faint')
            p.setBrush(fill)
            p.setPen(QPen(border, 1.0))
            p.drawRoundedRect(rect, r, r)
            p.setPen(col)
            text_rect = QRectF(rect.left() + ui_px(13), rect.top(), max(1.0, rect.width() - ui_px(32)), rect.height())
            draw_text_centred(p, text_rect, self.text(), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, font=usage_ui_font(12, 500))
            cx = rect.right() - ui_px(14)
            cy = rect.center().y() + 0.5
            chev_pen = QPen(col, 1.35)
            chev_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            chev_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(chev_pen)
            p.drawLine(QPointF(cx - 3.2, cy - 1.6), QPointF(cx, cy + 1.8))
            p.drawLine(QPointF(cx, cy + 1.8), QPointF(cx + 3.2, cy - 1.6))


class _PluginSwitch(SettingsSwitch):
    """Compact scaled switch matching Automation TaskCard's PulseSwitch while preserving SettingsSwitch type."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hovered = False
        self.setFixedSize(ui_px(36), ui_px(20))
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)

    def refresh_typography(self):
        self.setFixedSize(ui_px(36), ui_px(20))
        self.update()

    def _set_hovered(self, hovered: bool):
        if self._hovered != hovered:
            self._hovered = hovered
            self.update()

    def enterEvent(self, event):
        self._set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_hovered(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hovered(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self._set_hovered(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self._set_hovered(False)
        return super().event(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            theme.paint_switch(
                painter,
                QRectF(1, 1, self.width() - 2, self.height() - 2),
                self.isChecked(),
                hover=self._hovered,
                muted=not self.isEnabled(),
            )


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
        title_row.setSpacing(ui_px(7))
        name_lbl = QLabel(entry.name, inner)
        name_lbl.setObjectName('pluginName')
        name_lbl.setFont(usage_ui_font(13, 500))
        title_row.addWidget(name_lbl, 0)
        if entry.version:
            ver_lbl = QLabel(f'v{entry.version}', inner)
            ver_lbl.setObjectName('pluginVersion')
            ver_lbl.setFont(usage_ui_font(11, 400, tnum=True))
            title_row.addWidget(ver_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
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


class _PluginSearchInput(QLineEdit):
    """Crisp pill search input matching UsagePillButton's geometry and hairline border."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hovered = False
        self.setObjectName('pluginSearch')
        self.setPlaceholderText('搜索插件')
        self.setAccessibleName('搜索插件')
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFont(usage_ui_font(12, 400))
        self.setFixedHeight(ui_px(34))
        self.setMinimumWidth(ui_px(180))
        self._clear_action = self.addAction(QIcon(), QLineEdit.ActionPosition.TrailingPosition)
        self._clear_action.setToolTip('清除')
        self._clear_action.triggered.connect(self.clear)
        self._clear_action.setVisible(False)
        self.textChanged.connect(self._sync_clear_action)
        self._appearance = None
        self.apply_style()

    def _sync_clear_action(self, text: str) -> None:
        self._clear_action.setVisible(bool(text))

    def _left_text_pad(self) -> int:
        return ui_px(32)

    def _right_text_pad(self) -> int:
        return ui_px(12)

    def _apply_placeholder_palette(self) -> None:
        # Suppress Qt's built-in placeholder painting so paintEvent can offset it
        # cleanly past the caret and keep true vertical centering.
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(0, 0, 0, 0))
        self.setPalette(pal)

    def apply_style(self) -> None:
        from codepulse.desktop.workspace.desktop_workspace import icon

        dpr = self.devicePixelRatioF() or 1.0
        self._clear_action.setIcon(icon('close', theme.token('muted'), dpr, 13))
        self.setFont(usage_ui_font(12, 400))
        self.setTextMargins(0, 0, 0, 0)
        left_pad = self._left_text_pad()
        right_pad = self._right_text_pad()
        # Keep the widget's native box transparent; paintEvent draws the crisp capsule.
        theme.style_widget(
            self,
            'QLineEdit#pluginSearch {'
            f' background:transparent; color:@ink; border:0; padding:0 {right_pad}px 0 {left_pad}px;'
            ' font-size:12px; font-weight:400; }',
        )
        self._apply_placeholder_palette()
        self._appearance = (theme.is_dark(), theme.animation_enabled(), theme.token('muted'), round(dpr, 2))
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._apply_placeholder_palette()

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self.update()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            if self.text():
                self.clear()
            else:
                self.clearFocus()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event) -> None:
        from codepulse.desktop.workspace.desktop_workspace import icon

        dpr = self.devicePixelRatioF() or 1.0
        appearance = (theme.is_dark(), theme.animation_enabled(), theme.token('muted'), round(dpr, 2))
        if self._appearance != appearance:
            self._clear_action.setIcon(icon('close', theme.token('muted'), dpr, 13))
            self._appearance = appearance

        dark = theme.is_dark()
        focused = self.hasFocus()
        hovered = self._hovered
        if dark:
            fill = QColor('#131418')
            if focused:
                border = QColor(blue_accent())
                border.setAlpha(145)
            else:
                border = QColor('#363a47' if hovered else '#252832')
        else:
            fill = QColor('#ffffff')
            if focused:
                border = QColor(blue_accent())
                border.setAlpha(125)
            else:
                border = QColor('#cbd1dc' if hovered else '#dfe3eb')

        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            r = rect.height() / 2.0
            p.setBrush(fill)
            p.setPen(QPen(border, 1.0))
            p.drawRoundedRect(rect, r, r)

            icon_size = ui_px(15)
            icon_left = ui_px(11)
            icon_top = round((self.height() - icon_size) / 2.0)
            icon_color = theme.token('ink_soft' if focused else 'muted')
            icon('search', icon_color, dpr, icon_size).paint(p, icon_left, icon_top, icon_size, icon_size)

            if not self.text() and self.placeholderText():
                # Shift placeholder slightly past the caret when focused so '|' never collides with '搜'.
                caret_gap = ui_px(4) if focused else 0
                text_left = float(self._left_text_pad() + caret_gap)
                text_right = float(self.width() - self._right_text_pad())
                text_rect = QRectF(text_left, 0.0, max(1.0, text_right - text_left), float(self.height()))
                p.setPen(theme.token_color('muted'))
                draw_text_centred(
                    p,
                    text_rect,
                    self.placeholderText(),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    font=self.font(),
                )

        super().paintEvent(event)


class PluginCard(QFrame):
    """Balanced Usage-grade plugin card aligned with Automation TaskCard proportions."""

    def __init__(self, plugin, configure, toggle, uninstall=None, parent=None):
        super().__init__(parent)
        self.setObjectName('pluginCard')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._hovered = False
        self._enabled = False
        self.plugin = plugin

        box = QVBoxLayout(self)
        box.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(11))
        box.setSpacing(ui_px(9))

        # Top row: icon badge + title + subtle version + compact switch
        heading = QHBoxLayout()
        heading.setSpacing(ui_px(10))
        sym, self._active_tone = _plugin_visual(getattr(plugin, 'category', ''), getattr(plugin, 'key', ''))
        self._icon_badge = PluginIcon(symbol=sym, tone='muted', size=30, icon_size=15, parent=self)
        heading.addWidget(self._icon_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(ui_px(7))
        title = QLabel(plugin.title, objectName='pluginName')
        title.setFont(usage_ui_font(13.5, 500))
        title_row.addWidget(title, 0, Qt.AlignmentFlag.AlignVCenter)
        version = getattr(plugin, 'version', '')
        if version:
            ver_lbl = QLabel(f'v{version}', objectName='pluginVersion')
            ver_lbl.setFont(usage_ui_font(11, 400, tnum=True))
            title_row.addWidget(ver_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)
        heading.addLayout(title_row, 1)

        self.switch = _PluginSwitch(self)
        self.switch.setObjectName('pluginSwitch_' + plugin.key)
        self.switch.setAccessibleName('启用' + plugin.title)
        self.switch.clicked.connect(lambda checked: toggle(plugin.key, checked))
        heading.addWidget(self.switch, 0, Qt.AlignmentFlag.AlignVCenter)
        box.addLayout(heading)

        # Description with consistent 2-line baseline so paired cards align symmetrically
        description = QLabel(plugin.description, objectName='pluginDescription')
        description.setWordWrap(True)
        description.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        description.setMinimumHeight(ui_px(36))
        description.setFont(usage_ui_font(12, 400))
        box.addWidget(description)

        # Clean single-line metadata tag strip (category + up to 3 capabilities)
        tags_wrap = QWidget(self)
        tags_wrap.setMinimumHeight(ui_px(22))
        tags_row = QHBoxLayout(tags_wrap)
        tags_row.setContentsMargins(0, 0, 0, 0)
        tags_row.setSpacing(ui_px(6))
        cat_text = getattr(plugin, 'category', '') or '扩展'
        tags = [cat_text]
        for cap in getattr(plugin, 'capabilities', ())[:3]:
            s = str(cap).strip()
            if s and s not in tags:
                tags.append(s)
        for idx, tag_text in enumerate(tags):
            pill = QLabel(tag_text, objectName='pluginCatPill' if idx == 0 else 'pluginCapPill')
            pill.setFont(usage_ui_font(11, 400))
            tags_row.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
        tags_row.addStretch(1)
        box.addWidget(tags_wrap)

        box.addWidget(UsageRowRule(self))

        # Grounded footer: semantic status dot + status text + actions
        footer = QHBoxLayout()
        footer.setContentsMargins(0, ui_px(1), 0, 0)
        footer.setSpacing(ui_px(6))
        self._status_dot = UsageStatusDot('muted', self)
        footer.addWidget(self._status_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.status = QLabel('已关闭', objectName='pluginStatus')
        self.status.setFont(usage_ui_font(11.5, 400))
        footer.addWidget(self.status, 0, Qt.AlignmentFlag.AlignVCenter)
        footer.addStretch(1)
        if uninstall is not None and getattr(plugin, 'can_uninstall', False):
            self.uninstall_btn = button('卸载', lambda: uninstall(plugin.key), 'pluginDangerAction')
            self.uninstall_btn.setObjectName('pluginUninstall_' + plugin.key)
            self.uninstall_btn.setProperty('pluginDangerAction', True)
            self.uninstall_btn.setAccessibleName('卸载' + plugin.title)
            self.uninstall_btn.setFont(usage_ui_font(11.5, 500))
            footer.addWidget(self.uninstall_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.action = button(plugin.action + ' ›', lambda: configure(plugin.key))
        self.action.setObjectName('pluginConfigure_' + plugin.key)
        self.action.setProperty('pluginCardLink', True)
        self.action.setAccessibleName(plugin.action)
        self.action.setFont(usage_ui_font(11.5, 500))
        footer.addWidget(self.action, 0, Qt.AlignmentFlag.AlignVCenter)
        box.addLayout(footer)
        self._sync_status_style()

    def _sync_status_style(self):
        tone = '@ink_soft' if self._enabled else '@muted'
        style_usage_label(self.status, 11.5, 400, color=tone)

    def set_enabled_state(self, enabled: bool):
        flag = bool(enabled)
        self._enabled = flag
        self._icon_badge.set_tone(self._active_tone if flag else 'muted')
        self._status_dot.set_tone('green' if flag else 'muted')
        self.status.setText('已启用' if flag else '已关闭')
        self._sync_status_style()
        self.update()

    def refresh_theme(self):
        self._sync_status_style()
        self._icon_badge.update()
        self._status_dot.update()
        self.switch.update()
        self.update()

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
    """Balanced Usage-grade marketplace plugin card symmetrical with PluginCard."""

    def __init__(self, entry, install_cb, parent=None):
        super().__init__(parent)
        self.setObjectName('pluginCard')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._hovered = False
        self.entry = entry

        box = QVBoxLayout(self)
        box.setContentsMargins(ui_px(16), ui_px(14), ui_px(16), ui_px(11))
        box.setSpacing(ui_px(9))

        heading = QHBoxLayout()
        heading.setSpacing(ui_px(10))
        m_sym, m_tone = _plugin_visual(entry.category, entry.id)
        self._icon_badge = PluginIcon(symbol=m_sym, tone=m_tone, size=30, icon_size=15, parent=self)
        heading.addWidget(self._icon_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(ui_px(7))
        title = QLabel(entry.name, objectName='pluginName')
        title.setFont(usage_ui_font(13.5, 500))
        title_row.addWidget(title, 0, Qt.AlignmentFlag.AlignVCenter)
        if entry.version:
            ver_lbl = QLabel(f'v{entry.version}', objectName='pluginVersion')
            ver_lbl.setFont(usage_ui_font(11, 400, tnum=True))
            title_row.addWidget(ver_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)
        heading.addLayout(title_row, 1)
        box.addLayout(heading)

        description = QLabel(entry.description, objectName='pluginDescription')
        description.setWordWrap(True)
        description.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        description.setMinimumHeight(ui_px(36))
        description.setFont(usage_ui_font(12, 400))
        box.addWidget(description)

        tags_wrap = QWidget(self)
        tags_wrap.setMinimumHeight(ui_px(22))
        tags_row = QHBoxLayout(tags_wrap)
        tags_row.setContentsMargins(0, 0, 0, 0)
        tags_row.setSpacing(ui_px(6))
        tags = []
        for tag in [entry.category, entry.registry_name, *entry.capabilities[:2]]:
            s = str(tag or '').strip()
            if s and s not in tags:
                tags.append(s)
        for idx, tag_text in enumerate(tags):
            p_lbl = QLabel(tag_text, objectName='pluginCatPill' if idx == 0 else 'pluginCapPill')
            p_lbl.setFont(usage_ui_font(11, 400))
            tags_row.addWidget(p_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        tags_row.addStretch(1)
        box.addWidget(tags_wrap)

        box.addWidget(UsageRowRule(self))

        footer = QHBoxLayout()
        footer.setContentsMargins(0, ui_px(1), 0, 0)
        footer.setSpacing(ui_px(8))
        author = QLabel(entry.author or '社区贡献', objectName='pluginMuted')
        author.setFont(usage_ui_font(11.5, 400))
        footer.addWidget(author, 0, Qt.AlignmentFlag.AlignVCenter)
        footer.addStretch(1)
        self.install_btn = UsagePillButton('安装', height=26, primary=True, parent=self)
        self.install_btn.setObjectName('marketInstall_' + entry.id)
        self.install_btn.setAccessibleName('安装' + entry.name)
        self.install_btn.clicked.connect(lambda _c=False, e=entry: install_cb(e))
        footer.addWidget(self.install_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        box.addLayout(footer)

    def refresh_theme(self):
        self._icon_badge.update()
        self.install_btn.update()
        self.update()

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
            self.install_btn._primary = True
            self.install_btn.setText(f'更新至 v{self.entry.version}')
            self.install_btn.setObjectName('marketUpdate_' + self.entry.id)
        else:
            self.install_btn.setEnabled(not installed)
            self.install_btn._primary = not installed
            self.install_btn.setText('已安装' if installed else '安装')
            self.install_btn.setObjectName('marketInstall_' + self.entry.id)
        self.install_btn.update()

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
        on_refresh=None,
    ):
        super().__init__(parent)
        self.setObjectName('pluginCatalog')
        self.plugins = tuple(plugins)
        self._configure = configure
        self._toggle = toggle
        self._uninstall = uninstall
        self._install_market = install_market
        self._import_zip = import_zip
        self._install_url = install_url
        self._add_registry = add_registry
        self._on_refresh = on_refresh
        self._install_popup = None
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

        # Single-row Usage-grade toolbar (segmented tabs left, search + primary CTA + registry + refresh right)
        self.header = QGridLayout()
        self.header.setContentsMargins(0, 0, 0, 0)
        self.header.setHorizontalSpacing(ui_px(10))
        self.header.setVerticalSpacing(ui_px(10))

        self.tabs_widget = QWidget(self.content)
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
        tabs_row.addStretch(1)
        self.header.addWidget(self.tabs_widget, 0, 0, Qt.AlignmentFlag.AlignVCenter)

        self.controls_widget = QWidget(self.content)
        controls_row = QHBoxLayout(self.controls_widget)
        controls_row.setContentsMargins(0, 0, 0, 0)
        controls_row.setSpacing(ui_px(8))

        self.search = _PluginSearchInput(self.controls_widget)
        self.search.setMinimumWidth(ui_px(150))
        self.search.setMaximumWidth(ui_px(210))
        self.search.textChanged.connect(self._relayout)
        controls_row.addWidget(self.search, 1, Qt.AlignmentFlag.AlignVCenter)

        self.install_menu_btn = None
        if import_zip is not None or install_url is not None:
            self.install_menu_btn = _InstallMenuButton('＋ 安装插件', height=34, primary=True, parent=self.controls_widget)
            self.install_menu_btn.setObjectName('pluginInstallMenu')
            self.install_menu_btn.setAccessibleName('安装插件')
            self.install_menu_btn.clicked.connect(self._show_install_menu)
            self.install_menu_btn.popup_toggle = PopupToggle.attach(
                self.install_menu_btn,
                lambda: popup_open(self._install_popup),
                self._dismiss_install_menu,
            )
            controls_row.addWidget(self.install_menu_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.add_registry_btn = None
        if add_registry is not None:
            self.add_registry_btn = UsagePillButton('市场源', height=34, parent=self.controls_widget)
            self.add_registry_btn.setObjectName('pluginAddRegistry')
            self.add_registry_btn.clicked.connect(add_registry)
            controls_row.addWidget(self.add_registry_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.refresh_btn = RefreshIconButton(self.controls_widget)
        self.refresh_btn.setToolTip('刷新')
        self.refresh_btn.setAccessibleName('刷新插件')
        if callable(on_refresh):
            self.refresh_btn.clicked.connect(on_refresh)
        else:
            self.refresh_btn.clicked.connect(self._relayout)
        controls_row.addWidget(self.refresh_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.header.setColumnStretch(0, 1)
        self.header.addWidget(self.controls_widget, 0, 1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        column.addLayout(self.header)
        column.addSpacing(ui_px(14))

        section = QHBoxLayout()
        section.setContentsMargins(ui_px(2), 0, ui_px(2), 0)
        self.section_title = QLabel('已安装插件', objectName='pluginSectionTitle')
        self.section_title.setFont(usage_ui_font(13, 500))
        section.addWidget(self.section_title)
        section.addStretch(1)
        self.count = QLabel(objectName='pluginMuted')
        self.count.setFont(usage_ui_font(11.5, 400, tnum=True))
        section.addWidget(self.count)
        column.addLayout(section)
        column.addSpacing(ui_px(8))

        self.busy_banner = QLabel(objectName='pluginMuted')
        self.busy_banner.setFont(usage_ui_font(12, 500))
        self.busy_banner.setWordWrap(True)
        self.busy_banner.hide()
        column.addWidget(self.busy_banner)

        self.grid = QGridLayout()
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(ui_px(10))
        self.grid.setVerticalSpacing(ui_px(10))
        column.addLayout(self.grid)
        self._build_installed_cards()
        self._build_market_cards()

        # Card-framed empty state consistent with InboxPage and RuntimePage
        self.empty = UsageCard(self.content, radius=12)
        self.empty.setObjectName('pluginEmpty')
        empty_box = QVBoxLayout(self.empty)
        empty_box.setContentsMargins(ui_px(40), ui_px(42), ui_px(40), ui_px(44))
        empty_box.setSpacing(ui_px(8))
        empty_box.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._empty_badge = UsageAccentBadge('tool_plugin', tone='muted', size=38, icon_size=18, radius=10.0, parent=self.empty)
        empty_box.addWidget(self._empty_badge, 0, Qt.AlignmentFlag.AlignHCenter)

        self.empty_title = QLabel('没有找到匹配的插件', objectName='pluginEmptyTitle')
        style_usage_label(self.empty_title, 13.5, 500, color='@ink')
        empty_box.addWidget(self.empty_title, 0, Qt.AlignmentFlag.AlignHCenter)

        self.empty_hint = QLabel(objectName='pluginMuted')
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        style_usage_label(self.empty_hint, 12, 400, color='@muted')
        empty_box.addWidget(self.empty_hint)

        empty_actions = QHBoxLayout()
        empty_actions.setContentsMargins(0, ui_px(6), 0, 0)
        empty_actions.setSpacing(ui_px(8))
        empty_actions.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.reset_button = UsagePillButton('查看全部插件', height=28, parent=self.empty)
        self.reset_button.setObjectName('pluginReset')
        self.reset_button.clicked.connect(self._reset)
        empty_actions.addWidget(self.reset_button)

        self._empty_registry_btn = None
        if add_registry is not None:
            self._empty_registry_btn = UsagePillButton('配置市场源', height=28, primary=True, parent=self.empty)
            self._empty_registry_btn.clicked.connect(add_registry)
            empty_actions.addWidget(self._empty_registry_btn)

        self._empty_market_btn = UsagePillButton('发现市场', height=28, primary=True, parent=self.empty)
        self._empty_market_btn.clicked.connect(lambda: self.market_tab.click())
        empty_actions.addWidget(self._empty_market_btn)

        self.import_zip_btn = None
        if import_zip is not None:
            self.import_zip_btn = UsagePillButton('导入 .zip', height=28, parent=self.empty)
            self.import_zip_btn.setObjectName('pluginImportZip')
            self.import_zip_btn.clicked.connect(import_zip)
            empty_actions.addWidget(self.import_zip_btn)

        self.install_url_btn = None
        if install_url is not None:
            self.install_url_btn = UsagePillButton('URL 安装', height=28, parent=self.empty)
            self.install_url_btn.setObjectName('pluginInstallUrl')
            self.install_url_btn.clicked.connect(install_url)
            empty_actions.addWidget(self.install_url_btn)

        empty_box.addLayout(empty_actions)
        column.addWidget(self.empty)

        # Spotlight marketplace recommendations card shown on All tab when remote entries exist
        self.spotlight_section = QWidget(self.content)
        spot_col = QVBoxLayout(self.spotlight_section)
        spot_col.setContentsMargins(0, ui_px(16), 0, 0)
        spot_col.setSpacing(ui_px(8))
        spot_hdr = QHBoxLayout()
        spot_hdr.setContentsMargins(ui_px(2), 0, ui_px(2), 0)
        spot_title = QLabel('精选市场推荐', objectName='pluginSectionTitle')
        spot_title.setFont(usage_ui_font(13, 500))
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
        self.error.setFont(usage_ui_font(12, 400))
        self.error.setWordWrap(True)
        self.error.hide()
        column.addSpacing(ui_px(10))
        column.addWidget(self.error)

        self.content.installEventFilter(self)
        self.scroll.viewport().installEventFilter(self)
        self._appearance = None
        theme.style_widget(
            self,
            'QWidget#pluginCatalog, QFrame#pluginCard, QFrame#pluginSpotRow { background:transparent; border:0; }'
            'QLabel { color:@ink; background:transparent; border:0; }'
            'QLabel#pluginName { color:@ink; font-size:13.5px; font-weight:500; }'
            'QLabel#pluginVersion { color:@muted; font-size:11px; font-weight:400; }'
            'QLabel#pluginEmptyTitle { color:@ink; font-size:13.5px; font-weight:500; }'
            'QLabel#pluginSectionTitle { color:@ink; font-size:13px; font-weight:500; }'
            'QLabel#pluginMuted { color:@muted; font-size:11.5px; }'
            'QLabel#pluginCatPill { color:@ink_soft; background:@hover; border-radius:5px; padding:2px 7px; font-size:11px; }'
            'QLabel#pluginCapPill { color:@muted; background:@wash; border-radius:5px; padding:2px 7px; font-size:11px; }'
            'QLabel#pluginDescription { color:@ink_soft; font-size:12px; }'
            'QLabel#pluginError { color:@danger; font-size:12px; }'
            'QPushButton[pluginCardLink="true"] { color:@muted; background:transparent; border:0;'
            ' padding:3px 8px; border-radius:8px; font-size:11.5px; font-weight:500; }'
            'QPushButton[pluginCardLink="true"]:hover { color:@link; background:@hover; }'
            'QPushButton[pluginCardLink="true"]:disabled { color:@faint; }'
            'QPushButton[pluginDangerAction="true"] { color:@danger; background:transparent; border:0;'
            ' padding:3px 8px; border-radius:8px; font-size:11.5px; font-weight:500; }'
            'QPushButton[pluginDangerAction="true"]:hover { background:@hover; }'
            'QPushButton[pluginDangerAction="true"]:disabled { color:@faint; }',
        )

    def _dismiss_install_menu(self):
        if popup_open(self._install_popup):
            self._install_popup.close()

    def _show_install_menu(self):
        if popup_open(self._install_popup):
            self._dismiss_install_menu()
            return
        entries = []
        if self._import_zip is not None:
            entries.append({'title': '导入本地插件 (.zip)', 'callback': self._import_zip, 'enabled': True})
        if self._install_url is not None:
            entries.append({'title': '从 URL 安装插件', 'callback': self._install_url, 'enabled': True})
        if not entries:
            return
        menu = GlassSessionPopup(self, entries, width=None, compact=True)
        menu.trigger = self.install_menu_btn
        self._install_popup = menu
        btn = self.install_menu_btn
        corner = btn.mapToGlobal(QPoint(btn.width(), btn.height()))
        screen = btn.screen()
        if screen is not None:
            bounds = screen.availableGeometry()
            menu.move(
                max(bounds.left(), min(corner.x() - menu.width() + POPUP_MARGIN, bounds.right() - menu.width() + 1)),
                max(bounds.top(), min(corner.y() + 5 - POPUP_MARGIN, bounds.bottom() - menu.height() + 1)),
            )
        else:
            menu.move(corner.x() - menu.width() + POPUP_MARGIN, corner.y() + 5 - POPUP_MARGIN)
        menu.show()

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
            card = PluginCard(plugin, self._configure, self._toggle, self._uninstall, parent=self.content)
            card.hide()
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
            card = MarketplaceCard(entry, self._install_market, parent=self.content)
            card.hide()
            self.market_cards[entry.id] = card

    def set_plugins(self, plugins):
        self._clear_grid()
        self.plugins = tuple(plugins)
        self._build_installed_cards()
        self._layout_key = None
        self._spotlight_key = None
        self._sync_market_installed_flags()
        self._relayout()

    def set_market_entries(self, entries):
        self._clear_grid()
        self.market_entries = tuple(entries)
        self._build_market_cards()
        self._layout_key = None
        self._spotlight_key = None
        self._sync_tab_badges()
        self._sync_market_installed_flags()
        self._relayout()

    def set_busy(self, message: str | None):
        busy = bool(message)
        if busy:
            self.busy_banner.setText(str(message))
            self.busy_banner.show()
        else:
            self.busy_banner.hide()
        for attr in ('install_menu_btn', 'import_zip_btn', 'install_url_btn', 'add_registry_btn', 'refresh_btn', '_empty_registry_btn'):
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

    def _sync_tab_badges(self):
        en = sum(self.enabled.values())
        self.enabled_tab.setText(f'已启用 {en}')
        self.enabled_tab._sync_metrics()
        mkt = len(self.market_entries)
        self.market_tab.setText(f'发现市场 {mkt}' if mkt else '发现市场')
        self.market_tab._sync_metrics()
        self.seg_track.updateGeometry()
        self.seg_track.adjustSize()

    def sizeHint(self):
        return QSize(ui_px(980), ui_px(580))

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
        self.search.apply_style()
        self._empty_badge.update()
        self.empty.update()
        for card in self.cards.values():
            card.refresh_theme()
        for card in self.market_cards.values():
            card.refresh_theme()
        self.update()

    def sync(self, enabled):
        self.enabled = enabled
        self._sync_tab_badges()
        for key, card in self.cards.items():
            card.set_enabled_state(bool(enabled.get(key, False)))
        self._sync_market_installed_flags()
        appearance = (theme.is_dark(), theme.animation_enabled(), theme.token('muted'))
        if self._appearance != appearance:
            self.search.apply_style()
            self._appearance = appearance
            for card in self.cards.values():
                card.refresh_theme()
            for card in self.market_cards.values():
                card.refresh_theme()
        self._relayout()

    def _reset(self):
        self.all_tab.setChecked(True)
        self.search.clear()
        self._relayout()

    def _sync_empty_actions(self, *, show_reset: bool, show_registry: bool, show_market: bool, show_install_helpers: bool):
        self.reset_button.setVisible(show_reset)
        if self._empty_registry_btn is not None:
            self._empty_registry_btn.setVisible(show_registry)
        self._empty_market_btn.setVisible(show_market)
        if self.import_zip_btn is not None:
            self.import_zip_btn.setVisible(show_install_helpers)
        if self.install_url_btn is not None:
            self.install_url_btn.setVisible(show_install_helpers)

    def _relayout(self, *_):
        query = self.search.text().strip().casefold()
        in_market = self.market_tab.isChecked()
        width = self.content.width()
        columns = 2 if width >= ui_px(740) else 1

        if in_market:
            self.section_title.setText('发现市场')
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
                    if eid not in keys:
                        card.setVisible(False)
                for index, eid in enumerate(keys):
                    card = self.market_cards[eid]
                    self.grid.addWidget(card, index // columns, index % columns)
                    card.setVisible(True)
                self.grid.setColumnStretch(0, 1)
                self.grid.setColumnStretch(1, 1 if columns == 2 else 0)
            self.count.setText(f'{len(keys)} 个可安装插件')
            self.empty.setVisible(not keys)
            if query:
                self.empty_title.setText('没有找到匹配的市场插件')
                self.empty_hint.setText('可以尝试其他关键词，或点击右上角「安装插件」直接导入本地包或 URL。')
                self._sync_empty_actions(show_reset=True, show_registry=False, show_market=False, show_install_helpers=False)
            else:
                self.empty_title.setText('暂无可安装的市场插件')
                self.empty_hint.setText('添加插件市场源订阅后可在此浏览与一键更新，也可直接导入本地 .zip 或 URL 插件包。')
                self._sync_empty_actions(show_reset=False, show_registry=True, show_market=False, show_install_helpers=True)
            self._rebuild_spotlight(visible=False)
        else:
            self.section_title.setText('已启用插件' if self.enabled_tab.isChecked() else '已安装插件')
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
                    if plugin_key not in keys:
                        card.setVisible(False)
                for index, plugin_key in enumerate(keys):
                    card = self.cards[plugin_key]
                    self.grid.addWidget(card, index // columns, index % columns)
                    card.setVisible(True)
                self.grid.setColumnStretch(0, 1)
                self.grid.setColumnStretch(1, 1 if columns == 2 else 0)
            self.count.setText(f'{len(keys)} 个插件')
            self.empty.setVisible(not keys)
            if not self.plugins:
                self.empty_title.setText('尚未安装可选插件')
                self.empty_hint.setText('前往「发现市场」浏览订阅源，或直接导入本地 .zip / URL 插件包。')
                self._sync_empty_actions(show_reset=False, show_registry=False, show_market=True, show_install_helpers=True)
            else:
                self.empty_title.setText('没有找到匹配的插件' if query else '暂无已启用的插件')
                self.empty_hint.setText('试试其他关键词，或查看全部插件。' if query else '在「全部插件」中开启开关即可立即生效。')
                self._sync_empty_actions(show_reset=True, show_registry=False, show_market=False, show_install_helpers=False)
            self._rebuild_spotlight(visible=(self.all_tab.isChecked() and not query))

        stacked = width < ui_px(760)
        if getattr(self, '_stacked_toolbar', None) != stacked:
            self._stacked_toolbar = stacked
            self.header.removeWidget(self.controls_widget)
            if stacked:
                self.search.setMaximumWidth(16777215)
                self.header.addWidget(self.controls_widget, 1, 0)
            else:
                self.search.setMaximumWidth(ui_px(210))
                self.header.addWidget(self.controls_widget, 0, 1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def eventFilter(self, watched, event):
        if watched is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            width = max(1, min(usage_max_width(), self.scroll.viewport().width() - ui_px(USAGE_MARGIN_H * 2)))
            self.content.setFixedWidth(width)
        if watched is self.content and event.type() == QEvent.Type.Resize:
            self._relayout()
        return super().eventFilter(watched, event)
