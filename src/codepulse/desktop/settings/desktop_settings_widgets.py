"""Native controls for the settings workspace."""
import time
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QBoxLayout, QPushButton,
    QVBoxLayout, QScrollArea, QSizePolicy, QWidget,
)
from codepulse.desktop.settings.desktop_settings_style import palette as _style_palette, _fast_palette
palette = _style_palette


def _widget_palette() -> dict[str, str]:
    return _fast_palette() if palette is _style_palette else palette()
from codepulse.desktop.theme.desktop_smooth_scroll import SmoothWheelScroll
from codepulse.desktop.theme.desktop_ui import draw_text_centred, ui_font
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, draw_chevron
from codepulse.desktop.theme.desktop_typography import ui_px, ui_scale, set_ui_height
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.font_catalog import CHAT_FONT_BOUNDS
from codepulse.preferences import TERMINAL_SCROLLBACK_CHOICES
from codepulse.glass.surface import centered_label


# 精简后的界面字号档位：去掉过小的 12px 与过大的 19–24px，一屏展示无需滚动条。
FONT_SIZE_CHOICES = tuple(range(CHAT_FONT_BOUNDS[0], CHAT_FONT_BOUNDS[1] + 1))
CODE_FONT_SIZE_CHOICES = tuple(range(11, 21))
GLASS_OPACITY_CHOICES = (0, 10, 20, 30, 40, 50, 60, 70, 80)
SCROLLBAR_WIDTH_CHOICES = (6, 8, 10, 12, 14, 16)


class UnitChoice(AnimatedComboBox):
    """Numeric combo box painted with a trailing unit label."""

    def __init__(self, choices, unit, value, *, bounds=None, parent=None):
        super().__init__(parent)
        self._unit = str(unit)
        self._bounds = bounds
        for item in choices:
            self.addItem(str(item), int(item))
        self.setValue(value)
        self.refresh_typography()
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def refresh_typography(self):
        # Scale both axes and the painted contents from the same design sizes.
        # A growing height with a fixed width distorts the field and clips the unit.
        self.setFixedWidth(ui_px(120))
        set_ui_height(self, 34)
        height = ui_px(34)
        self._val_font = ui_font(13, 500)
        self._unit_font = ui_font(12, 400)
        # Qt reapplies stylesheet geometry after parent styles change. Declare
        # the same bounds here so native combo padding cannot shrink this field.
        theme.style_widget(self, "QComboBox { background:transparent; border:0; padding:0;"
                           f" min-height:{height}px; max-height:{height}px; }}")
        self.updateGeometry()
        self.update()

    def value(self):
        return self.currentData()

    def setValue(self, value):
        try:
            target = int(value)
        except (TypeError, ValueError):
            target = self.itemData(0)
        if self._bounds is not None:
            target = max(self._bounds[0], min(self._bounds[1], target))
        index = self.findData(target)
        if index < 0:
            insert_at = next(
                (i for i in range(self.count()) if int(self.itemData(i)) > target),
                self.count(),
            )
            self.insertItem(insert_at, str(target), target)
            index = insert_at
        self.setCurrentIndex(index)

    def paintEvent(self, event):
        p = _widget_palette()
        border = p["focus"] if self.hasFocus() else (p["line_strong"] if self.underMouse() else p["line"])
        fill = p["hover"] if self.underMouse() else p["panel"]
        with QPainter(self) as painter:
            theme.paint_surface(painter, self.rect(), ui_px(10), fill=fill, border=border)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setFont(self._val_font)
            painter.setPen(QColor(p["text"]))
            value_rect = QRectF(ui_px(10), 0, ui_px(48), self.height())
            draw_text_centred(painter, value_rect, self.currentText(),
                              Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            painter.setFont(self._unit_font)
            painter.setPen(QColor(p["muted"]))
            unit_rect = QRectF(ui_px(62), 0, ui_px(26), self.height())
            draw_text_centred(painter, unit_rect, self._unit,
                              Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            draw_chevron(painter, QPointF(self.width() - ui_px(16), self.height() / 2),
                         size=3.0, color=p["muted"], angle=self.chevron.angle)


class FontSizeChoice(UnitChoice):
    """Application font size, keeping the existing saved preference compatible."""

    def __init__(self, value=14, parent=None):
        super().__init__(FONT_SIZE_CHOICES, "px", value, bounds=CHAT_FONT_BOUNDS, parent=parent)


class GlassOpacityChoice(UnitChoice):
    """Panel glass opacity choice (0–80%)."""

    def __init__(self, value=40, parent=None):
        super().__init__(GLASS_OPACITY_CHOICES, "%", value, bounds=(0, 80), parent=parent)


class ScrollbarWidthChoice(UnitChoice):
    """Transcript and workspace scrollbar width choice (6–16px)."""

    def __init__(self, value=10, parent=None):
        super().__init__(SCROLLBAR_WIDTH_CHOICES, "px", value, bounds=(6, 16), parent=parent)


class CodeFontSizeChoice(UnitChoice):
    """Workspace code, diff, and terminal font size choice (11–20px)."""

    def __init__(self, value=13, parent=None):
        super().__init__(CODE_FONT_SIZE_CHOICES, "px", value, bounds=(11, 20), parent=parent)


class TerminalScrollbackChoice(UnitChoice):
    """Embedded terminal scrollback buffer lines."""

    def __init__(self, value=2000, parent=None):
        super().__init__(TERMINAL_SCROLLBACK_CHOICES, "行", value, bounds=(1000, 10000), parent=parent)


class ScrollEdgeFade(QWidget):
    """滚动区底边的渐隐：内容还没到底时，把切口化开成"下面还有"。

    设置页是一列铺满的卡片，内容比窗口高的时候，最后一行会被滚动区底边
    **直接切断**——看上去像渲染坏了，而不是"这里可以滚"。滚动条在深色档里
    只有 6px 宽，用户未必当成提示。这层渐变从透明过渡到页面底色，既给出
    继续滚动的信号，也让被切开的卡片圆角不至于突兀；滚到底即自动隐藏。

    颜色在 paintEvent 里现取 `palette()`，换主题不用重建。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self._strip_key = None
        self._strip_pixmap = None
        self.hide()

    def paintEvent(self, event):
        height = max(1, self.height())
        dpr = max(1.0, float(self.devicePixelRatioF()))
        page_hex = _widget_palette()["page"]
        key = (page_hex, height, dpr)
        if self._strip_key != key or self._strip_pixmap is None:
            color = QColor(page_hex)
            clear = QColor(color)
            clear.setAlpha(0)
            soft = QColor(color)
            soft.setAlpha(110)
            strip_w = 8
            strip = QPixmap(max(1, round(strip_w * dpr)), max(1, round(height * dpr)))
            strip.setDevicePixelRatio(dpr)
            strip.fill(Qt.GlobalColor.transparent)
            gradient = QLinearGradient(0, 0, 0, height)
            # 前 3/5 只轻轻压一点，最后一段才压满：渐变全长 34px，若全程线性，
            # 上面那截已经把整行文字染灰了一层。
            gradient.setColorAt(0.0, clear)
            gradient.setColorAt(0.6, soft)
            gradient.setColorAt(1.0, color)
            with QPainter(strip) as sp:
                sp.fillRect(0, 0, strip_w, height, gradient)
            self._strip_key = key
            self._strip_pixmap = strip
        with QPainter(self) as painter:
            painter.drawTiledPixmap(self.rect(), self._strip_pixmap)


class _SettingsWheelScroll(SmoothWheelScroll):
    """Settings-specific smooth wheel driver that adapts to software-layered frame times."""

    def __init__(self, view, *, immediate_first_step: bool = False):
        self._cycle_ema_ms = 0.0
        self._last_tick = 0.0
        super().__init__(view, immediate_first_step=immediate_first_step)

    def _frame_interval(self) -> int:
        base = max(16, super()._frame_interval())
        ema = getattr(self, "_cycle_ema_ms", 0.0)
        if ema > base * 0.7:
            return min(28, max(base, round(ema * 1.15)))
        return base

    def _before_start(self):
        self._cycle_ema_ms = 0.0
        self._last_tick = time.monotonic()

    def advance(self):
        now = time.monotonic()
        if self._last_tick > 0.0:
            dt_ms = (now - self._last_tick) * 1000.0
            if 1.0 <= dt_ms <= 200.0:
                prev = self._cycle_ema_ms
                self._cycle_ema_ms = dt_ms if prev <= 0.0 else (prev * 0.7 + dt_ms * 0.3)
        self._last_tick = now
        super().advance()
        if self.timer.isActive():
            interval = self._frame_interval()
            if interval != self.timer.interval():
                self.timer.setInterval(interval)

    def stop(self):
        self._cycle_ema_ms = 0.0
        self._last_tick = 0.0
        super().stop()


class CenteredSettingsPage(QScrollArea):
    """Default settings template: a page intro and a centered, bounded form.

    All categories, including future additions, share this width rule.
    """

    CONTENT_MAX_WIDTH = 580
    EDGE_FADE_HEIGHT = 30

    def __init__(self, category, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # 始终保留一致的纵向滚动条槽位，避免在无滚动条页与有滚动条页之间切换时
        # 视口宽度变化导致内容区左右跳动。
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        canvas = QWidget()
        canvas.setObjectName("settingsScrollCanvas")
        self.canvas_layout = QVBoxLayout(canvas)
        self.canvas_layout.setContentsMargins(32, 12, 32, 24)
        self.canvas_layout.setSpacing(18)
        self.intro_container = QWidget()
        self.intro_container.setObjectName("settingsIntroColumn")
        self.intro_layout = QVBoxLayout(self.intro_container)
        self.intro_layout.setContentsMargins(0, 0, 0, 0)
        self.intro_layout.setSpacing(6)
        self.canvas_layout.addWidget(self.intro_container, 0, Qt.AlignmentFlag.AlignHCenter)
        self.content = QWidget()
        self.content.setObjectName("settingsContentColumn")
        self.content.setProperty("settingsCategory", category)
        self.content.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.setSpacing(16)
        self.content_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.canvas_layout.addWidget(self.content, 1, Qt.AlignmentFlag.AlignHCenter)
        self.setWidget(canvas)
        # 渐隐挂在 viewport 上（不是 canvas）：滚动移动的是 canvas，挂在它上面
        # 会跟着内容跑。viewport 的子控件不随滚动位移。
        self._edge_fade = ScrollEdgeFade(self.viewport())
        self._edge_fade_geom_size = None
        self._edge_fade_shown = False
        bar = self.verticalScrollBar()
        bar.setEnabled(False)
        bar.setSingleStep(ui_px(24))
        bar.rangeChanged.connect(lambda low, high, b=bar: b.setEnabled(high > low))
        bar.valueChanged.connect(self._sync_edge_fade_visibility)
        bar.rangeChanged.connect(self._sync_edge_fade)
        self._wheel_scroll = _SettingsWheelScroll(self, immediate_first_step=True)
        self._sync_width()
        self._sync_edge_fade()

    def wheelEvent(self, event):
        if not self._wheel_scroll.wheel(event):
            super().wheelEvent(event)

    def _sync_width(self):
        available = self.viewport().width()
        gutter = 14 if available < 460 else (22 if available < 600 else 32)
        self.canvas_layout.setContentsMargins(gutter, 12, gutter, 24)
        column_w = max(1, min(self.CONTENT_MAX_WIDTH, available - gutter * 2))
        self.intro_container.setFixedWidth(column_w)
        self.content.setFixedWidth(column_w)

    def _sync_edge_fade_visibility(self, *_args):
        """只切换底边渐隐显隐状态，不在滚动每帧里重复改几何或 raise_。"""
        bar = self.verticalScrollBar()
        more = bar.maximum() > 0 and bar.value() < bar.maximum()
        if more != self._edge_fade_shown:
            self._edge_fade_shown = more
            self._edge_fade.setVisible(more)
            if more:
                self._edge_fade.raise_()

    def _sync_edge_fade(self, *args):
        """只在"下面还有内容"时露出渐隐；到底或无需滚动时收起。"""
        vp = self.viewport()
        vp_size = (vp.width(), vp.height())
        if vp_size != self._edge_fade_geom_size:
            self._edge_fade_geom_size = vp_size
            height = min(self.EDGE_FADE_HEIGHT, max(0, vp_size[1] // 3))
            self._edge_fade.setGeometry(0, max(0, vp_size[1] - height), vp_size[0], height)
        self._sync_edge_fade_visibility()

    def viewportEvent(self, event):
        result = super().viewportEvent(event)
        if event.type() == QEvent.Type.Resize and hasattr(self, "content"):
            self._sync_width()
            self._sync_edge_fade()
        return result


class SettingRow(QFrame):
    """A labelled form row which stacks before its text becomes cramped."""

    def __init__(self, title, control, description="", parent=None):
        super().__init__(parent)
        self.setObjectName("settingRow")
        self.search_text = f"{title} {description} {control.objectName()}".lower()
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 11, 0, 11)
        self._root.setSpacing(10)
        self._root.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(16)
        self._root.addLayout(self.row)
        self.copy = QWidget()
        self.copy.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        copy = QVBoxLayout(self.copy)
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(3)
        self.title = QLabel(title)
        self.title.setFont(ui_font(14, 400))
        self.title.setWordWrap(True)
        self.title.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        copy.addWidget(self.title)
        if description:
            note = QLabel(description)
            note.setObjectName("settingDescription")
            note.setWordWrap(True)
            note.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            note.setFont(ui_font(12, 400))
            copy.addWidget(note)
        self.copy.setMinimumWidth(0)
        self.row.addWidget(self.copy, 1)
        self.control = control
        control.setAccessibleName(control.accessibleName() or title)
        self.title.setBuddy(control)
        self.row.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._stacked = False
        self._ends_section_key = None
        self._ends_section_val = False

    def _ends_section(self):
        """这一行是否是所在分节里最后一块可见内容。

        分节之间靠 `QFrame#preferenceSection` 的顶线分隔。如果分节的最后一行
        也画底线，两条线之间只隔一段 `content_layout` 间距，看上去就是两条
        挨着的连续线条。所以只有后面还有可见控件时才补行分隔线。
        """
        parent = self.parentWidget()
        if parent is None or parent.objectName() != "preferenceSection":
            return False
        layout = parent.layout()
        if layout is None:
            return False
        start = layout.indexOf(self)
        if start < 0:
            return False
        for index in range(start + 1, layout.count()):
            item = layout.itemAt(index)
            widget = item.widget() if item is not None else None
            if widget is None or widget is self or widget.isHidden():
                continue
            return False
        return True

    def _ends_section_cached(self):
        parent = self.parentWidget()
        if parent is None or parent.objectName() != "preferenceSection":
            return False
        layout = parent.layout()
        if layout is None:
            return False
        key = (
            id(parent),
            getattr(parent, "_section_layout_epoch", 0),
            parent.height(),
            self.y(),
            layout.count(),
        )
        if key == self._ends_section_key:
            return self._ends_section_val
        self._ends_section_key = key
        self._ends_section_val = self._ends_section()
        return self._ends_section_val

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._ends_section_cached():
            return
        # 1 逻辑像素的底线走抗锯齿填充：150% 缩放下和样式表边框一样落在
        # 1.5 个物理像素上，不会变成一条更粗更亮的实线。
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.fillRect(QRectF(0, self.height() - 1, self.width(), 1), QColor(_widget_palette()["soft"]))

    def _sync_stacked(self):
        # 只在剩余文字宽度真正不够放（< 180px）时才上下折行：
        # 42px 开关或 120px 下拉框在中等窗口里完全放得下，不需要提前折成双行。
        ctrl_hint = max(
            self.control.minimumSizeHint().width(),
            self.control.sizeHint().width(),
            self.control.minimumWidth(),
        )
        stacked = self.width() > 0 and self.width() < ctrl_hint + ui_px(180)
        if stacked != self._stacked:
            self._stacked = stacked
            self.row.setDirection(QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight)
            self.row.setSpacing(8 if stacked else 16)
            # 折成竖排时必须把 copy 的 stretch 归零，否则在 AlignTop 的 _root 里
            # copy 会被压成和下方控件（如 42px 开关）一样窄导致文字被截成两三个字。
            self.row.setStretch(0, 0 if stacked else 1)
            self.row.setAlignment(self.control, Qt.AlignmentFlag.AlignLeft if stacked else Qt.AlignmentFlag.AlignVCenter)
            self.copy.updateGeometry()
            self.row.invalidate()
            self._root.invalidate()
            self.updateGeometry()
            parent = self.parentWidget()
            if parent is not None:
                parent.updateGeometry()

    def _bump_parent_epoch(self):
        parent = self.parentWidget()
        if parent is not None:
            parent._section_layout_epoch = getattr(parent, "_section_layout_epoch", 0) + 1
        self._ends_section_key = None

    def showEvent(self, event):
        self._sync_stacked()
        super().showEvent(event)
        self._bump_parent_epoch()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._bump_parent_epoch()

    def resizeEvent(self, event):
        self._sync_stacked()
        super().resizeEvent(event)


class StatusBadge(QFrame):
    """圆点+文字的状态徽标（已启用/待信任/连接失败…）。

    按约定不自绘 paintEvent：圆点是一个走 `style_widget` 模板的小
    QLabel，颜色取主题 token，换主题时跟随整批重样式；文字用默认
    调色板色，浅深两档都读得清。
    """

    TONES = {"positive": "positive", "warning": "warning", "danger": "danger", "muted": "faint"}

    def __init__(self, text="", tone="muted", parent=None):
        super().__init__(parent)
        set_ui_height(self, 20)
        box = QHBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(ui_px(6))
        self.dot = QLabel()
        dot_sz = ui_px(6)
        self.dot.setFixedSize(dot_sz, dot_sz)
        dot_sp = self.dot.sizePolicy()
        dot_sp.setRetainSizeWhenHidden(True)
        self.dot.setSizePolicy(dot_sp)
        box.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.label = centered_label()
        self.label.setFont(ui_font(12, 400))
        box.addWidget(self.label, 0)
        self._text = ""
        self.set_state(text, tone)

    def set_state(self, text, tone):
        self._text = str(text)
        self.label.setText(self._text)
        show_dot = tone != "muted"
        self.dot.setVisible(show_dot)
        if show_dot:
            rad = ui_px(6) // 2
            theme.style_widget(
                self.dot,
                f"background:@" + self.TONES.get(tone, "faint") + f"; border-radius:{rad}px; border:none;",
            )
        theme.style_widget(
            self.label,
            f"font-size:12px; font-weight:400; color:{'@text' if show_dot else '@muted'};",
        )

    def text(self):
        return self._text


class SettingsSwitch(QCheckBox):
    """Keep the native checkbox keyboard/accessibility contract with a switch face."""

    @classmethod
    def switch_geometry(cls):
        """Shared track and knob geometry (in scaled pixels) for switch variants."""
        track = QRectF(ui_px(2), ui_px(4), ui_px(38), ui_px(18))
        track_r = ui_px(9)
        knob_y = ui_px(13)
        knob_r = 6.2 * ui_scale()
        return track, track_r, knob_y, knob_r, ui_px(11), ui_px(31), ui_px(21)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(ui_px(42), ui_px(26))
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def refresh_typography(self):
        self.setFixedSize(ui_px(42), ui_px(26))
        self.update()

    def hitButton(self, point):
        return self.rect().contains(point)

    def paintEvent(self, event):
        p = _widget_palette()
        checked = self.isChecked()
        enabled = self.isEnabled()
        hovered = self.underMouse() and enabled
        track_rect, track_r, knob_y, knob_r, off_x, on_x, _mid_x = self.switch_geometry()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            if checked:
                track = QColor(theme.token_color("switch_on"))
                if hovered:
                    track = track.lighter(108)
            else:
                track = QColor(p["border_strong"] if hovered else p["border"])
            if not enabled:
                track.setAlphaF(0.45)
            painter.setBrush(track)
            painter.drawRoundedRect(track_rect, track_r, track_r)
            knob = QColor(
                p["checked_ink"] if checked
                else p["text"] if QColor(p["page"]).lightness() < 128
                else "#ffffff"
            )
            if not enabled:
                knob.setAlphaF(0.75)
            painter.setBrush(knob)
            painter.drawEllipse(QPointF(on_x if checked else off_x, knob_y), knob_r, knob_r)


class SegmentedChoice(QFrame):
    """水平分段胶囊选择器（对标成熟 Agent 的二/三态切换条）。"""

    currentIndexChanged = Signal(int)

    def __init__(self, choices=(), value=None, *, parent=None):
        super().__init__(parent)
        self.setObjectName("settingsSegmented")
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        set_ui_height(self, 34)
        self._items: list[tuple[str, object]] = []
        self._buttons: list[QPushButton] = []
        self._current = -1
        self._box = QHBoxLayout(self)
        self._box.setContentsMargins(ui_px(3), ui_px(3), ui_px(3), ui_px(3))
        self._box.setSpacing(ui_px(2))
        for title, data in choices:
            self.addItem(title, data)
        if value is not None:
            idx = self.findData(value)
            if idx >= 0:
                self.setCurrentIndex(idx)

    def addItem(self, title: str, data=None):
        index = len(self._items)
        self._items.append((title, data))
        btn = QPushButton(title, self)
        btn.setObjectName("settingsSegmentOption")
        btn.setCheckable(True)
        btn.setAutoDefault(False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFont(ui_font(12, 400))
        btn.setProperty("preserveTypography", True)
        set_ui_height(btn, 26)
        btn.clicked.connect(lambda _checked=False, idx=index: self.setCurrentIndex(idx))
        self._buttons.append(btn)
        self._box.addWidget(btn)
        if self._current < 0:
            self._apply_selection(0, emit=False)

    def count(self) -> int:
        return len(self._items)

    def findData(self, value) -> int:
        for idx, (_title, data) in enumerate(self._items):
            if data == value:
                return idx
        return -1

    def currentIndex(self) -> int:
        return self._current

    def currentData(self):
        if 0 <= self._current < len(self._items):
            return self._items[self._current][1]
        return None

    def setCurrentIndex(self, index: int):
        if not 0 <= index < len(self._items):
            return
        self._apply_selection(index, emit=(index != self._current))

    def refresh_typography(self):
        self._box.setContentsMargins(ui_px(3), ui_px(3), ui_px(3), ui_px(3))
        self._box.setSpacing(ui_px(2))
        self._apply_selection(self._current, emit=False)

    def _apply_selection(self, index: int, *, emit: bool):
        self._current = index
        pad_x = ui_px(12)
        pad_b = ui_px(2)
        radius = ui_px(7)
        for idx, btn in enumerate(self._buttons):
            active = idx == index
            btn.setChecked(active)
            theme.style_widget(
                btn,
                "QPushButton { background:transparent; border:1px solid transparent;"
                f" border-radius:{radius}px; padding:0 {pad_x}px {pad_b}px {pad_x}px; font-size:12px; color:{'@ink' if active else '@muted'}; }}"
                "QPushButton:hover { color:@ink; }",
            )
            btn.update()
        if emit:
            self.currentIndexChanged.emit(index)

    def paintEvent(self, event):
        p = _widget_palette()
        with QPainter(self) as painter:
            theme.paint_surface(painter, self.rect(), ui_px(9), fill=p["wash"], border=p["line"])


class _ThemeMiniSwatch(QWidget):
    """迷你浅/深/跟随系统主题窗口预览微缩图。"""

    def __init__(self, mode: str, parent=None):
        super().__init__(parent)
        self._mode = mode
        self.setFixedSize(ui_px(32), ui_px(22))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        from PySide6.QtGui import QPainterPath
        r = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        accent = QColor(theme.token_color("accent"))
        if self._mode == "system":
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                clip = QPainterPath()
                clip.addRoundedRect(r, 5, 5)
                painter.save()
                painter.setClipPath(clip)
                half = self.width() / 2.0
                painter.fillRect(QRectF(0, 0, half, self.height()), QColor("#feffff"))
                painter.fillRect(QRectF(half, 0, self.width() - half, self.height()), QColor("#070708"))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#f1f1f4"))
                painter.drawRoundedRect(QRectF(2.5, 2.5, self.width() * 0.28, self.height() - 5.0), 3, 3)
                painter.setBrush(accent)
                painter.drawEllipse(QPointF(self.width() * 0.50, 7.0), 2.2, 2.2)
                painter.setBrush(QColor("#d8d8de"))
                painter.drawRoundedRect(QRectF(self.width() * 0.36, 11.5, half - self.width() * 0.36, 2.2), 1.0, 1.0)
                painter.setBrush(QColor("#252832"))
                painter.drawRoundedRect(QRectF(half, 11.5, self.width() * 0.36, 2.2), 1.0, 1.0)
                painter.restore()
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QColor("#808088"))
                painter.drawRoundedRect(r, 5, 5)
            return

        is_dark = self._mode == "dark"
        bg = QColor("#070708" if is_dark else "#feffff")
        side = QColor("#111216" if is_dark else "#f4f4f6")
        border = QColor("#23252d" if is_dark else "#d6d6da")
        line = QColor("#252832" if is_dark else "#e6e6ea")
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(bg)
            painter.setPen(border)
            painter.drawRoundedRect(r, 5, 5)
            side_r = QRectF(2.5, 2.5, self.width() * 0.30, self.height() - 5.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(side)
            painter.drawRoundedRect(side_r, 3, 3)
            painter.setBrush(accent)
            painter.drawEllipse(QPointF(self.width() * 0.50, 7.0), 2.2, 2.2)
            painter.setBrush(line)
            painter.drawRoundedRect(QRectF(self.width() * 0.42, 11.5, self.width() * 0.46, 2.4), 1.2, 1.2)
            painter.drawRoundedRect(QRectF(self.width() * 0.42, 15.8, self.width() * 0.34, 2.2), 1.1, 1.1)


class _OptionCardButton(QPushButton):
    """可视化单选卡片按钮（主题卡片 / 工作模式卡片）。"""

    def __init__(self, title: str, subtitle: str, *, swatch: str = "", icon_name: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("settingsModeCard")
        self.setCheckable(True)
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(4)
        self._card_layout = layout

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        if swatch:
            self._swatch_widget = _ThemeMiniSwatch(swatch, self)
            top.addWidget(self._swatch_widget, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            self._swatch_widget = None
        if not swatch and icon_name:
            from codepulse.desktop.workspace.desktop_workspace import icon as ws_icon
            icon_lbl = QLabel(self)
            icon_lbl.setFixedSize(ui_px(18), ui_px(18))
            icon_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            icon_lbl.setPixmap(ws_icon(icon_name, theme.token("muted"), 1.5, size=18).pixmap(ui_px(18), ui_px(18)))
            self._icon_name = icon_name
            self._icon_lbl = icon_lbl
            top.addWidget(icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            self._icon_name = ""
            self._icon_lbl = None

        self.title_lbl = QLabel(title, self)
        self.title_lbl.setObjectName("settingsSectionLabel")
        self.title_lbl.setFont(ui_font(13, 500))
        self.title_lbl.setProperty("settingsWeight", 500)
        self.title_lbl.setProperty("preserveTypography", True)
        self.title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        theme.style_widget(self.title_lbl, "font-size:13px; font-weight:500; color:@ink; background:transparent;")
        top.addWidget(self.title_lbl, 1, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(top)

        self.desc_lbl = QLabel(subtitle, self)
        self.desc_lbl.setWordWrap(True)
        self.desc_lbl.setFont(ui_font(12, 400))
        self.desc_lbl.setProperty("preserveTypography", True)
        self.desc_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        theme.style_widget(self.desc_lbl, "font-size:12px; font-weight:400; color:@muted; background:transparent;")
        layout.addWidget(self.desc_lbl)
        self.setMinimumWidth(0)

    def set_compact(self, compact: bool):
        pad_x = 8 if compact else 12
        pad_y = 8 if compact else 10
        self._card_layout.setContentsMargins(pad_x, pad_y, pad_x, pad_y)
        self.desc_lbl.setVisible(not compact)
        if self._swatch_widget is not None:
            self._swatch_widget.setVisible(not compact)

    def paintEvent(self, event):
        p = _widget_palette()
        checked = self.isChecked()
        hovered = self.underMouse()
        fill = p["accent_soft"] if checked else (p["hover"] if hovered else p["card"])
        border = p["accent"] if checked else (p["line_strong"] if hovered else p["line"])
        with QPainter(self) as painter:
            theme.paint_surface(painter, self.rect(), ui_px(12), fill=fill, border=border)
            if checked:
                # 右上角微妙的勾选高亮小圆点，一眼识别当前激活项。
                dot_c = QColor(p["accent"])
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(dot_c)
                painter.drawEllipse(QPointF(self.width() - ui_px(14), ui_px(14)), 3.2, 3.2)


class ModeCardGroup(QFrame):
    """并排视觉卡片单选组（支持 .currentData / .setCurrentIndex 等标准接口）。"""

    currentIndexChanged = Signal(int)

    def __init__(self, items=(), value=None, *, parent=None):
        """items: iterable of dict/tuple `(title, value, subtitle[, swatch[, icon_name]])`."""
        super().__init__(parent)
        self.setObjectName("settingsModeCards")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._items: list[object] = []
        self._cards: list[_OptionCardButton] = []
        self._current = -1
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 2, 0, 2)
        self._row.setSpacing(10)
        for spec in items:
            title, val, subtitle = spec[0], spec[1], spec[2]
            swatch = spec[3] if len(spec) > 3 else ""
            icon_name = spec[4] if len(spec) > 4 else ""
            self.addCard(title, val, subtitle, swatch=swatch, icon_name=icon_name)
        if value is None:
            if self._items:
                self._apply(0, emit=False)
        else:
            self._apply(self.findData(value), emit=False)

    def addCard(self, title: str, value, subtitle: str, *, swatch: str = "", icon_name: str = ""):
        index = len(self._items)
        self._items.append(value)
        card = _OptionCardButton(title, subtitle, swatch=swatch, icon_name=icon_name, parent=self)
        card.clicked.connect(lambda _checked=False, idx=index: self.setCurrentIndex(idx))
        self._cards.append(card)
        self._row.addWidget(card, 1)

    def findData(self, value) -> int:
        for idx, data in enumerate(self._items):
            if data == value:
                return idx
        return -1

    def currentIndex(self) -> int:
        return self._current

    def currentData(self):
        if 0 <= self._current < len(self._items):
            return self._items[self._current]
        return None

    def setCurrentIndex(self, index: int):
        if index == -1:
            self._apply(-1, emit=(self._current != -1))
            return
        if not 0 <= index < len(self._items):
            return
        self._apply(index, emit=(index != self._current))

    def _apply(self, index: int, *, emit: bool):
        self._current = index
        for idx, card in enumerate(self._cards):
            card.setChecked(idx == index)
            card.update()
        if emit:
            self.currentIndexChanged.emit(index)

    def resizeEvent(self, event):
        compact = self.width() > 0 and self.width() < ui_px(380)
        for card in self._cards:
            card.set_compact(compact)
        super().resizeEvent(event)
