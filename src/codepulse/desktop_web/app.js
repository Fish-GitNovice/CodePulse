// CodePulse NEXT — mature native Chromium 3-pane workspace client.
const TOKEN_KEY = "codepulse_next_token";

function readAndStripToken() {
  const hash = location.hash || "";
  const match = hash.match(/(?:^#|&)token=([^&]+)/);
  if (match) {
    const tok = decodeURIComponent(match[1]);
    sessionStorage.setItem(TOKEN_KEY, tok);
    history.replaceState(null, "", location.pathname + location.search);
    return tok;
  }
  return sessionStorage.getItem(TOKEN_KEY) || "";
}

const state = {
  token: readAndStripToken(),
  projects: [],
  activeProject: "",
  providers: [],
  sessions: [],
  sessionFilter: "",
  activeSessionId: "",
  running: false,
  abortCtrl: null,
  attachments: [],
  currentDirRel: "",
  openCodeFile: null,
  codeDirty: false,
  openPreview: null,
  expandedToolCards: new Map(),
  terminalId: "",
  terminalAbort: null,
};

const $ = (id) => document.getElementById(id);

function showToast(text, ms = 2600) {
  const el = $("toast");
  el.textContent = text;
  el.classList.remove("is-hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("is-hidden"), ms);
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function highlightCode(raw, lang = "") {
  const l = (lang || "").toLowerCase();
  const escaped = escapeHtml(raw);
  if (!["js", "javascript", "ts", "typescript", "mjs", "py", "python", "json", "css", "html", "sh", "bash", "powershell", "ps1"].includes(l)) {
    return escaped;
  }
  return escaped.replace(
    /(\/\/[^\n]*|#[^\n]*)|(&quot;(?:\\.|[^&])*?&quot;|&#39;(?:\\.|[^&])*?&#39;|'(?:\\.|[^'])*')|\b(const|let|var|function|return|if|else|for|while|async|await|class|import|export|from|def|try|catch|except|finally|True|False|None|true|false|null|new|throw|raise|with|as|in|of)\b|\b(\d+(?:\.\d+)?)\b/g,
    (m, com, str, kw, num) => {
      if (com) return `<span class="tok-com">${com}</span>`;
      if (str) return `<span class="tok-str">${str}</span>`;
      if (kw) return `<span class="tok-kw">${kw}</span>`;
      if (num) return `<span class="tok-num">${num}</span>`;
      return m;
    }
  );
}

function renderMarkdown(raw) {
  const src = String(raw ?? "");
  const blocks = [];
  let text = src.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_m, lang, code) => {
    const idx = blocks.length;
    blocks.push(
      `<div class="code-block"><div class="code-block-head"><span>${escapeHtml(lang || "text")}</span>` +
      `<button class="btn-ghost copy-snippet" type="button">复制</button></div>` +
      `<pre><code>${highlightCode(code, lang)}</code></pre></div>`
    );
    return `\u0000BLOCK_${idx}\u0000`;
  });

  // Tables (simple GFM pipe tables)
  const lines = text.split("\n");
  const out = [];
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]+\s*$/.test(lines[i + 1])) {
      const headers = line.split("|").map((c) => c.trim()).filter((c, idx, arr) => !(c === "" && (idx === 0 || idx === arr.length - 1)));
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
        const cols = lines[i].split("|").map((c) => c.trim()).filter((c, idx, arr) => !(c === "" && (idx === 0 || idx === arr.length - 1)));
        rows.push(cols);
        i++;
      }
      i--;
      const thead = `<tr>${headers.map((h) => `<th>${escapeHtml(h)}</th>`).join("")}</tr>`;
      const tbody = rows.map((r) => `<tr>${r.map((c) => `<td>${escapeHtml(c)}</td>`).join("")}</tr>`).join("");
      const idx = blocks.length;
      blocks.push(`<table><thead>${thead}</thead><tbody>${tbody}</tbody></table>`);
      out.push(`\u0000BLOCK_${idx}\u0000`);
      continue;
    }
    out.push(line);
  }

  let html = escapeHtml(out.join("\n"));
  html = html.replace(/`([^`\n]+)`/g, "<code>$1</code>");
  html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  html = html.replace(/^&gt; (.+)$/gm, "<blockquote>$1</blockquote>");
  html = html.replace(/^---$/gm, "<hr/>");
  html = html.replace(/^### (.+)$/gm, "<h3>$1</h3>");
  html = html.replace(/^## (.+)$/gm, "<h2>$1</h2>");
  html = html.replace(/^# (.+)$/gm, "<h1>$1</h1>");
  html = html.replace(/^(?:[-*] .+(?:\n|$))+/gm, (m) => `<ul>${m.trim().split("\n").map((li) => `<li>${li.replace(/^[-*] /, "")}</li>`).join("")}</ul>`);
  html = html.replace(/\n{2,}/g, "</p><p>");
  html = `<p>${html.replace(/\n/g, "<br/>")}</p>`;
  html = html.replace(/\u0000BLOCK_(\d+)\u0000/g, (_m, i) => `</p>${blocks[Number(i)]}<p>`);
  html = html.replace(/<p>\s*<\/p>/g, "");
  return html;
}

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (state.token) headers["Authorization"] = `Bearer ${state.token}`;
  if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
  const resp = await fetch(path, { ...opts, headers });
  if (!resp.ok) {
    let detail = `${resp.status}`;
    try {
      const data = await resp.json();
      detail = data.error || detail;
    } catch (_e) {}
    throw new Error(detail);
  }
  return resp;
}
const apiJson = async (path, opts = {}) => (await api(path, opts)).json();

function setStatus(text, kind = "") {
  const el = $("connectionStatus");
  el.textContent = text;
  el.className = "status-line" + (kind ? ` ${kind}` : "");
}

function setRunning(flag) {
  state.running = flag;
  $("runIndicator").classList.toggle("is-hidden", !flag);
  $("btnStop").classList.toggle("is-hidden", !flag);
  $("btnSend").textContent = flag ? "插话" : "发送";
}

function formatBytes(n) {
  if (!n) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

// ---------- Tabs ----------
function switchWsTab(tab) {
  const map = { files: "viewFiles", code: "viewCode", preview: "viewPreview", git: "viewGit", terminal: "viewTerminal" };
  const btnMap = { files: "tabFiles", code: "tabCode", preview: "tabPreview", git: "tabGit", terminal: "tabTerminal" };
  for (const [k, vid] of Object.entries(map)) {
    $(vid).classList.toggle("is-hidden", k !== tab);
    $(btnMap[k]).classList.toggle("active", k === tab);
  }
  $("previewControls").classList.toggle("is-hidden", tab !== "preview");
  if (tab === "git") loadGitStatus();
  if (tab === "terminal") ensureTerminal();
}

// ---------- Bootstrap / Projects / Sessions ----------
async function loadBootstrap() {
  try {
    const data = await apiJson("/api/bootstrap");
    state.projects = data.projects || [];
    state.activeProject = data.active_project || (state.projects[0]?.path || "");
    state.providers = data.providers || [];
    renderProjectSelect();
    renderModelSelect();
    setStatus("核心已连接 · 原生 Chromium", "ok");
    await Promise.all([loadSessions(), loadDirectory("")]);
  } catch (err) {
    setStatus(`连接失败: ${err.message}`, "err");
  }
}

function renderProjectSelect() {
  const sel = $("projectSelect");
  sel.innerHTML = "";
  for (const p of state.projects) {
    const opt = document.createElement("option");
    opt.value = p.path;
    opt.textContent = p.name;
    opt.selected = p.path === state.activeProject;
    sel.appendChild(opt);
  }
}

function renderModelSelect() {
  const sel = $("modelSelect");
  const prev = sel.value;
  sel.innerHTML = "";
  if (!state.providers.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "未配置模型";
    sel.appendChild(opt);
    return;
  }
  for (const p of state.providers) {
    const opt = document.createElement("option");
    opt.value = p.name || p.model;
    opt.textContent = p.name ? `${p.name} · ${p.model}` : p.model;
    if (opt.value === prev) opt.selected = true;
    sel.appendChild(opt);
  }
}

function renderSessionList() {
  const list = $("sessionList");
  const q = state.sessionFilter.trim().toLowerCase();
  const filtered = q
    ? state.sessions.filter((s) => (s.title || "").toLowerCase().includes(q) || (s.model || "").toLowerCase().includes(q))
    : state.sessions;
  list.innerHTML = "";
  if (!filtered.length) {
    list.innerHTML = `<div class="mono-muted" style="padding:10px;">${q ? "无匹配会话" : "暂无历史会话"}</div>`;
    return;
  }
  for (const s of filtered) {
    const row = document.createElement("div");
    row.className = "session-row" + (s.session_id === state.activeSessionId ? " active" : "");

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "session-item";
    btn.innerHTML = `<span class="session-item-title">${escapeHtml(s.title)}</span>` +
      `<span class="session-item-meta">${escapeHtml(s.model || "default")} · ${s.message_count || 0} msgs</span>`;
    btn.onclick = () => openSession(s.session_id);

    const actions = document.createElement("div");
    actions.className = "session-row-actions";

    const renameBtn = document.createElement("button");
    renameBtn.type = "button";
    renameBtn.className = "icon-btn mini";
    renameBtn.title = "重命名";
    renameBtn.textContent = "✎";
    renameBtn.onclick = async (e) => {
      e.stopPropagation();
      const next = prompt("输入新的会话标题：", s.title);
      if (!next || !next.trim()) return;
      try {
        await apiJson(`/api/sessions/${encodeURIComponent(s.session_id)}`, {
          method: "PATCH",
          body: JSON.stringify({ project: state.activeProject, title: next.trim() }),
        });
        if (s.session_id === state.activeSessionId) $("chatTitle").textContent = next.trim();
        await loadSessions();
        showToast("已重命名");
      } catch (err) {
        showToast(`重命名失败: ${err.message}`);
      }
    };

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "icon-btn mini danger";
    delBtn.title = "删除";
    delBtn.textContent = "×";
    delBtn.onclick = async (e) => {
      e.stopPropagation();
      if (!confirm(`确认删除会话「${s.title}」？`)) return;
      try {
        await apiJson(`/api/sessions/${encodeURIComponent(s.session_id)}?project=${encodeURIComponent(state.activeProject)}`, {
          method: "DELETE",
        });
        if (s.session_id === state.activeSessionId) {
          state.activeSessionId = "";
          $("chatTitle").textContent = "新会话";
          clearTranscript(true);
        }
        await loadSessions();
        showToast("已删除会话");
      } catch (err) {
        showToast(`删除失败: ${err.message}`);
      }
    };

    actions.appendChild(renameBtn);
    actions.appendChild(delBtn);
    row.appendChild(btn);
    row.appendChild(actions);
    list.appendChild(row);
  }
}

async function loadSessions() {
  if (!state.activeProject) return;
  const data = await apiJson(`/api/sessions?project=${encodeURIComponent(state.activeProject)}`);
  state.sessions = data.sessions || [];
  renderSessionList();
}

async function createNewSession() {
  if (state.running) await stopTurn();
  const data = await apiJson("/api/sessions", {
    method: "POST",
    body: JSON.stringify({ project: state.activeProject }),
  });
  state.activeSessionId = data.session_id;
  $("chatTitle").textContent = "新会话";
  clearTranscript(true);
  await loadSessions();
}

// ---------- Transcript ----------
function clearTranscript(showEmpty = false) {
  const el = $("transcript");
  el.innerHTML = "";
  state.expandedToolCards.clear();
  if (showEmpty) {
    const empty = document.createElement("div");
    empty.id = "emptyState";
    empty.className = "empty-state";
    empty.innerHTML = `<div class="empty-logo">CodePulse</div>` +
      `<p class="empty-sub">原生 Chromium 工作台 · Python Agent 核心 · 独立端口 3D/WebGL 实时预览 · 内置终端与 Git Diff</p>`;
    el.appendChild(empty);
  }
}
const removeEmptyState = () => $("emptyState")?.remove();
const scrollTranscript = () => { const el = $("transcript"); el.scrollTop = el.scrollHeight; };

function appendUserMsg(text) {
  removeEmptyState();
  const div = document.createElement("div");
  div.className = "msg msg-user";
  div.textContent = text;
  $("transcript").appendChild(div);
  scrollTranscript();
}

function createAssistantMsg() {
  removeEmptyState();
  const div = document.createElement("div");
  div.className = "msg msg-assistant";
  $("transcript").appendChild(div);
  return div;
}

function bindCopyButtons(container) {
  for (const btn of container.querySelectorAll(".copy-snippet")) {
    if (btn.dataset.bound) continue;
    btn.dataset.bound = "1";
    btn.onclick = () => {
      const code = btn.closest(".code-block")?.querySelector("code")?.textContent || "";
      navigator.clipboard?.writeText(code).then(() => showToast("代码已复制"));
    };
  }
}

function appendThinkingBlock(text) {
  removeEmptyState();
  const det = document.createElement("details");
  det.className = "thinking-box";
  det.innerHTML = `<summary><span>思考过程</span><span class="mono-muted">展开</span></summary><pre></pre>`;
  det.querySelector("pre").textContent = text;
  $("transcript").appendChild(det);
  return det;
}

function upsertToolCard(tool) {
  removeEmptyState();
  let card = state.expandedToolCards.get(tool.tool_id);
  if (!card) {
    card = document.createElement("details");
    card.className = "tool-card";
    card.innerHTML = `<summary><span class="tool-title"></span><span class="tool-status run">running</span></summary><pre></pre>`;
    $("transcript").appendChild(card);
    state.expandedToolCards.set(tool.tool_id, card);
  }
  const titleEl = card.querySelector(".tool-title");
  const statusEl = card.querySelector(".tool-status");
  const preEl = card.querySelector("pre");
  const dur = tool.duration_ms != null ? ` · ${tool.duration_ms}ms` : "";
  const prevName = card.dataset.toolName || "";
  const resolvedName = (tool.name && tool.name !== "tool") ? tool.name : (prevName || "tool");
  card.dataset.toolName = resolvedName;
  titleEl.textContent = `${resolvedName}${dur}`;
  const isDone = tool.phase === "result" || Boolean(tool.result);
  if (isDone) {
    const err = Boolean(tool.result?.is_error);
    statusEl.textContent = err ? "error" : "done";
    statusEl.className = `tool-status ${err ? "err" : "ok"}`;
    const argsHeader = tool.arguments ? JSON.stringify(tool.arguments, null, 2) + "\n---\n" : (card.dataset.args ? card.dataset.args + "\n---\n" : "");
    preEl.textContent = argsHeader + (tool.result?.content || "");
  } else {
    statusEl.textContent = tool.phase || "running";
    statusEl.className = "tool-status run";
    const argsStr = JSON.stringify(tool.arguments || {}, null, 2);
    card.dataset.args = argsStr;
    preEl.textContent = argsStr;
  }
  scrollTranscript();
}

function appendPermissionCard(req) {
  removeEmptyState();
  const card = document.createElement("div");
  card.className = "perm-card";
  const detail = req.command || req.path || JSON.stringify(req.arguments || {});
  card.innerHTML = `<div class="perm-title">需要授权：${escapeHtml(req.tool)}</div>` +
    (req.reason ? `<div class="mono-muted">${escapeHtml(req.reason)}</div>` : "") +
    `<div class="perm-detail">${escapeHtml(detail)}</div><div class="perm-actions"></div>`;
  const actions = card.querySelector(".perm-actions");
  const labels = { allow_once: "允许一次", allow_session: "本会话允许", allow_always: "始终允许", deny: "拒绝" };
  for (const opt of req.options || ["allow_once", "allow_session", "deny"]) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = opt === "deny" ? "btn-danger" : "btn-ghost";
    btn.textContent = labels[opt] || opt;
    btn.onclick = async () => {
      try {
        await apiJson(`/api/permissions/${encodeURIComponent(req.permission_id)}`, {
          method: "POST",
          body: JSON.stringify({ decision: opt }),
        });
        actions.innerHTML = `<span class="mono-muted">已选择：${escapeHtml(labels[opt] || opt)}</span>`;
      } catch (err) {
        showToast(`授权提交失败: ${err.message}`);
      }
    };
    actions.appendChild(btn);
  }
  $("transcript").appendChild(card);
  scrollTranscript();
}

async function openSession(sessionId) {
  if (state.running) await stopTurn();
  state.activeSessionId = sessionId;
  const data = await apiJson(
    `/api/sessions/${encodeURIComponent(sessionId)}?project=${encodeURIComponent(state.activeProject)}`
  );
  $("chatTitle").textContent = data.session?.title || "会话";
  clearTranscript(false);
  const msgs = data.messages || [];
  if (!msgs.length) {
    clearTranscript(true);
  } else {
    const toolNames = new Map();
    for (const m of msgs) {
      for (const b of m.content || []) {
        if (b.type === "tool_use" && b.id) toolNames.set(b.id, b.name);
      }
    }
    for (const m of msgs) {
      if (m.role === "user") {
        const texts = (m.content || []).filter((b) => b.type === "text").map((b) => b.text).join("\n");
        if (texts) appendUserMsg(texts);
        for (const b of m.content || []) {
          if (b.type === "tool_result") {
            upsertToolCard({
              tool_id: b.tool_use_id,
              name: toolNames.get(b.tool_use_id) || "tool",
              phase: "result",
              result: { content: b.content, is_error: b.is_error },
            });
          }
        }
      } else {
        for (const b of m.content || []) {
          if (b.type === "thinking" && b.text) appendThinkingBlock(b.text);
          else if (b.type === "text" && b.text) {
            const el = createAssistantMsg();
            el.innerHTML = renderMarkdown(b.text);
            bindCopyButtons(el);
          } else if (b.type === "tool_use") {
            upsertToolCard({ tool_id: b.id, name: b.name, arguments: b.arguments, phase: "call" });
          }
        }
      }
    }
  }
  scrollTranscript();
  renderSessionList();
}

// ---------- Image Attachments ----------
function renderAttachments() {
  const wrap = $("attachmentChips");
  wrap.innerHTML = "";
  wrap.classList.toggle("is-hidden", !state.attachments.length);
  state.attachments.forEach((att, idx) => {
    const chip = document.createElement("span");
    chip.className = "att-chip";
    chip.innerHTML = `<img src="${att.dataUrl}" alt="" /><span>${escapeHtml(att.name)}</span>`;
    const rm = document.createElement("button");
    rm.type = "button";
    rm.className = "icon-btn mini danger";
    rm.textContent = "×";
    rm.onclick = () => { state.attachments.splice(idx, 1); renderAttachments(); };
    chip.appendChild(rm);
    wrap.appendChild(chip);
  });
}

const ALLOWED_IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);

function addImageFiles(fileList) {
  for (const file of fileList || []) {
    if (!ALLOWED_IMAGE_TYPES.has((file.type || "").toLowerCase())) {
      if (file.type && file.type.startsWith("image/")) showToast(`不支持的图片格式：${file.type}`);
      continue;
    }
    const reader = new FileReader();
    reader.onload = () => {
      if (state.attachments.length >= 6) return;
      state.attachments.push({ name: file.name || "image.png", media_type: file.type, dataUrl: reader.result });
      renderAttachments();
    };
    reader.readAsDataURL(file);
  }
}

// ---------- Send / SSE ----------
async function sendPrompt() {
  const input = $("promptInput");
  const text = input.value.trim();
  const images = state.attachments.map((a) => ({ media_type: a.media_type, data: a.dataUrl }));
  if (!text && !images.length) return;
  input.value = "";
  state.attachments = [];
  renderAttachments();

  if (state.running && state.activeSessionId) {
    try {
      await apiJson(`/api/sessions/${encodeURIComponent(state.activeSessionId)}/steer`, {
        method: "POST",
        body: JSON.stringify({ text }),
      });
      appendUserMsg(`[插话] ${text}`);
    } catch (err) {
      showToast(`插话失败: ${err.message}`);
    }
    return;
  }

  if (!state.activeSessionId) {
    const created = await apiJson("/api/sessions", {
      method: "POST",
      body: JSON.stringify({ project: state.activeProject }),
    });
    state.activeSessionId = created.session_id;
  }

  appendUserMsg(text || "[图片附件]");
  setRunning(true);
  const ctrl = new AbortController();
  state.abortCtrl = ctrl;
  let assistantEl = null;
  let assistantText = "";
  let thinkingEl = null;
  let thinkingText = "";

  try {
    const resp = await api(`/api/sessions/${encodeURIComponent(state.activeSessionId)}/messages`, {
      method: "POST",
      signal: ctrl.signal,
      body: JSON.stringify({
        project: state.activeProject,
        prompt: text,
        images,
        model: $("modelSelect").value,
        permission_mode: $("permModeSelect").value,
        mode: $("planModeToggle").checked ? "plan" : "normal",
      }),
    });
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";
      for (const rawBlock of parts) {
        let evName = "message";
        let dataStr = "";
        for (const line of rawBlock.split("\n")) {
          if (line.startsWith("event:")) evName = line.slice(6).trim();
          else if (line.startsWith("data:")) dataStr += line.slice(5).trim();
        }
        if (!dataStr) continue;
        let payload;
        try { payload = JSON.parse(dataStr); } catch (_e) { continue; }
        if (evName === "permission_request") {
          appendPermissionCard(payload);
        } else if (evName === "error") {
          createAssistantMsg().innerHTML = `<p style="color:var(--danger)">执行出错：${escapeHtml(payload.message || payload.type)}</p>`;
        } else if (evName === "agent") {
          if (payload.reset_text) { assistantText = ""; if (assistantEl) assistantEl.innerHTML = ""; }
          if (payload.thinking) {
            thinkingText += payload.thinking;
            if (!thinkingEl) thinkingEl = appendThinkingBlock(thinkingText);
            else thinkingEl.querySelector("pre").textContent = thinkingText;
          }
          if (payload.text) {
            assistantText += payload.text;
            if (!assistantEl) assistantEl = createAssistantMsg();
            assistantEl.innerHTML = renderMarkdown(assistantText);
            bindCopyButtons(assistantEl);
            scrollTranscript();
          }
          if (payload.tool) upsertToolCard(payload.tool);
          if (payload.error) {
            createAssistantMsg().innerHTML = `<p style="color:var(--danger)">${escapeHtml(payload.error.message)}</p>`;
          }
        }
      }
    }
  } catch (err) {
    if (err.name !== "AbortError") {
      createAssistantMsg().innerHTML = `<p style="color:var(--danger)">连接中断：${escapeHtml(err.message)}</p>`;
    }
  } finally {
    if (state.abortCtrl === ctrl) {
      setRunning(false);
      state.abortCtrl = null;
    }
    await Promise.all([loadSessions(), loadDirectory(state.currentDirRel)]);
  }
}

async function stopTurn() {
  if (!state.activeSessionId) return;
  try { await apiJson(`/api/sessions/${encodeURIComponent(state.activeSessionId)}/cancel`, { method: "POST" }); } catch (_e) {}
  state.abortCtrl?.abort();
  setRunning(false);
}

// ---------- Files, Editor & Preview ----------
async function loadDirectory(rel = "") {
  if (!state.activeProject) return;
  state.currentDirRel = rel;
  $("filePathLabel").textContent = rel ? `/${rel}` : "/";
  const tree = $("fileTree");
  try {
    const data = await apiJson(
      `/api/files?project=${encodeURIComponent(state.activeProject)}&rel=${encodeURIComponent(rel)}`
    );
    tree.innerHTML = "";
    if (rel) {
      const parentRel = rel.includes("/") ? rel.slice(0, rel.lastIndexOf("/")) : "";
      const back = document.createElement("button");
      back.type = "button";
      back.className = "tree-row";
      back.innerHTML = `<span class="tree-row-left"><span>↩</span><span class="tree-row-name">..</span></span>`;
      back.onclick = () => loadDirectory(parentRel);
      tree.appendChild(back);
    }
    for (const entry of data.entries || []) {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "tree-row";
      const isHtml = !entry.is_dir && (entry.ext === ".html" || entry.ext === ".htm");
      const icon = entry.is_dir ? "📁" : isHtml ? "🌐" : "📄";
      row.innerHTML =
        `<span class="tree-row-left"><span>${icon}</span><span class="tree-row-name">${escapeHtml(entry.name)}</span></span>` +
        `<span class="tree-row-meta">${isHtml ? '<span class="tree-tag-html">预览</span>' : escapeHtml(formatBytes(entry.size))}</span>`;
      row.onclick = () => {
        if (entry.is_dir) loadDirectory(entry.rel);
        else if (isHtml) openHtmlPreview(entry.rel);
        else openCodeFile(entry.rel);
      };
      tree.appendChild(row);
    }
  } catch (err) {
    tree.innerHTML = `<div class="mono-muted" style="padding:10px;color:var(--danger)">${escapeHtml(err.message)}</div>`;
  }
}

function setCodeDirty(flag) {
  state.codeDirty = flag;
  $("codeDirtyDot").classList.toggle("is-hidden", !flag);
  $("btnSaveCode").disabled = !flag || !state.openCodeFile || state.openCodeFile.binary;
}

async function openCodeFile(rel) {
  try {
    const data = await apiJson(
      `/api/files/content?project=${encodeURIComponent(state.activeProject)}&rel=${encodeURIComponent(rel)}`
    );
    state.openCodeFile = data;
    $("tabCode").disabled = false;
    $("codeFilePath").textContent = data.rel + (data.truncated ? "（已截断前 512KB）" : "");
    const editor = $("codeEditor");
    editor.value = data.binary ? `[二进制文件 · ${formatBytes(data.size)}]` : data.content;
    editor.readOnly = Boolean(data.binary || data.truncated);
    setCodeDirty(false);
    const isHtml = data.ext === ".html" || data.ext === ".htm";
    $("btnSwitchPreview").classList.toggle("is-hidden", !isHtml);
    switchWsTab("code");
  } catch (err) {
    showToast(`打开文件失败: ${err.message}`);
  }
}

async function saveCurrentCode() {
  if (!state.openCodeFile || state.openCodeFile.binary || !state.codeDirty) return;
  try {
    const content = $("codeEditor").value;
    await apiJson("/api/files/content", {
      method: "PUT",
      body: JSON.stringify({ project: state.activeProject, rel: state.openCodeFile.rel, content }),
    });
    state.openCodeFile.content = content;
    setCodeDirty(false);
    showToast("已保存");
    // Auto-reload live preview if web asset changed.
    if (state.openPreview && [".html", ".htm", ".css", ".js", ".mjs"].includes(state.openCodeFile.ext)) {
      reloadPreview();
    }
  } catch (err) {
    showToast(`保存失败: ${err.message}`);
  }
}

async function openHtmlPreview(rel) {
  try {
    const data = await apiJson("/api/preview/start", {
      method: "POST",
      body: JSON.stringify({ project: state.activeProject, rel }),
    });
    state.openPreview = data;
    $("tabPreview").disabled = false;
    $("previewUrlLabel").textContent = data.direct_url || data.url;
    $("previewFrame").src = data.url;
    switchWsTab("preview");
  } catch (err) {
    showToast(`启动预览失败: ${err.message}`);
  }
}

function reloadPreview() {
  if (!state.openPreview) return;
  const f = $("previewFrame");
  f.src = state.openPreview.url + (state.openPreview.url.includes("?") ? "&" : "?") + `_t=${Date.now()}`;
}

// ---------- Git Status & Diff ----------
async function loadGitStatus() {
  const list = $("gitFileList");
  const diffView = $("gitDiffView");
  $("gitBranchLabel").textContent = "正在检查 Git 状态…";
  try {
    const data = await apiJson(`/api/git/status?project=${encodeURIComponent(state.activeProject)}`);
    if (!data.is_repo) {
      $("gitBranchLabel").textContent = data.error || "非 Git 仓库";
      list.innerHTML = "";
      diffView.innerHTML = "";
      return;
    }
    $("gitBranchLabel").textContent = data.branch || "HEAD";
    list.innerHTML = "";
    if (!data.files.length) {
      list.innerHTML = `<div class="mono-muted" style="padding:8px 10px;">工作区干净，无未提交变更</div>`;
      diffView.innerHTML = "";
      return;
    }
    for (const f of data.files) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "git-row";
      btn.innerHTML = `<span class="tree-row-name">${escapeHtml(f.path)}</span><span class="git-badge">${escapeHtml(f.status)}</span>`;
      btn.onclick = () => loadGitDiff(f.path);
      list.appendChild(btn);
    }
    loadGitDiff(data.files[0].path);
  } catch (err) {
    $("gitBranchLabel").textContent = `加载失败: ${err.message}`;
  }
}

async function loadGitDiff(path = "") {
  const view = $("gitDiffView");
  try {
    const data = await apiJson(
      `/api/git/diff?project=${encodeURIComponent(state.activeProject)}&path=${encodeURIComponent(path)}`
    );
    const text = data.diff || "(无文本 diff — 可能是未跟踪新文件)";
    view.innerHTML = text.split("\n").map((line) => {
      let cls = "diff-line";
      if (line.startsWith("+") && !line.startsWith("+++")) cls += " diff-add";
      else if (line.startsWith("-") && !line.startsWith("---")) cls += " diff-del";
      else if (line.startsWith("@@")) cls += " diff-hunk";
      return `<div class="${cls}">${escapeHtml(line)}</div>`;
    }).join("");
  } catch (err) {
    view.innerHTML = `<div class="diff-line" style="color:var(--danger)">${escapeHtml(err.message)}</div>`;
  }
}

// ---------- Interactive PTY Terminal ----------
async function ensureTerminal(forceRestart = false) {
  if (state.terminalId && !forceRestart) return;
  if (state.terminalId) {
    try { await apiJson(`/api/terminal/${encodeURIComponent(state.terminalId)}`, { method: "DELETE" }); } catch (_e) {}
    state.terminalAbort?.abort();
    state.terminalId = "";
  }
  const outEl = $("termOutput");
  outEl.textContent = "";
  try {
    const info = await apiJson("/api/terminal", {
      method: "POST",
      body: JSON.stringify({ project: state.activeProject, cols: 100, rows: 28 }),
    });
    state.terminalId = info.terminal_id;
    $("termStatusLabel").textContent = `${info.shell} · ${info.cwd}`;
    streamTerminal(info.terminal_id);
  } catch (err) {
    $("termStatusLabel").textContent = `启动失败: ${err.message}`;
  }
}

async function streamTerminal(tid) {
  state.terminalAbort = new AbortController();
  const outEl = $("termOutput");
  try {
    const resp = await api(`/api/terminal/${encodeURIComponent(tid)}/stream`, {
      signal: state.terminalAbort.signal,
    });
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";
      for (const raw of parts) {
        let evName = "message";
        let dataStr = "";
        for (const line of raw.split("\n")) {
          if (line.startsWith("event:")) evName = line.slice(6).trim();
          else if (line.startsWith("data:")) dataStr += line.slice(5).trim();
        }
        if (!dataStr) continue;
        let payload;
        try { payload = JSON.parse(dataStr); } catch (_e) { continue; }
        if (evName === "output") {
          outEl.textContent += payload.plain ?? payload.data ?? "";
          if (outEl.textContent.length > 120000) outEl.textContent = outEl.textContent.slice(-80000);
          outEl.scrollTop = outEl.scrollHeight;
        } else if (evName === "exit") {
          $("termStatusLabel").textContent = "终端已退出（点重启重新打开）";
        }
      }
    }
  } catch (_e) {}
}

async function sendTerminalInput(data) {
  if (!state.terminalId) return;
  await apiJson(`/api/terminal/${encodeURIComponent(state.terminalId)}/input`, {
    method: "POST",
    body: JSON.stringify({ data }),
  });
}

// ---------- Settings Modal ----------
async function openSettingsModal() {
  $("settingsModal").classList.remove("is-hidden");
  await refreshSettings();
}

async function refreshSettings() {
  const data = await apiJson("/api/settings");
  $("settingsConfigPath").textContent = data.config_path || "";
  const provList = $("settingsProviderList");
  provList.innerHTML = "";
  for (const p of data.providers || []) {
    const item = document.createElement("div");
    item.className = "settings-item";
    const label = p.name || p.display_name || "default";
    item.innerHTML =
      `<div class="settings-item-main"><strong>${escapeHtml(label)} · ${escapeHtml(p.model)}</strong>` +
      `<span class="mono-muted">${escapeHtml(p.protocol || "default")} · Key: ${escapeHtml(p.api_key_masked || "未设置")}</span></div>`;
    const btns = document.createElement("div");
    btns.style.display = "flex";
    btns.style.gap = "6px";
    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "btn-ghost";
    editBtn.textContent = "编辑";
    editBtn.onclick = () => {
      $("provName").value = p.name || p.display_name || "";
      $("provModel").value = p.model;
      $("provProtocol").value = p.protocol || "";
      $("provBaseUrl").value = p.base_url || "";
      $("provApiKey").value = "";
    };
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn-danger";
    delBtn.textContent = "删除";
    if (!p.name) {
      delBtn.disabled = true;
      delBtn.title = "config.yaml 中该条目缺少 name，请手动编辑文件";
    }
    delBtn.onclick = async () => {
      if (!confirm(`删除提供商「${p.name}」？`)) return;
      await apiJson(`/api/settings/provider/${encodeURIComponent(p.name)}`, { method: "DELETE" });
      await refreshSettings();
      const prov = await apiJson(`/api/providers?project=${encodeURIComponent(state.activeProject)}`);
      state.providers = prov.providers || [];
      renderModelSelect();
    };
    btns.appendChild(editBtn);
    btns.appendChild(delBtn);
    item.appendChild(btns);
    provList.appendChild(item);
  }
  const mcpList = $("settingsMcpList");
  mcpList.innerHTML = "";
  if (!(data.mcp_servers || []).length) {
    mcpList.innerHTML = `<div class="mono-muted">暂无 MCP 服务器配置</div>`;
  } else {
    for (const m of data.mcp_servers) {
      const item = document.createElement("div");
      item.className = "settings-item";
      item.innerHTML =
        `<div class="settings-item-main"><strong>${escapeHtml(m.name)}</strong>` +
        `<span class="mono-muted">${escapeHtml(m.type)} · ${escapeHtml(m.target)}</span></div>` +
        `<span class="tool-status ${m.enabled ? "ok" : "err"}">${m.enabled ? "enabled" : "disabled"}</span>`;
      mcpList.appendChild(item);
    }
  }
}

// ---------- Splitters ----------
function bindSplitter(splitterId, side) {
  const el = $(splitterId);
  const shell = $("app");
  el.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    el.setPointerCapture(e.pointerId);
    el.classList.add("dragging");
    const onMove = (ev) => {
      const w = window.innerWidth;
      if (side === "left") {
        const left = Math.max(180, Math.min(420, ev.clientX));
        shell.style.gridTemplateColumns = `${left}px 4px minmax(320px, 1fr) 4px minmax(320px, 47%)`;
      } else {
        const right = Math.max(300, Math.min(w - 380, w - ev.clientX));
        shell.style.gridTemplateColumns = `260px 4px minmax(320px, 1fr) 4px ${right}px`;
      }
    };
    const onUp = () => {
      el.classList.remove("dragging");
      el.removeEventListener("pointermove", onMove);
      el.removeEventListener("pointerup", onUp);
    };
    el.addEventListener("pointermove", onMove);
    el.addEventListener("pointerup", onUp);
  });
}

// ---------- Event Wiring ----------
$("btnNewTask").onclick = createNewSession;
$("btnRefreshSessions").onclick = loadSessions;
$("sessionSearch").oninput = (e) => { state.sessionFilter = e.target.value; renderSessionList(); };
$("btnRefreshFiles").onclick = () => loadDirectory(state.currentDirRel);
$("projectSelect").onchange = async (e) => {
  if (state.running) await stopTurn();
  state.activeProject = e.target.value;
  state.activeSessionId = "";
  // Reset project-scoped editor, preview, and terminal cleanly.
  state.openCodeFile = null;
  setCodeDirty(false);
  $("codeEditor").value = "";
  $("tabCode").disabled = true;
  state.openPreview = null;
  $("previewFrame").src = "about:blank";
  $("previewUrlLabel").textContent = "";
  $("tabPreview").disabled = true;
  if (state.terminalId) {
    const oldTid = state.terminalId;
    state.terminalId = "";
    state.terminalAbort?.abort();
    apiJson(`/api/terminal/${encodeURIComponent(oldTid)}`, { method: "DELETE" }).catch(() => {});
    $("termOutput").textContent = "";
    $("termStatusLabel").textContent = "终端未启动";
  }
  switchWsTab("files");
  clearTranscript(true);
  $("chatTitle").textContent = "新会话";
  const prov = await apiJson(`/api/providers?project=${encodeURIComponent(state.activeProject)}`);
  state.providers = prov.providers || [];
  renderModelSelect();
  await Promise.all([loadSessions(), loadDirectory("")]);
};

$("btnSend").onclick = sendPrompt;
$("btnStop").onclick = stopTurn;
$("promptInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendPrompt(); }
});
$("promptInput").addEventListener("paste", (e) => {
  const files = Array.from(e.clipboardData?.files || []).filter((f) => f.type.startsWith("image/"));
  if (files.length) addImageFiles(files);
});
$("btnAttachImage").onclick = () => $("imageFileInput").click();
$("imageFileInput").onchange = (e) => { addImageFiles(e.target.files); e.target.value = ""; };

$("tabFiles").onclick = () => switchWsTab("files");
$("tabCode").onclick = () => switchWsTab("code");
$("tabPreview").onclick = () => switchWsTab("preview");
$("tabGit").onclick = () => switchWsTab("git");
$("tabTerminal").onclick = () => switchWsTab("terminal");

$("codeEditor").oninput = () => setCodeDirty(true);
$("btnSaveCode").onclick = saveCurrentCode;
$("btnSwitchCode").onclick = () => state.openPreview && openCodeFile(state.openPreview.rel);
$("btnSwitchPreview").onclick = () => state.openCodeFile && openHtmlPreview(state.openCodeFile.rel);
$("btnCopyCode").onclick = () => {
  navigator.clipboard?.writeText($("codeEditor").value || "").then(() => showToast("源码已复制"));
};
$("btnReloadPreview").onclick = reloadPreview;
$("viewportPreset").onchange = (e) => { $("previewStage").className = `preview-stage ${e.target.value}`; };
$("btnOpenExternal").onclick = async () => {
  if (!state.openPreview) return;
  try {
    await apiJson("/api/preview/open-external", {
      method: "POST",
      body: JSON.stringify({ url: state.openPreview.direct_url || state.openPreview.url }),
    });
  } catch (err) {
    showToast(`打开独立窗口失败: ${err.message}`);
  }
};

$("btnRefreshGit").onclick = loadGitStatus;
$("btnTermRestart").onclick = () => ensureTerminal(true);
$("btnTermClear").onclick = () => { $("termOutput").textContent = ""; };
$("btnTermCtrlC").onclick = () => sendTerminalInput("\x03");
$("termInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    const cmd = $("termInput").value;
    $("termInput").value = "";
    sendTerminalInput(cmd + "\r\n");
  }
});

$("btnOpenSettings").onclick = openSettingsModal;
$("btnCloseSettings").onclick = () => $("settingsModal").classList.add("is-hidden");
$("settingsModal").onclick = (e) => { if (e.target === $("settingsModal")) $("settingsModal").classList.add("is-hidden"); };
$("providerForm").onsubmit = async (e) => {
  e.preventDefault();
  try {
    await apiJson("/api/settings/provider", {
      method: "POST",
      body: JSON.stringify({
        name: $("provName").value.trim(),
        model: $("provModel").value.trim(),
        protocol: $("provProtocol").value.trim(),
        base_url: $("provBaseUrl").value.trim(),
        api_key: $("provApiKey").value.trim(),
      }),
    });
    $("provApiKey").value = "";
    showToast("已保存提供商");
    await refreshSettings();
    const prov = await apiJson(`/api/providers?project=${encodeURIComponent(state.activeProject)}`);
    state.providers = prov.providers || [];
    renderModelSelect();
  } catch (err) {
    showToast(`保存失败: ${err.message}`);
  }
};

$("btnToggleSidebar").onclick = () => { $("app").classList.remove("max-workspace"); $("app").classList.toggle("hide-sidebar"); };
$("btnToggleWorkspace").onclick = () => { $("app").classList.remove("max-workspace"); $("app").classList.toggle("hide-workspace"); };
$("btnMaxWorkspace").onclick = () => { $("app").classList.toggle("max-workspace"); };

window.addEventListener("keydown", (e) => {
  if (e.key === "Escape") $("settingsModal").classList.add("is-hidden");
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && !$("viewCode").classList.contains("is-hidden")) {
    e.preventDefault();
    saveCurrentCode();
  }
  if ((e.ctrlKey || e.metaKey) && e.key === "`") {
    e.preventDefault();
    switchWsTab("terminal");
  }
});

window.addEventListener("pagehide", () => {
  if (state.terminalId) {
    fetch(`/api/terminal/${encodeURIComponent(state.terminalId)}`, {
      method: "DELETE",
      keepalive: true,
      headers: state.token ? { Authorization: `Bearer ${state.token}` } : {},
    }).catch(() => {});
  }
});

bindSplitter("splitLeft", "left");
bindSplitter("splitRight", "right");
loadBootstrap();
