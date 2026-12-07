"""预览注入的响应式 CSS 不能改写"页面自己已经管好布局"的画面页。

2026-12-06 反馈：同一页面的字幕，在不同面板宽度下落在完全不同的地方。
根因在 `_inject_responsive_fit`：它给最大的 SVG 加 `cp-viewport-media`，规则
`svg[viewBox].cp-viewport-media{height:100%!important}` 会顶掉页面自己写的高度
（例如 `svg{height:70vh}`）。父容器跟着长高，绝对定位的字幕/标注就被推到别处，
位移量取决于视口宽高比——760/1280/420 三个宽度下分别是 +324 / +1259 / -33 px。

画面页（html/body 锁视口 + 媒体已占满屏幕）的布局本来由页面作者控制，框架
不该再插手；这类页面现在与 canvas 画面页同待遇：一律不注入。
"""
import json

from PySide6.QtCore import QEventLoop, QTimer

from test_desktop_redesign import app  # noqa: F401
from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview


SCREEN_PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;overflow:hidden;background:#111}
.stage{position:relative;width:100%}
svg{display:block;width:100%;height:70vh}
.caption{position:absolute;left:50%;bottom:24px;transform:translateX(-50%);
  padding:8px 16px;border-radius:999px;background:#000;color:#fff;font:14px sans-serif}
</style></head><body>
<div class="stage">
  <svg viewBox="0 0 760 1080"><rect width="760" height="1080" fill="#345"/></svg>
  <div class="caption" id="cap">鹈鹕骑自行车</div>
</div></body></html>"""

ARTICLE_PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
body{margin:0;font:16px/1.7 sans-serif}
img{width:900px;display:block}
</style></head><body>
<h1>预览注入回归用例</h1>
<p>这一段是正文，长度超过注入逻辑判定"画面页"的阈值，用来确认文章页仍然会被
加上排版约束：表格、长代码、宽图片都该在窄面板里收回视口，而不是把整页撑出
一条横向滚动条。这段文字本身没有别的用途，只是把 innerText 撑过 240 个字符，
让 `textLength < 240` 的画面页判定落到 else 分支上。再多写两句凑够长度，
确保不同 Qt 版本下 innerText 的空白处理差异不会把用例打翻。</p>
<img src="data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='900' height='300'></svg>">
</body></html>"""

# 锁视口、但画面只占一半、字幕用绝对定位挂上去：媒体面积不到阈值，
# 走的是"有定位排版"分支，只允许注入防溢出 CSS。
POSITIONED_PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;height:100%;overflow:hidden;background:#111}
.stage{position:relative;width:100%;height:100%}
svg{position:absolute;left:0;top:0;width:100%;height:45%}
.caption{position:absolute;left:50%;bottom:10%;transform:translateX(-50%);
  padding:8px 16px;border-radius:999px;background:#000;color:#fff;font:14px sans-serif}
</style></head><body>
<div class="stage">
  <svg viewBox="0 0 760 480"><rect width="760" height="480" fill="#345"/></svg>
  <div class="caption" id="cap">鹈鹕骑自行车</div>
</div></body></html>"""

# 纯画面页（没有绝对定位排版）：铺满能力要保留，SVG 应被顶到整屏高。
PLAIN_SCREEN_PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;height:100%;overflow:hidden;background:#111}
/* 只占 45%：面积不到"页面自己管布局"的阈值，才会走注入铺满那条路 */
svg{display:block;width:100%;height:45%}
</style></head><body>
<svg viewBox="0 0 760 1080"><rect width="760" height="1080" fill="#345"/></svg>
</body></html>"""

METRICS = """(() => {
    const cap = document.getElementById('cap');
    const svg = document.querySelector('svg');
    const r = cap ? cap.getBoundingClientRect() : null;
    return {
        injected: !!document.getElementById('codepulse-responsive-fit'),
        capTop: r ? Math.round(r.top) : null,
        capH: r ? Math.round(r.height) : null,
        svgH: svg ? Math.round(svg.getBoundingClientRect().height) : null,
        vh: window.innerHeight,
    };
})()"""


def _load(preview, path):
    loop = QEventLoop()
    preview._ensure_view()
    conn = preview.view.loadFinished.connect(lambda _ok: QTimer.singleShot(180, loop.quit))
    preview.load(path)
    QTimer.singleShot(8000, loop.quit)
    loop.exec()
    try:
        preview.view.loadFinished.disconnect(conn)
    except (RuntimeError, TypeError):
        pass


def _eval(preview, expr):
    out = []
    loop = QEventLoop()
    preview.view.page().runJavaScript(f'JSON.stringify({expr})',
                                      lambda v: (out.append(v), loop.quit()))
    QTimer.singleShot(3000, loop.quit)
    loop.exec()
    assert out, '页面没有返回 JS 结果'
    return json.loads(out[0])


def test_viewport_owned_screen_page_keeps_its_own_layout(app, tmp_path):
    page = tmp_path / 'screen.html'
    page.write_text(SCREEN_PAGE, encoding='utf-8')

    preview = HtmlPreview()
    preview.root = tmp_path
    preview.resize(760, 1080)
    preview.show()
    try:
        _load(preview, page)
        m = _eval(preview, METRICS)

        assert m['injected'] is False, (
            '页面自己锁视口且媒体铺满时不该注入布局 CSS：'
            f'{m}'
        )
        # 页面写的 70vh 必须原样保留，不能被 height:100% 顶掉
        assert m['svgH'] < m['vh'] * 0.9, f'SVG 高度被改写：{m}'
        # 字幕紧贴 SVG 底部 24px —— 证明父容器高度没变、字幕没被推走
        gap = m['svgH'] - (m['capTop'] + m['capH'])
        assert abs(gap - 24) <= 3, f'字幕相对画面被移动：{m}（底部间距 {gap}px，应为 24px）'
    finally:
        preview.close()


def test_positioned_screen_page_only_gets_overflow_css(app, tmp_path):
    page = tmp_path / 'positioned.html'
    page.write_text(POSITIONED_PAGE, encoding='utf-8')

    preview = HtmlPreview()
    preview.root = tmp_path
    preview.resize(760, 1080)
    preview.show()
    try:
        _load(preview, page)
        m = _eval(preview, METRICS)

        assert m['injected'] is True, f'防溢出 CSS 仍应注入：{m}'
        # 画面只占 45%，绝对定位字幕的坐标基准是 .stage —— 高度一改它就搬家
        assert abs(m['svgH'] - m['vh'] * 0.45) <= 4, f'画面高度被改写：{m}'
        expected_top = m['vh'] * 0.9 - m['capH']
        assert abs(m['capTop'] - expected_top) <= 4, f'字幕被移动：{m}'
    finally:
        preview.close()


def test_plain_screen_page_still_fills_the_viewport(app, tmp_path):
    page = tmp_path / 'plain.html'
    page.write_text(PLAIN_SCREEN_PAGE, encoding='utf-8')

    preview = HtmlPreview()
    preview.root = tmp_path
    preview.resize(760, 1080)
    preview.show()
    try:
        _load(preview, page)
        m = _eval(preview, METRICS)
        # 没有绝对定位排版时，"铺满视口"的原有能力必须保留
        assert m['injected'] is True, f'纯画面页仍应注入铺满规则：{m}'
        assert abs(m['svgH'] - m['vh']) <= 4, f'画面应铺满视口：{m}'
    finally:
        preview.close()


def test_article_page_still_gets_the_responsive_fit(app, tmp_path):
    page = tmp_path / 'article.html'
    page.write_text(ARTICLE_PAGE, encoding='utf-8')

    preview = HtmlPreview()
    preview.root = tmp_path
    preview.resize(420, 800)
    preview.show()
    try:
        _load(preview, page)
        m = _eval(preview, """(() => ({
            injected: !!document.getElementById('codepulse-responsive-fit'),
            imgW: Math.round(document.querySelector('img').getBoundingClientRect().width),
            vw: window.innerWidth,
            scrollW: document.documentElement.scrollWidth,
        }))()""")
        assert m['injected'] is True, f'文章页仍应注入排版约束：{m}'
        assert m['imgW'] <= m['vw'], f'图片应收回视口：{m}'
        assert m['scrollW'] <= m['vw'], f'不应出现横向溢出：{m}'
    finally:
        preview.close()
