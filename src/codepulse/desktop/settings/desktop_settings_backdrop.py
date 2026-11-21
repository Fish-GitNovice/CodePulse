"""Theme-aware live backdrop beneath the movable settings window."""
import weakref

from PySide6.QtCore import QEasingCurve, QEvent, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.glass.surface import window_surface_path


def paint_surface_tint(widget: QWidget, shade: QColor) -> None:
    """用宿主窗口圆角廓形压暗背景，避免四角在圆角窗口外露出直角阴影。"""
    with QPainter(widget) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # 只给宿主已绘制像素压暗、不增厚四角抗锯齿 alpha，浮在描边层之上时
        # 也不会在四个圆角外多露出一圈暗边。
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
        painter.fillPath(window_surface_path(widget), shade)


class SettingsBackdrop(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.setObjectName('settingsBackdrop')
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self._owner = None
        self._owner_id = None
        self._closing = False
        self.progress = 0.
        self.animation = QVariantAnimation(self)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.valueChanged.connect(self._set_progress)
        self.animation.finished.connect(self._finished)
        host.installEventFilter(self)
        theme.style_widget(self, 'background:transparent; border:0;')

    def present(self, dialog):
        self._owner = weakref.ref(dialog)
        self._owner_id = id(dialog)
        self._closing = False
        self.setGeometry(self.parentWidget().rect())
        self.show()
        self.raise_()
        self._animate(1., 160)

    def dismiss(self, owner_id):
        # A just-closed window may be destroyed after its replacement opened.
        # Its late callback must not remove the replacement's shared backdrop.
        if self._owner_id != owner_id or self._closing:
            return
        self._closing = True
        self._animate(0., 120)

    def _animate(self, target, duration):
        self.animation.stop()
        self.animation.setDuration(duration)
        self.animation.setStartValue(self.progress)
        self.animation.setEndValue(target)
        self.animation.start()

    def _set_progress(self, value):
        self.progress = float(value)
        self.update()

    def _finished(self):
        if self._closing:
            host = self.parentWidget()
            if getattr(host, '_settings_backdrop', None) is self:
                host._settings_backdrop = None
            self.hide()
            self.deleteLater()

    def eventFilter(self, watched, event):
        if watched is self.parentWidget() and event.type() == QEvent.Type.Resize:
            self.setGeometry(watched.rect())
        return super().eventFilter(watched, event)

    def paintEvent(self, event):
        # Paint over the live app, so streaming and task progress remain visible.
        # The silhouette follows the main window's rounded/maximized geometry.
        shade = QColor(0, 0, 0, round((112 if theme.is_dark() else 58) * self.progress))
        paint_surface_tint(self, shade)

    def mousePressEvent(self, event):
        dialog = self._owner() if self._owner is not None else None
        if dialog is not None and isValid(dialog) and not self._closing:
            # 点在设置外面等同按 ×（2026-11-03 用户要求）：走同一条 reject
            # 关闭路径，待保存的编辑先冲刷；冲刷失败时 done 会中止关闭，
            # 阴影保持、窗口不动。淡出途中（_closing）的误按不再重复触发。
            dialog.reject()
        event.accept()

    def mouseReleaseEvent(self, event):
        event.accept()

    def wheelEvent(self, event):
        event.accept()


def present_backdrop(dialog, host):
    backdrop = getattr(host, '_settings_backdrop', None)
    if backdrop is None or not isValid(backdrop):
        backdrop = SettingsBackdrop(host)
        host._settings_backdrop = backdrop
    backdrop.present(dialog)
    owner_id = id(dialog)
    dialog.destroyed.connect(lambda: backdrop.dismiss(owner_id) if isValid(backdrop) else None)
    return backdrop
