"""Movable settings shell; category pages keep their existing layouts."""
from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QVBoxLayout
from shiboken6 import isValid

from codepulse.desktop.settings.desktop_settings_backdrop import present_backdrop
from codepulse.glass.dialog import DIALOG_EDGE, GlassDialog, fit_dialog_to_screen, visible_dialog_area

# 设置面板相对主窗的留白与尺寸上下限。留白是**常量**而不是比例：见
# `FloatingSettingsWindow._fit_to_host` 里对「按比例永远显大」的说明。
PANEL_GUTTER_X = 120
PANEL_GUTTER_Y = 80
# 常规窗口下的舒适下限：左侧分类条（204）+ 一列表单（640 上限）放得开的最小尺寸。
PANEL_MIN_WIDTH = 680
PANEL_MIN_HEIGHT = 480
# 绝对下限：宿窗口本身比 `PANEL_MIN_*` 还小时（分屏半宽、手机比例的窄窗），
# 面板必须跟着缩——分类条折到顶部（见 `desktop_preferences_ui.NAV_COMPACT_WIDTH`），
# 内容靠内部滚动。窗口永远不许比可视区域大，否则滚动条和关闭按钮都会被切在屏外。
PANEL_FLOOR_WIDTH = 360
PANEL_FLOOR_HEIGHT = 300
PANEL_MAX_WIDTH = 1040
PANEL_MAX_HEIGHT = 760


class SettingsTitleBar(QFrame):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.setObjectName("settingsTitleBar")
        self.setFixedHeight(36)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._drag_origin = None
        self._window_origin = None
        row = QHBoxLayout(self)
        row.setContentsMargins(18, 0, 10, 0)
        row.addStretch()
        close = QPushButton("×")
        close.setObjectName("settingsClose")
        close.setFixedSize(30, 30)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setToolTip("关闭设置 · Esc")
        close.setAccessibleName("关闭设置")
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close.setAutoDefault(False)
        close.clicked.connect(dialog.reject)
        row.addWidget(close)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.globalPosition().toPoint()
            self._window_origin = self.window().pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            delta = event.globalPosition().toPoint() - self._drag_origin
            fit_dialog_to_screen(self.window(), position=self._window_origin + delta)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = self._window_origin = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class FloatingSettingsWindow(GlassDialog):
    """An owned, nonmodal window that stays within the app's visible area."""

    corner_radius = 12
    _track_host_resize = False

    def __init__(self, parent):
        super().__init__(parent, acrylic=False)
        self.setObjectName("settingsPage")
        self.setWindowModality(Qt.WindowModality.NonModal)
        QShortcut(QKeySequence("Ctrl+,"), self, activated=self.close)
        # 下限先用绝对最小值，真正的下限由 `_fit_to_host` 按可视区域算：
        # `setMinimumSize` 一旦大于可用区域，Qt 会无视 resize 把窗口顶出屏幕。
        self.setMinimumSize(PANEL_FLOOR_WIDTH, PANEL_FLOOR_HEIGHT)
        self.resize(PANEL_MAX_WIDTH, PANEL_MAX_HEIGHT)
        self._placed = False
        self._available_size = None
        self.backdrop = None
        self._host = parent.window()
        self._host_position = self._host.pos()
        self._host.installEventFilter(self)
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit_to_host)
        self.window_layout = QVBoxLayout(self)
        self.window_layout.setContentsMargins(1, 1, 1, 1)
        self.window_layout.setSpacing(0)
        self.title_bar = SettingsTitleBar(self)
        self.window_layout.addWidget(self.title_bar)
        from codepulse.desktop.settings.desktop_settings_style import finish_surface
        finish_surface(self, sheet=True)

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_to_host()
        self.backdrop = present_backdrop(self, self._host)
        if not self._placed:
            area = visible_dialog_area(self)
            if area is not None:
                self.move(area.center() - QPoint(self.width() // 2, self.height() // 2))
                fit_dialog_to_screen(self, edge=DIALOG_EDGE)
            self._placed = True

    def _fit_to_host(self):
        area = visible_dialog_area(self)
        # Refresh the old size cap first, so growing the host can restore space.
        fit_dialog_to_screen(self)
        if area is None or area.size() == self._available_size:
            return
        self._available_size = area.size()
        # 面板是浮在主窗上的「一扇窗」，四周必须露出能看见底下的空隙。
        # 所以按**固定内缩**算，不按可用区域的比例：按比例（曾经是 .86/.88）
        # 无论窗口多大都占掉八成以上，小窗里看起来就是「几乎铺满」，用户的
        # 感受是「缩小了还是这么大」——比例缩放没有参照物，永远显大。
        # 上下限：常规窗口下小到 680x480 仍放得下左侧分类条 + 一列表单；大到
        # 1040x760 就是原设计稿尺寸，不再跟着屏幕无限长。宿窗口比下限还窄/还矮
        # 时下限跟着收缩（绝不大于可用区域），分类条折成顶部横排、内容进滚动区。
        available = QSize(max(1, area.width() - 2 * DIALOG_EDGE),
                          max(1, area.height() - 2 * DIALOG_EDGE))
        minimum = QSize(min(PANEL_MIN_WIDTH, available.width()),
                        min(PANEL_MIN_HEIGHT, available.height()))
        if self.minimumSize() != minimum:
            self.setMinimumSize(minimum)
        preferred = QSize(
            max(minimum.width(), min(PANEL_MAX_WIDTH, area.width() - 2 * PANEL_GUTTER_X)),
            max(minimum.height(), min(PANEL_MAX_HEIGHT, area.height() - 2 * PANEL_GUTTER_Y)),
        )
        self.resize(preferred.boundedTo(available))
        fit_dialog_to_screen(self)

    def hideEvent(self, event):
        if self.backdrop is not None and isValid(self.backdrop):
            self.backdrop.dismiss(id(self))
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        if watched is self._host:
            if event.type() == QEvent.Type.Move:
                position = self._host.pos()
                if self.isVisible():
                    fit_dialog_to_screen(self, position=self.pos() + position - self._host_position)
                    self._fit_timer.start(0)
                self._host_position = position
            elif event.type() == QEvent.Type.Resize and self.isVisible():
                self._fit_timer.start(0)
        return super().eventFilter(watched, event)
