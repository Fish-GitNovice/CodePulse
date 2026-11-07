"""File tools render their captured source, independent of diagnostic JSON."""
from PySide6.QtWidgets import QApplication

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_file_preview import FileReadPreview, snapshot_lines
from test_readable_tool_details import record_factory  # noqa: F401
from test_desktop_redesign import app, window  # noqa: F401


def test_numbered_snapshot_preserves_indent_and_original_numbers():
    rows, truncated = snapshot_lines('  2740\t    dialog.open()\n  2741\t\treturn True\n[truncated]', {})
    assert rows == [(2740, '    dialog.open()'), (2741, '\treturn True')]
    assert truncated
    assert snapshot_lines('（空文件）', {}) == ([], False)
    assert snapshot_lines('first\nsecond', {'start_line': 40})[0] == [(40, 'first'), (41, 'second')]


def test_read_pagination_hint_is_not_treated_as_source_code():
    output = '   200\treturn value\n[truncated] 下一页：offset=201，limit=200'
    assert snapshot_lines(output, {'offset': 200}) == ([(200, 'return value')], True)
    assert snapshot_lines('value\nother', {'offset': 40}) == ([(40, 'value'), (41, 'other')], False)
    assert snapshot_lines('（空文件或已到文件末尾）', {}) == ([], False)


def test_long_line_preview_keeps_full_copy_without_coloring_the_whole_line(record_factory):
    from codepulse.desktop.workspace.desktop_file_preview import MAX_HIGHLIGHT_CHARS
    source = 'const value=123; ' * 6000
    record = record_factory('read', {'path': 'packed.js'}, '1\t' + source)
    card = record._card
    assert card.code.toPlainText() == source
    QApplication.processEvents()
    ranges = card.code.document().firstBlock().layout().formats()
    assert ranges and max(item.start + item.length for item in ranges) <= MAX_HIGHLIGHT_CHARS
    card.copy_button.click()
    assert QApplication.clipboard().text() == source


def test_long_file_shows_every_captured_line_in_a_bounded_scroll_view(record_factory, tmp_path):
    path = tmp_path / 'snapshot.py'
    path.write_text('different current content', encoding='utf-8')
    lines = ['def saved_function():'] + [f'    item_{index} = {index}' for index in range(1, 40)]
    output = '\n'.join(f'{2740 + index:6d}\t{line}' for index, line in enumerate(lines))
    record = record_factory('read', {'path': str(path)}, output)
    card = record._card
    assert isinstance(card, FileReadPreview)
    assert card.language.text() == 'py' and card.path_label.text() == str(path)
    assert card.code.line_numbers == list(range(2740, 2780))
    assert card.code.toPlainText() == '\n'.join(lines) and card.code.isReadOnly()
    assert not hasattr(card, 'expand_button')
    QApplication.processEvents()
    height = card.code.height()
    assert height <= 280
    bar = card.code.verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum())
    QApplication.processEvents()
    assert card.code.firstVisibleBlock().blockNumber() > 0
    assert card.code.height() == height
    assert not record.content.isVisible()
    card.copy_button.click()
    assert QApplication.clipboard().text() == '\n'.join(lines)
    assert not hasattr(record, 'raw_button') and not record.content.isVisible()


def test_long_read_uses_shared_overlay_bars_without_a_native_bottom_row(record_factory):
    from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar
    output = '\n'.join(f'{i + 1}\t' + 'long_content ' * 100 for i in range(80))
    card = record_factory('read', {'path': 'wide.txt'}, output)._card
    for _ in range(3):
        QApplication.processEvents()
    code = card.code
    vertical, horizontal = code.verticalScrollBar(), code.horizontalScrollBar()
    assert isinstance(vertical, RevealScrollBar) and isinstance(horizontal, RevealScrollBar)
    assert vertical.maximum() > 0 and horizontal.maximum() > 0
    assert code.height() == 280
    assert vertical.geometry().right() == code.viewport().geometry().right()
    assert horizontal.geometry().bottom() == code.viewport().geometry().bottom()
    assert horizontal.sizeHint().height() == 0


def test_syntax_palette_follows_theme_and_unicode_offsets(record_factory):
    record = record_factory('read', {'path': 'source.py'}, "1\t'😀'; return 1\n2\t@contextmanager")
    card = record._card
    for mode in ('dark', 'light'):
        theme.set_theme(mode)
        card.apply_theme()
        QApplication.processEvents()
        ranges = card.code.document().firstBlock().layout().formats()
        assert any(item.start == 6 and item.format.foreground().color() == theme.token_color('code_keyword')
                   for item in ranges)


def test_json_file_is_source_code_and_failed_reads_are_plain_errors(record_factory):
    record = record_factory('read', {'path': 'settings.json'}, '1\t{\n2\t  "enabled": true\n3\t}')
    assert isinstance(record._card, FileReadPreview)
    assert record._card.code.toPlainText() == '{\n  "enabled": true\n}'
    assert not hasattr(record._card, 'expand_button')
    failed = record_factory('read', {'path': 'missing.py'}, '文件不存在', failed=True)
    assert not isinstance(failed._card, FileReadPreview)
    assert not failed.content.isVisible()


def test_expanded_file_fonts_follow_shared_detail_style_and_live_settings(record_factory):
    from PySide6.QtGui import QFontInfo, QFontMetricsF
    from PySide6.QtWidgets import QLabel
    from codepulse.desktop.theme.desktop_scaling import apply_font_size
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.chat.desktop_tool_style import DETAIL_FONT_SIZE

    output = '\n'.join(f'{1000 + i}\t    RiskGuard_{i} = {i}' for i in range(30)) + '\n[truncated]'
    record = record_factory('read', {'path': 'C:/项目/RiskGuard.md'}, output)
    card = record._card
    source = card.code.toPlainText()
    numbers = list(card.code.line_numbers)
    try:
        for size in (12, 15, 24, 14):
            apply_font_size(record, size)
            card.apply_theme()
            QApplication.processEvents()
            fonts = [widget.font() for widget in card.findChildren(QLabel) if widget.text()]
            fonts.extend((card.code.font(), card.code.document().defaultFont()))
            for font in fonts:
                assert font.pixelSize() == typography.ui_px(DETAIL_FONT_SIZE)
                assert QFontInfo(font).family() == QFontInfo(card.code.font()).family()
                assert QFontMetricsF(font).tightBoundingRect('RiskGuard') == QFontMetricsF(card.code.font()).tightBoundingRect('RiskGuard')
            assert card.code.tabStopDistance() == card.code.fontMetrics().horizontalAdvance(' ') * 4
            assert card.code.gutter_width >= card.code.fontMetrics().horizontalAdvance('9') * 4 + 22
            assert card.code.toPlainText() == source
            assert card.code.line_numbers == numbers
        fresh = record_factory('read', {'path': 'RiskGuard.md'}, output)._card
        assert fresh.path_label.font().pixelSize() == fresh.code.font().pixelSize() == typography.ui_px(DETAIL_FONT_SIZE)
    finally:
        apply_font_size(record, typography.BODY_SIZE)


def test_open_file_preview_follows_the_real_window_theme_and_narrow_layout(window, app):
    from codepulse.agent import ToolPhase, ToolEvent
    from codepulse.tool import Result
    window._set_chat_mode(True)
    row = window._start_message('assistant')
    row.stream.tool(ToolEvent('read', 'read', {'path': 'src/example.py'}, ToolPhase.END,
                             Result('1\tdef example():\n2\t    return 42')), immediate=True)
    row.append('读取完成。')
    row.activity.finish(elapsed_seconds=3)
    row.activity.summary_toggle.click()
    row.activity.activities_toggle.click()
    record = row.activity.records['read']
    record.toggle.click()
    card = record._card
    for mode in ('dark', 'light'):
        window.apply_theme(mode)
        window.resize(940, 640)
        app.processEvents()
        assert card.isVisible() and not record.content.isVisible()
        assert card.code.width() <= card.width()
        assert row.body.isVisible()
        formats = card.code.document().firstBlock().layout().formats()
        assert any(item.format.foreground().color() == theme.token_color('code_keyword') for item in formats)
