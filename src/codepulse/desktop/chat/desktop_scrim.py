"""对话区薄纱底板：保证压在壁纸上的正文始终读得清。

背景（为什么需要这一层）：

对话区原来是**完全通透**的——壁纸直接透过玻璃，正文用小字压在图片上。壁纸一旦
有亮部（白龙、剑身、樱花），浅色正文就糊成一片，"已处理 16s · 1次操作"这类
次要色的小字更是基本看不见。用户的配置（深色档 + 动漫壁纸 + 玻璃不透明度 30%）
正好落在这个最糟的组合上。

做法：底板的透明度**不是固定值**，而是按"这块区域实际的底色有多亮"反推出来：

1. 把阅读栏降采样成 `LANE_COLUMNS × LANE_ROWS` 的网格，取**每一行里最亮的那一格**
   作为这一行的壁纸亮度；
2. 把对话区那层已有纱幕的贡献算进去，得到正文底色的实际亮度；
3. 已经满足对比度目标的行**不补纱**——壁纸本来就暗的地方保持原样；
4. 不满足的行才补一层同色薄纱压到阈值以内，最多 `MAX_ALPHA`，最后相邻行取一次
   最大值做平滑（只往厚里平滑，不往回压）。

于是阅读栏变成一条**跟着壁纸起伏的薄纱**：壁纸亮的地方纱厚、暗的地方纱薄，
"壁纸永远透出来"和"正文永远读得清"可以同时成立。

**为什么用行内最大值，而不是整栏平均亮度**：正文是一行一行铺过去的，只要某一
行里有一处亮到压不住字，那一行就读不清；平均值会把这种"局部刺眼"抹平——最初
按整栏平均算的结果是"不需要补纱"，而用户截图里那片亮部正在正中间。

阈值不是拍的，是按 `desktop_typography` 里的实际墨色反推的（WCAG 对比度公式）：

* 深色档 `#f1f2fa` 正文 / `#bdc3d4` 次要，底色亮度 0.15 → 4.5:1 / 3.0:1；
* 浅色档 `#202124` 正文 / `#767779` 次要，底色亮度 0.68 → 11:1 / 3.1:1。

**只作用于阅读栏，不铺满整块面板**：壁纸在正文两侧仍然原样透出。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QImage, QLinearGradient, QPixmap

from codepulse.desktop.theme import desktop_backdrop
from codepulse.desktop.theme import desktop_theme as theme

# 正文底色的亮度目标（相对亮度，0 = 黑、1 = 白）。
DARK_CEILING = 0.15
LIGHT_FLOOR = 0.68
# 补纱的上限：再暗也得让壁纸的纹理留得住，不能画成一块纯色板。
MAX_ALPHA = 0.9
# 阅读栏的圆角。
LANE_RADIUS = 18
# 采样网格：横 6 列足以回答"这一行会不会撞上亮部"，竖 16 行给渐变留出层次。
LANE_COLUMNS = 6
LANE_ROWS = 16
# 小于这个透明度就不画了：肉眼不可见，但会白白多一次填充与一次抗锯齿。
MIN_ALPHA = 0.02

# 对话区（`mainGlass`）那层纱的取色与梯度。绘制在 `glass/surface.py`，对比度预算
# 在这里——**必须同源**，否则预算按一种纱算、实际画的是另一种，底板就会补多或补少。
MAIN_PANEL_VEIL_ALPHAS = {theme.LIGHT: (150, 142, 150), theme.DARK: (200, 192, 198)}
# 纸墨底色：浅色是暖白纸，深色是带一点橄榄的墨。两档都单独调过，
# 不是把同一块灰反相。阅读栏的补纱预算直接从这里取色。
MAIN_PANEL_TINT = {theme.LIGHT: (250, 247, 238), theme.DARK: (18, 20, 15)}

# 缓存挂在窗口上（键 → 结果），窗口销毁即随之消失。
_CACHE_ATTR = "_reading_lane_scrim"
_SOURCE_ATTR = "_scrim_source_image"


def relative_luminance(color) -> float:
    """sRGB → WCAG 相对亮度。传 QColor / QRgb / (r, g, b) 都行。"""
    if isinstance(color, QColor):
        red, green, blue = color.red(), color.green(), color.blue()
    elif isinstance(color, int):
        red, green, blue = (color >> 16) & 255, (color >> 8) & 255, color & 255
    else:
        red, green, blue = color[:3]
    return (0.2126 * _linear(red) + 0.7152 * _linear(green) + 0.0722 * _linear(blue))


def _linear(value: int) -> float:
    channel = max(0, min(255, int(value))) / 255
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def row_luminances(image: QImage, rect: QRect, *, rows=LANE_ROWS, columns=LANE_COLUMNS) -> list[float]:
    """逐行的壁纸亮度：每行取该行**最亮**的一格。

    降采样用最近邻而不是平滑：平滑会把一小片亮部摊进周围的暗格，正是这种"局部
    刺眼"决定了这一行读不读得清，摊平了就测不出来了。
    """
    if image is None or image.isNull() or rect.width() < 1 or rect.height() < 1:
        return []
    grid = image.copy(rect).scaled(max(1, columns), max(1, rows),
                                   Qt.AspectRatioMode.IgnoreAspectRatio,
                                   Qt.TransformationMode.FastTransformation)
    if grid.isNull():
        return []
    return [max(relative_luminance(grid.pixel(x, y)) for x in range(grid.width()))
            for y in range(grid.height())]


def main_panel_veil_alpha(window) -> float:
    """对话区那层纱当前的平均不透明度（0..1），跟着玻璃偏好与主题走。"""
    preferences = getattr(window, "_appearance_preferences", None)
    if preferences is None:
        preferences = getattr(window, "preferences", None)
    opacity = 1.0
    if preferences is not None:
        try:
            opacity = float(preferences.glass_opacity) / 40
        except (AttributeError, TypeError, ValueError):
            opacity = 1.0
    key = theme.DARK if theme.is_dark() else theme.LIGHT
    if getattr(window, "_wallpaper_effects_active", False):
        glass = max(0.0, opacity * 40)
        density = .70 + .30 * min(1.0, glass / 40)
        if glass > 40:
            density += min(.10, (glass - 40) / 40 * .10)
        return min(1.0, (0 if theme.is_dark() else 100) * density / 255)
    return max(0.0, min(1.0, (sum(MAIN_PANEL_VEIL_ALPHAS[key]) / 3 / 255) * opacity))


def lane_scrim(wallpaper_luminance: float, *, dark: bool, veil_alpha: float) -> QColor | None:
    """按底色亮度算出该补的薄纱色；不需要补时返回 None。"""
    key = theme.DARK if dark else theme.LIGHT
    tint_rgb = MAIN_PANEL_TINT[key]
    tint = relative_luminance(tint_rgb)
    veil = max(0.0, min(1.0, float(veil_alpha)))
    base = veil * tint + (1 - veil) * max(0.0, min(1.0, float(wallpaper_luminance)))
    target = DARK_CEILING if dark else LIGHT_FLOOR
    if dark:
        if base <= target:
            return None
        span = base - tint
        alpha = (base - target) / span if span > 1e-6 else 0.0
    else:
        if base >= target:
            return None
        span = tint - base
        alpha = (target - base) / span if span > 1e-6 else 0.0
    alpha = max(0.0, min(MAX_ALPHA, alpha))
    if alpha <= MIN_ALPHA:
        return None
    color = QColor(*tint_rgb)
    color.setAlpha(round(alpha * 255))
    return color


def lane_stops(wallpaper_rows, *, dark: bool, veil_alpha: float) -> list[tuple[float, QColor]] | None:
    """逐行算薄纱，返回渐变用的 (位置, 颜色) 列表；整栏都不用补时返回 None。"""
    if not wallpaper_rows:
        return None
    alphas = []
    tint_rgb = MAIN_PANEL_TINT[theme.DARK if dark else theme.LIGHT]
    for value in wallpaper_rows:
        color = lane_scrim(value, dark=dark, veil_alpha=veil_alpha)
        alphas.append(0.0 if color is None else color.alphaF())
    if max(alphas) <= MIN_ALPHA:
        return None
    # 相邻行取最大值，只往厚里平滑：单行突变会在渐变里留下横向条纹，而"取大"
    # 保证平滑不会把某一行压回读不清的程度。
    smoothed = [max(alphas[max(0, index - 1):index + 2]) for index in range(len(alphas))]
    last = len(smoothed) - 1
    stops = []
    for index, alpha in enumerate(smoothed):
        color = QColor(*tint_rgb)
        color.setAlpha(round(alpha * 255))
        stops.append((0.0 if last == 0 else index / last, color))
    return stops


def reading_lane_stops(transcript) -> list[tuple[float, QColor]] | None:
    """阅读栏该补的薄纱渐变；没有壁纸、或整栏都不用补时返回 None。

    采样范围是消息列（`viewport()`）：滚动条槽与两侧留白不补纱，壁纸在那里照常
    透出。结果按 `(壁纸版本, 主题, 几何, 纱幕不透明度)` 缓存，重绘时只查表。
    """
    view = transcript.viewport()
    host = transcript.window()
    if view is None or host is None or desktop_backdrop.is_solid_backdrop(host):
        return None
    pixmap: QPixmap | None = getattr(host, "_background_scaled", None)
    if pixmap is None or pixmap.isNull() or view.width() < 8 or view.height() < 8:
        return None
    origin = view.mapTo(host, QPoint(0, 0))
    width, height = host.width(), host.height()
    region = QRect(origin, view.size()).intersected(QRect(0, 0, width, height))
    if region.width() < 8 or region.height() < 8:
        return None
    veil = main_panel_veil_alpha(host)
    dark = theme.is_dark()
    key = (getattr(host, "_background_cache_key", None), pixmap.cacheKey(), theme.current(), veil,
           region.x(), region.y(), region.width(), region.height(),
           round(host.devicePixelRatioF() * 100), LANE_ROWS, LANE_COLUMNS)
    cached = getattr(host, _CACHE_ATTR, None)
    if cached is not None and cached[0] == key:
        return cached[1]
    image = _background_image(host, pixmap)
    scale = image.width() / max(1, width)
    window_region = QRect(round(region.x() * scale), round(region.y() * scale),
                          max(1, round(region.width() * scale)), max(1, round(region.height() * scale)))
    stops = lane_stops(row_luminances(image, window_region), dark=dark, veil_alpha=veil)
    setattr(host, _CACHE_ATTR, (key, stops))
    return stops


def paint_reading_lane(transcript, painter) -> bool:
    """把阅读栏薄纱画进 `painter`；画的是对话区**所在的位置**。

    必须由对话区的**父级**在自己的 `paintEvent` 里调用：对话区自己收不到
    `paintEvent`——整块都被视口盖住，Qt 会跳过被不透明子级完全覆盖的绘制
    （实测 `ChatTranscript.paintEvent` 一次都不会被调用）。父级先画底板，
    子级再把消息与滚动条画上去，壁纸在两侧照常透出。
    """
    host = transcript.window()
    if desktop_backdrop.is_solid_backdrop(host):
        return False
    if getattr(host, "_wallpaper_effects_active", False) and theme.is_dark():
        return False
    stops = reading_lane_stops(transcript)
    if not stops:
        return False
    view = transcript.viewport()
    rect = theme.inside_stroke_rect(
        painter, QRectF(view.geometry().translated(transcript.pos())), 0.0)
    gradient = QLinearGradient(0, rect.top(), 0, rect.bottom())
    for position, color in stops:
        gradient.setColorAt(position, color)
    painter.save()
    painter.setRenderHint(painter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(gradient))
    painter.drawRoundedRect(rect, LANE_RADIUS, LANE_RADIUS)
    painter.restore()
    return True


def _background_image(window, pixmap: QPixmap) -> QImage:
    """把壁纸转成 `QImage` 一次，之后采样只做无缩放的 `copy`。

    动态壁纸下 `pixmap` 每帧都是新图：优先用管线在构图时顺手发布的小图
    （`_paint_background_image` 里的 `_background_tint_sample`），免得每次
    重绘都把整窗位图 `toImage()` 一遍——那是每秒 30 次的全幅像素拷贝。
    """
    cached = getattr(window, _SOURCE_ATTR, None)
    if cached is not None and cached[0] == pixmap.cacheKey():
        return cached[1]
    sample = getattr(window, "_background_tint_sample", None)
    if sample is not None and sample[0] == pixmap.cacheKey() and not sample[1].isNull():
        image = sample[1]
    else:
        image = pixmap.toImage()
    setattr(window, _SOURCE_ATTR, (pixmap.cacheKey(), image))
    return image
