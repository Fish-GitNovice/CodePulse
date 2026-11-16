"""过程区里"给人读的内容"要和"工具行元数据"分得开。

一屏全是 #747577（@activity_ink）时，收尾行、工具行、验收记录长得一模一样，
用户看不出先读哪句（2026-11-16 截图）。旁注（验收记录、协作结果、重试说明）
走 @ink_soft，工具行保持 @activity_ink。
"""
from dataclasses import replace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.preferences import Preferences


def build():
    app = QApplication.instance() or QApplication([])
    row = ChatMessage('assistant', '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(900)
    activity = row.add_activity()
    activity.add_notice('验收记录\n· 产物 19 个')
    row.append('正文墨色')
    row._append_plain('旁注一行（meta）', 'meta')
    for _ in range(6):
        app.processEvents()
    return row, activity


def fragment_colour(row, needle):
    block = row.body.document().firstBlock()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and needle in fragment.text():
                return fragment.charFormat().foreground().color()
            iterator += 1
        block = block.next()
    raise AssertionError(f'找不到 {needle!r}')


def test_notes_are_darker_than_tool_row_metadata():
    previous = theme.DARK if theme.is_dark() else theme.LIGHT
    theme.set_theme(theme.LIGHT)
    row, activity = build()
    try:
        notice = activity._notices_label
        notice.ensurePolished()
        assert notice.palette().color(QPalette.ColorRole.WindowText).name() == theme.token('ink_soft')
        assert fragment_colour(row, '旁注一行').name() == theme.token('ink_soft')
        # 工具行仍是活动区的中性灰，旁注要明显比它重。
        assert theme.token('ink_soft') != theme.token('activity_ink')
        assert fragment_colour(row, '旁注一行').lightness() < theme.token_color('activity_ink').lightness()
        # 正文仍是最深的墨色，不能被旁注顶替。
        assert fragment_colour(row, '正文墨色').lightness() < fragment_colour(row, '旁注一行').lightness()
    finally:
        theme.set_theme(previous)
        row.close()
        row.deleteLater()


def test_notes_follow_the_dark_theme_switch():
    previous = theme.DARK if theme.is_dark() else theme.LIGHT
    theme.set_theme(theme.LIGHT)
    light = theme.token_color('ink_soft')
    row, activity = build()
    try:
        theme.set_theme(theme.DARK)
        row.apply_appearance(replace(Preferences(), chat_font_size=16))
        theme.refresh_widgets(row)
        for _ in range(5):
            QApplication.instance().processEvents()
        dark = theme.token_color('ink_soft')
        assert dark.name() != light.name(), '深色档要换一档，不能停在浅色的 #4b5563'
        notice = activity._notices_label
        notice.ensurePolished()
        assert notice.palette().color(QPalette.ColorRole.WindowText).name() == dark.name()
        assert fragment_colour(row, '旁注一行').name() == dark.name()
        assert dark.lightness() > theme.token_color('activity_ink').lightness()
    finally:
        theme.set_theme(previous)
        row.close()
        row.deleteLater()
