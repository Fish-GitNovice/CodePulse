"""外观设置的字段裁剪与预览生命周期。

这个文件原先覆盖的是「滑动条 + 步进按钮」那套控件：位置、单击步进、长按连发、
拖动期间走轻量重绘。那套控件已经随设置页改版换成数字框（QSpinBox）——没有
拖动、没有长按，`live` 那条轻量档也就无从触发，因此与控件形态绑死的用例一并
删除。保留下来的三条守的是与控件形态无关的契约：

1. 跟字体无关的调节（玻璃层、滚动条）不能顺带重排对话区；
2. 字体改动必须逐条落到消息上；
3. 关掉设置页要摘掉预览回调，不能继续被草稿牵着走。
"""
from types import SimpleNamespace
from dataclasses import replace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat import desktop_chat
from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import chat_line_height
from codepulse.preferences import Preferences, save_preferences

FONT_FIELDS = {"chat_font_size", "chat_font_family"}


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="offline", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    project = tmp_path / "appearance"
    project.mkdir(parents=True, exist_ok=True)
    save_preferences(desktop_panels.preferences_path(project), Preferences(theme=theme.LIGHT))
    client = desktop_glass.SilverDesktopApp(project)
    client.user_config_path = tmp_path / "unused-config.yaml"
    client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    theme.set_theme(theme.LIGHT)


@pytest.fixture
def recorded(monkeypatch):
    """记录每条消息收到的 `apply_appearance(preferences, fields)`。

    预览样例卡（设置页里那两条）也会被记下来——它们是**独立的两个短消息**，
    不是对话区那棵长文本树，用 `transcript_calls()` 分开看。
    """
    calls = []
    original = desktop_chat.ChatMessage.apply_appearance

    def recording(self, preferences, fields=None):
        calls.append((self, fields))
        return original(self, preferences, fields)

    monkeypatch.setattr(desktop_chat.ChatMessage, "apply_appearance", recording)
    return calls


def transcript_calls(window, recorded):
    """只保留对话区里的消息——性能账要算的就是这棵 O(消息数) 的树。"""
    messages = set(window.transcript.messages)
    return [(message, fields) for message, fields in recorded if message in messages]


def open_settings(window):
    window._open_settings_now()
    QApplication.processEvents()
    page = window._settings_dialog
    assert page is not None
    return page


def spin_of(page, field):
    from codepulse.desktop.settings.desktop_settings_widgets import FontSizeChoice
    spin = page.findChild(FontSizeChoice, f"appearance_{field}")
    assert spin is not None, f"找不到 {field} 的数字框"
    return spin


def test_non_font_changes_do_not_relayout_the_transcript(window, recorded, qapp):
    """按字段裁剪：跟消息无关的调节不该顺带重排每条消息的富文本。"""
    window._start_message("assistant", "一段正文。")
    qapp.processEvents()
    open_settings(window)

    recorded.clear()
    window._apply_settings(replace(window.preferences, glass_opacity=70), changed_fields={"glass_opacity"})
    QApplication.processEvents()
    assert not transcript_calls(window, recorded), "玻璃层不透明度跟消息无关"
    assert window._appearance_preferences.glass_opacity == 70

    recorded.clear()
    window._apply_settings(replace(window.preferences, scrollbar_width=16), changed_fields={"scrollbar_width"})
    QApplication.processEvents()
    assert not transcript_calls(window, recorded), "滚动条宽度只影响容器"
    assert "width:16px" in window.transcript.verticalScrollBar().styleSheet()


def test_font_change_reaches_every_message(window, qapp):
    """按字段裁剪不能把该做的事裁掉——字体类改动必须逐条落到消息上。"""
    import json

    first = window._start_message("assistant", "第一条。")
    second = window._start_message("assistant", "第二条。")
    qapp.processEvents()
    page = open_settings(window)
    page.web_bridge.savePreferences(json.dumps({"fontSize": 18}))
    QApplication.processEvents()
    for message in (first, second):
        assert message.body.font().pixelSize() == 18
        assert message.body.document().begin().blockFormat().lineHeight() == chat_line_height(18)
    page.reject()


def test_closing_the_settings_page_releases_the_preview(window, qapp):
    """关掉设置页后：预览回调被摘掉，界面不再被草稿牵着走。"""
    import json

    page = open_settings(window)
    page.web_bridge.savePreferences(json.dumps({"fontSize": 18}))
    assert window._appearance_preferences.chat_font_size == 18

    page.reject()
    QApplication.processEvents()
    assert window._settings_builder is None
    # 设置页改版后控件一变就落盘，关闭不回滚——两处应当一致。
    assert window._appearance_preferences.glass_opacity == window.preferences.glass_opacity

    # 回调已摘：没有挂载回调的 builder 推不出任何东西。
    builder = desktop_panels.SettingsDialog(window)
    assert builder._preview_flush is None
    builder._stop_preview()
    assert builder._preview_flush is None
