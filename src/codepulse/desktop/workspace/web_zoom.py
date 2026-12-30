"""HTML responsive fitting and web view zoom controls."""
import json

from PySide6.QtCore import QObject, Qt
from PySide6.QtGui import QKeySequence, QShortcut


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
