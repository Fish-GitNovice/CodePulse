from codepulse.preferences import Preferences, load_preferences, save_preferences


def test_preferences_round_trip(tmp_path):
    path = tmp_path / ".codepulse" / "settings.yaml"
    expected = Preferences(
        provider_index=2,
        provider_key='remembered-model-identity',
        provider_source=str(tmp_path / 'config.yaml'),
        show_usage=False,
        theme="dark",
        max_iterations=50,
        show_elapsed=False,
        show_thinking=False,
        enabled_tools=("read_file", "grep"),
    )

    save_preferences(path, expected)

    assert load_preferences(path, provider_count=3) == expected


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
    path.write_text("version: 2\nchat_font_family: PingFang SC Medium\ntheme: dark\nchat_font_size: 20\n", encoding="utf-8")
    preferences = load_preferences(path, provider_count=1)
    assert preferences.chat_font_family == FONT_FAMILY
    assert preferences.theme == "dark" and preferences.chat_font_size == 20
    save_preferences(path, preferences)
    assert load_preferences(path, provider_count=1) == preferences


def test_custom_font_remains_selectable_after_upgrade(tmp_path):
    path = tmp_path / "settings.yaml"
    preferences = Preferences(chat_font_family="PingFang SC Medium")
    save_preferences(path, preferences)
    assert load_preferences(path, provider_count=1).chat_font_family == "PingFang SC Medium"


def test_invalid_numeric_fields_do_not_reset_a_valid_saved_theme(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text(
        "version: invalid\ntheme: dark\nprovider_index: bad\nmax_iterations: bad\n"
        "glass_opacity: bad\nchat_font_size: 19\nshow_usage: false\n",
        encoding="utf-8",
    )
    loaded = load_preferences(path, provider_count=2)
    assert loaded.theme == "dark"
    assert loaded.chat_font_size == 19
    assert loaded.show_usage is False
    assert loaded.provider_index == 0
    assert loaded.max_iterations == Preferences().max_iterations
    assert loaded.glass_opacity == Preferences().glass_opacity
