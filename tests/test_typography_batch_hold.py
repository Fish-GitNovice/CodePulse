"""批量恢复时挂起排版控制器：样式与字号必须在收尾时按当前档补到位。

背景：``ChatTranscript.restore_batch`` 一次要造几十条消息，每个新控件都会收到
Polish / StyleChange / FontChange，而每条消息的样式表又会把事件级联给整棵子树。
逐事件缩放里绝大多数的 ``_style`` 什么都不用改、``_font`` 也定不了字号，纯属白跑，
于是批量期间挂起、收尾对整页补一遍。这两条用例守的就是"挂起不改变结果"。
"""
from dataclasses import replace

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from codepulse.desktop.theme import desktop_scaling
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from test_font_styles import qapp, window  # noqa: F401


def test_hold_defers_scaling_until_release(window):
    controller = desktop_scaling.controller()
    assert controller is not None
    label = QLabel("甲", window)
    label.show()
    QApplication.processEvents()

    controller.hold()
    theme.style_widget(label, "color:@ink; font-size:12px;")
    # 挂起期间保持设计值，不被当前档改掉。
    assert "font-size:12px" in label.styleSheet()

    controller.hold()  # 嵌套：内层释放不刷新
    controller.release()
    assert "font-size:12px" in label.styleSheet()

    controller.release(label)
    expected = f"font-size:{typography.ui_px(12)}px"
    assert expected in label.styleSheet()
    # 幂等：再释放一次不会往回缩。
    controller.release(label)
    assert expected in label.styleSheet()


@pytest.mark.parametrize("size", [18, 12])
def test_restore_batch_lands_final_scale(window, size):
    window._apply_appearance(
        replace(window.preferences, chat_font_size=size), fields={"chat_font_size"})
    QApplication.processEvents()
    transcript = window.transcript

    with transcript.restore_batch():
        for index in range(3):
            transcript.start_message("user", f"第 {index} 条")

    messages = list(transcript.messages)
    assert len(messages) == 3
    for message in messages:
        assert message.time_label.font().pixelSize() == typography.ui_px(12)
        # 用户行的标题标签是 12px 设计值；正文是用户选定的绝对字号，不参与缩放。
        assert message.heading.font().pixelSize() == typography.ui_px(12)
        assert message.body.font().pixelSize() == size
        assert message.footer_slot.height() >= message.time_label.fontMetrics().height()
