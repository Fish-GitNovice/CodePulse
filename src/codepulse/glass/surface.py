"""玻璃视觉的底层：全局样式表、权限图标渲染、原生亚克力与透镜绘制。"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap

from ..desktop.theme.svg_icon import render_svg
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import FONT_STACK_CSS, WORKSPACE_MONO_FONT_STACK_CSS, draw_text_centred

# 资源目录：glass 是 codepulse 的子包，assets 仍在包根。
ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"

# 原生区域的圆角只取绘制半径的六成。区域是 1 位掩码，按像素中心取舍，比画出来
# 的曲线「更圆」时就会把抗锯齿那圈渐隐边整列切掉，放大看是台阶（用户截图报过）。
# 取六成它就永远落在曲线外面：外形由窗口自己画，区域只负责让圆角外的点击漏出去、
# 让 DWM 阴影跟着形状走。详见 `clip_native_glass`。
REGION_CORNER_SCALE = 0.6
_EFFECTS_LIGHT_HEADER_VEIL = (232, 240, 250, 100)


@lru_cache(maxsize=256)
def _read_svg_asset(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def permission_icon(name: str, color: str, size: int = 18, dpr: float = 1.0) -> QPixmap:
    """把 assets 下的权限图标按指定颜色渲染成位图。

    SVG 里用 `currentColor` 占位，这里替换成实际颜色：同一枚图标未选中时是墨色、
    选中时是橙色，靠换色而不是准备两套资源。栅格与缓存在 desktop.theme.svg_icon 统一。

    `dpr` 必须传绘制目标的 devicePixelRatio：位图按物理像素渲染、再标回逻辑尺寸。
    否则在 150%/200% 缩放的屏幕上，18px 的位图会被放大插值，图标看起来是糊的。
    """
    source = ASSETS_DIR / f"{name}.svg"
    svg = _read_svg_asset(source).replace("currentColor", color)
    return render_svg(svg, dpr=dpr, width=size, height=size)

STYLE = """
QWidget { background: transparent; color: @ink; font-family: __UI_FONT__; font-size:15px; font-weight: 500; }
/* 文本选区走 `text_selection`：实心蓝 + 白字（浏览器式，2026-11-30 参考图）；
   列表行、下拉项这些"面上的选中态"仍是 `selected`——它们靠面积和字色读，
   两档不能混用。 */
QLineEdit, QTextEdit, QPlainTextEdit {
    selection-background-color: @text_selection; selection-color: @text_selection_ink;
}
QAbstractItemView, QComboBox {
    selection-background-color: @selected; selection-color: @ink;
}
QLabel { border: none; background: transparent; }
QFrame#appRail { background: transparent; border-top: 1px solid @border; }
QPushButton#railBrand {
    background: @accent; color: @accent_ink; border: none; border-radius: 7px;
    font-size:11px; font-weight: 700; letter-spacing: .5px;
}
QPushButton#railBrand:hover { background: @accent_strong; }
QFrame#sidebar { background: transparent; border: none; }
QFrame#composer { background: transparent; border: none; }
QPushButton#shellDestination { border:0; border-radius:14px; color:@muted; padding:0; font-size:14px; }
QPushButton#shellDestination:hover { background:@hover; color:@ink; }
QPushButton#shellDestination:checked { background:@selected; color:@ink; }
QPushButton#shellDestination:focus { background:@hover; }
QWidget#conversationHeader { border:0; }
QPushButton#aetherPrimary { background:@accent; color:@accent_ink; border:0; border-radius:9px; padding:8px 16px 10px 16px; }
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
    border-radius: 5px; padding: 2px 8px 4px 8px; font-size:13px;
}
QLabel#muted { color: @muted; font-size:14px; }
QLabel#sideHeading {
    color: @muted; font-size:12px; font-weight: 500; letter-spacing: 0.3px;
}
QPlainTextEdit#promptInput { font-size:15px; color: @ink; }
QLabel#composerKicker { color: @faint; font-size:12px; font-weight: 700; }
QLabel#navigationEmpty { color: @muted; font-size:13px; padding: 24px 6px; }
QLabel#modeBadge {
    color: @accent; background: @accent_soft; border: 1px solid transparent;
    border-radius: 4px; padding: 4px 8px; font-size:12px; font-weight: 700;
    font-family: __MONO_FONT__; letter-spacing: .5px;
}
QPushButton { background: transparent; border: 1px solid transparent; border-radius: 8px; padding: 6px 10px; color: @ink; }
QPushButton:hover { background: @hover; }
QPushButton:pressed { background: @selected; }
QPushButton:focus { background: @hover; }
QPushButton#newChat { background: @ink; color: @canvas; border: none; border-radius: 8px; }
QPushButton#projectButton { background: transparent; font-weight: 500; padding: 0; text-align: left; }
QPushButton#projectButton[projectActive="true"] { font-weight: 700; }
QPushButton#addAttachment { background: @field; border-radius: 14px; padding: 0; font-size: 21px; }
QPushButton#attachmentRemove { background: transparent; border: none; padding: 0; font-size: 17px; }
QPushButton#send { background: @accent; border: 1px solid @accent; color: #ffffff; border-radius: 14px; font-size: 19px; padding: 0; }
QPushButton#send:hover { background: @accent_strong; }
QPushButton#send:disabled { background: @border; border-color: @border; color: rgba(255,255,255,220); }
QPushButton#windowButton { border: none; border-radius: 0; padding: 0; color: @muted; font-size: 17px; }
QPushButton#closeButton { border: none; border-radius: 0; padding: 0; color: @muted; font-size:20px; }
/* 关闭钮的悬停红块由 `CaptionButton.paintEvent` 自己画：它要贴着窗口**圆角**
   收边，QSS 的方角平铺会一直铺到窗口最外一格，圆角处就只能再压一条描边。*/
QPushButton#closeButton:hover { color: white; background: transparent; }
QPushButton#topBarTool { background: transparent; border: none; border-radius: 6px; padding: 0; color: @muted; }
QPushButton#topBarTool:hover { background: @hover; color: @ink; }
QPushButton#topBarPill { background: transparent; border: 1px solid @border_strong; border-radius: 14px; padding: 0 13px 2px 13px; color: @ink; font-size:13px; font-weight: 700; }
QPushButton#topBarPill:hover { background: @hover; }
QPushButton#topBarCircle { background: transparent; border: 1px solid @border_strong; border-radius: 14px; padding: 0; }
QPushButton#topBarCircle:hover { background: @hover; }
QPushButton#windowButton:hover { background: @window_hover; color: @ink; }
QPushButton#sparkBadge { background: @accent_soft; border: none; border-radius: 14px; padding: 0 13px 2px 13px; color: @accent; font-size:13px; font-weight: 700; }
QLabel#crumbProject { color: @ink; font-size:15px; font-weight: 700; }
QLabel#crumbTitle { color: @ink; font-size:13px; font-weight: 500; }
QLabel#crumbSep { color: @faint; font-size:12px; }
QLabel#crumbDot { color: @muted; font-size: 8px; }
/* 正文/只读流是"读的文字"：选区走蓝底白字；列表是"面上的一行"：走中性灰。 */
QTextBrowser, QPlainTextEdit {
    background: transparent; border: none; selection-background-color: @text_selection;
    selection-color: @text_selection_ink; outline: none;
}
QListWidget {
    background: transparent; border: none; selection-background-color: @selected;
    selection-color: @ink; outline: none;
}
QListWidget#sessionList { font-size:15px; padding: 0; }
QListWidget#sessionList::item { height: 30px; padding: 3px 5px; margin: 1px 0; border: none; border-radius: 6px; }
/* 会话行：悬停/选中都是会话行那层中性灰（@selected 带蓝，用户会看成"淡蓝"）。 */
QListWidget#sessionList::item:hover { background: @session_selected; }
QListWidget#sessionList::item:selected { background: @session_selected; border: none; color: @ink; }
QListWidget::item { padding: 5px 10px; margin: 2px 0; border: 1px solid transparent; border-radius: 6px; }
QListWidget::item:hover { background: @hover; }
QListWidget::item:selected { background: @selected; border: 1px solid transparent; color: @ink; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 8px 0; padding: 0; border: none; }
QScrollBar::handle:vertical { background: @border_strong; border-radius: 2px; min-height: 28px; margin: 0 3px; border: none; }
QScrollBar::handle:vertical:hover { background: @muted; }
QScrollBar::sub-line:vertical { background: transparent; border: none; height: 0; }
QScrollBar::add-line:vertical { background: transparent; border: none; height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 0 8px; padding: 0; border: none; }
QScrollBar::handle:horizontal { background: @border_strong; border-radius: 2px; min-width: 28px; margin: 3px 0; border: none; }
QScrollBar::handle:horizontal:hover { background: @muted; }
QScrollBar::sub-line:horizontal { background: transparent; border: none; width: 0; }
QScrollBar::add-line:horizontal { background: transparent; border: none; width: 0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }
QAbstractScrollArea::corner { background: transparent; }
/* 输入框滚动条略加粗加大，便于拖选与点击；不改动全局其它滚动条。 */
QPlainTextEdit#promptInput QScrollBar:vertical { width: 12px; margin: 6px 0; }
QPlainTextEdit#promptInput QScrollBar::handle:vertical { border-radius: 3px; min-height: 36px; margin: 0 3px; }
"""
STYLE = STYLE.replace("__ASSETS__", ASSETS_DIR.as_posix())
# 字族只有一个来源；界面字体走 desktop_ui 的 UI 栈。
from codepulse.desktop.theme.desktop_ui import font_css as _ui_font_css  # noqa: E402

STYLE = (
    STYLE.replace("__FONT__", FONT_STACK_CSS)
    .replace("__UI_FONT__", _ui_font_css())
    .replace("__MONO_FONT__", WORKSPACE_MONO_FONT_STACK_CSS)
)


def acrylic_tint() -> int:
    """亚克力 tint 的打包值，跟着主题走。

    字节序是 `0xAABBGGRR`（RGBA 反着排），不能直接拼——拼错了就是红蓝互换，
    在几乎全透明时看不出来，一旦深色档把 alpha 提上去就会显形。
    浅色档是几乎透明的暖白，深色档换成压暗的冷黑；写死浅色档的话，深色界面
    背后会透出一片发亮的壁纸，整个"深色"就白做了。
    """
    tint = theme.color(242, 243, 245, 16)
    return ((tint.alpha() << 24) | (tint.blue() << 16) | (tint.green() << 8) | tint.red()) & 0xFFFFFFFF


def apply_acrylic(widget: QWidget, *, blur: bool = True) -> bool:
    """Apply blur to the native window; alpha is confined to background painting.

    `blur=False` 只做窗口层的设置（暗色模式、去掉系统描边、把边框延伸进客户区），
    不申请亚克力背景。**主窗口必须用它**：亚克力是整块矩形铺上去的模糊，
    不认逐像素 alpha，圆角外面那一小块透明区会被它糊上一片桌面残影——四个角
    看起来就是"脏了一块"。而主窗口的纸面本来就是不透明的，模糊从来只在这条
    缝里露头，一点好处没有。
    """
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
        # 圆角偏好**不在这里**决定：那是 `clip_native_glass` 的事。以前这里写过
        # ROUND，主题一换（`apply_theme` 会重调本函数）就把 16px 的角按系统的
        # 8px 重切一遍，四个角立刻变小变硬——正是「圆角没做到位」的一半来源。
        for attribute, value in ((20, 0), (38, 1), (34, 0xFFFFFFFE)):
            setting = ctypes.c_uint(value)
            dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(setting), 4)
        dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(Margins(-1, -1, -1, -1)))
        # ACCENT_ENABLE_ACRYLICBLURBEHIND=4，ACCENT_DISABLED=0。
        accent = Accent(4 if blur else 0, 0, acrylic_tint(), 0)
        data = Composition(19, ctypes.cast(ctypes.byref(accent), ctypes.c_void_p), ctypes.sizeof(accent))
        native = ctypes.windll.user32.SetWindowCompositionAttribute
        native.argtypes = [wintypes.HWND, ctypes.POINTER(Composition)]
        native.restype = wintypes.BOOL
        return bool(native(hwnd, ctypes.byref(data))) and blur
    except (AttributeError, OSError):
        return False


def clip_native_glass(widget, radius, *, native_border=True, region=True):
    """Give a window rounded corners; square them off when maximized/fullscreen.

    圆角只有一种画法：窗口自己用 `QPainterPath` 画（抗锯齿），系统那边一律
    设 `DWMWA_WINDOW_CORNER_PREFERENCE = DONOTROUND`。让 Windows 自己圆角是
    错的——它按自己的 8px 半径切，比这里的 16px 小一圈，四个角看着就是「没
    圆到位」；而用 GDI 区域切（1 位掩码、按像素中心取舍）会把抗锯齿边整列
    切掉，放大看是楼梯。

    `region` 只决定要不要顺手设一个**比画出来的曲线更钝**的点击区域（半径取
    `REGION_CORNER_SCALE`）：它永远落在曲线外侧，不参与外形，只让圆角外的
    点击漏出去、让 DWM 阴影跟着形状走。主窗口不要（区域会让 DWM 阴影按区域
    算，反而不跟曲线），对话框要（顺带拿到按形状命中的点击区）。

    圆角半径按 Qt 的几何 × devicePixelRatio 换算成物理像素，不用
    `GetWindowRect`：后者在缩放时常常还是上一帧的尺寸，圆角会落在可见区域
    之外，四个角看起来就成了直角。
    """
    if sys.platform != "win32":
        widget.clearMask()
        return
    native, gdi = ctypes.windll.user32, ctypes.windll.gdi32
    native.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    native.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    native.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
    gdi.CreateRoundRectRgn.argtypes = [ctypes.c_int]*6
    gdi.CreateRoundRectRgn.restype = wintypes.HRGN
    gdi.DeleteObject.argtypes = [wintypes.HANDLE]
    hwnd = int(widget.winId())
    ratio = widget.devicePixelRatio()
    width = max(1, round(widget.width()*ratio))
    height = max(1, round(widget.height()*ratio))
    # 客户区在窗口坐标里的原点：无边框窗口是 (0,0)，万一将来加回原生边框，
    # 圆角也不会被推到可见区域外面去。
    bounds = wintypes.RECT()
    origin = wintypes.POINT(0, 0)
    left = top = 0
    if native.GetWindowRect(hwnd, ctypes.byref(bounds)) and native.ClientToScreen(hwnd, ctypes.byref(origin)):
        left, top = origin.x-bounds.left, origin.y-bounds.top
    rounded = radius > 0 and not (widget.isMaximized() or widget.isFullScreen())
    # 区域的角比画出来的钝，见上面的说明。
    diameter = round(radius*ratio*2*REGION_CORNER_SCALE) if rounded else 0
    shape = (hwnd, width, height, left, top, diameter, rounded, native_border, region)
    if getattr(widget, "_native_shape", None) == shape:
        return
    widget._native_shape = shape
    try:
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        # 自己画圆角，就不要系统再切一刀：ROUND 会按系统半径（8px）重切，
        # 比这里的 16px 小一圈，四个角立刻变小变硬。
        corner = ctypes.c_uint(1)
        dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
        if not native_border:
            # DWMWA_BORDER_COLOR / DWMWA_COLOR_NONE: custom-painted dialogs
            # must not acquire a second, smaller Windows outline.
            color = ctypes.c_uint(0xfffffffe)
            dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(color), ctypes.sizeof(color))
    except (AttributeError, OSError):
        pass  # 老系统没有这些 DWM 属性：外形仍由窗口自绘，只是少了系统那层处理。
    native_region = (gdi.CreateRoundRectRgn(left, top, left+width+1, top+height+1, diameter, diameter)
                     if rounded and region else None)
    if not native_region:
        # 清掉以前设过的区域（否则旧的圆角会一直粘在窗口上）。
        native.SetWindowRgn(hwnd, None, True)
        return
    if not native.SetWindowRgn(hwnd, native_region, True):
        gdi.DeleteObject(native_region)
        widget._native_shape = None


def label(text: str, name="", *, font_size=None) -> QLabel:
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        item.setObjectName(name)
    if font_size:
        item.setStyleSheet(f"font-size: {font_size}px;")
    return item


class CenteredLabel(QLabel):
    """单行视觉居中文本标签：消除 Qt 默认按 ascent+descent 居中带来的中文下偏 1px 错位，可选支持拖拽划选复制。"""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self._selectable = False
        self._copy_source = ""
        self._sel_anchor = -1
        self._sel_cursor = -1
        self._dragging = False

    def set_selectable(self, enabled: bool) -> None:
        flag = bool(enabled)
        if self._selectable == flag:
            return
        self._selectable = flag
        self.setCursor(Qt.CursorShape.IBeamCursor if flag else Qt.CursorShape.ArrowCursor)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus if flag else Qt.FocusPolicy.NoFocus)
        if not flag:
            self.clear_selection()

    def set_copy_source(self, text: str) -> None:
        self._copy_source = str(text or "")

    def setText(self, text: str) -> None:
        if text != self.text():
            self._sel_anchor = -1
            self._sel_cursor = -1
        super().setText(text)

    def clear_selection(self) -> None:
        if self._sel_anchor != -1 or self._sel_cursor != -1:
            self._sel_anchor = -1
            self._sel_cursor = -1
            self._dragging = False
            self.update()

    def selected_range(self) -> tuple[int, int]:
        n = len(self.text())
        if not self._selectable or self._sel_anchor < 0 or self._sel_cursor < 0 or n == 0:
            return 0, 0
        start = max(0, min(n, min(self._sel_anchor, self._sel_cursor)))
        end = max(0, min(n, max(self._sel_anchor, self._sel_cursor)))
        return start, end

    def selected_text(self) -> str:
        text = self.text()
        start, end = self.selected_range()
        if end <= start:
            return ""
        if self._copy_source and start == 0 and end == len(text):
            return self._copy_source
        return text[start:end]

    def copy_selection(self) -> bool:
        chosen = self.selected_text()
        if not chosen:
            return False
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(chosen)
            return True
        return False

    def _horiz_align(self):
        horiz = self.alignment() & Qt.AlignmentFlag.AlignHorizontal_Mask
        return horiz if horiz else Qt.AlignmentFlag.AlignLeft

    def _text_origin_x(self, rect: QRectF, fm: QFontMetricsF, text: str) -> float:
        horiz = self._horiz_align()
        adv = fm.horizontalAdvance(text)
        if horiz & Qt.AlignmentFlag.AlignHCenter:
            return rect.center().x() - adv / 2.0
        if horiz & Qt.AlignmentFlag.AlignRight:
            return rect.right() - adv
        return rect.left()

    def _char_index_at(self, pos_x: float) -> int:
        text = self.text()
        if not text:
            return 0
        rect = QRectF(self.contentsRect())
        fm = QFontMetricsF(self.font())
        rel = pos_x - self._text_origin_x(rect, fm, text)
        if rel <= 0.0:
            return 0
        prev_x = 0.0
        for idx in range(1, len(text) + 1):
            cur_x = fm.horizontalAdvance(text[:idx])
            if rel <= (prev_x + cur_x) / 2.0:
                return idx - 1
            prev_x = cur_x
        return len(text)

    def mousePressEvent(self, event):
        if self._selectable and event.button() == Qt.MouseButton.LeftButton:
            pos_x = event.position().x() if hasattr(event, "position") else float(event.x())
            idx = self._char_index_at(pos_x)
            self._sel_anchor = idx
            self._sel_cursor = idx
            self._dragging = True
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._selectable and self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            pos_x = event.position().x() if hasattr(event, "position") else float(event.x())
            idx = self._char_index_at(pos_x)
            if idx != self._sel_cursor:
                self._sel_cursor = idx
                self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._selectable and self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            if self._sel_anchor == self._sel_cursor:
                self._sel_anchor = -1
                self._sel_cursor = -1
                self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self._selectable and event.button() == Qt.MouseButton.LeftButton and self.text():
            self._sel_anchor = 0
            self._sel_cursor = len(self.text())
            self._dragging = False
            self.update()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if self._selectable:
            self.clear_selection()

    def keyPressEvent(self, event):
        if self._selectable and event.matches(QKeySequence.StandardKey.Copy) and self.copy_selection():
            event.accept()
            return
        super().keyPressEvent(event)

    def contextMenuEvent(self, event):
        if not self._selectable or not self.text():
            super().contextMenuEvent(event)
            return
        from codepulse.desktop.theme.desktop_menu import rounded_menu

        menu = rounded_menu(self)
        chosen = self.selected_text()
        act_copy = menu.addAction("复制" if chosen else "复制整行")
        act_copy.triggered.connect(
            self.copy_selection
            if chosen
            else (lambda: QApplication.clipboard().setText(self._copy_source or self.text()))
        )
        menu.exec(event.globalPos())

    def paintEvent(self, event):
        text = self.text()
        if not text:
            return
        rect = QRectF(self.contentsRect())
        if rect.isEmpty():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            painter.setFont(self.font())
            start, end = self.selected_range()
            if end > start:
                fm = QFontMetricsF(self.font())
                x0 = self._text_origin_x(rect, fm, text)
                x1 = x0 + fm.horizontalAdvance(text[:start])
                x2 = x0 + fm.horizontalAdvance(text[:end])
                sel_h = min(rect.height(), fm.height() + 2.0)
                sel_rect = QRectF(
                    max(rect.left(), x1),
                    rect.center().y() - sel_h / 2.0,
                    max(1.0, min(rect.right(), x2) - max(rect.left(), x1)),
                    sel_h,
                )
                sel_col = QColor(theme.token_color("accent"))
                sel_col.setAlpha(72 if theme.is_dark() else 62)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(sel_col)
                painter.drawRoundedRect(sel_rect, 2.5, 2.5)
            painter.setPen(self.palette().color(self.foregroundRole()))
            flags = self._horiz_align() | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine
            draw_text_centred(painter, rect, text, flags)


def centered_label(text: str = "", name: str = "", *, font_size=None) -> CenteredLabel:
    """构造单行光学居中 QLabel，供图标/徽标并行行复用来对齐视觉中心。"""
    item = CenteredLabel(text)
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
        key = (font.key(), text)
        cached = getattr(self, "_cached_text_path", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        spacing = font.letterSpacing()
        plain = spacing == 0 or (
            font.letterSpacingType() == QFont.SpacingType.PercentageSpacing and spacing == 100)
        path = QPainterPath()
        if plain:
            path.addText(QPointF(0, 0), font, text)
            self._cached_text_path = (key, path)
            return path
        # metrics 里的 advance 已经含字距，直接拿来做步进即可。
        metrics = QFontMetricsF(font)
        x = 0.0
        for char in text:
            path.addText(QPointF(x, 0), font, char)
            x += metrics.horizontalAdvance(char)
        self._cached_text_path = (key, path)
        return path

    def _stroke_width(self, font):
        weight = font.weight()
        if weight < 800:
            return 0.0
        ratio = self._STROKE_EM.get(800 if weight < 900 else 900, 0.0)
        if not ratio:
            return 0.0
        em = font.pixelSize() if font.pixelSize() > 0 else QFontMetricsF(font).height()
        return em * ratio

    def paintEvent(self, event):
        text = self.text()
        if not text:
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            font = self.font()
            path = self._text_path(font, text)
            stroke = self._stroke_width(font)
            # 描边向外扩，居中时要把它算进墨迹宽度，否则加粗后整体会偏左。
            ink = path.boundingRect().adjusted(-stroke / 2, 0, stroke / 2, 0)
            # 横向按字形实际宽度对齐（含左 bearing），纵向按**字形外接矩形**居中。
            # 不能用 ascent/descent 行盒：CJK 字身比行盒矮一截（下伸部是空的），
            # 按行盒居中会让大字标题整体偏下，上留白明显多于下留白。
            align = self.alignment()
            if align & Qt.AlignmentFlag.AlignRight:
                x = self.width() - ink.width() - ink.left()
            elif align & Qt.AlignmentFlag.AlignHCenter:
                x = (self.width() - ink.width()) / 2 - ink.left()
            else:
                x = -ink.left()
            glyphs = path.boundingRect()
            baseline = (self.height() - glyphs.height()) / 2 - glyphs.top()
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
    if theme.paint_animation_surface(None, painter, rect, radius, hover=hover):
        return
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    area = QRectF(rect)
    radius = min(radius, area.height() / 2)
    fill = QColor(theme.token("sheet_alt" if hover else "sheet"))
    fill.setAlpha(255 if hover else round(245 * min(1.2, max(.55, strength))))
    edge = QColor(theme.token("border_strong" if hover else "border"))
    edge.setAlpha(230 if hover else 190)
    # 面和线分开：线走内侧（`paint_surface`），不再与填充共用同一条边界路径。
    theme.paint_surface(painter, area, radius, fill=fill, border=edge)


def window_corner_radius(widget) -> int:
    """The window's current corner radius in logical pixels (0 when squared off).

    面板按它决定要不要开抗锯齿：最大化/全屏时窗口是直角，这时沿边缘抗锯齿
    会把面板和屏幕外的像素混在一起，反而画出一圈半透明接缝。
    """
    window = QWidget.window(widget) if isinstance(widget, QWidget) else widget.window()
    radius = getattr(window, "_window_corner_radius", None)
    return int(radius() or 0) if callable(radius) else 0


def window_surface_path(widget, *, navigation_curve=True) -> QPainterPath:
    """The part of the window silhouette that covers `widget`.

    贴到窗口边缘的面板（侧栏、顶栏、菜单条、阅读区）必须用这个形状去
    `fillPath`，不能用矩形填充、也不能 `setClipPath` 之后再 `fillRect`：
    前者把窗口的圆角盖成直角，后者的边缘是栅格裁剪出来的阶梯。用户报过
    「缩小后四个角不够圆润」「四个角不一致」，都是这两条踩出来的。

    结果按 (控件几何, 窗口几何, 模式) 缓存在控件上：动态壁纸模式下每帧每块
    面板都要取两三次这条路径（含整窗轮廓布尔运算），几何不变时重建纯属浪费。
    返回值只被 translated/intersected/subtracted（都产生新路径），可共享。
    """
    window = QWidget.window(widget) if isinstance(widget, QWidget) else widget.window()
    sidebar = getattr(window, 'navigation_sidebar', None)
    curved = bool(navigation_curve and theme.animation_enabled() and sidebar is not None
                  and (widget is sidebar or sidebar.isAncestorOf(widget)))
    origin = widget.mapTo(window, QPoint(0, 0))
    key = (widget.width(), widget.height(), origin.x(), origin.y(),
           window.width(), window.height(), window_corner_radius(widget), curved,
           sidebar.width() if curved else 0, sidebar.height() if curved else 0,
           window.devicePixelRatioF() or 1.0)
    cache = widget.__dict__.setdefault('_surface_path_cache', {})
    slot = (bool(navigation_curve), key)
    cached = cache.get(slot)
    if cached is not None:
        return cached
    surface = QPainterPath()
    surface.addRect(QRectF(widget.rect()))
    if curved:
        # The navigation column has its own upper-right curve below the menu.
        local = widget.mapTo(sidebar, QPoint())
        bounds = QRectF(sidebar.rect())
        radius = min(16., bounds.width() / 2, bounds.height() / 2)
        panel = QPainterPath()
        panel.moveTo(bounds.topLeft())
        panel.lineTo(bounds.right() - radius, bounds.top())
        panel.quadTo(bounds.topRight(), QPointF(bounds.right(), bounds.top() + radius))
        panel.lineTo(bounds.bottomRight())
        panel.lineTo(bounds.bottomLeft())
        panel.closeSubpath()
        surface = surface.intersected(panel.translated(-local.x(), -local.y()))
    outline = getattr(window, "_window_path", None)
    if callable(outline):
        surface = outline().translated(-origin.x(), -origin.y()).intersected(surface)
    if len(cache) > 8:
        cache.clear()
    cache[slot] = surface
    return surface


def surface_has_curves(surface: QPainterPath) -> bool:
    """True when `surface` contains curve segments (not a plain rectangle)."""
    return any(
        surface.elementAt(index).type == QPainterPath.ElementType.CurveToElement
        for index in range(surface.elementCount())
    )


def paint_effects_header(widget, painter, *, height=None, divider=False,
                         sample_ground=True):
    """One continuous wallpaper tint across the menu and workspace headers.

    `sample_ground=False` 给"刚在自己的 paintEvent 里整块采过同一张壁纸"的
    调用方用（如 `FileWorkspace`）：头带下面的像素已经在，这里只补那层
    veil，省掉一次重复的壁纸采样。
    """
    window = QWidget.window(widget) if isinstance(widget, QWidget) else widget.window()
    if not getattr(window, "_wallpaper_effects_active", False):
        return False
    surface = window_surface_path(widget)
    bounds = QRectF(0, 0, widget.width(), height if height is not None else widget.height())
    painter.save()
    painter.setClipPath(surface)
    painter.setClipRect(bounds, Qt.ClipOperation.IntersectClip)
    if sample_ground:
        origin = widget.mapTo(window, QPoint())
        painter.translate(-origin.x(), -origin.y())
        # This animation header continues the clear startup wallpaper.
        window._paint_background_image(painter)
        painter.translate(origin.x(), origin.y())
    # Dark exposure belongs to the wallpaper itself, including the menu bar.
    # Extra header tints create a visible stripe across the continuous image.
    veil = QColor(3, 8, 24, 0) if theme.is_dark() else QColor(*_EFFECTS_LIGHT_HEADER_VEIL)
    painter.fillRect(bounds, veil)
    if divider:
        from codepulse.desktop.theme.desktop_ui import draw_hairline
        ratio = painter.device().devicePixelRatioF() or 1.0
        draw_hairline(painter, 0, bounds.height() - 1 / ratio, widget.width())
    painter.restore()
    return True


def paint_panel_surface(widget, painter, name, *, divider=True):
    """Paint navigation and canvas as two sheets of the same paper system.

    有壁纸时，壁纸仍然属于窗口的一部分，只是被一层厚得多的纸纱压住：导航与
    阅读区各自有一层 tint，默认不透明度下仍能看见壁纸的色块与纹理，但不参与
    正文的对比度。用户把「玻璃层不透明度」调低时，这层纸纱会变薄——设置项
    仍然真实生效，只是基准从"几乎透明"改成了"可读优先"。
    """
    if name not in {"sidebar", "mainGlass"}:
        return False
    window = QWidget.window(widget) if isinstance(widget, QWidget) else widget.window()
    origin = widget.mapTo(window, QPoint(0, 0))
    surface = window_surface_path(widget)
    # Match the window's solid screen edges; antialiasing a straight horizontal
    # edge at fractional DPI blends the panel with the shell behind it.
    painter.setRenderHint(
        QPainter.RenderHint.Antialiasing,
        (theme.animation_enabled() or bool(window_corner_radius(widget)))
        and surface_has_curves(surface),
    )

    has_wallpaper = False
    try:
        has_wallpaper = not window._background_pixmap.isNull()
    except (AttributeError, RuntimeError):
        has_wallpaper = False
    fill = QColor(theme.token("sidebar" if name == "sidebar" else "canvas"))
    # 深色动态主题的导航是一张**不透明**的海军蓝渐变（下方分支）：先采壁纸
    # 再整块盖掉，动态壁纸模式下等于每帧白做一整块侧栏面积的模糊采样。
    # 跳过它画面逐像素不变——采样结果本来就被渐变完全覆盖。
    opaque_sidebar_sheet = (theme.animation_enabled() and name == 'sidebar'
                            and theme.is_dark())
    if has_wallpaper and not opaque_sidebar_sheet:
        painter.save()
        # The sidebar's rounded cutout still belongs to the window. Paint its
        # ground too, including the same light-mode veil as the adjacent header;
        # otherwise it exposes a dark rectangular patch of the raw wallpaper.
        sidebar_ground = (theme.animation_enabled() and name == 'sidebar'
                          and widget is getattr(window, 'navigation_sidebar', None))
        ground = window_surface_path(widget, navigation_curve=False) if sidebar_ground else surface
        painter.setClipPath(ground)
        painter.translate(-origin.x(), -origin.y())
        # Keep the animation's fine lines intact after entry. Only ordinary
        # wallpaper themes use the frosted quarter-resolution sample.
        window._paint_background_image(
            painter, soft=not getattr(window, "_wallpaper_effects_active", False))
        painter.translate(origin.x(), origin.y())
        if sidebar_ground and not theme.is_dark():
            painter.fillPath(ground.subtracted(surface), QColor(*_EFFECTS_LIGHT_HEADER_VEIL))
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
        if getattr(window, "_wallpaper_effects_active", False):
            # Optional wallpaper layer only. The two saved themes retain their
            # original paper density as soon as the effects switch is off.
            base_alpha = (244 if name == "sidebar" else 100) if not theme.is_dark() else (
                242 if name == "sidebar" else 0)
        fill = QColor(theme.token("sidebar_veil" if name == "sidebar" else "canvas_veil"))
        if getattr(window, "_wallpaper_effects_active", False) and theme.is_dark():
            fill = QColor(12, 15, 29) if name == "sidebar" else QColor(3, 8, 24)
        alpha = min(255, round(base_alpha * density))
        if getattr(window, "_wallpaper_effects_active", False) and name == "sidebar":
            # Navigation is a readable panel, not bare wallpaper. Keep code
            # rain behind the labels faint even at a low saved glass setting.
            alpha = max(base_alpha, alpha)
        fill.setAlpha(alpha)
    # Fill the curve itself so the raster paint engine antialiases the edge;
    # filling a rectangle through a raster clip produces a stepped silhouette.
    if opaque_sidebar_sheet:
        sidebar = getattr(window, 'navigation_sidebar', window)
        offset = widget.mapTo(sidebar, QPoint())
        gradient = QLinearGradient(0, -offset.y(), 0, sidebar.height() - offset.y())
        # Reference navigation is a navy sheet, without code rain bleeding
        # through its labels. Keep this independent of wallpaper exposure.
        for stop, rgb in ((0., '#0d1425'), (.5, '#070f21'), (1., '#081025')):
            color = QColor(rgb)
            gradient.setColorAt(stop, color)
        painter.fillPath(surface, gradient)
        painter.save()
        painter.setClipPath(surface)
        pen = theme.border_pen('border')
        pen.setColor(QColor('#253448'))
        painter.setPen(pen)
        inset = .5 / (widget.devicePixelRatioF() or 1.)
        right = sidebar.width() - inset - offset.x()
        top = inset - offset.y()
        radius = 16.
        edge = QPainterPath()
        edge.moveTo(-offset.x(), top)
        edge.lineTo(right - radius, top)
        edge.quadTo(QPointF(right, top), QPointF(right, top + radius))
        edge.lineTo(right, sidebar.height() - offset.y())
        painter.drawPath(edge)
        painter.restore()
    else:
        painter.fillPath(surface, fill)
    if name == "sidebar" and divider:
        # 发丝分隔线取代原来的玻璃高光边界。半个**物理**像素内缩，线整格落在
        # 侧栏最后一列里；按逻辑半像素缩放在 150% 上会落进两列之间。
        painter.setPen(theme.border_pen())
        x = widget.width() - .5 / (widget.devicePixelRatioF() or 1.0)
        painter.drawLine(QPointF(x, 18), QPointF(x, widget.height() - 18))
    return True


