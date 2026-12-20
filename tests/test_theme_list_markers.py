"""Native Markdown markers must follow text across live theme changes."""

from dataclasses import replace
from time import monotonic

import pytest
from PySide6.QtGui import QColor, QTextCursor, QTextListFormat

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.workspace.desktop_tables import tables
from test_message_content_layout import qapp, window, settle  # noqa: F401
from test_message_content_layout import settle


SOURCE = """请选择你需要的图书管理系统形式和功能范围：

1. 命令行（控制台）
2. Web（Spring Boot / Servlet）
3. 桌面 GUI（Swing / JavaFX）

支持的功能：

- 支持：**图书管理**：添加、删除、修改、查询图书
- 支持：**读者管理**：注册读者、管理读者信息
  - 嵌套的项目：`backend/run.py`
  - 更多说明
- 支持：**搜索功能**：按书名、作者、ISBN 搜索图书

1. 开始检查
   1. 打开文件
   2. 检查内容
2. 完成
"""


def list_blocks(browser):
    block = browser.document().begin()
    while block.isValid():
        if block.textList() is not None:
            yield block
        block = block.next()


def list_structure(browser):
    return [(block.text(), block.textList().format().style(),
             block.textList().format().indent(), block.textList().itemText(block),
             block.charFormat().font().stretch(), block.blockFormat().textIndent())
            for block in list_blocks(browser)]


def assert_marker_ink(browser, color):
    blocks = list(list_blocks(browser))
    assert blocks
    assert all(block.charFormat().foreground().color() == QColor(color) for block in blocks)


def test_inline_code_emphasis_is_sparse_and_survives_theme_changes(window, qapp):
    window._set_chat_mode(True)
    row = window._start_message('assistant',
        '普通 `Book`、`id`、`reader`、`value`。\n\n'
        '关键 **`saveBook()`**，以及 `findById()`。\n\n'
        '文件 `Book.java` 与 `config.yaml`。\n\n'
        '再次 `Book.java` 和 `id`。')
    document = row.body.document()
    for mode in (theme.LIGHT, theme.DARK, theme.LIGHT):
        choose(window, qapp, mode)
        for text in ('Book', 'id', 'reader', 'value', 'findById()', 'config.yaml'):
            assert document.find(text).charFormat().foreground().color() == theme.token_color('inline_code'), text
        for text in ('saveBook()', 'Book.java'):
            assert document.find(text).charFormat().foreground().color() == theme.token_color('inline_code_accent'), text
        first = document.find('Book.java')
        repeated = document.find('Book.java', first.selectionEnd())
        assert repeated.charFormat().foreground().color() == theme.token_color('inline_code')


@pytest.mark.parametrize('source', [
    '`BorrowService` **缺** `@Transactional`，存在**半滚写入风险**。',
    '### `BorrowService` 缺 `@Transactional`，存在半滚写入风险',
])
def test_single_connector_does_not_become_an_isolated_bold_glyph(window, qapp, source):
    row = window._start_message('assistant', source)
    for mode in (theme.LIGHT, theme.DARK):
        choose(window, qapp, mode)
        document = row.body.document()
        # Flattened headings use Regular for connectors; normal paragraphs use
        # the reading face's native weight (Medium for the bundled family).
        normal = 400 if source.startswith('### ') else typography.font_weight()
        assert document.find('缺').charFormat().fontWeight() == normal
        assert document.find('半滚写入风险').charFormat().fontWeight() >= 600
        assert document.find('@Transactional').charFormat().fontFixedPitch()


def test_explicit_code_emphasis_has_priority_over_file_names(window):
    row = window._start_message('assistant', '`Book.java` **`saveBook()`**、`id`、`value`。')
    document = row.body.document()
    assert document.find('saveBook()').charFormat().foreground().color() == theme.token_color('inline_code_accent')
    assert document.find('Book.java').charFormat().foreground().color() == theme.token_color('inline_code')


def choose(window, qapp, mode):
    assert window._apply_settings(replace(window.preferences, theme=mode), changed_fields={"theme"})
    settle(qapp)


@pytest.mark.parametrize("initial", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("streamed", [False, True])
def test_ordered_unordered_nested_markers_survive_round_trip(window, qapp, initial, streamed):
    choose(window, qapp, initial)
    row = window._start_message("assistant", "" if streamed else SOURCE)
    if streamed:
        row.set_generating(True)
        for start in range(0, len(SOURCE), 23):
            row.append(SOURCE[start:start + 23])
            row.stream.flush()
        row.stream.finish()
        row.set_generating(False)
    settle(qapp)
    before = list_structure(row.body)
    assert {item[1] for item in before} >= {QTextListFormat.Style.ListDecimal,
                                           QTextListFormat.Style.ListDisc}
    assert len({item[2] for item in before}) > 1
    plain = row.body.toPlainText()
    cursor = row.body.textCursor()
    cursor.setPosition(1)
    cursor.setPosition(7, QTextCursor.MoveMode.KeepAnchor)
    row.body.setTextCursor(cursor)
    selection = cursor.selectedText()
    opposite = theme.DARK if initial == theme.LIGHT else theme.LIGHT
    for mode in [opposite, initial, opposite]:
        choose(window, qapp, mode)
        assert_marker_ink(row.body, typography.INK)
        assert list_structure(row.body) == before
        assert row.body.toPlainText() == plain
        assert row._md_text == SOURCE
        assert row.body.textCursor().selectedText() == selection


@pytest.mark.parametrize("initial", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("prefix", ["1.", "-"])
def test_switched_list_markers_are_actually_painted_with_readable_ink(window, qapp, initial, prefix):
    choose(window, qapp, initial)
    row = window._start_message("assistant", f"{prefix} `backend/run.py`\n{prefix} `backend/app.py`")
    choose(window, qapp, theme.DARK if initial == theme.LIGHT else theme.LIGHT)
    rect = row.body.inline_code_rects()[0]
    snapshot = row.body.viewport().grab().toImage()
    scale = snapshot.devicePixelRatio()
    ink = QColor(typography.INK)
    pixels = []
    for x in range(max(0, round((rect.left() - 36) * scale)), round((rect.left() - 4) * scale)):
        for y in range(max(0, round(rect.top() * scale)), min(snapshot.height(), round(rect.bottom() * scale))):
            color = snapshot.pixelColor(x, y)
            if max(abs(a - b) for a, b in zip(color.getRgb()[:3], ink.getRgb()[:3])) < 45:
                pixels.append((x, y))
    assert pixels, "The real painted bullet/number must contrast with the new canvas."


def test_sealed_tool_preamble_and_streaming_answer_both_recolor(window, qapp):
    choose(window, qapp, theme.LIGHT)
    row = window._start_message("assistant", "1. 先检查项目\n2. 再修改文件\n")
    row.seal_before_tool()
    archived = row.activity._runs[0]["browser"]
    before = list_structure(archived)
    row.append("- **已修改**：文件\n- **已验证**：测试\n")
    for mode in [theme.DARK, theme.LIGHT, theme.DARK]:
        choose(window, qapp, mode)
        assert_marker_ink(archived, typography.INK)
        assert_marker_ink(row.body, typography.INK)
        assert list_structure(archived) == before
    row.append("- 新到达的流式项目\n")
    row.stream.finish()
    assert_marker_ink(row.body, typography.INK)


def test_theme_switch_during_generation_keeps_frozen_and_new_markers_readable(window, qapp):
    choose(window, qapp, theme.LIGHT)
    row = window._start_message("assistant", "")
    row.set_generating(True)
    first = "1. 读取文件\n2. 检查配置\n\n继续核实。\n\n"
    row.append(first)
    row.stream.flush()
    assert_marker_ink(row.body, typography.INK)
    choose(window, qapp, theme.DARK)
    assert_marker_ink(row.body, typography.INK)
    second = "- **修复完成**\n- 测试通过\n\n正在整理结果。\n\n"
    row.append(second)
    row.stream.flush()
    assert_marker_ink(row.body, typography.INK)
    assert len(list(list_blocks(row.body))) == 4
    choose(window, qapp, theme.LIGHT)
    assert_marker_ink(row.body, typography.INK)
    row.stream.finish()
    row.set_generating(False)
    assert row._md_text == first + second
    assert_marker_ink(row.body, typography.INK)


def test_offscreen_historical_lists_recolor_when_scrolled_into_view(window, qapp):
    choose(window, qapp, theme.LIGHT)
    page = window.transcript
    with page.restore_batch():
        for index in range(12):
            page.start_message("user", f"问题 {index}")
            page.start_message("assistant", SOURCE)
    settle(qapp)
    bar = page.verticalScrollBar()
    bar.setValue(bar.maximum())
    settle(qapp)
    old = page.messages[1]
    revision = old.body.document().revision()
    choose(window, qapp, theme.DARK)
    assert old.body.document().revision() == revision, "Theme clicks must not reformat hidden history."
    bar.setValue(0)
    settle(qapp)
    assert old._appearance_signature[0] == theme.DARK
    assert_marker_ink(old.body, typography.INK)
    assert old._md_text == SOURCE


def test_live_and_expanded_historical_reasoning_lists_follow_theme(window, qapp):
    choose(window, qapp, theme.LIGHT)
    row = window._start_message("assistant", "")
    activity = row.add_activity(monotonic())
    activity.add_reasoning("1. **检查目录**\n2. 核实配置\n\n- 需要保留原有配置\n\n正在检查入口。\n")
    row.stream.flush()
    # 流式中的思考块就地展开，着色直接看这一块的浏览器。
    thought = next(iter(activity._thought_rows.values()))
    for mode in [theme.DARK, theme.LIGHT]:
        choose(window, qapp, mode)
        assert_marker_ink(thought.browser, typography.MUTED)
    activity.add_reasoning("- 继续检查\n")
    row.stream.flush()
    assert_marker_ink(thought.browser, typography.MUTED)
    row.append("检查完成。")
    activity.finish()
    thought = next(iter(activity._thought_rows.values()))
    thought._toggle(True)
    before = list_structure(thought.browser)
    for mode in [theme.DARK, theme.LIGHT]:
        choose(window, qapp, mode)
        assert_marker_ink(thought.browser, typography.MUTED)
        assert list_structure(thought.browser) == before
        document = thought.browser.document()
        cursor = document.find("检查目录")
        # 过程区文字统一走 regular_process_text：Markdown 的粗体/斜体不再生效，
        # 只保留链接与代码（见 desktop_stream.regular_process_text）。
        assert cursor.charFormat().fontWeight() == 400


@pytest.mark.parametrize("initial", [theme.LIGHT, theme.DARK])
def test_rich_text_styles_and_semantic_code_colors_survive_theme_changes(window, qapp, initial):
    choose(window, qapp, initial)
    row = window._start_message("assistant", """## 验证结果

**重点说明**，*补充说明*，[查看文档](https://example.com)，`backend/run.py`。

> 引用的内容

```json
{
  "confirmation_id": "abc",
  "count": 1
}
```

| 功能 | 状态 |
| --- | --- |
| 查询 | 支持 |
| 编辑 | 支持 |
""")
    document = row.body.document()
    original = row.copy_text()
    opposite = theme.DARK if initial == theme.LIGHT else theme.LIGHT
    for mode in [opposite, initial, opposite]:
        choose(window, qapp, mode)
        assert row.copy_text() == original
        assert document.find("重点说明").charFormat().fontWeight() >= 600
        assert document.find("补充说明").charFormat().fontItalic()
        assert document.find("查看文档").charFormat().anchorHref() == "https://example.com"
        for text, color in [("验证结果", typography.STRONG_INK), ("查询", typography.INK),
                            ("backend/run.py", theme.token("inline_code_accent")),
                            ('"confirmation_id"', theme.token("code_key")),
                            ('"abc"', theme.token("code_string")),
                            ("1", theme.token("code_number"))]:
            cursor = document.find(text)
            assert not cursor.isNull(), text
            assert cursor.charFormat().foreground().color() == QColor(color), text
        table, = list(tables(document))
        assert (table.rows(), table.columns()) == (3, 2)
