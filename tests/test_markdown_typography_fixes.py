"""Regression tests for CJK Markdown rendering, fences, links, tables, and TUI."""
from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QTextDocument
from PySide6.QtWidgets import QApplication, QTextBrowser
from rich.console import Console

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.desktop.chat.desktop_markdown import (
    preserve_quote_lines, set_prepared_markdown, style_markdown,
)
from codepulse.desktop.chat.desktop_stream import ReasoningMarkdown
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import text_font
from codepulse.desktop.workspace.desktop_tables import table_clipboard, tables
from codepulse.sessions_codec import _preview_text
from codepulse.stream_markdown import (
    PlainLabelStream, fence_blocks, fence_tail, plain_response_labels,
    prepare_cjk_markdown, splitStable, stable_cut,
)
from codepulse.tui.view import CodePulseMarkdown


def _render_chat(source: str, *, streamed: bool = False, root=None) -> ChatMessage:
    app = QApplication.instance() or QApplication([])
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(860)
    if root is not None:
        row.artifact_root = root
    if streamed:
        row.set_generating(True)
        for offset in range(0, len(source), 9):
            row.append(source[offset:offset + 9])
            row.stream.flush()
    else:
        row.append(source)
    row.stream.finish()
    row.set_generating(False)
    for _ in range(4):
        app.processEvents()
    return row


def _all_fragments(doc: QTextDocument):
    result = []
    block = doc.firstBlock()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid():
                result.append((frag.text(), frag.charFormat()))
            it += 1
        block = block.next()
    return result


def _anchors(doc: QTextDocument):
    return [(text, fmt.anchorHref()) for text, fmt in _all_fragments(doc) if fmt.isAnchor()]


@pytest.mark.parametrize('streamed', [False, True])
@pytest.mark.parametrize('source,expected_plain,target,check', [
    ('因为**"发布"这个词是有仪式的**——发布会', '因为"发布"这个词是有仪式的——发布会', '"发布"这个词是有仪式的', 'bold'),
    ('因为**“发布”这个词是有仪式的**——发布会', '因为“发布”这个词是有仪式的——发布会', '“发布”这个词是有仪式的', 'bold'),
    ('因为**「发布」这个词是有仪式的**——发布会', '因为「发布」这个词是有仪式的——发布会', '「发布」这个词是有仪式的', 'bold'),
    ('这是**（测试）内容**后面', '这是（测试）内容后面', '（测试）内容', 'bold'),
    ('这是**内容（测试）**后面', '这是内容（测试）后面', '内容（测试）', 'bold'),
    ('价格**$100**元', '价格$100元', '$100', 'bold'),
    ('直接调用**`run_task()`**方法', '直接调用run_task()方法', 'run_task()', 'code'),
    ('因为*"发布"*后面', '因为"发布"后面', '"发布"', 'italic'),
    ('因为***"重要"***内容', '因为"重要"内容', '"重要"', 'bold_italic'),
    ('因为~~"旧方案"~~改了', '因为"旧方案"改了', '"旧方案"', 'strike'),
    ('这是~~旧方案~~后面', '这是旧方案后面', '旧方案', 'strike'),
    ('这是~~内容（旧）~~后面', '这是内容（旧）后面', '内容（旧）', 'strike'),
    ('中文__加粗__中文', '中文加粗中文', '加粗', 'bold'),
    ('因为**[链接](https://example.com)**后面', '因为链接后面', '链接', 'bold'),
    ('因为**[文档](https://example.com/a*b*c)**后面', '因为文档后面', '文档', 'bold'),
    ('因为***"重要"*的**内容', '因为"重要"的内容', '"重要"', 'bold_italic'),
    ('这是**前面*"强调"*后面**结束', '这是前面"强调"后面结束', '"强调"', 'bold_italic'),
])
def test_cjk_punctuation_emphasis_renders_cleanly_in_chat_and_tui(
    streamed, source, expected_plain, target, check,
):
    row = _render_chat(source, streamed=streamed)
    try:
        assert row.body.toPlainText() == expected_plain
        doc = row.body.document()
        cursor = doc.find(target)
        assert not cursor.isNull(), target
        fmt = cursor.charFormat()
        if check == 'bold':
            assert fmt.fontWeight() >= 600
        elif check == 'italic':
            assert fmt.fontItalic()
        elif check == 'bold_italic':
            assert fmt.fontWeight() >= 600 and fmt.fontItalic()
        elif check == 'strike':
            assert fmt.fontStrikeOut()
        elif check == 'underline':
            assert fmt.fontUnderline()
        elif check == 'code':
            assert fmt.fontFixedPitch()
            assert fmt.foreground().color() == theme.token_color('inline_code_accent')
    finally:
        row.close()
        row.deleteLater()

    if not streamed:
        console = Console(record=True, width=100)
        console.print(CodePulseMarkdown(source))
        assert console.export_text().strip() == expected_plain


def test_cjk_delimiter_guard_leaves_ascii_math_and_dunders_untouched():
    src = '计算 a*(b+c)*d 和 foo__init__bar 以及 `**literal**` 与 https://example.com/~u/a__b'
    prepared, sentinel = prepare_cjk_markdown(src)
    assert sentinel is None
    assert prepared == src


def test_single_cjk_character_bold_preserved_outside_code_connectors():
    row = _render_chat('在**不**改动接口的前提下，重点是**快**。')
    try:
        doc = row.body.document()
        assert doc.find('不').charFormat().fontWeight() >= 600
        assert doc.find('快').charFormat().fontWeight() >= 600
    finally:
        row.close()
        row.deleteLater()


def test_table_br_renders_as_line_break_in_chat_preview_clipboard_and_tui():
    src = '| 列1 | 列2 |\n| --- | --- |\n| 第一行<br>第二行 | `a<br>b` |\n'
    row = _render_chat(src)
    try:
        doc = row.body.document()
        tbl, = list(tables(doc))
        cell_plain = tbl.cellAt(1, 0).firstCursorPosition().block().text()
        assert cell_plain == '第一行\u2028第二行'
        assert tbl.cellAt(1, 1).firstCursorPosition().block().text() == 'a<br>b'
        mime = table_clipboard(tbl)
        assert '<br>' in mime.html()
        assert '第一行 第二行' in mime.text()
    finally:
        row.close()
        row.deleteLater()

    preview = QTextDocument()
    set_prepared_markdown(preview, preserve_quote_lines(src))
    style_markdown(preview)
    assert '<br>' not in preview.toPlainText().splitlines()[3]
    assert 'a<br>b' in preview.toPlainText()

    console = Console(record=True, width=80)
    console.print(CodePulseMarkdown(src))
    rendered = console.export_text()
    assert '第一行' in rendered and '第二行' in rendered
    assert 'a<br>b' in rendered
    assert '第一行<br>' not in rendered


def test_tui_preserves_generic_angle_brackets():
    src = '泛型 List<String> 和 Map<String, int> 以及 <T> 参数'
    console = Console(record=True, width=100)
    console.print(CodePulseMarkdown(src))
    assert console.export_text().strip() == src


@pytest.mark.parametrize('streamed', [False, True])
@pytest.mark.parametrize('source,expected_lines', [
    ('示例：\n\n~~~python\ndef foo():\n\n    return 42\n~~~\n', 'def foo():\n\n    return 42'),
    ('说明：\n\n  ```python\n  x = 1\n\n  y = 2\n  ```\n', 'x = 1\n\ny = 2'),
    ('```python\n\ndef f():\n    pass\n```\n', 'def f():\n    pass'),
])
def test_tilde_indented_and_leading_blank_fences_keep_cards_and_copy(streamed, source, expected_lines):
    row = _render_chat(source, streamed=streamed)
    try:
        framed = row._framed_code_blocks()
        assert len(framed) == 1
        assert len(row.body._code_cards) == 1
        assert len(row.body._inline_codes) == 0
        assert expected_lines in row.body.toPlainText()
        assert row._code_buttons[0]._code_text == expected_lines
    finally:
        row.close()
        row.deleteLater()


def test_stream_markdown_fence_helpers_support_tilde_and_reject_backtick_info():
    assert fence_blocks('~~~py\na = 1\n~~~\n') == [('py', ['a = 1'])]
    assert fence_tail('~~~py\na = 1\n~~~') == ('py', 'a = 1', True)
    assert stable_cut('~~~py\na = 1\n\nb = 2\n') == 0
    assert splitStable('正文\n~~~py\na = 1\n') == ('正文\n', '~~~py\na = 1\n')
    assert fence_blocks('```foo`bar\nhello\n', include_open=True) == []


def test_nested_fences_in_lists_and_blockquotes_have_no_injected_trailing_spaces():
    for src in (
        '- 步骤一\n\n    ```python\n    a = 1\n    b = 2\n    ```',
        '> 说明：\n>\n> ```python\n> a = 1\n> b = 2\n> ```',
    ):
        row = _render_chat(src)
        try:
            for line in row.body.toPlainText().splitlines():
                assert not line.endswith('  '), repr(line)
        finally:
            row.close()
            row.deleteLater()

    browser = QTextBrowser()
    rm = ReasoningMarkdown(browser, text_font(14), QColor('#888888'))
    rm.append('> ```python\n> a = 1\n> b = 2\n> ```', done=True, live=False)
    for line in browser.toPlainText().splitlines():
        assert not line.endswith('  '), repr(line)


@pytest.mark.parametrize('streamed', [False, True])
def test_cross_paragraph_reference_style_links_resolve(streamed):
    src = (
        '请参考 [官方文档][doc] 了解细节。\n\n'
        '这里是中间一段很长的说明文字。\n\n'
        '[doc]: https://example.com/docs\n'
    )
    row = _render_chat(src, streamed=streamed)
    try:
        assert '[doc]' not in row.body.toPlainText()
        assert _anchors(row.body.document()) == [('官方文档', 'https://example.com/docs')]
    finally:
        row.close()
        row.deleteLater()


def test_standalone_bold_heading_with_inline_code_gets_heading_size():
    row = _render_chat('**配置说明**\n\n**`config.yaml` 配置说明**\n')
    try:
        doc = row.body.document()
        plain_hdr = doc.find('配置说明')
        code_hdr = doc.find('config.yaml')
        assert not plain_hdr.isNull() and not code_hdr.isNull()
        assert code_hdr.charFormat().font().pixelSize() == plain_hdr.charFormat().font().pixelSize()
        assert code_hdr.charFormat().font().pixelSize() > row.font_size
    finally:
        row.close()
        row.deleteLater()


def test_auto_links_handle_cjk_boundaries_and_balanced_parentheses(tmp_path):
    (tmp_path / 'README.md').write_text('# hi\n', encoding='utf-8')
    src = (
        '请访问https://example.com/docs查看详情，'
        '参考 (https://en.wikipedia.org/wiki/Python_(programming_language)) 说明，'
        '已保存到 C:\\Users\\test\\report.md请查收，'
        '详见README.md文件。'
    )
    row = _render_chat(src, root=tmp_path)
    try:
        anchors = _anchors(row.body.document())
        assert ('https://example.com/docs', 'https://example.com/docs') in anchors
        assert (
            'https://en.wikipedia.org/wiki/Python_(programming_language)',
            'https://en.wikipedia.org/wiki/Python_(programming_language)',
        ) in anchors
        assert ('C:\\Users\\test\\report.md', 'file:///C:/Users/test/report.md') in anchors
        assert any(text == 'README.md' and href.endswith('/README.md') for text, href in anchors)
    finally:
        row.close()
        row.deleteLater()


def test_table_cells_with_only_inline_code_are_not_code_block_ranges():
    row = _render_chat('| 命令 | 说明 |\n| --- | --- |\n| `pytest` | 运行测试 |\n| `ruff check` | `lint` |\n')
    try:
        assert row._code_block_ranges() == []
    finally:
        row.close()
        row.deleteLater()


def test_status_words_adapt_to_table_headers_and_preserve_spacing():
    src = (
        '| 检查项 | 结果 |\n| --- | --- |\n| 单元测试 | ✅ |\n| 编译 | ❌ |\n\n'
        '| 功能 | 方案 A |\n| --- | --- |\n| 查询 | ✅ |\n| 导出 | ❌ |\n\n'
        '- ✅ 单元测试通过\n'
        '- ❌ 编译失败\n'
        '- ✅ 图书管理\n'
    )
    expected = (
        '| 检查项 | 结果 |\n| --- | --- |\n| 单元测试 | 通过 |\n| 编译 | 失败 |\n\n'
        '| 功能 | 方案 A |\n| --- | --- |\n| 查询 | 支持 |\n| 导出 | 不支持 |\n\n'
        '- 单元测试通过\n'
        '- 编译失败\n'
        '- 支持：图书管理\n'
    )
    assert plain_response_labels(src) == expected
    stream = PlainLabelStream()
    rebuilt = ''
    for i in range(1, len(src) + 1):
        rebuilt = stream.render(src[:i])
        assert rebuilt == plain_response_labels(src[:i])
    assert stream.render(src) == expected


def test_paragraph_immediately_followed_by_table_renders_as_table():
    for sep in ('| --- | --- |', '| - | - |', '| :- | -: |'):
        src = f'说明如下：\n| A | B |\n{sep}\n| 1 | 2 |\n'
        row = _render_chat(src)
        try:
            tbls = list(tables(row.body.document()))
            assert len(tbls) == 1
            assert (tbls[0].rows(), tbls[0].columns()) == (2, 2)
            assert sep not in row.body.toPlainText()
        finally:
            row.close()
            row.deleteLater()

        preview = QTextDocument()
        set_prepared_markdown(preview, preserve_quote_lines(src))
        style_markdown(preview)
        assert len(list(tables(preview))) == 1
        assert sep not in preview.toPlainText()


def test_reference_link_done_is_idempotent():
    row = _render_chat('见 [文档][d]。\n\n中间。\n\n[d]: https://example.com\n')
    try:
        parses = row._markdown_stream.parses
        row._append_markdown('', done=True, live=False)
        assert row._markdown_stream.parses == parses
    finally:
        row.close()
        row.deleteLater()


def test_session_preview_preserves_underscores_and_strips_markdown_syntax():
    assert _preview_text(
        '已修复 `desktop_chat_code.py` 里的 `run_task`、`user_id` 和 `__init__.py` 问题'
    ) == '已修复 desktop_chat_code.py 里的 run_task、user_id 和 __init__.py 问题'
    assert _preview_text(
        '把 ~~旧方案~~ 替换为 [Python](https://en.wikipedia.org/wiki/Python_(programming_language))'
    ) == '把 旧方案 替换为 Python'
    assert _preview_text('~~~python\ndef f(): pass\n~~~\n后续说明') == '后续说明'
    assert _preview_text('### 标题\n\n__中文强调__ 与 **加粗**') == '标题 中文强调 与 加粗'
    assert _preview_text('在 `a*b` 里保留星号') == '在 a*b 里保留星号'


def test_duplicate_inline_code_accents_the_explicitly_bolded_occurrence():
    row = _render_chat('普通 `foo` 和关键 **`foo`**，还有 `a`、`b`、`c`、`d`。')
    try:
        doc = row.body.document()
        first = doc.find('foo')
        second = doc.find('foo', first.selectionEnd())
        accent = theme.token_color('inline_code_accent')
        normal = theme.token_color('inline_code')
        assert first.charFormat().foreground().color() == normal
        assert second.charFormat().foreground().color() == accent
    finally:
        row.close()
        row.deleteLater()


def test_document_preview_strips_unsafe_link_schemes():
    from codepulse.desktop.workspace.desktop_workspace_panes import DocumentPreview

    QApplication.instance() or QApplication([])
    preview = DocumentPreview()
    preview.setMarkdown('[危险](javascript:alert(1)) 与 [安全](https://example.com)')
    try:
        anchors = _anchors(preview.document())
        assert anchors == [('安全', 'https://example.com')]
    finally:
        preview.close()
        preview.deleteLater()


def test_workspace_resize_handle_and_glass_combo_preserve_merged_event_handlers():
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QWidget
    from codepulse.desktop.workspace.desktop_workspace_panes import WorkspaceEdge
    from codepulse.glass.controls import FLAT_PILL_HEIGHT, GlassSelector
    from codepulse.desktop.theme import desktop_typography as typography

    QApplication.instance() or QApplication([])
    host = QWidget()
    handle = WorkspaceEdge(host)
    assert not handle._hovered
    handle.event(QEvent(QEvent.Type.HoverEnter))
    assert handle._hovered
    handle.event(QEvent(QEvent.Type.HoverLeave))
    assert not handle._hovered
    handle.event(QEvent(QEvent.Type.HoverEnter))
    assert handle._hovered
    handle.event(QEvent(QEvent.Type.UngrabMouse))
    assert not handle._hovered
    host.close()
    host.deleteLater()

    selector = GlassSelector('测试')
    selector.addItem('A', 'a')
    selector.setProperty('composerFlat', True)
    assert selector.height() == typography.ui_px(FLAT_PILL_HEIGHT)
    selector.close()
    selector.deleteLater()


def test_outline_label_only_strokes_heavy_weights():
    from PySide6.QtGui import QFont
    from codepulse.glass.surface import OutlineLabel

    QApplication.instance() or QApplication([])
    label = OutlineLabel('欢迎回来')
    for weight in (QFont.Weight.Normal, QFont.Weight.Medium, QFont.Weight.Bold):
        font = QFont()
        font.setPixelSize(26)
        font.setWeight(weight)
        assert label._stroke_width(font) == 0.0
    for weight in (QFont.Weight.ExtraBold, QFont.Weight.Black):
        font = QFont()
        font.setPixelSize(26)
        font.setWeight(weight)
        assert label._stroke_width(font) > 0.0
    label.deleteLater()


@pytest.mark.parametrize('source,expected_plain,target', [
    ('hello __world__ end', 'hello world end', 'world'),
    ('__加粗标题__', '加粗标题', '加粗标题'),
    ('因为__（测试）__后面', '因为（测试）后面', '（测试）'),
    ('直接调用__`run_task()`__方法', '直接调用run_task()方法', 'run_task()'),
    ('**__嵌套__**', '嵌套', '嵌套'),
    ('__**嵌套**__', '嵌套', '嵌套'),
])
def test_double_underscore_renders_as_bold_not_underline(source, expected_plain, target):
    row = _render_chat(source)
    try:
        assert row.body.toPlainText() == expected_plain
        fmt = row.body.document().find(target).charFormat()
        assert not fmt.fontUnderline()
        if fmt.fontFixedPitch():
            assert fmt.foreground().color() == theme.token_color('inline_code_accent')
        else:
            assert fmt.fontWeight() >= 600
    finally:
        row.close()
        row.deleteLater()


def test_bold_inline_code_preserves_accent_for_non_adjacent_multiple_and_streamed():
    accent = theme.token_color('inline_code_accent')
    normal = theme.token_color('inline_code')

    # Non-adjacent bold duplicate overrides neutral earlier occurrence.
    row1 = _render_chat('普通 `foo` 和 **重点 `foo`** 以及 `a` `b` `c` `d`。')
    try:
        doc = row1.body.document()
        first = doc.find('foo')
        second = doc.find('foo', first.selectionEnd())
        assert first.charFormat().foreground().color() == normal
        assert second.charFormat().foreground().color() == accent
    finally:
        row1.close()
        row1.deleteLater()

    # Multiple explicit bold code spans in the same paragraph and across paragraphs.
    src2 = '**`bar()`** 和 **`baz()`** 以及 **说明 `target1()`**。\n\n另一段 **`qux()`** 与 `k1` `k2` `k3` `k4`。'
    for streamed in (False, True):
        row2 = _render_chat(src2, streamed=streamed)
        try:
            doc = row2.body.document()
            for token in ('bar()', 'baz()', 'target1()', 'qux()'):
                assert doc.find(token).charFormat().foreground().color() == accent, (streamed, token)
            for token in ('k1', 'k2', 'k3', 'k4'):
                assert doc.find(token).charFormat().foreground().color() == normal, (streamed, token)
        finally:
            row2.close()
            row2.deleteLater()

    # Explicit bold function beats heuristic path accent.
    row3 = _render_chat('修改 文件 `src/a.py` 和 **调用 `run_me()`**')
    try:
        doc = row3.body.document()
        assert doc.find('run_me()').charFormat().foreground().color() == accent
        assert doc.find('src/a.py').charFormat().foreground().color() == normal
    finally:
        row3.close()
        row3.deleteLater()


def test_bold_lead_and_standalone_measurement_rules():
    tail = '检查失败回滚和重试时的计数。' * 10
    for src, expected_heading in [
        ('**核心结论。**' + tail, 3),
        ('**核心结论。**\u3000' + tail, 3),
        ('**核心结论：** ' + tail, 0),
        ('**核心结论：**' + tail, 0),
    ]:
        row = _render_chat(src)
        try:
            first = row.body.document().firstBlock()
            assert first.blockFormat().headingLevel() == expected_heading, src
            if expected_heading == 0:
                assert first.begin().fragment().charFormat().font().pixelSize() == row.font_size
                assert first.begin().fragment().charFormat().fontWeight() >= 600
        finally:
            row.close()
            row.deleteLater()

    # Copy preserves exact original spacing for colon-ending lead-in without space.
    no_space = '**核心结论：**' + tail
    row_copy = _render_chat(no_space)
    try:
        assert row_copy.plain_text() == '核心结论：' + tail
    finally:
        row_copy.close()
        row_copy.deleteLater()

    # CSS/UI unit quantities stay at body size rather than promoting to H3.
    row_unit = _render_chat('**32px**\n\n**1.5rem**\n\n**2x**')
    try:
        doc = row_unit.body.document()
        for label in ('32px', '1.5rem', '2x'):
            fmt = doc.find(label).charFormat()
            assert fmt.font().pixelSize() == row_unit.font_size
            assert fmt.fontWeight() == 700
    finally:
        row_unit.close()
        row_unit.deleteLater()


def test_live_markdown_and_document_preview_strong_selections():
    from codepulse.desktop.chat.desktop_markdown import markdown_selections
    from codepulse.desktop.chat.desktop_stream import _needs_live_markdown
    from codepulse.desktop.theme import desktop_typography as typography

    assert not _needs_live_markdown('foo__init__bar and a__b__c')
    assert not _needs_live_markdown('a ** b')
    assert _needs_live_markdown('**加粗**')
    assert _needs_live_markdown('中文__加粗__中文')

    doc = QTextDocument()
    set_prepared_markdown(doc, '正文 **加粗** 结束')
    style_markdown(doc)
    selections = markdown_selections(doc)
    if theme.color(typography.STRONG_INK) == theme.color(typography.INK):
        assert selections == []



