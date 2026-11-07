"""``desktop_spinner`` 的像素回归：环的位置、彗尾方向、环宽缩放。

CSS 的这套 loader 靠三件事成立，这里一条一条量：

* 环是**空心的**（mask 只留一条带），中心必须透出底色；
* 渐变从头部往前 12% 是透明的，之后逆着旋转方向线性变亮 —— 头部最亮、
  尾巴最暗，边界在头部顺时针侧约 43°；
* 环宽按直径缩放（38px→3px），小尺寸下保底一个像素。
"""
import math

import pytest

from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QImage, QPainter

from codepulse.desktop.theme.desktop_spinner import PERIOD, THICKNESS_RATIO, paint_spinner

SIZE = 240
BACKGROUND = QColor(0, 0, 0)


def _render(size=SIZE, phase=0., thickness=None):
    image = QImage(size, size, QImage.Format.Format_RGB32)
    image.fill(BACKGROUND)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    paint_spinner(painter, QRectF(0, 0, size, size), QColor(255, 255, 255),
                  phase, thickness=thickness)
    painter.end()
    return image


def _alpha(image, clock_deg, radius=None):
    """取环上某个"表盘角"的亮度：0° = 12 点钟，顺时针为正。"""
    center = image.width()/2
    radius = image.width()/2-3 if radius is None else radius
    radians = math.radians(clock_deg)
    x = center+radius*math.sin(radians)
    y = center-radius*math.cos(radians)
    return image.pixelColor(round(x), round(y)).red()/255


def test_ring_is_hollow_and_scales_its_band():
    image = _render()
    # 中心必须露底色：整块圆盘填满就成了实心饼，不是 mask 环。
    assert image.pixelColor(SIZE//2, SIZE//2) == BACKGROUND
    outer = SIZE/2-1
    mid = outer-THICKNESS_RATIO*SIZE/2
    assert _alpha(image, 270, mid) > .5
    # 环带以外（贴边那一圈之外）也是空的。
    assert _alpha(image, 270, outer+2) == 0
    assert _alpha(image, 270, outer-THICKNESS_RATIO*SIZE-4) == 0


def test_head_is_bright_and_tail_fades_behind_it():
    image = _render(phase=0.)
    head = _alpha(image, 0)          # 头部圆点
    behind = _alpha(image, 300)      # 尾巴（逆时针 60°）
    far = _alpha(image, 180)
    assert head > .95
    assert head > behind > far > 0
    # 头部顺时针侧 43° 内是透明的开口，不是一整圈。
    assert _alpha(image, 40) < .05


def test_phase_rotates_the_head_clockwise():
    quarter = _render(phase=.25)
    assert _alpha(quarter, 90) > .9
    # 原来 12 点钟的位置（现在落在头部后方 90°）按 CSS 的线性坡度掉到约 0.72。
    assert .6 < _alpha(quarter, 0) < .8
    assert quarter.pixelColor(SIZE//2, SIZE//2) == BACKGROUND


def test_tiny_and_degenerate_sizes_stay_drawable():
    for size, thickness in ((3, None), (14, None), (14, .2), (38, 40)):
        image = _render(size=size, thickness=thickness)
        # 只要求"能画完、不抛异常"：3px 时环带撑满整块，退化成实心点也接受。
        assert image.width() == size
    for size in (14, 38):
        assert _render(size=size).pixelColor(size//2, size//2) == BACKGROUND


def test_period_matches_the_css_animation():
    assert PERIOD == .8
