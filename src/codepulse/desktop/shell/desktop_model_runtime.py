"""Model configuration loading, caching, provider switching, and runtime synchronization."""
from __future__ import annotations

from dataclasses import is_dataclass, replace
import os
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QSignalBlocker

from codepulse import model_scope
from codepulse.config import ConfigChangedError, ConfigError, user_config_path
from codepulse.desktop.chat.desktop_model_selection import (
    filter_enabled_providers,
    model_index,
    model_key,
)
from codepulse.desktop.shell import desktop_panels
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS as MAX_ITERATIONS


class ModelRuntimeController:
    """Owns desktop model catalogue cache, active provider selection, and config reload."""

    def __init__(self, host, *, loader: Callable | None = None) -> None:
        self.host = host
        self._loader_override = loader
        self.config_cache: dict = {}
        self.source_override: Path | None = None

    def _loader(self):
        if self._loader_override is not None:
            return self._loader_override
        from codepulse.desktop import desktop_glass

        return desktop_glass.load

    def select_session_model(self, metadata, *, refresh_ring: bool = True) -> bool:
        host = self.host
        model = str(getattr(metadata, "model", "") or "")
        provider = str(getattr(metadata, "provider", "") or "")
        if not model or not host.providers:
            return False
        index = None
        if provider:
            index = next((
                i for i, item in enumerate(host.providers)
                if item.model == model and item.name == provider
            ), None)
        if index is None:
            index = next((i for i, item in enumerate(host.providers) if item.model == model), None)
        if index is None or index == host.provider_index:
            if not host.busy:
                host._provider_sync_pending = False
                self.sync_provider_runtime(close_popup=False, refresh_ring=refresh_ring)
            return False
        host.provider_index = index
        with QSignalBlocker(host.provider_menu):
            host.provider_menu.setCurrentIndex(index)
        if host.busy:
            host._provider_sync_pending = True
            self.sync_reasoning_picker()
            return True
        host._provider_sync_pending = False
        self.sync_provider_runtime(close_popup=False, refresh_ring=refresh_ring)
        return True

    def provider_activated(self, index: int) -> None:
        host = self.host
        host._settings.sync()
        if (0 <= index < len(host.providers)
                and host._settings.value("preferences/provider_key", "") != model_key(host.providers[index])):
            host._provider_changed(index)

    def requested_level_for(self, config) -> str:
        """Return the saved reasoning level for *config*, falling back to legacy single-level prefs."""
        host = self.host
        prefs = getattr(host, "preferences", None)
        if prefs is None or config is None:
            return ""
        levels = getattr(prefs, "reasoning_levels", None) or {}
        key = model_key(config)
        if key in levels:
            return str(levels[key] or "")
        if not levels:
            providers = getattr(host, "providers", ()) or ()
            if providers:
                active = providers[min(max(host.provider_index, 0), len(providers) - 1)]
                if active is config or model_key(active) == key:
                    legacy = str(getattr(prefs, "reasoning_level", "") or "")
                    if legacy:
                        return legacy
        return str(getattr(prefs, "default_reasoning_level", "") or "")

    def effective_provider_config(self, config):
        from codepulse.reasoning import with_reasoning_level

        return with_reasoning_level(config, self.requested_level_for(config))

    def sync_reasoning_picker(self, close_popup: bool = True) -> None:
        from codepulse.provider_catalog import CAP_THINKING
        from codepulse.reasoning import (
            effective_reasoning_level,
            reasoning_level_hint,
            reasoning_options,
            reasoning_title,
        )

        host = self.host
        selector = getattr(host, "reasoning_menu", None)
        if selector is None or not host.providers:
            return
        if close_popup and host.provider_menu.popup is not None:
            host.provider_menu.popup.close()
        config = host.providers[min(max(host.provider_index, 0), len(host.providers) - 1)]
        options = reasoning_options(config)
        requested = self.requested_level_for(config)
        disabled = getattr(config, "thinking", None) is False
        prefs = getattr(host, "preferences", None)
        if prefs is not None and not disabled:
            prefs.reasoning_level = requested
        level = effective_reasoning_level(config, requested)
        downgraded = bool(requested) and bool(options) and requested not in dict(options)
        hint = reasoning_level_hint(config, level)
        with QSignalBlocker(selector):
            selector.clear()
            for key, _api_value in options:
                selector.addItem(reasoning_title(config, key), key)
            if level:
                selector.setCurrentIndex(next(i for i, item in enumerate(options) if item[0] == level))
            else:
                selector._current = -1
                selector.setText("Off" if disabled else "")
            selector.setEnabled(bool(options) and not disabled)
            if disabled:
                tooltip = "思考已关闭"
            elif downgraded:
                tooltip = (
                    f"当前模型不支持 {reasoning_title(config, requested) or requested}，"
                    f"已回退：{reasoning_title(config, level) or '默认'}"
                )
                if hint:
                    tooltip = f"{tooltip}（{hint}）"
            elif not options:
                if getattr(config, "thinking", None) is True or (
                    hasattr(config, "supports") and config.supports(CAP_THINKING)
                ):
                    tooltip = "未识别型号的推理控制；可在「设置 → 模型」中配置推理方言与档位"
                else:
                    tooltip = "不支持推理调节"
            elif hint:
                tooltip = f"推理等级（{hint}）"
            else:
                tooltip = "推理等级"
            selector.setToolTip(tooltip)
        host.provider_menu.refresh_summary()

    def reasoning_changed(self, index: int) -> None:
        if index < 0:
            return
        host = self.host
        if not getattr(host, "providers", None) or not (0 <= host.provider_index < len(host.providers)):
            return
        if getattr(host.providers[host.provider_index], "thinking", None) is False:
            self.sync_reasoning_picker()
            return
        from codepulse.reasoning import reasoning_title

        level = host.reasoning_menu.itemData(index)
        active = host.providers[host.provider_index]
        levels = dict(getattr(host.preferences, "reasoning_levels", None) or {})
        levels[model_key(active)] = level
        self.persist_preferences(reasoning_level=level, reasoning_levels=levels)
        if host.busy:
            host._provider_sync_pending = True
            title = reasoning_title(host.providers[host.provider_index], level)
            host._set_status(f"推理等级已切换为「{title}」，下一轮对话生效", timeout_ms=3200)
            return
        self.sync_provider_runtime()

    def sync_provider_runtime(self, close_popup: bool = True, *, refresh_ring: bool = True) -> None:
        host = self.host
        if not host.providers:
            return
        index = min(max(host.provider_index, 0), len(host.providers) - 1)
        executor = getattr(host, "skill_executor", None)
        if executor is not None:
            executor.config = self.effective_provider_config(host.providers[index])
        self.sync_reasoning_picker(close_popup=close_popup)
        host.context_window = host._provider_window(index)
        if not refresh_ring:
            return
        ring = host.context_ring
        if ring is not None:
            ring.refresh()
            if ring.popup.isVisible():
                ring.show_popup()

    def persist_provider_changes(self, builder) -> Path | None:
        host = self.host
        changed = getattr(builder, "providers_changed", None)
        if not callable(changed) or not changed():
            return None
        providers = builder.result_providers()
        if not providers:
            host._set_status("请至少保留或配置一个模型提供商。")
            return None
        page = builder._models_page
        try:
            path = self.model_config_path()
            if path != page.config_path():
                raise ConfigChangedError("模型配置来源已改变，请重新打开设置后再保存。")
            from codepulse.desktop import desktop_glass

            path = desktop_glass.save_providers(
                host.project, providers, user_config=host.user_config_path,
                expected_version=page.source_version(), config_path=path,
                image_provider=page.image_provider(), image_defaults=page.image_defaults,
                trust_path=host.config_trust_path, trusted_sections=page.trusted_sections(),
            )
            loaded = self.load_model_config_file(path)
            host.config = (
                replace(host.config, providers=loaded.providers, image_providers=loaded.image_providers)
                if self.source_override else loaded
            )
        except ConfigChangedError as exc:
            latest = self.model_config_path()
            try:
                selected_cfg = (
                    host.providers[min(max(host.provider_index, 0), len(host.providers) - 1)]
                    if host.providers else None
                )
                loaded = self.load_model_config_file(latest)
                host.config = (
                    replace(host.config, providers=loaded.providers, image_providers=loaded.image_providers)
                    if self.source_override else loaded
                )
                host.providers = filter_enabled_providers(host.config.providers, getattr(host, "_settings", None))
                if selected_cfg is not None and host.providers:
                    host.provider_index = next(
                        (i for i, cfg in enumerate(host.providers)
                         if cfg.name == selected_cfg.name and cfg.model == selected_cfg.model),
                        next((i for i, cfg in enumerate(host.providers) if cfg.name == selected_cfg.name), 0),
                    )
                else:
                    host.provider_index = 0
                self.rebuild_provider_menu()
                with QSignalBlocker(host.provider_menu):
                    host.provider_menu.setCurrentIndex(host.provider_index)
                self.sync_provider_runtime()
                page.replace_from_disk(host.providers, host.provider_index, latest)
                self.persist_preferences(provider_index=host.provider_index)
            except (OSError, ConfigError):
                pass
            host._set_status(f"保存模型配置失败：{exc}")
            return None
        except (OSError, ConfigError) as exc:
            host._set_status(f"保存模型配置失败：{exc}")
            return None
        host.providers = filter_enabled_providers(host.config.providers, getattr(host, "_settings", None))
        host.provider_index = model_index(host.providers, host.preferences)
        self.rebuild_provider_menu()
        with QSignalBlocker(host.provider_menu):
            if host.providers:
                host.provider_menu.setCurrentIndex(host.provider_index)
        self.sync_provider_runtime()
        page.mark_saved()
        if host._model_config_watch is not None:
            host._model_config_watch.reset()
        return path

    def persist_preferences(self, **changes) -> None:
        host = self.host
        preferences = getattr(host, "preferences", None)
        if preferences is None:
            return
        if "provider_index" in changes and 0 <= changes["provider_index"] < len(host.providers):
            changes["provider_key"] = model_key(host.providers[changes["provider_index"]])
            changes["provider_source"] = str(self.model_config_path())
        for key, value in changes.items():
            setattr(preferences, key, value)
        try:
            desktop_panels.save_window_preferences(
                host.project, preferences, settings=host._settings, appearance=False,
                changed_fields=changes.keys(),
            )
        except OSError as exc:
            host._set_status(f"保存设置失败：{exc}")

    def load_model_config_file(self, path):
        host = self.host
        load_fn = self._loader()
        target = Path(path)
        global_config = user_config_path(host.user_config_path)

        def _stat_key(p: Path):
            try:
                st = p.stat()
                return (os.path.normcase(str(p)), st.st_mtime_ns, st.st_size)
            except OSError:
                return None

        target_stat = _stat_key(target)
        is_global = False
        try:
            if os.path.normcase(str(target.resolve(strict=False))) == os.path.normcase(
                    str(global_config.resolve(strict=False))):
                is_global = True
        except (OSError, ValueError, RuntimeError):
            pass
        project = (
            None if is_global else
            (target.parent.parent if target.parent.name == ".codepulse" and target.name == "config.yaml" else None)
        )
        trust_stat = (
            _stat_key(Path(host.config_trust_path))
            if project is not None and host.config_trust_path is not None
            else None
        )
        cache_key = (id(load_fn), is_global, str(project) if project is not None else "", target_stat, trust_stat)
        cache = self.config_cache
        if target_stat is not None and cache_key in cache:
            cfg = cache.pop(cache_key)
            cache[cache_key] = cfg
            if is_dataclass(cfg) and not isinstance(cfg, type):
                return replace(cfg, providers=list(cfg.providers), image_providers=list(cfg.image_providers))
            return cfg
        if is_global or project is None or not target.is_file():
            cfg = load_fn(target)
        else:
            cfg = load_fn(target, project_root=project, trust_path=host.config_trust_path)
        if target_stat is not None:
            cache.pop(cache_key, None)
            cache[cache_key] = cfg
            while len(cache) > 16:
                cache.pop(next(iter(cache)))
        return cfg

    def model_config_path(self):
        host = self.host
        return (self.source_override
                or model_scope.save_path(host.project, host.model_scope,
                                         user_config=host.user_config_path))

    def reload_model_config(self) -> None:
        from codepulse.config import config_version

        host = self.host
        path = self.model_config_path()
        try:
            loaded = self.load_model_config_file(path)
        except (OSError, ConfigError, UnicodeError):
            host._set_status("模型配置更新失败，继续使用上次有效配置。请检查配置文件格式与字段。")
            return
        previous = host.providers[host.provider_index] if host.providers else None
        preferred = host.preferences.provider_key
        host.config = (
            replace(host.config, providers=loaded.providers, image_providers=loaded.image_providers)
            if self.source_override else loaded
        )
        host.providers = filter_enabled_providers(host.config.providers, getattr(host, "_settings", None))
        host.provider_index = model_index(host.providers, host.preferences)
        same_connection = False
        if previous is not None and not any(model_key(item) == preferred for item in host.providers):
            for index, item in enumerate(host.providers):
                if item.name == previous.name:
                    host.provider_index = index
                    same_connection = preferred == model_key(previous)
                    break
        host.preferences.provider_index = host.provider_index
        self.rebuild_provider_menu()
        with QSignalBlocker(host.provider_menu):
            if host.providers:
                host.provider_menu.setCurrentIndex(host.provider_index)
        self.sync_provider_runtime()
        if same_connection:
            self.persist_preferences(provider_index=host.provider_index)
        builder = host._settings_builder
        page = getattr(builder, "_models_page", None)
        if page is not None and page._editor is None and not page.providers_changed():
            if page.config_path() != path or page.source_version() != config_version(path):
                page.replace_from_disk(host.providers, host.provider_index, path)
        web_bridge = getattr(builder, "_web_bridge", None)
        if web_bridge is not None:
            web_bridge.push_external_providers()

    def adopt_remembered_catalogue(self) -> bool:
        host = self.host
        if host.model_scope != model_scope.WORKSPACE:
            return False
        key = host._settings.value("preferences/provider_key", "")
        source = host._settings.value("preferences/provider_source", "")
        if not (key and isinstance(source, str) and source):
            return False
        if model_scope.is_user_level(source, host.user_config_path):
            return False
        if any(model_key(item) == key for item in host.config.providers):
            return False
        try:
            remembered = self.load_model_config_file(Path(source))
        except (OSError, ConfigError):
            return False
        if not any(model_key(item) == key for item in remembered.providers):
            return False
        host.config = replace(host.config, providers=remembered.providers)
        host.providers = filter_enabled_providers(host.config.providers, getattr(host, "_settings", None))
        self.source_override = Path(source)
        return True

    @staticmethod
    def _is_empty_or_missing_config(path: Path, exc: ConfigError) -> bool:
        msg = str(exc)
        if not path.exists() and "配置文件不存在" in msg:
            return True
        if path.is_file() and "providers 列表不能为空" in msg:
            return True
        return False

    def load_project_context(self, config=None) -> None:
        from codepulse.config import Config
        from codepulse.llm.validator import DEFAULT_CONTEXT_WINDOW

        host = self.host
        if config is not None:
            host.config = config
        else:
            path = model_scope.catalogue_path(
                host.project, host.model_scope, user_config=host.user_config_path,
            )
            if path is None and host.model_scope == model_scope.GLOBAL:
                path = model_scope.user_path(host.user_config_path)
            target = path if path is not None else host.project / ".codepulse" / "config.yaml"
            try:
                host.config = self.load_model_config_file(target)
            except ConfigError as exc:
                if self._is_empty_or_missing_config(target, exc):
                    host.config = Config(providers=[], image_providers=[])
                else:
                    raise
            own_catalogue = path is not None and not model_scope.is_user_level(
                path, host.user_config_path)
            self.source_override = None
            if not own_catalogue:
                self.adopt_remembered_catalogue()
        host.providers = filter_enabled_providers(host.config.providers, getattr(host, "_settings", None))
        host.provider_index = 0
        host.context_window = (
            desktop_panels.resolve_window_tokens(host.providers[0]) if host.providers else DEFAULT_CONTEXT_WINDOW
        )
        host.preferences_path = desktop_panels.preferences_path(host.project)
        host.preferences = desktop_panels.load_window_preferences(
            host.project, len(host.providers), settings=host._settings,
            persist=host._appearance_controller is None,
        )
        host.preferences.provider_index = model_index(host.providers, host.preferences)
        host.provider_index = host.preferences.provider_index
        if host.providers and host.preferences.reasoning_level and not host.preferences.reasoning_levels:
            active = host.providers[host.provider_index]
            host.preferences.reasoning_levels = {model_key(active): host.preferences.reasoning_level}
        host.context_window = host._provider_window()
        host.enabled_tools = set(host.preferences.enabled_tools)
        host.max_iterations = MAX_ITERATIONS
        host.show_usage = host.preferences.show_usage
        host.show_elapsed = host.preferences.show_elapsed
        host.show_thinking = host.preferences.show_thinking
        host.stream_animation = host.preferences.stream_animation
        host.expand_activity_details = host.preferences.expand_activity_details
        host.notify_on_complete = host.preferences.notify_on_complete
        host.confirm_full_access = host.preferences.confirm_full_access
        host.capability_mode = host.preferences.capability_mode
        if getattr(host, "input", None) is not None:
            host.input.send_shortcut = host.preferences.send_shortcut
        if getattr(host, "send_button", None) is not None:
            host.send_button.setToolTip(
                "发送 · Ctrl+Enter" if host.preferences.send_shortcut == "ctrl_enter" else "发送 · Enter"
            )
        if getattr(host, "transcript", None) is not None:
            host.transcript.auto_scroll_enabled = host.preferences.auto_scroll_chat
        if host._model_config_watch is not None:
            host._model_config_watch.reset()

    def sync_disabled_providers(self) -> None:
        """Re-apply disabled provider IDs from QSettings to active providers, model picker, and runtime."""
        host = self.host
        all_configured = list(getattr(getattr(host, "config", None), "providers", None) or ())
        if not all_configured and getattr(host, "providers", None):
            all_configured = list(host.providers)
        host.providers = filter_enabled_providers(all_configured, getattr(host, "_settings", None))
        host.provider_index = model_index(host.providers, host.preferences) if host.providers else 0
        if getattr(host, "preferences", None) is not None:
            host.preferences.provider_index = host.provider_index
        self.rebuild_provider_menu()
        menu = getattr(host, "provider_menu", None)
        if menu is not None:
            with QSignalBlocker(menu):
                if host.providers and 0 <= host.provider_index < menu.count():
                    menu.setCurrentIndex(host.provider_index)
        if host.providers:
            self.sync_provider_runtime()
        else:
            from codepulse.llm.validator import DEFAULT_CONTEXT_WINDOW

            host.context_window = DEFAULT_CONTEXT_WINDOW
            selector = getattr(host, "reasoning_menu", None)
            if selector is not None:
                with QSignalBlocker(selector):
                    selector.clear()
                    selector._current = -1
                    selector.setText("")
                    selector.setEnabled(False)
            if menu is not None:
                menu.refresh_summary()

    def rebuild_provider_menu(self) -> None:
        menu = getattr(self.host, "provider_menu", None)
        if menu is None:
            return
        menu.blockSignals(True)
        try:
            menu.clear()
            for provider in self.host.providers:
                menu.add_provider(provider)
            if not self.host.providers:
                menu._current = -1
                menu.setText("暂无可用模型")
            menu.setEnabled(bool(self.host.providers))
        finally:
            menu.blockSignals(False)
