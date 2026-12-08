"""Native controls for the settings workspace."""
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter
from PySide6.QtWidgets import QCheckBox, QFrame, QHBoxLayout, QLabel, QBoxLayout, QVBoxLayout, QScrollArea, QSizePolicy, QWidget
from codepulse.desktop.settings.desktop_settings_style import palette
from codepulse.desktop.theme.desktop_ui import draw_text_centred, ui_font
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, draw_chevron
from codepulse.desktop.theme.desktop_typography import ui_px, set_ui_height
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.font_catalog import CHAT_FONT_BOUNDS
from codepulse.glass.surface import centered_label


# 精简后的界面字号档位：去掉过小的 12px 与过大的 19–24px，一屏展示无需滚动条。
FONT_SIZE_CHOICES = tuple(range(CHAT_FONT_BOUNDS[0], CHAT_FONT_BOUNDS[1] + 1))


class FontSizeChoice(AnimatedComboBox):
    """Application font size, keeping the existing saved preference compatible."""

    def __init__(self, value=14, parent=None):
        super().__init__(parent)
        for size in FONT_SIZE_CHOICES:
            self.addItem(str(size), size)
        self.setValue(value)
        self.refresh_typography()
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def refresh_typography(self):
        # Scale both axes and the painted contents from the same design sizes.
        # A growing height with a fixed width distorts the field and clips “px”.
        self.setFixedWidth(ui_px(126))
        set_ui_height(self, 36)
        height = ui_px(36)
        # Qt reapplies stylesheet geometry after parent styles change. Declare
        # the same bounds here so native combo padding cannot shrink this field.
        theme.style_widget(self, "QComboBox { background:transparent; border:0; padding:0;"
                           f" min-height:{height}px; max-height:{height}px; }}")
        self.updateGeometry()
        self.update()

    def value(self):
        return self.currentData()

    def setValue(self, value):
        index = self.findData(value)
        if index < 0:
            try:
                target = int(value)
            except (TypeError, ValueError):
                target = FONT_SIZE_CHOICES[0]
            nearest = min(FONT_SIZE_CHOICES, key=lambda size: (abs(size - target), size))
            index = max(0, self.findData(nearest))
        self.setCurrentIndex(index)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('hover'))
            field = QRectF(0, 0, ui_px(72), self.height())
            painter.drawRoundedRect(field, ui_px(10), ui_px(10))
            painter.setFont(ui_font(14))
            painter.setPen(theme.token_color('ink'))
            draw_text_centred(painter, field, self.currentText(),
                              Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
            painter.setPen(theme.token_color('muted'))
            draw_text_centred(painter, QRectF(ui_px(80), 0, ui_px(24), self.height()), 'px')
            draw_chevron(painter, QPointF(ui_px(118), self.height()/2), size=3, angle=self.chevron.angle)
            if self.hasFocus():
                theme.paint_outline(painter, field, ui_px(10), 'focus')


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
        self.hide()

    def paintEvent(self, event):
        color = QColor(palette()["page"])
        clear = QColor(color)
        clear.setAlpha(0)
        soft = QColor(color)
        soft.setAlpha(110)
        gradient = QLinearGradient(0, 0, 0, max(1, self.height()))
        # 前 3/5 只轻轻压一点，最后一段才压满：渐变全长 34px，若全程线性，
        # 上面那截已经把整行文字染灰了一层。
        gradient.setColorAt(0.0, clear)
        gradient.setColorAt(0.6, soft)
        gradient.setColorAt(1.0, color)
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), gradient)


class CenteredSettingsPage(QScrollArea):
    """Default settings template: a page intro and a centered, bounded form.

    All categories, including future additions, share this width rule.
    """

    CONTENT_MAX_WIDTH = 640
    EDGE_FADE_HEIGHT = 34

    def __init__(self, category, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # 始终保留一致的纵向滚动条槽位，避免在无滚动条页（如「个人资料」「模型」）
        # 与有滚动条页（如「通用设置」「工具」）之间切换时视口宽度变化导致内容区左右跳动。
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        canvas = QWidget()
        canvas.setObjectName("settingsScrollCanvas")
        self.canvas_layout = QVBoxLayout(canvas)
        self.canvas_layout.setContentsMargins(40, 28, 40, 32)
        self.canvas_layout.setSpacing(28)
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
        self.content_layout.setSpacing(20)
        self.canvas_layout.addWidget(self.content, 1, Qt.AlignmentFlag.AlignHCenter)
        self.setWidget(canvas)
        # 渐隐挂在 viewport 上（不是 canvas）：滚动移动的是 canvas，挂在它上面
        # 会跟着内容跑。viewport 的子控件不随滚动位移。
        self._edge_fade = ScrollEdgeFade(self.viewport())
        bar = self.verticalScrollBar()
        bar.setEnabled(False)
        bar.rangeChanged.connect(lambda low, high, b=bar: b.setEnabled(high > low))
        bar.valueChanged.connect(self._sync_edge_fade)
        bar.rangeChanged.connect(self._sync_edge_fade)
        from codepulse.desktop.chat.desktop_chat_scroll import SmoothWheelScroll
        self._wheel_scroll = SmoothWheelScroll(self, immediate_first_step=True)
        self._sync_width()
        self._sync_edge_fade()

    def wheelEvent(self, event):
        if not self._wheel_scroll.wheel(event):
            super().wheelEvent(event)

    def _sync_width(self):
        available = self.viewport().width()
        gutter = 20 if available < 560 else 40
        self.canvas_layout.setContentsMargins(gutter, 28, gutter, 32)
        column_w = max(1, min(self.CONTENT_MAX_WIDTH, available - gutter * 2))
        self.intro_container.setFixedWidth(column_w)
        self.content.setFixedWidth(column_w)

    def _sync_edge_fade(self, *args):
        """只在"下面还有内容"时露出渐隐；到底或无需滚动时收起。"""
        bar = self.verticalScrollBar()
        more = bar.maximum() > 0 and bar.value() < bar.maximum()
        height = min(self.EDGE_FADE_HEIGHT, max(0, self.viewport().height() // 3))
        self._edge_fade.setGeometry(0, max(0, self.viewport().height() - height),
                                    self.viewport().width(), height)
        self._edge_fade.setVisible(more)
        if more:
            self._edge_fade.raise_()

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
        self._root.setContentsMargins(0, 14, 0, 14)
        self._root.setSpacing(10)
        self.row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(16)
        self._root.addLayout(self.row)
        self.copy = QWidget()
        copy = QVBoxLayout(self.copy)
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(5)
        self.title = QLabel(title)
        self.title.setFont(ui_font(14, 400))
        self.title.setWordWrap(True)
        copy.addWidget(self.title)
        if description:
            note = QLabel(description)
            note.setObjectName("settingDescription")
            note.setWordWrap(True)
            note.setFont(ui_font(13, 400))
            copy.addWidget(note)
        self.copy.setMinimumWidth(0)
        self.row.addWidget(self.copy, 1)
        self.control = control
        control.setAccessibleName(control.accessibleName() or title)
        self.title.setBuddy(control)
        self.row.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._stacked = False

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

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._ends_section():
            return
        # 1 逻辑像素的底线走抗锯齿填充：150% 缩放下和样式表边框一样落在
        # 1.5 个物理像素上，不会变成一条更粗更亮的实线。
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.fillRect(QRectF(0, self.height() - 1, self.width(), 1), QColor(palette()["soft"]))

    def _sync_stacked(self):
        stacked = self.width() < max(510, self.control.minimumSizeHint().width() + 270)
        if stacked != self._stacked:
            self._stacked = stacked
            self.row.setDirection(QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight)
            self.row.setSpacing(10 if stacked else 16)
            self.row.setAlignment(self.control, Qt.AlignmentFlag.AlignLeft if stacked else Qt.AlignmentFlag.AlignVCenter)
            self.updateGeometry()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_stacked()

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
        box.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.label = centered_label()
        self.label.setFont(ui_font(12, 400))
        box.addWidget(self.label, 0)
        self._text = ""
        self.set_state(text, tone)

    def set_state(self, text, tone):
        self._text = str(text)
        self.label.setText(self._text)
        rad = ui_px(6) // 2
        theme.style_widget(
            self.dot,
            f"background:@" + self.TONES.get(tone, "faint") + f"; border-radius:{rad}px; border:none;",
        )

    def text(self):
        return self._text


class SettingsSwitch(QCheckBox):
    """Keep the native checkbox keyboard/accessibility contract with a switch face."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(42, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def hitButton(self, point):
        return self.rect().contains(point)

    def paintEvent(self, event):
        p = palette()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            fill = p["checked"] if self.isChecked() else p["border"]
            if not self.isEnabled():
                fill = p["soft"]
            painter.setBrush(QColor(fill))
            painter.drawRoundedRect(QRectF(1, 3, 40, 20), 10, 10)
            painter.setBrush(QColor(
                p["checked_ink"] if self.isChecked()
                else p["text"] if QColor(p["page"]).lightness() < 128
                else "#ffffff"
            ))
            painter.drawEllipse(QPointF(31 if self.isChecked() else 11, 13), 7, 7)
