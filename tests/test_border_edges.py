"""以线为边缘：形状的边必须是一条能判定"在哪一侧"的线。

用户 2026-11-02 的截图（150% 缩放）指着浮层边缘问"这算不算有线、线在哪一侧"。
旧实现有三类写法，都会让边缘归属说不清：

* 面和线画在同一条边界路径上（`drawRoundedRect(rect)` 且同时设 pen+brush）——
  笔宽 1 跨在路径两侧，一半在形状里、一半压在投影或背景上；
* 逻辑半像素内缩（`.adjusted(.5, .5, -.5, -.5)`）——100% 屏上刚好压一格，
  150% 屏上是 0.75 个物理像素，抗锯齿把一格摊成两列灰；
* 魔数内缩（`.4/.6/.7/.8`）或整数内缩（`1`、横 1 竖 2 不对称）——线心落在
  格子中间或格里，既不是"贴边"也不是"离边一格"。

规范见 `codepulse.desktop.theme.desktop_theme` 里「以线为边缘」那一段。这里把不变量固化成
像素断言，避免以后再退回去。
"""
from __future__ import annotations

import math
from pathlib import Path

import pytest
from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from codepulse.desktop.theme import desktop_theme as theme

BORDER = QColor("#ff0000")
FILL = QColor("#0000ff")
BACKGROUND = QColor("#00ff00")


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def render(paint, *, size=(48, 48), ratio=1.0) -> QImage:
    """按给定的 devicePixelRatio 画一张图：尺寸是逻辑像素，存储是物理像素。"""
    image = QImage(int(size[0] * ratio), int(size[1] * ratio), QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(BACKGROUND)
    painter = QPainter(image)
    paint(painter)
    painter.end()
    return image


def test_inside_stroke_rect_sits_one_device_pixel_inside(qapp):
    for ratio in (1.0, 1.5, 2.0):
        image = render(lambda p: None, ratio=ratio)
        painter = QPainter(image)
        path = theme.inside_stroke_rect(painter, QRectF(10, 10, 20, 20), 1.0)
        painter.end()
        # 笔心落在最外那一格像素的中心：设备坐标 = 整数 + 0.5
        assert path.left() * ratio == pytest.approx(math.ceil(10 * ratio) + 0.5)
        assert path.top() * ratio == pytest.approx(math.ceil(10 * ratio) + 0.5)
        assert path.right() * ratio == pytest.approx(math.floor(30 * ratio) - 0.5)
        assert path.bottom() * ratio == pytest.approx(math.floor(30 * ratio) - 0.5)


def test_inside_stroke_rect_handles_half_pixel_widget_origins(qapp):
    """控件自身落在半格上也要吸附到整格，而不是跟着偏半格。"""
    image = render(lambda p: None, ratio=1.5)
    painter = QPainter(image)
    path = theme.inside_stroke_rect(painter, QRectF(10.2, 10.2, 19.6, 19.6), 1.0)
    painter.end()
    assert (path.left() * 1.5) % 1 == pytest.approx(.5)
    assert (path.right() * 1.5) % 1 == pytest.approx(.5)


@pytest.mark.parametrize("ratio", [1.0, 1.5, 2.0])
def test_surface_edge_is_a_line_and_stays_inside(qapp, ratio):
    """最外一格是满不透明的边线色；线里面立刻是面；形状外一格原样不动。"""
    image = render(
        lambda p: theme.paint_surface(p, QRectF(10, 10, 20, 20), 0, fill=FILL, border=BORDER),
        ratio=ratio,
    )
    left = math.ceil(10 * ratio)
    right = math.floor(30 * ratio) - 1
    middle = int(20 * ratio)

    assert image.pixelColor(left, middle) == BORDER, "最外一格必须是整格边线"
    assert image.pixelColor(left + 1, middle) == FILL, "线内侧紧接着就是面"
    assert image.pixelColor(right, middle) == BORDER
    assert image.pixelColor(right - 1, middle) == FILL
    assert image.pixelColor(left - 1, middle) == BACKGROUND, "形状外侧不许渗边线"
    assert image.pixelColor(right + 1, middle) == BACKGROUND


@pytest.mark.parametrize("ratio", [1.0, 1.5])
def test_surface_edge_is_a_line_on_fractional_origins(qapp, ratio):
    """形状落在半格上时，边线也得是整格——这是"边缘发虚"最常见的那一档。"""
    def snap(value):
        return math.floor(value * ratio + 0.5)

    left, right = 10.3, 29.7
    image = render(
        lambda p: theme.paint_surface(p, QRectF(left, 10.3, right - left, 19.4), 0,
                                      fill=FILL, border=BORDER),
        ratio=ratio,
    )
    middle = int(20 * ratio)
    row = [image.pixelColor(x, middle) for x in range(image.width())]
    line = [x for x, color in enumerate(row) if color == BORDER]
    # 左右各一格，而且必须是**纯色**（半格混合出来的灰边不算线）
    assert line == [snap(left), snap(right) - 1]
    # 线内侧紧接着就是面，线外侧不许再有边线色
    assert row[line[0] + 1] == FILL
    assert row[line[1] - 1] == FILL
    assert row[line[0] - 1] != BORDER and row[line[1] + 1] != BORDER


def test_border_color_never_bleeds_outside_the_shape(qapp):
    """整块面画在一个"什么都不透明"的底上时，边线外侧必须一格都不染。"""
    image = render(
        lambda p: theme.paint_surface(p, QRectF(12, 12, 24, 24), 6, fill=FILL, border=BORDER),
        ratio=1.5,
    )
    for y in range(image.height()):
        for x in range(image.width()):
            color = image.pixelColor(x, y)
            if color.red() > 64:
                # 任何带红的像素都必须整体落在形状的物理边界之内
                assert 12 * 1.5 <= x <= 36 * 1.5 - 1
                assert 12 * 1.5 <= y <= 36 * 1.5 - 1


def test_outline_only_draws_the_line(qapp):
    """只画轮廓时不能把面也刷上去（聚焦环、选中环靠这条）。"""
    image = render(
        lambda p: theme.paint_outline(p, QRectF(10, 10, 20, 20), 0, BORDER),
        ratio=1.0,
    )
    assert image.pixelColor(10, 20) == BORDER
    assert image.pixelColor(11, 20) == BACKGROUND


def test_paint_surface_accepts_tokens_and_literals(qapp):
    """语义色名和字面色值都要认——一半调用点传的是 token 名。"""
    for border in ("border_strong", "#ff0000"):
        image = render(
            lambda p: theme.paint_surface(p, QRectF(10, 10, 20, 20), 0,
                                          fill=theme.token_color("sheet"), border=border),
            ratio=1.0,
        )
        expected = theme.token_color(border) if border.startswith("border") else BORDER
        assert image.pixelColor(10, 20) == expected


def test_no_magic_pixel_insets_left_in_painting_code():
    """回归闸门：内缩只允许走 `inside_stroke_rect`，不许再出现魔数或整数偏移。"""
    root = Path(__file__).resolve().parents[1] / "src" / "codepulse"
    banned = (".adjusted(.4", ".adjusted(.6", ".adjusted(.7", ".adjusted(.8",
              ".adjusted(.5", ".adjusted(1, 1, -1, -1)")
    offenders = []
    for path in root.rglob("*.py"):
        if path.name == "desktop_theme.py":
            continue  # 规范本身在里面以注释形式列出反例
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pattern in banned:
            if pattern in text:
                offenders.append(f"{path.name}: {pattern}")
    assert not offenders, "内缩请改用 theme.inside_stroke_rect / paint_surface：" + ", ".join(offenders)


def test_rounded_paint_surface_keeps_all_four_edges_on_clipped_odd_widget_at_150_percent(qapp):
    """奇数尺寸部件在 150% 缩放且开启剪裁时，paint_surface 圆角四边均不得被剪裁掉。"""
    ratio = 1.5
    w, h = 241, 97
    image = QImage(int(w * ratio), int(h * ratio), QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(BACKGROUND)
    with QPainter(image) as painter:
        painter.setClipRect(QRectF(0, 0, w, h))
        theme.paint_surface(painter, QRectF(0, 0, w, h), 14, fill=FILL, border=BORDER)

    mx, my = image.width() // 2, image.height() // 2
    x_end = math.floor(w * ratio) - 1
    y_end = math.floor(h * ratio) - 1
    assert image.pixelColor(mx, 0) == BORDER
    assert image.pixelColor(mx, y_end) == BORDER
    assert image.pixelColor(0, my) == BORDER
    assert image.pixelColor(x_end, my) == BORDER
    assert image.pixelColor(mx, 1) == FILL
    assert image.pixelColor(mx, y_end - 1) == FILL


def test_image_card_corner_has_no_light_seam_inside_the_hairline(qapp, monkeypatch):
    """图片卡四角：发丝边和图片裁切不许各留一条半透明的边叠成灰圈。

    150%/200% 下描边只有 1 物理像素。若描边画在图片之后、图片又裁在同一条
    半径上，两条抗锯齿边会互相透出页面底色——直边是一格干净的线，四角却是
    一圈发亮的接缝（用户截图里的"四角很模糊"）。修法是描边先铺、图片裁进
    边内一格：圆弧上只剩"页面→描边→图片"这一条单调过渡。
    """
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QPixmap

    from codepulse.desktop.chat.desktop_chat_widgets import ImageThumbnail

    ratio = 1.5
    # `QWidget.render()` 在离屏环境里给画笔的是 1.0 的设备比，只有变换是 1.5；
    # 这里把主题取的比例钉成 1.5，让几何和真实 150% 屏一致。
    monkeypatch.setattr(theme, "_device_ratio", lambda painter: ratio)

    ink = QColor("#101010")
    pixmap = QPixmap(160, 160)
    pixmap.fill(ink)
    thumb = ImageThumbnail(pixmap)
    thumb.resize(ImageThumbnail.SIZE, ImageThumbnail.SIZE)

    image = QImage(int(ImageThumbnail.SIZE * ratio), int(ImageThumbnail.SIZE * ratio),
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(QColor("#ffffff"))     # 与浅色档对话区同色，接缝漏底时最显眼
    with QPainter(image) as painter:
        thumb.render(painter, QPoint(0, 0))

    border = theme.token_color("border")
    middle = image.height() // 2
    assert image.pixelColor(0, middle) == border, "直边最外一格必须是整格边线"
    assert image.pixelColor(1, middle) == ink, "线内侧紧接着就是图片，不许夹一条灰缝"

    # 沿角上第一行往里扫：亮带只能是一整段，紧接着就是图片。旧写法里描边环和
    # 裁切边各自半透明，接缝处会凹下去一格再弹回来——那就是肉眼看到的灰圈。
    def luminance(x):
        color = image.pixelColor(x, 1)
        return (color.red() + color.green() + color.blue()) // 3

    lit = [x for x in range(image.width() // 2) if luminance(x) >= 210]
    assert lit, "角上必须能扫到描边"
    assert lit == list(range(lit[0], lit[-1] + 1)), (
        f"四角描边与图片之间出现了第二段亮带：{[(x, luminance(x)) for x in range(lit[0], lit[-1] + 1)]}"
    )
