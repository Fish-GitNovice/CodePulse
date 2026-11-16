"""Embedded file explorer, previews and session changes beside the conversation."""
from __future__ import annotations

from pathlib import Path
from contextlib import nullcontext
from functools import lru_cache
import shutil

from PySide6.QtCore import (QByteArray, QDir, QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt,
                            QThreadPool, QTimer, Slot)
from PySide6.QtGui import (QColor, QIcon, QKeySequence, QPainter, QPainterPath, QPixmap,
                           QShortcut, QSyntaxHighlighter, QTextCharFormat, QTextFormat)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFileSystemModel, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton, QScrollArea,
    QSizePolicy, QSplitter, QSplitterHandle, QStackedWidget, QTabBar, QTextBrowser, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import set_ui_height, text_font
from codepulse.desktop.theme.desktop_popup import PopupToggle, popup_open
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.workspace.desktop_diff import ADDED_COLOR, REMOVED_COLOR, DiffStatsLabel
from codepulse.desktop.theme.desktop_scrollbars import (
    RevealListWidget, RevealPlainTextEdit, RevealScrollArea, RevealScrollAreaMixin,
    RevealScrollBar, reveal_scrollbar_style,
)
from codepulse.desktop.theme.desktop_wallpaper import bounded_number
from codepulse.desktop.workspace.desktop_file_icons import FILE_ICONS, file_icon_kind
from codepulse.desktop.workspace.desktop_workspace_widgets import (
    CodeFind, WorkbenchChangeDelegate, WorkbenchHome, WorkspaceBrowser, WorkspaceCode,
    WorkspaceResults, WorkspaceTerminal, WorkspaceTree,
    drop_item_focus_ring,
)
from codepulse.glass.surface import window_corner_radius, window_surface_path
from codepulse.glass.controls import flat_button
from codepulse.desktop.workspace.desktop_workspace_data import (
    WorkspaceJob, file_stamp, read_preview, search_files, session_changes,
)

WORKSPACE_MIN_WIDTH = 360
WORKSPACE_DEFAULT_WIDTH = 720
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
    "copy": '<rect x="8" y="8" width="13" height="13" rx="2"/><path d="M16 3H5a2 2 0 0 0-2 2v11"/>',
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
    "browser_empty": '<g stroke="none"><rect fill="currentColor" opacity=".13" x="2" y="3" width="19" height="17" rx="2"/></g><path opacity=".4" d="M2 8h19M7 8v12"/><circle cx="19" cy="18" r="3.7"/><path d="M15.4 18h7.2M19 14.3c2 2.2 2 5.2 0 7.4m0-7.4c-2 2.2-2 5.2 0 7.4"/>',
    **FILE_ICONS,
}


def icon(kind, color, dpr=1.0, size=18):
    """按目标逻辑尺寸直接渲染，而不是先画 18px 再让 QIcon 缩放。

    侧栏空间行用的是 16px，缩放下采样会把细线条糊成灰边；默认值仍是 18，
    老调用点不受影响。
    """
    return QIcon(icon_pixmap(kind, color, dpr, size))


def icon_pixmap(kind, color, dpr=1.0, size=18):
    """同一套字形直接给 QPixmap，自绘控件（工作台动作行）画图标时不用再过 QIcon。"""
    return _render_pixmap(ICONS[kind], color, float(dpr), size)


def paint_icon(painter, kind, color, rect):
    """Paint the shared SVG raster once, aligned to physical screen pixels."""
    ratio = painter.device().devicePixelRatioF()
    size = min(rect.width(), rect.height())
    pixmap = icon_pixmap(kind, color, ratio, size)
    width, height = pixmap.width() / ratio, pixmap.height() / ratio
    origin = QPointF(round((rect.x() + (rect.width() - width) / 2) * ratio) / ratio,
                     round((rect.y() + (rect.height() - height) / 2) * ratio) / ratio)
    painter.drawPixmap(origin, pixmap)


@lru_cache(maxsize=512)
def _render_pixmap(source, color, dpr, size):
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" '
           f'fill="none" color="{color}" stroke="{color}" stroke-width="1.6" stroke-linecap="round" '
           f'stroke-linejoin="round">{source}</svg>')
    pixmap = QPixmap(round(size * dpr), round(size * dpr))
    pixmap.setDevicePixelRatio(dpr)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Render in logical coordinates; the pixmap's DPR supplies the physical
        # scaling. An implicit viewport clips the right/bottom at 125% and up.
        QSvgRenderer(QByteArray(svg.encode())).render(painter, QRectF(0, 0, size, size))
    return pixmap


class WorkspaceDragPreview(QWidget):
    """拖动右栏时铺在整块分栏上的位图预览：面板边缘**真的**跟着指针走。

    为什么不直接改宽度：一次真实改宽要把两栏重画一遍，真机实测 44ms（空会话）
    ～67ms（40 条消息），而一帧预算只有 16.7ms —— 60Hz 的指针永远跟不住，
    录屏逐帧量到面板只有 14.5 次/秒的更新、中位步长 18px（2026-11-15）。

    这里换成"快照 + 只重画边界条带"：

    * 拖动开始时把两栏各抓一张位图（合计约 30ms，一次）；
    * 左栏内容锚在左外缘，右栏快照**贴着分界线**画（面板是左对齐排版：
      标签栏、动作行都贴左，内容跟着边缘走才像"真的在拖面板"）。
      早期版本把右栏快照锚在右外缘，结果变宽时边界与内容之间露出一段
      空白底色、变窄时把标签栏拦腰截断（2026-11-16 用户录屏指出的就是这两样）；
    * 落点变化只重画新旧两段快照扫过的区域；
    * 松手才 flush 一次真实布局，内容在那一次里按新宽度重新换行。

    分界线移动后露出来的空白（快照没盖到的右端）底色用快照自己的像素采，
    所以深浅色主题、壁纸都不会在这儿露出窗口背景。
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName('workspaceDragPreview')
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self._left = None
        self._right = None
        self._left_size = QSize()
        self._right_size = QSize()
        self._left_ground = QColor(Qt.GlobalColor.transparent)
        self._right_ground = QColor(Qt.GlobalColor.transparent)
        self._split = 0
        self.hide()

    @property
    def split(self):
        """当前预览落点（左侧栏宽度，分栏坐标）。"""
        return self._split

    def begin(self, splitter, use_screen=False):
        """抓两栏快照并铺开；抓不到（隐藏/空尺寸/空图）返回 False。

        `use_screen`：这一栏里 Chromium 在前面时置 True——它自己的合成器
        不归 Qt 管，`grab()` 常常拿到黑图，改从屏幕上取：内容反正已经被
        DWM 合成到屏幕上了，抓自己窗口那块区域就等于抓到了网页。
        """
        left, right = splitter.widget(0), splitter.widget(1)
        if left is None or right is None or left.isHidden() or right.isHidden():
            return False
        if min(left.width(), right.width(), left.height(), right.height()) <= 0:
            return False
        grabbed = self._screen_grab(left, right) if use_screen else None
        if use_screen and grabbed is None:
            # 抓屏都拿不到时宁可不预览：退回 grab() 只会抓到一张黑图。
            return False
        left_pixmap = self._snap(left, grabbed)
        right_pixmap = self._snap(right, grabbed)
        if left_pixmap is None or right_pixmap is None:
            return False
        self._left, self._right = left_pixmap, right_pixmap
        # 尺寸按逻辑像素记：pixmap 的宽是设备像素（150% 屏上要除以 dpr），
        # 而 drawPixmap 的落点算的是逻辑坐标。
        self._left_size, self._right_size = left.size(), right.size()
        self._left_ground = self._ground(left_pixmap)
        self._right_ground = self._ground(right_pixmap)
        host = self.parentWidget()
        origin = splitter.mapTo(host, QPoint(0, 0))
        self.setGeometry(origin.x(), origin.y(), splitter.width(), splitter.height())
        self._split = splitter.sizes()[0]
        self.update()
        self.show()
        self.raise_()
        return True

    @staticmethod
    def _snap(widget, grabbed):
        """单栏快照。抓屏路径失败就整体失败（黑快照不如预告线）。"""
        if grabbed is not None:
            full, origin, dpr = grabbed
            corner = widget.mapToGlobal(QPoint(0, 0))
            rect = QRect(round((corner.x() - origin.x()) * dpr),
                         round((corner.y() - origin.y()) * dpr),
                         round(widget.width() * dpr), round(widget.height() * dpr))
            if rect.isEmpty() or not QRect(0, 0, full.width(), full.height()).contains(rect):
                return None
            pixmap = full.copy(rect)
            return None if pixmap.isNull() else pixmap
        pixmap = widget.grab()
        return None if pixmap.isNull() else pixmap

    @staticmethod
    def _screen_grab(left, right):
        """从屏幕上抓两栏的包围矩形（一次 BitBlt，供 `_snap` 裁两块）。

        Chromium 的画面不归 Qt 管，`grab()` 拿不到（黑图）；但它已经被 DWM
        合成到屏幕上了，抓自己窗口那块区域就等于抓到了网页。区域重载吃
        逻辑像素、返回带 DPR 的 pixmap（实测 400 逻辑px → 600 物理 px）。
        """
        screen = left.screen() or QApplication.primaryScreen()
        if screen is None:
            return None
        origin = left.mapToGlobal(QPoint(0, 0))
        far = right.mapToGlobal(QPoint(right.width(), right.height()))
        area = QRect(origin, far).normalized()
        if area.isEmpty():
            return None
        pixmap = screen.grabWindow(0, area.x(), area.y(), area.width(), area.height())
        if pixmap.isNull():
            return None
        return pixmap, origin, pixmap.devicePixelRatio() or 1.0

    @staticmethod
    def _ground(pixmap):
        """快照的底色：取贴中段那一列靠下的像素，避开文字与图标。"""
        image = pixmap.toImage()
        if image.isNull() or image.width() < 1 or image.height() < 1:
            return QColor(Qt.GlobalColor.transparent)
        return image.pixelColor(image.width() // 2, max(0, image.height() - 3))

    def set_split(self, position):
        """把分界线挪到 `position`，重画新旧两段快照扫过的区域。

        右栏快照贴着分界线画，落点一变整段快照都平移了：脏区必须盖住
        新旧两个落点上的快照并集，只画 |delta| 竖带会在旧落点留下残影。
        """
        position = max(0, min(int(position), max(0, self.width())))
        previous, self._split = self._split, position
        if previous == position:
            return
        low, high = (previous, position) if previous <= position else (position, previous)
        right = min(self.width(), high + self._right_size.width())
        self.update(QRect(low, 0, right - low, self.height()))

    def finish(self):
        self.hide()
        self._left = self._right = None

    def paintEvent(self, event):
        left, right = self._left, self._right
        if left is None or right is None:
            return
        split = self._split
        height = self.height()
        with QPainter(self) as painter:
            painter.fillRect(QRect(0, 0, split, height), self._left_ground)
            painter.fillRect(QRect(split, 0, self.width() - split, height), self._right_ground)
            painter.setClipRect(QRect(0, 0, split, height))
            painter.drawPixmap(QPoint(0, 0), left)
            painter.setClipRect(QRect(split, 0, self.width() - split, height))
            # 右栏快照贴着分界线：面板内容左对齐排版，拖动时内容跟着边缘走。
            # 面板变宽超出快照的右端由上面的 right_ground 兜底（面板右缘本来
            # 就是留白），松手后那一段由真实布局按新宽度重新排出。
            painter.drawPixmap(QPoint(split, 0), right)


class WorkspaceDragGuide(QWidget):
    """拖动右栏时那条 2px 预告线：面板本身一动不动。

    现在它是**兜底**（见 `WorkspaceDragPreview`）：网页页在前、快照拿不到、
    面板隐藏/展开这些情况才用它。成本与位图预览同一量级（真机各约 2.1ms/步），
    但位图预览能让面板边缘真的跟着指针走，所以优先走那条路。

    为什么不逐帧直接改宽度：右栏每改一次宽度都要重排/重画整棵工作台子树。
    真机实测 44ms（空会话）～67ms（40 条消息），一帧预算只有 16.7ms —— 60Hz 的
    指针**物理上**跟不住。2026-11-15 录屏逐帧量出来是：拖动中面板只有 14.5 次/秒
    的更新，中位步长 18px，2/5 的帧是重复帧，19 次 66ms 冻结、5 次 100ms、
    1 次 133ms，单帧最大跳 100px（步进卡顿 + 追不上就跳）。
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName('workspaceDragGuide')
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedWidth(2)
        self.hide()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), theme.token_color('focus'))


class WorkspaceEdge(QWidget):
    """A thin divider with a stable drag target, including in expanded mode.

    The outer splitter deliberately uses a zero-width handle so hidden panels
    collapse without a wallpaper strip. A zero-width handle cannot paint the
    separator itself, and the panel's own stylesheet border is covered by its
    child pages, so draw the line in a thin overlay above the panel content.
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedWidth(WORKSPACE_RESIZE_GRIP)
        self.setCursor(Qt.CursorShape.SplitHCursor)
        self.setToolTip('拖动调整工作台宽度；会话列缩到最窄后再向左拖一段距离才收起')
        self._drag_x = None
        self._drag_left = 0
        self._drag_offset = 0
        self._awaiting_rejoin = False
        # 会话列第一次被拖到下限时，指针的横坐标：收起距离从这里开始量。
        self._collapse_origin = None
        # 「落位线」：拖动期间只移动它，松手才真的改宽度（见 WorkspaceDragGuide）。
        self._guide = None
        # 位图预览：能用就用它（面板边缘真跟手），用不了才退回落位线。
        self._preview_panel = None
        self._preview_live = False

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        splitter = self.parentWidget().host.workspace_splitter
        splitter.cancel_resize()
        # 上一次拖动若没收干净（失焦/被抢走 grab），这里把指示器一并作废。
        self._hide_preview()
        self._hide_guide()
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
            self._hide_preview()
            self._hide_guide()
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
        # 记下指针要求的位置，但**不**在这一帧动面板：一次真实的改宽度要把两栏
        # 重画一遍（真机 44–67ms，一帧预算 16.7ms），逐帧跟随必然退化成 14.5
        # 次/秒的步进 + 60~130ms 冻结（2026-11-15 录屏逐帧量到的就是这组数）。
        # 拖动期间铺一张位图预览（单步 1.08ms，面板边缘真跟手），松手才落位。
        splitter.hold_resize(left)
        self._preview(splitter, left)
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
                self._hide_preview()
                self._hide_guide()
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

    def _preview(self, splitter, width):
        """拖动期间给指针一个可见的落点。

        首选位图预览：面板本体按快照跟手（单步 1.08ms）。只有在两栏快照
        完全抓不到（面板隐藏/展开、抓屏也失败）时才退回一根 2px 预告线。
        """
        workspace = self.parentWidget()
        if workspace.expanded or workspace.isHidden() or not self.isVisible():
            self._hide_preview()
            self._hide_guide()
            return
        if self._bitmap_preview(workspace, splitter, width):
            self._hide_guide()
            return
        self._hide_preview()
        self._guide_preview(splitter, width)

    def _bitmap_preview(self, workspace, splitter, width):
        """铺位图预览；两栏快照都抓不到时返回 False（调用方退回预告线）。"""
        needs_screen = self._preview_needs_screen(workspace)
        if not self._preview_live:
            preview = self._preview_panel
            if preview is None:
                preview = WorkspaceDragPreview(workspace.host)
                self._preview_panel = preview
            if not preview.begin(splitter, use_screen=needs_screen):
                return False
            self._preview_live = True
        elif self._preview_panel.size() != splitter.size():
            # 窗口在拖动中途变了尺寸：旧快照的坐标已经对不上，作废后这一帧重抓。
            if not self._preview_panel.begin(splitter, use_screen=needs_screen):
                self._hide_preview()
                return False
        self._preview_panel.set_split(width)
        return True

    @staticmethod
    def _preview_needs_screen(workspace):
        """网页页在前时位图快照要改走抓屏路径。

        Chromium 的渲染走自己的合成器（内层 QQuickWidget），`grab()` 拿到的
        往往是黑图；但画面已经被 DWM 合成到屏幕上了，抓屏照样拿得到——
        所以这不是放弃预览的理由，只是换一条快照来源。
        """
        browser = getattr(workspace.host.file_workspace, 'browser_page', None)
        if browser is None:
            return False
        view = getattr(browser, 'view', None)
        if view is None or not view.isVisible():
            return False
        pages = getattr(browser, 'pages', None)
        return pages is None or pages.currentWidget() is view

    def _guide_preview(self, splitter, width):
        """把待落位的分栏位置画成一根预告线；面板本身保持不动。"""
        workspace = self.parentWidget()
        host = workspace.host
        edge = splitter.mapTo(host, QPoint(width, 0)).x()
        top = splitter.mapTo(host, QPoint(0, 0)).y()
        guide = self._ensure_guide()
        guide.setGeometry(edge - 1, top, 2, max(1, splitter.height()))
        if not guide.isVisible():
            guide.show()
            guide.raise_()

    def _hide_preview(self):
        self._preview_live = False
        if self._preview_panel is not None:
            self._preview_panel.finish()

    def drag_target(self):
        """拖动指示器当前落在哪个分栏位置（左侧栏宽度）；没有指示器返回 None。"""
        if self._preview_live and self._preview_panel is not None:
            return self._preview_panel.split
        return None

    def _ensure_guide(self):
        if self._guide is None:
            self._guide = WorkspaceDragGuide(self.parentWidget().host)
        return self._guide

    def _hide_guide(self):
        if self._guide is not None and self._guide.isVisible():
            self._guide.hide()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._drag_x is not None:
            self._end_drag(commit=True)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def _end_drag(self, *, commit=False):
        if self._drag_x is not None:
            splitter = self.parentWidget().host.workspace_splitter
            if commit:
                # 先落位、后收预览：落位是一次同步布局，这一轮事件循环里的
                # 重画发生在这之后——收早一帧会让旧布局在预览底下闪现。
                # flush_resize 落位的就是拖动期间 hold_resize 记住的那一个位置：
                # 指针怎么走，松手后就落在哪儿（面板只在这一次重排）。
                splitter.flush_resize()
            else:
                splitter.cancel_resize()
        self._hide_preview()
        self._hide_guide()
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

    def __init__(self):
        super().__init__()
        self.image = None
        self.dark = True
        self.target = QRectF()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if self.image is not None:
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(self.target, self.image)


class DocumentPreview(RevealScrollAreaMixin, QTextBrowser):
    """Static document rendering; embedded scripts and external resources stay inert."""

    def setMarkdown(self, source):
        from codepulse.desktop.chat.desktop_markdown import markdown_code_frames, preserve_quote_lines, style_markdown
        super().setMarkdown(preserve_quote_lines(source))
        self._markdown = True
        style_markdown(self.document())
        self._code_frames = tuple(markdown_code_frames(self.document().rootFrame()))
        self._layout_markdown_page()
        self.refresh_markdown_colors()

    def setHtml(self, source):
        self._markdown = False
        self._code_frames = ()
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
            self.refresh_markdown_colors()
            self.setTextCursor(cursor)
            self.verticalScrollBar().setValue(vertical)
            self.horizontalScrollBar().setValue(horizontal)
        else:
            self.document().setDefaultFont(text_font(16))

    def _layout_markdown_page(self):
        if not getattr(self, '_markdown', False):
            return
        from codepulse.desktop.chat.desktop_markdown import READING_WIDTH
        style = self.document().rootFrame().frameFormat()
        side = max(20, (self.viewport().width() - READING_WIDTH) / 2)
        if (style.leftMargin(), style.topMargin()) == (side, 36):
            return
        style.setLeftMargin(side)
        style.setRightMargin(side)
        style.setTopMargin(36)
        style.setBottomMargin(40)
        self.document().rootFrame().setFrameFormat(style)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_markdown_page()

    def paintEvent(self, event):
        if getattr(self, '_markdown', False):
            from codepulse.desktop.chat.desktop_markdown import CODE_RADIUS
            layout = self.document().documentLayout()
            with QPainter(self.viewport()) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                for frame in self._code_frames:
                    style = frame.frameFormat()
                    area = layout.frameBoundingRect(frame).adjusted(
                        0, style.topMargin(), 0, -style.bottomMargin())
                    area.translate(-self.horizontalScrollBar().value(), -self.verticalScrollBar().value())
                    if area.intersects(QRectF(event.rect())):
                        # 底与边分开画：边整格落在形状内侧，不再用逻辑半像素内缩。
                        theme.paint_surface(painter, area, CODE_RADIUS,
                                            fill=theme.token_color('field'),
                                            border='border_strong')
        super().paintEvent(event)
        if not getattr(self, '_markdown', False):
            return
        # QTextDocument has no one-sided block border. Draw the quote rule and
        # heading separator in document coordinates, including scroll offsets.
        offset_x = self.horizontalScrollBar().value()
        offset_y = self.verticalScrollBar().value()
        layout = self.document().documentLayout()
        from codepulse.desktop.chat.desktop_markdown import RULE_BLOCK
        block = self.cursorForPosition(self.viewport().rect().topLeft()).block()
        with QPainter(self.viewport()) as painter:
            while block.isValid():
                bounds = layout.blockBoundingRect(block).translated(-offset_x, -offset_y)
                if bounds.top() > self.viewport().height():
                    break
                if bounds.bottom() >= 0:
                    style = block.blockFormat()
                    if style.intProperty(QTextFormat.Property.BlockQuoteLevel):
                        painter.fillRect(QRectF(bounds.left(), bounds.top(), 3, bounds.height()),
                                         theme.token_color('border_strong'))
                    if style.headingLevel() in (1, 2):
                        painter.fillRect(QRectF(bounds.left(), bounds.bottom() + 3, bounds.width(), 1),
                                         theme.token_color('border_strong'))
                    elif style.boolProperty(RULE_BLOCK):
                        painter.fillRect(QRectF(bounds.left(), bounds.top(), bounds.width(), 1),
                                         theme.token_color('border_strong'))
                block = block.next()

    def refresh_markdown_colors(self):
        if getattr(self, '_markdown', False):
            from codepulse.desktop.chat.desktop_markdown import markdown_selections, refresh_markdown_frames
            self.setExtraSelections(markdown_selections(self.document()))
            refresh_markdown_frames(self.document().rootFrame())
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
            if self.parent().objectName() == 'workspaceFiles':
                return QIcon()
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


class WorkspaceFiles(QWidget):
    """Full-width, live project tree; opening a file creates a preview tab."""
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.setObjectName('workspaceFiles')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 12, 8)
        layout.setSpacing(6)
        self.search = QLineEdit()
        self.search.setPlaceholderText('筛选文件名…')
        self.search.setClearButtonEnabled(True)
        self.search.hide()
        layout.addWidget(self.search)
        self.file_model = WorkspaceFileModel(self)
        self.file_model.setReadOnly(True)
        self.file_model.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden)
        self.file_model.setOption(QFileSystemModel.Option.DontUseCustomDirectoryIcons, True)
        self.tree = WorkspaceTree()
        self.tree.setObjectName('workspaceFullTree')
        self.tree.setModel(self.file_model)
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(24)
        self.tree.setIconSize(QSize(18, 18))
        self.tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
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
        layout.addWidget(self.tree, 1)
        find = QShortcut(QKeySequence('Ctrl+F'), self, activated=self.find)
        find.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.root = None

    def find(self):
        self.search.show()
        self.search.setFocus()

    def _filter(self, text):
        self.file_model.setNameFilters(['*' + text + '*'] if text.strip() else [])

    def sync_project(self, root):
        if self.root != root:
            self.root = root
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
        menu.move(min(max(bounds.left()+4, anchor.x()), max(bounds.left()+4, bounds.right()-menu.width()-4)),
                  min(max(bounds.top()+4, anchor.y()), max(bounds.top()+4, bounds.bottom()-menu.height()-4)))
        menu.show()


class WorkbenchTabs(QTabBar):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._hovered_tab = -1
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)

    def event(self, event):
        if event.type() in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove,
                            QEvent.Type.HoverLeave, QEvent.Type.Hide):
            hovered = (self.tabAt(event.position().toPoint())
                       if event.type() in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) else -1)
            if hovered != getattr(self, '_hovered_tab', -1):
                previous, self._hovered_tab = self._hovered_tab, hovered
                self.sync_close_buttons()
                for index in (previous, hovered):
                    if 0 <= index < self.count():
                        self.update(self.tabRect(index))
        return super().event(event)

    def sync_close_buttons(self):
        for index in range(self.count()):
            close = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if close is not None:
                close.setVisible(index in (self.currentIndex(), self._hovered_tab))

    def minimumTabSizeHint(self, index):
        from codepulse.desktop.theme.desktop_typography import ui_px
        return QSize(ui_px(72 if index == self.currentIndex() else 48), ui_px(32))

    def tabSizeHint(self, index):
        from codepulse.desktop.theme.desktop_typography import ui_px
        # 宽度必须是常量：按「当前最长标题」算等宽会让整排标签在改标题时一起
        # 重排——点「打开终端」把「新标签页」换成「xterm-256color」的那一帧，
        # 所有标签同时变宽，用户看到的就是面板闪一下。
        return QSize(ui_px(144), ui_px(32))

    def paintEvent(self, event):
        # Native labels center short titles across a wide tab and paint a torn
        # edge at overflow. Keep icon and title together on the neutral pill.
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setClipRect(event.rect())
            # 只画与脏区相交的页签：动态壁纸模式下每帧都会路过这里，标签多时
            # 逐枚画图标+省略号纯属浪费。字体也只取一次。
            font = text_font(14)
            for index in range(self.count()):
                # Keep the painted pill and its contents on the same geometric center.
                # QRect.bottom()/center() lose half a pixel on even-height tabs.
                rect = QRectF(self.tabRect(index)).adjusted(0, 0, -2, 0)
                if not rect.toRect().intersects(event.rect()):
                    continue
                selected = index == self.currentIndex()
                hovered = index == self._hovered_tab
                if selected or hovered:
                    if not theme.paint_animation_surface(self, painter, rect, 9,
                                                          hover=hovered, pressed=selected):
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(QColor('#2d2d2e' if theme.is_dark() else '#f2f2f2')
                                         if selected else theme.token_color('hover'))
                        painter.drawRoundedRect(rect, 9, 9)
                self.tabIcon(index).paint(painter, QRectF(rect.left() + 10, rect.center().y() - 8.5, 17, 17).toRect())
                painter.setFont(font)
                painter.setPen(theme.token_color('ink' if selected else 'ink_soft'))
                text_rect = QRectF(rect.left() + 34, rect.top(), max(0, rect.width() - (60 if selected or hovered else 44)), rect.height())
                title = painter.fontMetrics().elidedText(self.tabText(index), Qt.TextElideMode.ElideRight, int(text_rect.width()))
                typography.draw_text_centred(painter, text_rect, title)


class DiffHighlighter(QSyntaxHighlighter):
    dark = True

    def highlightBlock(self, text):
        color = (theme.token_color('muted') if text.startswith(('+++ ', '--- ')) else
                 theme.color(ADDED_COLOR) if text.startswith('+') else
                 theme.color(REMOVED_COLOR) if text.startswith('-') else
                 QColor('#a794e9' if self.dark else '#7055aa') if text.startswith('@@') else None)
        if color:
            fmt = QTextCharFormat()
            fmt.setForeground(color)
            self.setFormat(0, len(text), fmt)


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
        self.preferred_width = bounded_number(host._settings.value("workspace/width", 0), 0, 0, 16_777_215)
        self._adjusting = False
        self._pending_position = None
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(16)
        self._resize_timer.timeout.connect(self.flush_resize)
        self.setChildrenCollapsible(False)
        # Qt extends the grab area across the adjoining panes for thin handles.
        # Keep the surfaces flush; WorkspaceEdge paints the separator itself.
        self.setHandleWidth(0)
        self.setOpaqueResize(True)
        self.splitterMoved.connect(self._moved)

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
            maximum = self.maximum_workspace_width()
            self.widget(1).setMaximumWidth(maximum)
            preferred = self.preferred_width or min(WORKSPACE_DEFAULT_WIDTH, round(available * .5))
            width = max(WORKSPACE_MIN_WIDTH, min(int(preferred), maximum))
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
            self.remember_width(self.sizes()[1])
        # The pane layouts and their viewport Resize events must settle first.
        # Share the existing zero-delay request instead of reflowing once here
        # at an intermediate width and a second time in the stage's Resize hook.
        self.host._schedule_compose_relayout()

    def request_resize(self, position):
        """Keep only the latest pointer position for the next live resize frame."""
        self._pending_position = int(position)
        if not self._resize_timer.isActive():
            self._resize_timer.start()

    def hold_resize(self, position):
        """记下指针要求的位置但**不动**面板：拖动期间只跟预告线，松手才落位。

        与 `request_resize` 共用 `_pending_position`，所以隐藏面板、展开、
        失焦这些"作废悬挂拖拽"的闸门一处都不用改。
        """
        self._resize_timer.stop()
        self._pending_position = int(position)

    def flush_resize(self):
        self._resize_timer.stop()
        position, self._pending_position = self._pending_position, None
        if (position is not None and self.count() > 1 and not self.widget(1).isHidden()
                and not getattr(self.widget(1), 'expanded', False)):
            minimum, maximum = self.getRange(1)
            position = max(minimum, min(position, maximum))
            if position != self.sizes()[0]:
                self.moveSplitter(position, 1)

    def cancel_resize(self):
        self._resize_timer.stop()
        self._pending_position = None

    def maximum_workspace_width(self):
        return max(WORKSPACE_MIN_WIDTH, self.width() - self.handleWidth() - CHAT_MIN_WIDTH)

    def remember_width(self, width):
        self.preferred_width = int(width)
        self.host._settings.setValue("workspace/width", self.preferred_width)


# 「变更」页的两个来源：本会话累计的改动，以及某一张回合卡片的快照。
# Git 的暂存/提交/推送不在这张页里，见 desktop_git_window。
SESSION_SOURCE = 0
TURN_SOURCE = 1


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
        self.setMinimumWidth(WORKSPACE_MIN_WIDTH)
        self.setMaximumWidth(16_777_215)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        # 主题切换的延迟边界：面板藏在屏幕外时（聊天模式的常态），refresh_widgets
        # 不要再下钻这棵 174+ 控件的子树逐个重抛光；showEvent 里一次性补齐。
        self.setProperty('_codepulseDeferredTheme', True)
        self.dark = theme.is_dark()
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
        # 才创建，没用过网页的人不必为它付启动开销。
        self._html_preview_page = None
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
                if theme.paint_animation_backdrop(self, painter, self.rect(), 0):
                    if header_height < self.height():
                        theme.paint_surface(painter,
                                            QRectF(0, header_height, self.width(),
                                                   self.height() - header_height), 0,
                                            fill=theme.animation_surface_color(), border=None)
                else:
                    # 没采到壁纸（动画主题但特效未激活的过渡态）：按原样整块染色。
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
            painter.fillPath(window_surface_path(self), theme.token_color("canvas"))

    def _sync_surface_opacity(self):
        # Rectangular/maximized panes paint every pixel themselves; avoid Qt
        # clearing their backing store to transparent while Chromium resizes.
        # Rounded window corners still need the normal clipped paint path.
        opaque = window_corner_radius(self) == 0
        if self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) != opaque:
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)

    def _tool(self, kind, description, callback, parent_layout):
        item = flat_button('', callback, 'workspaceTool', size=26,
                           focus_policy=Qt.FocusPolicy.TabFocus)
        item.setToolTip(description)
        item.setAccessibleName(description)
        item.setProperty("workspaceIcon", kind)
        # Clicks should not leave the keyboard-focus grey fill behind. These
        # toolbar actions remain reachable by Tab, like the adjacent controls.
        parent_layout.addWidget(item)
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
        self.view_modes = QTabBar()
        self.view_modes.setObjectName("artifactViewModes")
        self.view_modes.setDrawBase(False)
        self.view_modes.setExpanding(False)
        self.view_modes.addTab("预览")
        self.view_modes.addTab("代码")
        self.view_modes.setTabToolTip(0, "图片、Markdown 与静态 HTML 预览；不执行网页脚本")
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
        row.addWidget(self.tabs, 0, Qt.AlignmentFlag.AlignVCenter)
        self.open_button = self._tool("plus", "新建标签页", self.new_tab, row)
        row.addStretch(1)
        self.expand_button = self._tool('expand', '展开工作台', self.toggle_expanded, row)
        self.close_panel = self._tool("workspace", "收起右侧栏", lambda: self.set_open(False), row)
        self.close_panel.setObjectName("artifactClose")
        # Match the tab pill and theme action: equal hit areas, equal top/bottom gaps.
        for control in (self.open_button, self.expand_button, self.close_panel):
            control.setFixedSize(32, 32)
            row.setAlignment(control, Qt.AlignmentFlag.AlignVCenter)
        outer.addWidget(self.header)
        self.body = QSplitter(Qt.Orientation.Horizontal)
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
        self.search.addAction(icon("search", "#a3a6bc"), QLineEdit.ActionPosition.LeadingPosition)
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
        self.viewer = QWidget()
        self.viewer.setMinimumWidth(0)
        self.viewer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        view = QVBoxLayout(self.viewer)
        view.setContentsMargins(0, 0, 0, 0)
        view.setSpacing(0)
        self.viewer_bar = QWidget()
        self.viewer_bar.setObjectName("workspaceViewerBar")
        set_ui_height(self.viewer_bar, 36)
        toolbar = QHBoxLayout(self.viewer_bar)
        toolbar.setContentsMargins(18, 4, 12, 4)
        toolbar.setSpacing(8)
        self.viewer_name = QLabel("文件预览")
        self.viewer_name.setObjectName("workspaceFileTitle")
        self.viewer_name.setMinimumWidth(0)
        self.viewer_name.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.viewer_name.setTextFormat(Qt.TextFormat.PlainText)
        self.viewer_name.installEventFilter(self)
        title_group = QWidget()
        title_group.setMinimumWidth(0)
        title_group.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title_layout = QHBoxLayout(title_group)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(8)
        title_layout.addWidget(self.viewer_name)
        self.folder_button = self._tool('folder_menu', '打开文件夹', self._open_preview_folder, title_layout)
        self.folder_button.hide()
        title_layout.addStretch(1)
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
        self.attach_button.setToolTip('把当前文件或选中的代码作为附件加入当前对话')
        self.attach_button.clicked.connect(self.attach_context)
        self.attach_button.setEnabled(False)
        self.attach_button.setProperty('workspaceIcon', 'plus')
        self.attach_button.setFixedSize(28, 28)
        self.attach_button.setAccessibleName('加入对话')
        toolbar.addWidget(self.attach_button)
        self.find_button = self._tool('search', '查找当前文件 · Ctrl+F', lambda: self.code_find.open(), secondary)
        self.copy_artifact = self._tool("copy", "复制当前内容", self.copy_content, secondary)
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
        self.save_button = self._tool("save", "文件另存为", self.save_image, toolbar)
        self.more_button = self._tool('more', '更多文件操作', self._file_menu, toolbar)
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
        self.text.setFont(text_font(13, mono=True))
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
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

        self.change_data = QWidget()
        self.change_data.setObjectName('workspaceChangeData')
        split_layout = QHBoxLayout(self.change_data)
        split_layout.setContentsMargins(0, 0, 0, 0)
        self.change_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.change_splitter.setHandleWidth(1)
        self.change_splitter.setChildrenCollapsible(False)
        split_layout.addWidget(self.change_splitter)
        self.change_sidebar = QWidget()
        self.change_sidebar.setObjectName('workspaceChangeSidebar')
        self.change_sidebar.setMinimumWidth(150)
        left = QVBoxLayout(self.change_sidebar)
        left.setContentsMargins(16, 30, 12, 12)
        left.setSpacing(6)
        heading = QHBoxLayout()
        heading.addWidget(self.change_totals, 1)
        self.change_menu = self._tool('more', '变更来源与操作', self._change_menu, heading)
        self.change_menu_popup = None
        PopupToggle.attach(self.change_menu, lambda: popup_open(self.change_menu_popup),
                           self._close_change_menu)
        left.addLayout(heading)
        self.change_filter = QLineEdit()
        self.change_filter.setPlaceholderText('筛选更改文件…')
        self.change_filter.setClearButtonEnabled(True)
        self.change_filter.textChanged.connect(self._search_changed)
        self.change_filter.hide()
        left.addWidget(self.change_filter)
        self.change_splitter.addWidget(self.change_sidebar)
        self.change_detail = QStackedWidget()
        self.change_prompt = QLabel('请选择一个文件查看详情')
        self.change_prompt.setObjectName('workspaceChangePrompt')
        self.change_prompt.setWordWrap(True)
        self.change_prompt.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.change_detail.addWidget(self.change_prompt)
        self.change_detail_body = QWidget()
        self.change_detail.addWidget(self.change_detail_body)
        self.change_splitter.addWidget(self.change_detail)
        self.change_splitter.setStretchFactor(1, 1)
        self.change_splitter.setSizes([260, 440])
        self._change_layout = QVBoxLayout(self.change_detail_body)
        # 和左栏「文件变更 +N -N」那一行对齐：左栏顶部留 30，这里补到同一基线，
        # 否则工具栏按钮会比标题高出一截。
        self._change_layout.setContentsMargins(0, 22, 0, 0)
        self._change_layout.setSpacing(0)
        change_layout.addWidget(self.change_data, 1)
        self.change_list = RevealListWidget()
        self.change_list.setObjectName('workspaceChangedFiles')
        self.change_list.setMinimumWidth(0)
        self.change_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.change_list.currentRowChanged.connect(self._select_change)
        self.change_list.itemClicked.connect(self._preview_change_item)
        self.change_list.itemActivated.connect(self._open_change_item)
        self.change_list.setItemDelegate(WorkbenchChangeDelegate(self.change_list))
        self.change_actions = QWidget()
        self.change_actions.setObjectName('workspaceChangeToolbar')
        change_actions = QHBoxLayout(self.change_actions)
        change_actions.setContentsMargins(0, 7, 0, 7)
        change_actions.setSpacing(6)
        self.open_changed = QPushButton('打开文件')
        self.open_changed.setObjectName('workspaceChangeAction')
        self.open_changed.setToolTip('在右侧打开选中的文件；也可双击文件行')
        self.open_changed.clicked.connect(self.open_selected_change)
        self.review_changed = QPushButton('加入对话')
        self.review_changed.setObjectName('workspaceChangeAction')
        self.review_changed.setToolTip('把全部变更差异加入当前对话草稿')
        self.review_changed.clicked.connect(self.attach_changes)
        self.save_changes = QPushButton('导出补丁')
        self.save_changes.setObjectName('workspaceChangeAction')
        self.save_changes.setToolTip('把当前变更另存为 .patch 文件')
        self.save_changes.clicked.connect(self.export_patch)
        self.save_changes.setEnabled(False)
        change_actions.addWidget(self.open_changed)
        change_actions.addWidget(self.review_changed)
        change_actions.addWidget(self.save_changes)
        change_actions.addStretch(1)
        left.addWidget(self.change_list, 1)
        self.diff = WorkspaceCode()
        self.diff.setObjectName('workspaceDiff')
        self.diff.highlighter.setDocument(None)
        self.diff.setReadOnly(True)
        self.diff.setFont(text_font(13, mono=True))
        self.diff.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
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
        theme.apply_stylesheet(self, f"""
            QWidget#fileWorkspace {{ background:transparent; color:{ink}; border:0; }}
            #fileWorkspace QWidget {{ color:{ink}; background:transparent; font-size:14px; font-weight:400; border:0; }}
            #fileWorkspace QPlainTextEdit {{ font-family:{typography.font_css(mono=True)}; font-size:15px; }}
            #fileWorkspace QTextBrowser {{ background:transparent; color:{ink}; selection-background-color:{selection}; selection-color:{ink}; padding:0; font-size:16px; }}
            #fileWorkspace QPlainTextEdit#workspaceDocumentText {{ font-family:{typography.font_css()}; font-size:16px; }}
            #fileWorkspace QTabBar#artifactViewModes::tab {{ border:0; padding:5px 10px; min-width:24px; color:{muted}; background:transparent; }}
            #fileWorkspace QTabBar#artifactViewModes::tab:selected {{ background:{elevated}; color:{ink}; border-radius:6px; }}
            #fileWorkspace QTabBar#artifactViewModes::tab:disabled {{ color:{theme.token('faint')}; }}
            #fileWorkspace #workspaceHeader, #fileWorkspace #workspaceViewerBar {{ border-bottom:1px solid {divider}; }}
            #fileWorkspace #workspaceExplorer {{ background:transparent; border-right:1px solid {divider}; }}
            #fileWorkspace #workspaceMuted {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workspaceEmpty {{ color:{muted}; padding:24px; font-size:14px; }}
            #fileWorkspace #workspaceProjectMark {{ background:{elevated}; border-radius:7px; color:{muted}; font-size:19px; }}
            #fileWorkspace #workspaceProjectMark:hover {{ background:{hover}; }}
            #fileWorkspace #workspaceExplorerToggle:checked {{ background:{selection}; color:{ink}; }}
            #fileWorkspace #workspaceTitle {{ font-weight:700; padding:0 5px; }}
            #fileWorkspace #workspaceFileTitle {{ font-weight:700; color:{ink}; }}
            #fileWorkspace #workbenchActions {{ background:transparent; }}
            #fileWorkspace QPushButton#workbenchAction {{ background:transparent; border:0; padding:0; }}
            #fileWorkspace #workspaceBrowserBar, #fileWorkspace #workspaceTerminalBar {{ border-bottom:1px solid {divider}; }}
            #fileWorkspace #workspaceBrowserUrl {{ background:{elevated}; border:1px solid {border}; border-radius:7px; padding:6px 10px; }}
            #fileWorkspace #workspaceBrowserBody {{ background:transparent; }}
            #fileWorkspace #workspaceTerminalOutput {{ background:transparent; padding:10px 12px; }}
            #fileWorkspace #workspaceTerminalWhere {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workspaceTerminalMark {{ color:{muted}; }}
            #fileWorkspace #workspaceTerminalPrompt {{ background:transparent; border-top:1px solid {divider}; }}
            #fileWorkspace #workspaceTerminalInput {{ background:transparent; border:0; border-radius:0; padding:2px 0; }}
            #fileWorkspace QPushButton#workspaceBrowserAction, #fileWorkspace QPushButton#workspaceTerminalAction {{ color:{muted}; padding:4px 9px; border:1px solid {border}; border-radius:6px; }}
            #fileWorkspace QPushButton#workspaceBrowserAction:hover, #fileWorkspace QPushButton#workspaceTerminalAction:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton#workbenchEntry {{ text-align:left; color:{ink}; padding:7px 10px; border-bottom:1px solid {theme.token('hairline')}; border-radius:0; }}
            #fileWorkspace #workspaceBreadcrumb {{ color:{muted}; padding:8px 14px; font-size:12px; border-bottom:1px solid {divider}; }}
            #fileWorkspace #workspaceAttach {{ color:{ink}; padding:3px; border:0; border-radius:6px; }}
            #fileWorkspace #workbenchArtifactHeading {{ text-align:left; color:{muted}; padding:0 8px; }}
            #fileWorkspace QPushButton#workspaceChangeAction {{ color:{ink}; background:{elevated}; border:1px solid {border}; border-radius:7px; padding:5px 11px; }}
            #fileWorkspace QPushButton#workspaceChangeAction:hover {{ background:{hover}; border-color:{theme.token('border_strong')}; }}
            #fileWorkspace QPushButton#workspaceChangeAction:pressed {{ background:{selection}; }}
            #fileWorkspace QPushButton#workspaceChangeAction:disabled {{ color:{theme.token('faint')}; background:transparent; border-color:{border}; }}
            #fileWorkspace QPushButton {{ padding:3px; border-radius:6px; color:{muted}; }}
            #fileWorkspace QPushButton:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton:disabled {{ color:{theme.token("faint")}; }}
            #fileWorkspace QPushButton:focus {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton:pressed {{ background:{selection}; }}
            /* 页签关闭按钮：任何状态下都不画底色（用户口径：× 上不要那块方块）。
               必须显式写 background —— 只给 padding/border-radius 时 Qt 会退回
               原生按钮绘制，常驻一块 palette 按钮底；而 :hover/:focus/:pressed
               的伪类优先级高于属性选择器，通用按钮规则会漏进来，所以逐个写平。
               悬停时只让 × 本身变色（见 _refresh_tab_close_icon），不铺底色。 */
            #fileWorkspace QPushButton[workspaceTabClose="true"],
            #fileWorkspace QPushButton[workspaceTabClose="true"]:hover,
            #fileWorkspace QPushButton[workspaceTabClose="true"]:focus,
            #fileWorkspace QPushButton[workspaceTabClose="true"]:pressed {{ background:transparent; border:0; border-radius:6px; }}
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
            #fileWorkspace #workspaceChangedFiles {{ background:{elevated if self._animation_palette else theme.token('sheet_alt')}; border:1px solid {border}; border-radius:7px; padding:3px; }}
            #fileWorkspace #workspaceChangedFiles::item {{ padding:0 8px; margin:0; border-radius:4px; }}
            #fileWorkspace QPushButton#workspaceChangeAction {{ background:transparent; font-size:12px; padding:5px 8px; border-radius:6px; }}
            #fileWorkspace #workspaceDiff {{ border:1px solid {border}; border-radius:7px; padding:8px; }}
            #fileWorkspace QAbstractScrollArea::corner {{ background:transparent; border:0; }}
            #fileWorkspace QTabBar#workbenchTabs::tab {{ padding:0 10px; border-radius:9px; color:{ink}; }}
            #fileWorkspace QTabBar#workbenchTabs::tab:selected {{ background:{selection if self._animation_palette else '#29292e' if self.dark else '#f2f2f2'}; font-weight:700; }}
            #fileWorkspace #workspaceBrowserBar {{ border:0; }}
            #fileWorkspace #workspaceBrowserUrl {{ background:transparent; border:1px solid {border}; border-radius:12px; padding:0 12px; }}
            #fileWorkspace #workspaceBrowserUrl:focus {{ border-color:{theme.token('focus')}; }}
            #fileWorkspace #workspaceBrowserHint {{ font-size:15px; color:{ink}; }}
            #fileWorkspace #workspaceBrowserProgress {{ border:0; background:transparent; }}
            #fileWorkspace #workspaceBrowserProgress::chunk {{ background:{muted}; }}
            #fileWorkspace #workspaceFullTree::item {{ height:42px; font-size:15px; padding-left:5px; }}
            #fileWorkspace #workspaceChangeSidebar {{ border-right:1px solid {divider}; }}
            #fileWorkspace #workspaceChangeTotals {{ color:{muted}; font-size:12px; padding:0; }}
            #fileWorkspace #workspaceChangedFiles {{ border:0; background:transparent; padding:0; }}
            #fileWorkspace #workspaceChangePrompt {{ color:{theme.token('faint')}; font-size:13px; padding:14px; }}
            #fileWorkspace #workspaceChangeToolbar {{ padding:8px; border-bottom:1px solid {divider}; }}
            #fileWorkspace #workspaceDiff {{ border:0; border-radius:0; padding:8px; }}
            #fileWorkspace #workspaceTerminalOutput {{ padding:0; font-size:15px; background:transparent; }}
        """)
        self.sync_scrollbars()
        self.canvas.dark = self.dark
        self.canvas.update()
        self.divider.update()
        self.diff_highlighter.dark = self.dark
        self.diff_highlighter.rehighlight()
        self.text.refresh_colors()
        if self._preview_kind == "text":
            self._render_document()
            self.document_preview.refresh_markdown_colors()
        if self._html_preview_page is not None:
            self._html_preview_page.sync_theme()
        self.file_model.dark = self.dark
        self.project_mark.setIcon(icon("directory", muted, self.devicePixelRatioF(), size=16))
        self.project_mark.setIconSize(QSize(16, 16))
        self.tree.viewport().update()
        for index, (kind, payload) in enumerate(self._tab_kinds):
            self.tabs.setTabIcon(index, self._tab_icon(kind, payload))
        for button in self.findChildren(QPushButton):
            kind = button.property("workspaceIcon")
            if button.property('workspaceTabClose'):
                self._refresh_tab_close_icon(button)
            elif kind:
                button.setIcon(icon(kind, muted, self.devicePixelRatioF()))
                button.setIconSize(QSize(17, 17))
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
        page.ensurePolished()
        page.output.ensurePolished()
        layout = page.layout()
        if layout is not None:
            layout.activate()
        # 强制渲染一帧：视口、字体度量、backing store 在这里全部就位，
        # 用户第一次切到终端页时不再有任何首次初始化。
        page.output.grab()
        self.pages.setCurrentWidget(current)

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
        self.toggle_button.setIcon(icon("workspace", theme.token("ink"), self.host.devicePixelRatioF()))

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
        self.explorer.hide()
        self.viewer.show()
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
        with self.host.transcript.relayout_batch():
            self.expanded = not self.expanded
            self.host.workspace_column.setVisible(not self.expanded)
            self.expand_button.setToolTip('还原工作台' if self.expanded else '展开工作台')
            self.host.workspace_splitter.reflow()
            self._sync_explorer()
            self._settle_panes()

    def set_open(self, opened):
        if not opened and self.expanded:
            self.toggle_expanded()
        self.requested_open = bool(opened)
        if self.toggle_button.isChecked() != self.requested_open:
            self.toggle_button.setChecked(self.requested_open)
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
                           host.workspace_column, host.main_panel, host.main_stack, host.chat_panel):
                layout = widget.layout()
                if layout is not None:
                    layout.activate()
            host.workspace_splitter.reflow()
            host._layout_stage()

    def sync_context(self):
        if self._closed or self.isHidden():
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
                self.empty.setText("无法预览\n" + error)
                self.pages.setCurrentWidget(self.empty)
                return
            self._preview_kind = result["kind"]
            self._textual_document = bool(result.get('extracted_document'))
            self.view_modes.setTabText(1, '文字' if result.get('extracted_document') else '代码')
            self._image_controls(self._preview_kind == "image")
            self.folder_button.setVisible(self._preview_kind == "video")
            self.save_button.setVisible(self.active_path is not None and self._preview_kind != "video")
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
                self.pages.setCurrentWidget(editor)
                suffix = self.active_path.suffix.lower()
                rendered = suffix in {".md", ".markdown", ".html", ".htm"}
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
                self._search_changed(self.search.text())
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
                    if self._html_preview_page is not None:
                        self._html_preview_page.stop()
                    self.pages.setCurrentWidget(self.text)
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
        self.document_preview.document().setDefaultStyleSheet(
            "body { font-size:16px; } pre, code { font-family:Consolas; }")
        self.document_preview.setMarkdown(source)
        self._document_render_signature = signature

    def _html_page(self):
        """按需创建的 Chromium 预览页；`HtmlPreview` 自己管组件缺失与加载失败。"""
        if self._html_preview_page is None:
            from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview
            self._html_preview_page = HtmlPreview(self.pages)
            self.pages.addWidget(self._html_preview_page)
        return self._html_preview_page

    def _search_changed(self, text):
        if self._showing_changes:
            query = text.strip().casefold()
            for index in range(self.change_list.count()):
                item = self.change_list.item(index)
                item.setHidden(query not in item.text().casefold())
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
        self.set_open(True)
        if self._tab_kind(self.tabs.currentIndex()) != self.TAB_BROWSER:
            self.open_in_browser()
        self.browser_page.open_path(url)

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
        return self._ensure_tab(self.TAB_WORKSPACE, '文件',
                                '浏览项目目录，点击文件打开预览')

    def open_terminal(self):
        """终端标签页：在项目目录里执行命令的控制台。"""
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
        # 切页、焦点转移和终端首帧渲染合并成一次上屏：中间任何一帧单独
        # 露出来，透明主窗都会被 DWM 重新合成，用户看到的就是闪一下。
        host = self.host
        updates = host.updatesEnabled()
        if updates:
            host.setUpdatesEnabled(False)
        try:
            return self._open_action_tab(self.TAB_TERMINAL, terminal, 'xterm-256color',
                                         '在项目目录执行命令；cd 切换目录后命令跟着新目录跑')
        finally:
            if updates:
                host.setUpdatesEnabled(True)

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
            # Match artifact cards' glyph and palette; render at the tab's
            # actual size instead of enlarging the file tree's 16px icon.
            return icon(file_icon_kind(payload), muted, dpr, size=17)
        return icon({self.TAB_CHANGES: "tab", self.TAB_HOME: "tab",
                     self.TAB_WORKSPACE: "folder", self.TAB_BROWSER: "browser",
                     self.TAB_TERMINAL: "terminal", self.TAB_BACKGROUND: "history"}.get(kind, "workspace"),
                    muted, dpr)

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
        button.setIcon(icon('close', color, self.devicePixelRatioF()))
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

    def new_tab(self):
        """「+」：加一张新标签页，内容是空面板上的四个动作。"""
        self._artifact_override = None
        if hasattr(self, "toggle_button"):
            self.set_open(True)
        index = self._add_tab(self.TAB_HOME, None, "新标签页",
                              "新标签页：打开浏览器、查看工作空间、查看变更或终端")
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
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
            self._html_preview_page.stop()
        self._sync_viewer_bar(kind)
        self.attach_button.setEnabled(False)
        self.view_modes.setTabEnabled(0, False)
        self.view_modes.setTabEnabled(1, False)
        if kind == self.TAB_CHANGES:
            self.attach_button.hide()
            self.view_modes.hide()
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
            self.new_tab()
            return
        # Removing the current tab can keep its numeric index while selecting
        # a different file, so explicitly resolve the active tab again.
        self._tab_changed(self.tabs.currentIndex())

    def _load_preview(self, path):
        self._showing_changes = False
        if self._html_preview_page is not None and not is_html_file(path):
            # 换到别的文件：网页预览页要停下，页面里的动画循环不该在后台继续跑。
            self._html_preview_page.stop()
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
        self.metadata.clear()
        self._update_file_title()
        self.viewer_name.show()
        self.viewer_name.setToolTip(str(path))
        display_path = path.relative_to(self._root).as_posix() if self._root and path.is_relative_to(self._root) else str(path)
        self.breadcrumb.setText(display_path)
        self.breadcrumb.setToolTip(str(path))
        self.breadcrumb.hide()
        self.attach_button.setEnabled(False)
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

    def _update_change_state(self, *, loading=False, error=''):
        has_rows = bool(self.change_rows) and not loading and not error
        self.change_totals.setVisible(True)
        self.change_prompt.setText('正在读取变更…' if loading else '无法读取变更\n' + error if error
                                   else '请选择一个文件查看详情' if has_rows else '还没有改动过的文件')
        self.change_prompt.setToolTip(error)
        self.change_source.setToolTip(self.changes_caption.text())
        self._select_change(self.change_list.currentRow() if has_rows else -1)
        if self._showing_changes:
            for control in (self.copy_artifact, self.find_button):
                control.setVisible(has_rows)

    def _place_change_list(self):
        # Change review owns its sidebar independently of the optional file tree.
        self.file_views.setCurrentWidget(self.results if self.search.text().strip() else self.tree)
        if hasattr(self, 'change_splitter'):
            narrow = self.width() < 420
            self.change_splitter.setOrientation(Qt.Orientation.Vertical if narrow else Qt.Orientation.Horizontal)
            self.change_sidebar.setMaximumHeight(200 if narrow else 16_777_215)

    def _close_change_menu(self):
        if popup_open(self.change_menu_popup):
            self.change_menu_popup.close()

    def _change_menu(self):
        from codepulse.glass.controls import GlassSessionPopup
        if popup_open(self.change_menu_popup):
            self.change_menu_popup.close()
            return
        current = self.change_source.currentIndex()
        entries = []
        for index, title in ((SESSION_SOURCE, '本会话变更'), (TURN_SOURCE, '本轮变更')):
            if index == TURN_SOURCE and not self.change_source.isTabEnabled(TURN_SOURCE):
                continue
            entries.append({'title': title, 'checked': current == index,
                            'callback': lambda i=index: self.change_source.setCurrentIndex(i)})
        rows = bool(self.change_rows)
        entries += [
            (None, None),
            {'title': '刷新', 'callback': self.refresh},
            {'title': '筛选文件…',
             'callback': lambda: (self.change_filter.show(), self.change_filter.setFocus())},
            {'title': '加入对话', 'callback': self.attach_changes, 'enabled': rows},
            {'title': '导出补丁…', 'callback': self.export_patch, 'enabled': rows},
            (None, None),
            # 提交进度不在这张页里：这里只留一个进它那扇窗的入口。
            {'title': 'Git 提交与推送…', 'callback': self.open_git},
        ]
        menu = GlassSessionPopup(self, entries)
        menu.setObjectName('workspaceChangeMenu')
        menu.trigger = self.change_menu
        self.change_menu_popup = menu
        anchor = QRect(self.change_menu.mapToGlobal(self.change_menu.rect().topLeft()),
                       self.change_menu.size())
        screen = QApplication.screenAt(anchor.center()) or QApplication.primaryScreen()
        menu.move(anchored_position(menu.size(), anchor, 'below', align='end', gap=4,
                                    bounds=screen.availableGeometry()))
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
            host._set_status('等待当前任务完成后可加入下一轮对话')
            return
        other = [value for name, value in host._attached_files.items() if name != key]
        if len(other) >= 4 or len(content.encode('utf-8')) > 96_000 or sum(len(value.encode('utf-8')) for value in other) + len(content.encode('utf-8')) > 192_000:
            host._set_status('引用超出附件容量，请缩小选区或减少附件')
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
            self.host._set_status('文件较大，请选取需要讨论的代码后加入对话')
        else:
            self.host._add_files([str(self.active_path)])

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

    def _select_change(self, index):
        selected = 0 <= index < len(self.change_rows)
        self.change_detail.setCurrentWidget(self.change_detail_body if selected else self.change_prompt)
        self.open_changed.setEnabled(selected)
        if selected:
            patch = self.change_rows[index][3]
            if self.diff.toPlainText() != patch:
                self.diff.set_patch(patch)
        else:
            self.diff.clear()

    def _image_controls(self, enabled):
        for widget in (self.zoom_in, self.zoom_out, self.fit_button, self.zoom_label):
            widget.setVisible(enabled)
        self.save_button.setVisible(self.active_path is not None)

    def _update_file_title(self):
        if self.active_path is not None:
            self.viewer_name.setText(self.viewer_name.fontMetrics().elidedText(
                self.active_path.name, Qt.TextElideMode.ElideMiddle, max(24, self.viewer_name.width())))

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
            entries = [
                {'title': '打开文件夹', 'callback': open_folder,
                 'icon': icon('folder_menu', theme.token('ink_soft'))},
                {'title': '另存为…', 'callback': self.save_image, 'enabled': path.is_file(),
                 'icon': icon('save', theme.token('ink_soft'))},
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

    def _open_preview_folder(self):
        if self.active_path is not None:
            from codepulse.desktop.workspace.desktop_artifacts import open_artifact_folder
            open_artifact_folder(self, self.active_path)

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
        menu.move(anchored_position(menu.size(), anchor, 'below', align='end', gap=4,
                                    bounds=screen.availableGeometry()))
        menu.show()

    def _size_image(self):
        if self._image is None:
            return
        viewport = self.image_scroll.viewport().size()
        factor = min(1.0, max(1, viewport.width() - 48) / self._image.width(),
                     max(1, viewport.height() - 48) / self._image.height()) if self.fit else 1.0
        factor *= self.zoom / 100
        width, height = round(self._image.width() * factor), round(self._image.height() * factor)
        canvas_width, canvas_height = max(viewport.width(), width + 48), max(viewport.height(), height + 48)
        self.canvas.resize(canvas_width, canvas_height)
        self.canvas.target = QRectF((canvas_width - width) / 2, (canvas_height - height) / 2, width, height)
        self.zoom_label.setText("适应" if self.fit and self.zoom == 100 else f"{self.zoom}%")
        self.canvas.update()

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
        if watched is self.host:
            if event.type() == QEvent.Type.WindowStateChange:
                self._sync_surface_opacity()
                self.update()
            elif event.type() == QEvent.Type.WindowDeactivate:
                self.divider._end_drag(commit=True)
        if watched.property('workspaceTabClose') and event.type() in (
                QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.Hide):
            # 隐藏（切走页签）时收不到 Leave，得在 Hide 上把悬停块收回来，
            # 否则这张页签再出现时会带着别人留下的深色块。
            self._refresh_tab_close_icon(watched, hovered=event.type() == QEvent.Type.Enter)
        if watched is self.viewer_name:
            if event.type() == QEvent.Type.Resize:
                self._update_file_title()
            return super().eventFilter(watched, event)
        if watched is self.image_scroll.viewport():
            if event.type() == QEvent.Type.Resize:
                QTimer.singleShot(0, self, self._size_image)
            elif event.type() == QEvent.Type.Wheel and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.alter_zoom(10 if event.angleDelta().y() > 0 else -10)
                return True
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        self._sync_surface_opacity()
        super().showEvent(event)
        # 隐藏期间错过了主题切换（见 sync_theme / _codepulseDeferredTheme）：
        # 上屏前把登记过的样式模板和调色板一次性补齐，否则面板会以旧档位
        # 配色闪一帧。refresh_widgets 以 self 为根时不会跳过自己。
        if (self.dark != theme.is_dark()
                or getattr(self, '_animation_palette', None) != theme.animation_enabled()):
            theme.refresh_widgets(self)
            self.apply_palette()
        self._fit_divider()

    def _fit_divider(self):
        self.divider.setGeometry(0, 0, WORKSPACE_RESIZE_GRIP, self.height())
        self.divider.raise_()

    def resizeEvent(self, event):
        self._sync_surface_opacity()
        super().resizeEvent(event)
        self._fit_divider()
        self._sync_explorer()
        self._update_file_title()
        self.viewer_name.setVisible(self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE)
        self.workbench_title.hide()

    def shutdown(self):
        self._closed = True
        if self._html_preview_page is not None:
            self._html_preview_page.stop()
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
