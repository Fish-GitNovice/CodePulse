from codepulse.preferences import Preferences, load_preferences, save_preferences


def test_typography_defaults_and_explicit_linked_size(tmp_path):
    path = tmp_path / 'preferences.yaml'
    defaults = load_preferences(path, 1)
    assert (defaults.chat_font_size, defaults.ui_font_size, defaults.code_font_size) == (16, 14, 14)
    save_preferences(path, Preferences(chat_font_size=18, ui_font_size=0, code_font_size=12))
    saved = load_preferences(path, 1)
    assert (saved.chat_font_size, saved.ui_font_size, saved.code_font_size) == (18, 0, 12)


def test_git_tools_migrate_old_defaults_and_preserve_opt_out(tmp_path):
    from codepulse.git_specs import GIT_TOOL_NAMES
    from codepulse.preferences import preferences_from_mapping
    added = set(GIT_TOOL_NAMES)
    old = [name for name in Preferences.enabled_tools if name not in added]
    assert added <= set(preferences_from_mapping({'enabled_tools': old}, 1).enabled_tools)
    opted_out = preferences_from_mapping({'enabled_tools': old, 'git_tools_version': 1}, 1)
    assert not added & set(opted_out.enabled_tools)
    assert preferences_from_mapping({'enabled_tools': ['read', 'run']}, 1).enabled_tools == ('read', 'run')
    path = tmp_path / 'git-preferences.yaml'
    save_preferences(path, opted_out)
    assert not added & set(load_preferences(path, 1).enabled_tools)
    before_terminal = [name for name in old if name != 'terminal_screenshot']
    assert added | {'terminal_screenshot'} <= set(preferences_from_mapping({'enabled_tools': before_terminal}, 1).enabled_tools)


def test_desktop_git_tools_migration_persists_marker(tmp_path):
    from PySide6.QtCore import QSettings
    from codepulse.desktop.shell import desktop_panels
    from codepulse.git_specs import GIT_TOOL_NAMES
    settings = QSettings(str(tmp_path / 'git.ini'), QSettings.Format.IniFormat)
    old = [name for name in Preferences.enabled_tools if name not in GIT_TOOL_NAMES]
    key = desktop_panels._preference_key
    settings.setValue(key('enabled_tools'), old)
    migrated = desktop_panels._apply_stored_preferences(Preferences(), settings, 1)
    assert set(GIT_TOOL_NAMES) <= set(migrated.enabled_tools)
    assert int(settings.value(key('git_tools_version'))) == 1
    settings.setValue(key('enabled_tools'), old)
    loaded = desktop_panels._apply_stored_preferences(Preferences(), settings, 1)
    assert not set(GIT_TOOL_NAMES) & set(loaded.enabled_tools)


def test_terminal_tool_upgrades_default_once_and_keeps_custom_lists(tmp_path):
    from codepulse.preferences import preferences_from_mapping
    old = [name for name in Preferences.enabled_tools if name != 'terminal_screenshot']
    assert 'terminal_screenshot' in preferences_from_mapping({'enabled_tools': old}, 1).enabled_tools
    opted_out = preferences_from_mapping({'enabled_tools': old, 'terminal_tools_version': 1}, 1)
    assert 'terminal_screenshot' not in opted_out.enabled_tools
    assert preferences_from_mapping({'enabled_tools': ['read', 'run']}, 1).enabled_tools == ('read', 'run')
    path = tmp_path / 'settings.yaml'
    save_preferences(path, opted_out)
    assert 'terminal_screenshot' not in load_preferences(path, 1).enabled_tools


def test_desktop_terminal_tool_migration_preserves_subsequent_opt_out(tmp_path):
    from PySide6.QtCore import QSettings
    from codepulse.desktop.shell import desktop_panels
    settings = QSettings(str(tmp_path / 'terminal.ini'), QSettings.Format.IniFormat)
    old = [name for name in Preferences.enabled_tools if name != 'terminal_screenshot']
    key = desktop_panels._preference_key
    settings.setValue(key('enabled_tools'), old)
    migrated = desktop_panels._apply_stored_preferences(Preferences(), settings, 1)
    assert 'terminal_screenshot' in migrated.enabled_tools
    assert int(settings.value(key('terminal_tools_version'))) == 1
    settings.setValue(key('enabled_tools'), old)
    loaded = desktop_panels._apply_stored_preferences(Preferences(), settings, 1)
    assert 'terminal_screenshot' not in loaded.enabled_tools


def test_automation_default_upgrade_preserves_subsequent_opt_out_and_custom_lists():
    from codepulse.preferences import preferences_from_mapping
    old = [name for name in Preferences.enabled_tools if name not in {'browser', 'browser_snapshot', 'schedule', 'schedule_list'}]
    assert 'browser' in preferences_from_mapping({'enabled_tools': old}, 1).enabled_tools
    assert 'browser' not in preferences_from_mapping({'enabled_tools': old, 'automation_tools_version': 1}, 1).enabled_tools
    assert preferences_from_mapping({'enabled_tools': ['read']}, 1).enabled_tools == ('read',)


def test_ui_review_migration_is_once_only_and_keeps_restricted_lists(tmp_path):
    from codepulse.preferences import preferences_from_mapping
    old = [name for name in Preferences.enabled_tools if name != 'review_ui']
    upgraded = preferences_from_mapping({'enabled_tools': old}, 1)
    assert 'review_ui' in upgraded.enabled_tools
    assert 'review_ui' not in preferences_from_mapping({'enabled_tools': old, 'ui_tools_version': 1}, 1).enabled_tools
    assert preferences_from_mapping({'enabled_tools': ['read', 'run']}, 1).enabled_tools == ('read', 'run')
    path = tmp_path / 'preferences.yaml'
    save_preferences(path, upgraded)
    assert 'review_ui' in load_preferences(path, 1).enabled_tools


def test_legacy_runtime_values_are_ignored_and_not_written_back(tmp_path):
    import yaml
    from codepulse.runtime_policy import MAX_AGENT_ITERATIONS
    path = tmp_path / 'settings.yaml'
    path.write_text('version: 3\nmax_iterations: 1\nauto_expand_artifacts: false\ntheme: dark\n'
                    'permission_mode: acceptEdits\nshow_usage: false\n', encoding='utf-8')
    loaded = load_preferences(path, 1)
    assert loaded.max_iterations == MAX_AGENT_ITERATIONS
    assert loaded.auto_expand_artifacts is True
    assert loaded.theme == 'dark' and loaded.permission_mode == 'acceptEdits'
    assert loaded.show_usage is False
    save_preferences(path, loaded)
    data = yaml.safe_load(path.read_text(encoding='utf-8'))
    assert 'max_iterations' not in data and 'auto_expand_artifacts' not in data


def test_preferences_round_trip(tmp_path):
    path = tmp_path / ".codepulse" / "settings.yaml"
    expected = Preferences(
        provider_index=2,
        provider_key='remembered-model-identity',
        provider_source=str(tmp_path / 'config.yaml'),
        show_usage=False,
        theme="dark",
        show_elapsed=False,
        show_thinking=False,
        enabled_tools=("read", "search"),
    )

    save_preferences(path, expected)

    assert load_preferences(path, provider_count=3) == expected


def test_document_tools_upgrade_old_default_once_and_keep_custom_optouts(tmp_path):
    from codepulse.preferences import preferences_from_mapping
    added = {'read_document_image', 'validate_file'}
    old = [name for name in Preferences.enabled_tools if name not in added]
    upgraded = preferences_from_mapping({'enabled_tools': old}, 1)
    assert added <= set(upgraded.enabled_tools)
    assert preferences_from_mapping({'enabled_tools': ['read', 'search']}, 1).enabled_tools == ('read', 'search')
    opted_out = preferences_from_mapping({'enabled_tools': old, 'document_tools_version': 1}, 1)
    assert not added & set(opted_out.enabled_tools)
    path = tmp_path / 'settings.yaml'
    save_preferences(path, opted_out)
    assert not added & set(load_preferences(path, 1).enabled_tools)


def test_desktop_document_tools_migration_persists_and_respects_later_optout(tmp_path):
    from PySide6.QtCore import QSettings
    from codepulse.desktop.shell import desktop_panels
    settings = QSettings(str(tmp_path / 'app.ini'), QSettings.Format.IniFormat)
    added = {'read_document_image', 'validate_file'}
    old = [name for name in Preferences.enabled_tools if name not in added]
    key = desktop_panels._preference_key
    settings.setValue(key('enabled_tools'), old)
    migrated = desktop_panels._apply_stored_preferences(Preferences(), settings, 1)
    assert added <= set(migrated.enabled_tools)
    assert int(settings.value(key('document_tools_version'))) == 1
    settings.setValue(key('enabled_tools'), old)
    loaded = desktop_panels._apply_stored_preferences(Preferences(), settings, 1)
    assert not added & set(loaded.enabled_tools)


def test_desktop_ui_review_migrates_existing_profile_and_preserves_later_optout(tmp_path):
    from PySide6.QtCore import QSettings
    from codepulse.desktop.shell import desktop_panels
    settings = QSettings(str(tmp_path / 'ui-review.ini'), QSettings.Format.IniFormat)
    old = [name for name in Preferences.enabled_tools if name != 'review_ui']
    key = desktop_panels._preference_key
    settings.setValue(key('enabled_tools'), old)
    migrated = desktop_panels._apply_stored_preferences(Preferences(), settings, 1)
    assert 'review_ui' in migrated.enabled_tools
    assert int(settings.value(key('ui_tools_version'))) == 1
    settings.setValue(key('enabled_tools'), old)
    loaded = desktop_panels._apply_stored_preferences(Preferences(), settings, 1)
    assert 'review_ui' not in loaded.enabled_tools


def test_preferences_fall_back_for_invalid_provider_index(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text("provider_index: 8\nshow_usage: false\n", encoding="utf-8")

    assert load_preferences(path, provider_count=2) == Preferences(show_usage=False)


def test_malformed_preferences_use_defaults(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text("[broken", encoding="utf-8")

    assert load_preferences(path, provider_count=1) == Preferences()


def test_capability_mode_round_trip(tmp_path):
    path = tmp_path / "settings.yaml"
    save_preferences(path, Preferences(capability_mode="thorough"))

    assert load_preferences(path, provider_count=1).capability_mode == "thorough"


def test_capability_mode_invalid_falls_back_to_balanced(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text("capability_mode: turbo\n", encoding="utf-8")

    assert load_preferences(path, provider_count=1).capability_mode == "balanced"


def test_legacy_default_font_migrates_without_resetting_other_preferences(tmp_path):
    from codepulse.font_catalog import FONT_FAMILY
    path = tmp_path / "settings.yaml"
    path.write_text("version: 2\nchat_font_family: PingFang SC Medium\ntheme: dark\nchat_font_size: 17\n", encoding="utf-8")
    preferences = load_preferences(path, provider_count=1)
    assert preferences.chat_font_family == FONT_FAMILY
    assert preferences.theme == "dark" and preferences.chat_font_size == 17
    save_preferences(path, preferences)
    assert load_preferences(path, provider_count=1) == preferences


def test_previous_rounded_default_migrates_to_unified_font_without_resetting_preferences(tmp_path):
    from codepulse.font_catalog import BUNDLED_FAMILY, FONT_FAMILY
    from codepulse.preferences import preferences_from_mapping

    loaded = preferences_from_mapping({'chat_font_family': BUNDLED_FAMILY, 'chat_font_size': 18,
                                       'theme': 'dark'}, provider_count=1)
    assert loaded.chat_font_family == FONT_FAMILY
    assert loaded.chat_font_size == 18 and loaded.theme == 'dark'
    # Removed bundled rounded font cleanly falls back to unified default on load.
    path = tmp_path / "settings.yaml"
    save_preferences(path, Preferences(chat_font_family=BUNDLED_FAMILY))
    assert load_preferences(path, provider_count=1).chat_font_family == FONT_FAMILY


def test_custom_font_remains_selectable_after_upgrade(tmp_path):
    path = tmp_path / "settings.yaml"
    preferences = Preferences(chat_font_family="PingFang SC Medium")
    save_preferences(path, preferences)
    assert load_preferences(path, provider_count=1).chat_font_family == "PingFang SC Medium"


def test_invalid_numeric_fields_do_not_reset_a_valid_saved_theme(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text(
        "version: invalid\ntheme: dark\nprovider_index: bad\nmax_iterations: bad\n"
        "glass_opacity: bad\nchat_font_size: 16\nshow_usage: false\n",
        encoding="utf-8",
    )
    loaded = load_preferences(path, provider_count=2)
    assert loaded.theme == "dark"
    assert loaded.chat_font_size == 16
    assert loaded.show_usage is False
    assert loaded.provider_index == 0
    assert loaded.max_iterations == Preferences().max_iterations
    assert loaded.glass_opacity == Preferences().glass_opacity


def test_renamed_tools_in_old_settings_keep_their_switches(tmp_path):
    """改名前存下的工具开关必须继续生效。

    read_file / bash / glob 这些老名字在设置里躺了很久；改名后如果直接按
    "未知工具"过滤掉，用户升级后会以为所有内置工具都被关掉了。
    """
    path = tmp_path / "settings.yaml"
    path.write_text(
        "version: 3\nnetwork_tools_version: 2\n"
        "enabled_tools: [read_file, bash, glob, web_search]\n",
        encoding="utf-8",
    )
    loaded = load_preferences(path, 1)
    assert loaded.enabled_tools == ("read", "run", "find", "web_search")


def test_startup_animation_defaults_on_and_round_trips(tmp_path):
    """启动动画开关：缺省开启，显式关闭经 YAML 完整往返，非法值回落默认。"""
    from codepulse.preferences import preferences_from_mapping

    assert preferences_from_mapping({}, 1).startup_animation is True
    assert preferences_from_mapping({"startup_animation": False}, 1).startup_animation is False
    # QSettings 往返可能把 bool 变字符串：非 bool 一律回落默认，而不是当 False 吞掉。
    assert preferences_from_mapping({"startup_animation": "false"}, 1).startup_animation is True

    path = tmp_path / "settings.yaml"
    save_preferences(path, Preferences(startup_animation=False))
    assert load_preferences(path, 1).startup_animation is False


def test_provider_quota_enabled_defaults_off_and_round_trips(tmp_path):
    """提供商额度插件开关：默认关闭，True/False 经 YAML 完整往返，非法值回落 base。"""
    from codepulse.preferences import preferences_from_mapping

    assert Preferences().provider_quota_enabled is False
    assert preferences_from_mapping({}, 1).provider_quota_enabled is False
    assert preferences_from_mapping({"provider_quota_enabled": True}, 1).provider_quota_enabled is True
    assert preferences_from_mapping({"provider_quota_enabled": "true"}, 1).provider_quota_enabled is False
    assert preferences_from_mapping(
        {"provider_quota_enabled": "bad"},
        1,
        fallback=Preferences(provider_quota_enabled=True),
    ).provider_quota_enabled is True

    path = tmp_path / "settings.yaml"
    save_preferences(path, Preferences(provider_quota_enabled=True))
    assert load_preferences(path, 1).provider_quota_enabled is True
    save_preferences(path, Preferences(provider_quota_enabled=False))
    assert load_preferences(path, 1).provider_quota_enabled is False
