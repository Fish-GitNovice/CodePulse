"""One composer entry for model selection with cascading reasoning-effort submenu."""
from dataclasses import dataclass
from math import ceil

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, QStringListModel, Qt, QTimer, Signal
from PySide6.QtGui import QFontMetrics, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QListView,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyledItemDelegate,
    QStyle,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.chat.desktop_model_selection import provider_group_id
from codepulse.desktop.settings.desktop_model_icons import model_icon_name
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import (
    POPUP_MARGIN,
    POPUP_ROW_HEIGHT,
    arm_trigger_replay_guard,
    conversation_bounds_widget,
    popup_conversation_bounds,
    popup_font,
    popup_screen_area,
    popup_window_bounds,
)
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar, install_reveal_scrollbars
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_ui import draw_chevron, draw_text_centred, elide, ui_font
from codepulse.glass.controls import (
    FLAT_PILL_HEIGHT,
    FLAT_SELECTOR_ARROW,
    FLAT_SELECTOR_ICON,
    FLAT_SELECTOR_ICON_GAP,
    FLAT_SELECTOR_PAD,
    FLAT_SELECTOR_SLACK,
    GlassPopup,
    GlassSelector,
    label,
)
from codepulse.glass.surface import permission_icon
from codepulse.provider_catalog import model_selector_labels
from codepulse.reasoning import effective_reasoning_level, reasoning_options, reasoning_title


ROW_RADIUS = 7.0
ROW_HOVER_INSET_X = 2.0
ROW_HOVER_INSET_Y = 1.5
ROW_LOGO = FLAT_SELECTOR_ICON
ROW_LOGO_GAP = 7
ROW_SUFFIX_GAP = 6
ROW_RIGHT_RESERVE = 26
ROW_LEFT_PAD = 10.0
# 连接名放在每组模型上方的小标题行里（上下结构）：左对齐、小号弱化文字，不再
# 占行首栏，模型名从最左侧起排；组间只用标题行的留白分隔，不画横线。
GROUP_HEADER_HEIGHT = 20
GROUP_HEADER_FONT_SIZE = 11
GROUP_HEADER_TRACKING = 0.3
GROUP_HEADER_INSET_X = 12.0
SUBMENU_GAP = 3
SUBMENU_HOVER_CLOSE_MS = 120
LIST_MAX_HEIGHT = 300
HEADING_HEIGHT = 18
FONT_SIZE = 12.5
SUBMENU_ROW_HEIGHT = 26


def _provider_label(provider) -> str:
    """连接在菜单分组里显示的名字：优先用户填的 display_name，退回配置名。"""
    if provider is None:
        return ""
    display = str(getattr(provider, "display_name", "") or "").strip()
    if display:
        return display
    return str(getattr(provider, "name", "") or "").strip()


def _grouped_indices(selector) -> list[tuple[str, str, list[int]]]:
    """按连接把模型条目分组，保持配置顺序。

    返回 ``[(group_key, group_label, [item_index, ...]), ...]``。只有所有条目都
    来自具名连接且确实多于一个分组时才分组；直接 ``addItem`` 的裸选择器或全部
    模型属于同一个连接时返回单组，调用方据此退回平铺列表。
    """
    lookup = getattr(selector, "_provider_at", None)
    groups: list[tuple[str, str, list[int]]] = []
    positions: dict[str, int] = {}
    for index in range(len(selector.items)):
        provider = lookup(index) if callable(lookup) else None
        label = _provider_label(provider)
        key = provider_group_id(provider) if provider is not None and label else ""
        if not key:
            return [("", "", list(range(len(selector.items))))]
        if key not in positions:
            positions[key] = len(groups)
            groups.append((key, label, []))
        groups[positions[key]][2].append(index)
    if len(groups) <= 1:
        return [("", "", list(range(len(selector.items))))]
    return groups


@dataclass(frozen=True)
class ModelGroupLabel:
    """连接分组的展示信息；画在每组模型上方的一行小标题里。"""

    label: str
    active: bool


def _group_layout(selector) -> tuple[list[tuple[str, bool]], list[ModelGroupLabel]]:
    """返回逐行的 ``(上方连接名, 连接名是否高亮)`` 以及分组清单。

    只有每个分组的第一行带连接名（画在该行上方的标题行），后续行留空；
    平铺清单两种信息都为空，样式与原来完全一致。
    """
    count = len(selector.items)
    groups = _grouped_indices(selector)
    if len(groups) <= 1:
        return [("", False)] * count, []
    current = selector.currentIndex()
    meta: list[tuple[str, bool]] = [("", False)] * count
    labels: list[ModelGroupLabel] = []
    for _key, group_label, indices in groups:
        active = current in indices
        labels.append(ModelGroupLabel(group_label, active))
        if indices:
            meta[indices[0]] = (group_label, active)
    return meta, labels


def _paint_group_header(painter: QPainter, rect: QRectF, label: str, *, active: bool, font) -> None:
    """在模型行上方画连接名小标题：左对齐，弱化色，当前连接略亮。"""
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    painter.setFont(font)
    painter.setPen(theme.token_color("ink_soft" if active else "muted"))
    text_rect = QRectF(rect.left() + GROUP_HEADER_INSET_X, rect.top(), max(1.0, rect.width() - 2 * GROUP_HEADER_INSET_X), rect.height())
    draw_text_centred(painter, text_rect, elide(label, font, text_rect.width()))


class ModelGroupHeader(QWidget):
    """每组模型上方的一行连接名小标题。"""

    def __init__(self, parent, text: str, *, active: bool):
        super().__init__(parent)
        self.text = text
        self.active = active
        self.label_font = ui_font(
            GROUP_HEADER_FONT_SIZE, 500 if active else 400, tracking=GROUP_HEADER_TRACKING
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        set_ui_height(self, GROUP_HEADER_HEIGHT)
        self.setAccessibleName(text)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            _paint_group_header(
                painter,
                QRectF(self.rect()),
                self.text,
                active=self.active,
                font=self.label_font,
            )


def _draw_checkmark(painter, x: float, y: float, color) -> None:
    pen = QPen(color, 1.5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.drawLine(QPointF(x - 4, y), QPointF(x - 1, y + 3))
    painter.drawLine(QPointF(x - 1, y + 3), QPointF(x + 5, y - 4))


def _paint_hover_pill(painter: QPainter, area: QRectF) -> None:
    """Draw a compact hover highlight inset slightly from the row edges."""
    pill = area.adjusted(ROW_HOVER_INSET_X, ROW_HOVER_INSET_Y, -ROW_HOVER_INSET_X, -ROW_HOVER_INSET_Y)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(theme.token_color("hover"))
    painter.drawRoundedRect(pill, ROW_RADIUS, ROW_RADIUS)


def _paint_model_row(
    painter: QPainter,
    rect: QRectF,
    *,
    title: str,
    level_text: str,
    icon_name: str,
    show_logo: bool,
    checked: bool,
    highlighted: bool,
    has_submenu: bool,
    submenu_open: bool,
    title_font,
    suffix_font,
    dpr: float,
) -> None:
    """Shared painting for both QPushButton rows and large-catalog delegate rows."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    area = theme.inside_stroke_rect(painter, rect, 2.0)
    if highlighted:
        _paint_hover_pill(painter, area)

    logo_left = area.left() + ROW_LEFT_PAD
    logo_space = ROW_LOGO + ROW_LOGO_GAP if show_logo else 0
    text_left = logo_left + logo_space
    available = max(1.0, area.right() - ROW_RIGHT_RESERVE - text_left)
    if show_logo:
        icon_tone = theme.token("ink" if (checked or highlighted) else "ink_soft")
        painter.drawPixmap(
            QPointF(logo_left, area.center().y() - ROW_LOGO / 2.0),
            permission_icon(icon_name, icon_tone, ROW_LOGO, dpr=dpr),
        )

    painter.setFont(title_font)
    title_metrics = QFontMetricsF(title_font)
    suffix_metrics = QFontMetricsF(suffix_font)
    suffix = level_text or ""
    suffix_width = suffix_metrics.horizontalAdvance(suffix) if suffix else 0.0
    if suffix and available - suffix_width - ROW_SUFFIX_GAP < min(64.0, title_metrics.horizontalAdvance(title)):
        suffix, suffix_width = "", 0.0

    title_budget = max(1.0, available - (suffix_width + ROW_SUFFIX_GAP if suffix else 0.0))
    shown_title = elide(title, title_font, title_budget)
    lit = checked or highlighted or submenu_open
    painter.setPen(theme.token_color("ink" if lit else "ink_soft"))
    draw_text_centred(
        painter,
        QRectF(text_left, area.top(), title_budget, area.height()),
        shown_title,
    )
    if suffix:
        suffix_left = text_left + title_metrics.horizontalAdvance(shown_title) + ROW_SUFFIX_GAP
        painter.setFont(suffix_font)
        painter.setPen(theme.token_color("ink_soft" if highlighted or submenu_open else "muted"))
        draw_text_centred(
            painter,
            QRectF(suffix_left, area.top(), suffix_width + 2.0, area.height()),
            suffix,
        )

    indicator_x = area.right() - 12.0
    indicator_y = area.center().y()
    if has_submenu and (highlighted or submenu_open or not checked):
        draw_chevron(
            painter,
            QPointF(indicator_x, indicator_y),
            size=2.5,
            color=theme.token_color("ink" if (highlighted or submenu_open) else "faint"),
            direction="right",
        )
    elif checked:
        _draw_checkmark(painter, indicator_x - 2.0, indicator_y, theme.token_color("ink"))


def _card_global_rect(popup: QWidget) -> QRect:
    """Global rect of the visible card inside a WhitePopup's shadow ring."""
    origin = popup.mapToGlobal(QPoint(0, 0))
    return QRect(
        origin.x() + POPUP_MARGIN,
        origin.y() + POPUP_MARGIN,
        max(1, popup.width() - 2 * POPUP_MARGIN),
        max(1, popup.height() - 2 * POPUP_MARGIN),
    )


class ModelReasoningSelector(GlassSelector):
    """Retain the model selector's data contract, with one trailing effort label."""

    activated = Signal(int)

    # 模型名前的品牌标识（紧凑尺寸，与权限/上下文控件共用统一工具条标尺）。
    LOGO = FLAT_SELECTOR_ICON
    LOGO_GAP = FLAT_SELECTOR_ICON_GAP
    PAD = FLAT_SELECTOR_PAD
    ARROW = FLAT_SELECTOR_ARROW
    SLACK = FLAT_SELECTOR_SLACK
    SUFFIX_GAP = 5
    FONT_SIZE = 12.5
    # 留给模型名的净宽小于这个数就收起品牌标识，只保证名字可读。
    MIN_TEXT = 36

    _composer_pill = True

    def __init__(self):
        super().__init__("选择模型")
        self.reasoning_selector = None
        self._providers = []
        self._provider_lookup = None
        self._requested_level_getter = None
        self.setObjectName("modelReasoningPicker")
        self.setToolTip(self.hover_tip)

    def bind_reasoning(self, selector, *, provider_lookup=None, level_getter=None):
        self.reasoning_selector = selector
        self._provider_lookup = provider_lookup
        self._requested_level_getter = level_getter
        selector.currentIndexChanged.connect(self.refresh_summary)
        self.refresh_summary()

    def addItem(self, title, data=None, description="", icon="", short=""):
        self._providers.append(None)
        super().addItem(title, data, description, icon, short)

    def add_provider(self, provider, *, data=None):
        short, title = model_selector_labels(
            getattr(provider, "provider", ""),
            provider.model,
            getattr(provider, "model_label", ""),
        )
        # Selection still uses the connection identity; API calls use ProviderConfig.model.
        self.addItem(
            title,
            provider.name if data is None else data,
            description=provider.model,
            icon=model_icon_name(provider.model),
            short=short,
        )
        self._providers[-1] = provider

    def clear(self):
        self._providers.clear()
        super().clear()

    def _provider_at(self, index: int):
        if callable(self._provider_lookup):
            live = self._provider_lookup(index)
            if live is not None:
                return live
        if 0 <= index < len(self._providers) and self._providers[index] is not None:
            return self._providers[index]
        return None

    def _requested_level(self, config=None) -> str:
        if callable(self._requested_level_getter):
            return str(self._requested_level_getter(config) or "")
        selector = self.reasoning_selector
        if selector is not None and selector.isEnabled():
            return str(selector.currentData() or "")
        return ""

    def reasoning_info(self, index: int) -> tuple[str, tuple[tuple[str, str], ...], str, bool]:
        """Return ``(level_text, submenu_options, active_key, enabled)`` for model row *index*."""
        selector = self.reasoning_selector
        if selector is None or not 0 <= index < len(self.items):
            return "", (), "", False
        config = self._provider_at(index)
        if config is not None:
            options = reasoning_options(config)
            if getattr(config, "thinking", None) is False:
                return "Off", (), "", False
            if not options:
                return "", (), "", False
            level = effective_reasoning_level(config, self._requested_level(config))
            text = reasoning_title(config, level) if level else ""
            sub_options = tuple((reasoning_title(config, key), key) for key, _ in options)
            return text, sub_options, level, True
        if index == self.currentIndex() and selector.count() > 0:
            if not selector.isEnabled():
                return self.level_text(), (), "", False
            sub_options = tuple((str(item[0]), str(item[1])) for item in selector.items)
            return self.level_text(), sub_options, str(selector.currentData() or ""), True
        return "", (), "", False

    def apply_selection(self, model_index: int, effort_key: str | None = None) -> None:
        """Apply a model choice and optionally a reasoning effort choice."""
        if not self.isEnabled() or not 0 <= model_index < len(self.items):
            return
        if effort_key is None:
            self.setCurrentIndex(model_index)
            # Confirming a temporary fallback is user intent even when the
            # displayed index is unchanged. Rebuilding controls never emits it.
            self.activated.emit(model_index)
            self.setFocus()
            return
        if model_index != self.currentIndex():
            self.setCurrentIndex(model_index)
            self.activated.emit(model_index)
        selector = self.reasoning_selector
        if selector is not None and selector.isEnabled():
            effort_index = next(
                (i for i, item in enumerate(selector.items) if item[1] == effort_key),
                -1,
            )
            if effort_index >= 0:
                if effort_index != selector.currentIndex():
                    selector.setCurrentIndex(effort_index)
                else:
                    # Explicit user click must still persist when the effective
                    # default previously matched without a saved preference.
                    selector.currentIndexChanged.emit(effort_index)
        self.setFocus()

    def level_text(self):
        selector = self.reasoning_selector
        if selector is None:
            return ""
        if not selector.isEnabled():
            return "Off" if selector.text() == "Off" else ""
        return selector.text() or ""

    def refresh_summary(self, *_args):
        raw = self.items[self._current][2] if self._current >= 0 else ""
        provider_label = _provider_label(self._provider_at(self._current)) if self._current >= 0 else ""
        title = f"{provider_label} · {self.full_title()}" if provider_label else self.full_title()
        self.setAccessibleName(
            f"模型：{title}，推理等级：{self.level_text() or 'Not supported'}"
            + (f"，模型 ID：{raw}" if raw else "")
        )
        self._update_selection_tip()
        self.updateGeometry()
        self.update()

    def full_title(self):
        return self.items[self._current][0] if self._current >= 0 else self.text()

    def expanded_size_hint(self):
        metrics = QFontMetricsF(ui_font(self.FONT_SIZE, 500))
        suffix_text = self.level_text()
        suffix = ceil(metrics.horizontalAdvance(suffix_text)) + self.SUFFIX_GAP if suffix_text else 0
        return QSize(
            min(
                ui_px(320),
                max(
                    78,
                    ceil(metrics.horizontalAdvance(self.text()))
                    + suffix
                    + self.LOGO
                    + self.LOGO_GAP
                    + self.PAD * 2
                    + self.ARROW,
                ),
            ),
            ui_px(FLAT_PILL_HEIGHT),
        )

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            hover = self.hover_is_visible()
            if hover or self.paints_keyboard_focus() or self.popup is not None:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("composer_hover"))
                area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
                painter.drawRoundedRect(area, area.height() / 2.0, area.height() / 2.0)
            if self.compact:
                painter.drawPixmap(
                    (self.width() - 16) // 2,
                    (self.height() - 16) // 2,
                    permission_icon(
                        self._icon or model_icon_name(self.text()),
                        theme.token("ink_soft" if self.isEnabled() else "faint"),
                        16,
                        dpr=self.devicePixelRatioF(),
                    ),
                )
                return
            font = ui_font(self.FONT_SIZE, 500)
            painter.setFont(font)
            metrics = QFontMetrics(font)
            suffix = self.level_text()
            suffix_width = metrics.horizontalAdvance(suffix) if suffix else 0
            logo_space = self.LOGO + self.LOGO_GAP
            if self.width() - self.PAD * 2 - self.ARROW - logo_space < self.MIN_TEXT:
                logo_space = 0
            text_width = max(1, self.width() - self.PAD * 2 - self.ARROW - logo_space)
            if suffix and text_width - suffix_width - self.SUFFIX_GAP < min(64, metrics.horizontalAdvance(self.text())):
                suffix, suffix_width = "", 0
            model_width = max(1, text_width - suffix_width - (self.SUFFIX_GAP if suffix else 0))
            model = elide(self.text(), font, model_width)
            left = self.PAD + logo_space
            if logo_space:
                painter.drawPixmap(
                    self.PAD,
                    (self.height() - self.LOGO) // 2,
                    permission_icon(
                        self._icon or model_icon_name(self.text()),
                        theme.token("ink_soft" if self.isEnabled() else "faint"),
                        self.LOGO,
                        dpr=self.devicePixelRatioF(),
                    ),
                )
            painter.setPen(theme.token_color("ink_soft" if self.isEnabled() else "faint"))
            draw_text_centred(painter, QRectF(left, 0, model_width, self.height()), model)
            if suffix:
                suffix_left = left + metrics.horizontalAdvance(model) + self.SUFFIX_GAP
                painter.setPen(theme.token_color("faint"))
                draw_text_centred(painter, QRectF(suffix_left, 0, suffix_width + 1, self.height()), suffix)
            draw_chevron(
                painter,
                QPointF(self.width() - self.PAD - 4.5, self.height() / 2),
                size=2.8,
                color=theme.token_color("faint"),
                direction="down",
                angle=self.arrowAngle,
            )

    def showPopup(self):
        if not self.isEnabled() or not self.items:
            return
        if self.popup is not None:
            self.popup.close()
            return
        self.popup = ModelSettingsPopup(self)
        self.position_popup()
        self.popup.show()
        self._set_popup_open(True)

    def position_popup(self):
        """Anchor the popup directly above the model pill within conversation & screen bounds."""
        if self.popup is None:
            return
        if hasattr(self.popup, "sync_card_width"):
            self.popup.sync_card_width()
        origin = self.mapToGlobal(QPoint(0, 0))
        screen_area = popup_screen_area(self)
        bounds = popup_conversation_bounds(self)
        pad = 8
        min_x = max(screen_area.left() + 4, bounds.left() + pad - POPUP_MARGIN)
        max_x = min(
            screen_area.right() + 1 - self.popup.width() - 4,
            bounds.right() + 1 - self.popup.width() - pad + POPUP_MARGIN,
        )
        x = origin.x() + self.width() - self.popup.width() + POPUP_MARGIN
        x = min_x if max_x < min_x else max(min_x, min(x, max_x))

        min_y = max(screen_area.top() + 4, bounds.top() + pad - POPUP_MARGIN)
        max_y = min(
            screen_area.bottom() + 1 - self.popup.height() - 4,
            bounds.bottom() + 1 - self.popup.height() - pad + POPUP_MARGIN,
        )
        y = origin.y() - self.popup.height() - 6 + POPUP_MARGIN
        if y < min_y:
            y = origin.y() + self.height() + 6 - POPUP_MARGIN
        y = min_y if max_y < min_y else max(min_y, min(y, max_y))
        self.popup.move(x, y)
        if self.popup.submenu is not None and self.popup.submenu.isVisible() and self.popup.submenu_row_index is not None:
            self.popup.submenu.move(self.popup._submenu_origin(self.popup.submenu, self.popup.submenu_row_index))


class _ModelCascadeGuard(QObject):
    """Keep parent model popup interactive and hover-synced while reasoning submenu holds grab."""

    def __init__(self, root: "ModelSettingsPopup"):
        super().__init__(root)
        self.root = root
        self._installed = False
        self._pressed_index = None
        self._forwarding_wheel = False
        self._bar_hovered_by_guard = False
        self._last_pointer_pos: QPoint | None = None
        self._close_timer = QTimer(self)
        self._close_timer.setSingleShot(True)
        self._close_timer.setInterval(SUBMENU_HOVER_CLOSE_MS)
        self._close_timer.timeout.connect(self._on_close_timeout)

    def attach(self):
        self._close_timer.stop()
        self._last_pointer_pos = None
        if self._installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._installed = True

    def detach(self):
        self._close_timer.stop()
        self._last_pointer_pos = None
        self._sync_scrollbar_hover(None)
        if not self._installed:
            return
        self._installed = False
        self._pressed_index = None
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def _vertical_scrollbar(self):
        if not isValid(self.root):
            return None
        page = getattr(self.root, "choice_page", None)
        scroll = getattr(page, "scroll", None) if page is not None and isValid(page) else None
        if scroll is None or not isValid(scroll):
            return None
        bar = scroll.verticalScrollBar()
        return bar if bar is not None and isValid(bar) else None

    def _sync_scrollbar_hover(self, global_pos: QPoint | None) -> bool:
        """Keep RevealScrollBar hover/fade responsive while submenu owns popup grab."""
        bar = self._vertical_scrollbar()
        if not isinstance(bar, RevealScrollBar):
            self._bar_hovered_by_guard = False
            return False
        hit = (
            global_pos is not None
            and bar.isVisible()
            and bar.maximum() > bar.minimum()
            and QRect(bar.mapToGlobal(QPoint(0, 0)), bar.size()).contains(global_pos)
        )
        if hit:
            self._bar_hovered_by_guard = True
            bar._hovered = True
            bar._flush_pending_thumb_length()
            if not bar.updatesEnabled():
                bar.setUpdatesEnabled(True)
            bar.sync_handle_hover(bar.mapFromGlobal(global_pos))
            bar.sync_reveal()
            return True
        if self._bar_hovered_by_guard:
            self._bar_hovered_by_guard = False
            if not bar.underMouse() and not bar.isSliderDown():
                bar._hovered = False
                bar._handle_hovered = False
                bar._hover_control = QStyle.SubControl.SC_None
                bar.sync_reveal()
        return False

    def schedule_close(self) -> None:
        if not self._close_timer.isActive():
            self._close_timer.start()

    def cancel_close(self) -> None:
        self._close_timer.stop()

    def _on_close_timeout(self) -> None:
        if not isValid(self.root):
            self.detach()
            return
        submenu = self.root.submenu
        if submenu is None or not isValid(submenu) or not self.root.isVisible() or submenu.keyboard_focus:
            return
        pos = self._last_pointer_pos
        if pos is not None:
            if _card_global_rect(submenu).contains(pos):
                return
            if _card_global_rect(self.root).contains(pos):
                idx = self.root.row_index_at(pos)
                if idx is not None and idx == self.root.submenu_row_index:
                    _, sub_options, _active, enabled = self.root.selector.reasoning_info(idx)
                    if sub_options and enabled:
                        return
        self.root._set_hovered(None)
        self.root.close_submenu(silent=True)

    def eventFilter(self, watched, event):
        if not isValid(self.root):
            self.detach()
            return False
        submenu = self.root.submenu
        if submenu is None or not isValid(submenu) or not self.root.isVisible():
            self._close_timer.stop()
            self._pressed_index = None
            return False
        if QApplication.activePopupWidget() is not submenu:
            return False
        etype = event.type()
        if etype == QEvent.Type.Wheel:
            if self._forwarding_wheel:
                return False
            global_pos = event.globalPosition().toPoint()
            if _card_global_rect(submenu).contains(global_pos):
                return False
            if _card_global_rect(self.root).contains(global_pos):
                scroll = getattr(self.root.choice_page, "scroll", None)
                bar = scroll.verticalScrollBar() if scroll is not None and isValid(scroll) else None
                if bar is not None and bar.maximum() > bar.minimum():
                    from PySide6.QtGui import QWheelEvent
                    local_pos = QPointF(bar.mapFromGlobal(global_pos))
                    forwarded = QWheelEvent(
                        local_pos,
                        event.globalPosition(),
                        event.pixelDelta(),
                        event.angleDelta(),
                        event.buttons(),
                        event.modifiers(),
                        event.phase(),
                        event.inverted(),
                        event.source(),
                    )
                    # Call bar.wheelEvent directly: QApplication.sendEvent routes through
                    # Qt's activePopupWidget grab and drops wheel events targeting other windows.
                    bar.wheelEvent(forwarded)
                    self.root.handle_cascade_hover(global_pos)
                    event.accept()
                    return True
            return False
        if etype in (QEvent.Type.MouseMove, QEvent.Type.HoverMove):
            global_pos = event.globalPosition().toPoint()
            if _card_global_rect(submenu).contains(global_pos):
                self._close_timer.stop()
                self._last_pointer_pos = global_pos
                self._sync_scrollbar_hover(None)
                submenu.handle_hover(global_pos)
                return False
            submenu.set_hovered(None)
            if _card_global_rect(self.root).contains(global_pos):
                self._last_pointer_pos = global_pos
                if self._sync_scrollbar_hover(global_pos):
                    idx = self.root.row_index_at(global_pos)
                    if idx is not None and idx == self.root.submenu_row_index:
                        self._close_timer.stop()
                    elif not submenu.keyboard_focus:
                        self.schedule_close()
                    return False
                self.root.handle_cascade_hover(global_pos)
                return False
            self._sync_scrollbar_hover(None)
            moved = (
                etype == QEvent.Type.MouseMove
                or (self._last_pointer_pos is not None and global_pos != self._last_pointer_pos)
            )
            if moved and not submenu.keyboard_focus:
                self.root._set_hovered(None)
                self.schedule_close()
            if etype == QEvent.Type.MouseMove:
                self._last_pointer_pos = global_pos
            return False
        if etype not in (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonDblClick,
            QEvent.Type.MouseButtonRelease,
        ):
            return False
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        global_pos = event.globalPosition().toPoint()
        if _card_global_rect(submenu).contains(global_pos):
            return False
        if _card_global_rect(self.root).contains(global_pos):
            scroll = getattr(self.root.choice_page, "scroll", None)
            bar = scroll.verticalScrollBar() if scroll is not None and isValid(scroll) else None
            if (etype == QEvent.Type.MouseButtonPress
                    and bar is not None and bar.isVisible()
                    and QRect(bar.mapToGlobal(QPoint(0, 0)), bar.size()).contains(global_pos)):
                from PySide6.QtGui import QMouseEvent
                self._pressed_index = None
                self.root.close_submenu(silent=True)
                local_pos = QPointF(bar.mapFromGlobal(global_pos))
                forwarded = QMouseEvent(
                    etype,
                    local_pos,
                    event.globalPosition(),
                    event.button(),
                    event.buttons(),
                    event.modifiers(),
                )
                QApplication.sendEvent(bar, forwarded)
                if isinstance(bar, RevealScrollBar):
                    bar.sync_handle_hover(local_pos.toPoint())
                    bar.sync_reveal()
                event.accept()
                return True
            if etype == QEvent.Type.MouseButtonRelease:
                idx, self._pressed_index = self._pressed_index, None
                if idx is not None and self.root.row_index_at(global_pos) == idx:
                    self.root.choose_model(idx)
                return True
            self._pressed_index = self.root.row_index_at(global_pos)
            return True
        if etype == QEvent.Type.MouseButtonRelease:
            self._pressed_index = None
            return False
        selector = self.root.selector
        trigger_rect = QRect(selector.mapToGlobal(QPoint(0, 0)), selector.size())
        if trigger_rect.contains(global_pos):
            arm_trigger_replay_guard(selector)
        self.root.dismiss_from_outside()
        return False


class ReasoningOptionRow(QPushButton):
    """Single reasoning effort choice in the side submenu."""

    def __init__(self, submenu, index: int, title: str, key: str, checked: bool):
        super().__init__(title, submenu)
        self.submenu = submenu
        self.index = index
        self.key = key
        self.checked = checked
        self.hovered = False
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.label_font = ui_font(FONT_SIZE, 500 if checked else 400, tracking=0)
        set_ui_height(self, SUBMENU_ROW_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setMouseTracking(True)
        self.clicked.connect(lambda: submenu.choose(key))

    def enterEvent(self, event):
        self.hovered = True
        self.submenu.set_hovered(self.index)
        self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self.hovered or self.submenu.hovered_index != self.index:
            self.hovered = True
            self.submenu.set_hovered(self.index)
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.hovered = False
        if self.submenu.hovered_index == self.index:
            self.submenu.set_hovered(None)
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            area = theme.inside_stroke_rect(painter, QRectF(self.rect()), 2.0)
            keyboard = getattr(self.submenu, "keyboard_focus", False)
            highlighted = (
                self.hovered
                or self.submenu.hovered_index == self.index
                or (self.hasFocus() and keyboard)
            )
            if highlighted:
                _paint_hover_pill(painter, area)
            painter.setFont(self.label_font)
            painter.setPen(theme.token_color("ink" if (self.checked or highlighted) else "ink_soft"))
            text_width = max(1.0, area.width() - 36.0)
            draw_text_centred(
                painter,
                QRectF(area.left() + 10.0, area.top(), text_width, area.height()),
                elide(self.text(), self.label_font, text_width),
            )
            if self.checked:
                _draw_checkmark(painter, area.right() - 14.0, area.center().y(), theme.token_color("ink"))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.submenu.choose(self.key)
            event.accept()
        else:
            self.submenu.keyPressEvent(event)


class ReasoningSubmenuPopup(GlassPopup):
    """Side card showing reasoning levels for the hovered/focused model row."""

    corner_radius = 12
    MIN_WIDTH = 124
    MAX_WIDTH = 196

    def __init__(self, root: "ModelSettingsPopup", model_index: int, options: tuple[tuple[str, str], ...], active_key: str):
        super().__init__(root.selector, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.root = root
        self.model_index = model_index
        self.hovered_index: int | None = None
        self.keyboard_focus = False
        self._closing_silently = False
        self._back_to_parent = False
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)

        layout = QVBoxLayout(self)
        pad = POPUP_MARGIN + 4
        bottom_pad = POPUP_MARGIN + 4
        layout.setContentsMargins(pad, pad, pad, bottom_pad)
        layout.setSpacing(1)

        heading = label("推理等级", "muted")
        heading.setContentsMargins(9, 0, 0, 0)
        theme.style_widget(heading, "color:@muted; font-size:11px; font-weight:400;")
        set_ui_height(heading, HEADING_HEIGHT)
        layout.addWidget(heading)

        self.rows: list[ReasoningOptionRow] = []
        metrics = QFontMetricsF(popup_font(FONT_SIZE, 500))
        widest = max(
            [QFontMetricsF(popup_font(11)).horizontalAdvance("推理等级")]
            + [metrics.horizontalAdvance(title) for title, _key in options],
            default=0.0,
        )
        width = int(max(ui_px(self.MIN_WIDTH), min(ui_px(self.MAX_WIDTH), 2 * pad + widest + 46)))
        self.setFixedWidth(width)

        model_cfg = root.selector._provider_at(model_index) if hasattr(root.selector, "_provider_at") else None
        for index, (title, key) in enumerate(options):
            row = ReasoningOptionRow(self, index, title, key, key == active_key)
            if model_cfg is not None:
                from codepulse.reasoning import reasoning_level_hint

                hint = reasoning_level_hint(model_cfg, key)
                if hint:
                    row.setToolTip(hint)
            layout.addWidget(row)
            self.rows.append(row)

        items = 1 + len(self.rows)
        self.setFixedHeight(
            pad
            + bottom_pad
            + ui_px(HEADING_HEIGHT)
            + ui_px(SUBMENU_ROW_HEIGHT) * len(self.rows)
            + 1 * max(0, items - 1)
        )

    def _set_hovered(self, index: int | None) -> None:
        if index is not None and not (0 <= index < len(self.rows)):
            index = None
        if self.hovered_index == index:
            return
        previous, self.hovered_index = self.hovered_index, index
        if previous is not None and 0 <= previous < len(self.rows):
            self.rows[previous].hovered = False
            self.rows[previous].update()
        if index is not None:
            self.rows[index].hovered = True
            self.rows[index].update()

    def row_index_at(self, global_pos: QPoint) -> int | None:
        for i, row in enumerate(self.rows):
            if row.isVisible() and row.rect().contains(row.mapFromGlobal(global_pos)):
                return i
        return None

    def set_hovered(self, index: int | None) -> None:
        if index is not None:
            self.keyboard_focus = False
        self._set_hovered(index)

    def handle_hover(self, global_pos: QPoint) -> None:
        self.set_hovered(self.row_index_at(global_pos))

    def mouseMoveEvent(self, event):
        self.handle_hover(event.globalPosition().toPoint())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.set_hovered(None)
        super().leaveEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self.keyboard_focus and self.rows:
            target = next((row for row in self.rows if row.checked), self.rows[0])
            target.setFocus(Qt.FocusReason.PopupFocusReason)

    def choose(self, key: str):
        if (
            not self.root.isVisible()
            or not self.root.selector.isEnabled()
            or self.root.submenu is not self
        ):
            return
        self._closing_silently = True
        self.root.choose_reasoning(self.model_index, key)

    def keyPressEvent(self, event):
        key = event.key()
        if key in {Qt.Key.Key_Escape, Qt.Key.Key_Left}:
            self._back_to_parent = True
            self._closing_silently = True
            self.close()
            self.root.on_submenu_backed_out()
            event.accept()
            return
        if not self.rows:
            super().keyPressEvent(event)
            return
        if key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            self.keyboard_focus = True
            current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), -1)
            if key == Qt.Key.Key_Home:
                target = 0
            elif key == Qt.Key.Key_End:
                target = len(self.rows) - 1
            elif current < 0:
                target = 0 if key == Qt.Key.Key_Down else len(self.rows) - 1
            else:
                target = (current + (1 if key == Qt.Key.Key_Down else -1)) % len(self.rows)
            self.rows[target].setFocus(Qt.FocusReason.PopupFocusReason)
            for row in self.rows:
                row.update()
            event.accept()
            return
        if key in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            current = next((row for row in self.rows if row.hasFocus()), None)
            if current is not None:
                self.choose(current.key)
            event.accept()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event):
        super().hideEvent(event)
        if not self._closing_silently and not self._back_to_parent:
            self.root.on_submenu_dismissed(self)

    def closeEvent(self, event):
        self._closing_silently = True
        super().closeEvent(event)


class CompactModelChoiceRow(QPushButton):
    """Single model row in the main popup card."""

    LOGO = ROW_LOGO
    LOGO_GAP = ROW_LOGO_GAP

    def __init__(
        self,
        choices: "CompactModelChoices",
        index: int,
        title: str,
        checked: bool,
        show_logo: bool = True,
    ):
        super().__init__(title, choices)
        self.choices = choices
        self.popup = choices.root
        self.index = index
        self.checked = checked
        self.show_logo = show_logo
        self.provider_label = choices.provider_label_at(index)
        item = choices.selector.items[index]
        self.icon_name = item[3] or model_icon_name(title)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.label_font = ui_font(FONT_SIZE, 500 if checked else 400, tracking=0)
        self.suffix_font = ui_font(FONT_SIZE, 400, tracking=0)
        set_ui_height(self, POPUP_ROW_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        provider_text = self.provider_label or (
            _provider_label(choices.selector._provider_at(index)) if hasattr(choices.selector, "_provider_at") else ""
        )
        self.setAccessibleName(f"{provider_text} · {title}" if provider_text else title)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setMouseTracking(True)
        self.clicked.connect(lambda: choices.choose(index))

    def enterEvent(self, event):
        self.popup.on_row_hovered(self.index)
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if self.popup.hovered_index != self.index:
            self.popup.on_row_hovered(self.index)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.popup.on_row_left(self.index)
        super().leaveEvent(event)

    def paintEvent(self, event):
        level_text, sub_options, _active, enabled = self.choices.selector.reasoning_info(self.index)
        submenu_open = self.popup.submenu_row_index == self.index and self.popup.submenu is not None
        keyboard = self.popup.keyboard_focus
        highlighted = (
            self.popup.hovered_index == self.index
            or submenu_open
            or (self.hasFocus() and keyboard)
        )
        with QPainter(self) as painter:
            _paint_model_row(
                painter,
                QRectF(self.rect()),
                title=self.text(),
                level_text=level_text,
                icon_name=self.icon_name,
                show_logo=self.show_logo,
                checked=self.checked,
                highlighted=highlighted,
                has_submenu=bool(sub_options and enabled),
                submenu_open=submenu_open,
                title_font=self.label_font,
                suffix_font=self.suffix_font,
                dpr=self.devicePixelRatioF(),
            )

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.choices.choose(self.index)
            event.accept()
        else:
            self.choices.keyPressEvent(event)


class _ModelChoiceDelegate(QStyledItemDelegate):
    LOGO = ROW_LOGO
    LOGO_GAP = ROW_LOGO_GAP

    def __init__(self, choices, parent):
        super().__init__(parent)
        self.choices = choices
        self.show_logo = getattr(choices, "show_logo", True)
        self.refresh_typography()

    def refresh_typography(self):
        self.fonts = [ui_font(FONT_SIZE, 400), ui_font(FONT_SIZE, 500)]
        self.header_fonts = [
            ui_font(GROUP_HEADER_FONT_SIZE, 400, tracking=GROUP_HEADER_TRACKING),
            ui_font(GROUP_HEADER_FONT_SIZE, 500, tracking=GROUP_HEADER_TRACKING),
        ]

    def icon_for(self, index):
        """Resolve brand icon consistently with button rows."""
        items = getattr(self.choices.selector, "items", [])
        if 0 <= index.row() < len(items) and items[index.row()][3]:
            return items[index.row()][3]
        return model_icon_name(str(index.data() or ""))

    def _row_header(self, row: int) -> tuple[str, bool]:
        meta = getattr(self.choices, "group_meta", None)
        if meta is None or not 0 <= row < len(meta):
            return "", False
        return meta[row]

    def sizeHint(self, option, index):
        header, _active = self._row_header(index.row())
        height = ui_px(POPUP_ROW_HEIGHT) + (ui_px(GROUP_HEADER_HEIGHT) if header else 0)
        return QSize(100, height)

    def paint(self, painter, option, index):
        row = index.row()
        selector = self.choices.selector
        checked = row == selector.currentIndex()
        reasoning_info = getattr(selector, "reasoning_info", None)
        if callable(reasoning_info):
            level_text, sub_options, _active, enabled = reasoning_info(row)
        else:
            level_text, sub_options, enabled = "", (), False

        root = getattr(self.choices, "root", None)
        submenu_open = root is not None and root.submenu_row_index == row and root.submenu is not None
        hovered = (
            (root is not None and root.hovered_index == row)
            or bool(option.state & QStyle.StateFlag.State_MouseOver)
        )
        keyboard = bool(getattr(root, "keyboard_focus", False))
        selected_focus = keyboard and bool(option.state & QStyle.StateFlag.State_Selected)
        highlighted = hovered or submenu_open or selected_focus

        header_label, header_active = self._row_header(row)
        painter.save()
        rect = QRectF(option.rect)
        if header_label:
            header_h = float(ui_px(GROUP_HEADER_HEIGHT))
            header_fonts = getattr(self, "header_fonts", None)
            _paint_group_header(
                painter,
                QRectF(rect.left(), rect.top(), rect.width(), header_h),
                header_label,
                active=header_active,
                font=header_fonts[1 if header_active else 0] if header_fonts else self.fonts[0],
            )
            rect = QRectF(rect.left(), rect.top() + header_h, rect.width(), rect.height() - header_h)
        _paint_model_row(
            painter,
            rect,
            title=str(index.data() or ""),
            level_text=level_text,
            icon_name=self.icon_for(index),
            show_logo=self.show_logo,
            checked=checked,
            highlighted=highlighted,
            has_submenu=bool(sub_options and enabled),
            submenu_open=submenu_open,
            title_font=self.fonts[1 if checked else 0],
            suffix_font=self.fonts[0],
            dpr=self.choices.devicePixelRatioF(),
        )
        painter.restore()


class _ModelChoiceList(QListView):
    def __init__(self, choices: "CompactModelChoices"):
        super().__init__(choices)
        self.choices = choices
        self.setEditTriggers(QListView.EditTrigger.NoEditTriggers)

    def mouseMoveEvent(self, event):
        idx = self.indexAt(event.position().toPoint())
        if idx.isValid():
            self.choices.root.on_row_hovered(idx.row())
        else:
            self.choices.root.on_row_left(None)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.choices.root.on_row_left(None)
        super().leaveEvent(event)

    def keyPressEvent(self, event):
        self.choices.keyPressEvent(event)
        if not event.isAccepted():
            super().keyPressEvent(event)


class CompactModelChoices(QWidget):
    """Embedded model list page inside ModelSettingsPopup."""

    def __init__(self, root: "ModelSettingsPopup", selector: ModelReasoningSelector, show_logo: bool = True):
        super().__init__(root)
        self.root = root
        self.selector = selector
        self.show_logo = bool(show_logo)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.rows: list[CompactModelChoiceRow] = []
        self.group_meta, self.group_headers = _group_layout(selector)
        self.header_widgets: list[ModelGroupHeader] = []
        self.view: _ModelChoiceList | None = None
        self.model: QStringListModel | None = None
        if len(selector.items) > 80:
            self.view = view = _ModelChoiceList(self)
            self.model = QStringListModel([item[0] for item in selector.items], view)
            view.setModel(self.model)
            view.setItemDelegate(_ModelChoiceDelegate(self, view))
            view.setFrameShape(QListView.Shape.NoFrame)
            # 组首行比普通行高出一段标题高度，不能再按等尺寸缓存。
            view.setUniformItemSizes(False)
            from codepulse.desktop.theme.desktop_ui import enable_item_view_hover
            enable_item_view_hover(view)
            view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            view.setStyleSheet("QListView { background:transparent; border:0; padding:0; outline:none; }")
            view.viewport().setAutoFillBackground(False)
            install_reveal_scrollbars(view, width=RevealScrollBar.HANDLE_WIDTH + 2)
            view.clicked.connect(lambda index: self.choose(index.row()))
            view.activated.connect(lambda index: self.choose(index.row()))
            self.scroll = view
            view.setFixedHeight(self._list_height(len(selector.items)))
            layout.addWidget(view)
            return

        scroll = QScrollArea(self)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        install_reveal_scrollbars(scroll, width=RevealScrollBar.HANDLE_WIDTH + 2)
        content = QWidget()
        content.setAutoFillBackground(False)
        choices = QVBoxLayout(content)
        choices.setContentsMargins(0, 0, 0, 0)
        choices.setSpacing(0)
        groups = _grouped_indices(selector)
        current_index = selector.currentIndex()
        for _key, group_label, indices in groups:
            if group_label:
                header = ModelGroupHeader(
                    content,
                    group_label,
                    active=self.group_meta[indices[0]][1] if indices else False,
                )
                choices.addWidget(header)
                self.header_widgets.append(header)
            for index in indices:
                item = selector.items[index]
                row = CompactModelChoiceRow(
                    self,
                    index,
                    item[0],
                    index == current_index,
                    show_logo=self.show_logo,
                )
                choices.addWidget(row)
                self.rows.append(row)
        self.scroll = scroll
        scroll.setWidget(content)
        scroll.setFixedHeight(self._content_height())
        layout.addWidget(scroll)

    def provider_label_at(self, index: int) -> str:
        """该行所属连接的显示名（用于无障碍名）；平铺清单为空。"""
        if not self.group_headers:
            return ""
        if 0 <= index < len(self.group_meta) and self.group_meta[index][0]:
            return self.group_meta[index][0]
        # 非组首行：向前找到最近的组标题。
        for position in range(min(index, len(self.group_meta)) - 1, -1, -1):
            if self.group_meta[position][0]:
                return self.group_meta[position][0]
        return ""

    def _list_height(self, count: int) -> int:
        rows_height = count * ui_px(POPUP_ROW_HEIGHT)
        headers_height = len(self.group_headers) * ui_px(GROUP_HEADER_HEIGHT)
        return min(ui_px(LIST_MAX_HEIGHT), rows_height + headers_height)

    def _content_height(self) -> int:
        """模型行加上方连接名小标题的总高，封顶在清单最大高度。"""
        total = len(self.rows) * ui_px(POPUP_ROW_HEIGHT)
        total += len(self.header_widgets) * ui_px(GROUP_HEADER_HEIGHT)
        return min(ui_px(LIST_MAX_HEIGHT), total)

    def sync_height(self) -> None:
        if self.view is not None:
            self.scroll.setFixedHeight(self._list_height(self.model.rowCount()))
        else:
            self.scroll.setFixedHeight(self._content_height())

    def refresh_typography(self) -> None:
        self.group_meta, self.group_headers = _group_layout(self.selector)
        if self.view is not None:
            delegate = self.view.itemDelegate()
            if hasattr(delegate, "refresh_typography"):
                delegate.refresh_typography()
        for header in self.header_widgets:
            header.label_font = ui_font(
                GROUP_HEADER_FONT_SIZE, 500 if header.active else 400, tracking=GROUP_HEADER_TRACKING
            )
            set_ui_height(header, GROUP_HEADER_HEIGHT)
            header.update()
        for row in self.rows:
            row.label_font = ui_font(FONT_SIZE, 500 if row.checked else 400, tracking=0)
            row.suffix_font = ui_font(FONT_SIZE, 400, tracking=0)
        self.sync_height()

    def current_row_index(self) -> int:
        if self.view is not None:
            return self.view.currentIndex().row()
        return next((i for i, row in enumerate(self.rows) if row.hasFocus()), max(0, self.selector.currentIndex()))

    def focus_row(self, target: int) -> None:
        if self.view is not None:
            index = self.model.index(max(0, target), 0)
            self.view.setCurrentIndex(index)
            self.view.scrollTo(index)
            self.view.setFocus(Qt.FocusReason.PopupFocusReason)
            self.view.viewport().update()
            return
        if self.rows:
            row = self.rows[max(0, min(target, len(self.rows) - 1))]
            row.setFocus(Qt.FocusReason.PopupFocusReason)
            self.scroll.ensureWidgetVisible(row)

    def focus_current(self) -> None:
        self.focus_row(max(0, self.selector.currentIndex()))

    def row_rect_global(self, index: int) -> QRect:
        if self.view is not None:
            rect = self.view.visualRect(self.model.index(index, 0))
            return QRect(self.view.viewport().mapToGlobal(rect.topLeft()), rect.size())
        if 0 <= index < len(self.rows):
            row = self.rows[index]
            return QRect(row.mapToGlobal(QPoint(0, 0)), row.size())
        return QRect()

    def row_index_at(self, global_pos: QPoint) -> int | None:
        if self.view is not None:
            local = self.view.viewport().mapFromGlobal(global_pos)
            if not self.view.viewport().rect().contains(local):
                return None
            idx = self.view.indexAt(local)
            return idx.row() if idx.isValid() else None
        for i, row in enumerate(self.rows):
            if row.isVisible() and row.rect().contains(row.mapFromGlobal(global_pos)):
                return i
        return None

    def repaint_row(self, index: int | None) -> None:
        if index is None:
            return
        if self.view is not None:
            self.view.viewport().update()
        elif 0 <= index < len(self.rows):
            self.rows[index].update()

    def choose(self, index: int) -> None:
        self.root.choose_model(index)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.root.close()
            self.selector.setFocus()
            event.accept()
            return
        if key == Qt.Key.Key_Right:
            target = self.current_row_index()
            if 0 <= target < len(self.selector.items):
                self.root.keyboard_focus = True
                if self.root.open_submenu(target, keyboard=True):
                    event.accept()
                    return
        if self.view is not None and key in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.choose(self.view.currentIndex().row())
            event.accept()
            return
        if key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            count = self.model.rowCount() if self.view is not None else len(self.rows)
            if not count:
                event.accept()
                return
            self.root.keyboard_focus = True
            self.root.close_submenu(silent=True)
            current = self.current_row_index()
            target = (
                0
                if key == Qt.Key.Key_Home
                else count - 1
                if key == Qt.Key.Key_End
                else (current + (1 if key == Qt.Key.Key_Down else -1)) % count
            )
            self.focus_row(target)
            for row in self.rows:
                row.update()
            event.accept()
            return
        event.ignore()


class ModelSettingsPopup(GlassPopup):
    """Single model list popup with a cascading reasoning-effort side submenu."""

    corner_radius = 12
    MIN_CARD_WIDTH = 248
    # 行内容为「品牌标识 + 模型名 + 推理等级 + 右侧指示」，宽度按最长行估算，
    # 连接名另起一行小标题放在组上方，不再占行内横向空间。
    MAX_CARD_WIDTH = 440
    EDGE_MARGIN = 8

    def _compute_card_width(self) -> int:
        pad = POPUP_MARGIN + 4
        title_metrics = QFontMetricsF(ui_font(FONT_SIZE, 500, tracking=0))
        suffix_metrics = QFontMetricsF(ui_font(FONT_SIZE, 400, tracking=0))
        widest_row = 0.0
        for index, item in enumerate(self.selector.items):
            title = str(item[0] or "")
            level_text, _, _, _ = self.selector.reasoning_info(index)
            text_w = title_metrics.horizontalAdvance(title)
            if level_text:
                text_w += ROW_SUFFIX_GAP + suffix_metrics.horizontalAdvance(level_text)
            row_w = ROW_LEFT_PAD + ROW_LOGO + ROW_LOGO_GAP + text_w + ROW_RIGHT_RESERVE
            if row_w > widest_row:
                widest_row = row_w
        needed = 2 * pad + 4 + ceil(widest_row)
        width = max(ui_px(self.MIN_CARD_WIDTH), min(ui_px(self.MAX_CARD_WIDTH), needed))
        pane = conversation_bounds_widget(self.selector)
        if pane is not None:
            max_card = max(1, pane.width() - 2 * self.EDGE_MARGIN)
            width = min(width, max_card + 2 * POPUP_MARGIN)
        return width

    def sync_card_width(self) -> bool:
        target = self._compute_card_width()
        if self.width() == target:
            return False
        self.setFixedWidth(target)
        return True

    def __init__(self, selector: ModelReasoningSelector):
        super().__init__(selector)
        self.selector = selector
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.submenu: ReasoningSubmenuPopup | None = None
        self.submenu_row_index: int | None = None
        self.hovered_index: int | None = None
        self.keyboard_focus = False
        self._cascade_guard = _ModelCascadeGuard(self)

        pad = POPUP_MARGIN + 4
        self.setFixedWidth(self._compute_card_width())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(1)

        header = QHBoxLayout()
        header.setContentsMargins(9, 0, 9, 0)
        self.heading = label("模型", "muted")
        self.window_hint = label("", "muted")
        for item in (self.heading, self.window_hint):
            theme.style_widget(item, "color:@muted; font-size:11px; font-weight:400;")
            set_ui_height(item, HEADING_HEIGHT)
        header.addWidget(self.heading)
        header.addStretch(1)
        header.addWidget(self.window_hint)
        layout.addLayout(header)

        self.choice_page = CompactModelChoices(self, selector, show_logo=True)
        layout.addWidget(self.choice_page)
        self.setFixedHeight(2 * pad + ui_px(HEADING_HEIGHT) + 1 + self.choice_page.sizeHint().height())
        self._preview_window(None)

    def _preview_window(self, index: int | None) -> None:
        """Preview the candidate in the picker without changing the measured context ring."""
        from codepulse.compact.budget import compaction_threshold
        from codepulse.desktop.shell.desktop_panels import resolve_window_info, tokens_text, window_source_label
        from codepulse.reasoning import output_budget

        host = self.selector.window()
        ring = getattr(host, "context_ring", None)
        self.window_hint.clear()
        self.window_hint.setToolTip("")
        self.window_hint.setAccessibleDescription("")
        index = self.selector.currentIndex() if index is None else index
        if (ring is None or getattr(host, "provider_menu", None) is not self.selector
                or not 0 <= index < len(self.selector.items)):
            return
        config = self.selector._provider_at(index)
        if config is None:
            return
        resolve = getattr(host, "_effective_provider_config", None)
        config = resolve(config) if callable(resolve) else config
        info = resolve_window_info(config)
        output = output_budget(config)
        threshold = compaction_threshold(info.tokens, output)
        # 历史用量来自上一轮，目标模型可能使用不同的分词、工具和推理过程。
        # 菜单只展示容量，是否需要压缩由发送前组装的实际请求决定。
        capacity = tokens_text(info.tokens)
        if info.source == "default":
            capacity = f"默认 {capacity}"
        self.window_hint.setText(capacity)
        detail = (
            f"{window_source_label(info.source)} · 窗口 {info.tokens:,} tokens\n"
            f"输出预算 {output:,} · 压缩阈值 {threshold:,} tokens"
        )
        self.window_hint.setToolTip(detail)
        self.window_hint.setAccessibleDescription(detail)

    @property
    def rows(self) -> list[CompactModelChoiceRow]:
        return self.choice_page.rows

    def set_hovered(self, index: int | None) -> None:
        if index is not None:
            self.keyboard_focus = False
        self._set_hovered(index)

    def handle_hover(self, global_pos: QPoint) -> None:
        self.set_hovered(self.row_index_at(global_pos))

    def mouseMoveEvent(self, event):
        self.handle_hover(event.globalPosition().toPoint())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.set_hovered(None)
        super().leaveEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.keyboard_focus = False
        self.choice_page.focus_current()

    def refresh_typography(self) -> bool:
        changed = super().refresh_typography()
        if getattr(self, "choice_page", None) is not None:
            self.choice_page.refresh_typography()
            pad = POPUP_MARGIN + 4
            self.setFixedWidth(self._compute_card_width())
            self.setFixedHeight(2 * pad + ui_px(HEADING_HEIGHT) + 1 + self.choice_page.sizeHint().height())
            position = getattr(self.selector, "position_popup", None)
            if self.isVisible() and callable(position) and getattr(self.selector, "popup", None) is self:
                position()
        return changed

    def _set_hovered(self, index: int | None) -> None:
        if self.hovered_index == index:
            return
        previous, self.hovered_index = self.hovered_index, index
        self._preview_window(index)
        if previous is not None and 0 <= previous < len(self.rows):
            self.rows[previous].hovered = False
        self.choice_page.repaint_row(previous)
        self.choice_page.repaint_row(index)

    def on_row_hovered(self, index: int) -> None:
        if not self.isVisible() or not self.selector.isEnabled():
            return
        self.keyboard_focus = False
        self._set_hovered(index)
        _, sub_options, _active, enabled = self.selector.reasoning_info(index)
        if sub_options and enabled:
            self._cascade_guard.cancel_close()
            if self.submenu is None or self.submenu_row_index != index:
                self.open_submenu(index, keyboard=False)
        else:
            self.close_submenu(silent=True)

    def on_row_left(self, index: int | None) -> None:
        if self.hovered_index is None:
            return
        if index is not None and self.hovered_index != index:
            return
        if self.submenu is not None and self.submenu_row_index == self.hovered_index:
            return
        self._set_hovered(None)

    def handle_cascade_hover(self, global_pos: QPoint) -> None:
        idx = self.row_index_at(global_pos)
        if idx is None:
            self._set_hovered(None)
            if self.submenu is not None and not self.submenu.keyboard_focus:
                self._cascade_guard.schedule_close()
            return
        self.on_row_hovered(idx)

    def row_index_at(self, global_pos: QPoint) -> int | None:
        return self.choice_page.row_index_at(global_pos)

    def _submenu_origin(self, submenu: ReasoningSubmenuPopup, row_index: int) -> QPoint:
        gap = ui_px(SUBMENU_GAP)
        card = _card_global_rect(self)
        row_rect = self.choice_page.row_rect_global(row_index)
        screen_area = popup_screen_area(self.selector)
        conv_bounds = popup_conversation_bounds(self.selector)
        win_bounds = popup_window_bounds(self.selector)

        sub_card_w = submenu.width() - 2 * POPUP_MARGIN
        sub_card_h = submenu.height() - 2 * POPUP_MARGIN
        pad = self.EDGE_MARGIN

        right_card_x = card.right() + 1 + gap
        left_card_x = card.left() - gap - sub_card_w
        # 子菜单行尾箭头指向右侧：先优先放右侧（对话列内 → 主窗内），
        # 只有主窗/屏幕右侧确实放不下时才翻到左侧（对话列内 → 主窗内）。
        if (right_card_x + sub_card_w <= conv_bounds.right() + 1 - pad
                and right_card_x + sub_card_w + POPUP_MARGIN <= screen_area.right() + 1 - 4):
            sub_card_x = right_card_x
            y_bounds = conv_bounds
        elif (right_card_x + sub_card_w <= win_bounds.right() + 1 - 6
              and right_card_x + sub_card_w + POPUP_MARGIN <= screen_area.right() + 1 - 4):
            sub_card_x = right_card_x
            y_bounds = win_bounds
        elif (left_card_x >= conv_bounds.left() + pad
              and left_card_x - POPUP_MARGIN >= screen_area.left() + 4):
            sub_card_x = left_card_x
            y_bounds = conv_bounds
        else:
            y_bounds = win_bounds
            min_card_x = max(win_bounds.left() + 6, screen_area.left() + 4 + POPUP_MARGIN)
            sub_card_x = max(min_card_x, left_card_x)

        anchor_y = row_rect.top() if row_rect.isValid() else card.top()
        sub_card_y = anchor_y - ui_px(4)
        min_card_y = max(y_bounds.top() + 6, screen_area.top() + 4 + POPUP_MARGIN)
        max_card_y = min(
            y_bounds.bottom() + 1 - sub_card_h - 6,
            screen_area.bottom() + 1 - sub_card_h - 4 - POPUP_MARGIN,
        )
        sub_card_y = min_card_y if max_card_y < min_card_y else max(min_card_y, min(sub_card_y, max_card_y))
        return QPoint(sub_card_x - POPUP_MARGIN, sub_card_y - POPUP_MARGIN)

    def open_submenu(self, index: int, *, keyboard: bool = False) -> bool:
        if not self.isVisible() or not self.selector.isEnabled():
            return False
        _, sub_options, active_key, enabled = self.selector.reasoning_info(index)
        if not sub_options or not enabled:
            return False
        if self.submenu is not None and self.submenu_row_index == index:
            return True
        self.close_submenu(silent=True)
        submenu = ReasoningSubmenuPopup(self, index, sub_options, active_key)
        submenu.keyboard_focus = keyboard
        self.submenu = submenu
        previous_row, self.submenu_row_index = self.submenu_row_index, index
        self.choice_page.repaint_row(previous_row)
        self.choice_page.repaint_row(index)
        submenu.move(self._submenu_origin(submenu, index))
        self._cascade_guard.attach()
        submenu.show()
        return True

    def close_submenu(self, *, silent: bool = True) -> None:
        submenu, self.submenu = self.submenu, None
        previous_row, self.submenu_row_index = self.submenu_row_index, None
        self._cascade_guard.detach()
        if submenu is not None:
            if silent:
                submenu._closing_silently = True
            try:
                submenu.close()
            except RuntimeError:
                pass
        self.choice_page.repaint_row(previous_row)

    def on_submenu_backed_out(self) -> None:
        row_index = self.submenu_row_index
        self.submenu = None
        self.submenu_row_index = None
        self._cascade_guard.detach()
        if self.isVisible():
            self.keyboard_focus = True
            if row_index is not None:
                self.choice_page.focus_row(row_index)
            self.choice_page.repaint_row(row_index)

    def on_submenu_dismissed(self, submenu: ReasoningSubmenuPopup) -> None:
        if self.submenu is not submenu:
            return
        self.submenu = None
        self.submenu_row_index = None
        self._cascade_guard.detach()
        if self.isVisible():
            self.close()

    def dismiss_from_outside(self) -> None:
        self.close_submenu(silent=True)
        if self.isVisible():
            self.close()

    def choose_model(self, index: int) -> None:
        if not self.isVisible() or not self.selector.isEnabled():
            return
        self.close_submenu(silent=True)
        self.close()
        self.selector.apply_selection(index)

    def choose_reasoning(self, model_index: int, effort_key: str) -> None:
        if not self.isVisible() or not self.selector.isEnabled():
            return
        self.close_submenu(silent=True)
        self.close()
        self.selector.apply_selection(model_index, effort_key=effort_key)

    def keyPressEvent(self, event):
        if self.submenu is not None and self.submenu.isVisible():
            self.submenu.keyPressEvent(event)
            return
        self.choice_page.keyPressEvent(event)
        if not event.isAccepted():
            super().keyPressEvent(event)

    def _clear_selector_ref(self) -> None:
        if self.selector.popup is self:
            self.selector.popup = None
            self.selector._set_popup_open(False)
            self.selector.update()

    def hideEvent(self, event):
        self.close_submenu(silent=True)
        self._clear_selector_ref()
        super().hideEvent(event)

    def closeEvent(self, event):
        self.close_submenu(silent=True)
        self._clear_selector_ref()
        super().closeEvent(event)
