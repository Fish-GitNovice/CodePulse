"""Web surface backdrop and page lifecycle management."""
import logging

_LOG = logging.getLogger(__name__)


from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QWidget

from codepulse.desktop.theme import desktop_theme as theme


_BACKDROP_EVENTS = frozenset((
    QEvent.Type.ChildAdded,
    QEvent.Type.Show,
    QEvent.Type.PolishRequest,
    QEvent.Type.Polish,
    QEvent.Type.Resize,
))


def _qt_valid(obj) -> bool:
    """Return True if *obj* is a non-None Qt wrapper whose C++ object still exists."""
    if obj is None:
        return False
    try:
        from shiboken6 import isValid
    except ImportError:
        return True
    try:
        return bool(isValid(obj))
    except TypeError:
        return True


def _quick_widget(widget):
    """Return the first QQuickWidget descendant (QtWebEngine's render delegate), if any."""
    if not _qt_valid(widget):
        return None
    try:
        from PySide6.QtQuickWidgets import QQuickWidget
    except ImportError:
        return None
    try:
        if isinstance(widget, QQuickWidget):
            return widget
        children = widget.findChildren(QQuickWidget)
    except RuntimeError:
        return None
    for child in children:
        if _qt_valid(child):
            return child
    return None


def _apply_quick_backdrop(qqw, color):
    """Keep QtWebEngine's QQuickWidget non-opaque for Qt culling and solid at the RHI clear."""
    if not _qt_valid(qqw):
        return
    try:
        if qqw.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent):
            qqw.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        qqw.setClearColor(color)
        quick_win = qqw.quickWindow()
        if _qt_valid(quick_win):
            quick_win.setColor(color)
    except RuntimeError:
        pass


class _BackdropGuard(QObject):
    """Keeps QWebEngineView / QQuickWidget from re-enabling WA_OpaquePaintEvent or transparent clear."""

    def __init__(self, view, clear_color=None):
        super().__init__(view)
        self._view = view
        self._color = QColor(clear_color) if clear_color is not None else None
        self._watching_paint = False
        self._on_paint = None
        self._watched_qqw = None
        self._qqw_installed = False
        self._seen_paint = False
        self.paint_seq = 0
        self._attach_all()

    def set_color(self, color):
        self._color = QColor(color) if color is not None else None
        self._sync_children()

    def watch_paint(self, callback):
        self._on_paint = callback
        self._watching_paint = callback is not None
        self._attach_all()
        self._sync_qqw_filter()

    def _effective_color(self):
        return self._color if self._color is not None else theme.token_color('canvas')

    def _on_qqw_destroyed(self, target=None):
        if target is None or target is self._watched_qqw:
            self._watched_qqw = None
            self._qqw_installed = False

    def _attach_all(self):
        if not _qt_valid(self._view):
            self._watched_qqw = None
            self._qqw_installed = False
            return
        if not _qt_valid(self._watched_qqw):
            self._watched_qqw = None
            self._qqw_installed = False
        qqw = _quick_widget(self._view)
        if _qt_valid(qqw) and qqw is not self._watched_qqw:
            self._watched_qqw = qqw
            self._qqw_installed = False
            self._seen_paint = False
            try:
                qqw.destroyed.connect(lambda _obj=None, target=qqw: self._on_qqw_destroyed(target))
            except RuntimeError:
                self._watched_qqw = None
        self._sync_children()
        self._sync_qqw_filter()

    def _sync_qqw_filter(self):
        qqw = self._watched_qqw
        if not _qt_valid(qqw):
            self._watched_qqw = None
            self._qqw_installed = False
            return
        try:
            need = (self._watching_paint or not self._seen_paint
                    or qqw.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent))
            if need and not self._qqw_installed:
                qqw.installEventFilter(self)
                self._qqw_installed = True
            elif not need and self._qqw_installed:
                qqw.removeEventFilter(self)
                self._qqw_installed = False
        except RuntimeError:
            self._watched_qqw = None
            self._qqw_installed = False

    def _sync_children(self, *, rescan: bool = True):
        if not _qt_valid(self._view):
            return
        color = self._effective_color()
        qqw = self._watched_qqw if _qt_valid(self._watched_qqw) else None
        if not rescan and qqw is not None:
            _apply_quick_backdrop(qqw, color)
            return
        try:
            children = self._view.findChildren(QWidget)
        except RuntimeError:
            return
        for child in children:
            if not _qt_valid(child):
                continue
            try:
                if child.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent):
                    child.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
            except RuntimeError:
                continue
        if qqw is None:
            qqw = _quick_widget(self._view)
        if _qt_valid(qqw):
            _apply_quick_backdrop(qqw, color)

    def eventFilter(self, watched, event):
        if not _qt_valid(self._view) or not _qt_valid(watched):
            return False
        kind = event.type()
        if kind == QEvent.Type.Paint and _qt_valid(self._watched_qqw) and watched is self._watched_qqw:
            self._seen_paint = True
            self.paint_seq += 1
            try:
                if watched.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent):
                    watched.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
            except RuntimeError:
                self._watched_qqw = None
                self._qqw_installed = False
                return False
            if self._watching_paint:
                cb = self._on_paint
                if cb is not None:
                    QTimer.singleShot(0, self, cb)
            else:
                self._sync_qqw_filter()
            return False
        if kind not in _BACKDROP_EVENTS:
            return False
        if kind == QEvent.Type.ChildAdded:
            self._attach_all()
            QTimer.singleShot(0, self, self._attach_all)
        else:
            self._sync_children(rescan=False)
        return False


def release_opaque_backdrop(view, clear_color=None):
    """撤掉 Chromium 委托控件的「这一个矩形我自己画满」声明并锁定实心清屏底色。

    `QWebEngineView` 里面那层 `QQuickWidget`（渲染委托）带 `WA_OpaquePaintEvent`，
    并且在初始化/重绘时还会把该标记置回 True、清屏色默认透明——一旦触发 RHI 纹理重建，
    未写满区域就会直接透出下层透明背板或 Windows 桌面。安装轻量事件守卫后，既持续保持
    非不透明标记让父控件兜底重绘生效，又把 `clearColor` 与 `quickWindow().color()` 锁定
    为工作区实心 `canvas` 色。
    """
    if view is None:
        return
    for child in view.findChildren(QWidget):
        if child.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent):
            child.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
    guard = getattr(view, '_backdrop_guard', None)
    if guard is None:
        guard = _BackdropGuard(view, clear_color=clear_color)
        view._backdrop_guard = guard
        view.installEventFilter(guard)
    else:
        guard.set_color(clear_color)


def sync_backdrop_color(view, clear_color=None):
    """Synchronize QQuickWidget's RHI clear color with the active theme canvas token."""
    if view is None:
        return
    guard = getattr(view, '_backdrop_guard', None)
    if guard is not None:
        guard.set_color(clear_color)
    else:
        qqw = _quick_widget(view)
        if qqw is not None:
            _apply_quick_backdrop(qqw, clear_color or theme.token_color('canvas'))


def _notify_live_media_changed(widget):
    """Invalidate cached live-surface scans in WallpaperMotion on show/hide/load/unload."""
    if widget is None:
        return
    try:
        top = widget.window()
    except RuntimeError:
        return
    motion = getattr(top, '_wallpaper_motion', None) if top is not None else None
    hook = getattr(motion, 'note_live_media_changed', None) if motion is not None else None
    if callable(hook):
        hook()


def _handle_preview_feature_permission(page, security_origin, feature) -> None:
    """Grant Pointer Lock (MouseLock) for loopback preview origins; deny sensitive APIs."""
    if page is None:
        return
    try:
        from PySide6.QtWebEngineCore import QWebEnginePage
    except ImportError:
        return
    host = (security_origin.host() or '').strip('[]').lower()
    mouse_lock = getattr(QWebEnginePage.Feature, 'MouseLock', None)
    policy_enum = QWebEnginePage.PermissionPolicy
    if mouse_lock is not None and feature == mouse_lock and host in {'127.0.0.1', 'localhost', '::1'}:
        page.setFeaturePermission(security_origin, feature, policy_enum.PermissionGrantedByUser)
        return
    page.setFeaturePermission(security_origin, feature, policy_enum.PermissionDeniedByUser)


def _notify_renderer_crash(status, exit_code) -> None:
    """Log abnormal WebEngine renderer termination (details stay in desktop.log)."""
    _LOG.debug("WebEngine renderer terminated: status=%s exit_code=%s", status, exit_code)


def _set_page_lifecycle(view, *, active: bool):
    """Pause/resume QtWebEngine renderer animation ticks when a web preview is hidden."""
    if not _qt_valid(view):
        return
    page_fn = getattr(view, 'page', None)
    page = page_fn() if callable(page_fn) else None
    if not _qt_valid(page):
        return
    seq = getattr(view, '_lifecycle_seq', 0) + 1
    view._lifecycle_seq = seq
    effective_paused = not active
    try:
        url = page.url()
        if url.isValid() and url.scheme() not in ('', 'about', 'file'):
            page.runJavaScript(
                f"window.__codepulseSetHostPaused && window.__codepulseSetHostPaused({str(effective_paused).lower()});"
            )
    except Exception:
        _LOG.debug("通知预览页暂停状态失败", exc_info=True)
    try:
        from PySide6.QtWebEngineCore import QWebEnginePage
        state_enum = getattr(QWebEnginePage, 'LifecycleState', None)
        if state_enum is None or not hasattr(page, 'setLifecycleState'):
            return
        target = state_enum.Active if active else state_enum.Frozen
        if not active:
            page_vis_fn = getattr(page, 'isVisible', None)
            still_visible = view.isVisible() or (callable(page_vis_fn) and bool(page_vis_fn()))
            if still_visible:
                def _deferred_freeze(expected_seq=seq, target_view=view, frozen_state=target):
                    if not _qt_valid(target_view) or getattr(target_view, '_lifecycle_seq', 0) != expected_seq:
                        return
                    p_fn = getattr(target_view, 'page', None)
                    p = p_fn() if callable(p_fn) else None
                    if not _qt_valid(p):
                        return
                    pv_fn = getattr(p, 'isVisible', None)
                    if target_view.isVisible() or (callable(pv_fn) and bool(pv_fn())):
                        return
                    try:
                        if p.lifecycleState() != frozen_state:
                            p.setLifecycleState(frozen_state)
                    except Exception:
                        _LOG.debug("延迟冻结预览页生命周期失败", exc_info=True)

                QTimer.singleShot(0, view, _deferred_freeze)
                _notify_live_media_changed(view)
                return
        if page.lifecycleState() != target:
            page.setLifecycleState(target)
    except Exception:
        _LOG.debug("切换预览页生命周期状态失败", exc_info=True)
    _notify_live_media_changed(view)
