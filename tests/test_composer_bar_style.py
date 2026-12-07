"""composer 工具条样式回归：空态发送圆底与展开态模型品牌标识。"""
import pytest

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.glass.controls import SEND_IDLE_DARK, SEND_IDLE_LIGHT
from test_desktop_model_picker import app, client, settle  # noqa: F401


@pytest.mark.parametrize('mode,idle', [(theme.DARK, SEND_IDLE_DARK), (theme.LIGHT, SEND_IDLE_LIGHT)])
def test_empty_composer_keeps_a_visible_send_disc(client, mode, idle):
    """空输入时发送钮也得是一枚看得见的圆底，而不是一根悬空的箭头。"""
    from theme_actions import choose_theme

    # 走用户切换路径并保存选择，避免外观控制器恢复仍保存为浅色的偏好。
    choose_theme(client, mode)
    settle(client)
    assert not client.send_button.isEnabled()
    image = client.send_button.grab().toImage()
    # 取圆底上的点：箭头只占中间一条竖线，往左取半径内侧约 1/4 宽度处只有底色。
    color = image.pixelColor(image.width() // 2 - max(4, round(image.width() * 0.28)), image.height() // 2)
    assert abs(color.red() - idle.red()) <= 12
    assert abs(color.green() - idle.green()) <= 12
    assert abs(color.blue() - idle.blue()) <= 12
    client.input.setPlainText('继续处理项目')
    settle(client)
    assert client.send_button.isEnabled()


def test_expanded_model_entry_draws_the_brand_mark(client, monkeypatch):
    from codepulse.desktop.chat import desktop_model_picker as picker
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


@pytest.mark.parametrize('mode', [theme.DARK, theme.LIGHT])
def test_composer_outline_reads_against_its_own_surface(app, mode):
    """输入卡那一圈细线必须比卡面亮/暗得出读，不能和卡面同色。

    深色档曾经直接用 `@border`(#2a2a2c)，比卡面 `@sheet`(#2c2c2e) 还暗两阶：
    描边确实画了，屏幕上却是一条看不见的线（用户 2026-11-03 截图反馈
    「输入框边缘没有线条」）。这里直接量渲染结果，把"线要看得出来"钉死。
    """
    from codepulse.glass.controls import LiquidPanel

    theme.set_theme(mode)
    panel = LiquidPanel(radius=24, strength=.8)
    panel.setObjectName('composer')
    panel.resize(240, 96)
    image = panel.grab().toImage()
    ratio = image.width() / max(1, panel.width())

    def luma(x, y):
        color = image.pixelColor(int(x), int(y))
        return (color.red() + color.green() + color.blue()) / 3

    surface = luma(image.width() / 2, image.height() / 2)
    edge = luma(image.width() / 2, ratio * .5)
    # 深色：线比卡面亮；浅色：线比卡面暗（白卡 + 中性灰描边）。
    delta = edge - surface if mode == theme.DARK else surface - edge
    assert delta >= 15, f'{mode} 档的 composer 描边读不出来：edge={edge:.0f} surface={surface:.0f}'


@pytest.mark.parametrize('mode', [theme.DARK, theme.LIGHT])
@pytest.mark.parametrize('ratio', [1.0, 1.5])
def test_composer_outline_renders_all_four_edges_and_symmetric_corners(app, mode, ratio):
    """奇数尺寸及 150% 缩放下四条边均不被剪裁，且同心圆角左右对称、无毛边。"""
    import math
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor, QImage, QPainter
    from codepulse.glass.controls import LiquidPanel

    theme.set_theme(mode)
    w, h = 241, 97
    panel = LiquidPanel(radius=24, strength=.8)
    panel.setObjectName('composer')
    panel.resize(w, h)

    image = QImage(int(w * ratio), int(h * ratio), QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(QColor('#111113' if mode == theme.DARK else '#ffffff'))
    with QPainter(image) as painter:
        painter.setClipRect(QRectF(0, 0, w, h))
        panel._paint_composer(painter)

    mx, my = image.width() // 2, image.height() // 2
    surface = image.pixelColor(mx, my)
    x_end = math.floor(w * ratio) - 1
    y_end = math.floor(h * ratio) - 1
    for pt in ((mx, 0), (mx, y_end), (0, my), (x_end, my)):
        c = image.pixelColor(*pt)
        diff = max(abs(c.red() - surface.red()), abs(c.green() - surface.green()), abs(c.blue() - surface.blue()))
        assert diff >= 10, f'边线像素 {pt} 丢失或未画出: {c.name()} vs surface {surface.name()}'

    # 左右同心圆角对称：左上与右上对角像素亮度一致
    for offset in range(4, 14):
        tl = image.pixelColor(offset, offset)
        tr = image.pixelColor(x_end - offset, offset)
        assert abs(tl.red() - tr.red()) <= 2
        assert abs(tl.green() - tr.green()) <= 2
        assert abs(tl.blue() - tr.blue()) <= 2
        bl = image.pixelColor(offset, y_end - offset)
        br = image.pixelColor(x_end - offset, y_end - offset)
        assert abs(bl.red() - br.red()) <= 2
        assert abs(bl.green() - br.green()) <= 2
        assert abs(bl.blue() - br.blue()) <= 2


def test_composer_outline_stays_uniform_at_half_pixel_origin_and_casts_soft_shadow(client):
    """150% 缩放下控件落在 .5 物理像素时顶边不得被剪暗半格，且右缘外侧有柔和投影。"""
    from PySide6.QtCore import QPoint
    from theme_actions import choose_theme

    choose_theme(client, theme.DARK)
    settle(client)
    composer = client.composer
    tl = composer.mapTo(client, QPoint(0, 0))
    tr = composer.mapTo(client, composer.rect().topRight())
    image = client.grab().toImage()
    dpr = image.devicePixelRatio()

    # Locate the top border row near the middle of the composer.
    mid_x = int((tl.x() + composer.width() * 0.5) * dpr)
    base_y = int(tl.y() * dpr)
    top_row = max(range(base_y - 2, base_y + 4), key=lambda y: image.pixelColor(mid_x, y).red())
    top_border = image.pixelColor(mid_x, top_row)

    right_x = max(
        range(int((tr.x() - 2) * dpr), int((tr.x() + 4) * dpr)),
        key=lambda x: image.pixelColor(x, int((tl.y() + composer.height() * 0.55) * dpr)).red(),
    )
    right_border = image.pixelColor(right_x, int((tl.y() + composer.height() * 0.55) * dpr))

    # Top and right borders must share the same crisp #333333 neutral gray (no subpixel dimming or blue tint).
    assert abs(top_border.red() - 51) <= 2 and abs(right_border.red() - 51) <= 2
    assert abs(top_border.red() - top_border.blue()) <= 2
    assert abs(top_border.red() - right_border.red()) <= 2

    # Right outer edge must have a gentle drop shadow darker than the #111113 canvas without darkening above top.
    mid_y = int((tl.y() + composer.height() * 0.6) * dpr)
    assert image.pixelColor(right_x + 2, mid_y).red() < image.pixelColor(right_x + 18, mid_y).red()
    assert image.pixelColor(mid_x, top_row - 3).red() == image.pixelColor(mid_x, top_row - 1).red()
