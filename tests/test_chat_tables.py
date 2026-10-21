"""Tables reflow with real chat font preferences and viewport changes."""
from dataclasses import replace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtWidgets import QApplication

from codepulse.desktop_chat import ChatMessage
from codepulse.desktop_tables import table_geometry, table_kind, tables
from codepulse.preferences import Preferences
from codepulse import desktop_theme as theme


SOURCE = '''## 📁 技术栈

| 维度 | 教学项目 | 当前项目 |
| --- | --- | --- |
| 后端 | Spring Boot + MyBatis | FastAPI（Python） |
| 安全性设计 | 基础 JWT | JWT + bcrypt + 登录限流 + IDOR 修复 + AI 工具白名单 |
| 文件 | `src/codepulse/desktop_chat.py` | `desktop_ui.AnimatedComboBox` |

## 💡 说明

```markdown
## 📁 这段代码需要保留原文
```
'''


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


def settle(app):
    for _ in range(5):
        app.processEvents()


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
    row.apply_appearance(replace(Preferences(), chat_font_size=24))
    settle(app)
    table, = list(tables(row.body.document()))
    roomy_padding = table.format().cellPadding()
    for width in (420, 1000):
        row.set_width(width)
        settle(app)
        assert table_geometry(row.body.document(), table)[0].right() <= row.body.viewport().width() + 1
        assert row.font_size == 24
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
    row.apply_appearance(replace(Preferences(), theme='light', chat_font_size=20))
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
    capture = row.body.viewport().grab()
    pixels = capture.toImage()
    scale = capture.devicePixelRatio()
    y = round((rows[0] + rows[1]) / 2 * scale)
    border = theme.token_color('border')
    for edge in (range(2), range(pixels.width() - 2, pixels.width())):
        assert any(max(abs(pixels.pixelColor(x, y).red() - border.red()),
                       abs(pixels.pixelColor(x, y).green() - border.green()),
                       abs(pixels.pixelColor(x, y).blue() - border.blue())) < 16
                   for x in edge)
    row.close()
    row.deleteLater()
