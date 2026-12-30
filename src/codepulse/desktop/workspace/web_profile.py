"""Shared browser profiles, guarded navigation and prewarmed views."""
import logging
import time

_LOG = logging.getLogger(__name__)


from PySide6.QtCore import QUrl, Signal

from codepulse.desktop.theme import desktop_theme as theme

from codepulse.desktop.workspace.preview_policy import (
    apply_page_security, apply_page_security_for_url, configure_preview_profile,
    install_preview_perf_guard,
)


# 启动期预热的隐藏视图（含 profile）。首次创建 QWebEngineView/Profile 会同步
# 加载 QtWebEngine 资源并拉起浏览器与渲染子进程——主窗口已经显示后再做这件事，
# 毛玻璃窗口会被 DWM 重合成，用户看到整窗闪一下。把初始化挪到启动画面期间，
# 首次打开网址就只剩常规加载。全局引用防止视图被垃圾回收。
_prewarmed = None


_SHARED_WEB_PROFILES = {}
_GUARDED_PAGE_CLS = None


import threading as _threading

_HOST_KIND_CACHE_LOCK = _threading.Lock()
_HOST_KIND_CACHE: dict[tuple[str, int], tuple[str, float]] = {}
_HOST_KIND_CACHE_MAX = 512
_HOST_KIND_TTL_SEC = 30.0
_HOST_KIND_NEG_TTL_SEC = 3.0


def _clear_host_kind_cache() -> None:
    with _HOST_KIND_CACHE_LOCK:
        _HOST_KIND_CACHE.clear()


def _browser_host_kind(hostname: str) -> str:
    """Classify host as ``metadata``, ``local``, or ``public`` with a bounded TTL cache.

    Allows domains resolved to local TUN proxy fake-ip ranges (198.18.0.0/15,
    2001:2::/48) while continuing to block literal fake-ip URLs, metadata,
    link-local, CGNAT, multicast, and mixed private/metadata resolutions.
    Caches lookups briefly per ``socket.getaddrinfo`` identity so Chromium's
    network IO thread does not block on a fresh OS DNS query for every asset.
    """
    import socket
    from codepulse.public_http import classify_browser_host

    key_host = (hostname or "").strip("[]").lower()
    if not key_host:
        return "public"
    cache_key = (key_host, id(socket.getaddrinfo))
    now = time.monotonic()
    with _HOST_KIND_CACHE_LOCK:
        cached = _HOST_KIND_CACHE.get(cache_key)
        if cached is not None and cached[1] > now:
            return cached[0]
    kind = classify_browser_host(
        hostname,
        resolve=True,
        empty_kind="public",
        allow_fake_ip_domain=True,
    )
    ttl = _HOST_KIND_NEG_TTL_SEC if kind == "metadata" else _HOST_KIND_TTL_SEC
    with _HOST_KIND_CACHE_LOCK:
        if len(_HOST_KIND_CACHE) >= _HOST_KIND_CACHE_MAX:
            expired = [k for k, (_v, exp) in _HOST_KIND_CACHE.items() if exp <= now]
            for k in expired:
                _HOST_KIND_CACHE.pop(k, None)
            if len(_HOST_KIND_CACHE) >= _HOST_KIND_CACHE_MAX:
                _HOST_KIND_CACHE.clear()
        _HOST_KIND_CACHE[cache_key] = (kind, now + ttl)
    return kind


def _apply_navigation_security(page, url, is_main_frame) -> None:
    """每次主导航时按导航 URL 现算并施加安全策略（守卫与入口共用）。"""
    if is_main_frame:
        apply_page_security_for_url(page, url)


def _guarded_web_page_cls():
    """Return a QWebEnginePage subclass that syncs JS policy on every main navigation."""
    global _GUARDED_PAGE_CLS
    if _GUARDED_PAGE_CLS is not None:
        return _GUARDED_PAGE_CLS
    from PySide6.QtWebEngineCore import QWebEnginePage

    class _GuardedWebPage(QWebEnginePage):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._host_allowed_local: tuple[str, str, int, str] | None = None
            self._host_allowed_until: float = 0.0
            self._console_listener = None

        def javaScriptConsoleMessage(self, level, message, line_number, source_id):
            super().javaScriptConsoleMessage(level, message, line_number, source_id)
            listener = self._console_listener
            if callable(listener):
                try:
                    listener(level, str(message or ""), str(source_id or ""))
                except Exception:
                    pass

        @staticmethod
        def _nav_key(url) -> tuple[str, str, int, str] | None:
            if url is None or url.isEmpty():
                return None
            scheme = (url.scheme() or "").lower()
            host = (url.host() or "").lower()
            port = url.port(80 if scheme == "http" else 443 if scheme == "https" else -1)
            path = (url.path() or "").rstrip("/")
            return (scheme, host, port, path)

        def allow_host_navigation(self, url) -> None:
            import time
            self._host_allowed_local = self._nav_key(url)
            self._host_allowed_until = time.monotonic() + 5.0 if self._host_allowed_local else 0.0

        def acceptNavigationRequest(self, url, nav_type, is_main_frame):
            import time
            scheme = (url.scheme() or "").lower()
            current = self.url()
            cur_scheme = (current.scheme() or "").lower()
            cur_is_public = cur_scheme in {"http", "https"} and _browser_host_kind(current.host()) == "public"
            if scheme in {"data", "blob", "file"} and cur_is_public:
                return False
            if scheme in {"http", "https"}:
                kind = _browser_host_kind(url.host())
                if kind == "metadata":
                    return False
                if kind == "local":
                    host_allowed = False
                    if is_main_frame:
                        now = time.monotonic()
                        if self._host_allowed_local and now <= self._host_allowed_until:
                            if self._nav_key(url) == self._host_allowed_local:
                                self._host_allowed_local = None
                                self._host_allowed_until = 0.0
                                host_allowed = True
                        elif self._host_allowed_local:
                            self._host_allowed_local = None
                            self._host_allowed_until = 0.0
                        if not host_allowed and nav_type in (
                            QWebEnginePage.NavigationType.NavigationTypeTyped,
                            QWebEnginePage.NavigationType.NavigationTypeBackForward,
                        ):
                            host_allowed = True
                    if not host_allowed and (cur_is_public or cur_scheme in {"data", "blob"}):
                        return False
                elif is_main_frame and self._host_allowed_local:
                    self._host_allowed_local = None
                    self._host_allowed_until = 0.0
            _apply_navigation_security(self, url, is_main_frame)
            return super().acceptNavigationRequest(url, nav_type, is_main_frame)

    _GUARDED_PAGE_CLS = _GuardedWebPage
    return _GUARDED_PAGE_CLS


def _install_ssrf_interceptor(profile):
    """Block cloud metadata requests and public-to-local redirects/subresources."""
    if profile is None:
        return
    try:
        from PySide6.QtWebEngineCore import QWebEngineUrlRequestInfo, QWebEngineUrlRequestInterceptor
    except ImportError:
        return
    if getattr(profile, "_ssrf_interceptor", None) is not None:
        return

    from codepulse.tool.static_preview import (
        DESKTOP_PREVIEW_MODE_HEADER,
        DESKTOP_PREVIEW_TOKEN,
        previews,
    )

    _desktop_preview_header = DESKTOP_PREVIEW_MODE_HEADER.encode("ascii")
    _desktop_preview_token = DESKTOP_PREVIEW_TOKEN.encode("ascii")
    _preview_resource_types = frozenset(
        getattr(QWebEngineUrlRequestInfo.ResourceType, name)
        for name in (
            "ResourceTypeMainFrame",
            "ResourceTypeSubFrame",
            "ResourceTypeNavigationPreloadMainFrame",
            "ResourceTypeNavigationPreloadSubFrame",
            "ResourceTypeWorker",
            "ResourceTypeSharedWorker",
            "ResourceTypeServiceWorker",
        )
        if hasattr(QWebEngineUrlRequestInfo.ResourceType, name)
    )

    class _SsrfInterceptor(QWebEngineUrlRequestInterceptor):
        blocked = Signal(str, str, str)

        def _block(self, info, reason: str, url, origin) -> None:
            url_text = url.toString() if hasattr(url, "toString") else str(url)
            origin_text = origin.toString() if hasattr(origin, "toString") else str(origin or "")
            _LOG.warning(
                "内置浏览器已拦截请求: reason=%s url=%s origin=%s",
                reason, url_text, origin_text,
            )
            info.block(True)
            try:
                self.blocked.emit(reason, url_text, origin_text)
            except RuntimeError:
                pass

        def interceptRequest(self, info):
            url = info.requestUrl()
            origin = info.firstPartyUrl()
            scheme = (url.scheme() or "").lower()
            if scheme not in {"http", "https", "ws", "wss"}:
                return
            kind = _browser_host_kind(url.host())
            if kind == "metadata":
                self._block(info, "metadata_or_unresolvable", url, origin)
                return
            if kind == "local":
                origin_scheme = (origin.scheme() or "").lower()
                if (origin_scheme in {"http", "https"} and _browser_host_kind(origin.host()) == "public") or origin_scheme in {"data", "blob"}:
                    self._block(info, "public_to_local", url, origin)
                    return
                headers = info.httpHeaders() if hasattr(info, "httpHeaders") else {}
                for header_key in (b"Referer", b"referer", b"Origin", b"origin"):
                    raw_val = bytes(headers.get(header_key) or b"").decode("latin-1", "ignore")
                    if raw_val:
                        from urllib.parse import urlsplit
                        parsed = urlsplit(raw_val)
                        if (parsed.scheme or "").lower() in {"http", "https"} and _browser_host_kind(parsed.hostname or "") == "public":
                            self._block(info, "public_header_to_local", url, origin)
                            return
                if (scheme == "http"
                        and (url.host() or "").lower() in {"127.0.0.1", "localhost"}
                        and url.port() > 0
                        and previews.has_port(url.port())
                        and hasattr(info, "setHttpHeader")
                        and (not hasattr(info, "resourceType")
                             or info.resourceType() in _preview_resource_types)):
                    info.setHttpHeader(_desktop_preview_header, _desktop_preview_token)

    interceptor = _SsrfInterceptor(profile)
    profile.setUrlRequestInterceptor(interceptor)
    profile._ssrf_interceptor = interceptor


def _clear_shared_web_profiles():
    discard_prewarmed_view()
    _SHARED_WEB_PROFILES.clear()


def shared_web_profile(*, loopback_only: bool = False):
    """Reuse one off-the-record QWebEngineProfile per security tier across preview/browser views."""
    from PySide6.QtWebEngineCore import QWebEngineProfile
    from PySide6.QtWidgets import QApplication
    from shiboken6 import isValid

    profile = _SHARED_WEB_PROFILES.get(loopback_only)
    if profile is not None and isValid(profile):
        return profile
    app = QApplication.instance()
    profile = QWebEngineProfile(app) if app is not None else QWebEngineProfile()
    if app is not None and not getattr(shared_web_profile, "_quit_hooked", False):
        app.aboutToQuit.connect(_clear_shared_web_profiles)
        shared_web_profile._quit_hooked = True
    configure_preview_profile(profile)
    install_preview_perf_guard(profile, loopback_only=loopback_only)
    _install_ssrf_interceptor(profile)
    _SHARED_WEB_PROFILES[loopback_only] = profile
    return profile


def prewarm_web_engine():
    """预建 Chromium 视图；动画启动在交棒后调用，极简启动卡期间同步调用。

    建一个隐藏视图加载 about:blank 即可触发子进程创建；信号连接留给
    `_ensure_view` 收养时再做，预热阶段不依赖任何工作区状态。组件未安装时
    静默跳过。
    """
    global _prewarmed
    if _prewarmed is not None:
        return
    try:
        from PySide6.QtWebEngineWidgets import QWebEngineView
    except ImportError:
        return
    view = QWebEngineView()
    profile = shared_web_profile(loopback_only=True)
    page = _guarded_web_page_cls()(profile, view)
    apply_page_security(page)
    view.setPage(page)
    view.page().setBackgroundColor(theme.token_color('canvas'))
    view.load(QUrl('about:blank'))
    view._owned_profile = profile
    _prewarmed = view


def take_prewarmed_view():
    global _prewarmed
    view, _prewarmed = _prewarmed, None
    return view


def _dispose_web_view(view, *, profile=None, download_slot=None):
    """Synchronously destroy a QWebEngineView (and its child QWebEnginePage) before QWebEngineProfile teardown."""
    from shiboken6 import delete, isValid

    if profile is not None and download_slot is not None and isValid(profile):
        try:
            profile.downloadRequested.disconnect(download_slot)
        except (RuntimeError, TypeError):
            pass
    if view is None or not isValid(view):
        return
    try:
        view.stop()
    except RuntimeError:
        pass
    try:
        view.hide()
    except RuntimeError:
        pass
    try:
        page = view.page()
    except RuntimeError:
        page = None
    if page is not None and isValid(page):
        try:
            page.setWebChannel(None)
        except (RuntimeError, AttributeError):
            pass
    try:
        delete(view)
    except RuntimeError:
        try:
            view.deleteLater()
        except RuntimeError:
            pass


def discard_prewarmed_view():
    """浏览器从未用过就关窗时，把预热视图同步删掉，让页面先于 QWebEngineProfile 释放。"""
    global _prewarmed
    if _prewarmed is not None:
        view, _prewarmed = _prewarmed, None
        if hasattr(view, '_owned_profile'):
            del view._owned_profile
        _dispose_web_view(view)


def has_prewarmed_view() -> bool:
    return _prewarmed is not None
