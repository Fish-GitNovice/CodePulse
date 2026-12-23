"""Visible thumb geometry must agree with Qt's hit testing and scroll mapping."""
from contextlib import contextmanager
from dataclasses import replace

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QAbstractSlider, QStyle, QStyleOptionSlider, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar, reveal_scrollbar_style
from test_message_content_layout import qapp, window, settle  # noqa: F401


def control(bar, part):
    option = QStyleOptionSlider()
    bar.initStyleOption(option)
    return bar.style().subControlRect(QStyle.ComplexControl.CC_ScrollBar, option, part, bar)


@contextmanager
def scrollbars(qapp, *, height=600, maximum=2400, page=600):
    bars = [RevealScrollBar(thumb_length_scale=scale) for scale in (1., 1.1)]
    try:
        for bar in bars:
            bar.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
            bar.resize(10, height)
            theme.style_widget(bar, reveal_scrollbar_style(10))
            bar.setPageStep(page)
            bar.setRange(0, maximum)
            bar.show()
        qapp.processEvents()
        yield bars
    finally:
        for bar in bars:
            bar.close()
            bar.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('maximum,page', [(2400, 600), (100000, 600), (500, 600), (30, 600), (4000, 0)])
def test_thumb_grows_ten_percent_without_changing_native_scroll_steps(qapp, maximum, page):
    with scrollbars(qapp, maximum=maximum, page=page) as (original, longer):
        groove = control(longer, QStyle.SubControl.SC_ScrollBarGroove)
        expected = min(groove.height() - 1, round(original.handle_rect().height() * 1.1))
        assert longer.handle_rect().height() == expected
        assert longer.pageStep() == original.pageStep() == page
        assert longer.maximum() == original.maximum() == maximum
        for value in (0, maximum // 2, maximum):
            longer.setValue(value)
            painted = longer.handle_rect()
            native = control(longer, QStyle.SubControl.SC_ScrollBarSlider)
            assert (painted.top(), painted.height()) == (native.top(), native.height())
            assert groove.contains(painted)
            if value == 0:
                assert painted.top() == groove.top()
            if value == maximum:
                assert painted.bottom() == groove.bottom()


def test_enlarged_tail_is_draggable_and_both_endpoints_and_page_actions_work(qapp):
    with scrollbars(qapp) as (original, longer):
        old_end = original.handle_rect().bottom()
        point = QPoint(longer.handle_rect().center().x(), longer.handle_rect().bottom() - 2)
        assert point.y() > old_end
        option = QStyleOptionSlider()
        longer.initStyleOption(option)
        assert longer.style().hitTestComplexControl(QStyle.ComplexControl.CC_ScrollBar, option, point, longer) == QStyle.SubControl.SC_ScrollBarSlider
        for start, target, expected in ((point, QPoint(point.x(), 900), longer.maximum()),
                                        (None, QPoint(point.x(), -300), longer.minimum())):
            start = start or longer.handle_rect().center()
            QTest.mousePress(longer, Qt.MouseButton.LeftButton, pos=start)
            assert longer.isSliderDown()
            event = QMouseEvent(QEvent.Type.MouseMove, QPointF(target), QPointF(longer.mapToGlobal(target)),
                                Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(longer, event)
            QTest.mouseRelease(longer, Qt.MouseButton.LeftButton, pos=target)
            assert not longer.isSliderDown()
            assert longer.value() == expected
        longer.triggerAction(QAbstractSlider.SliderAction.SliderPageStepAdd)
        assert longer.value() == longer.pageStep() == 600


def test_thumb_tracks_resize_content_page_and_theme_without_restyling_on_scroll(qapp):
    class StyleEvents(QObject):
        count = 0

        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.StyleChange:
                self.count += 1
            return False

    with scrollbars(qapp) as (original, longer):
        for height, maximum, page in ((900, 3000, 900), (420, 7000, 420), (600, 2400, 600)):
            for bar in (original, longer):
                bar.resize(10, height)
                bar.setRange(0, maximum)
                bar.setPageStep(page)
                theme.refresh_widgets(bar)
            qapp.processEvents()
            assert longer.handle_rect().height() == round(original.handle_rect().height() * 1.1)
        probe = StyleEvents(longer)
        longer.installEventFilter(probe)
        for value in range(0, 2400, 60):
            longer.setValue(value)
            qapp.processEvents()
        assert probe.count == 0


@pytest.mark.parametrize('appearance', ['light', 'dark'])
def test_navigation_and_transcript_paint_the_same_thumb_width(window, qapp, appearance):
    window._preview_appearance(replace(window.preferences, theme=appearance), {'theme'})
    filler = QWidget()
    filler.setFixedHeight(2000)
    window.navigation_scroll.widget().layout().addWidget(filler)
    window.transcript.start_message('assistant', '\n\n'.join('一段较长的会话内容。' for _ in range(150)))
    settle(qapp)
    left = window.navigation_scroll.verticalScrollBar()
    right = window.transcript.verticalScrollBar()
    left_rect = control(left, QStyle.SubControl.SC_ScrollBarSlider)
    assert left.maximum() > 0 and right.maximum() > 0
    assert right.handle_rect().width() == RevealScrollBar.HANDLE_WIDTH
    # This pair of images also guards against a wider native hit rect masking
    # a thinner painted sidebar thumb, including fractional display scaling.
    window.navigation_sidebar._set_scrollbar_hover(True)
    QTest.qWait(RevealScrollBar.FADE_MS + 30)
    right._reveal = 1.
    right._handle_hovered = False
    for bar, rect in ((left, left_rect), (right, right.handle_rect())):
        image = bar.grab().toImage()
        ratio = image.devicePixelRatio()
        y = round(rect.center().y() * ratio)
        ink = theme.token_color('scrollbar')
        if appearance == 'light':
            assert ink.name() == '#cccccc'
        pixels = [x for x in range(image.width())
                  if image.pixelColor(x, y) == ink]
        # Fractional edges can occupy two partially blended pixels, excluded
        # from this count of fully opaque foreground pixels.
        assert abs(len(pixels) - RevealScrollBar.HANDLE_WIDTH * ratio) <= 1.5


@pytest.mark.parametrize('appearance', ['light', 'dark'])
def test_wallpaper_sidebar_has_no_scroll_track_outline(window, qapp, appearance):
    pytest.importorskip('codepulse_transparent_theme')
    from PySide6.QtGui import QColor, QPixmap

    window._apply_settings(replace(window.preferences, theme=appearance, wallpaper_effects_enabled=True),
                           changed_fields={'theme', 'wallpaper_effects_enabled'}, announce=False)
    window._wallpaper_motion._failed()
    background = QPixmap(80, 60)
    background.fill(QColor('#587b92'))
    window._background_pixmap = background
    window._background_cache_key = None
    filler = QWidget()
    filler.setFixedHeight(2000)
    window.navigation_scroll.widget().layout().addWidget(filler)
    QTest.qWait(500)  # finish the wallpaper crossfade before comparing pixels
    settle(qapp)
    sidebar = window.navigation_sidebar
    bar = window.navigation_scroll.verticalScrollBar()
    assert bar.maximum() > 0
    window.navigation_sidebar._set_scrollbar_hover(False)
    QTest.qWait(RevealScrollBar.FADE_MS + 30)
    image = window.grab().toImage()
    ratio = image.devicePixelRatio()
    y = bar.mapTo(window, QPoint(0, bar.height() // 2)).y()
    edge = round(sidebar.width() * ratio)
    reference = image.pixelColor(edge - round(16 * ratio), round(y * ratio))
    # The hidden thumb and its slot are clear. Dark navigation retains its
    # deliberate one-physical-pixel outer separator (#253448).
    divider = 1 if appearance == 'dark' else 0
    for x in range(edge - round(10 * ratio), edge - divider):
        assert image.pixelColor(x, round(y * ratio)) == reference
    window.navigation_sidebar._set_scrollbar_hover(True)
    QTest.qWait(RevealScrollBar.FADE_MS + 30)
    hovered = window.grab().toImage()
    handle = control(bar, QStyle.SubControl.SC_ScrollBarSlider)
    y = bar.mapTo(window, QPoint(0, handle.bottom() + 20)).y()
    for x in range(edge - round(10 * ratio), edge - divider):
        assert hovered.pixelColor(x, round(y * ratio)) == image.pixelColor(x, round(y * ratio))
    assert window.navigation_scroll.viewport().geometry().right() == window.navigation_scroll.contentsRect().right()
    start = bar.handle_rect().center()
    end = start + QPoint(0, 80)
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=start)
    event = QMouseEvent(QEvent.Type.MouseMove, QPointF(end), QPointF(bar.mapToGlobal(end)),
                       Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(bar, event)
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=end)
    assert bar.value() > 0


def test_reveal_scrollbar_draws_and_clicks_end_arrows(qapp):
    with scrollbars(qapp, height=300, maximum=1200, page=300) as (bar, _):
        up = bar.control_rect(QStyle.SubControl.SC_ScrollBarSubLine)
        down = bar.control_rect(QStyle.SubControl.SC_ScrollBarAddLine)
        assert up.height() == RevealScrollBar.ARROW_EXTENT
        assert down.height() == RevealScrollBar.ARROW_EXTENT
        assert up.bottom() < bar.handle_rect().top()
        assert down.top() > bar.handle_rect().bottom()

        bar._hovered = True
        bar._reveal = 1.0
        bar.setValue(600)
        qapp.processEvents()
        image = bar.grab().toImage()
        ratio = image.devicePixelRatio()
        handle_x = round(bar.handle_rect().center().x() * ratio)
        assert any(image.pixelColor(handle_x, y).alpha() > 0
                   for y in range(round(down.top() * ratio), round(down.bottom() * ratio) + 1))

        before = bar.value()
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=down.center())
        assert bar.value() > before
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=up.center())
        assert bar.value() == before


def test_scrollbar_overlay_bottom_inset_clears_rounded_panel_corner(qapp):
    from PySide6.QtWidgets import QScrollArea
    from codepulse.desktop.theme.desktop_scrollbars import install_reveal_scrollbars

    area = QScrollArea()
    area.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    area.resize(300, 240)
    content = QWidget()
    content.setFixedSize(260, 1200)
    area.setWidget(content)
    install_reveal_scrollbars(area, width=10, bottom_inset=8)
    area.show()
    qapp.processEvents()
    area._scrollbar_overlay.sync()
    try:
        vbar = area.verticalScrollBar()
        assert vbar.isVisible()
        assert vbar.geometry().bottom() == area.rect().bottom() - 8

        # Horizontal-only scrollbar also respects bottom_inset at the bottom-right corner.
        content.setFixedSize(1200, 180)
        qapp.processEvents()
        area._scrollbar_overlay.sync()
        hbar = area.horizontalScrollBar()
        assert hbar.isVisible()
        assert not vbar.isVisible()
        assert hbar.geometry().right() == area.rect().right() - 8
    finally:
        area.close()
        area.deleteLater()


def test_scoped_scrollbars_resist_surface_margin_cascade_and_clear_tracks(window, qapp):
    import asyncio
    from pathlib import Path
    from types import SimpleNamespace
    from codepulse.desktop.automation.desktop_automation import open_automation
    from codepulse.desktop.chat.desktop_approval import ApprovalCard
    from codepulse.desktop.chat.desktop_tool_details import shell_tool_card
    from codepulse.desktop.settings.desktop_plugins import open_plugins
    from codepulse.desktop.settings.quota_picker import QuotaPicker
    from codepulse.desktop.shell.desktop_usage import open_usage
    from codepulse.glass import surface

    # 1. Global glass surface defines matching horizontal scrollbar & corner rules.
    assert "QScrollBar:horizontal" in surface.STYLE
    assert "QAbstractScrollArea::corner" in surface.STYLE

    # 2. ApprovalCard & ShellOutput reset handle margin so glass surface's `margin: 0 3px` never crushes 6px bars to 0px.
    req = SimpleNamespace(
        tool_name="run_shell",
        content="\n".join(f"line {i}: echo hello" for i in range(40)),
        arguments={"command": "echo"},
        reason="long command",
    )
    loop = asyncio.new_event_loop()
    card = ApprovalCard(window, req, loop.create_future(), loop, lambda _: None)
    try:
        if hasattr(card, "_animation"):
            card._animation.stop()
        card.progress = 1.0
        card.relayout()
        card.show()
        card.details.verticalScrollBar().setValue(card.details.verticalScrollBar().maximum() // 2)
        qapp.processEvents()
        vbar = card.details.verticalScrollBar()
        assert vbar.isVisible()
        assert "margin:0;" in card.details.styleSheet()
        assert "add-page:vertical" in card.details.styleSheet()
        img = vbar.grab().toImage()
        cx = img.width() // 2
        assert any(img.pixelColor(cx, y).alpha() > 0 and img.pixelColor(cx, y) != theme.token_color("canvas")
                   for y in range(img.height()))
    finally:
        card.close()
        card.deleteLater()
        loop.close()

    sc = shell_tool_card({"command": "echo hi"}, "\n".join(f"out {i} " + "x" * 120 for i in range(40)),
                         failed=False, state="done", parent=window)
    try:
        sc.resize(500, 240)
        sc.show()
        qapp.processEvents()
        editor = sc.findChild(type(card.details))
        assert editor is not None
        assert "margin:0;" in editor.styleSheet()
    finally:
        sc.close()
        sc.deleteLater()

    # 3. QuotaPicker clears add-page/sub-page track background (no Win95 checkerboard dither).
    picker = QuotaPicker("gpt-4o")
    try:
        assert "add-page:vertical" in picker.styleSheet()
        assert "sub-page:vertical" in picker.styleSheet()
        assert "handle:vertical:hover" in picker.styleSheet()
    finally:
        picker.close()
        picker.deleteLater()

    # 4. Full-panel hub pages clear main_card's bottom-right rounded corner.
    open_usage(window)
    qapp.processEvents()
    usage = window.main_stack.currentWidget()
    assert usage.scroll._scrollbar_overlay._bottom_inset == 8

    open_plugins(window)
    qapp.processEvents()
    plugins = window.main_stack.currentWidget()
    assert plugins.catalog.scroll._scrollbar_overlay._bottom_inset == 8

    open_automation(window)
    qapp.processEvents()
    auto = window.main_stack.currentWidget()
    assert "margin:4px 0 12px 0;" in auto.styleSheet()
    assert "margin:0 2px;" in auto.styleSheet()

    # 5. site/index.html does not override ::-webkit-scrollbar with standard scrollbar-width/color on html.
    site_html = (Path(__file__).resolve().parent.parent / "site" / "index.html").read_text(encoding="utf-8")
    html_block = site_html.split("html {", 1)[1].split("}", 1)[0]
    assert "scrollbar-width:" not in html_block
    assert "scrollbar-color:" not in html_block
