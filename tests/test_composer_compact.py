"""Responsive icon controls retain their choices and usable menus."""
from dataclasses import replace

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest

from codepulse.desktop.theme.desktop_scaling import apply_font_size
from codepulse.desktop.workspace.desktop_workspace import CHAT_MIN_WIDTH
from codepulse.config import ProviderConfig
from test_desktop_model_picker import app, client, settle  # noqa: F401


def narrow_chat(client):
    client.resize(1440, 960)
    # 上下文圆环只在对话态出现（空会话/欢迎页整枚收起），工具条布局按真实
    # 对话中的控件集合来量。
    client._set_chat_mode(True)
    client.file_workspace.set_open(True)
    settle(client)
    client.workspace_splitter.moveSplitter(-100000, 1)
    settle(client)
    assert client.workspace_splitter.sizes()[0] == CHAT_MIN_WIDTH


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('size', [12, 14, 24])
@pytest.mark.parametrize('plan', [False, True])
def test_narrow_toolbar_uses_icons_and_restores_labels(client, mode, size, plan):
    client.apply_theme(mode)
    apply_font_size(client, size)
    client.plan_mode = plan
    client.permission_menu.setCurrentIndex(1)
    client.reasoning_menu.setCurrentIndex(2)
    choices = (client.permission_menu.currentData(), client.provider_menu.currentData(),
               client.reasoning_menu.currentData())
    narrow_chat(client)
    composer_height = client.composer.height()
    controls = [client.add_button, client.permission_menu]
    if plan:
        controls.append(client.plan_badge)
    controls += [client.context_ring, client.provider_menu, client.send_controls]
    for _ in range(3):
        settle(client)
        assert client.permission_menu.compact and client.provider_menu.compact
        assert client.permission_menu.width() == 32
        assert client.provider_menu.width() == 32
        previous_right = -1
        for control in controls:
            bounds = control.geometry()
            assert control.isVisible()
            assert bounds.left() > previous_right
            assert bounds.right() < client.composer.width()
            assert abs(bounds.center().y() - client.send_controls.geometry().center().y()) <= 1
            previous_right = bounds.right()
        assert client.context_ring._compact_offset() == 0
    assert client.permission_menu.text() in client.permission_menu.toolTip()
    assert client.provider_menu.text() in client.provider_menu.toolTip()
    assert 'Max' in client.provider_menu.toolTip()
    assert 'Max' in client.provider_menu.accessibleName()

    # Expanding and shrinking repeatedly must not lose choices or get stuck
    # with a previous maximum width / a compact sizeHint feedback loop.
    for _ in range(2):
        client.file_workspace.set_open(False)
        settle(client)
        # 宽列恢复后工具条应展开回带文字的标签；900 的输入卡在 24 号字下
        # 也放得下（实测约需 767px），不再按字号放宽。
        assert not client.permission_menu.compact and not client.provider_menu.compact
        assert client.permission_menu.width() > 32
        assert client.provider_menu.width() > 32
        narrow_chat(client)
        assert client.composer.height() == composer_height
    assert choices == (client.permission_menu.currentData(), client.provider_menu.currentData(),
                       client.reasoning_menu.currentData())


def test_compact_icons_open_real_menus_and_update_tooltips(client):
    narrow_chat(client)
    QTest.mouseClick(client.permission_menu, Qt.MouseButton.LeftButton)
    settle(client)
    popup = client.permission_menu.popup
    assert popup is not None and popup.isVisible()
    assert popup.selector is client.permission_menu
    popup.close()
    settle(client)
    QTest.mouseClick(client.provider_menu, Qt.MouseButton.LeftButton)
    settle(client)
    popup = client.provider_menu.popup
    assert popup is not None and popup.isVisible()
    popup.open_choices(popup.rows[0])
    settle(client)
    QTest.mouseClick(popup.choice_page.rows[1], Qt.MouseButton.LeftButton)
    settle(client)
    assert client.provider_menu.popup is None
    assert client.provider_menu.currentIndex() == 1
    assert client.provider_menu.compact
    assert 'GPT-5.1' in client.provider_menu.toolTip()
    assert 'GPT-5.1' in client.provider_menu.accessibleName()
    client.input.setPlainText('继续处理项目')
    settle(client)
    assert client.send_button.isEnabled()
    assert client.composer.rect().contains(client.send_controls.geometry())


def test_drag_limit_and_navigation_width_survive_reopening(client):
    narrow_chat(client)
    navigation_width = client.navigation_sidebar.width()
    preferred = client.workspace_splitter.preferred_width
    assert preferred == client.workspace_splitter.maximum_workspace_width()
    for opened in (False, True):
        client.file_workspace.set_open(opened)
        settle(client)
    assert client.navigation_sidebar.isVisible()
    assert client.navigation_sidebar.width() == navigation_width
    assert client.workspace_splitter.preferred_width == preferred
    assert client.workspace_splitter.sizes()[0] == CHAT_MIN_WIDTH
    assert client.composer.mapTo(client.stage, QPoint()).x() >= 0


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_compact_mark_follows_the_model_even_on_a_relay(client, monkeypatch, mode):
    from codepulse.desktop.chat import desktop_model_picker as picker
    client.apply_theme(mode)
    narrow_chat(client)
    rendered = []
    original = picker.permission_icon

    def record(name, *args, **kwargs):
        pixmap = original(name, *args, **kwargs)
        assert not pixmap.isNull()
        rendered.append(name)
        return pixmap

    monkeypatch.setattr(picker, 'permission_icon', record)
    client.provider_menu.grab()
    # 品牌图标优先用官方彩色稿（assets/model-logos/color），没有彩色稿的品牌
    # （下面 openai）才退回单色稿——这是 desktop_model_icons._bundled 的既定策略。
    assert rendered[-1] == 'model-logos/color/deepseek'
    client.provider_menu.setCurrentIndex(1)
    settle(client)
    client.provider_menu.grab()
    assert rendered[-1] == 'model-logos/openai'

    # The connection protocol and relay name must not override Qwen's mark.
    client.providers.append(ProviderConfig('relay', 'openai-compat', 'offline-key',
                                           'Qwen/Qwen3-32B', provider='openrouter'))
    client.provider_menu.addItem(client.providers[-1].model, 'relay')
    client.provider_menu.setCurrentIndex(3)
    settle(client)
    client.provider_menu.grab()
    assert rendered[-1] == 'model-logos/color/qwen'
    assert 'Qwen/Qwen3-32B' in client.provider_menu.toolTip()


@pytest.mark.parametrize('window_size', [(940, 780), (1280, 820), (1920, 1080)])
@pytest.mark.parametrize('scrollbar', [6, 10, 14, 16])
def test_composer_right_edge_stays_clear_of_the_scrollbar(client, window_size, scrollbar):
    """输入卡右缘不许压进滚动条的抓取槽（回归：32px 滚动条下越界 7px）。

    留白取 `max(25, 滚动条宽度)`：滚动条比 25 宽时卡片右缘正好落在消息列右缘上，
    既不越过正文，也不再多留一段净空（曾经写成 `净空 14 + 槽宽`，28px 滚动条下
    两侧留白变 42，被用户截图否掉"我要的是图二那样的左右留白"）。
    """
    client._apply_settings(replace(client.preferences, scrollbar_width=scrollbar),
                           changed_fields={"scrollbar_width"})
    client.resize(*window_size)
    settle(client)
    client._set_chat_mode(True)
    client._start_message("assistant", "检查右缘对齐。" * 200)
    settle(client)

    stage = client.stage
    composer = client.composer
    right = composer.mapTo(stage, QPoint(0, 0)).x() + composer.width()
    bar = client.transcript.verticalScrollBar()
    assert bar.width() == scrollbar
    scrollbar_left = bar.mapTo(stage, QPoint(0, 0)).x()
    assert scrollbar_left - right >= 0, (
        f"{window_size} 滚动条 {scrollbar}px：卡片右缘 {right} 压到滚动条左缘 {scrollbar_left}")
    # 消息列右缘与卡片右缘严格对齐（卡片不越过正文）。
    viewport = client.transcript.viewport()
    assert viewport.mapTo(stage, QPoint(0, 0)).x() + viewport.width() == right
    # 挤压时两侧留白仍然相等，卡片没有单边贴边。
    left = composer.mapTo(stage, QPoint(0, 0)).x()
    assert abs(left - (stage.width() - right)) <= 1
