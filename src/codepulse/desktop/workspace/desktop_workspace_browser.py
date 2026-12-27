"""Lazy embedded browser, with navigation and a quiet new-page surface."""
import json
import logging
from pathlib import Path
import re

_LOG = logging.getLogger(__name__)

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QImage, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_icon_spin import spinner_for
from codepulse.desktop.theme.desktop_menu import rounded_menu
from codepulse.desktop.theme.desktop_typography import set_ui_height

PREVIEW_HTTP_CACHE_MAX_BYTES = 128 * 1024 * 1024
PREVIEW_PERF_GUARD_NAME = "codepulse_preview_perf_guard"
PREVIEW_SVG_TITLE_SUPPRESSOR_NAME = "codepulse_preview_svg_title_suppressor"
PREVIEW_MAX_WEBGL_PIXELS = 850_000

# 启动期预热的隐藏视图（含 profile）。首次创建 QWebEngineView/Profile 会同步
# 加载 QtWebEngine 资源并拉起浏览器与渲染子进程——主窗口已经显示后再做这件事，
# 毛玻璃窗口会被 DWM 重合成，用户看到整窗闪一下。把初始化挪到启动画面期间，
# 首次打开网址就只剩常规加载。全局引用防止视图被垃圾回收。
_prewarmed = None


def _web_attribute(settings_cls, name):
    """取 WebAttribute 枚举成员；Qt6 换过命名空间（类上 / 内嵌 WebAttribute）。"""
    enum = getattr(settings_cls, "WebAttribute", settings_cls)
    return getattr(enum, name, None)


def javascript_allowed_for(url) -> bool:
    """`file://` 页面不给脚本执行权；http 预览照常。

    抽成独立函数是为了让"哪类页面禁脚本"这件事能被直接断言，而不是埋在
    `load()` 的分支里。
    """
    try:
        return not url.isLocalFile()
    except AttributeError:
        return True


def page_security_policy(url) -> dict:
    """内嵌页面安全策略的唯一推导点：由 URL 推导 (javascript, local_files)。

    2026-12-10 之前的教训：策略散落在各加载入口（open_location / HtmlPreview
    open / reload / back / forward / 导航守卫）各自手写，`_GuardedWebPage.
    acceptNavigationRequest` 在每次主导航时又会用旧口径覆盖一遍，入口改对了
    也会被守卫改回去——本地页面图片/视频因此时好时坏。

    现在只有这一个函数决定"哪类页面拿到什么权限"，所有施加策略的调用点
    （含导航守卫、历史前进后退）一律经由 `apply_page_security_for_url` 从
    当前导航 URL 现算，谁也不能再各写一套：

    * `file://` —— 脚本关闭、本地子资源放行。外发链路的必要环节是脚本把
      本地内容拼进请求，脚本关掉后链路已断；此时放开 `LocalContentCanAccess
      FileUrls` 让静态 `<img>`/`<video>` 的相对路径图片和视频正常显示，
      否则本地页面只剩 HTML/CSS 空壳。远程子资源仍然关闭。
    * 其余（http/https 预览）—— 脚本开启、本地子资源关闭。页面资源由
      本机静态服务按正常网页提供，不需要也不应该访问 `file://`。
    """
    try:
        local = url.isLocalFile()
    except AttributeError:
        local = False
    if local:
        return {"javascript": False, "local_files": True}
    return {"javascript": True, "local_files": False}


def apply_page_security_for_url(page, url) -> None:
    """按当前导航 URL 施加安全策略——所有加载入口的统一入口。"""
    apply_page_security(page, **page_security_policy(url))


def apply_page_security(page, *, javascript=True, local_files=False):
    """收紧内嵌页面的本地内容权限（参数由 `page_security_policy` 推导）。

    QtWebEngine 的默认值是 `LocalContentCanAccessFileUrls=true`，也就是
    `file://` 页面可以用 XHR/fetch 读同一台机器上的其它本地文件；而
    `<img src="https://attacker/?d=…">` 这类子资源请求不受该开关限制，于是
    "读本地文件 → 拼进图片 URL"就是一条完整的外发路径。预览的 HTML 可能来自
    模型生成、也可能来自项目里下载的不可信文件，因此远程访问与开窗一律关掉：

    * `LocalContentCanAccessRemoteUrls=False` —— 本地页面不得跨到远程源
    * `JavascriptCanOpenWindows=False` —— 页面不能自开新窗口（`newWindowRequested`
      另有处理，这里是第二道）
    * `LocalContentCanAccessFileUrls` / `JavascriptEnabled` —— 按
      `page_security_policy` 的推导结果设置，不要在调用点手写。
    """
    try:
        from PySide6.QtWebEngineCore import QWebEngineSettings
    except ImportError:
        return
    settings = page.settings()
    for name, enabled in (
        ("LocalContentCanAccessFileUrls", bool(local_files)),
        ("LocalContentCanAccessRemoteUrls", False),
        ("JavascriptCanOpenWindows", False),
        ("JavascriptEnabled", bool(javascript)),
    ):
        attribute = _web_attribute(QWebEngineSettings, name)
        if attribute is not None:
            settings.setAttribute(attribute, enabled)


def configure_preview_page_settings(page):
    """Trim heavyweight browser features that embedded previews do not need."""
    if page is None:
        return
    try:
        from PySide6.QtWebEngineCore import QWebEngineSettings
    except ImportError:
        return
    settings = page.settings()
    for name in ("PluginsEnabled", "ScreenCaptureEnabled", "DnsPrefetchEnabled"):
        attribute = _web_attribute(QWebEngineSettings, name)
        if attribute is not None:
            settings.setAttribute(attribute, False)


def configure_preview_profile(profile):
    """Cap in-memory HTTP cache and avoid persisting preview session cookies."""
    if profile is None:
        return
    if hasattr(profile, "setHttpCacheMaximumSize"):
        profile.setHttpCacheMaximumSize(PREVIEW_HTTP_CACHE_MAX_BYTES)
    try:
        from PySide6.QtWebEngineCore import QWebEngineProfile
        policy = getattr(QWebEngineProfile, "PersistentCookiesPolicy", None)
        no_persist = getattr(policy, "NoPersistentCookies", None) if policy is not None else None
        if no_persist is not None and hasattr(profile, "setPersistentCookiesPolicy"):
            profile.setPersistentCookiesPolicy(no_persist)
    except ImportError:
        pass


def build_preview_perf_guard_source(*, max_pixels: int = PREVIEW_MAX_WEBGL_PIXELS,
                                    dpr_cap: float = 1.0,
                                    loopback_only: bool = False) -> str:
    """Build MainWorld script capping WebGL DPR/pixel budget & pausing hidden rAF loops.

    * `window.devicePixelRatio` is always kept >= 1.0 so Three.js `OrbitControls`
      `(window.devicePixelRatio | 0)` never truncates to 0 and divides by zero.
    * Native HTML/CSS text and UI HUDs keep full Chromium compositor HiDPI crispness
      while heavy WebGL canvases scale down within GPU fill-rate budget.
    """
    max_px = max(250_000, int(max_pixels))
    safe_dpr_cap = max(1.0, float(dpr_cap))
    scope_guard = (
        "const h = (location && location.hostname) || ''; "
        "if (h !== '127.0.0.1' && h !== 'localhost' && h !== '::1') return;"
        if loopback_only else
        "const p = (location && location.protocol) || ''; "
        "const h = (location && location.hostname) || ''; "
        "if (p !== 'file:' && h !== '127.0.0.1' && h !== 'localhost' && h !== '::1') return;"
    )
    return f"""
(() => {{
    if (window.__codepulsePerfGuard) return;
    {scope_guard}
    const MAX_PIXELS = {max_px};
    const DPR_CAP = {safe_dpr_cap:.3f};
    const MIN_SCALE = 0.72;
    const TARGET_FRAME_MS = 24.0;
    const SLOW_FRAME_MS = 28.0;
    const FAST_FRAME_MS = 14.5;

    const nativeDesc = Object.getOwnPropertyDescriptor(window, 'devicePixelRatio')
        || (window.Window && Object.getOwnPropertyDescriptor(window.Window.prototype, 'devicePixelRatio'));
    const getNativeDpr = nativeDesc && nativeDesc.get
        ? () => Math.max(1, Number(nativeDesc.get.call(window)) || 1)
        : () => 1;
    Object.defineProperty(window, 'devicePixelRatio', {{
        configurable: true,
        get() {{
            const nativeDpr = getNativeDpr();
            return Math.max(1, Math.min(nativeDpr, DPR_CAP));
        }},
    }});

    const origGetContext = HTMLCanvasElement.prototype.getContext;
    if (typeof origGetContext === 'function') {{
        HTMLCanvasElement.prototype.getContext = function(type, attrs) {{
            if (type === 'webgl' || type === 'webgl2' || type === 'experimental-webgl') {{
                const nextAttrs = attrs && typeof attrs === 'object'
                    ? (attrs.powerPreference ? attrs : Object.assign({{}}, attrs, {{ powerPreference: 'high-performance' }}))
                    : {{ powerPreference: 'high-performance' }};
                return origGetContext.call(this, type, nextAttrs);
            }}
            return origGetContext.call(this, type, attrs);
        }};
    }}

    let hostPaused = false;
    let rafLast = 0;
    let warmupFrames = 0;
    let emaMs = 16.7;
    let slowStreak = 0;
    let fastStreak = 0;
    let lastAdjustAt = 0;
    let currentScale = 1.0;
    let applyingResize = false;
    const deferredRaf = [];
    const origRaf = window.requestAnimationFrame ? window.requestAnimationFrame.bind(window) : null;
    const origCaf = window.cancelAnimationFrame ? window.cancelAnimationFrame.bind(window) : null;
    let nextVirtualId = 1;
    const virtualMap = new Map();

    function viewportArea() {{
        return Math.max(1, (window.innerWidth || 1) * (window.innerHeight || 1));
    }}

    function budgetScaleForArea(area) {{
        if (area <= MAX_PIXELS) return 1.0;
        const ratio = Math.sqrt(MAX_PIXELS / area);
        return Math.max(MIN_SCALE, Math.min(1.0, Math.round(ratio * 20) / 20));
    }}

    function applyRenderScale(nextScale) {{
        const clamped = Math.max(MIN_SCALE, Math.min(1.0, nextScale));
        if (Math.abs(clamped - currentScale) < 0.03) return;
        currentScale = clamped;
        window.__codepulseRenderScale = clamped;
        const cp = window.__cp;
        const w = Math.max(1, window.innerWidth || 1);
        const h = Math.max(1, window.innerHeight || 1);
        if (cp && cp.renderer && typeof cp.renderer.setPixelRatio === 'function') {{
            try {{
                cp.renderer.setPixelRatio(clamped);
                if (typeof cp.renderer.setSize === 'function') cp.renderer.setSize(w, h, false);
                if (cp.composer) {{
                    if (typeof cp.composer.setPixelRatio === 'function') cp.composer.setPixelRatio(clamped);
                    if (typeof cp.composer.setSize === 'function') cp.composer.setSize(w, h);
                }}
                if (cp.bloom && typeof cp.bloom.setSize === 'function') cp.bloom.setSize(w, h);
            }} catch (_err) {{}}
        }}
        try {{
            window.dispatchEvent(new CustomEvent('codepulse:perfscale', {{
                detail: {{ scale: clamped, dpr: window.devicePixelRatio, emaMs: Math.round(emaMs * 10) / 10, area: w * h }}
            }}));
        }} catch (_err) {{}}
        if (!applyingResize) {{
            applyingResize = true;
            try {{
                window.dispatchEvent(new Event('resize'));
            }} finally {{
                applyingResize = false;
            }}
        }}
    }}

    function evaluateFrameBudget(now, dt) {{
        if (!(dt > 0 && dt < 250)) return;
        warmupFrames += 1;
        if (warmupFrames <= 15) return;
        emaMs = emaMs * 0.85 + dt * 0.15;
        const area = viewportArea();
        const areaTarget = budgetScaleForArea(area);
        if (emaMs > SLOW_FRAME_MS) {{
            slowStreak += 1;
            fastStreak = 0;
        }} else if (emaMs < FAST_FRAME_MS) {{
            fastStreak += 1;
            slowStreak = 0;
        }} else {{
            slowStreak = Math.max(0, slowStreak - 1);
            fastStreak = 0;
        }}
        if (now - lastAdjustAt < 3000) return;
        if (slowStreak >= 36 || (area > MAX_PIXELS && emaMs > TARGET_FRAME_MS && currentScale > areaTarget)) {{
            const stepped = Math.max(MIN_SCALE, Math.min(areaTarget, currentScale - 0.12));
            if (stepped < currentScale - 0.03) {{
                lastAdjustAt = now;
                slowStreak = 0;
                applyRenderScale(stepped);
            }}
        }} else if (fastStreak >= 90 && currentScale < areaTarget) {{
            const recovered = Math.min(areaTarget, currentScale + 0.10);
            if (recovered > currentScale + 0.03) {{
                lastAdjustAt = now;
                fastStreak = 0;
                applyRenderScale(recovered);
            }}
        }}
    }}

    function flushDeferredRaf() {{
        if (!origRaf || hostPaused || document.hidden || deferredRaf.length === 0) return;
        const batch = deferredRaf.splice(0, deferredRaf.length);
        for (const entry of batch) {{
            if (!virtualMap.has(entry.vid)) continue;
            const realId = origRaf((ts) => {{
                virtualMap.delete(entry.vid);
                onAnimationFrame(entry.cb, ts);
            }});
            virtualMap.set(entry.vid, realId);
        }}
    }}

    function onAnimationFrame(cb, ts) {{
        if (hostPaused || document.hidden) {{
            const vid = nextVirtualId++;
            virtualMap.set(vid, 0);
            deferredRaf.push({{ vid, cb }});
            return;
        }}
        const now = typeof ts === 'number' ? ts : performance.now();
        if (rafLast > 0) {{
            evaluateFrameBudget(now, now - rafLast);
        }}
        rafLast = now;
        cb(ts);
    }}

    if (origRaf) {{
        window.requestAnimationFrame = function(cb) {{
            if (typeof cb !== 'function') return origRaf(cb);
            if (hostPaused || document.hidden) {{
                const vid = nextVirtualId++;
                virtualMap.set(vid, 0);
                deferredRaf.push({{ vid, cb }});
                return -vid;
            }}
            return origRaf((ts) => onAnimationFrame(cb, ts));
        }};
        if (origCaf) {{
            window.cancelAnimationFrame = function(id) {{
                if (typeof id === 'number' && id < 0) {{
                    const vid = -id;
                    const realId = virtualMap.get(vid);
                    virtualMap.delete(vid);
                    if (realId) origCaf(realId);
                    return;
                }}
                return origCaf(id);
            }};
        }}
    }}

    window.addEventListener('resize', () => {{
        if (applyingResize) return;
        const area = viewportArea();
        const cap = budgetScaleForArea(area);
        if (area <= MAX_PIXELS && currentScale < 1.0) {{
            lastAdjustAt = performance.now();
            applyRenderScale(1.0);
        }} else if (area > MAX_PIXELS * 1.15 && currentScale > cap && emaMs > SLOW_FRAME_MS) {{
            lastAdjustAt = performance.now();
            applyRenderScale(cap);
        }}
    }}, {{ passive: true }});

    document.addEventListener('visibilitychange', () => {{
        if (!document.hidden && !hostPaused) {{
            rafLast = 0;
            flushDeferredRaf();
        }}
    }});

    window.__codepulseSetHostPaused = function(paused) {{
        hostPaused = Boolean(paused);
        if (!hostPaused && !document.hidden) {{
            rafLast = 0;
            flushDeferredRaf();
        }}
    }};

    window.__codepulseRenderScale = 1.0;
    window.__codepulsePerfGuard = {{
        get nativeDpr() {{ return getNativeDpr(); }},
        get dprCap() {{ return DPR_CAP; }},
        get scale() {{ return currentScale; }},
        get emaMs() {{ return emaMs; }},
        get paused() {{ return hostPaused || document.hidden; }},
        budgetScaleForArea,
        setScale: applyRenderScale,
    }};
}})();
"""


def install_preview_perf_guard(profile, *, max_pixels: int = PREVIEW_MAX_WEBGL_PIXELS,
                               dpr_cap: float = 1.0, loopback_only: bool = False):
    """Install the preview performance & pixel-budget guard onto `profile` idempotently."""
    if profile is None:
        return False
    try:
        from PySide6.QtWebEngineCore import QWebEngineScript
    except ImportError:
        return False
    scripts = profile.scripts()
    for existing in scripts.find(PREVIEW_PERF_GUARD_NAME):
        scripts.remove(existing)
    script = QWebEngineScript()
    script.setName(PREVIEW_PERF_GUARD_NAME)
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    script.setRunsOnSubFrames(True)
    script.setSourceCode(build_preview_perf_guard_source(
        max_pixels=max_pixels,
        dpr_cap=dpr_cap,
        loopback_only=loopback_only,
    ))
    scripts.insert(script)
    return True


SVG_TITLE_SUPPRESSOR_SOURCE = """
(() => {
    if (window.__codepulseSvgTitleClean) return;
    window.__codepulseSvgTitleClean = true;
    const stripTitle = (t) => {
        const host = t.closest ? t.closest('svg') : null;
        if (host && !host.hasAttribute('aria-label')
            && !host.getAttribute('aria-labelledby')) {
            const label = (t.textContent || '').trim();
            if (label) host.setAttribute('aria-label', label);
        }
        t.remove();
    };
    const clean = (root) => {
        if (!root) return;
        if (root.matches) {
            if (root.matches('svg title') || (root.matches('title') && root.closest && root.closest('svg'))) {
                stripTitle(root);
                return;
            }
            if (root.matches('svg') && root.querySelectorAll) {
                for (const t of root.querySelectorAll('title')) {
                    stripTitle(t);
                }
                return;
            }
        }
        if (root.querySelectorAll) {
            for (const t of root.querySelectorAll('svg title')) {
                stripTitle(t);
            }
        }
    };
    clean(document);
    // 页面脚本运行后才生成的 SVG（D3、模板渲染）同样要清；DocumentCreation
    // 时机挂观察器即可全覆盖。
    new MutationObserver((mutations) => {
        for (const m of mutations) {
            for (const n of m.addedNodes) {
                if (n.nodeType === 1) clean(n);
            }
        }
    }).observe(document.documentElement, {childList: true, subtree: true});
})();
"""


def install_svg_title_suppressor(page):
    """把「SVG <title> 不再弹原生提示」的脚本装到**预览页**上（幂等）。

    背景：模型生成的 SVG 场景常把整幅画的说明写成 `<svg>` 的 `<title>` 子元素。
    浏览器标准行为是把它当原生气泡展示——SVG 铺满整页时鼠标放到哪里都会弹出，
    且要停几秒才消失。根源在生成内容，预览层兜底保证已生成的旧产物也正常。

    做法不是单纯删掉：转成宿主 `<svg>` 的 `aria-label`（缺省时），屏幕阅读器
    仍能读到这幅画的描述，只是不再触发鼠标悬浮提示。

    装在 `page.scripts()` 而不是 profile 上：这个预览视图专用一份页面，别波及
    「浏览器」标签页里的外部网站——那里 SVG `<title>` 是合法行为。
    注意 `file://` 回退路线禁用脚本，注入不生效；那条路线只在静态服务起不来
    时出现，属退化体验。
    """
    if page is None:
        return False
    try:
        from PySide6.QtWebEngineCore import QWebEngineScript
    except ImportError:
        return False
    scripts = page.scripts()
    for existing in scripts.find(PREVIEW_SVG_TITLE_SUPPRESSOR_NAME):
        scripts.remove(existing)
    script = QWebEngineScript()
    script.setName(PREVIEW_SVG_TITLE_SUPPRESSOR_NAME)
    # DocumentReady（DOMContentLoaded）而不是 DocumentCreation：后者在 HTML 还没
    # 解析时就执行，querySelectorAll 抓不到任何元素、documentElement 也是 null。
    # 静态 SVG 在这一时机清掉；运行期才生成的 SVG 由 MutationObserver 兜住。
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentReady)
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    script.setRunsOnSubFrames(True)
    script.setSourceCode(SVG_TITLE_SUPPRESSOR_SOURCE)
    scripts.insert(script)
    return True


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


import time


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


class LiveResizeFrame(QWidget):
    """拖动改宽的那几帧里，盖在 Chromium 上的一张"最后画面"。

    为什么需要：`QWebEngineView` 的画面由渲染进程合成，控件几何改了之后要
    等它自己再出一帧（真机几十到上百毫秒）。这段空窗里控件区域是空的——
    父控件铺的底会显出来，看上去就是"面板填不满、露出一块空白"。而 60Hz
    的指针每 16ms 就要一次新尺寸，Chromium 的合成永远追不上，逐帧真改宽
    必然踩到这个空窗。

    这里改成"一次抓图 + 每帧贴图"：拖动开始时抓一张屏幕像素，之后每帧只做
    一次位图绘制。面板宽度、标签栏、代码页仍然逐帧真排——被冻住的只有
    Chromium 那一块画面，几何停稳或松手就换回真实渲染。

    **贴图不缩放**。早先的版本是 `drawPixmap(self.rect(), pixmap)`，把那张
    截图线性拉伸到新宽度；结果同一张画面同时"变大 + 变糊"，右侧栏里的网页
    看上去就是在变形（2026-11-18 反馈）。现在按原尺寸贴在左上角：面板变宽
    时右边补一条 canvas，变窄时右边被裁掉——内容可能"被盖住"，但永远不会
    被拉扁拉长，和真浏览器在改宽时的表现一致。
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName('workspaceLiveFrame')
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        # 自己画满整块：这层存在的意义就是"下面不许透出任何东西"。
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._pixmap = QPixmap()
        self.hide()

    def set_frame(self, pixmap):
        self._pixmap = pixmap
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(event.rect(), theme.token_color('canvas'))
            if not self._pixmap.isNull():
                # 只对齐左上角、不缩放：`_pixmap` 带着抓图那一刻的 dpr，
                # `drawPixmap(QPoint, …)` 画出来就是它原本的逻辑尺寸。
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                painter.drawPixmap(QPoint(0, 0), self._pixmap)


def _opaque_snapshot_from_image(image: QImage, logical_width: int) -> QPixmap:
    """Ensure captured web frame never carries alpha=0 holes over a translucent window."""
    if image.isNull() or image.width() <= 0 or image.height() <= 0:
        return QPixmap()
    dpr = image.width() / max(1, logical_width)
    if image.hasAlphaChannel():
        w, h = image.width(), image.height()
        samples = (
            (0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1),
            (w // 2, h // 2), (max(0, w - 4), h // 2),
        )
        if any(image.pixelColor(sx, sy).alpha() < 255 for sx, sy in samples):
            backing = QImage(image.size(), QImage.Format.Format_ARGB32_Premultiplied)
            backing.fill(theme.token_color('canvas'))
            with QPainter(backing) as painter:
                painter.drawImage(0, 0, image)
            image = backing
    shot = QPixmap.fromImage(image)
    shot.setDevicePixelRatio(dpr)
    return shot


def screen_snapshot(widget):
    """抓一块网页渲染画面：优先直接从 QQuickWidget RHI 帧缓冲读取，失败再退回屏幕抓取。

    相比 `QScreen.grabWindow(0, ...)`，直接抓 `QQuickWidget.grabFramebuffer()` 既不受窗口
    部分移出屏幕、浮层遮挡或系统截屏权限限制，又能把未写满区叠回实心 `canvas` 底色，
    耗时也从 ~5ms 降到 <1ms。普通非 WebEngine 测试控件仍走 `grabWindow` 回退路径。
    """
    if widget is None or widget.width() <= 0 or widget.height() <= 0:
        return None
    qqw = _quick_widget(widget)
    if qqw is not None and qqw.width() > 0 and qqw.height() > 0:
        try:
            fb = qqw.grabFramebuffer()
        except RuntimeError:
            fb = QImage()
        if not fb.isNull() and fb.width() > 0 and fb.height() > 0:
            center_alpha = fb.pixelColor(fb.width() // 2, fb.height() // 2).alpha()
            if center_alpha > 0:
                shot = _opaque_snapshot_from_image(fb, widget.width())
                if not shot.isNull():
                    return shot
    screen = widget.screen()
    if screen is None:
        return None
    origin = widget.mapToGlobal(QPoint(0, 0))
    area = QRect(origin, widget.size())
    # 只有整块都在屏幕里才抓：缺出去的部分 grabWindow 会给黑块，糊上去比不糊更糟。
    if not screen.geometry().contains(area):
        return None
    # 0 号窗口的抓取吃**屏幕内**坐标（Windows / X11），多显示器下要减掉屏幕原点。
    local = area.translated(-screen.geometry().topLeft())
    shot = screen.grabWindow(0, local.x(), local.y(), local.width(), local.height())
    if shot.isNull() or shot.width() <= 0 or shot.height() <= 0:
        return None
    # 按实际倍数标好 dpr：150% 缩放屏上抓回来的是物理像素，不标就会被二次插值糊掉。
    shot.setDevicePixelRatio(shot.width() / widget.width())
    return shot


class ChromiumFreeze(QObject):
    """挂在持有 `QWebEngineView` 的容器上：只盖住拖动开头那一小段空窗。

    拖动一开始 Chromium 还没出过新尺寸的帧，那 1~2 帧里既没页面也没底；这张
    替身就是补这一段。之后**必须**尽快交还给真渲染：页面要跟着宽度重排，钉在
    起点的那张旧图会被裁掉一半，看起来就是"页面不跟手"（2026-11-18 录屏，与
    WorkBuddy 同一个页面对比）。所以两个出口都很短：几何停稳 `SETTLE_MS`，
    或者连续拖动时 `HAND_BACK_MS` 兜底，松手照旧立即 `end()`。
    """

    # 指针停多久之后把真实渲染换回来。Chromium 出帧是几十到上百毫秒，这里
    # 留一点余量，又短到"停下来看一眼"时感觉不到延迟。
    SETTLE_MS = 90
    # 一次拖动里冻结时长的硬上限。**必须短**：连续拖动时指针一直在动、
    # 停稳判断永远不会触发，冻久了就是"页面被钉在起点、被裁掉一半"——比
    # 拖动中右边补一条底色难看得多（2026-11-18 录屏对比 WorkBuddy）。
    # 现在的语义是"只盖住拖动开头那一两帧的空窗"，之后交给 Chromium 自己追。
    HAND_BACK_MS = 150

    def __init__(self, owner, view):
        """`view` 是取视图的回调——页面可能还没开始加载，视图也是懒建的。"""
        super().__init__(owner)
        self._owner = owner
        self._view = view
        self._frame = None
        # 只有真的冻过才还原：提示页（视图本来就藏着）不能被"还原"成弹出来。
        self._active = False
        self._pinned = False
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.timeout.connect(self._hand_back)
        self._cap = QTimer(self)
        self._cap.setSingleShot(True)
        self._cap.timeout.connect(self._hand_back)

    @property
    def frame(self):
        return self._frame

    def begin(self, *, pinned: bool = False):
        view = self._view()
        if view is None or not view.isVisible():
            return False
        pixmap = screen_snapshot(view)
        if pixmap is None:
            return False
        frame = self._frame
        if frame is None:
            frame = self._frame = LiveResizeFrame(self._owner)
        frame.set_frame(pixmap)
        frame.setGeometry(self._owner.rect())
        frame.show()
        # 只把替身**盖在**上面，不藏视图：`hide()` 会让 Chromium 停掉这个控件
        # 的合成（后台节流），放回来时要等渲染进程恢复出图——真机上就是松手后
        # 页面还停在旧样子、也不重排（2026-11-18 录屏：右栏网页像被放大裁掉）。
        # 视图一直可见，它就会照常按新宽度重排，替身一撤就是对的。
        frame.raise_()
        self._active = True
        self._pinned = bool(pinned)
        self._owner.installEventFilter(self)
        if self._pinned:
            self._settle.stop()
            self._cap.stop()
        else:
            self._settle.start(self.SETTLE_MS)
            self._cap.start(self.HAND_BACK_MS)
        return True

    def refresh_snapshot(self):
        view = self._view()
        frame = self._frame
        if view is None or frame is None or not self._active:
            return False
        pixmap = screen_snapshot(view)
        if pixmap is None:
            return False
        frame.set_frame(pixmap)
        frame.setGeometry(self._owner.rect())
        frame.raise_()
        return True

    def _hand_back(self):
        """把真实渲染露出来。拖动还在继续也只是"不再盖"，不重新抓图。"""
        if not self._pinned:
            self.end()

    def end(self):
        if not self._active:
            return
        self._active = False
        self._pinned = False
        self._settle.stop()
        self._cap.stop()
        self._owner.removeEventFilter(self)
        self._hide_frame()

    def _hide_frame(self):
        frame = self._frame
        if frame is not None and frame.isVisible():
            frame.hide()

    def eventFilter(self, watched, event):
        if watched is not self._owner:
            return False
        kind = event.type()
        if kind == QEvent.Type.Resize:
            self.follow()
        elif kind == QEvent.Type.Hide:
            # 面板被收起/切走：别把视图留在隐藏态，下一次显示会是一块空白。
            # 在 eventFilter 里拆过滤器不安全，推到事件循环下一轮。
            QTimer.singleShot(0, self, self.end)
        return False

    def follow(self):
        """容器尺寸变了：替身跟着铺满，别在边上留一条没盖住的。"""
        frame = self._frame
        if frame is not None and frame.isVisible():
            frame.setGeometry(self._owner.rect())
        if self._active and not self._pinned:
            # 每帧重排都重新计时：只有真的停下来才交接给 Chromium。
            self._settle.start(self.SETTLE_MS)


class _DeferredWebResize(QObject):
    """Coordinates live splitter drag and expand transitions for QWebEngineView hosts.

    Resizing `QQuickWidget` / Three.js WebGL render targets on every 16ms drag frame stalls
    the UI thread (30-160ms/frame) and leaves newly grown RHI texture strips zero-filled with
    alpha=0, leaking the desktop through translucent windows. Holding view geometry behind an
    opaque `LiveResizeFrame` during active drags and waiting for an opaque Quick framebuffer
    before revealing after a sync or expand eliminates both desktop leaks and drag FBO thrash.
    """

    SETTLE_WAIT_MS = 90
    SHRINK_CATCHUP_MS = 100
    CATCHUP_INTERVAL_MS = 180
    READY_POLL_MS = 56
    READY_CAP_MS = 450

    def __init__(self, owner, freeze, get_view, set_hold, sync_geometry):
        super().__init__(owner)
        self._owner = owner
        self._freeze = freeze
        self._get_view = get_view
        self._set_hold = set_hold
        self._sync_geometry = sync_geometry
        self._holding = False
        self._dragging = False
        self._awaiting_ready = False
        self._keep_holding_after = False
        self._resync_after_commit = False
        self._last_catchup_at = 0.0
        self._await_started = 0.0
        self._last_fb_check = 0.0
        self._wait_paint_seq = 0
        self._ready_deadline = 0.0
        self._target_size = (0, 0)

        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._sync_once_during_drag)

        self._ready_timer = QTimer(self)
        self._ready_timer.setInterval(self.READY_POLL_MS)
        self._ready_timer.timeout.connect(self._check_ready)

    @property
    def holding(self):
        return self._holding

    def begin_drag(self):
        view = self._get_view()
        if view is None or not view.isVisible():
            return False
        self._ready_timer.stop()
        self._awaiting_ready = False
        self._resync_after_commit = False
        self._watch_qqw_paint(None)
        self._freeze.end()
        # Do not pin a static LiveResizeFrame over live playback during drag:
        # holding view geometry keeps WebGL/video animating at full rate while parent
        # clipping (when shrinking) or opaque canvas backing (when widening) fills
        # every pixel without desktop leaks.
        self._dragging = True
        self._holding = True
        self._set_hold(True)
        self._last_catchup_at = time.monotonic()
        self._settle_timer.start(self.SETTLE_WAIT_MS)
        return True

    def note_resize(self, width, height):
        if not self._dragging and not self._awaiting_ready:
            return
        self._target_size = (width, height)
        if not self._dragging:
            return
        if self._awaiting_ready:
            self._resync_after_commit = True
            return
        view = self._get_view()
        shrinking = (view is not None and width <= view.width() and height <= view.height())
        interval_ms = self.SHRINK_CATCHUP_MS if shrinking else self.CATCHUP_INTERVAL_MS
        elapsed_ms = (time.monotonic() - self._last_catchup_at) * 1000.0
        if elapsed_ms >= interval_ms:
            # Schedule outside resizeEvent so drag geometry paints immediately at 60fps
            # while responsive HTML content still compresses periodically while shrinking.
            if not self._settle_timer.isActive() or self._settle_timer.remainingTime() > 0:
                self._settle_timer.start(0)
        else:
            self._settle_timer.start(self.SETTLE_WAIT_MS)

    def _begin_commit_overlay(self):
        view = self._get_view()
        if view is None or not view.isVisible():
            return False
        if not self._freeze._active:
            return self._freeze.begin(pinned=True)
        return True

    def _sync_once_during_drag(self):
        if not self._dragging:
            return
        self._last_catchup_at = time.monotonic()
        view = self._get_view()
        if view is None or not view.isVisible():
            return
        if view.size() == self._owner.size():
            return
        # Keep WebGL/video playback live and unblocked during active drag:
        # never pin a static LiveResizeFrame or stall the GUI thread with grabFramebuffer().
        # HtmlPreview/BrowserPages opaque canvas backing + clearColor cover any uncovered edge.
        self._holding = False
        self._set_hold(False)
        self._sync_geometry()
        self._holding = True
        self._set_hold(True)

    def end_drag(self):
        was_dragging = self._dragging
        self._dragging = False
        self._settle_timer.stop()
        self._resync_after_commit = False
        if not was_dragging and self._awaiting_ready:
            return
        view = self._get_view()
        if not was_dragging or view is None or not view.isVisible():
            self._abort_hold()
            return
        self._holding = False
        self._set_hold(False)
        self._watch_qqw_paint(None)
        if view.size() != self._owner.size():
            self._sync_geometry()
        self._freeze.end()

    def begin_expand(self):
        view = self._get_view()
        if view is None or not view.isVisible():
            return False
        self._settle_timer.stop()
        self._ready_timer.stop()
        self._dragging = False
        self._awaiting_ready = False
        started = self._freeze.begin(pinned=True)
        if not started:
            return False
        self._holding = True
        self._set_hold(True)
        return True

    def finish_expand(self):
        view = self._get_view()
        if not self._holding or view is None or not view.isVisible():
            self._abort_hold()
            return
        self._holding = False
        self._set_hold(False)
        self._sync_geometry()
        guard = getattr(view, '_backdrop_guard', None)
        self._wait_paint_seq = guard.paint_seq if guard is not None else 0
        self._await_ready(keep_holding_after=False)

    def cancel(self):
        self._dragging = False
        self._settle_timer.stop()
        self._abort_hold()

    def _abort_hold(self):
        self._awaiting_ready = False
        self._resync_after_commit = False
        self._ready_timer.stop()
        self._watch_qqw_paint(None)
        if self._holding:
            self._holding = False
            self._set_hold(False)
            self._sync_geometry()
        self._freeze.end()

    def _watch_qqw_paint(self, callback):
        view = self._get_view()
        guard = getattr(view, '_backdrop_guard', None) if view is not None else None
        if guard is not None:
            guard.watch_paint(callback)

    def _await_ready(self, *, keep_holding_after: bool):
        view = self._get_view()
        qqw = _quick_widget(view)
        if qqw is None:
            self._freeze.end()
            return
        now = time.monotonic()
        self._target_size = (view.width(), view.height())
        self._awaiting_ready = True
        self._keep_holding_after = keep_holding_after
        self._await_started = now
        self._last_fb_check = 0.0
        self._ready_deadline = now + (self.READY_CAP_MS / 1000.0)
        self._watch_qqw_paint(self._check_ready)
        self._ready_timer.start()

    def _qqw_frame_ready(self, qqw, target_w, target_h):
        if not _qt_valid(qqw):
            return True
        try:
            if qqw.width() < max(1, target_w - 2) or qqw.height() < max(1, target_h - 2):
                return False
            fb = qqw.grabFramebuffer()
        except RuntimeError:
            return True
        if fb.isNull() or fb.width() <= 0 or fb.height() <= 0:
            return False
        try:
            dpr = qqw.devicePixelRatioF() or 1.0
        except RuntimeError:
            return True
        min_phys_w = round(max(1, target_w - 2) * dpr)
        if fb.width() < min_phys_w - 4:
            return False
        y_mid = fb.height() // 2
        x_right = max(0, fb.width() - 3)
        y_bot = max(0, fb.height() - 3)
        return (fb.pixelColor(x_right, y_mid).alpha() == 255
                and fb.pixelColor(x_right, y_bot).alpha() == 255)

    def _check_ready(self):
        if not self._awaiting_ready:
            self._ready_timer.stop()
            return
        view = self._get_view()
        qqw = _quick_widget(view)
        now = time.monotonic()
        timed_out = now >= self._ready_deadline
        if not _qt_valid(view) or not view.isVisible() or not _qt_valid(qqw):
            self._abort_hold()
            return
        target_w, target_h = self._target_size
        if not timed_out:
            if qqw.width() < max(1, target_w - 2) or qqw.height() < max(1, target_h - 2):
                return
            guard = getattr(view, '_backdrop_guard', None)
            if guard is not None and guard.paint_seq == self._wait_paint_seq and (now - self._await_started) < 0.09:
                return
            if (now - self._last_fb_check) < 0.08:
                return
            self._last_fb_check = now
            if not self._qqw_frame_ready(qqw, target_w, target_h):
                return
        self._awaiting_ready = False
        self._ready_timer.stop()
        self._watch_qqw_paint(None)
        self._freeze.end()
        if self._dragging and self._keep_holding_after:
            self._holding = True
            self._set_hold(True)
            if self._resync_after_commit:
                self._resync_after_commit = False
                self._settle_timer.start(self.SETTLE_WAIT_MS)


def local_file_path(raw, root):
    """链接指向的本机文件；不是磁盘上的文件就返回 None。

    和 `browser_url` 用同一套判定顺序（本地绝对路径先于 URL scheme，Windows
    盘符不能当协议），但只回答一个问题：这是不是一块打开就能读的文件。网页、
    搜索词、目录一律 None —— 那些仍旧归浏览器。

    为什么需要这个分流：本地 txt/json/md 交给 Chromium 之后，JSON 由它自己的
    查看器接管，会在地址栏下面插一条自带样式的「Pretty-print」工具条和白底
    内容区，跟工作面的底色、字体、行号全部接不上；同一批文件走 `TAB_FILE`
    才是统一的等宽高亮视图。
    """
    text = str(raw).strip().strip('"')
    if not text:
        return None
    if re.match(r'^file:', text, re.I):
        try:
            path = Path(QUrl(text).toLocalFile())
        except (TypeError, ValueError):
            return None
        try:
            # `file://` 也要看磁盘：聊天里的文件名链接是渲染那一刻解析成绝对
            # 地址的，点到之前文件可能已经被移走。不检查的话工作面会开一个
            # 空标签，而不是在状态栏说"文件已移动或删除"。
            return path if path.is_absolute() and path.is_file() else None
        except OSError:
            return None
    if re.match(r'^[a-z][a-z\d+.-]*://', text, re.I):
        return None
    path = Path(text).expanduser()
    if not (path.is_absolute() or re.match(r'^[A-Za-z]:[\\/]', text)):
        path = Path(root or '.') / path
    try:
        return path if path.is_file() else None
    except OSError:
        # 权限、坏符号链接、超长路径：当作"不是可打开的文件"，让浏览器去报错。
        return None


def browser_url(raw, root):
    """Resolve local paths before URL schemes (including Windows drive letters)."""
    text = raw.strip().strip('"')
    if not text:
        return QUrl()
    path = Path(text).expanduser()
    if path.is_absolute() or re.match(r'^[A-Za-z]:[\\/]', text):
        return QUrl.fromLocalFile(str(path.resolve()))
    if (Path(root) / path).is_file():
        return QUrl.fromLocalFile(str((Path(root) / path).resolve()))
    if re.match(r'^(https?|file)://', text, re.I):
        return QUrl(text)
    if re.match(r'^[a-z][a-z\d+.-]*:', text, re.I) and not re.match(r'^localhost:\d+', text):
        raise ValueError('支持 http、https 和本地文件地址')
    if not re.search(r'\s', text) and ('.' in text or text.startswith('localhost')):
        return QUrl.fromUserInput(('http://' if text.startswith(('localhost', '127.')) else 'https://') + text)
    return QUrl('https://www.google.com/search?q=' + bytes(QUrl.toPercentEncoding(text)).decode())


def local_static_page_url(target: QUrl, root):
    """本地文件地址：一律走本机静态服务，起不来才退回 `file://`。

    `file://` 页面在 `page_security_policy` 下是无脚本的：`<script
    type="module">` 的外链导入会被 Chromium 直接丢掉——Three.js 这类单文件
    产物打开后只剩 HUD，画布停在默认 300×150、时间码永远 00:00（实测导入的
    模块资源根本没有发起请求）。图片/视频虽然已在策略里放行，但 JS、模块、
    `fetch` 仍然只有 http 才有——要跟系统浏览器同等的体验，必须走本机 HTTP。

    2026-12-10 起不再要求入口在项目根之内：这条路径只服务**用户手动输入**
    的地址栏导航（聊天里的本地文件链接走 `open_url` → 文件预览，不经过
    这里；agent 预览走 `open_preview`，也不经过这里）。用户把地址指到哪个
    本地文件，就是对那个目录的明确授权，与他自己开 `python -m http.server`
    等价；静态服务只绑 127.0.0.1 并校验 Host。审计 P2-10/P2-11 针对的
    "agent 自动为陌生目录起服务 / 聊天链接带脚本读本地"两个场景都不经过
    此函数。

    失败（组件缺失、端口占尽、探活失败）退回 `file://` 降级，并打 WARNING
    到 desktop.log，不再静默吞掉。
    """
    if not target.isLocalFile():
        return target
    path = Path(target.toLocalFile())
    try:
        from codepulse.tool.static_preview import previews
        static_url = QUrl(previews.start(path)['url'])
        fragment = target.fragment()
        if fragment:
            static_url.setFragment(fragment)
        return static_url
    except Exception:
        _LOG.warning("本地页面改走静态服务失败，回退 file://%s（root=%s）",
                     path, root, exc_info=True)
        return target


def browser_url_origin(url) -> tuple[str, str, int] | None:
    """Return normalized (scheme, host, effective_port) for HTTP(S) URLs."""
    qurl = url if isinstance(url, QUrl) else QUrl(str(url))
    if not qurl.isValid() or qurl.isEmpty():
        return None
    scheme = qurl.scheme().lower()
    if scheme not in ('http', 'https'):
        return None
    host = qurl.host().lower()
    if not host:
        return None
    port = qurl.port()
    if (scheme == 'http' and port == 80) or (scheme == 'https' and port == 443):
        port = -1
    return (scheme, host, port)


def normalize_browser_url(url) -> str:
    """Return a canonical comparison key so trailing slashes/default ports match."""
    qurl = url if isinstance(url, QUrl) else QUrl(str(url))
    if not qurl.isValid() or qurl.isEmpty():
        return ''
    scheme = qurl.scheme().lower()
    if scheme == 'file':
        return qurl.toString(QUrl.UrlFormattingOption.NormalizePathSegments)
    host = qurl.host().lower()
    if not host:
        return qurl.toString()
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    port = qurl.port()
    if (scheme == 'http' and port == 80) or (scheme == 'https' and port == 443):
        port = -1
    path = qurl.path() or '/'
    query = qurl.query()
    fragment = qurl.fragment()
    authority = f'{host}:{port}' if port != -1 else host
    base = f'{scheme}://{authority}{path}'
    if query:
        base += f'?{query}'
    if fragment:
        base += f'#{fragment}'
    return base


class BrowserPages(QFrame):
    """页面区：网页页在前面时自己就是一层实心 canvas。

    配合 `release_opaque_backdrop`：撤掉渲染委托的不透明声明后，Qt 会把
    「最近的不透明祖先」之下整条链重画一遍，而那正好是 Chromium 每一帧的
    频率（视频、canvas 动画）。把实心底铺在这一层，重画链就到此为止 ——
    每帧只多一次整块 `fillRect`，不用再让 FileWorkspace 去采一次壁纸。

    空状态页（输入网址的提示）要保持工作台的壁纸玻璃，所以只有真正的网页页
    在前面时才置位 `WA_OpaquePaintEvent`：置位而不画会留下上一帧的残影。
    """

    currentChanged = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self._widgets = []
        self._current = -1
        self._held = None
        self._solid = False

    def count(self):
        return len(self._widgets)

    def indexOf(self, widget):
        try:
            return self._widgets.index(widget)
        except ValueError:
            return -1

    def widget(self, index):
        if 0 <= index < len(self._widgets):
            return self._widgets[index]
        return None

    def currentIndex(self):
        return self._current

    def currentWidget(self):
        return self.widget(self._current)

    def addWidget(self, widget):
        if widget in self._widgets:
            return self._widgets.index(widget)
        widget.setParent(self)
        index = len(self._widgets)
        self._widgets.append(widget)
        widget.setGeometry(self.rect())
        if self._current == -1:
            self._current = 0
            widget.setVisible(True)
            self.currentChanged.emit(0)
        else:
            widget.setVisible(False)
        return index

    def setCurrentIndex(self, index):
        if not (0 <= index < len(self._widgets)) or index == self._current:
            return
        previous = self.widget(self._current)
        self._current = index
        current = self._widgets[index]
        if current is not self._held:
            current.setGeometry(self.rect())
        if previous is not None:
            previous.setVisible(False)
        current.setVisible(True)
        self.currentChanged.emit(index)

    def setCurrentWidget(self, widget):
        index = self.indexOf(widget)
        if index >= 0:
            self.setCurrentIndex(index)

    def set_held_widget(self, widget):
        self._held = widget

    def sync_widgets_geometry(self):
        rect = self.rect()
        for child in self._widgets:
            if child is not self._held and child.geometry() != rect:
                child.setGeometry(rect)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_widgets_geometry()

    def set_solid(self, solid):
        solid = bool(solid)
        if solid == self._solid:
            return
        self._solid = solid
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, solid)
        self.update()

    def paintEvent(self, event):
        if self._solid:
            with QPainter(self) as painter:
                painter.fillRect(event.rect(), theme.token_color('canvas'))
            return
        super().paintEvent(event)


# 只防溢出、不碰任何盒子尺寸的保守子集：给"用绝对/固定定位排版"的页面用。
# 这类页面里，容器高度就是字幕、标注、HUD 挂件的坐标基准；一旦把高度链改掉，
# 元素会被整体搬家（见 `_inject_responsive_fit` 的注释）。
_RESPONSIVE_HTML_SAFE_CSS = """
html, body {
    max-width: 100% !important;
    box-sizing: border-box !important;
    overflow-x: clip !important;
}
img, video, canvas {
    max-width: 100% !important;
    height: auto !important;
}
pre, pre code {
    max-width: 100% !important;
    white-space: pre-wrap !important;
    overflow-wrap: anywhere !important;
    word-break: break-word !important;
    overflow-x: hidden !important;
}
code, p, li, dd, dt, blockquote, figcaption {
    overflow-wrap: anywhere !important;
    word-break: break-word !important;
}
table {
    width: 100% !important;
    max-width: 100% !important;
    table-layout: auto !important;
}
th, td, th *, td * {
    min-width: 0 !important;
    max-width: 100% !important;
    overflow-wrap: anywhere !important;
    word-break: break-word !important;
    white-space: normal !important;
}
"""

_RESPONSIVE_HTML_FIT_CSS = """
html, body {
    max-width: 100% !important;
    box-sizing: border-box !important;
    overflow-x: clip !important;
}
body, body *:not(svg):not(svg *):not(canvas) {
    box-sizing: border-box !important;
}
body *:not(svg):not(svg *):not(canvas) {
    max-width: 100% !important;
    min-width: 0 !important;
}
img, video, canvas {
    max-width: 100% !important;
    height: auto !important;
}
svg {
    max-width: 100% !important;
}
/* 正文页里的插图按宽高比缩小；画面页（整页一张图）由下面的
   `.cp-viewport-media` 接管，必须排除，否则 16:9 的插画会被钉在
   窄高面板的上半屏（页面自己的 height:100% 也压不过 !important）。 */
svg[viewBox]:not(.cp-viewport-media) {
    height: auto !important;
}
/* 画面页：让 SVG 占满视口，留白交给 preserveAspectRatio 居中，
   而不是按宽度算出一个固定高度贴在顶上。 */
html.codepulse-viewport-page,
html.codepulse-viewport-page body {
    height: 100% !important;
    min-height: 100% !important;
}
.cp-fit-chain {
    height: 100% !important;
    min-height: 100% !important;
}
svg[viewBox].cp-viewport-media {
    display: block !important;
    width: 100% !important;
    height: 100% !important;
    max-width: 100% !important;
    max-height: 100% !important;
}
pre, pre code {
    max-width: 100% !important;
    white-space: pre-wrap !important;
    overflow-wrap: anywhere !important;
    word-break: break-word !important;
    overflow-x: hidden !important;
}
code, p, li, dd, dt, blockquote, figcaption {
    overflow-wrap: anywhere !important;
    word-break: break-word !important;
}
table {
    width: 100% !important;
    max-width: 100% !important;
    table-layout: auto !important;
}
th, td, th *, td * {
    min-width: 0 !important;
    max-width: 100% !important;
    overflow-wrap: anywhere !important;
    word-break: break-word !important;
    white-space: normal !important;
}
"""


def _inject_responsive_fit(page):
    """Inject responsive wrapping and media-fit CSS into non-canvas HTML previews."""
    if page is None:
        return
    js = f"""
    (() => {{
        if (!document || !document.documentElement || !document.body) return;
        const html = document.documentElement;
        const body = document.body;
        const MEDIA = 'cp-viewport-media';
        const CHAIN = 'cp-fit-chain';
        const PAGE = 'codepulse-viewport-page';
        const canvases = Array.from(document.querySelectorAll('canvas'));
        const w = Math.max(window.innerWidth || 0, 1);
        const h = Math.max(window.innerHeight || 0, 1);
        const hasViewportCanvas = canvases.some((c) => {{
            const r = c.getBoundingClientRect();
            return (r.width >= w * 0.5 && r.height >= h * 0.45)
                || (r.width >= 300 && r.height >= 240 && body.children.length <= 6);
        }});
        const docStyle = getComputedStyle(html);
        const bodyStyle = getComputedStyle(body);
        const lockedViewport = docStyle.overflow === 'hidden'
            || bodyStyle.overflow === 'hidden'
            || bodyStyle.overflowY === 'hidden';
        if (hasViewportCanvas || (canvases.length > 0 && lockedViewport)) return;

        const svgs = Array.from(document.querySelectorAll('svg[viewBox]'));
        // 页面自己锁死视口、媒体又已经占满屏幕时，布局归页面作者管。此时再注入
        // `height:100% !important` 会顶掉页面写的固定高度（例如 svg{{height:70vh}}），
        // 父容器跟着长高，绝对定位的字幕/标注就被推到另一处——同一页面换个面板
        // 宽度，字幕就落在完全不同的地方（2026-12-06 反馈：760/1280/420 三个宽度
        // 下位移 +324 / +1259 / -33 px）。这类页面一律不注入，与 canvas 画面页同待遇。
        const viewportArea = w * h;
        const ownsLayout = lockedViewport && svgs.some((el) => {{
            const r = el.getBoundingClientRect();
            return r.width * r.height >= viewportArea * 0.55;
        }});
        if (ownsLayout) return;

        // 第二道闸：锁了视口、又用绝对/固定定位排版的页面（字幕、标注、HUD 挂件
        // 都挂在画面容器上），坐标基准就是容器盒子。这类页面只注入防溢出 CSS，
        // 不碰高度链、不给 SVG 顶 100%——否则元素会被整体搬家。
        const hasPositionedLayout = () => {{
            const nodes = body.querySelectorAll('*');
            const limit = Math.min(nodes.length, 1500);
            for (let i = 0; i < limit; i += 1) {{
                const el = nodes[i];
                if (el.closest('svg')) continue;
                const pos = getComputedStyle(el).position;
                if (pos === 'absolute' || pos === 'fixed') return true;
            }}
            return false;
        }};
        const positionedLayout = lockedViewport && hasPositionedLayout();

        // 画面页 vs 文章页：正文少于一句半话的页面，那张 SVG 就是整页内容，
        // 该铺满视口；有实质正文的页面里，插图继续按宽高比缩放。
        const textLength = (body.innerText || '').replace(/\\s+/g, '').length;
        for (const el of document.querySelectorAll('.' + MEDIA)) el.classList.remove(MEDIA);
        for (const el of document.querySelectorAll('.' + CHAIN)) el.classList.remove(CHAIN);
        html.classList.remove(PAGE);
        let target = null;
        if (!positionedLayout && textLength < 240 && svgs.length) {{
            let best = 0;
            for (const el of svgs) {{
                const r = el.getBoundingClientRect();
                const area = r.width * r.height;
                if (area > best) {{ best = area; target = el; }}
            }}
            if (!target) target = svgs[0];
        }}
        if (target) {{
            target.classList.add(MEDIA);
            html.classList.add(PAGE);
            // 只给"没有显式高度"的祖先补 100%，页面自己定过高度的容器不碰。
            let node = target.parentElement;
            while (node && node !== body) {{
                if (getComputedStyle(node).height === 'auto') node.classList.add(CHAIN);
                node = node.parentElement;
            }}
            if (getComputedStyle(body).height === 'auto') body.classList.add(CHAIN);
        }}

        let style = document.getElementById('codepulse-responsive-fit');
        if (!style) {{
            style = document.createElement('style');
            style.id = 'codepulse-responsive-fit';
            (document.head || html).appendChild(style);
        }}
        style.textContent = positionedLayout
            ? {json.dumps(_RESPONSIVE_HTML_SAFE_CSS)}
            : {json.dumps(_RESPONSIVE_HTML_FIT_CSS)};
    }})();
    """
    try:
        from PySide6.QtWebEngineCore import QWebEngineScript
        page.runJavaScript(js, QWebEngineScript.ScriptWorldId.ApplicationWorld)
    except Exception:
        page.runJavaScript(js)


_WEB_ZOOM_MIN = 0.25
_WEB_ZOOM_MAX = 3.0
_WEB_ZOOM_STEP = 0.1


def _set_web_zoom(view, factor: float) -> float:
    """Clamp and apply a Chromium view zoom factor."""
    if view is None:
        return 1.0
    target = round(max(_WEB_ZOOM_MIN, min(_WEB_ZOOM_MAX, float(factor))), 2)
    view.setZoomFactor(target)
    return float(view.zoomFactor())


def _step_web_zoom(view, delta: float) -> float:
    """Adjust a Chromium view zoom factor relative to its current level."""
    if view is None:
        return 1.0
    return _set_web_zoom(view, view.zoomFactor() + delta)


def _install_web_zoom_shortcuts(widget, zoom_in, zoom_out, reset_zoom):
    """Bind standard Ctrl+0 / Ctrl+= / Ctrl+- zoom shortcuts scoped to *widget*."""
    for sequence, callback in (
        ('Ctrl+0', reset_zoom),
        ('Ctrl+=', zoom_in),
        ('Ctrl++', zoom_in),
        ('Ctrl+-', zoom_out),
    ):
        shortcut = QShortcut(QKeySequence(sequence), widget, activated=callback)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)


class _PinnedWebZoom(QObject):
    """把 Chromium 的倍率钉在"显式设定"的值上，滚轮改不动它。

    Chromium 内建 Ctrl+滚轮缩放：它按页面 CSS 像素整体放大，于是撑满容器的
    媒体（`<video>`、`width:100%` 的画面）尺寸基本不变，只有按钮、滑块、文字
    这些固定像素的部件变大——看到的就是"只有组件被放大"。它还没有倍率读数也
    没有复位入口，换个文件还停在那个倍率上。缩放只保留 zoom_in / zoom_out /
    reset_zoom 三个显式入口，其它来源的倍率变化一律收回。

    `page.zoomFactorChanged` 是唯一可靠的判据：视图级和页面级缩放都会触发它，
    而真实的滚轮事件在 QtWebEngine 里落到渲染委托上，事件过滤器未必收得到。
    """

    def __init__(self, view, parent=None):
        super().__init__(parent)
        self.view = view
        self.target = 1.0
        self._applying = False
        page = view.page() if view is not None else None
        if page is not None:
            page.zoomFactorChanged.connect(self._on_changed)

    def set(self, factor) -> float:
        """显式设定倍率（夹在允许区间内，两位小数）。"""
        self.target = round(max(_WEB_ZOOM_MIN, min(_WEB_ZOOM_MAX, float(factor))), 2)
        self._apply()
        return self.target

    def step(self, delta) -> float:
        return self.set(self.target + float(delta))

    def reset(self) -> float:
        return self.set(1.0)

    def sync(self) -> float:
        """页面提交后把倍率收回 target：Chromium 可能恢复按来源缓存的旧倍率。"""
        self._apply()
        return self.target

    def _apply(self):
        if self.view is None or self._applying:
            return
        self._applying = True
        try:
            if abs(float(self.view.zoomFactor()) - self.target) > 1e-6:
                self.view.setZoomFactor(self.target)
        finally:
            self._applying = False

    def _on_changed(self, factor):
        if self._applying or abs(float(factor) - self.target) <= 1e-6:
            return
        # 不是显式入口设的倍率：滚轮缩放或按来源缓存的旧值，立刻收回。
        self._apply()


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
        """分隔条拖动开始：把 Chromium 冻成一张位图并暂停每帧 RHI 纹理重建。"""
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
        if _prewarmed is not None:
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
        """分隔条拖动开始：冻住网页画面并延后每帧 RHI 纹理重建。"""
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
