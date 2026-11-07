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
                    assert 0 <= gap <= size * 1.8
                previous = block
            block = block.next()
        assert '项目概览' in row.copy_text()
        assert '后端 MVC 分层清晰' in row.copy_text()
    row.close()
    row.deleteLater()
