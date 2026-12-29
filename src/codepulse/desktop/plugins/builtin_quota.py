"""Built-in optional desktop plugin: provider quota & balance viewer."""
from __future__ import annotations

from dataclasses import replace
import sys
import time
from typing import Any
from weakref import WeakValueDictionary


class _Dialogs(dict):
    """One browser profile and refresh timer per connection across windows."""


_profiles: WeakValueDictionary[str, _Dialogs] = WeakValueDictionary()


def quota_dialogs(window):
    from codepulse import userdirs

    key = str(userdirs.path("quota_browser_profiles"))
    dialogs = _profiles.get(key)
    if dialogs is None:
        dialogs = _Dialogs()
        _profiles[key] = dialogs
    existing = getattr(window, "_open_quota_dialogs", None)
    if isinstance(existing, dict) and not isinstance(existing, _Dialogs):
        for pid, dialog in existing.items():
            dialogs.setdefault(pid, dialog)
    window._open_quota_dialogs = dialogs
    return dialogs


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


def set_provider_quota_enabled(window: Any, enabled: bool) -> bool:
    """Persist ``provider_quota_enabled`` and synchronize runtime state."""
    from codepulse.quota_feature import set_enabled as set_flag

    ok = window._apply_settings(
        replace(window.preferences, provider_quota_enabled=bool(enabled)),
        changed_fields={"provider_quota_enabled"},
        announce=False,
    )
    if not ok:
        return False
    actual = bool(getattr(window.preferences, "provider_quota_enabled", False))
    set_flag(actual)
    sync_provider_quota_runtime(window, actual)
    return True


def resume_scnet_sync(window: Any) -> None:
    if not getattr(window.preferences, "provider_quota_enabled", False):
        return
    from codepulse.desktop.chat.desktop_model_selection import load_disabled_provider_ids, provider_group_id
    from codepulse.provider_quota_cookie import console_profile_for, scnet_page_snapshot

    dialogs = quota_dialogs(window)
    disabled = load_disabled_provider_ids(getattr(window, "_settings", None))
    for cfg in getattr(window, "providers", ()):
        url = str(getattr(cfg, "base_url", "")).rstrip("/")
        if url != "https://api.scnet.cn/api/llm/v1" or getattr(cfg, "untrusted", False):
            continue
        pid = provider_group_id(cfg)
        if not pid or pid in disabled:
            continue
        if pid in dialogs and not getattr(dialogs[pid], "_closing", False):
            continue
        dlg = None
        try:
            saved = scnet_page_snapshot(pid)
            if (not saved.get("pageSync") or not saved.get("resumeSync", True)
                    or saved.get("syncIssue") == "reselect"):
                continue
            from codepulse.desktop.settings.desktop_quota_login import QuotaLoginDialog

            dlg = QuotaLoginDialog(window, provider_id=pid, provider_name=cfg.display_name or cfg.name,
                                   profile_cfg=console_profile_for("", url), model=cfg.model)
            dialogs[pid] = dlg
            dlg.destroyed.connect(lambda *_, key=pid, owner=dlg:
                                  dialogs.pop(key, None) if dialogs.get(key) is owner else None)

            def notify(done_pid: str) -> None:
                bridge = getattr(getattr(window, "_settings_dialog", None), "web_bridge", None)
                if bridge is None or not getattr(bridge, "_alive", True):
                    return
                try:
                    from shiboken6 import isValid
                    if not isValid(bridge):
                        return
                except ImportError:
                    pass
                if bridge._quota_enabled():
                    group = bridge._provider_group_by_id(done_pid)
                    if group:
                        bridge._spawn_quota_query(group, force=True, req_id=f"qlogin_{int(time.time() * 1000)}")

            dlg.completed.connect(notify)
            dlg.resume_scnet()
        except Exception:
            import logging
            logging.getLogger(__name__).warning("SCNet 后台同步启动失败", exc_info=True)
            if dlg is not None and dialogs.get(pid) is dlg:
                dialogs.pop(pid)
                _close_dialog(dlg)


def _close_dialog(dlg):
    try:
        dlg._finalize_close()
        dlg.close()
    except RuntimeError:
        pass  # Qt may already have destroyed the parent window.


def sync_provider_quota_runtime(window: Any, enabled: bool) -> None:
    """Synchronize process flag, in-memory quota caches, and any open Web settings dialog."""
    from codepulse.quota_feature import set_enabled as set_flag

    set_flag(bool(enabled))
    if not enabled:
        dialogs = quota_dialogs(window)
        for pid in list(dialogs):
            dlg = dialogs.pop(pid, None)
            if dlg is not None:
                _close_dialog(dlg)
    # Only import provider_quota when enabling or when it was already loaded;
    # disabling clears in-memory caches/generation without touching disk assets.
    if enabled or "codepulse.provider_quota" in sys.modules:
        from codepulse.provider_quota import invalidate_quota_cache

        invalidate_quota_cache(None)

    # Hot-update applies when the Web settings page is currently open; when toggled
    # from the native Qt plugin config page, returning to a cached Web settings page
    # refreshes via prepare_reopen() + sync_full_state().
    dialog = getattr(window, "_settings_dialog", None)
    bridge = getattr(dialog, "web_bridge", None) if dialog is not None else None
    if bridge is not None and hasattr(bridge, "on_provider_quota_toggled"):
        bridge.on_provider_quota_toggled(bool(enabled))
    if enabled:
        resume_scnet_sync(window)


def clear_all_quota_logins(window: Any) -> int:
    """Clear all saved web-console Cookies and browser profiles (keeps provider configs)."""
    from codepulse.provider_quota import invalidate_quota_cache
    from codepulse.provider_quota_cookie import (
        clear_all_browser_profiles,
        clear_provider_browser_profile,
        clear_provider_cookies,
        list_cookie_meta,
    )

    dialog = getattr(window, "_settings_dialog", None)
    bridge = getattr(dialog, "web_bridge", None) if dialog is not None else None
    # Startup can create hidden dialogs before the first settings bridge exists.
    quota_dialogs(window)
    for owner in (bridge, window):
        open_dialogs = getattr(owner, "_open_quota_dialogs", None)
        if not isinstance(open_dialogs, dict):
            continue
        for open_pid in list(open_dialogs):
            if owner is bridge and hasattr(bridge, "_close_quota_login_dialog"):
                bridge._close_quota_login_dialog(open_pid, clear_profile=True)
                continue
            dlg = open_dialogs.pop(open_pid, None)
            if dlg is not None:
                try:
                    dlg._clear_profile_on_close = True
                    dlg._finalize_close()
                    dlg.close()
                except RuntimeError:
                    pass  # Already destroyed.

    metas = list_cookie_meta()
    count = 0
    for pid in list(metas.keys()):
        removed_c = clear_provider_cookies(pid)
        removed_p = clear_provider_browser_profile(pid)
        if removed_c or removed_p:
            count += 1
    count += clear_all_browser_profiles()
    invalidate_quota_cache(None)
    if bridge is not None and hasattr(bridge, "push_external_quota_state"):
        bridge.push_external_quota_state()
    return count


def reset_all_quota_configs(window: Any) -> bool:
    """Clear all saved budgets and custom endpoints while preserving provider_quotas.json."""
    from codepulse.provider_quota import clear_all_provider_quota_settings

    changed = clear_all_provider_quota_settings()
    dialog = getattr(window, "_settings_dialog", None)
    bridge = getattr(dialog, "web_bridge", None) if dialog is not None else None
    if bridge is not None and hasattr(bridge, "push_external_quota_state"):
        bridge.push_external_quota_state()
    return changed


def build_provider_quota_page(builder: Any) -> Any:
    """Build the native Qt plugin configuration page for ``provider-quota``."""
    from PySide6.QtCore import QSignalBlocker, Qt
    from PySide6.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QVBoxLayout

    from codepulse.desktop.automation.desktop_automation_ui import scroll_page
    from codepulse.desktop.desktop_glass import button
    from codepulse.desktop.settings.desktop_settings_style import finish_surface
    from codepulse.desktop.settings.desktop_settings_widgets import SettingRow, SettingsSwitch
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme.desktop_typography import ui_px
    from codepulse.desktop.theme.desktop_ui import ui_font

    w = builder.app_window
    root = QDialog(w.main_panel, Qt.WindowType.Widget)
    root.setWindowFlags(Qt.WindowType.Widget)
    root.setObjectName("settingsPage")
    root._plugin_id = ProviderQuotaPlugin.key
    root._plugin_title = ProviderQuotaPlugin.title
    root.setWindowTitle(f"CodePulse · {ProviderQuotaPlugin.title}")

    outer = QVBoxLayout(root)
    outer.setContentsMargins(ui_px(24), ui_px(20), ui_px(24), ui_px(20))
    header = QHBoxLayout()
    header.addWidget(button("返回插件", root.reject, "pluginBack"))
    title = QLabel(f"{ProviderQuotaPlugin.title}  v{ProviderQuotaPlugin.version}")
    title.setProperty("settingsPageHeading", True)
    title.setProperty("settingsWeight", 700)
    title.setProperty("preserveTypography", True)
    title.setFont(ui_font(21, 700))
    theme.style_widget(title, "font-size:21px; font-weight:700; color:@ink;")
    header.addWidget(title)
    header.addStretch()
    outer.addLayout(header)

    scroll, body = scroll_page()
    content = QVBoxLayout(body)
    content.setContentsMargins(ui_px(24), ui_px(20), ui_px(24), ui_px(20))
    content.setSpacing(ui_px(18))
    outer.addWidget(scroll, 1)

    def section(heading_text: str) -> QVBoxLayout:
        card = QFrame(objectName="preferenceSection")
        card.setProperty("settingsSectionCard", True)
        box = QVBoxLayout(card)
        box.setContentsMargins(ui_px(18), ui_px(18), ui_px(18), ui_px(18))
        box.setSpacing(ui_px(10))
        lbl = QLabel(heading_text)
        lbl.setProperty("settingsSectionHeading", True)
        lbl.setProperty("settingsWeight", 700)
        lbl.setProperty("preserveTypography", True)
        lbl.setFont(ui_font(14, 700))
        theme.style_widget(lbl, "font-size:14px; font-weight:700; color:@ink;")
        box.addWidget(lbl)
        content.addWidget(card)
        return box

    def info_label(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setProperty("preserveTypography", True)
        lbl.setFont(ui_font(13, 400))
        theme.style_widget(lbl, "font-size:13px; font-weight:400; color:@ink;")
        return lbl

    status_lbl = info_label("")
    status_policy = status_lbl.sizePolicy()
    status_policy.setRetainSizeWhenHidden(True)
    status_lbl.setSizePolicy(status_policy)
    status_lbl.hide()

    # Section 1: Enable switch
    enable_sec = section("启用")
    sw = SettingsSwitch()
    sw.setObjectName("quotaPluginSwitch")
    initial_enabled = bool(getattr(getattr(w, "preferences", None), "provider_quota_enabled", False))
    sw.setChecked(initial_enabled)
    enable_sec.addWidget(
        SettingRow(
            "启用提供商额度",
            sw,
            "开启后将在「设置 → 账号与资料」中显示各模型提供商的余额、本地预算与控制台快捷入口。",
        )
    )
    enable_sec.addWidget(status_lbl)

    # Section 2: Privacy & behavior notes
    notes_sec = section("说明与隐私")
    notes_sec.addWidget(
        info_label(
            "• 先核对账号、币种和时间。密钥限额、套餐余量和速率窗口各自独立，代金券可能限制适用模型。\n"
            "• 本地预算只统计已收集的项目记录。Token 估算按所示模型参考价计算，实际费用请在控制台核对。\n"
            "• 默认仅在开启并查看/刷新时访问各提供商余额接口或控制台，不做通用后台定时轮询；显式开启「页面同步」的提供商（如 SCNet）会在插件开启期间按分钟（调用后 12 秒）低频刷新对应控制台页面，可随时点击「停止」或关闭插件取消。\n"
            "• 控制台登录 Cookie 使用本机密钥环（DPAPI + AES-256-GCM）加密存储，永不暴露给前端脚本。\n"
            "• 关闭插件会立即清空进程内额度缓存与限流快照，但保留磁盘上的预算、自定义接口、Cookie 与浏览器 profile，重新开启后可直接复用。"
        )
    )

    # Section 3: Actions
    actions_sec = section("操作")

    def _open_quota_panel() -> None:
        if not bool(getattr(getattr(w, "preferences", None), "provider_quota_enabled", False)):
            return
        w._plugin_return = False
        w._close_settings_page()
        w.open_settings("account")

    def _refresh_all_quotas() -> None:
        if not bool(getattr(getattr(w, "preferences", None), "provider_quota_enabled", False)):
            return
        dialog = getattr(w, "_settings_dialog", None)
        bridge = getattr(dialog, "web_bridge", None) if dialog is not None else None
        if bridge is not None and hasattr(bridge, "refreshAllProviderQuotas"):
            bridge.refreshAllProviderQuotas(True, f"qcfg_{int(time.time() * 1000)}")
            status_lbl.setText("已触发全部提供商额度刷新。")
            status_lbl.show()
            return
        _open_quota_panel()

    def _clear_logins() -> None:
        reply = QMessageBox.question(
            w,
            "清除全部登录态",
            "确定要清除所有提供商保存的控制台登录 Cookie 与内置浏览器 profile 吗？\n此操作不会影响模型配置和 API Key。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        removed = clear_all_quota_logins(w)
        status_lbl.setText(f"已清除 {removed} 个提供商的保存登录态。" if removed else "当前没有已保存的控制台登录态。")
        status_lbl.show()

    def _reset_configs() -> None:
        reply = QMessageBox.question(
            w,
            "重置额度配置",
            "确定要清空所有提供商的本地预算与自定义余额接口配置吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        changed = reset_all_quota_configs(w)
        status_lbl.setText("已清空全部本地预算与自定义余额接口配置。" if changed else "当前没有可清空的额度配置。")
        status_lbl.show()

    open_btn = button("打开额度面板", _open_quota_panel, "quotaPluginOpenPanel")
    refresh_btn = button("刷新全部额度", _refresh_all_quotas, "quotaPluginRefreshAll")
    clear_login_btn = button("清除全部登录态", _clear_logins, "quotaPluginClearLogins")
    reset_cfg_btn = button("重置额度配置", _reset_configs, "quotaPluginResetConfigs")

    def _sync_action_enabled(on: bool) -> None:
        open_btn.setEnabled(bool(on))
        refresh_btn.setEnabled(bool(on))

    _sync_action_enabled(initial_enabled)

    def _on_toggled(checked: bool) -> None:
        ok = set_provider_quota_enabled(w, bool(checked))
        if not ok:
            with QSignalBlocker(sw):
                sw.setChecked(not checked)
            status_lbl.setText("切换提供商额度插件状态失败，请稍后重试。")
            status_lbl.show()
            return
        actual = bool(getattr(getattr(w, "preferences", None), "provider_quota_enabled", False))
        _sync_action_enabled(actual)
        status_lbl.hide()

    sw.toggled.connect(_on_toggled)

    actions_sec.addWidget(SettingRow("查看余额面板", open_btn, "跳转到「设置 → 账号与资料」的提供商额度区块。"))
    actions_sec.addWidget(SettingRow("刷新额度", refresh_btn, "立即重新查询已启用提供商的余额信息。"))
    actions_sec.addWidget(SettingRow("清理登录态", clear_login_btn, "删除全部加密 Cookie、自动捕捉配方与独立浏览器 profile。"))
    actions_sec.addWidget(SettingRow("重置配置", reset_cfg_btn, "清空所有本地预算与自定义余额接口设置。"))
    content.addStretch()

    finish_surface(root)
    return root
