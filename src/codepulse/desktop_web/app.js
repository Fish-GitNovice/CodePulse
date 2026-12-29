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
  activeRunId: "",
  lastSeq: 0,
  openSeq: 0,
  openAbort: null,
  lockedBy: null,
  reconnectTimer: null,
  reconnectAttempts: 0,
  resyncReloadCount: 0,
  running: false,
  abortCtrl: null,
  attachments: [],
  currentDirRel: "",
  openCodeFile: null,
  codeDirty: false,
  openPreview: null,
  turn: null,
  follow: true,
  terminalId: "",
  terminalAbort: null,
  activeRenderCtx: null,
  contextUsage: null,
};

const RECONNECT_BACKOFF_MS = [500, 1000, 2000, 4000, 8000];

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
    /(\/\/[^\n]*|#[^\n]*)|(&quot;(?:\\.|[^\\&]|&(?!quot;))*&quot;|&#39;(?:\\.|[^\\&]|&(?!#39;))*&#39;|'(?:\\.|[^'\\])*')|\b(const|let|var|function|return|if|else|for|while|async|await|class|import|export|from|def|try|catch|except|finally|True|False|None|true|false|null|new|throw|raise|with|as|in|of)\b|\b(\d+(?:\.\d+)?)\b/g,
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
  const src = String(raw ?? "").replace(/\r\n?/g, "\n");
  const blocks = [];
  const stashBlock = (markup) => {
    const idx = blocks.length;
    blocks.push(markup);
    return `\u0000BLOCK_${idx}\u0000`;
  };
  let text = src.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_m, lang, code) =>
    stashBlock(
      `<div class="code-block"><div class="code-block-head"><span>${escapeHtml(lang || "text")}</span>` +
      `<button class="btn-ghost copy-snippet" type="button">复制</button></div>` +
      `<pre><code>${highlightCode(code, lang)}</code></pre></div>`
    )
  );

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
      out.push(stashBlock(`<table><thead>${thead}</thead><tbody>${tbody}</tbody></table>`));
      continue;
    }
    out.push(line);
  }

  let html = escapeHtml(out.join("\n"));
  html = html.replace(/`([^`\n]+)`/g, "<code>$1</code>");
  html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  html = html.replace(/^&gt; (.+)$/gm, (_m, body) => stashBlock(`<blockquote>${body}</blockquote>`));
  html = html.replace(/^---$/gm, () => stashBlock("<hr/>"));
  html = html.replace(/^### (.+)$/gm, (_m, body) => stashBlock(`<h3>${body}</h3>`));
  html = html.replace(/^## (.+)$/gm, (_m, body) => stashBlock(`<h2>${body}</h2>`));
  html = html.replace(/^# (.+)$/gm, (_m, body) => stashBlock(`<h1>${body}</h1>`));
  html = html.replace(/^(?:[-*] .+(?:\n|$))+/gm, (m) =>
    stashBlock(`<ul>${m.trim().split("\n").map((li) => `<li>${li.replace(/^[-*] /, "")}</li>`).join("")}</ul>`)
  );
  html = html.replace(/\n{2,}/g, "</p><p>");
  html = `<p>${html.replace(/\n/g, "<br/>")}</p>`;
  html = html.replace(/(?:<br\/>)*\u0000BLOCK_(\d+)\u0000(?:<br\/>)*/g, (_m, i) => `</p>${blocks[Number(i)]}<p>`);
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
    let data = null;
    try {
      data = await resp.json();
      detail = data.error || detail;
    } catch (_e) {}
    const err = new Error(detail);
    err.status = resp.status;
    err.data = data;
    throw err;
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
    const allowedModes = new Set(data.permission_modes || ["default", "acceptEdits", "plan"]);
    const permSel = $("permModeSelect");
    if (permSel) {
      for (const opt of permSel.options) {
        opt.hidden = !allowedModes.has(opt.value);
        opt.disabled = !allowedModes.has(opt.value);
      }
      if (!allowedModes.has(permSel.value)) permSel.value = "default";
    }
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
          state.openSeq += 1;
          state.openAbort?.abort();
          detachLocalStream();
          setRunning(false);
          switchComposer(state.activeProject, "", true);
          state.activeRunId = "";
          state.lastSeq = 0;
          state.lockedBy = null;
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
  const project = state.activeProject;
  const data = await apiJson(`/api/sessions?project=${encodeURIComponent(state.activeProject)}`);
  if (state.activeProject !== project) return;
  state.sessions = data.sessions || [];
  renderSessionList();
}

async function createNewSession() {
  const myOpenSeq = ++state.openSeq;
  state.openAbort?.abort();
  detachLocalStream();
  setRunning(false);
  state.activeRunId = "";
  state.lastSeq = 0;
  state.lockedBy = null;
  const data = await apiJson("/api/sessions", {
    method: "POST",
    body: JSON.stringify({ project: state.activeProject }),
  });
  if (myOpenSeq !== state.openSeq) return;
  switchComposer(state.activeProject, data.session_id);
  $("chatTitle").textContent = "新会话";
  clearTranscript(true);
  await loadSessions();
}

// ---------- Transcript ----------
function clearTranscript(showEmpty = false) {
  const el = $("transcript");
  el.innerHTML = "";
  state.turn = null;
  state.follow = true;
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
$("transcript").addEventListener("scroll", () => {
  const el = $("transcript");
  state.follow = el.scrollHeight - el.scrollTop - el.clientHeight < 64;
}, { passive: true });
function scrollTranscript() {
  if (state.follow) $("transcript").scrollTop = $("transcript").scrollHeight;
}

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

const terminalLabels = {
  timeout: "超时", nonzero: "非零退出", completed: "完成", failed: "失败", uncertain: "结果待确认", not_applied: "未执行",
  cancelled: "已取消", interrupted: "已中断",
};
const pendingLabels = { requested: "准备中", waiting: "待授权", closing: "授权未通过", running: "执行中" };

// Per-turn projection. Keep receipts as data until the user opens the list.
// Only changed rows are touched, so an expanded operation retains its scroll position.
class TurnActivity {
  constructor() {
    this.tools = new Map();
    this.rows = new Map();
    this.changed = new Set();
    this.notes = new Map();
    this.failures = 0;
    this.stage = "";
    this._hasStage = false;
    this._finished = false;
    this.dirty = false;
  }

  mount() {
    if (this.root) return;
    removeEmptyState();
    this.root = document.createElement("section");
    this.root.className = "turn-activity";
    this.line = document.createElement("div");
    this.line.className = "turn-stage";
    this.line.setAttribute?.("role", "status");
    this.details = document.createElement("details");
    this.details.className = "turn-details";
    this.summary = document.createElement("summary");
    this.details.appendChild(this.summary);
    this.log = document.createElement("details");
    this.log.className = "turn-notes";
    this.log.hidden = true;
    this.logTitle = document.createElement("summary");
    this.log.appendChild(this.logTitle);
    this.details.appendChild(this.log);
    this.details.ontoggle = () => this.renderRows();
    this.root.appendChild(this.line);
    this.root.appendChild(this.details);
    $("transcript").appendChild(this.root);
  }

  setStage(text) {
    if (this.stage === text && (!text || !this._finished)) return;
    if (text) {
      this._hasStage = true;
      this._finished = false;
    }
    this.stage = text;
    this.dirty = true;
  }

  note(label, text, key = label + "\n" + text, { markdown = false } = {}) {
    if (!text || this.notes.get(key)?.text === text) return;
    this.mount();
    let row = this.notes.get(key);
    if (!row) {
      const card = document.createElement("details");
      card.className = "tool-card";
      const title = document.createElement("summary");
      title.textContent = label;
      const body = document.createElement(markdown ? "div" : "pre");
      if (markdown) body.className = "note-markdown msg-assistant";
      card.appendChild(title);
      card.appendChild(body);
      this.log.appendChild(card);
      this.log.hidden = false;
      this.logTitle.textContent = "过程记录 · " + (this.notes.size + 1) + " 条";
      row = { pre: body, body, markdown };
      this.notes.set(key, row);
    }
    row.text = text;
    if (row.markdown) {
      row.body.innerHTML = renderMarkdown(text);
      bindCopyButtons(row.body);
    } else {
      row.body.textContent = text;
    }
    this.dirty = true;
  }

  update(tool) {
    const id = tool.tool_id;
    const prev = this.tools.get(id);
    if (!id || terminalLabels[prev?.status]) return;
    const status = tool.status || (terminalLabels[tool.execution_status] && tool.execution_status) ||
      (tool.result ? (tool.result.is_error ? "failed" : "completed") :
        tool.phase === "end" ? "interrupted" : tool.phase === "start" ? "running" : "requested");
    if (prev?.status === "running" && status === "requested") return;
    const item = { ...prev, ...tool, status };
    if (item.name === "run" && item.exit_code && item.label === "运行测试" && status === "completed") {
      item.status = "nonzero";
    }
    if (prev && (!tool.arguments || !Object.keys(tool.arguments).length)) item.arguments = prev.arguments;
    if (terminalLabels[item.status] && item.status !== "completed") this.failures++;
    this.tools.set(id, item);
    this.changed.add(id);
    this.dirty = true;
  }

  renderRows() {
    if (!this.details.open) return;
    for (const id of this.changed) this.renderRow(id);
    this.changed.clear();
  }

  renderRow(id) {
    const tool = this.tools.get(id);
    let card = this.rows.get(id);
    if (!card) {
      card = document.createElement("details");
      card.className = "tool-card";
      card.innerHTML = '<summary><span class="tool-title"></span><span class="tool-status"></span></summary><pre></pre>';
      card.ontoggle = () => {
        if (!card.open) return;
        const current = this.tools.get(id);
        card.querySelector("pre").textContent = [
          JSON.stringify(current.arguments || {}, null, 2),
          current.result?.content || (current.status === "interrupted" ? "未收到执行结果" : ""),
        ].filter(Boolean).join("\n\n");
      };
      this.rows.set(id, card);
      this.details.appendChild(card);
    }
    const a = tool.arguments || {};
    const target = String(a.path || a.file_path || a.command || a.cmd || a.pattern || a.query || a.url || "").trim();
    const duration = tool.duration_ms == null ? "" : " · " + Math.round(tool.duration_ms) + " ms";
    const title = card.querySelector(".tool-title");
    title.textContent = (tool.label || tool.name) + (target ? " · " + target.slice(0, 120) : "");
    title.title = title.textContent;
    const status = card.querySelector(".tool-status");
    const exit = tool.name === "run" && tool.exit_code != null ? "退出码 " + tool.exit_code : "";
    const label = terminalLabels[tool.status] || pendingLabels[tool.status] || "状态待确认";
    const result = !exit ? label : ["nonzero", "completed"].includes(tool.status) ? exit : label + " · " + exit;
    status.textContent = result + duration;
    status.className = "tool-status " + (tool.status === "completed" ? "ok" : terminalLabels[tool.status] ? "err" : "run");
    if (card.open) card.ontoggle();
  }

  finish(reason = "") {
    for (const [id, tool] of this.tools) {
      if (!terminalLabels[tool.status]) this.update({ tool_id: id, status: reason === "cancelled" ? reason : "interrupted" });
    }
    const nextStage = reason === "cancelled" ? "已停止本轮生成。" : reason === "offline" ? "连接已断开，执行结果待同步。" : "";
    if (!this._finished) {
      this._finished = true;
      this.dirty = true;
    }
    if (nextStage) this._hasStage = true;
    this.stage = nextStage;
    this.flush();
  }

  flush() {
    if (!this.dirty) return false;
    this.mount();
    this.dirty = false;
    if (!this._hasStage && !this.stage) {
      this.line.hidden = true;
      this.line.classList.remove("is-empty", "is-collapsed");
    } else if (this.stage) {
      this.line.hidden = false;
      this.line.classList.remove("is-empty", "is-collapsed");
    } else if (!this._finished) {
      this.line.hidden = false;
      this.line.classList.add("is-empty");
      this.line.classList.remove("is-collapsed");
    } else {
      this.line.hidden = false;
      this.line.classList.remove("is-empty");
      this.line.classList.add("is-collapsed");
    }
    if (this.line.textContent !== this.stage) this.line.textContent = this.stage;
    this.details.hidden = !this.tools.size && !this.notes.size;
    const rootCollapsed = !this.stage && this.details.hidden && this._hasStage && this._finished;
    this.root.hidden = !this._hasStage && !this.stage && this.details.hidden;
    this.root.classList.toggle("is-collapsed", rootCollapsed);
    const label = "操作详情" + (this.tools.size ? " · " + this.tools.size + " 项" : "") +
      (this.failures ? " · " + this.failures + " 项未确认成功" : "");
    if (this.summary.textContent !== label) this.summary.textContent = label;
    this.summary.classList.toggle("has-issues", this.failures > 0);
    this.renderRows();
    return true;
  }
}

function appendNoticeLine(text, kind = "") {
  removeEmptyState();
  const div = document.createElement("div");
  div.className = "msg mono-muted";
  if (kind === "retry" || kind === "warn") div.style.color = "var(--accent)";
  else if (kind === "err") div.style.color = "var(--danger)";
  div.textContent = text;
  $("transcript").appendChild(div);
  scrollTranscript();
  return div;
}

function findPermissionCard(permissionId) {
  const pid = String(permissionId || "").trim();
  if (!pid) return null;
  for (const card of document.querySelectorAll(".perm-card")) {
    if (card.dataset.permissionId === pid) return card;
  }
  return null;
}

function expirePermissionCard(permissionId, reason = "expired") {
  const pid = String(permissionId || "").trim();
  if (!pid) return;
  const label = reason === "cancelled" ? "已取消" : "审批已超时";
  for (const card of document.querySelectorAll(".perm-card")) {
    if (card.dataset.permissionId !== pid) continue;
    const actions = card.querySelector(".perm-actions");
    if (actions && actions.querySelector("button")) {
      delete actions.dataset.submitting;
      card.classList.add("is-resolved");
      actions.innerHTML = `<span class="mono-muted">${escapeHtml(label)}</span>`;
    }
  }
}

function expireAllPendingPermissionCards(label = "回合已结束") {
  for (const card of document.querySelectorAll(".perm-card")) {
    const actions = card.querySelector(".perm-actions");
    if (actions && actions.querySelector("button")) {
      delete actions.dataset.submitting;
      card.classList.add("is-resolved");
      actions.innerHTML = `<span class="mono-muted">${escapeHtml(label)}</span>`;
    }
  }
}

function appendPermissionCard(req) {
  if (!req) return;
  const pid = req.permission_id ? String(req.permission_id).trim() : "";
  if (pid && findPermissionCard(pid)) return;
  removeEmptyState();
  const card = document.createElement("div");
  card.className = "perm-card";
  card.dataset.permissionId = pid;
  const activity = state.turn?.activity;
  const cardSessionId = req.session_id || state.activeSessionId;
  const cardProject = state.activeProject;
  const cardRunId = req.run_id || state.activeRunId;
  const detail = req.detail || req.command || req.path || JSON.stringify(req.arguments || {});
  card.innerHTML = `<div class="perm-title">需要授权：${escapeHtml(req.tool)}</div>` +
    (req.reason ? `<div class="mono-muted">${escapeHtml(req.reason)}</div>` : "") +
    `<pre class="perm-detail">${escapeHtml(detail)}</pre><div class="perm-actions"></div>`;
  const actions = card.querySelector(".perm-actions");
  const labels = { allow_once: "允许一次", allow_session: "本会话允许", allow_always: "始终允许", deny: "拒绝" };
  for (const opt of req.options || ["allow_once", "allow_session", "deny"]) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = opt === "deny" ? "btn-danger" : "btn-ghost";
    btn.textContent = labels[opt] || opt;
    if (req.scope_hint) btn.title = req.scope_hint;
    btn.onclick = async () => {
      if (!pid) {
        showToast("审批 ID 缺失，请刷新后重试");
        return;
      }
      if (actions.dataset.submitting === "1") return;
      actions.dataset.submitting = "1";
      const buttons = Array.from(actions.querySelectorAll("button"));
      for (const b of buttons) b.disabled = true;
      try {
        const res = await apiJson(`/api/permissions/${encodeURIComponent(pid)}`, {
          method: "POST",
          body: JSON.stringify({
            decision: opt,
            session_id: cardSessionId,
            project: cardProject,
            run_id: cardRunId,
          }),
        });
        if (res && res.ok === true) {
          delete actions.dataset.submitting;
          card.classList.add("is-resolved");
          const decision = "已选择：" + (labels[opt] || opt);
          actions.innerHTML = `<span class="mono-muted">${escapeHtml(decision)}</span>`;
          if (activity && activity === state.turn?.activity) {
            activity.note("授权 · " + decision, detail, "permission:" + pid);
            activity.flush();
            card.remove();
          }
        } else if (res && res.reason === "not_found_or_expired") {
          delete actions.dataset.submitting;
          card.classList.add("is-resolved");
          actions.innerHTML = `<span class="mono-muted">审批已失效</span>`;
        } else {
          delete actions.dataset.submitting;
          for (const b of buttons) b.disabled = false;
          showToast(`授权未生效：${res?.error || res?.reason || "未知原因"}`);
        }
      } catch (err) {
        delete actions.dataset.submitting;
        for (const b of buttons) b.disabled = false;
        showToast(`授权提交失败: ${err.message}`);
      }
    };
    actions.appendChild(btn);
  }
  $("transcript").appendChild(card);
  scrollTranscript();
}

function clearReconnectTimer() {
  if (state.reconnectTimer !== null) {
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = null;
  }
}

function detachLocalStream() {
  clearReconnectTimer();
  state.reconnectAttempts = 0;
  if (state.activeRenderCtx) {
    state.activeRenderCtx.flush();
    state.activeRenderCtx = null;
  }
  if (state.abortCtrl) {
    const prev = state.abortCtrl;
    state.abortCtrl = null;
    prev.abort();
  }
}

function scheduleReconnect(sessionId, runId, after) {
  clearReconnectTimer();
  if (sessionId !== state.activeSessionId || !runId) return;
  if (state.reconnectAttempts >= RECONNECT_BACKOFF_MS.length) {
    setRunning(false);
    state.turn?.activity.finish("offline");
    expireAllPendingPermissionCards("连接已断开，刷新页面可重新同步");
    setStatus("连接已断开（重连已耗尽）", "err");
    return;
  }
  const delay = RECONNECT_BACKOFF_MS[state.reconnectAttempts];
  state.reconnectAttempts += 1;
  setStatus(`连接波动，${(delay / 1000).toFixed(1)}s 后重连（${state.reconnectAttempts}/${RECONNECT_BACKOFF_MS.length}）…`, "err");
  state.reconnectTimer = setTimeout(() => {
    state.reconnectTimer = null;
    if (sessionId !== state.activeSessionId) return;
    attachSessionEvents(sessionId, runId, state.lastSeq || after, { isRetry: true });
  }, delay);
}

function parseSseBlocks(buffer) {
  const normalized = buffer.replaceAll("\r\n", "\n");
  const parts = normalized.split("\n\n");
  const rest = parts.pop() || "";
  const events = [];
  for (const rawBlock of parts) {
    if (!rawBlock.trim()) continue;
    let evName = "message";
    let evId = null;
    const dataLines = [];
    for (const line of rawBlock.split("\n")) {
      if (!line || line.startsWith(":")) continue;
      if (line.startsWith("event:")) evName = line.slice(6).trim();
      else if (line.startsWith("id:")) {
        const parsed = Number.parseInt(line.slice(3).trim(), 10);
        if (Number.isFinite(parsed) && parsed >= 0) evId = parsed;
      } else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
    }
    if (!dataLines.length) continue;
    let payload;
    try { payload = JSON.parse(dataLines.join("\n")); } catch (err) {
      if (evId !== null) throw new Error("无法解析事件，正在重新同步", { cause: err });
      continue;
    }
    events.push({ evName, evId, payload });
  }
  return { events, rest };
}

function createStreamContext(sessionId, ctrl) {
  const scheduleRaf = typeof requestAnimationFrame === "function"
    ? (fn) => requestAnimationFrame(fn)
    : (fn) => setTimeout(fn, 0);
  const cancelRaf = typeof cancelAnimationFrame === "function"
    ? (id) => cancelAnimationFrame(id)
    : (id) => clearTimeout(id);
  if (state.turn && state.turn.sessionId === sessionId && !state.turn.sawTerminal) {
    state.turn.ctrl = ctrl;
    state.activeRenderCtx = state.turn;
    return state.turn;
  }
  const ctx = {
    sessionId,
    ctrl,
    assistantEl: null,
    assistantText: "",
    activity: new TurnActivity(),
    dirtyText: false,
    sealText() {
      if (!ctx.assistantText) return;
      ctx.activity.note("阶段说明", ctx.assistantText, undefined, { markdown: true });
      ctx.assistantEl?.remove();
      ctx.assistantText = "";
      ctx.assistantEl = null;
      ctx.dirtyText = false;
    },
    rafId: null,
    sawTerminal: false,
    reloadSnapshot: false,
    outcome: "",
    taskStatus: "",
    seenSteeringIds: new Set(),
    flush() {
      if (ctx.rafId !== null) {
        cancelRaf(ctx.rafId);
        ctx.rafId = null;
      }
      if (ctx.ctrl !== state.abortCtrl || ctx.sessionId !== state.activeSessionId) return;
      const changed = ctx.activity.flush();
      if (changed && !ctx.dirtyText) scrollTranscript();
      if (ctx.dirtyText) {
        ctx.dirtyText = false;
        const savedScrolls = [];
        if (ctx.assistantEl) {
          const prevPres = ctx.assistantEl.querySelectorAll(".code-block pre");
          for (let i = 0; i < prevPres.length; i++) {
            const pre = prevPres[i];
            if (pre.scrollLeft || pre.scrollTop) {
              savedScrolls.push({ idx: i, text: pre.textContent, left: pre.scrollLeft, top: pre.scrollTop });
            }
          }
        }
        if (!ctx.assistantEl) ctx.assistantEl = createAssistantMsg();
        const rendered = renderMarkdown(ctx.assistantText);
        if (ctx.assistantEl.innerHTML !== rendered) {
          ctx.assistantEl.innerHTML = rendered;
          if (savedScrolls.length) {
            const nextPres = ctx.assistantEl.querySelectorAll(".code-block pre");
            for (const s of savedScrolls) {
              const nextPre = nextPres[s.idx];
              if (nextPre && nextPre.textContent === s.text) {
                nextPre.scrollLeft = s.left;
                nextPre.scrollTop = s.top;
              }
            }
          }
          bindCopyButtons(ctx.assistantEl);
        }
        scrollTranscript();
      }
    },
    scheduleFlush() {
      if (ctx.rafId !== null) return;
      ctx.rafId = scheduleRaf(() => {
        ctx.rafId = null;
        ctx.flush();
      });
    },
  };
  state.turn = state.activeRenderCtx = ctx;
  return ctx;
}

function handleAgentStreamFrame(evName, payload, evId, ctx) {
  if (ctx.ctrl !== state.abortCtrl || ctx.sessionId !== state.activeSessionId) return;
  if (ctx.sawTerminal || ctx.reloadSnapshot || ctx !== state.turn) return;
  if (evName !== "resync_required") {
    if (payload?.session_id && payload.session_id !== ctx.sessionId) return;
    if (payload?.run_id && state.activeRunId && state.activeRunId !== payload.run_id) return;
    if (payload?.run_id) state.activeRunId = payload.run_id;
    const seq = evId ?? payload?.seq;
    if (Number.isFinite(seq)) {
      if (seq <= state.lastSeq && !payload?.already_finished) return;
      // A coalesced delta covers a contiguous range, never a gap. Replay
      // from the last committed cursor if a frame is missing or out of order.
      if (!payload?.already_finished && ((payload?.first_seq ?? seq) !== state.lastSeq + 1 ||
          (payload?.seq != null && payload.seq !== seq))) {
        throw new Error("事件序号不连续，正在重新同步");
      }
      state.lastSeq = seq;
      state.reconnectAttempts = 0;
    }
  }
  if (evName === "ready") {
    state.reconnectAttempts = 0;
    state.resyncReloadCount = 0;
    ctx.activity.setStage(payload.stage || "我正在梳理任务要求。");
    ctx.scheduleFlush();
    setRunning(true);
    setStatus("生成中…", "ok");
    return;
  }
  if (evName === "permission_request") {
    ctx.activity.setStage("正在等待你的授权。");
    ctx.flush();
    appendPermissionCard(payload);
    return;
  }
  if (evName === "permission_expired") {
    expirePermissionCard(payload?.permission_id, payload?.reason || "expired");
    return;
  }
  if (evName === "resync_required") {
    ctx.flush();
    ctx.reloadSnapshot = true;
    return;
  }
  if (evName === "done") {
    ctx.flush();
    ctx.sawTerminal = true;
    const cancelled = Boolean(payload?.cancelled);
    if (payload?.failed) ctx.outcome = "failed";
    ctx.activity.finish(cancelled ? "cancelled" : "");
    scrollTranscript();
    expireAllPendingPermissionCards(cancelled ? "已取消" : "回合已结束");
    setRunning(false);
    state.activeRunId = "";
    state.lastSeq = 0;
    if (cancelled) {
      setStatus("已停止", "");
    } else {
      if (payload?.persist_error) appendNoticeLine(`${payload.persist_error}：本轮内容可能未写入会话记录，刷新后可能丢失。`, "warn");
      if (ctx.outcome === "needs_input") appendNoticeLine("等待补充信息，请直接输入答复继续。", "warn");
      else if (ctx.taskStatus === "partial" || ctx.outcome === "partial") appendNoticeLine(payload?.verification_hint || "任务部分完成，请核对验收结果。", "warn");
      else if (ctx.taskStatus === "blocked" || ctx.outcome === "blocked") appendNoticeLine("任务受阻，请查看回复中的原因。", "warn");
      if (ctx.outcome === "failed" || ctx.taskStatus === "failed") setStatus("执行出错", "err");
      else setStatus("核心已连接 · 原生 Chromium", "ok");
    }
    return;
  }
  if (evName === "error") {
    ctx.flush();
    ctx.sawTerminal = true;
    ctx.activity.finish();
    expireAllPendingPermissionCards("回合已出错");
    setRunning(false);
    state.activeRunId = "";
    state.lastSeq = 0;
    createAssistantMsg().innerHTML = `<p style="color:var(--danger)">执行出错：${escapeHtml(payload?.message || payload?.type || "未知错误")}</p>`;
    setStatus("执行出错", "err");
    return;
  }
  if (evName !== "agent" || !payload) return;
  state.resyncReloadCount = 0;

  if (payload.outcome) ctx.outcome = String(payload.outcome);
  if (payload.task_status) ctx.taskStatus = String(payload.task_status);
  if (payload.reset_text) {
    ctx.assistantText = "";
    ctx.dirtyText = false;
    if (ctx.assistantEl) {
      ctx.assistantEl.remove();
      ctx.assistantEl = null;
    }
  }
  if (payload.user_message) {
    ctx.flush();
    const sid = payload.steering_id ? String(payload.steering_id) : "";
    if (!sid || !ctx.seenSteeringIds.has(sid)) {
      if (sid) ctx.seenSteeringIds.add(sid);
      const pending = Array.from(document.querySelectorAll(".msg-user[data-steering-pending='1']"))
        .find((el) => el.dataset.steeringText === payload.user_message);
      if (pending) {
        delete pending.dataset.steeringPending;
        pending.textContent = `[插话 · 已接收] ${payload.user_message}`;
      } else {
        appendUserMsg(`[插话] ${payload.user_message}`);
      }
    }
  }
  if (payload.commentary) ctx.activity.note("阶段说明", payload.commentary, undefined, { markdown: true });
  if (payload.retry?.phase === "scheduled" || payload.notice_kind === "retry") {
    ctx.activity.setStage("连接波动，正在重试。");
  }
  if (payload.notice) {
    const kind = String(payload.notice_kind || "");
    if (["spill", "context", "output_format", "reply_review", "repair_retry", "retry", "execution_limit", "verification", "task_scope", "plan", ""].includes(kind)) {
      ctx.activity.note(kind === "retry" ? "重试记录" : "运行记录", payload.notice);
    } else {
      appendNoticeLine(payload.notice, kind === "retry" ? "retry" : "");
    }
  } else if (payload.retry) {
    const r = payload.retry;
    if (!r.phase || r.phase === "scheduled") {
      if (!r.phase) ctx.activity.setStage("连接波动，正在重试。");
      ctx.activity.note("重试记录", `请求波动（${r.reason || "网络波动"}），正在自动重试（第 ${r.attempt}/${r.limit} 次）…`);
    }
  }
  if (payload.compact) {
    const c = payload.compact;
    const reason = c.reason || c.kind || "auto";
    const phase = c.phase || c.stage || "";
    const before = c.before ?? c.before_tokens ?? 0;
    const after = c.after ?? c.after_tokens ?? 0;
    const label = reason === "auto" ? "自动压缩" : "超限恢复";
    let msg = "";
    if (phase === "before") msg = `正在${label}上下文（约 ${before} tokens）…`;
    else if (phase === "after") msg = `上下文${label}完成：约 ${before} → ${after} tokens。`;
    else msg = `${c.error || "上下文压缩状态更新"}`;
    ctx.activity.note("上下文整理", msg);
  }
  if (payload.plan && Array.isArray(payload.plan.steps) && payload.plan.steps.length) {
    const icons = { pending: "○", in_progress: "◉", completed: "✓" };
    const lines = payload.plan.steps.map((s) => `${icons[s.status] || "○"} ${s.title}`).join("\n");
    ctx.activity.note("任务计划", lines, "plan");
  }
  if (payload.usage && !["reply_review", "reply_calibration", "decision_check"].includes(payload.usage_purpose)) {
    state.contextUsage = payload.usage;
  }
  if (payload.text) {
    ctx.activity.setStage("");
    ctx.assistantText += payload.text;
    ctx.dirtyText = true;
  }
  if (payload.tool) {
    if (payload.seal_text) ctx.sealText();
    ctx.activity.update(payload.tool);
  }
  if (payload.stage && !payload.text) ctx.activity.setStage(payload.stage);
  if (ctx.activity.dirty || ctx.dirtyText) ctx.scheduleFlush();
  if (payload.error) {
    ctx.outcome = "failed";
    ctx.activity.setStage("");
    ctx.flush();
    createAssistantMsg().innerHTML = `<p style="color:var(--danger)">${escapeHtml(payload.error.message || payload.error.type)}</p>`;
  }
}

async function consumeAgentSse(resp, ctx) {
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      if (ctx.ctrl !== state.abortCtrl || ctx.sessionId !== state.activeSessionId) return;
      buffer += decoder.decode(value, { stream: true });
      const parsed = parseSseBlocks(buffer);
      buffer = parsed.rest;
      for (const item of parsed.events) {
        handleAgentStreamFrame(item.evName, item.payload, item.evId, ctx);
        if (ctx.reloadSnapshot || ctx.sawTerminal) return;
      }
    }
  } finally {
    if (reader.cancel) await reader.cancel().catch(() => {});
  }
  // EOF without a blank line is an incomplete frame. Reattach at the last complete ID.
  ctx.flush();
}

async function attachSessionEvents(sessionId, runId, after = 0, { isRetry = false } = {}) {
  if (!isRetry) detachLocalStream();
  else {
    clearReconnectTimer();
    if (state.abortCtrl) {
      const prev = state.abortCtrl;
      state.abortCtrl = null;
      prev.abort();
    }
  }
  if (sessionId !== state.activeSessionId) return;
  const ctrl = new AbortController();
  state.abortCtrl = ctrl;
  const ctx = createStreamContext(sessionId, ctrl);
  setRunning(true);
  try {
    const qs = new URLSearchParams({
      project: state.activeProject,
      after: String(after || 0),
    });
    if (runId) qs.set("run_id", runId);
    const resp = await api(`/api/sessions/${encodeURIComponent(sessionId)}/events?${qs.toString()}`, {
      signal: ctrl.signal,
    });
    setStatus("生成中…", "ok");
    await consumeAgentSse(resp, ctx);
  } catch (err) {
    if (err.name === "AbortError") return;
    if (err.status === 400 || err.status === 401 || err.status === 403) {
      if (ctrl === state.abortCtrl && sessionId === state.activeSessionId) {
        setRunning(false);
        ctx.activity.finish("offline");
        expireAllPendingPermissionCards("连接鉴权或参数错误");
        setStatus(`同步失败 (${err.status})`, "err");
      }
      return;
    }
    if (ctrl === state.abortCtrl && sessionId === state.activeSessionId && !ctx.sawTerminal) {
      scheduleReconnect(sessionId, state.activeRunId || runId, state.lastSeq || after);
    }
    return;
  } finally {
    if (state.activeRenderCtx === ctx && ctx.ctrl === ctrl) {
      ctx.flush();
      state.activeRenderCtx = null;
    }
    if (state.abortCtrl === ctrl) state.abortCtrl = null;
  }
  if (sessionId !== state.activeSessionId || ctx !== state.turn) return;
  if (ctx.reloadSnapshot) {
    if (state.resyncReloadCount >= 3) {
      setRunning(false);
      ctx.activity.finish("offline");
      expireAllPendingPermissionCards("同步失败，请刷新页面");
      setStatus("状态同步失败（请手动刷新）", "err");
      return;
    }
    state.resyncReloadCount += 1;
    openSession(sessionId, { preserveResyncCount: true });
    return;
  }
  if (!ctx.sawTerminal) {
    scheduleReconnect(sessionId, state.activeRunId || runId, state.lastSeq || after);
    return;
  }
  await Promise.all([loadSessions(), loadDirectory(state.currentDirRel)]);
}

async function openSession(sessionId, opts = {}) {
  const myOpenSeq = ++state.openSeq;
  state.openAbort?.abort();
  const openAbort = new AbortController();
  state.openAbort = openAbort;
  detachLocalStream();
  if (!opts.preserveResyncCount) state.resyncReloadCount = 0;
  let data;
  try {
    data = await apiJson(
      `/api/sessions/${encodeURIComponent(sessionId)}?project=${encodeURIComponent(state.activeProject)}`,
      { signal: openAbort.signal }
    );
  } catch (err) {
    if (err.name !== "AbortError" && myOpenSeq === state.openSeq) {
      showToast(`打开会话失败: ${err.message}`);
    }
    return;
  } finally {
    if (state.openAbort === openAbort) state.openAbort = null;
  }
  if (myOpenSeq !== state.openSeq) return;
  switchComposer(state.activeProject, sessionId);
  state.activeRunId = data.active_run_id || "";
  state.lastSeq = Number(data.last_seq || 0);
  state.lockedBy = data.locked_by || null;
  $("chatTitle").textContent = data.session?.title || "会话";
  clearTranscript(false);
  const msgs = data.messages || [];
  if (!msgs.length) {
    clearTranscript(true);
  } else {
    let activity = new TurnActivity();
    const finishHistory = () => {
      activity.finish();
      // Missing receipts must be inspectable even on a truncated first page.
      for (const [id, tool] of activity.tools) {
        if (tool.status === "interrupted") {
          activity.renderRow(id);
          activity.changed.delete(id);
        }
      }
    };
    for (const m of msgs) {
      const blocks = m.content || [];
      const texts = blocks.filter(b => b.type === "text").map(b => b.text).join("\n");
      if (m.role === "user" && (texts || blocks.some(b => b.type === "image"))) {
        finishHistory();
        activity = new TurnActivity();
        appendUserMsg(texts || "[图片附件]");
      }
      if (m.role === "assistant" && texts) {
        if (m.turn_status === "repair_retry" ||
            blocks.some(b => b.type === "tool_use" && b.name !== "ask_user")) {
          activity.note("阶段说明", texts, undefined, { markdown: true });
        } else {
          activity.flush();
          const el = createAssistantMsg();
          el.innerHTML = renderMarkdown(texts);
          bindCopyButtons(el);
        }
      }
      if (m.role === "assistant" && m.turn_status === "partial") {
        appendNoticeLine(m.verification_hint || "任务部分完成，请核对验收结果。", "warn");
      }
      if (m.turn_status === "failed" && m.turn_error) {
        activity.note("错误详情", m.turn_error);
      }
      for (const b of blocks) {
        if (b.type === "tool_use") {
          activity.update({ tool_id: b.id, name: b.name, label: b.label, arguments: b.arguments, phase: "requested" });
        } else if (b.type === "tool_result") {
          activity.update({ tool_id: b.tool_use_id, phase: "end", execution_status: b.execution_status, exit_code: b.exit_code,
            result: { content: b.content, is_error: b.is_error } });
        }
      }
    }
    finishHistory();
  }
  if (data.display) {
    const ctx = createStreamContext(sessionId, state.abortCtrl);
    const { tools, notes, ...rest } = data.display;
    for (const tool of tools) ctx.activity.update(tool);
    for (const note of notes) handleAgentStreamFrame("agent", note, null, ctx);
    handleAgentStreamFrame("agent", rest, null, ctx);
    ctx.flush();
    if (!data.running) {
      ctx.sawTerminal = true;
      ctx.activity.finish(data.terminal_status);
    }
  }
  if (data.locked_by && !data.running) {
    const holder = data.locked_by;
    appendNoticeLine(`只读提示：该会话正被 ${holder.client || "其他端"} (PID ${holder.pid || "?"}) 占用运行中。`, "warn");
    setStatus(`只读 · 被 ${holder.client || "其他端"} 占用`, "err");
  } else if (!data.running) {
    setStatus("核心已连接 · 原生 Chromium", "ok");
  }
  for (const perm of data.pending_permissions || []) {
    appendPermissionCard(perm);
  }
  setRunning(Boolean(data.running));
  scrollTranscript();
  renderSessionList();
  if (data.running && data.active_run_id) {
    attachSessionEvents(sessionId, data.active_run_id, state.lastSeq);
  }
}

// ---------- Image Attachments ----------
// Keep draft ownership stable while switching sessions or waiting for a
// create-session request. Attachments finish against the initiating draft.
const promptDrafts = new Map();
let composer = { text: "", images: state.attachments, pending: 0, failed: [] };
const promptKey = () => JSON.stringify([state.activeProject, state.activeSessionId]);

function displayComposer() {
  $("promptInput").value = composer.text;
  state.attachments = composer.images;
  renderAttachments();
  const retry = $("restorePrompt");
  retry.classList.toggle("is-hidden", !composer.failed.length);
  retry.textContent = "恢复未发送内容 (" + composer.failed.length + ")";
}

function switchComposer(project, session, discard = false) {
  if (project === state.activeProject && session === state.activeSessionId && !discard) return;
  composer.text = $("promptInput").value;
  if (!discard && (composer.sending || composer.text || composer.images.length || composer.pending || composer.failed.length)) {
    promptDrafts.set(promptKey(), composer);
  } else {
    promptDrafts.delete(promptKey());
  }
  state.activeProject = project;
  state.activeSessionId = session;
  composer = promptDrafts.get(promptKey()) || { text: "", images: [], pending: 0, failed: [] };
  promptDrafts.delete(promptKey());
  displayComposer();
}

function restoreUnsent(owner, message) {
  if (owner === composer) owner.text = $("promptInput").value;
  if (!owner.text && !owner.images.length && !owner.pending) {
    owner.text = message.text;
    owner.images = message.images;
  } else {
    owner.failed.push(message);
  }
  if (owner === composer) displayComposer();
}

$("restorePrompt").onclick = () => {
  if (!composer.failed.length) return;
  if (composer.pending) return showToast("图片正在读取，请稍后恢复");
  const previous = composer.failed.shift();
  const text = $("promptInput").value;
  if (text || composer.images.length) composer.failed.push({ text, images: composer.images });
  composer.text = previous.text;
  composer.images = previous.images;
  displayComposer();
};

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
const MAX_IMAGE_FILE_BYTES = 5 * 1024 * 1024;

function addImageFiles(fileList) {
  for (const file of fileList || []) {
    if (!ALLOWED_IMAGE_TYPES.has((file.type || "").toLowerCase())) {
      if (file.type && file.type.startsWith("image/")) showToast(`不支持的图片格式：${file.type}`);
      continue;
    }
    if (typeof file.size === "number" && file.size > MAX_IMAGE_FILE_BYTES) {
      showToast(`图片 ${file.name || ""} 超过 5 MB 上限，已忽略`);
      continue;
    }
    const owner = composer;
    if (owner.images.length + owner.pending >= 6) {
      showToast("每条消息最多添加 6 张图片");
      break;
    }
    const reader = new FileReader();
    owner.pending++;
    reader.onloadend = () => { owner.pending--; };
    reader.onerror = () => { if (owner === composer) showToast("图片读取失败"); };
    reader.onload = () => {
      owner.images.push({ name: file.name || "image.png", media_type: file.type, dataUrl: reader.result });
      if (owner === composer) renderAttachments();
    };
    reader.readAsDataURL(file);
  }
}

// ---------- Send / SSE ----------
async function sendPrompt() {
  if (composer.sending) return;
  const input = $("promptInput");
  const owner = composer;
  if (owner.pending) {
    showToast("图片正在读取，请稍后发送");
    return;
  }
  const submitted = { text: input.value, images: owner.images };
  const text = input.value.trim();
  const images = state.attachments.map((a) => ({ media_type: a.media_type, data: a.dataUrl }));
  if (!text && !images.length) return;

  if (state.running && state.activeSessionId) {
    if (images.length > 0) {
      showToast("运行中插话暂不支持图片附件，请移除附件或等待本轮结束。");
      return;
    }
    owner.sending = submitted;
    const steerSessionId = state.activeSessionId;
    try {
      input.value = "";
      await apiJson(`/api/sessions/${encodeURIComponent(steerSessionId)}/steer`, {
        method: "POST",
        body: JSON.stringify({ project: state.activeProject, text }),
      });
      if (owner === composer && steerSessionId === state.activeSessionId) {
        removeEmptyState();
        const div = document.createElement("div");
        div.className = "msg msg-user";
        div.dataset.steeringPending = "1";
        div.dataset.steeringText = text;
        div.textContent = `[插话] ${text}`;
        $("transcript").appendChild(div);
        scrollTranscript();
      }
    } catch (err) {
      restoreUnsent(owner, submitted);
      showToast(`插话失败: ${err.message}`);
    } finally {
      if (owner.sending === submitted) owner.sending = null;
    }
    return;
  }

  // Freeze the complete request before an asynchronous session allocation.
  const payload = {
    project: state.activeProject,
    prompt: text,
    images,
    model: $("modelSelect").value,
    permission_mode: $("permModeSelect").value,
    mode: $("planModeToggle").checked ? "plan" : "normal",
  };
  owner.sending = submitted;
  let ctrl = null;
  let ctx = null;
  let mySessionId = state.activeSessionId;
  const myOpenSeq = state.openSeq;
  // The editor now belongs to the next message, including while the
  // server is allocating the first session ID.
  owner.text = "";
  owner.images = [];
  displayComposer();
  let accepted = false;
  try {
    if (!mySessionId) {
      const created = await apiJson("/api/sessions", {
        method: "POST",
        body: JSON.stringify({ project: state.activeProject }),
      });
      if (myOpenSeq !== state.openSeq || owner !== composer) {
        restoreUnsent(owner, submitted);
        return;
      }
      mySessionId = created.session_id;
      state.activeSessionId = mySessionId;
    }
    detachLocalStream();
    state.activeRunId = "";
    state.lastSeq = 0;
    state.lockedBy = null;
    state.turn = null;
    state.follow = true;
    appendUserMsg(text || "[图片附件]");
    setRunning(true);
    ctrl = new AbortController();
    state.abortCtrl = ctrl;
    ctx = createStreamContext(mySessionId, ctrl);
    ctx.activity.setStage("正在提交任务。");
    ctx.scheduleFlush();
    const resp = await api(`/api/sessions/${encodeURIComponent(mySessionId)}/messages`, {
      method: "POST",
      signal: ctrl.signal,
      body: JSON.stringify(payload),
    });
    accepted = true;
    // Release handshake lock before consuming SSE so steering works in the same tab.
    if (owner.sending === submitted) owner.sending = null;
    await consumeAgentSse(resp, ctx);
  } catch (err) {
    if (!accepted) restoreUnsent(owner, submitted);
    if (err.name === "AbortError" || owner !== composer || myOpenSeq !== state.openSeq) return;
    if (!state.activeRunId && ctx === state.turn) ctx?.activity.finish();
    if (err.status === 409 && err.data?.locked_by) {
      const holder = err.data.locked_by;
      state.lockedBy = holder;
      showToast(`会话正被 ${holder.client || "其他端"} (PID ${holder.pid || "?"}) 占用`);
      if (mySessionId === state.activeSessionId) {
        appendNoticeLine(`无法发送：该会话正被 ${holder.client || "其他端"} (PID ${holder.pid || "?"}) 占用。`, "err");
      }
      if (ctx) ctx.sawTerminal = true;
      expireAllPendingPermissionCards("会话被其他端占用");
      if (state.abortCtrl === ctrl) {
        setRunning(false);
        state.abortCtrl = null;
      }
      return;
    }
    if (ctx && !ctx.sawTerminal && state.activeRunId && ctrl === state.abortCtrl && mySessionId === state.activeSessionId) {
      scheduleReconnect(mySessionId, state.activeRunId, state.lastSeq);
      return;
    }
    if (mySessionId === state.activeSessionId && (!ctrl || state.abortCtrl === ctrl)) {
      expireAllPendingPermissionCards("连接中断");
      createAssistantMsg().innerHTML = `<p style="color:var(--danger)">连接中断：${escapeHtml(err.message)}</p>`;
    }
  } finally {
    if (owner.sending === submitted) owner.sending = null;
    if (ctx && state.activeRenderCtx === ctx && ctx.ctrl === ctrl) {
      ctx.flush();
      state.activeRenderCtx = null;
    }
    if (ctrl && state.abortCtrl === ctrl) {
      state.abortCtrl = null;
    }
    if (owner !== composer || mySessionId !== state.activeSessionId || (ctx && ctx !== state.turn)) return;
    if (ctx && ctx.reloadSnapshot) {
      if (state.resyncReloadCount >= 3) {
        setRunning(false);
        ctx.activity.finish("offline");
        expireAllPendingPermissionCards("同步失败，请刷新页面");
        setStatus("状态同步失败（请手动刷新）", "err");
        return;
      }
      state.resyncReloadCount += 1;
      openSession(mySessionId, { preserveResyncCount: true });
      return;
    }
    if (ctx && !ctx.sawTerminal && state.activeRunId && !state.reconnectTimer) {
      scheduleReconnect(mySessionId, state.activeRunId, state.lastSeq);
      return;
    }
    if (!state.reconnectTimer) {
      setRunning(false);
      await Promise.all([loadSessions(), loadDirectory(state.currentDirRel)]);
    }
  }
}

async function stopTurn() {
  if (!state.activeSessionId) return;
  const targetId = state.activeSessionId;
  const targetProject = state.activeProject;
  const stopBtn = $("btnStop");
  if (stopBtn) stopBtn.disabled = true;
  let cancelOk = false;
  try {
    const result = await apiJson(`/api/sessions/${encodeURIComponent(targetId)}/cancel`, {
      method: "POST",
      body: JSON.stringify({ project: targetProject }),
    });
    cancelOk = result.cancelled !== false;
  } catch (err) {
    showToast(`停止失败: ${err?.message || "请求异常"}`);
    if (targetId === state.activeSessionId) {
      setStatus("停止请求失败，后台可能仍在运行", "err");
    }
  } finally {
    if (stopBtn) stopBtn.disabled = false;
  }
  if (cancelOk && targetId === state.activeSessionId && !state.turn?.sawTerminal) {
    // Keep the SSE subscription until outstanding receipts and done arrive.
    if (state.running && state.activeRunId && state.abortCtrl) {
      state.turn?.activity.setStage("正在停止任务。");
      state.turn?.scheduleFlush();
      return;
    }
    state.turn?.activity.finish("cancelled");
    detachLocalStream();
    expireAllPendingPermissionCards("已取消");
    setRunning(false);
    state.activeRunId = "";
    state.lastSeq = 0;
    setStatus("已停止", "");
  }
}

// ---------- Files, Editor & Preview ----------
async function loadDirectory(rel = "") {
  if (!state.activeProject) return;
  const request = ++directorySeq;
  state.currentDirRel = rel;
  $("filePathLabel").textContent = rel ? `/${rel}` : "/";
  const tree = $("fileTree");
  try {
    const data = await apiJson(
      `/api/files?project=${encodeURIComponent(state.activeProject)}&rel=${encodeURIComponent(rel)}`
    );
    if (request !== directorySeq) return;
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
    if (request !== directorySeq) return;
    tree.innerHTML = `<div class="mono-muted" style="padding:10px;color:var(--danger)">${escapeHtml(err.message)}</div>`;
  }
}

function setCodeDirty(flag) {
  state.codeDirty = flag;
  const doc = state.openCodeFile;
  $("codeDirtyDot").classList.toggle("is-hidden", !flag);
  $("btnSaveCode").disabled = !flag || !doc?.version || doc.saving || doc.project !== state.activeProject;
  $("codeConflict").classList.toggle("is-hidden", !doc?.conflict);
  const comparison = doc?.comparison;
  $("diskCode").classList.toggle("is-hidden", !comparison);
  $("compareActions").classList.toggle("is-hidden", !comparison);
  const diskText = comparison?.text ?? "";
  if ($("diskCode").value !== diskText) $("diskCode").value = diskText;
  if (doc?.conflict) {
    $("conflictNote").textContent = comparison ? "磁盘版本（只读）" : "磁盘文件已变化，草稿已保留";
    $("btnCompareCode").textContent = comparison ? "收起对照" : "对照磁盘版本";
    $("btnCompareCode").disabled = doc.saving || doc.comparing;
    $("btnUseDiskBase").disabled = doc.saving;
  }
}

async function compareCurrentCode() {
  const doc = state.openCodeFile;
  if (!doc?.conflict || doc.saving || doc.comparing) return;
  if (doc.comparison) {
    doc.comparison = null;
    setCodeDirty(true);
    return;
  }
  doc.comparing = true;
  setCodeDirty(true);
  try {
    const params = new URLSearchParams({ project: doc.project, rel: doc.rel });
    const data = await apiJson("/api/files/content?" + params);
    if (state.openCodeFile !== doc || !doc.conflict || data.project !== doc.project || data.rel !== doc.rel) return;
    if (!data.version) {
      showToast(data.read_only_reason || "磁盘文件无法完整读取或已脱敏，请在外部核对");
      return;
    }
    doc.comparison = { version: data.version, text: data.content.replace(/\r\n?/g, "\n") };
  } catch (err) {
    if (state.openCodeFile === doc) showToast("读取磁盘版本失败，当前草稿已保留");
  } finally {
    doc.comparing = false;
    if (state.openCodeFile === doc) setCodeDirty(codeDrafts.has(doc.key));
  }
}

function acknowledgeDiskVersion() {
  const doc = state.openCodeFile;
  if (!doc?.comparison || doc.saving) return;
  // Acknowledge just the version the user inspected. A later save must still
  // pass the server's version check, even if the disk changed during review.
  doc.saved = doc.comparison.text;
  doc.version = doc.comparison.version;
  doc.comparison = null;
  doc.conflict = false;
  recordCodeEdit();
  showToast(state.codeDirty ? "草稿已保留，点击保存后才会写入磁盘" : "草稿与磁盘内容一致");
}

// Only retain changed documents. The in-flight save keeps its own reference
// even if the user switches tabs, opens another file or leaves the project.
const codeDrafts = new Map();
const codeKey = (project, rel) => JSON.stringify([project, rel]);
let fileSeq = 0, directorySeq = 0, previewSeq = 0;

function recordCodeEdit() {
  const doc = state.openCodeFile;
  if (!doc?.version || doc.project !== state.activeProject) return;
  doc.revision++;
  doc.text = $("codeEditor").value;
  const dirty = doc.saving || !!doc.conflict || doc.text !== doc.saved;
  if (dirty) codeDrafts.set(doc.key, doc);
  else codeDrafts.delete(doc.key);
  setCodeDirty(dirty);
}

async function openCodeFile(rel) {
  const project = state.activeProject;
  const request = ++fileSeq;
  const key = codeKey(project, rel);
  try {
    let doc = codeDrafts.get(key);
    if (doc && doc === state.openCodeFile) {
      if (doc.saving || !confirm("重新读取磁盘文件会丢弃当前草稿。继续吗？")) {
        switchWsTab("code");
        return;
      }
      doc = null;
    }
    if (!doc) {
      const current = state.openCodeFile?.key === key ? state.openCodeFile : null;
      const revision = current?.revision;
      const data = await apiJson(
        `/api/files/content?project=${encodeURIComponent(project)}&rel=${encodeURIComponent(rel)}`
      );
      if (request !== fileSeq || project !== state.activeProject || data.project !== project) return;
      if (current && current.revision !== revision) {
        showToast("读取期间文档已修改，已保留当前编辑");
        return;
      }
      const saved = data.binary ? `[二进制文件 · ${formatBytes(data.size)}]` : data.content.replace(/\r\n?/g, "\n");
      doc = { ...data, project, key, saved, text: saved, revision: 0, saving: false };
      codeDrafts.delete(key);
    }
    state.openCodeFile = doc;
    $("tabCode").disabled = false;
    const notes = [];
    if (doc.truncated) notes.push("仅显示前 512 KB，只读");
    if (doc.secrets_redacted) notes.push(`已脱敏 ${doc.secrets_redacted} 处凭据，只读预览`);
    if (doc.read_only_reason) notes.push(doc.read_only_reason);
    $("codeFilePath").textContent = doc.rel + (notes.length ? `（${notes.join("，")}）` : "");
    $("codeEditor").value = doc.text;
    $("codeEditor").readOnly = !doc.version;
    setCodeDirty(codeDrafts.has(key));
    $("btnSwitchPreview").classList.toggle("is-hidden", ![".html", ".htm"].includes(doc.ext));
    switchWsTab("code");
  } catch (err) {
    if (request === fileSeq) showToast(`打开文件失败: ${err.message}`);
  }
}

async function saveCurrentCode() {
  const doc = state.openCodeFile;
  if (!doc?.version || doc.saving || !state.codeDirty || doc.project !== state.activeProject) return;
  const content = doc.text;
  doc.revision++;
  doc.saving = true;
  setCodeDirty(true);
  try {
    const result = await apiJson("/api/files/content", {
      method: "PUT",
      body: JSON.stringify({ project: doc.project, rel: doc.rel, content, version: doc.version }),
    });
    doc.saved = content;
    doc.version = result.version;
    doc.conflict = false;
    doc.comparison = null;
    if (doc.text === doc.saved) codeDrafts.delete(doc.key);
    if (state.openCodeFile === doc) {
      showToast(doc.text === doc.saved ? "已保存" : "上一版已保存，当前修改尚未保存");
      if (state.openPreview && [".html", ".htm", ".css", ".js", ".mjs"].includes(doc.ext)) reloadPreview();
    }
  } catch (err) {
    if (err.status === 409) doc.conflict = true;
    if (state.openCodeFile === doc) showToast(`保存失败: ${err.message}`, 6000);
  } finally {
    doc.saving = false;
    if (state.openCodeFile === doc) setCodeDirty(codeDrafts.has(doc.key));
  }
}

window.addEventListener("beforeunload", (event) => {
  if (!codeDrafts.size) return;
  event.preventDefault();
  event.returnValue = "";
});

async function openHtmlPreview(rel) {
  const request = ++previewSeq;
  try {
    const data = await apiJson("/api/preview/start", {
      method: "POST",
      body: JSON.stringify({ project: state.activeProject, rel }),
    });
    if (request !== previewSeq) return;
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
    const projQuery = state.activeProject ? `?project=${encodeURIComponent(state.activeProject)}` : "";
    try { await apiJson(`/api/terminal/${encodeURIComponent(state.terminalId)}${projQuery}`, { method: "DELETE" }); } catch (_e) {}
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
  const myAbort = new AbortController();
  state.terminalAbort = myAbort;
  const outEl = $("termOutput");
  const projQuery = state.activeProject ? `?project=${encodeURIComponent(state.activeProject)}` : "";
  try {
    const resp = await api(`/api/terminal/${encodeURIComponent(tid)}/stream${projQuery}`, {
      signal: myAbort.signal,
    });
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      if (tid !== state.terminalId || myAbort !== state.terminalAbort) return;
      buffer += decoder.decode(value, { stream: true });
      const parsed = parseSseBlocks(buffer);
      buffer = parsed.rest;
      for (const { evName, payload } of parsed.events) {
        if (tid !== state.terminalId || myAbort !== state.terminalAbort) return;
        if (evName === "output") {
          outEl.textContent += payload.plain ?? payload.data ?? "";
          if (outEl.textContent.length > 120000) outEl.textContent = outEl.textContent.slice(-80000);
          outEl.scrollTop = outEl.scrollHeight;
        } else if (evName === "truncated") {
          outEl.textContent += `\n[提示] ${payload.message || "终端输出过快，已略过部分中间帧"}\n`;
          outEl.scrollTop = outEl.scrollHeight;
        } else if (evName === "exit") {
          $("termStatusLabel").textContent = "终端已退出（点重启重新打开）";
        }
      }
    }
  } catch (err) {
    if (err?.name !== "AbortError" && tid === state.terminalId && myAbort === state.terminalAbort) {
      $("termStatusLabel").textContent = `终端连接中断: ${err?.message || "未知错误"}（点重启恢复）`;
    }
  }
}

async function sendTerminalInput(data) {
  if (!state.terminalId) return;
  await apiJson(`/api/terminal/${encodeURIComponent(state.terminalId)}/input`, {
    method: "POST",
    body: JSON.stringify({ project: state.activeProject, data }),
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
    const keyName = p.name || p.use || "";
    const label = p.display_name || keyName || "default";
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
      $("provName").value = keyName || p.display_name || "";
      $("provModel").value = p.model;
      $("provProtocol").value = p.protocol || "";
      $("provBaseUrl").value = p.base_url || "";
      $("provApiKey").value = "";
    };
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn-danger";
    delBtn.textContent = "删除";
    if (!keyName) {
      delBtn.disabled = true;
      delBtn.title = "config.yaml 中该条目缺少 name/use，请手动编辑文件";
    }
    delBtn.onclick = async () => {
      if (!confirm(`删除提供商「${label}」？`)) return;
      try {
        await apiJson(`/api/settings/provider/${encodeURIComponent(keyName)}`, { method: "DELETE" });
        await refreshSettings();
        const prov = await apiJson(`/api/providers?project=${encodeURIComponent(state.activeProject)}`);
        state.providers = prov.providers || [];
        renderModelSelect();
      } catch (err) {
        showToast(`删除提供商失败: ${err?.message || err}`);
      }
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
      el.removeEventListener("pointercancel", onUp);
      el.removeEventListener("lostpointercapture", onUp);
      try {
        if (el.hasPointerCapture(e.pointerId)) el.releasePointerCapture(e.pointerId);
      } catch (_) {}
    };
    el.addEventListener("pointermove", onMove);
    el.addEventListener("pointerup", onUp);
    el.addEventListener("pointercancel", onUp);
    el.addEventListener("lostpointercapture", onUp);
  });
}

// ---------- Event Wiring ----------
$("btnNewTask").onclick = createNewSession;
$("btnRefreshSessions").onclick = loadSessions;
$("sessionSearch").oninput = (e) => { state.sessionFilter = e.target.value; renderSessionList(); };
$("btnRefreshFiles").onclick = () => loadDirectory(state.currentDirRel);
$("projectSelect").onchange = async (e) => {
  state.openSeq += 1;
  state.openAbort?.abort();
  detachLocalStream();
  setRunning(false);
  state.activeRunId = "";
  state.lastSeq = 0;
  state.lockedBy = null;
  const project = e.target.value;
  switchComposer(project, "");
  state.sessions = [];
  renderSessionList();
  $("fileTree").replaceChildren();
  fileSeq++;
  directorySeq++;
  previewSeq++;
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
  try {
    const prov = await apiJson(`/api/providers?project=${encodeURIComponent(state.activeProject)}`);
    if (project !== state.activeProject) return;
    state.providers = prov.providers || [];
    renderModelSelect();
  } catch (err) {
    if (project !== state.activeProject) return;
    state.providers = [];
    renderModelSelect();
    showToast(`加载模型列表失败: ${err?.message || err}`);
  }
  await Promise.all([
    loadSessions().catch((err) => showToast(`加载会话失败: ${err?.message || err}`)),
    loadDirectory("").catch((err) => showToast(`加载目录失败: ${err?.message || err}`)),
  ]);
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

$("codeEditor").oninput = recordCodeEdit;
$("btnSaveCode").onclick = saveCurrentCode;
$("btnCompareCode").onclick = compareCurrentCode;
$("btnUseDiskBase").onclick = acknowledgeDiskVersion;
$("btnSwitchCode").onclick = () => state.openPreview && openCodeFile(state.openPreview.rel);
$("btnSwitchPreview").onclick = () => state.openCodeFile && openHtmlPreview(state.openCodeFile.rel);
$("btnCopyCode").onclick = () => {
  navigator.clipboard?.writeText($("codeEditor").value || "")
    .then(() => showToast("源码已复制"))
    .catch(() => showToast("复制失败，请检查剪贴板权限"));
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
