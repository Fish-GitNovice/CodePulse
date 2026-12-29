"use strict";
/* ==========================================================================
   初始状态与本地持久化
   ========================================================================== */
const STORAGE_KEY = "codepulse.preferences.v1";

const DEFAULT_SHORTCUTS = [
  { group: "常用与导航", id: "newChat",        label: "新建对话",           keys: ["Ctrl", "N"] },
  { group: "常用与导航", id: "openPrefs",      label: "打开偏好设置",       keys: ["Ctrl", ","] },
  { group: "常用与导航", id: "searchPrefs",    label: "查找 / 搜索设置",     keys: ["Ctrl", "F"] },
  { group: "常用与导航", id: "openShortcuts",  label: "打开键盘快捷键",     keys: ["Ctrl", "/"] },
  { group: "常用与导航", id: "stopGen",        label: "中断生成 / 退出查找", keys: ["Esc"] },
  { group: "常用与导航", id: "toggleLeftSide", label: "显示 / 收起项目栏",  keys: ["Ctrl", "\\"] },
  { group: "常用与导航", id: "toggleSide",     label: "显示 / 收起右侧栏",  keys: ["Ctrl", "B"] },
  { group: "常用与导航", id: "selectProject",  label: "选择最近项目",       keys: ["Ctrl", "Alt", "Shift", "O"] },
];

function getBuiltinShortcutSections() {
  const ctrlSend = S.sendKey === "ctrl_enter";
  return [
    {
      group: "聊天输入",
      badge: "内置",
      items: [
        { label: "发送消息",       keys: ctrlSend ? ["Ctrl", "Enter"] : ["Enter"] },
        { label: "插入换行",       keys: ctrlSend ? ["Enter"] : ["Shift", "Enter"] },
        { label: "调取上一条输入", keys: ["↑"] },
        { label: "调取下一条输入", keys: ["↓"] },
        { label: "补全斜杠命令",   keys: ["Tab"] },
        { label: "附加剪贴板图片", keys: ["Ctrl", "V"] },
      ],
    },
    {
      group: "编辑操作",
      badge: "内置",
      items: [
        { label: "撤销", keys: ["Ctrl", "Z"] },
        { label: "重做", keys: ["Ctrl", "Y"] },
        { label: "剪切", keys: ["Ctrl", "X"] },
        { label: "复制", keys: ["Ctrl", "C"] },
        { label: "粘贴", keys: ["Ctrl", "V"] },
        { label: "全选", keys: ["Ctrl", "A"] },
      ],
    },
    {
      group: "内置浏览器",
      badge: "内置",
      items: [
        { label: "聚焦地址栏", keys: ["Ctrl", "L"] },
        { label: "后退",       keys: ["Alt", "←"] },
        { label: "前进",       keys: ["Alt", "→"] },
        { label: "刷新页面",   keys: ["Ctrl", "R"] },
        { label: "放大页面",   keys: ["Ctrl", "="] },
        { label: "缩小页面",   keys: ["Ctrl", "-"] },
        { label: "重置缩放",   keys: ["Ctrl", "0"] },
      ],
    },
  ];
}

const DEFAULT_POLICY_RULES = [
  { effect: "allow", tool: "run", pattern: "pytest *" },
  { effect: "allow", tool: "write", pattern: "docs/**" },
  { effect: "deny",  tool: "run", pattern: "rm -rf *" },
];

const DEFAULT_STATE = {
  // 1. 通用
  capabilityMode: "balanced",
  queue: "immediate",
  sendKey: "enter",
  notify: true,
  nosleep: false,
  replyReview: true,
  autoCheckpoints: true,

  // 2. 外观
  theme: "dark",
  font: "Noto Sans SC",
  fontSize: 16,
  uiFontSize: 14,
  codeSize: 14,
  codeWordWrap: true,
  glassOpacity: 40,
  wallpaper: { path: "", name: "", hasImage: false, effectsEnabled: false },
  visualPlugins: [],
  startupAnimation: true,
  streamAnimation: true,
  autoScroll: true,
  smoothScroll: true,
  scrollbarWidth: 10,
  usage: true,
  thinking: true,
  expand: false,

  // 3. 快捷键
  shortcuts: DEFAULT_SHORTCUTS.map(x => ({ ...x, keys: [...x.keys] })),

  // 4. 规则与记忆
  customInstructions: "",
  autoMemory: true,
  memoryNotes: [],

  // 5. 模型与服务
  defaultReasoningLevel: "",
  autoCompact: true,
  providers: [
    {
      name: "阿里云百炼",
      providerKey: "dashscope",
      protocol: "openai-compat",
      enabled: true,
      url: "https://dashscope.aliyuncs.com/compatible-mode/v1",
      apiKey: "sk-demo-••••••••4f9a",
      models: ["deepseek-v4.1-flash-1017"],
      customModels: [],
      status: "ok",
      latency: 143,
    },
  ],
  comfyui: {
    imageEnabled: true,
    videoEnabled: true,
    url: "127.0.0.1:8188",
    rawUrl: "http://127.0.0.1:8188",
    imageUrl: "http://127.0.0.1:8188",
    videoUrl: "http://127.0.0.1:8188",
    imageMode: "preset",
    imagePreset: "best",
    imageWorkflowSummary: "MOSS 内置预设 · 推荐 · 1024 × 1024 · 20 步",
    hasImageWorkflow: false,
    videoMode: "preset",
    videoPreset: "best",
    workflow: "MiniMax-H3 内置预设 · 推荐 · 5 秒 · 无音频",
    hasVideoWorkflow: false,
    imagePresets: [
      ["draft", "草稿 · 768 × 768 · 10 步"],
      ["fast", "快速 · 1024 × 1024 · 15 步"],
      ["best", "推荐 · 1024 × 1024 · 20 步"],
      ["ultra", "精细 · 1024 × 1024 · 30 步"],
      ["wide", "横图 · 1536 × 1024 · 20 步"],
      ["portrait", "竖图 · 1024 × 1536 · 20 步"],
    ],
    videoPresets: [
      ["draft", "草稿 · 2 秒 · 含音频"],
      ["fast", "快速 · 5 秒 · 无音频"],
      ["best", "推荐 · 5 秒 · 无音频"],
      ["cinema", "精细 · 5 秒 · 含音频"],
    ],
    imageLatency: null,
    videoLatency: null,
  },

  // 6. 工具
  enabledTools: ["read", "write", "edit", "run", "find", "search", "web_search", "web_fetch", "get_weather", "browser", "browser_snapshot", "generate_image", "generate_video", "schedule", "schedule_list"],
  toolsCatalog: {
    capabilities: [
      { key: "web", title: "联网搜索", desc: "搜索网页与查询天气", tools: ["web_search", "web_fetch", "get_weather"] },
      { key: "browser", title: "浏览器操作", desc: "打开网页与交互操作", tools: ["browser", "browser_snapshot"] },
      { key: "image", title: "图片生成", desc: "使用图片模型或 ComfyUI 生成图片", tools: ["generate_image"] },
      { key: "video", title: "视频生成", desc: "使用 ComfyUI 工作流生成视频", tools: ["generate_video"] },
      { key: "schedule", title: "定时任务", desc: "创建和管理定时任务", tools: ["schedule", "schedule_list"] },
    ],
    groups: [
      {
        title: "文件与文档",
        items: [
          { id: "read", title: "读取文件", desc: "读取文本与 PDF/Word/Excel" },
          { id: "write", title: "创建与写入文件", desc: "创建与写入文件" },
          { id: "edit", title: "修改文件内容", desc: "修改部分文件内容" },
          { id: "find", title: "查找文件", desc: "查找文件" },
          { id: "search", title: "搜索文件内容", desc: "搜索文件内容" },
        ],
      },
    ],
    defaults: ["read", "write", "edit", "run", "find", "search", "web_search", "web_fetch", "get_weather", "browser", "browser_snapshot", "generate_image", "generate_video", "schedule", "schedule_list"],
  },

  // 5. MCP 服务
  mcp: [
    { origin:"bundled", name:"fetch", enabled:true, trusted:true,
      fp:"c94defa87b10306fb8c42fb28884ba079576998388724b5bf9e64d36f5e609ca",
      type:"stdio", cmd:".venv/Scripts/python.exe -m mcp_server_fetch",
      brief:"python.exe -m mcp_server_fetch", kv:"", toolCount: 3,
      tools: [
        { name: "fetch_url", desc: "抓取网页并提取正文 Markdown", enabled: true },
        { name: "fetch_json", desc: "请求 REST/JSON 接口并解析字段", enabled: true },
        { name: "fetch_headers", desc: "检查目标 URL 响应头与状态码", enabled: true },
      ] },
    { origin:"user", name:"context7", enabled:true, trusted:true,
      fp:"310db8c821749bab0da442eba41fdc336dcc9cc55d7d8c71cd8786e80ce8c684",
      type:"stdio", cmd:"npx -y @upstash/context7-mcp@4.7.3",
      brief:"npx -y @upstash/context7-mcp@4.7.3", kv:"", toolCount: 2,
      tools: [
        { name: "resolve-library-id", desc: "解析框架或库名称对应的文档 ID", enabled: true },
        { name: "get-library-docs", desc: "检索最新官方文档与代码示例", enabled: true },
      ] },
    { origin:"user", name:"ddg", enabled:false, trusted:true,
      fp:"b3aa9992941dbf4b206307201a9fd94e6e700f14a5b4fbc7c56a15863cb9e1ad",
      type:"stdio",
      cmd:"C:\\Users\\admin\\Desktop\\CodePulse\\.venv\\Scripts\\uvx.exe --with duckduckgo-mcp-server[browser] duckduckgo-mcp-server --search-backend curl --fetch-backend auto",
      brief:"uvx.exe --with duckduckgo-mcp-server[browser] duckduckgo-mcp-server", kv:"", toolCount: 2,
      tools: [
        { name: "search", desc: "执行 DuckDuckGo 网页关键词检索", enabled: true },
        { name: "fetch_content", desc: "抓取搜索结果正文摘要", enabled: true },
      ] },
    { origin:"user", name:"figma", enabled:true, trusted:true,
      fp:"9cba35963a25b7fa908bce15264a8a4ba33547a208e5f38fba8d31846b8e4c99",
      type:"stdio", cmd:"C:\\Users\\admin\\AppData\\Roaming\\npm\\figma-developer-mcp.cmd --stdio",
      brief:"figma-developer-mcp.cmd --stdio", kv:"", toolCount: 4,
      tools: [
        { name: "get_figma_data", desc: "读取设计稿节点树、布局与样式 token", enabled: true },
        { name: "download_figma_images", desc: "导出 SVG/PNG 切图资源到本地目录", enabled: true },
        { name: "get_design_tokens", desc: "提取颜色、字体与间距变量表", enabled: true },
        { name: "post_comment", desc: "向指定画板坐标添加评审批注", enabled: false },
      ] },
    { origin:"user", name:"github", enabled:false, trusted:true,
      fp:"0516c7c3b56f07fc20c2300bada03397c519094f0f9a695160be69692c7719fd",
      type:"http", cmd:"https://api.githubcopilot.com/mcp/",
      brief:"api.githubcopilot.com/mcp/", kv:"", toolCount: 3,
      tools: [
        { name: "search_repositories", desc: "搜索 GitHub 仓库与代码片段", enabled: true },
        { name: "get_pull_request", desc: "读取 PR 变更差异与评审状态", enabled: true },
        { name: "create_issue", desc: "在目标仓库创建新 Issue", enabled: false },
      ] },
    { origin:"user", name:"notion", enabled:true, trusted:true,
      fp:"7537d01d47a9f71ef665a4e2eb41f13363e4384986dfbc9af1a24dbb5611ec5b",
      type:"stdio", cmd:"npx -y @notionhq/notion-mcp-server",
      brief:"npx -y @notionhq/notion-mcp-server", kv:"", toolCount: 2,
      tools: [
        { name: "API-post-search", desc: "检索 Notion 工作区页面与数据库", enabled: true },
        { name: "API-retrieve-a-page", desc: "读取页面属性与块级内容", enabled: true },
      ] },
    { origin:"user", name:"rea", enabled:true, trusted:true,
      fp:"e04d0738bd714fef5b660f3cada9b2a8c3fa9d115c20d966fa303c29a6ed45f7",
      type:"stdio", cmd:"cmd.exe /d /c npx -y rea-agents@6.5.0 mcp",
      brief:"npx -y rea-agents@6.5.0 mcp", kv:"", toolCount: 2,
      tools: [
        { name: "run_agent_task", desc: "派发子智能体执行专项分析任务", enabled: true },
        { name: "query_memory_graph", desc: "检索跨会话知识图谱节点", enabled: true },
      ] },
    { origin:"user", name:"tavily", enabled:true, trusted:true,
      fp:"ad7e8b443430e831c3c56fa431d9ff6243e3501269deb81cbd5fe261c6f2084d",
      type:"http", cmd:"https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-demo-REPLACE_WITH_YOUR_KEY_3QtjZO",
      brief:"mcp.tavily.com/mcp/ · 已含密钥", kv:"", toolCount: 2,
      tools: [
        { name: "tavily-search", desc: "面向 LLM 优化的实时深度搜索", enabled: true },
        { name: "tavily-extract", desc: "批量提取指定网页干净正文", enabled: true },
      ] },
  ],
  mcpStatusFilter: "all",
  mcpOriginFilter: "all",
  providerOriginFilter: "all",
  quotaEnabled: false,
  providerQuotas: {},

  // 8. 权限与安全
  perm: "default",
  confirmFull: true,
  sandbox: true,
  trustDirs: ["D:/workspace/shared-libs"],
  policyRules: DEFAULT_POLICY_RULES.map(r => ({ ...r, rule: `${r.tool}(${r.pattern})` })),
  projectPolicy: {
    path: ".codepulse/permissions.yaml",
    rulesFile: "~/.codepulse/permissions.yaml",
    summary: "# 当前工作区未配置项目级权限规则",
    hasPending: false,
    count: 0,
  },
  configTrusted: false,

  // 9. 终端与网络
  shell: "auto",
  terminalScrollback: 2000,
  proxy: "",
  noProxy: "localhost, 127.0.0.1, *.ts.net",
  configPath: "~/.codepulse/config.yaml",
  account: {
    signedIn: false,
    account: null,
    displayName: "未登录",
    loggingIn: false,
    loginState: "idle",
    statusText: "",
    lastError: "",
    serverUrl: "http://127.0.0.1:8765",
    isLocalServer: true,
    encryption: "DPAPI + AES-256-GCM",
  },
};

const IS_EMBEDDED = document.documentElement.dataset.embedded === "1" || !!(window.qt && window.qt.webChannelTransport);

function normalizeShortcuts(list) {
  if (!Array.isArray(list) || !list.length) {
    return DEFAULT_SHORTCUTS.map(x => ({ ...x, keys: [...x.keys] }));
  }
  return DEFAULT_SHORTCUTS.map(def => {
    const match = list.find(x => x && x.id === def.id);
    return { ...def, keys: Array.isArray(match?.keys) && match.keys.length ? [...match.keys] : [...def.keys] };
  });
}

function ensureMcpTools(m) {
  if (Array.isArray(m.tools)) return m.tools;
  m.tools = [];
  return m.tools;
}

function loadInitialState() {
  const base = JSON.parse(JSON.stringify(DEFAULT_STATE));
  if (window.__CP_INITIAL_STATE__ && typeof window.__CP_INITIAL_STATE__ === "object") {
    const init = window.__CP_INITIAL_STATE__;
    Object.assign(base, init);
    delete base.defaultModel;
    delete base.pendingTheme;
    base.comfyui = { ...DEFAULT_STATE.comfyui, ...(init.comfyui || {}) };
    base.wallpaper = { ...DEFAULT_STATE.wallpaper, ...(init.wallpaper || {}) };
    base.projectPolicy = { ...DEFAULT_STATE.projectPolicy, ...(init.projectPolicy || {}) };
    base.shortcuts = normalizeShortcuts(init.shortcuts);
    if (Array.isArray(init.providers)) base.providers = init.providers.map(p => ({ enabled: true, ...p }));
    base.quotaEnabled = init.quotaEnabled === true;
    base.providerQuotas = init.providerQuotas && typeof init.providerQuotas === "object" ? { ...init.providerQuotas } : {};
    if (Array.isArray(init.mcp)) base.mcp = init.mcp.map(m => ({ ...m, tools: Array.isArray(m.tools) ? m.tools : [] }));
    if (Array.isArray(init.trustDirs)) base.trustDirs = [...init.trustDirs];
    base.policyRules = Array.isArray(init.policyRules) ? init.policyRules.map(r => ({ ...r })) : [];
    if (Array.isArray(init.enabledTools)) base.enabledTools = [...init.enabledTools];
    if (Array.isArray(init.memoryNotes)) base.memoryNotes = init.memoryNotes.map(n => ({ ...n }));
    if (Array.isArray(init.visualPlugins)) base.visualPlugins = init.visualPlugins.map(v => ({ ...v }));
    return base;
  }
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return base;
    const saved = JSON.parse(raw);
    if (!saved || typeof saved !== "object") return base;
    Object.assign(base, saved);
    delete base.defaultModel;
    base.comfyui = { ...DEFAULT_STATE.comfyui, ...(saved.comfyui || {}) };
    base.wallpaper = { ...DEFAULT_STATE.wallpaper, ...(saved.wallpaper || {}) };
    base.projectPolicy = { ...DEFAULT_STATE.projectPolicy, ...(saved.projectPolicy || {}) };
    if (Array.isArray(saved.shortcuts)) {
      base.shortcuts = normalizeShortcuts(saved.shortcuts);
    }
    if (Array.isArray(base.providers)) {
      base.providers.forEach(p => { if (p.enabled === undefined) p.enabled = true; });
    }
    if (Array.isArray(base.mcp)) {
      base.mcp.forEach(m => { delete m.testing; ensureMcpTools(m); });
    }
    if (!Array.isArray(base.policyRules)) {
      base.policyRules = DEFAULT_POLICY_RULES.map(r => ({ ...r, rule: `${r.tool}(${r.pattern})` }));
    }
  } catch (_) {}
  return base;
}

const S = loadInitialState();

const CATEGORIES = [
  { id: "general",     nav: "通用",       title: "通用",       desc: "配置能力模式、对话行为与运行偏好" },
  { id: "appearance",  nav: "外观",       title: "外观",       desc: "调整主题、字体排版、壁纸质感与动效" },
  { id: "shortcuts",   nav: "快捷键",     title: "快捷键",     desc: "点击键帽即可重新录制并实时生效" },
  { id: "memory",      nav: "规则与记忆", title: "规则与记忆", desc: "管理全局自定义指令与长期记忆笔记" },
  { id: "models",      nav: "模型与服务", title: "模型与服务", desc: "配置模型提供商、推理上下文与生成引擎" },
  { id: "tools",       nav: "工具",       title: "工具",       desc: "管理扩展能力分组与全部内置工具开关" },
  { id: "mcp",         nav: "MCP 服务",   title: "MCP 服务",   desc: "配置与管理 MCP 工具服务及单工具开关" },
  { id: "permissions", nav: "权限与安全", title: "权限与安全", desc: "控制执行授权、放行规则与项目信任" },
  { id: "system",      nav: "终端与网络", title: "终端与网络", desc: "配置终端、网络代理与快照备份恢复" },
  { id: "account",     nav: "账号与资料", title: "账号与资料", desc: "管理浏览器 SSO 登录态、头像、昵称与认证服务" },
];
const NAV_GROUPS = { 0: "基础", 3: "智能体", 7: "安全与系统", 9: "账号" };

const FONT_CHOICES = (Array.isArray(window.__CP_INITIAL_STATE__?.fontChoices) && window.__CP_INITIAL_STATE__.fontChoices.length)
  ? [...window.__CP_INITIAL_STATE__.fontChoices]
  : ["Noto Sans SC", "Microsoft YaHei UI", "PingFang SC", "Segoe UI"];
if (S.font && !FONT_CHOICES.includes(S.font)) FONT_CHOICES.push(S.font);
const SHELL_CHOICES = [["自动检测", "auto"], ["Git Bash", "git_bash"], ["PowerShell", "powershell"], ["命令提示符 (CMD)", "cmd"]];
const CAPABILITY_MODE_CHOICES = [["快速", "fast"], ["均衡（默认）", "balanced"], ["极致", "thorough"]];
const REASONING_LEVEL_CHOICES = [["跟随模型默认", ""], ["低", "low"], ["高", "high"], ["极致", "max"]];
const SCROLLBACK_CHOICES = [["1000 行", "1000"], ["2000 行（默认）", "2000"], ["5000 行", "5000"], ["10000 行", "10000"]];

const ICO = {
  general: '<svg width="15" height="15" viewBox="0 0 16 16" fill="none"><path d="M2.5 4.5H13.5M2.5 8H13.5M2.5 11.5H13.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/><circle cx="5.5" cy="4.5" r="1.4" fill="var(--sidebar-bg)" stroke="currentColor" stroke-width="1.5"/><circle cx="10.5" cy="8" r="1.4" fill="var(--sidebar-bg)" stroke="currentColor" stroke-width="1.5"/><circle cx="6.5" cy="11.5" r="1.4" fill="var(--sidebar-bg)" stroke="currentColor" stroke-width="1.5"/></svg>',
  appearance: '<svg width="15" height="15" viewBox="0 0 16 16" fill="none"><circle cx="8" cy="8" r="5.5" stroke="currentColor" stroke-width="1.5"/><path d="M8 2.5V13.5" stroke="currentColor" stroke-width="1.5"/><path d="M8 5.2H11.8M8 8H13M8 10.8H11.8" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>',
  shortcuts: '<svg width="15" height="15" viewBox="0 0 16 16" fill="none"><rect x="2" y="3.5" width="12" height="9" rx="1.8" stroke="currentColor" stroke-width="1.5"/><path d="M4.5 6.5H5.5M7.5 6.5H8.5M10.5 6.5H11.5M5 9.8H11" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
  memory: '<svg width="15" height="15" viewBox="0 0 16 16" fill="none"><path d="M3.2 3.2C3.2 2.65 3.65 2.2 4.2 2.2H10.2L12.8 4.8V12.8C12.8 13.35 12.35 13.8 11.8 13.8H4.2C3.65 13.8 3.2 13.35 3.2 12.8V3.2Z" stroke="currentColor" stroke-width="1.45" stroke-linejoin="round"/><path d="M5.4 7.2H10.6M5.4 9.8H9.2" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>',
  models: '<svg width="15" height="15" viewBox="0 0 16 16" fill="none"><path d="M8 2L13.2 5V11L8 14L2.8 11V5L8 2Z" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M8 8L13.2 5M8 8V14M8 8L2.8 5" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/></svg>',
  tools: '<svg width="15" height="15" viewBox="0 0 16 16" fill="none"><path d="M10.2 3.2A3 3 0 0 0 6.7 7.1L3.1 10.7A1.2 1.2 0 1 0 4.8 12.4L8.4 8.8A3 3 0 0 0 12.3 5.3L10.7 6.9L9.1 5.3L10.7 3.7Z" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/></svg>',
  mcp: '<svg width="15" height="15" viewBox="0 0 16 16" fill="none"><rect x="2.2" y="2.8" width="11.6" height="4.2" rx="1.2" stroke="currentColor" stroke-width="1.5"/><rect x="2.2" y="9" width="11.6" height="4.2" rx="1.2" stroke="currentColor" stroke-width="1.5"/><circle cx="4.8" cy="4.9" r="0.8" fill="currentColor"/><circle cx="4.8" cy="11.1" r="0.8" fill="currentColor"/></svg>',
  permissions: '<svg width="15" height="15" viewBox="0 0 16 16" fill="none"><path d="M8 2L13 4.2V7.8C13 11 10.8 13.3 8 14.2C5.2 13.3 3 11 3 7.8V4.2L8 2Z" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/></svg>',
  system: '<svg width="15" height="15" viewBox="0 0 16 16" fill="none"><rect x="2" y="3" width="12" height="10" rx="1.8" stroke="currentColor" stroke-width="1.5"/><path d="M4.8 6.5L7.2 8.2L4.8 9.9M8.5 9.9H11.2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  account: '<svg width="15" height="15" viewBox="0 0 16 16" fill="none"><circle cx="8" cy="5.5" r="2.7" stroke="currentColor" stroke-width="1.5"/><path d="M2.8 13.4C3.4 10.9 5.4 9.5 8 9.5C10.6 9.5 12.6 10.9 13.2 13.4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
  chevD: '<svg width="10" height="10" viewBox="0 0 10 10" fill="none"><path d="M2 3.5L5 6.5L8 3.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  extFolder: '<svg width="13" height="13" viewBox="0 0 16 16" fill="none"><path d="M2.2 4.5C2.2 3.84 2.74 3.3 3.4 3.3H6.3L7.5 4.6H12.6C13.26 4.6 13.8 5.14 13.8 5.8V11.5C13.8 12.16 13.26 12.7 12.6 12.7H3.4C2.74 12.7 2.2 12.16 2.2 11.5V4.5Z" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/><path d="M8.5 8.5L11.5 6.2M11.5 6.2H9.3M11.5 6.2V8.2" stroke="currentColor" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round"/></svg>',
};

const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");

/* ── 运行态变量 ────────────────────────────────────────────────────────── */
let currentCat = 0;
let searchMatches = new Map();
let activeDrawerIdx = null;
let toolsAdvancedExpanded = false;
let recordingShortcutId = null;
let toastTimer = null;
let mcpBatchState = null; // { abort: boolean }
const mcpToggleSeq = new Map();
const mcpToggleInFlight = new Set();
const mcpToggleFilterTimers = new Map();
let isComposingSearch = false;
const comboRegistry = new Map();

/* ── CodePulse 桌面端 Qt WebChannel 桥接层 ─────────────────────────────── */
let cpBridge = null;
const cpQueue = [];
const pendingProviderProbes = new Map();
const pendingModelFetches = new Map();
const pendingMcpProbes = new Map();
const pendingComfyProbes = new Map();
const quotaLoadingIds = new Set();
const quotaLatestSeqByPid = new Map();
const quotaLatestLoginTsByPid = new Map();
const quotaLatestRefreshAtByPid = new Map();
const quotaAutoRefreshByPid = new Map();
let quotaReqSeq = 0;
let quotaActiveFilter = "all";
let probeReqSeq = 0;

function bridgeCall(method, ...args) {
  if (!IS_EMBEDDED) return false;
  const invoke = () => {
    try {
      if (cpBridge && typeof cpBridge[method] === "function") {
        cpBridge[method](...args);
      }
    } catch (_) {}
  };
  if (cpBridge) invoke();
  else cpQueue.push(invoke);
  return true;
}

function bridgeInvokeJson(method, args, cb) {
  bridgeCall(method, ...args, raw => {
    let parsed = null;
    try { parsed = typeof raw === "string" ? JSON.parse(raw) : raw; } catch (_) {}
    if (typeof cb === "function") cb(parsed);
  });
}

let lastResolvedTheme = (window.__CP_INITIAL_STATE__ && window.__CP_INITIAL_STATE__.resolvedTheme) || null;
let themeSwitchInFlight = false;
let inFlightThemeTarget = null;
let pendingThemeTarget = (window.__CP_INITIAL_STATE__ && window.__CP_INITIAL_STATE__.pendingTheme) || null;
let queuedThemeClick = null;

function currentPrefsPayload() {
  return {
    capabilityMode: S.capabilityMode,
    queue: S.queue,
    sendKey: S.sendKey,
    notify: S.notify,
    nosleep: S.nosleep,
    replyReview: S.replyReview,
    autoCheckpoints: S.autoCheckpoints,
    theme: S.theme,
    font: S.font,
    fontSize: S.fontSize,
    uiFontSize: S.uiFontSize,
    codeSize: S.codeSize,
    codeWordWrap: S.codeWordWrap,
    glassOpacity: S.glassOpacity,
    wallpaperEffects: Boolean(S.wallpaper && S.wallpaper.effectsEnabled),
    startupAnimation: S.startupAnimation,
    streamAnimation: S.streamAnimation,
    autoScroll: S.autoScroll,
    smoothScroll: S.smoothScroll,
    scrollbarWidth: S.scrollbarWidth,
    usage: S.usage,
    thinking: S.thinking,
    expand: S.expand,
    customInstructions: S.customInstructions,
    autoMemory: S.autoMemory,
    defaultReasoningLevel: S.defaultReasoningLevel,
    autoCompact: S.autoCompact,
    enabledTools: Array.isArray(S.enabledTools) ? S.enabledTools : [],
    perm: S.perm,
    confirmFull: S.confirmFull,
    sandbox: S.sandbox,
    shell: S.shell,
    terminalScrollback: Number(S.terminalScrollback) || 2000,
    proxy: S.proxy,
    noProxy: S.noProxy,
  };
}

function syncPrefsToHost(rollbackFn) {
  if (!IS_EMBEDDED) return;
  if (cpBridge && typeof cpBridge.savePreferencesWithAck === "function") {
    bridgeInvokeJson("savePreferencesWithAck", [JSON.stringify(currentPrefsPayload())], res => {
      if (res && res.ok === false) {
        if (typeof rollbackFn === "function") rollbackFn();
        showToast(res.error || "保存偏好设置失败，已还原状态", "fail");
      }
    });
    return;
  }
  bridgeCall("savePreferences", JSON.stringify(currentPrefsPayload()));
}

function syncShortcutsToHost() {
  if (!IS_EMBEDDED) return;
  bridgeCall("saveShortcuts", JSON.stringify(S.shortcuts));
}

/* 清掉上一轮残留的瞬态界面：搜索、弹层、抽屉、快捷键录制、探测回执、
   MCP 过滤、主题过渡。复用隐藏窗重开前后（reopenReset/reopenSync）都走这里，
   保证上屏时是干净的默认视图，不再闪现旧内容。 */
function resetTransientUI() {
  recordingShortcutId = null;
  closeModal();
  closePickerModal();
  closePePopups();
  closeComboPopup();
  closeMcpDrawer();
  toolsAdvancedExpanded = false;
  S.mcpStatusFilter = "all";
  S.mcpOriginFilter = "all";
  S.providerOriginFilter = "all";
  pendingProviderProbes.clear();
  pendingModelFetches.clear();
  pendingMcpProbes.clear();
  pendingComfyProbes.clear();
  quotaLoadingIds.clear();
  quotaLatestSeqByPid.clear();
  quotaLatestLoginTsByPid.clear();
  quotaLatestRefreshAtByPid.clear();
  quotaAutoRefreshByPid.clear();
  quotaActiveFilter = "all";
  mcpBatchState = null;
  searchInput.value = "";
  searchInput.blur();
  if (
    document.activeElement &&
    document.activeElement !== document.body &&
    typeof document.activeElement.blur === "function"
  ) {
    document.activeElement.blur();
  }
  clearHighlights();
  searchMatches.clear();
  $("#searchClear").classList.remove("show");
  searchWrap.classList.remove("has-val");
  const toastEl = $("#toast");
  if (toastEl) toastEl.classList.remove("show");
  if (activeThemeTransition) {
    try { activeThemeTransition.skipTransition(); } catch (_) {}
    activeThemeTransition = null;
  }
  themeSwitchInFlight = false;
  inFlightThemeTarget = null;
  pendingThemeTarget = null;
  queuedThemeClick = null;
  document.documentElement.classList.remove("cp-theme-transitioning");
}

function initQtBridge() {
  if (!IS_EMBEDDED || typeof QWebChannel === "undefined" || !window.qt?.webChannelTransport) return;
  new QWebChannel(window.qt.webChannelTransport, channel => {
    cpBridge = channel.objects.settingsBridge;
    if (!cpBridge) return;
    if (cpBridge.externalStateSync?.connect) {
      cpBridge.externalStateSync.connect(raw => {
        try {
          const patch = JSON.parse(raw);
          if (!patch || typeof patch !== "object") return;
          if (typeof patch.dependencyChecked === "string") {
            if (S.toolsCatalog?.dependencies) S.toolsCatalog.dependencies.checked = patch.dependencyChecked;
            const stamp = document.getElementById("dependencyChecked");
            if (stamp) stamp.textContent = patch.dependencyChecked;
            delete patch.dependencyChecked;
            if (!Object.keys(patch).length) return;
          }
          const prevTheme = S.theme;
          const prevResolved = document.documentElement.dataset.theme;
          const prevFont = S.font;
          const prevQuotaEnabled = !!S.quotaEnabled;
          const hadPendingTheme = pendingThemeTarget;
          const themeOrigin = patch.themeOrigin || null;
          const themeRevealSync = Boolean(patch.themeRevealSync);
          const resolvedTheme = patch.resolvedTheme || null;
          if (Object.prototype.hasOwnProperty.call(patch, "pendingTheme")) {
            pendingThemeTarget = patch.pendingTheme || null;
          }
          delete patch.themeOrigin;
          delete patch.themeRevealSync;
          delete patch.resolvedTheme;
          delete patch.pendingTheme;
          if (Array.isArray(patch.fontChoices) && patch.fontChoices.length) {
            FONT_CHOICES.length = 0;
            patch.fontChoices.forEach(f => FONT_CHOICES.push(f));
          }
          const openMcpKey = activeDrawerIdx !== null ? mcpServerKey(S.mcp[activeDrawerIdx]) : null;
          const providerPatch = Object.keys(patch).every(k =>
            ["providers", "providerQuotas", "quotaEnabled", "comfyui", "mcp"].includes(k))
            && !themeRevealSync && !resolvedTheme;
          // The file watcher echoes our own toggle. Keep the existing objects
          // and their event handlers when the server definitions haven't changed.
          const sameServers = providerPatch && Array.isArray(patch.mcp)
            && patch.mcp.length === S.mcp.length && patch.mcp.every((item, i) =>
              mcpServerKey(item) === mcpServerKey(S.mcp[i]) &&
              Object.keys(item).every(k => ["enabled", "probe", "testing"].includes(k)
                || JSON.stringify(item[k]) === JSON.stringify(S.mcp[i][k])));
          const updatedServers = [];
          if (sameServers) {
            patch.mcp.forEach((item, i) => {
              if (mcpToggleInFlight.has(mcpServerKey(item))) return;
              if (item.enabled === S.mcp[i].enabled && !item.probe) return;
              if (item.enabled !== S.mcp[i].enabled) S.mcp[i].probe = null;
              S.mcp[i].enabled = item.enabled;
              if (item.probe) S.mcp[i].probe = item.probe;
              updatedServers.push(i);
            });
            delete patch.mcp;
          }
          const nextTheme = patch.theme !== undefined ? patch.theme : prevTheme;
          const nextResolved = resolveThemeValue(nextTheme, resolvedTheme);
          Object.assign(S, patch);
          delete S.defaultModel;
          if (patch.comfyui) S.comfyui = { ...S.comfyui, ...patch.comfyui };
          if (patch.wallpaper) S.wallpaper = { ...S.wallpaper, ...patch.wallpaper };
          if (patch.projectPolicy) S.projectPolicy = { ...S.projectPolicy, ...patch.projectPolicy };
          if (patch.shortcuts) S.shortcuts = normalizeShortcuts(patch.shortcuts);
          if (S.font && !FONT_CHOICES.includes(S.font)) FONT_CHOICES.push(S.font);
          const finishSync = () => {
            if (S.font !== prevFont) applyFont();
            applyTypographyVars();
            if (providerPatch) {
              if (patch.providers || patch.comfyui) renderCategory("models");
              renderCategory("account");
              if (updatedServers.length) {
                updatedServers.forEach(i => syncMcpCardUi(i));
                if (updatedServers.includes(activeDrawerIdx)) syncMcpDrawerToggleUi(activeDrawerIdx);
                syncMcpFilterVisibility();
              } else if (patch.mcp) renderCategory("mcp");
            } else render();
            if (openMcpKey && (!providerPatch || patch.mcp)) {
              const nextIdx = S.mcp.findIndex(x => mcpServerKey(x) === openMcpKey);
              if (nextIdx >= 0) openMcpDrawer(nextIdx, true);
              else closeMcpDrawer();
            }
            if (!prevQuotaEnabled && S.quotaEnabled) {
              quotaAutoRefreshByPid.clear();
              if (CATEGORIES[currentCat]?.id === "account") maybeAutoRefreshQuotas();
            } else if (prevQuotaEnabled && !S.quotaEnabled) {
              quotaLoadingIds.clear();
              quotaLatestSeqByPid.clear();
              quotaLatestLoginTsByPid.clear();
              quotaLatestRefreshAtByPid.clear();
              quotaAutoRefreshByPid.clear();
              if (document.querySelector("#qdBudgetLimit")) closeModal();
            }
          };
          const finishThemeSync = () => {
            finishSync();
            if (hadPendingTheme && nextTheme === hadPendingTheme && !pendingThemeTarget) {
              showToast("外观主题已更新", "ok");
            }
          };
          if (nextTheme !== prevTheme || (resolvedTheme && nextResolved !== prevResolved)) {
            applyThemeWithReveal(nextTheme, themeOrigin, finishThemeSync, {
              syncHost: themeRevealSync,
              resolvedTheme,
            });
          } else {
            if (themeRevealSync && cpBridge && typeof cpBridge.notifyThemeRevealReady === "function") {
              try { cpBridge.notifyThemeRevealReady(); } catch (_) {}
            }
            finishThemeSync();
          }
        } catch (_) {}
      });
    }
    if (cpBridge.reopenReset?.connect) {
      cpBridge.reopenReset.connect(() => {
        try {
          const docEl = document.documentElement;
          docEl.classList.add("cp-suppress-transitions");
          resetTransientUI();
          render();
          showCategory(0);
          applySearchFilter("", true);
          const page = document.querySelector(`.page[data-cat="${CATEGORIES[0].id}"]`);
          if (page) page.scrollTop = 0;
          void docEl.offsetHeight;
          setTimeout(() => docEl.classList.remove("cp-suppress-transitions"), 0);
        } catch (_) {}
      });
    }
    if (cpBridge.reopenSync?.connect) {
      cpBridge.reopenSync.connect(raw => {
        try {
          const payload = JSON.parse(raw);
          const state = payload && payload.state;
          if (!state || typeof state !== "object") return;
          const docEl = document.documentElement;
          docEl.classList.add("cp-suppress-transitions");
          /* 复用隐藏的设置窗再次打开：先清掉上一轮残留的瞬态界面，再整页套用最新状态。 */
          resetTransientUI();
          const prevFont = S.font;
          if (Array.isArray(state.fontChoices) && state.fontChoices.length) {
            FONT_CHOICES.length = 0;
            state.fontChoices.forEach(f => FONT_CHOICES.push(f));
          }
          Object.assign(S, state);
          delete S.defaultModel;
          S.quotaEnabled = state.quotaEnabled === true;
          quotaLoadingIds.clear();
          quotaLatestSeqByPid.clear();
          quotaLatestLoginTsByPid.clear();
          quotaLatestRefreshAtByPid.clear();
          quotaAutoRefreshByPid.clear();
          S.comfyui = { ...DEFAULT_STATE.comfyui, ...(state.comfyui || {}) };
          S.wallpaper = { ...DEFAULT_STATE.wallpaper, ...(state.wallpaper || {}) };
          S.projectPolicy = { ...DEFAULT_STATE.projectPolicy, ...(state.projectPolicy || {}) };
          if (Array.isArray(state.providers)) S.providers = state.providers.map(p => ({ enabled: true, ...p }));
          if (Array.isArray(state.mcp)) S.mcp = state.mcp.map(m => ({ ...m, tools: Array.isArray(m.tools) ? m.tools : [] }));
          if (Array.isArray(state.trustDirs)) S.trustDirs = [...state.trustDirs];
          S.policyRules = Array.isArray(state.policyRules) ? state.policyRules.map(r => ({ ...r })) : [];
          if (Array.isArray(state.enabledTools)) S.enabledTools = [...state.enabledTools];
          if (Array.isArray(state.memoryNotes)) S.memoryNotes = state.memoryNotes.map(n => ({ ...n }));
          if (Array.isArray(state.visualPlugins)) S.visualPlugins = state.visualPlugins.map(v => ({ ...v }));
          if (Array.isArray(state.shortcuts)) S.shortcuts = normalizeShortcuts(state.shortcuts);
          if (S.font && !FONT_CHOICES.includes(S.font)) FONT_CHOICES.push(S.font);
          lastResolvedTheme = null;
          pendingThemeTarget = state.pendingTheme || null;
          applyTheme(state.resolvedTheme);
          delete S.resolvedTheme;
          delete S.pendingTheme;
          if (S.font !== prevFont) applyFont();
          applyTypographyVars();
          render();
          const catId = String(payload.category || "general");
          const idx = CATEGORIES.findIndex(c => c.id === catId);
          const targetIdx = idx >= 0 ? idx : 0;
          showCategory(targetIdx);
          applySearchFilter("", true);
          const page = document.querySelector(`.page[data-cat="${CATEGORIES[targetIdx].id}"]`);
          if (page) page.scrollTop = 0;
          void docEl.offsetHeight;
          /* 回执宿主：等浏览器提交一帧（隐藏页节流时 40ms 兜底）再放行上屏，并恢复过渡。 */
          let settled = false;
          const finishReopen = () => {
            if (settled) return;
            settled = true;
            docEl.classList.remove("cp-suppress-transitions");
            if (cpBridge && typeof cpBridge.notifyReopenSettled === "function") {
              try { cpBridge.notifyReopenSettled(payload.seq); } catch (_) {}
            }
          };
          const fallbackTimer = setTimeout(finishReopen, 40);
          requestAnimationFrame(() => {
            clearTimeout(fallbackTimer);
            finishReopen();
          });
        } catch (_) {}
      });
    }
    if (cpBridge.categoryRequested?.connect) {
      cpBridge.categoryRequested.connect(cat => {
        if (typeof cat === "number" && cat >= 0 && cat < CATEGORIES.length) {
          showCategory(cat);
          return;
        }
        const idx = CATEGORIES.findIndex(c => c.id === String(cat));
        if (idx >= 0) showCategory(idx);
      });
    }
    if (cpBridge.providerProbeDone?.connect) {
      cpBridge.providerProbeDone.connect((reqId, ok, ms, msg) => {
        const handler = pendingProviderProbes.get(reqId);
        if (handler) {
          pendingProviderProbes.delete(reqId);
          handler(ok, ms, msg);
        }
      });
    }
    if (cpBridge.providerModelsFetched?.connect) {
      cpBridge.providerModelsFetched.connect((reqId, ok, modelsJson, errMsg) => {
        const handler = pendingModelFetches.get(reqId);
        if (handler) {
          pendingModelFetches.delete(reqId);
          let list = [];
          try { list = JSON.parse(modelsJson || "[]"); } catch (_) {}
          handler(!!ok, list, errMsg || "");
        }
      });
    }
    if (cpBridge.mcpToolsRefreshed?.connect) {
      cpBridge.mcpToolsRefreshed.connect((name, toolsJson) => {
        const idx = S.mcp.findIndex(x => x.name === name);
        if (idx === -1) return;
        try {
          const tools = JSON.parse(toolsJson || "[]");
          if (Array.isArray(tools)) {
            S.mcp[idx].tools = tools;
            S.mcp[idx].toolCount = tools.length;
            S.mcp[idx].enabledToolCount = tools.filter(t => t.enabled !== false).length;
            if (activeDrawerIdx === idx) openMcpDrawer(idx, true);
          }
        } catch (_) {}
      });
    }
    if (cpBridge.mcpProbeDone?.connect) {
      cpBridge.mcpProbeDone.connect((name, ok, ms, toolCount, msg) => {
        const idx = S.mcp.findIndex(x => x.name === name);
        if (idx !== -1) {
          const m = S.mcp[idx];
          m.testing = false;
          m.probe = { ok: !!ok, ms: Number(ms) || 0, msg: msg || "" };
          if (ok && Number(toolCount) >= 0) m.toolCount = Number(toolCount);
          syncMcpCardUi(idx);
          if (activeDrawerIdx === idx) openMcpDrawer(idx, true);
        }
        const handler = pendingMcpProbes.get(name);
        if (handler) {
          pendingMcpProbes.delete(name);
          handler(ok, ms, toolCount, msg);
        }
      });
    }
    if (cpBridge.comfyuiProbeDone?.connect) {
      cpBridge.comfyuiProbeDone.connect((reqId, ok, ms, _normalizedUrl, errMsg) => {
        const handler = pendingComfyProbes.get(reqId);
        if (handler) {
          pendingComfyProbes.delete(reqId);
          handler(!!ok, ms, errMsg || "");
        }
      });
    }
    if (cpBridge.stateError?.connect) {
      cpBridge.stateError.connect(msg => {
        if (msg) showToast(String(msg), "fail");
      });
    }
    if (cpBridge.stateToast?.connect) {
      cpBridge.stateToast.connect((msg, type) => {
        if (msg) showToast(String(msg), type || "ok");
      });
    }
    if (cpBridge.accountStateChanged?.connect) {
      cpBridge.accountStateChanged.connect(raw => {
        try {
          const next = JSON.parse(raw);
          if (next && typeof next === "object") {
            S.account = next;
            renderCategory("account");
          }
        } catch (_) {}
      });
    }
    if (cpBridge.providerQuotaDone?.connect) {
      cpBridge.providerQuotaDone.connect((reqId, raw) => {
        try {
          if (!S.quotaEnabled) return;
          const res = JSON.parse(raw || "{}");
          if (!res || !res.providerId) return;
          const pid = String(res.providerId);
          const rid = String(reqId || "");
          const exists = (S.providers || []).some((p, i) => quotaProviderId(p, i) === pid);
          if (!exists) {
            quotaLoadingIds.delete(pid);
            quotaLatestSeqByPid.delete(pid);
            quotaLatestLoginTsByPid.delete(pid);
            quotaLatestRefreshAtByPid.delete(pid);
            quotaAutoRefreshByPid.delete(pid);
            return;
          }
          const seqMatch = /^(?:q|qall)_(\d+)$/.exec(rid);
          const loginMatch = /^qlogin_(\d+)$/.exec(rid);
          const latestSeq = quotaLatestSeqByPid.get(pid) || 0;
          if (seqMatch) {
            const seq = Number(seqMatch[1]);
            if (seq !== latestSeq || !quotaLoadingIds.has(pid)) return;
            quotaLatestSeqByPid.set(pid, seq);
            quotaLoadingIds.delete(pid);
          } else if (loginMatch) {
            const loginTs = Number(loginMatch[1]);
            const prevLoginTs = quotaLatestLoginTsByPid.get(pid) || 0;
            const lastRefreshAt = quotaLatestRefreshAtByPid.get(pid) || 0;
            if (loginTs < prevLoginTs || loginTs < lastRefreshAt) return;
            quotaLatestLoginTsByPid.set(pid, loginTs);
            quotaLatestSeqByPid.set(pid, ++quotaReqSeq);
            quotaLoadingIds.delete(pid);
          } else {
            // Backend-pushed refresh supersedes any older in-flight query
            quotaLatestSeqByPid.set(pid, ++quotaReqSeq);
            quotaLoadingIds.delete(pid);
          }
          if (!S.providerQuotas || typeof S.providerQuotas !== "object") S.providerQuotas = {};
          S.providerQuotas[pid] = res;
          syncProviderQuotaRow(pid);
        } catch (_) {}
      });
    }
    if (typeof cpBridge.notifyReady === "function") {
      try { cpBridge.notifyReady(); } catch (_) {}
    }
    while (cpQueue.length) {
      const fn = cpQueue.shift();
      try { fn(); } catch (_) {}
    }
  });
}

function persistState() {
  if (IS_EMBEDDED) return;
  try {
    const snapshot = {
      ...S,
      mcp: S.mcp.map(({ testing, ...rest }) => rest),
    };
    localStorage.setItem(STORAGE_KEY, JSON.stringify(snapshot));
  } catch (_) {}
}

function markSaved(scope = "prefs", rollbackFn = null) {
  persistState();
  if (!IS_EMBEDDED) return;
  if (scope === "prefs") syncPrefsToHost(rollbackFn);
  else if (scope === "shortcuts") syncShortcutsToHost();
}

function showToast(msg, type = "ok") {
  const t = $("#toast");
  $("#toastText").textContent = msg;
  t.classList.remove("warn", "fail");
  if (type === "warn") t.classList.add("warn");
  if (type === "fail" || type === false) t.classList.add("fail");
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), 3200);
}

function copyText(text) {
  if (IS_EMBEDDED) {
    bridgeCall("copyToClipboard", String(text ?? ""));
    return;
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.cssText = "position:fixed;left:-9999px;opacity:0;pointer-events:none";
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand("copy"); } catch (_) {}
  ta.remove();
}

function openLocalPath(pathStr) {
  if (!pathStr) return;
  if (IS_EMBEDDED) {
    bridgeCall("openPath", String(pathStr));
    return;
  }
  showToast(`已在文件管理器中定位：${pathStr}`, "ok");
}

function hasSecretQuery(url) {
  return /[?&][^=]*(key|token|secret|auth)=/i.test(url || "") || /^(?:https?|socks5):\/\/[^/@\s]+:[^/@\s]*@/i.test(url || "");
}
function maskSecretUrl(url) {
  let out = String(url || "").replace(/^((?:https?|socks5):\/\/)([^/@\s]+:[^/@\s]*@)/i, "$1");
  return out.replace(/([?&][^=]*(?:key|token|secret|auth)=)([^&]+)/ig, (_, p, v) => {
    const tail = v.length > 6 ? v.slice(-4) : "";
    return `${p}••••••••${tail}`;
  });
}
function isSecretKvPair(key, val, kind = "stdio") {
  const v = String(val || "").trim();
  if (!v || (v.startsWith("${") && v.endsWith("}"))) return false;
  if (/(?:^|[_-])(?:key|apikey|token|secret|auth|authorization|pass|password|passwd|cookie|credential|signature|bearer)(?:$|[_-])/i.test(key)) return true;
  if (kind === "http" && /^(authorization|proxy-authorization|cookie|set-cookie|x-api-key|api-key)$/i.test(key.trim())) return true;
  return /^(sk-|ak-|pk-|tvly-|ghp_|gho_|ghu_|ghs_|github_pat_|xox|Bearer\s|Basic\s)/i.test(v);
}
function maskSecretValue(val) {
  const clean = String(val || "").trim();
  if (!clean || (clean.startsWith("${") && clean.endsWith("}")) || clean.includes("••••")) return clean;
  if (/^bearer\s+/i.test(clean)) {
    const tok = clean.slice(clean.indexOf(" ") + 1).trim();
    return `Bearer ${maskSecretValue(tok)}`;
  }
  if (clean.length <= 8) return "••••••••";
  const prefix = /^(sk-|ak-|pk-)/.test(clean) ? clean.slice(0, 3) : "";
  return `${prefix}••••••••${clean.slice(-4)}`;
}
function maskSecretKv(kvText, kind = "stdio") {
  return String(kvText || "").split(/\r?\n/).map(raw => {
    const line = raw.trim();
    if (!line || !line.includes("=")) return line;
    const eq = line.indexOf("=");
    const k = line.slice(0, eq).trim();
    const v = line.slice(eq + 1).trim();
    return isSecretKvPair(k, v, kind) ? `${k}=${maskSecretValue(v)}` : `${k}=${v}`;
  }).filter(Boolean).join("\n");
}

const IS_MAC = /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent || "");
function formatKeyLabel(k) {
  if (k === "Meta") return IS_MAC ? "⌘" : "Win";
  if (k === "Alt") return IS_MAC ? "⌥" : "Alt";
  return k;
}
function formatSigDisplay(sig) {
  return String(sig || "").split("+").map(formatKeyLabel).join("+");
}
function getShortcutSig(id) {
  const s = S.shortcuts.find(x => x.id === id);
  return s ? s.keys.join("+") : "";
}
function eventToSig(e) {
  const parts = [];
  if (e.ctrlKey) parts.push("Ctrl");
  if (e.altKey) parts.push("Alt");
  if (e.shiftKey) parts.push("Shift");
  if (e.metaKey) parts.push("Meta");
  let keyName;
  if (e.code && e.code.startsWith("Digit")) keyName = e.code.slice(5);
  else if (e.code && e.code.startsWith("Key")) keyName = e.code.slice(3);
  else if (e.key === " ") keyName = "Space";
  else keyName = e.key.length === 1 ? e.key.toUpperCase() : e.key;
  parts.push(keyName);
  return parts.join("+");
}
function syncShortcutBadges() {
  const rp = $("#reopenKbd");
  if (rp) rp.textContent = formatSigDisplay(getShortcutSig("openPrefs") || "Ctrl+,");
}

/* ── 控件辅助（Map 管理下拉注册表） ────────────────────────────────────── */
function sw(id, on, extra = "") {
  return `<button class="switch${on ? " on" : ""}${extra}" id="${id}" role="switch" aria-checked="${on}"></button>`;
}
function seg(id, opts, val, extraCls = "") {
  return `<div class="seg${extraCls ? " " + extraCls : ""}" id="${id}">${opts.map(([t, v]) => `<button data-v="${esc(v)}" class="${v === val ? "on" : ""}">${esc(t)}</button>`).join("")}</div>`;
}
function combo(id, opts, val, { w = 144, cls = "", scope = "global" } = {}) {
  comboRegistry.set(id, { opts, val, scope });
  const cur = opts.find(o => o[1] === val) || opts[0];
  return `<button class="combo ${cls}" id="${id}" style="${cls.includes("full") ? "" : `width:${w}px`}" aria-haspopup="listbox">
    <span class="combo-label">${esc(cur ? cur[0] : "")}</span>${ICO.chevD}</button>`;
}
function clearCombosByScope(scope) {
  for (const [k, v] of comboRegistry.entries()) {
    if (v.scope === scope) comboRegistry.delete(k);
  }
}
function btn(text, act, cls = "", disabled = false) {
  return `<button class="abtn ${cls}" data-act="${act}" ${disabled ? "disabled" : ""}>${text}</button>`;
}
function row(title, desc, ctl, kw = "") {
  return `<div class="row" data-kw="${esc(title + " " + desc + " " + kw)}">
    <div class="row-copy"><div class="row-title">${title}</div>${desc ? `<div class="row-desc">${desc}</div>` : ""}</div>
    <div class="row-ctl">${ctl}</div>
  </div>`;
}
function shortcutsAreDefault() {
  return S.shortcuts.every((s, i) => s.keys.join("+") === DEFAULT_SHORTCUTS[i].keys.join("+"));
}

/* 局部同步权限分段器选中态（零重绘零抖动） */
function syncPermSegUi() {
  const segEl = document.getElementById("permSeg");
  if (!segEl) return;
  const isBypass = S.perm === "bypassPermissions";
  segEl.querySelectorAll("button").forEach(b => {
    const isThisBypass = b.dataset.v === "bypassPermissions";
    const active = isThisBypass ? isBypass : !isBypass;
    b.classList.toggle("on", active);
    b.classList.toggle("warn-seg", isThisBypass && active);
  });
}

