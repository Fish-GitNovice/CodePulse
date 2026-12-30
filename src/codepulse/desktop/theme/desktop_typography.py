"""Shared native typography; translucent paint must never fade the text.

文字颜色在这里「按主题在运行时可换」：`set_dark()` 直接改写 `INK` / `MUTED` /
`ERROR` 三个模块属性。**调用方必须 `from . import desktop_typography as typography`
之后用 `typography.INK` 取值**——写成 `from .desktop_typography import INK` 的话，
名字在导入那一刻就绑死了，切主题看不到任何变化（这正是一开始"theme 字段落了盘却
没人读"的翻版）。

字族统一由 font_catalog 管理：界面控件走 UI_FONT_STACK / control_font，
聊天和阅读内容走 FONT_STACK / text_font，代码与终端保留等宽回退链。
正文偏好不会改写按钮、菜单或设置页的界面字体。
"""
import sys
from pathlib import Path

from codepulse.desktop import ASSETS
from functools import lru_cache
from math import ceil, floor

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QBrush, QColor, QFont, QFontDatabase, QFontMetricsF,
                          QGuiApplication, QImage, QLinearGradient, QPainter, QTextListFormat)

from codepulse.font_catalog import (
    BODY_SIZE, CHAT_FONT_BOUNDS, CODE_FONT_FAMILY, FONT_FAMILY, FONT_STACK as FONT_STACK,
    FONT_STACK_CSS as FONT_STACK_CSS, LATIN_FONT_FAMILY, UI_SIZE,
    WORKSPACE_MONO_FONT_STACK, WORKSPACE_MONO_FONT_STACK_CSS, font_css as font_css, font_families, font_weight,
)
from codepulse.font_catalog import BUNDLED_FAMILY, UI_FONT_FAMILY, UI_FONT_STACK

# The rounded family is bundled with its SIL OFL license. Medium (500) keeps
# small CJK strokes substantial; Bold (700) is a separate native face.
TEXT_STRATEGY = (QFont.StyleStrategy.PreferOutline | QFont.StyleStrategy.PreferAntialias
                 | QFont.StyleStrategy.NoSubpixelAntialias)

CHAT_LETTER_SPACING = 100.
# At 14px: 23px lines, 13px paragraphs, 22px before h2 and 7px after.
CHAT_LINE_HEIGHT_RATIO = 1.65
CHAT_PARAGRAPH_GAP_RATIO = .96
CHAT_HEADING_LIFT_RATIO = 1.55
CHAT_HEADING_SUB_LIFT_RATIO = 1.25
CHAT_HEADING_TAIL_LIFT_RATIO = 1.05
CHAT_HEADING_DROP_RATIO = .48
CHAT_LIST_ITEM_GAP_RATIO = .54
CHAT_NESTED_LIST_GAP_RATIO = .30
INLINE_CODE_DENSE_COUNT = 4
CHAT_QUOTE_GAP_RATIO = .38
# 行内代码芯片（`permissions.yaml`、`index.html`）相对正文的缩放。
#
# 保持 Google Sans Code 字族不变，按 0.84 倍缩一档（14px 正文下 12px、16px 正文下 13px、
# 18px 正文下 15px），避免等宽大字面在正文里显得突兀偏大，同时让胶囊高度与汉字行高协调。
INLINE_CODE_SCALE = 0.84
_INLINE_CODE_LIFT_CACHE: dict[tuple, tuple[float, float]] = {}


def inline_code_baseline_lift(body_size: int, code_size: int, *, family=None) -> tuple[float, float]:
    """Return ``(lift_dp, lift_pct)`` to center smaller inline code on body optical midline."""
    if code_size <= 0 or code_size >= body_size:
        return 0.0, 0.0
    key = (int(body_size), int(code_size), family or FONT_FAMILY)
    cached = _INLINE_CODE_LIFT_CACHE.get(key)
    if cached is not None:
        return cached
    bm = QFontMetricsF(text_font(body_size, family=family, scaled=False))
    cm = QFontMetricsF(text_font(code_size, mono=True, family=family, scaled=False))
    body_cap = bm.capHeight() or bm.ascent() * 0.72
    code_cap = cm.capHeight() or cm.ascent() * 0.72
    lift_dp = float(round(max(0.0, (body_cap - code_cap) * 0.50)))
    code_h = max(1.0, cm.height())
    lift_pct = (100.0 * lift_dp / code_h) if lift_dp > 0.0 else 0.0
    result = (lift_dp, lift_pct)
    if len(_INLINE_CODE_LIFT_CACHE) > 64:
        _INLINE_CODE_LIFT_CACHE.clear()
    _INLINE_CODE_LIFT_CACHE[key] = result
    return result
# 侧栏会话行的标题字号。会话悬浮卡（`HoverCard`）的标题也是**同一段文字**，
# 两处必须同一个字号——差 1px 加一个字重，鼠标一移到行上就能看出两个系统。
# 行高的计算（COMPACT_ROW_HEIGHT）也是按这个字号定的，改它要一起量。
SIDEBAR_TITLE_SIZE = 13
_ui_font_size = BODY_SIZE
_font_bases = {}


def ui_scale():
    return _ui_font_size / BODY_SIZE


def ui_px(value):
    """Scale a design-space font or control measurement, exactly once."""
    return max(1, round(value * ui_scale())) if value else 0


def set_ui_height(widget, height):
    """Keep a control's design height for live changes and new popups alike."""
    widget.setProperty("_typographyControlHeight", height)
    widget.setFixedHeight(ui_px(height))


def set_ui_size(widget, size):
    """方形图标按钮：宽高都按字号档缩放，实时切档也一起重算。

    `set_ui_height` 只重应用高度；方形按钮宽度不跟着走会变成长方形（
    14pt 构造的 28×28 在 24pt 档被 `_fit_control` 拉成 28×48）。宽度单独
    注册一个属性，`_fit_control` 两侧对称重应用。
    """
    widget.setProperty("_typographyControlHeight", size)
    widget.setProperty("_typographyControlWidth", size)
    widget.setFixedSize(ui_px(size), ui_px(size))


def set_ui_font_size(size):
    global _ui_font_size
    low, high = CHAT_FONT_BOUNDS
    _ui_font_size = max(low, min(high, int(size)))
    _font_bases.clear()


def remember_font(font, size):
    if len(_font_bases) >= 256 and font.key() not in _font_bases:
        _font_bases.pop(next(iter(_font_bases)), None)
    _font_bases[font.key()] = size
    return font


def font_base(font, fallback=None):
    return _font_bases.get(font.key(), fallback)


def chat_line_height(size):
    return round(size * CHAT_LINE_HEIGHT_RATIO)


def chat_heading_size(size, level):
    """Distinct, refined heading ladder calibrated across 13–18px body sizes."""
    return size + {1: 5, 2: 3, 3: 2, 4: 1}.get(level, 0)


def text_brush(color: QColor) -> QBrush:
    """Keep Windows text edges grayscale even on opaque table and code fills."""
    # DirectWrite can use LCD masks for a solid pen despite NoSubpixelAntialias.
    # A constant gradient selects grayscale masks. Preserve color() as well
    # because theme changes and emphasis detection read it back from the brush.
    gradient = QLinearGradient(0, 0, 0, 1)
    gradient.setStops([(0, color), (1, color)])
    brush = QBrush(gradient)
    brush.setColor(color)
    return brush


def chat_heading_lift_ratio(level):
    """不同层级标题的段前留白比例，聊天气泡与文档预览共用同一节奏。"""
    if level <= 2:
        return CHAT_HEADING_LIFT_RATIO
    if level == 3:
        return CHAT_HEADING_SUB_LIFT_RATIO
    return CHAT_HEADING_TAIL_LIFT_RATIO


UNORDERED_LIST_STYLES = frozenset({
    QTextListFormat.Style.ListDisc,
    QTextListFormat.Style.ListCircle,
    QTextListFormat.Style.ListSquare,
})


def list_indent_width(size):
    """统一 1~2 位编号与圆点列表的缩进宽度（约 2.0em），兼具紧凑层级与左缘对齐。"""
    return max(28, round(size * 2.0))


def ordered_marker_font(size, *, family=None, bold=False):
    """有序列表编号字体：与正文保持同族拉丁数字与原生字重，避免编号与正文风格割裂。"""
    scaled = max(12, round(size))
    chosen = family or FONT_FAMILY
    marker = text_font(scaled, family=chosen, scaled=False)
    apply_font_weight(marker, 700 if bold else font_weight(chosen))
    return marker


def unordered_marker_font(size, *, family=None):
    """无序列表圆点与间距字体：按正文 0.88 倍缩放并拉伸单空格，保持精致舒展的引导间隙。"""
    marker = text_font(max(11, round(size * .88)), family=family, scaled=False)
    space = QFontMetricsF(marker).horizontalAdvance(" ")
    marker.setStretch(round(100 * max(10, size * .74) / max(1, space)))
    return marker


def format_list_container(listing, marker_font, indent_width, *, unordered):
    """统一列表容器样式（圆点层级 / 编号后缀）并计算多位数编号所需的左补充留白。"""
    fmt = listing.format()
    if unordered:
        fmt.setStyle(
            QTextListFormat.Style.ListDisc
            if fmt.indent() == 1
            else QTextListFormat.Style.ListCircle
        )
        listing.setFormat(fmt)
        return 0
    # 圆体比例数字的单个空格仅约 3~4px，在后缀保留一个 ASCII 空格（共约 6~8px 间隙）；
    # 若未来切换回等宽编号字体（单空格已 >= 7px），则自动去掉后缀空格避免双倍空隙。
    metrics = QFontMetricsF(marker_font)
    gap_space = metrics.horizontalAdvance(" ")
    base_suffix = fmt.numberSuffix().rstrip()
    target_suffix = base_suffix if gap_space >= 6.5 else base_suffix + " "
    if target_suffix != fmt.numberSuffix():
        fmt.setNumberSuffix(target_suffix)
        listing.setFormat(fmt)
    widest = max(
        (metrics.horizontalAdvance(listing.itemText(listing.item(index)))
         for index in range(listing.count())),
        default=0.0,
    )
    # Qt draws the marker at `block_left - space_width - marker_width`.
    # Reserve that trailing space plus 2px clearance so single-digit and
    # multi-digit numbers never clip at the left edge of the viewport.
    return max(0, ceil(widest + gap_space + 2 - indent_width * fmt.indent()))


def quote_indent_width(size):
    """引用块左缩进，预留左侧竖线指示条与呼吸空隙。"""
    return max(16, round(size * 1.1))


def list_item_bottom_margin(size, block):
    """格式塔分组：父项贴近其子项，同级顶级条目拉开间隙，末项退回段间距。"""
    following = block.next()
    listing = block.textList()
    if listing is None or not (following.isValid() and following.textList() is not None):
        return round(size * CHAT_PARAGRAPH_GAP_RATIO)
    current_indent = listing.format().indent()
    next_indent = following.textList().format().indent()
    if next_indent > current_indent:
        return round(size * CHAT_NESTED_LIST_GAP_RATIO)
    # Leave more space after paragraph-length evidence, without spreading
    # short nested lists or separating a parent from its children.
    if block.length() > 96:
        return round(size * CHAT_PARAGRAPH_GAP_RATIO)
    if current_indent > 1 and next_indent == current_indent:
        return round(size * CHAT_NESTED_LIST_GAP_RATIO)
    return round(size * CHAT_LIST_ITEM_GAP_RATIO)


# 视觉居中的位移缓存：字体 key → 需要上移的逻辑像素。
_CENTRE_SHIFT: dict[str, float] = {}


def _ink_row_bounds(image: QImage, threshold: int) -> tuple[int, int] | None:
    """用 constBits 的 alpha 通道从上下向内扫描，定位可见墨迹的首末行（比 pixelColor 循环快百倍）。"""
    width = image.width()
    height = image.height()
    if width <= 0 or height <= 0:
        return None
    stride = image.bytesPerLine()
    raw = memoryview(image.constBits())
    alpha_offset = 3 if sys.byteorder == "little" else 0
    row_span = width * 4
    first = None
    for y in range(height):
        base = y * stride
        if max(raw[base + alpha_offset:base + row_span:4]) > threshold:
            first = y
            break
    if first is None:
        return None
    last = first
    for y in range(height - 1, first, -1):
        base = y * stride
        if max(raw[base + alpha_offset:base + row_span:4]) > threshold:
            last = y
            break
    return first, last


_LATIN_CAP_SHIFT: dict[str, float] = {}


def _has_wide_script(text: str) -> bool:
    """Return True when text contains CJK/kana/hangul/fullwidth glyphs."""
    for ch in text:
        code = ord(ch)
        if (
            0x3040 <= code <= 0x30FF
            or 0x3400 <= code <= 0x4DBF
            or 0x4E00 <= code <= 0x9FFF
            or 0xAC00 <= code <= 0xD7AF
            or 0xFF00 <= code <= 0xFFEF
        ):
            return True
    return False


def _probe_centre_shift(font: QFont, probe_text: str, cache: dict[str, float]) -> float:
    key = font.key()
    shift = cache.get(key)
    if shift is None:
        if QGuiApplication.instance() is not None:
            scale = 4.0
            px = font.pixelSize()
            if px <= 0:
                pt = font.pointSizeF()
                px = round(pt * 96.0 / 72.0) if pt > 0 else BODY_SIZE
            px = max(8, px)
            box_w = max(48, px * 4)
            box_h = max(32, px * 3)
            image = QImage(round(box_w * scale), round(box_h * scale),
                           QImage.Format.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(scale)
            image.fill(Qt.GlobalColor.transparent)
            with QPainter(image) as probe:
                probe.setRenderHint(QPainter.RenderHint.TextAntialiasing)
                probe.setFont(font)
                probe.setPen(QColor(255, 255, 255))
                probe.drawText(QRectF(0, 0, box_w, box_h), Qt.AlignmentFlag.AlignCenter, probe_text)
            bounds = _ink_row_bounds(image, 48)
            if bounds is not None:
                ink_mid = (bounds[0] + bounds[1] + 1) / 2.0
                shift = (ink_mid - image.height() / 2.0) / scale
        if shift is None:
            metrics = QFontMetricsF(font)
            cap = metrics.capHeight()
            if cap <= 0:  # 少数字体没有 cap height，按字号的常规比例兜底。
                cap = metrics.ascent() * .72
            shift = (metrics.ascent() - metrics.descent() - cap) / 2
        cache[key] = shift
    return shift


def _shift_for_text(font: QFont, text: str) -> float:
    """Choose the cached vertical centering probe matching text script.

    Latin UI labels always centre on the cap-height / baseline body (``"Hx"``)
    instead of descender bounds (``g/j/p/q/y``): centring on ``"Hp"`` lifts the
    whole line noticeably above the visual midline and breaks baseline alignment
    between adjacent labels with and without descenders.
    """
    if _has_wide_script(text):
        return visual_centre_shift(font)
    return _probe_centre_shift(font, "Hx", _LATIN_CAP_SHIFT)


def visual_centre_shift(font: QFont) -> float:
    """``AlignVCenter`` 居中后，文字还要上移多少才算视觉居中。

    Qt 的垂直居中居的是整行的合成行盒（主字族 + CJK 回退字族的 max ascent +
    max descent）。主字族为拉丁字体（如 ``Inter`` / ``Google Sans Code``）而实际渲染回退到
    中文字族（如 ``Resource Han Rounded CN``）时，``QFontMetricsF(font)`` 只反映
    主字族度量、与 ``QPainter.drawText(..., AlignVCenter, ...)`` 真实落笔基线偏差
    可达 1~1.5 逻辑像素，按纯度量公式甚至会算出负值把中文进一步往下推。

    这里按字体实绘一枚固定探针（``"中H"``，4× 超采样，每字体仅测一次并缓存），
    量出真实可见墨迹中线相对盒心的偏移量。**只跟字体走、不跟文本内容走**：
    同一个列表里的中英文行保持同一条基线，不会高低跳动。
    """
    return _probe_centre_shift(font, "中H", _CENTRE_SHIFT)


def draw_text_centred(painter, rect, text, flags=Qt.AlignmentFlag.AlignLeft
                      | Qt.AlignmentFlag.AlignVCenter, *, font=None, shift_text=None):
    """在 ``rect`` 里画一行**视觉居中**的文本（水平对齐由 ``flags`` 决定）。

    单行文本一律走这里，别直接 ``painter.drawText(..., AlignVCenter, ...)``：
    那样画出来会低一线。多行文本、行号、以及跟原生排版（QTextEdit）并排的
    文字不要用——那里的基线必须由原生排版说了算。
    """
    if font is not None:
        painter.setFont(font)
    painter.save()
    probe_text = text if shift_text is None else shift_text
    painter.translate(0.0, -_shift_for_text(painter.font(), probe_text))
    painter.drawText(QRectF(rect), flags, text)
    painter.restore()


_SIDEBAR_TEXT_CACHE: dict[tuple, QImage] = {}
_SIDEBAR_TEXT_CACHE_MAX = 512


def _sidebar_text_layer(font, text, bounds, dpr, rgba, flags, fade_width, *, shift_text=None):
    """Keep native hinting while drawing onto alpha, where DirectWrite uses grayscale."""
    bx, by, bw, bh = bounds
    probe_text = text if shift_text is None else str(shift_text)
    wide = _has_wide_script(probe_text)
    key = (font.key(), text, round(bx, 2), round(by, 2), round(bw, 1), round(bh, 1),
           dpr, rgba, flags, fade_width, wide)
    hit = _SIDEBAR_TEXT_CACHE.get(key)
    if hit is not None:
        return hit
    rect = QRectF(*bounds)
    layer = QImage(max(1, ceil(rect.right() * dpr)), max(1, ceil(rect.bottom() * dpr)),
                   QImage.Format.Format_ARGB32_Premultiplied)
    layer.setDevicePixelRatio(dpr)
    layer.fill(Qt.GlobalColor.transparent)
    with QPainter(layer) as painter:
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setFont(font)
        color = QColor.fromRgba(rgba)
        painter.setPen(color)
        draw_text_centred(painter, rect, text, flags, shift_text=probe_text)
        if fade_width:
            fade_left = max(rect.left(), rect.right() - fade_width)
            layer_h = layer.height() / dpr
            layer_w = layer.width() / dpr
            fade = QLinearGradient(fade_left, 0, rect.right(), 0)
            fade.setColorAt(0, QColor(0, 0, 0, 255))
            fade.setColorAt(1, QColor(0, 0, 0, 0))
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
            painter.fillRect(QRectF(fade_left, 0.0, max(0.0, rect.right() - fade_left), layer_h), fade)
            if layer_w > rect.right():
                painter.fillRect(QRectF(rect.right(), 0.0, layer_w - rect.right(), layer_h), Qt.GlobalColor.transparent)
    if len(_SIDEBAR_TEXT_CACHE) >= _SIDEBAR_TEXT_CACHE_MAX:
        # Evict oldest quarter in insertion order (O(k) without per-hit dict churn).
        evict = _SIDEBAR_TEXT_CACHE_MAX // 4
        for old_key in list(_SIDEBAR_TEXT_CACHE.keys())[:evict]:
            _SIDEBAR_TEXT_CACHE.pop(old_key, None)
    _SIDEBAR_TEXT_CACHE[key] = layer
    return layer


_sidebar_text_layer.cache_clear = _SIDEBAR_TEXT_CACHE.clear


def draw_sidebar_text(painter, rect, text, flags=Qt.AlignmentFlag.AlignLeft
                      | Qt.AlignmentFlag.AlignVCenter, *, fade_width=0, shift_text=None):
    """Avoid LCD colour fringes on opaque sidebar surfaces at their actual display DPR."""
    rect = QRectF(rect)
    if not text or rect.isEmpty():
        return
    dpr = painter.device().devicePixelRatioF()
    origin = QPointF(floor(rect.left() * dpr) / dpr, floor(rect.top() * dpr) / dpr)
    bx = rect.left() - origin.x()
    by = rect.top() - origin.y()
    bw = rect.width()
    bh = rect.height()
    font = painter.font()
    rgba = painter.pen().color().rgba()
    flags_int = int(flags)
    text_str = str(text)
    probe_text = text_str if shift_text is None else str(shift_text)
    wide = _has_wide_script(probe_text)
    key = (font.key(), text_str, round(bx, 2), round(by, 2), round(bw, 1), round(bh, 1),
           dpr, rgba, flags_int, fade_width, wide)
    layer = _SIDEBAR_TEXT_CACHE.get(key)
    if layer is None:
        layer = _sidebar_text_layer(QFont(font), text_str, (bx, by, bw, bh), dpr, rgba, flags_int, fade_width,
                                    shift_text=probe_text)
    painter.drawImage(origin, layer)


# 单枚字形的居中基线缓存：(font.key(), 字形, dpr, 盒宽, 盒高) → 逻辑基线 y。
_GLYPH_BASELINES: dict[tuple, float] = {}


def glyph_centred_baseline(font: QFont, glyph: str, dpr: float,
                           box_width: float, box_height: float) -> float:
    """返回基线 y（逻辑像素）：在 ``box_width × box_height`` 的盒里按 advance
    居中画 ``glyph`` 时，**墨迹盒**的正中落在盒心，上下留白相等。

    两件事让"按字体度量居中"不可靠，这里改用真渲染搜基线：

    - ``tightBoundingRect`` 是字形设计盒不是墨迹盒——U+2212 的设计盒下沿压在
      基线上、盒内下半截是空的（Segoe UI 17px 实测盒 5.5 高、墨迹只有 1px），
      按它居中会让「−」整体偏上；
    - 这套字栈渲染时基线向整设备像素吸附，理想基线的小数相位和探针差 0.5
      个设备像素就会让墨迹跳 1 行（150% 缩放下肉眼可见）。

    所以探针直接按按钮的尺寸与落笔位置画，理想值附近按 0.5 设备像素格试
    几个候选基线，取墨迹盒最居中的那个。按（字体, 字形, dpr, 盒）缓存。
    """
    key = (font.key(), glyph, round(dpr, 2), box_width, box_height)
    hit = _GLYPH_BASELINES.get(key)
    if hit is not None:
        return hit
    scale = dpr if dpr > 0 else 1.0
    metrics = QFontMetricsF(font)
    advance = metrics.horizontalAdvance(glyph)
    width = max(2, round(box_width * scale))
    height = max(2, round(box_height * scale))
    target = height / 2.0

    def ink_centre(baseline: float) -> float:
        """按按钮同款画法渲染一枚字形，返回**可见**墨迹盒中线（设备像素）。

        阈值 64/255 ≈ 四分之一覆盖率，和肉眼（以及验收脚本按亮度差 40
        的口径）看到的墨迹一致；把肉眼看不见的抗锯齿晕算进来会把
        「×」这类对角字形的中线带偏一行。
        """
        image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.scale(scale, scale)
        painter.setFont(font)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(QPointF(box_width / 2 - advance / 2, baseline), glyph)
        painter.end()
        bounds = _ink_row_bounds(image, 64)
        return (bounds[0] + bounds[1] + 1) / 2 if bounds is not None else target

    probe = metrics.ascent()
    ideal = probe + (target - ink_centre(probe)) / scale
    candidates = [ideal + delta / scale for delta in (-1.0, -.5, 0.0, .5, 1.0)]
    best = min(candidates, key=lambda y: (abs(ink_centre(y) - target), abs(y - ideal)))
    _GLYPH_BASELINES[key] = best
    return best

LIGHT_INK = "#1a1c1f"
# Regular (400) and Bold (700) share the same crisp dark ink on white so bold
# stands out sharply by stroke weight instead of turning washed-out gray.
LIGHT_STRONG_INK = LIGHT_INK
LIGHT_MUTED = "#707070"
LIGHT_ERROR = "#b4233b"
DARK_INK = "#e7e9ea"
DARK_STRONG_INK = DARK_INK
DARK_MUTED = "#9b9c9f"
DARK_ERROR = "#ff9a8c"

INK = LIGHT_INK
STRONG_INK = LIGHT_STRONG_INK
MUTED = LIGHT_MUTED
ERROR = LIGHT_ERROR


def set_dark(is_dark: bool) -> None:
    """主题切换时改写文本色常量。"""
    global INK, STRONG_INK, MUTED, ERROR
    INK = DARK_INK if is_dark else LIGHT_INK
    STRONG_INK = DARK_STRONG_INK if is_dark else LIGHT_STRONG_INK
    MUTED = DARK_MUTED if is_dark else LIGHT_MUTED
    ERROR = DARK_ERROR if is_dark else LIGHT_ERROR


def user_font_dir(user_dir: str | Path | None = None) -> Path:
    """用户字体目录：`~/.codepulse/fonts/`。"""
    return Path(user_dir) if user_dir is not None else Path.home() / ".codepulse" / "fonts"


_USER_FONTS_LOADED: list[str] | None = None
_BUNDLED_FONTS_LOADED: list[str] | None = None


@lru_cache(maxsize=128)
def _native_weight_style(family, weight, italic):
    styles = [(int(QFontDatabase.weight(family, style)), style)
              for style in QFontDatabase.styles(family)
              if QFontDatabase.italic(family, style) == italic]
    if not styles:
        return None
    return min(styles, key=lambda item: (abs(item[0]-weight), -item[0]))


def css_font_weight(weight: int) -> int:
    """Normalize CSS/Qt weight away from 550..699, where Noto Sans SC VF renders Thin."""
    requested = int(weight)
    return 700 if 550 <= requested < 700 else requested


def apply_font_weight(font: QFont, weight: int) -> QFont:
    """Pin a real face: Windows variable fonts can paint an inferred 600 as Thin."""
    base = font_base(font)
    font.setStyleName('')
    requested = css_font_weight(weight)
    families = font.families()
    if QGuiApplication.instance() is not None and families:
        # Noto Sans SC VF on Windows has no named 600 (SemiBold) instance and
        # renders weight 600 as Thin (100). Promote 550..699 to native Bold (700).
        if 550 <= requested < 700:
            requested = 700
        primary = families[0]
        native = _native_weight_style(primary, requested, font.italic())
        # The cached nearest face is exact whenever a native Medium exists.
        # Avoid scanning the font database for every tab and button on each paint.
        if requested == 500 and primary == LATIN_FONT_FAMILY and (not native or native[0] != 500):
            # Keep Medium instead of snapping to Semibold (which turns CJK Thin).
            font.setWeight(QFont.Weight.Medium)
            return remember_font(font, base) if base is not None else font
        if native:
            actual, name = native
            if 550 <= actual < 700:
                bold_native = _native_weight_style(primary, 700, font.italic())
                if bold_native:
                    actual, name = bold_native
            font.setWeight(QFont.Weight(actual))
            # Core families resolve by their native weight. A named style would
            # also be inherited by a child declaring a different family in QSS,
            # breaking weight or fallback resolution.
            if primary not in (BUNDLED_FAMILY, LATIN_FONT_FAMILY, CODE_FONT_FAMILY, FONT_FAMILY):
                font.setStyleName(name)
            return remember_font(font, base) if base is not None else font
    font.setWeight(QFont.Weight(requested))
    return remember_font(font, base) if base is not None else font


def configure_high_dpi():
    """Preserve native 125%/150% scale factors before creating QApplication."""
    if QGuiApplication.instance() is None:
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)


def load_bundled_fonts() -> list[str]:
    global _BUNDLED_FONTS_LOADED
    if QGuiApplication.instance() is None:
        return []
    if _BUNDLED_FONTS_LOADED is None:
        families = []
        for path in sorted((ASSETS / "fonts").glob("*.ttf")):
            font_id = QFontDatabase.addApplicationFont(str(path))
            if font_id >= 0:
                families.extend(QFontDatabase.applicationFontFamilies(font_id))
        _BUNDLED_FONTS_LOADED = list(dict.fromkeys(families))
        _native_weight_style.cache_clear()
        _CENTRE_SHIFT.clear()
        _LATIN_CAP_SHIFT.clear()
        _GLYPH_BASELINES.clear()
    return list(_BUNDLED_FONTS_LOADED)


def load_user_fonts(user_dir: str | Path | None = None) -> list[str]:
    """把用户字体目录里的 .ttf/.otf 注册进 Qt，返回加载到的字族名。

    同时加载随客户端分发的 OFL 圆体；可选的用户字体仍留在用户目录。
    必须在 QApplication 之后调用；提前调用不注册，也不缓存失败结果。

    进程内只跑一次：重复 `addApplicationFont` 会在 Qt 的字体库里堆重复条目。
    """
    global _USER_FONTS_LOADED
    if QGuiApplication.instance() is None:
        return []
    bundled = load_bundled_fonts()
    if _USER_FONTS_LOADED is not None:
        return list(dict.fromkeys([*bundled, *_USER_FONTS_LOADED]))
    directory = user_font_dir(user_dir)
    families: list[str] = []
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            if path.suffix.lower() not in {".ttf", ".otf", ".ttc"}:
                continue
            font_id = QFontDatabase.addApplicationFont(str(path))
            if font_id >= 0:
                families.extend(QFontDatabase.applicationFontFamilies(font_id))
    _USER_FONTS_LOADED = families
    _native_weight_style.cache_clear()
    return list(dict.fromkeys([*bundled, *families]))


def text_font(size=BODY_SIZE, *, mono=False, family=None, families=None, scaled=True):
    # Controls constructed outside main() must resolve the same bundled face.
    load_bundled_fonts()
    resolved_families = list(families) if families is not None else font_families(family, mono=mono)
    primary = resolved_families[0] if resolved_families else (CODE_FONT_FAMILY if mono else family or FONT_FAMILY)
    font = QFont(primary)
    font.setFamilies(resolved_families)
    font.setPixelSize(ui_px(size) if scaled else round(size))
    font.setWeight(QFont.Weight(font_weight(family, mono=mono)))
    # Request fitted glyph outlines at the actual screen DPI. Keep normal
    # antialiasing: disabling it makes small Chinese characters jagged.
    font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    # Grayscale AA avoids coloured LCD fringes on translucent wallpaper layers.
    # Render vector outlines directly at the target DPR, without a blurred copy.
    font.setStyleStrategy(TEXT_STRATEGY)
    font.setKerning(True)
    font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, CHAT_LETTER_SPACING)
    font.setFixedPitch(mono)
    return remember_font(font, size) if scaled else font


def workspace_mono_font(size=BODY_SIZE, *, scaled=True):
    """Right-panel monospace font stack for code, diff, terminal, and markdown code."""
    font = text_font(size, mono=True, families=WORKSPACE_MONO_FONT_STACK, scaled=scaled)
    # Match inline code/file preview crispness (PreferFullHinting + greyscale AA).
    font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    return font


def apply_workspace_code_font(editor, size):
    """Pin the requested editor/terminal pixels through parent QSS repolishing."""
    editor.setProperty("codepulseAbsoluteTypography", True)
    sheet = (f"QPlainTextEdit {{ font-family:{WORKSPACE_MONO_FONT_STACK_CSS};"
             f" font-size:{size}px; font-weight:400; }}")
    if editor.styleSheet() != sheet:
        editor.setStyleSheet(sheet)
    editor.setFont(workspace_mono_font(size, scaled=False))


def control_font(size=UI_SIZE, *, mono=False, scaled=True):
    """Interface font; reading text continues to use text_font and saved preferences."""
    if mono:
        return text_font(size, mono=True, scaled=scaled)
    font = text_font(size, family=UI_FONT_FAMILY, scaled=scaled)
    font.setFamilies(list(UI_FONT_STACK))
    apply_font_weight(font, 500)
    return remember_font(font, size) if scaled else font


def emphasis_font(size=BODY_SIZE, *, family=None, scaled=True):
    """Use the same family and raster settings as body text, with a native bold face."""
    font = text_font(size, family=family, scaled=scaled)
    return apply_font_weight(font, QFont.Weight.Bold)
