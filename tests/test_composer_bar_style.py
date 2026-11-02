"""composer 工具条样式回归：空态发送圆底与展开态模型品牌标识。"""
import pytest

from codepulse import desktop_theme as theme
from codepulse.glass.controls import SEND_IDLE_DARK, SEND_IDLE_LIGHT
from test_desktop_model_picker import app, client, settle  # noqa: F401


@pytest.mark.parametrize('mode,idle', [(theme.DARK, SEND_IDLE_DARK), (theme.LIGHT, SEND_IDLE_LIGHT)])
def test_empty_composer_keeps_a_visible_send_disc(client, mode, idle):
    """空输入时发送钮也得是一枚看得见的圆底，而不是一根悬空的箭头。"""
    client.apply_theme(mode)
    settle(client)
    assert not client.send_button.isEnabled()
    image = client.send_button.grab().toImage()
    # 取圆底上的点：箭头只占中间一条竖线，往左 12 个物理像素处只有底色。
    color = image.pixelColor(image.width() // 2 - 12, image.height() // 2)
    assert abs(color.red() - idle.red()) <= 12
    assert abs(color.green() - idle.green()) <= 12
    assert abs(color.blue() - idle.blue()) <= 12
    client.input.setPlainText('继续处理项目')
    settle(client)
    assert client.send_button.isEnabled()


def test_expanded_model_entry_draws_the_brand_mark(client, monkeypatch):
    from codepulse import desktop_model_picker as picker
    rendered = []
    original = picker.permission_icon

    def record(name, *args, **kwargs):
        pixmap = original(name, *args, **kwargs)
        rendered.append(name)
        return pixmap

    monkeypatch.setattr(picker, 'permission_icon', record)
    assert not client.provider_menu.compact
    client.provider_menu.grab()
    assert rendered[-1] == 'model-logos/color/deepseek'
