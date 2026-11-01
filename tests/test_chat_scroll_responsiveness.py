"""Scrolling work stays local, with fresh geometry after real document changes."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QRectF
from PySide6.QtGui import QFont, QImage, QPainter, QTextCursor, QTextDocument
from PySide6.QtWidgets import QTextBrowser

from codepulse import desktop_tables, desktop_theme as theme
from codepulse.desktop_chat import ChatTranscript, message_appearance_signature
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


@pytest.mark.parametrize('field,value', [('stream_animation', False), ('show_elapsed', False)])
def test_lazy_appearance_refresh_applies_a_changed_signature_once(window, qapp, monkeypatch, field, value):
    view, _ = populate(window, qapp, tools=0)
    view.verticalScrollBar().setValue(view.verticalScrollBar().maximum() // 2)
    settle(qapp)
    row = next(view._visible_messages())
    # Simulate an offscreen row becoming visible after its preference changed.
    row._appearance_signature = message_appearance_signature(replace(view.appearance, **{field: value}))
    refresh = Mock(wraps=theme.refresh_widgets)
    monkeypatch.setattr(theme, 'refresh_widgets', refresh)
    view._sync_visible_appearance()
    assert refresh.call_count == 1
    assert row._appearance_signature == message_appearance_signature(view.appearance)
    view._sync_visible_appearance()
    assert refresh.call_count == 1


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
