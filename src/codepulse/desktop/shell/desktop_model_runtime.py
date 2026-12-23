"""Model configuration loading, caching, provider switching, and runtime synchronization."""
from __future__ import annotations

from dataclasses import is_dataclass, replace
import os
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QSignalBlocker

from codepulse import config_trust, model_scope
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
            executor = getattr(host, "skill_executor", None)
            if executor is not None:
                executor.config = None
            if not getattr(host, "busy", False):
                host.live_provider = None
            return
        index = min(max(host.provider_index, 0), len(host.providers) - 1)
        active = host.providers[index]
        # 空闲态切换到不同模型时，旧回合遗留的 live_provider（含旧 _max_output_tokens）
        # 不能继续主导新模型的压缩阈值计算。
        live = getattr(host, "live_provider", None)
        if not getattr(host, "busy", False) and live is not None:
            live_model = str(getattr(live, "model", "") or "")
            live_name = str(getattr(live, "name", "") or "")
            active_model = str(getattr(active, "model", "") or "")
            active_name = str(getattr(active, "name", "") or "")
            if (live_model and active_model and live_model != active_model) or (
                live_name and active_name and live_name != active_name
            ):
                host.live_provider = None
        executor = getattr(host, "skill_executor", None)
        if executor is not None:
            executor.config = self.effective_provider_config(active)
        self.sync_reasoning_picker(close_popup=close_popup)
        host.context_window = host._provider_window(index)
        host.context_window_source = desktop_panels.resolve_window_info(active).source
        if not refresh_ring:
            return
        ring = host.context_ring
        if ring is not None:
            ring.refresh()
            if getattr(ring, "popup", None) is not None and ring.popup.isVisible():
                ring.show_popup()

    @staticmethod
    def _resolve_reloaded_index(providers, preferences, previous, *, preserve_session: bool) -> tuple[int, bool]:
        """Keep an open session's model across catalogue reloads when it still exists."""
        if not providers:
            return 0, False
        if preserve_session and previous is not None:
            prev_key = model_key(previous)
            matched = next((i for i, item in enumerate(providers) if model_key(item) == prev_key), None)
            if matched is not None:
                return matched, True
        return model_index(providers, preferences), False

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
            from codepulse.config import config_version, project_config_path, provider_mapping, provider_write_guard
            from codepulse.desktop import desktop_glass

            non_magpie = [p for p in providers if getattr(p, "origin", "") != "magpie"]
            orig_non_magpie = [
                p for p in getattr(page, "_original", ()) if getattr(p, "origin", "") != "magpie"
            ]
            user_file = user_config_path(host.user_config_path)
            proj_file = project_config_path(host.project)
            single_layer_mode = bool(
                self.source_override
                or host.model_scope == model_scope.GLOBAL
                or model_scope.same_path(proj_file, user_file)
            )
            image_changed = (
                page.image_defaults != page._original_image_defaults
                or page._image_provider != page._original_image_provider
            )
            if single_layer_mode:
                layers = [(path, orig_non_magpie, non_magpie)]
            else:
                default_origin = (
                    "project"
                    if proj_file.is_file() and not user_file.is_file() and model_scope.same_path(path, proj_file)
                    else "user"
                )

                def _bucket(items):
                    by_origin = {"user": [], "project": []}
                    for item in items:
                        origin = getattr(item, "origin", "")
                        if origin not in {"user", "project"}:
                            origin = default_origin
                        by_origin[origin].append(item)
                    return by_origin

                new_by_origin = _bucket(non_magpie)
                old_by_origin = _bucket(orig_non_magpie)
                layers = [
                    (user_file, old_by_origin["user"], new_by_origin["user"]),
                    (proj_file, old_by_origin["project"], new_by_origin["project"]),
                ]

            writes = {}
            versions = {}
            for layer_path, old, new in layers:
                primary = model_scope.same_path(layer_path, path)
                save_image = primary and image_changed
                if not save_image and [provider_mapping(p) for p in old] == [provider_mapping(p) for p in new]:
                    continue
                versions[layer_path] = page.source_version() if primary else page._user_version
                options = {}
                # An implicit first model is only a display default. Do not
                # write it (or an explicit null) while editing chat providers.
                if save_image:
                    options["image_provider"] = page._image_provider
                    options["image_defaults"] = page.image_defaults
                    if not single_layer_mode and model_scope.same_path(layer_path, proj_file):
                        options["inherited_image_names"] = tuple(p.name for p in new_by_origin["user"])
                writes[layer_path] = (old, new, options)

            with provider_write_guard(versions):
                for layer_path, (old, new, options) in writes.items():
                    path = desktop_glass.save_providers(
                        host.project, new, user_config=host.user_config_path,
                        expected_version=versions[layer_path], config_path=layer_path,
                        trust_path=host.config_trust_path, trusted_sections=page.trusted_sections(),
                        allow_empty=not new and bool(providers), original_providers=old,
                        **options,
                    )
                    versions[layer_path] = config_version(layer_path)
            if single_layer_mode:
                loaded = self.load_model_config_file(path)
                host.config = (
                    replace(host.config, providers=loaded.providers, image_providers=loaded.image_providers)
                    if self.source_override else loaded
                )
            else:
                host.config = self.load_merged_config()
        except ConfigChangedError as exc:
            latest = self.model_config_path()
            try:
                selected_cfg = (
                    host.providers[min(max(host.provider_index, 0), len(host.providers) - 1)]
                    if host.providers else None
                )
                loaded = self.load_model_config_file(latest) if self.source_override else self.load_merged_config()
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
        previous = host.providers[host.provider_index] if host.providers and 0 <= host.provider_index < len(host.providers) else None
        host.providers = filter_enabled_providers(host.config.providers, getattr(host, "_settings", None))
        host.provider_index, _preserved = self._resolve_reloaded_index(
            host.providers, host.preferences, previous,
            preserve_session=bool(getattr(host, "session_id", None)),
        )
        self.rebuild_provider_menu()
        with QSignalBlocker(host.provider_menu):
            if host.providers:
                host.provider_menu.setCurrentIndex(host.provider_index)
        self.sync_provider_runtime()
        page.mark_saved(versions)
        if host._model_config_watch is not None:
            host._model_config_watch.reset()
        return path

    def persist_preferences(self, **changes) -> None:
        host = self.host
        preferences = getattr(host, "preferences", None)
        if preferences is None:
            return
        if "provider_index" in changes and 0 <= changes["provider_index"] < len(host.providers):
            active = host.providers[changes["provider_index"]]
            changes["provider_key"] = model_key(active)
            changes["provider_source"] = str(self.provider_source_path(active))
        for key, value in changes.items():
            setattr(preferences, key, value)
        try:
            desktop_panels.save_window_preferences(
                host.project, preferences, settings=host._settings, appearance=False,
                changed_fields=changes.keys(),
            )
        except OSError as exc:
            host._set_status(f"保存设置失败：{exc}")

    def provider_source_path(self, cfg=None) -> Path:
        """Return the concrete YAML file backing ``cfg`` (or the primary save file)."""
        from codepulse.config import magpie_overlay_path, project_config_path

        host = self.host
        origin = str(getattr(cfg, "origin", "") or "")
        if origin == "magpie":
            return magpie_overlay_path()
        if origin == "project":
            if self.source_override is not None:
                return Path(self.source_override)
            return project_config_path(host.project)
        if origin == "user":
            return user_config_path(host.user_config_path)
        return self.model_config_path()

    def _stat_token(self, p: Path):
        try:
            st = p.stat()
            return (os.path.normcase(str(p)), st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def load_model_config_file(self, path, *, apply_magpie: bool | None = None):
        host = self.host
        load_fn = self._loader()
        target = Path(path)
        global_config = user_config_path(host.user_config_path)

        target_stat = self._stat_token(target)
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
            self._stat_token(Path(host.config_trust_path or config_trust.default_path()))
            if project is not None
            else None
        )
        include_magpie = True if apply_magpie is None else bool(apply_magpie)
        magpie_stat = None
        if include_magpie:
            from codepulse.config import magpie_overlay_path
            magpie_stat = self._stat_token(magpie_overlay_path())
        cache_key = (
            id(load_fn),
            is_global,
            str(project) if project is not None else "",
            target_stat,
            trust_stat,
            include_magpie,
            magpie_stat,
        )
        cache = self.config_cache
        if target_stat is not None and cache_key in cache:
            cfg = cache.pop(cache_key)
            cache[cache_key] = cfg
            if is_dataclass(cfg) and not isinstance(cfg, type):
                return replace(cfg, providers=list(cfg.providers), image_providers=list(cfg.image_providers))
            return cfg
        from codepulse import config as config_mod

        kwargs: dict = {}
        if not (is_global or project is None or not target.is_file()):
            kwargs["project_root"] = project
            kwargs["trust_path"] = host.config_trust_path
        if load_fn is config_mod.load:
            dropped: list[str] = []
            cfg = load_fn(target, apply_magpie=include_magpie, dropped_fields=dropped, **kwargs)
            if is_global and is_dataclass(cfg) and not isinstance(cfg, type):
                cfg = config_mod._tag_config_origin(cfg, "user")
            elif project is not None and is_dataclass(cfg) and not isinstance(cfg, type):
                cfg = config_mod._tag_config_origin(
                    cfg, "project", untrusted_indices=config_mod._untrusted_provider_indices(dropped),
                )
        else:
            cfg = load_fn(target, **kwargs)
            if is_dataclass(cfg) and not isinstance(cfg, type) and hasattr(cfg, "providers"):
                origin = "user" if is_global else ("project" if project is not None else "")
                if origin:
                    cfg = config_mod._tag_config_origin(cfg, origin)
        if target_stat is not None:
            cache.pop(cache_key, None)
            cache[cache_key] = cfg
            while len(cache) > 16:
                cache.pop(next(iter(cache)))
        return cfg

    def load_merged_config(self):
        """Load merged ``user + project + magpie`` config with per-file caching."""
        from codepulse import config as config_mod
        from codepulse.config import Config, merge_configs, project_config_path

        host = self.host
        user_file = user_config_path(host.user_config_path)
        proj_file = project_config_path(host.project) if host.model_scope != model_scope.GLOBAL else None
        if proj_file is not None and model_scope.same_path(proj_file, user_file):
            proj_file = None

        user_cfg = None
        proj_cfg = None
        if user_file.is_file():
            try:
                user_cfg = self.load_model_config_file(user_file, apply_magpie=False)
            except ConfigError as exc:
                if self._is_empty_or_missing_config(user_file, exc):
                    user_cfg = None
                else:
                    raise
        if proj_file is not None and proj_file.is_file():
            try:
                proj_cfg = self.load_model_config_file(proj_file, apply_magpie=False)
            except ConfigError as exc:
                if self._is_empty_or_missing_config(proj_file, exc):
                    proj_cfg = None
                else:
                    raise

        if user_cfg is None and proj_cfg is None:
            # 两层文件都不在磁盘上：仍然把「本该生效的那一份」交给加载器。真实加载器
            # 照常报「配置文件不存在」并落到空清单；替换进来的加载器（内嵌宿主、测试
            # 替身）不依赖磁盘文件，绕过它就等于把整份模型清单丢掉。
            target = model_scope.catalogue_path(
                host.project, host.model_scope, user_config=host.user_config_path,
            ) or model_scope.save_path(
                host.project, host.model_scope, user_config=host.user_config_path,
            )
            try:
                return self.load_model_config_file(target)
            except ConfigError as exc:
                if not self._is_empty_or_missing_config(target, exc):
                    raise
                base = Config(providers=[], image_providers=[])
                return config_mod._apply_magpie_overlay(base)
        if not all(isinstance(cfg, Config) for cfg in (user_cfg, proj_cfg) if cfg is not None):
            # 加载器给出的是自带的目录对象而不是 ``Config``：去重与叠加归它自己管，
            # 原样透传（有项目层时沿用它，等价于旧的单文件口径）。
            return proj_cfg if proj_cfg is not None else user_cfg
        return merge_configs(user_cfg, proj_cfg, include_magpie=True)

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
            loaded = (
                self.load_model_config_file(self.source_override)
                if self.source_override
                else self.load_merged_config()
            )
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
        host.provider_index, preserved = self._resolve_reloaded_index(
            host.providers, host.preferences, previous,
            preserve_session=bool(getattr(host, "session_id", None)),
        )
        same_connection = False
        if not preserved and previous is not None and not any(model_key(item) == preferred for item in host.providers):
            for index, item in enumerate(host.providers):
                if item.name == previous.name:
                    host.provider_index = index
                    same_connection = preferred == model_key(previous)
                    break
        if not preserved:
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
            if (page.config_path() != path or page.source_version() != config_version(path)
                    or page._user_version != config_version(user_config_path(host.user_config_path))):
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
        if path.is_file() and (
            "providers 列表不能为空" in msg
            or "配置缺少顶层 providers 列表" in msg
        ):
            return True
        return False

    def load_project_context(self, config=None) -> None:
        from codepulse.llm.validator import DEFAULT_CONTEXT_WINDOW

        host = self.host
        if config is not None:
            host.config = config
        else:
            host.config = self.load_merged_config()
            path = model_scope.catalogue_path(
                host.project, host.model_scope, user_config=host.user_config_path,
            )
            own_catalogue = path is not None and not model_scope.is_user_level(
                path, host.user_config_path)
            self.source_override = None
            if not own_catalogue and not host.config.providers:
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
        host.context_window_source = (
            desktop_panels.resolve_window_info(host.providers[host.provider_index]).source
            if host.providers else "default"
        )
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
        previous = host.providers[host.provider_index] if host.providers and 0 <= host.provider_index < len(host.providers) else None
        host.providers = filter_enabled_providers(all_configured, getattr(host, "_settings", None))
        host.provider_index, preserved = self._resolve_reloaded_index(
            host.providers, host.preferences, previous,
            preserve_session=bool(getattr(host, "session_id", None)),
        )
        if not preserved and getattr(host, "preferences", None) is not None:
            host.preferences.provider_index = host.provider_index
        self.rebuild_provider_menu()
        menu = getattr(host, "provider_menu", None)
        if menu is not None:
            with QSignalBlocker(menu):
                if host.providers and 0 <= host.provider_index < menu.count():
                    menu.setCurrentIndex(host.provider_index)
        self.sync_provider_runtime()
        if not host.providers:
            from codepulse.llm.validator import DEFAULT_CONTEXT_WINDOW

            host.context_window = DEFAULT_CONTEXT_WINDOW
            host.context_window_source = "default"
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
