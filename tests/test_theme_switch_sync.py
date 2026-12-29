"""主题切换的同步性与写入次数。

两类用户可见问题的根因都在这里：

* 揭示层挖洞挖的是**宿主控件**（浏览器整块、预览整块），地址栏/工具栏/留白
  也跟着被露出来，于是"主题还没生效，右侧面板周边先变白了"；
* 整树重贴先写模板原文、再让 `StyleChange` 回调改写成缩放版，**每个控件写两遍**
  样式表（第二遍还会重抛光整棵子树），面板打开时一次切换要两秒。
"""

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_scaling
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_theme_transition import live_media_rects, toggle_theme
from codepulse.desktop.theme.desktop_typography import set_ui_font_size
from test_desktop_redesign import app, window, settle  # noqa: F401
from test_desktop_redesign import settle


class _Screen(QWidget):
    """自己刷新的画面（Chromium 页面 / 播放中的视频）。"""

    color = QColor('#123456')

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), self.color)


class _Host(QWidget):
    """宿主控件：上面一条自己的 chrome，下面是那块真正在动的画面。

    浏览器与 HTML 预览都是这个形状——`theme_live_surface()` 报的是宿主，
    真正在动的只有内层那块。
    """

    def __init__(self, parent, *, precise=True):
        super().__init__(parent)
        self.setObjectName('probeHost')
        theme.style_widget(self, 'QWidget#probeHost { background: @canvas; }')
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        self.chrome = QLabel('地址栏')
        theme.style_widget(self.chrome, 'QLabel { background: @page; color: @ink; padding: 8px; }')
        column.addWidget(self.chrome)
        self.screen = _Screen(self)
        column.addWidget(self.screen, 1)
        self.precise = precise
        self.setGeometry(80, 140, 320, 380)
        self.show()

    def theme_live_surface(self):
        return self.screen.isVisible()

    def theme_live_rect(self):
        return self.screen if self.precise else None


def _rect(widget, window):
    return QRect(widget.mapTo(window, QPoint(0, 0)), widget.size())


def _pixel(window, widget, point=None):
    frame = window.grab().toImage()
    scale = frame.devicePixelRatio()
    local = point or widget.rect().center()
    global_point = widget.mapTo(window, local)
    return frame.pixelColor(round(global_point.x() * scale), round(global_point.y() * scale))


@pytest.mark.parametrize('precise', [True, False])
def test_live_page_hole_covers_only_the_moving_pixels(window, app, precise):
    """洞必须只盖住画面本身；宿主外面的 chrome 不许被一起挖掉。"""
    host = _Host(window, precise=precise)
    app.processEvents()
    rects = live_media_rects(window)
    inner = _rect(host.screen, window)
    outer = _rect(host, window)
    clipped = outer.intersected(window.rect())
    if precise:
        assert inner in rects
        assert outer not in rects
        assert all(not rect.contains(outer.topLeft()) or rect == inner for rect in rects), rects
        # 内层画面之外的 chrome 一定在洞外：拿 chrome 正中间去问一遍。
        chrome = _rect(host.chrome, window)
        assert all(not rect.contains(chrome.center()) for rect in rects)
    else:
        assert clipped in rects
        assert inner not in rects


def test_browser_surfaces_declare_the_precise_rect_hook():
    """浏览器与 HTML 预览必须报"页面那块"，不是整个宿主控件。"""
    from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview, WorkspaceBrowser

    assert callable(getattr(HtmlPreview, 'theme_live_rect', None))
    assert callable(getattr(WorkspaceBrowser, 'theme_live_rect', None))


def test_page_chrome_keeps_the_old_frame_until_the_circle_arrives(window, app):
    """圆还没张开时，预览页的工具栏必须还是旧主题的样子。"""
    window.apply_theme(theme.DARK)
    settle(window)
    host = _Host(window, precise=True)
    app.processEvents()
    before_chrome = _pixel(window, host.chrome)
    assert before_chrome.name() != '#ffffff', '深色档下工具栏不该已经是白的'
    assert toggle_theme(window)
    reveal = window._theme_reveal
    reveal.animation.pause()
    reveal.animation.setCurrentTime(0)
    app.processEvents()
    assert _pixel(window, host.chrome) == before_chrome, '面板周边先变白了'
    reveal.finish()


def test_right_panel_is_styled_before_the_tree_is_restyled(window, app, monkeypatch):
    """揭示圆从右上角张开，面板必须先换好色，否则圆扫到的是一块旧色。"""
    window._set_chat_mode(True)
    window.file_workspace.set_open(True)
    settle(window)
    assert window.file_workspace.isVisible()
    window.apply_theme(theme.DARK)
    settle(window)
    order = []
    original_palette = type(window.file_workspace).apply_palette
    original_refresh = theme.refresh_widgets

    def palette(self):
        order.append(('panel', theme.is_dark()))
        return original_palette(self)

    def tree(*args, **kwargs):
        order.append(('tree', theme.is_dark()))
        return original_refresh(*args, **kwargs)

    monkeypatch.setattr(type(window.file_workspace), 'apply_palette', palette)
    monkeypatch.setattr(theme, 'refresh_widgets', tree)
    try:
        assert toggle_theme(window)
    finally:
        monkeypatch.undo()
    kinds = [item[0] for item in order]
    assert kinds[0] == 'panel', f'面板不是第一个换色的：{kinds}'
    assert 'tree' in kinds
    assert order[0][1] == theme.is_dark(), '面板重贴时读到的还是旧档位'
    assert window.file_workspace.dark == theme.is_dark()
    window._theme_reveal.finish()


class _Styled(QLabel):
    """把 `setStyleSheet` 的调用次数记下来（Python 子类，安全）。"""

    writes = 0

    def setStyleSheet(self, text):
        type(self).writes += 1
        super().setStyleSheet(text)


def test_theme_restyle_writes_each_stylesheet_once(app):
    """缩放必须并进那一次写入：第二遍写样式表还要重抛光整棵子树。"""
    controller = desktop_scaling.controller()
    if controller is None:
        app._codepulse_typography = desktop_scaling.TypographyController(app)
    previous = 15
    set_ui_font_size(17)
    try:
        _Styled.writes = 0
        label = _Styled('字号')
        theme.style_widget(label, 'QLabel { color: @ink; font-size: 13px; }')
        assert _Styled.writes == 1, '同一份样式表被写了两次'
        assert 'font-size: 16px' in label.styleSheet(), '写入时应已按当前档缩放'
        assert label.property('_typographyRenderedStyle') == label.styleSheet()
        label.deleteLater()
    finally:
        set_ui_font_size(previous)


def test_repeated_clicks_never_stack_overlays(window, app):
    """连续点五下：只能有一个遮罩，后面几次直接拒绝，不能留下孤儿控件。"""
    window.theme_toggle.click()
    first = window._theme_reveal
    assert first is not None
    for _ in range(4):
        window.theme_toggle.click()
        app.processEvents()
    assert window._theme_reveal is first
    assert sum(1 for item in window.findChildren(QWidget) if item.objectName() == 'themeReveal'
               and item.isVisible()) == 1
    first.finish()
    window.theme_toggle.click()
    assert window._theme_reveal is not None
    window._theme_reveal.finish()
    app.processEvents()
    assert window._theme_reveal is None


def test_pending_theme_switch_coalesces_to_last_target_and_chains_reveal(window, app):
    """过渡期间连点其他主题：只保留最后一次目标，当前扩散结束后自动衔接新一轮扩散。"""
    from dataclasses import replace
    from codepulse.desktop.theme.desktop_theme_transition import (
        pending_theme_switch,
        queue_theme_switch,
    )

    window._apply_settings(replace(window.preferences, theme=theme.DARK), changed_fields={'theme'})
    settle(window)
    assert toggle_theme(window)
    first = window._theme_reveal
    assert first is not None
    first.animation.pause()
    assert window.preferences.theme == theme.LIGHT

    assert queue_theme_switch(window, theme.SYSTEM) == theme.SYSTEM
    assert queue_theme_switch(window, theme.DARK) == theme.DARK
    assert pending_theme_switch(window) == theme.DARK
    assert window._theme_reveal is first
    assert window.preferences.theme == theme.LIGHT
    assert theme.current() == theme.LIGHT

    first.finish()
    app.processEvents()
    second = window._theme_reveal
    assert second is not None and second is not first
    assert pending_theme_switch(window) is None
    assert window.preferences.theme == theme.DARK
    assert theme.current() == theme.DARK
    second.finish()
    app.processEvents()
    assert window._theme_reveal is None


def test_pending_theme_switch_cancelled_when_reselected_current_theme(window, app):
    """过渡期内先点别的主题再点回当前主题，应清空排队槽，播完后不再触发二次动画。"""
    from dataclasses import replace
    from codepulse.desktop.theme.desktop_theme_transition import (
        pending_theme_switch,
        queue_theme_switch,
    )

    window._apply_settings(replace(window.preferences, theme=theme.DARK), changed_fields={'theme'})
    settle(window)
    assert toggle_theme(window)
    first = window._theme_reveal
    assert first is not None
    first.animation.pause()

    assert queue_theme_switch(window, theme.DARK) == theme.DARK
    assert queue_theme_switch(window, theme.LIGHT) is None
    assert pending_theme_switch(window) is None

    first.finish()
    app.processEvents()
    assert window._theme_reveal is None
    assert window.preferences.theme == theme.LIGHT


def test_pending_theme_switch_drains_silently_on_resize_and_clears_on_close(window, app):
    """Resize 打断旧遮罩时静默落盘最终主题（不叠第二段动画）；关窗时清空队列。"""
    from dataclasses import replace
    from codepulse.desktop.theme.desktop_theme_transition import (
        pending_theme_switch,
        queue_theme_switch,
    )

    window._apply_settings(replace(window.preferences, theme=theme.DARK), changed_fields={'theme'})
    settle(window)
    assert toggle_theme(window)
    first = window._theme_reveal
    assert first is not None
    first.animation.pause()
    assert queue_theme_switch(window, theme.DARK) == theme.DARK

    window.resize(window.width() + 24, window.height() + 12)
    app.processEvents()
    assert window._theme_reveal is None
    assert pending_theme_switch(window) is None
    assert window.preferences.theme == theme.DARK
    assert theme.current() == theme.DARK

    # 窗口处于关闭中：遮罩结束必须清空排队，不能触发幽灵切换。
    assert toggle_theme(window)
    closing_reveal = window._theme_reveal
    assert closing_reveal is not None
    closing_reveal.animation.pause()
    assert queue_theme_switch(window, theme.DARK) == theme.DARK
    window._closing = True
    try:
        closing_reveal.finish()
        app.processEvents()
        assert window._theme_reveal is None
        assert pending_theme_switch(window) is None
        assert window.preferences.theme == theme.LIGHT
    finally:
        window._closing = False


def test_external_theme_change_mid_reveal_dismisses_stale_overlay(window, app):
    """动画进行中若外部/系统同步强行改了实际配色，应先收掉过时遮罩，避免旧帧播完瞬间跳色。"""
    from dataclasses import replace

    window._apply_settings(replace(window.preferences, theme=theme.DARK), changed_fields={'theme'})
    settle(window)
    assert toggle_theme(window)
    first = window._theme_reveal
    assert first is not None
    first.animation.pause()
    assert first._started is True

    # 模拟外部进程/系统触发的非 UI 主题落账（不走设置页排队）
    window._apply_settings(replace(window.preferences, theme=theme.DARK), changed_fields={'theme'})
    app.processEvents()
    assert window._theme_reveal is None
    assert window.preferences.theme == theme.DARK
    assert theme.current() == theme.DARK
