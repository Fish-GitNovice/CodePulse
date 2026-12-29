/* ==========================================================================
   Spotlight 跨 7 分类条目级实时搜索（IME 组合输入保护 + 呼吸高亮脉冲）
   ========================================================================== */
const searchInput = $("#search");
const searchWrap = $("#searchWrap");

searchInput.addEventListener("compositionstart", () => { isComposingSearch = true; });
searchInput.addEventListener("compositionend", () => {
  isComposingSearch = false;
  applySearchFilter(searchInput.value, true);
});
searchInput.addEventListener("input", () => {
  const hasVal = !!searchInput.value.trim();
  $("#searchClear").classList.toggle("show", hasVal);
  searchWrap.classList.toggle("has-val", hasVal);
  if (!isComposingSearch) {
    applySearchFilter(searchInput.value, true);
  }
});
$("#searchClear").addEventListener("click", () => { searchInput.value = ""; applySearchFilter("", true); searchInput.focus(); });
$("#clearFilter").addEventListener("click", () => { searchInput.value = ""; applySearchFilter("", true); searchInput.focus(); });

function clearHighlights() {
  document.querySelectorAll("#stack mark.hl").forEach(m => {
    const parent = m.parentNode;
    if (!parent) return;
    parent.replaceChild(document.createTextNode(m.textContent), m);
    parent.normalize();
  });
}

function highlightIn(container, q) {
  if (!q) return;
  const targets = container.querySelectorAll(".row-title, .row-desc, .theme-name, .provider-url, .mcp-name, .mcp-brief, .dir-row .mono");
  const qLen = q.length;
  targets.forEach(el => {
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    const nodes = [];
    let n;
    while ((n = walker.nextNode())) {
      if (n.nodeValue && n.nodeValue.toLowerCase().includes(q)) nodes.push(n);
    }
    nodes.forEach(textNode => {
      const val = textNode.nodeValue;
      const lower = val.toLowerCase();
      const frag = document.createDocumentFragment();
      let pos = 0, idx;
      while ((idx = lower.indexOf(q, pos)) !== -1) {
        if (idx > pos) frag.appendChild(document.createTextNode(val.slice(pos, idx)));
        const mark = document.createElement("mark");
        mark.className = "hl";
        mark.textContent = val.slice(idx, idx + qLen);
        frag.appendChild(mark);
        pos = idx + qLen;
      }
      if (pos < val.length) frag.appendChild(document.createTextNode(val.slice(pos)));
      textNode.parentNode.replaceChild(frag, textNode);
    });
  });
}

function matchEl(el, q) {
  const hay = (el.textContent + " " + (el.dataset.kw || "")).toLowerCase();
  return hay.includes(q);
}

function applySearchFilter(raw, allowAutoSwitch = true) {
  const q = raw.trim().toLowerCase();
  $("#searchClear").classList.toggle("show", !!q);
  searchWrap.classList.toggle("has-val", !!q);
  clearHighlights();
  searchMatches.clear();

  const mcpToolbar = $("#mcpToolbar");
  const mcpSearchNote = $("#mcpSearchNote");
  const mcpGrid = $("#mcpGrid");
  const mcpFilterEmpty = $("#mcpFilterEmpty");
  const toolsAdvBody = $("#toolsAdvBody");

  if (!q) {
    $("#emptyPage").classList.remove("show");
    if (mcpToolbar) mcpToolbar.classList.remove("is-searching");
    if (mcpSearchNote) mcpSearchNote.classList.remove("show");
    if (toolsAdvBody) toolsAdvBody.style.display = toolsAdvancedExpanded ? "" : "none";
    document.querySelectorAll(".sec, .row, .sub-item, .tcard, .provider-row, .typo-preview").forEach(el => {
      el.style.display = "";
    });
    let visMcp = 0;
    document.querySelectorAll(".mcp-card").forEach(el => {
      const m = S.mcp[+el.dataset.mcpcard];
      const show = !!(m && mcpMatches(m));
      el.style.display = show ? "" : "none";
      if (show) visMcp++;
    });
    if (mcpGrid) mcpGrid.style.display = visMcp ? "" : "none";
    if (mcpFilterEmpty) mcpFilterEmpty.style.display = visMcp ? "none" : "";
    syncNav();
    showCategory(currentCat, true);
    return;
  }

  if (mcpToolbar) mcpToolbar.classList.add("is-searching");
  if (mcpSearchNote) mcpSearchNote.classList.add("show");
  if (mcpFilterEmpty) mcpFilterEmpty.style.display = "none";
  if (mcpGrid) mcpGrid.style.display = "";
  if (toolsAdvBody) toolsAdvBody.style.display = "";

  document.querySelectorAll(".page").forEach(page => {
    const catId = page.dataset.cat;
    const catIdx = CATEGORIES.findIndex(c => c.id === catId);
    let hits = 0;

    if (catId === "appearance") {
      const themeSec = page.querySelectorAll(".sec")[0];
      let tHits = 0;
      themeSec.querySelectorAll(".tcard").forEach(c => {
        const m = matchEl(c, q);
        c.style.display = m ? "" : "none";
        if (m) { tHits++; hits++; highlightIn(c, q); }
      });
      themeSec.style.display = tHits ? "" : "none";

      page.querySelectorAll(".sec").forEach((sec, idx) => {
        if (idx === 0) return;
        let sHits = 0;
        sec.querySelectorAll(".row, .typo-preview").forEach(r => {
          const m = matchEl(r, q);
          r.style.display = m ? "" : "none";
          if (m) { sHits++; hits++; highlightIn(r, q); }
        });
        sec.style.display = sHits ? "" : "none";
      });
    } else if (catId === "models") {
      page.querySelectorAll(".sec").forEach(sec => {
        let sHits = 0;
        sec.querySelectorAll(".provider-row, .row").forEach(r => {
          const m = matchEl(r, q);
          r.style.display = m ? "" : "none";
          if (m) { sHits++; hits++; highlightIn(r, q); }
        });
        sec.style.display = sHits ? "" : "none";
      });
    } else if (catId === "mcp") {
      const sec = page.querySelector(".sec");
      let mHits = 0;
      sec.querySelectorAll(".mcp-card").forEach(c => {
        const m = matchEl(c, q);
        c.style.display = m ? "" : "none";
        if (m) { mHits++; hits++; highlightIn(c, q); }
      });
      sec.style.display = mHits ? "" : "none";
    } else {
      page.querySelectorAll(".sec").forEach(sec => {
        let sHits = 0;
        sec.querySelectorAll(".row, .sub-item").forEach(r => {
          const m = matchEl(r, q);
          r.style.display = m ? "" : "none";
          if (m) { sHits++; hits++; highlightIn(r, q); }
        });
        sec.style.display = sHits ? "" : "none";
      });
    }

    if (hits > 0) searchMatches.set(catIdx, hits);
  });

  syncNav();
  if (searchMatches.size) {
    $("#emptyPage").classList.remove("show");
    if (allowAutoSwitch && !searchMatches.has(currentCat)) {
      const targetIdx = [...searchMatches.keys()][0];
      showCategory(targetIdx);
      requestAnimationFrame(() => pulseFirstSearchMatch(targetIdx));
    }
  } else {
    document.querySelectorAll(".page").forEach(p => p.classList.remove("on"));
    $("#emptyPage").classList.add("show");
  }
}

/* ==========================================================================
   主题 / 字体排版 / 拖拽 / 窗口边界钳制 / 分层 Escape 与快捷键录制
   ========================================================================== */
const mq = matchMedia("(prefers-color-scheme: dark)");
mq.addEventListener("change", () => {
  /* 嵌入式设置窗的深浅由宿主解析后随 externalStateSync 下发；Chromium 自己的
     prefers-color-scheme 可能与 Qt 判定不一致，不能自行换档，否则又会和主窗分叉。 */
  if (IS_EMBEDDED) return;
  lastResolvedTheme = null;
  if (S.theme === "system") applyTheme();
});

function resolveThemeValue(themeMode, resolvedOverride) {
  if (themeMode === "light" || themeMode === "dark") return themeMode;
  if (resolvedOverride === "light" || resolvedOverride === "dark") return resolvedOverride;
  return mq.matches ? "dark" : "light";
}

function applyTheme(resolvedOverride) {
  if (resolvedOverride === "light" || resolvedOverride === "dark") {
    lastResolvedTheme = resolvedOverride;
  }
  const t = resolveThemeValue(S.theme, S.theme === "system" ? lastResolvedTheme : null);
  document.documentElement.dataset.theme = t;
}

let activeThemeTransition = null;
function applyThemeWithReveal(nextTheme, origin, afterApply, opts = {}) {
  const syncHost = Boolean(opts && opts.syncHost);
  const resolvedOverride = opts && opts.resolvedTheme ? opts.resolvedTheme : null;
  let hostNotified = false;
  const notifyHost = () => {
    if (!syncHost || hostNotified) return;
    hostNotified = true;
    if (cpBridge && typeof cpBridge.notifyThemeRevealReady === "function") {
      try { cpBridge.notifyThemeRevealReady(); } catch (_) {}
    }
  };
  const prevResolved = document.documentElement.dataset.theme;
  const nextResolved = resolveThemeValue(nextTheme, resolvedOverride);
  S.theme = nextTheme;
  const commitDom = () => {
    applyTheme(resolvedOverride);
    if (typeof afterApply === "function") afterApply();
  };
  if (
    prevResolved === nextResolved ||
    typeof document.startViewTransition !== "function"
  ) {
    commitDom();
    notifyHost();
    return;
  }
  if (activeThemeTransition) {
    try { activeThemeTransition.skipTransition(); } catch (_) {}
    activeThemeTransition = null;
  }
  document.documentElement.classList.remove("cp-theme-transitioning");
  const x = Number.isFinite(origin?.x) ? origin.x : innerWidth;
  const y = Number.isFinite(origin?.y) ? origin.y : 0;
  const fallbackRadius = Math.hypot(
    Math.max(Math.abs(x), Math.abs(innerWidth - x)),
    Math.max(Math.abs(y), Math.abs(innerHeight - y))
  ) + 4;
  const endRadius = (Number.isFinite(origin?.endRadius) && origin.endRadius > 0)
    ? origin.endRadius
    : fallbackRadius;
  const duration = (Number.isFinite(origin?.duration) && origin.duration > 0)
    ? origin.duration
    : 560;
  const revealMeta = { x, y, endRadius, duration, nextTheme, syncHost, oldCutout: IS_EMBEDDED };
  /* 嵌入式设置窗：由宿主 Qt 的 _DialogThemeReveal 透明浮层与主窗 ThemeReveal 共享同一
     QVariantAnimation 和实时半径同步从主窗右上角向外圆形扩散（避免 WebEngine 里 Chromium
     startViewTransition 截帧阻塞 0.2~1.7s 与双进程时钟错位）。
     这里抑制页内 CSS 过渡后立刻提交新主题 DOM，等 2 帧 rAF 确认 Chromium 已把新主题绘制到
     WebEngine 表面后再回调 notifyHost()，由宿主单时钟驱动双窗像素级同步扩散。 */
  if (IS_EMBEDDED) {
    const docEl = document.documentElement;
    docEl.classList.add("cp-theme-transitioning");
    commitDom();
    void docEl.offsetHeight;
    window.__CP_LAST_THEME_REVEAL__ = revealMeta;
    let done = false;
    const finishEmbedded = () => {
      if (done) return;
      done = true;
      docEl.classList.remove("cp-theme-transitioning");
      notifyHost();
    };
    if (!syncHost) {
      finishEmbedded();
      return;
    }
    const fallbackTimer = setTimeout(finishEmbedded, 180);
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        clearTimeout(fallbackTimer);
        finishEmbedded();
      });
    });
    return;
  }
  const pseudo = "::view-transition-new(root)";
  const easing = "cubic-bezier(0.333333, 0.666667, 0.666667, 1)";
  const docEl = document.documentElement;
  docEl.classList.add("cp-theme-transitioning");
  const clearTransitioning = () => {
    if (activeThemeTransition === vt || activeThemeTransition === null) {
      docEl.classList.remove("cp-theme-transitioning");
    }
  };
  let vt = null;
  try {
    vt = document.startViewTransition(() => {
      commitDom();
      window.__CP_LAST_THEME_REVEAL__ = revealMeta;
    });
  } catch (_) {
    commitDom();
    docEl.classList.remove("cp-theme-transitioning");
    window.__CP_LAST_THEME_REVEAL__ = revealMeta;
    notifyHost();
    return;
  }
  activeThemeTransition = vt;
  vt.ready.then(() => {
    const anims = [];
    const newAnim = docEl.animate(
      {
        clipPath: [
          `circle(${endRadius * 0.10}px at ${x}px ${y}px)`,
          `circle(${endRadius}px at ${x}px ${y}px)`,
        ],
      },
      {
        duration,
        easing,
        fill: "both",
        pseudoElement: pseudo,
      }
    );
    anims.push(newAnim);
    if (!syncHost) {
      return;
    }
    // 先把 Web Animation 暂停在 0ms，等 Chromium 完成视图过渡快照上传与首帧提交（anim.ready），
    // 再在同一帧显式写入 startTime 并通知宿主启动主窗动画，消除 2~3 帧（35~50ms）的起跑相位差。
    for (const a of anims) {
      try {
        a.pause();
        a.currentTime = 0;
      } catch (_) {}
    }
    Promise.all(anims.map(a => a.ready.catch(() => {}))).then(() => {
      if (activeThemeTransition !== vt) {
        notifyHost();
        return;
      }
      requestAnimationFrame(() => {
        if (activeThemeTransition !== vt) {
          notifyHost();
          return;
        }
        const tNow = document.timeline && Number.isFinite(document.timeline.currentTime)
          ? document.timeline.currentTime
          : null;
        for (const a of anims) {
          try {
            if (tNow !== null) a.startTime = tNow;
            else a.play();
          } catch (_) {}
        }
        notifyHost();
      });
    });
  }).catch(() => {
    clearTransitioning();
    notifyHost();
  });
  vt.finished.finally(() => {
    notifyHost();
    if (activeThemeTransition === vt) activeThemeTransition = null;
    docEl.classList.remove("cp-theme-transitioning");
  });
}
function applyFont() {
  const map = {
    "Noto Sans SC": "'Inter', 'Noto Optical', 'Noto Sans SC'",
    "Microsoft YaHei UI": "'Inter', 'YaHei Optical', 'Microsoft YaHei UI'",
    "Resource Han Rounded CN": "'Rounded Optical', 'Inter'",
    "PingFang SC": "'Inter', 'PingFang SC'",
    "PingFang SC Medium": "'Inter', 'PingFang SC Medium', 'PingFang SC'",
    "Segoe UI": "'Inter', 'Segoe UI', 'Noto Optical', 'Noto Sans SC'",
  };
  const rounded = S.font === "Resource Han Rounded CN";
  const f = map[S.font] || "'Inter', 'Noto Optical', 'Noto Sans SC'";
  document.documentElement.style.setProperty("--preview-font", `${f}, 'YaHei Optical', sans-serif`);
  document.documentElement.style.setProperty("--preview-weight", rounded ? "500" : "400");
}
function applyTypographyVars() {
  document.documentElement.style.setProperty("--preview-font-size", `${S.fontSize}px`);
  document.documentElement.style.setProperty("--preview-code-size", `${S.codeSize}px`);
}

$("#navlist").addEventListener("click", e => {
  const item = e.target.closest(".nav-item");
  if (!item) return;
  const idx = +item.dataset.i;
  showCategory(idx);
  if (searchInput.value.trim() && searchMatches.has(idx)) {
    requestAnimationFrame(() => pulseFirstSearchMatch(idx));
  }
});

const panelEl = $("#panel");

let closingHoverArmed = false;
function armClearClosingHover() {
  if (closingHoverArmed) return;
  closingHoverArmed = true;
  const clear = () => {
    closingHoverArmed = false;
    document.documentElement.classList.remove("cp-closing");
  };
  document.addEventListener("pointermove", clear, { once: true, passive: true });
  document.addEventListener("mousemove", clear, { once: true, passive: true });
}
let closePending = false;
function closePanel() {
  if (recordingShortcutId) { recordingShortcutId = null; renderCategory("shortcuts"); }
  closeComboPopup();
  if (
    document.activeElement &&
    document.activeElement !== document.body &&
    typeof document.activeElement.blur === "function"
  ) {
    document.activeElement.blur();
  }
  if (IS_EMBEDDED) {
    if (closePending) return;
    closePending = true;
    const docEl = document.documentElement;
    // 先立即清除 #btnClose 的红色 :hover（无过渡）并等 Chromium 提交干净帧进 GPU 缓冲后再隐藏窗口，
    // 防止隐藏时冻结的红底叉号纹理在下次打开设置的前两帧闪现。
    docEl.classList.add("cp-closing");
    void docEl.offsetHeight;
    let sent = false;
    const sendClose = () => {
      if (sent) return;
      sent = true;
      closePending = false;
      bridgeCall("closeWindow");
      setTimeout(armClearClosingHover, 100);
    };
    const fallbackTimer = setTimeout(sendClose, 48);
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        clearTimeout(fallbackTimer);
        sendClose();
      });
    });
    return;
  }
  panelEl.style.display = "none";
  $("#backdrop").style.display = "none";
  $("#reopen").classList.add("show");
}
function openPanel() {
  if (IS_EMBEDDED) return;
  panelEl.style.display = "";
  $("#backdrop").style.display = "";
  $("#reopen").classList.remove("show");
}
$("#btnClose").addEventListener("click", closePanel);
$("#reopen").addEventListener("click", openPanel);

document.addEventListener("contextmenu", e => {
  if (!IS_EMBEDDED) return;
  const active = document.activeElement;
  let selected = "";
  if (active && (active.tagName === "INPUT" || active.tagName === "TEXTAREA") && active.contains(e.target)) {
    const s = active.selectionStart ?? 0;
    const end = active.selectionEnd ?? 0;
    if (end > s) selected = active.value.slice(s, end);
  } else {
    selected = window.getSelection?.()?.toString() || "";
  }
  if (selected) {
    e.preventDefault();
    bridgeCall("showCopyMenu", selected);
  }
});

document.addEventListener("keydown", e => {
  /* -1. 统一顶层模态弹窗焦点环锁定（优先 pickerLayer，其次 dlgLayer）与单行回车提交 */
  const pickerLayer = $("#pickerLayer");
  const dlgLayer = $("#dlgLayer");
  if (pickerLayer?.classList.contains("show")) {
    trapFocus(pickerLayer, e);
  } else if (dlgLayer.classList.contains("show")) {
    trapFocus(dlgLayer, e);
    if (e.key === "Enter" && !popupEl && document.activeElement?.tagName === "INPUT" && dlgLayer.contains(document.activeElement)) {
      const submitBtn = dlgLayer.querySelector('[data-submit="1"]');
      if (submitBtn && !submitBtn.disabled) { e.preventDefault(); submitBtn.click(); return; }
    }
  }

  /* 0. 键盘方向键切换导航分类 + 回车/空格激活可聚焦项 */
  if (!recordingShortcutId && !popupEl && !dlgLayer.classList.contains("show") && !pickerLayer?.classList.contains("show")) {
    const navEl = document.activeElement?.closest(".nav-item");
    if (navEl && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
      e.preventDefault();
      const nextIdx = (+navEl.dataset.i + (e.key === "ArrowDown" ? 1 : -1) + CATEGORIES.length) % CATEGORIES.length;
      showCategory(nextIdx);
      const nextEl = document.querySelector(`.nav-item[data-i="${nextIdx}"]`);
      if (nextEl) nextEl.focus();
      if (searchInput.value.trim() && searchMatches.has(nextIdx)) {
        requestAnimationFrame(() => pulseFirstSearchMatch(nextIdx));
      }
      return;
    }
    if (e.key === "Enter" || e.key === " ") {
      if (navEl) {
        e.preventDefault();
        const idx = +navEl.dataset.i;
        showCategory(idx);
        if (searchInput.value.trim() && searchMatches.has(idx)) {
          requestAnimationFrame(() => pulseFirstSearchMatch(idx));
        }
        return;
      }
      const cardEl = document.activeElement?.closest(".mcp-card");
      if (cardEl) { e.preventDefault(); openMcpDrawer(+cardEl.dataset.mcpcard); return; }
    }
  }

  /* 1. 下拉框键盘导航 */
  if (popupEl) {
    const opts = [...popupEl.querySelectorAll(".opt")];
    if (e.key === "Escape") { e.preventDefault(); closeComboPopup(); return; }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      popupFocusIdx = (popupFocusIdx + (e.key === "ArrowDown" ? 1 : -1) + opts.length) % opts.length;
      opts.forEach((o, i) => o.classList.toggle("focus", i === popupFocusIdx));
      opts[popupFocusIdx]?.scrollIntoView({ block: "nearest" });
      return;
    }
    if (e.key === "Enter" && popupFocusIdx >= 0) {
      e.preventDefault();
      const btnEl = document.getElementById(popupFor);
      const reg = comboRegistry.get(popupFor);
      if (btnEl && reg) selectComboOption(btnEl, reg, opts[popupFocusIdx].dataset.v);
      return;
    }
  }

  /* 2. 快捷键实时录制（过滤 Tab / Enter / Space 等会破坏导航的按键） */
  if (recordingShortcutId) {
    e.preventDefault();
    e.stopPropagation();
    if (e.key === "Escape") { recordingShortcutId = null; renderCategory("shortcuts"); return; }
    if (["Control", "Alt", "Shift", "Meta"].includes(e.key)) return;
    if (["Tab", "Enter", " ", "Backspace", "Delete"].includes(e.key)) {
      showToast("该按键保留用于界面导航，请选择其他组合键", "warn");
      return;
    }
    const isFnKey = /^F([1-9]|1[0-2])$/.test(e.key);
    const hasMod = e.ctrlKey || e.altKey || e.shiftKey || e.metaKey;
    if (!hasMod && !isFnKey) {
      showToast("请使用组合键（如 Ctrl+K）或功能键 F1–F12", "warn");
      return;
    }
    const sig = eventToSig(e);
    const parts = sig.split("+");
    const dup = S.shortcuts.find(x => x.id !== recordingShortcutId && x.keys.join("+") === sig);
    const disp = formatSigDisplay(sig);
    if (dup) { showToast(`组合键 ${disp} 与「${dup.label}」冲突`, "warn"); return; }
    const target = S.shortcuts.find(x => x.id === recordingShortcutId);
    if (target) target.keys = parts;
    recordingShortcutId = null;
    renderCategory("shortcuts"); markSaved("shortcuts");
    showToast(`已更新快捷键：${target.label} (${disp})`, "ok");
    return;
  }

  /* 3. 分层 Escape 优先级 */
  if (e.key === "Escape") {
    if ($("#pickerLayer")?.classList.contains("show")) closePickerModal();
    else if (closePePopups()) return;
    else if ($("#dlgLayer").classList.contains("show")) closeModal();
    else if (activeDrawerIdx !== null) closeMcpDrawer();
    else if (document.activeElement === searchInput && searchInput.value) { searchInput.value = ""; applySearchFilter("", true); }
    else closePanel();
    return;
  }

  /* 4. 快速聚焦全局搜索（严格走用户绑定的 searchPrefs 或非输入态下的单键 /，不占用 Ctrl+K） */
  const sig = eventToSig(e);
  const inEditable = ["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName || "");
  if (sig === getShortcutSig("openPrefs")) { e.preventDefault(); if (IS_EMBEDDED) closePanel(); else openPanel(); return; }
  if (
    sig === getShortcutSig("searchPrefs") ||
    (!inEditable && !e.ctrlKey && !e.metaKey && !e.altKey && e.key === "/")
  ) {
    if (!dlgLayer.classList.contains("show") && !pickerLayer?.classList.contains("show")) {
      e.preventDefault();
      openPanel();
      searchInput.focus();
      searchInput.select();
    }
  }
});

/* 初始化 */
initQtBridge();
applyTheme();
applyFont();
applyTypographyVars();
render();
