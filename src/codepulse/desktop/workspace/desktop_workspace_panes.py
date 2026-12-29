"""Embedded file explorer, previews and session changes beside the conversation."""
from __future__ import annotations

from pathlib import Path
from functools import lru_cache
import math
import re
import threading
import time

from PySide6.QtCore import (QDir, QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt,
                            QTimer, QUrl)
from PySide6.QtGui import (QColor, QCursor, QFont, QFontMetricsF, QIcon, QImage, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPalette, QPixmap,
                           QShortcut, QSyntaxHighlighter, QTextCharFormat, QTextCursor, QTextDocument,
                           QTextFormat, QTextOption, QTextTable)
from PySide6.QtWidgets import (
    QApplication, QFileSystemModel, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QSplitter, QSplitterHandle, QTabBar, QTextBrowser, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_scaling import ABSOLUTE_TEXT
from codepulse.font_catalog import UI_FONT_STACK
from codepulse.desktop.theme.desktop_ui import draw_chevron, draw_hairline, navigation_font
from codepulse.desktop.theme.desktop_typography import set_ui_height, text_font
from codepulse.desktop.theme.svg_icon import REFRESH_ICON_SVG, svg_pixmap as svg_pixmap
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
from codepulse.desktop.workspace.desktop_diff import ADDED_COLOR, REMOVED_COLOR
from codepulse.desktop.theme.desktop_scrollbars import (
    RevealScrollAreaMixin,
)
from codepulse.desktop.theme.desktop_wallpaper import bounded_number
from codepulse.desktop.workspace.desktop_file_icons import FILE_ICONS, file_icon_kind
from codepulse.desktop.workspace.desktop_workspace_widgets import (
    CrispTextLabel, WorkbenchEmptyIllustration,
    WorkspaceTree,
    workbench_ui_font,
)
from codepulse.desktop.workspace.desktop_workspace_data import (
    read_preview,
)
from codepulse.desktop.workspace.desktop_workspace_palette import workspace_bg_token

_DEFAULT_READ_PREVIEW = read_preview
_NEVER_CANCEL = threading.Event()
_SYNC_FAST_TEXT_LIMIT = 256 * 1024
_PREVIEW_CACHE_MAX_ENTRIES = 16
_PREVIEW_CACHE_ENTRY_LIMIT = 8 * 1024 * 1024
_PREVIEW_CACHE_MAX_BYTES = 24 * 1024 * 1024
_PREVIEW_LOADING_DELAY_MS = 140


class _ViewportTransparencyGuard(QObject):
    """Re-apply transparent Base after QSS polish/theme changes so viewports never flash solid Base."""

    _PALETTE_EVENTS = (QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.PaletteChange)

    def __init__(self, widget):
        super().__init__(widget)
        self._widget = widget
        self._applying = False

    def apply(self):
        if self._applying:
            return
        self._applying = True
        try:
            targets = [self._widget]
            viewport = self._widget.viewport() if hasattr(self._widget, 'viewport') else None
            if viewport is not None:
                targets.append(viewport)
            for target in targets:
                target.setAutoFillBackground(False)
                palette = target.palette()
                if palette.color(QPalette.ColorRole.Base).alpha():
                    palette.setColor(QPalette.ColorRole.Base, QColor(0, 0, 0, 0))
                    target.setPalette(palette)
        finally:
            self._applying = False

    def eventFilter(self, watched, event):
        if event.type() in self._PALETTE_EVENTS:
            self.apply()
        return False


def _make_viewport_transparent(widget) -> None:
    """Clear default opaque Base fill so newly shown views never flash white before or after QSS polish."""
    guard = getattr(widget, '_viewport_transparency_guard', None)
    if guard is None:
        guard = _ViewportTransparencyGuard(widget)
        widget._viewport_transparency_guard = guard
        widget.installEventFilter(guard)
        viewport = widget.viewport() if hasattr(widget, 'viewport') else None
        if viewport is not None:
            viewport.installEventFilter(guard)
    guard.apply()

# 右侧栏的最窄宽度：用户把分隔条拖到底、以及写给 Qt 的 `setMinimumWidth` 都是它。
#
# 只有一个下限。曾经拆成"策略 640 + 物理 360"两段（理由：面板里嵌真网页，站点
# 响应式断点大多在 790 上下，掉到 500 附近网页右侧会被裁）——但那让面板最窄只能
# 到 640，用户否掉了：窄条预览本来就是右栏的一个用法，能不能缩由用户自己决定，
# 不要用一个"舒适的"下限替他做主。默认打开宽度另算，见 `default_panel_width()`。
WORKSPACE_MIN_WIDTH = 360
# 旧版本的第二道下限（拖动到 640 就停）。那个位置曾经被当成"用户记住的宽度"
# 落盘，于是面板以后永远开在 640——见 `WorkspaceSplitter._remembered_width`。
LEGACY_PANEL_FLOOR = 640
# 宽度口径版本号：2 = 默认对半分 + 只有一个 360 下限。
PANEL_WIDTH_SCHEME = 2
# 没记忆宽度时面板占分割条的比例（见 `default_panel_width()`）。以前这里是个
# 固定 720px 的默认宽度，宽窗口上它只占 44%——1920 的窗口里会话列 903、面板
# 720，面板比会话列还窄一条，网页也够不到 790 那条响应式断点。
WORKSPACE_DEFAULT_SHARE = .5
# 会改变工作区状态的 git 工具：Agent 执行成功后联动刷新未提交变更与提交弹窗状态。
# 只读的 git_status/git_diff/git_log/git_branches/git_remotes 不在内。
GIT_MUTATING_TOOLS = frozenset({
    'git_stage', 'git_unstage', 'git_commit', 'git_branch', 'git_switch',
    'git_remote', 'git_fetch', 'git_pull', 'git_push', 'git_init', 'git_clone',
})
CHAT_MIN_WIDTH = 390
WORKSPACE_SNAP_DISTANCE = 24
# 会话列缩到最窄之后，还要再向左拖这么远才允许收起（全屏展开工作台）。
# 只按下限位置判断（"比下限窄就收"）时，窄窗口里的会话列本来就和下限只差
# 十几像素——用户刚抓住分隔条、还没看到任何宽度变化，整列就没了（录屏反馈：
# "界面稍微动一下就被关掉"）。收起必须是明确的多余拖动，而不是位置巧合。
WORKSPACE_COLLAPSE_PULL = 120
WORKSPACE_RESIZE_GRIP = 8
# 分隔竖线在**任何**状态下都是一根同亮度的实线：只有亮度档位（静息 < 悬停 < 拖动），
# 从上到下没有渐变。曾经悬停/拖动时两端各留 60 物理像素渐隐，本意是让线头跟窗口
# 上下缘接得柔和；但 1 物理像素宽的线一淡，读起来就是"两端变细了"（用户截图反馈），
# 亮着的分隔线反而成了两头断开的残线。

# 右侧栏（FileWorkspace）左上角的圆角。面板上、右、下三边都贴着窗口，只有左上角
# 是"游离"的：它正对着会话列，圆一下才和会话栏右上角那条 16px 曲线对上——两块纸
# 各朝内容区收一个圆角，中间的壁纸从缺口透出来。
WORKSPACE_CORNER_RADIUS = 16

# 「预览」要真渲染的文件类型：交给 Chromium（`HtmlPreview`），不走 QTextDocument。
HTML_SUFFIXES = {".html", ".htm"}


def default_panel_width(available: int) -> int:
    """面板没有记忆宽度时的默认宽度：分割条的一半。

    面板与会话列是并排的两块纸，默认就该对半分。写死 720 时宽窗口上只会越看
    越像一条缝（1920 的窗口里 720 只占 44%，会话列反而有 903）。一半也刚好让
    会话列的阅读列（面板展开时封顶 780）不至于被挤掉太多。

    这里只管"想要多宽"，下限与窄窗口让路由 `WorkspaceSplitter.width_limits()`
    再夹一次：窗口窄到一半还不到 `WORKSPACE_MIN_WIDTH` 时由它兜底。
    """
    return round(max(1, available) * WORKSPACE_DEFAULT_SHARE)


def is_html_file(path) -> bool:
    return path is not None and Path(path).suffix.lower() in HTML_SUFFIXES


def workspace_outline_path(painter, rect, radius: float = WORKSPACE_CORNER_RADIUS) -> QPainterPath:
    """右侧栏面板的轮廓：左上角圆角，其余三角保持直角。

    面板右边贴窗口右缘、下边一直到窗口右下角，那两个角必须交给
    `window_surface_path` 的裁剪去收边（本函数画直角，弧由裁剪切出来）；
    只有左上角是朝会话列的自由角，圆它。

    线走 `inside_stroke_rect`（整格落在形状内侧，见 `desktop_theme` 的
    「以线为边缘」规范），路径圆角再减半个线宽，与 `paint_surface` 的
    `inner_radius` 口径一致——同一块面的面与线才不会各画各的。
    """
    frame = theme.inside_stroke_rect(painter, QRectF(rect), 1.0)
    radius = max(0.0, min(radius, frame.width() / 2, frame.height() / 2) - 0.5)
    path = QPainterPath()
    # 顺时针：左缘上行 → 用控制点落在角上的二次曲线收一个圆角 → 上/右/下三条直边。
    # 与会话栏右上角那条曲线（`window_surface_path` 的 `navigation_curve`）同一个
    # 画法，两边拼起来弧度才对称。
    path.moveTo(frame.left(), frame.top() + radius)
    path.quadTo(frame.topLeft(), QPointF(frame.left() + radius, frame.top()))
    path.lineTo(frame.topRight())
    path.lineTo(frame.bottomRight())
    path.lineTo(frame.bottomLeft())
    path.closeSubpath()
    return path


ICONS = {
    "tool_edit": '<path d="m15.5 4.5 4 4M4 20l4.5-1L20 7.5a2.8 2.8 0 0 0-4-4L4.5 15Z"/>'
                 '<path d="m4.5 15 4.5 4"/>',
    "tool_check": '<path d="M9 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-4M9 12l4 4L22 5"/>',
    "tool_video": '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="m10 9 5 3-5 3Z"/>',
    "tool_message": '<path d="M21 15a3 3 0 0 1-3 3H7l-4 3V6a3 3 0 0 1 3-3h12a3 3 0 0 1 3 3Z"/>'
                    '<path d="M7 9h9M7 13h6"/>',
    "tool_skill": '<path d="m12 3 2.7 5.5L21 12l-6.3 3.5L12 21l-2.7-5.5L3 12l6.3-3.5Z"/>',
    "tool_team": '<circle cx="9" cy="7" r="3"/><path d="M3 21v-3a6 6 0 0 1 12 0v3M17 4a3 3 0 0 1 0 6m2 4a5 5 0 0 1 2 4v3"/>',
    "tool_plugin": '<path d="M8 3v5m8-5v5M5 8h14v4a7 7 0 0 1-14 0Zm7 11v3"/>',
    "tool_weather": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>',
    "copy": '<rect x="8.5" y="4.5" width="11.5" height="11.5" rx="2.2"/><path d="M5 8.5v9A2.5 2.5 0 0 0 7.5 20h9"/>',
    "workspace": '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M15 4v16"/>',
    "tree": '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9 4v16"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "minus": '<path d="M5 12h14"/>',
    "close": '<path d="M6 6l12 12M18 6 6 18"/>',
    "fit": '<path d="M8 3H4v4m12-4h4v4M4 17v4h4m12-4v4h-4"/>',
    "save": '<path d="M12 3v12m-5-5 5 5 5-5M4 18v3h16v-3"/>',
    # 双弧顺时针折角箭头（与用量统计页共用 REFRESH_ICON_SVG，360° 旋转无裁切）。
    "refresh": REFRESH_ICON_SVG,
    "changes": '<path d="M6 4v11a4 4 0 0 0 4 4h8M6 9h6a4 4 0 0 1 4 4v6"/><circle cx="6" cy="4" r="2"/><circle cx="18" cy="19" r="2"/>',
    "search": '<circle cx="10" cy="10" r="6"/><path d="m15 15 5 5"/>',
    "browser": '<g stroke-width="1.5"><circle cx="12" cy="12" r="9.5"/>'
               '<ellipse cx="12" cy="12" rx="4.2" ry="9.5"/><path d="M2.5 12h19"/></g>',
    "history": '<path d="M3.6 12a8.4 8.4 0 1 0 2.5-6"/><path d="M3.5 4.6V10H9"/>'
               '<path d="M12 7.8v4.6l3.2 1.9"/>',
    "clock": '<circle cx="12" cy="12" r="8.4"/><path d="M12 7.8v4.6l3.2 1.9"/>',
    "activity": '<path d="M20.2 3.8a5.1 5.1 0 0 1 0 7.2L9 22l-7 1 1-7L13 3.8a5.1 5.1 0 0 1 7.2 0Z"/>'
                '<path d="m2 23 11-11"/>',
    "compact_context": '<path d="M3 4v13q0 3 3 3h3M21 20V7q0-3-3-3h-3M8 8h8m-8 4h6m-6 4h3"/>'
                       '<path d="m1 6 2-2 2 2m14 12 2 2 2-2"/>',
    "command_line": '<path d="m4 6 6 6-6 6m8 0h8"/>',
    "edit_file": '<path d="M11 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h7l5 5v2M12 3v5h5"/>'
                 '<path d="m13 17 6-6 3 3-6 6-4 1z"/>',
    "brain": '<path d="M12 3a6.5 6.5 0 0 0-3.9 11.7c.7.52 1.2 1.28 1.32 2.1h5.16c.12-.82.62-1.58 1.32-2.1A6.5 6.5 0 0 0 12 3Z"/>'
             '<path d="M9.7 19h4.6M10.6 21.3h2.8"/>',
    "terminal": '<rect x="3" y="4.2" width="18" height="15.6" rx="3"/>'
                '<path d="m7.2 9.6 2.6 2.6-2.6 2.6M12.8 15h4"/>',
    "tab": '<rect x="3.6" y="3.6" width="16.8" height="16.8" rx="4.4"/><path d="M8.6 12h6.8M12 8.6v6.8"/>',
    "list": '<path d="M9 6h12M9 12h12M9 18h12M3 6h1M3 12h1M3 18h1"/>',
    "back": '<path d="m14 5-7 7 7 7M7 12h15"/>',
    "forward": '<path d="m10 5 7 7-7 7M17 12H2"/>',
    "more": '<circle cx="5" cy="12" r=".8"/><circle cx="12" cy="12" r=".8"/><circle cx="19" cy="12" r=".8"/>',
    "more_vert": '<circle cx="12" cy="5.5" r=".9" fill="currentColor"/><circle cx="12" cy="12" r=".9" fill="currentColor"/><circle cx="12" cy="18.5" r=".9" fill="currentColor"/>',
    "expand": '<path d="M14 4h6v6m0-6-7 7M10 20H4v-6m0 6 7-7"/>',
    "clear_lines": '<path d="M4 7h16M7 12h10M10 17h4"/>',
    "collapse_all": '<path d="m7 4 5 5 5-5M7 20l5-5 5 5M4 12h16"/>',
    "open_file": '<path d="M14 4h6v6M10 14 20 4"/>'
                 '<path d="M18 13v5a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h5"/>',
    "chat_add": '<path d="M21 15a3 3 0 0 1-3 3H7l-4 3V6a3 3 0 0 1 3-3h12a3 3 0 0 1 3 3Z"/>'
                '<path d="M12 7.5v5M9.5 10h5"/>',
    "browser_empty": '<g stroke="none"><rect fill="currentColor" opacity=".13" x="2" y="3" width="19" height="17" rx="2"/></g><path opacity=".4" d="M2 8h19M7 8v12"/><circle cx="19" cy="18" r="3.7"/><path d="M15.4 18h7.2M19 14.3c2 2.2 2 5.2 0 7.4m0-7.4c-2 2.2-2 5.2 0 7.4"/>',
    **FILE_ICONS,
}


def svg_icon(source, color, dpr=1.0, size=18):
    """按目标尺寸与常用显示器缩放档位预渲染矢量位图，交由原生 QIcon 选择最清晰那张。

    使用原生 QIcon.addPixmap 挂载 1.0/1.25/1.5/2.0 与当前 DPR 物理位图，既能避免
    隐藏期构造或跨屏拖动时的模糊缩放，也不使用 Python QIconEngine 子类回调。
    """
    return _build_svg_icon(source, color, float(dpr) or 1.0, max(1, int(round(size))))


@lru_cache(maxsize=512)
def _build_svg_icon(source, color, dpr, size):
    result = QIcon()
    seen = set()
    for scale in (max(1.0, dpr), 1.0, 1.25, 1.5, 2.0):
        rounded = round(scale, 3)
        if rounded in seen:
            continue
        seen.add(rounded)
        result.addPixmap(svg_pixmap(source, color, scale, size, size))
    return result


def icon(kind, color, dpr=1.0, size=18):
    """按目标逻辑尺寸直接渲染，而不是先画 18px 再让 QIcon 缩放。"""
    return svg_icon(ICONS[kind], color, dpr=dpr, size=size)


def icon_pixmap(kind, color, dpr=1.0, size=18):
    """同一套字形直接给 QPixmap，自绘控件（工作台动作行）画图标时不用再过 QIcon。"""
    return _render_pixmap(ICONS[kind], color, float(dpr), size)


def paint_icon(painter, kind, color, rect):
    """Paint the shared SVG raster once, aligned to physical screen pixels."""
    ratio = painter.device().devicePixelRatioF() or 1.0
    size = min(rect.width(), rect.height())
    pixmap = icon_pixmap(kind, color, ratio, size)
    width, height = pixmap.width() / ratio, pixmap.height() / ratio
    origin = QPointF(round((rect.x() + (rect.width() - width) / 2) * ratio) / ratio,
                     round((rect.y() + (rect.height() - height) / 2) * ratio) / ratio)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
    painter.drawPixmap(origin, pixmap)
    painter.restore()


def _render_pixmap(source, color, dpr, size):
    return svg_pixmap(source, color, dpr, size, size)


def _hairline_fade(rect: QRectF, color: QColor, fade: float = 0.16) -> QLinearGradient:
    """沿线的走向做「中间亮、向两端慢慢变浅」：中段保住全亮，首尾各让 `fade` 渐隐。

    竖线沿上下两端渐隐，横线沿左右两端——这是给**接缝**用的：接缝本身就淡，
    两端再收一点才跟窗口上下缘的收边接得上。分隔竖线不走这里（见 `WorkspaceEdge`）：
    亮着的线一渐隐，1 物理像素的线头就读成"两端变细"。
    """
    if rect.height() >= rect.width():
        gradient = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
    else:
        gradient = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.top())
    faded = QColor(color)
    faded.setAlpha(0)
    edge = min(0.45, max(0.0, float(fade)))
    gradient.setColorAt(0.0, faded)
    gradient.setColorAt(edge, color)
    gradient.setColorAt(1.0 - edge, color)
    gradient.setColorAt(1.0, faded)
    return gradient


class WorkspaceEdge(QWidget):
    """A thin divider with a stable drag target, including in expanded mode.

    The outer splitter deliberately uses a zero-width handle so hidden panels
    collapse without a wallpaper strip. A zero-width handle cannot paint the
    separator itself, and the panel's own stylesheet border is covered by its
    child pages, so draw the line in a thin overlay above the panel content.

    拖动期间**真的**逐帧改宽度：`WorkspaceSplitter.request_resize` 把同一帧里的
    多次指针事件合并成一次几何提交（拖动时按 16ms 节拍取最新位置），松手时再同步提交最后
    那个位置。2026-11-16 曾改成"拖动中铺一张位图快照、松手才落位"，2026-11-17
    用户录屏否掉了这条路——快照只平移像素，面板内容和会话文字都不跟随，读起来
    就是"界面没有实时变化，松手才跳一下"。现在的取舍是几何必须真跟随；会话侧
    把离屏消息的换行推到松手那一次（见 `ChatTranscript.begin_live_resize`），
    拖动中只排视口里看得见的行。
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedWidth(WORKSPACE_RESIZE_GRIP)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.SplitHCursor)
        self._drag_x = None
        self._drag_left = 0
        self._drag_offset = 0
        self._awaiting_rejoin = False
        # 会话列第一次被拖到下限时，指针的横坐标：收起距离从这里开始量。
        self._collapse_origin = None
        self._edge_hovered = False
        self._handle_hovered = False

    @property
    def _hovered(self):
        return self._edge_hovered or self._handle_hovered

    @_hovered.setter
    def _hovered(self, value):
        flag = bool(value)
        self._edge_hovered = flag
        if not flag:
            self._handle_hovered = False

    def _set_edge_hovered(self, hovered):
        flag = bool(hovered)
        was = self._hovered
        self._edge_hovered = flag
        if flag:
            self._handle_hovered = False
        if self._hovered != was:
            self.update()

    def set_handle_hovered(self, hovered):
        """同步 QSplitter 零宽原生句柄的悬停态，避免移入对话区后残影不消。"""
        flag = bool(hovered)
        was = self._hovered
        self._handle_hovered = flag
        if flag:
            self._edge_hovered = False
        if self._hovered != was:
            self.update()

    def clear_hover(self):
        was = self._hovered
        self._edge_hovered = False
        self._handle_hovered = False
        if was:
            self.update()

    def _splitter_handle(self):
        parent = self.parentWidget()
        host = getattr(parent, 'host', None) if parent is not None else None
        splitter = getattr(host, 'workspace_splitter', None) if host is not None else None
        if splitter is not None and splitter.count() > 1:
            return splitter.handle(1)
        return None

    def _hit_target_at(self, global_pos):
        """返回松手时实际承接鼠标/Leave 事件的最顶层控件。

        `WorkspaceHandle` 叠在 `WorkspaceEdge` 上方，二者在接缝右侧有 2px 重叠；
        按几何 `rect().contains()` 分别判断会把被遮挡的 `WorkspaceEdge` 也置为悬停，
        但随后指针移开时 Qt 只会给顶层的 `WorkspaceHandle` 派发 Leave，导致
        `_edge_hovered` 永久残留。改用真实命中测试后两个悬停源严格互斥。
        """
        top = QApplication.widgetAt(global_pos)
        if top is not None:
            return top
        win = self.window()
        if (
            win is not None
            and win.isVisible()
            and win.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        ):
            local = win.mapFromGlobal(global_pos)
            if win.rect().contains(local):
                return win.childAt(local) or win
        return None

    def _sync_hover_after_release(self, event):
        global_pos = event.globalPosition().toPoint()
        handle = self._splitter_handle()
        target = self._hit_target_at(global_pos)
        edge_inside = target is self and self.isVisible()
        handle_inside = target is handle and handle is not None and handle.isVisible()
        was = self._hovered
        self._edge_hovered = edge_inside
        self._handle_hovered = handle_inside
        if self._hovered != was:
            self.update()

    def enterEvent(self, event):
        self._set_edge_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_edge_hovered(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self.clear_hover()
        super().hideEvent(event)

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        splitter = self.parentWidget().host.workspace_splitter
        splitter.cancel_resize()
        # 上一次拖动若没收干净（失焦/被抢走 grab），先把会话侧的过渡态收口。
        splitter.finish_live_drag()
        splitter.begin_live_drag()
        self._drag_x = event.globalPosition().x()
        self._drag_left = splitter.sizes()[0]
        self._drag_offset = self._drag_x - self.mapToGlobal(self.rect().topLeft()).x()
        self._awaiting_rejoin = False
        self._collapse_origin = None
        # The splitter handle disappears when the conversation is hidden.
        # Keep the grab on this edge, which stays visible during the snap.
        self.grabMouse()
        self.update()
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_x is None:
            self._set_edge_hovered(self.rect().contains(event.position().toPoint()))
            return super().mouseMoveEvent(event)
        workspace = self.parentWidget()
        splitter = workspace.host.workspace_splitter
        x = event.globalPosition().x()
        if workspace.expanded:
            # Continued left movement after the snap must not make the user
            # retrace that whole distance before a reverse drag can restore.
            self._drag_x = min(self._drag_x, x)
            if x - self._drag_x < WORKSPACE_SNAP_DISTANCE:
                event.accept()
                return
            # Restore at the split limit, then wait for the held pointer to
            # catch up to the restored edge before shrinking the panel again.
            splitter.remember_width(splitter.maximum_workspace_width())
            splitter.cancel_resize()
            workspace.toggle_expanded()
            self._drag_left = splitter.sizes()[0]
            self._drag_x = self.mapToGlobal(self.rect().topLeft()).x() + self._drag_offset
            self._awaiting_rejoin = True
        if self._awaiting_rejoin:
            if x < self._drag_x:
                event.accept()
                return
            self._awaiting_rejoin = False
        left = round(self._drag_left + x - self._drag_x)
        floor = self._column_floor(splitter)
        # 指针怎么走，面板就怎么变：`request_resize` 只记住位置，16ms 后一次
        # 真实的几何提交（同一帧内的多次移动合并成一次）。拖动中不再有"面板
        # 不动、只有一条预览在动"的中间态——用户看到的就是最终布局。
        splitter.request_resize(left)
        if left > floor:
            # 还在能正常调宽的区间：每次回到这里都作废之前累计的收起距离，
            # 这样"拖过去又拖回来"不会攒出一次意外的收起。
            self._collapse_origin = None
        else:
            # 会话列已经缩到下限，再往左只是指针在空转。收起判据是这个
            # 空转的距离（WORKSPACE_COLLAPSE_PULL），不是当前位置离下限多近：
            # 窄窗口里会话列一开始就在下限附近，用位置比较等于一碰就关。
            if self._collapse_origin is None:
                # 会话列触到下限时指针所在的位置。按几何位置算，而不是"第一次
                # 越界事件里的坐标"：快速一甩常常只有一个移动事件，用事件坐标
                # 会把已经拖过的那一段丢掉，让人以为要拖第二次才生效。
                # 起点不早于按下的位置：会话列本来就在下限以下时（窄窗口），
                # 收起距离必须从按下那一刻开始量。
                reached_floor = self._drag_x + (floor - self._drag_left)
                self._collapse_origin = min(reached_floor, self._drag_x)
            if self._collapse_origin - x >= WORKSPACE_COLLAPSE_PULL:
                splitter.cancel_resize()
                splitter.remember_width(splitter.maximum_workspace_width())
                workspace.toggle_expanded()
                # A separate reverse threshold prevents boundary jitter and
                # keeps subsequent dragging relative to this snap position.
                self._drag_x = x
                self._collapse_origin = None
        event.accept()

    def _column_floor(self, splitter):
        """会话列能缩到的最窄宽度：工作台吃满剩余宽度时的会话侧宽度。

        取布局下限（`getRange`）与「工作台最大宽度」推出的可用宽度中较大的
        一个——两种约束哪个先卡住，会话列就停在哪里。
        """
        available = max(1, splitter.width() - splitter.handleWidth())
        return max(splitter.getRange(1)[0], available - splitter.maximum_workspace_width())

    def drag_target(self):
        """拖动中指针要求的落点（左侧栏宽度）；没在拖动返回 None。

        几何逐帧真提交，所以这个值通常就是 `splitter.sizes()[0]` 本身；只有
        合并窗口里那 16ms 内最新的指针位置会跑在几何前面。
        """
        if self._drag_x is None:
            return None
        splitter = self.parentWidget().host.workspace_splitter
        pending = splitter._pending_position
        return splitter.sizes()[0] if pending is None else pending

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._drag_x is not None:
            self._end_drag()
            self._sync_hover_after_release(event)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def _end_drag(self):
        """一次拖动结束：提交最后一个落点，会话侧全量收口，宽度落盘。

        松手、失焦、隐藏、被抢走 grab 走同一条路。面板宽度本来就是逐帧真变的，
        所以这里没有"落位"要补——`flush_resize` 只是把合并窗口里那一个还没提交
        的指针位置补上，面板不会停在比指针早一帧的宽度上。
        """
        if self._drag_x is not None:
            splitter = self.parentWidget().host.workspace_splitter
            splitter.flush_resize()
            splitter.finish_live_drag()
        self._drag_x = None
        self._awaiting_rejoin = False
        self._collapse_origin = None
        if QWidget.mouseGrabber() is self:
            self.releaseMouse()
        self.update()

    def event(self, event):
        kind = event.type()
        if kind == QEvent.Type.HoverEnter:
            self._set_edge_hovered(True)
        elif kind == QEvent.Type.HoverMove:
            pos = event.position().toPoint() if hasattr(event, "position") else None
            self._set_edge_hovered(True if pos is None else self.rect().contains(pos))
        elif kind == QEvent.Type.HoverLeave:
            self._set_edge_hovered(False)
        elif kind == QEvent.Type.WindowDeactivate:
            self.clear_hover()
        elif kind in (QEvent.Type.UngrabMouse, QEvent.Type.Hide):
            self.clear_hover()
            self._end_drag()
        return super().event(event)

    def paintEvent(self, event):
        ratio = self.devicePixelRatioF() or 1.0
        line_w = 1.0 / ratio
        with QPainter(self) as painter:
            # 动画主题下面板左上角是圆角（`workspace_outline_path`）：那一段边界由
            # 弧线自己收边。这条 1px 竖线要是照旧画到顶，就会从圆角缺口里直挺挺
            # 戳出来，跟弧线拼成"一条直线 + 一段弧"——用户看到的就是"多了条线"。
            top = WORKSPACE_CORNER_RADIUS if theme.animation_enabled() else 0
            span = max(0.0, self.height() - top)
            if span <= 0:
                return
            # 线本体恒为 1 个**物理**像素，悬停/拖动也只调亮度、不调宽度：以前
            # 悬停态画成「2 逻辑像素实心 + 4 逻辑像素光晕」，150% 缩放下就是一道
            # 3 设备像素宽的竖条加一圈毛边，跟旁边 1px 的接缝不在一个精度上。
            core_rect = QRectF(0.0, top, line_w, span)
            dragging = self._drag_x is not None
            if not (self._hovered or dragging):
                # 鼠标不在上面：静息亮度，同样是一根到底的实线。
                painter.fillRect(core_rect, self._idle_color())
                return
            # 悬停 / 拖动：只提亮度，整条线同色同宽。两端不渐隐——1 物理像素的线
            # 一淡就变成"线头收细"，亮起来的分隔线不能是两头断开的残线。
            if theme.is_dark():
                core = QColor(255, 255, 255, 210 if dragging else 155)
            else:
                core = QColor(0, 0, 0, 140 if dragging else 96)
            painter.fillRect(core_rect, core)

    @staticmethod
    def _idle_color() -> QColor:
        """静息那条线的颜色：常规主题对齐主画布边框 `canvas_border`，动画主题沿用 `border_strong` 衔接圆角弧线。"""
        role = "border_strong" if theme.animation_enabled() else "canvas_border"
        return QColor(theme.token_color(role))


class ImageCanvas(QWidget):
    """Paint at the requested scale without allocating a scaled copy of a large image."""

    # 与视频卡片同一档圆角/描边：同一面板里图片页和视频页要像同一套卡片，
    # 不然切页时一张直角色块、一张圆角黑卡，观感是两套 UI。
    CORNER_RADIUS = 12

    def __init__(self):
        super().__init__()
        self.image = None
        self.dark = True
        self.target = QRectF()

    def paintEvent(self, event):
        if self.image is None or self.target.isEmpty():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            # 投影先铺在卡片外圈，图片随后盖住内侧：与视频页同一套"卡片浮起"。
            theme.paint_media_shadow(painter, self.target, self.CORNER_RADIUS)
            frame = QPainterPath()
            frame.addRoundedRect(self.target, self.CORNER_RADIUS, self.CORNER_RADIUS)
            painter.save()
            painter.setClipPath(frame)
            painter.drawImage(self.target, self.image)
            painter.restore()
            border = (QColor(255, 255, 255, 30) if self.dark
                      else QColor(0, 0, 0, 26))
            theme.paint_outline(painter, self.target, self.CORNER_RADIUS, border)


class _MarkdownCodeHighlighter(QSyntaxHighlighter):
    """给 Markdown 围栏代码块上色。

    QTextDocument 的 Markdown 导入器只给代码块结构（灰底 + 等宽字），
    一个 token 都不染；同一份代码在对话区的代码卡里是彩色的，在右栏
    排版视图里却是纯黑，看着像没做完。这里复用对话区那份 tokenizer 与
    配色（`desktop_file_preview`），保证两处颜色同源。
    """

    def __init__(self, document, owner):
        super().__init__(document)
        self._owner = owner
        self._mode = None
        self._formats = {}
        from codepulse.desktop.chat.desktop_markdown import code_block
        from codepulse.desktop.workspace.desktop_file_preview import (
            code_token_formats, format_cjk_runs, tokenize_code_line,
        )
        self._is_code_block = code_block
        self._code_token_formats = code_token_formats
        self._format_cjk_runs = format_cjk_runs
        self._tokenize = tokenize_code_line

    def highlightBlock(self, text):
        owner = self._owner
        if not getattr(owner, '_markdown', False) or not getattr(owner, '_code_frames', ()):
            return
        try:
            if not self._is_code_block(self.currentBlock()):
                return
        except RuntimeError:
            return
        mode = theme.current()
        if mode != self._mode:
            self._mode, self._formats = self._code_token_formats()
        if not theme.is_dark():
            self._format_cjk_runs(text, self.setFormat, self._formats['comment'])
        self._tokenize(text, self.setFormat, self._formats)


class DocumentPreview(RevealScrollAreaMixin, QTextBrowser):
    """Static document rendering; embedded scripts and external resources stay inert."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._reading_size = None
        self._reading_family = typography.FONT_FAMILY
        self.document().setUndoRedoEnabled(False)
        self._code_highlighter = _MarkdownCodeHighlighter(self.document(), self)

    def set_reading_font(self, size, family):
        if (self._reading_size, self._reading_family) == (size, family):
            return
        self._reading_size, self._reading_family = size, family
        self.refresh_typography()

    def _scan_markdown_features(self):
        doc = self.document()
        from codepulse.desktop.chat.desktop_chat_code import PRIORITY_TIER_PROP
        from codepulse.desktop.chat.desktop_markdown import RULE_BLOCK
        has_images = False
        has_accents = False
        quote_prop = QTextFormat.Property.BlockQuoteLevel
        block = doc.begin()
        while block.isValid():
            if not has_accents:
                style = block.blockFormat()
                if (style.intProperty(quote_prop)
                        or style.property(PRIORITY_TIER_PROP) in {'high', 'medium', 'low'}
                        or style.boolProperty(RULE_BLOCK)):
                    has_accents = True
            if not has_images and '\ufffc' in block.text():
                it = block.begin()
                while not it.atEnd():
                    if it.fragment().charFormat().isImageFormat():
                        has_images = True
                        break
                    it += 1
            if has_images and has_accents:
                break
            block = block.next()
        self._has_markdown_images = has_images
        self._has_block_accents = has_accents
        self._has_markdown_tables = any(
            isinstance(c, QTextTable) for c in doc.rootFrame().childFrames()
        )

    def begin_live_resize(self):
        self._live_resize = True
        return True

    def end_live_resize(self):
        if not getattr(self, '_live_resize', False):
            return
        self._live_resize = False
        self._markdown_layout_width = None
        self._layout_markdown_page()

    def setMarkdown(self, source):
        from codepulse.desktop.chat.desktop_markdown import (
            markdown_code_frames, markdown_selections, preserve_quote_lines,
            set_prepared_markdown, style_markdown,
        )
        from codepulse.public_http import is_safe_markdown_href

        set_prepared_markdown(
            self.document(),
            preserve_quote_lines(source),
            QTextDocument.MarkdownFeature.MarkdownDialectGitHub
            | QTextDocument.MarkdownFeature.MarkdownNoHTML,
        )
        doc = self.document()
        unsafe_links = []
        block = doc.firstBlock()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid():
                    href = frag.charFormat().anchorHref()
                    if href and not is_safe_markdown_href(href):
                        unsafe_links.append((frag.position(), frag.length()))
                it += 1
            block = block.next()
        if unsafe_links:
            strip_cur = QTextCursor(doc)
            strip_cur.beginEditBlock()
            try:
                for pos, length in unsafe_links:
                    strip_cur.setPosition(pos)
                    strip_cur.setPosition(pos + length, QTextCursor.MoveMode.KeepAnchor)
                    clean = QTextCharFormat()
                    clean.setAnchor(False)
                    clean.setAnchorHref('')
                    strip_cur.mergeCharFormat(clean)
            finally:
                strip_cur.endEditBlock()
        self._markdown = True
        self._live_resize = False
        self._markdown_layout_width = None
        self._markdown_image_sizes = {}
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        doc = self.document()
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        try:
            style_markdown(doc, size=self._reading_size, family=self._reading_family)
            self._code_frames = tuple(markdown_code_frames(doc.rootFrame()))
            self._code_frame_ends = tuple(frame.lastPosition() for frame in self._code_frames)
            self._code_frame_blocks = tuple(
                (frame.firstPosition(),
                 doc.findBlock(frame.firstPosition()),
                 doc.findBlock(max(frame.firstPosition(), frame.lastPosition() - 1)),
                 frame.frameFormat().padding())
                for frame in self._code_frames
            )
            self._code_frame_rect_cache = None
            self._scan_markdown_features()
            self._layout_markdown_page()
        finally:
            cursor.endEditBlock()
        # `_code_frames` 要等 style_markdown 把围栏包成 frame 之后才成立，
        # 所以高亮必须在这里补跑一次（导入器插入内容时那次还判定不出代码块）。
        self._code_highlighter.rehighlight()
        self.setExtraSelections(markdown_selections(doc))
        self.viewport().update()

    def setHtml(self, source):
        self._markdown = False
        self._live_resize = False
        self._has_markdown_images = False
        self._has_markdown_tables = False
        self._has_block_accents = False
        self._markdown_layout_width = None
        self._markdown_image_sizes = {}
        self._code_frames = ()
        self._code_frame_ends = ()
        self._code_frame_blocks = ()
        self._code_frame_rect_cache = None
        self.setExtraSelections([])
        self.document().setDocumentMargin(16)
        self.document().setDefaultFont(self.font())
        super().setHtml(source)

    def refresh_typography(self):
        if getattr(self, '_markdown', False):
            from codepulse.desktop.chat.desktop_markdown import refresh_markdown_typography
            cursor = self.textCursor()
            vertical, horizontal = self.verticalScrollBar().value(), self.horizontalScrollBar().value()
            refresh_markdown_typography(self.document(), size=self._reading_size, family=self._reading_family)
            self._code_frame_rect_cache = None
            self._scan_markdown_features()
            self.refresh_markdown_colors()
            self.setTextCursor(cursor)
            self.verticalScrollBar().setValue(vertical)
            self.horizontalScrollBar().setValue(horizontal)
        else:
            self.document().setDefaultFont(self.font())

    def _fit_markdown_images(self, available_width):
        """Scale Markdown document images down so narrow side panels do not overflow horizontally."""
        if not getattr(self, '_has_markdown_images', True):
            return
        doc = self.document()
        cache = getattr(self, '_markdown_image_sizes', None)
        if cache is None:
            cache = {}
            self._markdown_image_sizes = cache
        updates = []
        block = doc.begin()
        base = doc.baseUrl()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                fmt = frag.charFormat()
                if fmt.isImageFormat():
                    img = fmt.toImageFormat()
                    name = img.name()
                    natural = cache.get(name)
                    if natural is None:
                        nat_w = nat_h = 0.0
                        url = QUrl(name)
                        res = doc.resource(QTextDocument.ResourceType.ImageResource, url)
                        if (res is None or (hasattr(res, 'isNull') and res.isNull())) and base.isValid():
                            resolved = base.resolved(url)
                            res = doc.resource(QTextDocument.ResourceType.ImageResource, resolved)
                            if res is None or (hasattr(res, 'isNull') and res.isNull()):
                                res = self.loadResource(QTextDocument.ResourceType.ImageResource, resolved)
                        if isinstance(res, (QImage, QPixmap)) and not res.isNull():
                            nat_w, nat_h = float(res.width()), float(res.height())
                        elif img.width() > 0 and img.height() > 0:
                            nat_w, nat_h = float(img.width()), float(img.height())
                        if nat_w > 0 and nat_h > 0:
                            natural = (nat_w, nat_h)
                            cache[name] = natural
                    if natural is not None:
                        nat_w, nat_h = natural
                        target_w = min(nat_w, available_width)
                        target_h = round(nat_h * (target_w / nat_w), 2)
                        if abs(img.width() - target_w) >= 0.5 or abs(img.height() - target_h) >= 0.5:
                            updated = img.toImageFormat()
                            updated.setWidth(target_w)
                            updated.setHeight(target_h)
                            updates.append((frag.position(), frag.length(), updated))
                it += 1
            block = block.next()
        if not updates:
            return
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        for pos, length, updated in updates:
            cursor.setPosition(pos)
            cursor.setPosition(pos + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.setCharFormat(updated)
        cursor.endEditBlock()

    def _layout_markdown_page(self):
        if not getattr(self, '_markdown', False):
            return
        from codepulse.desktop.chat.desktop_markdown import READING_WIDTH
        viewport_width = self.viewport().width()
        style = self.document().rootFrame().frameFormat()
        side = max(20, (viewport_width - READING_WIDTH) / 2)
        if (style.leftMargin(), style.topMargin()) != (side, 36):
            style.setLeftMargin(side)
            style.setRightMargin(side)
            style.setTopMargin(36)
            style.setBottomMargin(40)
            self.document().rootFrame().setFrameFormat(style)
        if getattr(self, '_live_resize', False):
            return
        if getattr(self, '_markdown_layout_width', None) != viewport_width:
            self._markdown_layout_width = viewport_width
            avail_width = max(48.0, float(viewport_width) - side * 2 - 12.0)
            self._fit_markdown_images(avail_width)
            if getattr(self, '_has_markdown_tables', True):
                root = self.document().rootFrame()
                if any(isinstance(c, QTextTable) for c in root.childFrames()):
                    from codepulse.desktop.chat.desktop_markdown import refresh_markdown_frames
                    refresh_markdown_frames(root, avail_width=avail_width)

    def wheelEvent(self, event):
        """预览是成品视图，Ctrl+滚轮不该改字号。

        QTextBrowser 把 Ctrl+滚轮内建成了 zoomIn/zoomOut：它只改
        `defaultFont` 的点大小，而正文每个 run 都被 `_apply_font_attrs` 钉了
        像素字号——于是缩放只落在表格、行距、列表符号这些没钉死的部分，
        同一篇文档一半变大一半不动，排版比例全乱。字号由面板宽度和设置决定，
        不该滚一下就变。
        """
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            event.accept()
            return
        super().wheelEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_markdown_page()
        overlay = getattr(self, '_scrollbar_overlay', None)
        if overlay is not None:
            overlay.sync()

    def paintEvent(self, event):
        dirty = event.rect()
        if getattr(self, '_markdown', False) and self._code_frames:
            from bisect import bisect_left
            from codepulse.desktop.chat.desktop_markdown import CODE_RADIUS
            doc = self.document()
            layout = doc.documentLayout()
            offset_x = self.horizontalScrollBar().value()
            offset_y = self.verticalScrollBar().value()
            dirty_f = QRectF(dirty)
            cache_key = (doc.revision(), self.viewport().width(), doc.defaultFont().key())
            rect_cache = getattr(self, '_code_frame_rect_cache', None)
            if rect_cache is None or rect_cache[0] != cache_key:
                rect_cache = (cache_key, {})
                self._code_frame_rect_cache = rect_cache
            rects = rect_cache[1]
            top_pos = self.cursorForPosition(QPoint(0, max(0, dirty.top()))).block().position()
            bottom_block = self.cursorForPosition(
                QPoint(max(0, self.viewport().width() - 1), max(0, min(self.viewport().height() - 1, dirty.bottom())))
            ).block()
            bottom_pos = bottom_block.position() + bottom_block.length()
            ends = getattr(self, '_code_frame_ends', None)
            blocks = getattr(self, '_code_frame_blocks', None)
            if ends is not None and len(ends) == len(self._code_frames):
                start_idx = max(0, bisect_left(ends, top_pos) - 1)
            else:
                start_idx = 0
            painter = None
            try:
                if blocks is not None and len(blocks) == len(self._code_frames):
                    entries = blocks[start_idx:]
                else:
                    entries = [
                        (f.firstPosition(),
                         doc.findBlock(f.firstPosition()),
                         doc.findBlock(max(f.firstPosition(), f.lastPosition() - 1)),
                         f.frameFormat().padding())
                        for f in self._code_frames[start_idx:]
                    ]
                for fid, b0, b1, pad in entries:
                    if ends is not None and fid > bottom_pos + 2:
                        break
                    base_area = rects.get(fid)
                    if base_area is None:
                        # 用 blockBoundingRect 起止块拼出帧矩形：与 frameBoundingRect 像素一致，
                        # 但不会触发 QTextDocumentLayout 对全篇离屏内容的强制重排。
                        r0 = layout.blockBoundingRect(b0)
                        r1 = r0 if b0 == b1 else layout.blockBoundingRect(b1)
                        base_area = QRectF(
                            r0.left() - pad,
                            r0.top() - pad,
                            r0.width() + 2 * pad,
                            r1.bottom() - r0.top() + 2 * pad,
                        )
                        rects[fid] = base_area
                    area = base_area.translated(-offset_x, -offset_y)
                    if area.intersects(dirty_f):
                        if painter is None:
                            painter = QPainter(self.viewport())
                            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                        # 底与边分开画：边整格落在形状内侧，不再用逻辑半像素内缩。
                        theme.paint_surface(painter, area, CODE_RADIUS,
                                            fill=theme.token_color('field'),
                                            border='border_strong')
            finally:
                if painter is not None:
                    painter.end()
        super().paintEvent(event)
        if not getattr(self, '_markdown', False) or not getattr(self, '_has_block_accents', True):
            return
        # QTextDocument has no one-sided block border. Draw the quote rule and
        # heading separator in document coordinates, including scroll offsets.
        offset_x = self.horizontalScrollBar().value()
        offset_y = self.verticalScrollBar().value()
        layout = self.document().documentLayout()
        from codepulse.desktop.chat.desktop_chat_code import PRIORITY_TIER_PROP
        from codepulse.desktop.chat.desktop_markdown import RULE_BLOCK
        tier_tokens = {'high': 'danger', 'medium': 'warning', 'low': 'faint'}
        clip_top = dirty.top()
        clip_bottom = dirty.bottom()
        block = self.cursorForPosition(QPoint(0, max(0, clip_top))).block()
        with QPainter(self.viewport()) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            while block.isValid():
                bounds = layout.blockBoundingRect(block).translated(-offset_x, -offset_y)
                if bounds.top() > clip_bottom:
                    break
                if bounds.bottom() >= clip_top:
                    style = block.blockFormat()
                    tier = style.property(PRIORITY_TIER_PROP)
                    if style.intProperty(QTextFormat.Property.BlockQuoteLevel):
                        painter.fillRect(QRectF(bounds.left(), bounds.top(), 3, bounds.height()),
                                         theme.token_color('border_strong'))
                    if tier in tier_tokens and block.layout().lineCount() > 0:
                        line = block.layout().lineAt(0)
                        char_font = (block.begin().fragment().charFormat().font().resolve(self.document().defaultFont())
                                     if not block.begin().atEnd() else self.font())
                        metrics = QFontMetricsF(char_font)
                        cap = metrics.capHeight() or metrics.ascent() * .72
                        bar_h = max(12.0, round(cap + 2))
                        center_y = bounds.top() + line.y() + line.ascent() - cap / 2 + 1.0
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color(tier_tokens[tier]))
                        painter.drawRoundedRect(
                            QRectF(bounds.left(), center_y - bar_h / 2, 3.0, bar_h), 1.5, 1.5)
                    elif style.boolProperty(RULE_BLOCK):
                        draw_hairline(painter, bounds.left(), bounds.top(), bounds.right(),
                                      color=theme.token('line_strong'))
                block = block.next()

    def refresh_markdown_colors(self):
        if getattr(self, '_markdown', False):
            from codepulse.desktop.chat.desktop_markdown import READING_WIDTH, markdown_selections, refresh_markdown_frames
            self.setExtraSelections(markdown_selections(self.document()))
            # token 颜色是按主题取的，切档后整篇代码块要重染。
            self._code_highlighter.rehighlight()
            viewport_width = self.viewport().width()
            side = max(20, (viewport_width - READING_WIDTH) / 2)
            avail_width = max(48.0, float(viewport_width) - side * 2 - 12.0)
            refresh_markdown_frames(self.document().rootFrame(), avail_width=avail_width)
            self.viewport().update()

    def loadResource(self, resource_type, url):
        # The source itself is already read by the bounded workspace reader.
        # Do not fetch resources referenced by generated or imported documents.
        return None


class WorkspaceFileModel(QFileSystemModel):
    """Use the same small outline icons on every platform."""

    def __init__(self, parent):
        super().__init__(parent)
        self.dark = theme.is_dark()
        self.icons = {}

    def path_icon(self, path, directory=False, *, expanded=False):
        if directory:
            kind = "folder_open" if expanded else "folder_closed"
        else:
            # 后缀 → 图标种类由 desktop_file_icons 统一判定，产物卡片用的是同一份。
            kind = file_icon_kind(path)
        color = theme.token("ink_soft")
        key = (kind, color, self.parent().devicePixelRatioF())
        if key not in self.icons:
            self.icons[key] = icon(kind, color, key[2], size=16)
        return self.icons[key]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and index.column() == 0 and role == Qt.ItemDataRole.DecorationRole:
            tree = getattr(self.parent(), 'tree', None)
            expanded = tree is not None and tree.isExpanded(index)
            return self.path_icon(self.filePath(index), self.isDir(index), expanded=expanded)
        return super().data(index, role)


class _PaneHeaderBar(QWidget):
    """Uniform workbench pane header with a refined 1-physical-pixel hairline."""

    def __init__(self, parent=None, *, height=42, token='sidebar_border',
                 dark_alpha=175, light_alpha=190, bg_token=None, on_resize=None):
        super().__init__(parent)
        self._hairline_token = token
        self._dark_alpha = dark_alpha
        self._light_alpha = light_alpha
        self._bg_token = bg_token
        self._on_resize = on_resize
        if height is not None:
            self.setFixedHeight(height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._on_resize is not None:
            self._on_resize()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if self._bg_token and not theme.animation_enabled():
                token = self._bg_token() if callable(self._bg_token) else self._bg_token
                painter.fillRect(event.rect(), theme.token_color(token))
            ratio = painter.device().devicePixelRatioF() or 1.0
            color = QColor(theme.token_color(self._hairline_token))
            color.setAlpha(self._dark_alpha if theme.is_dark() else self._light_alpha)
            draw_hairline(painter, 0, self.height() - 1 / ratio, self.width(), color=color)


class _FilterCapsule(QFrame):
    """Self-painted crisp pill search capsule with leading icon, balanced margins, and vector clear button."""

    def __init__(
        self,
        icon_label: QLabel | None,
        line_edit: QLineEdit,
        parent=None,
        *,
        on_focus_change=None,
        height: int = 30,
        scaled: bool = False,
    ):
        super().__init__(parent)
        self._line_edit = line_edit
        self._on_focus_change = on_focus_change
        self._base_height = height
        self._scaled = scaled
        self._hovered = False
        self._focused = line_edit.hasFocus()
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setProperty('focused', self._focused)
        self.setCursor(Qt.CursorShape.IBeamCursor)
        if not scaled:
            self.setProperty(ABSOLUTE_TEXT, True)
            self.setFixedHeight(height)
            line_edit.setProperty(ABSOLUTE_TEXT, True)
        else:
            set_ui_height(self, height)

        if icon_label is None:
            icon_label = QLabel(self)
            icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        else:
            icon_label.setParent(self)
        self.icon_label = icon_label
        icon_sz = typography.ui_px(13) if scaled else 13
        self.icon_label.setFixedSize(icon_sz, icon_sz)
        self.icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        line_edit.setParent(self)
        line_edit.setProperty('filterCapsuleInput', True)
        line_edit.setClearButtonEnabled(False)
        line_edit.setFrame(False)
        line_edit.setTextMargins(2, 0, 2, 0)

        self.clear_button = QPushButton(self)
        self.clear_button.setObjectName('workspaceFilterClear')
        self.clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clear_button.setToolTip('清除')
        self.clear_button.setAccessibleName('清除筛选')
        clr_sz = typography.ui_px(18) if scaled else 18
        self.clear_button.setFixedSize(clr_sz, clr_sz)
        if not scaled:
            self.clear_button.setProperty(ABSOLUTE_TEXT, True)
        self.clear_button.clicked.connect(self._clear_input)
        self.clear_button.setVisible(bool(line_edit.text()))

        row = QHBoxLayout(self)
        row.setContentsMargins(11, 1, 6, 1)
        row.setSpacing(6)
        row.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(line_edit, 1)
        row.addWidget(self.clear_button, 0, Qt.AlignmentFlag.AlignVCenter)

        line_edit.installEventFilter(self)
        line_edit.textChanged.connect(self._on_text_changed)
        self.sync_theme()

    def _clear_input(self) -> None:
        self._line_edit.clear()
        self._line_edit.setFocus(Qt.FocusReason.MouseFocusReason)

    def _on_text_changed(self, text: str) -> None:
        self.clear_button.setVisible(bool(text))

    def _font_spec(self) -> tuple[QFont, str]:
        families = tuple(dict.fromkeys(('Google Sans Code', 'Segoe UI', 'Noto Sans SC', 'Microsoft YaHei UI', *UI_FONT_STACK)))
        font = text_font(12, family=families[0], families=families, scaled=self._scaled)
        typography.apply_font_weight(font, 400)
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        css_families = ', '.join(f"'{name}'" for name in families)
        return font, css_families

    def sync_theme(self) -> None:
        dark = theme.is_dark()
        dpr = self.devicePixelRatioF() or 1.0
        font, css_families = self._font_spec()
        self._line_edit.setFont(font)
        if self._scaled:
            icon_sz = typography.ui_px(13)
            clr_sz = typography.ui_px(18)
            self.icon_label.setFixedSize(icon_sz, icon_sz)
            self.clear_button.setFixedSize(clr_sz, clr_sz)
        else:
            icon_sz = 13
            clr_sz = 18
        theme.style_widget(self, 'QFrame { background:transparent; border:0; }')
        ink = theme.token('ink')
        hover_bg = 'rgba(255,255,255,0.10)' if dark else 'rgba(0,0,0,0.07)'
        pressed_bg = 'rgba(255,255,255,0.16)' if dark else 'rgba(0,0,0,0.12)'
        font_px = typography.ui_px(12) if self._scaled else 12
        self._line_edit.setStyleSheet(
            f'QLineEdit {{ background:transparent; border:0; border-radius:0; padding:0;'
            f' color:{ink}; font-family:{css_families}; font-size:{font_px}px; font-weight:400; }}'
            f'QLineEdit:focus {{ background:transparent; border:0; }}'
        )
        pal = self._line_edit.palette()
        pal.setColor(QPalette.ColorRole.PlaceholderText, QColor('#74747a' if dark else '#8e8e93'))
        self._line_edit.setPalette(pal)

        rad = clr_sz // 2
        self.clear_button.setStyleSheet(
            f'QPushButton#workspaceFilterClear {{ background:transparent; border:0; border-radius:{rad}px; padding:0; }}'
            f'QPushButton#workspaceFilterClear:hover {{ background:{hover_bg}; }}'
            f'QPushButton#workspaceFilterClear:pressed {{ background:{pressed_bg}; }}'
        )
        icon_color = theme.token('ink_soft' if (self._focused or self._hovered) else 'faint')
        self.icon_label.setPixmap(icon_pixmap('search', icon_color, dpr, size=icon_sz))
        clr_glyph_sz = max(9, clr_sz - 8)
        self.clear_button.setIcon(icon('close', theme.token('muted'), dpr, size=clr_glyph_sz))
        self.clear_button.setIconSize(QSize(clr_glyph_sz, clr_glyph_sz))
        self.update()

    def paintEvent(self, event):
        dark = theme.is_dark()
        outer = QRectF(self.rect())
        pill = outer.adjusted(1.0, 1.0, -1.0, -1.0)
        pill_r = pill.height() / 2.0
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self._focused:
                halo = QColor(91, 141, 239, 28) if dark else QColor(0, 0, 0, 12)
                theme.paint_surface(painter, outer, outer.height() / 2.0, fill=halo, border=None)
                fill = theme.token_color('hover') if dark else QColor('#ffffff')
                border = QColor('#454b5c') if dark else QColor(0, 0, 0, 68)
            elif self._hovered:
                fill = theme.token_color('hover') if dark else QColor('#ededf0')
                border = theme.token_color('border_strong') if dark else QColor(0, 0, 0, 36)
            else:
                fill = theme.token_color('sidebar') if dark else QColor('#f4f4f6')
                border = theme.token_color('border') if dark else QColor(0, 0, 0, 22)
            theme.paint_surface(painter, pill, pill_r, fill=fill, border=border)

    def enterEvent(self, event):
        super().enterEvent(event)
        if not self._hovered:
            self._hovered = True
            self.sync_theme()

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.sync_theme()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        if self._hovered:
            self._hovered = False
            self.sync_theme()

    def hideEvent(self, event):
        if self._hovered:
            self._hovered = False
            self.sync_theme()
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) and not self._hovered:
            self._hovered = True
            self.sync_theme()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._hovered = False
            self.sync_theme()
        return super().event(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange:
            self.sync_theme()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._line_edit.setFocus(Qt.FocusReason.MouseFocusReason)
        super().mousePressEvent(event)

    def eventFilter(self, watched, event):
        if watched is self._line_edit and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            focused = event.type() == QEvent.Type.FocusIn
            if self._focused != focused:
                self._focused = focused
                self.setProperty('focused', focused)
                self.sync_theme()
                if callable(self._on_focus_change):
                    self._on_focus_change(focused)
        return super().eventFilter(watched, event)


class _HairlineSplitterGrip(QWidget):
    """Zero-gap overlay grip painting a 1-physical-pixel divider along the seam."""

    GRIP_EXTENT = 6

    def __init__(self, splitter):
        super().__init__(None)
        self._splitter = splitter
        self._seam_offset = self.GRIP_EXTENT // 2
        self._drag_origin = None
        self._drag_start = 0
        self.setCursor(Qt.CursorShape.SplitHCursor)
        self.hide()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        horizontal = self._splitter.orientation() == Qt.Orientation.Horizontal
        self._drag_origin = event.globalPosition().x() if horizontal else event.globalPosition().y()
        sizes = self._splitter.sizes()
        self._drag_start = sizes[0] if sizes else 0
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_origin is None:
            super().mouseMoveEvent(event)
            return
        horizontal = self._splitter.orientation() == Qt.Orientation.Horizontal
        pos = event.globalPosition().x() if horizontal else event.globalPosition().y()
        self._splitter.moveSplitter(self._drag_start + round(pos - self._drag_origin), 1)
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._drag_origin is not None:
            self._drag_origin = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            ratio = painter.device().devicePixelRatioF() or 1.0
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            line_w = 1.0 / ratio
            if self._splitter.orientation() == Qt.Orientation.Horizontal:
                x = round((float(self._seam_offset) - line_w / 2.0) * ratio) / ratio
                x = max(0.0, min(float(self.width()) - line_w, x))
                rect = QRectF(x, 0.0, line_w, float(self.height()))
            else:
                y = round((float(self._seam_offset) - line_w / 2.0) * ratio) / ratio
                y = max(0.0, min(float(self.height()) - line_w, y))
                rect = QRectF(0.0, y, float(self.width()), line_w)
            # 整条同色同宽、两端不渐隐：之前走 `_hairline_fade`，改了底盘色之后
            # 渐隐到的两头直接融进 #08090c，用户截图里就是"这条线两端变浅"。
            # 静息色与主分隔（`WorkspaceEdge`）共用 `canvas_border`：不压低 alpha，
            # 与主画布外框保持同档克制的 1 物理像素细线。
            painter.fillRect(rect, WorkspaceEdge._idle_color())


class _HairlineSplitterHandle(QSplitterHandle):
    """1-physical-pixel splitter handle fallback when handleWidth > 0."""

    def paintEvent(self, event):
        splitter = self.splitter()
        if splitter is None or splitter.handleWidth() <= 0 or self.width() <= 0 or self.height() <= 0:
            return
        if self.orientation() != Qt.Orientation.Horizontal:
            with QPainter(self) as painter:
                color = QColor(theme.token_color('sidebar_border'))
                color.setAlpha(175 if theme.is_dark() else 190)
                draw_hairline(painter, 0, 0, self.width(), color=color)
            return
        with QPainter(self) as painter:
            ratio = painter.device().devicePixelRatioF() or 1.0
            color = QColor(theme.token_color('sidebar_border'))
            color.setAlpha(155 if theme.is_dark() else 175)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            line_w = 1.0 / ratio
            x = round(((float(self.width()) - line_w) / 2.0) * ratio) / ratio
            painter.fillRect(QRectF(x, 0.0, line_w, float(self.height())), color)


class _HairlineSplitter(QSplitter):
    """Splitter with a zero-width seam and an overlay grip so adjacent panes never leave a gap."""

    def __init__(self, orientation=Qt.Orientation.Horizontal, parent=None):
        super().__init__(orientation, parent)
        self.setHandleWidth(0)
        self._watched_panes = ()
        self._grip = _HairlineSplitterGrip(self)
        self._grip.setParent(self)
        self.splitterMoved.connect(self._sync_grip)

    def createHandle(self):
        return _HairlineSplitterHandle(self.orientation(), self)

    def setOrientation(self, orientation):
        super().setOrientation(orientation)
        self._sync_grip()

    def setSizes(self, sizes):
        super().setSizes(sizes)
        self._sync_grip()

    def _attach_pane_watchers(self):
        panes = tuple(self.widget(i) for i in range(min(2, self.count())))
        if panes == self._watched_panes:
            return
        for pane in self._watched_panes:
            if pane is not None and pane not in panes:
                pane.removeEventFilter(self)
        for pane in panes:
            if pane is not None and pane not in self._watched_panes:
                pane.installEventFilter(self)
        self._watched_panes = panes

    def childEvent(self, event):
        if event.child() is getattr(self, '_grip', None):
            QFrame.childEvent(self, event)
            return
        super().childEvent(event)
        if event.type() in (QEvent.Type.ChildAdded, QEvent.Type.ChildPolished, QEvent.Type.ChildRemoved):
            self._sync_grip()

    def event(self, event):
        result = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            self._sync_grip()
        return result

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide):
            if watched in self._watched_panes:
                self._sync_grip()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_grip()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_grip()

    def _sync_grip(self, *_):
        self._attach_pane_watchers()
        if self.count() < 2 or self.width() <= 0 or self.height() <= 0:
            self._grip.hide()
            return
        first, second = self.widget(0), self.widget(1)
        if first.isHidden() or second.isHidden():
            self._grip.hide()
            return
        extent = self._grip.GRIP_EXTENT
        if self.orientation() == Qt.Orientation.Horizontal:
            seam = second.x()
            gx = max(0, min(self.width() - extent, seam - extent // 2))
            target = QRect(gx, 0, min(extent, self.width()), self.height())
            offset = seam - gx
            cursor = Qt.CursorShape.SplitHCursor
        else:
            seam = second.y()
            gy = max(0, min(self.height() - extent, seam - extent // 2))
            target = QRect(0, gy, self.width(), min(extent, self.height()))
            offset = seam - gy
            cursor = Qt.CursorShape.SplitVCursor
        if self._grip.cursor().shape() != cursor:
            self._grip.setCursor(cursor)
        offset_changed = self._grip._seam_offset != offset
        self._grip._seam_offset = offset
        if self._grip.geometry() != target:
            self._grip.setGeometry(target)
        elif offset_changed:
            self._grip.update()
        if not self._grip.isVisible():
            self._grip.show()
        self._grip.raise_()


class _ChangesPromptPage(QWidget):
    """Empty/unselected state for Changes view with an inline header when sidebar is hidden."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self._owner = owner
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.header = _PaneHeaderBar(self, height=42)
        self.header.setObjectName('workspaceChangesEmptyHeader')
        head = QHBoxLayout(self.header)
        head.setContentsMargins(14, 0, 12, 0)
        head.setSpacing(6)
        self.header_title = QLabel('文件变更', self.header)
        self.header_title.setObjectName('workspaceFilesTitle')
        head.addWidget(self.header_title, 1)
        self.refresh_button = owner._tool('refresh', '刷新变更', owner.refresh, head)
        self.header.hide()
        layout.addWidget(self.header)

        center = QWidget(self)
        col = QVBoxLayout(center)
        col.setContentsMargins(20, 20, 20, 20)
        col.setSpacing(8)
        col.addStretch(1)
        self.badge = WorkbenchEmptyIllustration('changes', center)
        col.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignHCenter)
        self.title_label = QLabel('暂无文件变更', center)
        self.title_label.setObjectName('workspaceChangesEmptyTitle')
        self.title_label.setFont(navigation_font(13, 400))
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setWordWrap(True)
        col.addWidget(self.title_label)
        col.addStretch(1)
        layout.addWidget(center, 1)
        self.sync_theme()

    def set_state(self, text, *, show_header, tool_tip=''):
        self.header.setVisible(bool(show_header))
        self.title_label.setText(text)
        self.setToolTip(tool_tip)

    def sync_theme(self):
        self.badge.update()


class WorkspaceFiles(QWidget):
    """Full-width, live project tree; opening a file creates a preview tab."""
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.setObjectName('workspaceFiles')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        header = _PaneHeaderBar(self, height=42)
        header.setObjectName('workspaceFilesHeader')
        head = QHBoxLayout(header)
        head.setContentsMargins(14, 0, 12, 0)
        head.setSpacing(8)
        self._project_icon = QLabel(header)
        self._project_icon.setFixedSize(16, 16)
        head.addWidget(self._project_icon)
        self.project_title = CrispTextLabel('项目文件', header)
        self.project_title.setObjectName('workspaceFilesTitle')
        self.project_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        head.addWidget(self.project_title, 1)
        self.filter_button = owner._tool('search', '筛选 · Ctrl+F', self.toggle_find, head)
        self.collapse_button = owner._tool('collapse_all', '全部折叠', self._collapse_all, head)
        layout.addWidget(header)

        self._search_wrap = QWidget(self)
        search_row = QHBoxLayout(self._search_wrap)
        search_row.setContentsMargins(10, 7, 10, 5)
        search_row.setSpacing(0)
        self.search = QLineEdit(self._search_wrap)
        self.search.setObjectName('workspaceFilesFilter')
        self.search.setPlaceholderText('筛选文件名…')
        self._search_box = _FilterCapsule(None, self.search, self._search_wrap, scaled=True)
        self._search_box.setObjectName('workspaceFilesFilterBox')
        search_row.addWidget(self._search_box, 1)
        self._search_wrap.hide()
        layout.addWidget(self._search_wrap)

        self.file_model = WorkspaceFileModel(self)
        self.file_model.setReadOnly(True)
        self.file_model.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden)
        self.file_model.setOption(QFileSystemModel.Option.DontUseCustomDirectoryIcons, True)
        self.tree = WorkspaceTree(row_height=30)
        self.tree.setObjectName('workspaceFullTree')
        self.tree.setModel(self.file_model)
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(20)
        self.tree.setIconSize(QSize(16, 16))
        self.tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tree.setContentsMargins(0, 4, 0, 6)
        for column in range(1, 4):
            self.tree.hideColumn(column)
        self.tree.clicked.connect(self._open)
        self.tree.activated.connect(self._open)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.expanded.connect(lambda index: self.file_model.dataChanged.emit(index, index))
        self.tree.collapsed.connect(lambda index: self.file_model.dataChanged.emit(index, index))
        self.search.textChanged.connect(self._filter)
        self.file_model.setNameFilterDisables(False)
        body = QWidget(self)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(8, 6, 8, 6)
        body_layout.setSpacing(0)
        body_layout.addWidget(self.tree, 1)
        layout.addWidget(body, 1)
        if not hasattr(owner, "code_find"):
            self.find_shortcut = QShortcut(QKeySequence('Ctrl+F'), self, activated=self.find)
            self.find_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.root = None
        self.sync_theme()

    def sync_theme(self):
        nav_font = navigation_font(13, 500)
        self.project_title.setFont(nav_font)
        self.tree.setFont(nav_font)
        self._project_icon.setPixmap(icon_pixmap('folder_open', theme.token('ink_soft'), self.devicePixelRatioF(), size=15))
        if hasattr(self, '_search_box'):
            self._search_box.sync_theme()
        self.file_model.icons.clear()
        self.file_model.dark = theme.is_dark()
        self.tree.viewport().update()

    def _collapse_all(self):
        self.tree.collapseAll()

    def toggle_find(self):
        if self._search_wrap.isVisible():
            self.search.clear()
            self._search_wrap.hide()
        else:
            self.find()

    def find(self):
        self._search_wrap.show()
        self.search.setFocus()

    def _filter(self, text):
        self.file_model.setNameFilters(['*' + text + '*'] if text.strip() else [])

    def sync_project(self, root):
        if self.root != root:
            self.root = root
            self.project_title.setText(Path(root).name or str(root))
            self.project_title.setToolTip(str(root))
            preview = getattr(self.owner, "_html_preview_page", None)
            if preview is not None:
                preview.root = root
            self.search.clear()
            self.tree.setRootIndex(self.file_model.setRootPath(str(root)))

    def _open(self, index):
        if index.isValid() and not self.file_model.isDir(index):
            self.owner.open_file(self.file_model.filePath(index))

    def _menu(self, point):
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl
        index = self.tree.indexAt(point)
        path = Path(self.file_model.filePath(index)) if index.isValid() else self.root
        if path is None:
            return
        from codepulse.glass.controls import GlassSessionPopup
        entries = []
        if path.is_file():
            entries += [{'title': '打开文件', 'callback': lambda: self.owner.open_file(path)},
                        {'title': '加入对话',
                         'callback': lambda: self.owner.host._add_files([str(path)])}]
        entries += [
            {'title': '复制路径', 'callback': lambda: QApplication.clipboard().setText(str(path))},
            {'title': '在文件管理器中打开', 'callback': lambda: QDesktopServices.openUrl(
                QUrl.fromLocalFile(str(path if path.is_dir() else path.parent)))},
            (None, None),
            {'title': '筛选文件…', 'callback': self.find},
            {'title': '折叠所有文件夹', 'callback': self.tree.collapseAll},
        ]
        # 和 ⋯ 菜单同一套白色圆角弹层：原生 QMenu 在深色工作台里是黑底直角。
        menu = GlassSessionPopup(self, entries, width=None, compact=True)
        menu.setObjectName('workspaceTreeMenu')
        anchor = self.tree.viewport().mapToGlobal(point)
        screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
        bounds = screen.availableGeometry()
        # 卡面落在光标处（与原生 QMenu 一致）：坐标按窗口矩形算，先把弹窗自带的
        # POPUP_MARGIN 透明投影环从锚点坐标里减掉，再按卡面 4px 边距夹进屏幕。
        menu.move(min(max(bounds.left()+4-POPUP_MARGIN, anchor.x()-POPUP_MARGIN),
                      max(bounds.left()+4-POPUP_MARGIN, bounds.right()+POPUP_MARGIN-4-menu.width())),
                  min(max(bounds.top()+4-POPUP_MARGIN, anchor.y()-POPUP_MARGIN),
                      max(bounds.top()+4-POPUP_MARGIN, bounds.bottom()+POPUP_MARGIN-4-menu.height())))
        menu.show()


class _TabEdgeFadeOverlay(QWidget):
    """Non-interactive edge fade + subtle overflow hairline over scrollable tabs."""

    def __init__(self, viewport):
        super().__init__(viewport)
        self._viewport = viewport
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)

    def paintEvent(self, event):
        vp = self._viewport
        scroll_x = vp._scroll_x
        max_scroll = vp._max_scroll
        has_left = scroll_x > 0
        has_right = scroll_x < max_scroll
        if not has_left and not has_right:
            return
        w, h = self.width(), self.height()
        if w <= 2 or h <= 2:
            return
        fade_w = min(typography.ui_px(24), max(12, w // 5))
        bg = QColor(theme.token_color(workspace_bg_token()))
        animated = theme.animation_enabled()
        sep = QColor(theme.token_color('border_strong' if theme.is_dark() else 'border'))
        sep.setAlpha(175 if theme.is_dark() else 205)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            if has_left:
                if not animated:
                    grad = QLinearGradient(0.0, 0.0, float(fade_w), 0.0)
                    c0 = QColor(bg); c0.setAlpha(255)
                    c1 = QColor(bg); c1.setAlpha(215)
                    c2 = QColor(bg); c2.setAlpha(0)
                    grad.setColorAt(0.0, c0)
                    grad.setColorAt(0.4, c1)
                    grad.setColorAt(1.0, c2)
                    painter.fillRect(QRectF(0.0, 0.0, float(fade_w), float(h)), grad)
                painter.fillRect(QRectF(0.0, 5.0, 1.0, max(2.0, h - 10.0)), sep)
            if has_right and not animated:
                grad = QLinearGradient(float(w - fade_w), 0.0, float(w), 0.0)
                c0 = QColor(bg); c0.setAlpha(0)
                c1 = QColor(bg); c1.setAlpha(215)
                c2 = QColor(bg); c2.setAlpha(255)
                grad.setColorAt(0.0, c0)
                grad.setColorAt(0.6, c1)
                grad.setColorAt(1.0, c2)
                painter.fillRect(QRectF(float(w - fade_w), 0.0, float(fade_w), float(h)), grad)


class _TabStripViewport(QWidget):
    """Horizontally scrollable viewport keeping every WorkbenchTab at full natural width."""

    def __init__(self, tabs: WorkbenchTabs, parent=None):
        super().__init__(parent)
        self.tabs = tabs
        self._scroll_x = 0
        self._max_scroll = 0
        self._overflowing = False
        self._on_overflow_changed = None
        self._syncing = False
        self.tabs.setParent(self)
        self._fade_overlay = _TabEdgeFadeOverlay(self)
        self._fade_overlay.raise_()
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.tabs.currentChanged.connect(self._on_current_changed)
        self.sync_layout(ensure_current=False)

    def set_overflow_callback(self, callback):
        self._on_overflow_changed = callback
        if callback is not None:
            callback(self._overflowing)

    def _tab_height(self):
        return typography.ui_px(28)

    def _content_width(self):
        return sum(self.tabs.tabSizeHint(i).width() for i in range(self.tabs.count()))

    def sizeHint(self):
        return QSize(self._content_width(), self._tab_height())

    def minimumSizeHint(self):
        return QSize(min(self._content_width(), typography.ui_px(72)), self._tab_height())

    def _apply_scroll(self):
        self._scroll_x = max(0, min(int(round(self._scroll_x)), self._max_scroll))
        if self.tabs.x() != -self._scroll_x or self.tabs.y() != 0:
            self.tabs.move(-self._scroll_x, 0)
        self._fade_overlay.setGeometry(self.rect())
        self._fade_overlay.raise_()
        self._fade_overlay.update()

    def ensure_tab_visible(self, index: int):
        if not (0 <= index < self.tabs.count()):
            return
        vp_w = self.width()
        if vp_w <= 0:
            return
        self._max_scroll = max(0, self.tabs.width() - vp_w)
        rect = self.tabs.tabRect(index)
        if rect.width() <= 0:
            return
        fade_pad = typography.ui_px(20)
        left_pad = fade_pad if index > 0 else 0
        right_pad = fade_pad if index < self.tabs.count() - 1 else 0
        need_left = rect.left() - left_pad
        need_right = rect.right() + 1 + right_pad
        if rect.width() + left_pad + right_pad > vp_w:
            if rect.right() + 1 > self._scroll_x + vp_w:
                self._scroll_x = rect.right() + 1 - vp_w
            elif rect.left() < self._scroll_x:
                self._scroll_x = rect.left()
        else:
            if need_right > self._scroll_x + vp_w:
                self._scroll_x = need_right - vp_w
            elif need_left < self._scroll_x:
                self._scroll_x = need_left
        self._apply_scroll()

    def _on_current_changed(self, index: int):
        self.ensure_tab_visible(index)

    def sync_layout(self, *, ensure_current: bool = False):
        if self._syncing:
            return
        overflow_notify = None
        self._syncing = True
        try:
            total_w = self._content_width()
            h = self._tab_height()
            size_changed = (self.tabs.width() != total_w or self.tabs.height() != h
                            or self.height() != h)
            if self.tabs.width() != total_w or self.tabs.height() != h:
                self.tabs.setFixedSize(total_w, h)
            if self.height() != h or self.minimumHeight() != h or self.maximumHeight() != h:
                self.setFixedHeight(h)
            if size_changed:
                self.updateGeometry()
            self._max_scroll = max(0, total_w - self.width())
            if ensure_current:
                self.ensure_tab_visible(self.tabs.currentIndex())
            else:
                self._apply_scroll()
            overflowing = self._max_scroll > 0
            if overflowing != self._overflowing:
                self._overflowing = overflowing
                overflow_notify = overflowing
        finally:
            self._syncing = False
        if overflow_notify is not None and self._on_overflow_changed is not None:
            self._on_overflow_changed(overflow_notify)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_layout(ensure_current=True)

    def wheelEvent(self, event):
        if self._max_scroll <= 0:
            event.ignore()
            return
        pixel = event.pixelDelta()
        angle = event.angleDelta()
        if pixel.x():
            step = pixel.x()
        elif angle.x():
            step = round(angle.x() / 3.0)
        elif angle.y():
            step = round(angle.y() / 3.0)
        else:
            event.ignore()
            return
        before = self._scroll_x
        self._scroll_x = max(0, min(self._scroll_x - step, self._max_scroll))
        if self._scroll_x != before:
            self._apply_scroll()
            self.tabs._refresh_hover_from_cursor()
        event.accept()


class WorkbenchTabs(QTabBar):
    LIGHT_SELECTED_FILL = '#f3f3f5'

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hovered_tab = -1
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)

    def _viewport(self):
        parent = self.parentWidget()
        return parent if isinstance(parent, _TabStripViewport) else None

    def wheelEvent(self, event):
        viewport = self._viewport()
        if viewport is not None:
            viewport.wheelEvent(event)
            return
        event.ignore()

    def tooltip_anchor_rect(self, pos=None):
        """按当前命中的单个页签胶囊定位提示气泡，并裁在可见标签视口内。"""
        index = self.tabAt(pos) if pos is not None else self._hovered_tab
        if not (0 <= index < self.count()):
            return self.rect()
        rect = self.tabRect(index).adjusted(0, 0, -2, 0)
        viewport = self._viewport()
        if viewport is not None:
            visible = QRect(self.mapFromParent(QPoint(0, 0)), viewport.size())
            clipped = rect.intersected(visible)
            if not clipped.isEmpty():
                rect = clipped
        return rect

    def _hover_tab_from_cursor(self):
        viewport = self._viewport()
        if viewport is not None:
            if not viewport.rect().contains(viewport.mapFromGlobal(QCursor.pos())):
                return -1
        pos = self.mapFromGlobal(QCursor.pos())
        if not self.rect().contains(pos):
            return -1
        return self.tabAt(pos)

    def _refresh_hover_from_cursor(self):
        hovered = self._hover_tab_from_cursor()
        if hovered != self._hovered_tab:
            previous, self._hovered_tab = self._hovered_tab, hovered
            self.sync_close_buttons()
            for index in (previous, hovered):
                if 0 <= index < self.count():
                    self.update(self.tabRect(index))

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove,
                    QEvent.Type.HoverLeave, QEvent.Type.Hide):
            if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
                hovered = self.tabAt(event.position().toPoint())
            elif kind == QEvent.Type.HoverLeave:
                # 指针移进页签自带的 × 子按钮时 QTabBar 会收到 HoverLeave；
                # 只要指针还落在该页签的可见关闭按钮上，就保持页签悬停态不闪烁。
                tab = self._hover_tab_from_cursor()
                btn = self.tabButton(tab, QTabBar.ButtonPosition.RightSide) if tab >= 0 else None
                hovered = tab if (btn is not None and btn.isVisible() and btn.underMouse()) else -1
            else:
                hovered = -1
            if hovered != getattr(self, '_hovered_tab', -1):
                previous, self._hovered_tab = self._hovered_tab, hovered
                self.sync_close_buttons()
                for index in (previous, hovered):
                    if 0 <= index < self.count():
                        self.update(self.tabRect(index))
        return super().event(event)

    def _layout_close_buttons(self):
        compact_min = typography.ui_px(52)
        for index in range(self.count()):
            close = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if close is None:
                continue
            rect = QRectF(self.tabRect(index)).adjusted(0, 0, -2, 0)
            if rect.width() <= 0 or rect.height() <= 0:
                continue
            if rect.width() < compact_min:
                x = round(rect.center().x() - close.width() / 2)
            else:
                x = round(rect.right() - close.width() - 3)
            y = round(rect.center().y() - close.height() / 2)
            if close.x() != x or close.y() != y:
                close.move(x, y)

    def sync_close_buttons(self):
        for index in range(self.count()):
            close = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if close is not None:
                close.setVisible(index == self._hovered_tab)
        self._layout_close_buttons()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_close_buttons()

    def tabInserted(self, index):
        super().tabInserted(index)
        viewport = self._viewport()
        if viewport is not None:
            viewport.sync_layout(ensure_current=True)

    def tabRemoved(self, index):
        super().tabRemoved(index)
        viewport = self._viewport()
        if viewport is not None:
            viewport.sync_layout(ensure_current=False)

    def tabLayoutChange(self):
        super().tabLayoutChange()
        self._layout_close_buttons()
        viewport = self._viewport()
        if viewport is not None:
            viewport.sync_layout(ensure_current=False)

    def minimumTabSizeHint(self, index):
        return self.tabSizeHint(index)

    def sizeHint(self):
        from codepulse.desktop.theme.desktop_typography import ui_px
        total_w = sum(self.tabSizeHint(i).width() for i in range(self.count()))
        return QSize(total_w, ui_px(28))

    def tabSizeHint(self, index):
        from codepulse.desktop.theme.desktop_typography import ui_px
        # 按各自标题字数自适应，保持完整可读宽度而不被压缩裁字；预留右侧关闭按钮槽位
        # 避免悬停时文字右边界骤退 14px，长标题上限 156px，超出视口宽度时平滑横向滚动。
        text_w = QFontMetricsF(workbench_ui_font(12.5)).horizontalAdvance(self.tabText(index))
        right_reserve = ui_px(25)
        natural = math.ceil(ui_px(27) + text_w + right_reserve)
        return QSize(max(ui_px(64), min(natural, ui_px(156))), ui_px(28))

    def paintEvent(self, event):
        # Native labels center short titles across a wide tab and paint a torn
        # edge at overflow. Keep icon and title together on the capsule pill.
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setClipRect(event.rect())
            # 只画与脏区相交的页签：动态壁纸模式下每帧都会路过这里，标签多时
            # 逐枚画图标+渐隐纯属浪费。字体也只取一次。
            font = workbench_ui_font(12.5)
            compact_min = typography.ui_px(52)
            for index in range(self.count()):
                # Keep the painted pill and its contents on the same geometric center.
                # QRect.bottom()/center() lose half a pixel on even-height tabs.
                rect = QRectF(self.tabRect(index)).adjusted(0, 0, -2, 0)
                if not rect.toRect().intersects(event.rect()):
                    continue
                selected = index == self.currentIndex()
                hovered = index == self._hovered_tab
                radius = rect.height() / 2
                if selected or hovered:
                    if not theme.paint_animation_surface(self, painter, rect, radius,
                                                          hover=hovered, pressed=selected):
                        if theme.is_dark():
                            painter.setPen(Qt.PenStyle.NoPen)
                            painter.setBrush(theme.token_color('selected')
                                             if selected else theme.token_color('hover'))
                            painter.drawRoundedRect(rect, radius, radius)
                        else:
                            pill_fill = (QColor(self.LIGHT_SELECTED_FILL)
                                         if selected else theme.token_color('rail_surface'))
                            theme.paint_surface(painter, rect, radius, fill=pill_fill, border=None)
                close = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
                show_close = bool(close is not None and close.isVisible()) or hovered
                if rect.width() < compact_min:
                    if not show_close:
                        self.tabIcon(index).paint(
                            painter, QRectF(rect.center().x() - 8, rect.center().y() - 8, 16, 16).toRect()
                        )
                    continue
                self.tabIcon(index).paint(painter, QRectF(rect.left() + typography.ui_px(7), rect.center().y() - 8, 16, 16).toRect())
                painter.setFont(font)
                painter.setPen(theme.token_color('ink' if selected else 'ink_soft'))
                text_left = rect.left() + typography.ui_px(27)
                close_pad = typography.ui_px(23 if close is not None else 9)
                text_right = rect.right() - close_pad
                text_rect = QRectF(text_left, rect.top(), max(0.0, text_right - text_left), rect.height())
                if text_rect.width() < typography.ui_px(8):
                    continue
                title = self.tabText(index)
                painter.save()
                painter.setClipRect(text_rect, Qt.ClipOperation.IntersectClip)
                overflow = painter.fontMetrics().horizontalAdvance(title) > text_rect.width()
                fade_w = min(typography.ui_px(16), max(4, round(text_rect.width() * 0.45))) if overflow else 0
                typography.draw_sidebar_text(
                    painter, text_rect, title,
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine,
                    fade_width=fade_w)
                painter.restore()


_BAND_DARK_COLORS = {
    'keyword': '#87c4c9',
    'string': '#a3be6c',
    'comment': '#a3be6c',
    'key': '#d8a67c',
    'number': '#e0b480',
    'method': '#e5c890',
    'type': '#8fd4db',
}


def _diff_band_token_formats():
    if theme.is_dark():
        colors = {kind: QColor(color) for kind, color in _BAND_DARK_COLORS.items()}
        colors['body'] = theme.token_color('ink')
        colors['changed_body'] = QColor('#e6edf3')
    else:
        from codepulse.desktop.workspace.desktop_file_preview import code_token_formats
        _, tokens = code_token_formats()
        colors = {kind: style.foreground().color() for kind, style in tokens.items()}
        colors['body'] = colors['changed_body'] = QColor('#1f2328')

    formats = {}
    for kind, color in colors.items():
        style = QTextCharFormat()
        style.setForeground(typography.text_brush(color))
        formats[kind] = style
    return formats


class DiffHighlighter(QSyntaxHighlighter):
    dark = True
    band_mode = False
    # 只着色视口内的块（由 WorkspaceCode.refresh_colors 按首块与行高写入）。
    # 与 CodeHighlighter 同一套节流：4000 行补丁整篇着色会把点击切范围卡住。
    visible_blocks = None
    _HTML_DETECT_RE = re.compile(r'^\s*</?[A-Za-z_?]|</[A-Za-z_][\w:.-]*>|^\s*<!--|^\s*[A-Za-z_][\w:.-]*\s*=\s*["\']')
    _HTML_TAG_RE = re.compile(r'</?[A-Za-z_?][\w:.-]*|\??/?\s*>')
    _HTML_ATTR_RE = re.compile(r'\b[A-Za-z_][\w:.-]*(?=\s*=)')
    _HTML_STR_RE = re.compile(r'"[^"]*"|\'[^\']*\'')
    _HTML_COMMENT_RE = re.compile(r'<!--.*?-->')
    _PREVIEW_HELPERS = None

    @classmethod
    def _preview_helpers(cls):
        if cls._PREVIEW_HELPERS is None:
            from codepulse.desktop.workspace.desktop_file_preview import code_token_formats, format_cjk_runs, tokenize_code_line
            cls._PREVIEW_HELPERS = (code_token_formats, format_cjk_runs, tokenize_code_line)
        return cls._PREVIEW_HELPERS

    def _muted_format(self, mode):
        cached = getattr(self, '_cached_muted_fmt', None)
        if cached is not None and cached[0] == mode:
            return cached[1]
        fmt = QTextCharFormat()
        fmt.setForeground(theme.token_color('muted'))
        self._cached_muted_fmt = (mode, fmt)
        return fmt

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._doc_line_kinds = None
        self._kinds_seq = 0
        self._paint_key = None
        self._painted_blocks = set()

    def set_line_kinds(self, kinds):
        """WorkspaceCode.set_patch 推进来的行类型表；逐块再查 document().property() 会把
        整条 Python 列表重新封送一遍，4000 行补丁的着色就成了平方级。"""
        self._doc_line_kinds = kinds if isinstance(kinds, list) else None
        self._kinds_seq += 1
        self._paint_key = None
        self._painted_blocks.clear()

    def _sync_paint_state(self):
        # 块状态存三引号字符串跨越行（0/1/2），不能像 CodeHighlighter 那样拿 userState
        # 当主题戳；改用「主题 + 行类型批次」为键记录已经着过色的块，滚动时只补新入屏的块。
        key = (theme.current(), theme.overlay_revision(), self._kinds_seq)
        if self._paint_key != key:
            self._paint_key = key
            self._painted_blocks.clear()

    def needs_rehighlight(self, block):
        self._sync_paint_state()
        return block.blockNumber() not in self._painted_blocks

    def mark_rehighlighted(self, block):
        self._painted_blocks.add(block.blockNumber())

    def _document_line_kinds(self):
        if self._doc_line_kinds is not None:
            return self._doc_line_kinds
        kinds = self.document().property('_line_kinds')
        return kinds if isinstance(kinds, list) else None

    def highlightBlock(self, text):
        number = self.currentBlock().blockNumber()
        visible = self.visible_blocks
        if visible is not None and not visible[0] <= number <= visible[1]:
            return
        code_token_formats, format_cjk_runs, tokenize_code_line = self._preview_helpers()

        kinds = self._document_line_kinds() if self.band_mode else None
        kind = kinds[number] if isinstance(kinds, list) and 0 <= number < len(kinds) else None
        mode = theme.current()

        if kind == 'H' or text.startswith(('+++ ', '--- ')):
            self.setFormat(0, len(text), self._muted_format(mode))
            self.setCurrentBlockState(0)
            return
        if kind == '@' or text.startswith('@@'):
            self.setFormat(0, len(text), self._muted_format(mode))
            self.setCurrentBlockState(0)
            return

        code_offset = 0
        is_diff_line = text.startswith(('+', '-'))
        if kind is None and is_diff_line:
            sign_fmt = QTextCharFormat()
            if self.band_mode:
                sign_fmt.setForeground(QColor(0, 0, 0, 0))
            else:
                sign_fmt.setForeground(theme.color(ADDED_COLOR if text[0] == '+' else REMOVED_COLOR))
            self.setFormat(0, 1, sign_fmt)
            code_offset = 1
        elif kind is None and text.startswith(' '):
            code_offset = 1

        if self.band_mode:
            band_theme = mode, theme.overlay_revision()
            if getattr(self, '_band_format_theme', None) != band_theme:
                self._band_formats = _diff_band_token_formats()
                self._band_format_theme = band_theme
            formats = self._band_formats
            if len(text) > code_offset:
                base_kind = 'changed_body' if kind in ('+', '-') or is_diff_line else 'body'
                self.setFormat(code_offset, len(text) - code_offset, formats[base_kind])
        else:
            if getattr(self, '_format_theme', None) != mode:
                self._format_theme, self._formats = code_token_formats()
            formats = self._formats

        body = text[code_offset:]
        if not theme.is_dark():
            # Soften plain CJK text in light theme (e.g. HTML text nodes) to match
            # comment ink (#626d80), while letting strings/comments below overwrite it.
            format_cjk_runs(body, self.setFormat, formats['comment'], offset=code_offset)
        prev_state = self.previousBlockState()
        in_triple = prev_state if prev_state in (1, 2) else 0
        next_state = in_triple
        if in_triple:
            delim = '"""' if in_triple == 1 else "'''"
            end_pos = body.find(delim)
            if end_pos == -1:
                self.setFormat(code_offset, len(body), formats['string'])
                self.setCurrentBlockState(in_triple)
                return
            end_len = end_pos + 3
            self.setFormat(code_offset, end_len, formats['string'])
            tokenize_code_line(body[end_len:], self.setFormat, formats, offset=code_offset + end_len)
            next_state = 0
        elif self._HTML_DETECT_RE.search(body):
            for m in self._HTML_TAG_RE.finditer(body):
                self.setFormat(code_offset + m.start(), m.end() - m.start(), formats['keyword'])
            for m in self._HTML_ATTR_RE.finditer(body):
                self.setFormat(code_offset + m.start(), m.end() - m.start(), formats['method'])
            for m in self._HTML_STR_RE.finditer(body):
                self.setFormat(code_offset + m.start(), m.end() - m.start(), formats['string'])
            for m in self._HTML_COMMENT_RE.finditer(body):
                self.setFormat(code_offset + m.start(), m.end() - m.start(), formats['comment'])
            next_state = 0
        else:
            tokenize_code_line(body, self.setFormat, formats, offset=code_offset)
            for state_id, delim in ((1, '"""'), (2, "'''")):
                if body.count(delim) % 2 == 1:
                    first = body.find(delim)
                    self.setFormat(code_offset + first, len(body) - first, formats['string'])
                    next_state = state_id
                    break
        self.setCurrentBlockState(next_state)


class _AccordionChevron(QWidget):
    def __init__(self, expanded=False, parent=None):
        super().__init__(parent)
        self._expanded = expanded
        self._hovered = False
        self.setFixedSize(16, 16)

    def set_expanded(self, expanded):
        if self._expanded != expanded:
            self._expanded = expanded
            self.update()

    def set_hovered(self, hovered):
        hovered = bool(hovered)
        if self._hovered != hovered:
            self._hovered = hovered
            self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            draw_chevron(
                painter,
                QPointF(self.width() / 2.0, self.height() / 2.0),
                direction='down' if self._expanded else 'right',
                size=3.1,
                color=theme.token('ink' if self._hovered else 'muted'),
            )


class _ChangeAccordionHeader(QFrame):
    def __init__(self, on_click, parent=None, *, on_resize=None, on_hover=None):
        super().__init__(parent)
        self._on_click = on_click
        self._on_resize = on_resize
        self._on_hover = on_hover
        self._hovered = False
        self.setFixedHeight(34)
        self.setMinimumWidth(0)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def _set_hovered(self, hovered):
        hovered = bool(hovered)
        if self._hovered != hovered:
            self._hovered = hovered
            if self._on_hover is not None:
                self._on_hover(hovered)
            self.update()

    def minimumSizeHint(self):
        return QSize(0, 34)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._on_resize is not None:
            self._on_resize()

    def enterEvent(self, event):
        self._set_hovered(True)
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._set_hovered(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._set_hovered(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hovered(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) and not self._hovered:
            self._set_hovered(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._set_hovered(False)
        return super().event(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self._on_click()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if self._hovered:
                fill = theme.token_color('hover')
            else:
                fill = QColor(255, 255, 255, 8) if theme.is_dark() else QColor(0, 0, 0, 6)
            painter.fillRect(self.rect(), fill)
            color = QColor(theme.token_color('sidebar_border'))
            color.setAlpha(155 if theme.is_dark() else 180)
            draw_hairline(painter, 0, self.height() - 1, self.width(), color=color)


class WorkspaceHandle(QSplitterHandle):
    """Forward native handle drags and hover state to the edge that survives expanded mode."""

    def __init__(self, orientation, parent):
        super().__init__(orientation, parent)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)

    def _divider(self):
        splitter = self.splitter()
        if splitter is None or splitter.count() < 2:
            return None
        return getattr(splitter.widget(1), 'divider', None)

    def _set_hover(self, hovered):
        divider = self._divider()
        if divider is not None:
            divider.set_handle_hovered(hovered)

    def enterEvent(self, event):
        self._set_hover(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_hover(False)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._set_hover(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind == QEvent.Type.HoverEnter:
            self._set_hover(True)
        elif kind == QEvent.Type.HoverMove:
            pos = event.position().toPoint() if hasattr(event, "position") else None
            self._set_hover(True if pos is None else self.rect().contains(pos))
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate, QEvent.Type.Hide):
            self._set_hover(False)
        return super().event(event)

    def mousePressEvent(self, event):
        divider = self._divider()
        if divider is not None:
            divider.mousePressEvent(event)
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        divider = self._divider()
        if divider is not None:
            if divider._drag_x is not None:
                divider.mouseMoveEvent(event)
                return
            divider.set_handle_hovered(self.rect().contains(event.position().toPoint()))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        divider = self._divider()
        if divider is not None and divider._drag_x is not None:
            divider.mouseReleaseEvent(event)
            return
        super().mouseReleaseEvent(event)


class WorkspaceSplitter(QSplitter):
    """Right-hand width is remembered separately from temporary small-window clamps."""

    _FRAME_MS = 16

    def __init__(self, host):
        super().__init__(Qt.Orientation.Horizontal)
        self.host = host
        self.preferred_width = self._remembered_width(host._settings)
        self._adjusting = False
        self._pending_position = None
        # 拖动分隔条期间：宽度逐帧真变，但"记住宽度"只写内存，落盘留给松手。
        self._live_drag = False
        self._flushing_resize = False
        self._live_resize_target = None
        # 预览页在首次改宽时进入轻量模式，网页和视频仍然播放。
        self._live_frozen = False
        self._resize_timer = QTimer(self)
        self._resize_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._resize_timer.timeout.connect(self._resize_tick)
        self._last_flush_at = 0.0
        self.setChildrenCollapsible(False)
        # Qt extends the grab area across the adjoining panes for thin handles.
        # Keep the surfaces flush; WorkspaceEdge paints the separator itself.
        self.setHandleWidth(0)
        self.setOpaqueResize(True)
        self.splitterMoved.connect(self._moved)

    @staticmethod
    def _remembered_width(settings):
        """读用户记住的面板宽度，顺手作废旧版本"撞下限"留下的值。

        旧版本里拖到 640 策略下限时，那个位置本身会被 `remember_width` 当成
        用户的宽度落盘：面板从此永远开在 640（用户反馈就是"右侧面板怎么这么
        小"）。那不是选择，是下限。口径升到 2 之后的第一次启动把 ≤640 的记录
        当成"没记住"（回到对半分默认），并写下版本号，之后拖到哪儿记哪儿。
        """
        width = bounded_number(settings.value("workspace/width", 0), 0, 0, 16_777_215)
        if settings.value("workspace/widthScheme", 1, type=int) >= PANEL_WIDTH_SCHEME:
            return width
        if 0 < width <= LEGACY_PANEL_FLOOR:
            width = 0
            settings.setValue("workspace/width", 0)
        settings.setValue("workspace/widthScheme", PANEL_WIDTH_SCHEME)
        return width

    def createHandle(self):
        handle = WorkspaceHandle(self.orientation(), self)
        handle.setCursor(Qt.CursorShape.SplitHCursor)
        handle.setToolTip('调整宽度')
        # Style only the handle. A stylesheet on the splitter repolishes the
        # entire conversation and every cached page when just this line changes.
        theme.style_widget(handle, 'QSplitterHandle { background:@border; } QSplitterHandle:hover { background:@focus; }')
        return handle

    def resizeEvent(self, event):
        self.cancel_resize()
        super().resizeEvent(event)
        self.reflow()

    def reflow(self):
        if self.count() < 2 or self._adjusting:
            return
        if self.widget(1).isHidden():
            self.cancel_resize()
            # 面板隐藏时也必须**同步**收拢。把收拢交给 QSplitter 的延迟重算，
            # 会留下一帧"面板已隐藏、会话列还没铺开"的中间态：那一帧里腾出来的
            # 竖条没人绘制，直接露出窗口背景（壁纸），看上去就是关闭面板时的闪烁。
            # 这里只改尺寸，不碰 maximumWidth / preferred_width——窗口变窄时的
            # 临时钳制不能覆盖用户记住的宽度。
            self._collapse()
            return
        self._adjusting = True
        try:
            available = max(1, self.width() - self.handleWidth())
            if getattr(self.widget(1), 'expanded', False):
                self.widget(1).setMaximumWidth(16_777_215)
                self.setSizes([0, available])
                return
            # A real widget constraint also applies while dragging the handle.
            # Temporary clamps must not overwrite the user's remembered width.
            minimum, maximum = self.width_limits()
            self.widget(1).setMaximumWidth(maximum)
            preferred = self.preferred_width or default_panel_width(available)
            width = max(minimum, min(int(preferred), maximum))
            self.setSizes([max(1, available - width), width])
        finally:
            self._adjusting = False

    def _collapse(self):
        """立刻把整条宽度交给会话侧，不等 QSplitter 的延迟重算。"""
        sizes = self.sizes()
        if len(sizes) < 2 or sizes[1] == 0:
            return
        self._adjusting = True
        try:
            self.setSizes([max(1, self.width() - self.handleWidth()), 0])
        finally:
            self._adjusting = False

    def _moved(self, position, index):
        if not self._adjusting and not self.widget(1).isHidden():
            if self._live_drag:
                # 拖动中帧帧都在变：只记在内存里。每帧一次 QSettings 写入既
                # 没有意义（落点还没定），也会把落盘同步拖进拖动关键路径。
                self.preferred_width = int(self.sizes()[1])
            else:
                self.remember_width(self.sizes()[1])
        # The pane layouts and their viewport Resize events must settle first.
        # Share the existing zero-delay request instead of reflowing once here
        # at an intermediate width and a second time in the stage's Resize hook.
        if not self._flushing_resize:
            self.host._schedule_compose_relayout()

    def begin_live_drag(self):
        """分隔条拖动开始：几何逐帧真提交，会话侧进入"只排可见行"的过渡态。"""
        self._live_drag = True
        self._live_resize_target = self._transcript()
        target = self._live_resize_target
        if target is not None:
            target.begin_live_resize()

    def finish_live_drag(self):
        """分隔条拖动结束：会话侧全量收口一次，宽度在这里落盘。

        没有正在进行的拖动时（按下前先收上一次的尾巴）只清状态，不写设置：
        否则一次"按下不动"的点击也会把当前宽度重写一遍。
        """
        was_live, self._live_drag = self._live_drag, False
        target, self._live_resize_target = self._live_resize_target, None
        if target is not None:
            target.end_live_resize()
        self._thaw_panel()
        if (was_live and self.count() > 1 and not self.widget(1).isHidden()
                and not getattr(self.widget(1), 'expanded', False)):
            self.remember_width(self.sizes()[1])

    def _freeze_panel(self):
        """第一次真的改宽时才通知预览页，单击分隔条不影响播放。"""
        if not self._live_drag or self._live_frozen:
            return
        panel = self.widget(1)
        hook = getattr(panel, 'begin_live_resize', None)
        self._live_frozen = bool(hook is not None and hook())

    def _thaw_panel(self):
        if not self._live_frozen:
            return
        self._live_frozen = False
        panel = self.widget(1)
        hook = getattr(panel, 'end_live_resize', None)
        if hook is not None:
            hook()


    def _transcript(self):
        return getattr(self.host, 'transcript', None)

    def request_resize(self, position):
        """Keep only the latest pointer position for the next live resize frame."""
        self._pending_position = int(position)
        if not self._resize_timer.isActive():
            elapsed_ms = (time.monotonic() - self._last_flush_at) * 1000.0
            self._resize_timer.start(max(0, round(self._FRAME_MS - elapsed_ms)))

    def _resize_tick(self):
        # 首次移动立即响应，随后保持固定节拍。每帧绘制完再等下一次鼠标
        # 事件启动定时器，会让耗时较长的媒体帧拖慢后续帧。
        if self._pending_position is None:
            self._resize_timer.stop()
            return
        if self._resize_timer.interval() != self._FRAME_MS:
            self._resize_timer.start(self._FRAME_MS)
        self._commit_resize()

    def flush_resize(self):
        self._resize_timer.stop()
        self._commit_resize()

    def _commit_resize(self):
        position, self._pending_position = self._pending_position, None
        if (position is not None and self.count() > 1 and not self.widget(1).isHidden()
                and not getattr(self.widget(1), 'expanded', False)):
            minimum, maximum = self.drag_range()
            position = max(minimum, min(position, maximum))
            before = self.sizes()[0]
            if position != before:
                # 只有真正改宽才占用一帧。拖到边界后反向移动，或刚松手又
                # 按下时，不应因一次空提交再等一个定时器周期。
                self._last_flush_at = time.monotonic()
                # 在 moveSplitter 触发子控件的 resizeEvent 之前就让网页持住视口。
                self._freeze_panel()
                panel = self.widget(1)
                body = getattr(panel, 'body', None)
                viewer = getattr(panel, 'viewer', None)
                self._flushing_resize = True
                if body is not None:
                    body._suppress_resize_update = True
                if viewer is not None:
                    viewer._suppress_resize_update = True
                try:
                    self.moveSplitter(position, 1)
                    # 对话舞台（输入卡、阅读栏可见行、导航条）与分隔条在同一帧同步落位，
                    # 并停掉 `_compose_relayout` 定时器，避免下一拍再重排、重绘第二遍。
                    layout_stage = getattr(self.host, '_layout_stage', None)
                    if callable(layout_stage):
                        layout_stage()
                finally:
                    self._flushing_resize = False
                    if body is not None:
                        body._suppress_resize_update = False
                    if viewer is not None:
                        viewer._suppress_resize_update = False
                # 逐帧改宽时，内容区新长出来的那条可能收不到 paint 事件（面板自己
                # 声明了 opaque，子控件的地理位置又没变）；显式把面板和 body 一起
                # 标脏，让面板的底 + `CanvasPane` 的底当帧补上，别留给下一帧去漏桌面。
                panel.update()
                if body is not None:
                    body.update()
                # 几何与像素必须同批落定，但整窗 WA_TranslucentBackground 下每次
                # `repaint()` 都会同步触发一次 DWM 重合成；把 stage 与 panel 的脏区
                # 合并到父容器一次 `repaint()`，避免同一帧连刷两次甚至三次。
                stage = getattr(self.host, 'stage', None)
                if self.sizes()[0] != before and stage is not None:
                    stage.update()
                if body is not None and not panel.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent):
                    body.repaint()
                else:
                    self.repaint()

    def cancel_resize(self):
        self._resize_timer.stop()
        self._pending_position = None

    def width_limits(self):
        """面板此刻能占的（最小, 最大）宽度——两端口径同源。

        最小就是 `WORKSPACE_MIN_WIDTH`（拖动下限 = Qt 的物理下限）；最大留给
        会话列的 `CHAT_MIN_WIDTH`，窗口窄到连它都保不住时最大值退到最小值，
        保证 `min <= max`：否则 `reflow` 的 `max(min, min(preferred, max))` 会
        反过来把面板撑到比可用宽度还宽。
        """
        available = max(1, self.width() - self.handleWidth())
        room = available - CHAT_MIN_WIDTH
        return WORKSPACE_MIN_WIDTH, max(WORKSPACE_MIN_WIDTH, room)

    def drag_range(self):
        """拖动时允许的会话列宽度区间（面板宽度的镜像）。

        Qt 只知道两侧控件的 `minimumWidth`，这里用 `width_limits()` 把右侧栏
        的最窄宽度和会话列的最窄宽度折成会话列自己的区间——往左拖会话列到底
        就停，不会一路把右侧栏挤成负数。
        """
        minimum, maximum = self.getRange(1)
        available = max(1, self.width() - self.handleWidth())
        panel_min, panel_max = self.width_limits()
        minimum = max(minimum, available - panel_max)
        maximum = min(maximum, available - panel_min)
        return minimum, max(minimum, maximum)

    def maximum_workspace_width(self):
        return self.width_limits()[1]

    def remember_width(self, width):
        self.preferred_width = int(width)
        self.host._settings.setValue("workspace/width", self.preferred_width)


# 「变更」页的三个范围：本会话累计改动、Git 未提交更改、以及某一张回合卡片的快照。
SESSION_SOURCE = 0
TURN_SOURCE = 1


class CanvasPane(QWidget):
    """面板内容区的容器：先把这一块铺成面板底色，再把位置交给子控件。

    右侧栏是半透明玻璃的一角，**底是 `FileWorkspace.paintEvent` 画的**，而
    内容区（查看栏以下、页面栈、Chromium 视图）全是子控件。拖动改宽、收起
    展开的那几帧里，子控件还没画到新长出来的那一块，Qt 又因为面板置了
    `WA_OpaquePaintEvent`（见 `_sync_surface_opacity`）不替它擦底——空着的
    那一块就一路漏到桌面，整块内容区连桌面图标一起透出来（2026-11-18
    录屏：4.2s 与 4.7~4.9s 两段，15fps 采样里 14~25% 的采样点是壁纸色）。

    这里在 `event.rect()` 上铺一层实心 canvas：正常渲染时被页面完全盖住，
    一个像素都看不见；只有没画到的那块显出来，颜色与面板底色一致。收边
    不受影响——body 从标题栏以下才开始，面板左上角那个圆角在标题栏里。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(event.rect(), theme.token_color(workspace_bg_token()))
        super().paintEvent(event)

    def resizeEvent(self, event):
        # 新长出来的那一条不一定会收到 paint 事件（面板声明了 opaque，Qt 也就
        # 不替谁擦底）。自己把整块标脏，底和子控件在同一帧里重画。
        # `flush_resize()` 随后会同步更新并立即 `repaint()`，拖动中跳过多余异步标脏。
        super().resizeEvent(event)
        if not getattr(self, '_suppress_resize_update', False):
            self.update()


class CanvasSplitter(QSplitter):
    """同 `CanvasPane`，给分隔条与两侧面板之间那几像素留一条实心底。"""

    def __init__(self, orientation=Qt.Orientation.Horizontal, parent=None):
        super().__init__(orientation, parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(event.rect(), theme.token_color(workspace_bg_token()))
        super().paintEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not getattr(self, '_suppress_resize_update', False):
            self.update()


_WORKSPACE_FILTER_EVENTS = frozenset((
    QEvent.Type.WindowStateChange,
    QEvent.Type.WindowDeactivate,
    QEvent.Type.Enter,
    QEvent.Type.Leave,
    QEvent.Type.Hide,
    QEvent.Type.Resize,
    QEvent.Type.Wheel,
))

MAX_RICH_MARKDOWN_CHARS = 48_000


def _bounded_markdown_preview(source: str, limit: int = MAX_RICH_MARKDOWN_CHARS) -> tuple[str, bool]:
    """Cap rich QTextDocument Markdown rendering on very large files to keep the GUI responsive."""
    if len(source) <= limit:
        return source, False
    cut = source.rfind("\n\n", 0, limit)
    if cut < limit // 2:
        cut = source.rfind("\n", 0, limit)
    if cut <= 0:
        cut = limit
    prefix = source[:cut].rstrip()
    # Close any open fenced code block so the trailing notice renders outside it.
    open_fence = None
    for line in prefix.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            if open_fence is None:
                open_fence = marker
            elif stripped.startswith(open_fence):
                open_fence = None
    if open_fence is not None:
        prefix += f"\n{open_fence}\n"
    notice = (
        f"\n\n---\n\n> 文档较长（共 {len(source):,} 字符），为避免界面卡顿，排版视图仅预览前 {cut:,} 字符；"
        "请切换至「代码」视图查看完整全文。\n"
    )
    return prefix + notice, True


