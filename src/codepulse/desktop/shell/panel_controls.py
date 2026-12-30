"""Shared panel controls and context window labels."""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPainterPath
from PySide6.QtWidgets import QLabel, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography


PERMISSION_TITLES = (
    ("default", "默认"),
    ("bypassPermissions", "完全访问"),
)


def _ui():
    from codepulse.desktop import desktop_glass

    return desktop_glass


_WINDOW_SOURCES = {"explicit": "模型配置", "known": "内置规则", "default": "默认回退", "anchor": "历史窗口"}


def window_source_label(source: str) -> str:
    return _WINDOW_SOURCES.get(source, "运行时窗口")


def row_label(text: str, *, muted: bool = False, wrap: bool = False, size: int = 13,
              bold: bool = False) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(wrap)
    label.setTextFormat(Qt.TextFormat.PlainText)
    # 模板一律存**浅色档**字面量，交给 `style_widget` 决定要不要翻深色档。
    # 以前是就地写 `typography.INK`（当前档位的值）且不登记，于是既躲开了主题
    # 刷新，也让设置窗这类"恒白面板"上的字留着深色档的浅墨（白底白字）。
    theme.style_widget(
        label,
        f"background: transparent; border: none;"
        f" color: {typography.LIGHT_MUTED if muted else typography.LIGHT_INK};"
        f" font-size: {size}px;" + (" font-weight: 700;" if bold else ""),
    )
    return label


class _SegmentedBar(QWidget):
    """圆角彩色分段进度条，用于上下文构成与缓存命中可视化。"""

    def __init__(self, parent=None, height: int = 6):
        super().__init__(parent)
        self._segments: list[tuple[float, QColor]] = []
        self.marker = 0.0
        self.setFixedHeight(height)

    def set_segments(self, segments: list[tuple[float, QColor]]) -> None:
        self._segments = [(max(0.0, float(r)), c) for r, c in segments if r > 0]
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect())
            radius = rect.height() / 2.0
            clip = QPainterPath()
            clip.addRoundedRect(rect, radius, radius)
            painter.setClipPath(clip)
            track = QColor(255, 255, 255, 18) if theme.is_dark() else QColor(0, 0, 0, 14)
            painter.fillRect(rect, track)
            if not self._segments:
                return
            raw_total = sum(r for r, _ in self._segments)
            total_ratio = min(1.0, raw_total)
            avail_w = rect.width() * total_ratio
            gap = 1.5 if avail_w > 60 else 0.0
            n = len(self._segments)
            total_gap = gap * max(0, n - 1)
            if avail_w <= total_gap + n:
                gap = 0.0
                total_gap = 0.0
            draw_budget = max(0.0, avail_w - total_gap)
            x = rect.left()
            for idx, (ratio, colour) in enumerate(self._segments):
                if x >= rect.right():
                    break
                if idx > 0 and gap > 0 and x + gap < rect.right():
                    x += gap
                # 分段占比必须按未截断总和 raw_total 归一化：当上下文超过 100% 时，
                # 整条铺满 100% 宽度，同时所有构成项按真实比例完整呈现，不裁掉右侧分段。
                share = (ratio / raw_total) if raw_total > 0 else 0.0
                seg_w = draw_budget * share
                draw_w = min(seg_w, rect.right() - x)
                if draw_w > 0:
                    painter.fillRect(QRectF(x, rect.top(), draw_w, rect.height()), colour)
                    x += draw_w
            if 0 < self.marker < 1:
                x = rect.left() + rect.width() * self.marker
                painter.fillRect(QRectF(x - 1.5, 0, 3, rect.height()), theme.token_color("sheet"))
                painter.fillRect(QRectF(x - 0.65, 0, 1.3, rect.height()), theme.token_color("muted"))


class _Swatch(QWidget):
    """指标行前的小色块：抗锯齿自绘，不用 QFrame + 样式表。

    `border-radius` 走控件样式渲染，不做抗锯齿：小方块在 150% 缩放下四个角会
    毛成台阶，圆点把半径写成 4（差半个像素）也还是方角。自绘之后方角与正圆都由
    QPainter 平滑输出，浅色 / 深色两套主题共用同一套几何。

    两道细节都是为了「放大看也干净」：

    - 边长取 **10 逻辑像素**（偶数）：1 / 1.5 / 2 倍缩放下物理像素都是整数，
      不会出现半颗像素——那正是「一边圆、一边方」的来源。
    - 方形不用 `drawRoundedRect`，用超椭圆（squircle）：它从直边到拐角是连续
      曲率，圆弧拼接在 10px 见方时能明显看出一道「折」。
    """

    SIZE = 10
    #: 超椭圆阶数。2 是椭圆，越大越方；4 是 iOS 图标那一档的曲率。
    SQUIRCLE_POWER = 4.0
    #: 采样点数。10 逻辑像素的块每段折线不到 0.4 物理像素，抗锯齿后与真曲线无差。
    _SQUIRCLE_STEPS = 64

    def __init__(self, colour: str, *, dot: bool = False, size: int = SIZE, parent=None):
        super().__init__(parent)
        self._colour = QColor(colour)
        self._dot = dot
        self._path: tuple[tuple[float, float, float], QPainterPath] | None = None
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        # 只画色块本身，其余像素留给卡片底色，不要系统先刷一层。
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)

    def _shape_rect(self) -> QRectF:
        """把色块吸附到整数物理像素上，并在控件里居中。

        控件宽高按逻辑像素给，150% 缩放下 10 逻辑 = 15 物理像素，边缘正好压在
        像素边界之间：四条边各吃到半颗像素，而且取整方向不一致时就成了「左上圆、
        右下偏方」。这里按物理像素取整、优先取偶数边长（圆心落在像素格点上，
        上下左右的抗锯齿完全对称）。
        """
        dpr = self.devicePixelRatioF() or 1.0
        side_px = int(self.width() * dpr + 1e-6)
        if side_px % 2:
            side_px -= 1
        side = max(1, side_px) / dpr
        return QRectF((self.width() - side) / 2.0, (self.height() - side) / 2.0, side, side)

    def _squircle(self, rect: QRectF) -> QPainterPath:
        """超椭圆路径（按控件尺寸缓存，重绘不重算）。"""
        key = (round(rect.x(), 3), round(rect.y(), 3), round(rect.width(), 3))
        if self._path is not None and self._path[0] == key:
            return self._path[1]
        centre = rect.center()
        half = rect.width() / 2.0
        power = 2.0 / self.SQUIRCLE_POWER
        path = QPainterPath()
        for i in range(self._SQUIRCLE_STEPS):
            theta = 2.0 * math.pi * i / self._SQUIRCLE_STEPS
            cos_t, sin_t = math.cos(theta), math.sin(theta)
            x = centre.x() + half * math.copysign(abs(cos_t) ** power, cos_t)
            y = centre.y() + half * math.copysign(abs(sin_t) ** power, sin_t)
            if i == 0:
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
        path.closeSubpath()
        self._path = (key, path)
        return path

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._colour)
            rect = self._shape_rect()
            if self._dot:
                painter.drawEllipse(rect)
            else:
                painter.drawPath(self._squircle(rect))


class _CountPill(QWidget):
    """标题行右侧的小胶囊：「已压缩 2 次」。

    自绘而不是 `QLabel` + 样式表：`border-radius` 走控件样式渲染不做抗锯齿，
    这一档小胶囊在 150% 缩放下上下两端会毛。底色取 `composer_hover`（和输入栏
    模型 / 权限胶囊同一档灰），文字用 `muted`——它是读数，不该跟标题抢注意力。
    """

    PAD_X = 8
    PAD_Y = 3

    def __init__(self, parent=None):
        super().__init__(parent)
        self._text = ""
        self._font = typography.control_font(10)
        # 纯展示：按压该落到卡片上（卡面要能圈选、也不该被这枚小胶囊挡住）。
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.hide()

    def _ink(self):
        """字形外接框（相对基线）。度量交给同一个 font metrics，不手写魔数。"""
        metrics = QFontMetricsF(self._font, self)
        ink = metrics.tightBoundingRect(self._text)
        return metrics, ink if not ink.isEmpty() else metrics.boundingRect(self._text)

    def set_count(self, count: int) -> None:
        """次数为 0 时整枚胶囊不出现（图一那种「没压缩过」的状态）。"""
        text = f"已压缩 {count} 次" if count > 0 else ""
        if text == self._text:
            return
        self._text = text
        if not text:
            self.hide()
            return
        metrics, ink = self._ink()
        # 高度按「字形高度 + 上下等距内边距」算，不用行盒高度：行盒给西文下伸留的
        # 空间会把胶囊撑高，中文就只有上半段空、下半段挤，看着没对齐。
        self.setFixedSize(
            int(metrics.horizontalAdvance(text) + 0.5) + self.PAD_X * 2,
            int(ink.height() + 0.5) + self.PAD_Y * 2,
        )
        self.show()

    def paintEvent(self, event):
        if not self._text:
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color("composer_hover"))
            radius = self.height() / 2.0
            # 纯填充不做半像素内缩：内缩在 150% 缩放下会被取整成「上边多、下边少」
            # 的 1px 偏移，胶囊就比左侧标题高一线。
            painter.drawRoundedRect(QRectF(self.rect()), radius, radius)
            painter.setFont(self._font)
            painter.setPen(theme.token_color("muted"))
            metrics, ink = self._ink()
            # 基线定位：让字形墨迹（不是行盒）落在胶囊的正中。
            baseline = self.height() / 2.0 - (ink.top() + ink.bottom()) / 2.0
            painter.drawText(QPointF((self.width() - metrics.horizontalAdvance(self._text)) / 2.0, baseline),
                             self._text)
