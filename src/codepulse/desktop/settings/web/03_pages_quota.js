function quotaProviderId(p, idx) {
  return String((p && p.id) || `prov_${idx}`);
}
function quotaFormatTime(ts) {
  if (!ts || !Number.isFinite(+ts)) return "";
  const d = new Date(+ts * 1000);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  if (!Number.isFinite(d.getTime()) || +ts <= 0) return "";
  const date = d.toDateString() === new Date().toDateString() ? "" :
    `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} `;
  return `${date}${hh}:${mm}`;
}
function quotaFormatTokens(n) {
  const num = Number(n) || 0;
  if (num >= 1e8) return `${(num / 1e8).toFixed(1)}亿`;
  if (num >= 1e4) return `${(num / 1e4).toFixed(1)}万`;
  if (num >= 1e3) return `${(num / 1e3).toFixed(1)}k`;
  return String(Math.round(num));
}
function quotaHostLabel(p) {
  const raw = String((p && p.url) || "").trim();
  if (raw) {
    try { return new URL(raw).host || raw; } catch (_) { return raw; }
  }
  return String((p && p.protocol) || "openai-compat");
}
function quotaOriginLabel(origin) {
  if (origin === "project") return "项目级";
  if (origin === "magpie") return "Magpie";
  return "用户级";
}
function quotaLatestCheckedAt() {
  const map = S.providerQuotas || {};
  let latest = 0;
  Object.values(map).forEach(item => {
    if (!item || !["ok", "window", "local_budget"].includes(item.status)) return;
    const ts = Number(item.checkedAt) || 0;
    if (ts > latest) latest = ts;
  });
  return latest;
}
const QUOTA_ICO_REFRESH = '<svg width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M13.5 8a5.5 5.5 0 1 1-1.45-3.72" stroke="currentColor" stroke-width="1.55" stroke-linecap="round"/><path d="M13.5 2.75v3.25h-3.25" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const QUOTA_ICO_GEAR = '<svg width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M2.5 5h6M11.5 5h2M2.5 11h2M7.5 11h6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/><circle cx="10" cy="5" r="1.5" stroke="currentColor" stroke-width="1.45"/><circle cx="6" cy="11" r="1.5" stroke="currentColor" stroke-width="1.45"/></svg>';
const QUOTA_ICO_EXT = '<svg width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M9.5 2.75h3.75V6.5M13 3L7.25 8.75" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/><path d="M6.75 3.5H4.25A1.5 1.5 0 0 0 2.75 5v6.75a1.5 1.5 0 0 0 1.5 1.5H11a1.5 1.5 0 0 0 1.5-1.5V9.25" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const QUOTA_ICO_BUDGET = '<svg width="14" height="14" viewBox="0 0 16 16" fill="none"><rect x="2.25" y="3.25" width="11.5" height="9.5" rx="2" stroke="currentColor" stroke-width="1.4"/><path d="M2.5 6.5h11M10.25 9.75h1.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>';
const QUOTA_ICO_ENDPOINT = '<svg width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M6.5 9.5l3-3M5.75 11.75l-1 1a2.12 2.12 0 0 1-3-3l1-1M10.25 4.25l1-1a2.12 2.12 0 1 1 3 3l-1 1" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"/></svg>';

function quotaBrandMeta(p, isQuiet) {
  const name = String((p && p.name) || "").trim();
  const host = quotaHostLabel(p).toLowerCase();
  const hay = `${name.toLowerCase()} ${host}`;
  let glyph = "";
  let isLatin = false;
  if (name) {
    const first = Array.from(name)[0] || "";
    if (/[\u4e00-\u9fff]/.test(first)) {
      glyph = first;
    } else {
      isLatin = true;
      const tokens = name.replace(/[^a-zA-Z0-9]+/g, " ").trim().split(/\s+/).filter(Boolean);
      if (/^scnet/i.test(name)) glyph = "SC";
      else if (/^deepseek/i.test(name)) glyph = "DS";
      else if (/^openrouter/i.test(name)) glyph = "OR";
      else if (/^openai/i.test(name)) glyph = "OA";
      else if (/^silicon/i.test(name)) glyph = "SF";
      else if (tokens.length >= 2) glyph = (tokens[0][0] + tokens[1][0]).toUpperCase();
      else glyph = name.replace(/[^a-zA-Z0-9]/g, "").slice(0, 2).toUpperCase() || first.toUpperCase();
    }
  } else {
    isLatin = true;
    glyph = (host.slice(0, 2) || "AI").toUpperCase();
  }
  let tone = "tone-blue";
  if (isQuiet) {
    tone = "tone-neutral";
  } else if (/aliyun|dashscope|通义|百炼|阿里|anthropic|claude|minimax/.test(hay)) {
    tone = "tone-amber";
  } else if (/zhipu|bigmodel|glm|智谱/.test(hay)) {
    tone = "tone-indigo";
  } else if (/kimi|moonshot|openai/.test(hay)) {
    tone = "tone-emerald";
  } else if (/magpie|silicon|openrouter/.test(hay)) {
    tone = "tone-violet";
  } else if (/scnet|gemini|google|tencent|腾讯/.test(hay)) {
    tone = "tone-cyan";
  } else if (/蚂蚁|ant|deepseek/.test(hay)) {
    tone = "tone-blue";
  } else {
    const palette = ["tone-blue", "tone-indigo", "tone-emerald", "tone-amber", "tone-violet", "tone-cyan"];
    let h = 0;
    for (let i = 0; i < hay.length; i++) h = (h * 31 + hay.charCodeAt(i)) >>> 0;
    tone = palette[h % palette.length];
  }
  return { glyph, isLatin, tone };
}

function quotaFormatCompactTok(n) {
  const num = Number(n) || 0;
  if (num >= 1e9) return `${(num / 1e9).toFixed(2)}B`.replace(/\.00B$/, "B");
  if (num >= 1e6) return `${(num / 1e6).toFixed(num >= 1e7 ? 1 : 2)}M`.replace(/\.0M$/, "M");
  if (num >= 1e3) return `${(num / 1e3).toFixed(1)}K`.replace(/\.0K$/, "K");
  return String(Math.round(num));
}
function isLiveQuotaResult(q) {
  if (!q) return false;
  const st = String(q.status || "");
  const src = String(q.source || "");
  return !q.cached && ((st === "ok" && ["builtin", "custom", "cookie", "auto_cookie"].includes(src))
    || (st === "window" && src === "builtin"));
}
function quotaCategoryOf(p, q) {
  if (!p || p.enabled === false || !q) return "other";
  if (q.status === "error") return "error";
  if (q.source === "relay" && q.status === "ok") return "snapshot";
  if (q.status === "window" && q.source === "headers") return "snapshot";
  if (isLiveQuotaResult(q)) return "live";
  if (q.status === "ok" && q.source === "cookie_snapshot") return "snapshot";
  if (q.cached && ["ok", "window"].includes(q.status)) return "snapshot";
  if (q.status === "local_budget" || (q.status === "unsupported" && Number(q.used) > 0)) return "local";
  return "other";
}
function syncProviderQuotasAfterMutation(affectedPids, nextQuotas, { removed = false } = {}) {
  const pids = (affectedPids || []).filter(Boolean).map(String);
  pids.forEach(pid => {
    quotaLoadingIds.delete(pid);
    quotaAutoRefreshByPid.delete(pid);
    if (removed) {
      quotaLatestSeqByPid.delete(pid);
      quotaLatestLoginTsByPid.delete(pid);
      quotaLatestRefreshAtByPid.delete(pid);
    } else {
      quotaLatestSeqByPid.set(pid, ++quotaReqSeq);
      quotaLatestRefreshAtByPid.set(pid, Date.now());
    }
  });
  if (nextQuotas && typeof nextQuotas === "object") {
    S.providerQuotas = { ...nextQuotas };
  } else if (S.providerQuotas && typeof S.providerQuotas === "object") {
    pids.forEach(pid => { delete S.providerQuotas[pid]; });
  }
  renderCategory("account");
}
function quotaSubMetaText(p) {
  const parts = [];
  const pName = String((p && p.name) || "").trim().toLowerCase();
  if (p && p.origin === "project") parts.push("项目级");
  else if (p && p.origin === "magpie" && !pName.includes("magpie")) parts.push("Magpie");
  const list = Array.isArray(p && p.customModels) && p.customModels.length
    ? p.customModels
    : (Array.isArray(p && p.models) ? p.models.filter(m => m && m !== "auto-fetched") : []);
  if (list.length > 0) parts.push(`${list.length} 个模型`);
  const host = quotaHostLabel(p);
  if (host) parts.push(host);
  return parts.join(" · ");
}

function quotaDisplayFor(p, pid) {
  const isLoading = quotaLoadingIds.has(pid);
  const q = (S.providerQuotas && S.providerQuotas[pid]) || null;
  const cm = (q && q.cookieMeta) || null;
  const hasCookieAuth = Boolean(cm && (cm.hasCookie || cm.hasSnapshot));
  if (p.enabled === false) {
    return {
      dotCls: "off",
      headCls: "disabled",
      rowStateCls: "is-disabled",
      headline: "已停用",
      tag: "",
      tagCls: "",
      sourceBadge: "",
      stamp: "",
      bodyDetail: "启用后再查询额度",
      estText: "",
      footHint: "当前已停用",
      detail: "启用后再查询额度",
      detailTitle: "启用后再查询额度",
      consoleUrl: (q && q.consoleUrl) || "",
      hasCookieAuth,
      barPct: null,
      barCls: "",
      showLoginBtn: false,
      loginProminent: false,
      loginLabel: hasCookieAuth ? "重选额度" : "选择额度",
      isQuiet: true,
    };
  }
  if (isLoading) {
    return {
      dotCls: "amber",
      headCls: "loading",
      rowStateCls: "is-loading",
      headline: "查询中…",
      tag: "",
      tagCls: "",
      sourceBadge: "",
      stamp: "",
      bodyDetail: "正在请求额度信息",
      estText: "",
      footHint: "正在同步最新额度…",
      detail: "正在请求额度信息",
      detailTitle: "正在请求额度信息",
      consoleUrl: (q && q.consoleUrl) || "",
      hasCookieAuth,
      barPct: null,
      barCls: "",
      showLoginBtn: false,
      loginProminent: false,
      loginLabel: hasCookieAuth ? "重选额度" : "选择额度",
      isQuiet: false,
    };
  }
  if (!q) {
    return {
      dotCls: "off",
      headCls: "idle",
      rowStateCls: "is-local",
      headline: "未查询",
      tag: "",
      tagCls: "",
      sourceBadge: "",
      stamp: "",
      bodyDetail: "点击右上角刷新或登录控制台获取余额",
      estText: "",
      footHint: "尚未采集额度",
      detail: "点击右上角刷新",
      detailTitle: "点击右上角刷新",
      consoleUrl: "",
      hasCookieAuth,
      barPct: null,
      barCls: "",
      showLoginBtn: true,
      loginProminent: false,
      loginLabel: hasCookieAuth ? "重选额度" : "选择额度",
      isQuiet: true,
    };
  }
  const st = String(q.status || "idle");
  let dotCls = "off";
  let headCls = st;
  let rowStateCls = "";
  let headline = String(q.headline || "未查询");
  let tag = "";
  let tagCls = "";
  let barPct = null;
  let barCls = "";
  let isQuiet = false;

  const detailParts = [];
  if (q.refreshWarning) detailParts.push("未刷新 · " + q.refreshWarning);
  const sources = {
    builtin: "服务商接口", custom: "自定义接口", cookie: "控制台", auto_cookie: "控制台字段",
    cookie_snapshot: "控制台快照", relay: "中转接口", headers: "响应头", local_budget: "本地统计",
  };
  if (st === "ok" || st === "window" || st === "local_budget") {
    tag = q.scope || ({
      builtin: st === "window" ? "套餐额度" : "账户余额", headers: "速率窗口",
      local_budget: "本地预算", relay: "中转限额", cookie_snapshot: "快照",
      custom: "自定义", auto_cookie: "读取值", cookie: q.unit === "tokens" ? "模型额度" : "账户余额",
    }[q.source] || "");
  }
  if (["window", "local_budget", "ok"].includes(st)) {
    const rem = q.remaining, tot = q.total;
    if (Number.isFinite(rem) && Number.isFinite(tot) && tot > 0) {
      barPct = Math.max(0, Math.min(100, rem / tot * 100));
    } else if (Number.isFinite(q.remainingPct) && q.remainingPct >= 0 && q.remainingPct <= 100) {
      barPct = q.remainingPct;
    }
    if (barPct !== null) barCls = barPct >= 40 ? "ok" : (barPct >= 15 ? "warn" : "low");
  }
  if (st === "ok") {
    dotCls = q.available === false ? "fail" : (["cookie_snapshot", "relay"].includes(q.source) ? "amber" : "");
    if (q.available === false) {
      headCls = "error";
      rowStateCls = "is-error";
    }
    if (q.source === "cookie_snapshot" || q.source === "relay") tagCls = "is-warn";
    if (q.detail) detailParts.push(String(q.detail));
  } else if (st === "window" || st === "local_budget") {
    dotCls = barCls === "low" ? "fail" : (barCls === "warn" ? "amber" : "");
    if (barCls === "warn") headCls = `${st} tone-warn`;
    else if (barCls === "low") headCls = `${st} tone-low`;
    if (q.detail) detailParts.push(String(q.detail));
  } else if (st === "error") {
    dotCls = "fail";
    rowStateCls = "is-error";
    tag = q.headline === "登录已过期" ? "点击重新登录" : "点击查看与重试";
    tagCls = "is-danger";
    if (q.detail) detailParts.push(String(q.detail));
  } else if (st === "unsupported" && Number(q.used) > 0) {
    dotCls = "off";
    headCls = "local_usage";
    rowStateCls = "is-local";
    isQuiet = true;
    headline = `${quotaFormatCompactTok(q.used)} tok`;
    tag = "本月";
    detailParts.push(q.headline === "接口已下线" ? "接口已下线 · 本月本地已用" : "无余额接口 · 本月本地已用");
  } else {
    dotCls = "off";
    rowStateCls = "is-local";
    isQuiet = true;
    if (q.detail) detailParts.push(String(q.detail));
  }

  const stamp = quotaFormatTime(q.checkedAt) || (q.source === "cookie_snapshot" ? "采集时间未知" : "");
  const srcName = (q.source === "auto_cookie" && tag === "控制台字段")
    ? "控制台"
    : (sources[q.source] || (headCls === "local_usage" ? "本地统计" : ""));
  const sourceBadge = srcName ? (q.cached && q.source !== "cookie_snapshot" ? `${srcName} · 缓存` : srcName) : "";
  // 去掉与主数值完全重复的片段（如「点数 4,811.72 点 · 已锁定字段」→「已锁定字段」）
  const rawBody = detailParts.join(" · ");
  const cleanSegs = rawBody
    .split(/\s*·\s*/)
    .map(s => s.trim())
    .filter(s => s && !(headline && headline.length >= 3 && s.includes(headline)));
  const bodyDetail = cleanSegs.length ? cleanSegs.join(" · ") : rawBody;
  const estText = (st === "ok" && Number(q.estimatedTokens) > 0)
    ? `≈ ${quotaFormatTokens(q.estimatedTokens)} tok（估算）${q.estimateBasis || ""}`
    : "";
  const info = [sources[q.source], q.cached && q.source !== "cookie_snapshot" ? "缓存" : "", stamp].filter(Boolean);
  let detailText = [...info, ...detailParts].join(" · ");
  if (estText) detailText += `\n${estText}`;
  const detailTitle = q.provenance ? (detailText ? `${detailText}\n来源：${q.provenance}` : `来源：${q.provenance}`) : detailText;

  // 官方 API 自动查询正常的提供商无需在行内显示「登录」按钮；需要重登或无接口读取时才展示
  const expired = q.syncIssue === "login" || (st === "error" && q.headline === "登录已过期");
  if (q.syncIssue) {
    headCls = "window tone-warn";
    tag = ({login:"需要登录", retry:"等待重试", stopped:"已停止同步", reselect:"需重选额度"})[q.syncIssue] || "上次余额";
    barPct = null;
  }
  const isHealthyAutoApi = (st === "ok" || st === "window" || st === "local_budget")
    && ["builtin", "custom", "local_budget", "relay", "headers"].includes(q.source)
    && q.available !== false
    && !hasCookieAuth;
  const showLoginBtn = !isHealthyAutoApi;
  const loginProminent = expired || st === "error" || (st === "ok" && q.available === false);
  const loginLabel = expired ? "重新登录" : (hasCookieAuth ? "重选额度" : "选择额度");

  return {
    dotCls,
    headCls,
    rowStateCls,
    headline,
    tag,
    tagCls,
    sourceBadge,
    stamp,
    bodyDetail,
    estText,
    detail: detailText,
    detailTitle,
    consoleUrl: String(q.consoleUrl || ""),
    hasCookieAuth,
    barPct,
    barCls,
    showLoginBtn,
    loginProminent,
    loginLabel,
    isQuiet,
  };
}
function renderQuotaDetailHtml(d) {
  const parts = [];
  if (d.sourceBadge) parts.push(`<span class="qd-src">${esc(d.sourceBadge)}</span>`);
  if (d.stamp) parts.push(`<span class="qd-time">${esc(d.stamp)}</span>`);
  if (d.bodyDetail) parts.push(`<span class="qd-text">${esc(d.bodyDetail)}</span>`);
  if (d.estText) parts.push(`<span class="qd-est">${esc(d.estText)}</span>`);
  return parts.join("");
}
function quotaSummaryText(list) {
  let liveCount = 0;
  let snapshotCount = 0;
  let localCount = 0;
  let cachedCount = 0;
  let estimateCount = 0;
  let errorCount = 0;
  list.forEach((p, i) => {
    if (p.enabled === false) return;
    const q = S.providerQuotas && S.providerQuotas[quotaProviderId(p, i)];
    if (!q) return;
    if (q.status === "error") errorCount++;
    else if (q.source === "relay" && q.status === "ok") estimateCount++;
    else if (q.status === "window" && q.source === "headers") snapshotCount++;
    else if (isLiveQuotaResult(q)) liveCount++;
    else if (q.status === "ok" && q.source === "cookie_snapshot") snapshotCount++;
    else if (q.cached && ["ok", "window"].includes(q.status)) cachedCount++;
    else if (q.status === "local_budget" || (q.status === "unsupported" && Number(q.used) > 0)) localCount++;
  });
  const parts = [];
  if (liveCount > 0) parts.push(`${liveCount} 接口`);
  if (cachedCount > 0) parts.push(`${cachedCount} 缓存`);
  if (estimateCount > 0) parts.push(`${estimateCount} 中转`);
  if (errorCount > 0) parts.push(`${errorCount} 失败`);
  if (snapshotCount > 0) parts.push(`${snapshotCount} 快照`);
  if (localCount > 0) parts.push(`${localCount} 本地`);
  return parts.join(" · ");
}
function quotaSummaryStats(list) {
  let liveCount = 0;
  let snapshotCount = 0;
  let localCount = 0;
  let cachedCount = 0;
  let estimateCount = 0;
  let errorCount = 0;
  list.forEach((p, i) => {
    if (p.enabled === false) return;
    const q = S.providerQuotas && S.providerQuotas[quotaProviderId(p, i)];
    if (!q) return;
    if (q.status === "error") errorCount++;
    else if (q.source === "relay" && q.status === "ok") estimateCount++;
    else if (q.status === "window" && q.source === "headers") snapshotCount++;
    else if (isLiveQuotaResult(q)) liveCount++;
    else if (q.status === "ok" && q.source === "cookie_snapshot") snapshotCount++;
    else if (q.cached && ["ok", "window"].includes(q.status)) cachedCount++;
    else if (q.status === "local_budget" || (q.status === "unsupported" && Number(q.used) > 0)) localCount++;
  });
  return { liveCount, cachedCount, estimateCount, errorCount, snapshotCount, localCount };
}
function buildQuotaSummaryHtml(list) {
  const s = quotaSummaryStats(list);
  const chips = [];
  const mkChip = (key, cls, label) => {
    const active = quotaActiveFilter === key ? " is-active" : "";
    return `<button class="qsum-chip ${cls}${active}" data-act="quotaFilter" data-qfilter="${key}" type="button"><span class="qsum-dot"></span><span>${esc(label)}</span></button>`;
  };
  if (s.liveCount > 0) chips.push(mkChip("live", "is-ok", `${s.liveCount} 接口`));
  if (s.errorCount > 0) chips.push(mkChip("error", "is-danger", `${s.errorCount} 失败`));
  const snapTotal = s.snapshotCount + s.cachedCount + s.estimateCount;
  if (snapTotal > 0) {
    const lbl = s.snapshotCount === snapTotal
      ? `${snapTotal} 快照`
      : (s.cachedCount === snapTotal ? `${snapTotal} 缓存` : (s.estimateCount === snapTotal ? `${snapTotal} 中转` : `${snapTotal} 快照/缓存`));
    chips.push(mkChip("snapshot", "is-warn", lbl));
  }
  if (s.localCount > 0) chips.push(mkChip("local", "is-local", `${s.localCount} 本地`));
  if (!chips.length) return "";
  if (quotaActiveFilter !== "all") {
    chips.push('<button class="qsum-reset" data-act="quotaFilter" data-qfilter="all" type="button">显示全部</button>');
  }
  return chips.join("");
}
function applyQuotaFilterVisibility() {
  const list = Array.isArray(S.providers) ? S.providers : [];
  const rows = document.querySelectorAll(".quota-row");
  let visibleCount = 0;
  rows.forEach(rowEl => {
    const pid = rowEl.dataset.quotaRow || "";
    const idx = list.findIndex((p, i) => quotaProviderId(p, i) === pid);
    const p = idx >= 0 ? list[idx] : null;
    const q = (S.providerQuotas && S.providerQuotas[pid]) || null;
    const cat = quotaCategoryOf(p, q);
    const hide = quotaActiveFilter !== "all" && cat !== quotaActiveFilter;
    rowEl.classList.toggle("is-filtered-out", hide);
    if (!hide) visibleCount++;
  });
  if (quotaActiveFilter !== "all" && visibleCount === 0 && rows.length > 0) {
    quotaActiveFilter = "all";
    rows.forEach(r => r.classList.remove("is-filtered-out"));
    const sumEl = document.getElementById("quotaSummary");
    if (sumEl) sumEl.innerHTML = buildQuotaSummaryHtml(list);
  }
}
function quotaSortRank(p, pid) {
  const q = S.providerQuotas && S.providerQuotas[pid];
  if (p.enabled === false) return 5;
  if (!q) return 4;
  if (q.status === "ok") return 0;
  if (q.status === "window" || q.status === "local_budget") return 1;
  if (q.status === "error") return 2;
  if (q.status === "unsupported" && Number(q.used) > 0) return 3;
  return 4;
}
const QUOTA_ICO_CHEVRON = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none"><path d="M6 3.5L10.5 8 6 12.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';

function quotaRefreshLabel(q) {
  return q?.source === "cookie_snapshot" && q.quotaRecords?.length ? "尝试同步" : "立即刷新";
}
function buildProviderQuotaRowHtml(p, idx) {
  const pid = quotaProviderId(p, idx);
  const d = quotaDisplayFor(p, pid);
  const q = (S.providerQuotas && S.providerQuotas[pid]) || null;
  const isDisabled = p.enabled === false;
  const isLoading = quotaLoadingIds.has(pid);
  const host = quotaHostLabel(p);
  const kw = `额度 余额 token quota ${p.name || ""} ${host} ${quotaOriginLabel(p.origin)}`;
  const brand = typeof quotaBrandMeta === "function"
    ? quotaBrandMeta(p, d.isQuiet)
    : { glyph: "", isLatin: false, tone: "tone-neutral" };
  const detailHtml = typeof renderQuotaDetailHtml === "function"
    ? renderQuotaDetailHtml(d)
    : esc(d.detail);
  const barStyle = d.barPct === null ? ' style="visibility:hidden"' : "";
  const barFillStyle = d.barPct === null ? "width:0%" : `width:${d.barPct.toFixed(1)}%`;
  const hasSub = Boolean(d.tag || d.barPct !== null);
  const loginCls = [
    "quota-pill-btn",
    d.showLoginBtn ? "" : "is-hidden",
  ].filter(Boolean).join(" ");
  const rowTitle = d.detailTitle || d.detail || host;
  const nameTitle = host ? `${p.name || host} (${host})` : (p.name || "");
  const consoleCls = d.consoleUrl ? "quota-ico-btn" : "quota-ico-btn is-placeholder";
  const activeFilter = typeof quotaActiveFilter === "string" ? quotaActiveFilter : "all";
  const cat = typeof quotaCategoryOf === "function" ? quotaCategoryOf(p, q) : "other";
  const filteredCls = (activeFilter !== "all" && cat !== activeFilter) ? " is-filtered-out" : "";
  const rowCls = ["quota-row", d.rowStateCls, isDisabled ? "is-disabled" : "", isLoading ? "is-loading" : "", filteredCls]
    .filter(Boolean).join(" ");
  const chevronSvg = typeof QUOTA_ICO_CHEVRON === "string" ? QUOTA_ICO_CHEVRON : "›";
  return `<div class="${rowCls}" data-quota-row="${esc(pid)}" data-act="quotaRowOpen" data-pid="${esc(pid)}" data-kw="${esc(kw)}" tabindex="0" role="button" title="${esc(rowTitle)}">
    <div class="quota-left">
      <div class="quota-avatar-wrap">
        <span class="quota-avatar ${brand.tone}${brand.isLatin ? " is-latin" : ""}" data-quota-avatar aria-hidden="true">${esc(brand.glyph)}</span>
        <span class="dot-s ${d.dotCls} quota-status-dot" data-quota-dot></span>
      </div>
      <div class="quota-info">
        <div class="quota-title-line">
          <span class="quota-name" title="${esc(nameTitle)}">${esc(p.name || host)}</span>
          <div class="quota-hover-tools">
            <button class="quota-ico-btn${isLoading ? " is-spinning" : ""}" data-act="quotaRefreshOne" data-pid="${esc(pid)}" title="${quotaRefreshLabel(q)}" aria-label="${quotaRefreshLabel(q)}"${isLoading || isDisabled ? " disabled" : ""}>${QUOTA_ICO_REFRESH}</button>
            <button class="${consoleCls}" data-act="quotaConsole" data-url="${esc(d.consoleUrl)}" title="打开控制台" aria-label="打开控制台">${QUOTA_ICO_EXT}</button>
            <button class="${loginCls}" data-act="quotaLogin" data-pid="${esc(pid)}" title="登录读取余额"${isDisabled ? " disabled" : ""}>${esc(d.loginLabel)}</button>
            <button class="quota-ico-btn" data-act="quotaConfig" data-pid="${esc(pid)}" title="额度设置" aria-label="额度设置">${QUOTA_ICO_GEAR}</button>
          </div>
        </div>
        <div class="quota-detail" data-quota-detail>${detailHtml}</div>
      </div>
    </div>
    <div class="quota-val-wrap">
      <span class="quota-headline ${d.headCls}" data-quota-headline>${esc(d.headline)}</span>
      <div class="quota-metric-sub" data-quota-sub${hasSub ? "" : ' style="visibility:hidden"'}>
        <div class="quota-bar" data-quota-bar${barStyle}><div class="quota-bar-fill ${d.barCls}" data-quota-bar-fill style="${barFillStyle}"></div></div>
        <span class="quota-tag${d.tagCls ? " " + d.tagCls : ""}" data-quota-tag${d.tag ? "" : ' style="visibility:hidden"'}>${esc(d.tag)}</span>
      </div>
    </div>
    <span class="quota-chevron" aria-hidden="true">${chevronSvg}</span>
  </div>`;
}
function buildProviderQuotaSectionHtml() {
  const list = Array.isArray(S.providers) ? S.providers : [];
  const latest = quotaLatestCheckedAt();
  const timeText = latest ? `${quotaFormatTime(latest)}` : "";
  const summaryHtml = buildQuotaSummaryHtml(list);
  const anyLoading = quotaLoadingIds.size > 0;
  const sorted = list
    .map((p, i) => ({
      p,
      i,
      rank: quotaSortRank(p, quotaProviderId(p, i)),
      used: Number((S.providerQuotas && S.providerQuotas[quotaProviderId(p, i)] && S.providerQuotas[quotaProviderId(p, i)].used) || 0),
    }))
    .sort((a, b) => (a.rank - b.rank) || (b.used - a.used));
  const bodyHtml = list.length
    ? `<div class="quota-list" id="quotaList">${sorted.map(({ p, i }) => buildProviderQuotaRowHtml(p, i)).join("")}</div>`
    : `<div class="card"><div class="row">
         <div class="row-copy">
           <div class="row-title" style="color:var(--muted);font-weight:400">尚未添加模型提供商</div>
           <div class="row-desc">在「模型与服务」中添加提供商后，可在此查看余额或额度</div>
         </div>
         <div class="row-ctl">${btn("前往配置", "quotaGotoModels", "xs")}</div>
       </div></div>`;
  const refreshAllBtn = list.length
    ? `<button class="abtn xs quota-refresh-all${anyLoading ? " is-spinning" : ""}" id="quotaRefreshAllBtn" data-act="quotaRefreshAll" type="button"${anyLoading ? " disabled" : ""}>${QUOTA_ICO_REFRESH}<span>全部刷新</span></button>`
    : "";
  return `<div class="sec" id="quotaSec">
    <div class="sec-head">
      <div class="quota-sec-title">
        <span class="sec-h">提供商额度</span>
      </div>
      <div class="quota-head-meta">
        <span class="quota-updated" title="最近采集" id="quotaLastUpdated">${esc(timeText)}</span>
        ${refreshAllBtn}
      </div>
    </div>
    ${list.length ? `<div class="quota-summary-bar"><div class="quota-summary" id="quotaSummary">${summaryHtml}</div></div>` : ""}
    ${bodyHtml}
  </div>`;
}
function syncProviderQuotaRow(pid) {
  const rowEl = Array.from(document.querySelectorAll(".quota-row")).find(el => el.dataset.quotaRow === pid) || null;
  const idx = (S.providers || []).findIndex((p, i) => quotaProviderId(p, i) === pid);
  const p = idx >= 0 ? S.providers[idx] : null;
  const strip = document.querySelector(".qd-status-strip");
  if (p && strip?.dataset.quotaPid === pid) {
    const info = quotaDisplayFor(p, pid);
    const records = strip.parentElement.querySelector(".qd-models");
    if (records && !quotaLoadingIds.has(pid)) {
      const expanded = records.querySelector("details")
        ? new Set(Array.from(records.querySelectorAll("details[open]"), el => el.dataset.model))
        : null;
      records.innerHTML = quotaModelDetails(S.providerQuotas?.[pid] || {}, expanded);
    }
    const value = strip.querySelector(".qd-status-val");
    value.className = "qd-status-val " + info.headCls;
    value.textContent = info.headline;
    value.title = info.detailTitle || info.detail || "";
    strip.querySelector(".quota-status-dot").className = "dot-s " + info.dotCls + " quota-status-dot";
    const button = strip.querySelector('[data-act="quotaRefreshOne"]');
    if (button) {
      button.disabled = quotaLoadingIds.has(pid);
      button.querySelector("span").textContent = quotaRefreshLabel(S.providerQuotas?.[pid]);
    }
    const login = strip.querySelector('[data-act="quotaLogin"]');
    if (login) login.textContent = info.loginLabel;
    const badge = strip.querySelector(".qd-cookie-badge");
    if (badge) badge.lastChild.textContent = quotaCookieLabel(S.providerQuotas?.[pid] || {});
  }
  if (rowEl && p) {
    const d = quotaDisplayFor(p, pid);
    const isLoading = quotaLoadingIds.has(pid);
    const brand = quotaBrandMeta(p, d.isQuiet);
    rowEl.classList.toggle("is-disabled", p.enabled === false);
    rowEl.classList.toggle("is-error", d.rowStateCls === "is-error");
    rowEl.classList.toggle("is-local", d.rowStateCls === "is-local");
    rowEl.classList.toggle("is-loading", isLoading);
    rowEl.title = d.detailTitle || d.detail || quotaHostLabel(p);
    const avatarEl = rowEl.querySelector("[data-quota-avatar]");
    if (avatarEl) {
      avatarEl.className = `quota-avatar ${brand.tone}${brand.isLatin ? " is-latin" : ""}`;
      avatarEl.textContent = brand.glyph;
    }
    const dotEl = rowEl.querySelector("[data-quota-dot]");
    if (dotEl) dotEl.className = `dot-s ${d.dotCls} quota-status-dot`;
    const headEl = rowEl.querySelector("[data-quota-headline]");
    if (headEl) {
      headEl.className = `quota-headline ${d.headCls}`;
      headEl.textContent = d.headline;
    }
    const subEl = rowEl.querySelector("[data-quota-sub]");
    const tagEl = rowEl.querySelector("[data-quota-tag]");
    if (tagEl) {
      tagEl.className = `quota-tag${d.tagCls ? " " + d.tagCls : ""}`;
      tagEl.textContent = d.tag || "";
      tagEl.style.visibility = d.tag ? "visible" : "hidden";
    }
    const barEl = rowEl.querySelector("[data-quota-bar]");
    const fillEl = rowEl.querySelector("[data-quota-bar-fill]");
    if (barEl && fillEl) {
      if (d.barPct === null) {
        barEl.style.visibility = "hidden";
      } else {
        barEl.style.visibility = "visible";
        fillEl.className = `quota-bar-fill ${d.barCls}`;
        fillEl.style.width = `${d.barPct.toFixed(1)}%`;
      }
    }
    if (subEl) subEl.style.visibility = (d.tag || d.barPct !== null) ? "visible" : "hidden";
    const detailEl = rowEl.querySelector("[data-quota-detail]");
    if (detailEl) {
      detailEl.innerHTML = renderQuotaDetailHtml(d);
      detailEl.title = d.detailTitle || d.detail;
    }
    const consoleBtn = rowEl.querySelector('[data-act="quotaConsole"]');
    if (consoleBtn) {
      consoleBtn.dataset.url = d.consoleUrl || "";
      consoleBtn.classList.toggle("is-placeholder", !d.consoleUrl);
    }
    const loginBtn = rowEl.querySelector('[data-act="quotaLogin"]');
    if (loginBtn) {
      loginBtn.className = [
        "quota-pill-btn",
        d.showLoginBtn ? "" : "is-hidden",
      ].filter(Boolean).join(" ");
      loginBtn.textContent = d.loginLabel;
      loginBtn.disabled = p.enabled === false;
    }
    const refreshBtn = rowEl.querySelector('[data-act="quotaRefreshOne"]');
    if (refreshBtn) {
      refreshBtn.title = quotaRefreshLabel(S.providerQuotas?.[pid]);
      refreshBtn.setAttribute("aria-label", refreshBtn.title);
    }
    if (refreshBtn) {
      refreshBtn.disabled = isLoading || p.enabled === false;
      refreshBtn.classList.toggle("is-spinning", isLoading);
    }
  }
  const list = Array.isArray(S.providers) ? S.providers : [];
  const sumEl = document.getElementById("quotaSummary");
  if (sumEl) sumEl.innerHTML = buildQuotaSummaryHtml(list);
  const tsEl = document.getElementById("quotaLastUpdated");
  if (tsEl) {
    const latest = quotaLatestCheckedAt();
    tsEl.textContent = latest ? quotaFormatTime(latest) : "";
  }
  const allBtn = document.getElementById("quotaRefreshAllBtn");
  if (allBtn) {
    allBtn.disabled = quotaLoadingIds.size > 0;
    allBtn.classList.toggle("is-spinning", allBtn.disabled);
  }
  applyQuotaFilterVisibility();
}
function markQuotaPending(pid, seq) {
  quotaLatestSeqByPid.set(pid, seq);
  quotaLatestRefreshAtByPid.set(pid, Date.now());
  quotaLoadingIds.add(pid);
  syncProviderQuotaRow(pid);
  // A cancelled worker or a lost bridge message should never leave the row disabled.
  setTimeout(() => {
    if (!S.quotaEnabled || !quotaLoadingIds.has(pid) || quotaLatestSeqByPid.get(pid) !== seq) return;
    quotaLoadingIds.delete(pid);
    const previous = S.providerQuotas?.[pid] || {};
    if (!S.providerQuotas) S.providerQuotas = {};
    S.providerQuotas[pid] = {
      providerId: pid, status: "error", headline: "查询超时", detail: "请稍后刷新重试",
      checkedAt: Date.now() / 1000, transient: true, consoleUrl: previous.consoleUrl,
      cookieMeta: previous.cookieMeta, budget: previous.budget, customEndpoint: previous.customEndpoint,
    };
    syncProviderQuotaRow(pid);
  }, 45000);
}
function triggerQuotaRefreshOne(pid, force = true) {
  if (!pid || !IS_EMBEDDED || !S.quotaEnabled) return;
  const seq = ++quotaReqSeq;
  const reqId = `q_${seq}`;
  markQuotaPending(pid, seq);
  bridgeCall("refreshProviderQuota", pid, !!force, reqId);
}
function triggerQuotaRefreshAll(force = true) {
  if (!S.quotaEnabled) return;
  const list = Array.isArray(S.providers) ? S.providers : [];
  if (!list.length || !IS_EMBEDDED) return;
  const seq = ++quotaReqSeq;
  const reqId = `qall_${seq}`;
  list.forEach((p, i) => {
    if (!force && p.enabled === false) return;
    const pid = quotaProviderId(p, i);
    markQuotaPending(pid, seq);
  });
  bridgeCall("refreshAllProviderQuotas", !!force, reqId);
}
function isQuotaStale(q, nowSec) {
  if (!q) return true;
  const st = String(q.status || "idle");
  if (st === "idle") return true;
  if (q.source === "cookie_snapshot") return true;
  const checkedAt = Number(q.checkedAt || 0);
  if (st === "ok" || st === "window" || st === "local_budget") {
    return !checkedAt || (nowSec - checkedAt) > 60;
  }
  if (st === "error" && q.transient) {
    return !checkedAt || (nowSec - checkedAt) > 30;
  }
  return false;
}
function maybeAutoRefreshQuotas() {
  if (!IS_EMBEDDED || !S.quotaEnabled) return;
  const nowMs = Date.now();
  const nowSec = nowMs / 1000;
  const list = Array.isArray(S.providers) ? S.providers : [];
  if (!list.length) return;
  list.forEach((p, i) => {
    if (p.enabled === false) return;
    const pid = quotaProviderId(p, i);
    if (quotaLoadingIds.has(pid)) return;
    const lastTry = quotaAutoRefreshByPid.get(pid) || 0;
    if (nowMs - lastTry < 60000) return;
    const q = S.providerQuotas && S.providerQuotas[pid];
    if (!isQuotaStale(q, nowSec)) return;
    quotaAutoRefreshByPid.set(pid, nowMs);
    triggerQuotaRefreshOne(pid, false);
  });
}
function quotaCookieLabel(q) {
  const cm = q.cookieMeta || {};
  if (q.syncIssue) return q.syncIssue === "login" ? "需要登录" : "上次余额";
  return q.headline === "登录已过期" ? "登录已过期" : cm.hasAutoRecipes ? "已选字段" : cm.hasSnapshot ? "已存快照" : "已保存登录";
}
function quotaModelDetails(q, expanded = null) {
  const rows = Array.isArray(q.quotaRecords) ? q.quotaRecords : [];
  if (!rows.length && q.scope !== "Token Plan") return "";
  const groups = new Map();
  rows.forEach((row, i) => {
    if (!groups.has(row.model)) groups.set(row.model, []);
    groups.get(row.model).push({...row, selected: i === q.selectedRecord});
  });
  const fmt = n => Number(n).toLocaleString("en-US");
  const plan = q.unit === "credits" && q.scope === "Token Plan";
  const activeModel = plan ? null : (rows[q.selectedRecord]?.model ?? rows[0].model);
  const cards = Array.from(groups, ([name, items]) => {
    const open = expanded ? expanded.has(name) : name === activeModel;
    const entries = items.map(r => {
      const dates = [r.received && r.received + " 领取", r.expiry && r.expiry + " 到期"].filter(Boolean);
      const total = Number.isFinite(r.total) ? " / " + fmt(r.total) : "";
      return `<div class="qd-grant">${r.selected ? "<b>本提供商已选</b>" : ""}剩余 ${fmt(r.remaining)}${total} tok
        ${dates.length ? "<small>" + esc(dates.join(" · ")) + "</small>" : ""}</div>`;
    }).join("");
    return `<details data-model="${esc(name)}" ${open ? "open" : ""}><summary><span>${items.length} 条</span>${esc(name)}</summary>${entries}</details>`;
  });
  const credits = n => n.toLocaleString("en-US", {minimumFractionDigits:2, maximumFractionDigits:2});
  const summary = plan && Number.isFinite(q.total) && Number.isFinite(q.used)
    ? '<div class="qd-plan"><span>套餐总额 ' + credits(q.total) + ' Credits</span><span>已用 ' + credits(q.used) + ' Credits</span></div>'
    : "";
  const hint = plan
    ? (rows.length ? "免费额度快照（" + esc(quotaFormatTime(q.freeCapturedAt) || "时间未知") + "）· 不计入套餐" : "当前显示套餐积分，未绑定免费额度。")
    : q.source === "cookie_snapshot"
    ? "点「重选额度」管理定时同步。开启后每分钟更新，下次启动自动恢复。"
    : "账号内可见额度 · 点击模型查看明细。重选额度仅改变本地显示。";
  const warning = q.syncIssue ? '<div class="qd-grant">' + esc(q.refreshWarning) + '</div>' : "";
  return warning + summary + '<div class="qd-card-sub">' + hint + '</div>' + cards.join("");
}
function openProviderQuotaDialog(pid) {
  if (!S.quotaEnabled) return;
  const idx = (S.providers || []).findIndex((p, i) => quotaProviderId(p, i) === pid);
  const p = idx >= 0 ? S.providers[idx] : null;
  if (!p) return;
  const q = (S.providerQuotas && S.providerQuotas[pid]) || {};
  const b = q.budget || {};
  const c = q.customEndpoint || {};
  const cm = q.cookieMeta || {};
  const hasCookieAuth = Boolean(cm.hasCookie || cm.hasSnapshot);
  const customCur = c.currency != null ? String(c.currency) : "USD";
  const extraCurOpt = (customCur !== "USD" && customCur !== "CNY" && customCur !== "")
    ? `<option value="${esc(customCur)}" selected>${esc(customCur)}</option>`
    : "";
  const footerBtns = [
    { label: "清除设置", cls: "danger", onClick(d) {
      if (!IS_EMBEDDED) { d.close(); return; }
      bridgeInvokeJson("saveProviderQuotaConfig", [JSON.stringify({ providerId: pid, budget: null, customEndpoint: null })], res => {
        if (res?.ok) {
          quotaAutoRefreshByPid.delete(pid);
          if (res.providerQuotas) S.providerQuotas = res.providerQuotas;
          d.close();
          syncProviderQuotaRow(pid);
          if (p.enabled !== false) triggerQuotaRefreshOne(pid, true);
          showToast("已清除自定义额度设置", "ok");
        } else {
          d.err(res?.error || "清除失败");
        }
      });
    }},
  ];
  if (hasCookieAuth) {
    let clearArmedUntil = 0;
    footerBtns.push({ label: "清除登录", cls: "danger", onClick(d) {
      if (Date.now() > clearArmedUntil) {
        clearArmedUntil = Date.now() + 5000;
        d.err("会移除本账号的登录状态和已选额度。请在 5 秒内再次点击「清除登录」确认。");
        return;
      }
      clearArmedUntil = 0;
      if (!IS_EMBEDDED) { d.close(); return; }
      bridgeInvokeJson("clearQuotaLogin", [pid], res => {
        if (res?.ok) {
          quotaAutoRefreshByPid.delete(pid);
          if (res.providerQuotas) S.providerQuotas = res.providerQuotas;
          d.close();
          syncProviderQuotaRow(pid);
          if (p.enabled !== false) triggerQuotaRefreshOne(pid, true);
          showToast("已清除登录状态和已选额度", "ok");
        } else {
          d.err(res?.error || "清除失败");
        }
      });
    }});
  }
  footerBtns.push(
    { stretch: true },
    { label: "取消", cls: "ghost", close: true },
    { label: "保存并刷新", cls: "primary", onClick(d) {
      const limitRaw = (document.getElementById("qdBudgetLimit")?.value || "").trim();
      const customUrl = (document.getElementById("qdCustomUrl")?.value || "").trim();
      const payload = { providerId: pid };
      if (limitRaw) {
        const num = Number(limitRaw);
        if (!Number.isFinite(num) || num <= 0) {
          d.err("本地预算必须是大于 0 的数字");
          return;
        }
        payload.budget = {
          limit: num,
          unit: document.getElementById("qdBudgetUnit")?.value || "tokens",
          period: document.getElementById("qdBudgetPeriod")?.value || "month",
        };
      } else {
        payload.budget = null;
      }
      if (customUrl) {
        payload.customEndpoint = {
          url: customUrl,
          jsonPath: (document.getElementById("qdCustomPath")?.value || "").trim() || "data.balance",
          currency: document.getElementById("qdCustomCurrency")?.value ?? "USD",
          header: (document.getElementById("qdCustomHeader")?.value || "").trim() || "Authorization",
          prefix: document.getElementById("qdCustomPrefix")?.value ?? "Bearer ",
        };
      } else {
        payload.customEndpoint = null;
      }
      if (!IS_EMBEDDED) { d.close(); return; }
      bridgeInvokeJson("saveProviderQuotaConfig", [JSON.stringify(payload)], res => {
        if (res?.ok) {
          quotaAutoRefreshByPid.delete(pid);
          if (res.providerQuotas) S.providerQuotas = res.providerQuotas;
          d.close();
          syncProviderQuotaRow(pid);
          if (p.enabled !== false) triggerQuotaRefreshOne(pid, true);
          showToast("额度设置已保存", "ok");
        } else {
          d.err(res?.error || "保存失败");
        }
      });
    }},
  );
  const dInfo = quotaDisplayFor(p, pid);
  const brand = quotaBrandMeta(p, dInfo.isQuiet);
  const host = quotaHostLabel(p);
  const cookieBadgeHtml = hasCookieAuth
    ? `<span class="qd-cookie-badge"><span class="dot-s"></span>${quotaCookieLabel(q)}</span>`
    : "";
  const refreshShortcutHtml = p.enabled !== false
    ? `<button class="abtn xs" type="button" data-act="quotaRefreshOne" data-pid="${esc(pid)}"${quotaLoadingIds.has(pid) ? " disabled" : ""}>${QUOTA_ICO_REFRESH}<span>${quotaRefreshLabel(q)}</span></button>`
    : "";
  const consoleShortcutHtml = dInfo.consoleUrl
    ? `<button class="abtn xs" type="button" data-act="quotaConsole" data-url="${esc(dInfo.consoleUrl)}" title="打开控制台">${QUOTA_ICO_EXT}<span>打开控制台</span></button>`
    : "";
  const loginShortcutHtml = p.enabled !== false
    ? `<button class="abtn xs" type="button" data-act="quotaLogin" data-pid="${esc(pid)}">${esc(dInfo.loginLabel)}</button>`
    : "";
  const hasQuickActions = Boolean(refreshShortcutHtml || consoleShortcutHtml || loginShortcutHtml);
  openDialog({
    title: `额度设置 · ${p.name}`,
    hint: "可设置本地预算或自定义接口。手动选择的额度优先展示，清除登录后恢复默认查询。",
    width: 520,
    body: `
      <div class="qd-status-strip" data-quota-pid="${esc(pid)}">
        <div class="qd-status-top">
          <div class="qd-status-left">
            <div class="quota-avatar-wrap">
              <span class="quota-avatar ${brand.tone}${brand.isLatin ? " is-latin" : ""}" aria-hidden="true">${esc(brand.glyph)}</span>
              <span class="dot-s ${dInfo.dotCls} quota-status-dot"></span>
            </div>
            <div class="qd-status-meta">
              <div style="display:flex;align-items:center;gap:6px;min-width:0">
                <span class="quota-name">${esc(p.name || host)}</span>
                ${cookieBadgeHtml}
              </div>
              <span class="qd-status-host">${esc(host)}</span>
            </div>
          </div>
          <span class="qd-status-val ${dInfo.headCls}">${esc(dInfo.headline)}</span>
        </div>
        ${hasQuickActions ? `<div class="qd-status-actions">${refreshShortcutHtml}${loginShortcutHtml}${consoleShortcutHtml}</div>` : ""}
      </div>
      <div class="qd-models">${quotaModelDetails(q)}</div>

      <div class="qd-card">
        <div class="qd-card-head">
          <span class="qd-card-title">${QUOTA_ICO_BUDGET}<span>本地预算</span></span>
          <span class="qd-card-sub">留空表示不启用</span>
        </div>
        <div class="qd-card-sub">基于本地已采集的项目用量统计剩余额度，适合未开放余额 API 的提供商。</div>
        <div class="qd-budget-grid" style="margin-top:2px">
          <div>
            <div class="qd-field-label">预算上限</div>
            <input type="text" id="qdBudgetLimit" value="${esc(b.limit != null ? String(b.limit) : "")}" placeholder="例如 5000000 或 50" />
          </div>
          <div>
            <div class="qd-field-label">单位</div>
            <select class="quota-select" id="qdBudgetUnit">
              <option value="tokens"${(b.unit || "tokens") === "tokens" ? " selected" : ""}>Tokens</option>
              <option value="cny"${b.unit === "cny" ? " selected" : ""}>CNY (¥)</option>
              <option value="usd"${b.unit === "usd" ? " selected" : ""}>USD ($)</option>
            </select>
          </div>
          <div>
            <div class="qd-field-label">周期</div>
            <select class="quota-select" id="qdBudgetPeriod">
              <option value="month"${(b.period || "month") === "month" ? " selected" : ""}>本月</option>
              <option value="total"${b.period === "total" ? " selected" : ""}>累计</option>
            </select>
          </div>
        </div>
      </div>

      <details class="qd-adv"${c.url ? " open" : ""}>
        <summary>
          <span class="qd-card-title">${QUOTA_ICO_ENDPOINT}<span>高级：自定义余额查询接口</span></span>
          <span style="display:inline-flex;align-items:center;gap:6px">
            <span class="qd-card-sub">${c.url ? "已配置" : "可选"}</span>
            <svg class="qd-adv-chevron" viewBox="0 0 16 16" fill="none"><path d="M6 4l4 4-4 4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
          </span>
        </summary>
        <div class="qd-adv-body">
          <div class="qd-card-sub">仅在官方接口与控制台自动抓取均不可用时填写，优先于自动探测。</div>
          <div>
            <div class="qd-field-label">接口地址</div>
            <input type="text" id="qdCustomUrl" class="mono" value="${esc(c.url || "")}" placeholder="https://example.com/api/balance" />
          </div>
          <div class="qd-grid-2">
            <div>
              <div class="qd-field-label">JSON 字段路径</div>
              <input type="text" id="qdCustomPath" class="mono" value="${esc(c.jsonPath || "data.balance")}" placeholder="data.balance" />
            </div>
            <div>
              <div class="qd-field-label">币种</div>
              <select class="quota-select" id="qdCustomCurrency">
                <option value="USD"${customCur === "USD" ? " selected" : ""}>USD ($)</option>
                <option value="CNY"${customCur === "CNY" ? " selected" : ""}>CNY (¥)</option>
                <option value=""${customCur === "" ? " selected" : ""}>纯数值</option>
                ${extraCurOpt}
              </select>
            </div>
          </div>
          <div class="qd-grid-2">
            <div>
              <div class="qd-field-label">鉴权请求头</div>
              <input type="text" id="qdCustomHeader" class="mono" value="${esc(c.header || "Authorization")}" placeholder="Authorization" />
            </div>
            <div>
              <div class="qd-field-label">值前缀</div>
              <input type="text" id="qdCustomPrefix" class="mono" value="${esc(c.prefix != null ? c.prefix : "Bearer ")}" placeholder="Bearer " />
            </div>
          </div>
        </div>
      </details>
    `,
    footer: footerBtns,
  });
}

function buildAccount() { return `<div class="page" data-cat="account">${buildAccountInner()}</div>`; }

const CATEGORY_BUILDERS = {
  general: buildGeneralInner,
  appearance: buildAppearanceInner,
  shortcuts: buildShortcutsInner,
  memory: buildMemoryInner,
  models: buildModelsInner,
  tools: buildToolsInner,
  mcp: buildMcpInner,
  permissions: buildPermissionsInner,
  system: buildSystemInner,
  account: buildAccountInner,
};

