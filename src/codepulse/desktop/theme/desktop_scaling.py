"""Live application typography: design sizes stay stable across repeated changes.

Native widgets, stylesheet text and custom painters share the same scale. Chat
documents keep their absolute user-selected size, so they are never scaled twice.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import re

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication, QAbstractButton, QAbstractItemView, QComboBox, QLabel, QLineEdit, QAbstractSpinBox,
    QWidget, QToolTip,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_typography as typography


ABSOLUTE_TEXT = "codepulseAbsoluteTypography"
DEFERRED_TYPOGRAPHY = "_codepulseDeferredTypography"
_FONT_SIZE = re.compile(r"(font-size\s*:\s*)(\d+(?:\.\d+)?)(px|pt)", re.I)
_TYPOGRAPHY_EVENTS = frozenset((
    QEvent.Type.Polish,
    QEvent.Type.StyleChange,
    QEvent.Type.FontChange,
))


def mark_deferred_typography(widget: QWidget) -> None:
    """Opt a heavy hidden page/panel out of background font relayouts until shown."""
    widget.setProperty(DEFERRED_TYPOGRAPHY, True)
    widget._typography_scale = typography.ui_scale()


def sync_deferred_typography_on_show(widget: QWidget) -> None:
    """Bring a deferred page/panel up to the active UI font scale on show."""
    scale = typography.ui_scale()
    if getattr(widget, "_typography_scale", scale) != scale:
        ctrl = controller()
        if ctrl is not None:
            ctrl.sync_deferred_subtree(widget, widget._typography_scale)
        widget._typography_scale = scale


def apply_app_fonts(app) -> None:
    """Set application default font and native popup class fonts at the current scale."""
    app.setFont(typography.control_font(typography.UI_SIZE))
    # Native QMenu / QMessageBox parented to the main window previously inherited
    # 15px from the window's stylesheet. Keeping that size via class-level app fonts
    # lets the main window stylesheet stay immutable across font-size changes.
    app.setFont(typography.control_font(15), "QMenu")
    app.setFont(typography.control_font(15), "QMessageBox")


def _collect_active_widgets() -> list[QWidget]:
    """Walk top-down from top-level widgets, skipping hidden deferred subtrees.

    Hidden `_codepulseDeferredTheme` or `_codepulseDeferredTypography` subtrees
    (collapsed FileWorkspace, hidden ChatTranscript behind Settings, hidden
    AutomationPage / PluginsPage, warm-cached inactive sessions) can hold
    hundreds of widgets. They record their own `_typography_scale` and catch up
    via `sync_deferred_subtree()` when they next become visible.
    """
    widgets: list[QWidget] = []
    seen: set[int] = set()
    pending = list(QApplication.topLevelWidgets())
    while pending:
        widget = pending.pop()
        if not isValid(widget):
            continue
        key = id(widget)
        if key in seen:
            continue
        seen.add(key)
        if widget.property("_codepulseDeferredTheme") or widget.property(DEFERRED_TYPOGRAPHY):
            top = widget.window()
            if top is not None and not widget.isVisibleTo(top):
                continue
            visible_children = getattr(widget, "_typography_visible_children", None)
            if callable(visible_children) and top is not None and top.isVisible():
                widgets.append(widget)
                pending.extend(visible_children())
                continue
        widgets.append(widget)
        pending.extend(widget.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly))
    return widgets


@lru_cache(maxsize=1024)
def _scaled_stylesheet_cached(scale: float, text: str) -> str:
    if not text or "font-size" not in text.lower():
        return text
    return _FONT_SIZE.sub(lambda match: f"{match[1]}{typography.ui_px(float(match[2]))}{match[3]}", text)


def scaled_stylesheet(text):
    return _scaled_stylesheet_cached(typography.ui_scale(), text)


def controller(app=None):
    """当前 QApplication 上装的排版控制器；没有 GUI 时返回 None。

    批量构造（会话恢复）要能把它挂起，所以这里给一个不依赖控件树的取用口，
    免得调用方去翻 ``app._codepulse_typography`` 这个私有属性。
    """
    application = app if app is not None else QApplication.instance()
    return getattr(application, "_codepulse_typography", None) if application is not None else None


@contextmanager
def hold_typography(root=None, *, fonts: bool = True):
    """批量构建控件树期间暂挂全局排版监听器，退出时一次性收口。"""
    ctrl = controller()
    if ctrl is not None:
        ctrl.hold()
    try:
        yield
    finally:
        if ctrl is not None:
            target = root() if callable(root) else root
            ctrl.release(target, fonts=fonts)


def render_for(widget, text: str) -> str:
    """把当前字号档折进这份样式表，并登记为"已经按本档渲染过"。

    主题重贴以前的路径是：先写模板原文，再等 ``StyleChange`` 事件回到
    ``_style()`` 里换成缩放后的版本。于是**每个换主题的控件都要 setStyleSheet
    两次**，第二次还会把整棵子树重新抛光一遍；而且一次主题切换会级联出上万条
    Polish/StyleChange 事件，每条都要复制一遍样式表、读一遍 QFont。

    改成在这里一次算好：写入的字符串与 ``_typographyRenderedStyle`` 一致，
    ``_style()`` 的稳态快速路径直接命中，事件风暴里剩下的只是几次字符串比较。
    """
    base = text
    result = base if widget.property(ABSOLUTE_TEXT) else scaled_stylesheet(base)
    widget.setProperty("_typographyBaseStyle", base)
    widget.setProperty("_typographyRenderedStyle", result)
    widget.setProperty("_typographyRenderedScale", typography.ui_scale())
    return result


class TypographyController(QObject):
    def __init__(self, app):
        super().__init__(app)
        self._app = app
        self._filter_installed = True
        self.busy = False
        # 批量构造的嵌套计数：一段恢复流程里可能套着别的恢复流程，
        # 只有最外层结束时才做收尾刷新。
        self._holds = 0
        apply_app_fonts(app)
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
            target_h = typography.ui_px(height_base)
            if widget.minimumHeight() != target_h or widget.maximumHeight() != target_h:
                widget.setFixedHeight(target_h)
        width_base = widget.property("_typographyControlWidth")
        if width_base is not None:
            # 方形图标按钮（`set_ui_size`）：宽度与高度同源重算，见那里注释。
            target_w = typography.ui_px(width_base)
            if widget.minimumWidth() != target_w or widget.maximumWidth() != target_w:
                widget.setFixedWidth(target_w)
        if not (text_control or text_label):
            return
        if isinstance(widget, QAbstractButton) and (not widget.text() or widget.text() in {"↑", "×", "✕", "⋯", "…", "+", "−", "–", "-", "□"}):
            return  # Icon-only actions retain their compact hit areas.
        if widget.minimumHeight() != widget.maximumHeight():
            return
        base = widget.property("_typographyControlHeight")
        if base is None:
            base = widget.height()
            if base:
                # 固定高度是**按当前档渲染出来的结果**，不是设计值：直接记下来，
                # 下一次 polish 会拿它再乘一档——控件每次被 polish 就长一号
                # （弹层每次新建，恰好把这次生长演给用户看）。除回当前档才是
                # 设计值，此后 ui_px(base) 恒等于现高，polish 变成无操作。
                base = base / typography.ui_scale()
            widget.setProperty("_typographyControlHeight", base)
        padding = 4 if text_control else 0
        height = max(typography.ui_px(base), widget.fontMetrics().height() + padding)
        if widget.minimumHeight() != height or widget.maximumHeight() != height:
            widget.setFixedHeight(height)

    def eventFilter(self, widget, event):
        if self.busy:
            return False
        kind = event.type()
        if kind not in _TYPOGRAPHY_EVENTS or not widget.isWidgetType():
            return False
        if widget.property(ABSOLUTE_TEXT):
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

    def hold(self) -> None:
        """挂起逐控件的字号缩放，等 ``release`` 时整棵子树补一遍。

        为什么值得挂起：恢复一页历史时每个新建控件都会收到 Polish / StyleChange /
        FontChange，而一条消息里的样式表又会把事件级联给整棵子树。实测 30 条消息
        触发了 3150 次 ``_style``（真正要改样式：0 次）和 7680 次 ``_font``
        （真正要改字体：30 次）——这些调用每次都要复制一遍样式表字符串、读一遍
        QFont，纯属白跑。挂起期间两件事都不做，且暂时摘掉应用级过滤器避免 C++→Python
        的数十万次空转跨越，收尾时按控件表走一遍同样的判定，结果一致。
        """
        self._holds += 1
        self.busy = True
        if self._holds == 1 and self._filter_installed and isValid(self._app):
            self._app.removeEventFilter(self)
            self._filter_installed = False

    def release(self, root=None, *, fonts=True, slicer=None) -> None:
        """结束挂起；最外层释放时对 ``root`` 子树补一遍样式与字号。

        ``fonts=False`` 只补样式表：主题切换不改变字号档，字体本身不用重算，
        而 ``_font()`` 每条事件都要复制一份 QFont（上千个控件约 0.28s）。
        """
        self._holds = max(0, self._holds - 1)
        if self._holds:
            return
        try:
            self.busy = False
            if root is not None:
                self.refresh_subtree(root, fonts=fonts, slicer=slicer)
        finally:
            if not self._filter_installed and isValid(self._app):
                self._app.installEventFilter(self)
                self._filter_installed = True

    def refresh_subtree(self, root, *, fonts=True, slicer=None) -> None:
        """把 ``root`` 及其后代按当前档位重新落一遍样式、字号与控制高度。

        全程占着 ``busy``：补的过程中自己 setStyleSheet/setFont 引发的事件不必再
        逐条回流——下面这轮循环本来就会覆盖每一个控件。

        ``fonts=False`` 是"字号档没变，只是样式表换了"的收尾扫描：`_font()` 要为
        每个控件复制一份 QFont，`_fit_control()` 还要量一遍 fontMetrics，长会话下
        几千个控件纯属白跑。这个模式只补样式表，命中 `_style()` 的稳态快速路径时
        只是几次字符串比较。
        """
        self.busy = True
        try:
            if not fonts:
                pending = [root]
                while pending:
                    widget = pending.pop()
                    if not isValid(widget):
                        continue
                    if widget is not root and widget.property("_codepulseDeferredTheme"):
                        self._style(widget)
                        continue
                    self._style(widget)
                    if slicer is not None:
                        slicer.tick()
                    pending.extend(widget.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly))
                return
            widgets = [root, *root.findChildren(QWidget)]
            for widget in widgets:
                if not isValid(widget):
                    continue
                self._style(widget)
                self._font(widget)
                if slicer is not None:
                    slicer.tick()
            current_scale = typography.ui_scale()
            for widget in widgets:
                if not isValid(widget):
                    continue
                if hasattr(widget, "_typography_scale"):
                    widget._typography_scale = current_scale
                if (widget.property("_typographyControlHeight") is not None
                        or isinstance(widget, (QAbstractButton, QComboBox, QLineEdit,
                                               QAbstractSpinBox, QLabel))):
                    self._fit_control(widget)
                if slicer is not None:
                    slicer.tick()
        finally:
            self.busy = bool(self._holds)

    def _apply_to_widgets(self, widgets, old_scale, *, set_font_size=None):
        from codepulse.desktop.theme.desktop_popup import WhitePopup

        cached_fonts = []
        live_change = set_font_size is not None
        prev_busy = self.busy
        self.busy = True
        try:
            for widget in widgets:
                if not isValid(widget):
                    continue
                if isinstance(widget, WhitePopup):
                    widget.prepare_typography(old_scale)
            for widget in widgets:
                if not isValid(widget):
                    continue
                if not widget.property(ABSOLUTE_TEXT):
                    attrs = getattr(widget, "__dict__", None)
                    if attrs:
                        attr_bases = attrs.get("_typography_attr_bases")
                        for name, font in list(attrs.items()):
                            if isinstance(font, QFont) and font.pixelSize() > 0:
                                recorded = attr_bases.get(name) if isinstance(attr_bases, dict) else None
                                if recorded is None:
                                    recorded = (typography.font_base(font, font.pixelSize() / old_scale)
                                                if live_change else font.pixelSize() / old_scale)
                                    if attr_bases is None:
                                        attr_bases = {}
                                        widget._typography_attr_bases = attr_bases
                                    attr_bases[name] = float(recorded)
                                cached_fonts.append((widget, name, QFont(font), recorded))
                    existing_base = widget.property("_typographyBaseSize")
                    font = widget.font()
                    if live_change:
                        base = typography.font_base(font)
                        if base is None:
                            base = existing_base
                        if base is None and font.pixelSize() > 0:
                            base = font.pixelSize() / old_scale
                    else:
                        base = existing_base
                        if base is None and font.pixelSize() > 0:
                            base = font.pixelSize() / old_scale
                    if base is not None:
                        widget.setProperty("_typographyBaseSize", float(base))
            if live_change:
                typography.set_ui_font_size(set_font_size)
                apply_app_fonts(QApplication.instance())
            current_scale = typography.ui_scale()
            for widget, name, font, base in cached_fonts:
                if not isValid(widget):
                    continue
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
            # Top-level walks have no guaranteed child-before-parent ordering.
            for widget in widgets:
                if not isValid(widget):
                    continue
                if hasattr(widget, "_typography_scale"):
                    widget._typography_scale = current_scale
                refresh = getattr(widget, "refresh_typography", None)
                if callable(refresh):
                    refresh()
            if live_change:
                QToolTip.hideText()
        finally:
            self.busy = prev_busy

    def sync_deferred_subtree(self, root, old_scale) -> bool:
        """Bring a deferred hidden subtree up to the current typography scale."""
        if not isValid(root) or not old_scale or old_scale == typography.ui_scale():
            if isValid(root) and hasattr(root, "_typography_scale"):
                root._typography_scale = typography.ui_scale()
            return False
        widgets = [root, *root.findChildren(QWidget)]
        self._apply_to_widgets(widgets, old_scale)
        return True

    def apply(self, size):
        old_scale = typography.ui_scale()
        if typography.ui_px(typography.BODY_SIZE) == size:
            return False
        widgets = _collect_active_widgets()
        self._apply_to_widgets(widgets, old_scale, set_font_size=size)
        return True


def apply_font_size(root, size):
    app = QApplication.instance()
    controller = getattr(app, "_codepulse_typography", None)
    if controller is None:
        controller = TypographyController(app)
        app._codepulse_typography = controller
    changed = controller.apply(size)
    if changed:
        from codepulse.desktop.theme.desktop_popup import HoverCard
        for widget in list(app.allWidgets()):
            if isinstance(widget, HoverCard) or widget.property("_codepulseHideOnFontScale"):
                widget.hide()
        navigation = getattr(root, "sidebar_navigation", None)
        if navigation is not None:
            navigation.refresh_typography()
    return changed
