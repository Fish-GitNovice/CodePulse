"""Plugin management page: installed plugins, async marketplace, zip/URL install, updates, and uninstall."""
from __future__ import annotations

from dataclasses import dataclass
import logging

from PySide6.QtCore import QSignalBlocker, QThread, QTimer, Signal
from PySide6.QtGui import QPainter
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from codepulse.desktop.plugins.manifest_adapter import reload_window_runtime
from codepulse.desktop.plugins.registry import (
    get_plugin,
    list_plugins,
    reload_manifest_plugins,
)
from codepulse.desktop.settings.desktop_plugin_catalog import PluginCatalog
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.theme.desktop_scaling import (
    hold_typography,
    mark_deferred_typography,
    sync_deferred_typography_on_show,
)
from codepulse.glass.surface import window_corner_radius, window_surface_path
from codepulse.plugins.installer import (
    MAX_DOWNLOAD_BYTES,
    PluginInstallError,
    download_bytes,
    inspect_archive_bytes,
    install_from_bytes,
)
from codepulse.plugins.marketplace import (
    MarketplaceEntry,
    check_marketplace_entry,
    check_marketplace_trust,
    configured_registry_urls,
    fetch_all_registries,
    fetch_marketplace_index,
)
from codepulse.plugins.store import PluginStore

log = logging.getLogger(__name__)
_DETACHED_PLUGIN_TASKS: set[QThread] = set()


@dataclass(frozen=True)
class BuiltinPlugin:
    """Descriptor compatibility helper for plugin catalog items."""

    key: str
    title: str
    description: str
    action: str
    category: str = "外观与体验"


class _AsyncPluginTask(QThread):
    """Run blocking network download/inspection off the GUI thread."""

    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            result = self._fn()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc) or type(exc).__name__)
            return
        self.succeeded.emit(result)


def installed_plugins():
    """Return currently registered desktop plugins (entry-point + user manifest plugins)."""
    return list_plugins()


def _format_install_confirmation(inspection, source_label: str, *, is_update: bool = False) -> str:
    m = inspection.manifest
    verb = "更新" if is_update else "安装"
    lines = [
        f"操作：{verb}插件",
        f"名称：{m.name}（v{m.version}）",
        f"ID：{m.id}",
        f"来源：{source_label}",
        "已用本地公钥验证发布者签名。" if inspection.publisher_verified else "未验证发布者身份，请核对来源。",
    ]
    if m.author:
        lines.append(f"作者：{m.author}")
    if m.description:
        lines.append(f"简介：{m.description}")
    caps = inspection.capability_tags()
    lines.append("包含组件：" + ("、".join(caps) if caps else "无额外声明组件"))
    if inspection.risk_warnings:
        lines.append("")
        lines.append("安全提醒（该插件包含外部命令或网络请求）：")
        for warn in inspection.risk_warnings:
            lines.append(f"  • {warn}")
        lines.append("")
        lines.append(f"请仅在信任来源时确认{verb}。")
    else:
        lines.append("")
        lines.append("安全检查：纯配置/声明式插件，不包含本机可执行命令。")
    return "\n".join(lines)


class _RegistryManagerDialog(QDialog):
    """Manage subscribed remote `marketplace.json` registry URLs (add, refresh, remove)."""

    def __init__(self, store: PluginStore, on_add, on_remove, on_refresh, parent=None):
        super().__init__(parent)
        self.store = store
        self._on_add = on_add
        self._on_remove = on_remove
        self._on_refresh = on_refresh
        self.setWindowTitle("插件市场源管理")
        self.setMinimumWidth(ui_px(520))

        layout = QVBoxLayout(self)
        layout.setSpacing(ui_px(12))
        hint = QLabel("订阅远程 marketplace.json 地址（如 GitHub Raw URL），发现并一键更新社区插件。")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        add_row = QHBoxLayout()
        add_row.setSpacing(ui_px(8))
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("https://raw.githubusercontent.com/.../marketplace.json")
        add_btn = QPushButton("添加并拉取")
        add_btn.clicked.connect(self._handle_add)
        add_row.addWidget(self.url_input, 1)
        add_row.addWidget(add_btn)
        layout.addLayout(add_row)

        self.list_widget = QListWidget()
        self.list_widget.setMinimumHeight(ui_px(140))
        layout.addWidget(self.list_widget)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(ui_px(8))
        remove_btn = QPushButton("移除选中")
        remove_btn.clicked.connect(self._handle_remove)
        refresh_btn = QPushButton("刷新全部市场源")
        refresh_btn.clicked.connect(self._handle_refresh)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(remove_btn)
        btn_row.addWidget(refresh_btn)
        btn_row.addStretch()
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)
        self._reload_list()

    def _reload_list(self):
        self.list_widget.clear()
        for url in configured_registry_urls(self.store):
            self.list_widget.addItem(url)

    def _handle_add(self):
        url = self.url_input.text().strip()
        if not url:
            return
        self.url_input.clear()
        self._on_add(url)
        self._reload_list()

    def _handle_remove(self):
        item = self.list_widget.currentItem()
        if item is None:
            return
        self._on_remove(item.text())
        self._reload_list()

    def _handle_refresh(self):
        self._on_refresh()
        self.accept()


class PluginsPage(QWidget):
    def paintEvent(self, event):
        if theme.animation_enabled():
            return
        bg = theme.token_color("canvas" if theme.is_dark() else "page")
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            painter.fillPath(window_surface_path(self), bg)

    @property
    def store(self) -> PluginStore:
        return PluginStore()

    def __init__(self, window):
        super().__init__(window)
        self.host = window
        self.setObjectName("pluginsPage")
        self.setProperty("_codepulseDeferredTheme", True)
        self._rendered_theme_key = None
        self._refreshing_theme = False
        self._skip_next_show_refresh = True
        self._remote_market_entries: list[MarketplaceEntry] = []
        self._registries_synced = False
        self._tasks: list[_AsyncPluginTask] = []
        self._closed = False
        with hold_typography(self, fonts=False):
            outer = QVBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)
            self._plugins = installed_plugins()
            self.catalog = PluginCatalog(
                self._plugins,
                self.configure,
                self.toggle,
                self,
                uninstall=self.uninstall_plugin,
                market_entries=self._all_market_entries(),
                install_market=self.install_market_entry,
                import_zip=self.import_local_zip,
                install_url=self.install_remote_url,
                add_registry=self.manage_marketplace_registry,
                on_refresh=self.refresh_all,
            )
            self.catalog.market_tab.toggled.connect(self._on_market_tab_toggled)
            outer.addWidget(self.catalog)
            self.controls = self.catalog.controls
            self.error = self.catalog.error
            self.timer = QTimer(self)
            self.timer.setInterval(1000)
            self.timer.timeout.connect(self.refresh)
            self.refresh()
            self._rendered_theme_key = (theme.is_dark(), theme.overlay_revision())
        mark_deferred_typography(self)

    def _run_async(self, busy_message: str, worker_fn, on_success, on_error=None):
        """Execute *worker_fn* in a QThread without blocking the GUI event loop."""
        self.error.hide()
        self.catalog.set_busy(busy_message)
        task = _AsyncPluginTask(worker_fn, self)
        self._tasks.append(task)

        def _cleanup():
            if task in self._tasks:
                self._tasks.remove(task)
            if not self._closed and not self._tasks:
                self.catalog.set_busy(None)
            task.deleteLater()

        def _handle_ok(payload):
            if self._closed:
                return
            try:
                on_success(payload)
            finally:
                if not self._tasks or all(t is task for t in self._tasks):
                    self.catalog.set_busy(None)

        def _handle_err(message):
            if self._closed:
                return
            if on_error is not None:
                on_error(message)
            else:
                self.error.setText(message)
                self.error.show()

        task.succeeded.connect(_handle_ok)
        task.failed.connect(_handle_err)
        task.finished.connect(_cleanup)
        task.start()
        return task

    def _on_market_tab_toggled(self, checked: bool):
        if checked and not self._registries_synced and configured_registry_urls(self.store):
            self._registries_synced = True
            self.refresh_remote_registries(async_mode=True)

    def _all_market_entries(self) -> tuple[MarketplaceEntry, ...]:
        return tuple(self._remote_market_entries)

    def _reload_catalog(self, *, affected_mcp_names: tuple[str, ...] = ()):
        reload_manifest_plugins()
        self._plugins = installed_plugins()
        self.catalog.set_plugins(self._plugins)
        self.controls = self.catalog.controls
        reload_window_runtime(self.host, affected_mcp_names=affected_mcp_names)
        self.refresh()
        rail = getattr(self.host, "left_rail", None)
        if rail is not None and hasattr(rail, "_refresh_badges"):
            rail._refresh_badges(force=True)

    def _refresh_theme_palette(self):
        if getattr(self, "_refreshing_theme", False):
            return
        self._refreshing_theme = True
        try:
            theme.refresh_widgets(self)
            self.catalog._refresh_theme_palette()
            self._rendered_theme_key = (theme.is_dark(), theme.overlay_revision())
            self.update()
        finally:
            self._refreshing_theme = False

    def showEvent(self, event):
        sync_deferred_typography_on_show(self)
        if getattr(self, "_rendered_theme_key", None) != (theme.is_dark(), theme.overlay_revision()):
            self._refresh_theme_palette()
        super().showEvent(event)
        if self._skip_next_show_refresh:
            self._skip_next_show_refresh = False
        else:
            self.refresh()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        self._skip_next_show_refresh = False
        super().hideEvent(event)

    def shutdown(self, timeout_ms: int = 2000):
        """Stop timer and safely wait/detach running plugin worker QThreads before widget teardown."""
        self._closed = True
        if isValid(self.timer):
            self.timer.stop()
        for task in list(self._tasks):
            if not isValid(task):
                continue
            for sig in (task.succeeded, task.failed):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
            if task.isRunning():
                task.requestInterruption()
                if not task.wait(timeout_ms) and task.isRunning():
                    task.setParent(None)
                    _DETACHED_PLUGIN_TASKS.add(task)
                    task.finished.connect(
                        lambda t=task: (_DETACHED_PLUGIN_TASKS.discard(t), t.deleteLater())
                    )
                    if task in self._tasks:
                        self._tasks.remove(task)

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    def refresh_all(self):
        reload_manifest_plugins()
        self.refresh()
        if configured_registry_urls(self.store):
            self.refresh_remote_registries(async_mode=True)

    def refresh(self):
        current = installed_plugins()
        if tuple(p.key for p in current) != tuple(p.key for p in self._plugins):
            self._plugins = current
            self.catalog.set_plugins(self._plugins)
            self.controls = self.catalog.controls
        states = {}
        for key, (switch, _status, _action) in self.controls.items():
            plugin = get_plugin(key)
            enabled = bool(plugin.is_enabled(self.host)) if plugin is not None else False
            with QSignalBlocker(switch):
                switch.setChecked(enabled)
            states[key] = enabled
        self.catalog.sync(states)

    def toggle(self, key, enabled):
        self.error.hide()
        plugin = get_plugin(key)
        if plugin is None:
            self.error.setText(f"插件未安装：{key}")
            self.error.show()
            self.refresh()
            return
        ok = plugin.set_enabled(self.host, enabled)
        self.refresh()
        if not ok or bool(plugin.is_enabled(self.host)) != bool(enabled):
            self.error.setText(self.host.status.text() or "操作失败，请重试。")
            self.error.show()

    def configure(self, key):
        open_plugin_configuration(self.host, key)

    def uninstall_plugin(self, key: str, *, confirm: bool = True) -> bool:
        self.error.hide()
        plugin = get_plugin(key)
        existing = self.store.get(key)
        mcp_names = existing.inspection.mcp_names if existing is not None else ()
        title = getattr(plugin, "title", key)
        if confirm:
            reply = QMessageBox.question(
                self.host,
                "卸载插件",
                f"确定要卸载插件「{title}」吗？\n它的所有组件与文件将从本机插件目录移除。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return False
        try:
            removed = self.store.uninstall(key)
        except Exception as exc:  # noqa: BLE001
            self.error.setText(f"卸载失败：{exc}")
            self.error.show()
            return False
        if removed:
            self._reload_catalog(affected_mcp_names=mcp_names)
            if hasattr(self.host, "_set_status"):
                self.host._set_status(f"已卸载插件「{title}」")
        return removed

    def _finish_archive_install(
        self,
        data: bytes,
        inspection,
        source: str,
        *,
        confirm: bool = True,
        fallback_name: str = "",
        market_entry: MarketplaceEntry | None = None,
    ) -> bool:
        existing = self.store.get(inspection.manifest.id)
        is_update = existing is not None
        preserve_enabled = confirm and (existing is None or existing.enabled)
        if confirm:
            detail = _format_install_confirmation(inspection, source, is_update=is_update)
            if market_entry is not None:
                status = "市场清单签名已验证。" if market_entry.registry_verified else "市场清单未配置可信公钥。"
                detail = status + "\n" + detail
            reply = QMessageBox.question(
                self.host,
                "确认更新插件" if is_update else "确认安装插件",
                detail,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return False
        try:
            if market_entry is not None and check_marketplace_trust(market_entry, data) != inspection.publisher_verified:
                raise PluginInstallError("发布者公钥已变更，请重新确认")
            installed = install_from_bytes(data, self.store, enable=preserve_enabled, source=source)
        except (PluginInstallError, OSError, ValueError) as exc:
            label = fallback_name or inspection.manifest.name
            self.error.setText(f"安装「{label}」失败：{exc}")
            self.error.show()
            return False
        mcp_names = tuple(
            sorted(set(inspection.mcp_names) | (set(existing.inspection.mcp_names) if existing is not None else set()))
        )
        self._reload_catalog(affected_mcp_names=mcp_names)
        verb = "已更新" if is_update else ("已安装并启用" if installed.enabled else "已安装，尚未启用")
        if hasattr(self.host, "_set_status"):
            self.host._set_status(f"{verb}插件「{installed.manifest.name}」v{installed.manifest.version}")
        return True

    def install_market_entry(
        self,
        entry: MarketplaceEntry,
        *,
        confirm_remote: bool = True,
        async_mode: bool = True,
    ) -> bool:
        self.error.hide()

        def _fetch():
            from codepulse.plugins.marketplace import verify_marketplace_package
            check_marketplace_entry(entry)
            data = download_bytes(entry.download_url)
            return data, verify_marketplace_package(entry, data)

        if not async_mode:
            try:
                data, inspection = _fetch()
            except (PluginInstallError, OSError, ValueError) as exc:
                self.error.setText(f"下载「{entry.name}」失败：{exc}")
                self.error.show()
                return False
            return self._finish_archive_install(
                data,
                inspection,
                entry.download_url,
                confirm=confirm_remote,
                fallback_name=entry.name,
                market_entry=entry,
            )

        self._run_async(
            f"正在后台下载「{entry.name}」并校验安全信息…",
            _fetch,
            lambda payload: self._finish_archive_install(
                payload[0],
                payload[1],
                entry.download_url,
                confirm=confirm_remote,
                fallback_name=entry.name,
                market_entry=entry,
            ),
            lambda err: (self.error.setText(f"下载「{entry.name}」失败：{err}"), self.error.show()),
        )
        return True

    def import_local_zip(self) -> bool:
        self.error.hide()
        selected, _ = QFileDialog.getOpenFileName(
            self.host,
            "选择 CodePulse 插件压缩包",
            "",
            "插件压缩包 (*.zip)",
        )
        if not selected:
            return False
        return self.install_zip_path(selected, confirm=True)

    def install_zip_path(self, zip_path: str, *, confirm: bool = True) -> bool:
        self.error.hide()
        from pathlib import Path
        try:
            path = Path(zip_path)
            if not path.is_file():
                raise PluginInstallError(f"找不到插件文件：{path}")
            if path.stat().st_size > MAX_DOWNLOAD_BYTES:
                raise PluginInstallError(f"插件包超过 {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB 大小上限")
            data = path.read_bytes()
            if len(data) > MAX_DOWNLOAD_BYTES:
                raise PluginInstallError(f"插件包超过 {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB 大小上限")
            inspection = inspect_archive_bytes(data)
        except (PluginInstallError, OSError, ValueError) as exc:
            self.error.setText(f"无法导入插件：{exc}")
            self.error.show()
            return False
        return self._finish_archive_install(
            data,
            inspection,
            f"local:{path.name}",
            confirm=confirm,
            fallback_name=inspection.manifest.name,
        )

    def install_remote_url(self) -> bool:
        self.error.hide()
        url, ok = QInputDialog.getText(
            self.host,
            "从 URL 安装插件",
            "输入插件 .zip 下载地址（支持 GitHub Release / Archive 等 http(s) 链接）：",
        )
        if not ok or not url.strip():
            return False
        return self.install_url_direct(url.strip(), confirm=True, async_mode=True)

    def install_url_direct(self, url: str, *, confirm: bool = True, async_mode: bool = True) -> bool:
        self.error.hide()

        def _fetch():
            data = download_bytes(url)
            return data, inspect_archive_bytes(data)

        if not async_mode:
            try:
                data, inspection = _fetch()
            except (PluginInstallError, OSError, ValueError) as exc:
                self.error.setText(f"从 URL 拉取插件失败：{exc}")
                self.error.show()
                return False
            return self._finish_archive_install(data, inspection, url, confirm=confirm)

        self._run_async(
            "正在后台从 URL 下载插件并做安全校验…",
            _fetch,
            lambda payload: self._finish_archive_install(payload[0], payload[1], url, confirm=confirm),
            lambda err: (self.error.setText(f"从 URL 拉取插件失败：{err}"), self.error.show()),
        )
        return True

    def manage_marketplace_registry(self) -> bool:
        self.error.hide()
        dialog = _RegistryManagerDialog(
            self.store,
            on_add=lambda url: self.load_marketplace_registry(url, async_mode=True),
            on_remove=self.remove_marketplace_registry,
            on_refresh=lambda: self.refresh_remote_registries(async_mode=True),
            parent=self.host,
        )
        dialog.exec()
        return True

    def remove_marketplace_registry(self, url: str) -> bool:
        removed = self.store.remove_registry(url)
        if removed:
            self.refresh_remote_registries(async_mode=True)
        return removed

    def refresh_remote_registries(self, *, async_mode: bool = True) -> bool:
        self.error.hide()
        urls = configured_registry_urls(self.store)
        if not urls:
            self._remote_market_entries.clear()
            self.catalog.set_market_entries(self._all_market_entries())
            return True

        def _apply(result):
            entries, errors = result
            self._remote_market_entries = list(entries)
            self.catalog.set_market_entries(self._all_market_entries())
            rail = getattr(self.host, "left_rail", None)
            if rail is not None and hasattr(rail, "_refresh_badges"):
                rail._refresh_badges(force=True)
            if errors:
                msg = "；".join(f"{u}: {e}" for u, e in errors)
                self.error.setText(f"部分市场源刷新失败：{msg}")
                self.error.show()
            elif hasattr(self.host, "_set_status"):
                self.host._set_status(f"市场源已刷新，共发现 {len(entries)} 个远程插件")

        if not async_mode:
            _apply(fetch_all_registries(self.store))
            return True

        self._run_async(
            "正在后台刷新插件市场源…",
            lambda: fetch_all_registries(self.store),
            _apply,
            lambda err: (self.error.setText(f"刷新市场源失败：{err}"), self.error.show()),
        )
        return True

    def load_marketplace_registry(self, url: str, *, async_mode: bool = True) -> bool:
        self.error.hide()

        def _apply(entries):
            by_id = {e.id: e for e in self._remote_market_entries if e.registry_url != url}
            for entry in entries:
                if entry.id in by_id:
                    self.error.setText(f"插件 ID 冲突，已取消添加市场源：{entry.id}")
                    self.error.show()
                    return
                by_id[entry.id] = entry
            self.store.add_registry(url)
            self._remote_market_entries = list(by_id.values())
            self.catalog.set_market_entries(self._all_market_entries())
            rail = getattr(self.host, "left_rail", None)
            if rail is not None and hasattr(rail, "_refresh_badges"):
                rail._refresh_badges(force=True)
            self.catalog.market_tab.setChecked(True)
            self.catalog._relayout()
            if hasattr(self.host, "_set_status"):
                self.host._set_status(f"已加载市场源，发现 {len(entries)} 个插件")

        if not async_mode:
            try:
                entries = fetch_marketplace_index(url)
            except (PluginInstallError, OSError, ValueError) as exc:
                self.error.setText(f"加载市场源失败：{exc}")
                self.error.show()
                return False
            _apply(entries)
            return True

        self._run_async(
            "正在后台拉取远程市场清单…",
            lambda: fetch_marketplace_index(url),
            _apply,
            lambda err: (self.error.setText(f"加载市场源失败：{err}"), self.error.show()),
        )
        return True


def close_plugins(window):
    window._plugins_active = False
    if window.main_stack.currentWidget() is getattr(window, "_plugins_page", None):
        window.main_stack.setCurrentWidget(window.chat_panel)


def open_plugins(window):
    window._plugin_return = False
    window._close_settings_page()
    if hasattr(window, "_close_auxiliary_pages"):
        window._close_auxiliary_pages(exclude="plugins")
    else:
        from codepulse.desktop.automation.desktop_automation import close_automation
        from codepulse.desktop.shell.desktop_usage import close_usage

        close_automation(window)
        close_usage(window)
    page = getattr(window, "_plugins_page", None)
    current_keys = tuple(p.key for p in installed_plugins())
    if page is not None and tuple(p.key for p in getattr(page, "_plugins", ())) != current_keys:
        if hasattr(page, "shutdown"):
            page.shutdown()
        window.main_stack.removeWidget(page)
        page.deleteLater()
        page = None
        window._plugins_page = None
    newly_created = page is None
    if newly_created:
        with hold_typography():
            page = PluginsPage(window)
            window._plugins_page = page
            window.main_stack.addWidget(page)
    window._plugins_active = True
    window.main_stack.setCurrentWidget(page)
    if not newly_created:
        page.refresh()
    window.file_workspace.sync_visibility()
    window.reference_chrome.sync()


def open_plugin_configuration(window, plugin_key: str):
    if get_plugin(plugin_key) is None:
        if hasattr(window, "_set_status"):
            window._set_status(f"未安装插件：{plugin_key}")
        return
    window._plugin_return = False
    window._close_settings_page()
    close_plugins(window)
    window._pending_plugin_config = plugin_key
    window._open_settings_now()


def open_theme_configuration(window):
    """Compatibility helper to open the transparent-theme plugin configuration."""
    open_plugin_configuration(window, "transparent-theme")
