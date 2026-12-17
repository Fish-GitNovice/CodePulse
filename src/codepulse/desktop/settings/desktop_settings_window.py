"""Centered settings shell; category pages keep their existing layouts."""
import time

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QVBoxLayout
from shiboken6 import isValid

from codepulse.desktop.settings.desktop_settings_backdrop import (
    flush_native_composition,
    present_backdrop,
)
from codepulse.glass.dialog import DIALOG_EDGE, GlassDialog, fit_dialog_to_screen, visible_dialog_area

# 设置窗第一次 Qt 绘制后，再等一两帧让 DWM 把它真正合成上屏，然后才淡入背板。
# 太早会让宿主先暗下来、面板还没出现（打开瞬间整屏黑闪）；太晚只是背景稍晚压暗。
BACKDROP_REVEAL_DELAY_MS = 32
# 页面迟迟没就绪（加载失败等）时不能一直不压暗宿主，超时后照常淡入。
BACKDROP_PAGE_READY_TIMEOUT = 3.0

# 设置面板相对主窗的留白、比例与尺寸上下限（宽/高占主窗 80%，上限 1024×880，随主窗缩放动态调整）。
PANEL_WIDTH_RATIO = 0.80
PANEL_HEIGHT_RATIO = 0.80
PANEL_GUTTER_X = 48
PANEL_GUTTER_Y = 40
# 常规窗口下的舒适下限：左侧分类条（212）+ 内容画布放得开的最小尺寸。
PANEL_MIN_WIDTH = 640
PANEL_MIN_HEIGHT = 460
# 绝对下限：宿窗口本身比 `PANEL_MIN_*` 还小时（分屏半宽、极窄窗），
# 面板必须跟着缩——分类条自动折到顶部，内容靠内部滚动。
PANEL_FLOOR_WIDTH = 340
PANEL_FLOOR_HEIGHT = 280
PANEL_MAX_WIDTH = 1024
PANEL_MAX_HEIGHT = 880


class SettingsTitleBar(QFrame):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.setObjectName("settingsTitleBar")
        self.setFixedHeight(32)
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 4, 10, 0)
        row.addStretch()
        close = QPushButton("×")
        close.setObjectName("settingsClose")
        close.setFixedSize(26, 26)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setToolTip("关闭 · Esc")
        close.setAccessibleName("关闭设置")
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close.setAutoDefault(False)
        close.clicked.connect(dialog.reject)
        row.addWidget(close)


class FloatingSettingsWindow(GlassDialog):
    """An owned, nonmodal window that stays within the app's visible area."""

    corner_radius = 14
    _track_host_resize = False

    def __init__(self, parent):
        super().__init__(parent, acrylic=False)
        self.setObjectName("settingsPage")
        self.setWindowModality(Qt.WindowModality.NonModal)
        from codepulse.desktop.shell.desktop_shortcuts import shortcut_map

        open_seq = shortcut_map(getattr(parent.window(), "_settings", None)).get("openPrefs", "Ctrl+,")
        self._close_shortcut = QShortcut(QKeySequence(open_seq), self, activated=self.close)
        # 下限先用绝对最小值，真正的下限由 `_fit_to_host` 按可视区域算：
        # `setMinimumSize` 一旦大于可用区域，Qt 会无视 resize 把窗口顶出屏幕。
        self.setMinimumSize(PANEL_FLOOR_WIDTH, PANEL_FLOOR_HEIGHT)
        self.resize(PANEL_MAX_WIDTH, PANEL_MAX_HEIGHT)
        self._placed = False
        self._available_area = None
        self.backdrop = None
        self._backdrop_pending = False
        self._painted_since_show = False
        self._backdrop_wait_started = 0.
        self._backdrop_reveal_timer = QTimer(self)
        self._backdrop_reveal_timer.setInterval(16)
        self._backdrop_reveal_timer.timeout.connect(self._poll_backdrop_reveal)
        self._host = parent.window()
        self._host.installEventFilter(self)
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit_to_host)
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(lambda: self._fit_to_host(force=True))
        self.window_layout = QVBoxLayout(self)
        self.window_layout.setContentsMargins(1, 1, 1, 1)
        self.window_layout.setSpacing(0)
        self.title_bar = SettingsTitleBar(self)
        self.window_layout.addWidget(self.title_bar)
        from codepulse.desktop.settings.desktop_settings_style import finish_surface
        finish_surface(self, sheet=True)

    def prepare_for_show(self):
        """在 show() 上屏之前一次性定好目标尺寸与居中位置，避免 showEvent 内二次 resize/move 闪跳。"""
        area = visible_dialog_area(self)
        if area is None:
            return
        self._available_area = area
        available = QSize(max(1, area.width() - 2 * DIALOG_EDGE),
                          max(1, area.height() - 2 * DIALOG_EDGE))
        minimum = QSize(min(PANEL_MIN_WIDTH, available.width()),
                        min(PANEL_MIN_HEIGHT, available.height()))
        if self.minimumSize() != minimum:
            self.setMinimumSize(minimum)
        self.setMaximumSize(available.width(), available.height())
        target_w = min(PANEL_MAX_WIDTH, round(area.width() * PANEL_WIDTH_RATIO),
                       area.width() - 2 * PANEL_GUTTER_X)
        target_h = min(PANEL_MAX_HEIGHT, round(area.height() * PANEL_HEIGHT_RATIO),
                       area.height() - 2 * PANEL_GUTTER_Y)
        preferred = QSize(max(minimum.width(), target_w), max(minimum.height(), target_h))
        target = preferred.boundedTo(available)
        if self.size() != target:
            self.resize(target)
        left, top = area.left() + DIALOG_EDGE, area.top() + DIALOG_EDGE
        right = max(left, area.right() + 1 - self.width() - DIALOG_EDGE)
        bottom = max(top, area.bottom() + 1 - self.height() - DIALOG_EDGE)
        centered = area.center() - QPoint(self.width() // 2, self.height() // 2)
        clamped = QPoint(min(max(centered.x(), left), right), min(max(centered.y(), top), bottom))
        if self.pos() != clamped:
            self.move(clamped)
        self._placed = True
        apply_nav = getattr(self, "apply_responsive_nav", None)
        if callable(apply_nav):
            apply_nav()

    def showEvent(self, event):
        super().showEvent(event)
        # 启动预热用 WA_DontShowOnScreen 离屏挂载 WebEngine 表面：此时宿主可见、
        # 本窗口离屏，绝不能把背板真正盖到宿主上（会闪一块没有窗口的暗色遮罩），
        # 也不要提前记录 _placed，真实首开仍按可视区域居中。
        offscreen = self.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self._fit_to_host(force=True)
        if not offscreen:
            existing = getattr(self._host, "_settings_backdrop", None)
            already_dimmed = (existing is not None and isValid(existing)
                              and existing.isVisible() and existing.progress > 0.01)
            self.backdrop = present_backdrop(self, self._host, reveal=already_dimmed)
            self._painted_since_show = False
            self._backdrop_pending = not already_dimmed
            if self._backdrop_pending:
                self._backdrop_wait_started = time.monotonic()
                self._backdrop_reveal_timer.start()
            if not self._placed:
                area = visible_dialog_area(self)
                if area is not None:
                    self.move(area.center() - QPoint(self.width() // 2, self.height() // 2))
                    fit_dialog_to_screen(self, edge=DIALOG_EDGE)
                self._placed = True

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._backdrop_pending and self.isVisible():
            self._painted_since_show = True

    def _poll_backdrop_reveal(self):
        if not self._backdrop_pending or not self.isVisible():
            self._backdrop_pending = False
            self._backdrop_reveal_timer.stop()
            return
        if not self._painted_since_show:
            return
        # 冷启动时 Web 页还没就绪：透明窗体先挂在那里不可见，等页面真正
        # 能画出来再压暗宿主，否则背板会先于面板出现。
        bridge = getattr(self, "web_bridge", None)
        if (bridge is not None and not getattr(bridge, "_js_ready", False)
                and time.monotonic() - self._backdrop_wait_started < BACKDROP_PAGE_READY_TIMEOUT):
            return
        self._backdrop_pending = False
        self._backdrop_reveal_timer.stop()
        QTimer.singleShot(BACKDROP_REVEAL_DELAY_MS, self, self._reveal_backdrop_now)

    def _reveal_backdrop_now(self):
        if not self.isVisible():
            return
        backdrop = self.backdrop
        if backdrop is None or not isValid(backdrop):
            return
        flush_native_composition()
        backdrop.reveal(id(self))

    def _fit_to_host(self, *, force: bool = False):
        area = visible_dialog_area(self)
        if area is None:
            fit_dialog_to_screen(self)
            return
        if not force and area == self._available_area:
            return
        self._available_area = area
        # 先下调最小尺寸与放开最大尺寸上限，避免旧 minimumSize 顶住 resize 导致缩窗越界。
        available = QSize(max(1, area.width() - 2 * DIALOG_EDGE),
                          max(1, area.height() - 2 * DIALOG_EDGE))
        minimum = QSize(min(PANEL_MIN_WIDTH, available.width()),
                        min(PANEL_MIN_HEIGHT, available.height()))
        if self.minimumSize() != minimum:
            self.setMinimumSize(minimum)
        self.setMaximumSize(available.width(), available.height())
        target_w = min(PANEL_MAX_WIDTH, round(area.width() * PANEL_WIDTH_RATIO),
                       area.width() - 2 * PANEL_GUTTER_X)
        target_h = min(PANEL_MAX_HEIGHT, round(area.height() * PANEL_HEIGHT_RATIO),
                       area.height() - 2 * PANEL_GUTTER_Y)
        preferred = QSize(max(minimum.width(), target_w), max(minimum.height(), target_h))
        target = preferred.boundedTo(available)
        if self.size() != target:
            self.resize(target)
        # 始终保持在宿主可视区域内居中。
        centered = area.center() - QPoint(self.width() // 2, self.height() // 2)
        fit_dialog_to_screen(self, edge=DIALOG_EDGE, position=centered)
        apply_nav = getattr(self, "apply_responsive_nav", None)
        if callable(apply_nav):
            apply_nav()

    def hideEvent(self, event):
        self._fit_timer.stop()
        self._settle_timer.stop()
        self._backdrop_reveal_timer.stop()
        self._backdrop_pending = False
        if self.backdrop is not None and isValid(self.backdrop):
            self.backdrop.dismiss(id(self))
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        if watched is self._host:
            kind = event.type()
            if kind == QEvent.Type.Move and self.isVisible():
                self._fit_timer.start(0)
            elif kind == QEvent.Type.Resize and self.isVisible():
                self._fit_timer.start(0)
            elif kind in (QEvent.Type.WindowStateChange, QEvent.Type.ScreenChangeInternal) and self.isVisible():
                self._available_area = None
                self._fit_timer.start(0)
                self._settle_timer.start(60)
        return super().eventFilter(watched, event)
