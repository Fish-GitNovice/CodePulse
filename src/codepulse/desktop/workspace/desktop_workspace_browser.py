"""Lazy embedded browser, with navigation and a quiet new-page surface."""
import logging
import time as time
from pathlib import Path

_LOG = logging.getLogger(__name__)

from PySide6.QtCore import QEvent, QRectF, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_icon_spin import spinner_for
from codepulse.desktop.theme.desktop_menu import rounded_menu
from codepulse.desktop.theme.desktop_typography import set_ui_height
from codepulse.desktop.workspace import web_profile

# Keep existing import paths for callers of the original module.
from codepulse.desktop.workspace.preview_policy import (  # noqa: F401
    apply_page_security, apply_page_security_for_url, build_preview_perf_guard_source,
    configure_preview_page_settings, configure_preview_profile, install_preview_perf_guard,
    install_svg_title_suppressor, javascript_allowed_for, page_security_policy,
    PREVIEW_HTTP_CACHE_MAX_BYTES, PREVIEW_MAX_WEBGL_PIXELS, PREVIEW_PERF_GUARD_NAME,
    PREVIEW_SVG_TITLE_SUPPRESSOR_NAME, SVG_TITLE_SUPPRESSOR_SOURCE, _web_attribute,
)
from codepulse.desktop.workspace.web_profile import (  # noqa: F401
    _apply_navigation_security, _browser_host_kind, _clear_host_kind_cache,
    _clear_shared_web_profiles, discard_prewarmed_view, _dispose_web_view, _guarded_web_page_cls,
    has_prewarmed_view, _HOST_KIND_CACHE, _HOST_KIND_CACHE_LOCK, _HOST_KIND_CACHE_MAX,
    _HOST_KIND_NEG_TTL_SEC, _HOST_KIND_TTL_SEC, _install_ssrf_interceptor, prewarm_web_engine,
    shared_web_profile, _SHARED_WEB_PROFILES, take_prewarmed_view, _threading,
)
from codepulse.desktop.workspace.web_backdrop import (  # noqa: F401
    _apply_quick_backdrop, _BACKDROP_EVENTS, _BackdropGuard, _handle_preview_feature_permission,
    _notify_live_media_changed, _notify_renderer_crash, _qt_valid, _quick_widget,
    release_opaque_backdrop, _set_page_lifecycle, sync_backdrop_color,
)
from codepulse.desktop.workspace.web_resize import (  # noqa: F401
    ChromiumFreeze, _DeferredWebResize, LiveResizeFrame, _opaque_snapshot_from_image,
    screen_snapshot,
)
from codepulse.desktop.workspace.browser_navigation import (  # noqa: F401
    browser_url, browser_url_origin, BrowserPages, local_file_path, local_static_page_url,
    normalize_browser_url,
)
from codepulse.desktop.workspace.web_zoom import (  # noqa: F401
    _inject_responsive_fit, _install_web_zoom_shortcuts, _PinnedWebZoom, _RESPONSIVE_HTML_FIT_CSS,
    _RESPONSIVE_HTML_SAFE_CSS, _set_web_zoom, _step_web_zoom, _WEB_ZOOM_MAX, _WEB_ZOOM_MIN,
    _WEB_ZOOM_STEP,
)
from codepulse.desktop.workspace.html_preview import (  # noqa: F401
    HtmlPreview,
)


class _BrowserUrlCapsule(QFrame):
    """一体化圆角地址栏：左侧嵌入搜索图标，消除输入光标与占位字重叠。"""

    def __init__(self, line_edit, parent=None):
        super().__init__(parent)
        self.setObjectName('workspaceBrowserUrlWrap')
        self.line_edit = line_edit
        set_ui_height(self, 30)
        set_ui_height(line_edit, 30)
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 0, 10, 0)
        row.setSpacing(7)
        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(14, 14)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self.icon_label)
        row.addWidget(line_edit, 1)
        line_edit.installEventFilter(self)

    def eventFilter(self, watched, event):
        if watched is self.line_edit and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self.update()
        return super().eventFilter(watched, event)

    def sync_theme(self):
        from codepulse.desktop.workspace.desktop_workspace import icon_pixmap
        self.icon_label.setPixmap(icon_pixmap('search', theme.token('muted'), self.devicePixelRatioF(), 13))
        self.update()

    def paintEvent(self, event):
        focused = self.line_edit.hasFocus()
        with QPainter(self) as painter:
            if theme.animation_enabled():
                fill = theme.token_color('hover' if focused else 'glass_bg')
            elif theme.is_dark():
                fill = theme.token_color('sheet' if focused else 'field')
            else:
                fill = theme.token_color('sheet' if focused else 'field')
            border_token = 'border_strong' if focused else 'border'
            theme.paint_surface(painter, QRectF(self.rect()), 10.0, fill=fill, border=border_token)


class WorkspaceBrowser(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.root = Path(owner.host.project)
        self.view = None
        self._zoom = None
        self._loading = False
        self._load_failed = False
        self._entry_url = None
        self._last_used_seq = 0
        self._preview_request = None
        self._preview_started = False
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(lambda: self._cancel_preview(
            'preview_timeout', '右侧页面加载超时，请核实前端服务是否已启动。'))
        self.setObjectName('workspaceBrowser')
        self.setAcceptDrops(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        from codepulse.desktop.workspace.desktop_workspace import _PaneHeaderBar
        bar = _PaneHeaderBar(self, height=None)
        bar.setObjectName('workspaceBrowserBar')
        head = QHBoxLayout(bar)
        head.setContentsMargins(14, 5, 14, 5)
        head.setSpacing(6)
        self.back_button = owner._tool('back', '后退 · Alt+←', self.back, head)
        self.forward_button = owner._tool('forward', '前进 · Alt+→', self.forward, head)
        self.back_button.setEnabled(False)
        self.forward_button.setEnabled(False)
        self.url = QLineEdit()
        self.url.setObjectName('workspaceBrowserUrl')
        self.url.setPlaceholderText('搜索或输入网址')
        self.url.setAccessibleName('搜索或输入网址')
        self.url.setMinimumWidth(40)
        self.url.returnPressed.connect(self.open_location)
        self._url_capsule = _BrowserUrlCapsule(self.url, bar)
        head.addWidget(self._url_capsule, 1)
        self.reload_button = owner._tool('refresh', '刷新 · Ctrl+R', self.reload, head)
        self.menu_button = owner._tool('more', '更多', self.show_menu, head)
        layout.addWidget(bar)
        self.pages = BrowserPages()
        self.pages.currentChanged.connect(self._sync_backdrop)
        layout.addWidget(self.pages, 1)
        # 拖动改宽时的替身盖在页面区上（工具行不盖：它本来就跟得上）。
        self.freeze = ChromiumFreeze(self.pages, lambda: self.view)
        self._web_resize = _DeferredWebResize(
            self,
            self.freeze,
            lambda: self.view if self.pages.currentWidget() is self.view else None,
            lambda holding: self.pages.set_held_widget(self.view if holding else None),
            self.pages.sync_widgets_geometry,
        )
        # Overlay loading progress instead of inserting/removing layout height:
        # resizing a live Chromium viewport twice causes a visible first-load jump.
        self.progress = QProgressBar(self.pages)
        self.progress.setObjectName('workspaceBrowserProgress')
        self.progress.setFixedHeight(2)
        self.progress.setTextVisible(False)
        self.progress.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.progress.hide()
        self.pages.installEventFilter(self)
        self.empty = QWidget()
        column = QVBoxLayout(self.empty)
        column.setContentsMargins(20, 20, 20, 20)
        column.setSpacing(8)
        column.addStretch(1)
        from codepulse.desktop.workspace.desktop_workspace_widgets import (
            WorkbenchEmptyIllustration, workbench_ui_font,
        )
        self._badge = WorkbenchEmptyIllustration('browser', self.empty)
        column.addWidget(self._badge, 0, Qt.AlignmentFlag.AlignHCenter)
        self._empty_title = QLabel('网页预览')
        self._empty_title.setObjectName('workspaceBrowserTitle')
        self._empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_title.setFont(workbench_ui_font(13))
        column.addWidget(self._empty_title, 0, Qt.AlignmentFlag.AlignHCenter)
        self.hint = QLabel()
        self.hint.setObjectName('workspaceBrowserHint')
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setWordWrap(True)
        self.hint.hide()
        column.addWidget(self.hint, 0, Qt.AlignmentFlag.AlignHCenter)
        self.retry = QPushButton('重新加载')
        self.retry.setObjectName('workspaceBrowserAction')
        self.retry.clicked.connect(self.reload)
        self.retry.hide()
        column.addWidget(self.retry, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addStretch(1)
        self.pages.addWidget(self.empty)
        for sequence, callback in [('Ctrl+L', self.setFocus_url), ('Alt+Left', self.back),
                                   ('Alt+Right', self.forward), ('Ctrl+R', self.reload)]:
            shortcut = QShortcut(QKeySequence(sequence), self, activated=callback)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        _install_web_zoom_shortcuts(
            self,
            lambda: self.zoom_web(_WEB_ZOOM_STEP),
            lambda: self.zoom_web(-_WEB_ZOOM_STEP),
            lambda: self.zoom_web(None),
        )
        self.sync_theme()
        # Adopt the startup view while its final top-level window is still
        # hidden. Reparenting it on the first click can rebuild its compositor
        # surface after the desktop is visible, defeating startup prewarming.
        if web_profile.has_prewarmed_view():
            self._ensure_view()

    def _sync_backdrop(self, *_):
        """网页页在前面时把 pages 变成实心底；空状态页保持工作台的壁纸玻璃。"""
        self.pages.set_solid(self.view is not None and self.pages.currentWidget() is self.view)

    def zoom_web(self, delta):
        """显式缩放网页页：delta 为步进，None 表示回到 100%。

        滚轮不改倍率（见 `_PinnedWebZoom`），只留 Ctrl+= / Ctrl+- / Ctrl+0。
        """
        if self._zoom is not None:
            return self._zoom.reset() if delta is None else self._zoom.step(delta)
        if self.view is None:
            return 1.0
        return _set_web_zoom(self.view, 1.0) if delta is None else _step_web_zoom(self.view, delta)

    def begin_live_resize(self):
        """拖动中保留实时画面，停顿或松手时再更新网页视口。"""
        return self._web_resize.begin_drag()

    def end_live_resize(self):
        self._web_resize.end_drag()

    def begin_expand_transition(self):
        """面板展开/还原前冻住网页画面，直到目标尺寸首帧提交后再揭示。"""
        return self._web_resize.begin_expand()

    def finish_expand_transition(self):
        self._web_resize.finish_expand()

    def showEvent(self, event):
        super().showEvent(event)
        self.pages.sync_widgets_geometry()
        if self.view is not None and self.pages.currentWidget() is self.view:
            _set_page_lifecycle(self.view, active=True)

    def hideEvent(self, event):
        self._web_resize.cancel()
        if self._preview_request is not None:
            self._cancel_preview('preview_not_visible', '右侧浏览器已被收起或切换，请回到浏览器标签查看。')
        super().hideEvent(event)
        if self.view is not None:
            _set_page_lifecycle(self.view, active=False)

    def eventFilter(self, watched, event):
        if watched is self.pages and event.type() == QEvent.Type.Resize:
            self.progress.setGeometry(0, 0, self.pages.width(), 2)
            self.freeze.follow()
            self._web_resize.note_resize(self.pages.width(), self.pages.height())
        return super().eventFilter(watched, event)

    def paintEvent(self, event):
        # 真正兜住滞后条的是 `BrowserPages` 那层实心底：`pages` 一旦置位
        # `WA_OpaquePaintEvent`，Qt 就不会再让本控件在它下面重绘，这里的铺底
        # 只作为第二道网（离屏渲染/像素用例仍走这条路径）。
        # 与 HtmlPreview.paintEvent 同一问题：「浏览器」标签上拖拽面板时
        # Chromium 的滞后条是透明的，会露出壁纸。只在视口是当前页时铺实心
        # canvas，且只铺 pages 区域——地址栏那一条仍保持壁纸玻璃。
        if (self.view is not None and self.view.isVisible()
                and self.pages.currentWidget() is self.view):
            with QPainter(self) as painter:
                painter.fillRect(event.rect() & self.pages.geometry(),
                                 theme.token_color('canvas'))
        super().paintEvent(event)

    def sync_theme(self):
        self._url_capsule.sync_theme()
        self._badge.update()
        self.pages.update()
        if self.view is not None:
            canvas = theme.token_color('canvas')
            self.view.page().setBackgroundColor(canvas)
            sync_backdrop_color(self.view, canvas)

    def theme_live_surface(self):
        """浏览器标签上的页面（视频站、Three.js demo）切主题时同样不能被冻住。"""
        return self.view is not None and self.pages.currentWidget() is self.view and self.view.isVisible()

    def theme_live_rect(self):
        """洞只挖页面本身：地址栏、工具栏、进度条都留在旧帧下面。"""
        return self.view if self.pages.currentWidget() is self.view else None

    def _ensure_view(self):
        if self.view is not None:
            return True
        view = take_prewarmed_view()
        if view is not None:
            # 启动期预热过的视图：收养过来直接用，Chromium 已经活着。
            self.profile = getattr(view, '_owned_profile', None) or view.page().profile()
            if hasattr(view, '_owned_profile'):
                del view._owned_profile
            view.setParent(self)
            guarded_cls = _guarded_web_page_cls()
            if not isinstance(view.page(), guarded_cls):
                view.setPage(guarded_cls(self.profile, view))
        else:
            try:
                from PySide6.QtWebEngineWidgets import QWebEngineView
            except ImportError:
                self.hint.setText('浏览器组件未安装，请安装项目依赖后重启。')
                self.hint.show()
                return False
            self.view = QWebEngineView(self)
            # Reuse the shared off-the-record loopback browser profile cleanly across tabs.
            self.profile = shared_web_profile(loopback_only=True)
            page = _guarded_web_page_cls()(self.profile, self.view)
            apply_page_security(page)
            self.view.setPage(page)
            view = self.view
        self.view = view
        # 预热视图可能是在收紧设置之前建的；收养后统一再应用一次。
        configure_preview_profile(self.profile)
        install_preview_perf_guard(self.profile, loopback_only=True)
        _install_ssrf_interceptor(self.profile)
        apply_page_security(self.view.page())
        configure_preview_page_settings(self.view.page())
        # 撤掉渲染委托的不透明声明并锁定清屏底色，防止 RHI 纹理重建期漏出桌面。
        release_opaque_backdrop(self.view, theme.token_color('canvas'))
        self.view.page().newWindowRequested.connect(lambda request: request.openIn(self.view.page()))
        self.profile.downloadRequested.connect(self._download)
        self.view.urlChanged.connect(self._url_changed)
        self.view.titleChanged.connect(self._title_changed)
        self.view.loadStarted.connect(self._load_started)
        self.view.loadProgress.connect(self.progress.setValue)
        self.view.loadFinished.connect(self._load_finished)
        self.view.page().renderProcessTerminated.connect(self._on_render_process_terminated)
        if hasattr(self.view.page(), 'featurePermissionRequested'):
            self.view.page().featurePermissionRequested.connect(self._on_feature_permission_requested)
        self.view.page().loadingChanged.connect(self._preview_loading_changed)
        self._zoom = _PinnedWebZoom(self.view, self)
        self.pages.addWidget(self.view)
        self.sync_theme()
        self._sync_backdrop()
        return True

    def sync_project(self, root):
        self._cancel_preview('preview_scope_changed', '工作区已切换，原预览请求已结束。')
        self.root = Path(root)
        self._entry_url = None
        self._load_failed = False
        self._last_used_seq = 0
        if self.view is not None:
            self.view.stop()
            self.view.history().clear()
            self.view.setUrl(QUrl('about:blank'))
        self.url.clear()
        self.hint.clear()
        self.hint.hide()
        self.retry.hide()
        self.pages.setCurrentWidget(self.empty)

    def set_location(self, location):
        self.url.setText(str(location))
        self._show_location_head()

    def _show_location_head(self):
        """程序写入地址后，把可见区拨回开头。

        `QLineEdit.setText` 会把光标挪到末尾，可见区也就跟着滚到尾部：面板
        一窄、地址一长，地址栏里只剩 `…t_5307_17947333849` 这种碎片，连在
        哪个站都看不出来（2026-11-18 用户截图：同一个链接在宽面板里好好的，
        窄了就只剩半截）。这里只动显示、不动内容。

        这条路径上的写入都是**程序性**的（点链接、跳转完回填最终地址），不
        是用户正在敲字，所以不再按焦点分档——按焦点分档会在"面板一打开就
        把焦点交给地址栏"的那种情形下静默失效，正好漏掉要修的这一种。
        """
        if not self.url.text():
            return
        if self.url.cursorPosition():
            self.url.setCursorPosition(0)
        self.url.deselect()

    def setFocus_url(self):
        self.url.setFocus()
        self.url.selectAll()

    def current_url(self) -> QUrl:
        """Return the live WebEngine URL, falling back to the address bar."""
        if self.view is not None:
            live = self.view.url()
            if live.isValid() and not live.isEmpty() and live.toString() != 'about:blank':
                return live
        raw = self.url.text().strip()
        if not raw:
            return QUrl()
        try:
            return browser_url(raw, self.root)
        except ValueError:
            return QUrl()

    def is_blank(self) -> bool:
        """Whether this browser tab has not navigated to any URL yet."""
        return (not self.url.text().strip() and self._entry_url is None
                and self.pages.currentWidget() is self.empty)

    def matches_url(self, target: QUrl) -> bool:
        """Whether this tab currently represents `target` (directly or via same-origin redirect)."""
        target_key = normalize_browser_url(target)
        if not target_key:
            return False
        current = self.current_url()
        if normalize_browser_url(current) == target_key:
            return True
        if self._entry_url is not None and normalize_browser_url(self._entry_url) == target_key:
            entry_origin = browser_url_origin(self._entry_url)
            current_origin = browser_url_origin(current)
            if (current.isEmpty() or current.toString() == 'about:blank'
                    or entry_origin is None or current_origin is None
                    or current_origin == entry_origin):
                return True
        return False

    def needs_reload(self) -> bool:
        """Whether switching back to a matched tab should re-issue navigation."""
        return self._load_failed or self.view is None or self.pages.currentWidget() is self.empty

    def open_path(self, path):
        self.set_location(path)
        self.open_location()

    def open_location(self):
        self._cancel_preview('preview_navigation_changed', '浏览器地址已被手动切换，请核对当前页面。')
        try:
            target = browser_url(self.url.text(), self.root)
        except ValueError as exc:
            self.owner.host._set_status(str(exc))
            return
        if target.isEmpty() or not self._ensure_view():
            return
        self._entry_url = target
        self._load_failed = False
        self.pages.setCurrentWidget(self.view)
        # file:// 导航与 HtmlPreview 同一口径（2026-11-17 审计 P2-11）：本地页面
        # 不给脚本执行权，避免页内脚本读本地内容外带。地址栏导航是用户手动
        # 授权：本地文件一律先尝试本机静态服务（同系统浏览器体验，锚点保留），
        # 起不来才退回 file://。两种结果的安全策略都由 `page_security_policy`
        # 按 URL 现算，导航守卫覆盖的也是同一口径。
        load_target = local_static_page_url(target, self.root)
        page = self.view.page()
        if hasattr(page, "allow_host_navigation"):
            page.allow_host_navigation(load_target)
        apply_page_security_for_url(page, load_target)
        self.view.load(load_target)

    def open_preview(self, request):
        from codepulse.tool.preview import preview_url
        if request.future.done():
            return
        try:
            target = QUrl(preview_url({'url': request.url}))
        except ValueError as exc:
            request.reject('invalid_arguments', str(exc))
            return
        self._cancel_preview('preview_superseded', '预览已被新的打开请求替代。')
        if not self._ensure_view():
            request.reject('preview_unavailable', '内嵌浏览器组件不可用，未打开独立浏览器。')
            return
        self.view.stop()
        self._preview_request = request
        self._preview_started = False
        self._entry_url = target
        self._load_failed = False
        self.set_location(target.toDisplayString())
        self.pages.setCurrentWidget(self.view)
        page = self.view.page()
        if hasattr(page, "allow_host_navigation"):
            page.allow_host_navigation(target)
        apply_page_security_for_url(page, target)
        self._preview_timer.start(45000)
        self.view.load(target)

    def _cancel_preview(self, code, message):
        request, self._preview_request = self._preview_request, None
        self._preview_timer.stop()
        self._preview_started = False
        if request is not None:
            request.reject(code, message)

    def _preview_loading_changed(self, info):
        from PySide6.QtWebEngineCore import QWebEngineLoadingInfo
        request = self._preview_request
        if request is None:
            return
        if request.future.done():
            self._cancel_preview('preview_cancelled', '预览请求已取消。')
            return
        status = info.status()
        states = QWebEngineLoadingInfo.LoadStatus
        if status == states.LoadStartedStatus:
            if info.url() == QUrl(request.url):
                self._preview_started = True
            return
        if not self._preview_started:
            return
        # Ignore cancellation/completion of the page that preceded this request.
        if info.url() not in (QUrl(request.url), self.view.url()):
            return
        controller = getattr(self.owner.host, 'session_controller', None)
        if request.scope is not None and (controller is None or not request.scope.accepts(controller.identity)):
            self._cancel_preview('preview_scope_changed', '会话已切换，不能确认原会话的预览结果。')
            return
        if status != states.LoadSucceededStatus:
            self._cancel_preview('preview_load_failed', info.errorString() or '页面加载失败或已停止，请检查前端服务。')
            return
        if not self.isVisible():
            self._cancel_preview('preview_not_visible', '页面已加载，但右侧浏览器已被收起或切换，请回到浏览器标签查看。')
            return
        self._preview_request = None
        self._preview_timer.stop()
        self._preview_started = False
        request.respond({'status': 'loaded', 'target': 'panel', 'code': 'ok',
                         'requested_url': request.url, 'url': self.view.url().toString(),
                         'title': self.view.title(),
                         'message': '页面已在右侧面板加载；尚未验证交互功能。'})

    def _url_changed(self, url):
        if url.toString() != 'about:blank':
            self.url.setText(url.toDisplayString())
            # 页面加载完会再写一次地址（跳转后是最终地址）：同样把显示拨回开头，
            # 否则上面 `set_location` 做的那一下会被这一次 `setText` 抵掉。
            self._show_location_head()
        self._sync_navigation()

    def _title_changed(self, title):
        index = self.owner._find_tab(self.owner.TAB_BROWSER, self)
        if index >= 0:
            self.owner.tabs.setTabText(index, title if title and title != 'about:blank' else '新标签页')
            self.owner.tabs.setTabToolTip(index, self.url.text() or '浏览器')

    def _sync_navigation(self):
        if self.view is not None:
            self.back_button.setEnabled(self.view.history().canGoBack())
            self.forward_button.setEnabled(self.view.history().canGoForward())

    def _load_started(self):
        self._loading = True
        self._load_failed = False
        self.progress.setValue(0)
        self.progress.show()
        self.progress.raise_()

    def _on_feature_permission_requested(self, security_origin, feature) -> None:
        """Grant Pointer Lock (MouseLock) for local preview origins; deny sensitive device APIs."""
        view = self.view
        if view is not None:
            _handle_preview_feature_permission(view.page(), security_origin, feature)

    def _on_render_process_terminated(self, status, exit_code):
        _LOG.warning(
            "WorkspaceBrowser 渲染进程退出: status=%s exit_code=%s url=%s",
            status, exit_code, self.url.text(),
        )
        _notify_renderer_crash(status, exit_code)
        self._loading = False
        self._load_failed = True
        self.progress.hide()
        if self._preview_request is not None:
            self._cancel_preview('preview_load_failed', f'浏览器渲染进程异常退出（退出码 {exit_code}）。')
        if self.view is not None and not self.isHidden():
            self.hint.setText(f'浏览器渲染进程异常退出（退出码 {exit_code}）\n请点击重试或检查网络/地址')
            self.hint.show()
            self.retry.show()
            self.pages.setCurrentWidget(self.empty)

    def _load_finished(self, ok):
        self._loading = False
        self.progress.hide()
        self._sync_navigation()
        if self.view.url().toString() == 'about:blank':
            return
        self._load_failed = not ok
        if ok:
            self.pages.setCurrentWidget(self.view)
        else:
            self.hint.setText('无法打开此网页\n请检查地址或网络连接')
            self.hint.show()
            self.retry.show()
            self.pages.setCurrentWidget(self.empty)

    def back(self):
        self._cancel_preview('preview_navigation_changed', '已手动后退，原预览请求已结束。')
        if self.view is not None:
            history = self.view.history()
            if history.canGoBack():
                item = history.itemAt(history.currentItemIndex() - 1)
                if item.url().isValid() and item.url().toString() not in ('', 'about:blank'):
                    self.pages.setCurrentWidget(self.view)
                    apply_page_security_for_url(self.view.page(), item.url())
                    history.goToItem(item)

    def forward(self):
        self._cancel_preview('preview_navigation_changed', '已手动前进，原预览请求已结束。')
        if self.view is not None:
            history = self.view.history()
            if history.canGoForward():
                item = history.itemAt(history.currentItemIndex() + 1)
                if item.url().isValid() and item.url().toString() not in ('', 'about:blank'):
                    self.pages.setCurrentWidget(self.view)
                    apply_page_security_for_url(self.view.page(), item.url())
                    history.goToItem(item)

    def reload(self):
        self._cancel_preview('preview_navigation_changed', '已手动刷新，原预览请求已结束。')
        has_loaded_page = (
            self.view is not None
            and self.pages.currentWidget() is self.view
            and self.view.url().isValid()
            and self.view.url().toString() not in ('', 'about:blank')
        )
        if has_loaded_page:
            self.view.reload()
        elif self.url.text().strip():
            self.open_location()
        else:
            return
        # 转圈转到 Chromium 真的加载完（`_load_finished` 清掉 `_loading`），
        # 不在点下去的一瞬间就停——那和"没反应"没什么区别。
        spinner = spinner_for(self.sender())
        if spinner is not None:
            spinner.start(lambda: not self._loading)

    def _download(self, download):
        from shiboken6 import isValid

        if not isValid(self) or self.view is None or not isValid(self.view):
            return
        page = download.page() if hasattr(download, 'page') else None
        if page is not None and page is not self.view.page():
            return
        target, _ = QFileDialog.getSaveFileName(self, '保存下载文件', download.suggestedFileName())
        if target:
            download.setDownloadDirectory(str(Path(target).parent))
            download.setDownloadFileName(Path(target).name)
            download.accept()
        else:
            download.cancel()

    def _open_external(self):
        try:
            target = browser_url(self.url.text(), self.root)
        except ValueError as exc:
            self.owner.host._set_status(str(exc))
            return
        if not target.isEmpty():
            if (target.scheme() or '').lower() not in {'http', 'https'}:
                self.owner.host._set_status('仅支持在系统浏览器打开 HTTP/HTTPS 网页')
                return
            QDesktopServices.openUrl(target)

    def show_menu(self):
        # 与项目菜单、终端菜单同一种圆角卡片（原生 QMenu 是直角方窗）。
        menu = rounded_menu(self)
        menu.addAction('在系统浏览器打开', self._open_external)
        menu.addAction('复制地址', lambda: QApplication.clipboard().setText(self.url.text()))
        menu.addSeparator()
        menu.addAction('打开本地文件…', self.choose_file)
        if self.view is not None:
            menu.addAction('放大', lambda: self.zoom_web(_WEB_ZOOM_STEP))
            menu.addAction('缩小', lambda: self.zoom_web(-_WEB_ZOOM_STEP))
            menu.addAction('重置缩放', lambda: self.zoom_web(None))
        menu.exec(self.menu_button.mapToGlobal(self.menu_button.rect().bottomLeft()))

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, '打开网页', str(self.root), '网页 (*.html *.htm);;所有文件 (*)')
        if path:
            self.open_path(path)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        self.set_location((urls[0].toLocalFile() or urls[0].toString()) if urls else event.mimeData().text())
        self.open_location()
        event.acceptProposedAction()

    def shutdown(self):
        self._web_resize.cancel()
        self._cancel_preview('preview_closed', '应用已关闭，预览请求已结束。')
        view = getattr(self, 'view', None)
        self.view = None
        profile = getattr(self, 'profile', None)
        if hasattr(self, 'profile'):
            self.profile = None
        if view is not None:
            _set_page_lifecycle(view, active=False)
        _dispose_web_view(view, profile=profile, download_slot=self._download)
        discard_prewarmed_view()


def __getattr__(name):
    # These two bindings are replaced as Qt creates and disposes views.
    if name in {"_prewarmed", "_GUARDED_PAGE_CLS"}:
        return getattr(web_profile, name)
    raise AttributeError(name)
