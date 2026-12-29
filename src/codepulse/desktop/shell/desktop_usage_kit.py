"""Shared Usage-dashboard design system primitives for CodePulse auxiliary pages."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QToolTip, QVBoxLayout, QWidget

from codepulse.desktop.shell.desktop_usage import (
    # 这三个类在这里只做「私有名 → 公开名」的再导出，供其它页面从本模块转进口。
    _PillSegmentButton as PillSegmentButton,  # noqa: F401
    _RefreshIconButton as RefreshIconButton,  # noqa: F401
    _SegmentedTrack as SegmentedTrack,  # noqa: F401
    _blue_accent as blue_accent,
    _card_row_path as card_row_path,  # noqa: F401
    _green_accent as green_accent,
    _paint_card as paint_card,
    _paint_card_row_hover as paint_card_row_hover,  # noqa: F401
    _red_accent as red_accent,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import (
    apply_font_weight,
    control_font,
    css_font_weight,
    draw_text_centred,
    remember_font,
    ui_px,
)


USAGE_MARGIN_H = 26
USAGE_MARGIN_TOP = 12
USAGE_MARGIN_BOTTOM = 18
USAGE_MAX_WIDTH = 1280


def usage_max_width() -> int:
    return min(1520, ui_px(USAGE_MAX_WIDTH))


def _has_cjk(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if 0x3400 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF:
            return True
    return False


def usage_ui_font(size: float, weight: int = 400, *, tnum: bool = False):
    """Exact font builder matching desktop_usage.py's Chinese/English scale."""
    font = control_font(size)
    apply_font_weight(font, weight)
    if tnum:
        try:
            font.setFeature(font.Tag.fromString("tnum"), 1)
        except Exception:
            pass
    # Re-register after setFeature/apply_font_weight so font.key() stays mapped
    # to its design size and never collapses to app default (14px) on polish.
    return remember_font(font, size)


def style_usage_label(
    widget: QLabel,
    size: float,
    weight: int = 400,
    *,
    color: str = "@ink",
    tnum: bool = False,
    extra_css: str = "",
) -> QLabel:
    """Apply scaled typography + explicit QSS size/weight so window QSS cannot clobber weight."""
    resolved_weight = css_font_weight(weight)
    widget.setFont(usage_ui_font(size, resolved_weight, tnum=tnum))
    extra = f" {extra_css.strip()}" if extra_css and extra_css.strip() else ""
    sheet = f"QLabel {{ color:{color}; font-size:{size}px; font-weight:{resolved_weight}; background:transparent;{extra} }}"
    if color.startswith("@"):
        theme.style_widget(widget, sheet)
    else:
        # Pre-resolved theme hex colors (from usage_tone_color / accents) must
        # bypass theme.css() luminance remapping while still scaling font-size.
        theme.apply_stylesheet(widget, sheet)
    return widget


def amber_accent() -> QColor:
    return QColor("#e5a93c") if theme.is_dark() else QColor("#c7753d")


def usage_tone_color(tone: str) -> QColor:
    if tone in {"accent", "blue"}:
        return blue_accent()
    if tone in {"green", "ok"}:
        return green_accent()
    if tone in {"danger", "red", "error"}:
        return red_accent()
    if tone in {"warning", "amber"}:
        return amber_accent()
    if tone == "ink":
        return theme.token_color("ink") if theme.is_dark() else QColor("#18181b")
    if tone == "ink_soft":
        return theme.token_color("ink_soft") if theme.is_dark() else QColor("#4e5054")
    return theme.token_color("muted") if theme.is_dark() else QColor("#71717a")


def ensure_kit_icons() -> None:
    from codepulse.desktop.shell.desktop_aether import _ensure_icons_registered
    from codepulse.desktop.theme.svg_icon import REFRESH_ICON_SVG
    from codepulse.desktop.workspace.desktop_workspace import ICONS

    _ensure_icons_registered()
    extras = {
        "refresh": REFRESH_ICON_SVG,
        "compact_check": '<path d="m6.5 12.4 3.4 3.4 7.6-7.6"/>',
        "kit_bell": (
            '<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/>'
            '<path d="M13.73 21a2 2 0 0 1-3.46 0"/>'
        ),
        "kit_alert": (
            '<circle cx="12" cy="12" r="9"/>'
            '<path d="M12 8v4.5M12 16h.01"/>'
        ),
        "kit_inbox": (
            '<path d="M22 12h-6l-2 3h-4l-2-3H2"/>'
            '<path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11Z"/>'
        ),
        "kit_pulse": '<path d="M2.5 12h4.2l2.3-5.8 3.6 11.6 2.6-5.8h6.3"/>',
        "kit_shield": (
            '<path d="M12 3 4.5 6v5.5c0 4.6 3.2 8.6 7.5 9.8 4.3-1.2 7.5-5.2 7.5-9.8V6L12 3Z"/>'
            '<path d="m9 12 2.2 2.2 4-4.2"/>'
        ),
        "kit_doc": (
            '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/>'
            '<path d="M14 3v5h5M9 13h6M9 17h4"/>'
        ),
        "kit_cpu": (
            '<rect x="6" y="6" width="12" height="12" rx="2"/>'
            '<path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"/>'
        ),
        "kit_bolt": '<path d="M13 2 4.5 13h6.5l-1 9 8.5-11H12l1-9Z"/>',
        "task_pulse": '<path d="M2.5 12h4.2l2.3-5.8 3.6 11.6 2.6-5.8h6.3"/>',
        "task_shield": (
            '<path d="M12 3 4.5 6v5.5c0 4.6 3.2 8.6 7.5 9.8 4.3-1.2 7.5-5.2 7.5-9.8V6L12 3Z"/>'
            '<path d="m9 12 2.2 2.2 4-4.2"/>'
        ),
        "task_doc": (
            '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/>'
            '<path d="M14 3v5h5M9 13h6M9 17h4"/>'
        ),
        "task_break": (
            '<path d="M4 10h12v5a5 5 0 0 1-5 5H9a5 5 0 0 1-5-5v-5Z"/>'
            '<path d="M16 11h2.2a2.3 2.3 0 0 1 0 4.6H16M7 4.5c0 1.2 1 1.5 1 2.7M11 4.5c0 1.2 1 1.5 1 2.7"/>'
        ),
    }
    for key, body in extras.items():
        if key not in ICONS:
            ICONS[key] = body


def paint_usage_card(
    widget: QWidget,
    painter: QPainter,
    *,
    radius: int = 12,
    hovered: bool = False,
    selected: bool = False,
) -> None:
    """Paint exact Usage card surface, with subtle hover/selected elevation and animation-theme support."""
    if theme.animation_enabled():
        if theme.paint_animation_surface(widget, painter, widget.rect(), ui_px(radius), hover=hovered or selected):
            return
    if not hovered and not selected:
        paint_card(widget, painter, radius=radius)
        return
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    dark = theme.is_dark()
    if selected:
        fill = QColor("#171a24") if dark else QColor("#f5f8ff")
        border = QColor(blue_accent())
        border.setAlpha(135 if dark else 120)
    else:
        fill = QColor("#181a21") if dark else QColor("#fafbfc")
        border = QColor("#323642") if dark else QColor("#cfd5e0")
    rect = QRectF(widget.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
    r = float(ui_px(radius))
    painter.setBrush(fill)
    painter.setPen(QPen(border, 1.0))
    painter.drawRoundedRect(rect, r, r)
    painter.restore()


class UsageCard(QFrame):
    """QFrame painted with Usage dashboard's exact _paint_card (12px radius, #131418 / #23252d)."""

    def __init__(self, parent=None, *, radius: int = 12, hoverable: bool = False) -> None:
        super().__init__(parent)
        self._radius = radius
        self._hoverable = hoverable
        self._hovered = False
        self._selected = False
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        if hoverable:
            self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def set_selected(self, selected: bool) -> None:
        flag = bool(selected)
        if self._selected != flag:
            self._selected = flag
            self.update()

    def enterEvent(self, event) -> None:
        if self._hoverable:
            self._hovered = True
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hoverable:
            self._hovered = False
            self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        with QPainter(self) as p:
            paint_usage_card(
                self,
                p,
                radius=self._radius,
                hovered=self._hoverable and self._hovered,
                selected=self._selected,
            )
        super().paintEvent(event)


class _ElidedLabel(QLabel):
    """Single-line QLabel that cleanly elides with '…' instead of hard-clipping glyphs."""

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self._full_text = text

    def fullText(self) -> str:
        return self._full_text

    def setText(self, text: str) -> None:  # noqa: N802
        self._full_text = str(text or "")
        self._apply_elide()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_elide()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (event.Type.FontChange, event.Type.StyleChange):
            self._apply_elide()

    def _apply_elide(self) -> None:
        avail = self.contentsRect().width()
        if avail <= 4 or not self._full_text:
            if super().text() != self._full_text:
                super().setText(self._full_text)
            return
        elided = QFontMetricsF(self.font()).elidedText(self._full_text, Qt.TextElideMode.ElideRight, float(avail))
        if super().text() != elided:
            super().setText(elided)


class UsageKpiCard(UsageCard):
    """Shared compact KPI card with optical balance between numeric metrics and CJK statuses."""

    def __init__(
        self,
        label: str,
        value: str,
        sub: str,
        symbol: str,
        tone: str = "blue",
        on_click=None,
        tooltip: str = "",
        parent=None,
        *,
        badge_tone: str | None = None,
    ) -> None:
        super().__init__(parent, radius=12, hoverable=callable(on_click))
        self._on_click = on_click
        self._interactive = callable(on_click)
        if self._interactive:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            self.setToolTip(tooltip)

        col = QVBoxLayout(self)
        col.setContentsMargins(ui_px(14), ui_px(10), ui_px(13), ui_px(10))
        col.setSpacing(ui_px(3))
        self._col = col

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(ui_px(6))
        self._key_lbl = QLabel(label, self)
        style_usage_label(self._key_lbl, 11.5, 400, color="@muted")
        top.addWidget(self._key_lbl, 1, Qt.AlignmentFlag.AlignVCenter)
        self._badge = UsageAccentBadge(
            symbol,
            tone=self._resolve_badge_tone(tone, badge_tone),
            size=22,
            icon_size=12,
            radius=6.0,
            parent=self,
        )
        top.addWidget(self._badge, 0, Qt.AlignmentFlag.AlignVCenter)
        col.addLayout(top)

        self._val_lbl = QLabel(value, self)
        self._val_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._val_lbl.setMinimumHeight(ui_px(22))
        self._val_lbl.setMinimumWidth(0)
        self._val_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._val_tone = tone
        self._sync_val_style()
        col.addWidget(self._val_lbl)

        self._sub_lbl = _ElidedLabel(sub, self)
        self._sub_lbl.setMinimumWidth(0)
        self._sub_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        style_usage_label(self._sub_lbl, 10.5, 400, color="@muted", tnum=True)
        col.addWidget(self._sub_lbl)

        for child in (self._key_lbl, self._val_lbl, self._sub_lbl):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def _sync_val_style(self) -> None:
        text = self._val_lbl.text()
        is_cjk = _has_cjk(text)
        size = 13.5 if is_cjk else 15.0
        weight = 500 if is_cjk else 700
        extra = "" if is_cjk else "letter-spacing:-0.2px;"
        style_usage_label(
            self._val_lbl,
            size,
            weight,
            color=usage_tone_color(self._val_tone).name(),
            tnum=True,
            extra_css=extra,
        )

    @staticmethod
    def _resolve_badge_tone(tone: str, badge_tone: str | None = None) -> str:
        if badge_tone is not None:
            return badge_tone
        if tone == "muted":
            return "muted"
        return tone if tone not in {"ink", "ink_soft"} else "blue"

    def set_interactive(self, interactive: bool) -> None:
        flag = bool(interactive) and callable(self._on_click)
        if self._interactive == flag:
            return
        self._interactive = flag
        self._hoverable = flag
        if not flag:
            self._hovered = False
            self.unsetCursor()
        else:
            self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.update()

    def set_data(
        self,
        value: str,
        sub: str,
        *,
        tone: str | None = None,
        symbol: str | None = None,
        badge_tone: str | None = None,
    ) -> None:
        self._val_lbl.setText(value)
        self._sub_lbl.setText(sub)
        if tone is not None:
            self._val_tone = tone
            self._badge.set_tone(self._resolve_badge_tone(tone, badge_tone))
        elif badge_tone is not None:
            self._badge.set_tone(badge_tone)
        self._sync_val_style()
        if symbol is not None:
            self._badge.set_symbol(symbol)

    def refresh_typography(self) -> None:
        self._col.setContentsMargins(ui_px(14), ui_px(10), ui_px(13), ui_px(10))
        self._col.setSpacing(ui_px(3))
        self._val_lbl.setMinimumHeight(ui_px(22))
        self._badge.refresh_typography()
        self._sync_val_style()
        self._sub_lbl._apply_elide()
        self.update()

    def refresh_theme(self) -> None:
        self._sync_val_style()
        self._badge.update()
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if self._interactive and callable(self._on_click) and event.button() == Qt.MouseButton.LeftButton:
            if self.rect().contains(event.position().toPoint()):
                self._on_click()
        super().mouseReleaseEvent(event)


class UsageAccentBadge(QWidget):
    """Exact Usage-dashboard tinted rounded-square icon badge (alpha=34 dark / 26 light)."""

    def __init__(
        self,
        symbol: str,
        *,
        tone: str = "blue",
        size: int = 28,
        icon_size: int = 15,
        radius: float = 7.0,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._symbol = symbol
        self._tone = tone
        self._base_size = size
        self._icon_size = icon_size
        self._radius = radius
        px = ui_px(size)
        self.setFixedSize(px, px)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def refresh_typography(self) -> None:
        px = ui_px(self._base_size)
        self.setFixedSize(px, px)
        self.update()

    def set_tone(self, tone: str) -> None:
        if self._tone != tone:
            self._tone = tone
            self.update()

    def set_symbol(self, symbol: str) -> None:
        if self._symbol != symbol:
            self._symbol = symbol
            self.update()

    def paintEvent(self, event) -> None:
        from codepulse.desktop.workspace.desktop_workspace import paint_icon

        ensure_kit_icons()
        accent = usage_tone_color(self._tone)
        bg = QColor(accent)
        if self._tone == "muted":
            bg.setAlpha(28 if theme.is_dark() else 22)
        else:
            bg.setAlpha(34 if theme.is_dark() else 26)
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(QRectF(self.rect()), self._radius, self._radius)
            inset = (self.width() - ui_px(self._icon_size)) / 2.0
            rect = QRectF(inset, inset, ui_px(self._icon_size), ui_px(self._icon_size))
            try:
                paint_icon(p, self._symbol, accent.name(), rect)
            except KeyError:
                paint_icon(p, "kit_bolt", accent.name(), rect)


class UsagePillButton(QPushButton):
    """Pill-rounded action button matching Usage dashboard's _RangePill / _RefreshIconButton."""

    def __init__(self, text: str, *, height: int = 34, primary: bool = False, parent=None) -> None:
        super().__init__(text, parent)
        self._base_h = height
        self._primary = primary
        self._hovered = False
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background:transparent; border:none; padding:0; }")
        self._sync_metrics()

    def _sync_metrics(self) -> None:
        font = usage_ui_font(12, 500)
        self.setFont(font)
        self.setProperty("_typographyControlHeight", self._base_h)
        self.setFixedHeight(ui_px(self._base_h))
        fm = QFontMetricsF(font)
        pad = ui_px(24) if self._base_h >= 30 else ui_px(20)
        self.setFixedWidth(max(ui_px(54), int(round(fm.horizontalAdvance(self.text()))) + pad))

    def refresh_typography(self) -> None:
        self._sync_metrics()
        self.update()

    def setText(self, text: str) -> None:
        super().setText(text)
        self._sync_metrics()

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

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
                col = QColor("#dbe7ff") if dark else QColor("#1d4ed8")
            elif dark:
                fill = QColor("#1c1e26") if active else QColor("#131418")
                border = QColor("#363a47") if active else QColor("#252832")
                col = theme.token_color("ink" if active else "ink_soft") if self.isEnabled() else theme.token_color("faint")
            else:
                fill = QColor("#f3f3f3") if active else QColor("#ffffff")
                border = QColor("#d6d6d6") if active else QColor("#e2e2e2")
                col = (QColor("#18181b") if active else QColor("#4e5054")) if self.isEnabled() else theme.token_color("faint")
            p.setBrush(fill)
            p.setPen(QPen(border, 1.0))
            p.drawRoundedRect(rect, r, r)
            p.setPen(col)
            draw_text_centred(p, rect, self.text(), Qt.AlignmentFlag.AlignCenter, font=usage_ui_font(12, 500))


def usage_card_header(
    title: str,
    right_text: str,
    parent: QWidget,
    *,
    right_action=None,
    middle_widget: QWidget | None = None,
) -> QWidget:
    """Shared crisp section card header (13px Medium title + optional middle widget + 11.5px Regular meta/action)."""
    wrap = QWidget(parent)
    wrap.setMinimumHeight(ui_px(36))
    hl = QHBoxLayout(wrap)
    hl.setContentsMargins(ui_px(16), ui_px(8), ui_px(16), ui_px(6))
    hl.setSpacing(ui_px(10))
    t = QLabel(title, wrap)
    style_usage_label(t, 13, 500, color="@ink")
    hl.addWidget(t)
    hl.addStretch(1)
    if middle_widget is not None:
        hl.addWidget(middle_widget, 0, Qt.AlignmentFlag.AlignVCenter)
    if callable(right_action):
        btn = UsagePillButton(right_text, height=24, parent=wrap)
        btn.clicked.connect(lambda _c=False: right_action())
        hl.addWidget(btn)
    elif right_text:
        r = QLabel(right_text, wrap)
        style_usage_label(r, 11.5, 400, color="@muted", tnum=True)
        hl.addWidget(r)
    return wrap


class UsageStatusDot(QWidget):
    """Delicate 6px semantic indicator dot matching Usage dashboard accents."""

    def __init__(self, tone: str, parent=None) -> None:
        super().__init__(parent)
        self._tone = tone
        self.setFixedSize(ui_px(10), ui_px(10))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_tone(self, tone: str) -> None:
        if self._tone != tone:
            self._tone = tone
            self.update()

    def refresh_typography(self) -> None:
        self.setFixedSize(ui_px(10), ui_px(10))
        self.update()

    def paintEvent(self, event) -> None:
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(usage_tone_color(self._tone))
            r = 3.0
            p.drawEllipse(QRectF((self.width() - 2 * r) / 2.0, (self.height() - 2 * r) / 2.0, 2 * r, 2 * r))


class UsageRowRule(QFrame):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedHeight(1)
        self.setObjectName("usageRowRule")
        theme.style_widget(self, "QFrame#usageRowRule { background:@divider; border:0; }")


class UsageMiniSparkline(QWidget):
    """Compact Usage-style blue/green sparkline with soft gradient fill and hover tooltip."""

    def __init__(self, *, height: int = 34, tone: str = "blue", parent=None) -> None:
        super().__init__(parent)
        self._points: list[tuple[str, float, str]] = []
        self._tone = tone
        self._hover_idx = -1
        self.setFixedHeight(ui_px(height))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

    def set_series(self, points: list[tuple[str, float, str]], *, tone: str | None = None) -> None:
        self._points = list(points)
        if tone is not None:
            self._tone = tone
        self._hover_idx = -1
        self.update()

    def leaveEvent(self, event) -> None:
        if self._hover_idx != -1:
            self._hover_idx = -1
            self.update()
        QToolTip.hideText()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event) -> None:
        n = len(self._points)
        if n < 1:
            return
        w = max(1.0, float(self.width()) - 4.0)
        ratio = max(0.0, min(1.0, (event.position().x() - 2.0) / w))
        idx = 0 if n == 1 else int(round(ratio * (n - 1)))
        if idx != self._hover_idx:
            self._hover_idx = idx
            self.update()
        lbl, _val, val_text = self._points[idx]
        QToolTip.showText(event.globalPosition().toPoint(), f"{lbl}\n{val_text}", self)
        super().mouseMoveEvent(event)

    def paintEvent(self, event) -> None:
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            w, h = float(self.width()), float(self.height())
            if not self._points or w < 12:
                return
            vals = [v for _, v, _ in self._points]
            peak = max(vals, default=0.0)
            low = min(vals, default=0.0)
            spread = peak - low
            pad_x, pad_top, pad_bot = 2.0, 4.0, 3.0
            usable_w = max(1.0, w - pad_x * 2.0)
            usable_h = max(4.0, h - pad_top - pad_bot)
            n = len(vals)
            accent = usage_tone_color(self._tone)
            if n == 1:
                y = pad_top + usable_h * 0.5
                p.setPen(QPen(accent, 1.5))
                p.drawLine(QPointF(pad_x, y), QPointF(pad_x + usable_w, y))
                return
            if spread > 0:
                floor = max(0.0, low - spread * 0.25)
                span = max(1e-6, peak - floor)
                coords = [
                    QPointF(pad_x + usable_w * (i / (n - 1)), pad_top + usable_h * (1.0 - (v - floor) / span))
                    for i, v in enumerate(vals)
                ]
            else:
                y_mid = pad_top + usable_h * 0.5
                coords = [QPointF(pad_x + usable_w * (i / (n - 1)), y_mid) for i in range(n)]
            line = QPainterPath()
            line.moveTo(coords[0])
            for pt in coords[1:]:
                line.lineTo(pt)
            area = QPainterPath(line)
            area.lineTo(QPointF(coords[-1].x(), h - pad_bot))
            area.lineTo(QPointF(coords[0].x(), h - pad_bot))
            area.closeSubpath()

            grad = QLinearGradient(0.0, pad_top, 0.0, h)
            top_c = QColor(accent)
            top_c.setAlpha(68 if theme.is_dark() else 46)
            bot_c = QColor(accent)
            bot_c.setAlpha(2)
            grad.setColorAt(0.0, top_c)
            grad.setColorAt(1.0, bot_c)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(grad)
            p.drawPath(area)

            pen = QPen(accent, 1.55)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(line)

            if 0 <= self._hover_idx < len(coords):
                pt = coords[self._hover_idx]
                card_bg = QColor("#131418") if theme.is_dark() else QColor("#ffffff")
                p.setPen(QPen(card_bg, 1.5))
                p.setBrush(accent)
                p.drawEllipse(pt, 3.5, 3.5)
