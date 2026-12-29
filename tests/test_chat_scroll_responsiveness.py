"""Scrolling work stays local, with fresh geometry after real document changes."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QFont, QImage, QPainter, QTextCursor, QTextDocument
from PySide6.QtWidgets import QTextBrowser

from codepulse.desktop.workspace import desktop_tables
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ChatMessage, ChatTranscript, message_appearance_signature
from test_busy_chat_responsiveness import populate
from test_message_content_layout import qapp, window, settle  # noqa: F401


@pytest.mark.parametrize('ratio', [1.25, 1.5, 1.75])
def test_stream_scroll_reuses_frozen_pixels_only_and_matches_fresh_paint(qapp, ratio, monkeypatch):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.set_width(640)
    row.set_generating(True)
    row.show()
    row.append(('### 说明\n\n中文段落和 **强调**。\n\n- 第一条\n- 第二条\n\n'
                '| 维度 | 数量 |\n|---|---|\n| 甲 | 20 |\n\n') * 14)
    row.stream.flush()
    row.append('尚未结束')
    row.stream.flush()
    browser = row.body
    painter_spy = Mock(wraps=browser._paint_layers_onto)
    monkeypatch.setattr(browser, '_paint_layers_onto', painter_spy)

    def paint(y):
        width = browser.viewport().width()
        image = QImage(round(width * ratio), round(400 * ratio), QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(ratio)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            painter.translate(0, -y)
            browser._paint_partial_layer(painter, QRect(0, y, width, 400), ratio)
        return image

    paint(811)
    for y in (774, 813):
        row.append('新增尾部')
        row.stream.flush()
        painter_spy.reset_mock()
        scrolled = paint(y)
        assert sum(c.kwargs['clip_rect'].height() for c in painter_spy.call_args_list) < 50
        browser._prefix_layer = None
        assert scrolled == paint(y)

    cursor = QTextCursor(browser.document())
    cursor.insertText('前文发生了改变。' * 10)
    painter_spy.reset_mock()
    paint(813)
    assert painter_spy.call_args.kwargs['clip_rect'].height() >= 400
    cursor.select(QTextCursor.SelectionType.Document)
    browser.setTextCursor(cursor)
    paint(813)
    assert browser._prefix_layer is None
    cursor.clearSelection()
    browser.setTextCursor(cursor)
    row.set_generating(False)
    paint(813)
    painter_spy.reset_mock()
    completed = paint(792)
    assert sum(c.kwargs['clip_rect'].height() for c in painter_spy.call_args_list) < 30
    browser._prefix_layer = None
    assert completed == paint(792)
    row.set_width(520)
    painter_spy.reset_mock()
    paint(792)
    assert painter_spy.call_args.kwargs['clip_rect'].height() >= 400
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('tools', [0, 40])
def test_scrolling_unchanged_history_does_not_restyle_descendants(window, qapp, monkeypatch, tools):
    view, current = populate(window, qapp, tools=tools)
    view.set_busy(False)
    current.set_generating(False)
    settle(qapp)
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    settle(qapp)
    refresh = Mock(wraps=theme.refresh_widgets)
    monkeypatch.setattr(theme, 'refresh_widgets', refresh)
    for _ in range(8):
        bar.setValue(bar.value() - 60)
        qapp.processEvents()
    refresh.assert_not_called()
    assert all(row._appearance_signature == message_appearance_signature(view.appearance)
               for row in view._visible_messages())


@pytest.mark.parametrize('field,value,expects_theme_refresh', [
    ('stream_animation', False, False),
    ('show_elapsed', False, False),
    ('theme', 'dark', True),
])
def test_lazy_appearance_refresh_applies_a_changed_signature_once(window, qapp, monkeypatch, field, value,
                                                                   expects_theme_refresh):
    view, _ = populate(window, qapp, tools=0)
    view.verticalScrollBar().setValue(view.verticalScrollBar().maximum() // 2)
    settle(qapp)
    row = next(view._visible_messages())
    # Simulate an offscreen row becoming visible after its preference changed.
    if field == 'theme':
        sig = message_appearance_signature(view.appearance)
        other_theme = theme.DARK if sig[0] == theme.LIGHT else theme.LIGHT
        row._appearance_signature = (other_theme, *sig[1:])
    else:
        row._appearance_signature = message_appearance_signature(replace(view.appearance, **{field: value}))
    refresh = Mock(wraps=theme.refresh_widgets)
    apply_row = Mock(wraps=row.apply_appearance)
    monkeypatch.setattr(theme, 'refresh_widgets', refresh)
    monkeypatch.setattr(row, 'apply_appearance', apply_row)
    view._sync_visible_appearance()
    assert apply_row.call_count == 1
    assert refresh.call_count == (1 if expects_theme_refresh else 0)
    assert row._appearance_signature == message_appearance_signature(view.appearance)
    view._sync_visible_appearance()
    assert apply_row.call_count == 1
    assert refresh.call_count == (1 if expects_theme_refresh else 0)


def test_visible_row_lookup_reads_current_geometry_without_scanning_history():
    class Row:
        reads = 0

        def __init__(self, top):
            self.top = top

        def y(self):
            Row.reads += 1
            return self.top

        def height(self):
            Row.reads += 1
            return 80

    rows = [Row(index * 100) for index in range(5000)]
    position = 400000
    view = SimpleNamespace(messages=rows,
                           verticalScrollBar=lambda: SimpleNamespace(value=lambda: position),
                           viewport=lambda: SimpleNamespace(height=lambda: 500))
    for shift in (0, 37):
        for row in rows:
            row.top += shift
        expected = [row for row in rows if row.top + 80 >= position and row.top <= position + 500]
        Row.reads = 0
        assert list(ChatTranscript._visible_messages(view)) == expected
        assert Row.reads < 60


def table_document(count=1):
    document = QTextDocument()
    document.setHtml(''.join(
        '<p>Section</p><table><tr><td>Item</td><td>Status</td></tr>'
        '<tr><td>Page</td><td>Complete</td></tr></table><p>After</p>' for _ in range(count)))
    document.setTextWidth(600)
    desktop_tables.style_tables(document, document.defaultFont())
    document.documentLayout().documentSize()
    return document


def test_table_paint_only_measures_visible_tables_and_reuses_measurements(qapp, monkeypatch):
    document = table_document(100)
    browser = QTextBrowser()
    browser.resize(650, 500)
    browser.setDocument(document)
    table = list(desktop_tables.tables(document))[50]
    bounds, _, _ = desktop_tables.table_geometry(document, table)
    clip = QRectF(bounds.left(), bounds.top() + 2, bounds.width(), 5)
    measure = Mock(wraps=desktop_tables.table_geometry)
    monkeypatch.setattr(desktop_tables, 'table_geometry', measure)
    image = QImage(650, 40, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    with QPainter(image) as painter:
        painter.translate(0, -clip.top())
        desktop_tables.paint_tables(browser, painter, clip)
        assert measure.call_count == 1
        desktop_tables.paint_tables(browser, painter, clip)
        assert measure.call_count == 1
    assert measure.call_args.args[1] == table
    browser.close()


@pytest.mark.parametrize('change', ['text', 'width', 'font', 'padding', 'margin', 'insert'])
def test_cached_table_geometry_tracks_document_and_layout_changes(qapp, change):
    document = table_document(2)
    cache = desktop_tables._TablePaintGeometry(document)
    target = list(desktop_tables.tables(document))[-1]
    before = cache.geometry(document, target)[0]
    list(cache.visible_tables(document, QRectF(0, 0, 1000, 10000)))
    if change == 'text':
        cursor = target.cellAt(1, 0).firstCursorPosition()
        cursor.insertText('Wrapping changes the cell height. ' * 30)
    elif change == 'width':
        document.setTextWidth(340)
    elif change == 'font':
        font = QFont(document.defaultFont())
        font.setPointSizeF(font.pointSizeF() + 10)
        document.setDefaultFont(font)
    elif change == 'padding':
        fmt = target.format()
        fmt.setCellPadding(fmt.cellPadding() + 12)
        target.setFormat(fmt)
    elif change == 'margin':
        document.setDocumentMargin(30)
    else:
        cursor = QTextCursor(document)
        cursor.insertText('New content before the tables.\n' * 20)
    document.documentLayout().documentSize()
    expected = desktop_tables.table_geometry(document, target)
    actual = cache.geometry(document, target)
    assert actual == expected
    assert actual[0] != before
    # Painting translates its copy; the next paint must retain document coordinates.
    actual[0].translate(10, 20)
    assert cache.geometry(document, target) == expected
    bounds = expected[0]
    assert target in list(cache.visible_tables(document, bounds))


def test_nested_table_visibility_keeps_overlapping_parent_bounds(qapp):
    document = QTextDocument()
    document.setHtml('<table><tr><td>Parent<table><tr><td>Nested</td></tr></table>'
                     '<p>' + 'Tail<br>' * 20 + '</p></td></tr></table>')
    document.setTextWidth(600)
    desktop_tables.style_tables(document, document.defaultFont())
    document.documentLayout().documentSize()
    all_tables = list(desktop_tables.tables(document))
    parent, nested = all_tables
    clip = document.documentLayout().frameBoundingRect(nested)
    cache = desktop_tables._TablePaintGeometry(document)
    assert set(cache.visible_tables(document, clip)) == {parent, nested}


def test_replacing_browser_document_does_not_reuse_the_previous_table_cache(qapp):
    browser = QTextBrowser()
    browser.resize(650, 500)
    image = QImage(650, 500, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    documents = [table_document(), table_document(2)]
    for document in documents:
        browser.setDocument(document)
        with QPainter(image) as painter:
            desktop_tables.paint_tables(browser, painter)
        cache = document._codepulse_table_paint_geometry
        assert cache.parent() == document
        assert cache.entries
        assert list(cache.visible_tables(document, QRectF(0, 0, 1000, 10000))) == list(desktop_tables.tables(document))
    assert documents[0]._codepulse_table_paint_geometry is not documents[1]._codepulse_table_paint_geometry
    browser.close()


@pytest.mark.parametrize('animated', [False, True])
def test_wallpaper_edge_bands_match_transparent_viewport_and_do_not_scroll_the_backdrop(window, qapp, tmp_path, animated):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QColor, QLinearGradient, QPixmap
    from PySide6.QtWidgets import QLabel
    from codepulse.desktop.theme.desktop_background_state import apply_saved_background

    picture = QPixmap(400, 500)
    with QPainter(picture) as painter:
        gradient = QLinearGradient(0, 0, 400, 500)
        gradient.setColorAt(0, QColor('#205477'))
        gradient.setColorAt(1, QColor('#bc9270'))
        painter.fillRect(picture.rect(), gradient)
    path = tmp_path / 'wallpaper.png'
    assert picture.save(str(path))
    window._settings.setValue('background_image', str(path))
    assert apply_saved_background(window)
    if animated:
        pytest.importorskip('codepulse_transparent_theme')
        window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=True),
                               changed_fields={'wallpaper_effects_enabled'}, announce=False)
        # Compare the two compositors against one fixed frame. A playing video
        # can deliver a new background between the two window grabs.
        window._wallpaper_motion._failed()
    window._background_fade_start = 0.
    view = window.transcript
    stripe = QLabel(view.content)
    stripe.setStyleSheet('background:#c44750')
    stripe.setFixedHeight(2400)
    view.rows.addWidget(stripe)
    settle(qapp)
    view._scroll_timer.stop()
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    qapp.processEvents()
    assert view._local_backdrop
    assert view.viewport().graphicsEffect() is None
    origin = view.viewport().mapTo(window, QPoint())
    height = view.viewport().height()

    def samples():
        image = window.grab().toImage()
        ratio = image.devicePixelRatio()
        x = round((origin.x() + view.viewport().width() / 2) * ratio)
        return [image.pixelColor(x, round((origin.y() + y) * ratio))
                for y in (2, 12, 24, 40, height // 2, height - 3, height - 13, height - 25, height - 41)]

    overlay = samples()
    bar.setValue(bar.value() + 80)
    qapp.processEvents()
    assert samples() == overlay  # Wallpaper coordinates stay fixed during scrolling.
    # Compare against the old transparent viewport and full alpha-mask path.
    view._local_backdrop = False
    view.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
    view._top_fade.hide()
    view._bottom_fade.hide()
    view._apply_edge_fade_mask(height, True, True)
    view.viewport().update()
    qapp.processEvents()
    masked = samples()
    # Full-height QGraphicsOpacityEffect masks quantize the bottom stop
    # slightly differently across viewport heights and fractional DPI.
    for actual, expected in zip(overlay, masked):
        assert max(abs(a - b) for a, b in zip(actual.getRgb(), expected.getRgb())) <= 16, (
            [color.getRgb() for color in overlay], [color.getRgb() for color in masked])


def test_cached_chat_ground_tracks_frames_resize_and_appearance(window, qapp, tmp_path):
    from PySide6.QtGui import QColor, QPixmap
    from codepulse.desktop.theme.desktop_background_state import apply_saved_background

    picture = QPixmap(400, 500)
    picture.fill(QColor('#205477'))
    path = tmp_path / 'ground.png'
    assert picture.save(str(path))
    window._settings.setValue('background_image', str(path))
    assert apply_saved_background(window)
    window._background_fade_start = 0.
    view = window.transcript
    view.start_message('assistant', 'A long scrolling reply.\n\n' * 150)
    settle(qapp)
    view._scroll_timer.stop()
    bar = view.verticalScrollBar()
    viewport = view.viewport()
    bar.setValue(bar.maximum() // 2)
    settle(qapp)
    original = viewport.ground().cacheKey()
    for delta in (-80, -80, 120, 40):
        bar.setValue(bar.value() + delta)
        qapp.processEvents()
        assert viewport.ground().cacheKey() == original

    old_pixel = viewport.ground().toImage().pixelColor(100, 100)
    picture.fill(QColor('#dba979'))
    # Exercise the same surface invalidation as the video pipeline; the
    # opaque viewport must not retain the old wallpaper after a new frame.
    window._background_pixmap = picture
    window._background_cache_key = None
    window._refresh_background_surfaces()
    settle(qapp)
    updated = viewport.ground().cacheKey()
    assert updated != original
    assert viewport.ground().toImage().pixelColor(100, 100) != old_pixel

    window.resize(window.width() + 110, window.height() + 70)
    settle(qapp)
    resized = viewport.ground().cacheKey()
    assert resized != updated
    ground_size = viewport.ground().deviceIndependentSize()
    assert abs(ground_size.width() - viewport.width()) < 1.0
    assert abs(ground_size.height() - viewport.height()) < 1.0
    assert ground_size.width() >= viewport.width() and ground_size.height() >= viewport.height()
    window._preview_appearance(replace(window.preferences, glass_opacity=20), {'glass_opacity'})
    settle(qapp)
    assert viewport.ground().cacheKey() != resized

    viewport.hide()
    assert viewport._ground is None  # Cached sessions release the large bitmap.


def test_scrolling_with_hidden_scrollbar_skips_ancestor_repaints(window, qapp, tmp_path):
    from PySide6.QtCore import QEvent, QObject
    from PySide6.QtGui import QColor, QPixmap
    from codepulse.desktop.theme.desktop_background_state import apply_saved_background

    picture = QPixmap(400, 500)
    picture.fill(QColor('#205477'))
    path = tmp_path / 'bg.png'
    assert picture.save(str(path))
    window._settings.setValue('background_image', str(path))
    assert apply_saved_background(window)
    window._background_fade_start = 0.0

    view = window.transcript
    view.start_message('assistant', 'Scroll occlusion check.\n\n' * 120)
    settle(qapp)
    view._scroll_timer.stop()
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    settle(qapp)
    assert view.viewport().graphicsEffect() is None
    assert not bar.updatesEnabled()

    ancestors = {window, window.main_panel_shell, window.main_panel, window.stage, view}
    repainted = []

    class PaintSpy(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Paint and watched in ancestors:
                repainted.append(type(watched).__name__)
            return False

    spy = PaintSpy()
    qapp.installEventFilter(spy)
    try:
        for _ in range(4):
            bar.setValue(bar.value() - 30)
            qapp.processEvents()
    finally:
        qapp.removeEventFilter(spy)
    assert not repainted, f'Unexpected ancestor repaints during scroll: {repainted}'


def test_fractional_dpi_viewport_ground_covers_every_edge_pixel(window, qapp):
    from PySide6.QtCore import QPoint

    window._apply_settings(replace(window.preferences, theme='dark'),
                           changed_fields={'theme'}, announce=False)
    window.resize(1280, 850)
    view = window.transcript
    view.start_message('user', '右边缘像素对齐检查')
    view.start_message('assistant', '正文对齐检查。\n\n' * 60)
    settle(qapp)
    view._scroll_timer.stop()
    view.verticalScrollBar().setValue(view.verticalScrollBar().maximum() // 2)
    settle(qapp)

    vp = view.viewport()
    image = window.grab().toImage()
    ratio = image.devicePixelRatio()
    origin = vp.mapTo(window, QPoint())
    x0 = round(origin.x() * ratio)
    y0 = round(origin.y() * ratio)
    x1 = round((origin.x() + vp.width()) * ratio) - 1
    y1 = round((origin.y() + vp.height()) * ratio) - 1
    assert all(image.pixelColor(x1, y).alpha() == 255 for y in range(y0, y1 + 1))
    assert all(image.pixelColor(x, y1).alpha() == 255 for x in range(x0, x1 + 1))


def test_hover_link_reuses_browser_paint_cache_without_rerasterizing(window, qapp, monkeypatch):
    """Hovering a link while scrolling must overlay the underline on cached pixels, not wipe _paint_cache."""
    view = window.transcript
    msg = view.start_message('assistant', '点击链接 [文档](https://example.com/doc) 继续查看。\n\n' + '正文段落。\n\n' * 6)
    msg.stream.finish()
    settle(qapp)

    browser = msg.body
    first_pixmap = browser._cached_browser_pixmap()
    assert first_pixmap is not None

    paint_layers = Mock(wraps=browser._paint_layers_onto)
    monkeypatch.setattr(browser, '_paint_layers_onto', paint_layers)

    # Locate the link fragment and simulate hovering over it.
    doc = browser.document()
    block = doc.begin()
    link_pos = None
    while block.isValid() and link_pos is None:
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid() and frag.charFormat().isAnchor():
                link_pos = frag.position()
                break
            it += 1
        block = block.next()
    assert link_pos is not None
    span = browser._link_span_at(link_pos)
    assert span is not None

    browser._set_hover_link(span)
    assert browser._hover_link is not None
    assert browser._cached_browser_pixmap() is first_pixmap
    browser.viewport().repaint()
    qapp.processEvents()
    paint_layers.assert_not_called()

    browser._set_hover_link(None)
    assert browser._cached_browser_pixmap() is first_pixmap


def test_scroll_step_quantum_aligns_fractional_dpi_and_lands_exact_target():
    """Intermediate wheel frames quantize to physical pixels on fractional DPI while landing exact target."""
    from types import SimpleNamespace
    from codepulse.desktop.theme.desktop_smooth_scroll import _scroll_step_quantum

    assert _scroll_step_quantum(SimpleNamespace(devicePixelRatioF=lambda: 1.0)) == 1
    assert _scroll_step_quantum(SimpleNamespace(devicePixelRatioF=lambda: 2.0)) == 1
    assert _scroll_step_quantum(SimpleNamespace(devicePixelRatioF=lambda: 1.5)) == 2
    assert _scroll_step_quantum(SimpleNamespace(devicePixelRatioF=lambda: 1.25)) == 4
    assert _scroll_step_quantum(SimpleNamespace(devicePixelRatioF=lambda: 1.75)) == 4


def test_transcript_wheel_interval_recovers_after_transient_stall(window, qapp, monkeypatch):
    """A single slow tick with a live web preview must not ratchet the wheel timer permanently."""
    view = window.transcript
    wheel = view._wheel_scroll
    monkeypatch.setattr(wheel, '_has_live_web_preview', lambda: True)
    # Simulate a transient 12ms overshoot above the 16ms schedule, then healthy frames.
    wheel._overshoot_ema_ms = 12.0
    backed_off = wheel._frame_interval()
    assert 16 <= backed_off <= 22

    # Subsequent on-time frames decay overshoot smoothly back to the 16ms floor.
    for _ in range(10):
        wheel._overshoot_ema_ms *= 0.65
    assert wheel._frame_interval() == 16


def test_solid_theme_scroll_keeps_edge_fades_visible_and_preserves_scroll_blit(window, qapp):
    """Solid themes keep edge fades visible during scrollbar drag and wheel scroll while preserving scroll-blit."""
    from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    view = window.transcript
    with view.restore_batch():
        for i in range(12):
            view.start_message('user', f'问题 {i}')
            a = view.start_message('assistant', '长正文内容。\n\n' * 6)
            a.stream.finish()
    settle(qapp)
    view._scroll_timer.stop()
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    settle(qapp)

    vp = view.viewport()
    assert view._opaque_content is True
    assert view.content.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) is True
    assert view._top_fade.parentWidget() is view.content
    assert view._bottom_fade.parentWidget() is view.content
    assert view._top_fade.isVisible() is True
    assert view._bottom_fade.isVisible() is True

    # Dismiss any transient theme-change toast so it doesn't overlap the viewport during blit check.
    toast = getattr(window, 'status_toast', None)
    if toast is not None:
        toast.hide()
        qapp.processEvents()

    # Pressing and holding the scrollbar thumb must NOT hide either edge fade.
    bar.setSliderDown(True)
    bar.sliderPressed.emit()
    qapp.processEvents()
    assert view._top_fade.isVisible() is True
    assert view._bottom_fade.isVisible() is True

    # Dragging the scrollbar must keep both fades pinned to the viewport edges
    # and still use Qt's backing-store scroll-blit (repainting only edge strips).
    painted_heights = []

    class PaintSpy(QObject):
        def eventFilter(self, watched, event):
            if watched is view.content and event.type() == QEvent.Type.Paint:
                painted_heights.append(sum(rect.height() for rect in event.region()))
            return False

    spy = PaintSpy()
    view.content.installEventFilter(spy)
    try:
        # Warm one paint pass, then measure steady-state drag steps.
        bar.setValue(bar.value() + 24)
        qapp.processEvents()
        painted_heights.clear()

        for delta in (24, -24):
            painted_heights.clear()
            bar.setValue(bar.value() + delta)
            qapp.processEvents()
            assert view._top_fade.isVisible() is True
            assert view._bottom_fade.isVisible() is True
            assert view._top_fade.mapTo(vp, QPoint()) == QPoint(0, 0)
            assert view._bottom_fade.mapTo(vp, QPoint()) == QPoint(0, vp.height() - view._bottom_fade.height())
            assert painted_heights and max(painted_heights) < vp.height() // 2
    finally:
        view.content.removeEventFilter(spy)
        bar.setSliderDown(False)
        bar.sliderReleased.emit()
        qapp.processEvents()

    # Wheel scrolling must also keep both edge fades continuously visible.
    center = QPointF(vp.rect().center())
    ev = QWheelEvent(
        center, QPointF(vp.mapToGlobal(center.toPoint())),
        QPoint(0, 0), QPoint(0, 120),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False,
    )
    QApplication.sendEvent(vp, ev)
    assert view._top_fade.isVisible() is True
    assert view._bottom_fade.isVisible() is True

    QTest.qWait(220)
    qapp.processEvents()
    assert view._top_fade.isVisible() is True
    assert view._bottom_fade.isVisible() is True
    assert view._top_fade.mapTo(vp, QPoint()) == QPoint(0, 0)
    assert view._bottom_fade.mapTo(vp, QPoint()) == QPoint(0, vp.height() - view._bottom_fade.height())

    # Boundary visibility stays accurate.
    bar.setValue(bar.minimum())
    qapp.processEvents()
    assert view._top_fade.isVisible() is False
    assert view._bottom_fade.isVisible() is True
    bar.setValue(bar.maximum())
    qapp.processEvents()
    assert view._top_fade.isVisible() is True
    assert view._bottom_fade.isVisible() is False

