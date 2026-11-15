"""行级 QSS 只写一次，但换主题必须重写。

背景：`ChatMessage` 构造时就把行级 STYLE 落下（在子控件之前），所以
`apply_appearance` 不该再写第二遍——写在构造之后等于让 9 个各自带样式表的
子控件整树重解析，实测 3.9 ms/条 vs 0.15 ms/条。这两条用例守的是"只写一次"
不会退化成"换主题也不写"。
"""
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import message_appearance_signature
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.glass.surface import STYLE
from test_font_styles import qapp, window  # noqa: F401  （夹具）


def test_row_stylesheet_is_applied_once_per_message(window, monkeypatch):
    calls = []
    original = theme.style_widget

    def counting(widget, text, **kwargs):
        if text is STYLE:
            calls.append(widget)
        return original(widget, text, **kwargs)

    monkeypatch.setattr(theme, "style_widget", counting)
    transcript = window.transcript
    with transcript.restore_batch():
        for index in range(5):
            transcript.start_message("user", f"第 {index} 条")
    QApplication.processEvents()

    # 每条消息恰好一次：构造时的那次。apply_appearance 不再补第二遍。
    assert len(calls) == 5
    assert {id(message) for message in transcript.messages} == {id(w) for w in calls}


def test_row_stylesheet_is_rewritten_when_theme_changes(window):
    transcript = window.transcript
    original = theme.current()
    with transcript.restore_batch():
        message = transcript.start_message("user", "换主题之后墨色要跟着换")
    QApplication.processEvents()
    light_sheet = message.styleSheet()
    assert light_sheet

    try:
        theme.set_theme("dark" if original != "dark" else "light")
        message.apply_appearance(window._appearance_preferences)
        QApplication.processEvents()
        assert message.styleSheet() != light_sheet
        # 指纹要跟着新主题走，否则下次换回来时会被误判成"没变"。
        assert message._row_style_signature == message_appearance_signature(
            window._appearance_preferences)
    finally:
        theme.set_theme(original)
        message.apply_appearance(window._appearance_preferences)
        QApplication.processEvents()

    assert message.styleSheet() == light_sheet
