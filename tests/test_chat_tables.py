"""Tables reflow with real chat font preferences and viewport changes."""
from dataclasses import replace
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QContextMenuEvent, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.desktop.workspace.desktop_tables import table_geometry, table_kind, tables
from codepulse.preferences import Preferences
from codepulse.desktop.theme import desktop_theme as theme


SOURCE = '''## 📁 技术栈

| 维度 | 教学项目 | 当前项目 |
| --- | --- | --- |
| 后端 | Spring Boot + MyBatis | FastAPI（Python） |
| 安全性设计 | 基础 JWT | JWT + bcrypt + 登录限流 + IDOR 修复 + AI 工具白名单 |
| 文件 | `src/codepulse/desktop/chat/desktop_chat.py` | `desktop_ui.AnimatedComboBox` |

## 💡 说明

```markdown
## 📁 这段代码需要保留原文
```
'''

ISSUES = '''| # | 问题 | 修复方式 |
| --- | --- | --- |
| 1 | **借书表单模板缺失** `borrowings/new.html` 不存在 → 点击“办理借书”直接 500 | 新建完整借书表单，含图书/读者下拉选择 |
| 2 | **编辑图书重置库存** 编辑后 `availableCopies` 被打回等于 `totalCopies` | `BookService.updateBook` 先查现有实体，只更新表单字段，根据总册数变化联动可借数 |
| 3 | **借书/还书无事务** “减库存+写记录”两步非原子操作 | `@Transactional` 包裹 `borrowBook` 和 `returnBook` |
| 4 | **删除有借阅的书/读者报 500** 外键约束异常直接暴露给前端 | `deleteBook/deleteReader` 先 `existsByXxxId` 校验，无法删除时友好提示 |
| 5 | **搜索漏结果** 书名查不到才按作者查，两者命中的都会被吞掉 | 改为 OR 查询 `findByTitleContainingOrAuthorContaining(title, author)` |
| 6 | **首页计数低效** `findByReturnedFalse().size()` 整表加载 | 改为派生查询 `countByReturnedFalse()` |
'''


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def palette(request):
    before = theme.current()
    theme.set_theme(request.param)
    yield request.param
    theme.set_theme(before)


def settle(app):
    for _ in range(5):
        app.processEvents()


@pytest.mark.parametrize('streamed', [False, True])
@pytest.mark.parametrize('palette', ['light', 'dark'], indirect=True)
def test_numbered_prose_reserves_a_compact_gutter_across_resize_and_font_changes(app, streamed, palette):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.set_width(1400)
    row.show()
    if streamed:
        row.set_generating(True)
        for index in range(0, len(ISSUES), 19):
            row.append(ISSUES[index:index + 19])
            row.stream.flush()
    else:
        row.append(ISSUES)
    row.stream.finish()
    row.set_generating(False)
    # Completion is committed by the frame timer. Faster paints no longer
    # incidentally spend that timer interval before these geometry assertions.
    deadline = time.monotonic() + 1
    while row.stream.pending() and time.monotonic() < deadline:
        QTest.qWait(5)
    assert not row.stream.pending()
    gutters = []
    active_size = None
    for width, size in [(1400, 20), (640, 20), (400, 24), (1400, 20)]:
        row.set_width(width)
        if active_size != size:
            row.apply_appearance(replace(Preferences(), theme=palette, chat_font_size=size))
            active_size = size
        settle(app)
        document = row.body.document()
        table, = tables(document)
        assert table_kind(table) == 'numbered'
        rect, columns, _ = table_geometry(document, table)
        gutter = columns[0] - rect.left()
        gutters.append(gutter)
        # A single digit must never use a large fraction of a wide viewport.
        assert 25 <= gutter <= 80
        assert columns[1] - columns[0] > rect.width() * .38
        assert rect.right() <= row.body.viewport().width() + 1
        assert row.body.horizontalScrollBar().maximum() == 0
        for index in range(table.rows()):
            assert table.cellAt(index, 0).firstCursorPosition().blockFormat().alignment() & Qt.AlignmentFlag.AlignHCenter
        assert 'findByTitleContainingOrAuthorContaining(title, author)' in row.copy_text()
    assert abs(gutters[0] - gutters[1]) <= 2
    assert abs(gutters[-1] - gutters[0]) <= 1
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('header', ['序号', '编号', 'No.'])
def test_index_width_accounts_for_header_and_multi_digit_rows(app, header):
    row = ChatMessage('assistant', '')
    row.set_width(1000)
    row.append(f'| {header} | 问题 | 修复方式 |\n|---|---|---|\n| 10 | 问题说明 | 修复说明 |\n| 123 | 问题说明 | 修复说明 |')
    row.stream.finish()
    settle(app)
    document = row.body.document()
    table, = tables(document)
    for index in range(table.rows()):
        block = table.cellAt(index, 0).firstCursorPosition().block()
        assert block.layout().lineCount() == 1
    rect, columns, _ = table_geometry(document, table)
    assert columns[0] - rect.left() < rect.width() * .12
    row.close()
    row.deleteLater()


def test_numbered_numeric_report_keeps_data_alignment(app):
    row = ChatMessage('assistant', '')
    row.set_width(1000)
    row.append('| # | 项目 | 耗时 | 成功率 |\n|---|---|---|---|\n| 1 | 基线 | 1240 ms | 92% |\n| 2 | 优化后 | 860 ms | 99% |')
    row.stream.finish()
    settle(app)
    table, = tables(row.body.document())
    assert table_kind(table) == 'data'
    rect, columns, _ = table_geometry(row.body.document(), table)
    assert columns[0] - rect.left() < 80
    for index in range(table.rows()):
        for column in (2, 3):
            assert table.cellAt(index, column).firstCursorPosition().blockFormat().alignment() & Qt.AlignmentFlag.AlignRight
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('streamed', [False, True])
def test_table_reflows_on_font_and_width_changes_without_clipping(app, streamed):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(1100)
    if streamed:
        row.set_generating(True)
        for index in range(0, len(SOURCE), 7):
            row.append(SOURCE[index:index+7])
            row.stream.flush()
    else:
        row.append(SOURCE)
    row.stream.finish()
    row.set_generating(False)
    preferences = Preferences()
    heights = []
    for width, size in [(1100, 14), (1100, 24), (400, 24), (1100, 14)]:
        row.set_width(width)
        row.apply_appearance(replace(preferences, chat_font_size=size))
        settle(app)
        document = row.body.document()
        table, = list(tables(document))
        rect, columns, rows = table_geometry(document, table)
        assert len(columns) == 2 and len(rows) == 3
        assert rect.left() >= -1
        assert rect.right() <= row.body.viewport().width() + 1
        content_height = (document.documentLayout().frameBoundingRect(table).height()
                          - table.format().topMargin() - table.format().bottomMargin())
        assert rect.height() >= content_height
        assert document.size().height() <= row.body.viewport().height() + 2
        assert row.body.horizontalScrollBar().maximum() == 0
        heights.append(rect.height())
        assert 'IDOR 修复' in row.copy_text()
        assert '📁 技术栈' not in row.copy_text()
        assert '💡 说明' not in row.copy_text()
        assert '## 📁 这段代码需要保留原文' in row.copy_text()
    assert heights[1] > heights[0]
    assert heights[2] > heights[1]
    assert heights[3] == heights[0]
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('source, kind, numeric_column', [
    ('| 参数 | 说明 |\n|---|---|\n| 模型 | 当前项目默认模型 |\n| 超时 | 请求超过时限后重试 |', 'description', None),
    ('| 维度 | 方案 A | 方案 B |\n|---|---|---|\n| 场景 | 本地调试 | 线上服务 |\n| 特点 | 易于启动 | 支持团队协作 |', 'comparison', None),
    ('| 版本 | 耗时 | 成功率 |\n|---|---|---|\n| 基线 | 1,240 ms | 92% |\n| 优化后 | 860 ms | 99% |', 'data', 1),
    ('| 场景 | 优化前 | 优化后 |\n|---|---|---|\n| 菜单 | 11.7 FPS | 44.7 FPS |\n| 第一波 | 20.4 fps | 60 FPS |', 'data', 2),
    ('| 设备 | 刷新率 | 吞吐量 |\n|---|---|---|\n| A | 120 Hz | 4.5 MB/s |\n| B | 60 Hz | 3 MiB/s |', 'data', 1),
])
def test_real_content_selects_presentation_and_preserves_copy(app, source, kind, numeric_column):
    row = ChatMessage('assistant', '')
    row.set_width(900)
    row.append(source)
    row.stream.finish()
    settle(app)
    table, = list(tables(row.body.document()))
    assert table_kind(table) == kind
    if numeric_column is not None:
        for index in range(table.rows()):
            assert table.cellAt(index, numeric_column).firstCursorPosition().blockFormat().alignment() & Qt.AlignmentFlag.AlignRight
    assert table.rows() == 3
    assert '|' not in row.body.toPlainText()
    row.close()
    row.deleteLater()


def test_explicit_table_alignment_survives_font_changes(app):
    row = ChatMessage('assistant', '')
    row.set_width(900)
    row.append('| 名称 | 状态 |\n|---|:---:|\n| 搜索 | 已启用 |')
    row.stream.finish()
    for size in (14, 24, 16):
        row.apply_appearance(replace(Preferences(), chat_font_size=size))
        settle(app)
        table, = list(tables(row.body.document()))
        assert table.cellAt(1, 1).firstCursorPosition().blockFormat().alignment() & Qt.AlignmentFlag.AlignHCenter
    row.close()
    row.deleteLater()


def test_wide_numeric_table_uses_less_padding_without_shrinking_text(app):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(1000)
    row.append('| 项目 | 一月 | 二月 | 三月 | 四月 | 五月 |\n|---|---|---|---|---|---|\n| 甲 | 12 | 14 | 16 | 20 | 28 |\n| 乙 | 30 | 32 | 35 | 38 | 40 |')
    row.stream.finish()
    row.apply_appearance(replace(Preferences(), chat_font_size=18))
    settle(app)
    table, = list(tables(row.body.document()))
    roomy_padding = table.format().cellPadding()
    for width in (420, 1000):
        row.set_width(width)
        settle(app)
        assert table_geometry(row.body.document(), table)[0].right() <= row.body.viewport().width() + 1
        assert row.font_size == 18
        if width == 420:
            assert table.format().cellPadding() < roomy_padding
        else:
            assert table.format().cellPadding() == roomy_padding
    row.close()
    row.deleteLater()


def test_table_context_copy_has_spreadsheet_cells_and_safe_html(app):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(800)
    row.append('这是正文，不属于表格。\n\n| 名称 | 说明 |\n|---|---|\n| A | `x < 3 & y` |')
    row.stream.finish()
    settle(app)
    table, = list(tables(row.body.document()))
    point = row.body.cursorRect(table.cellAt(1, 0).firstCursorPosition()).center()
    event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, row.body.viewport().mapToGlobal(point))
    row.body.contextMenuEvent(event)
    popup = row.body._text_context_popup
    action, = [button for button in popup.rows if button.title == '复制表格']
    action.click()
    data = app.clipboard().mimeData()
    assert data.text() == '名称\t说明\nA\tx < 3 & y'
    assert '<table>' in data.html()
    assert 'x &lt; 3 &amp; y' in data.html()
    assert '这是正文' not in data.text()
    app.clipboard().clear()
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('width', [640, 768, 800])
def test_weather_table_right_border_is_painted_inside_viewport(app, width):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(width)
    row.apply_appearance(replace(Preferences(), theme='light', chat_font_size=18))
    row.append('| 日期 | 天气 | 最低温 | 最高温 | 降水概率 |\n'
               '|---|---|---|---|---|\n'
               '| 10月21日（今天） | 小毛毛雨 | 23.8°C | 32.9°C | 16% |\n'
               '| 10月22日（明天） | 阴 | 22.0°C | 30.7°C | 8% |')
    row.stream.finish()
    settle(app)
    table, = tables(row.body.document())
    rect, _, rows = table_geometry(row.body.document(), table)
    assert rect.right() <= row.body.viewport().width()
    # Check the actual stroke between row separators, at fractional DPI too.
    # 框线是"以线为边缘"的：压在表格边界**内侧那一格**上，而且是整格纯色。
    # 以前这里只看视口最外侧两列，靠的是描边跨在边界上留下的 25% 混色——那
    # 正是"说不清哪一侧是边缘"的那种像素，不能拿来当初的样子用。
    capture = row.body.viewport().grab()
    pixels = capture.toImage()
    scale = capture.devicePixelRatio()
    y = round((rows[0] + rows[1]) / 2 * scale)
    border = theme.token_color('border')

    def painted(x):
        color = pixels.pixelColor(x, y)
        return max(abs(color.red() - border.red()),
                   abs(color.green() - border.green()),
                   abs(color.blue() - border.blue())) < 16

    band = max(3, round(6 * scale))
    left_hits = [x for x in range(0, band) if painted(x)]
    right_hits = [x for x in range(pixels.width() - band, pixels.width()) if painted(x)]
    assert left_hits and right_hits, "表格左右边框没画出来"
    assert left_hits[0] <= 1, "左边框要贴着表格左缘"
    assert pixels.width() - right_hits[-1] <= 4 * scale, "右边框要贴着右缘，不能被裁掉"
    # 线外侧那一格不能是"半条线"：要么整格都在表格外（透明），要么是干净底色
    for outside in (left_hits[0] - 1, right_hits[-1] + 1):
        if 0 <= outside < pixels.width():
            assert pixels.pixelColor(outside, y).alpha() in (0, 255)
    row.close()
    row.deleteLater()


def test_table_cells_stay_vertically_centered_for_inline_code_and_wrapped_rows(app):
    from PySide6.QtGui import QTextCharFormat

    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.set_width(540)
    row.show()
    row.append(
        '| 来源 | 耗时 | 说明 |\n'
        '| --- | --- | --- |\n'
        '| `rea` | 12 ms | 这段说明故意写得较长，用来触发多行自动换行并验证短列是否垂直居中 |\n'
        '| `notion` | 120 ms | 搜索知识库 |\n'
        '| `context7` | 80 ms | 查询文档 |\n'
    )
    row.stream.finish()
    settle(app)
    document = row.body.document()
    table, = tables(document)
    rect, _, rows = table_geometry(document, table)
    ys = [rect.top()] + list(rows) + [rect.bottom()]
    layout = document.documentLayout()
    for r in range(table.rows()):
        cell = table.cellAt(r, 0)
        assert cell.format().verticalAlignment() == QTextCharFormat.VerticalAlignment.AlignMiddle
        block = cell.firstCursorPosition().block()
        line = block.layout().lineAt(0)
        assert line.rect().top() == 0
        line_top = layout.blockBoundingRect(block).top() + line.rect().top()
        line_bottom = line_top + line.rect().height()
        top_gap = line_top - ys[r]
        bot_gap = ys[r + 1] - line_bottom
        assert abs(top_gap - bot_gap) <= 1.0
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('ratio', [1., 1.25, 1.5, 2.])
def test_mixed_table_text_has_no_lcd_fringes_after_theme_switch(app, ratio):
    before = theme.current()
    theme.set_theme('dark')
    row = ChatMessage('assistant', '')
    try:
        row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        row.set_width(400)
        row.show()
        row.apply_appearance(Preferences(theme='dark', chat_font_size=16))
        row.append('| 场景 | 优化后（DPR 1） |\n| --- | ---: |\n| 约 339 发弹幕 | 38.3 FPS |')
        row.stream.finish()
        for mode in ('dark', 'light', 'dark'):
            theme.set_theme(mode)
            row.apply_appearance(Preferences(theme=mode, chat_font_size=16))
            settle(app)
            browser = row.body
            viewport = browser.viewport().rect()
            image = QImage(round(viewport.width() * ratio), round(viewport.height() * ratio),
                           QImage.Format.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(ratio)
            image.fill(Qt.GlobalColor.transparent)
            with QPainter(image) as painter:
                browser._paint_layers_onto(painter, viewport, draw_document=True)
            table, = tables(browser.document())
            rect, columns, rows = table_geometry(browser.document(), table)
            # Both right-hand cells contain only neutral inks on a slightly
            # blue-tinted surface. LCD masks introduce much wider RGB splits.
            for top, bottom in ((rect.top(), rows[0]), (rows[0], rect.bottom())):
                pixels = [image.pixelColor(x, y).getRgb()[:3]
                          for y in range(round((top + 4) * ratio), round((bottom - 4) * ratio))
                          for x in range(round((columns[0] + 5) * ratio), round((rect.right() - 6) * ratio))]
                assert max(p[0] for p in pixels) - min(p[0] for p in pixels) > 100
                assert max(max(p) - min(p) for p in pixels) <= 8
    finally:
        row.close()
        row.deleteLater()
        theme.set_theme(before)


@pytest.mark.parametrize('palette', ['light', 'dark'], indirect=True)
def test_minimalist_table_paints_clean_header_row_and_inline_code_pills(app, palette):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.set_width(640)
    row.show()
    row.append(
        '| 来源 | 入口文件 | 说明 |\n'
        '| --- | --- | --- |\n'
        '| `rea` | `src/app.py` | 简洁无竖线、无斑马纹 |\n'
        '| `notion` | `docs` | 保持统一胶囊高度 |\n'
    )
    row.stream.finish()
    settle(app)
    table, = tables(row.body.document())
    header_fmt = table.cellAt(0, 0).firstCursorPosition().block().begin().fragment().charFormat()
    assert header_fmt.fontWeight() == 700
    assert header_fmt.foreground().color() == theme.token_color('ink_soft')

    capture = row.body.viewport().grab().toImage()
    scale = capture.devicePixelRatio()
    canvas = theme.token_color('canvas')
    rect, columns, rows = table_geometry(row.body.document(), table)

    # Interior column boundaries stay borderless; body rows share clean canvas ground (no zebra stripes).
    col_x = round(columns[0] * scale)
    row1_mid_y = round(((rows[0] + rows[1]) / 2) * scale)
    row2_mid_y = round(((rows[1] + rect.bottom()) / 2) * scale)
    assert capture.pixelColor(col_x, row1_mid_y) == canvas
    assert capture.pixelColor(col_x, row2_mid_y) == canvas

    # Inline code inside table cells paints a distinct pill backdrop around its glyphs.
    pills = row.body._inline_code_span_rects(
        *row.body._inline_codes[0], pad_x=5.5, pad_y=2.5, uniform_height=True
    )
    assert pills
    pill_edge = capture.pixelColor(
        round((pills[0].left() + 2) * scale),
        round((pills[0].top() + 2) * scale),
    )
    assert pill_edge != canvas
    row.close()
    row.deleteLater()


def test_table_after_fenced_code_aligns_header_cells(app):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.set_width(640)
    row.show()
    row.append(
        '```python\nx = 1\n```\n\n'
        '| 模块 | 职责 | 状态 |\n'
        '| --- | --- | --- |\n'
        '| `a.py` | 排版 | 已就绪 |\n'
    )
    row.stream.finish()
    settle(app)
    doc = row.body.document()
    layout = doc.documentLayout()
    table, = tables(doc)
    tops = [
        layout.blockBoundingRect(table.cellAt(0, col).firstCursorPosition().block()).top()
        for col in range(table.columns())
    ]
    assert max(tops) - min(tops) <= 0.5
    assert table.cellAt(0, 0).firstCursorPosition().block().text().strip() == '模块'
    row.close()
    row.deleteLater()


def test_interior_numeric_column_keeps_uniform_left_alignment_and_even_gutters(app):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.set_width(760)
    row.apply_appearance(replace(Preferences(), theme='light', chat_font_size=16))
    row.show()
    row.append(
        '| 服务 | 类型 | 工具数 | 状态 |\n'
        '| --- | --- | --- | --- |\n'
        '| `rea` | stdio | 207 | 启用 |\n'
        '| `notion` | stdio | 24 | 启用 |\n'
        '| `tavily` | http | 5 | 启用 |\n'
        '| `context7` | stdio | 2 | 启用 |\n'
        '| `figma` | stdio | 2 | 启用 (`figma-developer-mcp --stdio`) |\n'
        '| `github` | http | — | 停用，缺 PAT |\n'
        '| `ddg` | stdio | — | 停用，被反爬拦 |\n'
    )
    row.stream.finish()
    settle(app)
    doc = row.body.document()
    table, = tables(doc)
    for r in range(table.rows()):
        for col in range(table.columns()):
            align = table.cellAt(r, col).firstCursorPosition().blockFormat().alignment()
            assert align & Qt.AlignmentFlag.AlignLeft
            assert not (align & Qt.AlignmentFlag.AlignRight)
    rect, cols, _ = table_geometry(doc, table)
    col_widths = [
        cols[0] - rect.left(),
        cols[1] - cols[0],
        cols[2] - cols[1],
        rect.right() - cols[2],
    ]
    assert rect.width() * 0.11 < col_widths[1] < rect.width() * 0.18
    assert rect.width() * 0.12 < col_widths[2] < rect.width() * 0.18
    assert col_widths[3] > rect.width() * 0.45
    assert table.cellAt(5, 3).firstCursorPosition().block().layout().lineCount() == 1
    row.close()
    row.deleteLater()


def test_explicit_right_aligned_column_before_left_text_gets_extra_right_gutter(app):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.set_width(760)
    row.apply_appearance(replace(Preferences(), theme='light', chat_font_size=16))
    row.show()
    row.append(
        '| 服务 | 类型 | 工具数 | 状态 |\n'
        '| --- | --- | ---: | --- |\n'
        '| `rea` | stdio | 207 | 启用 |\n'
        '| `figma` | stdio | 2 | 启用 (`figma-developer-mcp --stdio`) |\n'
    )
    row.stream.finish()
    for size in (16, 20, 16):
        row.apply_appearance(replace(Preferences(), theme='light', chat_font_size=size))
        settle(app)
        table, = tables(row.body.document())
        for r in range(table.rows()):
            align = table.cellAt(r, 2).firstCursorPosition().blockFormat().alignment()
            assert align & Qt.AlignmentFlag.AlignRight
        cell_fmt = table.cellAt(1, 2).format().toTableCellFormat()
        assert cell_fmt.rightPadding() > cell_fmt.leftPadding()
    row.close()
    row.deleteLater()


def test_standalone_trailing_numeric_column_in_comparison_table_stays_left_aligned(app):
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.set_width(760)
    row.show()
    row.append(
        '| 服务 | 类型 | 状态 | 工具数 |\n'
        '| --- | --- | --- | --- |\n'
        '| `rea` | stdio | 启用 | 207 |\n'
        '| `figma` | stdio | 启用 (`figma-developer-mcp --stdio`) | 2 |\n'
    )
    row.stream.finish()
    settle(app)
    table, = tables(row.body.document())
    for r in range(table.rows()):
        align = table.cellAt(r, 3).firstCursorPosition().blockFormat().alignment()
        assert align & Qt.AlignmentFlag.AlignLeft
    row.close()
    row.deleteLater()
