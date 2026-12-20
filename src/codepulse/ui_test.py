"""Local browser acceptance: python -m codepulse.ui_test URL --plan plan.json --output screenshots."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import sys
import threading
from urllib.parse import quote, urlsplit
import uuid

from .automation.browser import http_url
from .tool.static_preview import PREVIEW_CSP
from .ui_metrics import judge, measure, summarize
from .ui_quality import RECEIPT_PREFIX


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def end_headers(self):
        # Match static_preview's strict same-origin CSP so local HTML tests catch
        # external CDN blocks immediately instead of passing only to break in preview.
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', PREVIEW_CSP)
        super().end_headers()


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
    const canvases = Array.from(document.querySelectorAll('canvas'));
    if (!canvases.length) return null;
    const isVisible = el => {
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0;
    };
    let canvas = null, bestArea = -1;
    for (const c of canvases) {
        if (!isVisible(c)) continue;
        const r = c.getBoundingClientRect();
        const area = r.width * r.height;
        if (area > bestArea) {
            canvas = c;
            bestArea = area;
        }
    }
    if (!canvas) canvas = canvases[0];
    const uniqueSelector = el => {
        if (el.id && typeof CSS !== 'undefined' && CSS.escape) return '#' + CSS.escape(el.id);
        if (canvases.length === 1) return 'canvas';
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
        return parts.join(' > ') || 'canvas';
    };
    const rect = canvas.getBoundingClientRect();
    return {selector: uniqueSelector(canvas),
            css_width: canvas.clientWidth, css_height: canvas.clientHeight,
            buffer_width: canvas.width, buffer_height: canvas.height,
            device_pixel_ratio: window.devicePixelRatio || 1,
            rect_width: rect.width, rect_height: rect.height,
            viewport_width: innerWidth, viewport_height: innerHeight,
            coverage: (rect.width * rect.height) / Math.max(1, innerWidth * innerHeight),
            invisible: !isVisible(canvas)};
}'''


_VECTOR_FACTS = r'''() => {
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
    let strokeOnly = 0, thickStrokeOnly = 0, roundCapThick = 0, megaRoundStrokes = 0, filledShapes = 0;
    let curvedPaths = 0, angularClosedPaths = 0, simplePrimitives = 0, borderedOverlapPairs = 0;
    const borderedBoxes = [];
    const fillColors = new Set();
    const ctmScale = (hasVb && rect.width > 0 && rect.height > 0)
        ? Math.min(rect.width / vb.width, rect.height / vb.height) : 1;
    const vbMinSide = hasVb ? Math.min(vb.width, vb.height) : 0;
    const isVisiblePaint = (paint, opacityStr) => (
        Boolean(paint) && paint !== 'none' && paint !== 'transparent'
        && !/^rgba\([^)]+,\s*0(?:\.0+)?\)$/.test(paint)
        && parseFloat(opacityStr || '1') > 0
    );
    const resolveStyleLeaves = (node, depth, seen) => {
        if (!node || depth > 4) return [];
        const tag = (node.tagName || '').toLowerCase();
        if (tag === 'use') {
            const href = node.getAttribute('href') || node.getAttribute('xlink:href') || '';
            if (href.startsWith('#') && !seen.has(href)) {
                const ref = best.ownerDocument.getElementById(href.slice(1));
                if (ref) {
                    const nextSeen = new Set(seen);
                    nextSeen.add(href);
                    return resolveStyleLeaves(ref, depth + 1, nextSeen).map(item => ({
                        el: item.el,
                        host: item.host || node,
                    }));
                }
            }
            return [];
        }
        if (node.matches && node.matches(LEAF_SELECTOR)) return [{el: node, host: null}];
        const leaves = [];
        for (const child of node.children || []) {
            if (child.matches && child.matches(NON_RENDERED)) continue;
            leaves.push(...resolveStyleLeaves(child, depth + 1, seen));
        }
        return leaves;
    };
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
            let intersects = false;
            if (hasVb) {
                const ix0 = Math.max(x0, vb.x), iy0 = Math.max(y0, vb.y);
                const ix1 = Math.min(x1, vb.x + vb.width), iy1 = Math.min(y1, vb.y + vb.height);
                intersects = (ix1 > ix0 || (x1 === x0 && ix1 >= ix0)) && (iy1 > iy0 || (y1 === y0 && iy1 >= iy0));
                if (intersects) {
                    inViewboxCount++;
                    if (ix0 < minX) minX = ix0;
                    if (iy0 < minY) minY = iy0;
                    if (ix1 > maxX) maxX = ix1;
                    if (iy1 > maxY) maxY = iy1;
                }
            } else {
                if (x0 < minX) minX = x0;
                if (y0 < minY) minY = y0;
                if (x1 > maxX) maxX = x1;
                if (y1 > maxY) maxY = y1;
            }
            const isBackdrop = hasVb && intersects && ((x1 - x0) >= vb.width * 0.85 || (y1 - y0) >= vb.height * 0.85);
            for (const {el, host} of resolveStyleLeaves(node, 0, new Set())) {
                const st = getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden') continue;
                let leafBackdrop = isBackdrop;
                if (host && hasVb && intersects) {
                    try {
                        const lb = el.getBBox();
                        leafBackdrop = lb.width >= vb.width * 0.85 || lb.height >= vb.height * 0.85;
                    } catch (e) {}
                }
                const hst = host ? getComputedStyle(host) : null;
                const fillPaint = (hst && !el.hasAttribute('fill') && hst.fill !== 'rgb(0, 0, 0)') ? hst.fill : st.fill;
                const strokePaint = (hst && !el.hasAttribute('stroke') && hst.stroke !== 'none') ? hst.stroke : st.stroke;
                const fillOpacity = (hst && !el.hasAttribute('fill-opacity') && st.fillOpacity === '1') ? hst.fillOpacity : st.fillOpacity;
                const strokeOpacity = (hst && !el.hasAttribute('stroke-opacity') && st.strokeOpacity === '1') ? hst.strokeOpacity : st.strokeOpacity;
                const strokeWidthRaw = (hst && !el.hasAttribute('stroke-width') && parseFloat(hst.strokeWidth) > 0)
                    ? hst.strokeWidth : st.strokeWidth;
                const strokeCap = (hst && !el.hasAttribute('stroke-linecap') && hst.strokeLinecap !== 'butt')
                    ? hst.strokeLinecap : st.strokeLinecap;
                const hasFill = isVisiblePaint(fillPaint, fillOpacity);
                const hasStroke = isVisiblePaint(strokePaint, strokeOpacity);
                const nonScaling = st.vectorEffect === 'non-scaling-stroke';
                const strokeScale = nonScaling ? 1 : (ctmScale > 0 && isFinite(ctmScale) ? ctmScale : 1);
                const swRaw = parseFloat(strokeWidthRaw) || 0;
                const swPx = swRaw * strokeScale;
                const isThickStroke = swPx >= 3 && (
                    (hasVb && !nonScaling && vbMinSide > 0)
                        ? (swRaw / vbMinSide >= 0.008)
                        : (swPx >= 6)
                );
                if (hasStroke && swPx > 0 && !hasFill) {
                    strokeOnly++;
                    if (isThickStroke) {
                        thickStrokeOnly++;
                        if (strokeCap === 'round') {
                            roundCapThick++;
                            const isMegaPipe = swPx >= 18 && (
                                (hasVb && !nonScaling && vbMinSide > 0)
                                    ? (swRaw / vbMinSide >= 0.036)
                                    : (swPx >= 26)
                            );
                            if (isMegaPipe) megaRoundStrokes++;
                        }
                    }
                } else if (hasFill && !leafBackdrop) {
                    filledShapes++;
                    fillColors.add(fillPaint);
                    const leafTag = (el.tagName || '').toLowerCase();
                    const dAttr = leafTag === 'path' ? (el.getAttribute('d') || '') : '';
                    const isClosedCutout = leafTag !== 'line' && leafTag !== 'polyline'
                        && (leafTag !== 'path' || /[Zz]\s*$/.test(dAttr) || el.hasAttribute('fill'));
                    if (hasStroke && swPx >= 1.0 && isClosedCutout && borderedBoxes.length < 120) {
                        let lx0 = x0, ly0 = y0, lx1 = x1, ly1 = y1;
                        if (host && rootCtmInv) {
                            try {
                                const lb = el.getBBox();
                                const hCtm = typeof host.getScreenCTM === 'function' ? host.getScreenCTM() : null;
                                if (lb && hCtm) {
                                    const hm = rootCtmInv.multiply(hCtm);
                                    lx0 = Infinity; ly0 = Infinity; lx1 = -Infinity; ly1 = -Infinity;
                                    for (const [cx, cy] of [[lb.x, lb.y], [lb.x + lb.width, lb.y], [lb.x, lb.y + lb.height], [lb.x + lb.width, lb.y + lb.height]]) {
                                        const pt = best.createSVGPoint();
                                        pt.x = cx; pt.y = cy;
                                        const q = pt.matrixTransform(hm);
                                        if (q.x < lx0) lx0 = q.x;
                                        if (q.y < ly0) ly0 = q.y;
                                        if (q.x > lx1) lx1 = q.x;
                                        if (q.y > ly1) ly1 = q.y;
                                    }
                                }
                            } catch (e) {}
                        }
                        const bw = lx1 - lx0, bh = ly1 - ly0;
                        const minEdge = Math.max(12, vbMinSide * 0.035);
                        const minArea = hasVb ? vb.width * vb.height * 0.002 : 900;
                        const maxW = hasVb ? vb.width * 0.72 : innerWidth * 0.72;
                        const maxH = hasVb ? vb.height * 0.72 : innerHeight * 0.72;
                        if (bw >= minEdge && bh >= minEdge && bw * bh >= minArea && bw < maxW && bh < maxH) {
                            borderedBoxes.push({x0: lx0, y0: ly0, x1: lx1, y1: ly1, area: bw * bh});
                        }
                    }
                    if (leafTag === 'path') {
                        const dStr = el.getAttribute('d') || '';
                        if (/[CcSsQqTtAa]/.test(dStr)) {
                            curvedPaths++;
                        } else if (/[Zz]\s*$/.test(dStr)) {
                            const lineCmds = dStr.match(/[LlHhVv]/g);
                            if (lineCmds && lineCmds.length >= 6) angularClosedPaths++;
                        }
                    } else if (leafTag === 'circle' || leafTag === 'ellipse' || leafTag === 'rect') {
                        simplePrimitives++;
                    }
                }
            }
            if (hasVb && !isBackdrop) {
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
        } catch (e) {}
    }
    for (let i = 0; i < borderedBoxes.length; i++) {
        const a = borderedBoxes[i];
        for (let j = i + 1; j < borderedBoxes.length; j++) {
            const b = borderedBoxes[j];
            const ix = Math.min(a.x1, b.x1) - Math.max(a.x0, b.x0);
            const iy = Math.min(a.y1, b.y1) - Math.max(a.y0, b.y0);
            if (ix >= 4 && iy >= 4 && (ix * iy) >= Math.min(a.area, b.area) * 0.14) {
                borderedOverlapPairs++;
            }
        }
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
    const idCounts = new Map();
    for (const elem of best.ownerDocument.querySelectorAll('[id]')) {
        const idVal = (elem.getAttribute('id') || '').trim();
        if (idVal) idCounts.set(idVal, (idCounts.get(idVal) || 0) + 1);
    }
    const duplicateIds = [];
    for (const [idVal, cnt] of idCounts.entries()) {
        if (cnt >= 2) duplicateIds.push(idVal);
    }
    const gradientCount = best.querySelectorAll('linearGradient, radialGradient').length;
    const textureLayers = best.querySelectorAll('filter, mask').length;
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
        stroke_only: strokeOnly,
        thick_stroke_only: thickStrokeOnly,
        round_cap_strokes: roundCapThick,
        mega_round_strokes: megaRoundStrokes,
        filled_shapes: filledShapes,
        curved_paths: curvedPaths,
        angular_closed_paths: angularClosedPaths,
        bordered_overlap_pairs: borderedOverlapPairs,
        simple_primitives: simplePrimitives,
        unique_fills: fillColors.size,
        gradient_count: gradientCount,
        texture_layers: textureLayers,
        text_count: texts.length,
        content_fill: contentFill,
        severe_clips: severeClips.slice(0, 6),
        duplicate_ids: duplicateIds.slice(0, 6),
        text_overlaps: overlaps,
        invisible: style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0,
    };
}'''


_CANVAS_STATE_STACK_INIT_SCRIPT = r'''(() => {
    if (window.__codepulseCanvasStackGuard) return;
    const proto = typeof CanvasRenderingContext2D !== 'undefined' && CanvasRenderingContext2D.prototype;
    if (!proto || typeof proto.save !== 'function' || typeof proto.restore !== 'function') return;

    const tracked = new Set();
    const stateMap = new WeakMap();
    const ensureEntry = ctx => {
        let entry = stateMap.get(ctx);
        if (!entry) {
            entry = {ctx, depth: 0, leakedFrames: 0, netDelta: 0, lastTransform: null};
            stateMap.set(ctx, entry);
            tracked.add(entry);
        }
        return entry;
    };

    const origGetContext = HTMLCanvasElement.prototype.getContext;
    if (typeof origGetContext === 'function') {
        HTMLCanvasElement.prototype.getContext = function(type, ...rest) {
            const ctx = origGetContext.call(this, type, ...rest);
            if (ctx && type === '2d') ensureEntry(ctx);
            return ctx;
        };
    }

    const origSave = proto.save;
    const origRestore = proto.restore;
    proto.save = function() {
        ensureEntry(this).depth += 1;
        return origSave.apply(this, arguments);
    };
    proto.restore = function() {
        const entry = ensureEntry(this);
        if (entry.depth > 0) entry.depth -= 1;
        return origRestore.apply(this, arguments);
    };

    let rafNesting = 0;
    const origRaf = window.requestAnimationFrame ? window.requestAnimationFrame.bind(window) : null;
    if (origRaf) {
        window.requestAnimationFrame = function(cb) {
            if (typeof cb !== 'function') return origRaf(cb);
            return origRaf(ts => {
                const outermost = rafNesting === 0;
                const before = outermost ? [] : null;
                if (outermost) {
                    for (const entry of tracked) {
                        const c = entry.ctx && entry.ctx.canvas;
                        if (c && c.isConnected) before.push([entry, entry.depth]);
                    }
                }
                rafNesting += 1;
                try {
                    return cb(ts);
                } finally {
                    rafNesting -= 1;
                    if (outermost && before) {
                        for (const [entry, d0] of before) {
                            const delta = entry.depth - d0;
                            if (delta > 0) {
                                entry.leakedFrames += 1;
                                entry.netDelta += delta;
                                try {
                                    const m = entry.ctx.getTransform();
                                    entry.lastTransform = {
                                        a: +m.a.toFixed(2), b: +m.b.toFixed(2),
                                        c: +m.c.toFixed(2), d: +m.d.toFixed(2),
                                        e: +m.e.toFixed(1), f: +m.f.toFixed(1),
                                    };
                                } catch (_err) {}
                            }
                        }
                    }
                }
            });
        };
    }

    window.__codepulseCanvasStackGuard = {
        report() {
            const leaks = [];
            for (const entry of tracked) {
                const c = entry.ctx && entry.ctx.canvas;
                if (!c || !c.isConnected) continue;
                if (entry.leakedFrames >= 2 && entry.netDelta >= 2) {
                    const sel = c.id ? '#' + c.id : 'canvas';
                    leaks.push({
                        selector: sel,
                        leaked_frames: entry.leakedFrames,
                        net_delta: entry.netDelta,
                        depth: entry.depth,
                        transform: entry.lastTransform,
                    });
                }
            }
            return leaks;
        },
    };
})();'''


def _check_canvas_state_stack(page):
    """Return Canvas 2D contexts that leaked ctx.save() across animation frames."""
    try:
        res = page.evaluate('() => window.__codepulseCanvasStackGuard ? window.__codepulseCanvasStackGuard.report() : []')
        return res if isinstance(res, list) else []
    except Exception:
        return []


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


def _check_fullscreen_fill(page, selector, vw, vh):
    return page.evaluate(r'''([sel, vw, vh]) => {
        const el = document.querySelector(sel);
        if (!el) return {ok: false, reason: `主画布 ${sel} 未找到`};
        const st = getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) {
            return {ok: false, reason: `主画布 ${sel} 不可见`};
        }
        const rect = el.getBoundingClientRect();
        const docH = document.documentElement.scrollHeight;
        if (rect.width < vw * 0.88 || (rect.height < vh * 0.88 && docH <= vh + 12)) {
            return {
                ok: false,
                reason: `${sel} 未随视口铺满（渲染 ${Math.round(rect.width)}×${Math.round(rect.height)}px，视口 ${vw}×${vh}px）`,
            };
        }
        return {ok: true, reason: ''};
    }''', [selector, vw, vh])


def _format_browser_errors(errors: list[str], blocked_external: list[str]) -> str:
    summary = '\n'.join(errors)[:1600]
    has_csp = any('Content Security Policy' in err or 'Refused to load' in err for err in errors)
    if blocked_external or has_csp:
        samples = '、'.join(dict.fromkeys(blocked_external[:3]))
        hint = '检测到外链 CDN 资源被本地预览同源策略(CSP)拦截或离线加载失败'
        if samples:
            hint += f'（{samples}）'
        hint += '；请改用同目录本地库文件（如 ./vendor/three.min.js）或内联自包含代码，避免依赖外网 CDN。'
        return f'{hint}\n{summary}'.strip()
    return summary


def run_plan(url, plan, output):
    try:
        from playwright.sync_api import expect, sync_playwright
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    except ImportError as exc:
        raise RuntimeError('需要安装可选依赖 codepulse[browser]（pip install "codepulse[browser]"）以运行前端 UI 验收') from exc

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
    offline = plan.get('offline', False)
    if not isinstance(offline, bool):
        raise ValueError('offline 必须是布尔值')
    resize_check = plan.get('resize_check', True)
    if not isinstance(resize_check, bool):
        raise ValueError('resize_check 必须是布尔值')
    figure_mode = plan.get('figure', False)
    if not isinstance(figure_mode, bool):
        raise ValueError('figure 必须是布尔值')
    ready_expr = plan.get('ready_expression')
    if ready_expr is not None and (not isinstance(ready_expr, str) or not ready_expr.strip()):
        raise ValueError('ready_expression 必须是非空 JS 表达式字符串')
    ready_timeout = plan.get('ready_timeout_ms', 8000)
    if type(ready_timeout) is not int or not 100 <= ready_timeout <= 20000:
        raise ValueError('ready_timeout_ms 应为 100-20000 之间的整数')
    output = Path(output).resolve() / uuid.uuid4().hex[:12]
    output.mkdir(parents=True, exist_ok=False)
    report = {'url': url, 'viewports': []}
    fullscreen_desktop_selector = None
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for width, height, key in [(1280, 800, 'steps'), (390, 844, 'mobile_steps')]:
                steps = plan.get(key, plan.get('steps'))
                if not isinstance(steps, list) or not 1 <= len(steps) <= 60:
                    raise ValueError('每个视口需要 1-60 个操作/断言步骤')
                context = browser.new_context(viewport={'width': width, 'height': height})
                if offline:
                    def _offline_route(route):
                        req_url = route.request.url or ''
                        if req_url.startswith(('data:', 'blob:', 'about:')):
                            route.continue_()
                            return
                        host = urlsplit(req_url).hostname
                        if host in {'localhost', '127.0.0.1', '::1'}:
                            route.continue_()
                        else:
                            route.abort('internetdisconnected')

                    context.route('**/*', _offline_route)
                try:
                    page = context.new_page()
                    page.add_init_script(_CANVAS_STATE_STACK_INIT_SCRIPT)
                    page.set_default_timeout(5000)
                    errors, blocked_external = [], []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('console', lambda message: errors.append(message.text)
                            if message.type == 'error' and not message.location.get('url', '').endswith('/favicon.ico') else None)

                    def _on_request_failed(request):
                        req_url = request.url or ''
                        host = urlsplit(req_url).hostname
                        if req_url.startswith(('http://', 'https://')) and host not in {'localhost', '127.0.0.1', '::1'}:
                            blocked_external.append(req_url)

                    page.on('requestfailed', _on_request_failed)
                    response = page.goto(url, wait_until='domcontentloaded', timeout=15000)
                    if response is None or response.status >= 400:
                        raise AssertionError('页面加载失败')
                    if ready_expr:
                        page.wait_for_function(ready_expr, timeout=ready_timeout)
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
                        if kind == 'full_page':
                            target.screenshot(path=str(shot), animations='disabled', scale='css', timeout=15000,
                                              **({'full_page': True}))
                        else:
                            try:
                                target.screenshot(path=str(shot), animations='disabled', scale='css', timeout=15000)
                            except PlaywrightTimeoutError:
                                # 动画页面里元素每帧都在动，element screenshot 会一直等
                                # "元素稳定"直到超时——这正是模型在角色/动画任务上宁可
                                # 只看整屏的隐性原因。退化为视口裁剪：不等稳定，按当帧
                                # 包围盒直接裁，保证特写永远拿得到。
                                box = target.bounding_box()
                                if box is None:
                                    raise
                                vw, vh = width, height
                                clip_x = max(0.0, box['x'])
                                clip_y = max(0.0, box['y'])
                                clip_w = min(box['width'], vw - clip_x)
                                clip_h = min(box['height'], vh - clip_y)
                                if clip_w <= 0 or clip_h <= 0:
                                    raise
                                page.screenshot(path=str(shot), animations='disabled', scale='css',
                                                clip={'x': clip_x, 'y': clip_y, 'width': clip_w, 'height': clip_h})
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
                        elif action == 'wait_for':
                            expr = step.get('expression')
                            if not isinstance(expr, str) or not expr.strip():
                                raise ValueError('wait_for 步骤需要非空 expression 脚本')
                            timeout_ms = step.get('timeout_ms', 8000)
                            if type(timeout_ms) is not int or not 100 <= timeout_ms <= 20000:
                                raise ValueError('wait_for timeout_ms 应为 100-20000 之间的整数')
                            page.wait_for_function(expr, timeout=timeout_ms)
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
                    wants_visual = plan.get('visual')
                    if wants_visual is None:
                        cov = (facts.get('coverage') or 0) if facts else 0
                        full_width = bool(facts) and (facts.get('rect_width') or 0) >= (facts.get('viewport_width') or 1) * 0.85
                        vec_art = bool(v_facts) and (v_facts.get('coverage') or 0) >= 0.12 and (v_facts.get('primitive_count') or 0) >= 4
                        wants_visual = (bool(facts) and (cov >= 0.4 or (full_width and cov >= 0.25))) or vec_art
                    auto_selector = None
                    target_coverage = 0.0
                    if wants_visual:
                        auto_selector = (
                            v_facts['selector'] if (v_facts and (not facts or (v_facts.get('coverage') or 0) >= (facts.get('coverage') or 0)))
                            else (facts.get('selector') or 'canvas' if facts else None)
                        )
                        target_facts = v_facts if (v_facts and auto_selector == v_facts.get('selector')) else facts
                        target_coverage = float((target_facts.get('coverage') or 0) if target_facts else 0)
                        visible_box = bool(
                            target_facts
                            and (target_facts.get('rect_width', target_facts.get('css_width', 0)) or 0) > 0
                            and (target_facts.get('rect_height', target_facts.get('css_height', 0)) or 0) > 0
                            and not target_facts.get('invisible')
                        )
                        if auto_selector and visible_box and target_coverage < 0.92 and not any(
                            c.get('name') == '主图形区域' for c in captures
                        ):
                            try:
                                capture('主图形区域', 'region', auto_selector)
                                page.evaluate('window.scrollTo({top: 0, left: 0, behavior: "instant"})')
                            except Exception:
                                logging.getLogger(__name__).debug("自动截取主图形区域失败", exc_info=True)
                    if errors:
                        raise AssertionError('浏览器运行错误：' + _format_browser_errors(errors, blocked_external))
                    stack_leaks = _check_canvas_state_stack(page)
                    if stack_leaks:
                        first = stack_leaks[0]
                        tr = first.get('transform') or {}
                        tr_desc = (
                            f"，末帧 transform=({tr.get('a')}, {tr.get('b')}, {tr.get('c')}, {tr.get('d')}, {tr.get('e')}, {tr.get('f')})"
                            if tr else ''
                        )
                        raise AssertionError(
                            f'{width}px 视口 Canvas 2D 状态栈泄漏：{first.get("selector", "canvas")} '
                            f'在 {first.get("leaked_frames")} 帧动画中净多出 {first.get("net_delta")} 次 ctx.save(){tr_desc}；'
                            '请检查所有绘制函数（含 Boss/特效分支）是否严格配对 ctx.save()/ctx.restore()，避免后续实体坐标偏移与鼠标错位'
                        )
                    # 纯展示的 canvas 或 SVG 场景没有两处可交互，画面指标可以顶替交互断言；
                    # 省略 plan 的默认静态 HTML 冒烟测试同样允许零交互检查。
                    if len(checks) < 2 and not plan.get('smoke') and not (wants_visual and (facts or v_facts)):
                        raise ValueError('每个视口至少验证两条真实交互路径')
                    layout = _check_layout(page, selectors)
                    if not (layout.get('ok') if isinstance(layout, dict) else layout):
                        detail = layout.get('reason') if isinstance(layout, dict) and layout.get('reason') else '横向溢出或 canvas/指定元素被裁切'
                        raise AssertionError(f'{width}px 视口布局失败：{detail}')
                    checks.append({'name': '页面及 canvas/指定元素未横向裁切', 'kind': 'layout', 'passed': True})
                    shot = output / f'{width}x{height}.png'
                    page.screenshot(path=str(shot), animations='disabled', scale='css', timeout=15000)
                    if wants_visual:
                        metrics = measure(shot)
                        if facts:
                            metrics['canvas'] = facts
                        if v_facts:
                            if figure_mode:
                                v_facts['figure'] = True
                            metrics['vector'] = v_facts
                        artwork_cap = next((c for c in captures if c.get('name') == '主图形区域'), None)
                        if artwork_cap is None and auto_selector and target_coverage < 0.92:
                            artwork_cap = next((c for c in captures if c.get('selector') == auto_selector), None)
                        reg = measure(artwork_cap['path']) if artwork_cap is not None else (
                            metrics if target_coverage >= 0.92 else None
                        )
                        if reg is not None:
                            metrics['artwork_region'] = {
                                k: reg[k] for k in ('contrast', 'dark_ratio', 'bright_ratio', 'saturation', 'sharpness')
                            }
                        verdict = judge(metrics)
                        checks.append({'name': '画面指标：' + summarize(metrics), 'kind': 'visual',
                                       'passed': verdict['passed'], 'metrics': metrics,
                                       'failures': verdict['failures'], 'warnings': verdict['warnings']})
                        if not verdict['passed']:
                            raise AssertionError('画面指标未达标：' + '；'.join(verdict['failures']))
                    if key == 'steps' and wants_visual and auto_selector and target_coverage >= 0.80:
                        if page.evaluate('document.documentElement.scrollHeight') <= height + 12:
                            fullscreen_desktop_selector = auto_selector
                    elif key == 'mobile_steps' and resize_check:
                        probe_selector = fullscreen_desktop_selector or (
                            auto_selector if (wants_visual and auto_selector and target_coverage >= 0.80
                                              and page.evaluate('document.documentElement.scrollHeight') <= height + 12)
                            else None
                        )
                        if probe_selector:
                            if fullscreen_desktop_selector:
                                narrow_fill = _check_fullscreen_fill(page, probe_selector, width, height)
                                if not narrow_fill.get('ok'):
                                    raise AssertionError(
                                        f'窄屏 {width}×{height} 铺满失败：{narrow_fill.get("reason")}；'
                                        '全屏 SVG/Canvas 需按视口自适应尺寸/viewBox，不可只铺上半屏'
                                    )
                            page.set_viewport_size({'width': 540, 'height': 1200})
                            page.wait_for_timeout(180)
                            resized_layout = _check_layout(page, selectors)
                            if not (resized_layout.get('ok') if isinstance(resized_layout, dict) else resized_layout):
                                detail = resized_layout.get('reason') if isinstance(resized_layout, dict) else '横向溢出'
                                raise AssertionError(f'动态拉高视口(540×1200)布局失败：{detail}')
                            resized_fill = _check_fullscreen_fill(page, probe_selector, 540, 1200)
                            if not resized_fill.get('ok'):
                                raise AssertionError(
                                    f'动态拉高视口(540×1200)铺满失败：{resized_fill.get("reason")}；'
                                    '请使用 100vw×100dvh 配合 resize/ResizeObserver 实时更新尺寸与 viewBox'
                                )
                            checks.append({'name': '动态拉高视口后主画布仍完整铺满', 'kind': 'layout', 'passed': True})
                    report['viewports'].append({'width': width, 'height': height,
                                                'screenshot': str(shot), 'screenshots': captures, 'checks': checks})
                except Exception as exc:
                    # A failed check is evidence to fix, not a reason to hide
                    # the screen that caused it. Never emit a passing receipt.
                    if 'page' in locals() and not page.is_closed():
                        failure = output / f'{width}x{height}-failed.png'
                        try:
                            page.screenshot(path=str(failure), timeout=3000)
                            print(f'UI_TEST_SCREENSHOT={failure}', file=sys.stderr)
                        except Exception:
                            logging.getLogger(__name__).debug("保存失败现场截图失败", exc_info=True)
                    if blocked_external and 'Timeout' in type(exc).__name__:
                        raise AssertionError('浏览器等待超时：' + _format_browser_errors(errors, blocked_external)) from exc
                    if key == 'mobile_steps' and 'mobile_steps' not in plan and 'Timeout' in type(exc).__name__:
                        raise AssertionError(
                            f'390px 窄屏沿用桌面 steps 时操作超时（可能命中了窄屏隐藏控件）；请为窄屏提供独立的 mobile_steps。原始错误：{exc}'
                        ) from exc
                    raise
                finally:
                    context.close()
        finally:
            browser.close()
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def _default_smoke_plan():
    smoke = [{'action': 'wait', 'ms': 350}]
    return {'steps': smoke, 'mobile_steps': list(smoke), 'visual': True, 'smoke': True}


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
