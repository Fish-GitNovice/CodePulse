"""Storage and migration of per-window preferences."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from codepulse.desktop.theme.desktop_theme_prefs import committed_theme, THEME_COMMIT_KEY
from codepulse.preferences import PREFERENCE_FIELDS, Preferences, preferences_from_mapping


def preferences_path(project: Path) -> Path:
    return Path(project) / ".codepulse" / "settings.yaml"


def save_window_preferences(project: Path, preferences: Preferences, *, settings=None,
                            appearance: bool = True, changed_fields=None) -> None:
    """Commit user intent while preserving newer values outside that intent.

    ``changed_fields`` names exactly the controls the user changed. Other fields
    come from the latest application profile, including in the compatibility
    YAML file. Omitting it preserves the original complete-save API. Runtime
    saves additionally exclude appearance fields even when explicitly listed.
    """
    from codepulse.preferences import APPEARANCE_FIELDS

    # Resolve the application's storage hooks at call time, after panel setup.
    from codepulse.desktop.shell import desktop_panels

    fields = PREFERENCE_FIELDS
    if changed_fields is not None:
        selected = set(changed_fields)
        unknown = selected.difference(PREFERENCE_FIELDS)
        if unknown:
            raise ValueError(f"未知偏好字段：{', '.join(sorted(unknown))}")
        fields = tuple(name for name in PREFERENCE_FIELDS if name in selected)
    if not appearance:
        fields = tuple(name for name in fields if name not in APPEARANCE_FIELDS)
    if settings is not None and "enabled_tools" in fields:
        _tool_markers = (
            "network_tools_version", "automation_tools_version", "document_tools_version",
            "reliability_tools_version", "ui_tools_version", "terminal_tools_version",
            "git_tools_version",
        )
        missing_markers = tuple(
            m for m in _tool_markers
            if m not in fields and not settings.contains(_preference_key(m))
        )
        if missing_markers:
            fields = (*fields, *missing_markers)

    target = desktop_panels.preferences_path(project)
    if changed_fields is not None or (settings is not None and not appearance):
        # A stale window can have an older provider index too. Determine the
        # validation bound from both snapshots, so a font-only save cannot
        # inadvertently clamp the newer committed model back to index zero.
        provider_count = max(1, preferences.provider_index + 1)
        if settings is not None:
            settings.sync()
            index = _normalise_stored(settings.value("preferences/provider_index", 0), 0)
            provider_count = max(provider_count, index + 1)
        # 已有应用级主题时，_apply_stored_preferences 只使用应用档案和默认值。
        # 切色时跳过这次 YAML 解析，仍在下方保留原始字节以便失败时回滚。
        theme_in_profile = (
            fields == ("theme",) and settings is not None and committed_theme(settings) is not None
        )
        committed = preferences
        if changed_fields is not None and not theme_in_profile and target.exists():
            # No provider catalogue is available here. Keep the saved index even
            # when the incoming snapshot has an older, smaller provider list.
            committed = desktop_panels.load_preferences(target, max(provider_count, 2**31), allow_permission_mode=False)
        if settings is not None:
            committed = _apply_stored_preferences(
                committed, settings, provider_count, persist=False, seed=False)
            if not settings.contains(_preference_key("permission_mode")):
                # The app profile has never stored a mode. Keep the caller's
                # current choice instead of letting the project file (now
                # ignored) or bare defaults reset it.
                committed = replace(committed, permission_mode=preferences.permission_mode)
        else:
            committed = replace(committed, permission_mode=preferences.permission_mode)
        merged_fields = (PREFERENCE_FIELDS if changed_fields is not None
                         else APPEARANCE_FIELDS)
        preferences = replace(preferences, **{
            name: getattr(committed, name) for name in merged_fields if name not in fields
        })

    if settings is None:
        desktop_panels.save_preferences(target, preferences, include_permission_mode=False)
        return
    previous = target.read_bytes() if target.exists() else None
    # 权限模式是用户级意图，归应用档案；项目里的 settings.yaml 受仓库控制，写进去
    # 等于让仓库有机会携带（进而在别的机器上影响）用户的安全设置。读取侧早已忽略
    # 它（见 load_window_preferences 的 allow_permission_mode=False），写入侧也一
    # 并不写，否则文件和读取语义会各说各话。TUI 的保存路径本来就是这么做的。
    desktop_panels.save_preferences(target, preferences, include_permission_mode=False)
    try:
        if fields:
            desktop_panels._store_preferences(settings, preferences, fields=fields)
    except OSError:
        # Do not leave a project file claiming that an application commit which
        # failed actually succeeded. Restore the exact previous YAML bytes.
        if previous is None:
            target.unlink(missing_ok=True)
        else:
            temporary = target.with_suffix(target.suffix + ".rollback.tmp")
            temporary.write_bytes(previous)
            temporary.replace(target)
        raise


def _preference_key(name: str) -> str:
    return "preferences/" + name


# 主题提交键与 `committed_theme` 的唯一实现在 `desktop_theme_prefs`（启动路径
# 要在导入本模块之前读到已提交的主题），文件头只再导出，键名与语义不分叉。


def _sync_settings(settings) -> None:
    """QSettings.sync() has no success result; check status after flushing."""
    from PySide6.QtCore import QSettings

    settings.sync()
    status = settings.status()
    if status != QSettings.Status.NoError:
        reason = getattr(status, "name", str(status))
        raise OSError(f"无法保存应用设置（{reason}）")


def _settings_for_write(settings):
    """Retry a real QSettings backend without its sticky historical status.

    Qt retains the first error on a QSettings instance even after the backend
    becomes writable again. A fresh writer distinguishes a new I/O failure
    from that old error. Keep injected wrappers intact so their own storage
    contracts and error reporting continue to apply.
    """
    from PySide6.QtCore import QSettings

    if type(settings) is not QSettings or settings.status() == QSettings.Status.NoError:
        return settings
    writer = QSettings(settings.fileName(), settings.format())
    writer.setAtomicSyncRequired(settings.isAtomicSyncRequired())
    writer.setFallbacksEnabled(settings.fallbacksEnabled())
    return writer


def _store_preferences(settings, preferences: Preferences, *, fields=PREFERENCE_FIELDS,
                       source="preferences-save") -> None:
    """Commit only the requested keys; restore those keys on a failed sync."""
    original = settings
    settings = _settings_for_write(settings)
    settings.sync()
    previous = {
        _preference_key(name): (settings.contains(_preference_key(name)),
                                settings.value(_preference_key(name), None))
        for name in fields
    }
    from codepulse.desktop.settings.desktop_appearance_audit import record_appearance_event
    from codepulse.preferences import APPEARANCE_FIELDS
    appearance = {name: getattr(preferences, name) for name in fields if name in APPEARANCE_FIELDS}
    before = {name: previous[_preference_key(name)][1] for name in appearance}
    if "theme" in fields:
        previous[THEME_COMMIT_KEY] = (
            settings.contains(THEME_COMMIT_KEY), settings.value(THEME_COMMIT_KEY, None)
        )
    font_version_key = _preference_key("font_family_version")
    if "chat_font_family" in fields:
        previous[font_version_key] = (settings.contains(font_version_key), settings.value(font_version_key, None))
    for name in fields:
        raw_value = getattr(preferences, name)
        if isinstance(raw_value, dict):
            import json

            raw_value = json.dumps(raw_value, ensure_ascii=False, sort_keys=True)
        settings.setValue(_preference_key(name), raw_value)
    if "theme" in fields:
        settings.setValue(THEME_COMMIT_KEY, preferences.theme)
    if "chat_font_family" in fields:
        settings.setValue(font_version_key, 5)
    try:
        from codepulse.desktop.shell import desktop_panels
        desktop_panels._sync_settings(settings)
    except OSError as exc:
        for key, (present, raw) in previous.items():
            if present:
                settings.setValue(key, raw)
            else:
                settings.remove(key)
        # QSettings.status() retains the first error. A second sync flushes the
        # restored values; that sticky status is not a new rollback failure.
        settings.sync()
        if appearance:
            record_appearance_event(settings, "preferences-save-failed", source=source,
                                    before=before, requested=appearance, error=str(exc))
        raise
    else:
        if appearance:
            record_appearance_event(settings, "preferences-saved", source=source,
                                    before=before, after=appearance)
    finally:
        if settings is not original:
            # Import values written (or rolled back) through the fresh backend.
            # The original status deliberately stays sticky; future writes
            # will use another fresh writer rather than misreporting success.
            original.sync()


def _normalise_stored(raw, current):
    """QSettings 往返会把 bool / int 变成字符串、把单元素列表变成标量，这里还原。"""
    if isinstance(current, bool):
        if isinstance(raw, bool):
            return raw
        value = str(raw).strip().lower()
        if value in {"1", "true", "yes"}:
            return True
        if value in {"0", "false", "no"}:
            return False
        return current
    if isinstance(current, int):
        if isinstance(raw, bool):
            return current
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError):
            return current
    if isinstance(current, dict):
        if isinstance(raw, dict):
            return dict(raw)
        if isinstance(raw, str):
            import json

            try:
                parsed = json.loads(raw)
            except ValueError:
                return dict(current)
            if isinstance(parsed, dict):
                return parsed
        return dict(current)
    if isinstance(current, tuple):
        if isinstance(raw, str):
            return [raw]
        if isinstance(raw, (list, tuple)):
            return list(raw)
        return current
    return raw


def _stored_value_matches(raw, value) -> bool:
    """Compare semantic INI values without rewriting valid stringified numbers."""
    if isinstance(value, bool):
        if isinstance(raw, bool):
            return raw == value
        word = str(raw).strip().lower()
        return word in ({"1", "true", "yes"} if value else {"0", "false", "no"})
    if isinstance(value, int):
        if isinstance(raw, bool):
            return False
        try:
            return int(raw) == value
        except (TypeError, ValueError, OverflowError):
            return False
    if isinstance(value, dict):
        return _normalise_stored(raw, value) == value
    if isinstance(value, tuple):
        if isinstance(raw, str):
            raw = [raw]
        return isinstance(raw, (tuple, list)) and tuple(raw) == value
    return raw == value


def _apply_stored_preferences(preferences: Preferences, settings, provider_count: int,
                              *, persist: bool = True, seed: bool = True) -> Preferences:
    """偏好跟着应用走，不跟着项目 / 会话走。

    桌面端把 ``Preferences`` 存在 QSettings（应用级）里，和壁纸、窗口几何同级。
    项目目录里的 `.codepulse/settings.yaml` 仍然写（兼容 TUI 与旧文件），但**读的时候
    应用级优先**——否则新建或切换到别的会话时，模型 / 权限 / 工具开关 / 主题会跟着
    那个项目的文件一起变，而用户只是换了个会话。

    第一次（还没存过）时把当前项目里的偏好迁移过来，之后保持一致。``seed=False``
    表示"当前项目根本没有设置文件，手上这份是默认值"——那就**不要**写进应用级存储。
    """
    from codepulse.preferences import APPEARANCE_FIELDS

    # Import changes made by another window / process before consulting the
    # profile. Reading remains usable on a read-only settings backend.
    settings.sync()
    present = {}
    for name in PREFERENCE_FIELDS:
        key = _preference_key(name)
        if settings.contains(key):
            present[name] = settings.value(key, None)
        elif name in APPEARANCE_FIELDS and settings.contains("appearance/" + name):
            # Upgrade the earlier appearance-only profile without letting the
            # current project's old theme overwrite it.
            present[name] = settings.value("appearance/" + name, None)
    # The explicit commit is authoritative even when a legacy instance has
    # subsequently written a different value to the old key.
    if settings.contains(THEME_COMMIT_KEY):
        present["theme"] = committed_theme(settings)
    base = Preferences() if present else preferences
    if present and present.get("theme") is None:
        # A model / permission save can predate the first theme migration.
        # Those runtime keys do not establish an appearance profile. Preserve
        # the saved project appearance once, rather than seeding system / 40%.
        base = replace(base, **{
            name: getattr(preferences, name) for name in APPEARANCE_FIELDS
        })
    values = {}
    for name in PREFERENCE_FIELDS:
        current = getattr(base, name)
        raw = present.get(name, current)
        normalised = _normalise_stored(raw, current)
        # Validate each field separately: one malformed numeric field must not
        # reset a valid dark theme or any of the other committed settings.
        # `network_tools_version` 是工具迁移（补 web_search / get_weather）的记账本，
        # "只迁一次"全靠它。按字段构造映射时必须带上存储里的版本号，否则每次加载
        # 都满足 `version < N` 的条件，把用户明确关掉的工具反复加回来。
        candidate = preferences_from_mapping(
            {"version": settings.value(_preference_key("font_family_version"), 3), "network_tools_version":
                settings.value(_preference_key("network_tools_version"), 0),
             "automation_tools_version": settings.value(_preference_key("automation_tools_version"), 0),
             "document_tools_version": settings.value(_preference_key("document_tools_version"), 0),
             "reliability_tools_version": settings.value(_preference_key("reliability_tools_version"), 0),
             "ui_tools_version": settings.value(_preference_key("ui_tools_version"), 0),
             "terminal_tools_version": settings.value(_preference_key("terminal_tools_version"), 0),
             "git_tools_version": settings.value(_preference_key("git_tools_version"), 0),
             name: normalised}, provider_count, fallback=base)
        values[name] = getattr(candidate, name)
    from codepulse.runtime_policy import AUTO_EXPAND_ARTIFACTS, MAX_AGENT_ITERATIONS
    applied = replace(preferences, **values, max_iterations=MAX_AGENT_ITERATIONS,
                      auto_expand_artifacts=AUTO_EXPAND_ARTIFACTS)
    migrated_quota = False
    if "provider_quota_enabled" not in present:
        from codepulse.quota_feature import has_legacy_quota_data
        if has_legacy_quota_data():
            migrated_quota = True
            applied = replace(applied, provider_quota_enabled=True)
    migration_fields = tuple(
        name for name in PREFERENCE_FIELDS if
        not settings.contains(_preference_key(name)) or
        not _stored_value_matches(settings.value(_preference_key(name), None), values[name]) or
        (name == "provider_quota_enabled" and migrated_quota)
    )
    # `present` 为空 = 应用级存储从没被配置过。这种情况下**只有**手上这份偏好确实来自
    # 一份项目设置文件（`seed`）才允许把它写进去当初始值；否则那就是一整套默认值，
    # 写进去等于把用户真正的偏好抹掉。若仅有老版本额度数据迁移，也只落盘该单字段。
    persist_fields = (
        migration_fields
        if (present or seed)
        else (("provider_quota_enabled",) if migrated_quota else ())
    )
    if persist and persist_fields:
        try:
            # Repair only missing / invalid fields. Do not rewrite a valid
            # theme when normalising an unrelated setting from an old reader.
            from codepulse.desktop.shell import desktop_panels
            desktop_panels._store_preferences(
                settings, applied, fields=persist_fields, source="preferences-migration",
            )
        except OSError:
            import logging

            logging.getLogger(__name__).warning(
                "应用设置只读，保留已读取的主题与偏好，未能保存规范化配置", exc_info=True)
    return applied
