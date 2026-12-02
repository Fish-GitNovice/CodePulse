"""Local browser acceptance: python -m codepulse.ui_test URL --plan plan.json --output screenshots."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
from urllib.parse import quote, urlsplit
import uuid

from .automation.browser import http_url
from .ui_metrics import judge, measure, summarize
from .ui_quality import RECEIPT_PREFIX


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        return


@contextmanager
def _serve_local_html(target: Path, root: Path | None = None):
    resolved = target.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f'本地 HTML 文件不存在：{resolved}')
    if root is not None:
        base = root.resolve()
    else:
        cwd = Path.cwd().resolve()
        try:
            resolved.relative_to(cwd)
            base = cwd
        except ValueError:
            base = resolved.parent
    rel = resolved.relative_to(base).as_posix()
    handler = partial(_QuietHandler, directory=str(base))
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        yield f'http://127.0.0.1:{port}/{quote(rel)}'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


_CANVAS_FACTS = '''() => {
    const canvas = document.querySelector('canvas');
    if (!canvas) return null;
    const rect = canvas.getBoundingClientRect();
    return {css_width: canvas.clientWidth, css_height: canvas.clientHeight,
            buffer_width: canvas.width, buffer_height: canvas.height,
            device_pixel_ratio: window.devicePixelRatio || 1,
            rect_width: rect.width, rect_height: rect.height,
            viewport_width: innerWidth, viewport_height: innerHeight,
            coverage: (rect.width * rect.height) / Math.max(1, innerWidth * innerHeight)};
}'''


_VECTOR_FACTS = '''() => {
    const NON_RENDERED = 'defs,clipPath,mask,pattern,symbol,marker';
    const LEAF_SELECTOR = 'path,circle,ellipse,rect,polygon,polyline,line';
    const SHAPE_SELECTOR = LEAF_SELECTOR + ',use';
    const expandedShapeCount = (svg, nodes) => {
        const doc = svg.ownerDocument;
        const countNode = (node, depth, seen) => {
            if (!node || depth > 4) return 0;
            const tag = (node.tagName || '').toLowerCase();
            if (tag === 'use') {
                const href = node.getAttribute('href') || node.getAttribute('xlink:href') || '';
                if (href.startsWith('#') && !seen.has(href)) {
                    const ref = doc.getElementById(href.slice(1));
                    if (ref) {
                        const nextSeen = new Set(seen);
                        nextSeen.add(href);
                        return countNode(ref, depth + 1, nextSeen);
                    }
                }
                return 1;
            }
            if (node.matches && node.matches(LEAF_SELECTOR)) return 1;
            let total = 0;
            for (const child of node.children || []) {
                if (child.matches && child.matches(NON_RENDERED)) continue;
                total += countNode(child, depth + 1, seen);
            }
            return total;
        };
        let sum = 0;
        for (const n of nodes) sum += countNode(n, 0, new Set());
        return sum;
    };
    const svgs = Array.from(document.querySelectorAll('svg'));
    let best = null, bestArea = 0;
    for (const svg of svgs) {
        const rect = svg.getBoundingClientRect();
        const area = rect.width * rect.height;
        const topShapes = Array.from(svg.querySelectorAll(SHAPE_SELECTOR))
            .filter(n => !n.closest(NON_RENDERED));
        const primCount = expandedShapeCount(svg, topShapes);
        if (rect.width >= 120 && rect.height >= 80 && primCount >= 4 && area > bestArea) {
            best = svg;
            bestArea = area;
        }
    }
    if (!best) return null;
    const uniqueSelector = el => {
        if (el.id && typeof CSS !== 'undefined' && CSS.escape) return '#' + CSS.escape(el.id);
        if (svgs.length === 1) return 'svg';
        const parts = [];
        for (let cur = el; cur && cur.nodeType === 1 && cur !== document.documentElement; cur = cur.parentElement) {
            if (cur.id && typeof CSS !== 'undefined' && CSS.escape) {
                parts.unshift('#' + CSS.escape(cur.id));
                break;
            }
            const tag = cur.tagName.toLowerCase();
            let idx = 1;
            for (let sib = cur.previousElementSibling; sib; sib = sib.previousElementSibling) {
                if (sib.tagName === cur.tagName) idx++;
            }
            parts.unshift(`${tag}:nth-of-type(${idx})`);
        }
        return parts.join(' > ') || 'svg';
    };
    const describeNode = node => {
        const tag = node.tagName.toLowerCase();
        if (node.id) return `${tag}#${node.id}`;
        for (let p = node.parentElement; p && p !== best; p = p.parentElement) {
            if (p.id) return `#${p.id} > ${tag}`;
        }
        return tag;
    };
    const rect = best.getBoundingClientRect();
    const style = getComputedStyle(best);
    const vb = best.viewBox && best.viewBox.baseVal;
    const hasVb = vb && vb.width > 0 && vb.height > 0;
    const shapes = Array.from(best.querySelectorAll(SHAPE_SELECTOR)).filter(n => !n.closest(NON_RENDERED));
    let rootCtmInv = null;
    try {
        const rootCtm = best.getScreenCTM();
        if (rootCtm) rootCtmInv = rootCtm.inverse();
    } catch (e) {}
    let collapsed = 0, collapsedExpanded = 0, renderedCount = 0, inViewboxCount = 0, expandedRendered = 0;
    const severeClips = [];
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const node of shapes) {
        try {
            let hidden = false;
            for (let cur = node; cur && cur !== best; cur = cur.parentElement) {
                if (getComputedStyle(cur).display === 'none') { hidden = true; break; }
            }
            if (hidden || getComputedStyle(node).visibility === 'hidden') continue;
            const nodeExpanded = expandedShapeCount(best, [node]);
            const b = node.getBBox();
            if (b.width <= 0 && b.height <= 0) {
                collapsed++;
                collapsedExpanded += nodeExpanded;
                continue;
            }
            renderedCount++;
            expandedRendered += nodeExpanded;
            // getBBox() ignores ancestor <g transform> and <use> positioning; transform into root viewBox space.
            let x0 = b.x, y0 = b.y, x1 = b.x + b.width, y1 = b.y + b.height;
            const nodeCtm = typeof node.getScreenCTM === 'function' ? node.getScreenCTM() : null;
            if (rootCtmInv && nodeCtm) {
                const m = rootCtmInv.multiply(nodeCtm);
                x0 = Infinity; y0 = Infinity; x1 = -Infinity; y1 = -Infinity;
                for (const [cx, cy] of [[b.x, b.y], [b.x + b.width, b.y], [b.x, b.y + b.height], [b.x + b.width, b.y + b.height]]) {
                    const pt = best.createSVGPoint();
                    pt.x = cx; pt.y = cy;
                    const q = pt.matrixTransform(m);
                    if (q.x < x0) x0 = q.x;
                    if (q.y < y0) y0 = q.y;
                    if (q.x > x1) x1 = q.x;
                    if (q.y > y1) y1 = q.y;
                }
            }
            if (hasVb) {
                const ix0 = Math.max(x0, vb.x), iy0 = Math.max(y0, vb.y);
                const ix1 = Math.min(x1, vb.x + vb.width), iy1 = Math.min(y1, vb.y + vb.height);
                const intersects = (ix1 > ix0 || (x1 === x0 && ix1 >= ix0)) && (iy1 > iy0 || (y1 === y0 && iy1 >= iy0));
                if (intersects) {
                    inViewboxCount++;
                    if (ix0 < minX) minX = ix0;
                    if (iy0 < minY) minY = iy0;
                    if (ix1 > maxX) maxX = ix1;
                    if (iy1 > maxY) maxY = iy1;
                }
                const isBackdrop = intersects && ((x1 - x0) >= vb.width * 0.85 || (y1 - y0) >= vb.height * 0.85);
                if (!isBackdrop) {
                    const tolX = vb.width * 0.12, tolY = vb.height * 0.12;
                    const label = `${describeNode(node)}[${Math.round(x0)},${Math.round(y0)}..${Math.round(x1)},${Math.round(y1)}]`;
                    if (x1 < vb.x - tolX || x0 > vb.x + vb.width + tolX
                            || y1 < vb.y - tolY || y0 > vb.y + vb.height + tolY) {
                        severeClips.push(`${label} 完全落出 viewBox`);
                    } else if (x0 < vb.x - tolX || x1 > vb.x + vb.width + tolX
                            || y0 < vb.y - tolY || y1 > vb.y + vb.height + tolY) {
                        severeClips.push(`${label} 越出 viewBox 边界`);
                    }
                }
            } else {
                if (x0 < minX) minX = x0;
                if (y0 < minY) minY = y0;
                if (x1 > maxX) maxX = x1;
                if (y1 > maxY) maxY = y1;
            }
        } catch (e) {}
    }
    const contentFill = !hasVb ? null : (
        renderedCount > 0 && inViewboxCount === 0 ? 0
        : (isFinite(minX) && maxX > minX && maxY > minY
            ? Math.round((((maxX - minX) * (maxY - minY)) / (vb.width * vb.height)) * 10000) / 10000
            : null)
    );
    const texts = Array.from(best.querySelectorAll('text')).map(t => t.getBoundingClientRect())
        .filter(r => r.width > 1 && r.height > 1);
    let overlaps = 0;
    for (let i = 0; i < texts.length; i++) {
        for (let j = i + 1; j < texts.length; j++) {
            const a = texts[i], b = texts[j];
            const ox = Math.min(a.right, b.right) - Math.max(a.left, b.left);
            const oy = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
            if (ox > 4 && oy > 4) overlaps++;
        }
    }
    return {
        selector: uniqueSelector(best),
        has_viewbox: Boolean(hasVb),
        css_width: rect.width, css_height: rect.height,
        coverage: bestArea / Math.max(1, innerWidth * innerHeight),
        primitive_count: expandedRendered + collapsedExpanded,
        instance_count: renderedCount + collapsed,
        rendered_primitives: expandedRendered,
        rendered_instances: renderedCount,
        in_viewbox_primitives: hasVb ? inViewboxCount : renderedCount,
        collapsed_primitives: collapsedExpanded,
        collapsed_instances: collapsed,
        content_fill: contentFill,
        severe_clips: severeClips.slice(0, 6),
        text_overlaps: overlaps,
        invisible: style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0,
    };
}'''


def canvas_facts(page):
    """Canvas backbuffer vs CSS size; the direct evidence for a blurry render."""
    try:
        return page.evaluate(_CANVAS_FACTS)
    except Exception:
        return None


def vector_facts(page):
    """Inspect primary SVG artwork geometry, clipping, and text overlaps."""
    try:
        return page.evaluate(_VECTOR_FACTS)
    except Exception:
        return None


def _check_layout(page, selectors):
    return page.evaluate(r'''selectors => {
        const describe = node => {
            const tag = (node.tagName || '').toLowerCase();
            const id = node.id ? '#' + node.id : '';
            const cls = typeof node.className === 'string' && node.className.trim()
                ? '.' + node.className.trim().split(/\s+/).slice(0, 2).join('.') : '';
            return (tag + id + cls) || 'element';
        };
        if (document.documentElement.scrollWidth > innerWidth + 1) {
            return {ok: false, reason: `页面横向溢出（scrollWidth ${Math.round(document.documentElement.scrollWidth)}px > 视口 ${innerWidth}px）`};
        }
        for (const node of document.querySelectorAll(['canvas', ...selectors].join(','))) {
            const rect = node.getBoundingClientRect();
            if (!rect.width || !rect.height) continue;
            if (rect.left < -1 || rect.right > innerWidth + 1) {
                return {ok: false, reason: `${describe(node)} 横向越界/裁切（left=${Math.round(rect.left)}px, right=${Math.round(rect.right)}px, 视口=${innerWidth}px）`};
            }
            for (let p = node.parentElement; p; p = p.parentElement) {
                if (!['hidden', 'clip', 'auto', 'scroll'].includes(getComputedStyle(p).overflowX)) continue;
                const box = p.getBoundingClientRect(), left = box.left + p.clientLeft;
                if (rect.left < left - 1 || rect.right > left + p.clientWidth + 1) {
                    return {ok: false, reason: `${describe(node)} 被容器 ${describe(p)} 横向裁切（容器宽 ${Math.round(p.clientWidth)}px）`};
                }
            }
        }
        return {ok: true, reason: ''};
    }''', selectors)


def run_plan(url, plan, output):
    from playwright.sync_api import expect, sync_playwright

    url = http_url(url)
    if urlsplit(url).hostname not in {'localhost', '127.0.0.1', '::1'}:
        raise ValueError('此验收入口仅测试本机项目地址')
    if not isinstance(plan, dict):
        raise ValueError('测试计划必须是 JSON 对象')
    selectors = plan.get('layout_selectors', [])
    if not isinstance(selectors, list) or any(not isinstance(s, str) or not s for s in selectors):
        raise ValueError('layout_selectors 必须是选择器列表')
    regions = plan.get('screenshot_selectors', [])
    if (not isinstance(regions, list) or len(regions) > 8
            or any(not isinstance(s, str) or not s.strip() for s in regions)):
        raise ValueError('screenshot_selectors 必须为最多 8 个区域选择器')
    output = Path(output).resolve() / uuid.uuid4().hex[:12]
    output.mkdir(parents=True, exist_ok=False)
    report = {'url': url, 'viewports': []}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for width, height, key in [(1280, 800, 'steps'), (390, 844, 'mobile_steps')]:
                steps = plan.get(key, plan.get('steps'))
                if not isinstance(steps, list) or not 1 <= len(steps) <= 60:
                    raise ValueError('每个视口需要 1-60 个操作/断言步骤')
                context = browser.new_context(viewport={'width': width, 'height': height})
                try:
                    page = context.new_page()
                    page.set_default_timeout(5000)
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('console', lambda message: errors.append(message.text)
                            if message.type == 'error' and not message.location.get('url', '').endswith('/favicon.ico') else None)
                    response = page.goto(url, wait_until='domcontentloaded', timeout=15000)
                    if response is None or response.status >= 400:
                        raise AssertionError('页面加载失败')
                    captures = []

                    def capture(name, kind, selector=None):
                        if len(captures) >= 24:
                            raise ValueError('每个视口最多保存 24 张截图')
                        target = page.locator(selector) if selector else page
                        shot = output / f'{width}x{height}-{len(captures):02d}-{kind}.png'
                        if kind == 'full_page':
                            dimensions = page.evaluate('({width: document.documentElement.scrollWidth, height: document.documentElement.scrollHeight})')
                            if dimensions['width'] * dimensions['height'] > 40_000_000:
                                raise ValueError('整页截图超过 4000 万像素，请拆分页面或使用分区域验收')
                        target.screenshot(path=str(shot), animations='disabled', scale='css',
                                          **({'full_page': True} if kind == 'full_page' else {}))
                        captures.append({'name': name, 'kind': kind, 'path': str(shot),
                                         **({'selector': selector} if selector else {})})

                    capture('首屏', 'initial')
                    capture('整页', 'full_page')
                    for selector in regions:
                        capture(selector, 'region', selector)
                    # Region screenshots scroll the page. Start interactions at
                    # the original position without resetting form/app state.
                    page.evaluate('window.scrollTo({top: 0, left: 0, behavior: "instant"})')
                    checks, acted = [], False
                    for step in steps:
                        action = step['action']
                        locator = page.locator(step.get('selector', 'body'))
                        if action == 'click':
                            locator.click()
                            acted = True
                        elif action == 'fill':
                            locator.fill(step['value'])
                            acted = True
                        elif action == 'press':
                            duration = step.get('duration_ms', 0)
                            if type(duration) is not int or not 0 <= duration <= 3000:
                                raise ValueError('按键持续时间应为 0-3000ms')
                            locator.focus()
                            if duration:
                                page.keyboard.down(step['key'])
                                try:
                                    page.wait_for_timeout(duration)
                                finally:
                                    page.keyboard.up(step['key'])
                            else:
                                locator.press(step['key'])
                            acted = True
                        elif action == 'wait':
                            ms = step.get('ms', 250)
                            if type(ms) is not int or not 0 <= ms <= 5000:
                                raise ValueError('等待时间 ms 应为 0-5000 之间的整数')
                            page.wait_for_timeout(ms)
                        elif action == 'eval':
                            expr = step.get('expression')
                            if not isinstance(expr, str) or not expr.strip():
                                raise ValueError('eval 步骤需要非空 expression 脚本')
                            page.evaluate(expr)
                            acted = True
                        elif action == 'expect':
                            if not acted or not isinstance(step.get('name'), str) or not step['name'].strip():
                                raise ValueError('每个交互断言前需要实际操作和具体检查名称')
                            if 'text' in step:
                                expect(locator).to_have_text(step['text'])
                            elif 'attribute' in step:
                                expect(locator).to_have_attribute(step['attribute'], step['value'])
                            elif 'expression' in step:
                                page.wait_for_function(step['expression'], timeout=5000)
                            else:
                                raise ValueError('断言需要 text、attribute/value 或 expression 条件')
                            checks.append({'name': step['name'], 'kind': 'interaction', 'passed': True})
                            acted = False
                        elif action == 'screenshot':
                            if not isinstance(step.get('name'), str) or not step['name'].strip():
                                raise ValueError('截图步骤需要具体名称')
                            capture(step['name'], 'state', step.get('selector'))
                        else:
                            raise ValueError(f'不支持的步骤：{action}')
                    # 画面验收：画布占屏 ≥40% 或横屏画布在窄屏铺满宽度(≥85% 且面积 ≥25%) 时自动开启；
                    # 内联小 canvas（图表、图标）不自动上画质口径。plan 写 "visual": true/false 可显式开关。
                    facts = canvas_facts(page)
                    v_facts = vector_facts(page)
                    if not regions:
                        auto_selector = (
                            v_facts['selector'] if (v_facts and (not facts or (v_facts.get('coverage') or 0) >= (facts.get('coverage') or 0)))
                            else ('canvas' if facts else None)
                        )
                        if auto_selector:
                            try:
                                capture('主图形区域', 'region', auto_selector)
                                page.evaluate('window.scrollTo({top: 0, left: 0, behavior: "instant"})')
                            except Exception:
                                pass
                    wants_visual = plan.get('visual')
                    if wants_visual is None:
                        cov = (facts.get('coverage') or 0) if facts else 0
                        full_width = bool(facts) and (facts.get('rect_width') or 0) >= (facts.get('viewport_width') or 1) * 0.85
                        vec_art = bool(v_facts) and (v_facts.get('coverage') or 0) >= 0.12 and (v_facts.get('primitive_count') or 0) >= 4
                        wants_visual = (bool(facts) and (cov >= 0.4 or (full_width and cov >= 0.25))) or vec_art
                    # 纯展示的 canvas 或 SVG 场景没有两处可交互，画面指标可以顶替交互断言。
                    if len(checks) < 2 and not (wants_visual and (facts or v_facts)):
                        raise ValueError('每个视口至少验证两条真实交互路径')
                    layout = _check_layout(page, selectors)
                    if not (layout.get('ok') if isinstance(layout, dict) else layout):
                        detail = layout.get('reason') if isinstance(layout, dict) and layout.get('reason') else '横向溢出或 canvas/指定元素被裁切'
                        raise AssertionError(f'{width}px 视口布局失败：{detail}')
                    checks.append({'name': '页面及 canvas/指定元素未横向裁切', 'kind': 'layout', 'passed': True})
                    if errors:
                        raise AssertionError('浏览器运行错误：' + '\n'.join(errors)[:2000])
                    shot = output / f'{width}x{height}.png'
                    page.screenshot(path=str(shot))
                    if wants_visual:
                        metrics = measure(shot)
                        if facts:
                            metrics['canvas'] = facts
                        if v_facts:
                            metrics['vector'] = v_facts
                        artwork_cap = next((c for c in captures if c.get('name') == '主图形区域'), None)
                        if artwork_cap is not None:
                            reg = measure(artwork_cap['path'])
                            metrics['artwork_region'] = {
                                k: reg[k] for k in ('contrast', 'dark_ratio', 'bright_ratio', 'saturation', 'sharpness')
                            }
                        verdict = judge(metrics)
                        checks.append({'name': '画面指标：' + summarize(metrics), 'kind': 'visual',
                                       'passed': verdict['passed'], 'metrics': metrics,
                                       'failures': verdict['failures'], 'warnings': verdict['warnings']})
                        if not verdict['passed']:
                            raise AssertionError('画面指标未达标：' + '；'.join(verdict['failures']))
                    report['viewports'].append({'width': width, 'height': height,
                                                'screenshot': str(shot), 'screenshots': captures, 'checks': checks})
                except Exception:
                    # A failed check is evidence to fix, not a reason to hide
                    # the screen that caused it. Never emit a passing receipt.
                    if 'page' in locals() and not page.is_closed():
                        failure = output / f'{width}x{height}-failed.png'
                        try:
                            page.screenshot(path=str(failure), timeout=3000)
                            print(f'UI_TEST_SCREENSHOT={failure}', file=sys.stderr)
                        except Exception:
                            pass
                    raise
                finally:
                    context.close()
        finally:
            browser.close()
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def _default_smoke_plan():
    smoke = [{'action': 'wait', 'ms': 350}]
    return {'steps': smoke, 'mobile_steps': list(smoke), 'visual': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target', help='本机 http:// URL 或本地 HTML 文件路径')
    parser.add_argument('--plan', help='JSON 测试计划文件路径')
    parser.add_argument('--plan-json', help='内联 JSON 测试计划字符串')
    parser.add_argument('--root', help='当 target 为本地 HTML 文件时的静态服务根目录')
    parser.add_argument('--output', default='.codepulse/ui-checks')
    args = parser.parse_args()
    try:
        if args.plan and args.plan_json:
            raise ValueError('--plan 与 --plan-json 只能二选一')
        if args.plan:
            plan = json.loads(Path(args.plan).read_text(encoding='utf-8'))
        elif args.plan_json:
            plan = json.loads(args.plan_json)
        else:
            plan = _default_smoke_plan()
        target = args.target
        if target.startswith(('http://', 'https://')):
            report = run_plan(target, plan, args.output)
        else:
            root = Path(args.root) if args.root else None
            with _serve_local_html(Path(target), root=root) as url:
                report = run_plan(url, plan, args.output)
    except Exception as exc:
        print(f'UI_TEST_FAILED: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1
    print(RECEIPT_PREFIX + json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
