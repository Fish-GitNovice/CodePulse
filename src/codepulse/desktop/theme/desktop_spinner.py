"""CSS ``conic-gradient`` 加载环，按帧用 QPainter 重画。

参考样式（网页里一个标签就能跑）：

    .loader {
      width: 38px; height: 38px; border-radius: 50%;
      background: conic-gradient(from 0deg, transparent 12%, #ffffff 100%);
      -webkit-mask: radial-gradient(farthest-side,
                      transparent calc(100% - 3px), #000 calc(100% - 3px + .5px));
      mask: radial-gradient(farthest-side,
              transparent calc(100% - 3px), #000 calc(100% - 3px + .5px));
      animation: spin .8s linear infinite;
    }
    .loader::after {                 /* 环头部一颗与环同宽的小圆点 */
      content: ""; position: absolute;
      top: 0; left: calc(50% - 1.5px);
      width: 3px; height: 3px;
      background: #ffffff; border-radius: 50%;
    }

四条 CSS 语义逐条落到 Qt 上：

* ``conic-gradient(from 0deg, ...)`` → ``QConicalGradient``：以 12 点钟为起点
  顺时针扫一圈，开头 12% 全透明，之后线性升到不透明（"彗尾"朝后）；
* ``mask`` 的 3px 环 → 外圆 + 内圆的奇偶填充，38px 里 3px 约等于直径的 7.9%，
  所以任何尺寸都按比例缩放，小尺寸下保底 1px，避免细到看不见；
* ``::after`` 的头点 → 落在环中线上、正上方，直径等于环宽（正好填满那条带）；
* ``animation: spin .8s linear`` → 调用方把 ``phase`` 给成 ``elapsed/PERIOD % 1``，
  整帧顺时针转 ``phase*360°``。
"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QConicalGradient, QPainterPath

#: 一圈的时长，对应 CSS 的 ``animation: spin .8s linear infinite``。
PERIOD = .8
#: 渐变开头的透明段占比，对应 ``conic-gradient(..., transparent 12%, ...)``。
TAIL = .12
#: 环宽 / 元素直径，对应 ``38px`` 尺寸里 ``3px`` 的 mask 环。
THICKNESS_RATIO = 3/38


def paint_spinner(painter, rect, color, phase, *, thickness=None, head=True):
    """在 ``rect`` 内画一帧加载环。

    ``phase`` 取 0~1（一圈的进度）；``color`` 只借它的 RGB，透明度由渐变自己算，
    传进来的 QColor 不会被改动。``thickness`` 缺省按 :data:`THICKNESS_RATIO`
    随尺寸缩放；``head=False`` 可以只留光带、不画头部圆点。
    """
    size = min(rect.width(), rect.height())
    if size <= 2:
        return
    thickness = THICKNESS_RATIO*size if thickness is None else thickness
    # 环再细也要有一个设备像素，再粗也不该把圆吞成实心点。
    thickness = max(1., min(thickness, size/2))
    center = rect.center()
    radius = size/2
    outer = QRectF(center.x()-radius, center.y()-radius, size, size)
    inner = outer.adjusted(thickness, thickness, -thickness, -thickness)

    ring = QPainterPath()
    ring.setFillRule(Qt.FillRule.OddEvenFill)
    ring.addEllipse(outer)
    if inner.width() > 0:
        ring.addEllipse(inner)

    solid = QColor(color)
    solid.setAlpha(255)
    clear = QColor(color)
    clear.setAlpha(0)
    # QConicalGradient 的角度 0° 在 3 点钟、色标逆时针推进，而 CSS 的 0° 在
    # 12 点钟、顺时针推进：起点取 90°，色标位置换算成 ``1-fraction``，两处方向
    # 正好抵消，光带的头尾就落在和网页一致的那一侧。
    gradient = QConicalGradient(center, 90.)
    gradient.setColorAt(0., solid)
    gradient.setColorAt(1.-TAIL, clear)
    gradient.setColorAt(1., clear)

    painter.save()
    painter.translate(center)
    painter.rotate(phase*360.)  # CSS 的顺时针就是 QPainter 的正角
    painter.translate(-center)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(gradient)
    painter.drawPath(ring)
    if head:
        dot = thickness/2
        painter.setBrush(solid)
        painter.drawEllipse(QPointF(center.x(), center.y()-radius+dot), dot, dot)
    painter.restore()
