/* ==========================================================================
   MCP 右侧 360px 滑出式检查器抽屉（含可用工具明细与子工具独立开关）
   ========================================================================== */
function toggleMcpItem(idx, refreshDrawer = false) {
  const m = S.mcp[idx];
  if (!m) return;
  const serverKey = mcpServerKey(m);
  const seq = (mcpToggleSeq.get(serverKey) || 0) + 1;
  mcpToggleSeq.set(serverKey, seq);
  mcpToggleInFlight.add(serverKey);
  const prevTimer = mcpToggleFilterTimers.get(serverKey);
  if (prevTimer) {
    clearTimeout(prevTimer);
    mcpToggleFilterTimers.delete(serverKey);
  }
  const nextEnabled = !m.enabled;
  m.enabled = nextEnabled;
  m.probe = null;
  syncMcpCardUi(idx);
  if (refreshDrawer && activeDrawerIdx === idx) syncMcpDrawerToggleUi(idx);
  const scheduleFilterSync = () => {
    if (S.mcpStatusFilter === "all") return;
    const t = setTimeout(() => {
      mcpToggleFilterTimers.delete(serverKey);
      syncMcpFilterVisibility();
    }, 180);
    mcpToggleFilterTimers.set(serverKey, t);
  };
  if (IS_EMBEDDED) {
    const reqName = m.name;
    const reqOrigin = m.origin;
    bridgeInvokeJson("toggleMcp", [reqName, reqOrigin, nextEnabled], res => {
      if (mcpToggleSeq.get(serverKey) !== seq) return;
      mcpToggleInFlight.delete(serverKey);
      if (res && res.ok) {
        if (Array.isArray(res.mcp)) {
          const sameShape =
            res.mcp.length === S.mcp.length &&
            res.mcp.every((item, i) => mcpServerKey(item) === mcpServerKey(S.mcp[i]));
          if (sameShape) {
            for (let i = 0; i < S.mcp.length; i++) {
              const k = mcpServerKey(S.mcp[i]);
              if (mcpToggleInFlight.has(k)) continue;
              const nextItem = res.mcp[i];
              if (k === serverKey && !("probe" in nextItem)) delete S.mcp[i].probe;
              Object.assign(S.mcp[i], nextItem);
            }
            const curIdx = S.mcp.findIndex(x => mcpServerKey(x) === serverKey);
            if (curIdx >= 0) {
              syncMcpCardUi(curIdx);
              if (activeDrawerIdx === curIdx) syncMcpDrawerToggleUi(curIdx);
            }
            scheduleFilterSync();
          } else {
            const pendingStates = new Map();
            for (const item of S.mcp) {
              const k = mcpServerKey(item);
              if (mcpToggleInFlight.has(k)) pendingStates.set(k, item.enabled);
            }
            const openKey = activeDrawerIdx !== null && S.mcp[activeDrawerIdx]
              ? mcpServerKey(S.mcp[activeDrawerIdx])
              : null;
            S.mcp = res.mcp.map(item => {
              const k = mcpServerKey(item);
              return pendingStates.has(k) ? { ...item, enabled: pendingStates.get(k), probe: null } : item;
            });
            renderCategory("mcp");
            if (openKey !== null) {
              const ni = S.mcp.findIndex(x => mcpServerKey(x) === openKey);
              if (ni >= 0) openMcpDrawer(ni, true);
              else closeMcpDrawer();
            }
          }
        } else {
          scheduleFilterSync();
        }
      } else {
        const curIdx = S.mcp.findIndex(x => mcpServerKey(x) === serverKey);
        if (curIdx >= 0) {
          S.mcp[curIdx].enabled = !nextEnabled;
          syncMcpCardUi(curIdx);
          if (activeDrawerIdx === curIdx) syncMcpDrawerToggleUi(curIdx);
        }
        syncMcpFilterVisibility();
        showToast(res?.error || "切换 MCP 状态失败", "fail");
      }
    });
  } else {
    mcpToggleInFlight.delete(serverKey);
    scheduleFilterSync();
    markSaved("mcp");
  }
}

function openMcpDrawer(idx) {
  const m = S.mcp[idx];
  if (!m) return;
  if (recordingShortcutId) { recordingShortcutId = null; renderCategory("shortcuts"); }
  activeDrawerIdx = idx;
  const tools = ensureMcpTools(m);
  const enabledToolsCount = tools.filter(t => t.enabled !== false).length;
  const isBundled = m.origin === "bundled";
  const originDesc = isBundled ? "应用自带 · 只读" : (m.origin === "project" ? "项目级 · 仅当前工作区生效" : "用户级 · 全局生效");
  const epLabel = m.type === "http" ? "远程地址" : "启动命令";
  const kvLabel = m.type === "http" ? "请求头" : "环境变量";
  const secretPresent = hasSecretQuery(m.cmd);
  const shownCmd = secretPresent ? maskSecretUrl(m.cmd) : m.cmd;
  const kvMaskedText = m.kvMasked || (m.kv ? maskSecretKv(m.kv, m.type) : "");
  const kvHasSecret = Boolean(m.hasSecretKv || (m.kv && kvMaskedText !== m.kv));
  const shownKv = kvMaskedText;
  const statusBadge = mcpStatePillHtml(m);
  const probeSummaryHtml = m.testing
    ? "正在测试服务连通性…"
    : (m.probe
      ? (m.probe.ok
        ? `<span style="color:var(--ok-text)">连接正常</span> · 响应延迟 <span class="mono">${m.probe.ms}ms</span>${tools.length ? ` · 已启用 <span class="mono">${enabledToolsCount}/${tools.length}</span> 个工具` : ""}`
        : `<span style="color:var(--danger)">连接失败</span> · ${esc(m.probe.msg || "请检查启动命令或网络")}`)
      : (m.enabled ? "点击「测试连接」检查服务连通性并拉取真实工具列表" : "请先启用后再测试连接"));

  const toolsListHtml = tools.length
    ? `<div class="dr-tool-list">${tools.map((t, ti) => {
        const tOn = t.enabled !== false;
        return `<div class="dr-tool-item">
          <div class="dr-tool-copy">
            <div class="dr-tool-name" style="${tOn ? "" : "opacity:0.5;text-decoration:line-through"}">${esc(t.name)}</div>
            <div class="dr-tool-desc" title="${esc(t.desc || "")}">${esc(t.desc || "MCP 子工具")}</div>
          </div>
          ${sw(`drToolSw_${idx}_${ti}`, tOn, " sm")}
        </div>`;
      }).join("")}</div>`
    : `<div style="padding:10px 12px;border-radius:8px;background:var(--well-bg);border:1px solid var(--card-border);font-size:13px;color:var(--faint);line-height:1.5">
        ${m.probe && m.probe.ok ? "该服务已连接，未暴露可用工具。" : "尚未缓存工具列表，点击下方「测试连接」以获取服务端真实工具清单。"}
      </div>`;

  $("#mcpDrawer").innerHTML = `
    <div class="dr-head">
      <div style="display:flex;align-items:center;gap:8px;min-width:0">
        <span class="dot-s ${!m.enabled ? "off" : (m.testing ? "amber" : (m.probe && !m.probe.ok ? "fail" : ""))}" id="drMcpDot"></span>
        <span style="font-size:15px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(m.name)}</span>
        <span class="pill proto">${m.type.toUpperCase()}</span>
      </div>
      <button class="tb-btn" id="drClose" aria-label="关闭检查器">×</button>
    </div>
    <div class="dr-body">
      <div style="display:flex;align-items:center;justify-content:space-between;padding:10px 12px;border-radius:9px;background:var(--card-bg);border:1px solid var(--card-border)">
        <div style="display:flex;align-items:center;gap:8px">
          <span style="font-size:13.5px;color:var(--muted)">当前状态</span>
          <span id="drMcpState">${statusBadge}</span>
        </div>
        ${sw("drMcpSw_" + idx, m.enabled)}
      </div>

      <div class="meta-block">
        <div class="meta-label"><span>来源说明</span></div>
        <div style="font-size:13.5px;color:var(--muted)">${originDesc}</div>
      </div>

      <div class="meta-block">
        <div class="meta-label">
          <span>${epLabel}</span>
          <span style="display:inline-flex;gap:4px">
            ${secretPresent ? `<span class="pill">已遮盖</span>` : ""}
            <button class="qbtn w-copy" id="drCopyCmd">复制</button>
          </span>
        </div>
        <div class="meta-code">${esc(shownCmd)}</div>
      </div>

      ${m.kv ? `<div class="meta-block">
        <div class="meta-label">
          <span>${kvLabel}</span>
          ${kvHasSecret ? `<span class="pill">值已遮盖</span>` : ""}
        </div>
        <div class="meta-code">${esc(shownKv)}</div>
      </div>` : ""}

      <div class="meta-block">
        <div class="meta-label">
          <span>可用工具明细</span>
          <span class="mono">${tools.length ? `${enabledToolsCount} / ${tools.length} 启用` : "未缓存"}</span>
        </div>
        ${toolsListHtml}
      </div>

      <div class="meta-block">
        <div class="meta-label">
          <span>SHA-256 信任指纹 · ${m.trusted ? "已验证" : "未验证"}</span>
          ${m.fp ? `<button class="qbtn w-copy" id="drCopyFp">复制</button>` : ""}
        </div>
        <div class="meta-code">${esc(m.fp || "尚未生成本地信任指纹")}</div>
      </div>

      <div class="meta-block">
        <div class="meta-label"><span>连通性探测</span></div>
        <div id="drProbeSummary" style="padding:10px 12px;border-radius:8px;background:var(--well-bg);border:1px solid var(--card-border);font-size:13px;color:var(--muted);line-height:1.5">
          ${probeSummaryHtml}
        </div>
      </div>
    </div>
    <div class="dr-foot">
      <div style="display:flex;gap:6px">
        ${isBundled ? "" : `<button class="abtn xs danger w-remove" id="drRemoveBtn">移除</button>`}
        ${isBundled ? "" : `<button class="abtn xs" id="drEditBtn">编辑配置</button>`}
      </div>
      <div style="display:flex;gap:6px">
        ${(m.origin === "project" && !m.trusted && m.enabled) ? `<button class="abtn xs" id="drTrustBtn">信任</button>` : ""}
        <button class="abtn xs w-toggle" id="drToggleBtn">${m.enabled ? "停用" : "启用"}</button>
        <button class="abtn xs primary w-probe" id="drProbeBtn" ${(!m.enabled || m.testing || (m.origin === "project" && !m.trusted)) ? "disabled" : ""}>${m.testing ? "测试中…" : "测试连接"}</button>
      </div>
    </div>`;

  $("#drawerMask").classList.add("show");
  $("#mcpDrawer").classList.add("show");

  const toggleFn = () => toggleMcpItem(idx, true);
  $("#drClose").onclick = closeMcpDrawer;
  $("#drMcpSw_" + idx).onclick = toggleFn;
  $("#drToggleBtn").onclick = toggleFn;
  tools.forEach((t, ti) => {
    const tSw = document.getElementById(`drToolSw_${idx}_${ti}`);
    if (tSw) {
      tSw.onclick = () => {
        const nextOn = !(t.enabled !== false);
        t.enabled = nextOn;
        m.enabledToolCount = tools.filter(x => x.enabled !== false).length;
        if (IS_EMBEDDED) {
          openMcpDrawer(idx, true);
          bridgeInvokeJson("toggleMcpTool", [m.name, m.origin, t.name, nextOn], res => {
            if (res && res.ok) {
              if (Array.isArray(res.mcp)) {
                const curName = m.name;
                S.mcp = res.mcp;
                const ni = S.mcp.findIndex(x => x.name === curName);
                if (activeDrawerIdx !== null && ni >= 0) openMcpDrawer(ni, true);
              }
            } else {
              t.enabled = !nextOn;
              m.enabledToolCount = tools.filter(x => x.enabled !== false).length;
              if (activeDrawerIdx === idx) openMcpDrawer(idx, true);
              showToast(res?.error || "保存 MCP 工具开关失败", "fail");
            }
          });
          return;
        }
        markSaved("mcp");
        openMcpDrawer(idx, true);
      };
    }
  });
  $("#drCopyCmd").onclick = e => {
    copyText(shownCmd); e.target.textContent = "✓ 已复制";
    setTimeout(() => { if (e.target.isConnected) e.target.textContent = "复制"; }, 1500);
  };
  $("#drCopyFp")?.addEventListener("click", e => {
    copyText(m.fp); e.target.textContent = "✓ 已复制";
    setTimeout(() => { if (e.target.isConnected) e.target.textContent = "复制"; }, 1500);
  });
  $("#drTrustBtn")?.addEventListener("click", () => {
    if (!IS_EMBEDDED) {
      m.trusted = true; renderCategory("mcp"); openMcpDrawer(idx, true);
      showToast(`已信任项目级 MCP 服务：${m.name}`, "ok");
      return;
    }
    bridgeInvokeJson("trustMcp", [m.name], res => {
      if (res && res.ok) {
        if (Array.isArray(res.mcp)) S.mcp = res.mcp;
        renderCategory("mcp");
        const ni = S.mcp.findIndex(x => x.name === m.name);
        if (ni >= 0) openMcpDrawer(ni, true);
        showToast(`已信任项目级 MCP 服务：${m.name}`, "ok");
      } else {
        showToast(res?.error || "信任 MCP 服务失败", "fail");
      }
    });
  });
  $("#drProbeBtn").onclick = e => {
    const b = e.currentTarget;
    m.testing = true;
    b.textContent = "测试中…"; b.disabled = true;
    syncMcpCardUi(idx);
    if (IS_EMBEDDED) {
      pendingMcpProbes.set(m.name, (ok, ms, _toolCount, msg) => {
        showToast(ok ? `连接成功 · ${m.name} (${ms}ms)` : `连接失败 · ${m.name}${msg ? "：" + msg : ""}`, ok ? "ok" : "fail");
      });
      bridgeCall("probeMcp", m.name);
      return;
    }
    setTimeout(() => {
      m.testing = false;
      m.probe = { ok: true, ms: 34 + Math.floor(Math.random() * 48) };
      syncMcpCardUi(idx);
      if (activeDrawerIdx === idx) openMcpDrawer(idx, true);
      showToast(`连接成功 · ${m.name} (${m.probe.ms}ms)`, "ok");
    }, 360);
  };
  $("#drEditBtn")?.addEventListener("click", () => openMcpModal(m));
  $("#drRemoveBtn")?.addEventListener("click", e => {
    const b = e.currentTarget;
    if (b.dataset.armed) {
      if (IS_EMBEDDED) {
        bridgeInvokeJson("removeMcp", [m.name, m.origin], res => {
          if (res && res.ok) {
            if (Array.isArray(res.mcp)) S.mcp = res.mcp;
            closeMcpDrawer(); renderCategory("mcp");
            showToast(`已移除 MCP 服务：${m.name}`, "ok");
          } else {
            showToast(res?.error || "移除 MCP 服务失败", "fail");
          }
        });
        return;
      }
      S.mcp.splice(idx, 1);
      closeMcpDrawer(); renderCategory("mcp"); markSaved("mcp");
      showToast(`已移除 MCP 服务：${m.name}`, "ok");
    } else {
      b.dataset.armed = "1"; b.textContent = "确认移除";
      setTimeout(() => { if (b.isConnected) { delete b.dataset.armed; b.textContent = "移除"; } }, 5000);
    }
  });
}

function closeMcpDrawer() {
  activeDrawerIdx = null;
  $("#drawerMask").classList.remove("show");
  $("#mcpDrawer").classList.remove("show");
}
$("#drawerMask").addEventListener("click", closeMcpDrawer);

/* ==========================================================================
   增量局部渲染与全量渲染（保留各页滚动位置 + 保留 Spotlight 搜索状态）
   ========================================================================== */
function renderCategory(catId) {
  const pageEl = document.querySelector(`.page[data-cat="${catId}"]`);
  const builder = CATEGORY_BUILDERS[catId];
  if (!pageEl || !builder) {
    render();
    return;
  }
  const prevScroll = pageEl.scrollTop;
  pageEl.innerHTML = builder();
  pageEl.scrollTop = prevScroll;
  syncNav();
  syncShortcutBadges();
  if (searchInput.value.trim()) {
    applySearchFilter(searchInput.value, false);
  }
}

function render() {
  const scrollMap = {};
  document.querySelectorAll(".page").forEach(p => { scrollMap[p.dataset.cat] = p.scrollTop; });
  comboRegistry.clear();

  $("#stack").innerHTML =
    buildGeneral() + buildAppearance() + buildShortcuts() +
    buildMemory() + buildModels() + buildTools() + buildMcp() +
    buildPermissions() + buildSystem() + buildAccount();

  syncNav();
  syncShortcutBadges();
  showCategory(currentCat, true);

  document.querySelectorAll(".page").forEach(p => {
    if (scrollMap[p.dataset.cat]) p.scrollTop = scrollMap[p.dataset.cat];
  });

  if (searchInput.value.trim()) {
    applySearchFilter(searchInput.value, false);
  }
}

function syncNav() {
  const mcpEn = S.mcp.filter(m => m.enabled).length;
  const provEn = S.providers.filter(p => p.enabled !== false).length;
  const toolsEn = Array.isArray(S.enabledTools) ? S.enabledTools.length : 0;
  const searching = !!searchInput.value.trim();
  $("#navlist").innerHTML = CATEGORIES.map((c, i) => {
    const hasHit = searchMatches.has(i);
    const dimCls = searching && !hasHit ? " dim" : "";
    const countHtml = c.id === "mcp"
      ? `<span class="nav-count">${mcpEn}</span>`
      : (c.id === "models" ? `<span class="nav-count">${provEn}</span>` : (c.id === "tools" ? `<span class="nav-count">${toolsEn}</span>` : ""));
    return (NAV_GROUPS[i] ? `<div class="nav-header${i === 0 ? " first" : ""}">${NAV_GROUPS[i]}</div>` : "") +
      `<div class="nav-item${i === currentCat ? " on" : ""}${dimCls}" tabindex="0" role="button" data-i="${i}">
        <span class="nav-ico">${ICO[c.id]}</span>
        <span class="nav-label">${c.nav}</span>
        ${hasHit ? `<span class="nav-match">${searchMatches.get(i)}</span>` : countHtml}
      </div>`;
  }).join("");
}

function showCategory(i, keepScroll = false) {
  if (currentCat !== i && recordingShortcutId) {
    recordingShortcutId = null;
    renderCategory("shortcuts");
  }
  currentCat = i;
  if (CATEGORIES[i].id !== "mcp" && activeDrawerIdx !== null) closeMcpDrawer();
  document.querySelectorAll(".nav-item").forEach(n => n.classList.toggle("on", +n.dataset.i === i));
  document.querySelectorAll(".page").forEach(p => p.classList.toggle("on", p.dataset.cat === CATEGORIES[i].id));
  const page = document.querySelector(`.page[data-cat="${CATEGORIES[i].id}"]`);
  if (page && !keepScroll) page.scrollTop = 0;
  closeComboPopup();
  if (CATEGORIES[i].id === "account" && S.quotaEnabled) maybeAutoRefreshQuotas();
}

function pulseFirstSearchMatch(catIdx) {
  const cat = CATEGORIES[catIdx];
  if (!cat) return;
  const page = document.querySelector(`.page[data-cat="${cat.id}"]`);
  if (!page) return;
  const firstMark = page.querySelector("mark.hl");
  if (!firstMark) return;
  const targetBox = firstMark.closest(".row, .provider-row, .mcp-card, .tcard, .sub-item, .typo-preview") || firstMark;
  targetBox.scrollIntoView({ behavior: "smooth", block: "nearest" });
  targetBox.classList.remove("search-pulse");
  void targetBox.offsetWidth;
  targetBox.classList.add("search-pulse");
}

/* ==========================================================================
   下拉菜单系统（严格贴合主窗口 #panel 边界 + 自动翻转 + 键盘上下回车）
   ========================================================================== */
let popupEl = null, popupFor = null, popupFocusIdx = -1;
function closeComboPopup() {
  if (popupEl) { popupEl.remove(); popupEl = null; popupFor = null; popupFocusIdx = -1; }
}
document.addEventListener("scroll", closeComboPopup, true);
window.addEventListener("resize", closeComboPopup);

document.addEventListener("click", e => {
  const comboBtn = e.target.closest(".combo");
  if (comboBtn) { openComboPopup(comboBtn); e.stopPropagation(); return; }
  if (popupEl && !popupEl.contains(e.target)) closeComboPopup();
});

function selectComboOption(btnEl, reg, val) {
  reg.val = val;
  const found = reg.opts.find(o => o[1] === val);
  btnEl.querySelector(".combo-label").textContent = found ? found[0] : "";
  if (btnEl.id === "capModeCombo") {
    const prev = S.capabilityMode;
    S.capabilityMode = val;
    markSaved("prefs", () => { S.capabilityMode = prev; renderCategory("general"); });
  }
  if (btnEl.id === "reasoningCombo") {
    const prev = S.defaultReasoningLevel;
    S.defaultReasoningLevel = val;
    markSaved("prefs", () => { S.defaultReasoningLevel = prev; renderCategory("models"); });
  }
  if (btnEl.id === "uiFontSizeCombo") {
    const prev = S.uiFontSize;
    S.uiFontSize = Number(val);
    markSaved("prefs", () => { S.uiFontSize = prev; renderCategory("appearance"); });
  }
  if (btnEl.id === "fontCombo") {
    const prev = S.font;
    S.font = val;
    applyFont();
    const metaEl = document.getElementById("typoPreviewMeta");
    if (metaEl) metaEl.textContent = `${S.font} · ${S.fontSize}px / ${S.codeSize}px`;
    markSaved("prefs", () => { S.font = prev; applyFont(); renderCategory("appearance"); });
  }
  if (btnEl.id === "shellCombo") {
    const prev = S.shell;
    S.shell = val;
    markSaved("prefs", () => { S.shell = prev; renderCategory("system"); });
  }
  if (btnEl.id === "scrollbackCombo") {
    const prev = S.terminalScrollback;
    S.terminalScrollback = Number(val) || 2000;
    markSaved("prefs", () => { S.terminalScrollback = prev; renderCategory("system"); });
  }
  if (btnEl.id === "mcpNewKind") { syncMcpModalKind(val); }
  if (btnEl.id === "peProtocolCombo" && typeof window.__PE_ON_PROTOCOL === "function") {
    window.__PE_ON_PROTOCOL(val);
  }
  closeComboPopup();
}

function openComboPopup(btnEl) {
  if (popupFor === btnEl.id) { closeComboPopup(); return; }
  closeComboPopup();
  const reg = comboRegistry.get(btnEl.id);
  if (!reg) return;
  popupEl = document.createElement("div");
  popupEl.className = "combo-popup";
  popupEl.innerHTML = reg.opts.map(([t, v], idx) =>
    `<div class="opt${v === reg.val ? " sel" : ""}" data-v="${esc(v)}" data-idx="${idx}">${esc(t)}<span class="ck">✓</span></div>`
  ).join("");
  document.body.appendChild(popupEl);

  const r = btnEl.getBoundingClientRect();
  const pad = 8;
  const maxPopW = Math.max(116, innerWidth - pad * 2);
  popupEl.style.minWidth = Math.min(Math.max(116, r.width), maxPopW) + "px";

  const inPanel = !btnEl.closest("#dlgLayer") && !!btnEl.closest("#panel");
  const pr = inPanel ? $("#panel").getBoundingClientRect() : null;
  const minTop = pr ? Math.max(pad, pr.top + pad) : pad;
  const maxBot = pr ? Math.min(innerHeight - pad, pr.bottom - pad) : innerHeight - pad;
  const minLeft = pr ? Math.max(pad, pr.left + pad) : pad;
  const maxRight = pr ? Math.min(innerWidth - pad, pr.right - pad) : innerWidth - pad;

  const naturalH = popupEl.offsetHeight;
  const pw = popupEl.offsetWidth;
  const spaceBelow = maxBot - r.bottom - 5;
  const spaceAbove = r.top - minTop - 5;

  let top, maxH;
  if (spaceBelow >= naturalH || spaceBelow >= spaceAbove) {
    maxH = Math.max(88, Math.min(240, spaceBelow));
    popupEl.style.maxHeight = maxH + "px";
    const finalH = popupEl.offsetHeight;
    top = Math.min(r.bottom + 5, maxBot - finalH);
  } else {
    maxH = Math.max(88, Math.min(240, spaceAbove));
    popupEl.style.maxHeight = maxH + "px";
    const finalH = popupEl.offsetHeight;
    top = Math.max(minTop, r.top - finalH - 5);
  }
  const left = Math.max(minLeft, Math.min(r.left, maxRight - pw));

  popupEl.style.left = left + "px";
  popupEl.style.top = top + "px";
  popupFor = btnEl.id;
  popupFocusIdx = Math.max(0, reg.opts.findIndex(o => o[1] === reg.val));

  popupEl.addEventListener("click", e => {
    const opt = e.target.closest(".opt");
    if (!opt) return;
    selectComboOption(btnEl, reg, opt.dataset.v);
    e.stopPropagation();
  });
}

/* ==========================================================================
   统一交互委托
   ========================================================================== */
function submitThemeCardChoice(next) {
  if (!IS_EMBEDDED || !cpBridge) {
    if (next === S.theme) return;
    applyThemeWithReveal(next, { x: innerWidth, y: 0 }, () => renderCategory("appearance"));
    showToast("外观主题已更新", "ok");
    return;
  }
  const currentEffective = queuedThemeClick || inFlightThemeTarget || pendingThemeTarget || S.theme;
  if (next === currentEffective) return;
  if (themeSwitchInFlight) {
    queuedThemeClick = next;
    return;
  }
  const payload = { ...currentPrefsPayload(), theme: next, themeIntent: true };
  if (typeof cpBridge.savePreferencesWithAck !== "function") {
    bridgeCall("savePreferences", JSON.stringify(payload));
    showToast("外观主题已更新", "ok");
    return;
  }
  themeSwitchInFlight = true;
  inFlightThemeTarget = next;
  bridgeInvokeJson("savePreferencesWithAck", [JSON.stringify(payload)], res => {
    themeSwitchInFlight = false;
    inFlightThemeTarget = null;
    const nextQueued = queuedThemeClick;
    queuedThemeClick = null;
    if (res && res.ok === false) {
      if (Object.prototype.hasOwnProperty.call(res, "pendingTheme")) {
        pendingThemeTarget = res.pendingTheme || null;
      }
      showToast(res.error || "保存偏好设置失败，已还原状态", "fail");
      return;
    }
    if (res && Object.prototype.hasOwnProperty.call(res, "pendingTheme")) {
      pendingThemeTarget = res.pendingTheme || null;
    }
    if (res && res.deferred) {
      if (nextQueued && nextQueued !== (pendingThemeTarget || S.theme)) {
        submitThemeCardChoice(nextQueued);
      }
      return;
    }
    if (res && res.cancelledPending) {
      if (nextQueued && nextQueued !== S.theme) {
        submitThemeCardChoice(nextQueued);
      }
      return;
    }
    if (S.theme !== next) {
      S.theme = next;
      applyTheme();
      renderCategory("appearance");
    }
    showToast("外观主题已更新", "ok");
    if (nextQueued && nextQueued !== (pendingThemeTarget || S.theme)) {
      submitThemeCardChoice(nextQueued);
    }
  });
}

document.addEventListener("click", e => {
  /* 主题卡（统一由主窗口右上角同心扩散过渡；过渡期内合并保留最后一次意图） */
  const tCard = e.target.closest("[data-theme-v]");
  if (tCard) {
    submitThemeCardChoice(tCard.dataset.themeV);
    return;
  }

  /* 快捷键录制 */
  const recBtn = e.target.closest("[data-rec]");
  if (recBtn) {
    const id = recBtn.dataset.rec;
    recordingShortcutId = (recordingShortcutId === id) ? null : id;
    renderCategory("shortcuts");
    return;
  }

  /* 步进器（就地更新 + 实时联动预览卡片 + 失败回滚） */
  const stepBtn = e.target.closest("[data-step]");
  if (stepBtn && !stepBtn.disabled) {
    const [key, delta] = stepBtn.dataset.step.split(":");
    const prevFontSize = S.fontSize, prevCodeSize = S.codeSize;
    const prevGlass = S.glassOpacity, prevScrollW = S.scrollbarWidth;
    if (key === "fontSize") {
      S.fontSize = Math.max(13, Math.min(18, S.fontSize + +delta));
      $("#fontSizeVal").textContent = S.fontSize + " px";
      const wrap = stepBtn.closest(".stepper");
      wrap.querySelector('[data-step="fontSize:-1"]').disabled = S.fontSize <= 13;
      wrap.querySelector('[data-step="fontSize:1"]').disabled = S.fontSize >= 18;
    } else if (key === "codeSize") {
      S.codeSize = Math.max(11, Math.min(20, S.codeSize + +delta));
      $("#codeSizeVal").textContent = S.codeSize + " px";
      const wrap = stepBtn.closest(".stepper");
      wrap.querySelector('[data-step="codeSize:-1"]').disabled = S.codeSize <= 11;
      wrap.querySelector('[data-step="codeSize:1"]').disabled = S.codeSize >= 20;
    } else if (key === "glassOpacity") {
      S.glassOpacity = Math.max(0, Math.min(80, (S.glassOpacity ?? 40) + +delta));
      $("#glassOpacityVal").textContent = S.glassOpacity + "%";
      const wrap = stepBtn.closest(".stepper");
      wrap.querySelector('[data-step="glassOpacity:-5"]').disabled = S.glassOpacity <= 0;
      wrap.querySelector('[data-step="glassOpacity:5"]').disabled = S.glassOpacity >= 80;
    } else if (key === "scrollbarWidth") {
      S.scrollbarWidth = Math.max(6, Math.min(16, (S.scrollbarWidth ?? 10) + +delta));
      $("#scrollbarWidthVal").textContent = S.scrollbarWidth + " px";
      const wrap = stepBtn.closest(".stepper");
      wrap.querySelector('[data-step="scrollbarWidth:-1"]').disabled = S.scrollbarWidth <= 6;
      wrap.querySelector('[data-step="scrollbarWidth:1"]').disabled = S.scrollbarWidth >= 16;
    }
    applyTypographyVars();
    const metaEl = document.getElementById("typoPreviewMeta");
    if (metaEl) metaEl.textContent = `${S.font} · ${S.fontSize}px / ${S.codeSize}px`;
    markSaved("prefs", () => {
      S.fontSize = prevFontSize;
      S.codeSize = prevCodeSize;
      S.glassOpacity = prevGlass;
      S.scrollbarWidth = prevScrollW;
      applyTypographyVars();
      renderCategory("appearance");
    });
    return;
  }

  /* 开关（全部就地更新，保留顺滑 150ms 过渡动画 + 失败回滚） */
  const swEl = e.target.closest(".switch");
  if (swEl && !swEl.id.startsWith("drMcpSw_") && !swEl.id.startsWith("drToolSw_") && !swEl.id.startsWith("dlgSw_")) {
    e.stopPropagation();
    const id = swEl.id;
    if (id.startsWith("provSw_")) {
      const idx = +id.slice(7);
      const p = S.providers[idx];
      if (!p) return;
      const pid = quotaProviderId(p, idx);
      const nextEnabled = !(p.enabled !== false);
      p.enabled = nextEnabled;
      renderCategory("models");
      renderCategory("account");
      if (IS_EMBEDDED) {
        bridgeInvokeJson("toggleProvider", [idx, nextEnabled], res => {
          if (res && res.ok) {
            if (Array.isArray(res.providers)) S.providers = res.providers;
            syncProviderQuotasAfterMutation([pid], res.providerQuotas);
            renderCategory("models");
          } else {
            p.enabled = !nextEnabled;
            renderCategory("models");
            renderCategory("account");
            showToast(res?.error || "切换提供商状态失败", "fail");
          }
        });
      } else {
        syncProviderQuotasAfterMutation([pid], null);
        markSaved("providers");
      }
      showToast(nextEnabled ? `已启用提供商：${p.name}` : `已停用提供商：${p.name}`, "ok");
      return;
    }
    if (id === "swComfyImg" || id === "swComfyVid") {
      const isImg = id === "swComfyImg";
      const key = isImg ? "imageEnabled" : "videoEnabled";
      const prevVal = S.comfyui[key];
      S.comfyui[key] = !prevVal;
      renderCategory("models");
      if (IS_EMBEDDED) {
        bridgeInvokeJson("saveComfyui", [JSON.stringify({ ...S.comfyui, toggleOnly: true })], res => {
          if (res && res.ok) {
            if (res.comfyui) S.comfyui = { ...S.comfyui, ...res.comfyui };
            if (Array.isArray(res.enabledTools)) S.enabledTools = [...res.enabledTools];
            renderCategory("models");
            renderCategory("tools");
          } else {
            S.comfyui[key] = prevVal;
            renderCategory("models");
            showToast(res?.error || "保存多模态生成配置失败", "fail");
          }
        });
      } else {
        markSaved("comfyui");
      }
      return;
    }
    if (id.startsWith("capSw_")) {
      if (swEl.disabled) return;
      const capKey = id.slice(6);
      const cap = (S.toolsCatalog?.capabilities || []).find(c => c.key === capKey);
      if (!cap || !Array.isArray(cap.tools)) return;
      const prevTools = [...(S.enabledTools || [])];
      const curSet = new Set(prevTools);
      const allOn = cap.tools.every(t => curSet.has(t));
      if (allOn) {
        cap.tools.forEach(t => curSet.delete(t));
      } else {
        cap.tools.forEach(t => curSet.add(t));
      }
      if (curSet.size === 0) {
        showToast("至少需要保留一项启用的内置工具", "warn");
        return;
      }
      S.enabledTools = [...curSet];
      S.comfyui.imageEnabled = curSet.has("generate_image");
      S.comfyui.videoEnabled = curSet.has("generate_video");
      renderCategory("tools");
      renderCategory("models");
      markSaved("prefs", () => {
        S.enabledTools = prevTools;
        renderCategory("tools");
        renderCategory("models");
      });
      return;
    }
    if (id.startsWith("toolSw_")) {
      if (swEl.disabled) return;
      const toolId = id.slice(7);
      const prevTools = [...(S.enabledTools || [])];
      const curSet = new Set(prevTools);
      if (curSet.has(toolId)) {
        if (curSet.size <= 1) {
          showToast("至少需要保留一项启用的内置工具", "warn");
          return;
        }
        curSet.delete(toolId);
      } else {
        curSet.add(toolId);
      }
      S.enabledTools = [...curSet];
      S.comfyui.imageEnabled = curSet.has("generate_image");
      S.comfyui.videoEnabled = curSet.has("generate_video");
      renderCategory("tools");
      renderCategory("models");
      markSaved("prefs", () => {
        S.enabledTools = prevTools;
        renderCategory("tools");
        renderCategory("models");
      });
      return;
    }
    if (id === "swWallpaperEffects") {
      const prevVal = Boolean(S.wallpaper?.effectsEnabled);
      S.wallpaper = { ...(S.wallpaper || {}), effectsEnabled: !prevVal };
      swEl.classList.toggle("on", !prevVal);
      swEl.setAttribute("aria-checked", String(!prevVal));
      markSaved("prefs", () => {
        S.wallpaper = { ...(S.wallpaper || {}), effectsEnabled: prevVal };
        swEl.classList.toggle("on", prevVal);
        swEl.setAttribute("aria-checked", String(prevVal));
      });
      return;
    }
    if (id.startsWith("mcpSw_")) {
      const idx = +id.slice(6);
      toggleMcpItem(idx, true);
      return;
    }
    const map = {
      swNotify: "notify", swNoSleep: "nosleep",
      swReplyReview: "replyReview", swAutoCheckpoints: "autoCheckpoints",
      swCodeWordWrap: "codeWordWrap",
      swStartupAnim: "startupAnimation", swStreamAnim: "streamAnimation",
      swAutoScroll: "autoScroll", swSmoothScroll: "smoothScroll",
      swUsage: "usage", swThinking: "thinking", swExpand: "expand",
      swAutoMemory: "autoMemory", swAutoCompact: "autoCompact",
      swConfirmFull: "confirmFull", swSandbox: "sandbox",
    };
    if (map[id]) {
      const k = map[id];
      const prevVal = S[k];
      S[k] = !prevVal;
      swEl.classList.toggle("on", S[k]);
      swEl.setAttribute("aria-checked", String(S[k]));
      markSaved("prefs", () => {
        S[k] = prevVal;
        swEl.classList.toggle("on", prevVal);
        swEl.setAttribute("aria-checked", String(prevVal));
      });
    }
    return;
  }

  /* 分段控制器 */
  const segBtn = e.target.closest(".seg button");
  if (segBtn && !segBtn.closest("#mcpStatusTabs")) {
    const segEl = segBtn.closest(".seg");
    const val = segBtn.dataset.v;
    if (segEl.id === "permSeg") {
      if (val === S.perm) return;
      const prevPerm = S.perm;
      if (val === "bypassPermissions" && S.confirmFull) {
        openConfirm("开启「完全访问」模式", "开启后 Agent 将跳过逐项确认，直接修改本地文件与执行终端命令。确定继续吗？", "确认开启", () => {
          S.perm = "bypassPermissions"; syncPermSegUi();
          markSaved("prefs", () => { S.perm = prevPerm; syncPermSegUi(); });
          showToast("已切换至完全访问模式", "warn");
        });
        return;
      }
      S.perm = val; syncPermSegUi();
      markSaved("prefs", () => { S.perm = prevPerm; syncPermSegUi(); });
      showToast(val === "bypassPermissions" ? "已切换至完全访问模式" : "已恢复默认权限模式", "ok");
      return;
    }
    segEl.querySelectorAll("button").forEach(b => b.classList.toggle("on", b === segBtn));
    if (segEl.id === "queueSeg") {
      const prev = S.queue; S.queue = val;
      markSaved("prefs", () => { S.queue = prev; renderCategory("general"); });
    }
    if (segEl.id === "sendSeg") {
      const prev = S.sendKey; S.sendKey = val;
      renderCategory("shortcuts");
      markSaved("prefs", () => { S.sendKey = prev; renderCategory("general"); renderCategory("shortcuts"); });
    }
    return;
  }

  /* MCP 筛选（局部重绘 MCP 分类，不破坏其他页状态） */
  const stBtn = e.target.closest("[data-mcp-st]");
  if (stBtn) { S.mcpStatusFilter = stBtn.dataset.mcpSt; renderCategory("mcp"); return; }
  const orBtn = e.target.closest("[data-mcp-or]");
  if (orBtn) { S.mcpOriginFilter = orBtn.dataset.mcpOr; renderCategory("mcp"); return; }
  const provOrBtn = e.target.closest("[data-prov-or]");
  if (provOrBtn) { S.providerOriginFilter = provOrBtn.dataset.provOr; renderCategory("models"); return; }

  /* 搜索空态推荐芯片 */
  const qChip = e.target.closest("[data-qchip]");
  if (qChip) {
    searchInput.value = qChip.dataset.qchip;
    applySearchFilter(searchInput.value, true);
    searchInput.focus();
    return;
  }

  /* 动作按钮 */
  const actBtn = e.target.closest("[data-act]");
  if (actBtn) { e.stopPropagation(); handleAction(actBtn); return; }

  /* MCP 卡片打开抽屉 */
  const mcpCard = e.target.closest("[data-mcpcard]");
  if (mcpCard) { openMcpDrawer(+mcpCard.dataset.mcpcard); return; }
});

