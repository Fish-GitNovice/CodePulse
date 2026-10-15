"""Content-sized chat messages and alignment with the actual input card."""

from dataclasses import replace
from types import SimpleNamespace
import time

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from codepulse import desktop_glass
from codepulse.desktop_attachments import encode_image
from codepulse.desktop_chat import natural_text_width


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    client.resize(1280, 820)
    client.show()
    assert client._apply_settings(replace(client.preferences, theme="dark"), changed_fields={"theme"})
    client._set_chat_mode(True)
    settle(qapp)
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def settle(qapp):
    """Let posted widget/layout events settle without forcing message dimensions."""
    for _ in range(3):
        qapp.processEvents()
    QTest.qWait(25)
    qapp.processEvents()


def right_edge(widget, window):
    return widget.mapTo(window, QPoint(0, 0)).x() + widget.width()


def visual_lines(browser):
    total = 0
    block = browser.document().begin()
    while block.isValid():
        total += block.layout().lineCount()
        block = block.next()
    return total


def assert_body_fits(message):
    body = message.body
    assert body.horizontalScrollBar().maximum() == 0
    assert body.document().size().width() <= body.viewport().width() + 2
    assert body.document().size().height() <= body.viewport().height() + 2


def test_short_user_and_model_messages_shrink_to_their_content(window, qapp):
    user = window._start_message("user", "你好")
    model = window._start_message("assistant", "你好，很高兴见到你。")
    settle(qapp)

    available = window.transcript.viewport().width()
    assert user.user_bubble.width() < available * .5
    assert model.column.width() < available * .5
    assert model.column.width() > user.user_bubble.width()
    assert_body_fits(user)
    assert_body_fits(model)


def test_short_user_bubble_has_equal_horizontal_padding(window, qapp):
    assert window._apply_settings(
        replace(window.preferences, chat_font_size=18), changed_fields={"chat_font_size"}
    )
    user = window._start_message("user", "你能做些什么")
    settle(qapp)

    margins = user.user_bubble.layout().contentsMargins()
    assert margins.left() == margins.right()
    assert user.user_bubble.width() == natural_text_width(user.body) + margins.left() + margins.right()
    assert_body_fits(user)


def test_collapsed_activity_does_not_force_a_short_model_reply_to_full_width(window, qapp):
    model = window._start_message("assistant", "已完成。")
    activity = model.add_activity()
    activity.finish()
    settle(qapp)

    assert activity.process_content.isHidden()
    assert model.column.width() < window.transcript.viewport().width() * .75
    assert_body_fits(model)


@pytest.mark.parametrize("window_width", [940, 1280, 1920])
@pytest.mark.parametrize("sidebar_fraction", [.20, .40])
def test_user_message_right_edge_tracks_input_card_at_responsive_sizes(
    window, qapp, window_width, sidebar_fraction
):
    window.resize(window_width, 900)
    window.navigation_splitter.moveSplitter(round(window.width() * sidebar_fraction), 1)
    user = window._start_message("user", "请检查这个布局。")
    model = window._start_message("assistant", "这是需要换行的较长回复，" * 100)
    settle(qapp)

    card_edge = right_edge(window.composer, window)
    bubble_edge = right_edge(user.user_bubble, window)
    context_edge = right_edge(window.sidebar_navigation.context, window)
    assert abs(bubble_edge - card_edge) <= 2
    assert abs(card_edge - context_edge) > 2
    assert model.column.width() <= window.composer.width() + 2
    assert visual_lines(model.body) > 1
    assert_body_fits(user)
    assert_body_fits(model)


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_streamed_content_grows_then_wraps_without_exceeding_chat_width(window, qapp, role):
    message = window._start_message(role, "你好")
    settle(qapp)
    initial_width = message.column.width()
    initial_height = message.body.height()

    message.append("，这是逐步追加的内容。" * 5)
    settle(qapp)
    grown_width = message.column.width()
    assert grown_width > initial_width

    tail = "abcdefghijklmnopqrstuvwxyz0123456789" * 80
    message.append(tail)
    settle(qapp)
    assert message.column.width() >= grown_width
    assert message.column.width() <= window.composer.width() + 2
    assert message.body.height() > initial_height
    assert visual_lines(message.body) > 1
    assert message.body.toPlainText().endswith(tail)
    assert_body_fits(message)


@pytest.mark.parametrize("source", [
    "**这是一段粗体内容。** " * 45,
    "```python\n" + ("print('长代码行_" + "x" * 180 + "')\n") * 4 + "```",
    "https://example.com/" + "segment" * 180,
])
def test_rich_text_and_unbroken_tokens_remain_inside_the_message(window, qapp, source):
    window.resize(940, 820)
    window.navigation_splitter.moveSplitter(round(window.width() * .40), 1)
    model = window._start_message("assistant", source)
    settle(qapp)

    assert model.column.width() <= window.composer.width() + 2
    assert visual_lines(model.body) > 1
    assert_body_fits(model)


def test_image_thumbnail_is_included_in_a_compact_user_bubble(window, qapp):
    image = QImage(300, 180, QImage.Format.Format_RGB32)
    image.fill(QColor("#427da5"))
    user = window._start_message("user", "图")
    user.set_images([encode_image(image, "layout.png")])
    settle(qapp)

    assert user.user_bubble.width() < window.transcript.viewport().width() * .5
    thumbnails = user.image_strip.findChildren(QPushButton)
    assert len(thumbnails) == 1
    point = thumbnails[0].mapTo(user.user_bubble, QPoint(0, 0))
    assert point.x() >= 0
    assert point.x() + thumbnails[0].width() <= user.user_bubble.width()
    assert abs(right_edge(user.user_bubble, window) - right_edge(window.composer, window)) <= 2
    assert_body_fits(user)


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_theme_padding_and_large_fonts_reflow_existing_messages(window, qapp, appearance):
    user = window._start_message("user", "窄窗口中，文字也应该保持完整。" * 12)
    model = window._start_message("assistant", "**字形和换行都需要随设置更新。** " * 15)
    window.resize(940, 820)
    window.navigation_splitter.moveSplitter(round(window.width()*.4), 1)
    assert window._apply_settings(replace(window.preferences, theme=appearance), changed_fields={"theme"})
    settle(qapp)
    assert_body_fits(user)
    assert_body_fits(model)
    assert window._apply_settings(replace(window.preferences, chat_font_size=24), changed_fields={"chat_font_size"})
    settle(qapp)
    assert abs(right_edge(user.user_bubble, window)-right_edge(window.composer, window)) <= 2
    assert_body_fits(user)
    assert_body_fits(model)


def test_running_activity_reflows_when_phase_content_changes(window, qapp):
    model = window._start_message("assistant", "正在处理。")
    activity = model.add_activity(time.monotonic())
    settle(qapp)
    initial_width = model.column.width()
    activity.set_phase("正在检查项目文件并同步新的布局设置")
    settle(qapp)
    assert model.column.width() > initial_width
    assert model.column.width() <= window.composer.width()
    activity.finish(elapsed_seconds=9)
    settle(qapp)
    assert model.column.width() < window.transcript.viewport().width()*.75
    assert_body_fits(model)


def test_multiple_thumbnails_wrap_when_the_window_narrows(window, qapp):
    image = QImage(80, 60, QImage.Format.Format_RGB32)
    image.fill(QColor("#427da5"))
    user = window._start_message("user", "这些图片请一起检查。")
    user.set_images([encode_image(image, f"layout-{index}.png") for index in range(7)])
    window.resize(940, 820)
    window.navigation_splitter.moveSplitter(round(window.width()*.4), 1)
    settle(qapp)
    thumbnails = user.image_strip.findChildren(QPushButton)
    assert len(thumbnails) == 7
    assert len({thumbnail.y() for thumbnail in thumbnails}) > 1
    for thumbnail in thumbnails:
        point = thumbnail.mapTo(user.user_bubble, QPoint(0, 0))
        assert point.x() >= 0
        assert point.x()+thumbnail.width() <= user.user_bubble.width()
        assert point.y()+thumbnail.height() <= user.user_bubble.height()
    assert user.column.width() < window.composer.width()
    assert abs(right_edge(user.user_bubble, window)-right_edge(window.composer, window)) <= 2
    assert_body_fits(user)


@pytest.mark.parametrize("code", ["x\ny\nz\nw", "value = '"+"x"*160+"'\n"+"x = 1\n"*3])
def test_code_copy_overlay_tracks_the_content_sized_viewport(window, qapp, code):
    model = window._start_message("assistant", "```python\n"+code+"\n```")
    settle(qapp)
    for window_width in (1920, 940):
        window.resize(window_width, 820)
        window.navigation_splitter.moveSplitter(round(window.width()*.4), 1)
        settle(qapp)
        buttons = [button for button in model._code_buttons if not button.isHidden()]
        assert len(buttons) == 1
        button = buttons[0]
        assert 0 <= button.x() < model.body.viewport().width()
        assert button.x()+button.width() <= model.body.viewport().width()
        assert all(rect.right() <= model.body.viewport().width() for rect in model.body._code_cards)
        assert_body_fits(model)
    button.click()
    settle(qapp)
    assert button.x()+button.width() <= model.body.viewport().width()
    assert button.text().startswith("已复制")
