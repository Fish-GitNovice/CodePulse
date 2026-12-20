/* ==========================================================================
   CodePulse — Motion Studies
   Every scene is a pure function of time t → deterministic, seekable, and
   rendered live on canvas. No screen recordings.
   ========================================================================== */
(() => {
  'use strict';

  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const finePointer = window.matchMedia('(hover: hover) and (pointer: fine)').matches;

  /* ---------------- math & easing ---------------- */
  const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
  const lerp = (a, b, u) => a + (b - a) * u;
  const prog = (t, a, b) => clamp((t - a) / (b - a));
  const mod = (a, m) => ((a % m) + m) % m;
  const eio = (u) => (u < 0.5 ? 4 * u * u * u : 1 - Math.pow(-2 * u + 2, 3) / 2);
  const eout = (u) => 1 - Math.pow(1 - u, 3);
  const eback = (u) => { const c1 = 1.70158, c3 = c1 + 1; return u <= 0 ? 0 : 1 + c3 * Math.pow(u - 1, 3) + c1 * Math.pow(u - 1, 2); };
  const bell = (t, c, w) => Math.exp(-Math.pow((t - c) / w, 2));
  const rng = (seed) => () => (seed = (seed * 16807) % 2147483647) / 2147483647;

  /* ---------------- palette & type ---------------- */
  const C = {
    ink: '243,241,235', sage: '110,194,149', sageB: '166,223,192',
    amber: '240,180,90', red: '255,110,110', blue: '140,162,228', white: '255,255,255'
  };
  const rgba = (c, a) => `rgba(${c},${a})`;
  const MONO = '"JetBrains Mono","SF Mono","Cascadia Code",ui-monospace,Menlo,monospace';
  const SANS = '"Inter",-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif';

  /* Pre-rendered glow sprites: cheap bloom without shadowBlur */
  const makeGlow = (c) => {
    const s = document.createElement('canvas');
    s.width = s.height = 128;
    const g = s.getContext('2d');
    const gr = g.createRadialGradient(64, 64, 0, 64, 64, 64);
    gr.addColorStop(0, rgba(c, 1));
    gr.addColorStop(0.22, rgba(c, 0.5));
    gr.addColorStop(0.55, rgba(c, 0.12));
    gr.addColorStop(1, rgba(c, 0));
    g.fillStyle = gr;
    g.fillRect(0, 0, 128, 128);
    return s;
  };
  const GLOW = { sage: makeGlow(C.sage), amber: makeGlow(C.amber), red: makeGlow(C.red), white: makeGlow(C.white), blue: makeGlow(C.blue) };
  const glow = (ctx, key, x, y, r, a = 1) => {
    if (a <= 0.003 || r <= 0) return;
    ctx.globalAlpha = Math.min(1, a);
    ctx.drawImage(GLOW[key], x - r, y - r, r * 2, r * 2);
    ctx.globalAlpha = 1;
  };

  /* ---------------- drawing helpers ---------------- */
  const rr = (ctx, x, y, w, h, r) => {
    r = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  };
  const MINF = 7;
  const txt = (ctx, s, x, y, size, color, align = 'left', font = MONO, weight = 400) => {
    size = Math.max(size, MINF);
    ctx.font = `${weight} ${size}px ${font}`;
    ctx.fillStyle = color;
    ctx.textAlign = align;
    ctx.textBaseline = 'middle';
    ctx.fillText(s, x, y);
  };
  /* glass pill with text, centred on (x, y) unless align given */
  const pill = (ctx, s, x, y, size, fg, border, align = 'center', bg = 'rgba(12,13,17,0.86)') => {
    size = Math.max(size, MINF);
    ctx.font = `400 ${size}px ${MONO}`;
    const tw = ctx.measureText(s).width;
    const ph = size * 2.1, pw = tw + size * 1.8;
    let px = x - pw / 2;
    if (align === 'left') px = x;
    if (align === 'right') px = x - pw;
    rr(ctx, px, y - ph / 2, pw, ph, ph / 2);
    ctx.fillStyle = bg;
    ctx.fill();
    ctx.lineWidth = 1;
    ctx.strokeStyle = border;
    ctx.stroke();
    txt(ctx, s, px + pw / 2, y + 0.5, size, fg, 'center');
    return pw;
  };
  const fadeCanvas = (ctx, w, h, a) => {
    if (a >= 1) return;
    ctx.globalCompositeOperation = 'destination-out';
    ctx.fillStyle = `rgba(0,0,0,${1 - Math.max(0, a)})`;
    ctx.fillRect(0, 0, w, h);
    ctx.globalCompositeOperation = 'source-over';
  };
  const ambient = (ctx, w, h, x, y, r, key, a) => glow(ctx, key, x, y, r, a);

  /* ---------------- scene runtime ---------------- */
  class Surface {
    constructor(canvas) {
      this.c = canvas;
      this.ctx = canvas.getContext('2d');
      this.w = 0; this.h = 0; this.dirty = true;
      this.fit();
      if ('ResizeObserver' in window) new ResizeObserver(() => this.fit()).observe(canvas);
      else window.addEventListener('resize', () => this.fit());
    }
    fit() {
      const w = this.c.clientWidth, h = this.c.clientHeight;
      if (!w || !h) return;
      const dpr = Math.min(window.devicePixelRatio || 1, 1.75);
      this.c.width = Math.round(w * dpr);
      this.c.height = Math.round(h * dpr);
      this.w = w; this.h = h;
      this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      this.dirty = true;
    }
  }

  const scenes = [];
  const addScene = (canvas, opts) => {
    const s = Object.assign({ t: 0, playing: !reduce, visible: false, dirty: true }, opts);
    s.surface = new Surface(canvas);
    if (reduce && typeof opts.still === 'number') s.t = opts.still;
    scenes.push(s);
    if ('IntersectionObserver' in window) {
      new IntersectionObserver((es) => { s.visible = es[0].isIntersecting; if (s.visible) s.dirty = true; }, { threshold: 0 }).observe(canvas);
    } else s.visible = true;
    return s;
  };
  let lastNow = 0;
  const loop = (now) => {
    const dt = lastNow ? Math.min(0.05, (now - lastNow) / 1000) : 0;
    lastNow = now;
    for (const s of scenes) {
      const sf = s.surface;
      if (!s.visible || !sf.w) continue;
      if (s.playing) s.t = mod(s.t + dt, s.dur);
      if (s.playing || s.dirty || sf.dirty) {
        s.dirty = false; sf.dirty = false;
        sf.ctx.clearRect(0, 0, sf.w, sf.h);
        s.render(sf.ctx, sf.w, sf.h, s.t);
        if (s.onTime) s.onTime(s.t);
      }
    }
    requestAnimationFrame(loop);
    window.__motion = scenes;
  };

  /* ==========================================================================
     HERO — "Agent Loop": one task, five chapters, 16 seconds
     ========================================================================== */
  const HERO_DUR = 16;
  const HERO_CH = [
    { t: 0,    i: '01', title: '一句话，下达整个工程任务', sub: '自然语言就是指令：重构网关、拆分策略、跑通测试' },
    { t: 3.2,  i: '02', title: '只读调查，自动放行',       sub: 'repo_map 扫描符号图谱；读取与基线测试，无需打扰你' },
    { t: 6.4,  i: '03', title: '写入之前，必须由你批准',   sub: '规则层 → 任务范围层 → 权限档位层，固定顺序逐层裁决' },
    { t: 9.4,  i: '04', title: '拆分模块，逐轮快照',       sub: '新建 retry_policy.py；每次写入前自动建立 FileHistory 检查点' },
    { t: 12.4, i: '05', title: '回归验证全部通过',         sub: '24 项并发与重试用例全部通过，p99 延迟下降 57%' }
  ];
  const PROMPT = '将 gateway_engine.py 重构为有界异步背压调度器，拆分重试策略并跑通测试';
  const NODES = [
    ['gateway_engine.py', -18, 1], ['test_gateway.py', 28, 0.96], ['pyproject.toml', 72, 0.9],
    ['CODEPULSE.md', 118, 0.98], ['README.md', 160, 1], ['.codepulse/', 200, 0.92],
    ['metrics.py', 238, 1], ['health_probe.py', 282, 0.95], ['config.yaml', 322, 0.9]
  ];
  const RETRY = ['retry_policy.py', -52, 1];
  const CHECKPOINTS = [[4.2, '#01'], [6.2, '#02'], [9.6, '#03'], [13.4, '#04']];
  const RINGS = [86, 112, 138];
  const RING_LBL = [['L1 · 规则层', 'PASS'], ['L2 · 任务范围', 'IN SCOPE'], ['L3 · 权限档位', 'AWAIT']];

  const hr = rng(20261216);
  const STARS = Array.from({ length: 80 }, () => ({ x: hr(), y: hr(), p: hr() * 6.28, s: hr() }));
  const PARTS = Array.from({ length: 170 }, () => ({ x: hr(), y: hr(), d: hr(), s: 0.6 + hr() * 1.2, c: hr() > 0.7 }));

  /* packet radial distance from core, as a function of time */
  const packetS = (t, u, D) => {
    const R0 = 30 * u;
    if (t < 6.5) return R0;
    if (t < 6.85) return lerp(R0, RINGS[0] * u, eout(prog(t, 6.5, 6.85)));
    if (t < 7.15) return lerp(RINGS[0] * u, RINGS[1] * u, prog(t, 6.85, 7.15));
    if (t < 7.45) return lerp(RINGS[1] * u, (RINGS[2] - 7) * u, eout(prog(t, 7.15, 7.45)));
    if (t < 8.5) return (RINGS[2] - 7) * u + Math.sin(t * 34) * 0.7 * u;
    return lerp((RINGS[2] - 7) * u, D - 6 * u, eio(prog(t, 8.5, 9.05)));
  };

  const ecgShape = (v) => {
    if (v < 0.4) return 0;
    if (v < 0.45) return -(v - 0.4) / 0.05;
    if (v < 0.52) return -1 + ((v - 0.45) / 0.07) * 1.6;
    if (v < 0.58) return 0.6 - ((v - 0.52) / 0.06) * 0.6;
    return 0;
  };

  const heroRender = (ctx, w, h, t) => {
    const mobile = w < 640;
    const u = mobile ? w / 520 : h / 680;
    const cx = mobile ? w * 0.5 : w * 0.62, cy = mobile ? h * 0.57 : h * 0.46;
    const RX = (mobile ? 205 : 270) * u, RY = (mobile ? 170 : 200) * u;
    const F = (n, min) => Math.max(n * u, min);
    const R0 = 30 * u;

    /* star dust */
    for (const s of STARS) {
      const a = 0.05 + 0.22 * (0.5 + 0.5 * Math.sin(t * (0.6 + s.s) + s.p));
      ctx.fillStyle = rgba(C.ink, a);
      ctx.fillRect(s.x * w, s.y * h, 1.1 * u, 1.1 * u);
    }

    const nodePos = ([, deg, f]) => {
      const a = (deg * Math.PI) / 180;
      const x = cx + Math.cos(a) * RX * f, y = cy + Math.sin(a) * RY * f;
      return { x, y, pa: Math.atan2(y - cy, x - cx), right: Math.cos(a) >= 0 };
    };
    const P = NODES.map(nodePos);
    const G = P[0];
    const RP = nodePos(RETRY);

    const coreOn = t < 2.95 ? 0 : eback(prog(t, 2.95, 3.6));
    const e3 = prog(t, 6.4, 6.8) * (1 - prog(t, 9.5, 10.2));
    const e5 = prog(t, 12.4, 12.9);
    const phase = mod(t, 1.15);
    const spike = Math.exp(-Math.pow((phase - 0.1) / 0.05, 2));

    /* radar sweep timing */
    const beamT0 = 3.6, beamT1 = 6.0, turns = 1.08;
    const litAt = P.map((p) => beamT0 + (mod(p.pa + Math.PI / 2, Math.PI * 2) / (Math.PI * 2 * turns)) * (beamT1 - beamT0));
    const lit = P.map((p, i) => (i === 0 && t > 9.05 ? 1 : prog(t, litAt[i], litAt[i] + 0.35)));
    const nodeIn = P.map((p, i) => eout(prog(t, 3.3 + i * 0.05, 3.85 + i * 0.05)));

    /* ambient bloom behind the core */
    ambient(ctx, w, h, cx, cy, 320 * u, 'sage', 0.10 * Math.min(1, coreOn) + 0.04);

    /* links core → nodes, with read data flowing home */
    ctx.lineWidth = 1 * u;
    P.forEach((p, i) => {
      const dim = i === 0 ? 1 : 1 - 0.8 * e3;
      const a = 0.16 * lit[i] * nodeIn[i] * dim;
      if (a > 0.003) {
        const g = ctx.createLinearGradient(cx, cy, p.x, p.y);
        g.addColorStop(0, rgba(C.sage, 0));
        g.addColorStop(1, rgba(C.sage, a * 2.2));
        ctx.strokeStyle = g;
        ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(p.x, p.y); ctx.stroke();
      }
      const tl = litAt[i];
      if (t > tl && t < tl + 1.05) {
        const q = eio(prog(t, tl, tl + 1.05));
        const x = lerp(p.x, cx, q), y = lerp(p.y, cy, q);
        glow(ctx, 'sage', x, y, 9 * u, 0.85 * (1 - q * 0.4));
      }
    });

    /* retry node links (chapter 4+) */
    const rIn = prog(t, 9.45, 9.7);
    const rPos = eback(prog(t, 9.5, 10.4));
    const rx = lerp(G.x, RP.x, rPos), ry = lerp(G.y, RP.y, rPos);
    if (rIn > 0) {
      ctx.save();
      ctx.setLineDash([3 * u, 4 * u]);
      ctx.lineDashOffset = -t * 14 * u;
      ctx.strokeStyle = rgba(C.sageB, 0.45 * rIn);
      ctx.beginPath(); ctx.moveTo(G.x, G.y); ctx.lineTo(rx, ry); ctx.stroke();
      ctx.restore();
      ctx.strokeStyle = rgba(C.sage, 0.14 * rIn);
      ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(rx, ry); ctx.stroke();
    }

    /* the three permission rings */
    const ringsA = t < 3.3 ? 0 : (prog(t, 3.3, 4.3) * 0.42 + e3 * 0.58) * (1 - 0.6 * e5);
    if (ringsA > 0) {
      RINGS.forEach((rad, i) => {
        const r = rad * u;
        ctx.save();
        ctx.lineWidth = (i === 2 ? 1.5 : 1) * u;
        ctx.setLineDash(i === 0 ? [] : i === 1 ? [3 * u, 5 * u] : [1 * u, 4 * u]);
        ctx.lineDashOffset = t * 7 * u * (i % 2 ? -1 : 1);
        ctx.strokeStyle = rgba(C.ink, 0.22 * ringsA);
        ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.stroke();
        ctx.restore();

        let ok = 0, warn = 0;
        if (i === 0) ok = bell(t, 6.85, 0.3);
        if (i === 1) ok = bell(t, 7.15, 0.3);
        if (i === 2) {
          warn = prog(t, 7.4, 7.5) * (1 - prog(t, 8.5, 8.62)) * (0.55 + 0.45 * Math.sin(t * 9));
          ok = bell(t, 8.55, 0.32);
        }
        const flash = (col, a) => {
          if (a < 0.01) return;
          ctx.lineWidth = 2.2 * u;
          ctx.strokeStyle = rgba(col, a * 0.9);
          ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.stroke();
          ctx.lineWidth = 7 * u;
          ctx.strokeStyle = rgba(col, a * 0.12);
          ctx.stroke();
        };
        flash(C.sage, ok);
        flash(C.amber, warn);

        /* stacked labels above the core */
        if (e3 > 0.01) {
          const ly = cy - r;
          let status = RING_LBL[i][1], col = C.sage;
          let sa = 0;
          if (i === 0) sa = prog(t, 6.85, 7.0);
          if (i === 1) sa = prog(t, 7.15, 7.3);
          if (i === 2) {
            sa = prog(t, 7.45, 7.6);
            if (t < 8.5) col = C.amber; else status = 'APPROVED';
          }
          const label = sa > 0 ? `${RING_LBL[i][0]}  ${status}` : RING_LBL[i][0];
          pill(ctx, label, cx, ly, F(8.6, 7.5), rgba(sa > 0 ? col : C.ink, (sa > 0 ? 0.95 : 0.55) * e3), rgba(sa > 0 ? col : C.ink, (sa > 0 ? 0.45 : 0.14) * e3), 'center', `rgba(10,11,14,${0.88 * e3})`);
        }
      });
    }

    /* radar wedge */
    if (t > beamT0 - 0.1 && t < beamT1 + 0.45) {
      const ra = prog(t, beamT0 - 0.1, beamT0 + 0.2) * (1 - prog(t, beamT1, beamT1 + 0.45));
      const beam = -Math.PI / 2 + prog(t, beamT0, beamT1) * Math.PI * 2 * turns;
      const R = (mobile ? 200 : 285) * u;
      if (ctx.createConicGradient) {
        const span = 0.95;
        const g = ctx.createConicGradient(beam - span, cx, cy);
        const k = span / (Math.PI * 2);
        g.addColorStop(0, rgba(C.sage, 0));
        g.addColorStop(k * 0.999, rgba(C.sage, 0.2 * ra));
        g.addColorStop(k, rgba(C.sage, 0));
        g.addColorStop(1, rgba(C.sage, 0));
        ctx.fillStyle = g;
        ctx.beginPath(); ctx.arc(cx, cy, R, 0, Math.PI * 2); ctx.fill();
      }
      const lg = ctx.createLinearGradient(cx, cy, cx + Math.cos(beam) * R, cy + Math.sin(beam) * R);
      lg.addColorStop(0, rgba(C.sageB, 0.7 * ra));
      lg.addColorStop(1, rgba(C.sageB, 0));
      ctx.strokeStyle = lg;
      ctx.lineWidth = 1.2 * u;
      ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(cx + Math.cos(beam) * R, cy + Math.sin(beam) * R); ctx.stroke();
    }

    /* file constellation */
    const drawNode = (x, y, name, right, a, l, accent) => {
      if (a <= 0.01) return;
      if (l > 0) glow(ctx, accent === 'amber' ? 'amber' : 'sage', x, y, 16 * u, 0.4 * l * a);
      ctx.beginPath(); ctx.arc(x, y, 4.2 * u, 0, Math.PI * 2);
      ctx.fillStyle = `rgba(8,9,12,${a})`; ctx.fill();
      ctx.lineWidth = 1.1 * u;
      ctx.strokeStyle = l > 0 ? rgba(accent === 'amber' ? C.amber : C.sage, (0.5 + 0.5 * l) * a) : rgba(C.ink, 0.4 * a);
      ctx.stroke();
      if (l > 0) {
        ctx.beginPath(); ctx.arc(x, y, 1.8 * u, 0, Math.PI * 2);
        ctx.fillStyle = rgba(accent === 'amber' ? C.amber : C.sageB, l * a); ctx.fill();
      }
      if (name) {
        const fs = F(10.5, 8.5);
        ctx.font = `400 ${Math.max(fs, MINF)}px ${MONO}`;
        const tw = ctx.measureText(name).width;
        if (right && x + 11 * u + tw > w - 8) right = false;
        else if (!right && x - 11 * u - tw < 8) right = true;
        txt(ctx, name, x + (right ? 11 : -11) * u, y, fs, rgba(C.ink, (0.38 + 0.47 * l) * a), right ? 'left' : 'right');
      }
    };
    const KEY = new Set(['gateway_engine.py', 'test_gateway.py', 'CODEPULSE.md']);
    const lbl = (n) => (!mobile || KEY.has(n) ? n : '');
    P.forEach((p, i) => {
      const dim = i === 0 ? 1 : 1 - 0.68 * e3;
      const target = i === 0 && t > 6.45 && t < 9.1;
      drawNode(p.x, p.y, lbl(NODES[i][0]), p.right, nodeIn[i] * dim, target ? 1 : lit[i], target ? 'amber' : 'sage');
      if (target) {
        const pr = (9 + 5 * mod(t * 1.4, 1)) * u;
        ctx.strokeStyle = rgba(C.amber, 0.5 * (1 - mod(t * 1.4, 1)));
        ctx.lineWidth = 1 * u;
        ctx.beginPath(); ctx.arc(p.x, p.y, pr, 0, Math.PI * 2); ctx.stroke();
      }
    });
    if (rIn > 0) drawNode(rx, ry, RETRY[0], true, rIn, 1, 'sage');

    /* diff badges after the split */
    const bA = prog(t, 9.7, 10.0);
    if (bA > 0) {
      txt(ctx, 'M  +28 −14', G.x + 11 * u, G.y + F(14, 12), F(9, 7.5), rgba(C.amber, 0.85 * bA), 'left');
      txt(ctx, 'A  +16', rx + 11 * u, ry + F(14, 12), F(9, 7.5), rgba(C.sageB, 0.85 * bA), 'left');
    }
    glow(ctx, 'white', G.x, G.y, 46 * u, 0.9 * bell(t, 9.1, 0.22));

    /* write packet travelling through the gate */
    if (t > 6.5 && t < 9.08) {
      const D = Math.hypot(G.x - cx, G.y - cy);
      const dx = (G.x - cx) / D, dy = (G.y - cy) / D;
      const col = t < 8.5 ? 'amber' : 'sage';
      for (let k = 6; k >= 1; k--) {
        const sk = packetS(t - k * 0.035, u, D);
        glow(ctx, col, cx + dx * sk, cy + dy * sk, (7 - k * 0.6) * u, 0.45 * (1 - k / 7));
      }
      const s = packetS(t, u, D);
      const x = cx + dx * s, y = cy + dy * s;
      glow(ctx, col, x, y, 22 * u, 0.9);
      ctx.save();
      ctx.translate(x, y);
      ctx.rotate(Math.atan2(dy, dx) + Math.PI / 4);
      ctx.fillStyle = t < 8.5 ? rgba(C.amber, 1) : rgba(C.sageB, 1);
      ctx.fillRect(-4 * u, -4 * u, 8 * u, 8 * u);
      ctx.restore();
    }

    /* shockwaves */
    [[3.0, C.sage, 270, 0.55], [9.1, C.white, 90, 0.5], [14.35, C.sage, 230, 0.5]].forEach(([t0, col, maxR, a0]) => {
      const p = prog(t, t0, t0 + 1.1);
      if (p <= 0 || p >= 1) return;
      ctx.lineWidth = 1.2 * u;
      ctx.strokeStyle = rgba(col, (1 - p) * a0);
      ctx.beginPath(); ctx.arc(t0 === 9.1 ? G.x : cx, t0 === 9.1 ? G.y : cy, lerp(R0, maxR * u, eout(p)), 0, Math.PI * 2); ctx.stroke();
    });

    /* test ring (chapter 5) */
    if (e5 > 0) {
      const tr = 52 * u;
      for (let i = 0; i < 24; i++) {
        const a = -Math.PI / 2 + (i / 24) * Math.PI * 2;
        const on = t >= 12.7 + i * 0.065;
        ctx.strokeStyle = on ? rgba(C.sageB, 0.95 * e5) : rgba(C.ink, 0.14 * e5);
        ctx.lineWidth = 2 * u;
        ctx.lineCap = 'round';
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(a) * tr, cy + Math.sin(a) * tr);
        ctx.lineTo(cx + Math.cos(a) * (tr + 7 * u), cy + Math.sin(a) * (tr + 7 * u));
        ctx.stroke();
      }
      ctx.lineCap = 'butt';
      const done = prog(t, 14.3, 14.6);
      txt(ctx, done > 0 ? 'ALL TESTS PASSED' : 'RUNNING TESTS', cx, cy + tr + F(24, 18), F(9, 7.5), rgba(done > 0 ? C.sageB : C.ink, 0.75 * e5), 'center');
    }

    /* the pulse core */
    if (coreOn > 0) {
      const r = R0 * coreOn * (1 + 0.07 * spike);
      glow(ctx, 'sage', cx, cy, r * 4.4, 0.55 * Math.min(1, coreOn) * (0.85 + 0.15 * spike));
      const g = ctx.createRadialGradient(cx - r * 0.3, cy - r * 0.35, r * 0.05, cx, cy, r);
      g.addColorStop(0, 'rgba(255,255,255,0.97)');
      g.addColorStop(0.38, rgba(C.sageB, 0.92));
      g.addColorStop(0.82, rgba(C.sage, 0.6));
      g.addColorStop(1, rgba(C.sage, 0.18));
      ctx.fillStyle = g;
      ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.fill();
      ctx.strokeStyle = rgba(C.ink, 0.22 * Math.min(1, coreOn));
      ctx.lineWidth = 0.8 * u;
      ctx.beginPath(); ctx.arc(cx, cy, r * 1.38, 0, Math.PI * 2); ctx.stroke();

      if (t > 12.6) {
        const n = clamp(Math.floor((t - 12.7) / 0.065) + 1, 0, 24);
        txt(ctx, String(n), cx, cy + 1 * u, 17 * u, 'rgba(6,24,14,0.92)', 'center', SANS, 650);
      } else {
        /* heartbeat glyph inside the core */
        const pts = [[-0.62, 0], [-0.22, 0], [-0.1, -0.42], [0.03, 0.46], [0.14, -0.18], [0.24, 0], [0.62, 0]];
        ctx.strokeStyle = 'rgba(6,24,14,0.72)';
        ctx.lineWidth = 1.6 * u;
        ctx.lineJoin = 'round';
        ctx.beginPath();
        pts.forEach(([px, py], k) => {
          const X = cx + px * r, Y = cy + py * r * (0.75 + 0.5 * spike);
          if (k) ctx.lineTo(X, Y); else ctx.moveTo(X, Y);
        });
        ctx.stroke();
      }
    }

    /* prompt → particles → core */
    if (t > 2.4 && t < 3.3) {
      const bw = mobile ? w * 0.8 : w * 0.4, bh = (mobile ? 90 : 64) * u;
      for (const p of PARTS) {
        const st = 2.45 + p.d * 0.4;
        const q = prog(t, st, st + 0.5);
        if (q <= 0 || q >= 1) continue;
        const e = eio(q);
        const sx = cx + (p.x - 0.5) * bw, sy = cy + (p.y - 0.5) * bh;
        const sw = Math.sin(e * Math.PI);
        const x = lerp(sx, cx, e) + sw * (sy - cy) * 0.9;
        const y = lerp(sy, cy, e) - sw * (sx - cx) * 0.18;
        const a = prog(q, 0, 0.12) * (1 - e * 0.4);
        glow(ctx, p.c ? 'white' : 'sage', x, y, 5 * u * p.s, 0.8 * a);
      }
    }

    /* FileHistory heartbeat timeline */
    const ty = h * 0.925, x0 = mobile ? w * 0.08 : w * 0.36, x1 = mobile ? w * 0.92 : w * 0.955;
    const xp = lerp(x0, x1, t / HERO_DUR);
    txt(ctx, 'FILEHISTORY  ·  CHECKPOINTS', x0, ty - F(15, 13), F(8.5, 7), rgba(C.ink, 0.32), 'left');
    ctx.strokeStyle = rgba(C.ink, 0.1);
    ctx.lineWidth = 1 * u;
    ctx.beginPath(); ctx.moveTo(xp, ty); ctx.lineTo(x1, ty); ctx.stroke();
    const cpx = CHECKPOINTS.map(([tc]) => lerp(x0, x1, tc / HERO_DUR));
    const period = 30 * u;
    ctx.beginPath();
    for (let x = x0; x <= xp; x += 1.5) {
      const near = cpx.reduce((m, c) => Math.max(m, bell(x, c, 9 * u)), 0);
      const amp = (2.4 + 9 * near) * u;
      const y = ty + ecgShape(mod(x - x0, period) / period) * amp;
      if (x === x0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    const tg = ctx.createLinearGradient(x0, 0, xp, 0);
    tg.addColorStop(0, rgba(C.sage, 0.05));
    tg.addColorStop(1, rgba(C.sageB, 0.85));
    ctx.strokeStyle = tg;
    ctx.lineWidth = 1.3 * u;
    ctx.stroke();
    glow(ctx, 'sage', xp, ty, 12 * u, 0.9);
    CHECKPOINTS.forEach(([tc, label], k) => {
      const x = cpx[k];
      const on = t >= tc;
      const drop = on ? eout(prog(t, tc, tc + 0.45)) : 0;
      ctx.save();
      ctx.translate(x, ty - (1 - drop) * 14 * u - 9 * u);
      ctx.rotate(Math.PI / 4);
      if (on) { ctx.fillStyle = rgba(C.sageB, drop); ctx.fillRect(-3 * u, -3 * u, 6 * u, 6 * u); }
      else { ctx.strokeStyle = rgba(C.ink, 0.18); ctx.lineWidth = 1 * u; ctx.strokeRect(-3 * u, -3 * u, 6 * u, 6 * u); }
      ctx.restore();
      txt(ctx, label, x, ty + F(13, 11), F(8.5, 7), rgba(on ? C.sageB : C.ink, on ? 0.75 : 0.22), 'center');
    });

    fadeCanvas(ctx, w, h, Math.min(prog(t, 0, 0.4), 1 - prog(t, 15.4, 16)));
  };

  /* ---------------- hero DOM orchestration ---------------- */
  const CONSOLE = [
    [0, 3.2, [[0.3, 'dim', '›', '本地工作区', '~/StreamFlow'], [0.6, 'dim', '›', '模型', 'DeepSeek-R1 · 默认权限']]],
    [3.2, 6.4, [[3.7, '', '✓', 'repo_map', '18 个符号 · 0.3s'], [4.6, '', '✓', 'read', 'gateway_engine.py · L1–16'], [5.5, '', '✓', 'unittest', '基线 p99 = 142ms']]],
    [6.4, 9.4, [[6.6, 'warn', '○', 'edit', 'gateway_engine.py  +28 −14'], [6.9, 'warn', '○', 'create', 'retry_policy.py  +16'], [7.5, 'warn', '⏸', 'L3', '等待本机授权…'], [8.55, '', '✓', '已批准', '本次写入 · 检查点 #03']]],
    [9.4, 12.4, [[9.6, 'head', '◆', 'retry_policy.py', 'A  +16'], [9.9, 'add', '+', 'async def', 'retry_async(fn, *args):'], [10.25, 'add', '+', '  delay =', 'base * 2 ** attempt'], [10.6, 'add', '+', '  await', 'asyncio.sleep(delay)'], [11.05, 'head', '◆', 'gateway_engine.py', 'M  +28 −14']]],
    [12.4, 16, [[13.0, '', '✓', 'unittest', '24 passed · 1.42s'], [13.8, '', '◆', 'p99', '142ms → 61ms  ▼57%'], [14.5, '', '✓', 'git diff', '--stat · 2 files changed']]]
  ];

  const initHero = () => {
    const canvas = document.getElementById('ps-canvas');
    if (!canvas) return;
    const stage = document.getElementById('pulse-stage');
    const promptEl = document.getElementById('ps-prompt');
    const promptText = document.getElementById('ps-prompt-text');
    const consoleEl = document.getElementById('ps-console');
    const approve = document.getElementById('ps-approve');
    const approveBtn = document.getElementById('ps-approve-btn');
    const atType = document.getElementById('at-type');
    const atNum = document.getElementById('at-num');
    const atTitle = document.getElementById('at-title');
    const atSub = document.getElementById('at-sub');
    const progEl = document.getElementById('at-progress');
    const timeEl = document.getElementById('video-time');
    const playBtn = document.getElementById('flow-play-btn');
    const stepBtns = [...document.querySelectorAll('#stage-steps .stage-step')];
    const stepTimes = stepBtns.map((b) => parseFloat(b.dataset.t || '0'));

    /* build console groups once */
    const groups = CONSOLE.map(([g0, g1, lines]) => {
      const el = document.createElement('div');
      el.className = 'ps-group';
      const ls = lines.map(([lt, cls, icon, key, val]) => {
        const line = document.createElement('div');
        line.className = 'ps-line ' + cls;
        line.innerHTML = `<b>${icon}</b><span class="k">${key}</span><span class="v">${val}</span>`;
        el.appendChild(line);
        return { lt, el: line, on: false };
      });
      consoleEl?.appendChild(el);
      return { g0, g1, el, ls, on: false };
    });

    let chCur = -1, chTimer = null, typed = -1;
    const fmt = (s) => Math.floor(s / 60) + ':' + String(Math.floor(s % 60)).padStart(2, '0');
    const toggle = (el, cls, on) => { if (el && el.classList.contains(cls) !== on) el.classList.toggle(cls, on); };

    const onTime = (t) => {
      /* chapter typography */
      let ci = 0;
      for (let i = 0; i < HERO_CH.length; i++) if (t >= HERO_CH[i].t) ci = i;
      if (ci !== chCur) {
        const first = chCur === -1;
        chCur = ci;
        const c = HERO_CH[ci];
        clearTimeout(chTimer);
        const apply = () => {
          atNum.textContent = c.i; atTitle.textContent = c.title; atSub.textContent = c.sub;
          requestAnimationFrame(() => atType.classList.remove('swap'));
        };
        if (first || reduce) apply();
        else { atType.classList.add('swap'); chTimer = setTimeout(apply, 210); }
      }

      /* prompt typing & dissolve */
      const n = Math.floor(prog(t, 0.35, 2.2) * PROMPT.length);
      if (n !== typed) { typed = n; promptText.textContent = PROMPT.slice(0, n); }
      toggle(promptEl, 'on', t > 0.15 && t < 3.0);
      toggle(promptEl, 'dissolve', t >= 2.45);

      /* console */
      groups.forEach((g) => {
        toggle(g.el, 'on', t >= g.g0 && t < g.g1 - 0.22);
        g.ls.forEach((l) => toggle(l.el, 'on', t >= l.lt));
      });

      /* approval card */
      toggle(approve, 'on', t >= 7.5 && t < 9.05);
      toggle(approve, 'press', t >= 8.28 && t < 8.48);
      toggle(approve, 'ok', t >= 8.5);
      if (approveBtn) {
        const label = t >= 8.5 ? '✓ 已批准' : '允许本次';
        if (approveBtn.textContent !== label) approveBtn.textContent = label;
      }

      /* timeline UI */
      if (progEl) progEl.style.setProperty('--p', (t / HERO_DUR).toFixed(4));
      if (timeEl) timeEl.textContent = `${fmt(t)} / ${fmt(HERO_DUR)}`;
      let idx = 0;
      for (let i = 0; i < stepTimes.length; i++) if (t + 0.02 >= stepTimes[i]) idx = i;
      stepBtns.forEach((b, i) => {
        const s0 = stepTimes[i], s1 = i + 1 < stepTimes.length ? stepTimes[i + 1] : HERO_DUR;
        b.style.setProperty('--seg', prog(t, s0, s1).toFixed(4));
        toggle(b, 'is-current', i === idx);
        toggle(b, 'is-done', i < idx);
      });
    };

    const scene = addScene(canvas, { dur: HERO_DUR, render: heroRender, onTime, still: 8.0 });

    const setPlayUI = () => {
      if (!playBtn) return;
      playBtn.classList.toggle('paused', !scene.playing);
      playBtn.setAttribute('aria-pressed', scene.playing ? 'true' : 'false');
      playBtn.querySelector('span').textContent = scene.playing ? '实时渲染中' : '已暂停';
    };
    setPlayUI();
    const togglePlay = () => { scene.playing = !scene.playing; scene.dirty = true; setPlayUI(); };
    playBtn?.addEventListener('click', togglePlay);
    stage?.addEventListener('click', togglePlay);
    stepBtns.forEach((b) => b.addEventListener('click', () => { scene.t = parseFloat(b.dataset.t || '0') + 0.001; scene.dirty = true; }));
    onTime(scene.t);

    /* pointer parallax on DOM layers */
    if (stage && finePointer && !reduce) {
      stage.addEventListener('pointermove', (e) => {
        const r = stage.getBoundingClientRect();
        stage.style.setProperty('--px', (((e.clientX - r.left) / r.width) * 2 - 1).toFixed(3));
        stage.style.setProperty('--py', (((e.clientY - r.top) / r.height) * 2 - 1).toFixed(3));
      });
      stage.addEventListener('pointerleave', () => { stage.style.setProperty('--px', '0'); stage.style.setProperty('--py', '0'); });
    }

    /* scroll-driven 3D landing */
    const tilt = document.getElementById('stage-tilt');
    if (tilt && !reduce) {
      let tick = false;
      const sync = () => {
        tick = false;
        const vh = window.innerHeight;
        const r = tilt.getBoundingClientRect();
        const e = 1 - Math.pow(1 - clamp((vh - r.top) / (vh * 0.8)), 2.2);
        tilt.style.setProperty('--tilt', (16 * (1 - e)).toFixed(2) + 'deg');
        tilt.style.setProperty('--tscale', (0.9 + 0.1 * e).toFixed(4));
      };
      window.addEventListener('scroll', () => { if (!tick) { tick = true; requestAnimationFrame(sync); } }, { passive: true });
      window.addEventListener('resize', sync);
      sync();
    }
  };

  /* ==========================================================================
     THEATER 01 — Permission pipeline: three glass layers, three fates
     ========================================================================== */
  const gateRender = (ctx, w, h, t) => {
    const u = h / 400;
    ambient(ctx, w, h, w * 0.5, h * 0.5, w * 0.55, 'sage', 0.08);
    const SL = [0.34, 0.5, 0.66].map((f) => f * w);
    const top = h * 0.24, bot = h * 0.82, sk = 14 * u;
    const lanes = [0.39, 0.54, 0.69].map((f) => f * h);
    const xA = w * 0.1, xD = w * 0.9;

    txt(ctx, 'PERMISSION PIPELINE  ·  固定顺序逐层裁决', 18 * u, 20 * u, 8.5 * u, rgba(C.ink, 0.38));

    /* lane guides */
    ctx.save();
    ctx.setLineDash([2 * u, 6 * u]);
    ctx.strokeStyle = rgba(C.ink, 0.07);
    ctx.lineWidth = 1 * u;
    lanes.forEach((y) => { ctx.beginPath(); ctx.moveTo(xA, y); ctx.lineTo(xD, y); ctx.stroke(); });
    ctx.restore();

    /* source: agent */
    const ay = lanes[1];
    glow(ctx, 'sage', xA, ay, 34 * u, 0.5);
    ctx.fillStyle = rgba(C.sageB, 0.95);
    ctx.beginPath(); ctx.arc(xA, ay, 7 * u, 0, Math.PI * 2); ctx.fill();
    txt(ctx, 'AGENT', xA, ay + 22 * u, 8.5 * u, rgba(C.ink, 0.45), 'center');

    /* sink: disk */
    const dx = xD, dy = lanes[1];
    for (let k = 2; k >= 0; k--) {
      const yy = dy - 10 * u + k * 9 * u;
      ctx.beginPath(); ctx.ellipse(dx, yy, 15 * u, 5 * u, 0, 0, Math.PI * 2);
      ctx.fillStyle = 'rgba(14,15,19,1)'; ctx.fill();
      ctx.strokeStyle = rgba(C.ink, 0.28); ctx.lineWidth = 1 * u; ctx.stroke();
    }
    txt(ctx, 'DISK · OS', dx, dy + 26 * u, 8.5 * u, rgba(C.ink, 0.45), 'center');

    /* contact flashes: [slab, lane, time, colour] */
    const T2c = (i) => 1.4 + ((SL[i] - xA) / (SL[2] - 12 * u - xA)) * 1.8;
    const T1c = (i) => 0.4 + ((SL[i] - xA) / (xD - xA)) * 2.4;
    const T3c = 2.6 + ((SL[0] - xA) / (SL[1] - 12 * u - xA)) * 1.6;
    const flashes = [
      [0, 0, T1c(0), C.sage], [1, 0, T1c(1), C.sage], [2, 0, T1c(2), C.sage],
      [0, 1, T2c(0), C.sage], [1, 1, T2c(1), C.sage], [2, 1, 4.9, C.sage],
      [0, 2, T3c, C.sage], [1, 2, 4.2, C.red]
    ];

    /* glass slabs */
    const NAMES = [['L1', '规则层', 'deny > allow'], ['L2', '任务范围层', 'scope · src/gates.py'], ['L3', '权限档位层', '默认权限 · 写入需批准']];
    SL.forEach((x, i) => {
      ctx.beginPath();
      ctx.moveTo(x + 5 * u, top); ctx.lineTo(x + 5 * u + sk, top - 9 * u);
      ctx.lineTo(x + 5 * u + sk, bot - 9 * u); ctx.lineTo(x + 5 * u, bot); ctx.closePath();
      ctx.fillStyle = rgba(C.ink, 0.03); ctx.fill();
      ctx.strokeStyle = rgba(C.ink, 0.1); ctx.lineWidth = 1 * u; ctx.stroke();
      const g = ctx.createLinearGradient(0, top, 0, bot);
      g.addColorStop(0, rgba(C.ink, 0.12)); g.addColorStop(0.5, rgba(C.ink, 0.04)); g.addColorStop(1, rgba(C.ink, 0.09));
      ctx.fillStyle = g;
      ctx.fillRect(x - 5 * u, top, 10 * u, bot - top);
      ctx.strokeStyle = rgba(C.ink, 0.2);
      ctx.strokeRect(x - 5 * u, top, 10 * u, bot - top);
      ctx.beginPath(); ctx.moveTo(x - 5 * u, top); ctx.lineTo(x - 5 * u + sk, top - 9 * u); ctx.lineTo(x + 5 * u + sk, top - 9 * u); ctx.lineTo(x + 5 * u, top); ctx.closePath();
      ctx.fillStyle = rgba(C.ink, 0.08); ctx.fill();

      txt(ctx, NAMES[i][0], x + sk / 2, top - 40 * u, 8.5 * u, rgba(C.sage, 0.9), 'center');
      txt(ctx, NAMES[i][1], x + sk / 2, top - 25 * u, 11.5 * u, rgba(C.ink, 0.86), 'center', SANS, 520);
      if (w > 520) txt(ctx, NAMES[i][2], x, bot + 15 * u, 8 * u, rgba(C.ink, 0.38), 'center');
    });
    flashes.forEach(([i, l, tc, col]) => {
      const f = bell(t, tc, 0.2);
      if (f < 0.01) return;
      const x = SL[i], y = lanes[l];
      glow(ctx, col === C.red ? 'red' : 'sage', x, y, 30 * u, 0.7 * f);
      ctx.fillStyle = rgba(col, 0.85 * f);
      ctx.fillRect(x - 5 * u, y - 15 * u, 10 * u, 30 * u);
    });
    /* L3 hold: amber breathing bar */
    const hold = prog(t, 3.2, 3.3) * (1 - prog(t, 4.85, 4.95));
    if (hold > 0) {
      const a = hold * (0.55 + 0.45 * Math.sin(t * 9));
      glow(ctx, 'amber', SL[2], lanes[1], 30 * u, 0.6 * a);
      ctx.fillStyle = rgba(C.amber, 0.8 * a);
      ctx.fillRect(SL[2] - 5 * u, lanes[1] - 15 * u, 10 * u, 30 * u);
    }

    /* tokens */
    const token = (x, y, col, glowKey, label, a, labelCol) => {
      if (a <= 0.01) return;
      glow(ctx, glowKey, x, y, 18 * u, 0.75 * a);
      ctx.fillStyle = rgba(col, a);
      ctx.beginPath(); ctx.arc(x, y, 4.5 * u, 0, Math.PI * 2); ctx.fill();
      ctx.globalAlpha = a;
      pill(ctx, label, x, y - 16 * u, 8.2 * u, rgba(labelCol || col, 0.95), rgba(col, 0.4));
      ctx.globalAlpha = 1;
    };

    /* T1 — read: passes everything */
    {
      const a = prog(t, 0.4, 0.6) * (1 - prog(t, 2.8, 3.2));
      const x = lerp(xA, xD, prog(t, 0.4, 2.8));
      token(x, lanes[0], C.sageB, 'sage', 'read src/gates.py', a);
      const la = prog(t, 2.8, 3.1) * (1 - prog(t, 8.2, 8.6));
      if (la > 0) txt(ctx, '✓ 只读调查 · 自动放行', xD - 22 * u, lanes[0], 9 * u, rgba(C.sageB, 0.9 * la), 'right');
    }

    /* T2 — write: held at L3 until approved */
    {
      const a = prog(t, 1.4, 1.6) * (1 - prog(t, 6.2, 6.6));
      let x;
      if (t < 3.2) x = lerp(xA, SL[2] - 12 * u, prog(t, 1.4, 3.2));
      else if (t < 5.0) x = SL[2] - 12 * u + Math.sin(t * 30) * 0.6 * u;
      else x = lerp(SL[2] - 12 * u, xD, eio(prog(t, 5.0, 6.2)));
      const ok = t >= 4.85;
      token(x, lanes[1], ok ? C.sageB : C.amber, ok ? 'sage' : 'amber', 'edit src/gates.py  +4 −2', a);
      const ba = prog(t, 3.35, 3.6) * (1 - prog(t, 6.0, 6.3));
      if (ba > 0) {
        ctx.globalAlpha = ba;
        const by = lanes[1] - 40 * u;
        if (!ok) {
          const pw = pill(ctx, '允许执行 编辑？  ⏎ 允许本次', SL[2], by, 8.6 * u, rgba(C.amber, 0.95), rgba(C.amber, 0.5));
          if (t > 4.55) {
            const p = prog(t, 4.55, 4.85);
            ctx.strokeStyle = rgba(C.amber, (1 - p) * 0.8);
            ctx.lineWidth = 1.2 * u;
            rr(ctx, SL[2] - pw / 2 - p * 6 * u, by - 9 * u - p * 6 * u, pw + p * 12 * u, 18 * u + p * 12 * u, 12 * u);
            ctx.stroke();
          }
        } else pill(ctx, '✓ 已批准 · 检查点 #04', SL[2], by, 8.6 * u, rgba(C.sageB, 0.95), rgba(C.sage, 0.5));
        ctx.globalAlpha = 1;
      }
      const la = prog(t, 6.2, 6.5) * (1 - prog(t, 8.2, 8.6));
      if (la > 0) txt(ctx, '✓ 已写入 · 可 /rewind', xD - 22 * u, lanes[1] - 2 * u, 9 * u, rgba(C.sageB, 0.9 * la), 'right');
    }

    /* T3 — out-of-scope write: blocked at L2 */
    {
      const blocked = t >= 4.2;
      let x, a;
      if (!blocked) { x = lerp(xA, SL[1] - 12 * u, prog(t, 2.6, 4.2)); a = prog(t, 2.6, 2.8); }
      else { x = SL[1] - 12 * u - eout(prog(t, 4.2, 4.9)) * 44 * u; a = 1 - prog(t, 4.6, 5.6); }
      token(x, lanes[2], blocked ? C.red : C.ink, blocked ? 'red' : 'white', 'edit src/billing.py', a, blocked ? C.red : C.ink);
      const sp = prog(t, 4.2, 5.0);
      if (sp > 0 && sp < 1) {
        for (let k = 0; k < 10; k++) {
          const ang = Math.PI * (0.62 + (k / 9) * 0.76);
          const d = eout(sp) * (18 + (k % 3) * 9) * u;
          ctx.fillStyle = rgba(C.red, 1 - sp);
          ctx.fillRect(SL[1] - 6 * u + Math.cos(ang) * d, lanes[2] + Math.sin(ang) * d, 2 * u, 2 * u);
        }
      }
      const la = prog(t, 4.3, 4.6) * (1 - prog(t, 8.2, 8.6));
      if (la > 0) txt(ctx, '✕ 超出本轮任务范围 · 已阻断', SL[1] + 22 * u, lanes[2], 9 * u, rgba(C.red, 0.9 * la), 'left');
    }

    fadeCanvas(ctx, w, h, Math.min(prog(t, 0, 0.3), 1 - prog(t, 8.5, 9)));
  };

  /* ==========================================================================
     THEATER 02 — Time-travel: snapshot deck + /rewind
     ========================================================================== */
  const CARDS = [
    { name: 'gateway.py', tag: 'T-2 · 基线', lines: [['ctx', 'class StreamGateway:'], ['ctx', '  async def handle(self, req):'], ['ctx', '    conn = await self._acquire()'], ['ctx', '    route = self._match(req.path)'], ['ctx', '    return await self._fwd(conn, req)']] },
    { name: 'router.py', tag: 'T-1 · 拆分路由  +18 −6', lines: [['del', '-   route = self._match(req.path)'], ['add', '+   route = self.router.resolve(path)'], ['add', '+   async with self.pool.lease() as c:'], ['ctx', '      return await self._fwd(c, req)'], ['add', '+ class AsyncRouter: ...']] },
    { name: 'limiter.py', tag: 'T0 · 并发限流  +24 −2', lines: [['add', '+ class TokenBucketLimiter:'], ['add', '+   async def acquire(self, key):'], ['add', '+     return await self._bucket.take(key)'], ['del', '-   # TODO: no rate limiting'], ['ctx', '    # pytest → 24 passed']] }
  ];
  const CARD_IN = [0.3, 1.6, 3.2];
  const rwr = rng(77);
  const DUST = Array.from({ length: 46 }, () => ({ x: rwr(), y: rwr(), v: 0.5 + rwr(), d: rwr() * 0.5 }));

  const rewindRender = (ctx, w, h, t) => {
    const u = h / 400;
    ambient(ctx, w, h, w * 0.5, h * 0.45, w * 0.5, 'blue', 0.07);
    txt(ctx, 'FILEHISTORY  ·  逐轮快照与无损回退', 18 * u, 20 * u, 8.5 * u, rgba(C.ink, 0.38));

    const rw = eio(prog(t, 5.8, 6.8));
    const cw = w * 0.5, chh = h * 0.5;
    const fx = w * 0.55, fy = h * 0.47;
    const enter = CARD_IN.map((a) => eout(prog(t, a, a + 0.75)));
    const depthOf = (k) => {
      let d = 0;
      for (let j = k + 1; j < 3; j++) d += enter[j] * (j === 2 ? 1 - rw : 1);
      return d;
    };

    CARDS.forEach((card, k) => {
      const e = enter[k];
      if (e <= 0.001) return;
      const d = depthOf(k);
      let x = fx - d * 30 * u + (1 - e) * 90 * u;
      let y = fy - d * 24 * u + (1 - e) * 26 * u;
      const s = 1 - d * 0.07;
      let a = e * (1 - d * 0.32);
      if (k === 2) { const q = eout(prog(t, 5.8, 6.35)); a *= 1 - q; y -= rw * 70 * u; }
      if (a <= 0.01) return;
      ctx.save();
      ctx.globalAlpha = a;
      ctx.translate(x, y);
      ctx.scale(s, s);
      rr(ctx, -cw / 2, -chh / 2, cw, chh, 11 * u);
      const g = ctx.createLinearGradient(0, -chh / 2, 0, chh / 2);
      g.addColorStop(0, 'rgba(22,23,29,0.98)'); g.addColorStop(1, 'rgba(12,13,17,0.98)');
      ctx.fillStyle = g; ctx.fill();
      ctx.strokeStyle = rgba(C.ink, d < 0.5 ? 0.18 : 0.1); ctx.lineWidth = 1; ctx.stroke();
      const L = -cw / 2 + 14 * u, T = -chh / 2;
      txt(ctx, card.name, L, T + 17 * u, 10 * u, rgba(C.ink, 0.88));
      txt(ctx, card.tag, cw / 2 - 14 * u, T + 17 * u, 8.6 * u, rgba(k === 2 && rw > 0 ? C.amber : C.sageB, 0.85), 'right');
      ctx.fillStyle = rgba(C.ink, 0.07); ctx.fillRect(-cw / 2, T + 31 * u, cw, 1);
      const nVis = k === 0 ? 5 : 5 * prog(t, CARD_IN[k] + 0.45, CARD_IN[k] + 1.5) * (k === 2 ? 1 - prog(t, 5.8, 6.5) : 1);
      card.lines.forEach(([type, s0], li) => {
        const la = clamp(nVis - li) * (1 - clamp(d * 1.6));
        if (la <= 0) return;
        const ly = T + 46 * u + li * 17 * u;
        if (type !== 'ctx') {
          ctx.fillStyle = type === 'add' ? rgba(C.sage, 0.13 * la) : rgba(C.red, 0.11 * la);
          ctx.fillRect(-cw / 2 + 6 * u, ly - 8 * u, (cw - 12 * u) * eout(la), 16 * u);
          ctx.fillStyle = type === 'add' ? rgba(C.sage, 0.9 * la) : rgba(C.red, 0.9 * la);
          ctx.fillRect(-cw / 2 + 6 * u, ly - 8 * u, 2 * u, 16 * u);
        }
        const col = type === 'add' ? C.sageB : type === 'del' ? '255,160,160' : C.ink;
        txt(ctx, s0, L + (1 - la) * 8 * u, ly, 9.6 * u, rgba(col, (type === 'ctx' ? 0.62 : 0.92) * la));
      });
      ctx.restore();
    });

    /* T0 dissolves upward into dust */
    if (t > 5.8 && t < 7.4) {
      const p = prog(t, 5.8, 7.4);
      DUST.forEach((q) => {
        const qq = prog(p, q.d, q.d + 0.5);
        if (qq <= 0 || qq >= 1) return;
        const x = fx - cw / 2 + q.x * cw;
        const y = fy - chh / 2 + q.y * chh - eout(qq) * 70 * u * q.v;
        glow(ctx, q.v > 1.1 ? 'amber' : 'white', x, y, 4 * u, 0.7 * (1 - qq));
      });
    }

    /* command pill */
    const cmdA = prog(t, 5.0, 5.2) * (1 - prog(t, 6.95, 7.1));
    if (cmdA > 0) {
      const full = '/rewind  →  T-1  拆分路由';
      const s = full.slice(0, Math.ceil(prog(t, 5.0, 5.6) * full.length));
      ctx.globalAlpha = cmdA;
      pill(ctx, s || ' ', w * 0.5, h * 0.11, 9.6 * u, rgba(C.amber, 0.95), rgba(C.amber, 0.45));
      ctx.globalAlpha = 1;
    }
    const okA = prog(t, 7.0, 7.3) * (1 - prog(t, 9.1, 9.4));
    if (okA > 0) {
      ctx.globalAlpha = okA;
      pill(ctx, '✓ 文件与对话已无损还原至 T-1', w * 0.5, h * 0.11, 9.6 * u, rgba(C.sageB, 0.95), rgba(C.sage, 0.45));
      ctx.globalAlpha = 1;
    }

    /* timeline */
    const ty = h * 0.87;
    const X = [0.22, 0.5, 0.78].map((f) => f * w);
    ctx.strokeStyle = rgba(C.ink, 0.12); ctx.lineWidth = 1 * u;
    ctx.beginPath(); ctx.moveTo(w * 0.12, ty); ctx.lineTo(w * 0.88, ty); ctx.stroke();
    let px = X[0];
    if (t >= 1.6) px = lerp(X[0], X[1], eio(prog(t, 1.6, 2.2)));
    if (t >= 3.2) px = lerp(X[1], X[2], eio(prog(t, 3.2, 3.8)));
    if (t >= 5.8) px = lerp(X[2], X[1], rw);
    if (t >= 5.8 && t < 7.2) {
      const g = ctx.createLinearGradient(px, 0, X[2], 0);
      g.addColorStop(0, rgba(C.amber, 0.8 * (1 - prog(t, 6.8, 7.2))));
      g.addColorStop(1, rgba(C.amber, 0));
      ctx.strokeStyle = g; ctx.lineWidth = 2 * u;
      ctx.beginPath(); ctx.moveTo(px, ty); ctx.lineTo(X[2], ty); ctx.stroke();
    }
    ['T-2', 'T-1', 'T0'].forEach((lb, k) => {
      const on = enter[k] > 0.5;
      const archived = k === 2 && rw > 0.5;
      ctx.beginPath(); ctx.arc(X[k], ty, 4.5 * u, 0, Math.PI * 2);
      ctx.fillStyle = 'rgba(8,9,12,1)'; ctx.fill();
      ctx.lineWidth = 1.2 * u;
      if (archived) { ctx.setLineDash([2 * u, 2 * u]); ctx.strokeStyle = rgba(C.amber, 0.7); }
      else ctx.strokeStyle = on ? rgba(C.sageB, 0.9) : rgba(C.ink, 0.25);
      ctx.stroke(); ctx.setLineDash([]);
      if (on && !archived) { ctx.fillStyle = rgba(C.sageB, 0.9); ctx.beginPath(); ctx.arc(X[k], ty, 1.8 * u, 0, Math.PI * 2); ctx.fill(); }
      txt(ctx, archived ? 'T0 · 已归档' : lb, X[k], ty + 16 * u, 8.6 * u, rgba(archived ? C.amber : C.ink, on ? 0.75 : 0.3), 'center');
    });
    glow(ctx, rw > 0 && t < 7.2 ? 'amber' : 'sage', px, ty, 16 * u, 0.9);
    ctx.fillStyle = 'rgba(255,255,255,0.95)';
    ctx.beginPath(); ctx.arc(px, ty, 2.6 * u, 0, Math.PI * 2); ctx.fill();

    fadeCanvas(ctx, w, h, Math.min(prog(t, 0, 0.3), 1 - prog(t, 9.4, 10)));
  };

  /* ==========================================================================
     THEATER 03 — One core, two clients, an orbit of extensions
     ========================================================================== */
  const SATS = ['MCP', 'Skill', 'Hook', 'Cron', 'Playwright', 'ComfyUI'];
  const TUI_LINES = [
    [0.8, 'repo_map', 'permission/ · 24 符号', '0.4s'],
    [1.8, 'read', 'src/permission_gate.py', '0.2s'],
    [2.8, 'edit', 'permission_gate.py +4 −2', '1.1s', 4.2],
    [4.6, 'pytest', 'tests/test_gate.py · 12 passed', '1.9s']
  ];

  const drawDesk = (ctx, R, u, light) => {
    const bg = light ? '#f3f2ee' : '#111216';
    const side = light ? '#e8e6df' : '#0c0d10';
    const bar = light ? 'rgba(30,30,36,0.16)' : 'rgba(243,241,235,0.13)';
    const bar2 = light ? 'rgba(30,30,36,0.09)' : 'rgba(243,241,235,0.07)';
    ctx.fillStyle = bg; ctx.fillRect(R.x, R.y, R.w, R.h);
    ctx.fillStyle = side; ctx.fillRect(R.x, R.y + 16 * u, R.w * 0.27, R.h - 16 * u);
    ['#ff5f57', '#febc2e', '#28c840'].forEach((c, k) => {
      ctx.fillStyle = c; ctx.beginPath(); ctx.arc(R.x + (9 + k * 8) * u, R.y + 8 * u, 2.4 * u, 0, Math.PI * 2); ctx.fill();
    });
    for (let k = 0; k < 5; k++) { ctx.fillStyle = k === 0 ? bar : bar2; rr(ctx, R.x + 7 * u, R.y + (26 + k * 13) * u, R.w * 0.27 - 14 * u, 6 * u, 3 * u); ctx.fill(); }
    const mx = R.x + R.w * 0.27 + 10 * u, mw = R.w * 0.73 - 20 * u;
    ctx.fillStyle = light ? 'rgba(30,30,36,0.08)' : 'rgba(243,241,235,0.08)';
    rr(ctx, mx + mw * 0.42, R.y + 26 * u, mw * 0.58, 18 * u, 9 * u); ctx.fill();
    [0.9, 0.75, 0.82, 0.5].forEach((f, k) => { ctx.fillStyle = k === 0 ? bar : bar2; rr(ctx, mx, R.y + (56 + k * 12) * u, mw * f, 6 * u, 3 * u); ctx.fill(); });
    ctx.fillStyle = light ? 'rgba(110,194,149,0.35)' : 'rgba(110,194,149,0.3)';
    rr(ctx, mx, R.y + 108 * u, mw * 0.36, 6 * u, 3 * u); ctx.fill();
    ctx.strokeStyle = light ? 'rgba(30,30,36,0.14)' : 'rgba(243,241,235,0.12)';
    ctx.lineWidth = 1;
    rr(ctx, mx, R.y + R.h - 32 * u, mw, 22 * u, 8 * u); ctx.stroke();
  };

  const dualRender = (ctx, w, h, t) => {
    const u = h / 400;
    ambient(ctx, w, h, w * 0.5, h * 0.47, w * 0.4, 'sage', 0.09);
    txt(ctx, 'SHARED RUNTIME  ·  双端同核', 18 * u, 20 * u, 8.5 * u, rgba(C.ink, 0.38));
    const cx = w * 0.5, cy = h * 0.47;
    const L = { x: w * 0.045, y: h * 0.24, w: w * 0.31, h: h * 0.52 };
    const R = { x: w * 0.645, y: h * 0.24, w: w * 0.31, h: h * 0.52 };

    /* streams core ↔ clients */
    const bez = (p0, p1, p2, p3, q) => {
      const m = 1 - q;
      return [m * m * m * p0[0] + 3 * m * m * q * p1[0] + 3 * m * q * q * p2[0] + q * q * q * p3[0], m * m * m * p0[1] + 3 * m * m * q * p1[1] + 3 * m * q * q * p2[1] + q * q * q * p3[1]];
    };
    const paths = [
      [[cx - 30 * u, cy], [cx - 70 * u, cy - 40 * u], [L.x + L.w + 40 * u, cy - 30 * u], [L.x + L.w, cy - 6 * u]],
      [[cx + 30 * u, cy], [cx + 70 * u, cy + 40 * u], [R.x - 40 * u, cy + 30 * u], [R.x, cy + 6 * u]]
    ];
    paths.forEach((p) => {
      ctx.strokeStyle = rgba(C.sage, 0.14); ctx.lineWidth = 1 * u;
      ctx.beginPath(); ctx.moveTo(...p[0]); ctx.bezierCurveTo(...p[1], ...p[2], ...p[3]); ctx.stroke();
      for (let k = 0; k < 8; k++) {
        let q = mod(t * 0.42 + k / 8, 1);
        if (k % 2) q = 1 - q;
        const [x, y] = bez(...p, q);
        glow(ctx, k % 2 ? 'blue' : 'sage', x, y, 6 * u, 0.8 * Math.sin(q * Math.PI));
      }
    });

    /* desktop client with circular theme reveal */
    ctx.save();
    rr(ctx, L.x, L.y, L.w, L.h, 9 * u); ctx.clip();
    const diag = Math.hypot(L.w, L.h);
    const p1 = eio(prog(t, 2.4, 3.3)), p2 = eio(prog(t, 6.9, 7.8));
    if (t < 2.4) drawDesk(ctx, L, u, false);
    else if (t < 3.3) {
      drawDesk(ctx, L, u, false);
      ctx.save(); ctx.beginPath(); ctx.arc(L.x + 10 * u, L.y + L.h - 10 * u, p1 * diag, 0, Math.PI * 2); ctx.clip(); drawDesk(ctx, L, u, true); ctx.restore();
    } else if (t < 6.9) drawDesk(ctx, L, u, true);
    else if (t < 7.8) {
      drawDesk(ctx, L, u, true);
      ctx.save(); ctx.beginPath(); ctx.arc(L.x + L.w - 10 * u, L.y + 10 * u, p2 * diag, 0, Math.PI * 2); ctx.clip(); drawDesk(ctx, L, u, false); ctx.restore();
    } else drawDesk(ctx, L, u, false);
    ctx.restore();
    rr(ctx, L.x, L.y, L.w, L.h, 9 * u);
    ctx.strokeStyle = rgba(C.ink, 0.16); ctx.lineWidth = 1; ctx.stroke();
    const narrow = w < 520;
    txt(ctx, 'PySide6 · Desktop', L.x, L.y - 13 * u, 9.2 * u, rgba(C.ink, 0.7));
    const themeLbl = t >= 2.85 && t < 7.35 ? '浅色主题' : '深色主题';
    if (!narrow) txt(ctx, themeLbl, L.x + L.w, L.y - 13 * u, 8.6 * u, rgba(C.sageB, 0.8), 'right');

    /* terminal client */
    rr(ctx, R.x, R.y, R.w, R.h, 9 * u);
    ctx.fillStyle = '#060708'; ctx.fill();
    ctx.strokeStyle = rgba(C.ink, 0.16); ctx.lineWidth = 1; ctx.stroke();
    txt(ctx, narrow ? 'Textual · TUI' : 'Textual · Terminal', R.x, R.y - 13 * u, 9.2 * u, rgba(C.ink, 0.7));
    if (!narrow) txt(ctx, 'acceptEdits', R.x + R.w, R.y - 13 * u, 8.6 * u, rgba(C.amber, 0.8), 'right');
    txt(ctx, 'codepulse ›', R.x + 10 * u, R.y + 14 * u, 8.6 * u, rgba(C.sageB, 0.85));
    ctx.fillStyle = rgba(C.ink, 0.07); ctx.fillRect(R.x, R.y + 25 * u, R.w, 1);
    const loopA = 1 - prog(t, 9.2, 9.8);
    TUI_LINES.forEach(([lt, name, path, dur, doneAt], k) => {
      const a = prog(t, lt, lt + 0.3) * loopA;
      if (a <= 0) return;
      const y = R.y + (42 + k * 19) * u;
      const done = doneAt ? t >= doneAt : true;
      if (done) txt(ctx, '✓', R.x + 10 * u, y, 9 * u, rgba(C.sageB, a));
      else {
        ctx.strokeStyle = rgba(C.amber, a); ctx.lineWidth = 1.3 * u;
        ctx.beginPath(); ctx.arc(R.x + 13 * u, y, 3.5 * u, t * 8, t * 8 + 4.2); ctx.stroke();
      }
      txt(ctx, name, R.x + 24 * u, y, 8.8 * u, rgba(C.ink, 0.9 * a));
      if (!narrow) {
        ctx.save();
        ctx.beginPath(); ctx.rect(R.x + 70 * u, y - 8 * u, R.w - 116 * u, 16 * u); ctx.clip();
        txt(ctx, path, R.x + 70 * u, y, 8.4 * u, rgba(C.ink, 0.45 * a));
        ctx.restore();
      }
      const shown = done ? dur : (((t - lt) % 2) + 0.4).toFixed(1) + 's';
      txt(ctx, shown, R.x + R.w - 10 * u, y, 8.2 * u, rgba(C.ink, 0.4 * a), 'right');
    });
    if (mod(t, 1) < 0.55) { ctx.fillStyle = rgba(C.sageB, 0.85); ctx.fillRect(R.x + 10 * u, R.y + R.h - 20 * u, 6 * u, 11 * u); }
    txt(ctx, '/rewind · /doctor', R.x + 22 * u, R.y + R.h - 14 * u, 8.2 * u, rgba(C.ink, 0.3));

    /* orbit of extensions + core */
    const sats = narrow ? SATS.slice(0, 4) : SATS;
    const orb = sats.map((name, k) => {
      const a = t * 0.45 + (k / sats.length) * Math.PI * 2;
      return { name, x: cx + Math.cos(a) * 72 * u, y: cy + Math.sin(a) * 24 * u - 2 * u, z: Math.sin(a) };
    });
    ctx.strokeStyle = rgba(C.ink, 0.08); ctx.lineWidth = 1 * u;
    ctx.beginPath(); ctx.ellipse(cx, cy - 2 * u, 72 * u, 24 * u, 0, 0, Math.PI * 2); ctx.stroke();
    const drawSat = (s) => {
      const a = 0.45 + 0.55 * (s.z * 0.5 + 0.5);
      ctx.globalAlpha = a;
      pill(ctx, s.name, s.x, s.y, (7.4 + s.z * 0.8) * u, rgba(C.ink, 0.9), rgba(C.sage, 0.35));
      ctx.globalAlpha = 1;
    };
    orb.filter((s) => s.z < 0).forEach(drawSat);

    const beat = Math.exp(-Math.pow((mod(t, 1.15) - 0.1) / 0.06, 2));
    glow(ctx, 'sage', cx, cy, 70 * u, 0.5 + 0.2 * beat);
    ctx.beginPath();
    for (let k = 0; k < 6; k++) {
      const a = Math.PI / 6 + (k / 6) * Math.PI * 2;
      const r = 24 * u * (1 + 0.05 * beat);
      const x = cx + Math.cos(a) * r, y = cy + Math.sin(a) * r;
      if (k) ctx.lineTo(x, y); else ctx.moveTo(x, y);
    }
    ctx.closePath();
    const hg = ctx.createRadialGradient(cx - 6 * u, cy - 8 * u, 2 * u, cx, cy, 26 * u);
    hg.addColorStop(0, 'rgba(255,255,255,0.95)'); hg.addColorStop(0.5, rgba(C.sageB, 0.85)); hg.addColorStop(1, rgba(C.sage, 0.4));
    ctx.fillStyle = hg; ctx.fill();
    ctx.strokeStyle = rgba(C.sageB, 0.8); ctx.lineWidth = 1 * u; ctx.stroke();
    txt(ctx, 'CORE', cx, cy + 0.5 * u, 8.4 * u, 'rgba(6,24,14,0.85)', 'center', MONO, 600);

    orb.filter((s) => s.z >= 0).forEach(drawSat);

    txt(ctx, 'Shared Runtime', cx, cy + 52 * u, 11.5 * u, rgba(C.ink, 0.88), 'center', SANS, 520);
    if (!narrow) txt(ctx, 'tools · models · CODEPULSE.md', cx, cy + 67 * u, 8.4 * u, rgba(C.ink, 0.42), 'center');
    txt(ctx, '同一套运行时与模型配置  ·  会话按客户端分域隔离', w * 0.5, h * 0.92, 9 * u, rgba(C.ink, 0.42), 'center', SANS);
  };

  /* ---------------- boot ---------------- */
  const SCENES = {
    gate: { dur: 9, render: gateRender, still: 3.9 },
    rewind: { dur: 10, render: rewindRender, still: 4.6 },
    dual: { dur: 10, render: dualRender, still: 5.2 }
  };
  const boot = () => {
    initHero();
    document.querySelectorAll('canvas[data-scene]').forEach((c) => {
      const def = SCENES[c.dataset.scene];
      if (def) addScene(c, Object.assign({}, def));
    });
    requestAnimationFrame(loop);
    window.__motion = scenes;
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
