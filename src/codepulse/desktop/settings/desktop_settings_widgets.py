"""Native controls for the settings workspace."""
import time
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QLabel, QBoxLayout, QVBoxLayout, QScrollArea, QSizePolicy, QWidget,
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


# 精简后的界面字号档位：去掉过小的 12px 与过大的 19–24px，一屏展示无需滚动条。
FONT_SIZE_CHOICES = tuple(range(CHAT_FONT_BOUNDS[0], CHAT_FONT_BOUNDS[1] + 1))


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
