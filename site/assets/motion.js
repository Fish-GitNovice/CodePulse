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
  /* spawned inside the free sector between gateway_engine and test_gateway */
  const RETRY = ['retry_policy.py', 5, 0.62];
  const CHECKPOINTS = [[4.2, '#01'], [6.2, '#02'], [11.85, '#03'], [13.4, '#04']];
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
    const cx = mobile ? w * 0.5 : w * 0.62, cy = mobile ? h * 0.55 : h * 0.44;
    const F = (n, min) => Math.max(n * u, min);
    const G = { x: cx, y: cy }, RP = { x: cx, y: cy };
    const vis = (a, b) => eout(prog(t, a, a + 0.5)) * (1 - eio(prog(t, b - 0.45, b)));
    const focus = prog(t, 9.35, 9.8) * (1 - prog(t, 11.95, 12.4));
    const CW = Math.min(360 * u, w * 0.88);

    /* star dust + breathing ambience */
    for (const s of STARS) {
      const a = 0.04 + 0.16 * (0.5 + 0.5 * Math.sin(t * (0.6 + s.s) + s.p));
      ctx.fillStyle = rgba(C.ink, a);
      ctx.fillRect(s.x * w, s.y * h, 1.1 * u, 1.1 * u);
    }
    ambient(ctx, w, h, cx, cy, 360 * u, 'sage', 0.07 + 0.03 * Math.sin(t * 0.9));

    /* ---------- shared drawing kit ---------- */
    const glass = (x, y, cw, ch, a, border) => {
      if (a <= 0.01) return;
      ctx.save();
      ctx.globalAlpha = a;
      rr(ctx, x - cw / 2, y - ch / 2 + 14 * u, cw, ch, 14 * u);
      ctx.fillStyle = 'rgba(0,0,0,0.38)'; ctx.fill();
      rr(ctx, x - cw / 2, y - ch / 2, cw, ch, 14 * u);
      const g = ctx.createLinearGradient(0, y - ch / 2, 0, y + ch / 2);
      g.addColorStop(0, 'rgba(25,27,33,0.95)'); g.addColorStop(1, 'rgba(12,13,17,0.95)');
      ctx.fillStyle = g; ctx.fill();
      ctx.lineWidth = 1; ctx.strokeStyle = border || rgba(C.ink, 0.14); ctx.stroke();
      const sh = ctx.createLinearGradient(x - cw / 2, 0, x + cw / 2, 0);
      sh.addColorStop(0, rgba(C.white, 0)); sh.addColorStop(0.5, rgba(C.white, 0.18)); sh.addColorStop(1, rgba(C.white, 0));
      ctx.fillStyle = sh; ctx.fillRect(x - cw / 2 + 14 * u, y - ch / 2, cw - 28 * u, 1);
      ctx.restore();
    };
    const header = (L, T, cw, title, a, right, rightCol) => {
      ['255,95,87', '254,188,46', '40,200,64'].forEach((c, k) => {
        ctx.fillStyle = rgba(c, 0.55 * a);
        ctx.beginPath(); ctx.arc(L + (16 + k * 9) * u, T + 17 * u, 2.4 * u, 0, Math.PI * 2); ctx.fill();
      });
      txt(ctx, title, L + 50 * u, T + 17 * u, F(10, 8), rgba(C.ink, 0.88 * a));
      if (right) txt(ctx, right, L + cw - 16 * u, T + 17 * u, F(8.8, 7.2), rgba(rightCol || C.sageB, 0.9 * a), 'right');
      ctx.fillStyle = rgba(C.ink, 0.07 * a); ctx.fillRect(L, T + 34 * u, cw, 1);
    };
    const tag = (s, x, y, col, a, align = 'right') => {
      if (a <= 0.01) return;
      ctx.globalAlpha = a;
      pill(ctx, s, x, y, F(8.4, 7), rgba(col, 0.95), rgba(col, 0.4), align, 'rgba(12,13,17,0.9)');
      ctx.globalAlpha = 1;
    };

    /* ---------- 02 · read-only investigation: explorer scan ---------- */
    const a2 = vis(3.15, 6.45);
    if (a2 > 0.01) {
      const FILES = [['gateway_engine.py', '18 symbols'], ['test_gateway.py', '12 tests'], ['pyproject.toml', 'deps'], ['CODEPULSE.md', 'memory'],
        ['README.md', 'docs'], ['metrics.py', '6 symbols'], ['health_probe.py', '4 symbols'], ['config.yaml', 'config']];
      const ch = 268 * u, rowH = 23 * u;
      const x = cx, y = cy + (1 - eout(prog(t, 3.15, 3.7))) * 18 * u;
      const L = x - CW / 2, T = y - ch / 2;
      glass(x, y, CW, ch, a2);
      header(L, T, CW, '~/StreamFlow', a2);
      tag('READ-ONLY · 自动放行', L + CW - 14 * u, T + 17 * u, C.sageB, a2 * prog(t, 3.5, 3.8));
      const r0 = T + 52 * u;
      const s0 = 3.75, s1 = 5.25;
      const sy = lerp(r0 - rowH * 0.6, r0 + rowH * 7.6, prog(t, s0, s1));
      const scanA = prog(t, s0 - 0.1, s0 + 0.1) * (1 - prog(t, s1, s1 + 0.25)) * a2;
      if (scanA > 0) {
        const g = ctx.createLinearGradient(0, sy - 22 * u, 0, sy + 4 * u);
        g.addColorStop(0, rgba(C.sage, 0)); g.addColorStop(1, rgba(C.sage, 0.13 * scanA));
        ctx.fillStyle = g; ctx.fillRect(L + 1, sy - 22 * u, CW - 2, 26 * u);
        ctx.fillStyle = rgba(C.sageB, 0.7 * scanA); ctx.fillRect(L + 10 * u, sy + 3 * u, CW - 20 * u, 1);
        glow(ctx, 'sage', L + CW * 0.5, sy + 3 * u, 40 * u, 0.25 * scanA);
      }
      FILES.forEach(([name, meta], i) => {
        const ry = r0 + i * rowH;
        const ti = s0 + ((i + 0.6) / 8) * (s1 - s0);
        const d = prog(t, ti, ti + 0.22);
        const focusRow = i === 0 ? prog(t, 5.35, 5.6) : 0;
        if (focusRow > 0) {
          ctx.fillStyle = rgba(C.sage, 0.08 * focusRow * a2);
          ctx.fillRect(L + 6 * u, ry - rowH / 2 + 2 * u, CW - 12 * u, rowH - 4 * u);
          ctx.fillStyle = rgba(C.sage, 0.85 * focusRow * a2);
          ctx.fillRect(L + 6 * u, ry - rowH / 2 + 2 * u, 1.5 * u, rowH - 4 * u);
        }
        rr(ctx, L + 18 * u, ry - 5.5 * u, 8 * u, 11 * u, 2 * u);
        ctx.lineWidth = 1; ctx.strokeStyle = d > 0 ? rgba(C.sage, (0.4 + 0.5 * d) * a2) : rgba(C.ink, 0.3 * a2); ctx.stroke();
        txt(ctx, name, L + 36 * u, ry, F(10, 8), rgba(C.ink, (0.45 + 0.45 * Math.max(d, focusRow)) * a2));
        if (d > 0) txt(ctx, `✓  ${meta}`, L + CW - 18 * u - (1 - d) * 6 * u, ry, F(8.8, 7.2), rgba(C.sageB, 0.8 * d * a2), 'right');
      });
      const fy = T + ch - 22 * u;
      ctx.fillStyle = rgba(C.ink, 0.07 * a2); ctx.fillRect(L, fy - 14 * u, CW, 1);
      const f1 = prog(t, 5.3, 5.6), f2 = prog(t, 5.6, 5.9);
      if (f1 > 0) txt(ctx, 'repo_map · 18 symbols · 0.3s', L + 18 * u, fy, F(8.8, 7.2), rgba(C.ink, 0.5 * f1 * a2));
      if (f2 > 0) txt(ctx, 'baseline  p99 142ms', L + CW - 18 * u, fy, F(8.8, 7.2), rgba(C.amber, 0.85 * f2 * a2), 'right');
    }

    /* ---------- 03 · write approval: three-layer pipeline ---------- */
    const a3 = vis(6.35, 9.5);
    if (a3 > 0.01) {
      const x = cx, L = x - CW / 2;
      const reqY = cy - 150 * u, rh = 44 * u;
      const rowsY = [cy - 82 * u, cy - 28 * u, cy + 26 * u];
      const spX = L + 26 * u;
      const ok = t >= 8.5;
      const enter = eout(prog(t, 6.35, 6.85));
      ctx.globalAlpha = a3;
      /* request chip */
      rr(ctx, L, reqY - 18 * u, CW, 36 * u, 18 * u);
      ctx.fillStyle = 'rgba(14,15,19,0.95)'; ctx.fill();
      ctx.lineWidth = 1; ctx.strokeStyle = rgba(ok ? C.sage : C.amber, 0.45); ctx.stroke();
      glow(ctx, ok ? 'sage' : 'amber', spX, reqY, 16 * u, 0.6);
      ctx.save(); ctx.translate(spX, reqY); ctx.rotate(Math.PI / 4);
      ctx.fillStyle = rgba(ok ? C.sageB : C.amber, 1); ctx.fillRect(-3.5 * u, -3.5 * u, 7 * u, 7 * u); ctx.restore();
      txt(ctx, 'WRITE REQUEST', spX + 16 * u, reqY, F(8.6, 7.2), rgba(ok ? C.sageB : C.amber, 0.9));
      txt(ctx, '2 files  ·  +44 −14', L + CW - 18 * u, reqY, F(8.8, 7.2), rgba(C.ink, 0.6), 'right');
      /* spine */
      ctx.save();
      ctx.setLineDash([2 * u, 4 * u]);
      ctx.strokeStyle = rgba(C.ink, 0.16); ctx.lineWidth = 1 * u;
      ctx.beginPath(); ctx.moveTo(spX, reqY + 18 * u); ctx.lineTo(spX, rowsY[2] + rh / 2 + 18 * u); ctx.stroke();
      ctx.restore();
      /* layer rows */
      const ROWS = [['L1', '规则层', 'deny > allow', 6.85, 'PASS'], ['L2', '任务范围层', 'scope · src/', 7.15, 'IN SCOPE'], ['L3', '权限档位层', '默认权限 · 写入需批准', 7.45, 'AWAIT']];
      ROWS.forEach(([id, name, sub, reach, st], i) => {
        const ry = rowsY[i] + (1 - enter) * (10 + i * 8) * u;
        const on = t >= reach;
        const wait = i === 2 && on && !ok;
        const col = wait ? C.amber : C.sageB;
        const br = wait ? 0.55 + 0.45 * Math.sin(t * 8) : 1;
        rr(ctx, L, ry - rh / 2, CW, rh, 12 * u);
        ctx.fillStyle = 'rgba(16,17,22,0.92)'; ctx.fill();
        ctx.lineWidth = 1;
        ctx.strokeStyle = on ? rgba(col, 0.2 + 0.25 * br) : rgba(C.ink, 0.1);
        ctx.stroke();
        if (on) { ctx.fillStyle = rgba(col, 0.06 * br); ctx.fill(); }
        glow(ctx, wait ? 'amber' : 'sage', L + CW / 2, ry, CW * 0.45, 0.25 * bell(t, reach, 0.2));
        ctx.beginPath(); ctx.arc(spX, ry, 5 * u, 0, Math.PI * 2);
        ctx.fillStyle = 'rgba(8,9,12,1)'; ctx.fill();
        ctx.strokeStyle = on ? rgba(col, 0.9) : rgba(C.ink, 0.3); ctx.lineWidth = 1.2 * u; ctx.stroke();
        if (on) { ctx.beginPath(); ctx.arc(spX, ry, 2 * u, 0, Math.PI * 2); ctx.fillStyle = rgba(col, br); ctx.fill(); }
        txt(ctx, id, spX + 18 * u, ry, F(9, 7.5), rgba(C.sage, 0.9));
        txt(ctx, name, spX + 44 * u, ry - 7 * u, F(12, 9.5), rgba(C.ink, 0.9), 'left', SANS, 520);
        txt(ctx, sub, spX + 44 * u, ry + 9 * u, F(8.4, 7), rgba(C.ink, 0.38));
        let s = '';
        if (on) s = i === 2 ? (ok ? 'APPROVED  ✓' : 'AWAIT  ⏸') : `${st}  ✓`;
        if (s) txt(ctx, s, L + CW - 18 * u, ry, F(9, 7.5), rgba(i === 2 && ok ? C.sageB : col, 0.95 * (i === 2 && !ok ? br : 1)), 'right', MONO, 600);
      });
      /* packet down the spine */
      const pY = (tt) => {
        if (tt < 6.85) return lerp(reqY, rowsY[0], eout(prog(tt, 6.6, 6.85)));
        if (tt < 7.15) return lerp(rowsY[0], rowsY[1], eio(prog(tt, 6.95, 7.15)));
        if (tt < 7.45) return lerp(rowsY[1], rowsY[2], eio(prog(tt, 7.25, 7.45)));
        if (tt < 8.55) return rowsY[2] + Math.sin(tt * 30) * 0.6 * u;
        return lerp(rowsY[2], rowsY[2] + rh / 2 + 18 * u, eio(prog(tt, 8.55, 9.0)));
      };
      if (t > 6.6 && t < 9.05) {
        const py = pY(t), key = ok ? 'sage' : 'amber';
        for (let k = 5; k >= 1; k--) glow(ctx, key, spX, pY(t - k * 0.03), (6 - k * 0.7) * u, 0.4 * (1 - k / 6));
        glow(ctx, key, spX, py, 20 * u, 0.9);
        ctx.save(); ctx.translate(spX, py); ctx.rotate(Math.PI / 4);
        ctx.fillStyle = rgba(ok ? C.sageB : C.amber, 1); ctx.fillRect(-4 * u, -4 * u, 8 * u, 8 * u); ctx.restore();
      }
      ctx.globalAlpha = 1;
    }

    /* ---------- 05 · regression: test grid + latency ---------- */
    const a5 = eout(prog(t, 12.35, 12.85));
    if (a5 > 0.01) {
      const ch = 262 * u;
      const x = cx, y = cy + (1 - a5) * 18 * u;
      const L = x - CW / 2, T = y - ch / 2;
      const n = clamp(Math.floor((t - 12.7) / 0.065) + 1, 0, 24);
      const done = prog(t, 14.3, 14.6);
      glass(x, y, CW, ch, a5, done > 0 ? rgba(C.sage, 0.14 + 0.2 * done) : undefined);
      header(L, T, CW, 'pytest · tests/test_gateway.py', a5, `${n} / 24`, n === 24 ? C.sageB : C.ink);
      ctx.globalAlpha = a5;
      const cols = 8, gx = 6 * u, cwid = (CW - 36 * u - gx * (cols - 1)) / cols, chh = 16 * u;
      for (let i = 0; i < 24; i++) {
        const c = i % cols, r = Math.floor(i / cols);
        const px = L + 18 * u + c * (cwid + gx), py = T + 52 * u + r * (chh + 7 * u);
        const ti = 12.7 + i * 0.065;
        const p = eback(prog(t, ti, ti + 0.25));
        rr(ctx, px, py, cwid, chh, 4 * u);
        ctx.fillStyle = 'rgba(243,241,235,0.035)'; ctx.fill();
        if (p > 0) {
          const sw = cwid * Math.min(1, p), sh = chh * Math.min(1, p);
          rr(ctx, px + (cwid - sw) / 2, py + (chh - sh) / 2, sw, sh, 4 * u);
          ctx.fillStyle = rgba(C.sage, 0.26 + 0.4 * bell(t, ti + 0.1, 0.12)); ctx.fill();
          ctx.lineWidth = 1; ctx.strokeStyle = rgba(C.sageB, 0.45); ctx.stroke();
          if (p >= 1) { ctx.fillStyle = rgba(C.sageB, 0.9); ctx.beginPath(); ctx.arc(px + cwid / 2, py + chh / 2, 1.8 * u, 0, Math.PI * 2); ctx.fill(); }
          glow(ctx, 'sage', px + cwid / 2, py + chh / 2, 14 * u, 0.5 * bell(t, ti + 0.1, 0.12));
        }
      }
      /* latency */
      const ly = T + 150 * u, bw = CW - 36 * u - 70 * u - 52 * u;
      txt(ctx, 'p99 LATENCY', L + 18 * u, ly, F(8.4, 7), rgba(C.ink, 0.4));
      const q = eio(prog(t, 13.8, 14.4));
      const bars = [['before', 1, rgba(C.ink, 0.2), '142ms'], ['after', lerp(1, 61 / 142, q), null, `${Math.round(lerp(142, 61, q))}ms`]];
      bars.forEach(([lb, f, col, val], k) => {
        const by = ly + (22 + k * 22) * u;
        const show = k === 0 ? 1 : prog(t, 13.6, 13.8);
        if (show <= 0) return;
        txt(ctx, lb, L + 18 * u, by, F(8.6, 7.2), rgba(C.ink, 0.5 * show));
        const bx = L + 70 * u;
        rr(ctx, bx, by - 4 * u, bw * f, 8 * u, 4 * u);
        if (col) ctx.fillStyle = col;
        else { const g = ctx.createLinearGradient(bx, 0, bx + bw * f, 0); g.addColorStop(0, rgba(C.sage, 0.5)); g.addColorStop(1, rgba(C.sageB, 0.95)); ctx.fillStyle = g; }
        ctx.globalAlpha = a5 * show; ctx.fill(); ctx.globalAlpha = a5;
        txt(ctx, val, bx + bw * f + 8 * u, by, F(8.8, 7.2), rgba(k ? C.sageB : C.ink, (k ? 0.95 : 0.55) * show));
      });
      const dA = prog(t, 14.4, 14.7);
      if (dA > 0) txt(ctx, '▼ 57%', L + CW - 18 * u, ly, F(9, 7.5), rgba(C.sageB, 0.95 * dA), 'right', MONO, 600);
      const fy = T + ch - 22 * u;
      ctx.fillStyle = rgba(C.ink, 0.07); ctx.fillRect(L, fy - 14 * u, CW, 1);
      txt(ctx, done > 0 ? 'ALL TESTS PASSED' : 'RUNNING TESTS…', L + 18 * u, fy, F(9, 7.5), rgba(done > 0 ? C.sageB : C.ink, done > 0 ? 0.95 : 0.45), 'left', MONO, done > 0 ? 600 : 400);
      if (done > 0) txt(ctx, '24 passed · 1.42s', L + CW - 18 * u, fy, F(8.8, 7.2), rgba(C.ink, 0.5 * done), 'right');
      ctx.globalAlpha = 1;
      const sw = prog(t, 14.35, 15.3);
      if (sw > 0 && sw < 1) {
        ctx.strokeStyle = rgba(C.sageB, (1 - sw) * 0.35); ctx.lineWidth = 1 * u;
        rr(ctx, L - sw * 26 * u, T - sw * 26 * u, CW + sw * 52 * u, ch + sw * 52 * u, (14 + sw * 20) * u); ctx.stroke();
      }
    }

    /* chapter 4 — editor split: the stage dims, gateway_engine.py opens as a real
       code card, the retry block lifts into a new retry_policy.py, an import wires
       them, FileHistory snapshots both, then they fold back into the constellation */
    if (focus > 0.001) {

      const fs = F(9, 7.5), lh = 17 * u, pad = 14 * u, head = 30 * u;
      const CWd = mobile ? 440 * u : 290 * u, CHt = head + 6 * lh + 12 * u;
      const gap = 44 * u;
      const A0 = mobile ? [cx, cy - CHt / 2 - 14 * u] : [cx - CWd / 2 - gap / 2, cy - 6 * u];
      const B0 = mobile ? [cx, cy + CHt / 2 + 14 * u] : [cx + CWd / 2 + gap / 2, cy - 6 * u];

      const open = eout(prog(t, 9.35, 9.85)), bOpen = eout(prog(t, 10.0, 10.45));
      const close = eio(prog(t, 11.95, 12.4));
      const fadeOut = 1 - eout(prog(t, 11.95, 12.15));
      const A = {
        x: lerp(lerp(G.x, A0[0], open), G.x, close), y: lerp(lerp(G.y, A0[1], open), G.y, close),
        s: lerp(lerp(0.2, 1, open), 0.12, close), a: clamp(open * 1.5) * fadeOut
      };
      const B = {
        x: lerp(lerp(cx, B0[0], bOpen), RP.x, close), y: lerp(lerp(cy, B0[1], bOpen), RP.y, close),
        s: lerp(lerp(0.2, 1, bOpen), 0.12, close), a: clamp(bOpen * 1.5) * fadeOut
      };
      const shot = bell(t, 11.55, 0.1);
      /* world position of a code row's text origin inside a card */
      const rowAt = (C0, r) => [C0.x + (-CWd / 2 + pad) * C0.s, C0.y + (-CHt / 2 + head + 12 * u + r * lh) * C0.s];

      const card = (C0, title, tag, tagCol, body) => {
        if (C0.a <= 0.01) return;
        ctx.save();
        ctx.globalAlpha = C0.a;
        ctx.translate(C0.x, C0.y); ctx.scale(C0.s, C0.s);
        /* soft drop shadow */
        rr(ctx, -CWd / 2, -CHt / 2 + 10 * u, CWd, CHt, 12 * u);
        ctx.fillStyle = 'rgba(0,0,0,0.35)'; ctx.fill();
        rr(ctx, -CWd / 2, -CHt / 2, CWd, CHt, 12 * u);
        const g = ctx.createLinearGradient(0, -CHt / 2, 0, CHt / 2);
        g.addColorStop(0, 'rgba(25,27,33,0.98)'); g.addColorStop(1, 'rgba(12,13,17,0.98)');
        ctx.fillStyle = g; ctx.fill();
        ctx.lineWidth = 1;
        ctx.strokeStyle = rgba(shot > 0.03 ? C.white : C.ink, shot > 0.03 ? 0.18 + 0.55 * shot : 0.15);
        ctx.stroke();
        /* top sheen */
        const sh = ctx.createLinearGradient(-CWd / 2, 0, CWd / 2, 0);
        sh.addColorStop(0, rgba(C.white, 0)); sh.addColorStop(0.5, rgba(C.white, 0.16)); sh.addColorStop(1, rgba(C.white, 0));
        ctx.fillStyle = sh; ctx.fillRect(-CWd / 2 + 12 * u, -CHt / 2, CWd - 24 * u, 1);
        /* header */
        ['255,95,87', '254,188,46', '40,200,64'].forEach((c, k) => {
          ctx.fillStyle = rgba(c, 0.55);
          ctx.beginPath(); ctx.arc(-CWd / 2 + (14 + k * 9) * u, -CHt / 2 + head / 2, 2.4 * u, 0, Math.PI * 2); ctx.fill();
        });
        txt(ctx, title, -CWd / 2 + 48 * u, -CHt / 2 + head / 2, F(9.6, 8), rgba(C.ink, 0.9));
        if (tag) txt(ctx, tag, CWd / 2 - pad, -CHt / 2 + head / 2, F(8.6, 7.2), rgba(tagCol, 0.9), 'right');
        ctx.fillStyle = rgba(C.ink, 0.07); ctx.fillRect(-CWd / 2, -CHt / 2 + head, CWd, 1);
        body(-CWd / 2 + pad, -CHt / 2 + head + 12 * u);
        ctx.restore();
      };
      const codeRow = (s, x, y, kind, a) => {
        if (a <= 0.01) return;
        const col = kind === 'add' ? C.sageB : kind === 'hl' ? C.amber : C.ink;
        txt(ctx, s, x, y, fs, rgba(col, (kind === 'ctx' ? 0.6 : 0.92) * a));
      };
      const strip = (x, y, col, a) => {
        if (a <= 0.01) return;
        ctx.fillStyle = rgba(col, 0.1 * a);
        ctx.fillRect(-CWd / 2 + 6 * u, y - lh / 2 + 1 * u, CWd - 12 * u, lh - 2 * u);
        ctx.fillStyle = rgba(col, 0.85 * a);
        ctx.fillRect(-CWd / 2 + 6 * u, y - lh / 2 + 1 * u, 1.5 * u, lh - 2 * u);
      };

      const MOVE = [
        ['    for attempt in range(3):', '+   for attempt in range(n):'],
        ['      try: return await self._send(req)', '+     try: return await fn(*a)'],
        ['      except Timeout: await sleep(2**attempt)', '+     except Timeout: await sleep(2**attempt)']
      ];
      const mv = (j) => eio(prog(t, 10.5 + j * 0.09, 11.05 + j * 0.09));
      const hl = prog(t, 9.8, 10.05);
      const after = eout(prog(t, 11.2, 11.45));

      /* card A — original file */
      card(A, 'gateway_engine.py', t < 11.2 ? 'editing' : 'M  +28 −14', C.amber, (lx, ly) => {
        codeRow('class GatewayEngine:', lx, ly, 'ctx', 1);
        codeRow('  async def dispatch(self, req):', lx, ly + lh, 'ctx', 1);
        for (let j = 0; j < 3; j++) {
          const left = clamp(mv(j) * 4);
          strip(lx, ly + (2 + j) * lh, C.amber, hl * (1 - left));
          codeRow(MOVE[j][0], lx, ly + (2 + j) * lh, hl > 0 ? 'hl' : 'ctx', 1 - left);
        }
        if (after > 0) {
          strip(lx, ly + 2 * lh, C.sage, after);
          codeRow('+   return await retry_async(self._send, req)', lx + (1 - after) * 8 * u, ly + 2 * lh, 'add', after);
        }
        codeRow('    raise GatewayTimeout(req.id)', lx, ly + lerp(5, 3, mv(2)) * lh, 'ctx', 1);
      });

      /* card B — the new module */
      card(B, 'retry_policy.py', t >= 10.35 ? 'A  +16  new' : '', C.sageB, (lx, ly) => {
        const sig = '+ async def retry_async(fn, *a, n=3):';
        const n = Math.ceil(prog(t, 10.35, 10.7) * sig.length);
        if (n > 0) { strip(lx, ly, C.sage, 1); codeRow(sig.slice(0, n), lx, ly, 'add', 1); }
        for (let j = 0; j < 3; j++) {
          const land = prog(mv(j), 0.9, 1);
          strip(lx, ly + (1 + j) * lh, C.sage, land);
          codeRow(MOVE[j][1], lx + (1 - land) * 6 * u, ly + (1 + j) * lh, 'add', land);
        }
      });

      /* the lifted rows travel as light bars: text dissolves out of A, re-forms in B */
      MOVE.forEach(([from, to], j) => {
        const q = mv(j);
        if (q <= 0 || q >= 1) return;
        const [sx, sy] = rowAt(A, 2 + j), [tx, ty2] = rowAt(B, 1 + j);
        const x = lerp(sx, tx, q), y = lerp(sy, ty2, q) - Math.sin(q * Math.PI) * (18 + j * 10) * u;
        const s = lerp(A.s, B.s, q), a = lerp(A.a, B.a, q);
        if (a <= 0.01) return;
        ctx.font = `400 ${fs}px ${MONO}`;
        const bw = lerp(ctx.measureText(from.trim()).width, ctx.measureText(to).width, q) * s * lerp(1, 0.55, Math.sin(q * Math.PI));
        const col = q < 0.5 ? C.amber : C.sageB;
        glow(ctx, q < 0.5 ? 'amber' : 'sage', x + bw / 2, y, 20 * u, 0.4 * Math.sin(q * Math.PI) * a);
        ctx.globalAlpha = a * Math.min(1, Math.sin(q * Math.PI) * 3);
        rr(ctx, x, y - 2 * u, bw, 4 * u, 2 * u);
        const g = ctx.createLinearGradient(x, 0, x + bw, 0);
        g.addColorStop(0, rgba(col, 0.95)); g.addColorStop(1, rgba(col, 0.15));
        ctx.fillStyle = g; ctx.fill();
        ctx.globalAlpha = 1;
      });

      /* import wire: call site in A ← definition in B */
      const wire = prog(t, 11.3, 11.6) * fadeOut;
      if (wire > 0) {
        const [ax0, ay0] = mobile ? [A.x, A.y + (CHt / 2) * A.s] : [A.x + (CWd / 2) * A.s, rowAt(A, 2)[1]];
        const [bx0, by0] = mobile ? [B.x, B.y - (CHt / 2) * B.s] : [B.x - (CWd / 2) * B.s, rowAt(B, 0)[1]];
        ctx.save();
        ctx.setLineDash([3 * u, 3 * u]);
        ctx.lineDashOffset = t * 12 * u;
        ctx.strokeStyle = rgba(C.sageB, 0.7 * wire);
        ctx.lineWidth = 1.2 * u;
        ctx.beginPath();
        ctx.moveTo(bx0, by0);
        if (mobile) ctx.lineTo(ax0, ay0);
        else ctx.bezierCurveTo(bx0 - gap * 0.6, by0, ax0 + gap * 0.6, ay0, ax0, ay0);
        ctx.stroke();
        ctx.restore();
        glow(ctx, 'sage', ax0, ay0, 12 * u, 0.8 * wire);
        ctx.fillStyle = rgba(C.sageB, wire);
        ctx.beginPath(); ctx.arc(ax0, ay0, 2.4 * u, 0, Math.PI * 2); ctx.fill();
        if (!mobile) txt(ctx, 'import', (ax0 + bx0) / 2, Math.min(ay0, by0) - 12 * u, F(8, 7), rgba(C.ink, 0.45 * wire), 'center');
      }

      /* snapshot: shutter, caption, checkpoint drops onto the timeline */
      const sl = prog(t, 11.45, 11.6) * (1 - prog(t, 11.9, 12.05));
      if (sl > 0) {
        const topY = Math.min(A.y - (CHt / 2) * A.s, B.y - (CHt / 2) * B.s);
        ctx.globalAlpha = sl;
        pill(ctx, '◆  FileHistory 快照 #03  ·  2 个文件', mobile ? cx : (A.x + B.x) / 2, topY - 20 * u, F(8.6, 7.2), rgba(C.sageB, 0.95), rgba(C.sage, 0.45));
        ctx.globalAlpha = 1;
      }
      const dq = prog(t, 11.55, 11.85);
      if (dq > 0 && dq < 1) {
        const tyy = h * 0.925 - 9 * u;
        const tx0 = mobile ? w * 0.08 : w * 0.36, tx1 = mobile ? w * 0.92 : w * 0.955;
        const ex2 = lerp(tx0, tx1, 11.85 / HERO_DUR);
        const sx = mobile ? cx : (A.x + B.x) / 2, sy = mobile ? B.y + (CHt / 2) * B.s : A.y + (CHt / 2) * A.s;
        const e = eio(dq);
        const mx = (sx + ex2) / 2, my = sy + 10 * u;
        const qx = (1 - e) * (1 - e) * sx + 2 * (1 - e) * e * mx + e * e * ex2;
        const qy = (1 - e) * (1 - e) * sy + 2 * (1 - e) * e * my + e * e * tyy;
        glow(ctx, 'sage', qx, qy, 16 * u, 0.9);
        ctx.save();
        ctx.translate(qx, qy); ctx.rotate(Math.PI / 4 + e * Math.PI);
        ctx.fillStyle = rgba(C.sageB, 1);
        ctx.fillRect(-3.5 * u, -3.5 * u, 7 * u, 7 * u);
        ctx.restore();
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
    [6.4, 9.4, [[6.6, 'warn', '○', 'edit', 'gateway_engine.py  +28 −14'], [6.9, 'warn', '○', 'create', 'retry_policy.py  +16'], [7.5, 'warn', '⏸', 'L3', '等待本机授权…'], [8.55, '', '✓', '已批准', '本次写入 · 2 个文件']]],
    [9.4, 12.4, [[9.6, 'head', '◆', 'split', 'gateway_engine.py → retry_policy.py'], [10.4, 'add', '+', 'create', 'retry_policy.py  A +16'], [11.0, 'warn', '~', 'edit', 'gateway_engine.py  M +28 −14'], [11.85, '', '✓', 'checkpoint', '#03 · FileHistory · 2 files']]],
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
     THEATER 01 — Permission pipeline: three glass layers, three fates,
     one verdict ledger
     ========================================================================== */
  const LEDGER = [
    { req: 'read  src/gates.py', v: [[2.8, '✓ ALLOW', '只读自动放行', C.sageB]] },
    { req: 'edit  src/gates.py', v: [[3.3, '⏸ ASK', 'L3 · 等待批准', C.amber], [4.85, '✓ APPROVED', '检查点 #04', C.sageB]] },
    { req: 'edit  src/billing.py', v: [[4.2, '✕ DENY', 'L2 · 越界', C.red]] }
  ];

  const gateRender = (ctx, w, h, t) => {
    const u = h / 400;
    const narrow = w < 520;
    ambient(ctx, w, h, w * 0.5, h * 0.42, w * 0.55, 'sage', 0.08);
    const SL = [0.34, 0.5, 0.66].map((f) => f * w);
    const top = h * 0.24, bot = h * 0.7, sk = 14 * u;
    const lanes = [0.33, 0.47, 0.61].map((f) => f * h);
    const xA = w * 0.1, xD = w * 0.9;

    txt(ctx, 'PERMISSION PIPELINE  ·  固定顺序逐层裁决', 18 * u, 20 * u, 8.5 * u, rgba(C.ink, 0.38));
    if (!narrow) {
      const n = LEDGER.filter((r) => t >= r.v[r.v.length - 1][0]).length;
      txt(ctx, `AUDIT  ${n} / 3 RESOLVED`, w - 18 * u, 20 * u, 8.5 * u, rgba(n === 3 ? C.sageB : C.ink, n === 3 ? 0.75 : 0.38), 'right');
    }

    /* lane guides */
    ctx.save();
    ctx.setLineDash([2 * u, 6 * u]);
    ctx.strokeStyle = rgba(C.ink, 0.07);
    ctx.lineWidth = 1 * u;
    lanes.forEach((y) => { ctx.beginPath(); ctx.moveTo(xA, y); ctx.lineTo(xD, y); ctx.stroke(); });
    ctx.restore();

    /* source: agent, with a launch ring for every request */
    const ay = lanes[1];
    glow(ctx, 'sage', xA, ay, 34 * u, 0.5);
    [0.4, 1.4, 2.6].forEach((t0) => {
      const p = prog(t, t0, t0 + 0.7);
      if (p <= 0 || p >= 1) return;
      ctx.strokeStyle = rgba(C.sageB, (1 - p) * 0.55);
      ctx.lineWidth = 1 * u;
      ctx.beginPath(); ctx.arc(xA, ay, lerp(7, 28, eout(p)) * u, 0, Math.PI * 2); ctx.stroke();
    });
    ctx.fillStyle = rgba(C.sageB, 0.95);
    ctx.beginPath(); ctx.arc(xA, ay, 7 * u, 0, Math.PI * 2); ctx.fill();
    txt(ctx, 'AGENT', xA, ay + 22 * u, 8.5 * u, rgba(C.ink, 0.45), 'center');

    /* sink: disk, ripples when a request lands */
    const dx = xD, dy = lanes[1];
    [[2.8, 'sage'], [6.2, 'sage']].forEach(([t0, key]) => {
      const p = prog(t, t0, t0 + 0.8);
      glow(ctx, key, dx, dy, 34 * u, 0.55 * bell(t, t0 + 0.05, 0.18));
      if (p <= 0 || p >= 1) return;
      ctx.strokeStyle = rgba(C.sageB, (1 - p) * 0.6);
      ctx.lineWidth = 1 * u;
      ctx.beginPath(); ctx.ellipse(dx, dy, lerp(15, 36, eout(p)) * u, lerp(5, 13, eout(p)) * u, 0, 0, Math.PI * 2); ctx.stroke();
    });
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
    const NAMES = [['L1', '规则层', 'deny > allow'], ['L2', '任务范围层', 'scope'], ['L3', '权限档位层', '写入需批准']];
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
      if (!narrow) txt(ctx, NAMES[i][2], x, bot + 15 * u, 8 * u, rgba(C.ink, 0.38), 'center');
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

    /* tokens — labels retract before they reach the disk */
    const token = (x, y, col, glowKey, label, a, labelCol) => {
      if (a <= 0.01) return;
      glow(ctx, glowKey, x, y, 18 * u, 0.75 * a);
      ctx.fillStyle = rgba(col, a);
      ctx.beginPath(); ctx.arc(x, y, 4.5 * u, 0, Math.PI * 2); ctx.fill();
      const la = a * (1 - prog(x, xD - 90 * u, xD - 45 * u));
      if (la <= 0.01 || !label) return;
      ctx.globalAlpha = la;
      pill(ctx, label, x, y - 16 * u, 8.2 * u, rgba(labelCol || col, 0.95), rgba(col, 0.4));
      ctx.globalAlpha = 1;
    };

    /* T1 — read: passes everything */
    {
      const a = prog(t, 0.4, 0.6) * (1 - prog(t, 2.75, 2.95));
      const x = lerp(xA, xD, prog(t, 0.4, 2.8));
      token(x, lanes[0], C.sageB, 'sage', 'read src/gates.py', a);
    }

    /* T2 — write: held at L3 until approved */
    {
      const a = prog(t, 1.4, 1.6) * (1 - prog(t, 6.1, 6.3));
      let x;
      if (t < 3.2) x = lerp(xA, SL[2] - 12 * u, prog(t, 1.4, 3.2));
      else if (t < 5.0) x = SL[2] - 12 * u + Math.sin(t * 30) * 0.6 * u;
      else x = lerp(SL[2] - 12 * u, xD, eio(prog(t, 5.0, 6.2)));
      const ok = t >= 4.85;
      token(x, lanes[1], ok ? C.sageB : C.amber, ok ? 'sage' : 'amber', narrow && t > 3.3 && t < 5.9 ? '' : 'edit src/gates.py  +4 −2', a);
      const ba = prog(t, 3.35, 3.6) * (1 - prog(t, 5.6, 5.9));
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
      if (la > 0) txt(ctx, '✕ 越界写入 · 已阻断', SL[1] + 22 * u, lanes[2], 9 * u, rgba(C.red, 0.9 * la), 'left');
    }

    /* verdict ledger: what actually happened to each request */
    const gx = w * 0.05, gap = 10 * u, cwid = (w * 0.9 - gap * 2) / 3;
    const ly = h * 0.79, lh = 50 * u;
    LEDGER.forEach((r, i) => {
      const x = gx + i * (cwid + gap);
      let cur = null;
      r.v.forEach((v) => { if (t >= v[0]) cur = v; });
      const ap = cur ? eout(prog(t, cur[0], cur[0] + 0.4)) : 0;
      rr(ctx, x, ly, cwid, lh, 9 * u);
      ctx.fillStyle = 'rgba(13,14,18,0.92)'; ctx.fill();
      ctx.lineWidth = 1;
      if (cur) {
        ctx.strokeStyle = rgba(cur[3], 0.08 + 0.14 * ap); ctx.stroke();
        glow(ctx, cur[3] === C.red ? 'red' : cur[3] === C.amber ? 'amber' : 'sage', x + 14 * u, ly + 34 * u, 26 * u, 0.5 * (1 - ap));
      } else {
        ctx.save(); ctx.setLineDash([3 * u, 4 * u]); ctx.strokeStyle = rgba(C.ink, 0.12); ctx.stroke(); ctx.restore();
      }
      txt(ctx, r.req, x + 12 * u, ly + 16 * u, 8.2 * u, rgba(C.ink, cur ? 0.6 : 0.3));
      if (cur) {
        ctx.fillStyle = rgba(cur[3], 0.85 * ap);
        ctx.fillRect(x, ly + 13 * u, 2 * u, lh - 26 * u);
        txt(ctx, cur[1], x + 12 * u + (1 - ap) * 6 * u, ly + 34 * u, 9.2 * u, rgba(cur[3], 0.95 * ap), 'left', MONO, 600);
        if (!narrow) txt(ctx, cur[2], x + cwid - 12 * u, ly + 34 * u, 8.6 * u, rgba(C.ink, 0.5 * ap), 'right', SANS);
      } else {
        txt(ctx, 'pending', x + 12 * u, ly + 34 * u, 8.6 * u, rgba(C.ink, 0.22 + 0.1 * Math.sin(t * 5 + i)));
      }
    });

    fadeCanvas(ctx, w, h, Math.min(prog(t, 0, 0.3), 1 - prog(t, 8.5, 9)));
  };

  /* ==========================================================================
     THEATER 02 — Time-travel: snapshot deck + workspace ledger + /rewind fork
     ========================================================================== */
  const CARDS = [
    { name: 'gateway.py', tag: 'T-2 · 基线', lines: [['ctx', 'class StreamGateway:'], ['ctx', '  async def handle(self, req):'], ['ctx', '    conn = await self._acquire()'], ['ctx', '    route = self._match(req.path)'], ['ctx', '    return await self._fwd(conn, req)']] },
    { name: 'router.py', tag: 'T-1 · 拆分路由  +18 −6', lines: [['del', '-   route = self._match(req.path)'], ['add', '+   route = self.router.resolve(path)'], ['add', '+   async with self.pool.lease() as c:'], ['ctx', '      return await self._fwd(c, req)'], ['add', '+ class AsyncRouter: ...']] },
    { name: 'limiter.py', tag: 'T0 · 并发限流  +24 −2', lines: [['add', '+ class TokenBucketLimiter:'], ['add', '+   async def acquire(self, key):'], ['add', '+     return await self._bucket.take(key)'], ['del', '-   # TODO: no rate limiting'], ['ctx', '    # pytest → 24 passed']] }
  ];
  const CARD_IN = [0.3, 1.6, 3.2];
  const TRACKED = [['gateway.py', 'base', 0.3], ['router.py', 'A +18', 2.0], ['limiter.py', 'A +24', 3.6]];
  const rwr = rng(77);
  const DUST = Array.from({ length: 46 }, () => ({ x: rwr(), y: rwr(), v: 0.5 + rwr(), d: rwr() * 0.5 }));

  const rewindRender = (ctx, w, h, t) => {
    const u = h / 400;
    const narrow = w < 520;
    ambient(ctx, w, h, w * 0.55, h * 0.45, w * 0.5, 'blue', 0.07);
    txt(ctx, 'FILEHISTORY  ·  逐轮快照与无损回退', 18 * u, 20 * u, 8.5 * u, rgba(C.ink, 0.38));

    const rw = eio(prog(t, 5.8, 6.8));
    const cw = narrow ? w * 0.5 : w * 0.46, chh = Math.min(h * 0.5, 140 * u);
    const fx = narrow ? w * 0.55 : w * 0.615, fy = h * 0.47;
    const enter = CARD_IN.map((a) => eout(prog(t, a, a + 0.75)));
    const depthOf = (k) => {
      let d = 0;
      for (let j = k + 1; j < 3; j++) d += enter[j] * (j === 2 ? 1 - rw : 1);
      return d;
    };

    /* workspace ledger: tracked files + conversation turns roll back together */
    if (!narrow) {
      const px = w * 0.05, pw = w * 0.2;
      const y0 = h * 0.2;
      txt(ctx, 'TRACKED FILES', px, y0, 8 * u, rgba(C.ink, 0.34));
      ctx.fillStyle = rgba(C.ink, 0.07); ctx.fillRect(px, y0 + 9 * u, pw, 1);
      TRACKED.forEach(([name, badge, at], i) => {
        const a = eout(prog(t, at, at + 0.35));
        if (a <= 0.01) return;
        const yy = y0 + (25 + i * 19) * u;
        const gone = i === 2 ? rw : 0;
        const reverted = gone > 0.5;
        ctx.globalAlpha = a * (1 - 0.4 * gone);
        ctx.beginPath(); ctx.arc(px + 3 * u, yy, 2.4 * u, 0, Math.PI * 2);
        ctx.fillStyle = reverted ? rgba(C.amber, 0.9) : i === 0 ? rgba(C.ink, 0.45) : rgba(C.sageB, 0.9);
        ctx.fill();
        const fs = 9 * u;
        txt(ctx, name, px + 12 * u, yy, fs, rgba(C.ink, 0.82));
        if (gone > 0) {
          ctx.font = `400 ${Math.max(fs, MINF)}px ${MONO}`;
          const tw = ctx.measureText(name).width;
          ctx.fillStyle = rgba(C.amber, 0.85);
          ctx.fillRect(px + 12 * u, yy, tw * gone, 1.2 * u);
        }
        txt(ctx, reverted ? 'reverted' : badge, px + pw, yy, 8 * u, rgba(reverted ? C.amber : i === 0 ? C.ink : C.sageB, reverted ? 0.9 : i === 0 ? 0.35 : 0.85), 'right');
        ctx.globalAlpha = 1;
      });

      const y1 = y0 + 96 * u;
      const turns = CARD_IN.filter((a) => t >= a + 0.2).length - (rw > 0.5 ? 1 : 0);
      txt(ctx, 'CONVERSATION', px, y1, 8 * u, rgba(C.ink, 0.34));
      txt(ctx, `${Math.max(turns, 0)} 轮`, px + pw, y1, 8 * u, rgba(rw > 0.5 ? C.amber : C.ink, rw > 0.5 ? 0.85 : 0.5), 'right');
      ctx.fillStyle = rgba(C.ink, 0.07); ctx.fillRect(px, y1 + 9 * u, pw, 1);
      CARD_IN.forEach((at, k) => {
        const a = eout(prog(t, at + 0.2, at + 0.7));
        if (a <= 0.01) return;
        const yy = y1 + (24 + k * 15) * u;
        const gone = k === 2 ? rw : 0;
        ctx.globalAlpha = 1 - 0.55 * gone;
        rr(ctx, px, yy - 4 * u, pw * [0.88, 0.64, 0.78][k] * a, 8 * u, 4 * u);
        ctx.fillStyle = gone > 0.3 ? rgba(C.amber, 0.28) : k === 2 ? rgba(C.sage, 0.22) : rgba(C.ink, 0.11);
        ctx.fill();
        ctx.globalAlpha = 1;
      });
    }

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
      /* cards behind keep a faint echo of their code instead of going blank */
      const depthA = lerp(1, 0.24, clamp(d)) * (1 - clamp(d - 1));
      card.lines.forEach(([type, s0], li) => {
        const la = clamp(nVis - li) * depthA;
        if (la <= 0) return;
        const ly = T + 46 * u + li * 17 * u;
        if (type !== 'ctx') {
          ctx.fillStyle = type === 'add' ? rgba(C.sage, 0.13 * la) : rgba(C.red, 0.11 * la);
          ctx.fillRect(-cw / 2 + 6 * u, ly - 8 * u, (cw - 12 * u) * eout(clamp(la)), 16 * u);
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

    /* timeline — the abandoned future forks off instead of being erased */
    const ty = h * 0.87;
    const X = [0.22, 0.5, 0.78].map((f) => f * w);
    const archY = ty - 26 * u * rw;
    ctx.lineWidth = 1 * u;
    ctx.strokeStyle = rgba(C.ink, 0.12);
    ctx.beginPath(); ctx.moveTo(w * 0.12, ty); ctx.lineTo(X[1], ty); ctx.stroke();
    ctx.strokeStyle = rgba(C.ink, 0.12 * (1 - 0.5 * rw));
    ctx.beginPath(); ctx.moveTo(X[1], ty); ctx.lineTo(w * 0.88, ty); ctx.stroke();
    if (rw > 0) {
      ctx.save();
      ctx.setLineDash([2 * u, 3 * u]);
      ctx.strokeStyle = rgba(C.amber, 0.55 * rw);
      ctx.beginPath(); ctx.moveTo(X[1], ty); ctx.bezierCurveTo(lerp(X[1], X[2], 0.45), ty, lerp(X[1], X[2], 0.55), archY, X[2], archY); ctx.stroke();
      ctx.restore();
    }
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
      const ny = k === 2 ? archY : ty;
      ctx.beginPath(); ctx.arc(X[k], ny, 4.5 * u, 0, Math.PI * 2);
      ctx.fillStyle = 'rgba(8,9,12,1)'; ctx.fill();
      ctx.lineWidth = 1.2 * u;
      if (archived) { ctx.setLineDash([2 * u, 2 * u]); ctx.strokeStyle = rgba(C.amber, 0.7); }
      else ctx.strokeStyle = on ? rgba(C.sageB, 0.9) : rgba(C.ink, 0.25);
      ctx.stroke(); ctx.setLineDash([]);
      if (on && !archived) { ctx.fillStyle = rgba(C.sageB, 0.9); ctx.beginPath(); ctx.arc(X[k], ny, 1.8 * u, 0, Math.PI * 2); ctx.fill(); }
      if (archived) txt(ctx, 'T0 · 已归档分支', X[k] + 10 * u, ny, 8.6 * u, rgba(C.amber, 0.8), 'left');
      else txt(ctx, lb, X[k], ny + 16 * u, 8.6 * u, rgba(C.ink, on ? 0.75 : 0.3), 'center');
    });
    glow(ctx, rw > 0 && t < 7.2 ? 'amber' : 'sage', px, ty, 16 * u, 0.9);
    ctx.fillStyle = 'rgba(255,255,255,0.95)';
    ctx.beginPath(); ctx.arc(px, ty, 2.6 * u, 0, Math.PI * 2); ctx.fill();

    fadeCanvas(ctx, w, h, Math.min(prog(t, 0, 0.3), 1 - prog(t, 9.4, 10)));
  };

  /* ==========================================================================
     THEATER 03 — One core, two clients in lockstep, an orbit of extensions
     ========================================================================== */
  const SATS = ['MCP', 'Skill', 'Hook', 'Cron', 'Playwright', 'ComfyUI'];
  const TUI_LINES = [
    [0.8, 'repo_map', 'permission/', '0.4s'],
    [1.8, 'read', 'permission_gate.py', '0.2s'],
    [2.8, 'edit', 'gate.py  +4 −2', '1.1s', 4.2],
    [4.6, 'pytest', '12 passed', '1.9s']
  ];
  const BURSTS = [0.8, 1.8, 2.8, 4.2, 4.6];

  const drawDesk = (ctx, R, u, light, t) => {
    const ink = light ? '30,30,36' : C.ink;
    const okCol = light ? '40,140,90' : C.sageB;
    ctx.fillStyle = light ? '#f3f2ee' : '#111216'; ctx.fillRect(R.x, R.y, R.w, R.h);
    ctx.fillStyle = light ? '#e8e6df' : '#0c0d10'; ctx.fillRect(R.x, R.y + 16 * u, R.w * 0.27, R.h - 16 * u);
    ['#ff5f57', '#febc2e', '#28c840'].forEach((c, k) => {
      ctx.fillStyle = c; ctx.beginPath(); ctx.arc(R.x + (9 + k * 8) * u, R.y + 8 * u, 2.4 * u, 0, Math.PI * 2); ctx.fill();
    });
    /* sidebar: sessions */
    for (let k = 0; k < 5; k++) {
      ctx.fillStyle = rgba(ink, k === 0 ? 0.16 : 0.07);
      rr(ctx, R.x + 7 * u, R.y + (26 + k * 13) * u, R.w * 0.27 - 14 * u, 6 * u, 3 * u); ctx.fill();
    }
    ctx.fillStyle = rgba(C.sage, 0.9);
    ctx.beginPath(); ctx.arc(R.x + R.w * 0.27 - 10 * u, R.y + 29 * u, 1.8 * u, 0, Math.PI * 2); ctx.fill();

    const mx = R.x + R.w * 0.27 + 10 * u, mw = R.w * 0.73 - 20 * u;
    /* user message */
    ctx.fillStyle = rgba(C.sage, light ? 0.2 : 0.16);
    rr(ctx, mx + mw * 0.36, R.y + 24 * u, mw * 0.64, 16 * u, 8 * u); ctx.fill();
    txt(ctx, '重构权限网关', mx + mw - 8 * u, R.y + 32.5 * u, 7.4 * u, rgba(ink, 0.78), 'right', SANS, 500);

    /* tool chips — the same events the terminal shows, at the same instant */
    const fade = 1 - prog(t, 9.2, 9.8);
    TUI_LINES.forEach(([lt, name, , , doneAt], k) => {
      const a = prog(t, lt, lt + 0.3) * fade;
      if (a <= 0) return;
      const y = R.y + (56 + k * 16) * u;
      const done = doneAt ? t >= doneAt : true;
      ctx.globalAlpha = a;
      rr(ctx, mx + (1 - a) * 6 * u, y - 6.5 * u, mw * (R.w < 170 ? 0.95 : 0.66), 13 * u, 6.5 * u);
      ctx.fillStyle = rgba(ink, 0.05); ctx.fill();
      ctx.strokeStyle = done ? rgba(C.sage, 0.4) : rgba(C.amber, 0.55); ctx.lineWidth = 1; ctx.stroke();
      if (done) txt(ctx, '✓', mx + 8 * u, y, 7.4 * u, rgba(okCol, 1), 'center');
      else {
        ctx.strokeStyle = rgba(C.amber, 1); ctx.lineWidth = 1.1 * u;
        ctx.beginPath(); ctx.arc(mx + 8 * u, y, 2.8 * u, t * 8, t * 8 + 4.2); ctx.stroke();
      }
      txt(ctx, name, mx + 15 * u, y, 7.4 * u, rgba(ink, 0.82));
      ctx.globalAlpha = 1;
    });
    /* assistant summary streams in after the tests pass */
    const ans = prog(t, 5.0, 6.2) * fade;
    if (ans > 0) {
      [0.94, 0.72, 0.5].forEach((f, k) => {
        const q = eout(clamp(ans * 3 - k));
        if (q <= 0) return;
        ctx.fillStyle = rgba(ink, k === 0 ? 0.16 : 0.1);
        rr(ctx, mx, R.y + (126 + k * 10) * u, mw * f * q, 5 * u, 2.5 * u); ctx.fill();
      });
    }
    ctx.strokeStyle = rgba(ink, light ? 0.14 : 0.12);
    ctx.lineWidth = 1;
    rr(ctx, mx, R.y + R.h - 32 * u, mw, 22 * u, 8 * u); ctx.stroke();
  };

  const dualRender = (ctx, w, h, t) => {
    const u = h / 400;
    const narrow = w < 520;
    ambient(ctx, w, h, w * 0.5, h * 0.47, w * 0.4, 'sage', 0.09);
    txt(ctx, 'SHARED RUNTIME  ·  双端同核', 18 * u, 20 * u, 8.5 * u, rgba(C.ink, 0.38));
    if (!narrow) {
      const n = TUI_LINES.filter(([lt]) => t >= lt).length * (t < 9.2 ? 1 : 0);
      txt(ctx, `EVENTS IN SYNC  ${n} / ${TUI_LINES.length}`, w - 18 * u, 20 * u, 8.5 * u, rgba(n === TUI_LINES.length ? C.sageB : C.ink, n === TUI_LINES.length ? 0.75 : 0.38), 'right');
    }
    const cx = w * 0.5, cy = h * 0.47;
    const L = { x: w * 0.045, y: h * 0.22, w: w * 0.31, h: h * 0.54 };
    const R = { x: w * 0.645, y: h * 0.22, w: w * 0.31, h: h * 0.54 };

    /* streams core → clients: a quiet idle flow plus one bright packet per tool event */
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
        glow(ctx, k % 2 ? 'blue' : 'sage', x, y, 5 * u, 0.4 * Math.sin(q * Math.PI));
      }
      BURSTS.forEach((lt) => {
        const q = prog(t, lt - 0.55, lt);
        if (q > 0 && q < 1) {
          const e = eio(q);
          for (let k = 5; k >= 0; k--) {
            const [x, y] = bez(...p, clamp(e - k * 0.03));
            glow(ctx, k ? 'sage' : 'white', x, y, (10 - k * 1.3) * u, 0.9 * (1 - k / 6));
          }
        }
        glow(ctx, 'sage', p[3][0], p[3][1], 24 * u, 0.75 * bell(t, lt, 0.12));
      });
    });

    /* desktop client with circular theme reveal */
    ctx.save();
    rr(ctx, L.x, L.y, L.w, L.h, 9 * u); ctx.clip();
    const diag = Math.hypot(L.w, L.h);
    const p1 = eio(prog(t, 2.4, 3.3)), p2 = eio(prog(t, 6.9, 7.8));
    if (t < 2.4) drawDesk(ctx, L, u, false, t);
    else if (t < 3.3) {
      drawDesk(ctx, L, u, false, t);
      ctx.save(); ctx.beginPath(); ctx.arc(L.x + 10 * u, L.y + L.h - 10 * u, p1 * diag, 0, Math.PI * 2); ctx.clip(); drawDesk(ctx, L, u, true, t); ctx.restore();
    } else if (t < 6.9) drawDesk(ctx, L, u, true, t);
    else if (t < 7.8) {
      drawDesk(ctx, L, u, true, t);
      ctx.save(); ctx.beginPath(); ctx.arc(L.x + L.w - 10 * u, L.y + 10 * u, p2 * diag, 0, Math.PI * 2); ctx.clip(); drawDesk(ctx, L, u, false, t); ctx.restore();
    } else drawDesk(ctx, L, u, false, t);
    ctx.restore();
    rr(ctx, L.x, L.y, L.w, L.h, 9 * u);
    ctx.strokeStyle = rgba(C.ink, 0.16); ctx.lineWidth = 1; ctx.stroke();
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
    if (!narrow) txt(ctx, '重构权限网关', R.x + 72 * u, R.y + 14 * u, 8.4 * u, rgba(C.ink, 0.6), 'left', SANS);
    ctx.fillStyle = rgba(C.ink, 0.07); ctx.fillRect(R.x, R.y + 25 * u, R.w, 1);
    const loopA = 1 - prog(t, 9.2, 9.8);
    TUI_LINES.forEach(([lt, name, path, dur, doneAt], k) => {
      const a = prog(t, lt, lt + 0.3) * loopA;
      if (a <= 0) return;
      const y = R.y + (44 + k * 20) * u;
      const done = doneAt ? t >= doneAt : true;
      if (done) txt(ctx, '✓', R.x + 10 * u, y, 9 * u, rgba(C.sageB, a));
      else {
        ctx.strokeStyle = rgba(C.amber, a); ctx.lineWidth = 1.3 * u;
        ctx.beginPath(); ctx.arc(R.x + 13 * u, y, 3.5 * u, t * 8, t * 8 + 4.2); ctx.stroke();
      }
      txt(ctx, name, R.x + 24 * u, y, 8.8 * u, rgba(C.ink, 0.9 * a));
      if (!narrow) {
        ctx.save();
        ctx.beginPath(); ctx.rect(R.x + 70 * u, y - 8 * u, R.w - 108 * u, 16 * u); ctx.clip();
        txt(ctx, path, R.x + 70 * u, y, 8.2 * u, rgba(C.ink, 0.45 * a));
        ctx.restore();
      }
      const shown = done ? dur : (((t - lt) % 2) + 0.4).toFixed(1) + 's';
      txt(ctx, shown, R.x + R.w - 10 * u, y, 8.2 * u, rgba(C.ink, 0.4 * a), 'right');
    });
    const sum = prog(t, 5.0, 5.4) * loopA;
    if (sum > 0) txt(ctx, narrow ? '● 12 passed' : '● 2 files changed · 12 passed', R.x + 10 * u, R.y + 136 * u, 8.2 * u, rgba(C.sageB, 0.75 * sum));
    if (mod(t, 1) < 0.55) { ctx.fillStyle = rgba(C.sageB, 0.85); ctx.fillRect(R.x + 10 * u, R.y + R.h - 20 * u, 6 * u, 11 * u); }
    txt(ctx, '/rewind · /doctor', R.x + 22 * u, R.y + R.h - 14 * u, 8.2 * u, rgba(C.ink, 0.3));

    /* orbit of extensions + core */
    const sats = narrow ? SATS.slice(0, 4) : SATS;
    const ORX = (narrow ? 64 : 80) * u, ORY = 28 * u;
    const orb = sats.map((name, k) => {
      const a = t * 0.4 + (k / sats.length) * Math.PI * 2;
      return { name, x: cx + Math.cos(a) * ORX, y: cy + Math.sin(a) * ORY - 2 * u, z: Math.sin(a) };
    });
    ctx.strokeStyle = rgba(C.ink, 0.08); ctx.lineWidth = 1 * u;
    ctx.beginPath(); ctx.ellipse(cx, cy - 2 * u, ORX, ORY, 0, 0, Math.PI * 2); ctx.stroke();
    const drawSat = (s) => {
      const a = 0.4 + 0.6 * (s.z * 0.5 + 0.5);
      ctx.globalAlpha = a;
      pill(ctx, s.name, s.x, s.y, (7.6 + s.z * 0.9) * u, rgba(C.ink, 0.92), rgba(C.sage, 0.3 + 0.2 * (s.z * 0.5 + 0.5)));
      ctx.globalAlpha = 1;
    };
    orb.filter((s) => s.z < 0).forEach(drawSat);

    const beat = Math.exp(-Math.pow((mod(t, 1.15) - 0.1) / 0.06, 2));
    const emit = BURSTS.reduce((m, lt) => Math.max(m, bell(t, lt - 0.55, 0.1)), 0);
    glow(ctx, 'sage', cx, cy, 70 * u, 0.5 + 0.2 * beat + 0.3 * emit);
    ctx.beginPath();
    for (let k = 0; k < 6; k++) {
      const a = Math.PI / 6 + (k / 6) * Math.PI * 2;
      const r = 24 * u * (1 + 0.05 * beat + 0.08 * emit);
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

    txt(ctx, 'Shared Runtime', cx, cy + 58 * u, 11.5 * u, rgba(C.ink, 0.88), 'center', SANS, 520);
    if (!narrow) txt(ctx, 'tools · models · CODEPULSE.md', cx, cy + 73 * u, 8.4 * u, rgba(C.ink, 0.42), 'center');
    txt(ctx, '同一套运行时与模型配置  ·  会话按客户端分域隔离', w * 0.5, h * 0.9, 9 * u, rgba(C.ink, 0.42), 'center', SANS);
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
      if (!def) return;
      const screen = c.closest('.arch-screen');
      let bar = null;
      if (screen) {
        bar = document.createElement('div');
        bar.className = 'screen-progress';
        bar.setAttribute('aria-hidden', 'true');
        bar.innerHTML = '<i></i>';
        screen.appendChild(bar);
      }
      const pIdx = c.closest('[data-arch-panel]')?.dataset.archPanel;
      const tabBar = pIdx != null ? document.querySelector(`[data-arch-tab="${pIdx}"] .arch-tab-p`) : null;
      const s = addScene(c, Object.assign({}, def, {
        onTime: (t) => {
          const p = (t / def.dur).toFixed(4);
          if (bar) bar.style.setProperty('--p', p);
          if (tabBar) tabBar.style.setProperty('--tp', p);
        }
      }));
      if (!screen) return;
      /* click to pause / resume */
      if (!reduce) {
        screen.classList.add('is-interactive');
        screen.addEventListener('click', () => {
          s.playing = !s.playing; s.dirty = true;
          screen.classList.toggle('is-paused', !s.playing);
        });
      }
      /* every time its tab opens, the story starts from the beginning */
      const panel = c.closest('[data-arch-panel]');
      if (panel && 'MutationObserver' in window) {
        let was = panel.classList.contains('active');
        new MutationObserver(() => {
          const on = panel.classList.contains('active');
          if (on && !was && !reduce) {
            s.t = 0; s.playing = true; s.dirty = true;
            screen.classList.remove('is-paused');
          }
          was = on;
        }).observe(panel, { attributes: true, attributeFilter: ['class'] });
      }
    });
    requestAnimationFrame(loop);
    window.__motion = scenes;
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
