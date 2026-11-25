"""Embedded file explorer, previews and session changes beside the conversation."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from contextlib import nullcontext
from functools import lru_cache
import shutil
import time

from PySide6.QtCore import (QByteArray, QDir, QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt,
                            QThreadPool, QTimer, QUrl, Slot)
from PySide6.QtGui import (QColor, QCursor, QFontMetricsF, QIcon, QImage, QKeySequence, QPainter, QPainterPath, QPixmap,
                           QShortcut, QSyntaxHighlighter, QTextCharFormat, QTextCursor, QTextDocument,
                           QTextFormat, QTextOption, QTextTable)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFileSystemModel, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton, QScrollArea,
    QSizePolicy, QSplitter, QSplitterHandle, QStackedWidget, QTabBar, QTextBrowser, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.font_catalog import WORKSPACE_MONO_FONT_STACK_CSS
from codepulse.desktop.theme.desktop_ui import draw_hairline
from codepulse.desktop.theme.desktop_typography import set_ui_height, set_ui_size, text_font, workspace_mono_font
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.workspace.desktop_diff import ADDED_COLOR, REMOVED_COLOR, DiffStatsLabel
from codepulse.desktop.theme.desktop_scrollbars import (
    RevealListWidget, RevealPlainTextEdit, RevealScrollArea, RevealScrollAreaMixin,
    RevealScrollBar, reveal_scrollbar_style,
)
from codepulse.desktop.theme.desktop_wallpaper import bounded_number
from codepulse.desktop.workspace.desktop_file_icons import FILE_ICONS, file_icon_kind
from codepulse.desktop.workspace.desktop_workspace_widgets import (
    CodeFind, WorkbenchChangeDelegate, WorkbenchEmptyIllustration, WorkbenchHome,
    WorkspaceBrowser, WorkspaceCode, WorkspaceResults, WorkspaceTerminal, WorkspaceTree,
    drop_item_focus_ring, workbench_ui_font,
)
from codepulse.glass.surface import window_corner_radius, window_surface_path
from codepulse.glass.controls import flat_button
from codepulse.desktop.workspace.desktop_workspace_data import (
    INLINE_VIDEO_SUFFIXES, WorkspaceJob, file_stamp, read_preview, search_files, session_changes,
)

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
# 会改变工作区状态的 git 工具：Agent 执行成功后要联动刷新 GitControls。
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
    "account_person": '<circle cx="12" cy="8" r="3.2"/><path d="M5.7 20v-1.6a6.3 6.3 0 0 1 12.6 0V20"/>',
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
    "refresh": '<path d="M20.5 10a8.5 8.5 0 1 0-2.5 8M20.5 4.5V10H15"/>',
    "changes": '<path d="M6 4v11a4 4 0 0 0 4 4h8M6 9h6a4 4 0 0 1 4 4v6"/><circle cx="6" cy="4" r="2"/><circle cx="18" cy="19" r="2"/>',
    "search": '<circle cx="10" cy="10" r="6"/><path d="m15 15 5 5"/>',
    "browser": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18"/>'
               '<path d="M12 3c2.6 2.7 2.6 15.3 0 18M12 3c-2.6 2.7-2.6 15.3 0 18"/>',
    "history": '<path d="M3.6 12a8.4 8.4 0 1 0 2.5-6"/><path d="M3.5 4.6V10H9"/>'
               '<path d="M12 7.8v4.6l3.2 1.9"/>',
    "clock": '<circle cx="12" cy="12" r="8.4"/><path d="M12 7.8v4.6l3.2 1.9"/>',
    "activity": '<path d="M20.2 3.8a5.1 5.1 0 0 1 0 7.2L9 22l-7 1 1-7L13 3.8a5.1 5.1 0 0 1 7.2 0Z"/>'
                '<path d="m2 23 11-11"/>',
    "terminal": '<rect x="3" y="4.2" width="18" height="15.6" rx="3"/>'
                '<path d="m7.2 9.6 2.6 2.6-2.6 2.6M12.8 15h4"/>',
    "tab": '<rect x="3.6" y="3.6" width="16.8" height="16.8" rx="4.4"/><path d="M8.6 12h6.8M12 8.6v6.8"/>',
    "list": '<path d="M9 6h12M9 12h12M9 18h12M3 6h1M3 12h1M3 18h1"/>',
    "back": '<path d="m14 5-7 7 7 7M7 12h15"/>',
    "forward": '<path d="m10 5 7 7-7 7M17 12H2"/>',
    "more": '<circle cx="5" cy="12" r=".8"/><circle cx="12" cy="12" r=".8"/><circle cx="19" cy="12" r=".8"/>',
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


@lru_cache(maxsize=1024)
def svg_pixmap(source, color, dpr=1.0, width=18, height=18):
    ratio = max(1.0, float(dpr) or 1.0)
    phys_w = max(1, round(width * ratio))
    phys_h = max(1, round(height * ratio))
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" '
           f'fill="none" color="{color}" stroke="{color}" stroke-width="1.6" stroke-linecap="round" '
           f'stroke-linejoin="round">{source}</svg>')
    pixmap = QPixmap(phys_w, phys_h)
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Render into the exact logical extent matching phys_w/phys_h so odd DPI
        # fractions (e.g. 15 * 1.5 -> 22px) never clip half a pixel at the edge.
        QSvgRenderer(QByteArray(svg.encode())).render(
            painter, QRectF(0, 0, phys_w / ratio, phys_h / ratio))
    return pixmap


@lru_cache(maxsize=512)
def _render_pixmap(source, color, dpr, size):
    return svg_pixmap(source, color, dpr, size, size)


class WorkspaceEdge(QWidget):
    """A thin divider with a stable drag target, including in expanded mode.

    The outer splitter deliberately uses a zero-width handle so hidden panels
    collapse without a wallpaper strip. A zero-width handle cannot paint the
    separator itself, and the panel's own stylesheet border is covered by its
    child pages, so draw the line in a thin overlay above the panel content.

    拖动期间**真的**逐帧改宽度：`WorkspaceSplitter.request_resize` 把同一帧里的
    多次指针事件合并成一次几何提交（单发 16ms 定时器），松手时再同步提交最后
    那个位置。2026-11-16 曾改成"拖动中铺一张位图快照、松手才落位"，2026-11-17
    用户录屏否掉了这条路——快照只平移像素，面板内容和会话文字都不跟随，读起来
    就是"界面没有实时变化，松手才跳一下"。现在的取舍是几何必须真跟随；会话侧
    把离屏消息的换行推到松手那一次（见 `ChatTranscript.begin_live_resize`），
    拖动中只排视口里看得见的行。
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedWidth(WORKSPACE_RESIZE_GRIP)
        self.setCursor(Qt.CursorShape.SplitHCursor)
        self.setToolTip('拖动调整宽度')
        self._drag_x = None
        self._drag_left = 0
        self._drag_offset = 0
        self._awaiting_rejoin = False
        # 会话列第一次被拖到下限时，指针的横坐标：收起距离从这里开始量。
        self._collapse_origin = None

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
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_x is None:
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

    def event(self, event):
        if event.type() in (QEvent.Type.UngrabMouse, QEvent.Type.Hide):
            self._end_drag()
        return super().event(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            # 动画主题下面板左上角是圆角（`workspace_outline_path`）：那一段边界由
            # 弧线自己收边。这条 1px 竖线要是照旧画到顶，就会从圆角缺口里直挺挺
            # 戳出来，跟弧线拼成"一条直线 + 一段弧"——用户看到的就是"多了条线"。
            top = WORKSPACE_CORNER_RADIUS if theme.animation_enabled() else 0
            painter.fillRect(QRectF(0, top, 1 / self.devicePixelRatioF(),
                                    max(0.0, self.height() - top)),
                             theme.token_color("sidebar_border"))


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


class DocumentPreview(RevealScrollAreaMixin, QTextBrowser):
    """Static document rendering; embedded scripts and external resources stay inert."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.document().setUndoRedoEnabled(False)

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
            markdown_code_frames, markdown_selections, preserve_quote_lines, style_markdown,
        )
        super().setMarkdown(preserve_quote_lines(source))
        self._markdown = True
        self._live_resize = False
        self._markdown_layout_width = None
        self._markdown_image_sizes = {}
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        doc = self.document()
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        try:
            style_markdown(doc)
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
        self.document().setDefaultFont(text_font(16))
        super().setHtml(source)

    def refresh_typography(self):
        if getattr(self, '_markdown', False):
            from codepulse.desktop.chat.desktop_markdown import refresh_markdown_typography
            cursor = self.textCursor()
            vertical, horizontal = self.verticalScrollBar().value(), self.horizontalScrollBar().value()
            refresh_markdown_typography(self.document())
            self._code_frame_rect_cache = None
            self._scan_markdown_features()
            self.refresh_markdown_colors()
            self.setTextCursor(cursor)
            self.verticalScrollBar().setValue(vertical)
            self.horizontalScrollBar().setValue(horizontal)
        else:
            self.document().setDefaultFont(text_font(16))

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

    def __init__(self, parent=None, *, height=42):
        super().__init__(parent)
        if height is not None:
            self.setFixedHeight(height)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            color = QColor(theme.token_color('sidebar_border'))
            color.setAlpha(175 if theme.is_dark() else 190)
            draw_hairline(painter, 0, self.height() - 1, self.width(), color=color)


class _HairlineSplitterHandle(QSplitterHandle):
    """1-physical-pixel vertical splitter divider without coarse 2px HiDPI borders."""

    def paintEvent(self, event):
        if self.orientation() != Qt.Orientation.Horizontal:
            with QPainter(self) as painter:
                color = QColor(theme.token_color('sidebar_border'))
                color.setAlpha(175 if theme.is_dark() else 190)
                draw_hairline(painter, 0, 0, self.width(), color=color)
            return
        with QPainter(self) as painter:
            ratio = painter.device().devicePixelRatioF() or 1.0
            color = QColor(theme.token_color('sidebar_border'))
            color.setAlpha(175 if theme.is_dark() else 190)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            x = round((self.width() - 1.0 / ratio) * ratio) / ratio
            painter.fillRect(QRectF(max(0.0, x), 0.0, 1.0 / ratio, float(self.height())), color)


class _HairlineSplitter(QSplitter):
    def createHandle(self):
        return _HairlineSplitterHandle(self.orientation(), self)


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
        self.menu_button = owner._tool('more', '更多操作', lambda: owner._change_menu(self.menu_button), head)
        PopupToggle.attach(self.menu_button, lambda: popup_open(owner.change_menu_popup), owner._close_change_menu)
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
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setWordWrap(True)
        col.addWidget(self.title_label, 0, Qt.AlignmentFlag.AlignHCenter)
        col.addStretch(1)
        layout.addWidget(center, 1)
        self.sync_theme()

    def set_state(self, text, *, show_header, tool_tip=''):
        self.header.setVisible(show_header)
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
        self.project_title = QLabel('项目文件', header)
        self.project_title.setObjectName('workspaceFilesTitle')
        self.project_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        head.addWidget(self.project_title, 1)
        self.filter_button = owner._tool('search', '筛选文件 (Ctrl+F)', self.toggle_find, head)
        self.collapse_button = owner._tool('collapse_all', '折叠所有文件夹', self._collapse_all, head)
        layout.addWidget(header)

        self._search_wrap = QWidget(self)
        search_row = QHBoxLayout(self._search_wrap)
        search_row.setContentsMargins(12, 8, 12, 4)
        search_row.setSpacing(0)
        self.search = QLineEdit(self._search_wrap)
        self.search.setObjectName('workspaceFilesFilter')
        self.search.setPlaceholderText('筛选文件名…')
        self.search.setClearButtonEnabled(True)
        search_row.addWidget(self.search)
        self._search_wrap.hide()
        layout.addWidget(self._search_wrap)

        self.file_model = WorkspaceFileModel(self)
        self.file_model.setReadOnly(True)
        self.file_model.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden)
        self.file_model.setOption(QFileSystemModel.Option.DontUseCustomDirectoryIcons, True)
        self.tree = WorkspaceTree()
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
            find = QShortcut(QKeySequence('Ctrl+F'), self, activated=self.find)
            find.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.root = None
        self.sync_theme()

    def sync_theme(self):
        self._project_icon.setPixmap(icon_pixmap('folder_open', theme.token('ink_soft'), self.devicePixelRatioF(), size=15))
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
        menu = GlassSessionPopup(self, entries, width=214)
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


class WorkbenchTabs(QTabBar):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._hovered_tab = -1
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)

    def _hover_tab_from_cursor(self):
        pos = self.mapFromGlobal(QCursor.pos())
        if not self.rect().contains(pos):
            return -1
        return self.tabAt(pos)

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
        for index in range(self.count()):
            close = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if close is None:
                continue
            rect = QRectF(self.tabRect(index)).adjusted(0, 0, -2, 0)
            if rect.width() <= 0 or rect.height() <= 0:
                continue
            x = round(rect.right() - close.width() - 6)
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

    def tabLayoutChange(self):
        super().tabLayoutChange()
        self._layout_close_buttons()

    def minimumTabSizeHint(self, index):
        from codepulse.desktop.theme.desktop_typography import ui_px
        return QSize(ui_px(36), ui_px(32))

    def tabSizeHint(self, index):
        from codepulse.desktop.theme.desktop_typography import ui_px
        # 按各自标题字数自适应，并夹在 [76, 164] 之间（过长右侧渐隐，短标题紧凑贴字）；
        # 只看当前这一张页签的文案，改一张不会联动重排其余页签。
        text_w = QFontMetricsF(workbench_ui_font(12.5)).horizontalAdvance(self.tabText(index))
        natural = round(36 + text_w + 36)
        return QSize(max(ui_px(76), min(natural, ui_px(164))), ui_px(32))

    def paintEvent(self, event):
        # Native labels center short titles across a wide tab and paint a torn
        # edge at overflow. Keep icon and title together on the capsule pill.
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setClipRect(event.rect())
            # 只画与脏区相交的页签：动态壁纸模式下每帧都会路过这里，标签多时
            # 逐枚画图标+渐隐纯属浪费。字体也只取一次。
            font = workbench_ui_font(12.5)
            compact_min = typography.ui_px(64)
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
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(QColor('#2d2d2e' if theme.is_dark() else '#f2f2f2')
                                         if selected else theme.token_color('hover'))
                        painter.drawRoundedRect(rect, radius, radius)
                close = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
                show_close = bool(close is not None and close.isVisible()) or hovered
                if rect.width() < compact_min:
                    icon_x = (rect.left() + 8) if show_close else (rect.center().x() - 8.5)
                    self.tabIcon(index).paint(painter, QRectF(icon_x, rect.center().y() - 8.5, 17, 17).toRect())
                    continue
                self.tabIcon(index).paint(painter, QRectF(rect.left() + 12, rect.center().y() - 8.5, 17, 17).toRect())
                painter.setFont(font)
                painter.setPen(theme.token_color('ink' if selected else 'ink_soft'))
                text_left = rect.left() + 36
                text_right = rect.right() - (30 if show_close else 14)
                text_rect = QRectF(text_left, rect.top(), max(0.0, text_right - text_left), rect.height())
                if text_rect.width() < typography.ui_px(12):
                    continue
                title = self.tabText(index)
                painter.save()
                painter.setClipRect(text_rect, Qt.ClipOperation.IntersectClip)
                overflow = painter.fontMetrics().horizontalAdvance(title) > text_rect.width()
                typography.draw_sidebar_text(
                    painter, text_rect, title,
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine,
                    fade_width=typography.ui_px(18) if overflow else 0)
                painter.restore()


class DiffHighlighter(QSyntaxHighlighter):
    dark = True

    def highlightBlock(self, text):
        from codepulse.desktop.workspace.desktop_file_preview import code_token_formats, tokenize_code_line

        if text.startswith(('+++ ', '--- ')):
            fmt = QTextCharFormat()
            fmt.setForeground(theme.token_color('muted'))
            self.setFormat(0, len(text), fmt)
            return
        if text.startswith('@@'):
            fmt = QTextCharFormat()
            fmt.setForeground(theme.token_color('muted'))
            self.setFormat(0, len(text), fmt)
            return
        code_offset = 0
        if text.startswith(('+', '-')):
            sign_fmt = QTextCharFormat()
            sign_fmt.setForeground(theme.color(ADDED_COLOR if text[0] == '+' else REMOVED_COLOR))
            self.setFormat(0, 1, sign_fmt)
            code_offset = 1
        elif text.startswith(' '):
            code_offset = 1
        mode = theme.current()
        if getattr(self, '_format_theme', None) != mode:
            self._format_theme, self._formats = code_token_formats()
        tokenize_code_line(text[code_offset:], self.setFormat, self._formats, offset=code_offset)


class WorkspaceHandle(QSplitterHandle):
    """Forward native handle drags to the edge that survives expanded mode."""

    def mousePressEvent(self, event):
        self.splitter().widget(1).divider.mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self.splitter().widget(1).divider.mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self.splitter().widget(1).divider.mouseReleaseEvent(event)


class WorkspaceSplitter(QSplitter):
    """Right-hand width is remembered separately from temporary small-window clamps."""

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
        # 这次拖动里预览区是否已经冻成位图（第一次真改宽时才冻，见 `_freeze_panel`）。
        self._live_frozen = False
        self._resize_timer = QTimer(self)
        self._resize_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(16)
        self._resize_timer.timeout.connect(self.flush_resize)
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
        handle.setToolTip('拖动调整工作台宽度')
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
        """第一次真的改宽时才冻画面：只按一下分隔条不该让页面闪一下。"""
        if self._live_frozen:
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
            self._resize_timer.start(max(0, round(16 - elapsed_ms)))

    def flush_resize(self):
        self._resize_timer.stop()
        self._last_flush_at = time.monotonic()
        position, self._pending_position = self._pending_position, None
        if (position is not None and self.count() > 1 and not self.widget(1).isHidden()
                and not getattr(self.widget(1), 'expanded', False)):
            minimum, maximum = self.drag_range()
            position = max(minimum, min(position, maximum))
            if position != self.sizes()[0]:
                before = self.sizes()[0]
                # 第一帧真改宽之前就把画面冻住：这一帧开始就不该再等 Chromium
                # 出一张和新宽度对得上的图。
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


# 「变更」页的两个来源：本会话累计的改动，以及某一张回合卡片的快照。
# Git 的暂存/提交/推送不在这张页里，见 desktop_git_window。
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
            painter.fillRect(event.rect(), theme.token_color('canvas'))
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
            painter.fillRect(event.rect(), theme.token_color('canvas'))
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


class FileWorkspace(QWidget):
    # 标签页种类。图标按种类取，所以每张标签页一眼能看出开的是什么。
    TAB_HOME = "home"          # 新标签页：空面板上的四个动作
    TAB_CHANGES = "changes"    # 本会话的改动（Git 提交进度不在这里）
    TAB_FILE = "file"          # 文件预览（载荷是 Path）
    TAB_WORKSPACE = "workspace"  # 完整项目文件树
    TAB_BROWSER = "browser"      # 内嵌浏览器
    TAB_TERMINAL = "terminal"    # 持久化 PTY 终端
    TAB_BACKGROUND = "background"  # 后台任务的只读输出（载荷是 terminal id）
    # 这些页没有查看栏要维护，左侧目录默认也不展开（要展开按目录按钮）。
    PLAIN_TABS = (TAB_HOME, TAB_WORKSPACE, TAB_BROWSER, TAB_TERMINAL, TAB_BACKGROUND)

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.setObjectName("fileWorkspace")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        # 唯一的下限：拖动、Qt 的物理最小宽度、`width_limits()` 都是同一个 360。
        self.setMinimumWidth(WORKSPACE_MIN_WIDTH)
        self.setMaximumWidth(16_777_215)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        # 主题与字号切换的延迟边界：面板藏在屏幕外时（聊天模式的常态），refresh_widgets
        # 与字号缩放不要再下钻这棵 174+ 控件的子树逐个重抛光；showEvent 里一次性补齐。
        self.setProperty('_codepulseDeferredTheme', True)
        self.dark = theme.is_dark()
        from codepulse.desktop.theme.desktop_scaling import mark_deferred_typography
        mark_deferred_typography(self)
        self.explorer_enabled = False
        self._compact_explorer = False
        self._home_tree = False
        self._explorer_width = max(160, min(360, host._settings.value(
            "workspace/explorer_width", 200, type=int)))
        self._syncing_explorer = False
        self._root = None
        self._context = None
        self._closed = False
        self._jobs = {}
        self._tickets = {"preview": 0, "search": 0, "changes": 0}
        self.paths = []
        self._project_previews = {}
        self.active_path = None
        # 运行中交付的成品：右栏要等这一轮说完再自动展开（见
        # `reveal_pending_output`），否则成品面板会和还挂着阶段行的对话并排出现。
        self._pending_output = None
        self._preview_stamp = None
        self._preview_kind = None
        # `.html` 的「预览」另走 Chromium（见 `_html_page`）：首个网页产物打开时
        # 才创建，没用过网页的人不必为它付启动开销；启动期 `warm_html_preview()` 可提前就位。
        self._html_preview_page = None
        self._html_warmed = False
        self._image = None
        self.fit, self.zoom = True, 100
        self.change_rows = []
        self._changes_cache = {}
        # Git 是独立窗口（见 desktop_git_window），变更页只负责看改动。
        self._git_window = None
        self._turn_changes = None
        self._turn_title = ''
        self._showing_changes = False
        self.expanded = False
        self._live_resizing = False
        self._build()
        self.apply_palette()
        self.hide()
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(1800)
        self.poll_timer.timeout.connect(self.sync_context)
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(180)
        self.search_timer.timeout.connect(self._search)
        self.toggle_button = flat_button('', None, 'workspaceToggle', size=30,
                                        focus_policy=Qt.FocusPolicy.TabFocus)
        self.toggle_button.setCheckable(True)
        self.toggle_button.toggled.connect(self.set_open)
        self.toggle_button.setToolTip("打开右侧栏 (Ctrl+B)")
        self.toggle_button.setAccessibleName("打开右侧栏")
        QShortcut(QKeySequence("Ctrl+B"), host, activated=self.toggle_button.click)
        escape = QShortcut(QKeySequence("Escape"), self, activated=self._escape)
        escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.refresh_toggle_icon()
        host.main_stack.currentChanged.connect(self.sync_visibility)
        # Panel visibility belongs to this window, not the next application launch.
        self.requested_open = False
        host._settings.remove("workspace/open")
        host.installEventFilter(self)

    def paintEvent(self, event):
        # 文件面板贴着窗口右缘，底边一直到窗口右下角；按矩形填充会把那个
        # 圆角盖成直角（四个角不一致的第二个来源）。
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            if theme.animation_enabled():
                painter.setClipPath(window_surface_path(self))
                # 壁纸整块只采一次，染色只铺头带以下：过去先整块铺染色、再让
                # 头部重采一遍壁纸把头带的染色"洗掉"，等于每帧多采一次样。
                # 逐像素结果与原来完全一致。
                header_height = self.header.height()
                drawn = False
                try:
                    drawn = theme.paint_animation_backdrop(self, painter, self.rect(), 0)
                except Exception:
                    # 采样失败（壁纸图还没就绪、窗口正在改尺寸）不能把整块面板留成
                    # "什么都没画"：半透明窗口会直接把桌面透出来，比底色难看一百倍。
                    drawn = False
                if drawn:
                    if header_height < self.height():
                        theme.paint_surface(painter,
                                            QRectF(0, header_height, self.width(),
                                                   self.height() - header_height), 0,
                                            fill=theme.animation_surface_color(), border=None)
                else:
                    # 没采到壁纸（动画主题但特效未激活的过渡态）：先铺一层不透明底，
                    # 再叠那层半透明染色。只铺染色的话底下是通明的，一样漏桌面。
                    painter.fillRect(self.rect(), theme.token_color("canvas"))
                    theme.paint_surface(painter, QRectF(self.rect()), 0,
                                        fill=theme.animation_surface_color(), border=None)
                # 轮廓单独画：左上角圆角（对话列那侧），其余三角直角。走
                # `paint_surface(radius=0)` 会把左上角也画成直角——用户截的就是它。
                painter.setPen(theme.border_pen('border_strong'))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPath(workspace_outline_path(painter, self.rect()))
                # The tab strip continues the same wallpaper as the title bar;
                # keep the card tint in the content pane below that shared row.
                from codepulse.glass.surface import paint_effects_header
                paint_effects_header(self, painter, height=header_height,
                                     sample_ground=False)
                return
            if window_corner_radius(self) == 0:
                painter.fillRect(event.rect(), theme.token_color("canvas"))
            else:
                painter.fillPath(window_surface_path(self), theme.token_color("canvas"))

    def _sync_surface_opacity(self):
        # Rectangular/maximized panes paint every pixel themselves; avoid Qt
        # clearing their backing store to transparent while Chromium resizes.
        # Rounded window corners still need the normal clipped paint path.
        opaque = window_corner_radius(self) == 0
        if self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) != opaque:
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)

    def _tool(self, kind, description, callback, parent_layout, *, scaled=False, radius=6, icon_size=18):
        item = flat_button('', callback, 'workspaceTool', size=26,
                           focus_policy=Qt.FocusPolicy.TabFocus, radius=radius)
        item.setToolTip(description)
        item.setAccessibleName(description)
        item.setProperty("workspaceIcon", kind)
        item.setIcon(icon(kind, theme.token("muted"), self.devicePixelRatioF(), size=icon_size))
        item.setIconSize(QSize(icon_size, icon_size))
        if scaled:
            # viewer_bar 这类随字号档收缩的条里的按钮（同 attach_button 的
            # 注释）：26 设计 px 写死会在字号 12 时溢出内容区。header 里的
            # 按钮不缩——46 设计 px 的条在最小档（39px）仍装得下 32px 按钮。
            set_ui_size(item, 26)
        # Clicks should not leave the keyboard-focus grey fill behind. These
        # toolbar actions remain reachable by Tab, like the adjacent controls.
        # 固定 26px 的按钮放进随字号收缩的条里（header 46 / viewer_bar 36），
        # 字号 12 时内容区放不下；无对齐标记时布局把它顶格摆在格顶，中心偏下。
        # 垂直居中在格大于按钮时就是布局默认重心，格小于按钮时也不会顶格——
        # 与 header 里显式 setAlignment(AlignVCenter) 的口径一致（幂等）。
        parent_layout.addWidget(item, 0, Qt.AlignmentFlag.AlignVCenter)
        return item

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        from codepulse.desktop.shell.desktop_shell import WORKSPACE_HEADER_HEIGHT
        self.header = QWidget()
        self.header.setObjectName("workspaceHeader")
        set_ui_height(self.header, WORKSPACE_HEADER_HEIGHT)
        row = QHBoxLayout(self.header)
        row.setContentsMargins(16, 0, 8, 0)
        row.setSpacing(8)
        self.workbench_title = QLabel('项目工作台')
        self.workbench_title.setObjectName('workspaceTitle')
        row.addWidget(self.workbench_title)
        # 展开态（会话列整列收起）的唯一回头路。之前只有最右侧那枚 ⤢，
        # 和「新建标签页」「收起右侧栏」挤在一起，分隔条又已经贴到侧栏右缘
        # （只剩 1px 线）——2026-11-18 录屏里用户把对话拖没了却找不到怎么回来。
        # 展开时才出现，位置就是标题栏最左边：离开的方向和进来的方向一致。
        self.back_button = self._tool('back', '返回对话 · Esc', self.toggle_expanded, row)
        self.back_button.setObjectName('workspaceBack')
        self.back_button.setFixedSize(32, 32)
        self.back_button.hide()
        row.insertWidget(0, self.back_button)
        self.view_modes = QTabBar()
        self.view_modes.setObjectName("artifactViewModes")
        self.view_modes.setDrawBase(False)
        self.view_modes.setExpanding(False)
        self.view_modes.addTab("预览")
        self.view_modes.addTab("代码")
        self.view_modes.setTabToolTip(0, "静态预览，不执行脚本")
        self.view_modes.setTabEnabled(0, False)
        self.view_modes.setTabEnabled(1, False)
        self.view_modes.currentChanged.connect(self._change_view_mode)
        self.tabs = WorkbenchTabs()
        self.tabs.setObjectName('workbenchTabs')
        self.tabs.setExpanding(False)
        self.tabs.setUsesScrollButtons(False)
        self.tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tabs.setTabsClosable(False)
        self.tabs.setDrawBase(False)
        self.tabs.setIconSize(QSize(16, 16))
        self.tabs.setMinimumWidth(0)
        self.tabs.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        # 每张标签页的种类与载荷（文件标签带 Path），与 QTabBar 的下标一一对应。
        self._tab_kinds = []
        self._tab_serial = 0
        # QTabBar lays its tabs against its top edge. Stretching the bar to the
        # toolbar's available height leaves all spare pixels below the tabs.
        tabs_group = QHBoxLayout()
        tabs_group.setContentsMargins(0, 0, 0, 0)
        tabs_group.setSpacing(4)
        tabs_group.addWidget(self.tabs, 0, Qt.AlignmentFlag.AlignVCenter)
        self.open_button = self._tool("plus", "新建标签页", self.new_tab, tabs_group, radius=16)
        self.open_button.setProperty("circleTool", True)
        row.addLayout(tabs_group)
        row.addStretch(1)
        self.expand_button = self._tool('expand', '展开工作台', self.toggle_expanded, row)
        self.close_panel = self._tool("workspace", "收起右侧栏", lambda: self.set_open(False), row)
        self.close_panel.setObjectName("artifactClose")
        # Match the tab pill and theme action: equal hit areas, equal top/bottom gaps.
        for control in (self.open_button, self.expand_button, self.close_panel):
            control.setFixedSize(32, 32)
        tabs_group.setAlignment(self.open_button, Qt.AlignmentFlag.AlignVCenter)
        for control in (self.expand_button, self.close_panel):
            row.setAlignment(control, Qt.AlignmentFlag.AlignVCenter)
        outer.addWidget(self.header)
        self.body = CanvasSplitter(Qt.Orientation.Horizontal)
        self.body.setChildrenCollapsible(False)
        self.body.setHandleWidth(1)
        outer.addWidget(self.body, 1)
        self.explorer = QWidget()
        self.explorer.setObjectName("workspaceExplorer")
        self.explorer.setMinimumWidth(160)
        self.explorer.setMaximumWidth(360)
        column = QVBoxLayout(self.explorer)
        column.setContentsMargins(9, 9, 9, 7)
        column.setSpacing(7)
        project_row = QHBoxLayout()
        self.project_mark = QPushButton()
        self.project_mark.setObjectName("workspaceProjectMark")
        self.project_mark.setFixedSize(27, 27)
        self.project_mark.setCursor(Qt.CursorShape.PointingHandCursor)
        self.project_mark.setToolTip("收起文件目录")
        self.project_mark.setAccessibleName("收起文件目录")
        self.project_mark.clicked.connect(self.toggle_explorer)
        project_row.addWidget(self.project_mark)
        self.project_label = QLabel()
        self.project_label.setTextFormat(Qt.TextFormat.PlainText)
        project_row.addWidget(self.project_label, 1)
        self._tool("refresh", "刷新文件与变更", self.refresh, project_row)
        column.addLayout(project_row)
        self.search = QLineEdit()
        self.search.setPlaceholderText("筛选文件…")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icon("search", "#a3a6bc", self.devicePixelRatioF(), size=16),
                               QLineEdit.ActionPosition.LeadingPosition)
        self.search.setAccessibleName("筛选项目文件")
        self.search.textChanged.connect(self._search_changed)
        column.addWidget(self.search)
        self.file_model = WorkspaceFileModel(self)
        self.file_model.setReadOnly(True)
        self.file_model.setOption(QFileSystemModel.Option.DontUseCustomDirectoryIcons, True)
        self.file_model.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden)
        self.file_model.directoryLoaded.connect(self._directory_loaded)
        # 产物列表反映“现在还能打开的东西”：本地增删文件时让工作台首页重过滤。
        self.file_model.rowsRemoved.connect(self._artifacts_maybe_changed)
        self.tree = WorkspaceTree()
        self.tree.setObjectName("workspaceFileTree")
        self.tree.setModel(self.file_model)
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(14)
        self.tree.setIconSize(QSize(16, 16))
        for signal in (self.tree.expanded, self.tree.collapsed):
            signal.connect(lambda index: self.file_model.dataChanged.emit(index, index, [Qt.ItemDataRole.DecorationRole]))
        self.tree.setAnimated(False)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for index in range(1, 4):
            self.tree.hideColumn(index)
        self.tree.clicked.connect(self._tree_clicked)
        self.tree.activated.connect(self._tree_clicked)
        self.results = WorkspaceResults()
        self.results.setWordWrap(False)
        self.results.setIconSize(QSize(16, 16))
        self.results.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.results.itemClicked.connect(lambda item: self.open_file(item.data(Qt.ItemDataRole.UserRole)))
        self.results.itemActivated.connect(lambda item: self.open_file(item.data(Qt.ItemDataRole.UserRole)))
        self.file_views = QStackedWidget()
        self.file_views.addWidget(self.tree)
        self.file_views.addWidget(self.results)
        column.addWidget(self.file_views, 1)
        self.body.addWidget(self.explorer)
        self.viewer = CanvasPane()
        self.viewer.setMinimumWidth(0)
        self.viewer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        view = QVBoxLayout(self.viewer)
        view.setContentsMargins(0, 0, 0, 0)
        view.setSpacing(0)
        self.viewer_bar = _PaneHeaderBar(self.viewer, height=None)
        self.viewer_bar.setObjectName("workspaceViewerBar")
        set_ui_height(self.viewer_bar, 36)
        toolbar = QHBoxLayout(self.viewer_bar)
        toolbar.setContentsMargins(14, 4, 12, 4)
        toolbar.setSpacing(6)
        self._viewer_file_icon = QLabel(self.viewer_bar)
        self._viewer_file_icon.setFixedSize(16, 16)
        self._viewer_file_icon.hide()
        toolbar.addWidget(self._viewer_file_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self.viewer_name = QLabel("文件预览")
        self.viewer_name.setObjectName("workspaceFileTitle")
        self.viewer_name.setMinimumWidth(0)
        self.viewer_name.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.viewer_name.setTextFormat(Qt.TextFormat.PlainText)
        self.viewer_name.installEventFilter(self)
        self._viewer_file_dir = QLabel('', self.viewer_bar)
        self._viewer_file_dir.setObjectName('workspaceChangeFileDir')
        self._viewer_file_dir.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._viewer_file_dir.setTextFormat(Qt.TextFormat.PlainText)
        title_group = QWidget()
        title_group.setMinimumWidth(0)
        title_group.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title_layout = QHBoxLayout(title_group)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(6)
        # 标题按 stretch 吃掉整行余量，不靠自身的 sizeHint 定宽。反过来（标签先给
        # 自己算好宽度）会连锁：某次量到 0 宽 → 文本被省略成「…」→ sizeHint 跟着
        # 变窄 → 布局再也不给它空间，文件名就永远只剩一个「…」。
        title_layout.addWidget(self.viewer_name, 0)
        title_layout.addWidget(self._viewer_file_dir, 1)
        toolbar.addWidget(title_group, 1)
        # Secondary actions live in the menu; keep their state for shortcuts
        # and the Markdown / HTML renderer without occupying the header.
        self.secondary_controls = QWidget(self.viewer_bar)
        self.secondary_controls.hide()
        secondary = QHBoxLayout(self.secondary_controls)
        secondary.addWidget(self.view_modes, 0, Qt.AlignmentFlag.AlignVCenter)
        self.attach_button = QPushButton()
        self.attach_button.setObjectName('workspaceAttach')
        self.attach_button.setProperty('preserveEditorSelection', True)
        self.attach_button.setToolTip('加入当前对话')
        self.attach_button.clicked.connect(self.attach_context)
        self.attach_button.setEnabled(False)
        self.attach_button.setProperty('workspaceIcon', 'chat_add')
        # viewer_bar 高度随字号档缩（36 设计 px，上下 margin 各 4），按钮 28 设计
        # px 在 1.0 档恰好占满内容区、零余量——字号 12 时条只剩 31px，写死的
        # 28px 放不下，布局整体溢出、按钮顶格下摆，中心偏离条中心 2.5px。
        # 尺寸随档缩放（`set_ui_size`，实时切档由 _fit_control 重应用）后内容区
        # 永远容得下。
        set_ui_size(self.attach_button, 28)
        self.attach_button.setAccessibleName('加入对话')
        # 与 header 里那组 32px 按钮同一口径（`row.setAlignment(…, AlignVCenter)`）：
        # viewer_bar 高度随字号缩（36 设计 px），按钮固定 28px，字号 12 时内容区
        # 只剩 23px 放不下——没有对齐标记时布局把按钮顶格摆在内容区顶部，中心
        # 偏离条中心 2.5px。上下 margin 对称（4/4），格内垂直居中在任何字号都归零。
        toolbar.addWidget(self.attach_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.find_button = self._tool('search', '查找当前文件 · Ctrl+F', lambda: self.code_find.open(), secondary, scaled=True)
        self.copy_artifact = self._tool("copy", "复制当前内容", self.copy_content, secondary, scaled=True)
        self.metadata = QLabel()
        self.metadata.setObjectName("workspaceMuted")
        self.metadata.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        secondary.addWidget(self.metadata)
        self.zoom_out = self._tool("minus", "缩小图片", lambda: self.alter_zoom(-25), secondary)
        self.zoom_label = QLabel("适应")
        self.zoom_label.setFixedWidth(36)
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        secondary.addWidget(self.zoom_label)
        self.zoom_in = self._tool("plus", "放大图片", lambda: self.alter_zoom(25), secondary)
        self.fit_button = self._tool("fit", "适应窗口 / 原始尺寸", self.toggle_fit, secondary)
        self.save_button = self._tool("save", "另存为副本…", self.save_image, toolbar, scaled=True)
        self.more_button = self._tool('more', '更多文件操作', self._file_menu, toolbar, scaled=True)
        # ⋯ 是开关不是单向触发：再点一次收起交给 PopupToggle（它认 press 和 dblclick，
        # 判开关统一走 popup_open）。只挂一次，弹层每次重建不用重挂。
        self.file_menu_popup = None
        PopupToggle.attach(self.more_button, lambda: popup_open(self.file_menu_popup),
                           self._close_file_menu)
        view.addWidget(self.viewer_bar)
        self.breadcrumb = QLabel()
        self.breadcrumb.setObjectName('workspaceBreadcrumb')
        self.breadcrumb.setTextFormat(Qt.TextFormat.PlainText)
        self.breadcrumb.setWordWrap(True)
        self.breadcrumb.hide()
        view.addWidget(self.breadcrumb)
        self.code_find = CodeFind(self)
        view.addWidget(self.code_find)
        self.pages = QStackedWidget()
        view.addWidget(self.pages, 1)
        self.empty = QLabel("从左侧目录选择图片或文件\n\n在这里预览，聊天可继续进行")
        self.empty.setObjectName("workspaceEmpty")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.pages.addWidget(self.empty)
        self.text = WorkspaceCode()
        self.text.setObjectName("workspaceText")
        self.text.setReadOnly(True)
        self.text.setFont(workspace_mono_font(12))
        self.pages.addWidget(self.text)
        self.image_scroll = RevealScrollArea()
        self.image_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.image_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.canvas = ImageCanvas()
        self.image_scroll.setWidget(self.canvas)
        self.image_scroll.viewport().installEventFilter(self)
        self.pages.addWidget(self.image_scroll)
        self.changes_page = QWidget()
        self.changes_page.setObjectName('workspaceChanges')
        change_layout = QVBoxLayout(self.changes_page)
        change_layout.setContentsMargins(0, 0, 0, 0)
        change_layout.setSpacing(0)
        self.changes_caption = QLabel("本会话的文件变更 · 相对最早保留的检查点")
        self.changes_caption.setWordWrap(True)
        self.changes_caption.setObjectName("workspaceMuted")
        self.changes_caption.hide()
        # 变更页只答一个问题：「这一路改了什么」。来源只有本会话与某一张回合卡片
        # 的快照；Git 的暂存、提交、推送在独立窗口里（desktop_git_window）。
        self.change_source = QTabBar(self.changes_page)
        self.change_source.setObjectName('workspaceChangeSource')
        self.change_source.setDrawBase(False)
        self.change_source.setExpanding(False)
        self.change_source.setUsesScrollButtons(True)
        self.change_source.addTab('本会话')
        self.change_source.addTab('本轮')
        self.change_source.setTabEnabled(1, False)
        self.change_source.setTabVisible(1, False)
        self.change_source.setCurrentIndex(0)
        self.change_source.currentChanged.connect(self._change_source)
        self.change_source.setFixedHeight(42)
        self.change_source.hide()
        self.change_totals = DiffStatsLabel('暂无文件改动')
        self.change_totals.setObjectName('workspaceChangeTotals')
        self.change_totals.setMinimumWidth(0)
        self.change_totals.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        self.change_data = QWidget()
        self.change_data.setObjectName('workspaceChangeData')
        split_layout = QHBoxLayout(self.change_data)
        split_layout.setContentsMargins(0, 0, 0, 0)
        self.change_splitter = _HairlineSplitter(Qt.Orientation.Horizontal)
        self.change_splitter.setHandleWidth(2)
        self.change_splitter.setChildrenCollapsible(False)
        split_layout.addWidget(self.change_splitter)
        self.change_sidebar = QWidget()
        self.change_sidebar.setObjectName('workspaceChangeSidebar')
        self.change_sidebar.setMinimumWidth(225)
        left = QVBoxLayout(self.change_sidebar)
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(0)
        sidebar_head = _PaneHeaderBar(self.change_sidebar, height=40)
        heading = QHBoxLayout(sidebar_head)
        heading.setContentsMargins(14, 0, 10, 0)
        heading.setSpacing(4)
        heading.addWidget(self.change_totals, 1)
        self.change_refresh_button = self._tool('refresh', '刷新变更', self.refresh, heading)
        self.change_menu = self._tool('more', '变更操作', lambda: self._change_menu(self.change_menu), heading)
        self.change_menu_popup = None
        PopupToggle.attach(self.change_menu, lambda: popup_open(self.change_menu_popup),
                           self._close_change_menu)
        left.addWidget(sidebar_head)
        self._change_filter_wrap = _PaneHeaderBar(self.change_sidebar, height=34)
        filter_row = QHBoxLayout(self._change_filter_wrap)
        filter_row.setContentsMargins(14, 0, 10, 0)
        filter_row.setSpacing(7)
        self._change_filter_icon = QLabel(self._change_filter_wrap)
        self._change_filter_icon.setFixedSize(14, 14)
        filter_row.addWidget(self._change_filter_icon)
        self.change_filter = QLineEdit(self._change_filter_wrap)
        self.change_filter.setObjectName('workspaceChangeFilter')
        self.change_filter.setPlaceholderText('筛选文件')
        self.change_filter.setClearButtonEnabled(True)
        self.change_filter.textChanged.connect(self._search_changed)
        filter_row.addWidget(self.change_filter, 1)
        left.addWidget(self._change_filter_wrap)
        self.change_splitter.addWidget(self.change_sidebar)
        self.change_detail = QStackedWidget()
        self.change_prompt = _ChangesPromptPage(self, self.change_detail)
        self.change_prompt.setObjectName('workspaceChangePrompt')
        self.change_detail.addWidget(self.change_prompt)
        self.change_detail_body = QWidget()
        self.change_detail.addWidget(self.change_detail_body)
        self.change_splitter.addWidget(self.change_detail)
        self.change_splitter.setStretchFactor(1, 1)
        self.change_splitter.setSizes([235, 565])
        self._change_layout = QVBoxLayout(self.change_detail_body)
        self._change_layout.setContentsMargins(0, 0, 0, 0)
        self._change_layout.setSpacing(0)
        change_layout.addWidget(self.change_data, 1)
        self.change_splitter.splitterMoved.connect(lambda *_: self._elide_change_header())
        self.change_list = RevealListWidget(self.change_sidebar)
        self.change_list.setObjectName('workspaceChangedFiles')
        self.change_list.setMinimumWidth(0)
        self.change_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.change_list.currentRowChanged.connect(self._select_change)
        self.change_list.itemClicked.connect(self._preview_change_item)
        self.change_list.itemActivated.connect(self._open_change_item)
        self.change_list.setItemDelegate(WorkbenchChangeDelegate(self.change_list))
        left.addWidget(self.change_list, 1)

        self.change_actions = _PaneHeaderBar(self.change_detail_body, height=40)
        self.change_actions.setObjectName('workspaceChangeToolbar')
        change_actions = QHBoxLayout(self.change_actions)
        change_actions.setContentsMargins(14, 0, 12, 0)
        change_actions.setSpacing(6)
        self._change_file_icon = QLabel(self.change_actions)
        self._change_file_icon.setFixedSize(16, 16)
        change_actions.addWidget(self._change_file_icon)
        self._change_file_title = QLabel('', self.change_actions)
        self._change_file_title.setObjectName('workspaceChangeFileTitle')
        self._change_file_title.setMinimumWidth(0)
        self._change_file_title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        change_actions.addWidget(self._change_file_title)
        self._change_file_dir = QLabel('', self.change_actions)
        self._change_file_dir.setObjectName('workspaceChangeFileDir')
        self._change_file_dir.setMinimumWidth(0)
        self._change_file_dir.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        change_actions.addWidget(self._change_file_dir, 1)
        change_actions.addSpacing(6)
        self._change_file_stats = DiffStatsLabel('', self.change_actions)
        self._change_file_stats.setObjectName('workspaceChangeFileStats')
        change_actions.addWidget(self._change_file_stats)
        change_actions.addSpacing(2)
        self.open_changed = self._tool('open_file', '打开文件', self.open_selected_change, change_actions)
        self.review_changed = self._tool('chat_add', '加入对话 · 全部变更差异', self.attach_changes, change_actions)
        self.save_changes = self._tool('save', '导出补丁 (.patch)', self.export_patch, change_actions)
        self.save_changes.setEnabled(False)
        self.diff = WorkspaceCode()
        self.diff.setObjectName('workspaceDiff')
        self.diff.set_diff_bands(True)
        self.diff.highlighter.setDocument(None)
        self.diff.setReadOnly(True)
        self.diff.setFont(workspace_mono_font(12))
        self.diff.setPlaceholderText("这个会话还没有改动过的文件")
        self.diff_highlighter = DiffHighlighter(self.diff.document())
        self._change_layout.addWidget(self.change_actions)
        self._change_layout.addWidget(self.diff, 1)
        self._update_change_state()
        self.pages.addWidget(self.changes_page)
        self.document_preview = DocumentPreview()
        self.document_preview.setObjectName("artifactDocumentPreview")
        self.document_preview.setOpenLinks(False)
        self.document_preview.setOpenExternalLinks(False)
        self.document_preview.anchorClicked.connect(lambda url: self.open_url(url.toString()))
        self.document_preview.setFont(text_font(16))
        self.document_preview.setContentsMargins(0, 0, 0, 0)
        self.document_preview.document().setDocumentMargin(16)
        self.pages.addWidget(self.document_preview)
        self.document_text = RevealPlainTextEdit()
        self.document_text.setObjectName('workspaceDocumentText')
        self.document_text.setReadOnly(True)
        self.document_text.setFont(text_font(16))
        self.pages.addWidget(self.document_text)
        self.home = WorkbenchHome(self, self._action_icon)
        self.pages.addWidget(self.home)
        self.workspace_page = WorkspaceFiles(self)
        self.pages.addWidget(self.workspace_page)
        self.browser_page = WorkspaceBrowser(self)
        self._browser_pages = [self.browser_page]
        self.pages.addWidget(self.browser_page)
        self.terminal_page = WorkspaceTerminal(self)
        self._terminal_pages = [self.terminal_page]
        self.pages.addWidget(self.terminal_page)
        # 后台任务详情按 terminal id 缓存：关掉标签页就随页面一起销毁，
        # 但**不**终止进程——那是「后台任务」面板的取消按钮的职责。
        self._background_pages = {}
        toolbar.removeWidget(self.metadata)
        self.metadata.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.metadata.setContentsMargins(12, 4, 12, 6)
        view.addWidget(self.metadata)
        self.metadata.hide()
        self.body.addWidget(self.viewer)
        self.body.setStretchFactor(1, 1)
        self.body.setSizes([200, 520])
        self.body.splitterMoved.connect(self._remember_explorer_width)
        self._image_controls(False)
        self.pages.setCurrentWidget(self.home)
        for control in (self.attach_button, self.view_modes, self.find_button, self.copy_artifact):
            control.hide()
        self.tabs.currentChanged.connect(self._tab_changed)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self._add_tab(self.TAB_HOME, None, "新标签页", "新标签页：打开浏览器、查看工作空间、查看变更或终端")
        self.tabs.setCurrentIndex(0)
        self._tab_changed(0)
        self._terminal_warmed = False
        self.divider = WorkspaceEdge(self)
        self.divider.setObjectName('workspaceDivider')
        self.divider.raise_()

    def apply_palette(self):
        self.dark = theme.is_dark()
        self._animation_palette = theme.animation_enabled()
        elevated, ink, muted, border, hover = (theme.token(key) for key in
                                               ("field", "ink", "muted", "border", "hover"))
        selection = theme.token("selected")
        divider = theme.token("sidebar_border")
        if self._animation_palette:
            elevated = theme.token('glass_bg')
            hover = 'rgba(36,73,94,120)'
            selection = 'rgba(36,73,94,140)'
            divider = theme.token('border_strong')
        close_hover = 'rgba(255,255,255,20)' if self.dark else 'rgba(0,0,0,15)'
        close_pressed = 'rgba(255,255,255,32)' if self.dark else 'rgba(0,0,0,24)'
        ui_sans_css = "'Segoe UI', 'Microsoft YaHei UI', 'PingFang SC', 'Resource Han Rounded CN'"
        code_mono_css = WORKSPACE_MONO_FONT_STACK_CSS
        theme.apply_stylesheet(self, f"""
            QWidget#fileWorkspace {{ background:transparent; color:{ink}; border:0; font-family:{ui_sans_css}; }}
            #fileWorkspace QWidget {{ color:{ink}; background:transparent; font-family:{ui_sans_css}; font-size:12.5px; font-weight:400; border:0; }}
            #fileWorkspace QPlainTextEdit {{ font-family:{code_mono_css}; font-size:12px; }}
            #fileWorkspace QTextBrowser {{ background:transparent; color:{ink}; selection-background-color:{selection}; selection-color:{ink}; padding:0; font-size:16px; }}
            #fileWorkspace QPlainTextEdit#workspaceDocumentText {{ font-family:{typography.font_css()}; font-size:16px; }}
            #fileWorkspace QTabBar#artifactViewModes::tab {{ border:0; padding:4px 10px 6px 10px; min-width:24px; color:{muted}; background:transparent; }}
            #fileWorkspace QTabBar#artifactViewModes::tab:selected {{ background:{elevated}; color:{ink}; border-radius:6px; }}
            #fileWorkspace QTabBar#artifactViewModes::tab:disabled {{ color:{theme.token('faint')}; }}
            #fileWorkspace #workspaceHeader {{ border-bottom:1px solid {theme.token('hairline')}; }}
            #fileWorkspace #workspaceViewerBar {{ border:0; }}
            #fileWorkspace #workspaceExplorer {{ background:transparent; border-right:1px solid {divider}; }}
            #fileWorkspace #workspaceMuted {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workspaceEmpty {{ color:{muted}; padding:24px; font-size:14px; }}
            #fileWorkspace #workspaceProjectMark {{ background:{elevated}; border-radius:7px; color:{muted}; font-size:19px; }}
            #fileWorkspace #workspaceProjectMark:hover {{ background:{hover}; }}
            #fileWorkspace #workspaceExplorerToggle:checked {{ background:{selection}; color:{ink}; }}
            #fileWorkspace #workspaceTitle {{ font-weight:700; padding:0 5px; }}
            #fileWorkspace #workspaceFileTitle {{ font-weight:500; font-size:12.5px; color:{ink}; }}
            #fileWorkspace #workbenchActions {{ background:transparent; }}
            #fileWorkspace QPushButton#workbenchAction {{ background:transparent; border:0; padding:0; }}
            #fileWorkspace #workspaceBrowserBar, #fileWorkspace #workspaceTerminalBar {{ border:0; }}
            #fileWorkspace #workspaceBrowserUrl {{ background:transparent; border:0; border-radius:0; padding:0; color:{ink}; }}
            #fileWorkspace #workspaceBrowserUrl:focus {{ background:transparent; }}
            #fileWorkspace #workspaceBrowserBody {{ background:transparent; }}
            #fileWorkspace #workspaceTerminalOutput {{ font-family:{code_mono_css}; background:transparent; padding:0; font-size:14px; }}
            #fileWorkspace #workspaceTerminalShell {{ font-family:{code_mono_css}; font-size:11px; }}
            #fileWorkspace #workspaceTerminalWhere {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workspaceTerminalMark {{ color:{muted}; }}
            #fileWorkspace #workspaceTerminalPrompt {{ background:transparent; border-top:1px solid {divider}; }}
            #fileWorkspace #workspaceTerminalInput {{ background:transparent; border:0; border-radius:0; padding:2px 0; }}
            #fileWorkspace QPushButton#workspaceBrowserAction, #fileWorkspace QPushButton#workspaceTerminalAction {{ color:{theme.token('ink_soft')}; padding:4px 12px; border:1px solid {border}; border-radius:7px; background:{elevated}; }}
            #fileWorkspace QPushButton#workspaceBrowserAction:hover, #fileWorkspace QPushButton#workspaceTerminalAction:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton#workbenchEntry {{ text-align:left; color:{ink}; padding:7px 10px; border-bottom:1px solid {theme.token('hairline')}; border-radius:0; }}
            #fileWorkspace #workspaceBreadcrumb {{ color:{muted}; padding:8px 14px; font-size:12px; border-bottom:1px solid {divider}; }}
            #fileWorkspace #workspaceAttach {{ color:{ink}; padding:3px; border:0; border-radius:6px; }}
            #fileWorkspace #workbenchArtifactHeading {{ text-align:left; color:{muted}; padding:0 8px; }}
            #fileWorkspace #workspaceFilesTitle {{ color:{ink}; font-size:12.5px; font-weight:500; }}
            #fileWorkspace #workspaceChangesEmptyTitle {{ color:{muted}; font-size:13px; font-weight:400; }}
            #fileWorkspace #workspaceChangeFileTitle {{ color:{ink}; font-size:12.5px; font-weight:500; }}
            #fileWorkspace #workspaceChangeFileDir {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workspaceChangeFileStats {{ font-size:11.5px; font-family:{code_mono_css}; }}
            #fileWorkspace QPushButton {{ padding:3px; border-radius:6px; color:{muted}; }}
            #fileWorkspace QPushButton[circleTool="true"] {{ padding:0; border-radius:16px; }}
            #fileWorkspace QPushButton:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton:disabled {{ color:{theme.token("faint")}; }}
            #fileWorkspace QPushButton:focus {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton:pressed {{ background:{selection}; }}
            /* 页签关闭按钮：仅在悬停于关闭按钮时铺一枚圆形浅底（border-radius 为尺寸一半），
               其余状态下透明；focus 同样透明，避免键盘回落残留底色。 */
            #fileWorkspace QPushButton[workspaceTabClose="true"] {{ background:transparent; border:0; border-radius:11px; padding:0; }}
            #fileWorkspace QPushButton[workspaceTabClose="true"]:hover,
            #fileWorkspace QPushButton[workspaceTabClose="true"][tabCloseHover="true"] {{ background:{close_hover}; }}
            #fileWorkspace QPushButton[workspaceTabClose="true"]:focus {{ background:transparent; }}
            #fileWorkspace QPushButton[workspaceTabClose="true"]:pressed {{ background:{close_pressed}; }}
            #fileWorkspace QLineEdit {{ background:{elevated}; border:1px solid {border}; border-radius:5px; padding:6px; }}
            #fileWorkspace QLineEdit:focus {{ background:{hover}; }}
            #fileWorkspace QTreeView, #fileWorkspace QListWidget {{ background:transparent; outline:0; }}
            #fileWorkspace QTreeView::item, #fileWorkspace QListWidget::item {{ height:27px; border-radius:5px; padding-right:4px; }}
            #fileWorkspace QTreeView::item:hover:!selected, #fileWorkspace QListWidget::item:hover:!selected {{ background:{hover}; }}
            #fileWorkspace QTreeView::item:selected, #fileWorkspace QListWidget::item:selected {{ background:{selection}; color:{ink}; }}
            #fileWorkspace QTreeView::branch {{ image:none; }}
            #fileWorkspace QTreeView::branch:selected {{ background:{selection}; border-radius:0; }}
            #fileWorkspace QTreeView::item:selected {{ border-top-left-radius:0; border-bottom-left-radius:0; }}
            #fileWorkspace QPlainTextEdit {{ background:transparent; color:{ink}; selection-background-color:{selection}; selection-color:{ink}; padding:12px; }}
            #fileWorkspace QTabBar {{ border:0; background:transparent; }}
            #fileWorkspace QTabBar::tab {{ background:transparent; color:{muted}; padding:6px 9px; border-radius:6px; max-width:180px; }}
            #fileWorkspace QTabBar::tab:selected {{ background:{selection}; color:{ink}; }}
            #fileWorkspace QTabBar::tab:hover {{ background:{hover}; }}
            #fileWorkspace QTabBar#workspaceChangeSource {{ border-bottom:1px solid {divider}; }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab {{
                padding:10px 12px; margin-right:4px; min-width:40px; max-width:120px;
                border:0; border-bottom:2px solid transparent; border-radius:0;
                font-size:13px; color:{muted}; background:transparent;
            }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab:selected {{
                color:{ink}; border-bottom-color:{ink}; background:transparent;
            }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab:hover:!selected {{ background:{hover}; }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab:disabled {{ color:{theme.token('faint')}; }}
            #fileWorkspace #workspaceChanges > QLabel#workspaceMuted {{ padding:9px 0 10px; font-size:12px; color:{muted}; }}
            #fileWorkspace #workspaceChangeTotals {{ padding:0 0 10px; font-size:12px; }}
            #fileWorkspace #workspaceEmptyTitle {{ color:{muted}; font-size:13px; font-weight:400; }}
            #fileWorkspace #workspaceChangedFiles {{ border:0; background:transparent; padding:6px 4px; }}
            #fileWorkspace #workspaceChangedFiles::item {{ padding:0; margin:0; border-radius:7px; }}
            #fileWorkspace QAbstractScrollArea::corner {{ background:transparent; border:0; }}
            #fileWorkspace QTabBar#workbenchTabs::tab {{ padding:0 12px; border-radius:16px; color:{ink}; }}
            #fileWorkspace QTabBar#workbenchTabs::tab:selected {{ background:{selection if self._animation_palette else '#29292e' if self.dark else '#f2f2f2'}; font-weight:700; }}
            #fileWorkspace #workspaceBrowserTitle {{ font-size:13px; font-weight:400; color:{muted}; }}
            #fileWorkspace #workspaceBrowserHint {{ font-size:12.5px; color:{muted}; }}
            #fileWorkspace #workspaceBrowserProgress {{ border:0; background:transparent; }}
            #fileWorkspace #workspaceBrowserProgress::chunk {{ background:{muted}; }}
            #fileWorkspace QTreeView#workspaceFullTree,
            #fileWorkspace QTreeView#workspaceFullTree::item {{ font-family:{ui_sans_css}; font-size:12.5px; }}
            #fileWorkspace #workspaceFullTree::item {{ height:30px; font-size:12.5px; padding-left:2px; background:transparent; border:0; }}
            #fileWorkspace #workspaceFullTree::item:hover:!selected,
            #fileWorkspace #workspaceFullTree::item:selected,
            #fileWorkspace #workspaceFullTree::branch,
            #fileWorkspace #workspaceFullTree::branch:selected {{ background:transparent; border:0; }}
            #fileWorkspace #workspaceFilesFilter {{ background:{elevated}; border:1px solid {border}; border-radius:8px; padding:5px 10px; font-size:12.5px; }}
            #fileWorkspace #workspaceFilesFilter:focus {{ border-color:{theme.token('border_strong')}; background:{theme.token('sheet')}; }}
            #fileWorkspace #workspaceFindBar {{ background:transparent; border:0; }}
            #fileWorkspace #workspaceFindQuery {{ background:{elevated}; border:1px solid {border}; border-radius:8px; padding:4px 10px; font-size:12.5px; }}
            #fileWorkspace #workspaceFindQuery:focus {{ border-color:{theme.token('border_strong')}; background:{theme.token('sheet')}; }}
            #fileWorkspace QPushButton#workspaceFindNext {{ background:{elevated}; border:1px solid {border}; border-radius:7px; padding:4px 10px; font-size:12px; color:{ink}; }}
            #fileWorkspace QPushButton#workspaceFindNext:hover {{ background:{hover}; }}
            #fileWorkspace QPushButton#workspaceFindClose {{ background:transparent; border:0; border-radius:6px; padding:0; color:{muted}; }}
            #fileWorkspace QPushButton#workspaceFindClose:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace #workspaceChangeFilter, #fileWorkspace #workspaceChangeFilter:focus {{ background:transparent; border:0; border-radius:0; padding:0; font-size:12.5px; color:{ink}; }}
            #fileWorkspace #workspaceChangeSidebar {{ border:0; }}
            #fileWorkspace #workspaceChangeTotals {{ color:{ink}; font-size:12.5px; font-weight:500; padding:0; }}
            #fileWorkspace #workspaceChangePrompt {{ color:{theme.token('muted')}; font-size:13px; padding:24px; }}
            #fileWorkspace #workspaceChangeToolbar {{ padding:0; }}
            #fileWorkspace QPlainTextEdit#workspaceDiff {{ font-family:{code_mono_css}; font-size:12px; border:0; border-radius:0; padding:10px 14px 14px 0; }}
            #fileWorkspace #workspaceTerminalOutput {{ font-family:{code_mono_css}; padding:0; font-size:14px; background:transparent; }}
        """)
        self.sync_scrollbars()
        self.canvas.dark = self.dark
        self.canvas.update()
        self.divider.update()
        self.diff_highlighter.dark = self.dark
        self.diff_highlighter.rehighlight()
        self.diff.viewport().update()
        self.text.refresh_colors()
        if self._preview_kind == "text":
            self._render_document()
            self.document_preview.refresh_markdown_colors()
        if self._html_preview_page is not None:
            self._html_preview_page.sync_theme()
        self._icon_dpr = self.devicePixelRatioF()
        self.file_model.dark = self.dark
        self.project_mark.setIcon(icon("directory", muted, self._icon_dpr, size=16))
        self.project_mark.setIconSize(QSize(16, 16))
        self.tree.viewport().update()
        self.workspace_page.sync_theme()
        self.change_prompt.sync_theme()
        self._change_filter_icon.setPixmap(icon_pixmap('search', muted, self._icon_dpr, size=13))
        if self.active_path is not None:
            self._update_file_title()
        if hasattr(self, '_project_icon') and getattr(self, '_root', None) is not None:
            self._project_icon.setPixmap(
                icon_pixmap('folder_open', theme.token('ink_soft'), self._icon_dpr, size=15))
        for index, (kind, payload) in enumerate(self._tab_kinds):
            self.tabs.setTabIcon(index, self._tab_icon(kind, payload))
        for button in self.findChildren(QPushButton):
            kind = button.property("workspaceIcon")
            if button.property('workspaceTabClose'):
                self._refresh_tab_close_icon(button)
            elif kind:
                icon_size = button.iconSize().width()
                if icon_size <= 0:
                    icon_size = 18
                button.setIcon(icon(kind, muted, self._icon_dpr, size=icon_size))
                button.setIconSize(QSize(icon_size, icon_size))
        drop_item_focus_ring(self.tree)
        drop_item_focus_ring(self.results)
        self.home.sync_theme()
        if getattr(self, '_git_window', None) is not None:
            self._git_window.apply_palette()
        for browser in self._browser_pages:
            browser.sync_theme()
        if hasattr(self, "paginated_preview"):
            # 分页预览在延迟边界的子树里，样式模板得在这里补一次。
            self.paginated_preview.sync_theme()
        if hasattr(self, "video_preview"):
            # 播放器同理：卡片描边色是按主题现取的，延后边界里没人替它标脏。
            self.video_preview.apply_theme()
        self.workspace_page.tree.viewport().update()
        for terminal in self._terminal_pages:
            terminal._render()
        for page in self._background_pages.values():
            page.sync_theme()

    def warm_terminal(self):
        """启动画面期间先把终端页的视口和样式初始化一次。

        终端页第一次真正上屏时，QPlainTextEdit 要建视口、滚动条和字体度量，
        会多发一次窗口级 LayoutRequest；主窗口是逐像素透明窗，那一下被 DWM
        重新合成，用户点「打开终端」时看到对话区闪一下（重启后第一次必现）。
        只在面板还没上屏时预热，避免提前把 PTY 拉起来。
        """
        if self._terminal_warmed or self._closed or not self.isHidden():
            return
        self._terminal_warmed = True
        page = self.terminal_page
        current = self.pages.currentWidget()
        self.pages.setCurrentWidget(page)
        self.sync_scrollbars()
        page.ensurePolished()
        page.output.ensurePolished()
        layout = page.layout()
        if layout is not None:
            layout.activate()
        # 强制渲染一帧：视口、字体度量、backing store 在这里全部就位，
        # 用户第一次切到终端页时不再有任何首次初始化。
        page.output.grab()
        self.pages.setCurrentWidget(current)

    def warm_html_preview(self):
        """Pre-attach HtmlPreview's Chromium RHI surface while the main window is hidden.

        Creating a QQuickWidget-backed QWebEngineView after the translucent desktop window
        is visible forces DWM / Qt RHI recomposition, flashing the whole interface once on
        the first HTML preview click after launch.
        """
        if self._html_warmed or self._closed or not self.isHidden():
            return False
        top = self.window()
        if top is not None and top.isVisible():
            return False
        self._html_warmed = True
        page = self._html_page()
        view = page._ensure_view()
        if view is None:
            return False
        from PySide6.QtCore import QUrl
        from codepulse.desktop.workspace.desktop_workspace_browser import _set_page_lifecycle

        current = self.pages.currentWidget()
        self.pages.setCurrentWidget(page)
        page.ensurePolished()
        view.show()
        layout = page.layout()
        if layout is not None:
            layout.activate()
        view.setUrl(QUrl('about:blank'))
        page.grab()
        _set_page_lifecycle(view, active=False)
        self.pages.setCurrentWidget(current)
        return True

    def sync_scrollbars(self, width=None):
        if width is None:
            preferences = (getattr(self.host, '_appearance_preferences', None)
                           or getattr(self.host, 'preferences', None))
            width = getattr(preferences, 'scrollbar_width', 10)
        for bar in self.findChildren(RevealScrollBar):
            style = reveal_scrollbar_style(width, bar.orientation())
            if bar.styleSheet() != style:
                theme.style_widget(bar, style)

    def _action_icon(self, kind):
        """工作台动作行的字形：自绘，所以直接给 pixmap 而不是 QIcon。"""
        return icon_pixmap(kind, theme.token("muted"), self.devicePixelRatioF(), size=17)

    def refresh_toggle_icon(self):
        self.toggle_button.setIcon(icon("workspace", theme.token("ink"), self.host.devicePixelRatioF(), size=18))
        self.toggle_button.setIconSize(QSize(18, 18))

    def sync_theme(self):
        if (self.dark == theme.is_dark()
                and getattr(self, '_animation_palette', None) == theme.animation_enabled()):
            return
        # 面板不可见时整份重贴纯属白烧：apply_palette 是一次全子树样式重抛光
        # （实测 ~75ms），聊天模式下面板本来就藏在屏幕外，用户一步都看不到。
        # 留着过期的 self.dark 当"待办"标记，showEvent 里再补贴。
        if not self.isVisible():
            return
        self.apply_palette()

    def toggle_explorer(self):
        self.reveal_workspace()

    def _on_home(self):
        """当前是不是"纯页面"那一屏（新标签页 / 工作空间 / 浏览器 / 终端）。

        这些页没有查看栏，左侧目录默认不展开。按标签种类判断，不看 `pages`
        当前页：文件预览是后台读的，切到文件标签时 `pages` 还停在旧页上，
        按页面判断会晚一拍。
        """
        return self._tab_kind(self.tabs.currentIndex()) in self.PLAIN_TABS

    def _sync_explorer(self):
        # The project tree has its own workspace tab. File previews always use
        # the whole pane, including when an old directory preference was saved.
        self._compact_explorer = False
        if not self.explorer.isHidden():
            self.explorer.hide()
        if self.viewer.isHidden():
            self.viewer.show()
        narrow = self.width() < 420
        if self._showing_changes or narrow != getattr(self, '_last_change_narrow', None):
            self._place_change_list()

    def _remember_explorer_width(self, _position, _index):
        if not self._syncing_explorer and not self.explorer.isHidden() and not self.viewer.isHidden():
            self._explorer_width = max(160, min(360, self.body.sizes()[0]))
            self.host._settings.setValue("workspace/explorer_width", self._explorer_width)

    def _leave_compact_explorer(self):
        if self._compact_explorer:
            self._compact_explorer = False
            self._sync_explorer()

    def _escape(self):
        # 展开态先还原面板：整列会话都没了的时候，Esc 是唯一不用瞄准的退路。
        if self.expanded:
            self.toggle_expanded()
            return
        if self.pages.currentWidget() is self.terminal_page:
            self.terminal_page.write('\x1b')
            return
        if not self.code_find.isHidden():
            self.code_find.close_find()
        elif self.search.hasFocus() and self.search.text():
            self.search.clear()
        elif self._compact_explorer:
            self._leave_compact_explorer()
            self.tabs.setFocus()
        else:
            self.set_open(False)

    def toggle_expanded(self):
        self.host.workspace_splitter.cancel_resize()
        page = self.pages.currentWidget()
        begin_expand = getattr(page, 'begin_expand_transition', None)
        finish_expand = getattr(page, 'finish_expand_transition', None)
        if callable(begin_expand):
            begin_expand()
        with self.host.transcript.relayout_batch():
            self.expanded = not self.expanded
            self.host.workspace_column.setVisible(not self.expanded)
            self.expand_button.setToolTip('还原工作台' if self.expanded else '展开工作台')
            self.back_button.setVisible(self.expanded)
            self.host.workspace_splitter.reflow()
            self._sync_explorer()
            self._settle_panes()
            if callable(finish_expand):
                finish_expand()
            # 收起/展开是整块面板换几何：自己再标脏一次，底和内容在同一帧里落定
            # （录屏里 4.2s / 4.7~4.9s 那两段空白就是过渡帧没画到底）。
            self.update()
        # 同上，而且这一下必须同步：窗口是半透明的，几何变了却还没画的那一帧
        # 会直接透到桌面上。
        self.repaint()
        motion = getattr(self.host, '_wallpaper_motion', None)
        if motion is not None and hasattr(motion, 'note_live_media_changed'):
            motion.note_live_media_changed()

    def begin_live_resize(self):
        """分隔条拖动开始：当前页若在放 Chromium 画面，先冻成一张位图。

        `QWebEngineView` 的画面由渲染进程合成，控件几何改了要等它自己再出一帧。
        逐帧真改宽时这个空窗会被踩满：面板已经变宽，页面还停在旧尺寸，多出来
        的那块只能露出底色（2026-11-18 录屏："快速拖拽时面板填不满"）。冻住
        之后每帧只剩一次位图绘制（**按原尺寸贴，不缩放**——拉伸会让页面变形），
        面板宽度本身照旧逐帧真排；几何停稳或松手就换回真实渲染。
        """
        self._live_resizing = True
        page = self.pages.currentWidget()
        hook = getattr(page, 'begin_live_resize', None)
        return bool(hook is not None and hook())

    def end_live_resize(self):
        self._live_resizing = False
        page = self.pages.currentWidget()
        hook = getattr(page, 'end_live_resize', None)
        if hook is not None:
            hook()
        motion = getattr(self.host, '_wallpaper_motion', None)
        if motion is not None and hasattr(motion, '_sync_playback'):
            motion._sync_playback()

    def set_open(self, opened):
        if not opened and self.expanded:
            self.toggle_expanded()
        self.requested_open = bool(opened)
        if self.toggle_button.isChecked() != self.requested_open:
            self.toggle_button.setChecked(self.requested_open)
        if self.requested_open and not self.tabs.count():
            self._add_home_tab()
        description = "收起右侧栏" if self.requested_open else "打开右侧栏"
        self.toggle_button.setAccessibleName(description)
        self.toggle_button.setToolTip(description + " (Ctrl+B)")
        self.sync_visibility()

    def sync_toggle_visibility(self, visible=None):
        """顶栏那枚面板开关只在面板**收起**时留着。

        面板打开后，收起入口已经在面板自己的标题栏里（`close_panel`）——太阳
        旁边再挂一枚同样的开关就是重复件，还占掉对话标题的横向空间（截图反馈）。
        收起时必须把它放回来：这是除 Ctrl+B / 视图菜单之外，鼠标唯一能点到的
        重新打开入口。`visible` 由 `sync_visibility` 算好后传入，避免重复推导。
        """
        if visible is None:
            visible = not self.isHidden()
        button = getattr(self, "toggle_button", None)
        if button is None:
            return
        # 已经一致就别动：`setVisible` 会触发一次布局，顶栏每 500ms 同步一次。
        if button.isHidden() == bool(visible):
            return
        button.setVisible(not visible)

    def sync_visibility(self, *_):
        if self._closed:
            return
        was_hidden = self.isHidden()
        visible = (not self._closed and self.requested_open
                   and self.host.main_stack.currentWidget() is self.host.chat_panel)
        changed = (not was_hidden) != visible
        transcript = self.host.transcript
        with transcript.relayout_batch() if changed else nullcontext():
            if visible and was_hidden and not self._terminal_warmed:
                self.warm_terminal()
            self.setVisible(visible)
            splitter = getattr(self.host, 'workspace_splitter', None)
            if splitter is not None:
                splitter.reflow()
            if changed:
                self._settle_panes()
            else:
                # Main-stack changes still need immediate header/sidebar state
                # even when the file pane was already hidden (e.g. settings).
                self.host._layout_stage()
        self.sync_toggle_visibility(visible)
        if visible:
            self.poll_timer.start()
            self.sync_context()
            if was_hidden and self.search.text().strip():
                self.search_timer.start()
            if (was_hidden and self.active_path is not None
                    and self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE):
                unchanged = (
                    self._preview_kind is not None
                    and not is_html_file(self.active_path)
                    and self._preview_stamp is not None
                    and self._preview_stamp == file_stamp(self.active_path)
                )
                if not unchanged:
                    self._load_preview(self.active_path)
        else:
            self.poll_timer.stop()
            self.search_timer.stop()
            for job in self._jobs.values():
                job.cancelled.set()

    def _settle_panes(self):
        """Flush only our layout hierarchy, without pumping input/network events.

        The first pass may fold the project sidebar or wrap the composer tools.
        Resolve that resulting geometry before exposing the conversation again.
        """
        host = self.host
        for _ in range(2):
            for widget in (host, host.right_column, host.workspace_splitter.parentWidget(),
                           host.main_panel_shell, host.main_card, host.workspace_column, host.main_panel, host.main_stack, host.chat_panel):
                layout = widget.layout()
                if layout is not None:
                    layout.activate()
            host.workspace_splitter.reflow()
            host._layout_stage()

    def sync_context(self):
        if self._closed or self.isHidden() or getattr(self, '_live_resizing', False):
            return
        root = Path(self.host.project).resolve()
        controller = self.host.session_controller
        context = (root, controller.runtime.session_id, controller.generation)
        project_changed = root != self._root
        if project_changed:
            self._root = root
            if getattr(self, '_git_window', None) is not None:
                self._git_window.set_root(root)
            self._invalidate("preview")
            self.active_path = None
            self._image = self.canvas.image = None
            self.text.clear()
            self.paths.clear()
            # 换项目等于换一整套文件与变更：标签页全部作废，只留一张新的空面板。
            self.tabs.blockSignals(True)
            while self.tabs.count():
                self.tabs.removeTab(0)
            self.tabs.blockSignals(False)
            self._tab_kinds.clear()
            self.search.clear()
            self.project_label.setText(root.name)
            self.project_label.setToolTip(str(root))
            self.tree.setRootIndex(self.file_model.setRootPath(str(root)))
            self._showing_changes = False
            self._image_controls(False)
            self.save_button.hide()
            self._elided_title_key = None
            self.viewer_name.setText("文件预览")
            self.breadcrumb.hide()
            self.attach_button.setEnabled(False)
            self.empty.setText("从左侧目录选择图片或文件\n\n在这里预览，聊天可继续进行")
            self.metadata.clear()
            self.pages.setCurrentWidget(self.home)
            for control in (self.attach_button, self.view_modes, self.find_button, self.copy_artifact):
                control.hide()
            # 三个工具页跟着换项目：概览/入口重算，终端回到新项目根目录。
            self.workspace_page.sync_project(root)
            for browser in self._browser_pages:
                browser.sync_project(root)
            for terminal in self._terminal_pages:
                terminal.reset(root)
            self._add_tab(self.TAB_HOME, None, "新标签页",
                          "新标签页：打开浏览器、查看工作空间、查看变更或终端")
            self.tabs.setCurrentIndex(0)
            self._tab_changed(0)
        if context != self._context:
            self._context = context
            self._artifact_override = None
            self._artifact_signature = None
            self.home.set_artifacts([])
            self._turn_changes = None
            self._turn_title = ''
            self.change_source.blockSignals(True)
            if self.change_source.currentIndex() == TURN_SOURCE:
                self.change_source.setCurrentIndex(SESSION_SOURCE)
            self.change_source.setTabEnabled(TURN_SOURCE, False)
            self.change_source.setTabVisible(TURN_SOURCE, False)
            self.change_source.blockSignals(False)
            self._changes_cache = {}
            self._invalidate("changes")
            self.change_rows = []
            self.change_list.clear()
            self.diff.clear()
            self.change_totals.setText('暂无文件改动')
            self.open_changed.setEnabled(False)
            self.review_changed.setEnabled(False)
            self.save_changes.setEnabled(False)
            self._update_change_state()
            self.changes_caption.setText("本会话的文件变更 · 相对最早保留的检查点")
            self._set_change_title(0)
        if project_changed:
            remembered = self._project_previews.get(root)
            if remembered is not None and remembered.is_file():
                self._display_file(remembered)
        kind = self._tab_kind(self.tabs.currentIndex())
        if kind == self.TAB_HOME:
            self._refresh_artifacts()
        if kind == self.TAB_CHANGES:
            self._load_changes()
        elif (kind == self.TAB_FILE and self.active_path is not None
                and file_stamp(self.active_path) != self._preview_stamp):
            self._load_preview(self.active_path)

    def refresh(self):
        if self.search.text().strip():
            self._search()
        if self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE and self.active_path is not None:
            self._load_preview(self.active_path)
        self.sync_context()
        # 刷新按钮对变更页也必须是"重读一遍"：以前这里只刷新 Git 面板，本会话
        # 的改动要等 1.8s 轮询或者重开标签才更新。
        if self._showing_changes:
            self._invalidate('changes')
            self._load_changes()
        if getattr(self, '_git_window', None) is not None and self._git_window.isVisible():
            self._git_window.controls.refresh(force=True)
        self.host._set_status('已刷新文件与变更', timeout_ms=1600)

    def _invalidate(self, kind):
        self._tickets[kind] += 1
        for (pending_kind, _), job in self._jobs.items():
            if pending_kind == kind:
                job.cancelled.set()

    def _submit(self, kind, function):
        self._invalidate(kind)
        ticket = self._tickets[kind]
        job = WorkspaceJob(kind, ticket, function)
        self._jobs[(kind, ticket)] = job
        job.signals.completed.connect(self._completed)
        QThreadPool.globalInstance().start(job)

    def _pending(self, kind):
        return (kind, self._tickets[kind]) in self._jobs

    @Slot(object)
    def _completed(self, payload):
        kind, ticket, result, error = payload
        job = self._jobs.pop((kind, ticket), None)
        if self._closed or ticket != self._tickets[kind] or (job and job.cancelled.is_set()):
            return
        controller = self.host.session_controller
        if self._root != Path(self.host.project).resolve() or (kind == "changes" and
                self._context != (self._root, controller.runtime.session_id, controller.generation)):
            self.sync_context()
            return
        if kind == "search":
            self.results.clear()
            if error:
                self.host._set_status("搜索失败：" + error)
                return
            paths, _limited = result
            for path in paths:
                item = QListWidgetItem(path.relative_to(self._root).as_posix())
                item.setIcon(self.file_model.path_icon(path))
                item.setData(Qt.ItemDataRole.UserRole, path)
                item.setToolTip(str(path))
                self.results.addItem(item)
        elif kind == "preview":
            self.attach_button.setEnabled(not error)
            self.metadata.hide()
            self.attach_button.setVisible(not error)
            self.view_modes.show()
            self.find_button.setVisible(not error and result['kind'] == 'text')
            self.copy_artifact.setVisible(not error)
            if error:
                self._preview_kind = None
                self.view_modes.setTabEnabled(0, False)
                self.view_modes.setTabEnabled(1, False)
                self._image_controls(False)
                self.save_button.hide()
                self.empty.setText("无法预览\n" + error)
                self.pages.setCurrentWidget(self.empty)
                return
            self._preview_kind = result["kind"]
            self._textual_document = bool(result.get('extracted_document'))
            self.view_modes.setTabText(1, '文字' if result.get('extracted_document') else '代码')
            self._image_controls(self._preview_kind == "image")
            self._sync_save_button()
            if result["kind"] == "pdf":
                self.metadata.setText(f'{result["size"]:,} 字节')
                self.document_text.setPlainText(result['text'])
                self.view_modes.setTabEnabled(0, True)
                self.view_modes.setTabEnabled(1, bool(result['text']))
                try:
                    if not hasattr(self, 'paginated_preview'):
                        from codepulse.desktop.workspace.desktop_document_preview import PaginatedPreview
                        self.paginated_preview = PaginatedPreview(self.pages)
                        self.paginated_preview.failed.connect(self._pagination_failed)
                        self.pages.addWidget(self.paginated_preview)
                        self.sync_scrollbars()
                    self.paginated_preview.load(result['pdf'])
                    # 版面页是位图，页面上选不中字：复制时退回到整份提取文本。
                    self.paginated_preview.fallback_text = result['text']
                    self.view_modes.setCurrentIndex(0)
                    self._change_view_mode(0)
                except (ImportError, OSError, ValueError, RuntimeError) as exc:
                    self._pagination_failed(str(exc))
            elif result["kind"] == "video":
                self.view_modes.setTabEnabled(0, True)
                self.view_modes.setTabEnabled(1, False)
                self.view_modes.setCurrentIndex(0)
                self.attach_button.setEnabled(False)
                self.attach_button.hide()
                self.copy_artifact.hide()
                if not hasattr(self, "video_preview"):
                    from codepulse.desktop.workspace.desktop_video import VideoPreview
                    self.video_preview = VideoPreview(self.pages)
                    self.pages.addWidget(self.video_preview)
                self.pages.setCurrentWidget(self.video_preview)
                self.video_preview.load(result["path"])
                self.metadata.setText(f'{self.active_path.suffix[1:].upper()} · {result["size"] / 1_000_000:.1f} MB')
                self.metadata.hide()
            elif result["kind"] == "image":
                self.view_modes.setTabEnabled(0, True)
                self.view_modes.setTabEnabled(1, False)
                self.view_modes.setCurrentIndex(0)
                self._image = self.canvas.image = result["image"]
                self.pages.setCurrentWidget(self.image_scroll)
                size = result["size"]
                amount = f"{size / 1_000_000:.1f} MB" if size >= 1_000_000 else f"{size / 1000:.0f} KB"
                self.metadata.setText(f"{self._image.width()} × {self._image.height()} · {amount}")
                self.viewer_name.setToolTip(f'{self.active_path.name} · {self._image.width()} × {self._image.height()} · {result["size"]:,} 字节')
                self._size_image()
            else:
                editor = self.document_text if self._textual_document else self.text
                editor.setPlainText(result["text"])
                suffix = self.active_path.suffix.lower()
                rendered = suffix in {".md", ".markdown", ".html", ".htm"}
                if not rendered:
                    self.pages.setCurrentWidget(editor)
                self.view_modes.setTabEnabled(0, rendered)
                self.view_modes.setTabEnabled(1, True)
                if suffix in {".md", ".markdown"}:
                    self._render_document()
                self.view_modes.setCurrentIndex(0 if rendered else 1)
                self._change_view_mode(self.view_modes.currentIndex())
                if result.get('extracted_document'):
                    self.metadata.setText(f'{result["size"]:,} 字节 · 文档文字提取（不含完整排版）'
                                          + (' · 内容已截取' if result['truncated'] else ''))
                    if result.get('layout_error'):
                        self.host._set_status('排版预览不可用，已显示文字：' + result['layout_error'])
                else:
                    self.metadata.setText(f'{result["size"]:,} 字节' + (" · 仅显示前 2 MB" if result["truncated"] else ""))
        elif kind == "changes":
            if error:
                self.changes_caption.setText("读取变更失败：" + error)
                self._update_change_state(error=error)
                return
            rows, omitted, *repository = result
            caption = (self._turn_title if self.change_source.currentIndex() == TURN_SOURCE else
                       "本会话的文件变更 · 相对最早保留的检查点")
            self.changes_caption.setText(caption + (f"\n{omitted} 个大文件、二进制或不可读文件未计入" if omitted else ""))
            self._set_change_title(len(rows))
            self.change_totals.setText(f'文件变更  +{sum(row[1] for row in rows)} -{sum(row[2] for row in rows)}'
                                      if rows else '暂无文件改动')
            self.open_changed.setEnabled(bool(rows))
            self.review_changed.setEnabled(bool(rows))
            self.save_changes.setEnabled(bool(rows))
            if rows == self.change_rows:
                self._update_change_state()
                return
            selected = self.change_list.currentItem().text() if self.change_list.currentItem() else None
            self.change_rows = rows
            self._update_change_state()
            self.change_list.clear()
            self._set_change_title(len(rows))
            for name, added, removed, _ in rows:
                item = QListWidgetItem(name)
                item.setData(Qt.ItemDataRole.UserRole,
                             ('M' if added and removed else 'A' if added else 'D', added, removed))
                item.setToolTip(name)
                self.change_list.addItem(item)
            if self._showing_changes:
                self._search_changed(self.change_filter.text() if self.change_filter.text() else self.search.text())
            self._sync_change_sidebar_size()
            if rows:
                index = next((i for i, row in enumerate(rows) if row[0] == selected),
                             0 if self.change_source.currentIndex() == TURN_SOURCE else -1)
                self.change_list.setCurrentRow(index)
                self._select_change(index)
            else:
                self.diff.clear()

    def _tree_clicked(self, index):
        if index.isValid() and not self.file_model.isDir(index):
            self.open_file(self.file_model.filePath(index))

    def _change_view_mode(self, index):
        if not hasattr(self, "pages") or self._showing_changes:
            return
        if self._preview_kind == "image":
            self.pages.setCurrentWidget(self.image_scroll)
        elif self._preview_kind == "video" and hasattr(self, "video_preview"):
            self.pages.setCurrentWidget(self.video_preview)
        elif self._preview_kind == "text":
            if is_html_file(self.active_path):
                # `.html` 的「预览」是 Chromium：QTextDocument 不执行脚本，
                # canvas / 模块脚本页面在那里只剩一张空页（见 `HtmlPreview`）。
                if index == 0:
                    page = self._html_page()
                    page.load(self.active_path)
                    self.pages.setCurrentWidget(page)
                else:
                    self.pages.setCurrentWidget(self.text)
                    if self._html_preview_page is not None:
                        self._html_preview_page.stop(freeze=True)
                return
            self.pages.setCurrentWidget(self.document_text if getattr(self, '_textual_document', False) else
                                        self.document_preview if index == 0 else self.text)
        elif self._preview_kind == 'pdf' and hasattr(self, 'paginated_preview'):
            self.pages.setCurrentWidget(self.paginated_preview if index == 0 else self.document_text)
            self.find_button.setVisible(index == 1)

    def _pagination_failed(self, error):
        if self._preview_kind != 'pdf':
            return
        self.view_modes.setTabEnabled(0, False)
        if self.document_text.toPlainText():
            self.view_modes.setCurrentIndex(1)
            self.pages.setCurrentWidget(self.document_text)
            self.find_button.show()
        else:
            self.empty.setText('无法显示文档排版\n' + error)
            self.pages.setCurrentWidget(self.empty)
        self.host._set_status('排版预览不可用：' + error)

    def _render_document(self):
        """把 Markdown 贴进 QTextDocument。

        `.html` 不在这里渲染：QTextDocument 只贴静态文字，脚本不跑、canvas 是空的，
        单文件网页产物在那边就是一张空页。网页走 `_change_view_mode` 里的 Chromium。
        """
        if self.active_path is None:
            return
        suffix = self.active_path.suffix.lower()
        if suffix not in {".md", ".markdown"}:
            return
        # QTextDocument.revision also changes when a theme updates formatting.
        # Compare the source itself so style-only changes cannot trigger parsing.
        source = self.text.toPlainText()
        signature = (self.active_path, source)
        if signature == getattr(self, '_document_render_signature', None):
            return
        # Theme colors come from the browser's palette. Baking them into the
        # document forced a full Markdown/HTML parse on every theme change.
        default_css = f"body {{ font-size:16px; }} pre, code {{ font-family:{WORKSPACE_MONO_FONT_STACK_CSS}; }}"
        if self.document_preview.document().defaultStyleSheet() != default_css:
            self.document_preview.document().setDefaultStyleSheet(default_css)
        self.document_preview.setMarkdown(source)
        self._document_render_signature = signature

    def _html_page(self):
        """按需创建的 Chromium 预览页；`HtmlPreview` 自己管组件缺失与加载失败。"""
        if self._html_preview_page is None:
            from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview
            self._html_preview_page = HtmlPreview(self.pages)
            # 项目根传给预览页：静态服务只暴露项目内目录（见 HtmlPreview.page_url）。
            self._html_preview_page.root = self._root
            self.pages.addWidget(self._html_preview_page)
        return self._html_preview_page

    def _search_changed(self, text):
        if self._showing_changes:
            query = text.strip().casefold()
            for index in range(self.change_list.count()):
                item = self.change_list.item(index)
                item.setHidden(query not in item.text().casefold())
            self._sync_change_sidebar_size()
            return
        self._invalidate("search")
        self.results.clear()
        self.file_views.setCurrentWidget(self.results if text.strip() else self.tree)
        if text.strip():
            self.search_timer.start()
        else:
            self.search_timer.stop()

    def _search(self):
        query = self.search.text().strip().casefold()
        if not query or self._root is None:
            return
        root = self._root
        self._submit("search", lambda cancel: search_files(root, query, cancel))

    def choose_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self.host, "在工作区打开文件", str(self.host.project))
        for path in paths:
            self.open_file(path)

    # ── 空面板上的四个动作 ───────────────────────────────────────
    #
    # 首页选择在当前标签内打开；浏览器和终端各自持有独立页面。
    def _open_action_tab(self, kind, payload, title, tooltip):
        index = self.tabs.currentIndex()
        if self._tab_kind(index) == self.TAB_HOME:
            self._tab_kinds[index] = (kind, payload)
            self.tabs.setTabText(index, title)
            self.tabs.setTabToolTip(index, tooltip)
            self.tabs.setTabIcon(index, self._tab_icon(kind, payload))
            close = self.tabs.tabButton(index, QTabBar.ButtonPosition.RightSide)
            close.setToolTip('关闭 ' + title)
            close.setAccessibleName('关闭标签页 ' + title)
        else:
            index = self._add_tab(kind, payload, title, tooltip)
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
        return index

    def _ensure_tab(self, kind, title, tooltip="", on_create=None):
        if kind != self.TAB_HOME and self._tab_kind(self.tabs.currentIndex()) == self.TAB_HOME:
            index = self._open_action_tab(kind, None, title, tooltip or title)
            if on_create is not None:
                on_create()
            return index
        index = self._find_tab(kind)
        if index < 0:
            index = self._add_tab(kind, None, title, tooltip or title)
            if on_create is not None:
                on_create()
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
        return index

    def open_url(self, url):
        """打开链接：本机文件进文件预览，其余进浏览器。

        本地的 txt/json/md/py 一旦交给浏览器，读法就变成 Chromium 自己的：
        JSON 会被它的查看器接管，在地址栏下面插一条自带样式的「Pretty-print」
        工具条和白底内容区——跟 `TAB_FILE` 的等宽高亮、行号、主题底色完全两套。
        所以本地文件统一转 `open_file`（html 也走那条路，里面有网页预览页），
        浏览器标签只留给网址与手动输入的地址。
        """
        from PySide6.QtCore import QUrl
        from codepulse.desktop.workspace.desktop_workspace_browser import local_file_path
        raw = url.toString() if isinstance(url, QUrl) else str(url)
        local = local_file_path(raw, self._root)
        if local is not None:
            self.open_file(local)
            return
        if raw.lower().startswith('file:'):
            # 聊天里的文件名链接是渲染那一刻解析成绝对地址的，文件可能在
            # 点之前就被移走/删掉了。这时交给浏览器只会铺一页 Chromium 的
            # 白屏，不如在状态栏说清楚。
            self.set_open(True)
            missing = QUrl(raw).toLocalFile() or raw
            # 措辞里带「不存在」：状态栏本身是隐藏的，真正的可见反馈是浮层
            # 提示，而它只认 "失败/无法/错误/不存在/…" 这组词。
            self.host._set_status('文件不存在或已被移动：' + missing)
            return
        self.set_open(True)
        if self._tab_kind(self.tabs.currentIndex()) != self.TAB_BROWSER:
            self.open_in_browser()
        self.browser_page.open_path(raw)

    def open_preview(self, request):
        """A worker can request navigation, but only the GUI owns this surface."""
        if request.future.done():
            return
        self.set_open(True)
        if self._tab_kind(self.tabs.currentIndex()) != self.TAB_BROWSER:
            self.open_in_browser()
        self.browser_page.open_preview(request)

    def open_in_browser(self):
        """将首页变成独立浏览器，或新增一个独立浏览器标签。"""
        if hasattr(self, "toggle_button") and not self.requested_open:
            self.set_open(True)
        browser = next((page for page in self._browser_pages
                        if self._find_tab(self.TAB_BROWSER, page) < 0), None)
        if browser is None:
            browser = WorkspaceBrowser(self)
            self._browser_pages.append(browser)
            self.pages.addWidget(browser)
        index = self._open_action_tab(self.TAB_BROWSER, browser, '新标签页',
                                      '浏览网页、搜索或打开本地 HTML')
        browser.setFocus_url()
        return index

    def reveal_workspace(self):
        """打开完整项目文件树。"""
        if hasattr(self, "toggle_button") and not self.requested_open:
            self.set_open(True)
        return self._ensure_tab(self.TAB_WORKSPACE, '文件',
                                '浏览项目目录，点击文件打开预览')

    def open_terminal(self):
        """终端标签页：在项目目录里执行命令的控制台。"""
        if hasattr(self, "toggle_button") and not self.requested_open:
            self.set_open(True)
        if self._tab_kind(self.tabs.currentIndex()) != self.TAB_HOME:
            index = self._find_tab(self.TAB_TERMINAL)
            if index >= 0:
                self.tabs.setCurrentIndex(index)
                return index
        terminal = next((page for page in self._terminal_pages
                         if self._find_tab(self.TAB_TERMINAL, page) < 0), None)
        if terminal is None:
            terminal = WorkspaceTerminal(self)
            self._terminal_pages.append(terminal)
            self.pages.addWidget(terminal)
            self.sync_scrollbars()
        # 切页、焦点转移和终端首帧渲染合并成一次上屏；只冻结工作区面板本身，
        # 不把整块透明主窗（对话区/侧栏）一起标脏重绘。
        updates = self.updatesEnabled()
        if updates:
            self.setUpdatesEnabled(False)
        try:
            return self._open_action_tab(self.TAB_TERMINAL, terminal, 'xterm-256color',
                                         '在项目目录执行命令；cd 切换目录后命令跟着新目录跑')
        finally:
            if updates:
                self.setUpdatesEnabled(True)

    def open_background_task(self, terminal_id: str):
        """后台任务详情：只读输出，按 terminal id 复用同一张标签页。"""
        from codepulse.desktop.shell.desktop_background_tasks import BackgroundTaskDetail, short_title
        self.set_open(True)
        board = getattr(self.host, "background_board", None)
        view = board.view_of(terminal_id) if board is not None else None
        title = short_title(view, 18) if view is not None else "后台任务"
        index = self._find_tab(self.TAB_BACKGROUND, terminal_id)
        if index < 0:
            page = BackgroundTaskDetail(self, terminal_id)
            self._background_pages[terminal_id] = page
            self.pages.addWidget(page)
            index = self._open_action_tab(self.TAB_BACKGROUND, terminal_id, title,
                                          f"后台任务输出：{title}")
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
        return index

    def open_file(self, path):
        path = Path(path).resolve()
        self.set_open(True)
        self._display_file(path)

    def present_tool_output(self, event):
        """Open declared deliverables, never infer them from prompt words.

        write/edit 是过程修改，不再触发自动展开——否则写一个中间脚本就把
        右侧面板顶开。只有交付声明（deliver）和媒体生成这类“天生是成品”的
        输出才值得打断用户。
        """
        from codepulse.agent import ToolPhase
        from codepulse.desktop.workspace.desktop_artifacts import artifact_path
        # Agent 自己提交/切换/推送后，Git 工作区面板不会自己知道：左栏的暂存
        # 列表、分支与 ahead/behind 只在用户手动刷新或自己操作完成时更新，会
        # 和右侧每 1.8s 轮询的 diff 明细割裂。refresh() 自带 10s 节流且 busy
        # 时跳过，这里转发是廉价的。
        if (event.phase == ToolPhase.END and event.name in GIT_MUTATING_TOOLS
                and event.result is not None and not event.result.is_error
                and getattr(self, '_git_window', None) is not None):
            self._git_window.controls.refresh()
        # 判定与路径解析只有 artifact_path 一份：这里以前又写了一遍 expanduser /
        # 项目相对路径，和产物卡片各算各的。失败的结果不打断用户，所以仍然早退。
        if (not self.host.preferences.auto_expand_artifacts or event.phase != ToolPhase.END
                or event.result is None or event.result.is_error):
            return
        path = artifact_path(event.name, event.arguments, event.result.content,
                             event.result.is_error, self.host.project)
        if path is not None and path.is_file():
            if getattr(self.host, 'busy', False):
                # 本轮还没说完：只记下最后一个成品，收尾时统一展开。运行中就把
                # 面板顶开，读起来像「结果已经出来了」，顶栏却还在跑工具。
                self._pending_output = path
                return
            self.open_file(path)

    def reveal_pending_output(self):
        """本轮结束：把运行中攒下的自动展开落到实处（取最后一个成品）。"""
        path, self._pending_output = self._pending_output, None
        if path is not None and Path(path).is_file():
            self.open_file(path)

    def active_editor(self):
        """The widget whose text is currently visible, not just the last tab flag."""
        page = self.pages.currentWidget()
        if page is self.changes_page:
            return self.diff
        if self._html_preview_page is not None and page is self._html_preview_page:
            # 网页预览页里没有可选文字（渲染结果不是文本）：复制退回到源码。
            return self.text
        if page is self.document_preview:
            return self.document_preview
        if page is self.text:
            return self.text
        if page is self.document_text:
            return self.document_text
        return None

    def copy_content(self):
        if (self._preview_kind == 'pdf' and hasattr(self, 'paginated_preview')
                and self.pages.currentWidget() is self.paginated_preview):
            self.paginated_preview.copy_selection()
            return
        if self.pages.currentWidget() is self.image_scroll and self._image is not None:
            from PySide6.QtWidgets import QApplication
            QApplication.clipboard().setImage(self._image)
            self.host._set_status("已复制图片", timeout_ms=2200)
            return
        editor = self.active_editor()
        if editor is None:
            self.host._set_status("当前视图没有可复制的内容", timeout_ms=2600)
            return
        cursor = editor.textCursor()
        content = (cursor.selectedText().replace('\u2029', '\n')
                   if cursor.hasSelection() else editor.toPlainText())
        if not content:
            self.host._set_status("当前视图没有可复制的内容", timeout_ms=2600)
            return
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(content)
        self.host._set_status("已复制选区" if cursor.hasSelection() else "已复制内容", timeout_ms=2200)

    # ── 标签页 ───────────────────────────────────────────────────
    #
    # 右侧栏是浏览器式标签栏：种类决定图标与页面，`_tab_kinds` 与 QTabBar 的
    # 下标严格一一对应。文件标签可以同时开多张，变更页与「新标签页」也是标签，
    # 浏览器与终端载荷为各自页面，独立保存导航与进程状态。
    def _tab_kind(self, index):
        return self._tab_kinds[index][0] if 0 <= index < len(self._tab_kinds) else None

    def _tab_payload(self, index):
        return self._tab_kinds[index][1] if 0 <= index < len(self._tab_kinds) else None

    def _find_tab(self, kind, payload=None):
        for index, (current, value) in enumerate(self._tab_kinds):
            if current == kind and (payload is None or value == payload):
                return index
        return -1

    def _tab_icon(self, kind, payload=None):
        dpr, muted = self.devicePixelRatioF(), theme.token("muted")
        if kind == self.TAB_FILE and payload is not None:
            return icon(file_icon_kind(payload), muted, dpr, size=16)
        return icon({self.TAB_CHANGES: "tab", self.TAB_HOME: "tab",
                     self.TAB_WORKSPACE: "folder", self.TAB_BROWSER: "browser",
                     self.TAB_TERMINAL: "terminal", self.TAB_BACKGROUND: "history"}.get(kind, "workspace"),
                    muted, dpr, size=16)

    def _add_tab(self, kind, payload=None, title="", tooltip=""):
        if kind == self.TAB_HOME and payload is None:
            self._tab_serial += 1
            payload = self._tab_serial
        index = self.tabs.addTab(title)
        self._tab_kinds.append((kind, payload))
        self.tabs.setTabIcon(index, self._tab_icon(kind, payload))
        self.tabs.setTabToolTip(index, tooltip or title)
        close = QPushButton()
        close.setFixedSize(22, 22)
        # 关掉焦点：不接键盘焦点，也就不吃 `QPushButton:focus` 那块底色，
        # 鼠标移开后会自己回到与页签同底的样子。
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close.setProperty("workspaceIcon", "close")
        close.setProperty('workspaceTabClose', True)
        self._refresh_tab_close_icon(close, hovered=False)
        close.installEventFilter(self)
        close.setToolTip("关闭 " + title)
        close.setAccessibleName("关闭标签页 " + title)
        # 首页可变为其他种类；按关闭按钮身份寻找当前标签，避免捕获过期种类。
        close.clicked.connect(lambda _checked=False, button=close: self._close_tab_button(button))
        self.tabs.setTabButton(index, QTabBar.ButtonPosition.RightSide, close)
        # 属性选择器（[workspaceTabClose="true"]）按 polish 时的属性值匹配，
        # 所以在挂到页签栏之后再让样式重算一次，常驻底色才会被清掉。
        close.style().unpolish(close)
        close.style().polish(close)
        self.tabs.sync_close_buttons()
        return index

    def _refresh_tab_close_icon(self, button, hovered=None):
        if hovered is None:
            hovered = button.underMouse()
        color = theme.token('ink') if hovered else ('#a3a6bc' if self.dark else '#818995')
        button.setIcon(icon('close', color, self.devicePixelRatioF(), size=12))
        button.setIconSize(QSize(12, 12))
        # 悬停只换 × 本身的颜色（灰 → 正文色），不铺底色；属性留着给测试和
        # 样式钩子用，也方便以后要加别的悬停效果。只有真换了状态才重算。
        hovered = bool(hovered)
        if button.property('tabCloseHover') != hovered:
            button.setProperty('tabCloseHover', hovered)
            button.style().unpolish(button)
            button.style().polish(button)
            button.update()

    def _close_tab_ref(self, ref):
        index = self._find_tab(*ref)
        if index >= 0:
            self.close_tab(index)

    def _close_tab_button(self, button):
        for index in range(self.tabs.count()):
            if self.tabs.tabButton(index, QTabBar.ButtonPosition.RightSide) is button:
                self.close_tab(index)
                return

    def _add_home_tab(self):
        """加一张「新标签页」并切到它，不改动面板开关状态。"""
        index = self._add_tab(self.TAB_HOME, None, "新标签页",
                              "新标签页：打开浏览器、查看工作空间、查看变更或终端")
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
        return index

    def new_tab(self):
        """「+」：加一张新标签页，内容是空面板上的四个动作。"""
        self._artifact_override = None
        index = self._add_home_tab()
        if hasattr(self, "toggle_button") and not self.requested_open:
            self.set_open(True)
        return index

    def show_artifacts(self, paths):
        self.set_open(True)
        self.sync_context()
        self._artifact_override = list(paths)
        self._ensure_tab(self.TAB_HOME, '新标签页')
        self.home.set_artifacts(self._artifact_override)

    def _refresh_artifacts(self):
        from codepulse.desktop.workspace.desktop_artifacts import history_artifacts
        history = self.host.conversation.history
        signature = (self._context, id(history), len(history),
                     sum(len(message.tool_results) for message in history[-2:]))
        if signature != getattr(self, '_artifact_signature', None):
            self._artifact_signature = signature
            self._session_artifacts = history_artifacts(history, self.host.project)
        paths = getattr(self, '_artifact_override', None)
        self.home.set_artifacts(paths if paths is not None else getattr(self, '_session_artifacts', []))

    def _artifacts_maybe_changed(self, *_):
        """文件树报外部增删时，让首页产物列表重过一遍存在性；没变化就原样早退。"""
        if self._closed or self._tab_kind(self.tabs.currentIndex()) != self.TAB_HOME:
            return
        if self.home.artifact_paths and self.home.isVisible():
            self.home.set_artifacts(self.home.artifact_paths)

    def _display_file(self, path):
        index = self._find_tab(self.TAB_FILE, path)
        if index < 0:
            if path not in self.paths:
                self.paths.append(path)
            index = self._add_tab(self.TAB_FILE, path, path.name, str(path))
        if self.tabs.currentIndex() == index:
            self._load_preview(path)
        else:
            self.tabs.setCurrentIndex(index)

    def _tab_changed(self, index):
        kind = self._tab_kind(index)
        if kind is None:
            return
        self.tabs.sync_close_buttons()
        self._invalidate("preview")
        self._image_controls(False)
        self.metadata.clear()
        self.metadata.hide()
        self.breadcrumb.hide()
        self.code_find.hide()
        self._showing_changes = kind == self.TAB_CHANGES
        if self._html_preview_page is not None and kind != self.TAB_FILE:
            self._html_preview_page.stop(freeze=True)
        self._sync_viewer_bar(kind)
        self.attach_button.setEnabled(False)
        self.view_modes.setTabEnabled(0, False)
        self.view_modes.setTabEnabled(1, False)
        if kind == self.TAB_CHANGES:
            self.attach_button.hide()
            self.view_modes.hide()
            self._elided_title_key = None
            self._viewer_file_icon.hide()
            self._viewer_file_dir.setText("")
            self._viewer_file_dir.hide()
            self.viewer_name.setText("工作区变更")
            self.viewer_name.show()
            self.pages.setCurrentWidget(self.changes_page)
            self.copy_artifact.show()
            self.find_button.show()
            self._place_change_list()
            self._update_change_state()
            if hasattr(self, "poll_timer") and not self.isHidden():
                self._load_changes()
        elif kind == self.TAB_FILE:
            self._place_change_list()
            self.fit, self.zoom = True, 100
            self._load_preview(self._tab_payload(index))
        else:
            # 新标签页 / 工作空间 / 浏览器 / 终端 / 后台任务：各自的页面，没有查看栏要维护。
            if kind == self.TAB_BROWSER:
                self.browser_page = self._tab_payload(index)
            elif kind == self.TAB_TERMINAL:
                self.terminal_page = self._tab_payload(index)
            page = {self.TAB_HOME: self.home,
                    self.TAB_WORKSPACE: self.workspace_page,
                    self.TAB_BROWSER: self.browser_page,
                    self.TAB_TERMINAL: self.terminal_page,
                    self.TAB_BACKGROUND: self._background_pages.get(self._tab_payload(index))}[kind]
            self._place_change_list()
            self.attach_button.hide()
            self.view_modes.hide()
            self.copy_artifact.hide()
            self.find_button.hide()
            self.pages.setCurrentWidget(page if page is not None else self.home)
            # 这些页默认不带左侧目录；上一页临时展开的目录也收回去。
            self._home_tree = False
            if kind == self.TAB_HOME:
                self._refresh_artifacts()
        self._sync_explorer()
        if kind == self.TAB_TERMINAL:
            self.terminal_page.focus_input()

    def _sync_viewer_bar(self, kind):
        """查看栏只属于文件与变更页；其余页不该有「加入对话 / 预览」这些按钮。"""
        self.viewer_bar.setVisible(kind == self.TAB_FILE)

    def close_tab(self, index):
        if not 0 <= index < len(self._tab_kinds):
            return
        kind, payload = self._tab_kinds[index]
        if kind == self.TAB_FILE:
            if payload in self.paths:
                self.paths.remove(payload)
            if not self.paths:
                self._project_previews.pop(self._root, None)
        elif kind == self.TAB_TERMINAL:
            # 关终端标签页就得停掉还在跑的命令，不能让它挂着孤儿进程。
            payload.reset(self._root or self.host.project)
        elif kind == self.TAB_BACKGROUND:
            # 关的只是"看输出"的窗口，后台进程继续跑；取消要在胶囊面板里点。
            page = self._background_pages.pop(payload, None)
            if page is not None:
                self.pages.removeWidget(page)
                page.deleteLater()
        elif kind == self.TAB_BROWSER:
            payload.sync_project(self._root or self.host.project)
        self._tab_kinds.pop(index)
        # 先静音再删：removeTab 会顺手把 currentChanged 发出来，那时下标已经对不上。
        self.tabs.blockSignals(True)
        self.tabs.removeTab(index)
        self.tabs.blockSignals(False)
        if not self.tabs.count():
            if kind == self.TAB_FILE:
                self.active_path = None
                if is_html_file(payload) and self._html_preview_page is not None:
                    self._html_preview_page.unload()
            self._artifact_override = None
            self.set_open(False)
            return
        # Removing the current tab can keep its numeric index while selecting
        # a different file, so explicitly resolve the active tab again.
        self._tab_changed(self.tabs.currentIndex())
        if kind == self.TAB_FILE and is_html_file(payload) and self._html_preview_page is not None:
            current_kind = self._tab_kind(self.tabs.currentIndex())
            current_payload = self._tab_payload(self.tabs.currentIndex())
            if current_kind != self.TAB_FILE or not is_html_file(current_payload):
                self._html_preview_page.unload()

    def _load_preview(self, path):
        self._showing_changes = False
        if self._html_preview_page is not None and not is_html_file(path):
            # 换到别的文件：网页预览页要停下，页面里的动画循环不该在后台继续跑。
            self._html_preview_page.stop(freeze=True)
        self._leave_compact_explorer()
        self._place_change_list()
        self.active_path = path
        self._project_previews[self._root] = path
        self._reveal_file(path)
        self._preview_stamp = file_stamp(path)
        self._preview_kind = None
        self.view_modes.setTabEnabled(0, False)
        self.view_modes.setTabEnabled(1, False)
        self._image = self.canvas.image = None
        self._image_controls(False)
        self.save_button.hide()
        self.metadata.clear()
        self._update_file_title()
        # 视频页不摆标题：名字已经在页签上，打开文件夹与另存为都在右侧 ⋯ 菜单里，
        # 查看栏留一行空白只会把播放器往下压。
        self.viewer_name.setVisible(path.suffix.lower() not in INLINE_VIDEO_SUFFIXES)
        self.viewer_name.setToolTip(str(path))
        display_path = path.relative_to(self._root).as_posix() if self._root and path.is_relative_to(self._root) else str(path)
        self.breadcrumb.setText(display_path)
        self.breadcrumb.setToolTip(str(path))
        self.breadcrumb.hide()
        self.attach_button.setEnabled(False)
        if (is_html_file(path) and self._html_preview_page is not None
                and self._html_preview_page.view is not None
                and (self._html_preview_page.path is None or self._html_preview_page._unloaded)):
            self.pages.setCurrentWidget(self._html_preview_page)
        else:
            self.empty.setText("正在读取…")
            self.pages.setCurrentWidget(self.empty)
        self._submit("preview", lambda cancel: read_preview(path, cancel))

    def _reveal_file(self, path):
        if self._root is None or not path.is_relative_to(self._root):
            return
        index = self.file_model.index(str(path))
        parent = index.parent()
        while parent.isValid() and parent != self.tree.rootIndex():
            self.tree.expand(parent)
            parent = parent.parent()
        if index.isValid():
            self.tree.setCurrentIndex(index)
            self.tree.scrollTo(index)

    def _directory_loaded(self, directory):
        if self.active_path is not None and self.active_path.is_relative_to(Path(directory)):
            self._reveal_file(self.active_path)

    def _load_changes(self):
        # 标签页可能在 sync_context 之前就被点开（「查看变更」不依赖面板已同步）。
        if self._root is None or self._context is None or self._pending("changes"):
            return
        if self.change_source.currentIndex() == TURN_SOURCE:
            self._completed(('changes', self._tickets['changes'], (self._turn_changes or [], 0), ''))
            return
        root, session_id, _generation = self._context
        self._submit("changes", lambda cancel: session_changes(root, session_id, cancel, self._changes_cache))

    def _change_source(self, index, *, restore_selection=True):
        self._invalidate('changes')
        self.change_rows = []
        self.change_list.clear()
        self.diff.clear()
        self.change_totals.setText('正在读取…')
        self.open_changed.setEnabled(False)
        self.review_changed.setEnabled(False)
        self.save_changes.setEnabled(False)
        self.changes_caption.setText('正在读取文件变更…')
        self._update_change_state(loading=True)
        self._load_changes()

    def _set_change_title(self, count):
        """在标签提示中保留文件数量。"""
        for index, (kind, _) in enumerate(self._tab_kinds):
            if kind == self.TAB_CHANGES:
                self.tabs.setTabText(index, '变更')
                self.tabs.setTabToolTip(index, f'{count} 个文件已更改' if count else '暂无文件更改')

    def show_changes(self):
        if hasattr(self, "toggle_button") and not self.requested_open:
            self.set_open(True)
        return self._ensure_tab(self.TAB_CHANGES, '变更', '本会话的文件变更',
                                on_create=lambda: self._set_change_title(len(self.change_rows)))

    def open_git(self):
        """提交进度是另一件事：单独一扇窗，见 `desktop_git_window`。"""
        from codepulse.desktop.workspace.desktop_git_window import open_git_window
        if self._root is None:
            self.sync_context()
        if self._root is None:
            self.host._set_status('还没有打开项目，无法使用 Git', timeout_ms=2400)
            return None
        return open_git_window(self, self._root)

    def show_turn_changes(self, rows, *, title):
        """Show exactly the clicked card's checkpoint, including deleted files."""
        self.set_open(True)
        self.sync_context()
        self._invalidate('changes')
        self._turn_changes = rows
        self._turn_title = title
        self.change_source.setTabEnabled(TURN_SOURCE, True)
        self.change_source.setTabVisible(TURN_SOURCE, True)
        if self.change_source.currentIndex() == TURN_SOURCE:
            self._change_source(TURN_SOURCE)
        else:
            self.change_source.setCurrentIndex(TURN_SOURCE)
        self.show_changes()

    def _toggle_change_filter(self):
        self._change_filter_wrap.show()
        self.change_filter.setFocus()
        self.change_filter.selectAll()

    def _update_change_state(self, *, loading=False, error=''):
        has_rows = bool(self.change_rows) and not loading and not error
        self.change_sidebar.setVisible(has_rows)
        self.change_totals.setVisible(has_rows)
        if not has_rows and self.change_filter.text():
            self.change_filter.clear()
        prompt_text = (
            '正在读取变更…' if loading else
            '无法读取变更\n' + error if error else
            '从左侧选择文件查看差异' if has_rows else
            '暂无文件变更'
        )
        self.change_prompt.set_state(prompt_text, show_header=not has_rows, tool_tip=error)
        self.change_source.setToolTip(self.changes_caption.text())
        self.review_changed.setEnabled(has_rows)
        self.save_changes.setEnabled(has_rows)
        self._select_change(self.change_list.currentRow() if has_rows else -1)
        if self._showing_changes:
            for control in (self.copy_artifact, self.find_button):
                control.setVisible(has_rows)
        if has_rows:
            self._sync_change_sidebar_size(force=True)

    def _sync_change_sidebar_size(self, *, force=False):
        if not hasattr(self, 'change_splitter'):
            return
        narrow = bool(getattr(self, '_last_change_narrow', False))
        if narrow:
            visible = sum(
                not self.change_list.item(i).isHidden()
                for i in range(self.change_list.count())
            )
            rows = min(3, max(1, visible))
            # 顶部统计栏(40) + 筛选栏(34) + 列表上下内边距(12) + rows*30：
            # 贴合实际行数（最多显示 3 行），不再把垂直分割区按 50% 分摊留出大段黑空。
            sidebar_h = 40 + 34 + 12 + rows * 30
            if force or getattr(self, '_last_change_sidebar_h', None) != sidebar_h:
                self._last_change_sidebar_h = sidebar_h
                self.change_sidebar.setMaximumHeight(sidebar_h)
                total = max(sidebar_h + 1, self.change_splitter.height())
                self.change_splitter.setSizes([sidebar_h, total - sidebar_h])
        else:
            self._last_change_sidebar_h = None
            self.change_sidebar.setMaximumHeight(16_777_215)
            if force:
                total = max(800, self.change_splitter.width())
                self.change_splitter.setSizes([235, total - 235])

    def _place_change_list(self):
        # Change review owns its sidebar independently of the optional file tree.
        file_view = self.results if self.search.text().strip() else self.tree
        if self.file_views.currentWidget() is not file_view:
            self.file_views.setCurrentWidget(file_view)
        if hasattr(self, 'change_splitter'):
            narrow = self.width() < 520
            if getattr(self, '_last_change_narrow', None) != narrow:
                self._last_change_narrow = narrow
                self.change_splitter.setOrientation(
                    Qt.Orientation.Vertical if narrow else Qt.Orientation.Horizontal)
                self.change_sidebar.setMinimumWidth(0 if narrow else 225)
                self.change_splitter.setStretchFactor(0, 0)
                self.change_splitter.setStretchFactor(1, 1)
                self._sync_change_sidebar_size(force=True)

    def _close_change_menu(self):
        if popup_open(self.change_menu_popup):
            self.change_menu_popup.close()

    def _change_menu(self, anchor_button=None):
        from codepulse.glass.controls import GlassSessionPopup
        if popup_open(self.change_menu_popup):
            self.change_menu_popup.close()
            self.change_menu_popup = None
            return
        button = anchor_button or (
            self.change_menu if self.change_sidebar.isVisible() else self.change_prompt.menu_button
        )
        current = self.change_source.currentIndex()
        has_turn_source = self.change_source.isTabEnabled(TURN_SOURCE)
        rows = bool(self.change_rows)
        entries = []
        if has_turn_source:
            for index, title in ((SESSION_SOURCE, '本会话变更'), (TURN_SOURCE, '本轮变更')):
                entries.append({'title': title, 'checked': current == index,
                                'callback': lambda i=index: self.change_source.setCurrentIndex(i)})
            entries.append((None, None))
        entries.append({'title': '刷新变更', 'callback': self.refresh})
        entries += [
            (None, None),
            # 提交进度不在这张页里：这里只留一个进它那扇窗的入口。
            {'title': 'Git 提交与推送…', 'callback': self.open_git},
        ]
        menu = GlassSessionPopup(self, entries)
        menu.setObjectName('workspaceChangeMenu')
        menu.trigger = button
        self.change_menu_popup = menu
        anchor = QRect(button.mapToGlobal(button.rect().topLeft()), button.size())
        screen = QApplication.screenAt(anchor.center()) or QApplication.primaryScreen()
        ws_bounds = QRect(self.mapToGlobal(QPoint(0, 0)), self.size()).intersected(screen.availableGeometry())
        menu.move(anchored_position(menu.size(), anchor, 'below', align='end', gap=4 - POPUP_MARGIN,
                                    bounds=ws_bounds))
        menu.show()

    def _open_change_item(self, item):
        row = self.change_list.row(item)
        self._open_change_row(row)

    def _preview_change_item(self, item):
        self._select_change(self.change_list.row(item))
        self._leave_compact_explorer()

    def open_selected_change(self):
        self._open_change_row(self.change_list.currentRow())

    def _open_change_row(self, index):
        if 0 <= index < len(self.change_rows):
            path = self._root / self.change_rows[index][0]
            if path.is_file():
                self.open_file(path)
            else:
                self.host._set_status('该文件已删除，仍可在变更视图查看原有内容')

    def _attach_text(self, key, content):
        host = self.host
        if host.busy or host._input_locked:
            host._set_status('等待当前任务完成后可加入下一轮对话', timeout_ms=2600)
            return
        other = [value for name, value in host._attached_files.items() if name != key]
        if len(other) >= 4 or len(content.encode('utf-8')) > 96_000 or sum(len(value.encode('utf-8')) for value in other) + len(content.encode('utf-8')) > 192_000:
            host._set_status('引用超出附件容量，请缩小选区或减少附件', timeout_ms=3200)
            return
        host._attached_files[key] = content
        host._refresh_attachments()
        host.input.setFocus()
        host._set_status('已加入当前对话，输入需求后发送', timeout_ms=2200)

    def attach_context(self):
        if self.active_path is None or self._preview_kind not in {"text", "image", "pdf"}:
            return
        page = self.pages.currentWidget()
        editor = self.active_editor()
        selected = (self.paginated_preview.selected_text() if self._preview_kind == 'pdf' and
                    hasattr(self, 'paginated_preview') and page is self.paginated_preview else
                    editor.textCursor().selectedText().replace('\u2029', '\n') if editor is self.document_text else '')
        if selected:
            self._attach_text(str(self.active_path) + ' (文档选区)', f'文件：{self.active_path}\n\n{selected}')
            return
        if page is self.document_preview:
            cursor = self.document_preview.textCursor()
            if cursor.hasSelection():
                key = str(self.active_path) + ' (预览选区)'
                content = (f'文件：{self.active_path}\n来源：Markdown 预览选区\n\n'
                           + cursor.selectedText().replace('\u2029', '\n'))
                self._attach_text(key, content)
                return
        cursor = self.text.textCursor()
        if self._preview_kind == 'text' and page is self.text and cursor.hasSelection():
            document = self.text.document()
            start = document.findBlock(cursor.selectionStart()).blockNumber() + 1
            end = document.findBlock(max(cursor.selectionStart(), cursor.selectionEnd() - 1)).blockNumber() + 1
            key = str(self.active_path) + f' (L{start}–L{end})'
            content = f'文件：{self.active_path}\n行号：{start}–{end}\n\n' + cursor.selectedText().replace('\u2029', '\n')
            self._attach_text(key, content)
        elif self._preview_kind == 'text' and self.metadata.text().endswith('仅显示前 2 MB'):
            self.host._set_status('文件较大，请选取需要讨论的代码后加入对话', timeout_ms=2600)
        else:
            host = self.host
            if host._input_locked:
                host._set_status('正在执行 Skill，稍候再加入对话', timeout_ms=2200)
                return
            outcome = host._add_files([str(self.active_path)])
            if outcome['locked']:
                host._set_status('正在执行 Skill，稍候再加入对话', timeout_ms=2200)
            elif outcome['added']:
                host._set_status('正在读取文档，完成后可发送' if outcome['pending']
                                 else '已加入当前对话，输入需求后发送', timeout_ms=2200)
            elif outcome['duplicates'] and not outcome['errors']:
                # 不选选区时点第二次曾经完全静默：重复附件直接 continue，
                # 状态又被 _add_files 清空，用户只能看到一模一样的界面。
                host._set_status('该文件已在当前对话中', timeout_ms=2200)

    def _change_source_name(self):
        return '本轮' if self.change_source.currentIndex() == TURN_SOURCE else '当前会话'

    def _patch_text(self):
        if not self.change_rows:
            return ''
        return (self._change_source_name() + '文件变更\n\n'
                + '\n\n'.join(row[3] for row in self.change_rows))

    def export_patch(self):
        if not self.change_rows or self._root is None:
            self.host._set_status('当前没有可另存的变更', timeout_ms=2200)
            return
        name = ('session-changes.patch', 'turn-changes.patch')[self.change_source.currentIndex()]
        target, _ = QFileDialog.getSaveFileName(
            self.host, '另存变更补丁', str(self._root / name), 'Patch (*.patch);;所有文件 (*)')
        if not target:
            return
        try:
            Path(target).write_text(self._patch_text(), encoding='utf-8')
        except OSError as exc:
            self.host._set_status('另存补丁失败：' + str(exc))
        else:
            self.host._set_status('变更已另存为补丁', timeout_ms=2200)

    def attach_changes(self):
        content = self._patch_text()
        if not content:
            return
        self._attach_text(str(self._root / (self._change_source_name() + '变更.patch')), content)

    def _elide_change_header(self):
        raw_title = getattr(self, '_raw_change_title', '')
        if not raw_title:
            return
        raw_dir = getattr(self, '_raw_change_dir', '')
        bar_w = self.change_actions.width()
        if bar_w <= 0:
            self._change_file_title.setText(raw_title)
            self._change_file_dir.setText(raw_dir)
            self._change_file_dir.setVisible(bool(raw_dir))
            return
        stats_w = self._change_file_stats.sizeHint().width() if self._change_file_stats.text() else 0
        reserve = 14 + 12 + 16 + stats_w + 3 * 26 + 52
        avail = max(40, bar_w - reserve)
        title_fm = self._change_file_title.fontMetrics()
        full_title_w = title_fm.horizontalAdvance(raw_title)
        if not raw_dir or avail <= full_title_w + 28:
            self._change_file_title.setText(title_fm.elidedText(raw_title, Qt.TextElideMode.ElideMiddle, avail))
            self._change_file_dir.setText('')
            self._change_file_dir.hide()
        else:
            self._change_file_title.setText(raw_title)
            dir_avail = max(0, avail - full_title_w - 6)
            dir_fm = self._change_file_dir.fontMetrics()
            elided_dir = dir_fm.elidedText(raw_dir, Qt.TextElideMode.ElideLeft, dir_avail)
            self._change_file_dir.setText(elided_dir)
            self._change_file_dir.setVisible(bool(elided_dir))

    def _select_change(self, index):
        selected = 0 <= index < len(self.change_rows)
        self.change_detail.setCurrentWidget(self.change_detail_body if selected else self.change_prompt)
        self.open_changed.setEnabled(selected)
        if selected:
            rel_path, added, removed, patch = self.change_rows[index]
            rel_posix = PurePosixPath(str(rel_path).replace('\\', '/'))
            self._change_file_icon.setPixmap(
                icon_pixmap(file_icon_kind(rel_path), theme.token('ink_soft'), self.devicePixelRatioF(), size=15)
            )
            self._raw_change_title = rel_posix.name
            self._raw_change_dir = '' if rel_posix.parent == PurePosixPath('.') else f'{rel_posix.parent}/'
            self._change_file_title.setToolTip(rel_path)
            self._change_file_dir.setToolTip(rel_path)
            parts = ([f'+{added}'] if added else []) + ([f'-{removed}'] if removed else [])
            self._change_file_stats.setText(' '.join(parts))
            self._elide_change_header()
            if self.diff.toPlainText() != patch:
                self.diff.set_patch(patch)
        else:
            self._raw_change_title = ''
            self._raw_change_dir = ''
            self._change_file_icon.clear()
            self._change_file_title.setText('')
            self._change_file_title.setToolTip('')
            self._change_file_dir.setText('')
            self._change_file_dir.hide()
            self._change_file_stats.setText('')
            self.diff.clear()

    def _image_controls(self, enabled):
        for widget in (self.zoom_in, self.zoom_out, self.fit_button, self.zoom_label):
            widget.setVisible(enabled)

    def _sync_save_button(self):
        """Only previews worth exporting keep a first-class「另存为」.

        A source file already lives in the project, so copying it to another
        path is a low-frequency action and belongs in ⋯. Images, PDFs and
        Office documents (whose preview may only carry extracted text) still
        need the original bytes, so they keep the button. Video already lives
        in the ⋯ menu.
        """
        kind = self._preview_kind
        useful = kind in {"image", "pdf"} or (
            kind == "text" and getattr(self, "_textual_document", False))
        self.save_button.setVisible(self.active_path is not None and useful)

    def _update_file_title(self):
        if self.active_path is not None:
            self._viewer_file_icon.setPixmap(
                icon_pixmap(file_icon_kind(self.active_path), theme.token('ink_soft'),
                            self.devicePixelRatioF(), size=15)
            )
            self._viewer_file_icon.setVisible(self.viewer_name.isVisible())
            root = self._root or (Path(self.host.project).resolve() if getattr(self.host, 'project', None) else None)
            if root and self.active_path.is_relative_to(root):
                rel_parent = self.active_path.relative_to(root).parent
                dir_text = '' if rel_parent == Path('.') else f'{rel_parent.as_posix()}/'
            else:
                dir_text = ''
            self._viewer_file_dir.setText(dir_text)
            self._viewer_file_dir.setVisible(self.viewer_name.isVisible() and bool(dir_text))
            available = max(24, self.viewer_name.parentWidget().width() - (80 if dir_text else 0))
            key = (self.active_path, dir_text, available)
            if getattr(self, '_elided_title_key', None) == key:
                return
            self._elided_title_key = key
            self.viewer_name.setText(self.viewer_name.fontMetrics().elidedText(
                self.active_path.name, Qt.TextElideMode.ElideMiddle, available))
        else:
            self._elided_title_key = None
            self._viewer_file_icon.hide()
            self._viewer_file_dir.setText('')
            self._viewer_file_dir.hide()

    def build_file_menu(self):
        """文件预览的 ⋯ 菜单。

        用应用统一的白色圆角弹层（`GlassSessionPopup`），不再用原生 `QMenu`：
        原生菜单在深色工作台里是黑底直角，跟其它弹层完全两套，而且再点一次 ⋯
        收不起来（`QMenu.exec` 是一次性阻塞调用，没有"开关"语义）。
        """
        path = self.active_path
        if path is None:
            return None
        from codepulse.desktop.workspace.desktop_artifacts import open_artifact_folder
        from codepulse.glass.controls import GlassSessionPopup
        open_folder = lambda: open_artifact_folder(self, path)   # noqa: E731
        if self._preview_kind == 'video':
            dpr = self.devicePixelRatioF()
            entries = [
                {'title': '打开文件夹', 'callback': open_folder,
                 'icon': icon('folder_menu', theme.token('ink_soft'), dpr, size=16)},
                {'title': '另存为…', 'callback': self.save_image, 'enabled': path.is_file(),
                 'icon': icon('save', theme.token('ink_soft'), dpr, size=16)},
            ]
        else:
            entries = [
                {'title': '打开文件夹', 'callback': open_folder},
                {'title': '加入对话', 'callback': self.attach_context,
                 'enabled': self.attach_button.isEnabled()},
                {'title': '复制文件路径', 'callback': lambda: self._copy_file_path(path)},
                {'title': '复制图片' if self._preview_kind == 'image' else '复制内容',
                 'callback': self.copy_content},
                {'title': '另存为…', 'callback': self.save_image, 'enabled': path.is_file()},
            ]
            if self._preview_kind == 'image':
                entries += [
                    (None, None),
                    {'title': '放大 · Ctrl+滚轮', 'callback': lambda: self.alter_zoom(25)},
                    {'title': '缩小 · Ctrl+滚轮', 'callback': lambda: self.alter_zoom(-25)},
                    {'title': '适应窗口 / 原始尺寸', 'callback': self.toggle_fit},
                ]
            elif self._preview_kind == 'pdf':
                current = self.view_modes.currentIndex()
                entries += [(None, None)]
                entries += [{'title': name, 'checked': current == index,
                             'enabled': self.view_modes.isTabEnabled(index),
                             'callback': lambda i=index: self.view_modes.setCurrentIndex(i)}
                            for index, name in enumerate(('原文排版', '文字'))]
                if current == 1:
                    entries.append({'title': '查找 · Ctrl+F', 'callback': self.code_find.open})
            elif self._preview_kind == 'text':
                entries += [(None, None),
                            {'title': '查找 · Ctrl+F', 'callback': self.code_find.open}]
                if self.view_modes.isTabEnabled(0):
                    current = self.view_modes.currentIndex()
                    entries += [{'title': name, 'checked': current == index,
                                 'callback': lambda i=index: self.view_modes.setCurrentIndex(i)}
                                for index, name in enumerate(('预览', '代码'))]
            if self.metadata.text():
                entries += [(None, None), {'title': self.metadata.text(), 'info': True}]
        menu = GlassSessionPopup(self, entries, width=248)
        menu.setObjectName('workspaceFileMenu')
        menu.trigger = self.more_button
        return menu

    def _copy_file_path(self, path):
        QApplication.clipboard().setText(str(path))

    def _close_file_menu(self):
        if popup_open(self.file_menu_popup):
            self.file_menu_popup.close()

    def _file_menu(self):
        if popup_open(self.file_menu_popup):
            self.file_menu_popup.close()
            return
        menu = self.build_file_menu()
        if menu is None:
            return
        self.file_menu_popup = menu
        anchor = QRect(self.more_button.mapToGlobal(self.more_button.rect().topLeft()),
                       self.more_button.size())
        screen = QApplication.screenAt(anchor.center()) or QApplication.primaryScreen()
        menu.move(anchored_position(menu.size(), anchor, 'below', align='end', gap=4-POPUP_MARGIN,
                                    bounds=screen.availableGeometry()))
        menu.show()

    def _size_image(self):
        if self._image is None or getattr(self, '_sizing_image', False):
            return
        self._sizing_image = True
        try:
            viewport = self.image_scroll.viewport().size()
            max_w = max(1, viewport.width() - 16)
            max_h = max(1, viewport.height() - 16)
            factor = min(1.0, max_w / self._image.width(), max_h / self._image.height()) if self.fit else 1.0
            factor *= self.zoom / 100
            width, height = round(self._image.width() * factor), round(self._image.height() * factor)
            if self.fit and self.zoom <= 100:
                width, height = min(width, max_w), min(height, max_h)
                canvas_width, canvas_height = viewport.width(), viewport.height()
            else:
                canvas_width, canvas_height = max(viewport.width(), width + 16), max(viewport.height(), height + 16)
            if self.canvas.size() != QSize(canvas_width, canvas_height):
                self.canvas.resize(canvas_width, canvas_height)
            self.canvas.target = QRectF((canvas_width - width) / 2, (canvas_height - height) / 2, width, height)
            self.zoom_label.setText("适应" if self.fit and self.zoom == 100 else f"{self.zoom}%")
            self.canvas.update()
        finally:
            self._sizing_image = False

    def alter_zoom(self, delta):
        self.zoom = max(10, min(400, self.zoom + delta))
        self._size_image()

    def toggle_fit(self):
        self.fit, self.zoom = not self.fit, 100
        self._size_image()

    def save_image(self):
        if self.active_path is None or not self.active_path.is_file():
            return
        target, _ = QFileDialog.getSaveFileName(self.host, "文件另存为", str(self.active_path))
        if not target or Path(target).resolve() == self.active_path:
            return
        try:
            shutil.copyfile(self.active_path, target)
        except OSError as exc:
            self.host._set_status("保存文件失败：" + str(exc))
        else:
            self.host._set_status("文件已保存", timeout_ms=3000)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in _WORKSPACE_FILTER_EVENTS:
            return False
        if watched is self.host:
            if kind == QEvent.Type.WindowStateChange:
                self._sync_surface_opacity()
                self.update()
            elif kind == QEvent.Type.WindowDeactivate:
                self.divider._end_drag()
            return False
        if watched.property('workspaceTabClose') and kind in (
                QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.Hide):
            # 隐藏（切走页签）时收不到 Leave，得在 Hide 上把悬停块收回来，
            # 否则这张页签再出现时会带着别人留下的深色块。
            entering = kind == QEvent.Type.Enter
            self._refresh_tab_close_icon(watched, hovered=entering)
            if entering:
                for idx in range(self.tabs.count()):
                    if self.tabs.tabButton(idx, QTabBar.ButtonPosition.RightSide) is watched:
                        if self.tabs._hovered_tab != idx:
                            self.tabs._hovered_tab = idx
                            self.tabs.sync_close_buttons()
                            self.tabs.update(self.tabs.tabRect(idx))
                        break
            elif kind == QEvent.Type.Leave:
                next_hover = self.tabs._hover_tab_from_cursor()
                if next_hover != self.tabs._hovered_tab:
                    previous, self.tabs._hovered_tab = self.tabs._hovered_tab, next_hover
                    self.tabs.sync_close_buttons()
                    for idx in (previous, next_hover):
                        if 0 <= idx < self.tabs.count():
                            self.tabs.update(self.tabs.tabRect(idx))
        if watched is self.viewer_name:
            if kind == QEvent.Type.Resize:
                self._update_file_title()
            return super().eventFilter(watched, event)
        if watched is self.image_scroll.viewport():
            if kind == QEvent.Type.Resize:
                self._size_image()
            elif kind == QEvent.Type.Wheel and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.alter_zoom(10 if event.angleDelta().y() > 0 else -10)
                return True
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        self._sync_surface_opacity()
        super().showEvent(event)
        # 隐藏期间错过了主题或字号切换（见 sync_theme / _codepulseDeferredTheme）：
        # 上屏前把登记过的样式模板、调色板和字号一次性补齐，否则面板会以旧档位
        # 闪一帧。refresh_widgets 以 self 为根时不会跳过自己。
        if (self.dark != theme.is_dark()
                or getattr(self, '_animation_palette', None) != theme.animation_enabled()):
            theme.refresh_widgets(self)
            self.apply_palette()
        elif self.devicePixelRatioF() != getattr(self, '_icon_dpr', None):
            self.apply_palette()
        from codepulse.desktop.theme.desktop_scaling import sync_deferred_typography_on_show
        sync_deferred_typography_on_show(self)
        self._fit_divider()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ScreenChangeInternal):
            if self.devicePixelRatioF() != getattr(self, '_icon_dpr', None):
                self.apply_palette()

    def _fit_divider(self):
        target = QRect(0, 0, WORKSPACE_RESIZE_GRIP, self.height())
        if self.divider.geometry() != target:
            self.divider.setGeometry(target)
            self.divider.raise_()

    def resizeEvent(self, event):
        self._sync_surface_opacity()
        super().resizeEvent(event)
        self._fit_divider()
        self._sync_explorer()
        if self._showing_changes:
            self._place_change_list()
        self._update_file_title()
        self._elide_change_header()
        show_file_title = self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE
        if self.viewer_name.isVisible() != show_file_title:
            self.viewer_name.setVisible(show_file_title)
        if not self.workbench_title.isHidden():
            self.workbench_title.hide()
        host_w = max(1, self.host.width()) if hasattr(self.host, 'width') else 1
        dominant = bool(self.expanded or self.width() >= host_w * 0.45)
        if dominant != getattr(self, '_last_dominant_width', False):
            self._last_dominant_width = dominant
            motion = getattr(self.host, '_wallpaper_motion', None)
            if motion is not None and hasattr(motion, '_sync_playback'):
                motion._sync_playback()

    def shutdown(self):
        self._closed = True
        if self._html_preview_page is not None:
            self._html_preview_page.unload()
        if hasattr(self, 'paginated_preview'):
            self.paginated_preview.shutdown()
        if hasattr(self, "video_preview"):
            from PySide6.QtCore import QUrl
            self.video_preview.player.stop()
            self.video_preview.player.setSource(QUrl())
        for terminal in self._terminal_pages:
            terminal.shutdown(wait=True)
        for browser in self._browser_pages:
            browser.shutdown()
        self.poll_timer.stop()
        self.search_timer.stop()
        for kind in self._tickets:
            self._invalidate(kind)
        self.hide()
