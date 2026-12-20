# 提供商额度功能审查报告

- **日期**：2026-12-20
- **范围**：设置页「模型提供商 → 查看额度」全链路（查询适配器、Cookie 登录、缓存、前端状态、保存/启停/删除清理）
- **方式**：只读代码审查 + 只读复现脚本，未修改任何业务代码
- **审查文件**：
  - `src/codepulse/provider_quota.py`
  - `src/codepulse/provider_quota_cookie.py`
  - `src/codepulse/desktop/settings/desktop_quota_login.py`
  - `src/codepulse/desktop/settings/desktop_settings_web.py`
  - `src/codepulse/desktop/settings/settings_panel.html`

## 验证基线

| 测试 | 结果 |
| --- | --- |
| `tests/test_provider_quota.py` + `tests/test_provider_quota_cookie.py` | 42 项全部通过 |
| `tests/test_settings_web.py` | 28 项全部通过 |

现有测试全绿，但下列问题均未被覆盖；其中大部分已用独立只读脚本复现（见各条「证据」）。审查期间工作树中额度相关文件存在未提交改动。

## 问题总览

| 编号 | 级别 | 模块 | 问题摘要 |
| --- | --- | --- | --- |
| 1 | 高（安全） | Cookie 作用域 | 无匹配 Cookie 时回退完整 Cookie，可跨域泄露 |
| 2 | 高（功能） | 登录窗口 | 多个内置提供商「登录」打开的是 API 地址而非控制台 |
| 3 | 中（状态） | 查询/概览 | 已停用提供商仍命中缓存显示旧余额 |
| 4 | 高（缓存） | 设置页桥接 | 保存/启停/删除提供商后额度缓存不失效 |
| 5 | 中（查询） | 硅基适配器 | Cookie 失败路径重复请求，且不回落 API 适配器 |
| 6 | 低（UI） | 控制台地址 | 通用中转站刷新一次后「打开控制台」按钮消失 |
| 7 | 中（稳定性） | HTTP 辅助 | gzip 截断抛未捕获 `EOFError`；截断响应体 `IncompleteRead` 同类 |
| 8 | 中（并发/UI） | 额度前端 | 响应忽略 `reqId`，乱序覆盖且提前清除 loading |
| 9 | 中（一致性） | 额度配置保存 | 预算先落盘再校验自定义接口，失败后部分提交 |
| 10 | 高（功能） | 凭据读取 | `${ENV_VAR}` 占位符被当作密钥用于额度查询 |
| 11 | 高（状态/UI） | 额度前端 | 停用/编辑/删除后旧额度残留；登录快照被当作实时结果 |
| 12 | 中（数据隔离） | 删除提供商 | 不清理预算/自定义接口/Cookie/浏览器 profile；ID 复用串旧账号 |
| 13 | 中（状态） | 限流快照 | 快照无 TTL；记录键与查询键维度不一致 |
| 14 | 中（错误语义） | 智谱适配器 | 吞掉 401/5xx/网络错误，继续探测 OneAPI 并伪装成不支持 |
| 15 | 中（并发） | 查询线程 | 在途查询与缓存失效/清除登录竞态，旧结果回写缓存 |
| 16 | 中（一致性） | 控制台地址 | `consoleUrl` 来源不一致，刷新后丢失（第 6 条扩大版） |
| 17 | 低（降级） | OneAPI 探测 | 预设提供商改指自定义中转时跳过计费探测 |

### 小项

- 自动配方顶层 `unit` 取 `buckets[0]`，与 `summarize_buckets()` 选出的主桶不一致。
- Cookie 过期时间 `_expMs` 未落盘，`cookie_matches_url` 也不检查过期。
- 超时、断连、5xx 等瞬时错误与鉴权失败同样按 1 小时负缓存落盘。
- `_http_get_json/_http_post_json` 未捕获 `http.client.HTTPException`（如 `IncompleteRead`）。
- 登录弹窗内「清除登录」不清理浏览器 profile 目录（仅桥接层 `clearQuotaLogin` 清理）。

---

## 详细问题

### 1. [高 · 安全] Cookie 作用域无匹配时回退完整 Cookie，存在跨域泄露

- **位置**：`src/codepulse/provider_quota_cookie.py:233-254`（`build_cookie_header_for_url`，245-246 行）
- **现象**：当 `cookie_entries` 非空、但没有任何条目匹配目标 URL 时，函数直接 `return fallback_header`，而 `fallback_header` 是完整的 `cookieHeader`（包含所有域的 Cookie）。
- **触发路径**：
  - 自定义余额接口：`provider_quota.py:1487-1492` 把作用域化结果传入 `_adapter_custom_endpoint`，但作用域化失败时回退为完整 Cookie。
  - 自动配方重放：`provider_quota_cookie.py` 的 `query_auto_recipes_with_cookie()` 同样以 `fallback_header=cookie_header` 调用。
- **影响**：保存过控制台登录态的提供商，一旦配置了不同域的自定义接口，会把控制台 Cookie 发送给第三方域名。
- **证据**：`entries=[{"domain":".deepseek.com","path":"/","name":"sid","value":"secret-deepseek"}]`，目标 `https://evil.example/api/balance` → 返回 `'sid=secret-deepseek'`。
- **修复建议**：`cookie_entries` 非空且 `matched` 为空时返回 `""`；仅在 `cookie_entries` 为空（旧格式记录）时才回退 `fallback_header`。同时补测试覆盖跨域目标。

### 2. [高 · 功能] 多个内置提供商「登录」打开的是 API 地址，不是控制台

- **位置**：`src/codepulse/desktop/settings/desktop_settings_web.py:1977`；`src/codepulse/provider_quota_cookie.py:95-194`
- **现象**：`openQuotaLogin` 调用 `console_profile_for(provider_key, base_url)` 时未传第三个参数 `fallback_console_url`。`console_profile_for` 只识别 deepseek / moonshot / openrouter / antdigital 等少数键，其余走 `base_url` 兜底，把 API 根域当作登录页。
- **实测**：
  - `openai` → `https://api.openai.com`（应为 `platform.openai.com` 计费页）；若 `base_url` 为空则直接报「未能识别该提供商的控制台地址」。
  - `anthropic` → `https://api.anthropic.com`
  - `gemini` → `https://generativelanguage.googleapis.com`，Cookie 允许域退化为 `googleapis.com`，AI Studio 登录 Cookie 抓不到。
  - `minimax`、`kimi-coding`、`tencent-*` 同样受影响。
- **修复建议**：`openQuotaLogin` 传入 `_console_url_for(provider_key, base_url)` 作为 `fallback_console_url`，或让 `console_profile_for` 直接识别 `_CONSOLE_URLS`。为每个内置 key 补「profile.login_url 等于 `_CONSOLE_URLS[key]`」的断言测试。

### 3. [中 · 状态] 已停用提供商仍命中缓存显示旧余额

- **位置**：
  - `src/codepulse/provider_quota.py:1454-1473`（`query_provider_quota` 缓存检查先于 `enabled` 判定）
  - `src/codepulse/provider_quota.py:1761-1781`（`build_cached_quota_overview` 的缓存与限流快照分支都在 `enabled` 检查之前）
  - `src/codepulse/desktop/settings/desktop_settings_web.py:2755-2770`（`toggleProvider` 不失效缓存）
- **证据**：先查到 Moonshot `ok ¥12.50` 写入缓存，再以 `enabled=False, force=False` 查询，仍返回 `ok ¥12.50, cached=True`；概览同样返回旧余额。
- **叠加影响**：前端 `maybeAutoRefreshQuotas`（`settings_panel.html:3516-3530`）只刷新缺失/`idle` 状态，停用再启用后会一直停在旧余额。
- **修复建议**：两处都先判 `enabled` 再读缓存；`toggleProvider` 成功后调用 `invalidate_quota_cache(conn_id)`；停用状态下概览直接返回 `disabled` 载荷。

### 4. [高 · 缓存] 保存 / 启停 / 删除提供商后额度缓存不失效

- **位置**：`src/codepulse/desktop/settings/desktop_settings_web.py:2209`（`saveProviderFull`）、`2671`（`saveProvider`）、`2755`（`toggleProvider`）、`2771`（`deleteProvider`）
- **现象**：全文件只有 `clearQuotaLogin`（2023 行）调用 `invalidate_quota_cache`。缓存键只有 `provider_id`，不包含 Key/URL 指纹；负缓存 TTL 为 3600 秒（`provider_quota.py:63`）。
- **证据**：无 Key 时查到 `no_key 未配置密钥` 并缓存 → 填上 `sk-new-key` 再查（`force=False`）仍返回 `no_key, cached=True`，最长持续 1 小时。
- **修复建议**：四类写操作成功后按受影响 `provider_id` 失效缓存并清理 `_RATE_LIMITS`；或把凭据/URL 指纹纳入缓存键。前端保存成功后应主动强制刷新该提供商。

### 5. [中 · 查询] 硅基流动 Cookie 失败路径重复请求且不回落 API 适配器

- **位置**：`src/codepulse/provider_quota.py:1557-1623`
- **现象**：有 `subjectId` 时先调用 `query_siliconflow_with_cookie`；失败（非「登录已过期」）后继续执行 `if sf_cookie:` 又调用一次同一函数。由于 `extra_meta` 仍带 `subjectId`，所谓 biz-server 回落实际重跑了 walletd 路径。
- **证据**：接口全部返回 500 时共发出 4 次请求（`profile/peek`、`biz-server/user/info` 各两遍），最终缓存 1 小时 `Cookie 查询失败`，从未尝试 `_adapter_siliconflow()` 的 `/v1/user/info` 或本地预算。
- **修复建议**：区分「鉴权失败」与「传输/服务端失败」；仅鉴权失败直接返回过期提示，其余情况跳出 Cookie 路径继续走 API 适配器 → 快照 → 本地预算，并避免重复调用。

### 6. [低 · UI] 通用中转站刷新一次后「打开控制台」按钮消失

- **位置**：`src/codepulse/provider_quota.py:1468`（查询只调 `_console_url_for`）与 `1756-1759`（概览额外用 `console_profile_for` 回退）
- **证据**：`https://api.myrelay.example/v1` 初始概览 `consoleUrl=https://api.myrelay.example`；刷新后返回 `''`，前端按钮被加 `is-placeholder` 隐藏。
- **说明**：与第 16 条同源，修复见第 16 条。

### 7. [中 · 稳定性] gzip 截断抛未捕获 `EOFError`，截断响应体同类

- **位置**：`src/codepulse/provider_quota.py:552-607`（GET，解压捕获约 596-604 行）与 `609-666`（POST，约 659-667 行）
- **现象**：两处仅 `except OSError`，但截断的 gzip 流抛出 `EOFError`（实测 `isinstance(e, OSError) == False`），会穿透 `_http_get_json/_http_post_json`，设置页 worker 只能泛化成「查询失败」。
- **同类**：`resp.read()` 遇到截断响应体抛 `http.client.IncompleteRead`（`HTTPException` 子类），同样不在捕获范围。
- **修复建议**：捕获 `(OSError, EOFError, zlib.error)`；读取响应体处补充 `http.client.HTTPException`，统一映射为带错误信息的失败结果。

### 8. [中 · 并发/UI] 额度响应乱序覆盖 + loading 提前清除

- **位置**：`src/codepulse/desktop/settings/settings_panel.html:2249-2261`（`providerQuotaDone` 回调）
- **现象**：回调签名中的 `_reqId` 被忽略，任何响应都直接覆盖 `S.providerQuotas[pid]` 并 `quotaLoadingIds.delete(pid)`。
- **影响**：自动刷新与手动刷新并发时，旧结果可覆盖新余额；仍在请求中的刷新按钮提前恢复，用户误以为已完成。
- **修复建议**：按 `providerId` 记录最新 `reqId`（或递增代次），只接受最新请求的响应；`quotaLoadingIds` 仅在最新响应到达时清除。

### 9. [中 · 一致性] 保存额度配置是部分提交；空分组不发完成信号

- **位置**：`src/codepulse/desktop/settings/desktop_settings_web.py:1918-1946`；`1838-1841`
- **现象**：`saveProviderQuotaConfig` 先 `save_provider_budget` 落盘，再校验 `customEndpoint`。自定义 URL 非法时返回 `ok:false`，但预算已经写入 `provider_quotas.json`（已复现残留）。
- **另**：`_spawn_quota_query` 在 `items` 为空时直接 `return`，不发射 `providerQuotaDone`，前端 `quotaLoadingIds` 会永久卡在 spinner。
- **修复建议**：先完成所有校验与对象构造，再一次性写盘；`items` 为空时也发射一条 `error` 完成信号或在前端发起前拦截。

### 10. [高 · 功能] `${ENV_VAR}` 占位符被当作密钥用于额度查询

- **位置**：
  - `src/codepulse/desktop/settings/desktop_settings_web.py:837-859`（`_raw_provider_credentials` 收集带 `$` 的原始值）
  - `862-892`（`_build_provider_groups` 用 `raw_creds` 覆盖 `first.api_key`，存入 `raw_key`）
  - `1838-1844`（`_spawn_quota_query` 优先取 `grp.raw_key`）
- **证据**：配置文件 `api_key: ${DS_QKEY}` 时，`ProviderConfig.api_key` 已展开为真实密钥，但 group `raw_key='${DS_QKEY}'`，额度查询实际收到占位符。所有带 `Authorization` 的查询都会 401。
- **背景**：这是 `config.py` 推荐并专门支持（`_expand_api_key` 整串 `${VAR}`）的写法。
- **修复建议**：`_spawn_quota_query` 取 key 时若为 `${VAR}` 形式先展开（或直接优先已展开的 `first.api_key`）；占位符仅保留给编辑回写与 UI 掩码。补一条带环境变量的端到端测试。

### 11. [高 · 状态/UI] 停用/编辑/删除后旧额度残留；登录快照被当作实时结果

- **位置**：`src/codepulse/desktop/settings/settings_panel.html`
  - `quotaDisplayFor`：3263-3291（`if (!q)` 内才判断 `p.enabled === false`）
  - `maybeAutoRefreshQuotas`：3516-3530（只把缺失或 `status === "idle"` 视为过期，且有 60 秒节流）
  - `quotaSummaryText`：3344-3356（所有 `ok/window` 都计入「实时」，不区分 `source`）
  - `isAutoLive`：3289 行计算后从未使用
  - `toggleProvider`：约 4362-4375；`deleteProvider`：约 4650；`saveProviderFull`：约 6726（成功回调只更新 `S.providers`）
- **后端**：登录快照在 `build_cached_quota_overview`（`provider_quota.py:1783-1791`）中返回 `status:"ok", source:"cookie_snapshot"`（`_format_cookie_snapshot` 1357-1385）。
- **影响**：
  - 停用后行变灰仍显示旧余额；改 Key/URL 后旧余额继续显示。
  - 登录时保存的静态快照被算作「实时」，如果所有提供商都是快照/unsupported，进入账号页不会触发自动刷新，自动配方要手动点刷新才生效。
  - 刚添加的第二个提供商可能被 60 秒节流跳过。
- **修复建议**：
  - 按 `pid` 清理或标记失效：启停/编辑/删除成功后删除对应 `S.providerQuotas` 并强制刷新。
  - `quotaDisplayFor` 先判 `p.enabled === false`。
  - 自动刷新把 `source === "cookie_snapshot"`、错误态和过期 `checkedAt` 纳入 stale；节流按 `pid` 维度而非全局 60 秒。
  - `quotaSummaryText` 不再把快照计为「实时」。

### 12. [中 · 数据隔离] 删除提供商不清理额度资产，ID 复用会继承旧账号数据

- **位置**：`src/codepulse/desktop/settings/desktop_settings_web.py:2771-2796`（`deleteProvider`）；`440-450`（`_slugify_provider_id`）
- **现象**：删除只重写分组与 disabled 集合，未调用 `invalidate_quota_cache`、`clear_provider_cookies`、`clear_provider_browser_profile`，也不清 `provider_quotas.json` 中的 budget/customEndpoint 与 `_RATE_LIMITS`。
- **影响**：删除后同名/同 host 重新添加会复用同一 pid，旧账号的加密 Cookie、自动配方、预算、自定义接口和同会话缓存被继承。浏览器 profile 目录（`quota_browser_profiles/<hash>`）永远不随删除清理；登录弹窗内「清除登录」（`desktop_quota_login.py:880-898`）只清 vault 与缓存，不删 profile。
- **修复建议**：删除成功后统一清理该 pid 的额度资产（vault、profile、预算、自定义接口、缓存、限流快照）；弹窗内「清除登录」补 `clear_provider_browser_profile`；为「删除后重建同 ID」补回归测试。

### 13. [中 · 状态] 限流快照永不过期，且记录键与查询键维度不一致

- **位置**：`src/codepulse/provider_quota.py`
  - `RateLimitSnapshot.captured_at` 仅在填充时写入（约 503-512 行）
  - `get_rate_limit_snapshot`（535-541）、`_format_rate_limit_fallback`（1160-1192）、Tier 4b（约 1717-1721）均无时效判断
  - LLM 侧三处记录均传 `self._name`（`openai_provider.py:179`、`openai_compat_provider.py:186`、`anthropic_provider.py:279`），而查询按 `(provider_id, provider_key, host)` 查
- **证据**：把快照 `captured_at` 改成 30 天前，仍返回 `window · 窗口剩 777`。
- **影响**：窗口值分钟级变化，旧值被当当前窗口展示；同 host 多连接靠 host 兜底会互相覆盖或串号；`invalidate_quota_cache` 也不清 `_RATE_LIMITS`。
- **修复建议**：给快照加 TTL（如 5-10 分钟），过期即忽略或明确标注历史值；记录时使用稳定的 `provider_id`；`invalidate_quota_cache` 同步清理对应限流快照。

### 14. [中 · 错误语义] 智谱适配器吞掉错误，误探 OneAPI 并伪装成「未开放余额接口」

- **位置**：`src/codepulse/provider_quota.py:862-928`（`_adapter_zhipu`）；`1653-1658`（OneAPI 探测）；`1724`（`_unsupported_payload`）
- **现象**：`_adapter_zhipu` 对 401/403/500/网络错误和无 limits 一律 `return None`；`zhipu`/`glm-coding` 不在 `_KNOWN_UNSUPPORTED_PRESETS`，于是继续探测 `/v1/dashboard/billing/subscription`，最终落到「未开放余额接口」。
- **证据**：401 Key 实际发出 3 次请求（monitor 裸 key、Bearer 重试、OneAPI 探测），最终展示「未开放余额接口 / 本月暂无本地调用 · 可设预算」。
- **修复建议**：把认证/传输/服务端错误映射为 `error` 并带原因；仅在确认 200 且无 `TOKENS_LIMIT` 时回退；对 BigModel 官方 host 跳过 OneAPI 探测。

### 15. [中 · 并发] 在途查询与缓存失效/清除登录存在竞态

- **位置**：`src/codepulse/provider_quota.py:443-449`（`invalidate_quota_cache`）；`src/codepulse/desktop/settings/desktop_settings_web.py:1838-1879`（worker）
- **现象**：失效只清 dict；worker 完成后仍会 `_store_cache` 并 `emit providerQuotaDone`，没有代次校验。
- **场景**：网络慢（单请求 6 秒，硅基/OpenRouter 还会串行多请求）时用户清除登录或改 Key/URL；旧 worker 随后把旧 Cookie/旧 Key 的结果重新写回缓存（最长 1 小时负缓存）并覆盖前端新结果（叠加第 8 条）。
- **修复建议**：为每个 pid 维护 generation，失效/清登录/保存时自增；worker 写缓存与发信号前比对代次，过期结果直接丢弃。

### 16. [中 · 一致性] 控制台地址来源不一致，刷新后丢失

- **位置**：`src/codepulse/provider_quota.py:1463-1471`（查询只用 `_console_url_for`）；`1756-1759`（概览用 `console_profile_for` 回退）；`provider_quota_cookie.py:415-484`（`load_provider_cookie_session` 返回记录的 `consoleUrl`）
- **现象**：`query_provider_quota` 从未读取 cookie session 中的 `consoleUrl`，也没有 profile 回退。
- **证据**：`https://maas.antdigital.com/v1` 概览有 `https://maas.antdigital.com/`，刷新后 `consoleUrl` 变为 `''`；自定义中转同理（第 6 条）。
- **修复建议**：`_console_url_for` 为空时依次回退 `console_profile_for(...).login_url`、`cookie_session["consoleUrl"]`；前后端统一以查询结果为准。

### 17. [低 · 降级] 预设提供商改指自定义中转时跳过 OneAPI 计费探测

- **位置**：`src/codepulse/provider_quota.py:1654`
- **现象**：是否探测 OneAPI 只看 `provider_key not in _KNOWN_UNSUPPORTED_PRESETS`。例如 `dashscope` / `minimax` / `kimi-coding` 把 `base_url` 改成 OneAPI/NewAPI 中转时，永远不探测 `/v1/dashboard/billing/subscription`。
- **修复建议**：按实际 host 判断：官方 host 跳过，非官方 host 才探测；或仅在 `base_url` 仍指向官方域时跳过。

---

## 其他小项

1. **自动配方单位不一致**：`query_auto_recipes_with_cookie()` 顶层 `unit` 取 `buckets[0].unit`（`provider_quota_cookie.py:2109-2110`），而 `headline/remaining/currency` 来自 `summarize_buckets()` 重新排序后的主桶（1972-2029）。首个桶为 0 金额且单位不同时，`remaining` 与 `unit` 不匹配。前端目前只看 headline，影响 API 消费方。
2. **Cookie 过期时间未持久化**：`_expMs` 仅用于弹窗内去抖（`desktop_quota_login.py:688-696, 720`），落盘清洗时被丢弃（`provider_quota_cookie.py:331-340`）；`cookie_matches_url`（206 行起）也不检查过期，过期 Cookie 会一直重放直到服务端 401。
3. **瞬时错误按 1 小时负缓存**：超时、连接断开、5xx 与鉴权失败同样写入 `NEGATIVE_CACHE_TTL_SEC = 3600`（`provider_quota.py:63`，多处 `status != "ok"` 分支）；前端错误态又不自动重试，非强制刷新拿到的是 1 小时前的网络错误。
4. **HTTP 异常捕获不全**：除第 7 条 `EOFError` 外，`http.client.IncompleteRead`（截断响应体）同样不被 `(URLError, TimeoutError, OSError)` 捕获。

## 建议修复批次

### 第一批：安全与核心正确性（改动小、收益高）

- 第 1 条：Cookie 作用域无匹配返回空串。
- 第 10 条：查询前展开 `${ENV}` 占位符（或优先使用已展开的 `api_key`）。
- 第 2 条：`openQuotaLogin` 传入控制台地址 / 识别 `_CONSOLE_URLS`。
- 第 3、4 条：先判 `enabled` 再读缓存；保存/启停/删除后失效缓存并强制刷新。

### 第二批：前端状态与数据隔离

- 第 11 条：`quotaDisplayFor` 先判 `enabled`；CRUD 后清理对应 `S.providerQuotas`；快照/错误/过期纳入 stale；节流按 pid。
- 第 12 条：删除时清理 vault、profile、预算、自定义接口、缓存、限流快照；弹窗「清除登录」补清 profile。
- 第 8、15 条：响应按 `reqId`/代次过滤；失效自增代次，过期 worker 不回写不发信号。

### 第三批：查询语义与稳定性

- 第 13 条：限流快照加 TTL，记录键改用稳定 provider_id。
- 第 14 条：智谱错误分级，跳过官方 host 的 OneAPI 探测。
- 第 5 条：硅基去重请求并正确回落到 API 适配器/快照/本地预算。
- 第 7 条：捕获 `EOFError`、`zlib.error`、`HTTPException`。
- 第 9 条：额度配置先校验后落盘；空分组也发完成信号。
- 第 6、16 条：统一 `consoleUrl` 来源并回退 profile/会话记录。
- 第 17 条及小项：按 host 判断 OneAPI 探测；统一自动配方单位；持久化 Cookie 过期时间；区分瞬时错误缓存时长。

## 建议补充的回归测试

| 对应问题 | 测试要点 |
| --- | --- |
| 1 | 非空 `cookie_entries` 无匹配目标域 → 返回空串；旧记录无 entries 时仍可用 fallback |
| 2 | 每个内置 key 的 `console_profile_for(key, base_url, _console_url_for(...)).login_url` 等于控制台地址；空 base_url 不再报错 |
| 3 | 缓存写入后 `enabled=False, force=False` 返回 `disabled`；overview 同样 |
| 4 | 无 Key 负缓存 → 设置 Key 后（`force=False`）立即重新查询 |
| 5 | 硅基 Cookie 接口全 500 → 只请求一轮，随后尝试 `/v1/user/info` 或本地预算 |
| 7 | 截断 gzip 与截断响应体不抛出，返回错误元组 |
| 8/15 | 乱序 `reqId` 旧响应不覆盖新状态；失效后旧 worker 不写缓存、不发信号 |
| 9 | 自定义接口非法时预算不落盘；空 `items` 也发出完成信号 |
| 10 | 配置 `${ENV}` 时查询收到展开后的真实 Key |
| 11 | 停用/编辑后前端不再显示旧余额；`cookie_snapshot` 不计入实时且触发自动刷新 |
| 12 | 删除后重建同 ID，不继承旧 Cookie/预算/自定义接口/缓存 |
| 13 | 超过 TTL 的限流快照不被使用；同 host 不同连接不串号 |
| 14 | 智谱 401/500 返回 `error` 且不发起 OneAPI 探测 |
| 16 | 刷新前后 `consoleUrl` 一致，antdigital/自定义中转不为空 |
