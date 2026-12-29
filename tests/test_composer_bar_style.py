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

    # Top and right borders must share the crisp sidebar_border (#20222a) cool obsidian line.
    expected = theme.token_color('sidebar_border')
    assert abs(top_border.red() - expected.red()) <= 2 and abs(right_border.red() - expected.red()) <= 2
    assert abs(top_border.green() - expected.green()) <= 2 and abs(right_border.green() - expected.green()) <= 2
    assert abs(top_border.blue() - expected.blue()) <= 2 and abs(right_border.blue() - expected.blue()) <= 2
    assert abs(top_border.red() - right_border.red()) <= 2

    # Right outer edge must have a gentle drop shadow darker than the #111113 canvas without darkening above top.
    mid_y = int((tl.y() + composer.height() * 0.6) * dpr)
    assert image.pixelColor(right_x + 2, mid_y).red() < image.pixelColor(right_x + 18, mid_y).red()
    assert image.pixelColor(mid_x, top_row - 3).red() == image.pixelColor(mid_x, top_row - 1).red()


def test_composer_glow_does_not_paint_shifted_ghost_in_transcript(client):
    """`_TranscriptContent`/`TranscriptViewport` 与 `composer` 是兄弟控件，
    不能直接用 `composer.mapTo(target, QPoint())` 换算坐标，否则会把输入卡阴影
    错位画到对话区右侧。"""
    from PySide6.QtCore import QPoint
    from codepulse.desktop.chat.desktop_transcript import _composer_origin_in
    from theme_actions import choose_theme

    choose_theme(client, theme.LIGHT)
    client.transcript.start_message('user', '你好')
    client.transcript.start_message('assistant', '你好，需要我帮你做什么？')
    settle(client)

    composer = client.composer
    stage = client.transcript.parentWidget()
    content = client.transcript.content
    vp = client.transcript.viewport()

    # 1. Verify exact local coordinates against global mapping for both siblings.
    assert _composer_origin_in(composer, vp, stage) == vp.mapFromGlobal(composer.mapToGlobal(QPoint()))
    assert _composer_origin_in(composer, content, stage) == content.mapFromGlobal(composer.mapToGlobal(QPoint()))

    # 2. Verify no ghost gray shadow block appears in the right-hand blank area of the transcript.
    image = vp.grab().toImage()
    dpr = image.devicePixelRatio()
    canvas = theme.token_color('canvas')
    # Sample well above the composer (>24px above composer top) on the right side of the viewport.
    composer_top = _composer_origin_in(composer, vp, stage).y()
    probe_y = int(max(40, composer_top - 45) * dpr)
    probe_x = int((vp.width() - 36) * dpr)
    pixel = image.pixelColor(probe_x, probe_y)
    assert abs(pixel.red() - canvas.red()) <= 2, (pixel.name(), canvas.name())
    assert abs(pixel.green() - canvas.green()) <= 2, (pixel.name(), canvas.name())
    assert abs(pixel.blue() - canvas.blue()) <= 2, (pixel.name(), canvas.name())


@pytest.mark.parametrize('mode', [theme.DARK, theme.LIGHT])
def test_send_and_stop_states_have_distinct_hover_press_and_focus_feedback(app, mode):
    """重设计后的发送/停止圆钮在悬停、按下、补充发送、停止态与键盘焦点态均有清晰视觉层级。"""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QColor, QImage
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.glass.controls import LiquidButton, SEND_ROUND_BUTTON

    theme.set_theme(mode)
    bg = theme.token_color('sidebar' if mode == theme.DARK else 'sheet')
    size = typography.ui_px(SEND_ROUND_BUTTON)

    def render(name, *, enabled=True, send_state='ready', hovered=False, pressed=False, focused=False):
        btn = LiquidButton('↑' if name == 'send' else '停止')
        btn.setObjectName(name)
        btn.setEnabled(enabled)
        if send_state:
            btn.setProperty('sendState', send_state)
        btn.setFixedSize(size, size)
        btn.underMouse = lambda: hovered
        btn.isDown = lambda: pressed
        btn.paints_keyboard_focus = lambda: focused
        btn.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        btn.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        img = QImage(size * 2, size * 2, QImage.Format.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(2.0)
        img.fill(bg)
        btn.render(img, QPoint(0, 0))
        return img

    def luma(color: QColor) -> float:
        return color.red() * 0.299 + color.green() * 0.587 + color.blue() * 0.114

    def disc_sample(img: QImage) -> QColor:
        # 避开中心箭头/方块与最外圈描边，稳定采到圆面主填色
        return img.pixelColor(int(round(size * 0.28 * 2)), int(round(size * 0.5 * 2)))

    # 1. 就绪态：悬停提亮、按下压深
    ready_norm = disc_sample(render('send', enabled=True, send_state='ready'))
    ready_hover = disc_sample(render('send', enabled=True, send_state='ready', hovered=True))
    ready_press = disc_sample(render('send', enabled=True, send_state='ready', hovered=True, pressed=True))
    assert luma(ready_hover) - luma(ready_norm) >= 10
    assert luma(ready_norm) - luma(ready_press) >= 10

    # 2. 补充发送态：蓝色通道显著高于红绿，且悬停提亮、按下压深
    queue_norm = disc_sample(render('send', enabled=True, send_state='queue'))
    queue_hover = disc_sample(render('send', enabled=True, send_state='queue', hovered=True))
    queue_press = disc_sample(render('send', enabled=True, send_state='queue', hovered=True, pressed=True))
    assert queue_norm.blue() - queue_norm.red() >= 100
    assert luma(queue_hover) - luma(queue_norm) >= 12
    assert luma(queue_norm) - luma(queue_press) >= 18

    # 3. 停止态：平时走克制单色圆底，悬停转为绯红提示，按下深沉收敛（不再反常发白）
    stop_norm = disc_sample(render('stop', enabled=True, send_state=''))
    stop_hover = disc_sample(render('stop', enabled=True, send_state='', hovered=True))
    stop_press = disc_sample(render('stop', enabled=True, send_state='', hovered=True, pressed=True))
    assert abs(stop_norm.red() - stop_norm.blue()) <= 20
    assert (stop_hover.red() - stop_hover.green()) >= 16
    assert luma(stop_press) < luma(stop_hover)

    # 4. 键盘焦点态：外圈绘出蓝调聚焦环（与非焦点同位置像素有明显蓝差）
    no_focus_img = render('send', enabled=True, send_state='ready', focused=False)
    focus_img = render('send', enabled=True, send_state='ready', focused=True)
    ring_x = int(round((size / 2.0) * 2))
    ring_y = int(round(2.0 * 2))
    c_plain = no_focus_img.pixelColor(ring_x, ring_y)
    c_focus = focus_img.pixelColor(ring_x, ring_y)
    assert c_focus.blue() - c_plain.blue() >= 25 or abs(c_focus.blue() - c_focus.red()) >= 60


def test_action_circle_cursor_spinner_lifecycle_and_shortcut_tooltip(client):
    """发送/停止圆钮的指针形态、加载/运转光弧定时器生命周期与快捷键提示保持严格同步。"""
    from dataclasses import replace
    from PySide6.QtCore import Qt

    send = client.send_button
    stop = client.stop_button

    # 空输入禁用时指针回落箭头，不运行定时器
    client.busy = False
    client.input.clear()
    client._input_changed()
    settle(client)
    assert not send.isEnabled()
    assert send.cursor().shape() == Qt.CursorShape.ArrowCursor
    assert send._spin_timer is None or not send._spin_timer.isActive()
    assert stop._spin_timer is None or not stop._spin_timer.isActive()

    # 解析附件态启动光弧定时器；恢复就绪态立刻停表且切回手形指针
    send.setProperty('sendState', 'preparing')
    settle(client)
    assert send._spin_timer is not None and send._spin_timer.isActive()

    client.input.setPlainText('测试发送状态')
    client._input_changed()
    settle(client)
    assert send.isEnabled()
    assert send.cursor().shape() == Qt.CursorShape.PointingHandCursor
    assert not send._spin_timer.isActive()

    # 切换到停止钮可见时保持静谧静止（不启动外圈旋转定时器）
    client.busy = True
    client.input.clear()
    client._input_changed()
    settle(client)
    assert client.send_controls.currentWidget() is stop
    assert stop.isVisible()
    assert stop._spin_timer is None or not stop._spin_timer.isActive()

    client.busy = False
    client._input_changed()
    settle(client)
    assert client.send_controls.currentWidget() is send
    assert stop._spin_timer is None or not stop._spin_timer.isActive()

    # Ctrl+Enter 快捷键偏好同步体现在普通与补充发送 tooltip 中
    client._apply_settings(replace(client.preferences, send_shortcut='ctrl_enter'), changed_fields={'send_shortcut'})
    settle(client)
    assert send.toolTip() == '发送 · Ctrl+Enter'
    client.busy = True
    client.input.setPlainText('补充一句')
    client._input_changed()
    settle(client)
    assert send.toolTip() == '补充发送 · Ctrl+Enter'
    client.busy = False
    client.input.clear()
    client._input_changed()


@pytest.mark.parametrize('mode', [theme.DARK, theme.LIGHT])
def test_send_button_keeps_precision_circular_silhouette(app, mode):
    """重设计后的发送主钮保持严谨纯圆轮廓：四角严格落在圆外，圆内肩部与四象限对称饱满。"""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QColor, QImage
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.glass.controls import LiquidButton, SEND_ROUND_BUTTON

    theme.set_theme(mode)
    bg = QColor('#000000' if mode == theme.DARK else '#ffffff')
    size = typography.ui_px(SEND_ROUND_BUTTON)
    dpr = 2.0

    btn = LiquidButton('↑')
    btn.setObjectName('send')
    btn.setEnabled(True)
    btn.setProperty('sendState', 'ready')
    btn.setFixedSize(size, size)
    btn.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
    btn.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    img = QImage(int(size * dpr), int(size * dpr), QImage.Format.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(dpr)
    img.fill(bg)
    btn.render(img, QPoint(0, 0))

    cx = size / 2.0
    radius = (size - 3.0) / 2.0
    # 1. 45° 外侧点（r = 1.18 * radius）落在圆外，接近背景色（排除方角/超椭圆外扩）
    out_d = radius * 0.84
    outer = img.pixelColor(int(round((cx - out_d) * dpr)), int(round((cx - out_d) * dpr)))
    assert max(abs(outer.red() - bg.red()), abs(outer.green() - bg.green()), abs(outer.blue() - bg.blue())) <= 28

    # 2. 圆内左右水平对称点饱满着色且左右严格对称
    in_d = radius * 0.60
    left_px = img.pixelColor(int(round((cx - in_d) * dpr)), int(round(cx * dpr)))
    right_px = img.pixelColor(int(round((cx + in_d) * dpr)), int(round(cx * dpr)))
    assert max(abs(left_px.red() - bg.red()), abs(left_px.blue() - bg.blue())) >= 40
    assert abs(left_px.red() - right_px.red()) <= 3
    assert abs(left_px.green() - right_px.green()) <= 3
    assert abs(left_px.blue() - right_px.blue()) <= 3


def test_send_button_wake_animation_resets_cleanly_on_disable(client):
    """空输入变为可发时触发箭矢唤醒微抬动效；清空禁用后立即停止并复位，不留挂起动画。"""
    send = client.send_button
    client.busy = False
    client.input.clear()
    client._input_changed()
    settle(client)
    assert not send.isEnabled()
    assert send._send_wake_anim is None
    assert send._send_wake_t == 1.0

    client.input.setPlainText('触发发送唤醒')
    client._input_changed()
    assert send.isEnabled()
    # 立即禁用时动画必须被干净清理并复位
    client.input.clear()
    client._input_changed()
    assert not send.isEnabled()
    assert send._send_wake_anim is None
    assert send._send_wake_t == 1.0


@pytest.mark.parametrize('mode', [theme.DARK, theme.LIGHT])
def test_composer_placeholder_top_margin_matches_toolbar_bottom_margin(client, mode):
    """输入卡占位文字距上边线的视觉留白应与底部工具栏距下边线一致，且光标仍居中于文字。"""
    from theme_actions import choose_theme

    choose_theme(client, mode)
    client.input.clear()
    client.input.setFocus()
    settle(client)

    assert client.input._content_inset == 0
    assert client.input.viewport().geometry().top() == 0

    # 失焦态量纯占位文字与底部工具栏的墨迹边距，避免原生光标像素干扰文字顶边测量。
    client.input.clearFocus()
    settle(client)
    image = client.composer.grab().toImage()
    dpr = image.devicePixelRatio()

    bg = image.pixelColor(image.width() // 2, image.height() // 2)

    def ink_y_range(x0: int, x1: int, y0: int, y1: int) -> tuple[int, int]:
        ys = [
            y
            for y in range(max(1, y0), min(image.height() - 1, y1))
            for x in range(max(1, x0), min(image.width() - 1, x1))
            if max(
                abs(image.pixelColor(x, y).red() - bg.red()),
                abs(image.pixelColor(x, y).green() - bg.green()),
                abs(image.pixelColor(x, y).blue() - bg.blue()),
            ) > 20
        ]
        assert ys, f'区域 x=[{x0},{x1}] y=[{y0},{y1}] 未检测到可见像素'
        return min(ys), max(ys)

    inp_bottom = int(round((client.input.geometry().bottom() + 2) * dpr))
    text_top, text_bottom = ink_y_range(
        int(round(16 * dpr)), int(round(260 * dpr)), 2, inp_bottom
    )
    perm_geom = client.permission_menu.geometry()
    _perm_top, perm_bottom = ink_y_range(
        int(round(perm_geom.left() * dpr)),
        int(round(perm_geom.right() * dpr)),
        inp_bottom,
        image.height() - 2,
    )

    top_gap = text_top
    bottom_gap = (image.height() - 1) - perm_bottom
    assert abs(top_gap - bottom_gap) <= round(2 * dpr), (
        f'{mode} 档顶部留白 {top_gap}px 与底部留白 {bottom_gap}px 不一致'
    )

    # 聚焦态光标仍垂直居中于占位文字墨迹中线。
    client.input.setFocus()
    settle(client)
    client.input._ensure_placeholder_ink_measured()
    orig_blinks = client.input.CARET_BLINKS
    client.input.CARET_BLINKS = False
    try:
        rect = client.input._caret_rect()
    finally:
        client.input.CARET_BLINKS = orig_blinks
    assert rect is not None
    caret_center_px = (client.input.geometry().top() + rect.top() + rect.height() / 2.0) * dpr
    text_center_px = (text_top + text_bottom + 1) / 2.0
    assert abs(caret_center_px - text_center_px) <= 1.5 * dpr

