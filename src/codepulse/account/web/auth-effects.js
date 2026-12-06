"use strict";
    // ====================================================
    // 2. 3D Card Tilt & Laser Conic Border Spotlight
    // ====================================================
    const authCard = document.getElementById('auth-card');
    let pointerNormX = 0.5;
    let pointerNormY = 0.5;
    let pointerClientX = window.innerWidth / 2;
    let pointerClientY = window.innerHeight / 2;
    // This page explicitly opts into the animated design requested for desktop
    // sign-in. Keep CSS and JS on the same policy; OS settings remain untouched.
    // ?motion=system restores the OS preference; ?motion=reduce stops motion.
    const requestedMotion = new URLSearchParams(location.search).get('motion');
    const motionMode = ['system', 'reduce'].includes(requestedMotion) ? requestedMotion : 'full';
    document.documentElement.dataset.motion = motionMode;
    const systemMotionPreference = matchMedia('(prefers-reduced-motion: reduce)');
    const hoverPreference = matchMedia('(any-hover: hover) and (any-pointer: fine)');
    const motionPreference = {
      get matches() {
        return motionMode === 'reduce' || (motionMode === 'system' && systemMotionPreference.matches);
      }
    };
    let redrawBackground = () => {};
    let tiltX = 0, tiltY = 0, targetTiltX = 0, targetTiltY = 0;
    let tiltFrame = 0, tiltTime = 0, pointerPresent = false;

    function animateTilt(now) {
      tiltFrame = 0;
      const dt = tiltTime ? Math.max(0, now - tiltTime) : 16.667;
      tiltTime = now;
      const blend = motionPreference.matches ? 1 : 1 - Math.exp(-dt / 65);
      tiltX += (targetTiltX - tiltX) * blend;
      tiltY += (targetTiltY - tiltY) * blend;
      const settled = Math.abs(targetTiltX - tiltX) + Math.abs(targetTiltY - tiltY) < 0.004;
      if (settled) { tiltX = targetTiltX; tiltY = targetTiltY; }
      authCard.style.transform = `rotateX(${tiltX.toFixed(3)}deg) rotateY(${tiltY.toFixed(3)}deg)`;
      if (!settled && !document.hidden) tiltFrame = requestAnimationFrame(animateTilt);
    }

    function updateCardPointer() {
      if (!authCard) return;
      // The transformed bounding box changes with tilt. Use the flat layout box
      // so the bottom corners never feed their own rotation back into the cursor.
      const parent = authCard.offsetParent;
      const origin = parent.getBoundingClientRect();
      const x = pointerClientX - origin.left - parent.clientLeft - authCard.offsetLeft;
      const y = pointerClientY - origin.top - parent.clientTop - authCard.offsetTop;
      const width = authCard.offsetWidth, height = authCard.offsetHeight;
      const inside = pointerPresent && !motionPreference.matches && hoverPreference.matches &&
        x >= -40 && x <= width + 40 && y >= -40 && y <= height + 40;
      authCard.style.setProperty('--mouse-x', `${x}px`);
      authCard.style.setProperty('--mouse-y', `${y}px`);
      authCard.style.setProperty('--spotlight-opacity', inside ? '1' : '0');
      const clamp = value => Math.max(-2.2, Math.min(2.2, value));
      targetTiltX = inside ? clamp((y - height / 2) / (height / 2) * -2.2) : 0;
      targetTiltY = inside ? clamp((x - width / 2) / (width / 2) * 2.2) : 0;
      if (motionPreference.matches || document.hidden) {
        cancelAnimationFrame(tiltFrame); tiltFrame = 0;
        tiltX = tiltY = 0; authCard.style.transform = 'rotateX(0deg) rotateY(0deg)';
      } else if (!tiltFrame) {
        tiltTime = 0; tiltFrame = requestAnimationFrame(animateTilt);
      }
    }

    function resetPointer() {
      pointerPresent = false;
      pointerNormX = pointerNormY = 0.5;
      pointerClientX = innerWidth / 2; pointerClientY = innerHeight / 2;
      updateCardPointer();
    }
    window.addEventListener('blur', resetPointer);
    document.documentElement.addEventListener('pointerleave', resetPointer);
    systemMotionPreference.addEventListener('change', () => {
      if (motionMode === 'system') { resetPointer(); redrawBackground(); }
    });
    hoverPreference.addEventListener('change', updateCardPointer);
    window.addEventListener('resize', updateCardPointer, {passive: true});
    window.addEventListener('scroll', updateCardPointer, {passive: true});
    new ResizeObserver(updateCardPointer).observe(authCard);
    window.addEventListener('pagehide', () => { cancelAnimationFrame(tiltFrame); tiltFrame = 0; });

    window.addEventListener('pointermove', (e) => {
      if (e.pointerType === 'touch') { resetPointer(); return; }
      if (motionPreference.matches) return;
      pointerPresent = true;
      pointerClientX = e.clientX;
      pointerClientY = e.clientY;
      pointerNormX = e.clientX / Math.max(1, window.innerWidth);
      pointerNormY = e.clientY / Math.max(1, window.innerHeight);

      updateCardPointer();
      redrawBackground(true);
    });

    function flareLaserBorder() {
      if (!authCard) return;
      authCard.style.setProperty('--beam-opacity', '0.95');
      setTimeout(() => {
        authCard.style.setProperty('--beam-opacity', '0.42');
      }, 900);
    }

    // ====================================================
    // 3. Multi-Engine WebGL Shader & Spatial Photon Canvas
    // ====================================================
    const currentBgEngine = 0; // 0: Silk Aurora, 1: Prism Orbit, 2: Obsidian Minimal

    (function initLuxuryBackgrounds() {
      const glCanvas = document.getElementById('webgl-canvas');
      const spCanvas = document.getElementById('spatial-canvas');
      if (!glCanvas || !spCanvas) return;

      // --- Part A: WebGL GLSL Real-Time Aurora & Caustics ---
      const gl = glCanvas.getContext('webgl', { alpha: false, antialias: false, powerPreference: 'high-performance' });
      const debugInfo = gl ? gl.getExtension('WEBGL_debug_renderer_info') : null;
      const rendererName = gl ? String((debugInfo ? gl.getParameter(debugInfo.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER)) || '') : '';
      const isSoftwareGL = /SwiftShader|llvmpipe|Software|Microsoft Basic Render/i.test(rendererName);
      if (isSoftwareGL) document.documentElement.dataset.softwareGl = '1';
      let glProgram = null;
      let uTime, uRes, uMouse, uDark, uMode;
      let lastGlDrawAt = 0;

      let contextLost = false;
      function initializeGL() {
        if (!gl) return;
        const vsSource = `
          attribute vec2 a_pos;
          void main() {
            gl_Position = vec4(a_pos, 0.0, 1.0);
          }
        `;
        const fsSource = `
          precision highp float;
          uniform float u_time;
          uniform vec2 u_res;
          uniform vec2 u_mouse;
          uniform float u_dark;
          uniform float u_mode;

          mat2 rot(float a) {
            float s = sin(a), c = cos(a);
            return mat2(c, -s, s, c);
          }

          void main() {
            vec2 uv = (gl_FragCoord.xy - 0.5 * u_res.xy) / min(u_res.x, u_res.y);
            vec2 m = (u_mouse - 0.5) * vec2(u_res.x / min(u_res.x, u_res.y), 1.0);

            float distToMouse = length(uv - m * 0.65);
            vec2 p = uv + (uv - m * 0.65) * exp(-distToMouse * 3.2) * 0.12;

            float t = u_time * 0.22;
            vec3 darkBase = vec3(0.0, 0.0, 0.0);
            vec3 lightBase = vec3(0.973, 0.980, 0.992);

            // Silk wave field
            vec2 q = p;
            float wave = 0.0;
            for (float i = 1.0; i <= 3.0; i++) {
              q *= rot(0.38 + i * 0.12);
              q += vec2(sin(q.y * (2.2 + i) + t * 1.1), cos(q.x * (2.0 + i) - t * 0.9)) * 0.28;
              wave += sin(q.x * 3.2 + q.y * 2.4 + t) / i;
            }
            float silk = smoothstep(-1.1, 1.2, wave);

            // Prism caustic ring
            float ringDist = abs(length(p * rot(t * 0.4)) - 0.56 + 0.06 * sin(atan(p.y, p.x) * 4.0 + t * 2.0));
            float prism = 0.018 / (ringDist + 0.022);

            vec3 auroraDark = mix(vec3(0.01, 0.02, 0.05), vec3(0.04, 0.06, 0.12), silk) * 0.8;
            auroraDark += vec3(0.08, 0.25, 0.55) * pow(max(0.0, wave), 2.2) * 0.12;

            // Crisp Porcelain & Sapphire Silk for Light Mode
            vec3 auroraLight = mix(vec3(0.910, 0.945, 0.996), vec3(0.945, 0.925, 0.996), silk);
            auroraLight += vec3(0.82, 0.90, 1.0) * pow(max(0.0, wave), 2.0) * 0.06;

            float mode0 = clamp(1.0 - abs(u_mode - 0.0), 0.0, 1.0);
            float mode1 = clamp(1.0 - abs(u_mode - 1.0), 0.0, 1.0);
            float mode2 = clamp(1.0 - abs(u_mode - 2.0), 0.0, 1.0);

            vec3 colDark = darkBase
              + auroraDark * mode0
              + (auroraDark * 0.5 + vec3(0.08, 0.32, 0.8) * prism * 0.18) * mode1
              + vec3(0.02, 0.04, 0.08) * exp(-length(uv) * 2.4) * 0.35 * mode2;

            vec3 colLight = lightBase
              + (auroraLight - lightBase) * mode0
              + ((auroraLight - lightBase) * 0.65 + vec3(0.22, 0.48, 0.96) * prism * 0.065) * mode1
              + vec3(0.90, 0.94, 1.0) * exp(-length(uv) * 2.4) * 0.42 * mode2;

            vec3 finalCol = mix(colLight, colDark, u_dark);
            gl_FragColor = vec4(finalCol, 1.0);
          }
        `;

        function compileShader(type, source) {
          const s = gl.createShader(type);
          gl.shaderSource(s, source);
          gl.compileShader(s);
          if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) { gl.deleteShader(s); return null; }
          return s;
        }

        const vs = compileShader(gl.VERTEX_SHADER, vsSource);
        const fs = compileShader(gl.FRAGMENT_SHADER, fsSource);
        if (!vs || !fs) { glCanvas.style.opacity = '0'; return; }
        glProgram = gl.createProgram();
        gl.attachShader(glProgram, vs);
        gl.attachShader(glProgram, fs);
        gl.linkProgram(glProgram);
        gl.deleteShader(vs); gl.deleteShader(fs);
        if (!gl.getProgramParameter(glProgram, gl.LINK_STATUS)) {
          gl.deleteProgram(glProgram); glProgram = null; glCanvas.style.opacity = '0'; return;
        }
        glCanvas.style.opacity = '1';
        gl.useProgram(glProgram);

        const buf = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, buf);
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, -1, 1, 1, -1, 1, 1]), gl.STATIC_DRAW);

        const posLoc = gl.getAttribLocation(glProgram, 'a_pos');
        gl.enableVertexAttribArray(posLoc);
        gl.vertexAttribPointer(posLoc, 2, gl.FLOAT, false, 0, 0);

        uTime = gl.getUniformLocation(glProgram, 'u_time');
        uRes = gl.getUniformLocation(glProgram, 'u_res');
        uMouse = gl.getUniformLocation(glProgram, 'u_mouse');
        uDark = gl.getUniformLocation(glProgram, 'u_dark');
        uMode = gl.getUniformLocation(glProgram, 'u_mode');
      }
      initializeGL();
      glCanvas.addEventListener('webglcontextlost', event => { event.preventDefault(); contextLost = true; });
      glCanvas.addEventListener('webglcontextrestored', () => {
        contextLost = false; initializeGL(); resizeCanvases(); redrawBackground();
      });

      // --- Part B: 2D Architectural Crosshair Grid & Photon Data Beams ---
      const ctx = spCanvas.getContext('2d');
      const GRID_STEP = 56;
      const beams = [];

      function spawnBeam() {
        const w = window.innerWidth;
        const h = window.innerHeight;
        const horizontal = Math.random() > 0.5;
        if (horizontal) {
          const row = Math.floor(Math.random() * Math.max(1, Math.floor(h / GRID_STEP))) * GRID_STEP;
          beams.push({
            x: -120,
            y: row,
            vx: 2.2 + Math.random() * 2.2,
            vy: 0,
            len: 95 + Math.random() * 70,
            alpha: 0.55
          });
        } else {
          const col = Math.floor(Math.random() * Math.max(1, Math.floor(w / GRID_STEP))) * GRID_STEP;
          beams.push({
            x: col,
            y: -120,
            vx: 0,
            vy: 2.2 + Math.random() * 2.2,
            len: 95 + Math.random() * 70,
            alpha: 0.55
          });
        }
      }

      function resizeCanvases() {
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const w = window.innerWidth;
        const h = window.innerHeight;

        const glScale = isSoftwareGL ? 0.25 : 0.75;
        glCanvas.width = Math.max(1, Math.floor(w * dpr * glScale));
        glCanvas.height = Math.max(1, Math.floor(h * dpr * glScale));
        if (gl) gl.viewport(0, 0, glCanvas.width, glCanvas.height);
        lastGlDrawAt = 0;

        spCanvas.width = Math.floor(w * dpr);
        spCanvas.height = Math.floor(h * dpr);
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      }

      window.addEventListener('resize', () => { resizeCanvases(); redrawBackground(); });
      resizeCanvases();

      let smoothDark = document.documentElement.classList.contains('dark') ? 1 : 0;
      let smoothMode = 0;
      let smoothMX = 0.5;
      let smoothMY = 0.5;
      let gridX = pointerClientX, gridY = pointerClientY, sceneTime = 0;
      const startTime = performance.now();
      let lastTime = startTime, raf = 0, softTimer = 0;
      redrawBackground = (immediate = false) => {
        if (document.hidden) return;
        if (immediate && softTimer) {
          clearTimeout(softTimer);
          softTimer = 0;
        }
        if (raf || softTimer) return;
        if (isSoftwareGL && !motionPreference.matches && (!immediate || document.documentElement.dataset.submitting === '1')) {
          const delay = document.documentElement.dataset.submitting === '1' ? 140 : 110;
          softTimer = setTimeout(() => {
            softTimer = 0;
            if (!raf && !document.hidden) {
              if (document.documentElement.dataset.submitting === '1') redrawBackground(false);
              else raf = requestAnimationFrame(animateFrame);
            }
          }, delay);
          return;
        }
        raf = requestAnimationFrame(animateFrame);
      };
      document.addEventListener('visibilitychange', () => {
        if (document.hidden) { cancelAnimationFrame(raf); raf = 0; clearTimeout(softTimer); softTimer = 0; resetPointer(); }
        else { lastTime = performance.now(); redrawBackground(true); }
      });
      window.addEventListener('pagehide', () => { cancelAnimationFrame(raf); raf = 0; clearTimeout(softTimer); softTimer = 0; });

      function animateFrame(now) {
        raf = 0;
        const frameDt = Math.max(0, (now - lastTime) * 0.001);
        const dt = Math.min(0.05, frameDt); lastTime = now;
        if (!motionPreference.matches) sceneTime += dt;
        const elapsed = sceneTime;
        const blend = motionPreference.matches ? 1 : 1 - Math.pow(0.92, frameDt * 60);
        const isDark = document.documentElement.classList.contains('dark') ? 1 : 0;
        smoothDark += (isDark - smoothDark) * blend;
        smoothMode += (currentBgEngine - smoothMode) * blend;
        smoothMX += (pointerNormX - smoothMX) * blend;
        smoothMY += (1.0 - pointerNormY - smoothMY) * blend;
        const gridBlend = motionPreference.matches ? 1 : 1 - Math.exp(-frameDt / 0.035);
        gridX += (pointerClientX - gridX) * gridBlend;
        gridY += (pointerClientY - gridY) * gridBlend;

        if (motionPreference.matches || !hoverPreference.matches) {
          document.documentElement.style.setProperty('--bg-px', '0px');
          document.documentElement.style.setProperty('--bg-py', '0px');
        } else {
          document.documentElement.style.setProperty('--bg-px', `${((smoothMX - 0.5) * 18).toFixed(2)}px`);
          document.documentElement.style.setProperty('--bg-py', `${((0.5 - smoothMY) * 14).toFixed(2)}px`);
        }

        if (gl && glProgram && !contextLost) {
          const glChanged = (
            Math.abs(isDark - smoothDark) > 0.01
            || Math.abs(currentBgEngine - smoothMode) > 0.01
            || Math.abs(pointerNormX - smoothMX) > 0.005
            || Math.abs((1.0 - pointerNormY) - smoothMY) > 0.005
          );
          if (!isSoftwareGL || glChanged || !lastGlDrawAt || (now - lastGlDrawAt) >= 90) {
            lastGlDrawAt = now;
            gl.uniform1f(uTime, elapsed);
            gl.uniform2f(uRes, glCanvas.width, glCanvas.height);
            gl.uniform2f(uMouse, smoothMX, smoothMY);
            gl.uniform1f(uDark, smoothDark);
            gl.uniform1f(uMode, smoothMode);
            gl.drawArrays(gl.TRIANGLES, 0, 6);
          }
        }

        // Draw Architectural Crosshairs & Photon Beams
        const w = window.innerWidth;
        const h = window.innerHeight;
        ctx.clearRect(0, 0, w, h);

        if (currentBgEngine !== 2) {
          const baseAlpha = isDark ? 0.09 : 0.065;
          for (let x = GRID_STEP; x < w; x += GRID_STEP) {
            for (let y = GRID_STEP; y < h; y += GRID_STEP) {
              const dx = x - gridX;
              const dy = y - gridY;
              const dist = Math.hypot(dx, dy);
              const boost = Math.max(0, 1 - dist / 240);
              const a = baseAlpha + boost * 0.26;

              ctx.strokeStyle = isDark
                ? `rgba(148, 163, 184, ${a.toFixed(3)})`
                : `rgba(51, 65, 85, ${a.toFixed(3)})`;
              ctx.lineWidth = 1;
              const arm = 2.5 + boost * 2;
              ctx.beginPath();
              ctx.moveTo(x - arm, y);
              ctx.lineTo(x + arm, y);
              ctx.moveTo(x, y - arm);
              ctx.lineTo(x, y + arm);
              ctx.stroke();
            }
          }

          if (!motionPreference.matches && beams.length < 4 && Math.random() < 1 - Math.pow(0.97, dt * 60)) {
            spawnBeam();
          }

          for (let i = beams.length - 1; i >= 0; i--) {
            const b = beams[i];
            b.x += b.vx * dt * 60;
            b.y += b.vy * dt * 60;

            const tailX = b.x - (b.vx !== 0 ? b.len : 0);
            const tailY = b.y - (b.vy !== 0 ? b.len : 0);
            const grad = ctx.createLinearGradient(tailX, tailY, b.x, b.y);
            const beamRgb = isDark ? '56, 189, 248' : '37, 99, 235';
            grad.addColorStop(0, `rgba(${beamRgb}, 0)`);
            grad.addColorStop(1, `rgba(${beamRgb}, ${isDark ? 0.48 : 0.32})`);

            ctx.strokeStyle = grad;
            ctx.lineWidth = 1.4;
            ctx.beginPath();
            ctx.moveTo(tailX, tailY);
            ctx.lineTo(b.x, b.y);
            ctx.stroke();

            if (b.x - b.len > w + 150 || b.y - b.len > h + 150) {
              beams.splice(i, 1);
            }
          }
        }

        if (!motionPreference.matches) redrawBackground(false);
      }

      redrawBackground(true);
    })();

    // ====================================================
    // 5. Pure Dual-Theme System (一白 · 白昼 / 一黑 · 暗夜)
    // ====================================================
    let currentThemeMode = 'dark';

    function applyTheme(mode) {
      const normalized = mode === 'light' ? 'light' : 'dark';
      currentThemeMode = normalized;
      const isDark = normalized === 'dark';
      document.documentElement.classList.toggle('dark', isDark);

      const pill = document.getElementById('theme-pill');
      if (pill) {
        pill.style.transform = isDark ? 'translateX(100%)' : 'translateX(0%)';
      }

      const btnLight = document.getElementById('theme-btn-light');
      const btnDark = document.getElementById('theme-btn-dark');
      btnLight.setAttribute('aria-pressed', String(!isDark));
      btnDark.setAttribute('aria-pressed', String(isDark));
      if (btnLight && btnDark) {
        if (!isDark) {
          btnLight.className =
            'relative z-10 px-3 py-1.5 rounded-full flex items-center justify-center gap-1.5 text-[12px] font-semibold transition-colors duration-200 text-white cursor-pointer';
          btnDark.className =
            'relative z-10 px-3 py-1.5 rounded-full flex items-center justify-center gap-1.5 text-[12px] font-semibold transition-colors duration-200 text-slate-500 hover:text-slate-900 cursor-pointer';
        } else {
          btnLight.className =
            'relative z-10 px-3 py-1.5 rounded-full flex items-center justify-center gap-1.5 text-[12px] font-semibold transition-colors duration-200 text-zinc-400 hover:text-zinc-100 cursor-pointer';
          btnDark.className =
            'relative z-10 px-3 py-1.5 rounded-full flex items-center justify-center gap-1.5 text-[12px] font-semibold transition-colors duration-200 text-zinc-950 cursor-pointer';
        }
      }
      redrawBackground();
    }

    function setTheme(mode) {
      flareLaserBorder();
      try {
        localStorage.setItem('codepulse_theme', mode);
      } catch (e) {}
      applyTheme(mode);
    }

    (function initTheme() {
      let saved = 'dark';
      try {
        const stored = localStorage.getItem('codepulse_theme');
        if (stored === 'light' || stored === 'dark') {
          saved = stored;
        }
      } catch (e) {}
      applyTheme(saved);
    })();

    // ====================================================
    // 6. Dynamic Island Glossy Toast Capsule
    // ====================================================
    let toastTimer = null;

    function showToast(message, type = 'success', actionConfig = null) {
      const container = document.getElementById('toast-container');
      const iconEl = document.getElementById('toast-icon');
      const textEl = document.getElementById('toast-text');
      const actionBtn = document.getElementById('toast-action');
      container.dataset.kind = type === 'success' ? 'success' : 'error';

      if (type === 'success') {
        iconEl.innerHTML = `
          <span class="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-400 flex items-center justify-center">
            <svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2.6">
              <path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7" />
            </svg>
          </span>
        `;
      } else {
        iconEl.innerHTML = `
          <span class="w-5 h-5 rounded-full bg-rose-500/20 text-rose-400 flex items-center justify-center">
            <svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2.6">
              <path stroke-linecap="round" stroke-linejoin="round" d="M12 8v4m0 4h.01" />
            </svg>
          </span>
        `;
      }

      textEl.textContent = message;

      if (actionConfig && actionConfig.label && typeof actionConfig.onClick === 'function') {
        actionBtn.textContent = actionConfig.label;
        actionBtn.classList.remove('hidden');
        actionBtn.onclick = () => {
          actionConfig.onClick();
          hideToast();
        };
      } else {
        actionBtn.classList.add('hidden');
        actionBtn.onclick = null;
      }

      container.classList.remove('opacity-0', '-translate-y-5', 'scale-90');
      container.setAttribute('aria-hidden', 'false');
      container.inert = false;
      container.classList.add('opacity-100', 'translate-y-0', 'scale-100');

      const duration = actionConfig ? 10000 : type === 'success' ? 3000 : 6000;
      if (toastTimer) clearTimeout(toastTimer);
      toastTimer = setTimeout(hideToast, duration);
    }

    function hideToast() {
      const container = document.getElementById('toast-container');
      if (toastTimer) clearTimeout(toastTimer);
      container.setAttribute('aria-hidden', 'true');
      container.inert = true;
      container.classList.remove('opacity-100', 'translate-y-0', 'scale-100');
      container.classList.add('opacity-0', '-translate-y-5', 'scale-90');
    }

    function triggerShake(elementId) {
      const el = document.getElementById(elementId);
      if (!el) return;
      el.classList.remove('animate-shake');
      void el.offsetWidth;
      el.classList.add('animate-shake');
    }

    function clearInput(inputId) {
      const input = document.getElementById(inputId);
      if (input) {
        input.value = '';
        input.focus();
      }
    }

    function handleLoginAccountInput(val) {
      const trimmed = val.trim();
      const clearBtn = document.getElementById('login-user-clear');
      const badge = document.getElementById('login-verified-badge');
      const wrap = document.getElementById('login-user-wrap');

      if (clearBtn) clearBtn.classList.toggle('hidden', trimmed.length === 0);

      const matched = /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(trimmed) || /^[\u4e00-\u9fa5a-zA-Z0-9_]{2,20}$/.test(trimmed);
      if (matched) {
        badge.classList.remove('hidden');
        wrap.classList.add('slot-valid');
      } else {
        badge.classList.add('hidden');
        wrap.classList.remove('slot-valid');
      }
    }

    function validateRegUsername(val) {
      const trimmed = val.trim();
      const clearBtn = document.getElementById('reg-user-clear');
      const badge = document.getElementById('reg-user-valid-badge');
      const wrap = document.getElementById('reg-user-wrap');

      if (clearBtn) clearBtn.classList.toggle('hidden', trimmed.length === 0);

      const isValid = /^[\u4e00-\u9fa5a-zA-Z0-9_]{2,20}$/.test(trimmed);
      if (isValid) {
        badge.classList.remove('hidden');
        wrap.classList.add('slot-valid');
      } else {
        badge.classList.add('hidden');
        wrap.classList.remove('slot-valid');
      }
      return isValid;
    }

    let currentViewMode = 'login';

    function togglePasswordVisibility(inputId, btn) {
      const input = document.getElementById(inputId);
      const eyeOpen = btn.querySelector('.eye-open');
      const eyeClosed = btn.querySelector('.eye-closed');

      if (input.type === 'password') {
        input.type = 'text';
        eyeOpen.classList.add('hidden');
        eyeClosed.classList.remove('hidden');
      } else {
        input.type = 'password';
        eyeOpen.classList.remove('hidden');
        eyeClosed.classList.add('hidden');
      }
    }

    function updatePasswordStrength(val, barPrefix = 'strength-bar') {
      let score = 0;
      if (val.length >= 1) score = 1;
      if (val.length >= 6) score = 2;
      if (val.length >= 8 && /[A-Za-z]/.test(val) && /\d/.test(val)) score = 3;
      if (val.length >= 10 && /[A-Za-z]/.test(val) && /\d/.test(val) && /[^A-Za-z0-9]/.test(val)) score = 4;

      const palette = {
        0: 'bg-slate-200/90 dark:bg-white/[0.07]',
        1: 'bg-rose-500 shadow-[0_0_8px_rgba(244,63,94,0.45)]',
        2: 'bg-amber-500 shadow-[0_0_8px_rgba(245,158,11,0.45)]',
        3: 'bg-blue-500 shadow-[0_0_8px_rgba(59,130,246,0.5)]',
        4: 'bg-emerald-500 shadow-[0_0_8px_rgba(16,185,129,0.55)]'
      };

      for (let i = 1; i <= 4; i++) {
        const bar = document.getElementById(`${barPrefix}-${i}`);
        if (!bar) continue;
        bar.className = `h-[3px] rounded-full transition-all duration-300 ${
          i <= score ? palette[score] : palette[0]
        }`;
      }
    }

    // ====================================================
