"""Workspace HTML file preview and navigation."""
import logging
from pathlib import Path

_LOG = logging.getLogger(__name__)


from PySide6.QtCore import QEvent, QRect, Qt, QTimer, QUrl
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme

from codepulse.desktop.workspace.preview_policy import (
    apply_page_security, apply_page_security_for_url, configure_preview_page_settings,
    install_svg_title_suppressor,
)
from codepulse.desktop.workspace.web_profile import _dispose_web_view, _guarded_web_page_cls, shared_web_profile
from codepulse.desktop.workspace.web_backdrop import (
    _handle_preview_feature_permission, _notify_live_media_changed, _notify_renderer_crash,
    release_opaque_backdrop, _set_page_lifecycle, sync_backdrop_color,
)
from codepulse.desktop.workspace.web_resize import ChromiumFreeze, _DeferredWebResize, LiveResizeFrame
from codepulse.desktop.workspace.web_zoom import (
    _inject_responsive_fit, _install_web_zoom_shortcuts, _PinnedWebZoom, _set_web_zoom,
    _step_web_zoom, _WEB_ZOOM_STEP,
)


class HtmlPreview(QWidget):
    """`.html` 文件标签页的「预览」：交给真正的 Chromium 渲染。

    `DocumentPreview`（QTextDocument）只贴静态文字：canvas、`<script>`、模块脚本、
    外链样式全都不执行。单文件网页产物（Three.js 小场景、交互 demo）在那边就是
    一片纯黑或纯白的空页——用户双击产物卡片，看到的是空面板，以为文件坏了。

    这里复用右侧浏览器同一套 `QWebEngineView`：页面由本机静态服务提供、页面里的
    JS 照常跑；独立 `QWebEngineProfile`，不与「浏览器」标签页共享 cookie 与历史。
    「代码」标签页仍然显示源码，两个视图并存互不影响。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('workspaceHtmlPreview')
        self.view = None
        self.profile = None
        self.path = None
        self._requested = QUrl()
        self._unloaded = False
        self._load_failed = False
        self._render_crash = None
        self._zoom = None
        self._wheel_guest = None
        self._loading_cover = LiveResizeFrame(self)
        self._loading_cover_timer = QTimer(self)
        self._loading_cover_timer.setSingleShot(True)
        self._loading_cover_timer.setInterval(500)
        self._loading_cover_timer.timeout.connect(self._hide_loading_cover)
        self.freeze = ChromiumFreeze(self, lambda: self.view)
        self._web_resize = _DeferredWebResize(
            self,
            self.freeze,
            lambda: self.view,
            lambda _holding: None,
            self._sync_view_geometry,
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.hint = QLabel()
        self.hint.setObjectName('workspaceHtmlPreviewHint')
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setWordWrap(True)
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        self.hint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        theme.style_widget(self.hint, 'QLabel { background:transparent; border:0; color:@muted;'
                                       ' padding:24px; font-size:13px; }')
        self.hint.hide()
        layout.addWidget(self.hint, 1)
        self._csp_banner_dismissed = False
        self.csp_banner = self._build_csp_banner()
        self.csp_banner.hide()
        _install_web_zoom_shortcuts(self, self.zoom_in, self.zoom_out, self.reset_zoom)

    def _build_csp_banner(self):
        from PySide6.QtWidgets import QHBoxLayout, QPushButton
        banner = QWidget(self)
        banner.setObjectName('workspaceHtmlCspBanner')
        bar = QHBoxLayout(banner)
        bar.setContentsMargins(12, 6, 8, 6)
        bar.setSpacing(8)
        msg = QLabel('部分外链资源被安全策略拦截，可在外部浏览器打开查看完整效果', banner)
        msg.setObjectName('workspaceHtmlCspText')
        msg.setTextFormat(Qt.TextFormat.PlainText)
        bar.addWidget(msg, 1)
        open_btn = QPushButton('外部浏览器打开', banner)
        open_btn.setObjectName('workspaceHtmlCspOpen')
        open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        open_btn.clicked.connect(self._open_in_external_browser)
        bar.addWidget(open_btn, 0)
        close_btn = QPushButton('×', banner)
        close_btn.setObjectName('workspaceHtmlCspClose')
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setFixedSize(22, 22)
        close_btn.setToolTip('关闭')
        close_btn.clicked.connect(self._dismiss_csp_banner)
        bar.addWidget(close_btn, 0)
        self._style_csp_banner(banner)
        return banner

    @staticmethod
    def _style_csp_banner(banner):
        theme.style_widget(
            banner,
            'QWidget#workspaceHtmlCspBanner { background:@surface_2; border-bottom:1px solid @border; }'
            'QLabel#workspaceHtmlCspText { background:transparent; border:0; color:@ink_soft; font-size:12px; }'
            'QPushButton#workspaceHtmlCspOpen { background:@hover; border:1px solid @border; border-radius:6px;'
            ' color:@ink; padding:3px 10px; font-size:12px; }'
            'QPushButton#workspaceHtmlCspOpen:hover { background:@border; }'
            'QPushButton#workspaceHtmlCspClose { background:transparent; border:0; color:@muted; font-size:14px;'
            ' border-radius:4px; }'
            'QPushButton#workspaceHtmlCspClose:hover { background:@hover; color:@ink; }',
        )

    @staticmethod
    def _is_csp_or_cdn_block(message: str) -> bool:
        lowered = (message or '').lower()
        return (
            'content security policy' in lowered
            or ('refused to load' in lowered and ('script' in lowered or 'style' in lowered or 'http' in lowered))
            or 'refused to connect' in lowered
        )

    def _on_console_message(self, _level, message: str, _source_id: str) -> None:
        if (self._unloaded or self.path is None or self._csp_banner_dismissed
                or not self._is_csp_or_cdn_block(message)):
            return
        self._show_csp_banner()

    def _on_request_blocked(self, _reason: str, _url: str, origin: str) -> None:
        if self._unloaded or self.path is None or self._csp_banner_dismissed:
            return
        req = self._requested
        if req.isValid() and origin:
            origin_url = QUrl(origin)
            if (origin_url.scheme(), origin_url.host(), origin_url.port()) != (
                req.scheme(), req.host(), req.port()
            ):
                return
        self._show_csp_banner()

    def _show_csp_banner(self) -> None:
        if not self.csp_banner.isVisible():
            self.csp_banner.show()
            self.csp_banner.raise_()
            self._sync_view_geometry()

    def _dismiss_csp_banner(self) -> None:
        self._csp_banner_dismissed = True
        csp_banner = getattr(self, 'csp_banner', None)
        if csp_banner is not None and csp_banner.isVisible():
            csp_banner.hide()
            self._sync_view_geometry()

    def _open_in_external_browser(self) -> None:
        if self.path is None or not Path(self.path).is_file():
            return
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(self.path).resolve())))

    def _sync_view_geometry(self):
        target = self.rect()
        if self.csp_banner.isVisible():
            banner_h = max(34, self.csp_banner.sizeHint().height())
            self.csp_banner.setGeometry(0, 0, target.width(), banner_h)
            self.csp_banner.raise_()
            view_rect = QRect(0, banner_h, target.width(), max(0, target.height() - banner_h))
        else:
            view_rect = target
        if self.view is not None and not self._web_resize.holding:
            if self.view.geometry() != view_rect:
                self.view.setGeometry(view_rect)
        if self._loading_cover.isVisible() and self._loading_cover.geometry() != view_rect:
            self._loading_cover.setGeometry(view_rect)
            self._loading_cover.raise_()

    def _show_loading_cover(self):
        self._loading_cover.setGeometry(self.rect())
        self._loading_cover.show()
        self._loading_cover.raise_()
        self._loading_cover_timer.start()

    def _hide_loading_cover(self):
        self._loading_cover_timer.stop()
        if self._loading_cover.isVisible():
            self._loading_cover.hide()

    def _ensure_view(self):
        if self.view is not None:
            return self.view
        try:
            from PySide6.QtWebEngineWidgets import QWebEngineView
        except ImportError:
            self._message('浏览器组件未安装，无法渲染此页面；可切到「代码」查看源码。')
            return None
        view = QWebEngineView(self)
        self.profile = shared_web_profile(loopback_only=False)
        interceptor = getattr(self.profile, '_ssrf_interceptor', None)
        if interceptor is not None and hasattr(interceptor, 'blocked'):
            interceptor.blocked.connect(
                self._on_request_blocked,
                Qt.ConnectionType.QueuedConnection,
            )
        page = _guarded_web_page_cls()(self.profile, view)
        page._console_listener = self._on_console_message
        apply_page_security(page)
        configure_preview_page_settings(page)
        install_svg_title_suppressor(page)
        view.setPage(page)
        view.setZoomFactor(1.0)
        # 必须先撤掉委托的不透明声明并锁定清屏底色，否则父控件铺底或 RHI 重建会漏出桌面。
        release_opaque_backdrop(view, theme.token_color('canvas'))
        page.renderProcessTerminated.connect(self._on_render_process_terminated)
        if hasattr(page, 'featurePermissionRequested'):
            page.featurePermissionRequested.connect(self._on_feature_permission_requested)
        view.loadFinished.connect(self._load_finished)
        view.installEventFilter(self)
        self._zoom = _PinnedWebZoom(view, self)
        self.view = view
        self._sync_view_geometry()
        self.sync_theme()
        self._sync_backdrop()
        return view

    def zoom_factor(self) -> float:
        """Return the active Chromium view zoom factor (1.0 when uninitialized)."""
        if self._zoom is not None:
            return float(self._zoom.target)
        return float(self.view.zoomFactor()) if self.view is not None else 1.0

    def set_zoom_factor(self, factor: float) -> float:
        """Set a clamped zoom factor on the Chromium HTML preview."""
        if self._zoom is not None:
            return self._zoom.set(factor)
        return _set_web_zoom(self.view, factor)

    def zoom_in(self) -> float:
        """Zoom the HTML preview in by one step."""
        if self._zoom is not None:
            return self._zoom.step(_WEB_ZOOM_STEP)
        return _step_web_zoom(self.view, _WEB_ZOOM_STEP)

    def zoom_out(self) -> float:
        """Zoom the HTML preview out by one step."""
        if self._zoom is not None:
            return self._zoom.step(-_WEB_ZOOM_STEP)
        return _step_web_zoom(self.view, -_WEB_ZOOM_STEP)

    def reset_zoom(self) -> float:
        """Reset the HTML preview zoom factor to 100%."""
        if self._zoom is not None:
            return self._zoom.reset()
        return _set_web_zoom(self.view, 1.0)

    def _on_feature_permission_requested(self, security_origin, feature) -> None:
        """Grant Pointer Lock (MouseLock) for local preview origins; deny sensitive device APIs."""
        view = self.view
        if view is not None:
            _handle_preview_feature_permission(view.page(), security_origin, feature)

    def _on_render_process_terminated(self, status, exit_code):
        _LOG.warning(
            "HtmlPreview 渲染进程退出: status=%s exit_code=%s path=%s url=%s",
            status, exit_code, self.path, self._requested.toString(),
        )
        _notify_renderer_crash(status, exit_code)
        self._load_failed = True
        self._render_crash = (status, exit_code)
        if not self._unloaded and self.path is not None and self.isVisible():
            self._message(self._format_render_error())

    def _format_render_error(self) -> str:
        crash = getattr(self, '_render_crash', None)
        if crash is not None:
            _status, code = crash
            return (
                f'无法渲染此页面（渲染进程异常退出，退出码 {code}）：{self.path}\n'
                '可点右上角「⋯ → 代码」查看源码，或重新加载该标签页。'
            )
        return f'无法渲染此页面：{self.path}\n可点右上角「⋯ → 代码」查看源码。'

    def load(self, path, *, force_reload=False):
        """把文件交给 Chromium；同一视图复用，切文件只是换地址。"""
        target_path = Path(path)
        prev_path = self.path
        was_unloaded = self._unloaded
        was_failed = getattr(self, '_load_failed', False)
        self.path = target_path
        self._unloaded = False
        view = self._ensure_view()
        if view is None:
            return False
        if (not force_reload and not was_unloaded and not was_failed and prev_path == target_path
                and self._requested.isValid() and view.url() == self._requested):
            self.hint.hide()
            self._sync_view_geometry()
            view.show()
            _set_page_lifecycle(view, active=True)
            self._sync_backdrop()
            _notify_live_media_changed(self)
            return True
        self._load_failed = False
        self._render_crash = None
        self._csp_banner_dismissed = False
        csp_banner = getattr(self, 'csp_banner', None)
        if csp_banner is not None and csp_banner.isVisible():
            csp_banner.hide()
        if was_unloaded or prev_path != target_path:
            # Shared QWebEngineProfile caches per-origin zoom across local previews;
            # reset to 100% when opening or switching files so prior Ctrl+wheel zooms do not stick.
            if self._zoom is not None:
                self._zoom.reset()
            else:
                view.setZoomFactor(1.0)
        self._requested = self.page_url(self.path, root=getattr(self, 'root', None))
        needs_cover = view.url() != self._requested
        # 静态服务起不来时才走 file://：这类页面不给脚本执行权，避免它读本机
        # 其它文件再拼进 `<img src=https://…>` 外发。策略统一由
        # `page_security_policy` 推导（file:// 无脚本 + 本地子资源放行）。
        apply_page_security_for_url(view.page(), self._requested)
        self.hint.hide()
        self._sync_view_geometry()
        view.show()
        if needs_cover:
            self._show_loading_cover()
        else:
            self._hide_loading_cover()
        _set_page_lifecycle(view, active=True)
        self._sync_backdrop()
        self._navigating = True
        try:
            view.setUrl(self._requested)
        finally:
            self._navigating = False
        if needs_cover and not self.isHidden():
            self._show_loading_cover()
        _notify_live_media_changed(self)
        return True

    def reload(self):
        """强制重新加载当前 HTML 预览（绕过缓存，同目录 CSS/JS 改动立即生效）。"""
        if self.path is None:
            return False
        self._unloaded = False
        self._load_failed = False
        self._render_crash = None
        self._csp_banner_dismissed = False
        csp_banner = getattr(self, 'csp_banner', None)
        if csp_banner is not None and csp_banner.isVisible():
            csp_banner.hide()
        view = self._ensure_view()
        if view is None:
            return False
        self._requested = self.page_url(self.path, root=getattr(self, 'root', None))
        apply_page_security_for_url(view.page(), self._requested)
        self.hint.hide()
        self._sync_view_geometry()
        view.show()
        self._show_loading_cover()
        _set_page_lifecycle(view, active=True)
        self._sync_backdrop()
        self._navigating = True
        try:
            if view.url() == self._requested:
                try:
                    from PySide6.QtWebEngineCore import QWebEnginePage
                    view.page().triggerAction(QWebEnginePage.WebAction.ReloadAndBypassCache)
                except Exception:
                    view.reload()
            else:
                view.setUrl(self._requested)
        finally:
            self._navigating = False
        if not self.isHidden():
            self._show_loading_cover()
        _notify_live_media_changed(self)
        return True

    @staticmethod
    def page_url(path, root=None):
        """页面地址：本机静态服务优先，`file://` 只是退化路线。

        `file://` 页面在 Chromium 里是不透明源，页内 `<script type="module">`
        的外链导入会被直接丢掉——Three.js 这类单文件产物打开后只剩 HUD，画布
        停在默认 300×150、时间码永远 00:00（实测导入的模块资源根本没有发起
        请求）。同一个目录改由本机 HTTP 提供，模块脚本、`fetch`、相对路径资源
        都按正常网页处理，地址也与 agent 用 `start_preview` 探活的那条一致。

        与 `StartPreview` 的 sandbox 校验同口径（2026-11-17 审计 P2-10）：
        传入 root 时入口目录必须在项目根之内，静态服务才把整个目录暴露给
        页面脚本；之外的路径退回 file://（无脚本），不为它起无鉴权服务。
        root 为 None 保持旧行为（直接调用方，无项目上下文）。
        """
        path = Path(path)
        inside = True
        if root is not None:
            try:
                inside = path.resolve().is_relative_to(Path(root).resolve())
            except OSError:
                inside = False
        if inside:
            try:
                from codepulse.tool.static_preview import previews
                return QUrl(previews.start(path)['url'])
            except Exception:
                # 组件缺失、端口被占、探活失败：退回 file://，纯静态页面照旧能看。
                pass
        return QUrl.fromLocalFile(str(path))

    def stop(self, *, freeze: bool = False):
        """离开标签页时停掉页面里的动画循环，别让它在后台继续烧 CPU。"""
        self._web_resize.cancel()
        self._hide_loading_cover()
        if self.view is not None:
            self.view.stop()
            if freeze or not self.isVisible():
                self.view.hide()
                _set_page_lifecycle(self.view, active=False)

    def unload(self):
        """Release active WebGL/DOM GPU buffers and renderer heap when HTML tab closes."""
        self._web_resize.cancel()
        self._hide_loading_cover()
        self._csp_banner_dismissed = False
        csp_banner = getattr(self, 'csp_banner', None)
        if csp_banner is not None and csp_banner.isVisible():
            csp_banner.hide()
        self.path = None
        self._requested = QUrl()
        self._unloaded = True
        if self.view is not None:
            self.view.stop()
            if self.view.url() != QUrl('about:blank'):
                self.view.setUrl(QUrl('about:blank'))
            self.view.hide()
            _set_page_lifecycle(self.view, active=False)
        self._sync_backdrop()
        _notify_live_media_changed(self)

    def shutdown(self):
        """Destroy the preview QWebEngineView/Page before QApplication releases QWebEngineProfile."""
        self.unload()
        view = getattr(self, 'view', None)
        self.view = None
        if hasattr(self, 'profile'):
            self.profile = None
        _dispose_web_view(view)

    def theme_live_surface(self):
        """Chromium 里的动画（Three.js / canvas / requestAnimationFrame）不受主题影响，
        也不该被主题切换的旧帧遮罩盖住——只要视图可见就算活跃画面。"""
        return (not getattr(self, '_unloaded', False)
                and self.view is not None and self.view.isVisible())

    def paintEvent(self, event):
        # 拖拽改宽面板时 Chromium 的合成帧跟不上：视口里还没渲染到的那条区域
        # 是**透明**的，会一路漏到 FileWorkspace 的壁纸玻璃上——亮色的海天壁纸
        # 从页面右侧被"拉"出来一竖条（2026-11-14 录屏）。视图活着时先在自己
        # 的整个矩形上铺一层实心 canvas：正常渲染时它被视口完全盖住、一个
        # 像素都看不见，只有滞后条显出来，颜色与页面底色一致。
        #
        # 这段只在 `release_opaque_backdrop` 撤掉委托的不透明声明之后才会被
        # 调用；否则 Qt 认为视口自己画满，父控件连 paintEvent 都收不到。
        if self.view is not None and self.view.isVisible():
            with QPainter(self) as painter:
                painter.fillRect(event.rect(), theme.token_color('canvas'))
        super().paintEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_view_geometry()
        self.freeze.follow()
        self._web_resize.note_resize(self.width(), self.height())

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_view_geometry()
        if self.view is not None and self.view.isVisible():
            _set_page_lifecycle(self.view, active=True)
        self._sync_backdrop()

    def hideEvent(self, event):
        if getattr(self, '_navigating', False):
            super().hideEvent(event)
            return
        self._web_resize.cancel()
        self._hide_loading_cover()
        super().hideEvent(event)
        if self.view is not None:
            _set_page_lifecycle(self.view, active=False)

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

    def _sync_backdrop(self):
        """视图可见时本控件整块由自己画满，重画链到此为止（理由见 BrowserPages）。"""
        opaque = self.view is not None and self.view.isVisible()
        if self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) != opaque:
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)

    def theme_live_rect(self):
        """只把 Chromium 视口挖出来：上面的「预览」提示和留白属于 chrome，
        必须继续被旧帧盖着，否则切主题时它们会先一步变白。"""
        return self.view

    def sync_theme(self):
        self._style_csp_banner(self.csp_banner)
        if self._loading_cover.isVisible():
            self._loading_cover.update()
        if self.view is not None:
            canvas = theme.token_color('canvas')
            self.view.page().setBackgroundColor(canvas)
            sync_backdrop_color(self.view, canvas)

    def _message(self, text):
        self._hide_loading_cover()
        self.hint.setText(text)
        self.hint.show()
        if self.view is not None:
            self.view.hide()
        # 提示页要保持工作台的壁纸玻璃：撤掉实心底。
        self._sync_backdrop()

    def eventFilter(self, watched, event):
        view = self.view
        if (view is not None
                and (watched is view or watched is view.focusProxy())
                and event.type() == QEvent.Type.Wheel
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            # 预览是成品视图：尺寸只由面板宽度决定，缩放只走 zoom_in / zoom_out /
            # reset_zoom 三个显式入口（菜单与 Ctrl+= / Ctrl+- / Ctrl+0）。
            # Chromium 内建 Ctrl+滚轮是整页缩放：撑满容器的媒体尺寸不变、只有控件
            # 变大，也没有倍率读数与复位入口。真正的滚轮落在 view 的 focusProxy
            # （渲染委托）上，两个都要接住；接不住时由 _PinnedWebZoom 按
            # page.zoomFactorChanged 收回倍率。不要往页面里注入 wheel 监听器：
            # 那会把页面自己的 Ctrl+滚轮手势一并吞掉，页面行为不该由预览框架改写。
            event.accept()
            return True
        return super().eventFilter(watched, event)

    def _load_finished(self, ok):
        if ok:
            self._load_failed = False
            self._render_crash = None
            if (self.view is not None and not getattr(self, '_unloaded', False)
                    and self.view.url().toString() != 'about:blank'):
                # 渲染委托是在加载过程中才建出来的，滚轮事件直接落在它上面。
                proxy = self.view.focusProxy()
                if proxy is not None and proxy is not getattr(self, '_wheel_guest', None):
                    self._wheel_guest = proxy
                    proxy.installEventFilter(self)
                _inject_responsive_fit(self.view.page())
                # 页面提交后 Chromium 可能恢复按来源缓存的倍率：收回显式设定值。
                if self._zoom is not None:
                    self._zoom.sync()
                if self._loading_cover.isVisible():
                    QTimer.singleShot(32, self, self._hide_loading_cover)
            return
        if self.view is None or not self.isVisible():
            self._hide_loading_cover()
            return
        # 被新的 load() 顶掉时 Chromium 也会发一次失败；此时地址已经是新页面、
        # 或者新页面正在加载，都不是"渲染失败"，别弹假的错误。
        if self.view.url() != self._requested or self.view.page().isLoading():
            return
        self._load_failed = True
        self._message(self._format_render_error())
