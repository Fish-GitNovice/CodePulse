"""Markdown rules separate sections without leaving blank body lines."""
from dataclasses import replace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.preferences import Preferences


@pytest.mark.parametrize("step", [0, 13, 47])
def test_long_prose_uses_visual_paragraphs_without_changing_copy(step):
    app = QApplication.instance() or QApplication([])
    verdict = "总体判断：" + "系统已经具备真实业务能力，仍须核对容量和故障恢复的证据。"*2
    evidence = "🔎" + "多次重试触发了计数变化，"*7 + "这里有一次回滚。"
    impact = "如果请求再次提交，" + "幂等校验需要区分同一请求号携带不同金额的情况，"*3 + "否则统计可能失真。"
    source = f"**{verdict}** {evidence}{impact}\n\n下一节。"
    row = ChatMessage("assistant", "")
    row.set_width(768)
    if step:
        row.set_generating(True)
        for pos in range(0, len(source), step):
            row.append(source[pos:pos + step])
            row.stream.flush()
    else:
        row.append(source)
    row.stream.finish()
    row.set_generating(False)
    for size in (14, 17):
        row.apply_appearance(Preferences(chat_font_size=size))
        app.processEvents()
        assert row.body.toPlainText() == f"{verdict}\n{evidence}\n{impact}\n下一节。"
        assert row.copy_text() == f"{verdict} {evidence}{impact}\n下一节。"
        assert row._md_text == source
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('delimiter', ['。', '？', '！', '；'])
def test_balanced_reading_breaks_preserve_original_paragraphs_and_utf16(delimiter):
    app = QApplication.instance() or QApplication([])
    sentence = '🌿同一个问题放在不同环境里，先观察它发生的条件，再判断下一步该做什么' + delimiter
    text = sentence * 8
    row = ChatMessage('assistant', '')
    row.set_width(520)
    row.set_generating(True)
    for part in [text[:140], text[140:], '\n\n另一段。']:
        row.append(part)
        row.stream.flush()
    row.stream.finish()
    row.set_generating(False)
    app.processEvents()
    visible = row.body.toPlainText().splitlines()
    assert len(visible) >= 4 and visible[-1] == '另一段。'
    assert all(line.endswith(delimiter) for line in visible[:-1])
    assert row.copy_text() == text + '\n另一段。'
    row.set_width(768)
    row.apply_appearance(Preferences(chat_font_size=18))
    assert row.body.toPlainText().splitlines() == visible
    assert row.copy_text() == text + '\n另一段。'
    row.close()
    row.deleteLater()


def test_list_continuations_preserve_breaks_without_extra_numbers():
    app = QApplication.instance() or QApplication([])
    row = ChatMessage('assistant', '')
    row.set_width(520)
    row.append("1. **计算方法（示例）**  \n   `x + y`，  \n   再检查结果。\n2. 保存记录。\n   - 记录时间")
    row.stream.finish()
    app.processEvents()
    first = row.body.document().begin()
    assert first.textList().count() == 2
    assert first.text().splitlines() == ["计算方法（示例）", "x + y，", "再检查结果。"]
    assert first.next().text() == '保存记录。'
    assert first.next().next().textList().count() == 1
    row.close()
    row.deleteLater()


def test_prose_breaks_leave_structured_markdown_intact():
    app = QApplication.instance() or QApplication([])
    text = "证据和结论由同一行承载。" * 17
    source = (f"- {text}\n\n> {text}\n\n```text\n{text}\n```\n\n"
              f"| 指标 | 说明 |\n|---|---|\n| 延迟 | {text} |\n\n"
              f"说明：`{text}`。\n\n“{text}”")
    row = ChatMessage("assistant", "")
    row.set_width(768)
    row.append(source)
    row.stream.finish()
    app.processEvents()
    assert row.body.toPlainText().count(text) == 6
    row.close()
    row.deleteLater()


def test_dense_inline_code_keeps_ink_and_links_without_a_row_of_pills(monkeypatch):
    from codepulse.desktop.chat import desktop_chat_widgets as widgets
    from PySide6.QtGui import QTextCursor

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "")
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(768)
    painted = []
    monkeypatch.setattr(widgets, "_paint_inline_pill_slice",
                        lambda painter, rect, *args, **kwargs: painted.append(rect.top()))
    row.append("校验 `alpha`、`beta`、`gamma`、`https://example.org`。\n\n保留 `single`。")
    row.stream.finish()
    app.processEvents()
    row.body.viewport().grab()
    doc = row.body.document()
    assert len(row.body._inline_codes) == 5
    begin, end = row.body._inline_codes[3]
    cursor = QTextCursor(doc)
    cursor.setPosition(begin)
    cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
    assert cursor.charFormat().isAnchor()
    assert painted and min(painted) > doc.documentLayout().blockBoundingRect(doc.begin()).bottom()
    row.close()
    row.deleteLater()


@pytest.mark.parametrize("step", [0, 7, 31])
def test_review_table_and_bold_lead_have_stable_boundaries(step):
    app = QApplication.instance() or QApplication([])
    detail = "检查失败回滚和重试时的计数。" * 10
    source = ("## 维度对照\n\n| 功能 | 证据 |\n|---|---|\n| 支付 | 重试 |\n\n"
              "**可靠性如何？** " + detail + "参考 `check.py`。\n\n"
              "- **列表不分开。** " + detail + "\n\n"
              "> **引用不分开。** " + detail + "\n\n"
              "```md\n**代码不分开。** " + detail + "\n```")
    row = ChatMessage("assistant", "")
    row.set_width(768)
    if step:
        row.set_generating(True)
        for pos in range(0, len(source), step):
            row.append(source[pos:pos + step])
            row.stream.flush()
    else:
        row.append(source)
    row.stream.finish()
    row.set_generating(False)
    app.processEvents()
    doc = row.body.document()
    assert row._md_text == source
    assert row.plain_text().startswith("维度对照\n功能\n证据\n支付\n重试")
    assert row.plain_text().count(detail) == 4
    assert "check.py" in row.plain_text()
    block = doc.begin()
    headings = []
    while block.isValid():
        if block.blockFormat().headingLevel():
            headings.append((block.blockFormat().headingLevel(), block.text()))
        block = block.next()
    assert headings == [(2, "维度对照"), (3, "可靠性如何？")]
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('streamed', [False, True])
def test_section_gaps_remain_compact_after_streaming_and_font_changes(streamed):
    from codepulse.desktop.chat.desktop_chat_code import MAJOR_DIVIDER_PROP
    app = QApplication.instance() or QApplication([])
    source = ('读完了整个项目的核心代码，以下是我的直接评价：\n\n---\n\n'
              '## 项目概览\n\n这是一个智能实验室预约系统。\n\n---\n\n'
              '## 优点\n\n### 结构规范\n\n- 后端 MVC 分层清晰\n- 统一的返回格式')
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(900)
    if streamed:
        row.set_generating(True)
        for offset in range(0, len(source), 7):
            row.append(source[offset:offset + 7])
            row.stream.flush()
    else:
        row.append(source)
    row.stream.finish()
    row.set_generating(False)
    for size in (16, 24, 20, 16):
        row.apply_appearance(replace(Preferences(), chat_font_size=size))
        for _ in range(5):
            app.processEvents()
        document = row.body.document()
        layout = document.documentLayout()
        previous = None
        rules = 0
        block = document.firstBlock()
        while block.isValid():
            if block.blockFormat().boolProperty(MAJOR_DIVIDER_PROP):
                rules += 1
                assert not block.text() and block.blockFormat().lineHeight() == 1
            if block.text():
                if block.blockFormat().headingLevel() and previous is not None:
                    gap = layout.blockBoundingRect(block).top() - layout.blockBoundingRect(previous).bottom()
                    # An explicit divider must not add a body-height blank line.
                    top_margin = block.blockFormat().topMargin()
                    heading_px = (block.begin().fragment().charFormat().font().pixelSize()
                                  if not block.begin().atEnd() else size)
                    assert 0 <= gap <= top_margin + round(heading_px * 1.65) + 1
                previous = block
            block = block.next()
        assert rules == 2
        assert '项目概览' in row.copy_text()
        assert '后端 MVC 分层清晰' in row.copy_text()
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('size', [13, 14, 18, 24])
def test_heading_levels_step_clearly_above_the_body(size):
    """正文标题保持克制、逐级分明的阶梯，且随字号档缩放。

    h3 只比正文大一档（+1px 左右），依靠 700 字重与段落留白起块，
    不因标题过大把对话撑散。
    """
    app = QApplication.instance() or QApplication([])
    source = ('## 二级标题\n\n正文一段。\n\n### 三级标题\n\n正文两段。\n\n# 一级标题\n\n正文三段。')
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(900)
    row.apply_appearance(replace(Preferences(), chat_font_size=size))
    row.append(source)
    row.stream.finish()
    for _ in range(5):
        app.processEvents()

    sizes = {}
    document = row.body.document()
    block = document.firstBlock()
    while block.isValid():
        level = block.blockFormat().headingLevel()
        if block.text():
            fragment = block.begin()
            if not fragment.atEnd() and fragment.fragment().isValid():
                pixels = fragment.fragment().charFormat().font().pixelSize()
                if level:
                    sizes[level] = pixels
                elif '正文' in block.text():
                    sizes.setdefault('body', pixels)
        block = block.next()

    body = sizes['body']
    assert body == size, "正文字号没按档位落下来"
    assert sizes[3] == body + 2, "h3 应保持清晰克制的阶梯（既分明又不过大）"
    assert sizes[1] <= round(body * 1.4), "h1 过于庞大，挤压对话阅读区"
    assert sizes[3] < sizes[2] < sizes[1], "标题阶梯必须保持 h1 > h2 > h3"
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('size', [14, 18, 24])
def test_a_fully_bold_line_reads_as_a_section_heading(size):
    """短小节名 `**标题**` 适度升档；编号条目 `**2. 修复…**` 保持正文号。"""
    app = QApplication.instance() or QApplication([])
    long_bold = '**' + '这是一条很长很长的加粗句子，长到它应该老老实实当正文而不是标题，' * 2 + '**'
    source = ('开头一句话，让标题不是全文第一段。\n\n**他的身份和内容方向**\n\n'
              '他是 B 站综合生活、旅行区的 UP 主。\n\n'
              '**2. 修复编辑图书会重置可借册数**\n\n'
              '正文里 **局部加粗** 不算标题。\n\n' + long_bold + '\n\n结尾一段。')
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(900)
    row.apply_appearance(replace(Preferences(), chat_font_size=size))
    row.append(source)
    row.stream.finish()
    for _ in range(5):
        app.processEvents()

    seen = {}
    document = row.body.document()
    block = document.firstBlock()
    while block.isValid():
        text = block.text().strip()
        if text:
            fragment = block.begin()
            pixels = (fragment.fragment().charFormat().font().pixelSize()
                      if not fragment.atEnd() and fragment.fragment().isValid() else size)
            seen[text[:10]] = (pixels, block.blockFormat().topMargin())
        block = block.next()

    def look(prefix):
        for text, value in seen.items():
            if text.startswith(prefix):
                return value
        raise AssertionError(f"没找到段落 {prefix!r}，实际有 {list(seen)}")

    # 键是段落前 10 个字；markdown 的 `**` 不进正文文本。
    heading_px, heading_top = look('他的身份和内容方向')
    assert heading_px == size + 2, "短小节名应适度升档且不过大"
    assert heading_top > 0, "伪标题上面没有留白，会和上一段粘在一起"
    assert look('2. 修复编辑图书会')[0] == size, "编号加粗条目不应被放大成大标题"
    assert look('他是 B 站综合生活')[0] == size, "正文被连坐放大了"
    assert look('正文里 局部加粗')[0] == size, "行内加粗不该当标题"
    assert look('这是一条很长很长的加')[0] == size, "长加粗句被误判成标题"
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('streamed', [False, True])
@pytest.mark.parametrize('source', [
    ('1. ### 高优先级\n- 生产环境默认口令\n- 前端主包过大\n\n'
     '2. ### 中优先级\n- 请求鉴权查库\n\n'
     '3. ### 低优先级\n'),
    ('1. ### 高优先级\n   - 生产环境默认口令\n   - 前端主包过大\n\n'
     '1. ### 中优先级\n   - 请求鉴权查库\n\n'
     '1. ### 低优先级\n'),
    ('### 高优先级\n- 生产环境默认口令\n- 前端主包过大\n\n'
     '### 中优先级\n- 请求鉴权查库\n\n'
     '### 低优先级\n'),
    ('**高优先级**\n- 生产环境默认口令\n- 前端主包过大\n\n'
     '**中优先级**\n- 请求鉴权查库\n\n'
     '**低优先级**\n'),
    ('### 🔴 高优先级\n- 生产环境默认口令\n- 前端主包过大\n\n'
     '### 🟡 中优先级\n- 请求鉴权查库\n\n'
     '### 🟢 低优先级\n'),
])
def test_priority_headings_stay_clean_without_injected_numbers(streamed, source):
    from codepulse.stream_markdown import PlainLabelStream, plain_response_labels

    app = QApplication.instance() or QApplication([])
    stream = PlainLabelStream()
    rebuilt = ''
    for offset in range(0, len(source), 5):
        rebuilt = stream.render(source[:offset + 5])
    assert rebuilt == plain_response_labels(source)

    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(900)
    if streamed:
        row.set_generating(True)
        for offset in range(0, len(source), 5):
            row.append(source[offset:offset + 5])
            row.stream.flush()
        row.stream.finish()
        row.set_generating(False)
    else:
        row.append(source)
        row.stream.finish()
    for _ in range(5):
        app.processEvents()

    blocks = []
    block = row.body.document().firstBlock()
    while block.isValid():
        if block.text().strip() or block.textList() is not None:
            tl = block.textList()
            blocks.append((block.text().strip(), tl is not None))
        block = block.next()

    assert blocks == [
        ('高优先级', False),
        ('生产环境默认口令', True),
        ('前端主包过大', True),
        ('中优先级', False),
        ('请求鉴权查库', True),
        ('低优先级', False),
    ]
    assert '高优先级' in row.copy_text()
    assert row._md_text == source
    row.close()
    row.deleteLater()


def test_nested_ordered_list_starting_after_two_stays_nested():
    app = QApplication.instance() or QApplication([])
    source = ('1. **高优先级**\n   1. 第一项\n   2. 第二项\n\n'
              '2. **中优先级**\n   3. 第三项\n   4. 第四项\n')
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(900)
    row.append(source)
    row.stream.finish()
    for _ in range(5):
        app.processEvents()

    items = []
    block = row.body.document().firstBlock()
    while block.isValid():
        tl = block.textList()
        if tl is not None:
            items.append((block.text().strip(), tl.itemText(block), tl.format().indent()))
        block = block.next()

    assert items == [
        ('高优先级', '1. ', 1),
        ('第一项', '1. ', 2),
        ('第二项', '2. ', 2),
        ('中优先级', '2. ', 1),
        ('第三项', '3. ', 2),
        ('第四项', '4. ', 2),
    ]
    row.close()
    row.deleteLater()


@pytest.mark.parametrize("size", [13, 16, 18])
def test_bold_measurements_keep_body_size_in_chat_and_markdown(size):
    from PySide6.QtGui import QTextDocument
    from codepulse.desktop.chat.desktop_markdown import style_markdown

    app = QApplication.instance() or QApplication([])
    values = ['60 FPS', '60.0 FPS', '约 44.7 FPS', '帧率提升 35%', '120 Hz', '1,024 MB/s']
    source = '\n\n'.join([*(f'**{v}**' for v in values), '### 实测 60 FPS', '**实测帧率**'])
    row = ChatMessage('assistant', '')
    try:
        row.set_width(710)
        row.apply_appearance(Preferences(chat_font_size=size))
        row.append(source)
        row.stream.finish()
        app.processEvents()
        preview = QTextDocument()
        preview.setMarkdown(source)
        style_markdown(preview, size=size)
        for doc in (row.body.document(), preview):
            for value in values:
                fmt = doc.find(value).charFormat()
                assert fmt.font().pixelSize() == size
                assert fmt.fontWeight() == 700
            for heading in ('实测 60 FPS', '实测帧率'):
                assert doc.find(heading).charFormat().font().pixelSize() == size + 2
    finally:
        row.close()
        row.deleteLater()


def test_isolated_priority_heading_and_fenced_code_stay_literal(monkeypatch):
    from codepulse.stream_markdown import plain_response_labels
    from codepulse.prompt import build_system_prompt

    isolated = '### 高优先级\n\n只有单独一节说明。\n\n## 建议的修复优先级\n'
    assert plain_response_labels(isolated) == isolated

    fenced = '```markdown\n### 高优先级\n### 中优先级\n1. ### 保留原样\n```\n'
    assert plain_response_labels(fenced) == fenced

    monkeypatch.setenv('CODEPULSE_HARNESS_PROFILE', 'legacy')
    prompt = build_system_prompt()
    assert '并列要点用无序列表' in prompt
    assert '有先后依赖的步骤才编号，各节从 1 开始' in prompt


@pytest.mark.parametrize('streamed', [False, True])
@pytest.mark.parametrize('heading_tpl', ['**{}**', '**{}：**', '### {}', '{}'])
def test_cross_section_chained_ordered_lists_reset_under_priority_headings(streamed, heading_tpl):
    from codepulse.stream_markdown import PlainLabelStream, plain_response_labels

    app = QApplication.instance() or QApplication([])
    source = (
        f"{heading_tpl.format('高优先级')}\n\n"
        "1. 生产环境可能默认使用弱口令\n"
        "2. 前端主包体积偏大\n\n"
        f"{heading_tpl.format('中优先级')}\n\n"
        "3. 每个带 Token 的请求都会查库\n"
        "4. 物理删除触发条件过严\n"
        "5. README 已过时\n\n"
        f"{heading_tpl.format('低优先级')}\n\n"
        "6. 编译警告来自字段默认值\n"
        "7. 角色分配未校验禁用状态\n"
    )
    stream = PlainLabelStream()
    rebuilt = ''
    for offset in range(0, len(source), 7):
        rebuilt = stream.render(source[:offset + 7])
    assert rebuilt == plain_response_labels(source)
    assert stream.revision == 0

    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(900)
    if streamed:
        row.set_generating(True)
        for offset in range(0, len(source), 7):
            row.append(source[offset:offset + 7])
            row.stream.flush()
        row.stream.finish()
        row.set_generating(False)
    else:
        row.append(source)
        row.stream.finish()
    for _ in range(5):
        app.processEvents()

    items = []
    block = row.body.document().firstBlock()
    while block.isValid():
        tl = block.textList()
        if tl is not None:
            items.append((block.text().strip(), tl.itemText(block), tl.format().start()))
        block = block.next()

    assert [mark for _txt, mark, _start in items] == [
        '1. ', '2. ',
        '1. ', '2. ', '3. ',
        '1. ', '2. ',
    ]
    assert all(start == 1 for _txt, _mark, start in items)
    assert row._md_text == source
    row.close()
    row.deleteLater()


def test_phase_headings_preserve_sequential_step_numbers():
    from codepulse.stream_markdown import plain_response_labels

    phases = (
        "### 第一阶段：准备\n\n1. 安装依赖\n2. 初始化库\n\n"
        "### 第二阶段：发布\n\n3. 打包产物\n4. 启动服务\n"
    )
    assert plain_response_labels(phases) == phases

    fenced = (
        "```markdown\n**高优先级**\n1. 甲\n\n**中优先级**\n2. 乙\n```\n"
    )
    assert plain_response_labels(fenced) == fenced


def test_priority_heading_lift_and_list_item_rhythm_are_well_proportioned():
    from codepulse.desktop.theme import desktop_typography as typography

    app = QApplication.instance() or QApplication([])
    source = (
        "### 高优先级\n\n"
        "- **生产弱口令**：开发环境凭证被设为默认配置。\n"
        "- **首屏包偏大**：全量引入 UI 组件导致体积偏高。\n\n"
        "### 中优先级\n\n"
        "- **Token 查库热点**：高并发下可能放大数据库压力。\n"
        "- **文档已过期**：迁移说明未跟进最新版本。\n"
    )
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(900)
    row.apply_appearance(replace(Preferences(), chat_font_size=15))
    row.append(source)
    row.stream.finish()
    for _ in range(5):
        app.processEvents()

    doc = row.body.document()
    blocks = []
    b = doc.firstBlock()
    while b.isValid():
        if b.text().strip():
            blocks.append(b)
        b = b.next()

    mid_heading = blocks[3]
    first_item = blocks[1]
    assert mid_heading.text().strip() == '中优先级'
    assert mid_heading.blockFormat().topMargin() == round(15 * typography.CHAT_HEADING_SUB_LIFT_RATIO)
    assert mid_heading.blockFormat().bottomMargin() == round(15 * typography.CHAT_HEADING_DROP_RATIO)
    assert first_item.blockFormat().bottomMargin() == round(15 * typography.CHAT_LIST_ITEM_GAP_RATIO)
    assert first_item.blockFormat().bottomMargin() > mid_heading.blockFormat().bottomMargin()
    assert mid_heading.blockFormat().topMargin() > first_item.blockFormat().bottomMargin()
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('streamed', [False, True])
def test_priority_tiers_chapter_hairlines_blockquotes_and_list_alignment(streamed):
    from codepulse.desktop.chat.desktop_chat_code import MAJOR_DIVIDER_PROP, PRIORITY_TIER_PROP
    from codepulse.desktop.theme import desktop_typography as typography

    app = QApplication.instance() or QApplication([])
    source = (
        "总述一段。\n\n"
        "> 注意：仅基于静态配置核对。\n\n"
        "## 分级检查结果\n\n"
        "### 高优先级\n\n"
        "- **凭证外泄**：含明文密码。\n\n"
        "### 中优先级\n\n"
        "- **查库热点**：可缓存。\n\n"
        "### 低优先级\n\n"
        "- **编译警告**：补充注解。\n\n"
        "## 下一步建议\n\n"
        "1. **阻断风险**\n"
        "   1. 去掉默认配置\n"
        "   2. 显式激活环境\n"
        "2. **补充测试**\n"
    )
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(900)
    row.apply_appearance(replace(Preferences(), chat_font_size=15))
    if streamed:
        row.set_generating(True)
        for offset in range(0, len(source), 6):
            row.append(source[offset:offset + 6])
            row.stream.flush()
        row.stream.finish()
        row.set_generating(False)
    else:
        row.append(source)
        row.stream.finish()
    for _ in range(5):
        app.processEvents()

    doc = row.body.document()
    by_text = {}
    b = doc.firstBlock()
    while b.isValid():
        t = b.text().strip()
        if t:
            by_text[t] = b
        b = b.next()

    assert by_text['高优先级'].blockFormat().property(PRIORITY_TIER_PROP) == 'high'
    assert by_text['中优先级'].blockFormat().property(PRIORITY_TIER_PROP) == 'medium'
    assert by_text['低优先级'].blockFormat().property(PRIORITY_TIER_PROP) == 'low'
    assert by_text['高优先级'].blockFormat().leftMargin() >= 10
    assert not by_text['分级检查结果'].blockFormat().property(PRIORITY_TIER_PROP)
    assert not by_text['分级检查结果'].blockFormat().boolProperty(MAJOR_DIVIDER_PROP)
    assert not by_text['下一步建议'].blockFormat().boolProperty(MAJOR_DIVIDER_PROP)
    assert by_text['分级检查结果'].blockFormat().topMargin() == round(15 * typography.CHAT_HEADING_LIFT_RATIO)
    assert by_text['下一步建议'].blockFormat().topMargin() == round(15 * typography.CHAT_HEADING_LIFT_RATIO)

    quote = by_text['注意：仅基于静态配置核对。']
    assert quote.blockFormat().leftMargin() == typography.quote_indent_width(15)

    # 格式塔父子列表：父级进入子项紧凑，同级顶级项保持宽松。
    parent = by_text['阻断风险']
    assert parent.blockFormat().bottomMargin() == round(15 * typography.CHAT_NESTED_LIST_GAP_RATIO)
    assert by_text['显式激活环境'].blockFormat().bottomMargin() == round(15 * typography.CHAT_LIST_ITEM_GAP_RATIO)

    # 两位数序号（1..10）与一位数序号保持同一左缩进边界，不再错位。
    assert doc.indentWidth() == typography.list_indent_width(15)
    assert by_text['阻断风险'].blockFormat().leftMargin() == 0
    row.close()
    row.deleteLater()


def test_unindented_sub_bullets_and_document_markdown_parity():
    from PySide6.QtGui import QTextDocument
    from codepulse.desktop.chat.desktop_chat_code import PRIORITY_TIER_PROP
    from codepulse.desktop.chat.desktop_markdown import style_markdown
    from codepulse.stream_markdown import plain_response_labels

    # 有序条目下穿插未缩进的子要点（- 说明）时，同节后续序号仍按重置后的偏移连续递增。
    mixed = (
        "### 高优先级\n\n"
        "1. 第一项\n"
        "- 子说明 A\n"
        "2. 第二项\n\n"
        "### 中优先级\n\n"
        "3. 第三项\n"
        "- 子说明 B\n"
        "4. 第四项\n"
    )
    assert plain_response_labels(mixed) == (
        "### 高优先级\n\n"
        "1. 第一项\n"
        "- 子说明 A\n"
        "2. 第二项\n\n"
        "### 中优先级\n\n"
        "1. 第三项\n"
        "- 子说明 B\n"
        "2. 第四项\n"
    )

    # 右侧文档预览（desktop_markdown）与聊天区共享优先级竖条属性及编号后缀。
    QApplication.instance() or QApplication([])
    doc = QTextDocument()
    doc.setMarkdown("**高优先级**\n\n1. 弱口令\n2. 主包偏大\n\n### 中优先级\n\n- 查库热点\n")
    style_markdown(doc)

    seen = {}
    b = doc.firstBlock()
    while b.isValid():
        t = b.text().strip()
        if t:
            seen[t] = b
        b = b.next()

    assert seen['高优先级'].blockFormat().property(PRIORITY_TIER_PROP) == 'high'
    assert seen['中优先级'].blockFormat().property(PRIORITY_TIER_PROP) == 'medium'
    assert seen['弱口令'].textList().itemText(seen['弱口令']) == '1. '


@pytest.mark.parametrize('size', [13, 15, 18])
def test_ordered_list_marker_gap_and_two_digit_alignment_in_chat_and_preview(size):
    from PySide6.QtGui import QFontMetricsF, QTextDocument
    from codepulse.desktop.chat.desktop_markdown import style_markdown
    from codepulse.desktop.theme import desktop_typography as typography

    app = QApplication.instance() or QApplication([])
    short_src = "这样看：\n\n1. 第一步\n2. 第二步\n3. 第三步\n"
    long_src = "\n".join(f"{i}. 第 {i} 项" for i in range(1, 11)) + "\n"

    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(720)
    row.apply_appearance(replace(Preferences(), chat_font_size=size))
    row.append(short_src)
    row.stream.finish()
    for _ in range(4):
        app.processEvents()

    doc = row.body.document()
    first = doc.findBlock(doc.find('第一步').position())
    marker_text = first.textList().itemText(first)
    assert marker_text == '1. '
    metrics = QFontMetricsF(first.charFormat().font())
    marker_left = doc.indentWidth() - metrics.horizontalAdvance(' ') - metrics.horizontalAdvance(marker_text)
    assert marker_left >= 1.0
    assert first.blockFormat().leftMargin() == 0

    row.close()
    row.deleteLater()

    ten_row = ChatMessage('assistant', '')
    ten_row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    ten_row.show()
    ten_row.set_width(720)
    ten_row.apply_appearance(replace(Preferences(), chat_font_size=size))
    ten_row.append(long_src)
    ten_row.stream.finish()
    for _ in range(4):
        app.processEvents()

    ten_doc = ten_row.body.document()
    tenth = ten_doc.findBlock(ten_doc.find('第 10 项').position())
    ten_metrics = QFontMetricsF(tenth.charFormat().font())
    ten_gutter = tenth.blockFormat().leftMargin()
    ten_left = ten_doc.indentWidth() + ten_gutter - ten_metrics.horizontalAdvance(' ') - ten_metrics.horizontalAdvance('10. ')
    assert ten_left >= 1.5
    ten_row.close()
    ten_row.deleteLater()

    preview = QTextDocument()
    preview.setMarkdown("> 引用第一段\n\n> 引用第二段\n\n" + long_src)
    typography.set_ui_font_size(size)
    try:
        style_markdown(preview)
    finally:
        typography.set_ui_font_size(typography.BODY_SIZE)
    q1 = preview.findBlock(preview.find('引用第一段').position())
    assert q1.blockFormat().bottomMargin() == round(q1.begin().fragment().charFormat().font().pixelSize() * typography.CHAT_QUOTE_GAP_RATIO)
    p10 = preview.findBlock(preview.find('第 10 项').position())
    assert p10.textList().itemText(p10) == '10. '
    p10_metrics = QFontMetricsF(p10.charFormat().font())
    p10_left = preview.indentWidth() + p10.blockFormat().leftMargin() - p10_metrics.horizontalAdvance(' ') - p10_metrics.horizontalAdvance('10. ')
    assert p10_left >= 1.5


def test_contiguous_quote_rule_is_uniform_without_overlap_spot():
    from codepulse.desktop.theme import desktop_theme as theme

    app = QApplication.instance() or QApplication([])
    theme.set_theme(theme.DARK)
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(720)
    row.apply_appearance(replace(Preferences(), theme='dark', chat_font_size=15))
    row.append("> 引用第一段用于检查左侧竖线。\n>\n> 引用第二段用于检查中间连接处。\n")
    row.stream.finish()
    for _ in range(5):
        app.processEvents()
    row.body.setStyleSheet(row.body.styleSheet() + " background:#111113;")
    img = row.body.viewport().grab().toImage()
    dpr = img.devicePixelRatio()
    # Scan the vertical bar column (x in 1..6 logical px) across the quote height.
    bar_lumas = []
    for y in range(round(6 * dpr), img.height() - round(6 * dpr)):
        col_max = max(img.pixelColor(x, y).red() for x in range(round(1 * dpr), round(7 * dpr)))
        if col_max > 35:
            bar_lumas.append(col_max)
    assert len(bar_lumas) > 10
    # Exclude the 2px rounded end-caps at top/bottom; the seamless bar interior
    # must stay completely uniform across the inter-block join.
    interior = bar_lumas[2:-2]
    assert max(interior) - min(interior) <= 6
    row.close()
    row.deleteLater()



