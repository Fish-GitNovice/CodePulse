"""正文里的网址与本地路径：既要是链接色，也要真的点得动。

交付回答里模型常把产物路径直接写成纯文本（或者整行包在一对反引号里），
用户看到的就是一串和正文同色的灰字——看不出能点，也点不动。
"""
from dataclasses import replace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.preferences import Preferences

PATH = r'C:\Users\admin\.codepulse\users\0db0f91525639196\chats\dji-action4-3d\index.html'
URL = 'http://127.0.0.1:8123/'


def build(source, *, streamed=False, role='assistant'):
    app = QApplication.instance() or QApplication([])
    row = ChatMessage(role, '')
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
    for _ in range(5):
        app.processEvents()
    return row


def fragments(row, needle):
    """文档里所有包含 ``needle`` 的片段及其字符格式。"""
    found = []
    block = row.body.document().firstBlock()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and needle in fragment.text():
                found.append((fragment.text(), fragment.charFormat()))
            iterator += 1
        block = block.next()
    return found


@pytest.mark.parametrize('streamed', [False, True])
def test_bare_url_and_delivery_path_become_link_coloured_anchors(streamed):
    source = f'预览地址\n\n{URL}\n\n交付入口\n\n`{PATH}`\n'
    row = build(source, streamed=streamed)
    link = theme.token_color('link')
    try:
        (text, url), = fragments(row, '127.0.0.1')
        assert url.isAnchor(), '裸网址必须能点'
        assert url.anchorHref() == URL
        assert url.foreground().color().name() == link.name(), '链接不能和正文同色'
        assert url.fontUnderline()

        (chip, path), = fragments(row, 'index.html')
        assert chip == PATH
        assert path.isAnchor(), '交付路径必须能点'
        assert path.anchorHref().startswith('file:///')
        assert path.anchorHref().endswith('/dji-action4-3d/index.html')
        assert path.foreground().color().name() == link.name()
        assert path.fontUnderline()
        assert path.fontFixedPitch(), '行内芯片的字形保留，只换链接色'
    finally:
        row.close()
        row.deleteLater()


def test_fenced_code_keeps_paths_as_plain_text():
    row = build(f'示例：\n\n```bash\ncd {PATH}\n```\n')
    try:
        (_, code), = fragments(row, 'index.html')
        assert not code.isAnchor(), '围栏代码里的路径是示例，不该变成链接'
        assert code.foreground().color().name() != theme.token_color('link').name()
    finally:
        row.close()
        row.deleteLater()


def test_links_follow_the_theme_switch():
    """切主题时链接要跟着换档，锚点不能丢。"""
    # 同一进程里前面的用例可能把主题留在深色档，这里先钉到浅色再切。
    previous = theme.DARK if theme.is_dark() else theme.LIGHT
    theme.set_theme(theme.LIGHT)
    row = build(f'{URL}\n')
    light = theme.token_color('link').name()
    try:
        theme.set_theme(theme.DARK)
        row.apply_appearance(replace(Preferences(), chat_font_size=16))
        for _ in range(5):
            QApplication.instance().processEvents()
        (_, url), = fragments(row, '127.0.0.1')
        assert url.foreground().color().name() == theme.token_color('link').name()
        assert url.foreground().color().name() != light, '深色档要换一档链接蓝'
        assert url.isAnchor(), '换色不能把锚点弄丢'
    finally:
        theme.set_theme(previous)
        row.close()
        row.deleteLater()
