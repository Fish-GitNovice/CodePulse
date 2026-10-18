"""玻璃视觉的底层：全局样式表、权限图标渲染、原生亚克力与透镜绘制。"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

from PySide6.QtCore import QByteArray, QPoint, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QLabel, QWidget

from .. import desktop_theme as theme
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
QWidget { background: transparent; color: #202124; font-family: __FONT__; font-size: 14px; font-weight: 500; }
QLabel { border: none; }
QFrame#sidebar { background: transparent; border: none; }
QFrame#composer { background: transparent; border: none; }
QLabel#brand { font-size: 19px; font-weight: 650; color: #243950; }
QLabel#agentBadge, QLabel#badge { color: #47637c; background: rgba(244, 250, 255, 211); border: 1px solid rgba(255,255,255,225); border-radius: 7px; padding: 3px 7px; font-size: 12px; }
QLabel#hero { font-size: 31px; font-weight: 550; color: #17364f; letter-spacing: 4px; }
QLabel#muted { color: #626970; font-size: 14px; }
QLabel#sideHeading { color: #38454f; font-size: 14px; font-weight: 500; }
QPlainTextEdit#promptInput { font-size: 14px; color: #202124; }
QLabel#composerKicker { color: #526b82; font-size: 12px; font-weight: 600; }
QLabel#modeBadge { color: #2d5277; background: rgba(226,240,255,222); border: 1px solid rgba(145,184,224,165); border-radius: 11px; padding: 5px 10px; font-size: 12px; }
QPushButton { background: rgba(255,255,255,48); border: 1px solid rgba(255,255,255,0); border-radius: 10px; padding: 8px 13px; }
QPushButton:hover { background: rgba(255,255,255,120); border-color: rgba(255,255,255,180); }
QPushButton:pressed { background: rgba(221,227,233,140); }
QPushButton:focus { border-color: #aeb8c5; }
QPushButton#newChat { background: rgba(255,255,255,75); border-color: rgba(255,255,255,200); border-radius: 12px; }
QPushButton#projectButton { background: transparent; font-weight: 500; padding: 0; text-align: left; }
QPushButton#projectButton[projectActive="true"] { font-weight: 700; }
QPushButton#addAttachment { background: rgba(238,242,246,130); border-radius: 19px; padding: 0; font-size: 25px; }
QPushButton#attachmentRemove { background: transparent; border: none; padding: 0; font-size: 17px; }
QPushButton#send { background: rgba(117,132,150,185); border: 1px solid rgba(255,255,255,125); color: white; border-radius: 19px; font-size: 23px; padding: 0; }
QPushButton#send:hover { background: rgba(100,118,139,225); }
QPushButton#send:disabled { background: rgba(159,172,188,100); color: rgba(255,255,255,225); }
QPushButton#windowButton { border: none; border-radius: 8px; padding: 0; color: #4c5560; font-size: 18px; }
QPushButton#closeButton { border: none; border-radius: 8px; padding: 0; color: #4c5560; font-size: 20px; }
QPushButton#closeButton:hover { color: white; background: rgba(204,85,95,190); }
QPushButton#topBarTool { background: transparent; border: none; border-radius: 8px; padding: 0; }
QPushButton#topBarTool:hover { background: #eceef1; }
QPushButton#topBarPill { background: transparent; border: 1px solid #adb5bf; border-radius: 15px; padding: 0 13px; color: #23272c; font-size: 13px; font-weight: 600; }
QPushButton#topBarPill:hover { background: #f0f2f4; }
QPushButton#topBarCircle { background: transparent; border: 1px solid #adb5bf; border-radius: 15px; padding: 0; }
QPushButton#topBarCircle:hover { background: #f0f2f4; }
QPushButton#windowButton:hover { background: #eceef1; }
QPushButton#sparkBadge { background: #fbe7f0; border: none; border-radius: 15px; padding: 0 13px; color: #2568dd; font-size: 13px; font-weight: 600; }
QLabel#crumbProject { color: #1f1f1f; font-size: 14px; font-weight: 600; }
QLabel#crumbTitle { color: #333b44; font-size: 14px; }
QLabel#crumbSep { color: #b0b4b9; font-size: 12px; }
QLabel#crumbDot { color: #4b525a; font-size: 8px; }
QListWidget, QTextBrowser, QPlainTextEdit { background: transparent; border: none; selection-background-color: rgba(206,216,229,155); selection-color: #303941; outline: none; }
QListWidget#sessionList { font-size: 14px; padding: 0; }
QListWidget#sessionList::item { height: 30px; padding: 3px 5px; margin: 1px 0; border: none; border-radius: 7px; }
QListWidget#sessionList::item:hover { background: rgba(220,225,231,105); }
QListWidget#sessionList::item:selected { background: rgba(220,225,231,160); border: none; color: #202124; }
QListWidget::item { padding: 5px 10px; margin: 2px 0; border: 1px solid transparent; border-left: 3px solid transparent; border-radius: 9px; }
QListWidget::item:hover { background: rgba(248,252,255,175); }
QListWidget::item:selected { background: rgba(214,232,251,232); border: 1px solid rgba(151,187,225,180); border-left: 3px solid #438bd8; color: #173b5e; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 13px 0; }
QScrollBar::handle:vertical { background: rgba(126,143,160,95); border-radius: 3px; min-height: 25px; margin: 0 2px; }
QScrollBar::handle:vertical:hover { background: rgba(126,143,160,140); }
QScrollBar::sub-line:vertical { background: transparent; border: none; height: 13px; subcontrol-origin: margin; subcontrol-position: top; }
QScrollBar::add-line:vertical { background: transparent; border: none; height: 13px; subcontrol-origin: margin; subcontrol-position: bottom; }
QScrollBar::up-arrow:vertical { image: url("__ASSETS__/scroll-up.svg"); width: 8px; height: 6px; }
QScrollBar::down-arrow:vertical { image: url("__ASSETS__/scroll-down.svg"); width: 8px; height: 6px; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
"""
STYLE = STYLE.replace("__ASSETS__", ASSETS_DIR.as_posix())
# 字族只有一个来源（desktop_typography.FONT_STACK），别在样式表里另写一份。
STYLE = STYLE.replace("__FONT__", FONT_STACK_CSS)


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
        for attribute, value in ((20, 0), (33, 2), (38, 1), (34, 0xFFFFFFFE)):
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
    """Clip acrylic to a rounded physical-pixel region at the screen's DPI."""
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
    diameter = round(radius*widget.devicePixelRatio()*2)
    shape = (hwnd, width, height, diameter, widget.isMaximized())
    if getattr(widget, "_native_shape", None) == shape:
        return
    widget._native_shape = shape
    region = None if widget.isMaximized() else gdi.CreateRoundRectRgn(0, 0, width+1, height+1, diameter, diameter)
    if not region and not widget.isMaximized():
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


def paint_lens(painter, rect, radius, *, strength=1.0, hover=False):
    """Raised glass control with enough fill to read over a detailed image."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    area = QRectF(rect).adjusted(1, 1, -1, -1)
    radius = min(radius, area.height()/2)
    body = QLinearGradient(area.topLeft(), area.bottomLeft())
    body.setColorAt(0, theme.color(255, 255, 255, round((208 if hover else 185)*strength)))
    body.setColorAt(.3, theme.color(250, 251, 252, round((170 if hover else 148)*strength)))
    body.setColorAt(1, theme.color(239, 242, 246, round((182 if hover else 160)*strength)))
    path = QPainterPath()
    path.addRoundedRect(area, radius, radius)
    painter.fillPath(path, body)
    edge = QLinearGradient(area.topLeft(), area.bottomRight())
    edge.setColorAt(0, theme.color(255, 255, 255, 235 if hover else 215))
    edge.setColorAt(.45, theme.color(176, 200, 225, 145 if hover else 112))
    edge.setColorAt(1, theme.color(140, 171, 202, 175 if hover else 132))
    painter.setPen(QPen(edge, 1.5 if hover else 1.25))
    painter.drawPath(path)


def paint_panel_surface(widget, painter, name):
    """Paint navigation and workspace with the same window-aligned glass."""
    if name in {"sidebar", "mainGlass"} and not widget.window()._background_pixmap.isNull():
        window = widget.window()
        origin = widget.mapTo(window, QPoint(0, 0))
        clip = window._window_path().translated(-origin.x(), -origin.y())
        bounds = QPainterPath()
        bounds.addRect(QRectF(widget.rect()))
        painter.setClipPath(clip.intersected(bounds))
        painter.save()
        painter.translate(-origin.x(), -origin.y())
        window._paint_background_image(painter, soft=True)
        painter.restore()
        veil = QLinearGradient(0, -origin.y(), 0, window.height()-origin.y())
        opacity = getattr(window, "_appearance_preferences", window.preferences).glass_opacity / 40
        # Different veil strengths separate the panels without an
        # outline, keeping the wallpaper continuous at each boundary.
        alphas = {
            "sidebar": (180, 166, 175) if theme.is_dark() else (242, 236, 240),
            "mainGlass": (138, 126, 136) if theme.is_dark() else (56, 44, 52),
        }[name]
        for stop, alpha in zip((0, .5, 1), alphas):
            tint = QColor(12, 12, 32) if theme.is_dark() and name == "sidebar" else QColor(8, 17, 33) if theme.is_dark() else theme.color(250, 250, 251)
            tint.setAlpha(min(255, round(alpha*opacity)))
            veil.setColorAt(stop, tint)
        painter.fillRect(widget.rect(), veil)
        return True
    if name == "mainGlass":
        return True
    if name == "sidebar":
        # A neutral navigation surface also works without wallpaper.
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        origin = widget.mapTo(widget.window(), QPoint(0, 0))
        surface = widget.window()._window_path().translated(-origin.x(), -origin.y())
        bounds = QPainterPath()
        bounds.addRect(QRectF(widget.rect()))
        fill = QLinearGradient(0, 0, 0, widget.height())
        opacity = getattr(widget.window(), "_appearance_preferences", widget.window().preferences).glass_opacity / 40
        for stop, alpha in ((0, 242), (1, 236)):
            tint = theme.color(250, 250, 251)
            tint.setAlpha(min(255, round(alpha*opacity)))
            fill.setColorAt(stop, tint)
        painter.fillPath(surface.intersected(bounds), fill)
        return True
    return False


