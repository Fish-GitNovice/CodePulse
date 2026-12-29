"""Adapters bridging disk-installed manifest plugins (`PluginStore`) into DesktopPlugin."""
from __future__ import annotations

import logging
from typing import Any

from codepulse.desktop.plugins.contracts import ThemePaletteOverlay
from codepulse.plugins.store import InstalledPlugin, PluginStore

log = logging.getLogger(__name__)


def _refresh_window_mcp(window: Any, affected_mcp_names: tuple[str, ...] = ()) -> None:
    """Clear stale MCP status badges and evict idle pooled MCP connections."""
    try:
        from codepulse.desktop.settings.desktop_mcp import refresh_window_mcp

        refresh_window_mcp(window, affected_mcp_names)
    except Exception:  # noqa: BLE001
        log.debug("清理插件变更后的 MCP 连接池失败", exc_info=True)


def reload_window_runtime(window: Any, *, affected_mcp_names: tuple[str, ...] = ()) -> None:
    """Hot-reload skills, subagents, hooks, MCP pool, and active theme overlay on *window*."""
    if window is None:
        return
    runtime_setup = getattr(window, "_runtime_setup", None) or getattr(window, "runtime_setup", None)
    if runtime_setup is not None:
        try:
            if hasattr(runtime_setup, "refresh_skills"):
                runtime_setup.refresh_skills()
        except Exception:  # noqa: BLE001
            log.debug("插件变更后刷新 Skills 失败", exc_info=True)
        try:
            project = getattr(window, "project", None)
            backend = getattr(window, "project_backend", None)
            if project is not None and backend is not None:
                from codepulse.subagent.catalog import load_catalog_with_pending

                fresh_catalog, _pending = load_catalog_with_pending(project)
                backend.catalog = fresh_catalog
                if hasattr(backend, "agent_tool") and backend.agent_tool is not None:
                    backend.agent_tool.catalog = fresh_catalog
                window.subagent_catalog = fresh_catalog
            elif hasattr(runtime_setup, "_setup_subagents"):
                runtime_setup._setup_subagents()
        except Exception:  # noqa: BLE001
            log.debug("插件变更后刷新 Subagents 失败", exc_info=True)
        try:
            if hasattr(runtime_setup, "_load_session_hooks"):
                engine, pending = runtime_setup._load_session_hooks()
                window.hook_engine = engine
                window.pending_hook_rules = pending
                ctx_rt = getattr(window, "context_runtime", None)
                if ctx_rt is not None:
                    ctx_rt.hook_engine = engine
        except Exception:  # noqa: BLE001
            log.debug("插件变更后刷新 Hooks 失败", exc_info=True)
    _refresh_window_mcp(window, affected_mcp_names=affected_mcp_names)
    overview = getattr(window, "overview_store", None)
    if overview is not None and hasattr(overview, "on_session_changed"):
        try:
            overview.on_session_changed()
        except Exception:  # noqa: BLE001
            log.debug("插件变更后刷新概览计数失败", exc_info=True)
    sync_declarative_theme_for_window(window)


def sync_declarative_theme_for_window(window: Any) -> None:
    """Apply the active declarative theme overlay (or restore base/entry-point theme)."""
    from codepulse.desktop.plugins.registry import sync_active_theme_overlay
    from codepulse.desktop.shell import desktop_visual_shell as visual_shell
    from codepulse.desktop.theme import desktop_theme as theme

    active_manifest_theme = sync_active_theme_overlay(window)
    prefs = getattr(window, "preferences", None)
    base_theme = getattr(prefs, "theme", theme.DEFAULT_THEME)
    if active_manifest_theme is not None and not visual_shell.is_lightweight_shell(host=window):
        theme.set_animation_theme(True)
        if hasattr(window, "apply_theme"):
            window.apply_theme(base_theme)
        window.update()
        return

    # No declarative theme active: fall back to standard visual_shell sync.
    if hasattr(window, "preferences"):
        visual_shell.sync_visual_effects(window)
        if not getattr(window, "_wallpaper_effects_active", False):
            if theme.set_animation_theme(False) and hasattr(window, "apply_theme"):
                window.apply_theme(base_theme)
        elif hasattr(window, "apply_theme"):
            window.apply_theme(base_theme)


class ManifestDesktopPlugin:
    """Wraps a user-installed `InstalledPlugin` for the desktop Plugins catalog."""

    can_uninstall = True

    def __init__(self, installed: InstalledPlugin, store: PluginStore | None = None) -> None:
        self.installed = installed
        self.store = store or PluginStore()
        self.key = installed.manifest.id
        self.title = installed.manifest.name
        self.description = installed.manifest.description or "通过 plugin.json 安装的扩展插件。"
        self.action = "查看详情"
        self.category = installed.manifest.category
        self.version = installed.manifest.version
        self.author = installed.manifest.author
        self.capabilities = installed.inspection.capability_tags()

    def is_enabled(self, window: Any) -> bool:
        return self.store.is_enabled(self.key)

    def set_enabled(self, window: Any, enabled: bool) -> bool:
        current = self.store.get(self.key)
        if not current:
            return False
        if enabled and not current.trusted:
            from PySide6.QtWidgets import QMessageBox
            from codepulse.desktop.settings.desktop_plugins import _format_install_confirmation
            prompt = _format_install_confirmation(current.inspection, current.source, is_update=True)
            if QMessageBox.question(
                window, "重新确认插件内容", "插件内容已变化或尚未确认。\n" + prompt,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return False
        try:
            ok = self.store.set_enabled(self.key, bool(enabled), expected=current.fingerprint)
        except (ValueError, OSError):
            log.warning("无法更新插件状态", exc_info=True)
            return False
        if ok:
            from codepulse.desktop.plugins.registry import reload_manifest_plugins

            reload_manifest_plugins()
            reload_window_runtime(window, affected_mcp_names=self.installed.inspection.mcp_names)
        return ok

    def build_config_page(self, builder: Any) -> Any:
        return _build_manifest_plugin_page(builder, self)


class ManifestThemePlugin(ManifestDesktopPlugin):
    """Manifest plugin declaring a zero-code `theme.json` palette/wallpaper bundle."""

    def palette_overlay(self) -> ThemePaletteOverlay | None:
        spec = self.installed.load_theme()
        if spec is None:
            return None
        return ThemePaletteOverlay(
            light=spec.light,
            dark=spec.dark,
            wash_alpha=spec.wash_alpha,
            token_alpha=spec.token_alpha,
            glass_bg_light=spec.glass_bg_light,
            glass_bg_dark=spec.glass_bg_dark,
        )

    def create_boot_splash(self, settings: Any) -> Any:
        return None

    def effective_background(self, window: Any, stored: dict[str, Any]) -> dict[str, Any]:
        if not self.is_enabled(window):
            return stored
        spec = self.installed.load_theme()
        if spec is None or spec.wallpaper is None or not spec.wallpaper.is_file():
            return stored
        return {
            **stored,
            "background_image_path": str(spec.wallpaper),
            "background_image_name": self.title,
        }

    def paint_background_shade(self, window: Any, painter: Any, bounds: Any) -> bool:
        return False

    def sync_window(self, window: Any) -> None:
        if self.is_enabled(window):
            from codepulse.desktop.theme import desktop_theme as theme

            overlay = self.palette_overlay()
            if overlay is not None:
                theme.register_palette_overlay(overlay)
                theme.set_animation_theme(True)

    def teardown_window(self, window: Any) -> None:
        pass


def adapt_installed_plugin(installed: InstalledPlugin, store: PluginStore | None = None) -> ManifestDesktopPlugin:
    if installed.inspection.has_theme:
        return ManifestThemePlugin(installed, store=store)
    return ManifestDesktopPlugin(installed, store=store)


def _build_manifest_plugin_page(builder: Any, plugin: ManifestDesktopPlugin):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QVBoxLayout

    from codepulse.desktop.automation.desktop_automation_ui import scroll_page
    from codepulse.desktop.desktop_glass import button
    from codepulse.desktop.settings.desktop_settings_style import finish_surface
    from codepulse.desktop.settings.desktop_settings_widgets import SettingRow, SettingsSwitch
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme.desktop_typography import ui_px
    from codepulse.desktop.theme.desktop_ui import ui_font

    w = builder.app_window
    installed = plugin.store.get(plugin.key) or plugin.installed
    manifest = installed.manifest
    inspection = installed.inspection

    root = QDialog(w.main_panel, Qt.WindowType.Widget)
    root.setWindowFlags(Qt.WindowType.Widget)
    root.setObjectName("settingsPage")
    root._plugin_id = plugin.key
    root._plugin_title = plugin.title
    root.setWindowTitle(f"CodePulse · {plugin.title}")

    outer = QVBoxLayout(root)
    outer.setContentsMargins(ui_px(24), ui_px(20), ui_px(24), ui_px(20))
    header = QHBoxLayout()
    header.addWidget(button("返回插件", root.reject, "pluginBack"))
    title = QLabel(f"{manifest.name}  v{manifest.version}")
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

    overview = section("基本信息")
    sw = SettingsSwitch()
    sw.setObjectName(f"manifestPluginSwitch_{plugin.key}")
    sw.setChecked(plugin.is_enabled(w))
    sw.toggled.connect(lambda checked: plugin.set_enabled(w, checked))
    overview.addWidget(SettingRow("启用此插件", sw, "关闭后，此插件包含的技能、子 Agent、Hooks、MCP 与主题将一并停用。"))
    overview.addWidget(info_label(f"插件 ID：{manifest.id}   ·   分类：{manifest.category}   ·   作者：{manifest.author or '未知'}"))
    if manifest.description:
        overview.addWidget(info_label(manifest.description))
    if installed.source:
        overview.addWidget(info_label(f"安装来源：{installed.source}"))
    overview.addWidget(info_label(f"安装位置：{installed.root}"))

    components = section("包含的能力组件")
    lines: list[str] = []
    if inspection.skill_names:
        lines.append("• 技能（Skills）：" + "、".join(f"/{s}" for s in inspection.skill_names))
    if inspection.agent_names:
        lines.append("• 子 Agent：" + "、".join(inspection.agent_names))
    if inspection.mcp_names:
        lines.append("• MCP 服务：" + "、".join(inspection.mcp_names))
    if inspection.hook_count:
        lines.append(f"• Hooks 自动化规则：{inspection.hook_count} 条")
    if inspection.has_theme:
        lines.append("• 声明式外观主题（theme.json）：零代码配色覆盖")
    components.addWidget(info_label("\n".join(lines) if lines else "该插件未声明额外组件。"))

    if inspection.risk_warnings:
        risk_box = section("安全与外部执行说明")
        risk_box.addWidget(info_label("\n".join(f"• {msg}" for msg in inspection.risk_warnings)))

    manage = section("管理")

    def _uninstall():
        reply = QMessageBox.question(
            w,
            "卸载插件",
            f"确定要卸载插件「{manifest.name}」吗？\n它的所有文件将从本机插件目录移除。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if plugin.store.uninstall(plugin.key):
            from codepulse.desktop.plugins.registry import reload_manifest_plugins

            reload_manifest_plugins()
            reload_window_runtime(w, affected_mcp_names=inspection.mcp_names)
            root.reject()

    uninstall_btn = button("卸载此插件", _uninstall, f"pluginUninstallDetail_{plugin.key}")
    manage.addWidget(SettingRow("移除插件", uninstall_btn, "从本机插件目录彻底删除，并立即停用其所有组件。"))
    content.addStretch()

    finish_surface(root)
    return root
