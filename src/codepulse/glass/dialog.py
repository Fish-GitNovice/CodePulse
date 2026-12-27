"""玻璃对话框与可视区域几何钳制。"""
from __future__ import annotations

import difflib
from contextlib import nullcontext

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QRect, QRectF, QSize, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QPainter, QPixmap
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


# 参考主窗尺寸区间：常规桌面窗（1120..1480 × 720..960）保持 1.0× 原始设计稿；
# 宿窗缩小或放大/全屏时按宿主可视区域平滑缩放，避免小窗挤爆、全屏只占一小块。
NORMAL_HOST_MIN_WIDTH = 1120
NORMAL_HOST_MAX_WIDTH = 1480
NORMAL_HOST_MIN_HEIGHT = 720
NORMAL_HOST_MAX_HEIGHT = 960
MAX_DIALOG_SCALE = 1.50
MAXIMIZED_MIN_SCALE = 1.18


def _dialog_host_window(dialog: QDialog) -> QWidget | None:
    parent = dialog.parentWidget()
    window = parent.window() if parent is not None else None
    if window is not None and window is not dialog and window.isVisible():
        return window
    return None


def _axis_scale(actual: int, min_normal: int, max_normal: int, ref_large: int,
                *, maximized: bool) -> float:
    if maximized:
        return min(MAX_DIALOG_SCALE, max(MAXIMIZED_MIN_SCALE, actual / ref_large))
    if actual < min_normal:
        return max(0.55, 0.50 + 0.50 * (actual / min_normal))
    if actual > max_normal:
        return min(MAX_DIALOG_SCALE, max(1.0, actual / ref_large))
    return 1.0


def dialog_host_scale(dialog: QDialog) -> tuple[float, float]:
    """按可见宿主窗口尺寸返回 `(sx, sy)` 缩放系数；无可见宿主时保持 `(1.0, 1.0)`。"""
    host = _dialog_host_window(dialog)
    area = visible_dialog_area(dialog) if host is not None else None
    if host is None or area is None:
        return 1.0, 1.0
    maximized = bool(host.windowState() & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen))
    return (
        _axis_scale(area.width(), NORMAL_HOST_MIN_WIDTH, NORMAL_HOST_MAX_WIDTH, 1440, maximized=maximized),
        _axis_scale(area.height(), NORMAL_HOST_MIN_HEIGHT, NORMAL_HOST_MAX_HEIGHT, 920, maximized=maximized),
    )


def responsive_dialog_width(dialog: QDialog, base_width: int, *, min_floor: int = 240,
                            edge: int = DIALOG_EDGE) -> int:
    """按宿主窗口比例计算表单/单列弹窗宽度，并钳在当前可用区域内。"""
    sx, _ = dialog_host_scale(dialog)
    area = visible_dialog_area(dialog)
    if area is None:
        return base_width
    avail_w = max(1, area.width() - 2 * edge)
    target = round(base_width * sx)
    floor = min(min_floor, avail_w)
    return min(avail_w, max(floor, target))


def responsive_dialog_size(dialog: QDialog, base_width: int, base_height: int, *,
                           min_floor_w: int = 300, min_floor_h: int = 240,
                           edge: int = DIALOG_EDGE) -> QSize:
    """按宿主窗口比例计算双轴面板弹窗尺寸，并钳在当前可用区域内。"""
    sx, sy = dialog_host_scale(dialog)
    area = visible_dialog_area(dialog)
    if area is None:
        return QSize(base_width, base_height)
    avail_w = max(1, area.width() - 2 * edge)
    avail_h = max(1, area.height() - 2 * edge)
    w = min(avail_w, max(min(min_floor_w, avail_w), round(base_width * sx)))
    h = min(avail_h, max(min(min_floor_h, avail_h), round(base_height * sy)))
    return QSize(w, h)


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
    _track_host_resize = True

    def __init__(self, parent=None, *, acrylic=False):
        super().__init__(parent)
        self._acrylic = acrylic
        self._reclip_timer = None
        self._host_sync_timer = None
        self._responsive_width_base: int | None = None
        self._responsive_width_ui_px = True
        self._responsive_width_floor = 240
        self._responsive_size_base: tuple[int, int] | None = None
        self._responsive_size_ui_px = False
        self._responsive_size_floors = (300, 240)
        self._keep_centered = True
        self._scale_callbacks: list = []
        self._host_watched = parent.window() if (parent is not None and self._track_host_resize) else None
        if self._host_watched is not None and self._host_watched is not self:
            self._host_watched.installEventFilter(self)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        theme.style_widget(self, STYLE)

    def _scaled_px(self, value: int, use_ui_px: bool) -> int:
        if not use_ui_px:
            return value
        from codepulse.desktop.theme.desktop_typography import ui_px
        return ui_px(value)

    def set_responsive_width(self, base_width: int, *, scale_ui_px: bool = True, min_floor: int = 240):
        """绑定响应式基准宽度：首次打开与宿窗缩放/全屏时自动适配。"""
        self._responsive_width_base = int(base_width)
        self._responsive_width_ui_px = scale_ui_px
        self._responsive_width_floor = int(min_floor)
        self._responsive_size_base = None
        self._apply_responsive_geometry(center=False)

    def set_responsive_size(self, base_width: int, base_height: int, *, scale_ui_px: bool = False,
                            min_floor_w: int = 300, min_floor_h: int = 240):
        """绑定响应式基准双轴尺寸：首次打开与宿窗缩放/全屏时自动适配。"""
        self._responsive_size_base = (int(base_width), int(base_height))
        self._responsive_size_ui_px = scale_ui_px
        self._responsive_size_floors = (int(min_floor_w), int(min_floor_h))
        self._responsive_width_base = None
        self._apply_responsive_geometry(center=False)

    def _sync_before_responsive_layout(self):
        """Hook for subclasses to refresh nested containers after scale callbacks."""

    def _apply_responsive_geometry(self, *, center: bool = False):
        sx, sy = dialog_host_scale(self)
        for callback in list(self._scale_callbacks):
            callback(sx, sy)
        self._sync_before_responsive_layout()
        if self._responsive_size_base is not None:
            bw, bh = self._responsive_size_base
            fw, fh = self._responsive_size_floors
            base_w = self._scaled_px(bw, self._responsive_size_ui_px)
            base_h = self._scaled_px(bh, self._responsive_size_ui_px)
            floor_w = self._scaled_px(fw, self._responsive_size_ui_px)
            floor_h = self._scaled_px(fh, self._responsive_size_ui_px)
            area = visible_dialog_area(self)
            target = responsive_dialog_size(self, base_w, base_h,
                                            min_floor_w=floor_w, min_floor_h=floor_h)
            if area is not None:
                avail_w = max(1, area.width() - 2 * DIALOG_EDGE)
                avail_h = max(1, area.height() - 2 * DIALOG_EDGE)
                self.setMaximumSize(avail_w, avail_h)
                self.setMinimumSize(min(floor_w, avail_w), min(floor_h, avail_h))
            self.resize(target)
        elif self._responsive_width_base is not None:
            base_w = self._scaled_px(self._responsive_width_base, self._responsive_width_ui_px)
            floor_w = self._scaled_px(self._responsive_width_floor, self._responsive_width_ui_px)
            target_w = responsive_dialog_width(self, base_w, min_floor=floor_w)
            area = visible_dialog_area(self)
            if area is not None:
                avail_h = max(1, area.height() - 2 * DIALOG_EDGE)
                self.setMaximumHeight(avail_h)
            self.setFixedWidth(target_w)
            layout = self.layout()
            if layout is not None:
                layout.invalidate()
                layout.activate()
                # totalHeightForWidth returns -1 when hasHeightForWidth is False;
                # without a fallback to totalSizeHint, body containers with
                # minimumSizeHint=(0, 0) collapse to 0px tall on open.
                content_h = (
                    layout.totalHeightForWidth(target_w)
                    if layout.hasHeightForWidth()
                    else layout.totalSizeHint().height()
                )
                if content_h <= 0:
                    content_h = self.sizeHint().height()
                target_h = max(self.minimumHeight(), content_h)
                if area is not None:
                    target_h = min(target_h, max(1, area.height() - 2 * DIALOG_EDGE))
                self.resize(target_w, target_h)
        fit_dialog_to_screen(self)
        if center and self._keep_centered and self.isVisible():
            area = visible_dialog_area(self)
            if area is not None:
                self.move(area.center() - self.rect().center())
                fit_dialog_to_screen(self)

    def _schedule_host_sync(self):
        if self._host_sync_timer is None:
            self._host_sync_timer = QTimer(self)
            self._host_sync_timer.setSingleShot(True)
            self._host_sync_timer.setInterval(0)
            self._host_sync_timer.timeout.connect(lambda: self._apply_responsive_geometry(center=True))
        self._host_sync_timer.start()

    def eventFilter(self, watched, event):
        if watched is self._host_watched and event.type() in (
                QEvent.Type.Resize, QEvent.Type.WindowStateChange):
            if self.isVisible():
                self._schedule_host_sync()
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        super().showEvent(event)
        # 在打开瞬间重算响应式几何：即便无可见宿主（或宿主未传），也要按
        # 填充完内容后的布局重新撑开高度，避免构造期 set_responsive_width 锁死旧高度。
        if self._responsive_size_base is not None or self._responsive_width_base is not None:
            self._apply_responsive_geometry(
                center=self._keep_centered and _dialog_host_window(self) is not None
            )
        else:
            fit_dialog_to_screen(self)
        if self._acrylic:
            apply_acrylic(self)
        use_region = not bool(self.property("_codepulseWebSurface"))
        clip_native_glass(self, self.corner_radius, native_border=self.native_border, region=use_region)

    def _detach_host_filter(self):
        if self._host_watched is not None:
            self._host_watched.removeEventFilter(self)
            self._host_watched = None

    def done(self, result):
        self._detach_host_filter()
        super().done(result)

    def closeEvent(self, event):
        self._settings_bg_cache = None
        self._settings_bg_key = None
        self._detach_host_filter()
        super().closeEvent(event)

    def hideEvent(self, event):
        self._settings_bg_cache = None
        self._settings_bg_key = None
        super().hideEvent(event)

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
                lambda: clip_native_glass(
                    self,
                    self.corner_radius,
                    native_border=self.native_border,
                    region=not bool(self.property("_codepulseWebSurface")),
                )
            )
        self._reclip_timer.start()

    def paintEvent(self, event):
        if self.property("_codepulseWebSurface"):
            with QPainter(self) as painter:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
                painter.fillRect(self.rect(), Qt.GlobalColor.transparent)
            return
        if self.property("_codepulseSettingsRoot"):
            from codepulse.desktop.settings.desktop_settings_style import _fast_palette
            colors = _fast_palette()
            dirty = event.rect() if event is not None and not event.rect().isEmpty() else self.rect()
            margin = self.corner_radius + 2
            inner = self.rect().adjusted(margin, margin, -margin, -margin)
            if inner.contains(dirty):
                with QPainter(self) as painter:
                    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
                    painter.fillRect(dirty, QColor(colors["shell"]))
                return
            dpr = max(1.0, float(self.devicePixelRatioF()))
            cache_key = (self.width(), self.height(), dpr, colors["shell"], colors["border"], self.corner_radius)
            cache = getattr(self, "_settings_bg_cache", None)
            if cache is None or getattr(self, "_settings_bg_key", None) != cache_key:
                pw = max(1, round(self.width() * dpr))
                ph = max(1, round(self.height() * dpr))
                cache = QPixmap(pw, ph)
                cache.setDevicePixelRatio(dpr)
                cache.fill(Qt.GlobalColor.transparent)
                with QPainter(cache) as cp:
                    cp.setRenderHint(QPainter.RenderHint.Antialiasing)
                    theme.paint_surface(
                        cp, self.rect(), self.corner_radius,
                        fill=QColor(colors["shell"]), border=QColor(colors["border"]),
                    )
                self._settings_bg_cache = cache
                self._settings_bg_key = cache_key
            source = QRectF(dirty.x() * dpr, dirty.y() * dpr, dirty.width() * dpr, dirty.height() * dpr)
            with QPainter(self) as painter:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
                painter.drawPixmap(QRectF(dirty), cache, source)
            return
        # Other explicitly light dialog surfaces retain their own contract.
        lens = theme.light_surface() if self.property("lightIsland") else nullcontext()
        with lens, QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            fill = theme.token_color("sheet")
            fill.setAlpha(255)
            # Qt rounds the top-level backing store to the nearest physical
            # pixel. Align its outer edge before the inner stroke is snapped.
            dpr = self.devicePixelRatioF()
            bounds = QRectF(0, 0, int(self.width() * dpr + 0.5) / dpr,
                            int(self.height() * dpr + 0.5) / dpr)
            theme.paint_surface(painter, bounds, self.corner_radius,
                                fill=fill, border="border")


# 模态表单背后的压暗层：浅色档压得比深色档轻。白纸本来亮，40 已经能读成
# 「底下这层停住了」；深色档底色本来就暗，同样的 alpha 几乎看不出变化。
SCRIM_ALPHA = {"light": 64, "dark": 148}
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
    def attach(cls, host, *, alpha: float | None = None):
        """给 `host` 所在窗口压暗；窗口还没显示过就不必了。"""
        if host is None:
            return None
        window = host.window()
        if window is None or not window.isVisible():
            return None
        return cls(window, alpha=alpha)

    def __init__(self, host, *, alpha: float | None = None):
        super().__init__(host)
        self.setObjectName("modalScrim")
        # 不透明子控件会用父窗的底色铺满矩形，角上那圈透明必须先被清掉。
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._alpha = 0.0
        # alpha 可由调用方指定：个别确认窗（撤销/完全访问）按自己的文案密度
        # 单独调过压暗浓度，不走主题默认档。
        self._target = float(alpha) if alpha is not None else float(SCRIM_ALPHA["dark" if theme.is_dark() else "light"])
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
