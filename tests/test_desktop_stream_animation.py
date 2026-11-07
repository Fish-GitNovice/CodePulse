"""设置里的「流式显示动效」必须真的落到流式渲染上。

终端侧一直有这条开关（`Transcript.instant`），桌面侧以前只有设置项、没有任何
渲染路径读它——拨过去毫无反应。链路要钉住四段：偏好 → 消息 → 渲染器 → 逐字揭示。
"""
from __future__ import annotations

from dataclasses import replace

import pytest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.preferences import Preferences


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def _row(text: str, *, animation: bool) -> ChatMessage:
    row = ChatMessage("assistant", "10:00")
    # live() 为真才会走逐字揭示那条分支（静止的历史消息本来就一次性落屏）。
    row._generating = True
    row.stream_animation = animation
    row.stream.text(text)
    row.stream.flush(animate=True)
    return row


def test_preference_reaches_the_message_and_the_renderer(qapp):
    row = ChatMessage("assistant", "10:00")
    row.apply_appearance(Preferences(), {"stream_animation"})
    assert row.stream_animation is True
    assert row.stream.animation is True

    row.apply_appearance(replace(Preferences(), stream_animation=False), {"stream_animation"})
    assert row.stream_animation is False
    assert row.stream.animation is False


def test_switch_off_shows_everything_received_without_reveal(qapp):
    text = "长文本" * 60
    animated = _row(text, animation=True)
    instant = _row(text, animation=False)
    # 开着动效：同一帧只揭示一部分（advance 是"追赶"式步进）。
    assert len(animated.body.toPlainText().strip()) < len(text)
    # 关掉动效：收到的内容当帧全量显示。
    assert instant.body.toPlainText().strip() == text
