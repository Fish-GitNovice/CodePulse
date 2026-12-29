function closePickerModal() {
  const layer = $("#pickerLayer");
  if (!layer) return;
  layer.classList.remove("show");
  layer.innerHTML = "";
}

function openModelPickerModal(candidates, alreadySelectedIds, onConfirm) {
  const layer = $("#pickerLayer");
  if (!layer || !candidates.length) return;
  const items = candidates.map(c => (typeof c === "string"
    ? { id: c, defaultLabel: c, checked: true }
    : { ...c, defaultLabel: c.defaultLabel || c.id, checked: true }));
  let query = "";

  layer.innerHTML = `<div class="dlg dlg-pk" role="dialog" aria-modal="true">
    <div class="pk-head">
      <div class="dlg-title">选择要添加的模型</div>
      <button class="tb-btn" id="pkClose" aria-label="关闭">×</button>
    </div>
    <div class="dlg-hint" style="margin:0">勾选要添加的模型。</div>
    <div class="pk-ctrl">
      <input type="text" class="pe-input sm" id="pkSearch" placeholder="搜索模型" autocomplete="off">
      <button class="qbtn" id="pkToggleAll" type="button">取消全选</button>
    </div>
    <div class="pk-list" id="pkList"></div>
    <div class="pk-foot">
      <span class="pk-count" id="pkCount"></span>
      <div style="display:flex;gap:8px">
        <button class="abtn ghost" id="pkCancel" type="button">取消</button>
        <button class="abtn primary" id="pkAccept" type="button">添加所选</button>
      </div>
    </div>
  </div>`;
  layer.classList.add("show");

  const getVisible = () => {
    const q = query.trim().toLowerCase();
    return q ? items.filter(it => it.id.toLowerCase().includes(q) || it.defaultLabel.toLowerCase().includes(q)) : items;
  };
  const renderList = () => {
    const vis = getVisible();
    const listEl = $("#pkList");
    if (!vis.length) {
      listEl.innerHTML = `<div style="padding:20px;text-align:center;font-size:12px;color:var(--faint)">没有匹配的模型</div>`;
    } else {
      listEl.innerHTML = vis.map(it => {
        const idx = items.indexOf(it);
        const showSub = it.defaultLabel && it.defaultLabel !== it.id;
        return `<label class="pk-item" data-pk-idx="${idx}">
          <input type="checkbox" data-pk-cb="${idx}" ${it.checked ? "checked" : ""}>
          <span class="pk-item-copy">
            <span class="pk-item-name">${esc(it.defaultLabel || it.id)}</span>
            ${showSub ? `<span class="pk-item-id">${esc(it.id)}</span>` : ""}
          </span>
        </label>`;
      }).join("");
    }
    syncCount();
  };
  const syncCount = () => {
    const vis = getVisible();
    const visChecked = vis.filter(it => it.checked).length;
    const total = items.length;
    const chosen = items.filter(it => it.checked).length;
    $("#pkToggleAll").textContent = visChecked ? "取消全选" : "全选";
    $("#pkCount").textContent = vis.length === total
      ? `已选 ${chosen} / ${total}`
      : `已选 ${chosen} / ${total}（当前显示 ${visChecked} / ${vis.length}）`;
    $("#pkAccept").disabled = chosen === 0;
  };

  $("#pkList").addEventListener("change", e => {
    const cb = e.target.closest("[data-pk-cb]");
    if (!cb) return;
    items[+cb.dataset.pkCb].checked = cb.checked;
    syncCount();
  });
  $("#pkSearch").addEventListener("input", e => { query = e.target.value; renderList(); });
  $("#pkToggleAll").onclick = () => {
    const vis = getVisible();
    const allChecked = vis.length > 0 && vis.every(it => it.checked);
    vis.forEach(it => { it.checked = !allChecked; });
    renderList();
  };
  $("#pkClose").onclick = closePickerModal;
  $("#pkCancel").onclick = closePickerModal;
  $("#pkAccept").onclick = () => {
    const chosen = items.filter(it => it.checked);
    closePickerModal();
    if (typeof onConfirm === "function") onConfirm(chosen);
  };
  layer.onclick = e => { if (e.target === layer) closePickerModal(); };
  renderList();
  $("#pkSearch")?.focus();
}

function peIsLoopbackUrl(rawUrl) {
  try {
    const u = new URL(String(rawUrl || "").trim());
    return ["localhost", "127.0.0.1", "::1", "[::1]"].includes(u.hostname.toLowerCase());
  } catch (_) {
    return /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(?:\/|$)/i.test(String(rawUrl || "").trim());
  }
}

function providerDialog(existing) {
  if (recordingShortcutId) { recordingShortcutId = null; renderCategory("shortcuts"); }
  closeComboPopup();
  closePePopups();
  lastFocusedBeforeModal = document.activeElement;

  const catalog = (S.providerCatalog && Array.isArray(S.providerCatalog.groups) && S.providerCatalog.groups.length)
    ? S.providerCatalog : FALLBACK_PROVIDER_CATALOG;
  const allPresets = catalog.groups.flatMap(g => g.items || []);
  const findPreset = k => allPresets.find(x => x.key === k) || null;
  const firstPresetKey = allPresets[0]?.key || "";

  const isEdit = !!existing;
  const p = existing || {};
  const editIdx = isEdit ? S.providers.indexOf(p) : -1;
  const initPresetKey = isEdit ? (p.providerKey || "") : firstPresetKey;
  const initMode = (isEdit && !initPresetKey) ? "custom" : "preset";

  const makeModelEntry = (raw, presetKey, protocol) => {
    const preset = findPreset(presetKey);
    const id = typeof raw === "string" ? raw : (raw.id || "");
    const foundSugg = preset?.suggestedModels?.find(s => s.id === id);
    const defLabel = (typeof raw === "object" && raw.defaultLabel) || foundSugg?.defaultLabel || id;
    const baseCaps = (typeof raw === "object" && Array.isArray(raw.capabilities) && raw.capabilities.length)
      ? raw.capabilities
      : (foundSugg?.capabilities || (protocol === "anthropic" ? ["tool_use", "vision", "thinking", "prompt_cache", "streaming"] : (protocol === "openai" ? ["tool_use", "vision", "thinking", "streaming"] : ["tool_use", "streaming"])));
    const cw = (typeof raw === "object" && raw.contextWindow !== undefined) ? String(raw.contextWindow) : (foundSugg?.contextWindow || "");
    const mo = (typeof raw === "object" && raw.maxOutputTokens !== undefined) ? String(raw.maxOutputTokens) : (foundSugg?.maxOutputTokens || "");
    const vis = (typeof raw === "object" && raw.vision !== undefined) ? !!raw.vision : baseCaps.includes("vision");
    const thk = (typeof raw === "object" && raw.thinking !== undefined) ? !!raw.thinking : baseCaps.includes("thinking");
    const rd = (typeof raw === "object" && typeof raw.reasoningDialect === "string") ? raw.reasoningDialect : "";
    const reff = (typeof raw === "object" && Array.isArray(raw.reasoningEfforts)) ? [...raw.reasoningEfforts] : [];
    const rInf = (typeof raw === "object" && raw.reasoningInferred !== undefined) ? !!raw.reasoningInferred : !!foundSugg?.reasoningInferred;
    return {
      id,
      label: (typeof raw === "object" && raw.label) ? raw.label : "",
      defaultLabel: defLabel,
      contextWindow: cw,
      maxOutputTokens: mo,
      vision: vis,
      thinking: thk,
      reasoningInferred: rInf,
      reasoningDialect: rd,
      reasoningEfforts: reff,
      baseContextWindow: cw,
      baseMaxOutputTokens: mo,
      baseVision: vis,
      baseThinking: thk,
      baseReasoningDialect: rd,
      baseReasoningEfforts: [...reff],
      capabilities: baseCaps,
      detailText: (typeof raw === "object" && raw.detailText) || foundSugg?.detailText || "该模型没有内置元数据，能力按协议默认值推断。",
      expanded: false,
    };
  };

  const initPreset = findPreset(initPresetKey);
  const initProtocol = isEdit ? (p.protocol || initPreset?.protocol || "openai-compat") : (initPreset?.protocol || "openai-compat");
  const initUrl = isEdit ? (p.url || "") : (initPreset?.baseUrl || "");
  const initRawKey = isEdit ? String(p.apiKey || "").trim() : "";
  const initHasMaskedKey = isEdit && initRawKey.includes("•");
  const initModels = isEdit
    ? ((Array.isArray(p.modelDetails) && p.modelDetails.length)
        ? p.modelDetails.map(md => makeModelEntry(md, initPresetKey, initProtocol))
        : (p.models || []).filter(m => m && m !== "auto-fetched").map(m => makeModelEntry(m, initPresetKey, initProtocol)))
    : [];

  const st = {
    mode: initMode,
    presetKey: initMode === "preset" ? (initPresetKey || firstPresetKey) : "",
    lastPresetKey: initPresetKey || firstPresetKey,
    providerId: isEdit ? (p.id || "") : "",
    displayName: isEdit ? (p.name || "") : (initPreset?.label || ""),
    url: initUrl,
    protocol: initProtocol,
    apiKey: initHasMaskedKey ? "" : initRawKey,
    savedKeyMask: initHasMaskedKey ? initRawKey : "",
    savedOriginUrl: isEdit ? initUrl : "",
    savedOriginProto: isEdit ? initProtocol : "",
    savedOriginPresetKey: isEdit ? initPresetKey : "",
    showKey: false,
    customOpen: initMode === "custom" || (!!initPreset && !!initUrl && initUrl.replace(/\/$/, "") !== (initPreset.baseUrl || "").replace(/\/$/, "")),
    models: initModels,
    modelInput: "",
    fetchedCatalog: [],
    catalogUnavailable: false,
    catalogHint: "",
    catalogHintTone: "",
    fetching: false,
    probing: false,
    statusText: "",
    statusTone: "",
    capOverrides: {},
    reasoningEfforts: isEdit && Array.isArray(p.reasoningEfforts) ? [...p.reasoningEfforts] : [],
    useCustomProtocol: isEdit ? !!p.useCustomProtocol : false,
    advancedChanged: false,
    drafts: {},
    savedModelIds: new Set(initModels.map(m => m.id)),
  };

  const curPreset = () => (st.mode === "preset" ? findPreset(st.presetKey) : null);
  const curProtocol = () => (curPreset()?.protocol || st.protocol || "openai-compat");
  const apiKeyRequired = () => {
    const pr = curPreset();
    return pr ? !!pr.apiKeyRequired : !peIsLoopbackUrl(st.url);
  };
  const sameSavedOrigin = () => {
    if (!isEdit || !st.savedKeyMask || st.mode !== initMode) return false;
    if (st.mode === "preset" && st.presetKey !== st.savedOriginPresetKey) return false;
    if (curProtocol() !== st.savedOriginProto) return false;
    const pr = curPreset();
    const prevTarget = (st.savedOriginUrl || (initPreset?.baseUrl || "")).trim();
    const currTarget = (st.url || (pr?.baseUrl || "")).trim();
    if (!prevTarget && !currTarget) return st.presetKey === st.savedOriginPresetKey;
    if (!prevTarget || !currTarget) return false;
    try {
      const a = new URL(prevTarget);
      const b = new URL(currTarget);
      return a.origin.toLowerCase() === b.origin.toLowerCase();
    } catch (_) {
      return false;
    }
  };
  const getKeyPlaceholder = () => {
    const pr = curPreset();
    if (st.savedKeyMask) {
      return sameSavedOrigin()
        ? `已保存（${st.savedKeyMask}），留空沿用，填写即替换`
        : "连接地址或协议已变更，请重新填写完整 API Key";
    }
    if (pr && pr.apiKeyRequired && pr.apiKeyEnv) return `留空使用环境变量 ${pr.apiKeyEnv}`;
    return pr ? "本地服务可留空" : "输入你的 API Key";
  };
  const showAdvanced = () => {
    const pr = curPreset();
    if (!pr) return true;
    return pr.advancedMode !== "hidden" && !!pr.showCapabilities;
  };
  const getCandidates = () => {
    const pr = curPreset();
    if (st.fetchedCatalog.length) return st.fetchedCatalog;
    if (pr && pr.modelInputMode !== "input" && Array.isArray(pr.suggestedModels)) return pr.suggestedModels;
    return [];
  };
  const knownModelSet = () => {
    if (st.catalogUnavailable) return new Set();
    const known = new Set();
    const pr = curPreset();
    if (pr && (st.url || "").trim().replace(/\/$/, "") === (pr.baseUrl || "").trim().replace(/\/$/, "")) {
      (pr.suggestedModels || []).forEach(s => known.add(s.id));
    }
    st.fetchedCatalog.forEach(c => known.add(c.id));
    if (!known.size) return new Set();
    st.savedModelIds.forEach(id => known.add(id));
    return known;
  };

  const saveDraft = key => {
    st.drafts[key] = {
      providerId: st.providerId, displayName: st.displayName, apiKey: st.apiKey,
      url: st.url, protocol: st.protocol, models: st.models.map(m => ({ ...m })),
      modelInput: st.modelInput, fetchedCatalog: [...st.fetchedCatalog],
      catalogUnavailable: st.catalogUnavailable, capOverrides: { ...st.capOverrides },
      reasoningEfforts: [...st.reasoningEfforts], useCustomProtocol: st.useCustomProtocol,
      advancedChanged: st.advancedChanged,
    };
  };
  const applyPresetOrCustom = (nextKey) => {
    const pr = nextKey ? findPreset(nextKey) : null;
    const saved = st.drafts[nextKey];
    if (saved) {
      Object.assign(st, {
        providerId: saved.providerId, displayName: saved.displayName, apiKey: saved.apiKey,
        url: saved.url, protocol: saved.protocol, models: saved.models.map(m => ({ ...m })),
        modelInput: saved.modelInput, fetchedCatalog: [...saved.fetchedCatalog],
        catalogUnavailable: saved.catalogUnavailable, capOverrides: { ...saved.capOverrides },
        reasoningEfforts: [...saved.reasoningEfforts], useCustomProtocol: saved.useCustomProtocol,
        advancedChanged: saved.advancedChanged,
      });
    } else {
      st.providerId = "";
      st.displayName = pr ? pr.label : "";
      st.apiKey = "";
      st.url = pr ? (pr.baseUrl || "") : "";
      st.protocol = pr ? pr.protocol : "openai-compat";
      st.models = [];
      st.modelInput = "";
      st.fetchedCatalog = [];
      st.catalogUnavailable = false;
      st.capOverrides = {};
      st.reasoningEfforts = [];
      st.useCustomProtocol = false;
      st.advancedChanged = false;
    }
    st.customOpen = !pr || (!!st.url && st.url.replace(/\/$/, "") !== (pr.baseUrl || "").replace(/\/$/, ""));
    st.catalogHint = "";
    st.statusText = "";
  };

  const layer = $("#dlgLayer");
  layer.innerHTML = `<div class="dlg dlg-pe" role="dialog" aria-modal="true">
    <div class="pe-head">
      <div class="pe-head-title">${isEdit ? "编辑模型提供商" : "添加模型提供商"}</div>
      <button class="tb-btn" id="peCloseBtn" aria-label="关闭">×</button>
    </div>
    <div class="pe-scroll" id="peScroll"></div>
    <div class="pe-foot">
      <button class="abtn ghost" id="peCancelBtn" type="button">取消</button>
      <button class="abtn primary" id="peSaveBtn" type="button"></button>
    </div>
  </div>`;
  layer.classList.add("show");

  const setStatus = (text, tone = "") => {
    st.statusText = text;
    st.statusTone = tone;
    const el = $("#peStatus");
    if (el) {
      el.textContent = text;
      el.className = `pe-status${tone ? " " + tone : ""}`;
      el.style.display = text ? "" : "none";
    }
  };

  const getKeyHint = () => {
    const pr = curPreset();
    const envName = pr?.apiKeyEnv || "";
    const envSet = !!pr?.apiKeyEnvSet;
    const typed = st.apiKey.trim();
    const req = apiKeyRequired();
    if (typed) {
      if (typed.includes("•")) {
        return {
          text: sameSavedOrigin()
            ? "检测到脱敏圆点（•），请清空后粘贴完整 API Key，或留空以沿用已保存密钥"
            : "检测到脱敏圆点（•），请清空后粘贴完整 API Key",
          warn: true,
        };
      }
      if (req && !typed.startsWith("$") && typed !== "local" && typed.length < 12) {
        return { text: `密钥仅 ${typed.length} 字符，看起来不太像完整 API Key，请确认是否粘贴完整`, warn: true };
      }
      if (req && !typed.startsWith("$") && typed !== "local") {
        return { text: "明文保存在本机配置中，也支持填写 ${环境变量名}", warn: false };
      }
      return { text: "", warn: false };
    }
    if (st.savedKeyMask) {
      if (sameSavedOrigin()) {
        return { text: `已保存密钥（${st.savedKeyMask}），留空将沿用原密钥；如需更换请直接粘贴新密钥`, warn: false };
      }
      if (req) {
        return { text: "连接地址或协议已变更，无法沿用原密钥，请重新填写完整 API Key", warn: true };
      }
    }
    if (pr && !pr.apiKeyRequired) return { text: "", warn: false };
    if (pr && envSet) return { text: `已检测到 ${envName}，可留空`, warn: false };
    if (pr && req && envName) return { text: `未检测到 ${envName}，请填写密钥`, warn: true };
    return { text: "", warn: false };
  };

  const getCatalogStateText = () => {
    const pr = curPreset();
    const suggIds = (pr?.suggestedModels || []).map(x => x.id);
    const selIds = st.models.map(m => m.id);
    if (st.fetchedCatalog.length) return `已从接口获取 ${st.fetchedCatalog.length} 个可用模型`;
    if (suggIds.length && selIds.length === suggIds.length && selIds.every((id, i) => id === suggIds[i])) {
      return "正在使用适配器默认模型";
    }
    if (st.models.length) return "已自定义模型目录";
    return "尚未添加模型";
  };

  const resolvedConnCaps = () => {
    const firstModel = st.models[0];
    if (firstModel && Array.isArray(firstModel.capabilities)) return new Set(firstModel.capabilities);
    const proto = curProtocol();
    if (proto === "anthropic") return new Set(["tool_use", "vision", "thinking", "prompt_cache", "streaming"]);
    if (proto === "openai") return new Set(["tool_use", "vision", "thinking", "streaming"]);
    return new Set(["tool_use", "streaming"]);
  };

  const addModelById = (rawId, preMeta = null) => {
    const id = String(rawId || "").trim();
    if (!id) {
      const cands = getCandidates();
      if (cands.length) {
        openModelPickerModal(cands, st.models.map(m => m.id), chosen => {
          const added = chosen.filter(c => !st.models.some(m => m.id === c.id));
          if (!added.length) { setStatus("所选模型已经在目录中。", "warn"); return; }
          added.forEach(c => st.models.push(makeModelEntry(c, st.presetKey, curProtocol())));
          setStatus(`已添加 ${added.length} 个模型。`, "ok");
          renderPeBody();
        });
        return true;
      }
      setStatus("请输入模型 ID。", "warn");
      return false;
    }
    if (st.models.some(m => m.id === id)) {
      setStatus("该模型已在目录中。", "warn");
      return false;
    }
    const known = knownModelSet();
    if (known.size && !known.has(id)) {
      setStatus(`模型“${id}”不在可用列表中，请从候选中选择，或点「获取可用模型」刷新目录。`, "warn");
      return false;
    }
    const candMeta = preMeta || getCandidates().find(c => c.id === id) || null;
    const entry = makeModelEntry(candMeta || id, st.presetKey, curProtocol());
    st.models.push(entry);
    st.modelInput = "";
    setStatus("");
    renderPeBody();
    if (IS_EMBEDDED && !candMeta) {
      bridgeInvokeJson("resolveModelMeta", [st.presetKey, curProtocol(), id], meta => {
        if (!meta || !$("#peScroll")) return;
        const target = st.models.find(m => m.id === id);
        if (!target) return;
        target.defaultLabel = meta.defaultLabel || target.defaultLabel;
        if (!target.contextWindow && meta.contextWindow) { target.contextWindow = meta.contextWindow; target.baseContextWindow = meta.contextWindow; }
        if (!target.maxOutputTokens && meta.maxOutputTokens) { target.maxOutputTokens = meta.maxOutputTokens; target.baseMaxOutputTokens = meta.maxOutputTokens; }
        target.capabilities = Array.isArray(meta.capabilities) ? meta.capabilities : target.capabilities;
        target.vision = !!meta.vision; target.baseVision = !!meta.vision;
        target.thinking = !!meta.thinking; target.baseThinking = !!meta.thinking;
        target.detailText = meta.detailText || target.detailText;
        renderPeBody();
      });
    }
    return true;
  };

  const runProbe = (specificModel = "") => {
    if (st.probing) return;
    if (st.apiKey.includes("•")) {
      setStatus("API 密钥包含脱敏圆点（•），请清空输入框后粘贴完整的 API Key，或留空沿用已保存密钥。", "fail");
      return;
    }
    const pr = curPreset();
    let model = specificModel || st.modelInput.trim() || st.models[0]?.id || pr?.suggestedModels?.[0]?.id || "";
    if (!model) { setStatus("请先填写模型名称，再测试连接。", "warn"); return; }
    st.probing = true;
    const proxyNote = S.proxy ? ` · 经由代理 ${S.proxy}` : "";
    setStatus(`正在测试 ${model}${proxyNote}…`, "");
    const btnTest = $("#peTestBtn");
    if (btnTest) { btnTest.disabled = true; btnTest.textContent = "测试中…"; }
    if (IS_EMBEDDED) {
      const reqId = `pe_probe_${++probeReqSeq}`;
      pendingProviderProbes.set(reqId, (ok, ms, msg) => {
        st.probing = false;
        const bt = $("#peTestBtn");
        if (bt) { bt.disabled = false; bt.textContent = "测试连接"; }
        if (ok) setStatus(`连接成功 · ${msg || model} (${ms}ms)${proxyNote}`, "ok");
        else setStatus(`连接失败 · ${msg || "请检查地址与密钥"}`, "fail");
      });
      bridgeCall("testProviderDraft", JSON.stringify({
        index: editIdx,
        providerKey: st.presetKey,
        name: st.displayName || pr?.label || "",
        url: st.url,
        protocol: curProtocol(),
        apiKey: st.apiKey,
        useCustomProtocol: st.useCustomProtocol,
        model,
        customModels: st.models.map(m => m.id),
      }), reqId);
      return;
    }
    setTimeout(() => {
      st.probing = false;
      const bt = $("#peTestBtn");
      if (bt) { bt.disabled = false; bt.textContent = "测试连接"; }
      setStatus(`连接成功 · ${model} (${110 + Math.floor(Math.random() * 45)}ms)${proxyNote}`, "ok");
    }, 360);
  };

  const runFetchModels = () => {
    if (st.fetching) return;
    const pr = curPreset();
    if (!pr && !st.url.trim()) {
      st.catalogHint = "请先填写 API 地址。"; st.catalogHintTone = "fail"; renderPeBody(); return;
    }
    if (st.apiKey.includes("•")) {
      st.catalogHint = "API 密钥包含脱敏圆点（•），请清空后粘贴完整 API Key，或留空沿用原密钥。";
      st.catalogHintTone = "fail";
      renderPeBody();
      return;
    }
    if (apiKeyRequired() && !st.apiKey.trim() && !sameSavedOrigin() && !(pr && pr.apiKeyEnvSet)) {
      st.catalogHint = "请先填写 API 密钥。"; st.catalogHintTone = "fail"; renderPeBody(); return;
    }
    st.fetching = true;
    st.catalogHint = "正在获取模型目录…";
    st.catalogHintTone = "";
    renderPeBody();
    const sig = `${st.presetKey}|${st.apiKey}|${st.url}|${curProtocol()}`;

    if (IS_EMBEDDED) {
      const reqId = `pe_cat_${++probeReqSeq}`;
      pendingModelFetches.set(reqId, (ok, list, errMsg) => {
        st.fetching = false;
        if (!$("#peScroll")) return;
        if (sig !== `${st.presetKey}|${st.apiKey}|${st.url}|${curProtocol()}`) {
          st.catalogHint = "连接配置已改变，请重新获取模型。";
          st.catalogHintTone = "";
          renderPeBody();
          return;
        }
        if (!ok) {
          st.catalogUnavailable = true;
          st.catalogHint = errMsg || "获取模型目录失败，请手动输入模型 ID。";
          st.catalogHintTone = "fail";
          renderPeBody();
          return;
        }
        st.catalogUnavailable = false;
        st.fetchedCatalog = list;
        st.catalogHint = `获取到 ${list.length} 个模型`;
        st.catalogHintTone = "ok";
        renderPeBody();
        if (list.some(c => !st.models.some(m => m.id === c.id))) {
          openModelPickerModal(list, st.models.map(m => m.id), chosen => {
            const added = chosen.filter(c => !st.models.some(m => m.id === c.id));
            if (!added.length) { setStatus("所选模型已经在目录中。", "warn"); return; }
            added.forEach(c => st.models.push(makeModelEntry(c, st.presetKey, curProtocol())));
            setStatus(`已添加 ${added.length} 个模型。`, "ok");
            renderPeBody();
          });
        }
      });
      bridgeCall("fetchProviderModels", JSON.stringify({
        index: editIdx,
        providerKey: st.presetKey,
        url: st.url,
        protocol: curProtocol(),
        apiKey: st.apiKey,
        useCustomProtocol: st.useCustomProtocol,
      }), reqId);
      return;
    }
    setTimeout(() => {
      st.fetching = false;
      const demo = (pr?.suggestedModels?.length ? pr.suggestedModels : [{ id: "demo-chat", defaultLabel: "Demo Chat" }]);
      st.fetchedCatalog = demo;
      st.catalogHint = `获取到 ${demo.length} 个模型`;
      st.catalogHintTone = "ok";
      renderPeBody();
      openModelPickerModal(demo, st.models.map(m => m.id), chosen => {
        chosen.filter(c => !st.models.some(m => m.id === c.id)).forEach(c => st.models.push(makeModelEntry(c, st.presetKey, curProtocol())));
        renderPeBody();
      });
    }, 320);
  };

  const openPresetDropdown = (anchorEl) => {
    if (pePresetPop) { pePresetPop.remove(); pePresetPop = null; return; }
    closePePopups();
    const pop = document.createElement("div");
    pop.className = "pe-preset-pop";
    pop.innerHTML = `<div class="pe-pop-search"><input type="text" class="pe-input sm" id="pePresetSearch" placeholder="搜索提供商…" autocomplete="off"></div>
      <div class="pe-pop-list" id="pePresetList"></div>`;
    document.body.appendChild(pop);
    pePresetPop = pop;

    const r = anchorEl.getBoundingClientRect();
    pop.style.width = Math.min(Math.max(300, r.width), innerWidth - 20) + "px";
    const spaceBelow = innerHeight - r.bottom - 12;
    const left = Math.max(10, Math.min(r.left, innerWidth - pop.offsetWidth - 10));
    pop.style.left = left + "px";
    if (spaceBelow >= 200) {
      pop.style.top = (r.bottom + 5) + "px";
      pop.style.maxHeight = Math.min(340, spaceBelow) + "px";
    } else {
      pop.style.maxHeight = Math.min(340, r.top - 16) + "px";
      pop.style.top = Math.max(10, r.top - Math.min(340, r.top - 16) - 5) + "px";
    }

    const fill = (q = "") => {
      const needle = q.trim().toLowerCase();
      let html = "";
      catalog.groups.forEach(g => {
        const matched = (g.items || []).filter(it => !needle || it.label.toLowerCase().includes(needle) || it.key.toLowerCase().includes(needle));
        if (!matched.length) return;
        html += `<div class="pe-pop-group">${esc(g.label)}</div>`;
        html += matched.map(it => `<div class="pe-pop-opt${it.key === st.presetKey ? " sel" : ""}" data-preset-k="${esc(it.key)}">
          <span class="pe-preset-ico">${it.iconSvg || ICO.models}</span>
          <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(it.label)}</span>
          <span class="ck">✓</span>
        </div>`).join("");
      });
      if (!html) html = `<div style="padding:16px;text-align:center;font-size:12px;color:var(--faint)">未找到匹配的提供商</div>`;
      pop.querySelector("#pePresetList").innerHTML = html;
    };
    fill("");
    pop.querySelector("#pePresetSearch").addEventListener("input", e => fill(e.target.value));
    pop.addEventListener("click", e => {
      const opt = e.target.closest("[data-preset-k]");
      if (!opt) return;
      const nextKey = opt.dataset.presetK;
      closePePopups();
      if (nextKey !== st.presetKey) {
        saveDraft(st.presetKey);
        st.presetKey = nextKey;
        st.lastPresetKey = nextKey;
        applyPresetOrCustom(nextKey);
        renderPeBody();
      }
      e.stopPropagation();
    });
    pop.querySelector("#pePresetSearch").focus();
  };

  const openCandDropdown = (inputEl) => {
    const cands = getCandidates();
    if (!cands.length) { if (peCandPop) { peCandPop.remove(); peCandPop = null; } return; }
    const q = inputEl.value.trim().toLowerCase();
    const filtered = cands.filter(c => !q || c.id.toLowerCase().includes(q) || (c.defaultLabel || "").toLowerCase().includes(q));
    if (!filtered.length) { if (peCandPop) { peCandPop.remove(); peCandPop = null; } return; }
    if (!peCandPop) {
      peCandPop = document.createElement("div");
      peCandPop.className = "pe-cand-pop";
      document.body.appendChild(peCandPop);
    }
    const r = inputEl.getBoundingClientRect();
    const popW = Math.min(r.width, innerWidth - 20);
    peCandPop.style.width = popW + "px";
    peCandPop.style.left = Math.max(10, Math.min(r.left, innerWidth - popW - 10)) + "px";
    const spaceBelow = innerHeight - r.bottom - 12;
    if (spaceBelow >= 140) {
      peCandPop.style.top = (r.bottom + 4) + "px";
      peCandPop.style.maxHeight = Math.min(220, spaceBelow) + "px";
    } else {
      peCandPop.style.maxHeight = Math.min(220, r.top - 16) + "px";
      peCandPop.style.top = Math.max(10, r.top - Math.min(220, r.top - 16) - 4) + "px";
    }
    peCandPop.innerHTML = filtered.slice(0, 80).map(c => {
      const added = st.models.some(m => m.id === c.id);
      return `<div class="pe-cand-opt" data-cand-id="${esc(c.id)}">
        <span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(c.defaultLabel || c.id)}</span>
        <span class="pe-cand-id">${added ? "已添加" : esc(c.id)}</span>
      </div>`;
    }).join("");
    peCandPop.onclick = e => {
      const opt = e.target.closest("[data-cand-id]");
      if (!opt) return;
      const cid = opt.dataset.candId;
      peCandPop.remove(); peCandPop = null;
      addModelById(cid, cands.find(c => c.id === cid) || null);
      e.stopPropagation();
    };
  };

  window.__PE_ON_PROTOCOL = val => {
    st.protocol = val;
    st.fetchedCatalog = [];
    st.catalogUnavailable = false;
    renderPeBody();
  };

  const renderPeBody = () => {
    const scrollEl = $("#peScroll");
    if (!scrollEl) return;
    const prevTop = scrollEl.scrollTop;
    clearCombosByScope("providerEditor");
    const pr = curPreset();
    const isCustom = st.mode === "custom";
    const reqKey = apiKeyRequired();
    const keyHint = getKeyHint();
    const advVis = showAdvanced();
    const connCaps = resolvedConnCaps();
    const effThinkingOn = st.capOverrides.thinking !== undefined ? st.capOverrides.thinking : connCaps.has("thinking");
    const saveBtn = $("#peSaveBtn");
    if (saveBtn) saveBtn.textContent = (isCustom && !isEdit) ? "创建提供商" : "保存";

    const keyPh = getKeyPlaceholder();
    const canToggleKey = Boolean(st.apiKey);
    const keyVisible = st.showKey && canToggleKey;
    const keyToggleTitle = canToggleKey
      ? (keyVisible ? "隐藏已输入的密钥" : "显示已输入的密钥")
      : (st.savedKeyMask ? "已保存的密钥出于安全不回显，输入新密钥后可切换显示" : "输入密钥后可切换显示");

    const modelRowsHtml = st.models.length
      ? `<div class="pe-model-list">${st.models.map((m, mi) => `
          <div class="pe-model-card" data-mi="${mi}">
            <div class="pe-model-line">
              <input type="text" class="pe-input sm id-in" data-m-id="${mi}" placeholder="模型 ID" value="${esc(m.id)}">
              <input type="text" class="pe-input sm lbl-in" data-m-lbl="${mi}" placeholder="显示名称" value="${esc(m.label || m.defaultLabel)}">
              <button class="pe-ico-btn${m.expanded ? " open" : ""}" data-m-exp="${mi}" type="button" title="${m.expanded ? "收起设置" : "更多设置"}">${PE_CHEV_R}</button>
              <button class="pe-ico-btn danger" data-m-del="${mi}" type="button" title="移除">${PE_TRASH}</button>
            </div>
            ${m.expanded ? `<div class="pe-model-detail">
              <div class="pe-cap-row">
                <span class="pe-cap-lbl">上下文窗口</span>
                <input type="text" class="pe-input sm mono" data-m-cw="${mi}" placeholder="按模型自动推断" value="${esc(m.contextWindow)}">
              </div>
              <div class="pe-chips">${catalog.inputTokenPresets.map(([v, lbl]) => `<button class="pe-chip" type="button" data-m-chip="${mi}:cw:${v}" title="设为 ${v.toLocaleString()} tokens">${lbl}</button>`).join("")}</div>
              <div class="pe-cap-row">
                <span class="pe-cap-lbl">输出上限</span>
                <input type="text" class="pe-input sm mono" data-m-mo="${mi}" placeholder="按模型自动推断" value="${esc(m.maxOutputTokens)}">
              </div>
              <div class="pe-chips">${catalog.outputTokenPresets.map(([v, lbl]) => `<button class="pe-chip" type="button" data-m-chip="${mi}:mo:${v}" title="设为 ${v.toLocaleString()} tokens">${lbl}</button>`).join("")}</div>
              <div class="pe-cap-row">
                <span class="pe-cap-lbl">模型能力</span>
                <div class="pe-checks">
                  <label class="pe-check"><input type="checkbox" data-m-cap="${mi}:vision" ${m.vision ? "checked" : ""}>图片输入</label>
                  <label class="pe-check"><input type="checkbox" data-m-cap="${mi}:thinking" ${m.thinking ? "checked" : ""}>思考模式</label>
                </div>
              </div>
              ${(m.thinking || m.reasoningDialect || m.reasoningEfforts.length) && (!m.reasoningInferred || m.reasoningDialect || m.reasoningEfforts.length) ? `<div class="pe-cap-row">
                <span class="pe-cap-lbl">推理方言</span>
                <div class="pe-chips" style="padding:0">${[
                  ["", "自动识别"],
                  ["effort", "Effort 档位"],
                  ...(curProtocol() === "openai-compat" ? [["budget", "Budget 预算"]] : []),
                ].map(([dk, dl]) => `<button class="pe-chip${m.reasoningDialect === dk ? " sel" : ""}" type="button" data-m-dialect="${mi}:${dk}">${dl}</button>`).join("")}</div>
              </div>
              <div class="pe-cap-row">
                <span class="pe-cap-lbl">推理档位</span>
                <div class="pe-checks">
                  ${catalog.reasoningLevels.map(([lv, lt]) => `<label class="pe-check"><input type="checkbox" data-m-eff="${mi}:${lv}" ${m.reasoningEfforts.includes(lv) ? "checked" : ""}>${lt}</label>`).join("")}
                </div>
              </div>` : ""}
              <div class="pe-model-foot">
                <span class="pe-model-note">${esc(m.detailText)}</span>
                <button class="pe-btn sm" type="button" data-m-test="${mi}" ${st.probing ? "disabled" : ""}>测试连接</button>
              </div>
            </div>` : ""}
          </div>`).join("")}</div>`
      : `<div class="pe-empty-box">目录为空；目录外 ID 仍可直接发送。</div>`;

    scrollEl.innerHTML = `
      <div class="pe-tabs" role="tablist">
        <button class="pe-tab${!isCustom ? " on" : ""}" data-pe-mode="preset" type="button">第三方模型提供商</button>
        <button class="pe-tab${isCustom ? " on" : ""}" data-pe-mode="custom" type="button">自定义模型 API</button>
      </div>
      <div class="pe-hint">${isCustom ? "接入自定义 API 地址、协议与模型。" : "选择内置提供商并填入 API 密钥。"}${S.proxy ? ` · 当前网络出口经由代理 <span class="mono">${esc(S.proxy)}</span>` : ""}</div>

      ${!isCustom ? `<div class="pe-field">
        <div class="pe-label"><span>提供商</span></div>
        <button class="pe-preset-btn" id="pePresetBtn" type="button" title="${esc(pr?.baseUrl || "")}">
          <span class="pe-preset-ico">${pr?.iconSvg || ICO.models}</span>
          <span class="pe-preset-name">${esc(pr?.label || "选择提供商")}</span>
          ${ICO.chevD}
        </button>
      </div>` : `
        <div class="pe-field">
          <div class="pe-label"><span>Provider ID（可选）</span></div>
          <input type="text" class="pe-input" id="peIdInput" placeholder="留空自动生成，如 acme-gateway" value="${esc(st.providerId)}">
        </div>
        <div class="pe-field">
          <div class="pe-label"><span>显示名称</span></div>
          <input type="text" class="pe-input" id="peNameInput" placeholder="显示名称" value="${esc(st.displayName)}">
        </div>`}

      ${reqKey ? `<div class="pe-field">
        <div class="pe-label"><span>API 密钥</span></div>
        <div class="pe-key-row">
          <input type="${keyVisible ? "text" : "password"}" class="pe-input" id="peKeyInput" placeholder="${esc(keyPh)}" value="${esc(st.apiKey)}" autocomplete="off">
          <button class="pe-btn" id="peKeyToggle" type="button" ${canToggleKey ? "" : "disabled"} title="${esc(keyToggleTitle)}">${keyVisible ? "隐藏" : "显示"}</button>
          <button class="pe-btn" id="peTestBtn" type="button" ${st.probing ? "disabled" : ""}>${st.probing ? "测试中…" : "测试连接"}</button>
        </div>
        <div class="pe-key-hint${keyHint.warn ? " warn" : ""}" id="peKeyHint" style="${keyHint.text ? "" : "display:none"}">${esc(keyHint.text)}</div>
      </div>` : `<div class="pe-field">
        <div class="pe-label"><span>API 密钥</span><button class="pe-btn sm" id="peTestBtn" type="button" ${st.probing ? "disabled" : ""}>${st.probing ? "测试中…" : "测试连接"}</button></div>
        <div class="pe-nokey">${pr ? "该端点不校验密钥，无需填写。" : "本地地址（localhost / 127.0.0.1）不校验密钥，无需填写。"}</div>
      </div>`}

      <div class="pe-divider"></div>
      <button class="pe-toggle${st.customOpen ? " open" : ""}" id="peCustomToggle" type="button">${PE_CHEV_R}<span>自定义设置</span></button>
      ${st.customOpen ? `<div class="pe-custom-box">
        ${!isCustom ? `<div class="pe-field">
          <div class="pe-label"><span>显示名称</span></div>
          <input type="text" class="pe-input" id="peNameInput" placeholder="${esc(pr?.label || "显示名称")}" value="${esc(st.displayName)}">
        </div>` : ""}
        ${!(pr && pr.endpointMode === "readonly") ? `<div class="pe-field">
          <div class="pe-label"><span>API 地址</span></div>
          <input type="text" class="pe-input" id="peUrlInput" placeholder="https://gateway.example/v1" value="${esc(st.url)}">
        </div>` : ""}
        ${isCustom ? `<div class="pe-field">
          <div class="pe-label"><span>API 协议</span></div>
          ${combo("peProtocolCombo", catalog.protocols, st.protocol, { cls: "full", scope: "providerEditor" })}
        </div>` : ""}
      </div>` : ""}

      <div class="pe-divider"></div>
      <div class="pe-field" style="gap:9px">
        <div class="pe-cat-head">
          <span class="pe-label" style="margin:0">模型目录</span>
          <button class="pe-btn sm" id="peFetchBtn" type="button" ${st.fetching ? "disabled" : ""}>${st.fetching ? "获取中…" : "获取可用模型"}</button>
        </div>
        <div class="pe-cat-state">${esc(getCatalogStateText())}</div>
        ${st.catalogHint ? `<div class="pe-cat-hint${st.catalogHintTone ? " " + st.catalogHintTone : ""}">${esc(st.catalogHint)}</div>` : ""}
        ${modelRowsHtml}
        <div class="pe-add-row">
          <div class="pe-add-wrap">
            <input type="text" class="pe-input" id="peModelInput" placeholder="${pr && pr.modelInputMode === "input" ? "输入模型 ID" : "搜索模型名称，或输入模型 ID"}" value="${esc(st.modelInput)}" autocomplete="off">
          </div>
          <button class="pe-btn" id="peAddModelBtn" type="button">＋ 添加模型</button>
        </div>
      </div>

      ${advVis ? `<div class="pe-divider"></div>
        <div class="pe-adv">
          <div class="pe-sec-label">高级配置</div>
          <div class="pe-checks">
            ${[["tool_use", "工具调用"], ["vision", "图片输入"], ["thinking", "思考模式"]].map(([ck, cl]) => {
              const checked = st.capOverrides[ck] !== undefined ? st.capOverrides[ck] : connCaps.has(ck);
              return `<label class="pe-check"><input type="checkbox" data-pe-cap="${ck}" ${checked ? "checked" : ""}>${cl}</label>`;
            }).join("")}
          </div>
          ${effThinkingOn ? `<div class="pe-checks">
            ${catalog.reasoningLevels.map(([lv, lt]) => `<label class="pe-check"><input type="checkbox" data-pe-eff="${lv}" ${st.reasoningEfforts.includes(lv) ? "checked" : ""}>${lt}</label>`).join("")}
          </div>` : ""}
          <label class="pe-check" title="保留完整地址">
            <input type="checkbox" id="peCustomProtoCb" ${st.useCustomProtocol ? "checked" : ""}>自定义协议（保留完整地址）
          </label>
        </div>` : ""}

      <div class="pe-status${st.statusTone ? " " + st.statusTone : ""}" id="peStatus" style="${st.statusText ? "" : "display:none"}">${esc(st.statusText)}</div>
    `;

    scrollEl.scrollTop = prevTop;

    /* 绑定事件 */
    scrollEl.querySelectorAll("[data-pe-mode]").forEach(btnEl => {
      btnEl.onclick = () => {
        const nextMode = btnEl.dataset.peMode;
        if (nextMode === st.mode) return;
        closePePopups();
        saveDraft(st.presetKey);
        st.mode = nextMode;
        st.presetKey = nextMode === "preset" ? (st.lastPresetKey || firstPresetKey) : "";
        applyPresetOrCustom(st.presetKey);
        renderPeBody();
      };
    });
    $("#pePresetBtn")?.addEventListener("click", e => {
      e.stopPropagation();
      openPresetDropdown(e.currentTarget);
    });
    $("#peIdInput")?.addEventListener("input", e => { st.providerId = e.target.value; });
    $("#peNameInput")?.addEventListener("input", e => { st.displayName = e.target.value; });
    const syncKeyFieldUi = () => {
      const inp = $("#peKeyInput");
      const toggle = $("#peKeyToggle");
      const el = $("#peKeyHint");
      const canToggle = Boolean(st.apiKey);
      if (!canToggle && st.showKey) st.showKey = false;
      if (inp) {
        inp.placeholder = getKeyPlaceholder();
        const wantType = (st.showKey && canToggle) ? "text" : "password";
        if (inp.type !== wantType) inp.type = wantType;
      }
      if (toggle) {
        toggle.disabled = !canToggle;
        toggle.textContent = (st.showKey && canToggle) ? "隐藏" : "显示";
        toggle.title = canToggle
          ? (st.showKey ? "隐藏已输入的密钥" : "显示已输入的密钥")
          : (st.savedKeyMask ? "已保存的密钥出于安全不回显，输入新密钥后可切换显示" : "输入密钥后可切换显示");
      }
      if (el) {
        const kh = getKeyHint();
        el.textContent = kh.text;
        el.className = `pe-key-hint${kh.warn ? " warn" : ""}`;
        el.style.display = kh.text ? "" : "none";
      }
    };
    $("#peKeyInput")?.addEventListener("input", e => {
      st.apiKey = e.target.value;
      st.fetchedCatalog = [];
      st.catalogUnavailable = false;
      syncKeyFieldUi();
    });
    $("#peKeyToggle")?.addEventListener("click", () => {
      if (!st.apiKey) return;
      st.showKey = !st.showKey;
      const inp = $("#peKeyInput");
      if (inp) {
        const start = inp.selectionStart;
        const end = inp.selectionEnd;
        inp.type = st.showKey ? "text" : "password";
        try {
          inp.focus();
          if (start !== null && end !== null) inp.setSelectionRange(start, end);
        } catch (_) {}
      }
      syncKeyFieldUi();
    });
    $("#peTestBtn")?.addEventListener("click", () => runProbe(""));
    $("#peCustomToggle")?.addEventListener("click", () => { st.customOpen = !st.customOpen; renderPeBody(); });
    $("#peUrlInput")?.addEventListener("input", e => {
      const prevNeed = apiKeyRequired();
      st.url = e.target.value;
      st.fetchedCatalog = [];
      st.catalogUnavailable = false;
      if (apiKeyRequired() !== prevNeed) renderPeBody();
      else syncKeyFieldUi();
    });
    $("#peFetchBtn")?.addEventListener("click", runFetchModels);
    const mIn = $("#peModelInput");
    if (mIn) {
      mIn.addEventListener("input", e => {
        st.modelInput = e.target.value;
        if (st.modelInput.trim()) openCandDropdown(mIn);
        else if (peCandPop) { peCandPop.remove(); peCandPop = null; }
      });
      mIn.addEventListener("focus", () => {
        if (getCandidates().length) openCandDropdown(mIn);
      });
      mIn.addEventListener("keydown", e => {
        if (e.key === "Enter") {
          e.preventDefault();
          e.stopPropagation();
          if (peCandPop) { peCandPop.remove(); peCandPop = null; }
          addModelById(mIn.value);
        }
      });
    }
    $("#peAddModelBtn")?.addEventListener("click", () => {
      if (peCandPop) { peCandPop.remove(); peCandPop = null; }
      addModelById($("#peModelInput")?.value || "");
    });

    /* 模型行事件 */
    scrollEl.querySelectorAll("[data-m-id]").forEach(inp => {
      inp.addEventListener("change", () => {
        const mi = +inp.dataset.mId;
        const nextId = inp.value.trim();
        const oldId = st.models[mi].id;
        if (nextId === oldId) return;
        if (!nextId) { inp.value = oldId; setStatus("模型 ID 不能为空。", "warn"); return; }
        if (st.models.some((x, idx) => idx !== mi && x.id === nextId)) {
          inp.value = oldId; setStatus("该模型已在目录中。", "warn"); return;
        }
        st.models[mi].id = nextId;
        setStatus("");
      });
    });
    scrollEl.querySelectorAll("[data-m-lbl]").forEach(inp => {
      inp.addEventListener("input", () => {
        const mi = +inp.dataset.mLbl;
        const val = inp.value.trim();
        st.models[mi].label = (val && val !== st.models[mi].defaultLabel) ? val : "";
      });
    });
    scrollEl.querySelectorAll("[data-m-exp]").forEach(btnEl => {
      btnEl.onclick = () => {
        const mi = +btnEl.dataset.mExp;
        st.models[mi].expanded = !st.models[mi].expanded;
        renderPeBody();
      };
    });
    scrollEl.querySelectorAll("[data-m-del]").forEach(btnEl => {
      btnEl.onclick = () => {
        const mi = +btnEl.dataset.mDel;
        if (st.models.length === 1 && isEdit && S.providers.length <= 1) {
          setStatus("至少要保留一个模型。", "warn");
          return;
        }
        st.models.splice(mi, 1);
        setStatus("");
        renderPeBody();
      };
    });
    scrollEl.querySelectorAll("[data-m-cw]").forEach(inp => {
      inp.addEventListener("input", () => { st.models[+inp.dataset.mCw].contextWindow = inp.value.trim(); });
    });
    scrollEl.querySelectorAll("[data-m-mo]").forEach(inp => {
      inp.addEventListener("input", () => { st.models[+inp.dataset.mMo].maxOutputTokens = inp.value.trim(); });
    });
    scrollEl.querySelectorAll("[data-m-chip]").forEach(chip => {
      chip.onclick = () => {
        const [mi, field, val] = chip.dataset.mChip.split(":");
        if (field === "cw") st.models[+mi].contextWindow = val;
        else st.models[+mi].maxOutputTokens = val;
        renderPeBody();
      };
    });
    scrollEl.querySelectorAll("[data-m-cap]").forEach(cb => {
      cb.addEventListener("change", () => {
        const [mi, cap] = cb.dataset.mCap.split(":");
        st.models[+mi][cap] = cb.checked;
        if (cap === "thinking") renderPeBody();
      });
    });
    scrollEl.querySelectorAll("[data-m-dialect]").forEach(btnEl => {
      btnEl.onclick = () => {
        const [mi, dk] = btnEl.dataset.mDialect.split(":");
        st.models[+mi].reasoningDialect = dk;
        renderPeBody();
      };
    });
    scrollEl.querySelectorAll("[data-m-eff]").forEach(cb => {
      cb.addEventListener("change", () => {
        const [mi, lv] = cb.dataset.mEff.split(":");
        const entry = st.models[+mi];
        if (cb.checked && !entry.reasoningEfforts.includes(lv)) entry.reasoningEfforts.push(lv);
        if (!cb.checked) entry.reasoningEfforts = entry.reasoningEfforts.filter(x => x !== lv);
      });
    });
    scrollEl.querySelectorAll("[data-m-test]").forEach(btnEl => {
      btnEl.onclick = () => runProbe(st.models[+btnEl.dataset.mTest]?.id || "");
    });

    /* 高级配置事件 */
    scrollEl.querySelectorAll("[data-pe-cap]").forEach(cb => {
      cb.addEventListener("change", () => {
        st.capOverrides[cb.dataset.peCap] = cb.checked;
        st.advancedChanged = true;
        if (cb.dataset.peCap === "thinking") renderPeBody();
      });
    });
    scrollEl.querySelectorAll("[data-pe-eff]").forEach(cb => {
      cb.addEventListener("change", () => {
        const lv = cb.dataset.peEff;
        if (cb.checked && !st.reasoningEfforts.includes(lv)) st.reasoningEfforts.push(lv);
        if (!cb.checked) st.reasoningEfforts = st.reasoningEfforts.filter(x => x !== lv);
        st.advancedChanged = true;
      });
    });
    $("#peCustomProtoCb")?.addEventListener("change", e => {
      st.useCustomProtocol = e.target.checked;
      st.advancedChanged = true;
    });
  };

  const handleSave = () => {
    closePePopups();
    if (st.apiKey.includes("•")) {
      setStatus("API 密钥包含脱敏圆点（•），请清空输入框后粘贴完整的 API Key，或留空沿用已保存密钥。", "fail");
      return;
    }
    const pending = st.modelInput.trim();
    if (pending && !st.models.some(m => m.id === pending)) {
      if (!addModelById(pending)) return;
    }
    if (!st.models.length) {
      setStatus("请先选择提供商并至少添加一个模型。", "warn");
      return;
    }
    const payload = {
      index: editIdx,
      providerKey: st.presetKey,
      providerId: st.providerId.trim(),
      displayName: st.displayName.trim() || curPreset()?.label || "",
      url: st.url.trim(),
      protocol: curProtocol(),
      apiKey: st.apiKey.trim(),
      useCustomProtocol: st.useCustomProtocol,
      capabilityOverrides: st.capOverrides,
      reasoningEfforts: st.reasoningEfforts,
      advancedChanged: st.advancedChanged,
      models: st.models.map(m => ({
        id: m.id,
        label: m.label,
        contextWindow: m.contextWindow,
        contextWindowModified: m.contextWindow !== m.baseContextWindow,
        maxOutputTokens: m.maxOutputTokens,
        maxOutputTokensModified: m.maxOutputTokens !== m.baseMaxOutputTokens,
        vision: m.vision,
        visionModified: m.vision !== m.baseVision,
        thinking: m.thinking,
        thinkingModified: m.thinking !== m.baseThinking,
        reasoningDialect: m.reasoningDialect,
        reasoningDialectModified: m.reasoningDialect !== m.baseReasoningDialect,
        reasoningEfforts: m.reasoningEfforts,
        reasoningEffortsModified: JSON.stringify([...m.reasoningEfforts].sort()) !== JSON.stringify([...m.baseReasoningEfforts].sort()),
      })),
    };
    const prevPid = isEdit ? quotaProviderId(p, editIdx) : "";
    if (IS_EMBEDDED) {
      $("#peSaveBtn").disabled = true;
      bridgeInvokeJson("saveProviderFull", [JSON.stringify(payload)], res => {
        if ($("#peSaveBtn")) $("#peSaveBtn").disabled = false;
        if (res && res.ok) {
          if (Array.isArray(res.providers)) S.providers = res.providers;
          const nextPid = (isEdit && S.providers[editIdx])
            ? quotaProviderId(S.providers[editIdx], editIdx)
            : (payload.providerId || "");
          syncProviderQuotasAfterMutation([prevPid, nextPid], res.providerQuotas);
          closeModal();
          renderCategory("models");
          showToast(isEdit ? "已更新模型提供商" : "已添加模型提供商", "ok");
        } else {
          setStatus("尚未保存 · " + (res?.error || "保存模型配置失败"), "fail");
        }
      });
      return;
    }
    const entry = {
      id: payload.providerId || payload.providerKey || payload.displayName || "custom",
      name: payload.displayName || payload.providerId || "自定义提供商",
      providerKey: payload.providerKey,
      protocol: payload.protocol,
      enabled: isEdit ? (p.enabled !== false) : true,
      url: payload.url,
      apiKey: payload.apiKey || (sameSavedOrigin() ? st.savedKeyMask : ""),
      useCustomProtocol: payload.useCustomProtocol,
      reasoningEfforts: payload.reasoningEfforts,
      models: st.models.map(m => m.id),
      customModels: st.models.map(m => m.id),
      modelDetails: st.models.map(m => ({ ...m })),
      status: "ok",
      latency: p.latency || null,
    };
    if (isEdit) S.providers[editIdx] = entry;
    else S.providers.push(entry);
    syncProviderQuotasAfterMutation([prevPid, entry.id], null);
    closeModal();
    renderCategory("models");
    markSaved("providers");
    showToast(isEdit ? "已更新模型提供商" : "已添加模型提供商", "ok");
  };

  $("#peCloseBtn").onclick = closeModal;
  $("#peCancelBtn").onclick = closeModal;
  $("#peSaveBtn").onclick = handleSave;
  layer.onclick = e => {
    if (e.target === layer) {
      if (popupEl) { closeComboPopup(); return; }
      if (closePePopups()) return;
      closeModal();
    }
  };
  renderPeBody();
  ($("#peKeyInput") || $("#peIdInput"))?.focus();
}

/* ── MCP 添加/编辑弹窗（新增「表单填写 / JSON 粘贴导入」双模式） ───────── */
function syncMcpModalKind(val) {
  const http = val === "http";
  $("#mcpNewEpLabel").textContent = http ? "远程地址" : "启动命令";
  $("#mcpNewEndpoint").placeholder = http ? "https://example.com/mcp" : "npx -y some-mcp-server";
  $("#mcpNewKvLabel").textContent = http ? "请求头（可选）" : "环境变量（可选）";
}

function parseMcpJsonImport(rawText) {
  let obj;
  try {
    obj = JSON.parse(rawText);
  } catch (e) {
    throw new Error("JSON 语法错误：" + e.message);
  }
  if (!obj || typeof obj !== "object") {
    throw new Error("请粘贴合法的 JSON 对象");
  }
  const serversObj = (obj.mcpServers && typeof obj.mcpServers === "object") ? obj.mcpServers : obj;
  const entries = Object.entries(serversObj).filter(([, cfg]) => cfg && typeof cfg === "object" && (cfg.command || cfg.url));
  if (!entries.length) {
    throw new Error("未识别到有效的 MCP 服务配置（需包含 command 或 url 字段）");
  }
  return entries.map(([name, cfg]) => {
    const isHttp = !!cfg.url;
    if (isHttp) {
      const url = String(cfg.url).trim();
      const headers = cfg.headers && typeof cfg.headers === "object"
        ? Object.entries(cfg.headers).map(([k, v]) => `${k}=${v}`).join("\n")
        : "";
      const brief = hasSecretQuery(url)
        ? `${(url.split("://")[1] || url).split("?")[0]} · 已含密钥`
        : (url.split("://")[1] || url);
      return { name: name.trim(), type: "http", cmd: url, kv: headers, brief };
    }
    const args = Array.isArray(cfg.args) ? cfg.args.map(String) : [];
    const cmdStr = [String(cfg.command).trim(), ...args].filter(Boolean).join(" ");
    const envStr = cfg.env && typeof cfg.env === "object"
      ? Object.entries(cfg.env).map(([k, v]) => `${k}=${v}`).join("\n")
      : "";
    const brief = cmdStr.split(/\s+/).slice(0, 4).join(" ");
    return { name: name.trim(), type: "stdio", cmd: cmdStr, kv: envStr, brief };
  });
}

function openMcpModal(existing) {
  const isEdit = !!existing, m = existing || {};
  const initKind = m.type || "stdio";
  let mode = "form"; // "form" | "json"

  const sampleJson = JSON.stringify({
    mcpServers: {
      filesystem: {
        command: "npx",
        args: ["-y", "@modelcontextprotocol/server-filesystem", "D:/workspace"],
        env: { NODE_ENV: "production" }
      }
    }
  }, null, 2);

  openDialog({
    title: isEdit ? `编辑 MCP 服务 · ${m.name}` : "添加 MCP 服务",
    hint: isEdit ? "修改服务连接配置" : "支持逐项填写或直接粘贴标准 mcpServers JSON 片段",
    width: 470,
    body: `
      ${!isEdit ? `<div class="pe-tabs" style="margin:2px 0 4px">
        <button type="button" class="pe-tab on" data-mcp-modal-tab="form">表单填写</button>
        <button type="button" class="pe-tab" data-mcp-modal-tab="json">JSON 粘贴导入</button>
      </div>` : ""}
      <div id="mcpFormPane">
        <div class="dlg-row">
          <div><div class="dlg-label">服务名称</div><input type="text" id="mcpNewName" placeholder="字母、数字或短横线" value="${isEdit ? esc(m.name) : ""}"></div>
          <div><div class="dlg-label">传输协议</div>${combo("mcpNewKind", [["stdio（本地命令）", "stdio"], ["http（远程地址）", "http"]], initKind, { cls: "full" })}</div>
        </div>
        <div class="dlg-label" id="mcpNewEpLabel">${initKind === "http" ? "远程地址" : "启动命令"}</div>
        <input type="text" id="mcpNewEndpoint" placeholder="${initKind === "http" ? "https://example.com/mcp" : "npx -y some-mcp-server"}" value="${isEdit ? esc(m.cmd) : ""}">
        <div class="dlg-label" id="mcpNewKvLabel">${initKind === "http" ? "请求头（可选）" : "环境变量（可选）"}</div>
        <textarea id="mcpNewKv" style="height:74px;font-family:var(--font-mono);font-size:12px" placeholder="每行 KEY=VALUE，可留空">${isEdit ? esc(m.kv || "") : ""}</textarea>
        ${isEdit && m.hasSecretKv ? '<div class="hint">保留遮盖符号可沿用原值。修改服务地址或命令后，请重新填写这些值。</div>' : ''}
      </div>
      ${!isEdit ? `<div id="mcpJsonPane" style="display:none">
        <div class="dlg-label"><span>标准 MCP JSON 配置</span><button type="button" class="qbtn" id="mcpFillSample">填入示例</button></div>
        <textarea id="mcpJsonInput" class="mono" style="height:165px;font-size:12px" placeholder='${esc(sampleJson)}'></textarea>
      </div>` : ""}`,
    footer: [
      { stretch: true }, { label: "取消", cls: "ghost", close: true },
      { label: isEdit ? "保存修改" : "保存并启用", cls: "primary", onClick(d) {
        if (mode === "json" && !isEdit) {
          const rawJson = $("#mcpJsonInput").value.trim();
          if (!rawJson) { d.err("请粘贴 MCP JSON 配置内容"); return; }
          let items;
          try { items = parseMcpJsonImport(rawJson); } catch (err) { d.err(err.message); return; }
          const dup = items.find(it => S.mcp.some(x => x.name === it.name));
          if (dup) { d.err(`服务名称「${dup.name}」已存在，请先修改 JSON 中的键名或移除旧条目`); return; }

          if (IS_EMBEDDED) {
            let idx = 0;
            const nextAdd = () => {
              if (idx >= items.length) {
                renderCategory("mcp");
                showToast(`已导入并启用 ${items.length} 个 MCP 服务`, "ok");
                d.close();
                return;
              }
              const it = items[idx++];
              bridgeInvokeJson("upsertMcp", [JSON.stringify({
                oldName: "", oldOrigin: "user",
                name: it.name, kind: it.type, endpoint: it.cmd, kv: it.kv,
              })], res => {
                if (res && res.ok) {
                  if (Array.isArray(res.mcp)) S.mcp = res.mcp;
                  nextAdd();
                } else {
                  d.err(res?.error || `导入 ${it.name} 失败`);
                }
              });
            };
            nextAdd();
            return;
          }

          items.forEach(it => {
            const entry = { origin: "user", name: it.name, enabled: true, trusted: true, fp: "", type: it.type, cmd: it.cmd, kv: it.kv, brief: it.brief, toolCount: 2 };
            ensureMcpTools(entry);
            S.mcp.push(entry);
          });
          renderCategory("mcp"); markSaved("mcp");
          showToast(`已导入并启用 ${items.length} 个 MCP 服务`, "ok");
          d.close();
          return;
        }

        const name = $("#mcpNewName").value.trim();
        const kind = comboRegistry.get("mcpNewKind")?.val || "stdio";
        const endpoint = $("#mcpNewEndpoint").value.trim();
        const kv = $("#mcpNewKv").value.trim();
        if (!name) { d.err("请填写服务名称"); return; }
        if (S.mcp.some(x => x !== m && x.name === name)) { d.err(`${name} 已存在，请更换名称或先移除旧条目`); return; }
        if (!endpoint) { d.err(kind === "http" ? "请填写远程地址" : "请填写启动命令"); return; }
        if (IS_EMBEDDED) {
          bridgeInvokeJson("upsertMcp", [JSON.stringify({
            oldName: isEdit ? m.name : "",
            oldOrigin: isEdit ? m.origin : "user",
            name, kind, endpoint, kv,
          })], res => {
            if (res && res.ok) {
              if (Array.isArray(res.mcp)) S.mcp = res.mcp;
              renderCategory("mcp");
              if (activeDrawerIdx !== null) {
                const ni = S.mcp.findIndex(x => x.name === name);
                if (ni >= 0) openMcpDrawer(ni, true);
                else closeMcpDrawer();
              }
              showToast(isEdit ? `已更新 MCP 服务：${name}` : `已添加并启用 MCP 服务：${name}`, "ok");
              d.close();
            } else {
              d.err(res?.error || "保存 MCP 服务失败");
            }
          });
          return;
        }
        const brief = kind === "http"
          ? (hasSecretQuery(endpoint) ? `${(endpoint.split("://")[1] || endpoint).split("?")[0]} · 已含密钥` : (endpoint.split("://")[1] || endpoint))
          : endpoint.split(/\s+/).slice(0, 4).join(" ");
        if (isEdit) {
          m.name = name; m.type = kind; m.cmd = endpoint; m.kv = kv; m.brief = brief; m.probe = null;
          renderCategory("mcp"); markSaved("mcp");
          if (activeDrawerIdx !== null) openMcpDrawer(S.mcp.indexOf(m), true);
          showToast(`已更新 MCP 服务：${name}`, "ok");
        } else {
          const entry = { origin: "user", name, enabled: true, trusted: true, fp: "", type: kind, cmd: endpoint, kv, brief, toolCount: 2 };
          ensureMcpTools(entry);
          S.mcp.push(entry);
          renderCategory("mcp"); markSaved("mcp"); showToast(`已添加并启用 MCP 服务：${name}`, "ok");
        }
        d.close();
      }},
    ],
  });

  if (!isEdit) {
    document.querySelectorAll("[data-mcp-modal-tab]").forEach(tabBtn => {
      tabBtn.onclick = () => {
        mode = tabBtn.dataset.mcpModalTab;
        document.querySelectorAll("[data-mcp-modal-tab]").forEach(t => t.classList.toggle("on", t === tabBtn));
        $("#mcpFormPane").style.display = mode === "form" ? "" : "none";
        $("#mcpJsonPane").style.display = mode === "json" ? "" : "none";
        $("#dlgErr")?.classList.remove("show");
      };
    });
    $("#mcpFillSample")?.addEventListener("click", () => {
      $("#mcpJsonInput").value = sampleJson;
      $("#mcpJsonInput").focus();
    });
  }
}

/* ── 通用模态框引擎（含统一焦点环锁定 trapFocus、焦点还原与单行回车提交） ── */
let lastFocusedBeforeModal = null;
function trapFocus(containerEl, e) {
  if (!containerEl || e.key !== "Tab") return;
  const focusables = [...containerEl.querySelectorAll('button:not(:disabled), input:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])')];
  if (!focusables.length) return;
  const first = focusables[0], last = focusables[focusables.length - 1];
  if (e.shiftKey && (document.activeElement === first || !containerEl.contains(document.activeElement))) {
    e.preventDefault(); last.focus();
  } else if (!e.shiftKey && (document.activeElement === last || !containerEl.contains(document.activeElement))) {
    e.preventDefault(); first.focus();
  }
}

function closeModal() {
  closeComboPopup();
  closePePopups();
  closePickerModal();
  window.__PE_ON_PROTOCOL = null;
  $("#dlgLayer").classList.remove("show");
  $("#dlgLayer").innerHTML = "";
  if (lastFocusedBeforeModal && lastFocusedBeforeModal.isConnected) {
    lastFocusedBeforeModal.focus();
  }
  lastFocusedBeforeModal = null;
}
function openDialog({ title, hint = "", body = "", width = 420, footer = [] }) {
  if (recordingShortcutId) { recordingShortcutId = null; renderCategory("shortcuts"); }
  closeComboPopup();
  lastFocusedBeforeModal = document.activeElement;
  const layer = $("#dlgLayer");
  layer.innerHTML = `<div class="dlg" role="dialog" aria-modal="true" style="width:min(${width}px, calc(100vw - 24px))">
    <div class="dlg-title">${esc(title)}</div>
    ${hint ? `<div class="dlg-hint">${esc(hint)}</div>` : ""}
    ${body}
    <div class="dlg-err" id="dlgErr"></div>
    <div class="dlg-footer">${footer.map(f => f.stretch ? `<span class="stretch"></span>` : `<button class="abtn ${f.cls || ""}" data-fbtn${!f.close && f.cls && f.cls.includes("primary") ? ' data-submit="1"' : ""}>${esc(f.label)}</button>`).join("")}</div>
  </div>`;
  layer.classList.add("show");
  const api = {
    el: layer.querySelector(".dlg"),
    close: closeModal,
    err(msg) { const e = $("#dlgErr"); if (e) { e.textContent = msg; e.classList.add("show"); } },
  };
  let i = 0;
  const btns = layer.querySelectorAll("[data-fbtn]");
  footer.forEach(f => {
    if (f.stretch) return;
    const el = btns[i++];
    el.addEventListener("click", () => f.close ? api.close() : f.onClick(api, el));
  });
  layer.onclick = e => {
    if (e.target === layer) {
      if (popupEl) { closeComboPopup(); return; }
      api.close();
    }
  };
  const firstField = layer.querySelector("input:not([type='file']), textarea, [data-fbtn]");
  if (firstField) firstField.focus();
}
function openConfirm(title, message, label, onOk) {
  openDialog({
    title, width: 400,
    body: `<div style="font-size:14px;color:var(--muted);line-height:1.6;margin-top:4px">${esc(message)}</div>`,
    footer: [
      { stretch: true }, { label: "取消", cls: "ghost", close: true },
      { label, cls: "danger", onClick(d) { onOk(); d.close(); } },
    ],
  });
}

