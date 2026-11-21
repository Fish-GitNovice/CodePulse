"""玻璃对话框与可视区域几何钳制。"""
from __future__ import annotations

import difflib
from contextlib import nullcontext

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QRect, QSize, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from .surface import STYLE, apply_acrylic, clip_native_glass


def _diff_counts(before: str, after: str) -> tuple[int, int]:
    """(+added, -removed) line counts between two file revisions."""
    added = removed = 0
    for line in difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm=""):
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


# 对话框与可视区域边缘之间保留的呼吸距离。钳制尺寸和回拉位置共用这一个数，
# 表单窗按内容开窗时也取它，免得几处各写一个魔法数再各自漂移。
DIALOG_EDGE = 24


def visible_dialog_area(dialog: QDialog) -> QRect | None:
    """对话框应当完整落在其中的可视矩形。

    取**屏幕可用区域**（已扣除任务栏 / 程序坞）与**父窗口矩形**的交集：

    - 只看屏幕，窗口化运行时会话框会浮到应用窗口之外——用户视角就是
      "弹窗越出了软件界面"；
    - 只看父窗口，主窗被拖出屏幕或最小化时交集会退化，所以父窗不可见
      （尚未显示 / 最小化 / 无父）时退回屏幕可用区域。

    主窗最大化时两者的交集≈屏幕可用区域，与只看屏幕等价。
    """
    screen = dialog.screen() or QApplication.primaryScreen()
    if screen is None:
        return None
    bounds = screen.availableGeometry()
    parent = dialog.parentWidget()
    window = parent.window() if parent is not None else None
    if window is not None and window is not dialog and window.isVisible():
        clipped = bounds.intersected(window.frameGeometry())
        if not clipped.isEmpty():
            return clipped
    return bounds


def fit_dialog_to_screen(dialog: QDialog, *, edge: int = DIALOG_EDGE,
                         position: QPoint | None = None) -> None:
    """把对话框钳进 :func:`visible_dialog_area`：尺寸封顶 + 位置回拉。

    这是所有 `GlassDialog` 的兜底闸门，而不是某一个窗的补丁。无边框 + 半透明
    的对话框不受窗口管理器的边界约束，任何"内容长高、顶层窗按 sizeHint 自动
    长高"的布局变化（展开「高级选项」、多一条校验提示、换个更大的字体）都可能
    把窗口顶出可用区域——用户看到的则是底部按钮被任务栏吞掉、点不到。所以窗口
    本体永远不许越界；内容装不下由内容自己负责（QScrollArea 滚动条）。

    `position` 是待移动的目标坐标：先钳制再移动，避免拖动时先越界、再回拉。
    先 `setMaximumSize` 再钳当前尺寸：布局后续再触发自动长高时，Qt 会在
    maximumSize 处收住，而不是每次布局变化都靠这里再拦一遍。下限取布局自己的
    `minimumSizeHint`（再小的屏幕也写不进更小），且封顶不超过可视区域，避免
    上下限打架时 Qt 反向放宽。
    """
    area = visible_dialog_area(dialog)
    if area is None:
        if position is not None:
            dialog.move(position)
        return
    floor = dialog.minimumSizeHint()
    max_w = max(min(floor.width(), area.width()), area.width() - 2 * edge)
    max_h = max(min(floor.height(), area.height()), area.height() - 2 * edge)
    dialog.setMaximumSize(max_w, max_h)
    shrunken = dialog.size().boundedTo(QSize(max_w, max_h))
    if shrunken != dialog.size():
        dialog.resize(shrunken)
    if not dialog.isVisible():
        # 隐藏时的 move() 会把 WA_Moved 置位，顶掉 QDialog 自己的居中逻辑；
        # 位置回拉留到显示之后（showEvent / resizeEvent）。
        return
    left, top = area.left() + edge, area.top() + edge
    right = max(left, area.right() + 1 - dialog.width() - edge)
    bottom = max(top, area.bottom() + 1 - dialog.height() - edge)
    requested = dialog.pos() if position is None else position
    position = QPoint(min(max(requested.x(), left), right), min(max(requested.y(), top), bottom))
    if position != dialog.pos():
        dialog.move(position)


class GlassDialog(QDialog):
    """Frameless glass dialog.

    ``acrylic=False`` keeps the frosted look but drops the native DWM backdrop:
    dialogs opened as their own window occasionally composite blank with
    acrylic on, so anything content-heavy draws an opaque glass fill instead.

    无论哪种填色，窗口区域都必须在**尺寸变化时**重做一次。第一次裁剪发生在
    `showEvent`，而那一刻布局还没把对话框撑到最终大小——按当时（只有几十像素高）
    的窗口矩形算出的区域会把对话框永久裁成顶部一条边，看起来就是"点了没反应、
    出来一块空白且卡住"的模态框。主窗口早就在 `resizeEvent` 里补了这一步，
    对话框此前漏了。

    还要注意原生窗口矩形比 Qt 的 `size()` **晚一拍**：布局把对话框撑大的那一刻，
    `GetWindowRect` 读到的仍是旧尺寸，所以 `resizeEvent` 里直接裁依然会裁小。
    这里把重裁丢到下一轮事件循环，等平台窗口真的改完尺寸再算。
    """

    corner_radius = 12
    native_border = True

    def __init__(self, parent=None, *, acrylic=False):
        super().__init__(parent)
        self._acrylic = acrylic
        self._reclip_timer = None
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        theme.style_widget(self, STYLE)

    def showEvent(self, event):
        super().showEvent(event)
        # 先钳几何再裁圆角：区域裁剪按最终窗口矩形算，晚一拍又得重裁一次。
        fit_dialog_to_screen(self)
        if self._acrylic:
            apply_acrylic(self)
        clip_native_glass(self, self.corner_radius, native_border=self.native_border)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 布局让窗口自己长高时（展开折叠区、插入错误行）也收敛一次：maximumSize
        # 只封尺寸，位置不回拉的话，向下生长的底边照样会推出可用区域。
        fit_dialog_to_screen(self)
        if self._reclip_timer is None:
            # 定时器挂成对话框的子对象：对话框先销毁时它一起走，不会留下悬空回调。
            self._reclip_timer = QTimer(self)
            self._reclip_timer.setSingleShot(True)
            self._reclip_timer.setInterval(0)
            self._reclip_timer.timeout.connect(
                lambda: clip_native_glass(self, self.corner_radius, native_border=self.native_border))
        self._reclip_timer.start()

    def paintEvent(self, event):
        if self.property("_codepulseSettingsRoot"):
            from codepulse.desktop.settings.desktop_settings_style import palette
            colors = palette()
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                theme.paint_surface(painter, self.rect(), self.corner_radius,
                                    fill=QColor(colors["shell"]), border=QColor(colors["border"]))
            return
        # Other explicitly light dialog surfaces retain their own contract.
        lens = theme.light_surface() if self.property("lightIsland") else nullcontext()
        with lens, QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            fill = theme.token_color("sheet")
            fill.setAlpha(255)
            theme.paint_surface(painter, self.rect(), self.corner_radius,
                                fill=fill, border="border")


# 模态表单背后的压暗层：浅色档压得比深色档轻。白纸本来亮，40 已经能读成
# 「底下这层停住了」；深色档底色本来就暗，同样的 alpha 几乎看不出变化。
SCRIM_ALPHA = {"light": 40, "dark": 78}
SCRIM_FADE_MS = 130


class ModalScrim(QWidget):
    """模态弹窗背后的一层压暗纸。

    删除会话这类确认窗和宿主里的输入卡是**同一种白**，中间只隔一条 1px 的
    浅边——截图里两张卡片会读成互相穿插的一整块，看不出谁浮在上面。弹窗自己
    是顶层窗口，z-order 已经是对的，能调整的只有"底下那层退后多少"，所以这里
    在宿主窗口内部叠一层压暗，而不是去改弹窗的窗口标志。

    遮罩挂在宿主窗口**内部**：弹窗永远是顶层窗，天然压在它之上。宿主的圆角
    必须跟着走——主窗是逐像素透明的无边框窗，遮罩若铺满矩形，四个角会在桌面
    上盖出四块半透明黑方角。
    """

    @classmethod
    def attach(cls, host):
        """给 `host` 所在窗口压暗；窗口还没显示过就不必了。"""
        if host is None:
            return None
        window = host.window()
        if window is None or not window.isVisible():
            return None
        return cls(window)

    def __init__(self, host):
        super().__init__(host)
        self.setObjectName("modalScrim")
        # 不透明子控件会用父窗的底色铺满矩形，角上那圈透明必须先被清掉。
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._alpha = 0.0
        self._target = float(SCRIM_ALPHA["dark" if theme.is_dark() else "light"])
        self._released = False
        self.setGeometry(host.rect())
        host.installEventFilter(self)
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(SCRIM_FADE_MS)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade.valueChanged.connect(self._on_fade)
        self.show()
        self.raise_()
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(self._target)
        self._fade.start()

    # ── 生命周期 ────────────────────────────────────────────────────
    def _on_fade(self, value):
        self._alpha = float(value)
        self.update()

    def eventFilter(self, watched, event):
        host = self.parentWidget()
        if watched is host and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            # 最大化/还原时宿主自己换了尺寸；遮罩不跟就会露出一条没压暗的边。
            self.setGeometry(host.rect())
            self.raise_()
        return False

    def release(self):
        """弹窗关掉后淡出并自毁。调用方不怕重复调用。"""
        if self._released:
            return
        self._released = True
        host = self.parentWidget()
        if host is not None:
            host.removeEventFilter(self)
        if not self.isVisible():
            self.deleteLater()
            return
        self._fade.stop()
        self._fade.setStartValue(self._alpha)
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self.deleteLater)
        self._fade.start()

    def paintEvent(self, event):
        if self._alpha <= 0.5:
            return
        host = self.parentWidget()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # 仅对宿主已有像素压暗，保持四个圆角外沿 alpha 与常态严格一致。
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.color(0, 0, 0, round(self._alpha)))
            builder = getattr(host, "_window_path", None) if host is not None else None
            path = builder() if callable(builder) else None
            if path is not None and not path.isEmpty():
                painter.drawPath(path)
            else:
                painter.drawRect(self.rect())


def belongs_to(window: QWidget, watched) -> bool:
    """`watched` 是否属于 `window` 这棵控件树。

    不要用 `watched.window() is window`：桌面端有自定义控件自己挂了
    `self.window = <宿主>` 属性（设置对话框，历史上还有
    ContextRing），把 `QWidget.window()` 这个方法整个遮蔽掉。事件一旦落在
    这类控件上，那个表达式就会抛 `TypeError`——Qt 只打印一行
    "Error calling Python override" 然后照常继续，问题不会崩，只会变噪音。
    """
    if not isinstance(watched, QWidget):
        return False
    return watched is window or window.isAncestorOf(watched)
