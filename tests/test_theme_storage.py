"""Application appearance survives project changes, stale saves and I/O errors."""
from dataclasses import replace

import pytest
from PySide6.QtCore import QSettings

from codepulse.desktop.shell import desktop_panels as panels
from codepulse.preferences import APPEARANCE_FIELDS, PREFERENCE_FIELDS, Preferences, save_preferences


class TrackedSettings:
    """Use real isolated INI persistence with an injectable Qt status failure."""

    def __init__(self, path):
        self.path = path
        self.inner = QSettings(str(path), QSettings.Format.IniFormat)
        self.writes = []
        self.fail = False

    def setValue(self, key, value):
        self.writes.append(key)
        self.inner.setValue(key, value)

    def status(self):
        return QSettings.Status.AccessError if self.fail else self.inner.status()

    def __getattr__(self, name):
        return getattr(self.inner, name)


@pytest.fixture
def settings(tmp_path):
    return TrackedSettings(tmp_path / "app.ini")


def stored(settings, name):
    return settings.value("preferences/" + name)


def appearance(preferences):
    return {name: getattr(preferences, name) for name in APPEARANCE_FIELDS}


def write_project(project, **values):
    preferences = replace(Preferences(), **values)
    save_preferences(panels.preferences_path(project), preferences)
    return preferences


def reopen(settings):
    return QSettings(str(settings.path), QSettings.Format.IniFormat)


def test_explicit_theme_save_survives_a_fresh_settings_reader(settings, tmp_path):
    selected = write_project(tmp_path, theme="light")
    selected = replace(selected, theme="dark", glass_opacity=27, chat_font_size=17,
                       chat_font_family="Noto Sans SC", scrollbar_width=16)
    panels.save_window_preferences(tmp_path, selected, settings=settings)

    restarted = panels.load_window_preferences(tmp_path, 3, settings=reopen(settings))
    assert restarted == selected


def test_first_project_migrates_once_and_next_project_cannot_replace_it(settings, tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    expected = write_project(first, theme="dark", glass_opacity=25)
    write_project(second, theme="light", glass_opacity=70)

    assert panels.load_window_preferences(first, 2, settings=settings) == expected
    settings.writes.clear()
    assert panels.load_window_preferences(second, 2, settings=settings) == expected
    assert not settings.writes, "合法完整应用配置不应在每次切项目时重写"


def test_partial_global_profile_uses_defaults_instead_of_stale_project_fields(settings, tmp_path):
    write_project(tmp_path, theme="light", glass_opacity=70, chat_font_size=18,
                  chat_font_family="Noto Sans SC", permission_mode="bypassPermissions")
    settings.setValue("preferences/theme", "dark")
    settings.sync()
    actual = panels.load_window_preferences(tmp_path, 2, settings=settings)

    assert actual == replace(Preferences(), theme="dark")
    assert all(settings.contains("preferences/" + name) for name in PREFERENCE_FIELDS)
    settings.writes.clear()
    assert panels.load_window_preferences(tmp_path, 2, settings=settings) == actual
    assert not settings.writes


def test_missing_global_theme_migrates_saved_project_appearance_once(settings, tmp_path):
    write_project(tmp_path, theme="dark", glass_opacity=70)
    settings.setValue("preferences/chat_font_size", 18)
    settings.sync()

    actual = panels.load_window_preferences(tmp_path, 1, settings=settings)
    assert actual.theme == "dark"
    assert actual.glass_opacity == 70
    assert actual.chat_font_size == 18
    assert stored(settings, "theme") == "dark"
    other = tmp_path / "old-light-project"
    write_project(other, theme="light", glass_opacity=40)
    restored = panels.load_window_preferences(other, 1, settings=reopen(settings))
    assert appearance(restored) == appearance(actual)


def test_runtime_only_profile_does_not_replace_saved_dark_appearance_with_defaults(settings, tmp_path):
    expected = write_project(tmp_path, theme="dark", glass_opacity=30,
                             chat_font_size=17, permission_mode="bypassPermissions")
    settings.setValue("preferences/provider_index", 0)
    settings.setValue("preferences/permission_mode", "default")
    settings.sync()
    actual = panels.load_window_preferences(tmp_path, 1, settings=settings)
    assert appearance(actual) == appearance(expected)
    assert actual.permission_mode == "default"
    assert stored(settings, "theme") == "dark"
    assert int(stored(settings, "glass_opacity")) == 30
    assert appearance(panels.load_window_preferences(tmp_path, 1, settings=reopen(settings))) == appearance(expected)


def test_explicit_system_theme_remains_authoritative_over_project_dark(settings, tmp_path):
    write_project(tmp_path, theme="dark", glass_opacity=30)
    panels.save_window_preferences(tmp_path, Preferences(theme="system"), settings=settings)
    actual = panels.load_window_preferences(tmp_path, 1, settings=reopen(settings))
    assert actual.theme == "system"
    assert actual.glass_opacity == 40


def test_legacy_appearance_migrates_before_project_appearance(settings, tmp_path):
    write_project(tmp_path, theme="light", glass_opacity=70)
    settings.setValue("appearance/theme", "dark")
    settings.setValue("appearance/glass_opacity", 22)
    settings.setValue("appearance/chat_font_family", "PingFang SC Medium")
    settings.setValue("background_image", "keep-wallpaper.png")
    settings.sync()

    actual = panels.load_window_preferences(tmp_path, 1, settings=settings)
    assert actual.theme == "dark" and actual.glass_opacity == 22
    assert actual.chat_font_family == "PingFang SC Medium"
    assert stored(settings, "theme") == "dark"
    assert settings.value("appearance/theme") == "dark"
    assert settings.value("background_image") == "keep-wallpaper.png"


def test_new_keys_take_precedence_over_legacy_keys(settings, tmp_path):
    settings.setValue("preferences/theme", "dark")
    settings.setValue("appearance/theme", "light")
    settings.setValue("appearance/glass_opacity", 17)
    settings.sync()
    actual = panels.load_window_preferences(tmp_path, 1, settings=settings)
    assert actual.theme == "dark" and actual.glass_opacity == 17


@pytest.mark.parametrize("bad", ["broken", ["bad"], True])
def test_bad_numeric_field_preserves_a_valid_theme_and_other_global_fields(settings, tmp_path, bad):
    write_project(tmp_path, theme="light", glass_opacity=75)
    settings.setValue("preferences/theme", "dark")
    settings.setValue("preferences/glass_opacity", bad)
    settings.setValue("preferences/chat_font_size", 17)
    settings.sync()

    actual = panels.load_window_preferences(tmp_path, 1, settings=settings)
    assert actual.theme == "dark"
    assert actual.glass_opacity == Preferences().glass_opacity
    assert actual.chat_font_size == 17
    assert stored(settings, "glass_opacity") == Preferences().glass_opacity


def test_invalid_theme_and_clamped_values_are_normalized_once(settings, tmp_path):
    write_project(tmp_path, theme="dark", chat_font_family="Noto Sans SC")
    settings.setValue("preferences/theme", ["invalid"])
    settings.setValue("preferences/chat_font_family", "missing-font")
    settings.setValue("preferences/bubble_opacity", 120)
    settings.sync()
    actual = panels.load_window_preferences(tmp_path, 1, settings=settings)

    assert actual.theme == Preferences().theme
    assert actual.chat_font_family == Preferences().chat_font_family
    assert actual.bubble_opacity == 100
    settings.writes.clear()
    assert panels.load_window_preferences(tmp_path, 1, settings=settings) == actual
    assert not settings.writes


def test_runtime_save_keeps_committed_theme_and_updates_runtime_controls(settings, tmp_path):
    committed = replace(Preferences(), theme="dark", glass_opacity=24, chat_font_size=18)
    panels.save_window_preferences(tmp_path, committed, settings=settings)
    stale = replace(Preferences(), theme="light", glass_opacity=75,
                    permission_mode="bypassPermissions", capability_mode="thorough")
    settings.writes.clear()

    panels.save_window_preferences(tmp_path, stale, settings=settings, appearance=False)
    assert not any("preferences/" + name in settings.writes for name in APPEARANCE_FIELDS)
    yaml_saved = panels.load_window_preferences(tmp_path, 1)
    assert appearance(yaml_saved) == appearance(committed)
    # 权限模式是用户级意图：运行期保存把它写进应用档案，项目文件不再承载它，
    # 所以纯 yaml 读回来只有默认值。
    assert yaml_saved.permission_mode == Preferences().permission_mode
    assert reopen(settings).value("preferences/permission_mode") == "bypassPermissions"
    assert yaml_saved.capability_mode == "thorough"
    restarted = panels.load_window_preferences(tmp_path, 1, settings=reopen(settings))
    assert restarted == replace(yaml_saved, permission_mode="bypassPermissions")


def test_runtime_save_does_not_seed_missing_application_appearance(settings, tmp_path):
    panels.save_window_preferences(tmp_path, Preferences(theme="dark"),
                                   settings=settings, appearance=False)
    assert not any(settings.contains("preferences/" + name) for name in APPEARANCE_FIELDS)


def test_failed_qsettings_sync_restores_exact_yaml_and_only_touched_keys(settings, tmp_path):
    old = replace(Preferences(), theme="dark", glass_opacity=22)
    panels.save_window_preferences(tmp_path, old, settings=settings)
    path = panels.preferences_path(tmp_path)
    path.write_text(path.read_text(encoding="utf-8") + "# user note\n", encoding="utf-8")
    before = path.read_bytes()
    settings.setValue("background_image", "existing-wallpaper.png")
    settings.sync()
    settings.fail = True

    with pytest.raises(OSError, match="AccessError"):
        panels.save_window_preferences(tmp_path, replace(old, theme="light", glass_opacity=65),
                                       settings=settings)

    assert path.read_bytes() == before
    fresh = reopen(settings)
    assert fresh.value("preferences/theme") == "dark"
    assert int(fresh.value("preferences/glass_opacity")) == 22
    assert fresh.value("background_image") == "existing-wallpaper.png"


def test_failed_first_commit_leaves_no_project_yaml_or_application_profile(settings, tmp_path):
    settings.setValue("projects/paths", ["keep-project"])
    settings.sync()
    settings.fail = True
    with pytest.raises(OSError):
        panels.save_window_preferences(tmp_path, Preferences(theme="dark"), settings=settings)
    assert not panels.preferences_path(tmp_path).exists()
    assert not any(settings.contains("preferences/" + name) for name in PREFERENCE_FIELDS)
    assert settings.value("projects/paths") == ["keep-project"]


def test_readonly_normalization_keeps_the_read_theme_and_logs_failure(settings, tmp_path, caplog):
    write_project(tmp_path, theme="light", glass_opacity=75)
    settings.setValue("preferences/theme", "dark")
    settings.sync()
    settings.fail = True
    actual = panels.load_window_preferences(tmp_path, 1, settings=settings)

    assert actual == replace(Preferences(), theme="dark")
    assert stored(settings, "theme") == "dark"
    assert not settings.contains("preferences/glass_opacity")
    assert "应用设置只读" in caplog.text


def test_project_yaml_failure_does_not_modify_application_profile(settings, tmp_path, monkeypatch):
    panels.save_window_preferences(tmp_path, Preferences(theme="dark"), settings=settings)
    settings.writes.clear()
    monkeypatch.setattr(panels, "save_preferences",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        panels.save_window_preferences(tmp_path, Preferences(theme="light"), settings=settings)
    assert stored(settings, "theme") == "dark"
    assert not settings.writes


def test_repairing_unrelated_settings_does_not_overwrite_a_newer_theme(settings, tmp_path, monkeypatch):
    panels.save_window_preferences(tmp_path, Preferences(theme="dark"), settings=settings)
    # max_iterations 已收归程序管理（不在 PREFERENCE_FIELDS 里，不会被修复），
    # 换一个仍然由用户偏好负责的字段当损坏样本。
    settings.setValue("preferences/glass_opacity", "broken")
    settings.sync()
    original = panels._store_preferences

    def another_instance_changes_theme(target, preferences, **kwargs):
        newer = reopen(settings)
        newer.setValue("preferences/theme", "light")
        newer.sync()
        return original(target, preferences, **kwargs)

    monkeypatch.setattr(panels, "_store_preferences", another_instance_changes_theme)
    panels.load_window_preferences(tmp_path, 1, settings=settings)
    assert reopen(settings).value("preferences/theme") == "light"
    assert int(reopen(settings).value("preferences/glass_opacity")) == Preferences().glass_opacity


def test_standalone_yaml_save_keeps_the_existing_api(settings, tmp_path):
    selected = replace(Preferences(), theme="dark", glass_opacity=20, provider_index=1)
    panels.save_window_preferences(tmp_path, selected)
    assert panels.load_window_preferences(tmp_path, 2) == selected
    assert not settings.allKeys()
    # 权限模式不进项目文件：别人把这个仓库 clone 走，也不该带走谁的安全设置。
    assert "permission_mode" not in panels.preferences_path(tmp_path).read_text(encoding="utf-8")


def test_font_only_save_preserves_a_newer_theme_and_all_unchanged_preferences(settings, tmp_path):
    stale = replace(Preferences(), theme="light", provider_index=0, glass_opacity=65)
    newer = replace(stale, theme="dark", provider_index=2, glass_opacity=28,
                    permission_mode="bypassPermissions", show_thinking=False)
    panels.save_window_preferences(tmp_path, newer, settings=settings)
    settings.writes.clear()

    panels.save_window_preferences(tmp_path, replace(stale, chat_font_size=17),
                                   settings=settings, changed_fields={"chat_font_size"})

    expected = replace(newer, chat_font_size=17)
    assert settings.writes == ["preferences/chat_font_size"]
    # 项目文件不再承载权限模式，纯 yaml 读回来是默认值；应用档案那一份仍是最新的。
    assert panels.load_window_preferences(tmp_path, 3) == replace(
        expected, permission_mode=Preferences().permission_mode)
    assert panels.load_window_preferences(tmp_path, 3, settings=reopen(settings)) == expected


def test_theme_only_save_keeps_newer_profile_values_in_project_yaml(settings, tmp_path):
    stale = Preferences(theme="light", chat_font_size=14)
    newer = replace(stale, provider_index=2, chat_font_size=18, show_usage=False)
    panels.save_window_preferences(tmp_path, newer, settings=settings)
    write_project(tmp_path, theme="light", chat_font_size=15)
    settings.writes.clear()

    panels.save_window_preferences(tmp_path, replace(stale, theme="dark"),
                                  settings=settings, changed_fields={"theme"})

    assert settings.writes == ["preferences/theme", panels.THEME_COMMIT_KEY]
    assert panels.load_window_preferences(tmp_path, 3) == replace(newer, theme="dark")


def test_selective_runtime_save_preserves_other_runtime_and_appearance_values(settings, tmp_path):
    committed = replace(Preferences(), theme="dark", provider_index=1,
                        capability_mode="thorough", enabled_tools=("read",),
                        glass_opacity=26, show_usage=False)
    panels.save_window_preferences(tmp_path, committed, settings=settings)
    settings.writes.clear()
    stale = replace(Preferences(), theme="light", permission_mode="acceptEdits")

    panels.save_window_preferences(tmp_path, stale, settings=settings, appearance=False,
                                   changed_fields={"permission_mode", "theme"})

    expected = replace(committed, permission_mode="acceptEdits")
    assert settings.writes == ["preferences/permission_mode"]
    assert panels.load_window_preferences(tmp_path, 2) == replace(
        expected, permission_mode=Preferences().permission_mode)
    assert panels.load_window_preferences(tmp_path, 2, settings=reopen(settings)) == expected


def test_full_save_without_changed_fields_still_commits_every_field(settings, tmp_path):
    panels.save_window_preferences(tmp_path, Preferences(theme="dark"), settings=settings)
    selected = replace(Preferences(), theme="light", permission_mode="acceptEdits",
                       chat_font_size=17, show_elapsed=False)
    settings.writes.clear()
    panels.save_window_preferences(tmp_path, selected, settings=settings)
    assert settings.writes == ["preferences/" + name for name in PREFERENCE_FIELDS] + [
        panels.THEME_COMMIT_KEY, "preferences/font_family_version"]
    assert panels.load_window_preferences(tmp_path, 1, settings=reopen(settings)) == selected


def test_unknown_changed_field_rejected_before_yaml_or_settings_mutation(settings, tmp_path):
    panels.save_window_preferences(tmp_path, Preferences(theme="dark"), settings=settings)
    path = panels.preferences_path(tmp_path)
    before = path.read_bytes()
    settings.writes.clear()
    with pytest.raises(ValueError, match="not_a_preference"):
        panels.save_window_preferences(tmp_path, Preferences(theme="light"), settings=settings,
                                       changed_fields={"theme", "not_a_preference"})
    assert path.read_bytes() == before
    assert not settings.writes
    assert stored(settings, "theme") == "dark"


def test_no_changed_fields_merges_latest_profile_into_yaml_without_global_writes(settings, tmp_path):
    committed = replace(Preferences(), theme="dark", permission_mode="bypassPermissions")
    panels.save_window_preferences(tmp_path, committed, settings=settings)
    write_project(tmp_path, theme="light", permission_mode="default")
    settings.writes.clear()
    panels.save_window_preferences(tmp_path, Preferences(), settings=settings, changed_fields=())
    assert panels.load_window_preferences(tmp_path, 1) == replace(
        committed, permission_mode=Preferences().permission_mode)
    assert reopen(settings).value("preferences/permission_mode") == "bypassPermissions"
    assert not settings.writes


def test_failed_selective_commit_restores_only_selected_keys_and_exact_yaml(settings, tmp_path):
    old = replace(Preferences(), theme="dark", chat_font_size=16)
    panels.save_window_preferences(tmp_path, old, settings=settings)
    path = panels.preferences_path(tmp_path)
    path.write_text(path.read_text(encoding="utf-8") + "# keep this note\n", encoding="utf-8")
    before = path.read_bytes()
    settings.setValue("preferences/theme", "light")
    settings.sync()
    settings.writes.clear()
    settings.fail = True

    with pytest.raises(OSError):
        panels.save_window_preferences(tmp_path, replace(old, chat_font_size=18),
                                       settings=settings, changed_fields={"chat_font_size"})

    assert path.read_bytes() == before
    assert settings.writes == ["preferences/chat_font_size", "preferences/chat_font_size"]
    assert reopen(settings).value("preferences/theme") == "light"
    assert int(reopen(settings).value("preferences/chat_font_size")) == 16


def test_failed_theme_commit_restores_both_theme_keys(settings, tmp_path):
    old = write_project(tmp_path, theme="dark")
    panels.save_window_preferences(tmp_path, old, settings=settings)
    path = panels.preferences_path(tmp_path)
    before = path.read_bytes()
    settings.fail = True

    with pytest.raises(OSError):
        panels.save_window_preferences(tmp_path, replace(old, theme="light"),
                                       settings=settings, changed_fields={"theme"})

    fresh = reopen(settings)
    assert fresh.value("preferences/theme") == "dark"
    assert fresh.value(panels.THEME_COMMIT_KEY) == "dark"
    assert path.read_bytes() == before


def test_readonly_preference_reader_does_not_seed_or_repair_application_fields(settings, tmp_path):
    write_project(tmp_path, theme="light", glass_opacity=60)
    settings.setValue("preferences/theme", "dark")
    settings.setValue("preferences/chat_font_size", "broken")
    settings.sync()
    settings.writes.clear()
    actual = panels.load_window_preferences(tmp_path, 1, settings=settings, persist=False)
    assert actual.theme == "dark"
    assert actual.chat_font_size == Preferences().chat_font_size
    assert stored(settings, "chat_font_size") == "broken"
    assert not settings.contains("preferences/glass_opacity")
    assert not settings.writes


def test_readonly_reader_with_unconfigured_profile_preserves_project_without_migration(settings, tmp_path):
    expected = write_project(tmp_path, theme="dark", glass_opacity=29)
    assert panels.load_window_preferences(tmp_path, 1, settings=settings, persist=False) == expected
    assert not settings.allKeys()
    assert not settings.writes


def test_selective_standalone_yaml_save_keeps_unchanged_project_fields(settings, tmp_path):
    current = write_project(tmp_path, theme="dark", provider_index=2,
                            permission_mode="bypassPermissions")
    panels.save_window_preferences(tmp_path, replace(Preferences(), chat_font_size=18),
                                   changed_fields={"chat_font_size"})
    # 项目文件里写的权限模式不会被采纳：它归应用档案，而这里没有档案。
    assert panels.load_window_preferences(tmp_path, 3) == replace(
        current, chat_font_size=18, permission_mode=Preferences().permission_mode)
    assert not settings.allKeys()


def test_real_qsettings_write_retries_after_its_sticky_access_error_is_resolved(tmp_path):
    blocked = tmp_path / "blocked-settings-parent"
    blocked.write_text("not a directory", encoding="utf-8")
    path = blocked / "app.ini"
    actual = QSettings(str(path), QSettings.Format.IniFormat)
    project = tmp_path / "project"
    old = write_project(project, theme="light", glass_opacity=60)
    before = panels.preferences_path(project).read_bytes()

    with pytest.raises(OSError, match="AccessError"):
        panels.save_window_preferences(project, replace(old, theme="dark"), settings=actual)
    assert actual.status() == QSettings.Status.AccessError
    assert panels.preferences_path(project).read_bytes() == before

    blocked.unlink()
    blocked.mkdir()
    expected = replace(old, theme="dark", glass_opacity=27)
    panels.save_window_preferences(project, expected, settings=actual)

    # The original Qt object retains its historical error even though the new
    # writer succeeds. Both the live reader and a restarted reader see the save.
    assert actual.status() == QSettings.Status.AccessError
    assert actual.value("preferences/theme") == "dark"
    fresh = QSettings(str(path), QSettings.Format.IniFormat)
    fresh.sync()
    assert fresh.status() == QSettings.Status.NoError
    assert panels.load_window_preferences(project, 1, settings=fresh) == expected
    assert panels.load_window_preferences(project, 1) == expected


def test_real_qsettings_repeated_access_errors_still_restore_only_selected_keys(tmp_path):
    blocked = tmp_path / "still-blocked-settings-parent"
    blocked.write_text("not a directory", encoding="utf-8")
    actual = QSettings(str(blocked / "app.ini"), QSettings.Format.IniFormat)
    actual.setValue("preferences/theme", "dark")
    actual.setValue("preferences/chat_font_size", 16)
    actual.setValue("background_image", "keep.png")
    actual.sync()
    assert actual.status() == QSettings.Status.AccessError
    project = tmp_path / "project"
    old = write_project(project, theme="dark", chat_font_size=16)
    before = panels.preferences_path(project).read_bytes()

    for size in (17, 18):
        with pytest.raises(OSError, match="AccessError"):
            panels.save_window_preferences(project, replace(old, chat_font_size=size),
                                           settings=actual, changed_fields={"chat_font_size"})
        assert panels.preferences_path(project).read_bytes() == before
        assert actual.value("preferences/theme") == "dark"
        assert int(actual.value("preferences/chat_font_size")) == 16
        assert actual.value("background_image") == "keep.png"


def test_fresh_settings_writer_preserves_backend_flags(tmp_path):
    blocked = tmp_path / "options-blocked-parent"
    blocked.write_text("not a directory", encoding="utf-8")
    actual = QSettings(str(blocked / "app.ini"), QSettings.Format.IniFormat)
    actual.setAtomicSyncRequired(False)
    actual.setFallbacksEnabled(False)
    actual.setValue("preferences/theme", "dark")
    actual.sync()
    assert actual.status() == QSettings.Status.AccessError

    writer = panels._settings_for_write(actual)
    assert writer is not actual
    assert writer.fileName() == actual.fileName()
    assert writer.format() == actual.format()
    assert writer.isAtomicSyncRequired() is False
    assert writer.fallbacksEnabled() is False


def test_permission_mode_is_owned_by_the_application_profile(settings, tmp_path):
    """`permission_mode` 是用户级意图，六条路径都不能让项目文件替用户决定。

    重构把跨会话/跨项目共享的字段收进应用级 QSettings；权限模式是其中最敏感的
    一项——仓库自带的 `.codepulse/settings.yaml` 若能写 `bypassPermissions`，
    打开这个项目就等于替用户点了「完全访问」。六条断言对应六条落地路径：
    读取隔离、档案优先、全量写入、外观保存不越界、选择性保存不回退、非法值规范化。
    """
    # ① 项目文件里的 permission_mode 不构成用户意图，也不会被迁进应用级档案。
    write_project(tmp_path, permission_mode="bypassPermissions")
    settings.setValue("preferences/theme", "dark")
    settings.sync()
    loaded = panels.load_window_preferences(tmp_path, 1, settings=settings)
    assert loaded.permission_mode == "default", "项目文件把权限模式 seed 进了用户档案"
    assert stored(settings, "permission_mode") == "default"

    # ② 档案里已有的值优先于项目文件（项目文件改成什么都不影响）。
    settings.setValue("preferences/permission_mode", "plan")
    write_project(tmp_path, permission_mode="bypassPermissions")
    settings.sync()
    assert panels.load_window_preferences(tmp_path, 1, settings=settings).permission_mode == "plan"

    # ③ 全量保存把权限模式写进应用级档案（换项目/换会话都跟着用户走），同时项目
    #    文件里不留这个键——仓库能带走的只有项目数据。
    panels.save_window_preferences(tmp_path, replace(Preferences(), permission_mode="acceptEdits"),
                                   settings=settings)
    assert stored(settings, "permission_mode") == "acceptEdits"
    assert "permission_mode" not in panels.preferences_path(tmp_path).read_text(encoding="utf-8"), (
        "权限模式被写进了项目文件：仓库自带的文件就能替用户决定安全设置")

    # ④ 只改外观（主题）时不碰权限键——外观保存不该顺手重写运行时意图。
    settings.writes.clear()
    panels.save_window_preferences(tmp_path, replace(Preferences(), theme="light", permission_mode="plan"),
                                   settings=settings, changed_fields={"theme"})
    assert "preferences/permission_mode" not in settings.writes
    assert stored(settings, "permission_mode") == "acceptEdits"

    # ⑤ 只改字号时，界面里那份过期的权限值不许把已提交的值盖回去。
    panels.save_window_preferences(
        tmp_path, replace(Preferences(), permission_mode="bypassPermissions", chat_font_size=17),
        settings=settings, changed_fields={"chat_font_size"})
    assert stored(settings, "permission_mode") == "acceptEdits", "过期快照覆盖了已提交的权限模式"
    assert int(stored(settings, "chat_font_size")) == 17

    # ⑥ 档案里的非法值被规范成默认值，而不是原样透传给权限引擎。
    settings.setValue("preferences/permission_mode", "borrowed-mode")
    settings.sync()
    assert panels.load_window_preferences(tmp_path, 1, settings=settings).permission_mode == "default"
