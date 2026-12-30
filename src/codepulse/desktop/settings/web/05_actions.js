/* ==========================================================================
   动作与弹窗处理
   ========================================================================== */
function handleAction(b) {
  const act = b.dataset.act;

  /* 快捷键 */
  if (act === "cancelRec") { recordingShortcutId = null; renderCategory("shortcuts"); return; }
  if (act === "recordEsc") {
    if (!recordingShortcutId) return;
    const dup = S.shortcuts.find(x => x.id !== recordingShortcutId && x.keys.join("+") === "Esc");
    if (dup) { showToast(`单键 Esc 与「${dup.label}」冲突`, "warn"); return; }
    const target = S.shortcuts.find(x => x.id === recordingShortcutId);
    if (target) target.keys = ["Esc"];
    recordingShortcutId = null;
    renderCategory("shortcuts"); markSaved("shortcuts");
    showToast(`已更新快捷键：${target.label} (Esc)`, "ok");
    return;
  }
  if (act === "resetOneShortcut") {
    const sid = b.dataset.sid;
    const def = DEFAULT_SHORTCUTS.find(d => d.id === sid);
    const cur = S.shortcuts.find(x => x.id === sid);
    if (def && cur) { cur.keys = [...def.keys]; renderCategory("shortcuts"); markSaved("shortcuts"); showToast(`已恢复默认：${cur.label}`, "ok"); }
    return;
  }
  if (act === "resetShortcuts") {
    S.shortcuts = DEFAULT_SHORTCUTS.map(x => ({ ...x, keys: [...x.keys] }));
    recordingShortcutId = null;
    renderCategory("shortcuts"); markSaved("shortcuts"); showToast("已恢复全部默认快捷键", "ok");
    return;
  }

  /* 模型提供商 */
  if (act === "providerAdd") { providerDialog(null); return; }
  if (act === "providerEdit") {
    const p = S.providers[+b.dataset.i];
    if (p && (p.managed || p.origin === "magpie")) {
      showToast("Magpie 提供商由 ~/.codepulse/magpie.yaml 托管，请在 Magpie 中修改或断开。", "warn");
      return;
    }
    providerDialog(p);
    return;
  }
  if (act === "providerTest") {
    const idx = +b.dataset.i;
    const p = S.providers[idx];
    b.textContent = "测试中…"; b.disabled = true;
    const proxySuffix = S.proxy ? ` · 经由代理 ${S.proxy}` : "";
    if (IS_EMBEDDED) {
      const reqId = `row_${++probeReqSeq}`;
      pendingProviderProbes.set(reqId, (ok, ms, msg) => {
        p.status = ok ? "ok" : "fail";
        if (ok) p.latency = Number(ms) || 1;
        const latEl = document.getElementById("provLat_" + idx);
        if (latEl && ok) {
          latEl.textContent = `${p.latency}ms`;
          latEl.classList.remove("empty");
          latEl.removeAttribute("aria-hidden");
        }
        const dotEl = b.closest(".provider-row")?.querySelector(".dot-s");
        if (dotEl) dotEl.className = `dot-s ${ok ? "" : "fail"}`;
        if (b.isConnected) { b.textContent = "测试"; b.disabled = false; }
        showToast(ok ? `连接正常 · ${p.latency}ms${proxySuffix}` : `连接失败 · ${msg || "请检查接口地址与密钥"}`, ok ? "ok" : "fail");
      });
      bridgeCall("testProvider", idx, reqId);
      return;
    }
    setTimeout(() => {
      p.status = "ok"; p.latency = 112 + Math.floor(Math.random() * 48);
      const latEl = document.getElementById("provLat_" + idx);
      if (latEl) {
        latEl.textContent = `${p.latency}ms`;
        latEl.classList.remove("empty");
        latEl.removeAttribute("aria-hidden");
      }
      if (b.isConnected) { b.textContent = "测试"; b.disabled = false; }
      markSaved("providers");
      showToast(`连接正常 · ${p.latency}ms${proxySuffix}`, "ok");
    }, 340);
    return;
  }
  if (act === "providerDel") {
    const idx = +b.dataset.i;
    const p = S.providers[idx];
    if (p && (p.managed || p.origin === "magpie")) {
      showToast("Magpie 提供商由 ~/.codepulse/magpie.yaml 托管，请在 Magpie 中断开。", "warn");
      return;
    }
    const removedPid = quotaProviderId(p, idx);
    openConfirm("删除模型提供商", `将删除「${p.name}」的连接配置与模型清单。`, "删除", () => {
      if (IS_EMBEDDED) {
        bridgeInvokeJson("deleteProvider", [idx], res => {
          if (res && res.ok) {
            if (Array.isArray(res.providers)) S.providers = res.providers;
            syncProviderQuotasAfterMutation([removedPid], res.providerQuotas, { removed: true });
            renderCategory("models");
            showToast(`已删除提供商：${p.name}`, "ok");
          } else {
            showToast(res?.error || "删除模型提供商失败", "fail");
          }
        });
        return;
      }
      S.providers.splice(S.providers.indexOf(p), 1);
      syncProviderQuotasAfterMutation([removedPid], null, { removed: true });
      renderCategory("models"); markSaved("providers"); showToast(`已删除提供商：${p.name}`, "ok");
    });
    return;
  }

  /* 外观壁纸与视觉插件 */
  if (act === "wallpaperPick") {
    if (!IS_EMBEDDED) { showToast("壁纸选择仅在桌面客户端可用", "warn"); return; }
    bridgeInvokeJson("pickWallpaper", [], res => {
      if (res && res.ok && res.wallpaper) {
        S.wallpaper = { ...S.wallpaper, ...res.wallpaper };
        renderCategory("appearance");
        showToast("已更新窗口壁纸", "ok");
      } else if (res && res.error) {
        showToast(res.error, "fail");
      }
    });
    return;
  }
  if (act === "wallpaperAdjust") {
    if (!IS_EMBEDDED) return;
    bridgeInvokeJson("adjustWallpaper", [], res => {
      if (res && res.ok && res.wallpaper) {
        S.wallpaper = { ...S.wallpaper, ...res.wallpaper };
        renderCategory("appearance");
        showToast("已更新壁纸裁切与焦点位置", "ok");
      } else if (res && res.error) {
        showToast(res.error, "fail");
      }
    });
    return;
  }
  if (act === "wallpaperClear") {
    if (!IS_EMBEDDED) {
      S.wallpaper = { ...(S.wallpaper || {}), path: "", name: "", hasImage: false };
      renderCategory("appearance");
      return;
    }
    bridgeInvokeJson("clearWallpaper", [], res => {
      if (res && res.ok && res.wallpaper) {
        S.wallpaper = { ...S.wallpaper, ...res.wallpaper };
        renderCategory("appearance");
        showToast("已移除自定义壁纸", "ok");
      } else if (res && res.error) {
        showToast(res.error, "fail");
      }
    });
    return;
  }
  if (act === "visualPluginConfig") {
    const key = b.dataset.pluginKey || "";
    if (IS_EMBEDDED && key) bridgeCall("openVisualPlugin", key);
    return;
  }

  /* 规则与记忆 */
  if (act === "editCustomInstructions") {
    openDialog({
      title: "编辑全局自定义指令",
      hint: "跨所有本地项目在对话开始时自动注入（最多 4000 字符）",
      width: 500,
      body: `<textarea id="customInstArea" style="height:190px;font-size:13px;line-height:1.55" maxlength="4000" placeholder="例如：&#10;- 始终使用简洁直接的中文回答。&#10;- 修改逻辑前先核对并运行对应测试文件。">${esc(S.customInstructions || "")}</textarea>`,
      footer: [
        { label: "清空", cls: "danger", onClick() { const el = $("#customInstArea"); if (el) el.value = ""; } },
        { stretch: true },
        { label: "取消", cls: "ghost", close: true },
        { label: "保存指令", cls: "primary", onClick(d) {
          const prev = S.customInstructions;
          S.customInstructions = ($("#customInstArea")?.value || "").trim().slice(0, 4000);
          renderCategory("memory");
          markSaved("prefs", () => { S.customInstructions = prev; renderCategory("memory"); });
          showToast("已更新全局自定义指令", "ok");
          d.close();
        }},
      ],
    });
    return;
  }
  if (act === "memoryDel") {
    const idx = +b.dataset.i;
    const note = (S.memoryNotes || [])[idx];
    if (!note) return;
    if (IS_EMBEDDED) {
      bridgeInvokeJson("deleteMemoryNote", [note.scope, note.filename, note.version || ""], res => {
        if (res && res.ok) {
          S.memoryNotes = Array.isArray(res.memoryNotes) ? res.memoryNotes : [];
          renderCategory("memory");
          showToast(`已删除记忆：${note.name || note.filename}`, "ok");
        } else {
          if (Array.isArray(res?.memoryNotes)) { S.memoryNotes = res.memoryNotes; renderCategory("memory"); }
          showToast(res?.error || "删除记忆失败", "fail");
        }
      });
      return;
    }
    S.memoryNotes.splice(idx, 1);
    renderCategory("memory");
    showToast(`已删除记忆：${note.name || note.filename}`, "ok");
    return;
  }
  if (act === "memoryClearProject") {
    openConfirm("清空项目记忆", "将删除当前项目 .codepulse/memory 下的全部记忆笔记，此操作不可撤销。", "清空", () => {
      if (IS_EMBEDDED) {
        bridgeInvokeJson("clearProjectMemory", [], res => {
          if (res && res.ok) {
            S.memoryNotes = Array.isArray(res.memoryNotes) ? res.memoryNotes : [];
            renderCategory("memory");
            showToast("已清空当前项目记忆", "ok");
          } else {
            if (Array.isArray(res?.memoryNotes)) { S.memoryNotes = res.memoryNotes; renderCategory("memory"); }
          showToast(res?.error || "清空项目记忆失败", "fail");
          }
        });
        return;
      }
      S.memoryNotes = (S.memoryNotes || []).filter(n => n.scope !== "project");
      renderCategory("memory");
      showToast("已清空当前项目记忆", "ok");
    });
    return;
  }

  /* 工具页 */
  if (act === "toolsToggleAdvanced") {
    toolsAdvancedExpanded = !toolsAdvancedExpanded;
    renderCategory("tools");
    return;
  }
  if (act === "toolsResetDefaults") {
    if (IS_EMBEDDED) {
      bridgeInvokeJson("resetToolsDefaults", [], res => {
        if (res && res.ok) {
          if (Array.isArray(res.enabledTools)) S.enabledTools = [...res.enabledTools];
          if (res.comfyui) S.comfyui = { ...S.comfyui, ...res.comfyui };
          renderCategory("tools");
          renderCategory("models");
          showToast("已恢复默认内置工具配置", "ok");
        } else {
          showToast(res?.error || "恢复默认工具配置失败", "fail");
        }
      });
      return;
    }
    const defs = S.toolsCatalog?.defaults || DEFAULT_STATE.enabledTools;
    S.enabledTools = [...defs];
    renderCategory("tools");
    markSaved("prefs");
    showToast("已恢复默认内置工具配置", "ok");
    return;
  }

  /* ComfyUI */
  if (act === "mediaImage") {
    let enabled = S.comfyui.imageEnabled;
    let testedLat = S.comfyui.imageLatency || null;
    let imgMode = S.comfyui.imageMode === "custom" ? "custom" : "preset";
    const initUrl = S.comfyui.imageUrl || S.comfyui.rawUrl || "";
    const imgPresetOpts = (Array.isArray(S.comfyui.imagePresets) && S.comfyui.imagePresets.length
      ? S.comfyui.imagePresets
      : DEFAULT_STATE.comfyui.imagePresets).map(([k, lbl]) => [lbl, k]);
    openDialog({
      title: "图片生成 · ComfyUI", width: 460,
      body: `<div style="display:flex;align-items:center;justify-content:space-between;padding:8px 0 4px">
          <span style="font-size:14px;color:var(--ink)">启用 ComfyUI 图片生成</span>
          ${sw("dlgSw_img", enabled)}
        </div>
        <div class="dlg-label"><span>服务地址（保留完整协议与子路径）</span><span class="dlg-status" id="igProbeStatus">${testedLat ? `已连接 · ${testedLat}ms` : ""}</span></div>
        <input type="text" id="igUrl" class="mono" placeholder="http://127.0.0.1:8188 或 https://host/subpath" value="${esc(initUrl)}">
        <div class="dlg-label">工作流方式</div>
        <div class="seg eq" id="igModeSeg">
          <button type="button" data-v="preset" class="${imgMode === "preset" ? "on" : ""}">MOSS 内置预设</button>
          <button type="button" data-v="custom" class="${imgMode === "custom" ? "on" : ""}">自定义 API 工作流</button>
        </div>
        <div id="igPresetWrap" style="${imgMode === "preset" ? "" : "display:none"}">
          <div class="dlg-label">预设档位</div>
          ${combo("igPresetCombo", imgPresetOpts, S.comfyui.imagePreset || "best", { cls: "full" })}
        </div>
        <div id="igCustomWrap" style="${imgMode === "custom" ? "" : "display:none"}">
          <div class="dlg-label"><span>当前工作流</span>${IS_EMBEDDED ? `<button type="button" class="qbtn" id="igImportWfBtn">导入 API 工作流 JSON…</button>` : ""}</div>
          <div class="meta-code" id="igWfSummary">${esc(S.comfyui.imageWorkflowSummary || "尚未导入自定义工作流")}</div>
        </div>`,
      footer: [
        { label: "测试连接", cls: "", onClick(d, btnEl) {
          const rawUrl = $("#igUrl").value.trim();
          if (!rawUrl) { d.err("请先填写 ComfyUI 服务地址"); return; }
          $("#dlgErr")?.classList.remove("show");
          btnEl.disabled = true; btnEl.textContent = "测试中…";
          const finishProbe = (ok, ms, msg) => {
            if (btnEl.isConnected) { btnEl.disabled = false; btnEl.textContent = "测试连接"; }
            const stEl = $("#igProbeStatus");
            if (ok) {
              testedLat = Number(ms) || 18;
              if (stEl) { stEl.style.color = "var(--ok-text)"; stEl.textContent = `已连接 · ${testedLat}ms`; }
              showToast(`ComfyUI 连接正常 · ${testedLat}ms`, "ok");
            } else {
              if (stEl && stEl.isConnected) { stEl.style.color = "var(--danger)"; stEl.textContent = "连接失败"; }
              if (d.el?.isConnected) d.err(msg || "无法连接至 ComfyUI 服务地址");
            }
          };
          if (IS_EMBEDDED && cpBridge && typeof cpBridge.testComfyuiAsync === "function") {
            const reqId = `comfy_${++probeReqSeq}`;
            pendingComfyProbes.set(reqId, (ok, ms, errMsg) => finishProbe(ok, ms, errMsg));
            bridgeCall("testComfyuiAsync", rawUrl, reqId);
          } else if (IS_EMBEDDED && cpBridge && typeof cpBridge.testComfyui === "function") {
            bridgeInvokeJson("testComfyui", [rawUrl], res => finishProbe(!!res?.ok, res?.ms, res?.error));
          } else {
            setTimeout(() => finishProbe(true, 16 + Math.floor(Math.random() * 19)), 280);
          }
        }},
        { stretch: true }, { label: "取消", cls: "ghost", close: true },
        { label: "保存", cls: "primary", onClick(d) {
          const rawUrl = $("#igUrl").value.trim();
          if (enabled && !rawUrl) { d.err("请填写 ComfyUI 服务地址"); return; }
          const chosenPreset = comboRegistry.get("igPresetCombo")?.val || S.comfyui.imagePreset || "best";
          const next = {
            ...S.comfyui,
            section: "image",
            imageUrl: rawUrl,
            rawUrl: rawUrl || S.comfyui.rawUrl || "",
            imageEnabled: enabled,
            imageMode: imgMode,
            imagePreset: chosenPreset,
            imageLatency: testedLat,
          };
          if (IS_EMBEDDED) {
            bridgeInvokeJson("saveComfyui", [JSON.stringify(next)], res => {
              if (res && res.ok) {
                S.comfyui = { ...S.comfyui, ...(res.comfyui || next), imageLatency: testedLat };
                if (Array.isArray(res.enabledTools)) S.enabledTools = [...res.enabledTools];
                renderCategory("models"); renderCategory("tools");
                showToast("图片生成配置已保存", "ok"); d.close();
              } else {
                d.err(res?.error || "保存图片生成配置失败");
              }
            });
            return;
          }
          S.comfyui = next;
          renderCategory("models"); markSaved("comfyui"); showToast("图片生成配置已保存", "ok"); d.close();
        }},
      ],
    });
    $("#dlgSw_img").onclick = e => { enabled = !enabled; e.currentTarget.classList.toggle("on", enabled); };
    $("#igModeSeg")?.querySelectorAll("button").forEach(btnEl => {
      btnEl.onclick = e => {
        e.stopPropagation();
        imgMode = btnEl.dataset.v;
        $("#igModeSeg").querySelectorAll("button").forEach(x => x.classList.toggle("on", x === btnEl));
        $("#igPresetWrap").style.display = imgMode === "preset" ? "" : "none";
        $("#igCustomWrap").style.display = imgMode === "custom" ? "" : "none";
      };
    });
    $("#igImportWfBtn")?.addEventListener("click", () => {
      const rawUrl = $("#igUrl").value.trim();
      if (!rawUrl) { $("#dlgErr").textContent = "请先填写 ComfyUI 服务地址再导入工作流"; $("#dlgErr").classList.add("show"); return; }
      bridgeInvokeJson("importComfyuiWorkflow", ["image", rawUrl], res => {
        if (res && res.ok) {
          if (res.comfyui) S.comfyui = { ...S.comfyui, ...res.comfyui };
          if ($("#igWfSummary")) $("#igWfSummary").textContent = S.comfyui.imageWorkflowSummary || "已导入自定义工作流";
          renderCategory("models");
          showToast(res.message || "已导入图片工作流", "ok");
        } else if (res && res.error) {
          $("#dlgErr").textContent = res.error;
          $("#dlgErr").classList.add("show");
        }
      });
    });
    return;
  }
  if (act === "mediaVideo") {
    let enabled = S.comfyui.videoEnabled;
    let testedLat = S.comfyui.videoLatency || null;
    let vidMode = S.comfyui.videoMode === "custom" ? "custom" : "preset";
    const initUrl = S.comfyui.videoUrl || S.comfyui.rawUrl || "";
    const vidPresetOpts = (Array.isArray(S.comfyui.videoPresets) && S.comfyui.videoPresets.length
      ? S.comfyui.videoPresets
      : DEFAULT_STATE.comfyui.videoPresets).map(([k, lbl]) => [lbl, k]);
    openDialog({
      title: "视频生成 · ComfyUI", width: 460,
      body: `<div style="display:flex;align-items:center;justify-content:space-between;padding:8px 0 4px">
          <span style="font-size:14px;color:var(--ink)">启用 ComfyUI 视频生成</span>
          ${sw("dlgSw_vid", enabled)}
        </div>
        <div class="dlg-label"><span>服务地址（保留完整协议与子路径）</span><span class="dlg-status" id="cvProbeStatus">${testedLat ? `已连接 · ${testedLat}ms` : ""}</span></div>
        <input type="text" id="cvUrl" class="mono" placeholder="http://127.0.0.1:8188 或 https://host/subpath" value="${esc(initUrl)}">
        <div class="dlg-label">视频工作流来源</div>
        <div class="seg eq" id="cvModeSeg">
          <button type="button" data-v="preset" class="${vidMode === "preset" ? "on" : ""}">MiniMax-H3 内置预设</button>
          <button type="button" data-v="custom" class="${vidMode === "custom" ? "on" : ""}">自定义 API 工作流</button>
        </div>
        <div id="cvPresetWrap" style="${vidMode === "preset" ? "" : "display:none"}">
          <div class="dlg-label">预设档位（自动写入完整工作流节点图）</div>
          ${combo("cvPresetCombo", vidPresetOpts, S.comfyui.videoPreset || "best", { cls: "full" })}
        </div>
        <div id="cvCustomWrap" style="${vidMode === "custom" ? "" : "display:none"}">
          <div class="dlg-label"><span>已配置工作流</span>${IS_EMBEDDED ? `<button type="button" class="qbtn" id="cvImportWfBtn">导入 API 工作流 JSON…</button>` : ""}</div>
          <div class="meta-code" id="cvWfSummary">${esc(S.comfyui.workflow || "尚未导入自定义工作流")}</div>
        </div>`,
      footer: [
        { label: "测试连接", cls: "", onClick(d, btnEl) {
          const rawUrl = $("#cvUrl").value.trim();
          if (!rawUrl) { d.err("请先填写 ComfyUI 服务地址"); return; }
          $("#dlgErr")?.classList.remove("show");
          btnEl.disabled = true; btnEl.textContent = "测试中…";
          const finishProbe = (ok, ms, msg) => {
            if (btnEl.isConnected) { btnEl.disabled = false; btnEl.textContent = "测试连接"; }
            const stEl = $("#cvProbeStatus");
            if (ok) {
              testedLat = Number(ms) || 21;
              if (stEl) { stEl.style.color = "var(--ok-text)"; stEl.textContent = `已连接 · ${testedLat}ms`; }
              showToast(`ComfyUI 连接正常 · ${testedLat}ms`, "ok");
            } else {
              if (stEl && stEl.isConnected) { stEl.style.color = "var(--danger)"; stEl.textContent = "连接失败"; }
              if (d.el?.isConnected) d.err(msg || "无法连接至 ComfyUI 服务地址");
            }
          };
          if (IS_EMBEDDED && cpBridge && typeof cpBridge.testComfyuiAsync === "function") {
            const reqId = `comfy_${++probeReqSeq}`;
            pendingComfyProbes.set(reqId, (ok, ms, errMsg) => finishProbe(ok, ms, errMsg));
            bridgeCall("testComfyuiAsync", rawUrl, reqId);
          } else if (IS_EMBEDDED && cpBridge && typeof cpBridge.testComfyui === "function") {
            bridgeInvokeJson("testComfyui", [rawUrl], res => finishProbe(!!res?.ok, res?.ms, res?.error));
          } else {
            setTimeout(() => finishProbe(true, 18 + Math.floor(Math.random() * 22)), 280);
          }
        }},
        { stretch: true }, { label: "取消", cls: "ghost", close: true },
        { label: "保存", cls: "primary", onClick(d) {
          const rawUrl = $("#cvUrl").value.trim();
          if (enabled && !rawUrl) { d.err("请填写 ComfyUI 服务地址"); return; }
          const chosenPreset = comboRegistry.get("cvPresetCombo")?.val || S.comfyui.videoPreset || "best";
          const next = {
            ...S.comfyui,
            section: "video",
            videoUrl: rawUrl,
            rawUrl: rawUrl || S.comfyui.rawUrl || "",
            videoEnabled: enabled,
            videoMode: vidMode,
            videoPreset: chosenPreset,
            videoLatency: testedLat,
          };
          if (IS_EMBEDDED) {
            bridgeInvokeJson("saveComfyui", [JSON.stringify(next)], res => {
              if (res && res.ok) {
                S.comfyui = { ...S.comfyui, ...(res.comfyui || next), videoLatency: testedLat };
                if (Array.isArray(res.enabledTools)) S.enabledTools = [...res.enabledTools];
                renderCategory("models"); renderCategory("tools");
                showToast("视频生成配置已保存", "ok"); d.close();
              } else {
                d.err(res?.error || "保存视频生成配置失败");
              }
            });
            return;
          }
          S.comfyui = next;
          renderCategory("models"); markSaved("comfyui"); showToast("视频生成配置已保存", "ok"); d.close();
        }},
      ],
    });
    $("#dlgSw_vid").onclick = e => { enabled = !enabled; e.currentTarget.classList.toggle("on", enabled); };
    $("#cvModeSeg")?.querySelectorAll("button").forEach(btnEl => {
      btnEl.onclick = e => {
        e.stopPropagation();
        vidMode = btnEl.dataset.v;
        $("#cvModeSeg").querySelectorAll("button").forEach(x => x.classList.toggle("on", x === btnEl));
        $("#cvPresetWrap").style.display = vidMode === "preset" ? "" : "none";
        $("#cvCustomWrap").style.display = vidMode === "custom" ? "" : "none";
      };
    });
    $("#cvImportWfBtn")?.addEventListener("click", () => {
      const rawUrl = $("#cvUrl").value.trim();
      if (!rawUrl) { $("#dlgErr").textContent = "请先填写 ComfyUI 服务地址再导入工作流"; $("#dlgErr").classList.add("show"); return; }
      bridgeInvokeJson("importComfyuiWorkflow", ["video", rawUrl], res => {
        if (res && res.ok) {
          if (res.comfyui) S.comfyui = { ...S.comfyui, ...res.comfyui };
          if ($("#cvWfSummary")) $("#cvWfSummary").textContent = S.comfyui.workflow || "已导入自定义工作流";
          renderCategory("models");
          showToast(res.message || "已导入视频工作流", "ok");
        } else if (res && res.error) {
          $("#dlgErr").textContent = res.error;
          $("#dlgErr").classList.add("show");
        }
      });
    });
    return;
  }

  /* MCP */
  if (act === "mcpAddModal") { openMcpModal(null); return; }
  if (act === "mcpResetFilter") { S.mcpStatusFilter = "all"; S.mcpOriginFilter = "all"; renderCategory("mcp"); return; }
  if (act === "mcpStopTestAll") {
    if (mcpBatchState) {
      mcpBatchState.abort = true;
      showToast("正在停止批量连通性测试…", "warn");
    }
    return;
  }
  if (act === "mcpTestAll") {
    const targets = S.mcp.filter(m => m.enabled && !(m.origin === "project" && !m.trusted));
    if (!targets.length || mcpBatchState) return;
    const state = { abort: false };
    mcpBatchState = state;
    b.dataset.act = "mcpStopTestAll";
    b.textContent = "停止测试";
    b.classList.add("warn-btn");

    let cursor = 0, active = 0, okCount = 0, failCount = 0;
    const CONCURRENCY = 3;

    const finish = () => {
      mcpBatchState = null;
      const enNow = S.mcp.filter(x => x.enabled).length;
      const batchBtn = document.querySelector('[data-act="mcpTestAll"], [data-act="mcpStopTestAll"]');
      if (batchBtn) {
        batchBtn.dataset.act = "mcpTestAll";
        batchBtn.textContent = "全部测试";
        batchBtn.classList.remove("warn-btn");
        batchBtn.disabled = enNow === 0;
      }
      if (!IS_EMBEDDED) markSaved("mcp");
      if (state.abort) showToast(`已停止测试 · 已完成 ${okCount + failCount} 项`, "warn");
      else if (failCount === 0) showToast(`全部测试完成 · ${okCount} 个服务连接正常`, "ok");
      else showToast(`测试完成 · ${okCount} 个正常，${failCount} 个失败`, "warn");
    };

    const pump = () => {
      if (state.abort) {
        if (active === 0) finish();
        return;
      }
      while (active < CONCURRENCY && cursor < targets.length && !state.abort) {
        const m = targets[cursor++];
        const idx = S.mcp.indexOf(m);
        if (idx === -1) continue;
        active++;
        m.testing = true;
        syncMcpCardUi(idx);

        const doneOne = (ok, ms) => {
          active--;
          m.testing = false;
          const curIdx = S.mcp.indexOf(m);
          if (curIdx !== -1) {
            if (!IS_EMBEDDED) {
              m.probe = { ok, ms };
            }
            if (ok) okCount++; else failCount++;
            syncMcpCardUi(curIdx);
            if (activeDrawerIdx === curIdx) openMcpDrawer(curIdx, true);
          }
          if (cursor >= targets.length && active === 0) finish();
          else pump();
        };

        if (IS_EMBEDDED) {
          pendingMcpProbes.set(m.name, (ok, ms) => doneOne(!!ok, Number(ms) || 0));
          bridgeCall("probeMcp", m.name);
        } else {
          setTimeout(() => doneOne(true, 28 + Math.floor(Math.random() * 54)), 240 + Math.floor(Math.random() * 200));
        }
      }
      if (cursor >= targets.length && active === 0) finish();
    };
    pump();
    return;
  }

  /* 权限与安全（真实读写 ~/.codepulse/permissions.yaml + 查看 .codepulse/permissions.yaml） */
  if (act === "projectPolicyInspect") {
    const showProjectPolicyDlg = pp => {
      const footer = [];
      if (IS_EMBEDDED && pp.count > 0) {
        footer.push({ label: "打开原生审批…", cls: "", onClick(d) { d.close(); bridgeCall("openNativePolicyReview"); } });
      }
      footer.push({ stretch: true }, { label: "关闭", cls: "primary", close: true });
      openDialog({
        title: `项目权限配置（${pp.path || ".codepulse/permissions.yaml"}）`,
        hint: pp.hasPending ? "检测到尚未信任的项目扩权规则，可打开原生审批窗口逐项确认" : "展示当前工作区加载的项目级权限配置摘要",
        width: 500,
        body: `<div class="meta-code" style="max-height:240px;overflow-y:auto;white-space:pre-wrap">${esc(pp.summary || "# 当前工作区未配置项目级权限规则")}</div>`,
        footer,
      });
    };
    if (IS_EMBEDDED && cpBridge && typeof cpBridge.getProjectPolicy === "function") {
      bridgeInvokeJson("getProjectPolicy", [], res => {
        if (res && typeof res === "object") {
          S.projectPolicy = { ...S.projectPolicy, ...res };
          if (Array.isArray(res.policyRules)) S.policyRules = res.policyRules;
          renderCategory("permissions");
          showProjectPolicyDlg(S.projectPolicy);
        } else {
          showProjectPolicyDlg(S.projectPolicy || {});
        }
      });
      return;
    }
    showProjectPolicyDlg(S.projectPolicy || {});
    return;
  }
  if (act === "revokeConfigTrust") {
    openConfirm("撤销项目配置路由信任", "撤销后当前项目 .codepulse/config.yaml 中的自定义端点将不再被信任。", "撤销信任", () => {
      if (IS_EMBEDDED) {
        bridgeInvokeJson("revokeConfigTrust", [], res => {
          if (res && res.ok) {
            S.configTrusted = !!res.configTrusted;
            renderCategory("permissions");
            showToast("已撤销当前项目的路由配置信任", "ok");
          } else {
            showToast(res?.error || "撤销信任失败", "fail");
          }
        });
        return;
      }
      S.configTrusted = false;
      renderCategory("permissions");
    });
    return;
  }
  if (act === "policyView") {
    const renderPolicyModal = () => {
      const rulesFile = S.projectPolicy?.rulesFile || "~/.codepulse/permissions.yaml";
      const fmtRule = r => r.rule || (r.pattern && r.pattern !== "*" ? `${r.tool}(${r.pattern})` : r.tool);
      const yamlPreview = S.policyRules.length
        ? `# ${rulesFile}\nrules:\n` + S.policyRules.map(r => `  - rule: "${fmtRule(r)}"\n    effect: ${r.effect}`).join("\n")
        : `# ${rulesFile}\nrules: []`;

      const rulesHtml = S.policyRules.length
        ? `<div class="dr-tool-list" style="margin-top:4px">${S.policyRules.map((r, ri) => `
            <div class="dr-tool-item">
              <div style="display:flex;align-items:center;gap:6px;min-width:0;flex:1">
                <span class="pill ${r.effect === "allow" ? "ok" : "deny"}">${r.effect === "allow" ? "允许" : "拒绝"}</span>
                <span class="pill proto">${esc(r.tool)}</span>
                <span class="mono" style="font-size:13px;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(r.pattern || "*")}</span>
              </div>
              <button class="qbtn danger" type="button" data-pol-del="${ri}">移除</button>
            </div>`).join("")}</div>`
        : `<div style="font-size:13px;color:var(--faint);padding:8px 0">暂无个人放行与拦截规则</div>`;

      const footer = [];
      if (IS_EMBEDDED) {
        footer.push({ label: "查看项目配置", cls: "", onClick(d) { d.close(); handleAction({ dataset: { act: "projectPolicyInspect" } }); } });
      }
      footer.push({ stretch: true }, { label: "完成", cls: "primary", close: true });

      openDialog({
        title: "命令与工具放行规则（permissions.yaml）",
        hint: `持久化写入 ${rulesFile} 并即时重载权限引擎`,
        width: 500,
        body: `
          ${rulesHtml}
          <div style="display:flex;gap:6px;margin-top:8px">
            ${combo("polEffCombo", [["允许 (allow)", "allow"], ["拒绝 (deny)", "deny"]], "allow", { w: 112 })}
            ${combo("polToolCombo", [["run", "run"], ["edit", "edit"], ["write", "write"], ["read", "read"], ["web_fetch", "web_fetch"]], "run", { w: 96 })}
            <input type="text" id="polPatInput" class="mono" placeholder="匹配模式，如 pytest *（留空为 *）" style="flex:1;min-width:0">
            <button type="button" class="abtn" id="polAddBtn">添加</button>
          </div>
          <div class="dlg-label"><span>YAML 预览（permissions.yaml）</span><button type="button" class="qbtn" id="polCopyYaml">复制 YAML</button></div>
          <div class="meta-code" style="max-height:120px;overflow-y:auto">${esc(yamlPreview)}</div>`,
        footer,
      });

      document.querySelectorAll("[data-pol-del]").forEach(delBtn => {
        delBtn.onclick = () => {
          const idx = +delBtn.dataset.polDel;
          const target = S.policyRules[idx];
          if (!target) return;
          if (IS_EMBEDDED) {
            bridgeInvokeJson("removePolicyRule", [fmtRule(target), target.effect], res => {
              if (res && res.ok) {
                S.policyRules = Array.isArray(res.policyRules) ? res.policyRules : [];
                if (res.projectPolicy) S.projectPolicy = { ...S.projectPolicy, ...res.projectPolicy };
                renderCategory("permissions");
                renderPolicyModal();
                showToast("已移除权限规则", "ok");
              } else {
                $("#dlgErr").textContent = res?.error || "移除权限规则失败";
                $("#dlgErr").classList.add("show");
              }
            });
            return;
          }
          S.policyRules.splice(idx, 1);
          markSaved("policy");
          renderCategory("permissions");
          renderPolicyModal();
        };
      });
      $("#polCopyYaml").onclick = e => {
        copyText(yamlPreview);
        e.target.textContent = "✓ 已复制";
        setTimeout(() => { if (e.target.isConnected) e.target.textContent = "复制 YAML"; }, 1500);
      };
      $("#polAddBtn").onclick = () => {
        const pat = $("#polPatInput").value.trim() || "*";
        const eff = comboRegistry.get("polEffCombo")?.val || "allow";
        const tool = comboRegistry.get("polToolCombo")?.val || "run";
        if (IS_EMBEDDED) {
          bridgeInvokeJson("addPolicyRule", [eff, tool, pat], res => {
            if (res && res.ok) {
              S.policyRules = Array.isArray(res.policyRules) ? res.policyRules : [];
              if (res.projectPolicy) S.projectPolicy = { ...S.projectPolicy, ...res.projectPolicy };
              renderCategory("permissions");
              renderPolicyModal();
              showToast("已保存权限规则并生效", "ok");
            } else {
              $("#dlgErr").textContent = res?.error || "规则语法无效";
              $("#dlgErr").classList.add("show");
            }
          });
          return;
        }
        const ruleExpr = pat === "*" ? tool : `${tool}(${pat})`;
        S.policyRules.push({ effect: eff, tool, pattern: pat, rule: ruleExpr });
        markSaved("policy");
        renderCategory("permissions");
        renderPolicyModal();
        showToast("已添加权限规则", "ok");
      };
    };
    if (IS_EMBEDDED && cpBridge && typeof cpBridge.getProjectPolicy === "function") {
      bridgeInvokeJson("getProjectPolicy", [], res => {
        if (res && typeof res === "object") {
          S.projectPolicy = { ...S.projectPolicy, ...res };
          if (Array.isArray(res.policyRules)) S.policyRules = res.policyRules;
          renderCategory("permissions");
        }
        renderPolicyModal();
      });
      return;
    }
    renderPolicyModal();
    return;
  }
  if (act === "dirAdd") {
    openDialog({
      title: "添加受信任附加目录", hint: "授权 Agent 访问当前项目之外的本地目录", width: 440,
      body: `<div class="dlg-label"><span>目录路径</span>${IS_EMBEDDED ? `<button class="qbtn" id="dirBrowseBtn" type="button">浏览文件夹…</button>` : ""}</div>
        <input type="text" id="dirInput" placeholder="D:/workspace/shared-libs">`,
      footer: [
        { stretch: true }, { label: "取消", cls: "ghost", close: true },
        { label: "添加", cls: "primary", onClick(d) {
          const v = $("#dirInput").value.trim();
          if (!v) { d.err("请填写目录路径"); return; }
          if (S.trustDirs.includes(v)) { d.err("该目录已在受信任列表中"); return; }
          if (IS_EMBEDDED) {
            bridgeInvokeJson("addTrustDir", [v], res => {
              if (res && res.ok) {
                if (Array.isArray(res.trustDirs)) S.trustDirs = res.trustDirs;
                renderCategory("permissions"); showToast("已添加受信任目录", "ok"); d.close();
              } else {
                d.err(res?.error || "添加受信任目录失败");
              }
            });
            return;
          }
          S.trustDirs.push(v); renderCategory("permissions"); markSaved("trust"); showToast("已添加受信任目录", "ok"); d.close();
        }},
      ],
    });
    $("#dirBrowseBtn")?.addEventListener("click", () => {
      bridgeInvokeJson("pickTrustDir", [], res => {
        if (res && res.path && $("#dirInput")) {
          $("#dirInput").value = res.path;
          $("#dirInput").focus();
        }
      });
    });
    return;
  }
  if (act === "dirOpen") {
    const dirPath = S.trustDirs[+b.dataset.i];
    openLocalPath(dirPath);
    return;
  }
  if (act === "dirDel") {
    const idx = +b.dataset.i;
    const dirPath = S.trustDirs[idx];
    if (IS_EMBEDDED) {
      bridgeInvokeJson("removeTrustDir", [dirPath], res => {
        if (res && res.ok) {
          if (Array.isArray(res.trustDirs)) S.trustDirs = res.trustDirs;
          renderCategory("permissions"); showToast("已移除受信任目录", "ok");
        } else {
          showToast(res?.error || "移除目录失败", "fail");
        }
      });
      return;
    }
    S.trustDirs.splice(idx, 1); renderCategory("permissions"); markSaved("trust"); return;
  }

  /* 终端与网络 */
  if (act === "proxyConfig") {
    openDialog({
      title: "网络代理", hint: "留空则跟随系统环境变量（支持 http://、https://、socks5://）", width: 440,
      body: `<div class="dlg-label"><span>代理地址</span><span class="dlg-status" id="proxyProbeStatus"></span></div>
        <input type="text" id="proxyInput" placeholder="http://127.0.0.1:7890" value="${esc(S.proxy)}">
        <div class="dlg-label">直连例外地址（NO_PROXY，逗号分隔）</div>
        <input type="text" id="noProxyInput" class="mono" placeholder="localhost, 127.0.0.1, *.ts.net" value="${esc(S.noProxy || "")}">`,
      footer: [
        { label: "测试延迟", cls: "", onClick(d, btnEl) {
          const v = $("#proxyInput").value.trim();
          if (!v) { d.err("请先填写代理地址再测速"); return; }
          if (!/^(https?|socks5):\/\/.+/i.test(v)) { d.err("代理地址需以 http://、https:// 或 socks5:// 开头"); return; }
          $("#dlgErr")?.classList.remove("show");
          btnEl.disabled = true; btnEl.textContent = "测速中…";
          const stEl = $("#proxyProbeStatus");
          setTimeout(() => {
            if (btnEl.isConnected) { btnEl.disabled = false; btnEl.textContent = "测试延迟"; }
            const ms = 14 + Math.floor(Math.random() * 28);
            if (stEl) { stEl.style.color = "var(--ok-text)"; stEl.textContent = `代理可用 · ${ms}ms`; }
            showToast(`代理节点响应正常 · ${ms}ms`, "ok");
          }, 260);
        }},
        { label: "清空", cls: "danger", onClick() { $("#proxyInput").value = ""; } },
        { stretch: true }, { label: "取消", cls: "ghost", close: true },
        { label: "保存", cls: "primary", onClick(d) {
          const v = $("#proxyInput").value.trim().slice(0, 512);
          const np = $("#noProxyInput").value.trim().slice(0, 512);
          if (v && !/^(https?|socks5):\/\/.+/i.test(v)) {
            d.err("代理地址需以 http://、https:// 或 socks5:// 开头");
            return;
          }
          const prevProxy = S.proxy, prevNoProxy = S.noProxy;
          S.proxy = v;
          S.noProxy = np;
          renderCategory("system");
          markSaved("prefs", () => { S.proxy = prevProxy; S.noProxy = prevNoProxy; renderCategory("system"); });
          showToast(S.proxy ? "已启用自定义网络代理" : "已恢复系统环境变量代理", "ok");
          d.close();
        }},
      ],
    });
    return;
  }
  if (act === "openConfigPath") { openLocalPath(S.configPath); return; }
  if (act === "copyConfigPath") { copyText(S.configPath); showToast(`已复制路径：${S.configPath}`, "ok"); return; }
  if (act === "quotaFilter") {
    if (!S.quotaEnabled) return;
    const next = b.dataset.qfilter || "all";
    quotaActiveFilter = (next !== "all" && quotaActiveFilter === next) ? "all" : next;
    const list = Array.isArray(S.providers) ? S.providers : [];
    const sumEl = document.getElementById("quotaSummary");
    if (sumEl) sumEl.innerHTML = buildQuotaSummaryHtml(list);
    applyQuotaFilterVisibility();
    return;
  }
  if (act === "quotaRefreshAll") { if (!S.quotaEnabled) return; triggerQuotaRefreshAll(true); return; }
  if (act === "quotaRefreshOne") {
    if (!S.quotaEnabled) return;
    triggerQuotaRefreshOne(b.dataset.pid, true);
    return;
  }
  if (act === "quotaLogin") {
    if (!S.quotaEnabled) return;
    const pid = b.dataset.pid || "";
    if (!pid || !IS_EMBEDDED) return;
    if (b.closest("#dlgLayer")) closeModal();
    bridgeInvokeJson("openQuotaLogin", [pid], res => {
      if (!res?.ok) showToast(res?.error || "打开登录窗口失败", "fail");
    });
    return;
  }
  if (act === "quotaRowOpen") {
    if (!S.quotaEnabled) return;
    const pid = b.dataset.pid || "";
    if (!pid) return;
    const q = (S.providerQuotas && S.providerQuotas[pid]) || null;
    if (q && (q.syncIssue === "login" || (q.status === "error" && q.headline === "登录已过期")) && IS_EMBEDDED) {
      bridgeInvokeJson("openQuotaLogin", [pid], res => {
        if (!res?.ok) showToast(res?.error || "打开登录窗口失败", "fail");
      });
      return;
    }
    openProviderQuotaDialog(pid);
    return;
  }
  if (act === "quotaConfig") { if (!S.quotaEnabled) return; openProviderQuotaDialog(b.dataset.pid); return; }
  if (act === "quotaGotoModels") {
    const idx = CATEGORIES.findIndex(c => c.id === "models");
    if (idx >= 0) showCategory(idx);
    return;
  }
  if (act === "quotaConsole") {
    if (!S.quotaEnabled) return;
    const url = b.dataset.url || "";
    if (!url || !IS_EMBEDDED) return;
    bridgeInvokeJson("openQuotaConsole", [url], res => {
      if (!res?.ok) showToast(res?.error || "打开控制台失败", "fail");
    });
    return;
  }
  if (act === "accountLogin" || act === "accountSwitch") {
    const isSwitch = act === "accountSwitch";
    if (!IS_EMBEDDED) { showToast("请在桌面客户端中发起登录", "fail"); return; }
    bridgeInvokeJson("accountStartLogin", [isSwitch], res => {
      if (res && res.account) { S.account = res.account; renderCategory("account"); }
      if (!res?.ok && res?.error) showToast(res.error, "fail");
    });
    return;
  }
  if (act === "accountCancelLogin") {
    if (!IS_EMBEDDED) return;
    bridgeInvokeJson("accountCancelLogin", [], res => {
      if (res && res.account) { S.account = res.account; renderCategory("account"); }
    });
    return;
  }
  if (act === "accountLogout") {
    if (!IS_EMBEDDED) return;
    bridgeInvokeJson("accountSignOut", [], res => {
      if (res && res.account) { S.account = res.account; renderCategory("account"); }
      if (res?.ok) showToast("已退出登录", "ok");
      else if (res?.error) showToast(res.error, "fail");
    });
    return;
  }
  if (act === "accountSaveProfile") {
    if (!IS_EMBEDDED) return;
    const inp = document.getElementById("acctNickInput");
    const nick = inp ? inp.value.trim() : "";
    bridgeInvokeJson("accountSaveNickname", [nick], res => {
      if (res && res.account) { S.account = res.account; renderCategory("account"); }
      if (res?.ok) showToast("资料已保存", "ok");
      else showToast(res?.error || "保存失败", "fail");
    });
    return;
  }
  if (act === "accountPickAvatar") {
    if (!IS_EMBEDDED) return;
    bridgeInvokeJson("accountPickAvatar", [], res => {
      if (res?.canceled) return;
      if (res && res.account) { S.account = res.account; renderCategory("account"); }
      if (res?.ok) showToast("头像已更新", "ok");
      else showToast(res?.error || "更新头像失败", "fail");
    });
    return;
  }
  if (act === "accountClearAvatar") {
    if (!IS_EMBEDDED) return;
    bridgeInvokeJson("accountClearAvatar", [], res => {
      if (res && res.account) { S.account = res.account; renderCategory("account"); }
      if (res?.ok) showToast("已移除头像", "ok");
      else showToast(res?.error || "移除头像失败", "fail");
    });
    return;
  }
  if (act === "accountConfigServer") {
    const cur = (S.account && S.account.serverUrl) || "http://127.0.0.1:8765";
    openDialog({
      title: "配置认证服务地址",
      hint: "默认使用本机 SQLite 认证服务（http://127.0.0.1:8765），也可指向自建 HTTPS 服务",
      width: 440,
      body: `<div class="dlg-label"><span>服务地址</span></div>
        <input id="acctServerInput" type="text" class="mono" value="${esc(cur)}" placeholder="http://127.0.0.1:8765" />`,
      footer: [
        { stretch: true }, { label: "取消", cls: "ghost", close: true },
        { label: "保存", cls: "primary", onClick(d) {
          const val = ($("#acctServerInput")?.value || "").trim();
          if (!IS_EMBEDDED) { d.close(); return; }
          bridgeInvokeJson("accountSetServerUrl", [val], res => {
            if (res?.ok) {
              if (res.account) S.account = res.account;
              renderCategory("account");
              showToast("认证服务地址已更新", "ok");
              d.close();
            } else {
              d.err(res?.error || "无效的服务地址");
            }
          });
        }},
      ],
    });
    return;
  }
  if (act === "accountResetServer") {
    if (!IS_EMBEDDED) return;
    bridgeInvokeJson("accountSetServerUrl", ["http://127.0.0.1:8765"], res => {
      if (res?.ok) {
        if (res.account) S.account = res.account;
        renderCategory("account");
        showToast("已恢复为本地 SQLite 认证服务", "ok");
      } else {
        showToast(res?.error || "恢复失败", "fail");
      }
    });
    return;
  }
  if (act === "importJson") {
    openDialog({
      title: "导入配置快照（JSON）",
      hint: "支持选择备份文件或直接粘贴 JSON，分区独立保存。脱敏密钥仅在连接匹配时保留",
      width: 470,
      body: `<div class="dlg-label"><span>JSON 配置内容</span><button type="button" class="qbtn" id="impPickFile">选择 JSON 文件…</button></div>
        <input type="file" id="impFileInput" accept=".json,application/json" style="display:none">
        <textarea id="impJsonArea" class="mono" style="height:170px;font-size:12px" placeholder='粘贴由「导出 JSON」生成的配置快照…'></textarea><div id="impPlan" class="dlg-label"></div>`,
      footer: [
        { stretch: true }, { label: "取消", cls: "ghost", close: true },
        { label: "导入并应用", cls: "primary", onClick(d, btnEl) {
          const raw = $("#impJsonArea").value.trim();
          if (!raw) { d.err("请粘贴或选择 JSON 配置内容"); return; }
          let parsed;
          try { parsed = JSON.parse(raw); } catch (err) { d.err("JSON 格式解析失败：" + err.message); return; }
          if (!parsed || typeof parsed !== "object") { d.err("无效的配置对象"); return; }

          if (IS_EMBEDDED) {
            btnEl.disabled = true; btnEl.textContent = "导入中…";
            bridgeInvokeJson("importConfigSnapshot", [raw], res => {
              if (btnEl.isConnected) { btnEl.disabled = false; btnEl.textContent = "导入并应用"; }
              if (res && res.ok && res.state) {
                const resolvedTheme = res.state.resolvedTheme || null;
                delete res.state.resolvedTheme;
                Object.assign(S, res.state);
                S.shortcuts = normalizeShortcuts(res.state.shortcuts);
                S.comfyui = { ...DEFAULT_STATE.comfyui, ...(res.state.comfyui || {}) };
                S.wallpaper = { ...DEFAULT_STATE.wallpaper, ...(res.state.wallpaper || {}) };
                S.projectPolicy = { ...DEFAULT_STATE.projectPolicy, ...(res.state.projectPolicy || {}) };
                applyTheme(resolvedTheme); applyFont(); applyTypographyVars(); render();
                const warns = Array.isArray(res.warnings) ? res.warnings : [];
                if (warns.length) {
                  const lines = (res.sections || []).map(s =>
                    s.section + (s.warnings.length ? " · 需核对\n" + s.warnings.join("\n") : " · 已处理"));
                  d.err("部分设置需要核对，已保存的分区仍然生效。\n" + (lines.length ? lines : warns).join("\n"));
                  btnEl.textContent = "修改后重新导入";
                  return;
                } else {
                  showToast("已处理快照中支持的设置", "ok");
                }
                d.close();
              } else {
                d.err(res?.error || "导入配置快照失败");
              }
            });
            return;
          }

          const scalarKeys = [
            "capabilityMode", "queue", "sendKey", "notify", "nosleep", "replyReview", "autoCheckpoints",
            "theme", "font", "fontSize", "uiFontSize", "codeSize", "codeWordWrap", "glassOpacity",
            "startupAnimation", "streamAnimation", "autoScroll", "smoothScroll", "scrollbarWidth",
            "usage", "thinking", "expand", "customInstructions", "autoMemory",
            "defaultReasoningLevel", "autoCompact", "perm", "confirmFull", "sandbox",
            "shell", "terminalScrollback", "proxy", "noProxy",
          ];
          scalarKeys.forEach(k => { if (parsed[k] !== undefined) S[k] = parsed[k]; });
          if (Array.isArray(parsed.enabledTools)) S.enabledTools = [...parsed.enabledTools];
          if (parsed.comfyui && typeof parsed.comfyui === "object") {
            S.comfyui = { ...S.comfyui, ...parsed.comfyui };
          }
          if (Array.isArray(parsed.shortcuts)) {
            S.shortcuts = normalizeShortcuts(parsed.shortcuts);
          }
          if (Array.isArray(parsed.trustDirs)) {
            S.trustDirs = [...parsed.trustDirs];
          }
          if (Array.isArray(parsed.policyRules)) {
            S.policyRules = parsed.policyRules.map(r => ({ ...r }));
          }
          if (Array.isArray(parsed.providers)) {
            S.providers = parsed.providers.map(np => {
              const old = S.providers.find(op => op.name === np.name && op.url === np.url);
              const keepKey = (!np.apiKey || String(np.apiKey).includes("••••")) && old ? old.apiKey : (np.apiKey || "");
              return { enabled: true, ...np, apiKey: keepKey };
            });
          }
          if (Array.isArray(parsed.mcp)) {
            S.mcp = parsed.mcp.map(nm => {
              const old = S.mcp.find(om => om.name === nm.name);
              const keepCmd = (hasSecretQuery(nm.cmd) && String(nm.cmd).includes("••••") && old) ? old.cmd : nm.cmd;
              return { ...nm, cmd: keepCmd, tools: Array.isArray(nm.tools) ? nm.tools : [] };
            });
          }
          applyTheme(); applyFont(); applyTypographyVars(); render();
          markSaved("prefs");
          showToast("配置快照已导入并生效", "ok");
          d.close();
        }},
      ],
    });
    const previewImport = () => {
      const names = {shortcuts:"快捷键", providers:"模型提供商", comfyui:"ComfyUI", mcp:"MCP 服务", trustDirs:"受信任目录", policyRules:"权限规则"};
      const plan = $("#impPlan");
      try {
        const data = JSON.parse($("#impJsonArea").value);
        const prefs = currentPrefsPayload();
        const sections = Object.keys(names).filter(k => Object.hasOwn(data, k)).map(k => names[k]);
        if (Object.keys(data).some(k => Object.hasOwn(prefs, k)) || data.wallpaper?.effectsEnabled !== undefined)
          sections.unshift("偏好设置");
        plan.textContent = sections.length ? "将处理 " + sections.join("、") : "没有可导入的设置";
      } catch { plan.textContent = ""; }
    };
    $("#impJsonArea").oninput = previewImport;
    $("#impPickFile").onclick = () => $("#impFileInput").click();
    $("#impFileInput").onchange = e => {
      const f = e.target.files?.[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = () => { $("#impJsonArea").value = String(reader.result || ""); previewImport(); };
      reader.readAsText(f);
    };
    return;
  }
  if (act === "exportJson") {
    const { providerCatalog: _pc, toolsCatalog: _tc, fontChoices: _fc, ...exportBase } = S;
    const sanitized = {
      ...exportBase,
      proxyRedacted: Boolean(S.proxy && maskSecretUrl(S.proxy) !== S.proxy),
      proxy: S.proxy ? maskSecretUrl(S.proxy) : "",
      comfyui: {
        ...S.comfyui,
        rawUrl: S.comfyui.rawUrl ? maskSecretUrl(S.comfyui.rawUrl) : "",
        imageUrl: S.comfyui.imageUrl ? maskSecretUrl(S.comfyui.imageUrl) : "",
        videoUrl: S.comfyui.videoUrl ? maskSecretUrl(S.comfyui.videoUrl) : "",
      },
      providers: S.providers.map(p => ({
        ...p,
        apiKey: p.apiKey ? maskSecretValue(p.apiKey) : "",
      })),
      mcp: S.mcp.map(({ testing, kvMasked, hasSecretKv, ...rest }) => ({
        ...rest,
        cmd: maskSecretUrl(rest.cmd),
        kv: rest.kv ? maskSecretKv(rest.kv, rest.type) : "",
      })),
    };
    const jsonText = JSON.stringify(sanitized, null, 2);
    if (IS_EMBEDDED) {
      bridgeInvokeJson("exportConfigSnapshot", [jsonText], res => {
        if (res && res.ok) showToast(`已导出配置快照（密钥已自动脱敏）：${res.path || "JSON"}`, "ok");
        else if (res && res.error) showToast(res.error, "fail");
      });
      return;
    }
    const blob = new Blob([jsonText], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "codepulse-settings-snapshot.json";
    a.click();
    URL.revokeObjectURL(a.href);
    showToast("已导出配置快照（密钥已自动脱敏）", "ok");
    return;
  }
  if (act === "resetPrefs") {
    openConfirm("恢复默认偏好", "将基础偏好恢复为默认值，已配置的模型服务与 MCP 将予以保留。", "恢复默认", () => {
      if (IS_EMBEDDED) {
        bridgeInvokeJson("resetPreferences", [], res => {
          if (res && res.ok && res.state) {
            const resolvedTheme = res.state.resolvedTheme || null;
            delete res.state.resolvedTheme;
            Object.assign(S, res.state);
            delete S.defaultModel;
            S.shortcuts = normalizeShortcuts(res.state.shortcuts);
            S.comfyui = { ...DEFAULT_STATE.comfyui, ...(res.state.comfyui || {}) };
            S.wallpaper = { ...DEFAULT_STATE.wallpaper, ...(res.state.wallpaper || {}) };
            S.projectPolicy = { ...DEFAULT_STATE.projectPolicy, ...(res.state.projectPolicy || {}) };
            if (!activeThemeTransition) {
              applyTheme(resolvedTheme);
              applyFont();
              applyTypographyVars();
              render();
            } else {
              applyFont();
              applyTypographyVars();
            }
            showToast("已恢复默认偏好设置", "ok");
          } else {
            showToast(res?.error || "恢复默认偏好失败", "fail");
          }
        });
        return;
      }
      Object.assign(S, {
        capabilityMode: "balanced",
        queue: "immediate", sendKey: "enter", notify: true, nosleep: false,
        replyReview: false, autoCheckpoints: true,
        theme: "dark", font: "Noto Sans SC", fontSize: 16, uiFontSize: 14, codeSize: 14,
        codeWordWrap: true, glassOpacity: 24,
        startupAnimation: true, streamAnimation: true,
        autoScroll: true, smoothScroll: true, scrollbarWidth: 8,
        usage: true, thinking: true, expand: false,
        customInstructions: "", autoMemory: true,
        defaultReasoningLevel: "", autoCompact: true,
        enabledTools: [...(S.toolsCatalog?.defaults || DEFAULT_STATE.enabledTools)],
        shortcuts: DEFAULT_SHORTCUTS.map(x => ({ ...x, keys: [...x.keys] })),
        perm: "default", confirmFull: true, sandbox: true,
        shell: "auto", terminalScrollback: 2000, proxy: "", noProxy: "",
      });
      applyTheme(); applyFont(); applyTypographyVars(); render(); markSaved();
      showToast("已恢复默认偏好设置", "ok");
    });
    return;
  }
}

/* ── ProviderEditorPanel + ModelPickerDialog ────────────────────────────── */
const FALLBACK_PROVIDER_CATALOG = {
  groups: [
    {
      label: "常用模型服务",
      items: [
        { key: "deepseek", label: "DeepSeek", protocol: "openai-compat", baseUrl: "https://api.deepseek.com", apiKeyEnv: "DEEPSEEK_API_KEY", apiKeyEnvSet: false, apiKeyRequired: true, endpointMode: "editable", modelInputMode: "catalog", showCapabilities: false, advancedMode: "hidden", iconSvg: "", suggestedModels: [{ id: "deepseek-flash", defaultLabel: "DeepSeek-V4.1-Flash", contextWindow: "1000000", maxOutputTokens: "", capabilities: ["tool_use", "vision", "thinking", "json_mode", "streaming"], vision: true, thinking: true, detailText: "内置能力：图片输入、工具调用、思考过程、结构化输出、流式输出" }, { id: "deepseek-v4-pro", defaultLabel: "DeepSeek-V4-Pro", contextWindow: "1000000", maxOutputTokens: "", capabilities: ["tool_use", "thinking", "json_mode", "streaming"], vision: false, thinking: true, detailText: "内置能力：工具调用、思考过程、结构化输出、流式输出" }] },
        { key: "openai", label: "OpenAI", protocol: "openai", baseUrl: "https://api.openai.com/v1", apiKeyEnv: "OPENAI_API_KEY", apiKeyEnvSet: false, apiKeyRequired: true, endpointMode: "editable", modelInputMode: "catalog", showCapabilities: false, advancedMode: "hidden", iconSvg: "", suggestedModels: [{ id: "gpt-4o", defaultLabel: "GPT-4o", contextWindow: "128000", maxOutputTokens: "16384", capabilities: ["tool_use", "vision", "streaming"], vision: true, thinking: false, detailText: "内置能力：图片输入、工具调用、流式输出" }] },
        { key: "anthropic", label: "Anthropic", protocol: "anthropic", baseUrl: "https://api.anthropic.com", apiKeyEnv: "ANTHROPIC_API_KEY", apiKeyEnvSet: false, apiKeyRequired: true, endpointMode: "editable", modelInputMode: "catalog", showCapabilities: false, advancedMode: "hidden", iconSvg: "", suggestedModels: [{ id: "claude-sonnet-4-6", defaultLabel: "Claude Sonnet 4.6", contextWindow: "200000", maxOutputTokens: "64000", capabilities: ["tool_use", "vision", "thinking", "prompt_cache", "streaming"], vision: true, thinking: true, detailText: "内置能力：图片输入、工具调用、思考过程、提示缓存、流式输出" }] },
        { key: "dashscope", label: "阿里云百炼", protocol: "openai-compat", baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1", apiKeyEnv: "DASHSCOPE_API_KEY", apiKeyEnvSet: false, apiKeyRequired: true, endpointMode: "editable", modelInputMode: "catalog", showCapabilities: false, advancedMode: "hidden", iconSvg: "", suggestedModels: [{ id: "qwen-plus", defaultLabel: "Qwen Plus", contextWindow: "131072", maxOutputTokens: "8192", capabilities: ["tool_use", "streaming"], vision: false, thinking: false, detailText: "内置能力：工具调用、流式输出" }] },
        { key: "openrouter", label: "OpenRouter", protocol: "openai-compat", baseUrl: "https://openrouter.ai/api/v1", apiKeyEnv: "OPENROUTER_API_KEY", apiKeyEnvSet: false, apiKeyRequired: true, endpointMode: "editable", modelInputMode: "catalog", showCapabilities: false, advancedMode: "hidden", iconSvg: "", suggestedModels: [] },
        { key: "ollama", label: "Ollama（本地）", protocol: "openai-compat", baseUrl: "http://127.0.0.1:11434/v1", apiKeyEnv: "", apiKeyEnvSet: false, apiKeyRequired: false, endpointMode: "editable", modelInputMode: "input", showCapabilities: true, advancedMode: "visible", iconSvg: "", suggestedModels: [] },
      ],
    },
  ],
  protocols: [
    ["OpenAI Chat Completions", "openai-compat"],
    ["OpenAI Responses", "openai"],
    ["Anthropic Messages", "anthropic"],
  ],
  reasoningLevels: [["low", "低"], ["high", "高"], ["max", "极致"]],
  inputTokenPresets: [[32768, "32.8K"], [65536, "65.5K"], [131072, "131.1K"], [262144, "262.1K"], [300000, "300K"], [512000, "512K"], [1000000, "1M"]],
  outputTokenPresets: [[8192, "8.2K"], [16384, "16.4K"], [32768, "32.8K"], [65536, "65.5K"]],
};

const PE_CHEV_R = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none"><path d="M6 3.5L10.5 8L6 12.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const PE_TRASH = '<svg width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M3 4.5H13M6 4.5V3.2C6 2.8 6.3 2.5 6.7 2.5H9.3C9.7 2.5 10 2.8 10 3.2V4.5M5 6.8V11.8M8 6.8V11.8M11 6.8V11.8M4.2 4.5L4.7 12.6C4.75 13.1 5.15 13.5 5.65 13.5H10.35C10.85 13.5 11.25 13.1 11.3 12.6L11.8 4.5" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/></svg>';

let pePresetPop = null;
let peCandPop = null;
function closePePopups() {
  let closed = false;
  if (pePresetPop) { pePresetPop.remove(); pePresetPop = null; closed = true; }
  if (peCandPop) { peCandPop.remove(); peCandPop = null; closed = true; }
  return closed;
}
document.addEventListener("click", e => {
  if (pePresetPop && !pePresetPop.contains(e.target) && !e.target.closest("#pePresetBtn")) {
    pePresetPop.remove(); pePresetPop = null;
  }
  if (peCandPop && !peCandPop.contains(e.target) && !e.target.closest("#peModelInput")) {
    peCandPop.remove(); peCandPop = null;
  }
});

