"""SVG → QPixmap 栅格的单一原语。

只依赖 PySide6，不依赖任何 UI 包——栅格原语此前在 glass/surface、glass/form、
desktop_popup、desktop_workspace 各有一份；放这里是因为 glass 包的 ``__init__``
会拉起 controls 再拉回 desktop_popup，顶层互相 import 会成环，theme 包没有
初始化副作用，两边都能安全 import。此前同一原语在 glass/surface、glass/form、
desktop_popup、desktop_workspace 各有一份：缓存策略不一致（两份无上限 dict）、
dpr/stroke 默认值各写各的，改一处渲染行为（比如"必须显式给目标矩形，否则
dpr>1 画错视口"）其余三份不会跟着对齐。
"""
from __future__ import annotations

from collections import OrderedDict

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

# 图标组合（来源×颜色×尺寸×dpr）在主题切换/悬停态下缓慢增长但活跃集很小；
# 有界 LRU 保证封顶，行为与各处旧缓存一致（命中即复用，透明）。
_CACHE_LIMIT = 512
_cache: OrderedDict[tuple[str, float, int, int], QPixmap] = OrderedDict()

# 全项目统一的刷新/重试双弧顺时针箭头（24×24 视图盒，180° 中心对称，旋转 360° 无裁切）。
REFRESH_ICON_SVG = (
    '<path d="M4.62 12a7.38 7.38 0 0 1 7.38-7.38 8 8 0 0 1 5.53 2.25l1.85 1.85"/>'
    '<path d="M19.38 4.62v4.1h-4.1"/>'
    '<path d="M19.38 12a7.38 7.38 0 0 1-7.38 7.38 8 8 0 0 1-5.53-2.25l-1.85-1.85"/>'
    '<path d="M8.72 15.28h-4.1v4.1"/>'
)


def wrap_body(body: str, color: str, *, stroke: float = 1.6) -> str:
    """把 24×24 视图盒的 SVG 主体包成完整 SVG 文本。

    `color` 必须是**已解析**的颜色字符串（`theme.token("ink_soft")`）——根节点的
    `color` 属性喂给 `currentColor`，直接塞 `@ink` 这类样式表 token QSvgRenderer
    不认识。不写 width/height 属性：渲染矩形总是显式给出，viewBox 负责缩放。
    """
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" color="{color}"'
            f' fill="none" stroke="{color}" stroke-width="{stroke}" stroke-linecap="round"'
            f' stroke-linejoin="round">{body}</svg>')


def render_svg(svg: str, *, dpr: float, width: int, height: int, cache: bool = True) -> QPixmap:
    """把完整 SVG 文本渲染成 `width×height` 逻辑尺寸的位图（物理像素渲染）。

    `dpr` 必须传绘制目标的 devicePixelRatio：位图按物理像素渲染、再标回逻辑
    尺寸，否则在高缩放屏上会被二次插值放大，图标看起来是糊的。

    `cache=False` 留给逐帧变化的图（转圈动画每一帧的 SVG 文本都不同）：不落缓存，
    否则几百个中间角度会把 LRU 挤满、把静态图标挤出去，下一次绘制又要重排 SVG。
    """
    ratio = max(1.0, float(dpr) or 1.0)
    phys_w = max(1, round(width * ratio))
    phys_h = max(1, round(height * ratio))
    key = (svg, ratio, phys_w, phys_h)
    cached = _cache.get(key) if cache else None
    if cached is not None:
        _cache.move_to_end(key)
        return cached
    pixmap = QPixmap(phys_w, phys_h)
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # 必须显式给目标矩形：只传 painter 时 QSvgRenderer 对 dpr>1 的目标会算错
        # 视口，把 24x24 的 viewBox 放大画出界，只剩一段弧。矩形按逻辑尺寸给
        # （物理Extent ÷ ratio），奇数 DPI 分数（如 15 × 1.5 → 22px）不裁半像素。
        renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
        renderer.render(painter, QRectF(0, 0, phys_w / ratio, phys_h / ratio))
    if not cache:
        return pixmap
    _cache[key] = pixmap
    while len(_cache) > _CACHE_LIMIT:
        _cache.popitem(last=False)
    return pixmap


def svg_pixmap(source: str, color: str, dpr: float = 1.0, width: int = 18, height: int = 18) -> QPixmap:
    """同一套字形按任意逻辑尺寸渲染；栅格与缓存在 theme.svg_icon 统一。"""
    return render_svg(
        wrap_body(source, color),
        dpr=max(1.0, float(dpr) or 1.0),
        width=width,
        height=height,
    )
