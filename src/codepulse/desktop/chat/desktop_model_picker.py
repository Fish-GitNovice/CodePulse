"""One composer entry for model selection and real reasoning effort."""
from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, QStringListModel, Qt, Signal
from PySide6.QtGui import QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (QAbstractItemView, QListView, QPushButton, QScrollArea,
                               QSizePolicy, QStyledItemDelegate, QStyle, QVBoxLayout, QWidget)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_model_icons import model_icon_name
from codepulse.provider_catalog import model_selector_labels
from codepulse.desktop.theme.desktop_typography import ui_px, set_ui_height
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, POPUP_ROW_HEIGHT
from codepulse.desktop.theme.desktop_ui import draw_chevron, draw_text_centred, elide, ui_font
from codepulse.glass.controls import (
    FLAT_SELECTOR_ARROW, FLAT_SELECTOR_PAD, FLAT_SELECTOR_SLACK,
    GlassPopup, GlassSelector,
)
from codepulse.glass.surface import permission_icon


def _choice_fill(checked):
    color = theme.token_color('selected' if checked else 'hover')
    if checked and theme.animation_enabled():
        color.setAlpha(180)
    return color


class ModelReasoningSelector(GlassSelector):
    """Retain the model selector's data contract, with one trailing effort label."""
    activated = Signal(int)

    # 模型名前的品牌标识。尺寸取 16（和收起态那枚图标一样），换档时不会「长大」。
    LOGO = 16
    LOGO_GAP = 6
    # 留给模型名的净宽小于这个数就收起品牌标识，只保证名字可读。
    MIN_TEXT = 40

    def __init__(self):
        super().__init__("选择模型")
        self.reasoning_selector = None
        self.setObjectName("modelReasoningPicker")
        self.setToolTip("选择模型与推理等级")

    def bind_reasoning(self, selector):
        self.reasoning_selector = selector
        selector.currentIndexChanged.connect(self.refresh_summary)
        self.refresh_summary()

    def add_provider(self, provider, *, data=None):
        short, title = model_selector_labels(getattr(provider, 'provider', ''), provider.model,
                                             getattr(provider, 'model_label', ''))
        # Selection still uses the connection identity; API calls use ProviderConfig.model.
        self.addItem(title, provider.name if data is None else data, description=provider.model,
                     icon=model_icon_name(provider.model), short=short)

    def level_text(self):
        selector = self.reasoning_selector
        if selector is None:
            return ""
        if not selector.isEnabled():
            return 'Off' if selector.text() == 'Off' else ''
        return selector.text() or "Default"

    def refresh_summary(self, *_args):
        raw = self.items[self._current][2] if self._current >= 0 else ''
        self.setAccessibleName(f"模型：{self.full_title()}，推理等级：{self.level_text() or 'Not supported'}"
                               + (f'，模型 ID：{raw}' if raw else ''))
        self._update_selection_tip()
        self.updateGeometry()
        self.update()

    def _selection_summary(self):
        level = self.level_text()
        title = self.full_title()
        return f"{title} · {level}" if level else title

    def full_title(self):
        return self.items[self._current][0] if self._current >= 0 else self.text()

    def _update_selection_tip(self):
        super()._update_selection_tip()
        if self._current >= 0:
            self.setToolTip(f'{self.hover_tip}：{self._selection_summary()}')

    def expanded_size_hint(self):
        metrics = QFontMetrics(ui_font(14, 500))
        suffix = metrics.horizontalAdvance(self.level_text()) + 6 if self.level_text() else 0
        return QSize(min(360, max(85, metrics.horizontalAdvance(self.text()) + suffix
                                 + self.LOGO + self.LOGO_GAP
                                 + FLAT_SELECTOR_PAD * 2 + FLAT_SELECTOR_ARROW
                                 + FLAT_SELECTOR_SLACK)), 32)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            hover = self.hover_is_visible()
            if hover or self.paints_keyboard_focus() or self.popup is not None:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("composer_hover"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 15, 15)
            if self.compact:
                painter.drawPixmap((self.width() - 18) // 2, (self.height() - 18) // 2,
                                   permission_icon(self._icon or model_icon_name(self.text()),
                                                   theme.token("ink_soft" if self.isEnabled() else "faint"),
                                                   18, dpr=self.devicePixelRatioF()))
                return
            font = ui_font(14, 500)
            painter.setFont(font)
            metrics = QFontMetrics(font)
            suffix = self.level_text()
            suffix_width = metrics.horizontalAdvance(suffix) if suffix else 0
            # 模型名和推理等级是一组内容：左右留白一致，箭头单独占右侧。
            # 旧版把模型名钉在 x=6、右侧留 32，短名字看起来整体偏左。
            # 品牌标识固定贴左边距，文字整组右移 LOGO+间距——和收起态那枚图标
            # 是同一个位置关系，展开/收起不会左右跳。
            logo_space = self.LOGO + self.LOGO_GAP
            # 挤到极限宽度时先把品牌标识让出去：85px 里「qw…」比一枚看不清的
            # 图标有用（模型名才是用户要读的东西）。
            if self.width() - FLAT_SELECTOR_PAD * 2 - FLAT_SELECTOR_ARROW - logo_space < self.MIN_TEXT:
                logo_space = 0
            text_width = max(1, self.width() - FLAT_SELECTOR_PAD * 2 - FLAT_SELECTOR_ARROW - logo_space)
            # Preserve an identifiable model name when the pane is narrow.
            # The selected effort remains available in the popup and accessibility label.
            if suffix and text_width-suffix_width-6 < min(64, metrics.horizontalAdvance(self.text())):
                suffix, suffix_width = '', 0
            model_width = max(1, text_width - suffix_width - (6 if suffix else 0))
            model = elide(self.text(), font, model_width)
            left = FLAT_SELECTOR_PAD + logo_space
            if logo_space:
                painter.drawPixmap(FLAT_SELECTOR_PAD, (self.height() - self.LOGO) // 2,
                                   permission_icon(self._icon or model_icon_name(self.text()),
                                                   theme.token("ink_soft" if self.isEnabled() else "faint"),
                                                   self.LOGO, dpr=self.devicePixelRatioF()))
            painter.setPen(theme.token_color("ink_soft" if self.isEnabled() else "faint"))
            draw_text_centred(painter, QRectF(left, 0, model_width, self.height()), model)
            if suffix:
                suffix_left = left + metrics.horizontalAdvance(model) + 6
                painter.setPen(theme.token_color("faint"))
                draw_text_centred(painter, QRectF(suffix_left, 0, suffix_width + 1, self.height()), suffix)
            draw_chevron(painter, QPointF(self.width() - FLAT_SELECTOR_PAD - 5, self.height()/2),
                         size=3.2, color=theme.token_color("faint"), direction="down",
                         angle=self.arrowAngle)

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
        """Keep every page in the same menu anchored to the combined entry."""
        origin = self.mapToGlobal(QPoint(0, 0))
        bounds = self.screen().availableGeometry()
        # 卡面对齐入口右缘、卡面缝隙 6px：坐标都按窗口矩形算，先把弹窗自带的
        # POPUP_MARGIN 透明投影环补偿掉，卡面才不会随环宽漂移。
        x = max(bounds.left()+4, min(origin.x()+self.width()-self.popup.width()+POPUP_MARGIN,
                                     bounds.right()-self.popup.width()-4))
        y = origin.y()-self.popup.height()-6+POPUP_MARGIN
        if y < bounds.top()+4:
            y = origin.y()+self.height()+6-POPUP_MARGIN
        self.popup.move(x, max(bounds.top()+4, min(y, bounds.bottom()-self.popup.height()-4)))


class ModelSettingsRow(QPushButton):
    HEIGHT = 32

    def __init__(self, popup, title, value, selector):
        super().__init__(title, popup)
        self.popup, self.value, self.selector = popup, value, selector
        set_ui_height(self, self.HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(f"{title}：{value}")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.clicked.connect(lambda: popup.open_choices(self))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 12, 12)
            font = ui_font(14, 400)
            painter.setFont(font)
            painter.setPen(theme.token_color("ink" if self.isEnabled() else "faint"))
            draw_text_centred(painter, QRectF(12, 0, ui_px(83), self.height()), self.text())
            painter.setPen(theme.token_color("muted" if self.isEnabled() else "faint"))
            value_width = max(1, self.width()-ui_px(122))
            draw_text_centred(painter, QRectF(ui_px(96), 0, value_width, self.height()),
                              elide(self.value, font, value_width),
                              Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
            draw_chevron(painter, QPointF(self.width()-13, self.height()/2), size=3,
                         color=theme.token_color("muted"), direction="right")

    def keyPressEvent(self, event):
        self.popup.keyPressEvent(event)


class ModelSettingsPopup(GlassPopup):
    corner_radius = 12

    def __init__(self, selector):
        super().__init__(selector)
        self.selector = selector
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.choice_page = None
        self.active_row = None
        self.setFixedWidth(ui_px(280))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+5, POPUP_MARGIN+5, POPUP_MARGIN+5, POPUP_MARGIN+5)
        layout.setSpacing(0)
        self.main_page = QWidget(self)
        main_layout = QVBoxLayout(self.main_page)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        layout.addWidget(self.main_page)
        effort = selector.reasoning_selector
        title = selector.items[selector.currentIndex()][0] if selector.currentIndex() >= 0 else selector.text()
        self.rows = [ModelSettingsRow(self, "模型", title, selector),
                     ModelSettingsRow(self, "推理等级", selector.level_text() or "Not supported", effort)]
        self.rows[1].setEnabled(effort is not None and effort.isEnabled() and effort.count() > 0)
        for row in self.rows:
            main_layout.addWidget(row)
        self.setFixedHeight(2*(POPUP_MARGIN+5) + ui_px(ModelSettingsRow.HEIGHT)*len(self.rows))

    def showEvent(self, event):
        super().showEvent(event)
        self.setFocus(Qt.FocusReason.PopupFocusReason)

    def open_choices(self, row):
        if not self.isVisible() or not row.isEnabled() or not self.selector.isEnabled():
            return
        if self.choice_page is not None:
            return
        self.active_row = row
        self.main_page.hide()
        # 品牌标识只属于模型清单：推理等级（Low/High/Max）不是模型，套上去
        # 只会落回 `generic` 那枚芯片图，用户报过「这里不用加上图案」。
        self.choice_page = CompactModelChoices(self, row.selector,
                                               show_logo=row.selector is self.selector)
        self.layout().addWidget(self.choice_page)
        self.setFixedHeight(2*(POPUP_MARGIN+5) + self.choice_page.sizeHint().height())
        self.layout().activate()
        self.selector.position_popup()
        self.choice_page.show()
        self.choice_page.focus_current()

    def show_main_page(self):
        if self.choice_page is None:
            return
        page, self.choice_page = self.choice_page, None
        self.layout().removeWidget(page)
        page.hide()
        page.deleteLater()
        self.main_page.show()
        self.setFixedHeight(2*(POPUP_MARGIN+5) + ui_px(ModelSettingsRow.HEIGHT)*len(self.rows))
        self.layout().activate()
        self.selector.position_popup()
        self.active_row.setFocus(Qt.FocusReason.PopupFocusReason)

    def keyPressEvent(self, event):
        if self.choice_page is not None:
            self.choice_page.keyPressEvent(event)
            return
        key = event.key()
        rows = [row for row in self.rows if row.isEnabled()]
        current = next((i for i, row in enumerate(rows) if row.hasFocus()), 0)
        if key == Qt.Key.Key_Escape:
            self.close()
            self.selector.setFocus()
        elif key in {Qt.Key.Key_Down, Qt.Key.Key_Up}:
            rows[(current+(1 if key == Qt.Key.Key_Down else -1)) % len(rows)].setFocus()
        elif key in {Qt.Key.Key_Right, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.open_choices(rows[current])
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    def closeEvent(self, event):
        if self.selector.popup is self:
            self.selector.popup = None
            self.selector._set_popup_open(False)
            self.selector.update()
        super().closeEvent(event)


class CompactModelChoiceRow(QPushButton):
    # 模型名前的品牌标识。比胶囊上那枚大 2px：列表是逐行比对的地方，logo
    # 要一眼能分出「哪几行是同一家」，缩到胶囊尺寸反而要凑近才认得出。
    LOGO = 18
    LOGO_GAP = 8

    def __init__(self, popup, index, title, checked, show_logo=True):
        super().__init__(title, popup)
        self.popup, self.index, self.checked = popup, index, checked
        self.show_logo = show_logo
        self.icon_name = model_icon_name(title)
        if show_logo:
            item = popup.selector.items[index]
            self.icon_name = item[3] or self.icon_name
        # 行宽只能由弹层决定，不能由模型名长度决定：QPushButton 的 sizeHint 跟着
        # 文本走，一个 `anthropic/claude-…-20241022` 就能把滚动内容撑得比弹层还宽，
        # 于是 elide 按撑宽后的宽度算、永远不生效，末行直接被窗口硬切掉。
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.label_font = ui_font(14, 500 if checked else 400, tracking=0)
        set_ui_height(self, POPUP_ROW_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.clicked.connect(lambda: popup.choose(index))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.checked or self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(_choice_fill(self.checked))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 15, 15)
            font = self.label_font
            painter.setFont(font)
            # logo 占掉左侧一段，文字整体右移同样宽度；右侧 42 是勾选标记的地盘。
            logo_space = self.LOGO + self.LOGO_GAP if self.show_logo else 0
            text_left = 10 + logo_space
            text_width = max(1, self.width() - text_left - 42)
            if logo_space:
                painter.drawPixmap(10, (self.height()-self.LOGO)//2,
                                   permission_icon(self.icon_name, theme.token("ink"),
                                                   self.LOGO, dpr=self.devicePixelRatioF()))
            painter.setPen(theme.token_color("ink"))
            draw_text_centred(painter, QRectF(text_left, 0, text_width, self.height()),
                              elide(self.text(), font, text_width))
            if self.checked:
                pen = QPen(theme.token_color("ink_soft"), 1.4)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                x, y = self.width()-19, self.height()/2
                painter.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
                painter.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.popup.choose(self.index)
        else:
            self.popup.keyPressEvent(event)


class _ModelChoiceDelegate(QStyledItemDelegate):
    LOGO = CompactModelChoiceRow.LOGO
    LOGO_GAP = CompactModelChoiceRow.LOGO_GAP

    def __init__(self, choices, parent):
        super().__init__(parent)
        self.choices = choices
        self.show_logo = getattr(choices, "show_logo", True)
        self.refresh_typography()

    def refresh_typography(self):
        self.fonts = [ui_font(14, 400), ui_font(14, 500)]

    def icon_for(self, index):
        """与按钮行同一套解析，列表长短两张皮不该有两种品牌标识。"""
        items = getattr(self.choices.selector, 'items', [])
        if 0 <= index.row() < len(items) and items[index.row()][3]:
            return items[index.row()][3]
        return model_icon_name(str(index.data() or ''))

    def sizeHint(self, option, index):
        return QSize(100, ui_px(POPUP_ROW_HEIGHT))

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = theme.inside_stroke_rect(painter, QRectF(option.rect), 2.0)
        checked = index.row() == self.choices.selector.currentIndex()
        if checked or option.state & (QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_Selected):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_choice_fill(checked))
            painter.drawRoundedRect(rect, 15, 15)
        font = self.fonts[checked]
        painter.setFont(font)
        logo_space = self.LOGO + self.LOGO_GAP if self.show_logo else 0
        if logo_space:
            painter.drawPixmap(QPointF(rect.left()+9, rect.center().y() - self.LOGO/2),
                               permission_icon(self.icon_for(index), theme.token('ink'),
                                               self.LOGO, dpr=self.choices.devicePixelRatioF()))
        painter.setPen(theme.token_color('ink'))
        draw_text_centred(painter, rect.adjusted(10+logo_space, 0, -32, 0),
                          elide(str(index.data() or ''), font,
                                max(1, int(rect.width())-42-logo_space)))
        if checked:
            pen = QPen(theme.token_color('ink_soft'), 1.4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            x, y = rect.right()-19, rect.center().y()
            painter.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
            painter.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))
        painter.restore()


class _ModelChoiceList(QListView):
    def keyPressEvent(self, event):
        self.parentWidget().keyPressEvent(event)
        if not event.isAccepted():
            super().keyPressEvent(event)


class CompactModelChoices(QWidget):
    """Embedded choice page; the owning popup remains the only window."""

    def __init__(self, root, selector, show_logo=True):
        super().__init__(root)
        self.root, self.selector = root, selector
        # 品牌标识只对模型清单有意义；推理等级没有品牌，画出来会落回通用芯片图。
        self.show_logo = bool(show_logo)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.rows = []
        self.view = None
        if len(selector.items) > 80:
            # A model/view list paints visible rows rather than constructing a
            # button, font and layout item for every configured model.
            self.view = view = _ModelChoiceList(self)
            self.model = QStringListModel([item[0] for item in selector.items], view)
            view.setModel(self.model)
            view.setItemDelegate(_ModelChoiceDelegate(self, view))
            view.setFrameShape(QListView.Shape.NoFrame)
            view.setUniformItemSizes(True)
            view.setMouseTracking(True)
            view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            view.setStyleSheet('QListView { background:transparent; border:0; padding:0; outline:none; }')
            view.viewport().setAutoFillBackground(False)
            view.clicked.connect(lambda index: self.choose(index.row()))
            view.activated.connect(lambda index: self.choose(index.row()))
            self.scroll = view
            view.setFixedHeight(self._list_height(len(selector.items)))
            layout.addWidget(view)
            return
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        choices = QVBoxLayout(content)
        choices.setContentsMargins(0, 0, 0, 0)
        choices.setSpacing(0)
        for index, item in enumerate(selector.items):
            row = CompactModelChoiceRow(self, index, item[0], index == selector.currentIndex(),
                                        show_logo=self.show_logo)
            choices.addWidget(row)
            self.rows.append(row)
        self.scroll = scroll
        scroll.setWidget(content)
        scroll.setFixedHeight(self._list_height(len(self.rows)))
        layout.addWidget(scroll)

    def _list_height(self, count):
        """列表最多占 270px，弹层不会忽高忽低。"""
        return min(ui_px(270), count * ui_px(POPUP_ROW_HEIGHT))

    def focus_current(self):
        if self.view is not None:
            index = self.model.index(max(0, self.selector.currentIndex()), 0)
            self.view.setCurrentIndex(index)
            self.view.scrollTo(index)
            self.view.setFocus(Qt.FocusReason.PopupFocusReason)
            return
        if self.rows:
            self.rows[max(0, self.selector.currentIndex())].setFocus(Qt.FocusReason.PopupFocusReason)

    def choose(self, index):
        if (not self.root.isVisible() or not self.root.selector.isEnabled()
                or self.root.choice_page is not self or not self.selector.isEnabled()):
            return
        self.root.close()
        self.selector.setCurrentIndex(index)
        if self.selector is self.root.selector:
            # Confirming a temporary fallback is user intent even when the
            # displayed index is unchanged. Rebuilding controls never emits it.
            self.selector.activated.emit(index)
        self.root.selector.setFocus()

    def keyPressEvent(self, event):
        key = event.key()
        if key in {Qt.Key.Key_Escape, Qt.Key.Key_Left}:
            self.root.show_main_page()
        elif self.view is not None and key in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.choose(self.view.currentIndex().row())
        elif key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            count = self.model.rowCount() if self.view is not None else len(self.rows)
            if not count:
                event.accept()
                return
            current = (self.view.currentIndex().row() if self.view is not None else
                       next((i for i, row in enumerate(self.rows) if row.hasFocus()), 0))
            target = (0 if key == Qt.Key.Key_Home else count-1 if key == Qt.Key.Key_End
                      else (current+(1 if key == Qt.Key.Key_Down else -1)) % count)
            if self.view is not None:
                index = self.model.index(target, 0)
                self.view.setCurrentIndex(index)
                self.view.scrollTo(index)
            else:
                self.rows[target].setFocus()
                self.scroll.ensureWidgetVisible(self.rows[target])
        else:
            event.ignore()
            return
        event.accept()
