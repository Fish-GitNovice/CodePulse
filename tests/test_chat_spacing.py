"""Hidden Markdown rules must not leave blank body lines between sections."""
from dataclasses import replace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.preferences import Preferences


@pytest.mark.parametrize('streamed', [False, True])
def test_section_gaps_remain_compact_after_streaming_and_font_changes(streamed):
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
        block = document.firstBlock()
        while block.isValid():
            if block.text():
                if block.blockFormat().headingLevel() and previous is not None:
                    gap = layout.blockBoundingRect(block).top() - layout.blockBoundingRect(previous).bottom()
                    # 边界要跟着**标题自己的**行盒走：标题阶梯按倍数（h2 = 1.55×）
                    # 之后，行盒比正文高一大截，原来按 `size * 1.8` 卡的口径会把
                    # 正常排版判成"多出一个空行"。真正要挡的是隐藏的 `---` 留下的
                    # 空正文块——它会在上面再加一整行 `chat_line_height`。
                    top_margin = block.blockFormat().topMargin()
                    heading_px = (block.begin().fragment().charFormat().font().pixelSize()
                                  if not block.begin().atEnd() else size)
                    assert 0 <= gap <= top_margin + round(heading_px * 1.65) + 1
                previous = block
            block = block.next()
        assert '项目概览' in row.copy_text()
        assert '后端 MVC 分层清晰' in row.copy_text()
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('size', [13, 14, 18, 24])
def test_heading_levels_step_clearly_above_the_body(size):
    """正文标题必须**明显**大过正文，而且要随字号档一起长。

    2026-11-20 用户截图：`### 他的身份和内容方向` 和正文几乎一样大，读起来只是
    "加粗了一行字"，而同一份材料里的 `## 问题根因` 才像标题——因为标题尺寸当时
    是**固定像素**（`font_size + {1:8, 2:5, 3:3}`），字号的倍率不跟着档位走，
    h3 只有 1.21 倍。现在按倍数给：h3 落在原来 h2 的位置，h1/h2 保持次序。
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
    assert sizes[3] >= round(body * 1.3), "h3 只比正文高一点，读起来还是正文"
    assert sizes[3] < sizes[2] < sizes[1], "标题阶梯必须保持 h1 > h2 > h3"
    row.close()
    row.deleteLater()


@pytest.mark.parametrize('size', [14, 18, 24])
def test_a_fully_bold_line_reads_as_a_section_heading(size):
    """`**他的身份和内容方向**` 必须排成标题，而不是"加粗了一行正文"。

    模型的常用写法不是 `###` 而是整行加粗：这类段落 headingLevel 是 0、字号等于
    正文，只有一个 700 的字重。中文黑体 500→700 的笔画差别有限，短行在深色底上
    甚至比正文更弱——2026-11-20 用户截图（「标题不明显」）就是这个，只改真标题
    的阶梯对它毫无作用。
    """
    app = QApplication.instance() or QApplication([])
    long_bold = '**' + '这是一条很长很长的加粗句子，长到它应该老老实实当正文而不是标题，' * 2 + '**'
    source = ('开头一句话，让标题不是全文第一段。\n\n**他的身份和内容方向**\n\n'
              '他是 B 站综合生活、旅行区的 UP 主。\n\n'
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
    assert heading_px >= round(size * 1.3), "整行加粗没升档，读起来还是加粗的正文"
    assert heading_top > 0, "伪标题上面没有留白，会和上一段粘在一起"
    assert look('他是 B 站综合生活')[0] == size, "正文被连坐放大了"
    assert look('正文里 局部加粗')[0] == size, "行内加粗不该当标题"
    assert look('这是一条很长很长的加')[0] == size, "长加粗句被误判成标题"
    row.close()
    row.deleteLater()
