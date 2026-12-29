/* ==========================================================================
   7 个高内聚专业分类页面构建（全部统一 660px 画布 + 局部重绘支持）
   ========================================================================== */
function pageInnerShell(cat, inner, actions = "") {
  return `<div class="page-canvas">
    <div class="page-header">
      <div class="page-intro">
        <div class="page-title">${cat.title}</div>
        <div class="page-desc">${cat.desc}</div>
      </div>
      ${actions ? `<div class="page-actions">${actions}</div>` : ""}
    </div>
    ${inner}
  </div>`;
}

/* 1. 通用 */
function buildGeneralInner() {
  clearCombosByScope("general");
  let h = "";
  h += `<div class="sec"><div class="sec-h">对话与发送</div><div class="card">
    ${row("默认能力模式", "控制回答详略与篇幅预算（所有模型适用）",
      combo("capModeCombo", CAPABILITY_MODE_CHOICES, S.capabilityMode || "balanced", { w: 158, scope: "general" }),
      "能力 性能 快速 均衡 极致 fast balanced thorough")}
    ${row("后续消息", "运行中收到新消息的处理方式",
      seg("queueSeg", [["立即引导", "immediate"], ["排队发送", "queue"]], S.queue), "队列 排队 引导")}
    ${row("发送快捷键", "触发消息发送的按键方式",
      seg("sendSeg", [["Enter", "enter"], ["Ctrl+Enter", "ctrl_enter"]], S.sendKey), "回车 发送 快捷键")}
  </div></div>`;

  h += `<div class="sec"><div class="sec-h">运行环境</div><div class="card">
    ${row("后台完成提醒", "窗口在后台完成任务时提醒", sw("swNotify", S.notify), "通知 提醒")}
    ${row("长任务防休眠", "任务执行期间阻止设备休眠", sw("swNoSleep", S.nosleep), "休眠 唤醒 sleep")}
    ${row("回复审查", "发送最终回复前自动检查完整性与交付质量", sw("swReplyReview", S.replyReview !== false), "回复 审查 review")}
    ${row("自动检查点", "修改文件前自动创建可回退检查点", sw("swAutoCheckpoints", S.autoCheckpoints !== false), "检查点 checkpoint 回退 撤销")}
  </div></div>`;
  return pageInnerShell(CATEGORIES.find(c => c.id === "general"), h);
}
function buildGeneral() { return `<div class="page" data-cat="general">${buildGeneralInner()}</div>`; }

/* 2. 外观 */
function buildAppearanceInner() {
  clearCombosByScope("appearance");
  const themeCards = [
    ["light",  "浅色"],
    ["dark",   "深色"],
    ["system", "跟随系统"],
  ].map(([v, name]) => `
    <button class="tcard${S.theme === v ? " on" : ""}" data-theme-v="${v}" data-kw="主题 外观 ${name} light dark system">
      <div class="theme-schem"><div class="ts-side"></div><div class="ts-bar"></div><div class="ts-bar2"></div></div>
      <div class="theme-meta">
        <span class="theme-name">${name}</span>
        <span class="theme-check">✓</span>
      </div>
    </button>`).join("");

  const fontKw = "font family 字体 " + FONT_CHOICES.join(" ");
  const wp = S.wallpaper || { path: "", name: "", hasImage: false, effectsEnabled: false };
  const wpDesc = wp.hasImage ? `当前：${esc(wp.name || wp.path)}` : "窗口底层壁纸，随玻璃透明度透出";
  const wpBtns = `${btn("选择图片", "wallpaperPick", "xs")}${wp.hasImage ? `${btn("调整", "wallpaperAdjust", "xs")}${btn("移除", "wallpaperClear", "xs danger")}` : ""}`;
  const pluginRows = (Array.isArray(S.visualPlugins) ? S.visualPlugins : []).map(vp =>
    row(esc(vp.title), esc(vp.desc || ""), `<button class="abtn xs" data-act="visualPluginConfig" data-plugin-key="${esc(vp.key)}">配置</button>`, `插件 主题 动态壁纸 ${esc(vp.title)} ${esc(vp.key)}`)
  ).join("");

  let h = "";
  h += `<div class="sec"><div class="sec-h">主题模式</div><div class="theme-grid">${themeCards}</div></div>`;

  h += `<div class="sec"><div class="sec-h">字体与排版</div><div class="card">
    ${row("正文字体", "用于对话、输入框和文档预览",
      combo("fontCombo", FONT_CHOICES.map(f => [f, f]), S.font, { w: 214, scope: "appearance" }), fontKw)}
    ${row("正文字号", "调整正文阅读字号",
      `<div class="stepper"><button data-step="fontSize:-1" ${S.fontSize <= 13 ? "disabled" : ""}>−</button><span id="fontSizeVal">${S.fontSize} px</span><button data-step="fontSize:1" ${S.fontSize >= 18 ? "disabled" : ""}>+</button></div>`, "font size 字号")}
    ${row("界面字号", "侧栏、按钮和菜单可独立设置",
      combo("uiFontSizeCombo", [["跟随正文", "0"], ...[13, 14, 15, 16, 17, 18].map(n => [n + " px", String(n)])],
            String(S.uiFontSize), { scope: "appearance" }), "界面字号 侧栏 菜单 缩放")}
    ${row("代码与终端字号", "用于代码编辑、差异对比和终端（11–20 px）",
      `<div class="stepper"><button data-step="codeSize:-1" ${S.codeSize <= 11 ? "disabled" : ""}>−</button><span id="codeSizeVal">${S.codeSize} px</span><button data-step="codeSize:1" ${S.codeSize >= 20 ? "disabled" : ""}>+</button></div>`, "code terminal 字号")}
    ${row("代码视图自动换行", "关闭后长代码行支持横向滚动", sw("swCodeWordWrap", S.codeWordWrap !== false), "代码 自动换行 word wrap 横向滚动")}
    <div class="typo-preview" data-kw="实时排版预览 font preview">
      <div class="typo-preview-head">
        <span>实时排版预览</span>
        <span class="mono" id="typoPreviewMeta">${esc(S.font)} · ${S.fontSize}px / ${S.codeSize}px</span>
      </div>
      <div class="typo-prose">在 1440×900 分辨率下，平均帧率从 38.3 FPS 提升到 <strong>60 FPS</strong>。<br>核心表 <code style="font-family:var(--font-mono);background:var(--opt-hover-bg);padding:2px 7px;border-radius:6px;font-size:inherit;color:var(--ink);">risk_decision_result</code> 已完成 12 个场景校验。</div>
      <pre class="typo-code-box"><span class="tok-kw">export async function</span> <span class="tok-fn">streamProbe</span>(endpoint: string) {
  <span class="tok-cm">// 实时预览等宽字体与行高比例</span>
  <span class="tok-kw">return await</span> fetch(endpoint, { method: <span class="tok-fn">"HEAD"</span> });
}</pre>
    </div>
  </div></div>`;

  h += `<div class="sec"><div class="sec-h">壁纸与质感</div><div class="card">
    ${row("面板玻璃不透明度", "调整主界面面板的半透明遮罩浓度（0–80%）",
      `<div class="stepper"><button data-step="glassOpacity:-5" ${(S.glassOpacity ?? 40) <= 0 ? "disabled" : ""}>−</button><span id="glassOpacityVal">${S.glassOpacity ?? 40}%</span><button data-step="glassOpacity:5" ${(S.glassOpacity ?? 40) >= 80 ? "disabled" : ""}>+</button></div>`, "玻璃 毛玻璃 透明度 opacity")}
    ${row("当前壁纸", wpDesc, wpBtns, "壁纸 背景图片 wallpaper")}
    ${row("壁纸与玻璃动效", "启用动态壁纸与半透明玻璃视觉层", sw("swWallpaperEffects", Boolean(wp.effectsEnabled)), "动态壁纸 特效 质感")}
    ${pluginRows}
  </div></div>`;

  h += `<div class="sec"><div class="sec-h">动效与滚动</div><div class="card">
    ${row("启动动画", "应用启动时播放完整品牌开场动画", sw("swStartupAnim", S.startupAnimation !== false), "启动动画 boot animation")}
    ${row("流式动画", "模型回复逐字流式揭示（关闭后收到即显示）", sw("swStreamAnim", S.streamAnimation !== false), "流式动画 打字机 stream animation")}
    ${row("对话自动滚动", "模型输出时自动保持滚动到底部", sw("swAutoScroll", S.autoScroll !== false), "自动滚动 auto scroll")}
    ${row("平滑滚动", "启用更柔和的惯性滚轮滚动", sw("swSmoothScroll", S.smoothScroll !== false), "平滑滚动 smooth scroll")}
    ${row("滚动条宽度", "调整主界面滚动条粗细（6–16 px）",
      `<div class="stepper"><button data-step="scrollbarWidth:-1" ${(S.scrollbarWidth ?? 10) <= 6 ? "disabled" : ""}>−</button><span id="scrollbarWidthVal">${S.scrollbarWidth ?? 10} px</span><button data-step="scrollbarWidth:1" ${(S.scrollbarWidth ?? 10) >= 16 ? "disabled" : ""}>+</button></div>`, "滚动条 宽度 scrollbar")}
  </div></div>`;

  h += `<div class="sec"><div class="sec-h">对话展示</div><div class="card">
    ${row("Token 用量", "显示每轮对话的 Token 消耗", sw("swUsage", S.usage), "token 用量")}
    ${row("思考状态提示", "等待模型响应时显示简洁的思考状态", sw("swThinking", S.thinking), "thinking 思考")}
    ${row("默认展开过程", "自动展开操作详情", sw("swExpand", S.expand), "展开 折叠 工具记录")}
  </div></div>`;
  return pageInnerShell(CATEGORIES.find(c => c.id === "appearance"), h);
}
function buildAppearance() { return `<div class="page" data-cat="appearance">${buildAppearanceInner()}</div>`; }

/* 3. 快捷键 */
function buildShortcutsInner() {
  const renderCaps = keys => keys.map(k => `<span class="kbd">${esc(formatKeyLabel(k))}</span>`).join(`<span class="kbd-sep">+</span>`);
  const customRows = S.shortcuts.map(s => {
    const def = DEFAULT_SHORTCUTS.find(d => d.id === s.id);
    const isModified = def && s.keys.join("+") !== def.keys.join("+");
    const isRec = recordingShortcutId === s.id;
    const caps = isRec ? `按下组合键…` : renderCaps(s.keys);
    const auxBtn = isRec
      ? `<button class="qbtn" data-act="recordEsc" title="设为 Esc">录为 Esc</button><button class="qbtn" data-act="cancelRec">取消</button>`
      : (isModified ? `<button class="qbtn" data-act="resetOneShortcut" data-sid="${s.id}">恢复</button>` : "");
    return `<div class="row shortcut-row" data-kw="快捷键 常用与导航 ${esc(s.label)} ${esc(s.keys.join(" "))}">
      <div class="row-copy"><div class="row-title">${esc(s.label)}</div></div>
      <div class="row-ctl">
        <span class="shortcut-aux">${auxBtn}</span>
        <button class="keycap-btn${isRec ? " recording" : ""}" data-rec="${s.id}" title="重新录制">${caps}</button>
      </div>
    </div>`;
  }).join("");

  let h = `<div class="sec"><div class="sec-head"><span class="sec-h">常用与导航</span><span style="font-size:12px;color:var(--faint)">可点击键帽自定义</span></div><div class="card">${customRows}</div></div>`;

  h += getBuiltinShortcutSections().map(sec => {
    const rows = sec.items.map(it => `
      <div class="row shortcut-row" data-kw="快捷键 ${esc(sec.group)} ${esc(it.label)} ${esc(it.keys.join(" "))}">
        <div class="row-copy"><div class="row-title">${esc(it.label)}</div></div>
        <div class="row-ctl">
          <span class="keycap-static" title="内置快捷键">${renderCaps(it.keys)}</span>
        </div>
      </div>`).join("");
    return `<div class="sec"><div class="sec-head"><span class="sec-h">${esc(sec.group)}</span><span style="font-size:12px;color:var(--faint)">${esc(sec.badge)}</span></div><div class="card">${rows}</div></div>`;
  }).join("");

  return pageInnerShell(CATEGORIES.find(c => c.id === "shortcuts"), h, btn("恢复默认", "resetShortcuts", "xs", shortcutsAreDefault()));
}
function buildShortcuts() { return `<div class="page" data-cat="shortcuts">${buildShortcutsInner()}</div>`; }

/* 4. 规则与记忆 */
function buildMemoryInner() {
  const inst = String(S.customInstructions || "").trim();
  const instPreview = inst
    ? `已生效（${inst.length} 字）：${esc(inst.split(/\r?\n/).find(l => l.trim())?.slice(0, 40) || "")}${inst.length > 40 ? "…" : ""}`
    : "所有项目通用的回答约束与偏好指令";
  const notes = Array.isArray(S.memoryNotes) ? S.memoryNotes : [];
  const projCount = notes.filter(n => n.scope === "project").length;
  const userCount = notes.filter(n => n.scope === "user").length;
  const notesSummary = notes.length ? `项目 ${projCount} 条 · 全局 ${userCount} 条` : "暂无已存记忆笔记";
  const notesListHtml = notes.length
    ? `<div class="sub-list">${notes.map((n, i) => `
        <div class="sub-item" data-kw="记忆 memory ${esc(n.name)} ${esc(n.description || "")}">
          <span class="pill ${n.scope === "project" ? "ok" : ""}">${n.scope === "project" ? "项目" : "全局"}</span>
          <div style="flex:1;min-width:0;overflow:hidden">
            <div style="font-size:13px;color:var(--ink);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(n.name || n.filename)}</div>
            ${n.description ? `<div style="font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(n.description)}</div>` : ""}
          </div>
          <button class="qbtn danger" data-act="memoryDel" data-i="${i}">删除</button>
        </div>`).join("")}</div>`
    : `<div class="sub-item"><span style="font-size:13px;color:var(--faint)">暂无长期记忆笔记</span></div>`;

  let h = "";
  h += `<div class="sec"><div class="sec-h">全局指令</div><div class="card">
    ${row("全局自定义指令", instPreview, btn(inst ? "编辑" : "添加", "editCustomInstructions", "xs"), "全局 自定义指令 提示词 system prompt instructions")}
  </div></div>`;

  h += `<div class="sec"><div class="sec-h">长期记忆</div><div class="card">
    ${row("自动提取长期记忆", "自动从对话中沉淀用户偏好与项目经验", sw("swAutoMemory", S.autoMemory !== false), "自动 记忆 memory 提取")}
    ${row("已存记忆", notesSummary, btn("清空项目", "memoryClearProject", "xs danger", projCount === 0), "已存 记忆 清空 删除 memory")}
    ${notesListHtml}
  </div></div>`;
  return pageInnerShell(CATEGORIES.find(c => c.id === "memory"), h);
}
function buildMemory() { return `<div class="page" data-cat="memory">${buildMemoryInner()}</div>`; }

/* 5. 模型与服务（模型提供商、推理上下文配置与多模态引擎） */
function providerOriginLabel(origin) {
  if (origin === "project") return "项目级";
  if (origin === "magpie") return "Magpie";
  return "用户级";
}

function buildModelsInner() {
  clearCombosByScope("models");
  const allProviders = Array.isArray(S.providers) ? S.providers : [];
  const hasProjectOrigin = allProviders.some(p => p.origin === "project");
  const hasMagpieOrigin = allProviders.some(p => p.origin === "magpie");
  const hasMultiOrigin = hasProjectOrigin || hasMagpieOrigin;
  const activeFilter = hasMultiOrigin ? (S.providerOriginFilter || "all") : "all";
  if (!hasMultiOrigin && S.providerOriginFilter !== "all") S.providerOriginFilter = "all";
  const inSearch = (typeof searchInput !== "undefined" && searchInput && searchInput.value.trim());

  const visibleEntries = allProviders
    .map((p, i) => ({ p, i }))
    .filter(({ p }) => {
      if (inSearch || activeFilter === "all") return true;
      return (p.origin || "user") === activeFilter;
    });

  const provRows = visibleEntries.length
    ? visibleEntries.map(({ p, i }) => {
        const isOn = p.enabled !== false;
        const origin = p.origin || "user";
        const isManaged = !!p.managed || origin === "magpie";
        const originLabel = providerOriginLabel(origin);
        const modelList = (p.customModels && p.customModels.length) ? p.customModels : (p.models || []);
        const modelInfo = (p.customModels && p.customModels.length)
          ? `${p.customModels.length} 个自定义模型`
          : (p.models && p.models[0] !== "auto-fetched" ? `${p.models.length} 个模型` : "自动拉取");
        const latHtml = (isOn && p.latency)
          ? `<span class="lat-badge" id="provLat_${i}">${p.latency}ms</span>`
          : `<span class="lat-badge empty" id="provLat_${i}" aria-hidden="true"></span>`;
        const dotCls = !isOn ? "off" : (p.status === "ok" ? (origin === "project" && p.untrusted ? "amber" : "") : "fail");
        const originBadge = hasMultiOrigin ? `<span class="pill">${originLabel}</span>` : "";
        const trustBadge = (origin === "project" && p.untrusted) ? `<span class="pill warn" title="项目路由未受信任，已忽略">待信任</span>` : "";
        const ctlActions = isManaged
          ? `<span class="pill" title="由 Magpie 托管">Magpie 托管</span>`
          : `<button class="qbtn" data-act="providerEdit" data-i="${i}">编辑</button>
            <button class="qbtn danger" data-act="providerDel" data-i="${i}">删除</button>`;
        return `<div class="provider-row${isOn ? "" : " is-disabled"}" data-kw="模型 提供商 ${esc(p.name)} ${esc(p.url)} ${esc(originLabel)} ${esc(modelList.join(" "))}">
          <div class="provider-main">
            <span class="dot-s ${dotCls}"></span>
            <div class="provider-copy">
              <div class="row-title">
                <span>${esc(p.name)}</span>
                ${originBadge}
                ${trustBadge}
                ${!isOn ? `<span class="pill">已停用</span>` : ""}
              </div>
              <div class="provider-url">${p.untrusted ? "请编辑并确认连接后再使用" : esc(p.url || "默认端点")}</div>
            </div>
          </div>
          <div class="row-ctl" style="gap:6px">
            <span class="count-pill">${esc(modelInfo)}</span>
            ${latHtml}
            <button class="qbtn w-test" data-act="providerTest" data-i="${i}" ${!isOn ? "disabled" : ""}>测试</button>
            ${ctlActions}
            ${p.untrusted ? "" : sw("provSw_" + i, isOn)}
          </div>
        </div>`;
      }).join("")
    : (allProviders.length
        ? `<div class="row" data-kw="模型 提供商 筛选">
            <div class="row-copy">
              <div class="row-title" style="color:var(--muted);font-weight:400">当前来源下暂无模型提供商</div>
              <div class="row-desc">切换来源筛选即可查看其他层级的配置</div>
            </div>
            <div class="row-ctl"><button class="qbtn" data-prov-or="all">查看全部</button></div>
          </div>`
        : `<div class="row" data-kw="模型 提供商 添加">
            <div class="row-copy">
              <div class="row-title" style="color:var(--muted);font-weight:400">尚未配置模型提供商</div>
              <div class="row-desc">添加 OpenAI 兼容接口与密钥后，即可在对话中选用对应模型</div>
            </div>
            <div class="row-ctl">${btn("+ 添加提供商", "providerAdd", "xs")}</div>
          </div>`);

  const originFilterHtml = hasMultiOrigin
    ? `<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin:-2px 0 8px">
        <div class="origin-pills">
          <button class="origin-pill${activeFilter === "all" ? " on" : ""}" data-prov-or="all">全部来源 ${allProviders.length}</button>
          <button class="origin-pill${activeFilter === "user" ? " on" : ""}" data-prov-or="user">用户级</button>
          ${hasProjectOrigin ? `<button class="origin-pill${activeFilter === "project" ? " on" : ""}" data-prov-or="project">项目级</button>` : ""}
          ${hasMagpieOrigin ? `<button class="origin-pill${activeFilter === "magpie" ? " on" : ""}" data-prov-or="magpie">Magpie</button>` : ""}
        </div>
        <span style="font-size:11.5px;color:var(--faint)">新增默认写入用户级配置，编辑与删除写回各自来源文件</span>
      </div>`
    : "";

  let h = "";
  h += `<div class="sec">
    <div class="sec-head">
      <span class="sec-h">模型服务</span>
      ${btn("+ 添加模型提供商", "providerAdd", "xs primary")}
    </div>
    ${originFilterHtml}
    <div class="card">${provRows}</div>
  </div>`;

  h += `<div class="sec"><div class="sec-h">推理与上下文配置</div><div class="card">
    ${row("默认推理强度", "仅推理模型适用，未单独指定档位时默认生效",
      combo("reasoningCombo", REASONING_LEVEL_CHOICES, S.defaultReasoningLevel || "", { w: 158, scope: "models" }),
      "推理 思考 深度 reasoning effort")}
    ${row("长对话自动压缩上下文", "接近上下文窗口上限时自动归纳早期历史摘要",
      sw("swAutoCompact", S.autoCompact !== false), "自动压缩 上下文 摘要 compact context")}
  </div></div>`;

  const imgLatBadge = (S.comfyui.imageEnabled && S.comfyui.imageLatency)
    ? `<span class="lat-badge inline">${S.comfyui.imageLatency}ms</span>` : "";
  const vidLatBadge = (S.comfyui.videoEnabled && S.comfyui.videoLatency)
    ? `<span class="lat-badge inline">${S.comfyui.videoLatency}ms</span>` : "";

  const imgDispUrl = S.comfyui.imageUrl || S.comfyui.rawUrl || "";
  const imgDesc = S.comfyui.imageEnabled
    ? (imgDispUrl
        ? `ComfyUI · <span class="mono">${esc(imgDispUrl)}</span>${S.comfyui.imageWorkflowSummary ? ` · ${esc(S.comfyui.imageWorkflowSummary)}` : ""}`
        : "已启用工具 · 点击「配置」填写 ComfyUI 地址与工作流")
    : "已停用 · 开启开关即可启用生图服务";
  const vidDispUrl = S.comfyui.videoUrl || S.comfyui.rawUrl || "";
  const vidDesc = S.comfyui.videoEnabled
    ? (vidDispUrl
        ? `ComfyUI · <span class="mono">${esc(vidDispUrl)}</span> · ${esc(S.comfyui.workflow || "未配置工作流")}`
        : "已启用工具 · 点击「配置」填写 ComfyUI 地址与视频工作流")
    : "已停用 · 开启开关即可启用视频生成";

  h += `<div class="sec"><div class="sec-h">多模态生成引擎</div><div class="card">
    <div class="row" data-kw="图片生成 image comfyui 生图">
      <div class="row-copy"><div class="row-title"><span>图片生成</span>${imgLatBadge}</div><div class="row-desc" id="comfyImgDesc">${imgDesc}</div></div>
      <div class="row-ctl">${sw("swComfyImg", S.comfyui.imageEnabled)}${btn("配置", "mediaImage", "xs")}</div>
    </div>
    <div class="row" data-kw="视频生成 video comfyui 视频 工作流">
      <div class="row-copy"><div class="row-title"><span>视频生成</span>${vidLatBadge}</div><div class="row-desc" id="comfyVidDesc">${vidDesc}</div></div>
      <div class="row-ctl">${sw("swComfyVid", S.comfyui.videoEnabled)}${btn("配置", "mediaVideo", "xs")}</div>
    </div>
  </div></div>`;
  return pageInnerShell(CATEGORIES.find(c => c.id === "models"), h);
}
function buildModels() { return `<div class="page" data-cat="models">${buildModelsInner()}</div>`; }

/* 6. 工具（扩展能力快捷分组 + 全部内置工具细项开关） */
function buildToolsInner() {
  const catalog = S.toolsCatalog || DEFAULT_STATE.toolsCatalog;
  const caps = Array.isArray(catalog.capabilities) ? catalog.capabilities : [];
  const groups = Array.isArray(catalog.groups) ? catalog.groups : [];
  const enabledSet = new Set(Array.isArray(S.enabledTools) ? S.enabledTools : []);
  const totalTools = groups.reduce((acc, g) => acc + (g.items?.length || 0), 0);
  const enabledCount = enabledSet.size;

  const capRows = caps.map(cap => {
    const tList = Array.isArray(cap.tools) ? cap.tools : [];
    const onCount = tList.filter(t => enabledSet.has(t)).length;
    const allOn = tList.length > 0 && onCount === tList.length;
    const partial = onCount > 0 && onCount < tList.length;
    const partialPill = partial ? ` <span class="pill warn">部分启用 ${onCount}/${tList.length}</span>` : "";
    const isLastGroup = allOn && onCount === enabledCount;
    return `<div class="row" data-kw="工具 扩展能力 ${esc(cap.title)} ${esc(cap.desc)} ${esc(tList.join(" "))}">
      <div class="row-copy">
        <div class="row-title"><span>${esc(cap.title)}</span>${partialPill}</div>
        <div class="row-desc">${esc(cap.desc)}</div>
      </div>
      <div class="row-ctl">
        <button class="switch${allOn ? " on" : ""}" id="capSw_${esc(cap.key)}" role="switch" aria-checked="${allOn}" ${isLastGroup ? 'disabled title="至少保留一项"' : ""}></button>
      </div>
    </div>`;
  }).join("");

  const searching = typeof searchInput !== "undefined" && searchInput && !!searchInput.value.trim();
  const showAdvanced = toolsAdvancedExpanded || searching;
  const groupBlocks = groups.map(grp => {
    const itemsHtml = (grp.items || []).map(it => {
      const isOn = enabledSet.has(it.id);
      const isLast = isOn && enabledCount <= 1;
      return `<div class="row" data-kw="内置工具 高级设置 ${esc(grp.title)} ${esc(it.id)} ${esc(it.title)} ${esc(it.desc || "")}">
        <div class="row-copy">
          <div class="row-title">${esc(it.title)} <span class="pill mono" style="font-size:10.5px">${esc(it.id)}</span></div>
          ${it.desc ? `<div class="row-desc">${esc(it.desc)}</div>` : ""}
        </div>
        <div class="row-ctl">
          <button class="switch${isOn ? " on" : ""}" id="toolSw_${esc(it.id)}" role="switch" aria-checked="${isOn}" ${isLast ? 'disabled title="至少保留一项"' : ""}></button>
        </div>
      </div>`;
    }).join("");
    return `<div class="sec"><div class="sec-h">${esc(grp.title)}</div><div class="card">${itemsHtml}</div></div>`;
  }).join("");

  let h = "";
  h += `<div class="sec"><div class="sec-h">扩展能力</div><div class="card">${capRows}</div></div>`;
  const deps = S.toolsCatalog?.dependencies;
  if (deps) h += `<div class="sec"><div class="sec-h">本机依赖 · <span id="dependencyChecked">${esc(deps.checked)}</span> 检查</div><div class="card">
    ${row("浏览器操作", esc(deps.browser), "", "Playwright Chromium")}
    ${row("扫描件 OCR", esc(deps.ocr), "", "RapidOCR")}
  </div></div>`;
  h += `<div class="sec"><div class="sec-h">高级设置</div><div class="card">
    ${row("内置工具明细", `当前已启用 ${enabledCount} / ${totalTools || enabledCount} 项内置工具`,
      `${btn("恢复默认", "toolsResetDefaults", "xs")}${btn(showAdvanced ? "收起" : "展开全部", "toolsToggleAdvanced", "xs")}`,
      "高级设置 内置工具 全部 工具列表 开关")}
  </div></div>`;
  h += `<div id="toolsAdvBody" style="${showAdvanced ? "" : "display:none"}">${groupBlocks}</div>`;
  return pageInnerShell(CATEGORIES.find(c => c.id === "tools"), h, btn("恢复默认", "toolsResetDefaults", "xs"));
}
function buildTools() { return `<div class="page" data-cat="tools">${buildToolsInner()}</div>`; }

/* 5. MCP 服务 */
function mcpMatches(m) {
  if (typeof searchInput !== "undefined" && searchInput && searchInput.value.trim()) return true;
  if (S.mcpStatusFilter === "enabled" && !m.enabled) return false;
  if (S.mcpStatusFilter === "disabled" && m.enabled) return false;
  if (S.mcpOriginFilter !== "all" && m.origin !== S.mcpOriginFilter) return false;
  return true;
}

function mcpOriginLabel(origin) {
  if (origin === "bundled") return "应用自带";
  if (origin === "project") return "项目级";
  return "用户级";
}
function mcpStatePillHtml(m) {
  if (!m.enabled) return `<span class="pill">已停用</span>`;
  if (m.testing) return `<span class="pill warn">测试中…</span>`;
  if (m.probe) {
    return m.probe.ok
      ? `<span class="pill ok">已连接 · ${m.probe.ms}ms</span>`
      : `<span class="pill deny">连接失败</span>`;
  }
  if (m.origin === "project" && !m.trusted) return `<span class="pill warn">待信任</span>`;
  return `<span class="pill ok">就绪</span>`;
}

function buildMcpInner() {
  const total = S.mcp.length;
  const en = S.mcp.filter(m => m.enabled).length;
  const hasProjectOrigin = S.mcp.some(m => m.origin === "project");
  const list = [...S.mcp].sort((a, b) => a.name.localeCompare(b.name));
  const visibleByFilter = list.filter(mcpMatches).length;
  const isTestingAll = !!mcpBatchState;

  const gridHtml = list.length
    ? `<div class="mcp-grid" id="mcpGrid"${visibleByFilter === 0 ? ' style="display:none"' : ""}>${list.map(m => {
        const idx = S.mcp.indexOf(m);
        const dotCls = !m.enabled ? "off" : (m.testing ? "amber" : (m.probe && !m.probe.ok ? "fail" : (m.origin === "project" && !m.trusted ? "amber" : "")));
        const originLabel = mcpOriginLabel(m.origin);
        const statePill = mcpStatePillHtml(m);
        const safeBrief = hasSecretQuery(m.cmd) ? `${(m.cmd.split("://")[1] || m.cmd).split("?")[0]} · 已含密钥` : (m.brief || m.cmd);
        const hiddenByFilter = !mcpMatches(m);
        return `<div class="mcp-card${m.enabled ? "" : " disabled"}" tabindex="0" role="button" data-mcpcard="${idx}"${hiddenByFilter ? ' style="display:none"' : ""} data-kw="mcp ${esc(m.name)} ${esc(m.type)} ${esc(safeBrief)} ${originLabel}">
          <div class="mcp-top">
            <div class="mcp-id">
              <span class="dot-s ${dotCls}" id="mcpDot_${idx}"></span>
              <span class="mcp-name">${esc(m.name)}</span>
            </div>
            ${sw("mcpSw_" + idx, m.enabled)}
          </div>
          <div class="mcp-mid">
            <span class="pill proto">${m.type.toUpperCase()}</span>
            <span class="mcp-brief" title="${esc(safeBrief)}">${esc(safeBrief)}</span>
          </div>
          <div class="mcp-foot">
            <div class="mcp-foot-left">
              <span class="pill">${originLabel}</span>
              <span id="mcpState_${idx}">${statePill}</span>
            </div>
            <span class="mcp-arrow">→</span>
          </div>
        </div>`;
      }).join("")}</div>
      <div class="card" id="mcpFilterEmpty"${visibleByFilter > 0 ? ' style="display:none"' : ""}>
        <div class="row">
          <div class="row-desc">当前筛选条件下暂无 MCP 服务</div>
          <div class="row-ctl">${btn("重置筛选", "mcpResetFilter", "xs")}</div>
        </div>
      </div>`
    : `<div class="card"><div class="row">
        <div class="row-copy">
          <div class="row-title" style="color:var(--muted);font-weight:400">尚未配置 MCP 服务</div>
          <div class="row-desc">添加本地命令（stdio）或远程 HTTP 服务以扩展工具能力</div>
        </div>
        <div class="row-ctl">${btn("+ 添加服务", "mcpAddModal", "xs")}</div>
      </div></div>`;

  const h = `<div class="sec">
    <div class="mcp-toolbar" id="mcpToolbar">
      <div class="seg" id="mcpStatusTabs">
        <button data-mcp-st="all" class="${S.mcpStatusFilter === "all" ? "on" : ""}">全部 ${total}</button>
        <button data-mcp-st="enabled" id="mcpTabEnabled" class="${S.mcpStatusFilter === "enabled" ? "on" : ""}">已启用 ${en}</button>
        <button data-mcp-st="disabled" id="mcpTabDisabled" class="${S.mcpStatusFilter === "disabled" ? "on" : ""}">已停用 ${total - en}</button>
      </div>
      <div class="origin-pills">
        <button class="origin-pill${S.mcpOriginFilter === "all" ? " on" : ""}" data-mcp-or="all">全部来源</button>
        <button class="origin-pill${S.mcpOriginFilter === "bundled" ? " on" : ""}" data-mcp-or="bundled">应用自带</button>
        ${hasProjectOrigin ? `<button class="origin-pill${S.mcpOriginFilter === "project" ? " on" : ""}" data-mcp-or="project">项目级</button>` : ""}
        <button class="origin-pill${S.mcpOriginFilter === "user" ? " on" : ""}" data-mcp-or="user">用户级</button>
      </div>
    </div>
    <div class="mcp-search-note" id="mcpSearchNote">
      <span>全局搜索中 · 已临时忽略状态与来源筛选</span>
    </div>
    ${gridHtml}
  </div>`;

  const batchBtn = isTestingAll
    ? btn("停止测试", "mcpStopTestAll", "xs w-testall warn-btn")
    : btn("全部测试", "mcpTestAll", "xs w-testall", en === 0);
  const actions = `${batchBtn}${btn("+ 添加服务", "mcpAddModal", "xs primary")}`;
  return pageInnerShell(CATEGORIES.find(c => c.id === "mcp"), h, actions);
}
function buildMcp() { return `<div class="page" data-cat="mcp">${buildMcpInner()}</div>`; }

/* 局部更新单个 MCP 卡片状态（保留开关过渡动画与抽屉状态） */
function mcpServerKey(m) {
  return `${m?.origin || "user"}:${m?.name || ""}`;
}
function syncMcpFilterVisibility() {
  const inSearch = typeof searchInput !== "undefined" && searchInput && searchInput.value.trim();
  if (inSearch) return;
  let visibleCount = 0;
  document.querySelectorAll(".mcp-card").forEach(cardEl => {
    const m = S.mcp[+cardEl.dataset.mcpcard];
    const show = Boolean(m && mcpMatches(m));
    cardEl.style.display = show ? "" : "none";
    if (show) visibleCount++;
  });
  const gridEl = document.getElementById("mcpGrid");
  const emptyEl = document.getElementById("mcpFilterEmpty");
  if (gridEl) gridEl.style.display = visibleCount === 0 ? "none" : "";
  if (emptyEl) emptyEl.style.display = visibleCount > 0 ? "none" : "";
}
function syncMcpDrawerToggleUi(idx) {
  if (activeDrawerIdx !== idx) return;
  const m = S.mcp[idx];
  if (!m) return;
  const tools = ensureMcpTools(m);
  const enabledToolsCount = tools.filter(t => t.enabled !== false).length;
  const drDot = document.getElementById("drMcpDot");
  const drState = document.getElementById("drMcpState");
  const drSw = document.getElementById("drMcpSw_" + idx);
  const drToggleBtn = document.getElementById("drToggleBtn");
  const drProbeBtn = document.getElementById("drProbeBtn");
  const drProbeSummary = document.getElementById("drProbeSummary");
  const drTrustBtn = document.getElementById("drTrustBtn");
  if (drDot) {
    const dotCls = !m.enabled ? "off" : (m.testing ? "amber" : (m.probe && !m.probe.ok ? "fail" : ""));
    drDot.className = `dot-s ${dotCls}`;
  }
  if (drState) drState.innerHTML = mcpStatePillHtml(m);
  if (drSw) {
    drSw.classList.toggle("on", m.enabled);
    drSw.setAttribute("aria-checked", String(m.enabled));
  }
  if (drToggleBtn) drToggleBtn.textContent = m.enabled ? "停用" : "启用";
  if (drProbeBtn) {
    drProbeBtn.disabled = !m.enabled || m.testing || (m.origin === "project" && !m.trusted);
    drProbeBtn.textContent = m.testing ? "测试中…" : "测试连接";
  }
  if (drProbeSummary) {
    drProbeSummary.innerHTML = m.testing
      ? "正在测试服务连通性…"
      : (m.probe
        ? (m.probe.ok
          ? `<span style="color:var(--ok-text)">连接正常</span> · 响应延迟 <span class="mono">${m.probe.ms}ms</span>${tools.length ? ` · 已启用 <span class="mono">${enabledToolsCount}/${tools.length}</span> 个工具` : ""}`
          : `<span style="color:var(--danger)">连接失败</span> · ${esc(m.probe.msg || "请检查启动命令或网络")}`)
        : (m.enabled ? "点击「测试连接」检查服务连通性并拉取真实工具列表" : "请先启用后再测试连接"));
  }
  if (drTrustBtn) {
    drTrustBtn.style.display = (m.origin === "project" && !m.trusted && m.enabled) ? "" : "none";
  } else if (m.origin === "project" && !m.trusted && m.enabled) {
    openMcpDrawer(idx, true);
  }
}
function syncMcpCardUi(idx) {
  const m = S.mcp[idx];
  if (!m) return;
  const card = document.querySelector(`.mcp-card[data-mcpcard="${idx}"]`);
  const swEl = document.getElementById("mcpSw_" + idx);
  const dotEl = document.getElementById("mcpDot_" + idx);
  const stEl = document.getElementById("mcpState_" + idx);
  if (card) card.classList.toggle("disabled", !m.enabled);
  if (swEl) {
    swEl.classList.toggle("on", m.enabled);
    swEl.setAttribute("aria-checked", String(m.enabled));
  }
  if (dotEl) {
    const dotCls = !m.enabled ? "off" : (m.testing ? "amber" : (m.probe && !m.probe.ok ? "fail" : (m.origin === "project" && !m.trusted ? "amber" : "")));
    dotEl.className = `dot-s ${dotCls}`;
  }
  if (stEl) {
    stEl.innerHTML = mcpStatePillHtml(m);
  }
  const en = S.mcp.filter(x => x.enabled).length;
  const tEn = document.getElementById("mcpTabEnabled");
  const tDis = document.getElementById("mcpTabDisabled");
  if (tEn) tEn.textContent = `已启用 ${en}`;
  if (tDis) tDis.textContent = `已停用 ${S.mcp.length - en}`;
  const batchBtn = document.querySelector('[data-act="mcpTestAll"], [data-act="mcpStopTestAll"]');
  if (batchBtn) {
    if (mcpBatchState) {
      batchBtn.dataset.act = "mcpStopTestAll";
      batchBtn.textContent = "停止测试";
      batchBtn.classList.add("warn-btn");
      batchBtn.disabled = false;
    } else {
      batchBtn.dataset.act = "mcpTestAll";
      batchBtn.textContent = "全部测试";
      batchBtn.classList.remove("warn-btn");
      batchBtn.disabled = en === 0;
    }
  }
  syncNav();
}

/* 6. 权限与安全 */
function buildPermissionsInner() {
  const isBypass = S.perm === "bypassPermissions";
  const permSegHtml = `<div class="seg eq" id="permSeg">
    <button data-v="default" class="${!isBypass ? "on" : ""}">默认</button>
    <button data-v="bypassPermissions" class="${isBypass ? "on warn-seg" : ""}">完全访问</button>
  </div>`;

  const folderIco = `<span class="dir-ico" aria-hidden="true"><svg width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M2 4.2C2 3.54 2.54 3 3.2 3H6.3L7.6 4.4H12.8C13.46 4.4 14 4.94 14 5.6V11.8C14 12.46 13.46 13 12.8 13H3.2C2.54 13 2 12.46 2 11.8V4.2Z" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/></svg></span>`;
  const dirRows = S.trustDirs.length
    ? `<div class="sub-list">${S.trustDirs.map((d, i) => `
        <div class="sub-item dir-row" data-kw="受信任 目录 ${esc(d)}">
          ${folderIco}
          <span class="mono" style="flex:1;min-width:0;font-size:13px;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(d)}</span>
          <button class="qbtn ico-only" data-act="dirOpen" data-i="${i}" title="打开目录" aria-label="在资源管理器中打开">${ICO.extFolder}</button>
          <button class="qbtn danger" data-act="dirDel" data-i="${i}">移除</button>
        </div>`).join("")}</div>`
    : `<div class="sub-item"><span style="font-size:13px;color:var(--faint)">暂无项目外受信任目录</span></div>`;

  const pp = S.projectPolicy || { path: ".codepulse/permissions.yaml", count: 0, hasPending: false };
  const ppDesc = pp.count > 0
    ? (pp.hasPending ? `检测到待确认的项目扩权规则（${esc(pp.path)}）` : `已加载 ${pp.count} 份项目权限配置（${esc(pp.path)}）`)
    : "当前工作区未配置 .codepulse/permissions.yaml";

  let h = "";
  h += `<div class="sec"><div class="sec-h">执行授权</div><div class="card">
    ${row("默认权限", "文件修改与命令执行的授权模式", permSegHtml, "权限 授权 默认 完全访问")}
    ${row("切换完全访问时确认", "开启完全访问前弹窗确认", sw("swConfirmFull", S.confirmFull), "安全 确认 完全访问")}
    ${row("系统命令沙箱", "Windows 限制进程权限、资源和剪贴板，仍可访问用户文件和网络。Linux 和 macOS 限制目录和网络访问。", sw("swSandbox", S.sandbox), "sandbox 沙箱")}
  </div></div>`;

  h += `<div class="sec"><div class="sec-h">放行与拦截规则</div>
    <div class="card">
      ${row("命令与工具放行规则", `已配置 ${S.policyRules.length} 条个人放行与拦截规则（permissions.yaml）`, btn("管理规则", "policyView", "xs"), "权限 规则 放行 允许 拦截 allow deny permissions.yaml")}
    </div>
  </div>`;

  h += `<div class="sec"><div class="sec-h">目录与项目信任</div>
    <div class="card">
      ${row("项目权限配置", ppDesc, btn("查看配置", "projectPolicyInspect", "xs"), "项目权限 配置 规则 permissions.yaml policy")}
      ${S.configTrusted ? row("项目配置路由信任", "此项目有保存的连接授权。各模型的当前状态见模型设置。", btn("撤销信任", "revokeConfigTrust", "xs danger"), "路由 信任 安全 配置") : ""}
      ${row("受信任附加目录", `已授权 ${S.trustDirs.length} 个目录`, btn("+ 添加目录", "dirAdd", "xs"), "受信任 目录 白名单")}
      ${dirRows}
    </div>
  </div>`;
  return pageInnerShell(CATEGORIES.find(c => c.id === "permissions"), h);
}
function buildPermissions() { return `<div class="page" data-cat="permissions">${buildPermissionsInner()}</div>`; }

/* 9. 终端与网络 */
function buildSystemInner() {
  clearCombosByScope("system");
  const shellKw = "shell bash powershell cmd " + SHELL_CHOICES.map(x => x.join(" ")).join(" ");
  const proxyDesc = S.proxy
    ? `<span class="mono">${esc(S.proxy)}</span>${S.noProxy ? ` · 直连例外 <span class="mono">${esc(S.noProxy)}</span>` : ""}`
    : "跟随系统环境变量";
  let h = "";
  h += `<div class="sec"><div class="sec-h">终端与网络</div><div class="card">
    ${row("默认终端 Shell", "命令执行与内置终端默认 Shell",
      combo("shellCombo", SHELL_CHOICES, S.shell, { w: 168, scope: "system" }), shellKw)}
    ${row("终端回滚行数", "内置终端历史输出缓冲区最大行数",
      combo("scrollbackCombo", SCROLLBACK_CHOICES, String(S.terminalScrollback || 2000), { w: 168, scope: "system" }),
      "终端 回滚 缓冲区 行数 scrollback")}
    ${row("网络代理", proxyDesc,
      btn(S.proxy ? "修改" : "配置", "proxyConfig"), "proxy http socks 网络代理 no_proxy 直连")}
  </div></div>`;

  h += `<div class="sec"><div class="sec-h">配置与数据</div><div class="card">
    ${row("本地配置文件", `<span class="mono">${esc(S.configPath)}</span>`,
      `<button class="qbtn ico-only" data-act="openConfigPath" title="打开目录" aria-label="在资源管理器中打开">${ICO.extFolder}</button>${btn("复制路径", "copyConfigPath", "xs")}`,
      "config 配置 路径")}
    ${row("配置快照备份与恢复", "导入或导出完整 JSON 配置（自动脱敏密钥并保留本机原密钥）",
      `${btn("导入 JSON", "importJson", "xs")}${btn("导出 JSON", "exportJson", "xs")}`, "导出 导入 备份 json 脱敏")}
    ${row("恢复默认偏好", "重置基础偏好为默认值，保留服务与 MCP 配置",
      btn("恢复默认", "resetPrefs", "danger"), "重置 恢复默认 reset")}
  </div></div>`;
  return pageInnerShell(CATEGORIES.find(c => c.id === "system"), h);
}
function buildSystem() { return `<div class="page" data-cat="system">${buildSystemInner()}</div>`; }

function buildAccountInner() {
  const a = S.account || {};
  const user = a.account || null;
  const signedIn = !!(a.signedIn && user);
  const loggingIn = !!a.loggingIn;
  const displayName = signedIn ? (user.nickname || user.username || "已登录用户") : "未登录";
  const sub = signedIn
    ? (user.email ? `${user.email} · @${user.username}` : `@${user.username}`)
    : "当前处于本地游客模式，模型配置与历史对话照常可用";
  const initials = (displayName || "U").slice(0, 1).toUpperCase();
  const avatarHtml = signedIn && user.avatar_url
    ? `<div class="acct-avatar"><img src="${esc(user.avatar_url)}" alt=""></div>`
    : `<div class="acct-avatar${signedIn ? "" : " guest"}">${signedIn ? esc(initials) : "?"}</div>`;

  let heroBtns = "";
  if (loggingIn) {
    heroBtns = btn("取消登录", "accountCancelLogin", "xs");
  } else if (signedIn) {
    heroBtns = `${btn("切换账号", "accountSwitch", "xs")}${btn("退出登录", "accountLogout", "danger xs")}`;
  } else {
    heroBtns = btn("登录 / 注册", "accountLogin", "primary xs");
  }

  let banner = "";
  if (loggingIn && a.statusText) {
    banner = `<div class="acct-banner">${esc(a.statusText)}</div>`;
  } else if (a.lastError) {
    banner = `<div class="acct-banner err">${esc(a.lastError)}</div>`;
  }

  let h = `<div class="sec"><div class="sec-h">账号状态</div><div class="card">
    <div class="acct-hero">
      ${avatarHtml}
      <div class="acct-meta">
        <div class="acct-name-row">
          <span class="acct-name">${esc(displayName)}</span>
          <span class="acct-pill${signedIn ? " ok" : ""}">${signedIn ? "已登录" : "游客模式"}</span>
        </div>
        <div class="acct-sub">${esc(sub)}</div>
      </div>
      <div class="acct-actions">${heroBtns}</div>
    </div>
    ${banner}
  </div></div>`;

  if (S.quotaEnabled) h += buildProviderQuotaSectionHtml();

  if (signedIn) {
    h += `<div class="sec"><div class="sec-h">个人资料</div><div class="card">
      ${row("昵称", "显示在侧栏底部账号栏与账号菜单中",
        `<input class="acct-input" id="acctNickInput" type="text" maxlength="40" value="${esc(user.nickname || user.username || "")}" placeholder="输入昵称" />${btn("保存", "accountSaveProfile", "xs")}`,
        "昵称 nickname profile 资料")}
      ${row("头像", "支持 PNG / JPEG / WebP，自动裁切为正方形并压缩至 256 KB 以内",
        `${btn("选择图片", "accountPickAvatar", "xs")}${user.avatar_url ? btn("移除", "accountClearAvatar", "xs") : ""}`,
        "头像 avatar 图片 上传")}
    </div></div>`;
  } else {
    h += `<div class="sec"><div class="sec-h">登录说明</div><div class="card">
      ${row("外部浏览器 SSO 登录", "点击「登录 / 注册」将打开系统浏览器完成认证，桌面端不会接触密码。",
        btn("前往浏览器登录", "accountLogin", "xs", loggingIn), "sso 登录 注册 browser")}
    </div></div>`;
  }

  const serverUrl = a.serverUrl || "http://127.0.0.1:8765";
  const serverKind = a.isLocalServer ? "本地 SQLite 服务（按需自动启动）" : "自定义远程服务";
  h += `<div class="sec"><div class="sec-h">认证服务与安全</div><div class="card">
    ${row("认证服务地址", `<span class="mono">${esc(serverUrl)}</span> · ${esc(serverKind)}`,
      `${btn("修改", "accountConfigServer", "xs")}${!a.isLocalServer ? btn("恢复本地", "accountResetServer", "xs") : ""}`,
      "server url 认证 服务 sqlite sso")}
    ${row("本地凭证保护", "使用 PKCE S256 授权码校验与字段级加密落盘，换机或密钥变化时自动提示重登",
      `<span class="acct-pill">${esc(a.encryption || "DPAPI + AES-256-GCM")}</span>`,
      "dpapi aes gcm 加密 安全")}
  </div></div>`;
  return pageInnerShell(CATEGORIES.find(c => c.id === "account"), h);
}
