"""玻璃视觉的底层：全局样式表、权限图标渲染、原生亚克力与透镜绘制。"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

from PySide6.QtCore import QByteArray, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QLabel, QWidget

from .. import desktop_theme as theme
from ..desktop_scrim import MAIN_PANEL_TINT, MAIN_PANEL_VEIL_ALPHAS
from ..desktop_typography import FONT_STACK_CSS

# 资源目录：glass 是 codepulse 的子包，assets 仍在包根。
ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"

# 权限图标位图缓存，键为 (图标名, 颜色, 尺寸, dpr)。
_ICON_CACHE: dict[tuple[str, str, int], QPixmap] = {}


def permission_icon(name: str, color: str, size: int = 18, dpr: float = 1.0) -> QPixmap:
    """把 assets 下的权限图标按指定颜色渲染成位图。

    SVG 里用 `currentColor` 占位，这里替换成实际颜色：同一枚图标未选中时是墨色、
    选中时是橙色，靠换色而不是准备两套资源。位图按 (图标, 颜色, 尺寸, dpr) 缓存。

    `dpr` 必须传绘制目标的 devicePixelRatio：位图按物理像素渲染、再标回逻辑尺寸。
    否则在 150%/200% 缩放的屏幕上，18px 的位图会被放大插值，图标看起来是糊的。
    """
    ratio = max(1.0, float(dpr))
    key = (name, color, size, ratio)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached
    source = ASSETS_DIR / f"{name}.svg"
    svg = source.read_text(encoding="utf-8").replace("currentColor", color)
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pixmap = QPixmap(round(size * ratio), round(size * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # 必须显式给目标矩形：只传 painter 时 QSvgRenderer 对 dpr>1 的目标会算错
        # 视口，把 24x24 的 viewBox 放大画出界，只剩一段弧。
        renderer.render(painter, QRectF(0, 0, size, size))
    _ICON_CACHE[key] = pixmap
    return pixmap

STYLE = """
QWidget { background: transparent; color: @ink; font-family: __UI_FONT__; font-size:15px; font-weight: 500; }
QLabel { border: none; background: transparent; }
QFrame#appRail { background: transparent; border-top: 1px solid @border; }
QPushButton#railBrand {
    background: @accent; color: @accent_ink; border: none; border-radius: 7px;
    font-size:11px; font-weight: 700; letter-spacing: .5px;
}
QPushButton#railBrand:hover { background: @accent_strong; }
QFrame#sidebar { background: transparent; border: none; }
QFrame#composer { background: transparent; border: none; }
QPushButton#shellDestination { border:0; border-radius:4px; color:@muted; padding:6px 16px; font-size:14px; }
QPushButton#shellDestination:checked { background:@selected; color:@ink; }
QPushButton#shellDestination:focus { background:@hover; }
QWidget#conversationHeader { border:0; }
QPushButton#aetherPrimary { background:@accent; color:@accent_ink; border:0; border-radius:9px; padding:9px 16px; }
QPushButton#aetherPrimary:hover { background:@accent_strong; }
QLabel#brand {
    font-size:20px; font-weight: 700; color: @ink; letter-spacing: 0.1px;
}
/* 空会话的问候语：压在输入卡上方，居中显示。
   负字距收掉 CJK 自带的左右边距（26px 下每字约 2px 空隙），只收半像素。
   字重用 Medium(500)：字族只有 Regular/DemiLight/Medium/Bold/Black 五档，
   600 会被 Qt 归到 Bold，26px 下明显偏重。 */
QLabel#hero { color: @ink; font-size:26px; font-weight: 500; letter-spacing: -0.5px; }
QLabel#sidebarTitle { color: @ink_soft; font-size:13px; font-weight: 700; }
QLabel#badge {
    color: @muted; background: @sheet_alt; border: 1px solid @border;
    border-radius: 5px; padding: 3px 8px; font-size:13px;
}
QLabel#muted { color: @muted; font-size:14px; }
QLabel#sideHeading {
    color: @muted; font-size:12px; font-weight: 500; letter-spacing: 0.3px;
}
QPlainTextEdit#promptInput { font-size:15px; color: #202124; }
QLabel#composerKicker { color: @faint; font-size:12px; font-weight: 700; }
QLabel#navigationEmpty { color: @muted; font-size:13px; padding: 24px 6px; }
QLabel#modeBadge {
    color: @accent; background: @accent_soft; border: 1px solid transparent;
    border-radius: 4px; padding: 4px 8px; font-size:12px; font-weight: 700;
    font-family: 'Cascadia Mono', 'Consolas'; letter-spacing: .5px;
}
QPushButton { background: transparent; border: 1px solid transparent; border-radius: 8px; padding: 6px 10px; color: @ink; }
QPushButton:hover { background: @hover; }
QPushButton:pressed { background: @selected; }
QPushButton:focus { background: @hover; }
QPushButton#newChat { background: @ink; color: @canvas; border: none; border-radius: 8px; }
QPushButton#projectButton { background: transparent; font-weight: 500; padding: 0; text-align: left; }
QPushButton#projectButton[projectActive="true"] { font-weight: 700; }
QPushButton#addAttachment { background: @field; border-radius: 17px; padding: 0; font-size: 25px; }
QPushButton#attachmentRemove { background: transparent; border: none; padding: 0; font-size: 17px; }
QPushButton#send { background: @accent; border: 1px solid @accent; color: #ffffff; border-radius: 17px; font-size: 23px; padding: 0; }
QPushButton#send:hover { background: @accent_strong; }
QPushButton#send:disabled { background: @border; border-color: @border; color: rgba(255,255,255,220); }
QPushButton#windowButton { border: none; border-radius: 0; padding: 0; color: @muted; font-size: 17px; }
QPushButton#closeButton { border: none; border-radius: 0; padding: 0; color: @muted; font-size:20px; }
QPushButton#closeButton:hover { color: white; background: @danger; }
QPushButton#topBarTool { background: transparent; border: none; border-radius: 6px; padding: 0; color: @muted; }
QPushButton#topBarTool:hover { background: @hover; color: @ink; }
QPushButton#topBarPill { background: transparent; border: 1px solid @border_strong; border-radius: 14px; padding: 0 13px; color: @ink; font-size:13px; font-weight: 700; }
QPushButton#topBarPill:hover { background: @hover; }
QPushButton#topBarCircle { background: transparent; border: 1px solid @border_strong; border-radius: 14px; padding: 0; }
QPushButton#topBarCircle:hover { background: @hover; }
QPushButton#windowButton:hover { background: @window_hover; color: @ink; }
QPushButton#sparkBadge { background: @accent_soft; border: none; border-radius: 14px; padding: 0 13px; color: @accent; font-size:13px; font-weight: 700; }
QLabel#crumbProject { color: @ink; font-size:15px; font-weight: 700; }
QLabel#crumbTitle { color: @ink; font-size:16px; font-weight:500; }
QLabel#crumbSep { color: @faint; font-size:12px; }
QLabel#crumbDot { color: @muted; font-size: 8px; }
QListWidget, QTextBrowser, QPlainTextEdit {
    background: transparent; border: none; selection-background-color: @selected;
    selection-color: @ink; outline: none;
}
QListWidget#sessionList { font-size:15px; padding: 0; }
QListWidget#sessionList::item { height: 30px; padding: 3px 5px; margin: 1px 0; border: none; border-radius: 6px; }
QListWidget#sessionList::item:hover { background: @hover; }
QListWidget#sessionList::item:selected { background: @selected; border: none; color: @ink; }
QListWidget::item { padding: 5px 10px; margin: 2px 0; border: 1px solid transparent; border-radius: 6px; }
QListWidget::item:hover { background: @hover; }
QListWidget::item:selected { background: @selected; border: 1px solid transparent; color: @ink; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 8px 0; }
QScrollBar::handle:vertical { background: @border_strong; border-radius: 2px; min-height: 28px; margin: 0 3px; }
QScrollBar::handle:vertical:hover { background: @muted; }
QScrollBar::sub-line:vertical { background: transparent; border: none; height: 0; }
QScrollBar::add-line:vertical { background: transparent; border: none; height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
"""
STYLE = STYLE.replace("__ASSETS__", ASSETS_DIR.as_posix())
# 字族只有一个来源；界面字体走 desktop_ui 的 UI 栈。
from ..desktop_ui import font_css as _ui_font_css  # noqa: E402

STYLE = STYLE.replace("__FONT__", FONT_STACK_CSS).replace("__UI_FONT__", _ui_font_css())


def acrylic_tint() -> int:
    """亚克力 tint 的打包值，跟着主题走。

    字节序是 `0xAABBGGRR`（RGBA 反着排），不能直接拼——拼错了就是红蓝互换，
    在几乎全透明时看不出来，一旦深色档把 alpha 提上去就会显形。
    浅色档是几乎透明的暖白，深色档换成压暗的冷黑；写死浅色档的话，深色界面
    背后会透出一片发亮的壁纸，整个"深色"就白做了。
    """
    tint = theme.color(242, 243, 245, 16)
    return ((tint.alpha() << 24) | (tint.blue() << 16) | (tint.green() << 8) | tint.red()) & 0xFFFFFFFF


def apply_acrylic(widget: QWidget) -> bool:
    """Apply blur to the native window; alpha is confined to background painting."""
    if sys.platform != "win32":
        return False
    class Accent(ctypes.Structure):
        _fields_ = [("state", ctypes.c_int), ("flags", ctypes.c_int),
                    ("tint", ctypes.c_uint), ("animation", ctypes.c_int)]
    class Composition(ctypes.Structure):
        _fields_ = [("attribute", ctypes.c_int), ("data", ctypes.c_void_p), ("size", ctypes.c_size_t)]
    class Margins(ctypes.Structure):
        _fields_ = [(name, ctypes.c_int) for name in ("left", "right", "top", "bottom")]
    try:
        hwnd = int(widget.winId())
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm.DwmExtendFrameIntoClientArea.argtypes = [wintypes.HWND, ctypes.POINTER(Margins)]
        corner = 1 if widget.isMaximized() or widget.isFullScreen() else 2
        for attribute, value in ((20, 0), (33, corner), (38, 1), (34, 0xFFFFFFFE)):
            setting = ctypes.c_uint(value)
            dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(setting), 4)
        dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(Margins(-1, -1, -1, -1)))
        # A very light acrylic tint keeps the wallpaper visible on Windows 11.
        accent = Accent(4, 0, acrylic_tint(), 0)
        data = Composition(19, ctypes.cast(ctypes.byref(accent), ctypes.c_void_p), ctypes.sizeof(accent))
        native = ctypes.windll.user32.SetWindowCompositionAttribute
        native.argtypes = [wintypes.HWND, ctypes.POINTER(Composition)]
        native.restype = wintypes.BOOL
        return bool(native(hwnd, ctypes.byref(data)))
    except (AttributeError, OSError):
        return False


def clip_native_glass(widget, radius):
    """Use rounded normal windows and rectangular maximized/fullscreen windows."""
    if sys.platform != "win32":
        widget.clearMask()
        return
    native, gdi = ctypes.windll.user32, ctypes.windll.gdi32
    native.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    native.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
    gdi.CreateRoundRectRgn.argtypes = [ctypes.c_int]*6
    gdi.CreateRoundRectRgn.restype = wintypes.HRGN
    gdi.DeleteObject.argtypes = [wintypes.HANDLE]
    hwnd = int(widget.winId())
    bounds = wintypes.RECT()
    if not native.GetWindowRect(hwnd, ctypes.byref(bounds)):
        return
    width, height = bounds.right-bounds.left, bounds.bottom-bounds.top
    rounded = radius > 0 and not (widget.isMaximized() or widget.isFullScreen())
    diameter = round(radius*widget.devicePixelRatio()*2) if rounded else 0
    shape = (hwnd, width, height, diameter, rounded)
    if getattr(widget, "_native_shape", None) == shape:
        return
    widget._native_shape = shape
    try:
        # Removing a GDI region alone can leave Windows 11's DWM rounding active.
        # DWMWA_WINDOW_CORNER_PREFERENCE: DONOTROUND=1, ROUND=2.
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        corner = ctypes.c_uint(2 if rounded else 1)
        dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
    except (AttributeError, OSError):
        pass  # Older Windows still receives the correct GDI window region.
    region = gdi.CreateRoundRectRgn(0, 0, width+1, height+1, diameter, diameter) if rounded else None
    if not region and rounded:
        widget._native_shape = None
        return
    if not native.SetWindowRgn(hwnd, region, True):
        if region:
            gdi.DeleteObject(region)
        widget._native_shape = None


def label(text: str, name="", *, font_size=None) -> QLabel:
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        item.setObjectName(name)
    if font_size:
        item.setStyleSheet(f"font-size: {font_size}px;")
    return item


class OutlineLabel(QLabel):
    """展示级大字号文本：按字形轮廓填充，绕开 ClearType 的次像素彩边。

    Windows 的 DirectWrite 对 `drawText` 一律走次像素（ClearType）渲染，笔画
    边缘是 R/G/B 三段分开着色的——26px 的中文一眼就是蓝橙描边，像没对上焦。
    Qt 6.12 里 `QFont.NoSubpixelAntialias` 对它不生效：同一段文字用「无策略 /
    仅 NoSubpixelAntialias / 项目的 TEXT_STRATEGY」各渲一遍，带彩边的墨迹像素
    都是 70%，只有 `NoAntialias` 会变（变全锯齿）。所以靠字体策略救不回来。

    轮廓填充走普通灰阶抗锯齿，代价是没有 hinting（不做整像素对齐），所以只给
    20px 以上的展示文本用；正文继续交给 QLabel 自己的排版，那里 hinting 比
    灰阶抗锯齿更重要。

    样式照旧走样式表（`font-size` / `font-weight` / `letter-spacing` / `color`）：
    字号字距字重进 `self.font()`，颜色进 palette，本类只负责画。两条约定：

    - **字距**：`QPainterPath.addText` 不吃 `QFont` 的 letter-spacing（整串画下来
      间距照旧），所以设了字距就按 `QFontMetricsF.horizontalAdvance` 逐字排。
    - **加粗**：字族最粗只有 Bold(700)，`font-weight: 800/900` 在路径填充下没有
      合成粗体可用，这里按请求字重给轮廓补一圈同色描边，越粗描得越多。
    """

    # 700 以上每高一档补多少（按字号的比例）：800 → 0.019em，900 → 0.031em。
    _STROKE_EM = {800: .019, 900: .031}

    def _text_path(self, font, text):
        spacing = font.letterSpacing()
        plain = spacing == 0 or (
            font.letterSpacingType() == QFont.SpacingType.PercentageSpacing and spacing == 100)
        path = QPainterPath()
        if plain:
            path.addText(QPointF(0, 0), font, text)
            return path
        # metrics 里的 advance 已经含字距，直接拿来做步进即可。
        metrics = QFontMetricsF(font)
        x = 0.0
        for char in text:
            path.addText(QPointF(x, 0), font, char)
            x += metrics.horizontalAdvance(char)
        return path

    def _stroke_width(self, font):
        weight = font.weight()
        ratio = self._STROKE_EM.get(800 if weight < 900 else 900, 0.0)
        if not ratio:
            return 0.0
        em = font.pixelSize() if font.pixelSize() > 0 else QFontMetricsF(font).height()
        return em * ratio

    def paintEvent(self, event):
        text = self.text()
        if not text:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        font = self.font()
        path = self._text_path(font, text)
        stroke = self._stroke_width(font)
        # 描边向外扩，居中时要把它算进墨迹宽度，否则加粗后整体会偏左。
        ink = path.boundingRect().adjusted(-stroke / 2, 0, stroke / 2, 0)
        metrics = QFontMetricsF(font)
        # 横向按字形实际宽度对齐（含左 bearing），纵向按 ascent/descent 居中，
        # 与 QLabel 自己排版时的视觉重心一致。
        align = self.alignment()
        if align & Qt.AlignmentFlag.AlignRight:
            x = self.width() - ink.width() - ink.left()
        elif align & Qt.AlignmentFlag.AlignHCenter:
            x = (self.width() - ink.width()) / 2 - ink.left()
        else:
            x = -ink.left()
        baseline = (self.height() - (metrics.ascent() + metrics.descent())) / 2 + metrics.ascent()
        painter.translate(x, baseline)
        color = self.palette().color(self.foregroundRole())
        painter.fillPath(path, color)
        if stroke:
            pen = QPen(color)
            pen.setWidthF(stroke)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.strokePath(path, pen)


def paint_lens(painter, rect, radius, *, strength=1.0, hover=False):
    """A quiet paper control: flat fill + hairline, no gradient or highlight.

    旧版的名字叫"透镜"，因为它是半透明玻璃。新语言不再用玻璃：控件就是一
    小块纸，hover 只把纸色抬一档。保留函数名与参数，调用点不需要改。
    """
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    area = QRectF(rect).adjusted(.6, .6, -.6, -.6)
    radius = min(radius, area.height() / 2)
    path = QPainterPath()
    path.addRoundedRect(area, radius, radius)
    fill = QColor(theme.token("sheet_alt" if hover else "sheet"))
    fill.setAlpha(255 if hover else round(245 * min(1.2, max(.55, strength))))
    painter.fillPath(path, fill)
    edge = QColor(theme.token("border_strong" if hover else "border"))
    edge.setAlpha(230 if hover else 190)
    painter.setPen(theme.outline_pen(edge))
    painter.drawPath(path)


def paint_panel_surface(widget, painter, name):
    """Paint navigation and canvas as two sheets of the same paper system.

    有壁纸时，壁纸仍然属于窗口的一部分，只是被一层厚得多的纸纱压住：导航与
    阅读区各自有一层 tint，默认不透明度下仍能看见壁纸的色块与纹理，但不参与
    正文的对比度。用户把「玻璃层不透明度」调低时，这层纸纱会变薄——设置项
    仍然真实生效，只是基准从"几乎透明"改成了"可读优先"。
    """
    if name not in {"sidebar", "mainGlass"}:
        return False
    window = widget.window()
    origin = widget.mapTo(window, QPoint(0, 0))
    clip = window._window_path().translated(-origin.x(), -origin.y())
    bounds = QPainterPath()
    bounds.addRect(QRectF(widget.rect()))
    surface = clip.intersected(bounds)
    # Match the window's solid screen edges; antialiasing a fractional physical
    # bottom edge would blend this panel with the desktop underneath it.
    painter.setRenderHint(QPainter.RenderHint.Antialiasing,
                          not (window.isMaximized() or window.isFullScreen()))

    has_wallpaper = False
    try:
        has_wallpaper = not window._background_pixmap.isNull()
    except (AttributeError, RuntimeError):
        has_wallpaper = False
    fill = QColor(theme.token("sidebar" if name == "sidebar" else "canvas"))
    if has_wallpaper:
        painter.save()
        painter.setClipPath(surface)
        painter.translate(-origin.x(), -origin.y())
        window._paint_background_image(painter, soft=True)
        painter.restore()
        preferences = getattr(window, "_appearance_preferences", None) or getattr(window, "preferences", None)
        try:
            glass = float(getattr(preferences, "glass_opacity", 40))
        except (TypeError, ValueError):
            glass = 40.0
        # 40% 是设计基准；更低时纸纱变薄，更高时最多再厚一点。
        density = .70 + .30 * min(1.0, max(0.0, glass) / 40)
        if glass > 40:
            density += min(.10, (glass - 40) / 40 * .10)
        # 导航更实（它是索引），阅读区更薄（壁纸是工作环境的一部分）。
        # 阅读栏另有 `desktop_scrim` 按实际亮度补纱，薄一点不会牺牲可读性。
        base_alpha = (238 if name == "sidebar" else 190) if not theme.is_dark() else (
            246 if name == "sidebar" else 208)
        fill = QColor(theme.token("sidebar_veil" if name == "sidebar" else "canvas_veil"))
        fill.setAlpha(min(255, round(base_alpha * density)))
    painter.setClipPath(surface)
    painter.fillRect(widget.rect(), fill)
    painter.setClipping(False)
    if name == "sidebar":
        # 发丝分隔线取代原来的玻璃高光边界。
        pen = theme.border_pen()
        painter.setPen(pen)
        x = widget.width() - .5
        painter.drawLine(QPointF(x, 18), QPointF(x, widget.height() - 18))
    return True


