"""Scrolling work stays local, with fresh geometry after real document changes."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QRectF
from PySide6.QtGui import QFont, QImage, QPainter, QTextCursor, QTextDocument
from PySide6.QtWidgets import QTextBrowser

from codepulse.desktop.workspace import desktop_tables
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ChatTranscript, message_appearance_signature
from test_busy_chat_responsiveness import populate
from test_message_content_layout import qapp, window, settle  # noqa: F401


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
    # At fractional DPR Qt quantizes the full-height alpha mask and the short
    # edge gradient differently (less than one physical pixel at 150% scaling).
    for actual, expected in zip(overlay, masked):
        assert max(abs(a - b) for a, b in zip(actual.getRgb(), expected.getRgb())) <= 6, (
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
