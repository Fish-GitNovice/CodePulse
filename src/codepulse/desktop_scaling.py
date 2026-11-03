"""Live application typography: design sizes stay stable across repeated changes.

Native widgets, stylesheet text and custom painters share the same scale. Chat
documents keep their absolute user-selected size, so they are never scaled twice.
"""
from __future__ import annotations

import re

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication, QAbstractButton, QAbstractItemView, QComboBox, QLabel, QLineEdit, QAbstractSpinBox,
    QWidget, QToolTip,
)
from shiboken6 import isValid

from . import desktop_typography as typography


ABSOLUTE_TEXT = "codepulseAbsoluteTypography"
_FONT_SIZE = re.compile(r"(font-size\s*:\s*)(\d+(?:\.\d+)?)(px|pt)", re.I)


def scaled_stylesheet(text):
    return _FONT_SIZE.sub(lambda match: f"{match[1]}{typography.ui_px(float(match[2]))}{match[3]}", text)


class TypographyController(QObject):
    def __init__(self, app):
        super().__init__(app)
        self.busy = False
        app.installEventFilter(self)

    def _style(self, widget):
        text = widget.styleSheet()
        rendered = widget.property("_typographyRenderedStyle")
        scale = typography.ui_scale()
        # 稳态快速路径：当前样式表就是上一次按同一档缩放渲染的结果，什么都不用做。
        # 主题切换会触发整棵子树的重新抛光（一次 setStyleSheet 级联出几千个 Polish
        # 事件），没有这条路径时每个事件都要复制样式表字符串、跑一遍字号正则——
        # 实测占掉整次切主题的三成耗时。
        if text == rendered and widget.property("_typographyRenderedScale") == scale:
            return
        if text != rendered:
            widget.setProperty("_typographyBaseStyle", text)
        base = widget.property("_typographyBaseStyle") or ""
        result = base if widget.property(ABSOLUTE_TEXT) else scaled_stylesheet(base)
        widget.setProperty("_typographyRenderedStyle", result)
        widget.setProperty("_typographyRenderedScale", scale)
        if text != result:
            widget.setStyleSheet(result)

    def _font(self, widget, old_scale=None):
        if widget.property(ABSOLUTE_TEXT):
            return
        font = widget.font()
        if font.pixelSize() <= 0:
            return  # Native inherited point fonts follow QApplication's font.
        base = widget.property("_typographyBaseSize") if old_scale is not None else typography.font_base(font)
        if base is None:
            base = widget.property("_typographyBaseSize")
        if base is None:
            base = font.pixelSize() / (old_scale or typography.ui_scale())
        widget.setProperty("_typographyBaseSize", float(base))
        target = typography.ui_px(base)
        if font.pixelSize() != target:
            font.setPixelSize(target)
            typography.remember_font(font, base)
            widget.setFont(font)

    def _fit_control(self, widget):
        if widget.property(ABSOLUTE_TEXT):
            return
        text_control = isinstance(widget, (QAbstractButton, QComboBox, QLineEdit, QAbstractSpinBox))
        text_label = isinstance(widget, QLabel) and bool(widget.text()) and not widget.wordWrap()
        height_base = widget.property("_typographyControlHeight")
        if height_base is not None:
            widget.setFixedHeight(typography.ui_px(height_base))
        if not (text_control or text_label):
            return
        if isinstance(widget, QAbstractButton) and (not widget.text() or widget.text() in {"↑", "×", "✕", "⋯", "…", "+", "−", "–", "-", "□"}):
            return  # Icon-only actions retain their compact hit areas.
        if widget.minimumHeight() != widget.maximumHeight():
            return
        base = widget.property("_typographyControlHeight")
        if base is None:
            base = widget.height()
            widget.setProperty("_typographyControlHeight", base)
        padding = 4 if text_control else 0
        height = max(typography.ui_px(base), widget.fontMetrics().height() + padding)
        if widget.height() != height:
            widget.setFixedHeight(height)

    def eventFilter(self, widget, event):
        if self.busy or not isinstance(widget, QWidget):
            return False
        kind = event.type()
        if kind not in {QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.FontChange}:
            return False
        self.busy = True
        try:
            if kind != QEvent.Type.FontChange:
                self._style(widget)
            self._font(widget)
            # Defer geometry until the subclass has finished constructing its layout.
            # 主题切换的重新抛光会级联出成百上千个 Polish 事件；`_fit_control` 对
            # 绝大多数纯容器是直接返回的，先在这里把明显不需要适配的控件筛掉，
            # 免得每个都挂一个单发定时器。
            if kind == QEvent.Type.Polish and (
                    widget.property("_typographyControlHeight") is not None
                    or isinstance(widget, (QAbstractButton, QComboBox, QLineEdit,
                                           QAbstractSpinBox, QLabel))):
                QTimer.singleShot(0, widget, lambda: self.fit_control(widget))
        finally:
            self.busy = False
        return False

    def fit_control(self, widget):
        if isValid(widget):
            self._fit_control(widget)

    def apply(self, size):
        from .desktop_popup import WhitePopup

        old_scale = typography.ui_scale()
        if typography.ui_px(typography.BODY_SIZE) == size:
            return False
        widgets = list(QApplication.allWidgets())
        cached_fonts = []
        self.busy = True
        try:
            for widget in widgets:
                if isinstance(widget, WhitePopup):
                    widget.prepare_typography(old_scale)
            for widget in widgets:
                if not widget.property(ABSOLUTE_TEXT):
                    for name, font in vars(widget).copy().items():
                        if isinstance(font, QFont) and font.pixelSize() > 0:
                            cached_fonts.append((widget, name, QFont(font), typography.font_base(font, font.pixelSize()/old_scale)))
                font = widget.font()
                base = typography.font_base(font, font.pixelSize()/old_scale if font.pixelSize() > 0 else None)
                if base is not None and not widget.property(ABSOLUTE_TEXT):
                    widget.setProperty("_typographyBaseSize", float(base))
            typography.set_ui_font_size(size)
            QApplication.instance().setFont(typography.control_font(typography.UI_SIZE))
            for widget, name, font, base in cached_fonts:
                font.setPixelSize(typography.ui_px(base))
                setattr(widget, name, typography.remember_font(font, base))
            for widget in widgets:
                if not isValid(widget):
                    continue
                self._font(widget, old_scale)
                self._style(widget)
            # Custom delegates paint with their own fonts and metrics, rather
            # than QWidget.font(). Refresh them before sizing popup lists.
            for widget in widgets:
                if isValid(widget) and isinstance(widget, QAbstractItemView):
                    refresh = getattr(widget.itemDelegate(), 'refresh_typography', None)
                    if callable(refresh):
                        refresh()
                        widget.doItemsLayout()
            # Parent stylesheet changes can repolish child fonts. Finish all
            # font updates before using their metrics to size any control.
            for widget in widgets:
                if not isValid(widget):
                    continue
                self._fit_control(widget)
                widget.updateGeometry()
                widget.update()
            # Reflow only after every child has its final font and control size.
            # QApplication.allWidgets() has no parent-before-child ordering.
            for widget in widgets:
                if not isValid(widget):
                    continue
                refresh = getattr(widget, "refresh_typography", None)
                if callable(refresh):
                    refresh()
            QToolTip.hideText()
        finally:
            self.busy = False
        return True


def apply_font_size(root, size):
    app = QApplication.instance()
    controller = getattr(app, "_codepulse_typography", None)
    if controller is None:
        controller = TypographyController(app)
        app._codepulse_typography = controller
    changed = controller.apply(size)
    if changed:
        from .desktop_popup import HoverCard
        for widget in list(app.allWidgets()):
            if isinstance(widget, HoverCard):
                widget.hide()
    navigation = getattr(root, "sidebar_navigation", None)
    if navigation is not None:
        navigation.refresh_typography()
    return changed
