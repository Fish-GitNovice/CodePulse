# 提供商额度做成「内置可选插件」完整实现方案

- **日期**：2026-12-20
- **目标**：把「查看提供商额度」做成插件中心里的内置可选插件，默认关闭；只有开启时才显示界面、发起查询、加载额度模块与采集限流头。
- **不在范围**：不做 `plugin.json` 清单插件或第三方可安装的 entry-point 包，不改插件市场与权限模型。

> **基线说明**：本方案已结合 2026-12-20 17:35 审查修复落地后的代码（含缓存指纹、generation fencing、删除清理、`quotaLatestSeqByPid` 排序、原子保存、`_resolve_quota_api_key` 及 `tests/test_provider_quota_audit_fixes.py`）与评审意见完成修订。动手前仍建议 `git diff` 复核，避免覆盖已有修复。

## 1. 验收标准

开启时：
- 插件中心出现「提供商额度」卡片，可开关、可进入配置页，不显示「卸载」。
- 「账号与资料」页显示「提供商额度」区块，刷新、登录、控制台、设置、预算、自定义接口全部与现状一致。
- 打开账号页会按现有 stale 规则自动刷新；LLM 流式响应继续被动采集限流头。

关闭时：
- 「账号与资料」页不渲染 `quotaSec`，不触发任何自动刷新。
- 所有额度桥接槽（刷新、保存配置、打开控制台、登录、清除登录）拒绝调用并返回「提供商额度插件未启用」。
- 不发起任何额度 HTTP 请求，不打开 WebEngine 登录窗口，不写 `provider_quotas.json` / Cookie vault（删除提供商时清理其遗留数据除外）。
- 三处 LLM provider 不采集限流响应头；正常使用与打开设置页时不主动导入 `codepulse.provider_quota` / `codepulse.provider_quota_cookie` / `desktop_quota_login`（删除提供商清理该提供商遗留数据时允许延迟导入清理函数）。
- 进程内内存缓存（`_QUOTA_CACHE` / `_RATE_LIMITS` / `_USAGE_DATASET_CACHE`）关闭即清；磁盘上的三类数据（`provider_quotas.json`、`quota_vault/quota_cookies.v1.json`、`quota_browser_profiles/`）保留不删。

迁移：
- 新用户默认关闭。
- 已有额度数据（预算/自定义接口/Cookie/vault/profile 任一）的老用户首次加载自动置为开启，并立即持久化，避免升级后余额“消失”，且不得覆盖用户已有的其他项目/应用偏好。

## 2. 总体设计

```
Preferences.provider_quota_enabled  ← 唯一持久化真相（QSettings preferences/ 下）
        │ 启动/保存时同步
        ▼
quota_feature.is_enabled()  ← 轻量进程内标志，无重依赖
        ├── desktop_settings_web 桥接槽 / 状态注入 / worker 发信号前检查
        ├── settings_panel.html 的 S.quotaEnabled 条件渲染与自动刷新
        └── 三处 LLM provider 的限流头采集
插件中心 ProviderQuotaPlugin
        ├── is_enabled / set_enabled → window._apply_settings(provider_quota_enabled=...)
        ├── build_config_page → 原生 Qt 说明页（开关、打开面板、清除数据）
        └── 切换后：若 Web 设置页当前打开则热更新；若经插件配置页切换，重开缓存设置页时走 prepare_reopen + sync_full_state 全量刷新
```

- **持久化**：沿用 `Preferences` + QSettings，与 `wallpaper_effects_enabled` 同模式，不新增配置文件。
- **运行时标志**：新增 `src/codepulse/quota_feature.py`，让 LLM 层零成本判断，避免关闭时 import 大模块。
- **插件形态**：内置 `DesktopPlugin`，在 `registry.ensure_discovered()` 中注册；`can_uninstall = False`。
- **额度 UI 不搬家**：仍留在现有 WebEngine 设置页的账号页，插件只负责开关与入口，避免用 Qt 重写 UI。

## 3. 文件级改动

### 3.1 新增 `src/codepulse/quota_feature.py`

只允许依赖标准库与 `codepulse.userdirs`，禁止在模块顶层 import `provider_quota*`。

```python
"""Process-wide feature flag for the optional provider-quota plugin."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_ENABLED = False


def is_enabled() -> bool:
    with _LOCK:
        return _ENABLED


def set_enabled(enabled: bool) -> None:
    global _ENABLED
    with _LOCK:
        _ENABLED = bool(enabled)


def reset_for_tests(enabled: bool = False) -> None:
    set_enabled(enabled)


def has_legacy_quota_data() -> bool:
    """Detect existing quota assets so upgrading users keep the feature enabled."""
    from . import userdirs

    try:
        settings_file = userdirs.path("provider_quotas.json")
        if settings_file.is_file():
            data = json.loads(settings_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and (data.get("budgets") or data.get("customEndpoints")):
                return True
    except (OSError, ValueError, TypeError):
        pass
    try:
        cookies = userdirs.path("quota_vault") / "quota_cookies.v1.json"
        if cookies.is_file():
            data = json.loads(cookies.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data:
                return True
    except (OSError, ValueError, TypeError):
        pass
    try:
        profiles = userdirs.path("quota_browser_profiles")
        if profiles.is_dir() and any(p.is_dir() for p in profiles.iterdir()):
            return True
    except OSError:
        pass
    return False


def record_stream_headers_if_enabled(stream: Any, *keys: str, include_host: bool = True) -> None:
    """Called by LLM providers; imports quota code only when the plugin is on."""
    if not is_enabled():
        return
    from .provider_quota import record_stream_response_headers

    record_stream_response_headers(stream, *keys, include_host=include_host)
```

说明：
- 目录/文件名来自 `provider_quota.py` 的 `_QUOTA_CONFIG_FILE`、`provider_quota_cookie.py` 的 `_VAULT_DIR_NAME` / `_COOKIES_FILE_NAME` / `quota_browser_profiles`，用字面量避免导入重模块，并在注释里标注来源。
- `record_stream_response_headers` 当前签名支持 `include_host`（三处调用已传 `include_host=False`）。

### 3.2 `src/codepulse/preferences.py`

1. `Preferences` 增加字段（紧跟 `wallpaper_effects_enabled`，约 38 行）：
   ```python
   provider_quota_enabled: bool = False
   ```
2. `PREFERENCE_FIELDS` 元组加入 `"provider_quota_enabled"`（约 113 行）。
3. `preferences_from_mapping()`（172 行起）：
   - 读取：`provider_quota_enabled = value("provider_quota_enabled")`
   - 校验：`if not isinstance(provider_quota_enabled, bool): provider_quota_enabled = base.provider_quota_enabled`（与 `preferences.py:350-355` 近期新增布尔字段 `expand_activity_details` / `auto_scroll_chat` / `notify_on_complete` 保持一致；`base` 默认为 `Preferences()`，其 `provider_quota_enabled` 为 `False`，在单字段修复时也可保留回退基线）。
   - 返回 `Preferences(..., provider_quota_enabled=provider_quota_enabled, ...)`
4. `save_preferences()` 的 `payload` 加入 `"provider_quota_enabled": preferences.provider_quota_enabled`。
5. **迁移放在桌面存储层** `src/codepulse/desktop/shell/desktop_panels.py:2539` 的 `_apply_stored_preferences()`：
   - **禁止修改 `present`**：`desktop_panels.py:2569` 有 `base = Preferences() if present else preferences`；如果在算 `base` 前往空的 `present` 写入 `provider_quota_enabled=True`，会让 `present` 变成非空，导致老用户在 QSettings 为空时丢失项目偏好、其余字段全部被默认值覆盖。
   - 正确做法：保持 `present` 不变，在算出 `applied`（2599-2600 行）之后再执行迁移：
     ```python
     migrated_quota = False
     if "provider_quota_enabled" not in present:
         from codepulse.quota_feature import has_legacy_quota_data
         if has_legacy_quota_data():
             migrated_quota = True
             applied = replace(applied, provider_quota_enabled=True)
     ```
   - 在 `migration_fields`（2601-2605 行）的条件中补上 `or (name == "provider_quota_enabled" and migrated_quota)`，使迁移值能随 `_store_preferences(..., fields=migration_fields)` 一并保存。
   - 若 QSettings 为空且当前项目无设置文件（`not present and not seed`）但 `migrated_quota` 为 True，则只持久化 `fields=("provider_quota_enabled",)`，避免把其余默认字段写入 QSettings：
     ```python
     persist_fields = (
         migration_fields
         if (present or seed)
         else (("provider_quota_enabled",) if migrated_quota else ())
     )
     if persist and persist_fields:
         _store_preferences(settings, applied, fields=persist_fields, source="preferences-migration")
     ```
   - 用户之后手动关闭会写入显式 `False`（进入 `present`），不再触发迁移。
   - 注意：QSettings 布尔字符串已由 `_normalise_stored()`（2476 行）按 `current` 的 bool 类型还原，无需额外解析。

### 3.3 新增 `src/codepulse/desktop/plugins/builtin_quota.py`

```python
"""Built-in optional plugin: provider quota & balance viewer."""
from __future__ import annotations

from dataclasses import replace
from typing import Any


class ProviderQuotaPlugin:
    key = "provider-quota"
    title = "提供商额度"
    description = "查看各模型提供商的余额与额度：支持内置适配器、控制台登录读取、本地预算与自定义余额接口。"
    action = "管理额度"
    category = "模型与成本"
    version = "1.0.0"
    capabilities = ("额度查询", "控制台登录", "预算")
    can_uninstall = False

    def is_enabled(self, window: Any) -> bool:
        prefs = getattr(window, "preferences", None)
        return bool(getattr(prefs, "provider_quota_enabled", False))

    def set_enabled(self, window: Any, enabled: bool) -> bool:
        return set_provider_quota_enabled(window, bool(enabled))

    def build_config_page(self, builder: Any) -> Any:
        return build_provider_quota_page(builder)
```

核心同步函数：

```python
def set_provider_quota_enabled(window: Any, enabled: bool) -> bool:
    from codepulse.quota_feature import set_enabled as set_flag

    ok = window._apply_settings(
        replace(window.preferences, provider_quota_enabled=bool(enabled)),
        changed_fields={"provider_quota_enabled"},
        announce=False,
    )
    if not ok:
        return False
    set_flag(bool(window.preferences.provider_quota_enabled))
    sync_provider_quota_runtime(window, bool(window.preferences.provider_quota_enabled))
    return True


def sync_provider_quota_runtime(window: Any, enabled: bool) -> None:
    import sys
    from codepulse.quota_feature import set_enabled as set_flag

    set_flag(enabled)
    # 若额度模块已加载，清进程内内存缓存并递增 generation：在途 worker 的 _store_cache / emit
    # 都会因代次不符被丢弃；不触碰磁盘上的预算、自定义接口、Cookie、浏览器 profile。
    # 若模块未加载且当前处于关闭态，无需为此额外 import provider_quota。
    if enabled or "codepulse.provider_quota" in sys.modules:
        from codepulse.provider_quota import invalidate_quota_cache

        invalidate_quota_cache(None)

    # 仅在 Web 设置页当前已打开时存在 web_bridge，此时直接热更新；
    # 若是从插件配置页切换开关，desktop_plugins.py:665-675 会先 _close_settings_page()，
    # 此时 window._settings_dialog 是原生 Qt 配置页（无 web_bridge），返回后重开缓存的
    # Web 设置页会通过 desktop_glass_account.py:292-302 的 prepare_reopen() + sync_full_state() 全量刷新。
    dialog = getattr(window, "_settings_dialog", None)
    bridge = getattr(dialog, "web_bridge", None) if dialog is not None else None
    if bridge is not None and hasattr(bridge, "on_provider_quota_toggled"):
        bridge.on_provider_quota_toggled(enabled)
```

`on_provider_quota_toggled(enabled)`（在 `SettingsWebBridge` 新增）：
- 立即同步桥接内部偏好快照：`self._preferences = replace(self._preferences, provider_quota_enabled=bool(enabled))`（确保 `current_preferences()`、`_apply_preferences_dict()`、`builder.result()` 与 `window.preferences` 一致）。
- 关闭时关闭已打开的登录弹窗：遍历 `self._open_quota_dialogs`，`close()` 后清空。
- 调用 `push_external_quota_state()` 向 HTML 下发 `{quotaEnabled, providerQuotas}`。

插件配置页 `build_provider_quota_page(builder)`（原生 Qt，参考 `manifest_adapter._build_manifest_plugin_page` 与 `transparent_theme/config_page.py`）：
- 结构：返回插件按钮 + 标题「提供商额度」；`root._plugin_id = "provider-quota"`。
- 区块 1「启用」：`SettingsSwitch`，初值 `window.preferences.provider_quota_enabled`；`toggled` 调 `set_provider_quota_enabled`，失败时用 `QSignalBlocker` 回滚并显示错误。
- 区块 2「说明」：会访问提供商 API/控制台、Cookie 加密保存在本机、关闭插件不会删除数据、不会后台定时轮询。
- 区块 3「操作」：
  - 「打开额度面板」：`window._plugin_return = False; window._close_settings_page(); window.open_settings("account")`；如需要再让桥接执行 JS 滚动到 `#quotaSec`。
  - 「刷新全部额度」（仅启用时可用）：调用桥接的 `refreshAllProviderQuotas(true, ...)` 或直接走 `sync_provider_quota_runtime` 后的前端自动刷新。
  - 「清除全部登录态」：确认后遍历 `list_cookie_meta()` 的 pid，执行 `clear_provider_cookies(pid)`、`clear_provider_browser_profile(pid)`，再 `invalidate_quota_cache(None)` 并推送状态。
  - 「重置额度配置」：确认后调用新增的 `clear_all_provider_quota_settings()`（见 3.4），再失效缓存并推送状态。

### 3.4 `src/codepulse/provider_quota.py` 增补清理函数

新增（保留文件及未来可能扩展的 schema 字段，仅清空 `budgets` 与 `customEndpoints` 两个键，而非直接 `unlink()`）：

```python
def clear_all_provider_quota_settings(path: Path | None = None) -> bool:
    """Clear all saved budgets and custom endpoints while preserving the JSON file."""
    target = Path(path) if path is not None else quota_settings_path()
    with _STORE_LOCK:
        if not target.is_file():
            changed = False
        else:
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
            except Exception:
                raw = {}
            data = dict(raw) if isinstance(raw, dict) else {}
            had_budgets = bool(data.get("budgets"))
            had_custom = bool(data.get("customEndpoints"))
            changed = had_budgets or had_custom
            if changed:
                data["budgets"] = {}
                data["customEndpoints"] = {}
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, target)
    invalidate_quota_cache(None)
    return changed
```

（若只需操作单提供商，现有 `clear_provider_quota_settings(pid)` 已支持。）

### 3.5 `src/codepulse/desktop/plugins/registry.py`

在 `ensure_discovered()` 末尾、加载 entry points 之后注册内置插件：

```python
from codepulse.desktop.plugins.builtin_quota import ProviderQuotaPlugin

_entry_plugins.setdefault("provider-quota", ProviderQuotaPlugin())
```

- 放在 `ensure_discovered()` 而不是 `reset_registry()`：`reset_registry(discovered=True)` 后 `list_plugins() == ()` 的零插件降级测试保持不变。
- 非视觉主题插件，`is_visual_theme_plugin()` 会跳过，不影响色板同步。
- 打包无需改 spec：模块在源码树内，正常 import。

### 3.6 `src/codepulse/desktop/settings/desktop_settings_web.py`

1. **延迟导入**：移除文件顶部（约 117-130 行）对 `provider_quota` / `provider_quota_cookie` 的导入，改为在下列方法内部导入：
   - `_build_provider_quotas_state`
   - `_spawn_quota_query`（`query_provider_quota`, `quota_cache_generation`）
   - `refreshProviderQuota` / `refreshAllProviderQuotas`
   - `saveProviderQuotaConfig`（`save_provider_quota_config`）
   - `openQuotaConsole`（无重依赖）
   - `openQuotaLogin`（`console_profile_for`, `_console_url_for`）
   - `clearQuotaLogin`（`clear_provider_cookies`, `clear_provider_browser_profile`, `invalidate_quota_cache`）
   - **`deleteProvider` 清理例外（重要）**：`deleteProvider`（约 2834-2837 行）调用的 `clear_provider_cookies`、`clear_provider_browser_profile`、`clear_provider_quota_settings` 必须在 `deleteProvider` 内延迟导入，且**不受插件开关门控、无条件执行**——关闭插件只是保留数据，而删除提供商是删除语义，若不清理会导致后续同名/同 host 复用 `pid` 时继承旧 Cookie、预算和 profile（审查第 12 条）。仅 `invalidate_quota_cache` 走 `_invalidate_quota_if_loaded(pid, extra_rate_limit_keys=...)`（检查 `"codepulse.provider_quota" in sys.modules` 或 `self._quota_enabled()`）。
   - `saveProviderFull`、`saveProvider`、`toggleProvider` 中的 `invalidate_quota_cache` 调用同样走 `_invalidate_quota_if_loaded(...)`，关闭且未加载时直接跳过。
   - `_resolve_quota_api_key` 只依赖 `config._expand_api_key`，无需改。

2. **开关读取**：
   ```python
   def _quota_enabled(self) -> bool:
       prefs = getattr(self._window, "preferences", None)
       return bool(getattr(prefs, "provider_quota_enabled", False))
   ```

3. **状态注入**：
   - `build_initial_state()`（1284 行）增加 `"quotaEnabled": bool(prefs.provider_quota_enabled)`（与其余字段同源于 `self._preferences`）；`providerQuotas` 继续调 `_build_provider_quotas_state`（且当 `not prefs.provider_quota_enabled` 时直接返回 `{}`，不调用 `_usage_projects_for_quota()`、不导入 `provider_quota`）。
   - `_build_provider_quotas_state()` 开头：`if not self._quota_enabled(): return {}`（在调用 `_usage_projects_for_quota()` 与导入 `provider_quota` 之前返回）。
   - `push_external_providers()`（1445 行）的 patch 同时带 `"quotaEnabled": self._quota_enabled()`。
   - 新增 `push_external_quota_state()`：
     ```python
     def push_external_quota_state(self) -> None:
         if not self._alive:
             return
         rows = self._build_provider_groups()
         self._emit_or_queue_external_patch({
             "quotaEnabled": self._quota_enabled(),
             "providerQuotas": self._build_provider_quotas_state(rows),
         })
     ```
   - 新增 `on_provider_quota_toggled(enabled)`：
     1. 同步快照：`self._preferences = replace(self._preferences, provider_quota_enabled=bool(enabled))`。
     2. 关闭时关闭 `_open_quota_dialogs` 里的弹窗并清空。
     3. 调 `push_external_quota_state()`。

4. **桥接槽门禁**（每个槽函数第一行）：
   - `refreshProviderQuota` / `refreshAllProviderQuotas`：`if not self._quota_enabled(): return`（不发信号、不起线程）。
   - `saveProviderQuotaConfig` / `openQuotaConsole` / `openQuotaLogin` / `clearQuotaLogin`：
     `if not self._quota_enabled(): return json.dumps({"ok": False, "error": "提供商额度插件未启用"}, ensure_ascii=False)`
   - `clearQuotaLogin` 的清理入口保留给插件配置页使用（内部 helper 不走门禁）。

5. **worker 门禁**：`_spawn_quota_query` 的 worker 在 `query_provider_quota` 返回后：
   ```python
   if quota_cache_generation(group_id) != start_gen or not self._quota_enabled():
       return
   ```
   （generation 检查现有代码已有，补开关检查；`invalidate_quota_cache(None)` 已递增全局代次。）

### 3.7 `src/codepulse/desktop/settings/settings_panel.html`

1. `DEFAULT_STATE`（1726 行附近）：`providerQuotas: {},` 旁加 `quotaEnabled: false,`。
2. 初始状态与重开同步：`loadInitialState()`（1792 附近）与 `reopenSync()`（2111 附近）均已有 `Object.assign(base, init)` / `Object.assign(S, state)`，后端 `build_initial_state` 输出 `quotaEnabled` 后即自动合入；可在 `loadInitialState()` 中补一行 `base.quotaEnabled = init.quotaEnabled === true;` 作严格布尔归一化（可选，保留无害）。
3. `buildAccountInner()`（3204 行）：`h += buildProviderQuotaSectionHtml();` 改为：
   ```js
   if (S.quotaEnabled) h += buildProviderQuotaSectionHtml();
   ```
4. `showCategory()`（4185 行）：
   ```js
   if (CATEGORIES[i].id === "account" && S.quotaEnabled) maybeAutoRefreshQuotas();
   ```
5. `maybeAutoRefreshQuotas()`（3593 行）开头：`if (!S.quotaEnabled) return;`。
6. `providerQuotaDone` 回调（2250 行）解析出 `res` 后：`if (!S.quotaEnabled) return;`。
7. `externalStateSync`（2028 行）：
   - `Object.assign(S, patch)` 前记录 `const prevQuotaEnabled = !!S.quotaEnabled;`。
   - `finishSync` 内 `render()` 之后：
     ```js
     if (!prevQuotaEnabled && S.quotaEnabled) {
       quotaAutoRefreshByPid.clear();
       if (CATEGORIES[currentCat]?.id === "account") maybeAutoRefreshQuotas();
     } else if (prevQuotaEnabled && !S.quotaEnabled) {
       quotaLoadingIds.clear();
       quotaLatestSeqByPid.clear();
       quotaAutoRefreshByPid.clear();
       if (document.querySelector('#qdBudgetLimit')) closeModal();
     }
     ```
8. 事件处理入口加防御：`quotaRefreshAll`、`quotaRefreshOne`、`quotaLogin`、`quotaConsole`、`quotaConfig`、`openProviderQuotaDialog` 开头 `if (!S.quotaEnabled) return;`（正常路径 DOM 已不存在，仅防御）。
9. `syncProviderQuotasAfterMutation`（约 3295 行）在关闭状态下无需改动：后端返回 `providerQuotas: {}`。

### 3.8 LLM 三处限流头采集

替换以下调用（当前均传 `include_host=False`）：

- `src/codepulse/llm/openai_provider.py:179-180`
- `src/codepulse/llm/openai_compat_provider.py:186-187`
- `src/codepulse/llm/anthropic_provider.py:279-280`

改为：

```python
from ..quota_feature import record_stream_headers_if_enabled
record_stream_headers_if_enabled(stream, self._connection_id, self._name, include_host=False)
```

关闭时 `quota_feature` 直接返回，不 import `provider_quota`。

### 3.9 文档

- `docs/builtin-plugins.md` 增加「提供商额度」小节：默认关闭、开启方式、关闭保留数据、隐私说明。
- 可选：`CHANGELOG.md` 记录新插件。

## 4. 关键流程

### 4.1 启动

1. `load_window_preferences` → `_apply_stored_preferences`：缺失 `provider_quota_enabled` 时按 `has_legacy_quota_data()` 迁移并落盘。
2. `_restore_preferences()`（`desktop_glass_appearance.py:26`）末尾调用 `quota_feature.set_enabled(preferences.provider_quota_enabled)`。
3. 打开设置页：`build_initial_state()` 注入 `quotaEnabled` 与 `providerQuotas`（关闭时 `{}`）。

### 4.2 插件中心开启

1. 插件卡片开关（`pluginSwitch_provider-quota`）或插件配置页开关 → `ProviderQuotaPlugin.set_enabled(window, True)`。
2. `_apply_settings(provider_quota_enabled=True)` 保存偏好并触发 `_restore_preferences`。
3. `sync_provider_quota_runtime`：置标志、失效内存缓存；若 Web 设置页当前已打开，则调 `bridge.on_provider_quota_toggled(True)` 同步 `bridge._preferences` 并推送 `{quotaEnabled: true, providerQuotas: {...}}`；HTML `externalStateSync` → `S.quotaEnabled = true` → `render()` 渲染 `quotaSec`（当前在账号页则自动刷新）。
4. 若是通过插件配置页开启（打开配置页时 `desktop_plugins.py:665-675` 已先 `_close_settings_page()`，`window._settings_dialog` 无 `web_bridge`），返回后再次打开缓存的 Web 设置页时，会走 `desktop_glass_account.py:292-302` 的 `prepare_reopen()` + `sync_full_state()`（`desktop_settings_web.py:646-664`）重新同步 `self._preferences` 与 `quotaEnabled: true`，进入账号页时 `maybeAutoRefreshQuotas()` 按 stale 规则触发。

### 4.3 插件中心关闭

1. `set_enabled(window, False)` → 保存偏好、置标志 False；若 `provider_quota` 已加载则 `invalidate_quota_cache(None)`（递增全局代次、清进程内内存缓存 `_QUOTA_CACHE` / `_RATE_LIMITS` / `_USAGE_DATASET_CACHE`，不删磁盘三类数据）。
2. 若 Web 设置页当前打开，`on_provider_quota_toggled(False)` 同步 `bridge._preferences`、关闭登录弹窗并推送 `{quotaEnabled: false, providerQuotas: {}}`；若从插件配置页关闭，下次重开缓存的 Web 设置页时由 `prepare_reopen()` + `sync_full_state()` 移除额度区块。
3. 在途 worker 返回后因代次不符且开关关闭，不写缓存、不发 `providerQuotaDone`。
4. HTML 移除额度区块、清空 loading/seq/throttle 状态；若额度设置弹窗打开则关闭。

## 5. 兼容与回滚

- 偏好缺失（老版本）→ 新代码按迁移规则处理；新用户无数据默认 False。
- 回滚代码后 QSettings 里的 `preferences/provider_quota_enabled` 只是被忽略，不影响启动。
- **内存缓存与磁盘数据区分**：`provider_quota.py` 中的缓存全部为进程内内存结构（`_QUOTA_CACHE`、`_RATE_LIMITS`、`_USAGE_DATASET_CACHE`），关闭插件即清空；磁盘上只有三类数据（`provider_quotas.json`、`quota_vault/quota_cookies.v1.json`、`quota_browser_profiles/`），关闭插件时保留不删、位置不变（删除提供商或用户在插件配置页手动清除时才清理）。
- 插件为内置、不可卸载；关闭不等于删除数据。

## 6. 测试计划

### 6.1 新增 `tests/test_quota_plugin.py`

1. `quota_feature`：默认 False；`set_enabled` 往返；`reset_for_tests`。
2. `has_legacy_quota_data`：无数据 False；`provider_quotas.json` 有 budgets True；`quota_vault/quota_cookies.v1.json` 非空 True；仅空目录 False（用 monkeypatch 替换 `userdirs.path` 或临时 home）。
3. 偏好往返与迁移不覆写：`Preferences().provider_quota_enabled is False`；`save_preferences`/`load_preferences` 保留 True/False；`_apply_stored_preferences` 缺失字段 + 有旧数据 → True 并落盘；已有显式 False 时不迁移；**QSettings 为空 + 有旧数据迁移时（分别覆盖 `seed=True` 与 `seed=False`），其他项目偏好不被默认值覆盖**。
4. 插件注册与插件中心交互：`list_plugins()` 含 `provider-quota`；`get_plugin("provider-quota")` 非空；`can_uninstall` 为 False；`is_enabled(window)` 跟随偏好；`set_enabled` 写偏好并同步 `quota_feature.is_enabled()`；**在 `PluginsPage` 真实点击 `pluginSwitch_provider-quota` 切换开关（而不只是直接调 `set_enabled`）**。
5. 桥接门禁与零开销关闭态：偏好 False 时 `build_initial_state()["quotaEnabled"] is False`、`providerQuotas == {}`；**关闭状态下 `build_initial_state()` 不调用 `_usage_projects_for_quota()`、不导入 `provider_quota`（用 `monkeypatch` 计数验证）**；`refreshProviderQuota` / `refreshAllProviderQuotas` 不调用 `query_provider_quota`；`saveProviderQuotaConfig`、`openQuotaConsole`、`openQuotaLogin`、`clearQuotaLogin` 返回 `ok:false` 且错误文案正确。
6. 延迟导入与删除例外：在子进程中断言 `import codepulse.desktop.settings.desktop_settings_web` 后 `"codepulse.provider_quota" not in sys.modules`；再 `quota_feature.set_enabled(True)` 后调用状态构建才会导入；**关闭状态下调用 `deleteProvider` 仍通过函数内延迟导入无条件清理该提供商的 Cookie、浏览器 profile、预算与自定义接口**。
7. LLM 钩子：`record_stream_headers_if_enabled` 关闭时返回且不导入 `provider_quota`；开启时调用 `record_stream_response_headers`（monkeypatch 记录参数）。
8. 切换热更新与快照同步：`on_provider_quota_toggled` 同步更新 `bridge._preferences`（断言 `bridge.current_preferences().provider_quota_enabled == window.preferences.provider_quota_enabled`），并触发 `externalStateSync`（断言包含 `quotaEnabled` 与 `providerQuotas`）。
9. 配置页与缓存 Web 设置页重开：`build_config_page(builder)` 返回 `_plugin_id == "provider-quota"` 的页面；开关调用同步函数；关闭时「刷新」禁用；**在插件配置页切换开关后，重开已缓存的 Web 设置页能通过 `prepare_reopen` + `sync_full_state` 看到新区块或已移除**。
10. 在途 worker：开启状态发起慢查询 → 关闭插件 → 断言不 emit `providerQuotaDone`（可复用 `test_spawn_quota_query_drops_signal_after_invalidation` 的方式）。
11. `clear_all_provider_quota_settings()`：清空 `budgets` 和 `customEndpoints` 两个键同时保留文件及无关 schema 字段，并清空内存缓存。

### 6.2 需要调整的现有测试

- `tests/test_builtin_plugins.py:19`：`{plugin.key for plugin in installed_plugins()} == {'transparent-theme'}` 改为包含 `'provider-quota'`。
- `tests/test_settings_web.py:1685` `test_account_page_renders_provider_quota_panel_and_updates_in_place`：打开设置前启用偏好，例如：
  ```python
  from dataclasses import replace
  window._apply_settings(
      replace(window.preferences, provider_quota_enabled=True),
      changed_fields={"provider_quota_enabled"}, announce=False,
  )
  ```
  其余断言不变（`providerQuotaDone.emit("q_test", ...)` 仍被接受，因为无同 pid 在途 seq）。
- 检查 `tests/test_plugin_registry.py`：使用 `reset_registry(discovered=True)`，内置插件不在其中，预期无需改；跑一遍确认。
- `tests/test_preferences.py`：补字段往返断言。
- `tests/test_agent_plugin_system.py`：确认没有对插件总数/卡片数的硬编码断言；如有则把内置 `provider-quota` 计入。

### 6.3 回归命令

```bash
./.venv/Scripts/python.exe -m pytest tests/test_quota_plugin.py tests/test_provider_quota.py tests/test_provider_quota_cookie.py tests/test_provider_quota_audit_fixes.py tests/test_preferences.py tests/test_settings_web.py tests/test_builtin_plugins.py tests/test_plugin_registry.py tests/test_agent_plugin_system.py -q --basetemp=C:/cp_t/b8xx -p no:cacheprovider
```

串行执行，`basetemp` 每次换新目录。

## 7. 建议实施顺序

1. **阶段 A**：`quota_feature.py` + `preferences.py` 字段 + `_apply_stored_preferences` 迁移 + 测试。此时无行为变化。
2. **阶段 B**：`builtin_quota.py`（含配置页与同步函数）+ `registry.py` 注册 + 调整插件测试。
3. **阶段 C**：`desktop_settings_web.py` 延迟导入、开关门禁、状态注入、`push_external_quota_state`、`on_provider_quota_toggled`、worker 检查。
4. **阶段 D**：`settings_panel.html` 条件渲染、自动刷新、事件防御、外部补丁联动。
5. **阶段 E**：三处 LLM provider 钩子替换、文档、全量回归。

## 8. 风险与注意点

- **并行改动**：额度文件 17:21-17:28 仍在被修改，动手前先看 `git diff` / `git status`，避免覆盖审查修复；本方案引用的行号需重新定位。
- **偏好迁移位置**：不要在 `preferences_from_mapping` 里判断缺失（桌面端逐字段传入时永远有 key），必须在 `_apply_stored_preferences` 的 `present` 上判断。
- **测试基线**：现有测试默认 `provider_quota_enabled=False` 后，任何依赖额度面板默认显示的测试都要显式开启。
- **重导入约束**：`quota_feature` 不能顶层导入 `provider_quota*`，`builtin_quota` 对 `provider_quota` 的导入放在函数内。
- **内存缓存与磁盘数据**：进程内内存缓存（`_QUOTA_CACHE` / `_RATE_LIMITS` / `_USAGE_DATASET_CACHE`）关闭即清并递增代次；磁盘三类数据（`provider_quotas.json`、`quota_vault/quota_cookies.v1.json`、`quota_browser_profiles/`）保留不删（仅删除提供商或插件配置页手动清理时删除）；重新开启后首次查询重新拉取。
- **插件配置页与缓存设置页生命周期**：热更新仅在 Web 设置页当前已打开时生效；打开插件配置页时会先关闭 Web 设置页（`desktop_plugins.py:665-675`），切换开关后由下次重开时的 `prepare_reopen()` + `sync_full_state()`（`desktop_glass_account.py:292-302`、`desktop_settings_web.py:646-664`）完成状态同步，相关路径需由测试锁住防止后续改缓存复用逻辑时回退。
- **弹窗清理**：关闭时除前端 `closeModal()` 外，后端也要关闭 `_open_quota_dialogs` 中的登录弹窗，避免遗留 WebEngine 窗口。
- **插件中心计数**：`PluginCatalog` 的「N 个插件」与空状态测试会受新增内置卡片影响，阶段 B 跑插件相关测试确认。
