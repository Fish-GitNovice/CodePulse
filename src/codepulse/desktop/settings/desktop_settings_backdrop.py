"""Theme-aware live backdrop beneath the movable settings window."""
import weakref

from PySide6.QtCore import QEasingCurve, QEvent, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.glass.surface import window_surface_path

# 设置窗真正上屏后再淡入背板：背板若抢在窗口之前压暗宿主，用户看到的是
# 整屏先黑一下、设置面板随后才出现（2026-12-15 用户反馈的打开闪烁）。
# 淡入用 OutCubic 而不是 InOutCubic：后者前 1/4 只走 6%，加上等待上屏的
# 一两帧，观感就是面板已经出来、背景却慢半拍才变暗（2026-12-19 用户反馈）。
# OutCubic 第一帧就走 30%，背景与面板几乎同帧起步，尾部再柔和收住。
REVEAL_MS = 140
DISMISS_MS = 120


def flush_native_composition() -> None:
    """Flush pending DWM composition so the settings window is on screen first."""
    import sys
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.dwmapi.DwmFlush()
    except Exception:
        pass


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
        self._reveal_pending = False
        self.progress = 0.
        self.animation = QVariantAnimation(self)
        self.animation.valueChanged.connect(self._set_progress)
        self.animation.finished.connect(self._finished)
        host.installEventFilter(self)
        theme.style_widget(self, 'background:transparent; border:0;')

    def present(self, dialog, *, reveal: bool = True):
        self._owner = weakref.ref(dialog)
        self._owner_id = id(dialog)
        self._closing = False
        self.setGeometry(self.parentWidget().rect())
        self.animation.stop()
        already_dimmed = self.isVisible() and self.progress > 0.01
        if not already_dimmed:
            # 先以全透明挂上（只负责拦截宿主输入），等设置窗真正上屏后
            # 再由 reveal() 淡入，避免「宿主先压暗、面板还没出来」的黑闪。
            self.progress = 0.
        self.show()
        self.raise_()
        self.update()
        self._set_animation(1., REVEAL_MS)
        if reveal or already_dimmed:
            self._reveal_pending = False
            self.animation.start()
        else:
            self._reveal_pending = True

    def reveal(self, owner_id=None):
        """设置窗已上屏：开始把宿主压暗到目标浓度。"""
        if owner_id is not None and self._owner_id != owner_id:
            return
        if not self._reveal_pending or self._closing:
            return
        self._reveal_pending = False
        self._set_animation(1., REVEAL_MS)
        self.animation.start()

    def dismiss(self, owner_id):
        # A just-closed window may be destroyed after its replacement opened.
        # Its late callback must not remove the replacement's shared backdrop.
        if self._owner_id != owner_id or self._closing:
            return
        self._closing = True
        self._reveal_pending = False
        self._animate(0., DISMISS_MS)

    def _set_animation(self, target, duration):
        self.animation.stop()
        self.animation.setDuration(duration)
        # 压暗（reveal）要立刻给反馈，用 OutCubic；淡出（dismiss）保持柔和收尾。
        easing = (QEasingCurve.Type.OutCubic if target > self.progress
                  else QEasingCurve.Type.InOutCubic)
        self.animation.setEasingCurve(easing)
        self.animation.setStartValue(self.progress)
        self.animation.setEndValue(target)

    def _animate(self, target, duration):
        self._set_animation(target, duration)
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
        if watched is self.parentWidget() and event.type() in (
                QEvent.Type.Resize, QEvent.Type.WindowStateChange, QEvent.Type.Show):
            self.setGeometry(watched.rect())
            if self.isVisible() and not self._closing:
                self.raise_()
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


def present_backdrop(dialog, host, *, reveal: bool = True):
    backdrop = getattr(host, '_settings_backdrop', None)
    if backdrop is None or not isValid(backdrop):
        backdrop = SettingsBackdrop(host)
        host._settings_backdrop = backdrop
    backdrop.present(dialog, reveal=reveal)
    owner_id = id(dialog)
    if getattr(dialog, '_backdrop_destroyed_target', None) is not backdrop:
        dialog._backdrop_destroyed_target = backdrop
        dialog.destroyed.connect(lambda: backdrop.dismiss(owner_id) if isValid(backdrop) else None)
    return backdrop
