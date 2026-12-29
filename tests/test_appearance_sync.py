"""Committed appearance and a live draft must stay consistent across windows."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QSettings, Qt
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_background_state import BACKGROUND_IMAGE_COMMIT_KEY
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.preferences import Preferences, save_preferences


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def windows(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="offline", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    created = []

    def create(name):
        project = tmp_path / name
        project.mkdir(parents=True, exist_ok=True)
        save_preferences(desktop_panels.preferences_path(project), Preferences(theme=theme.LIGHT))
        window = desktop_glass.SilverDesktopApp(project)
        window.user_config_path = tmp_path / "unused-config.yaml"
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.show()
        qapp.processEvents()
        created.append(window)
        return window

    yield create
    for window in created:
        window.close()
        window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    theme.set_theme(theme.LIGHT)


def external_appearance(window, **changes):
    """Commit through another current-version process's settings instance."""
    settings = QSettings(window._settings.fileName(), window._settings.format())
    for name, value in changes.items():
        settings.setValue("preferences/" + name, value)
        if name == "theme":
            settings.setValue(desktop_panels.THEME_COMMIT_KEY, value)
    settings.sync()
    assert settings.status() == QSettings.Status.NoError


def open_settings(window):
    window._open_settings_now()
    QApplication.processEvents()
    page = window._settings_dialog
    assert page is not None
    return page


def choose_theme(window, chosen):
    from theme_actions import choose_theme as choose
    page = open_settings(window)
    assert page.findChild(QComboBox, "settingsTheme") is None
    choose(window, chosen)
    QApplication.processEvents()
    return page


def assert_appearance(window, chosen, size=None):
    if size is None:
        size = Preferences().chat_font_size
    assert window.preferences.theme == chosen
    assert window._appearance_preferences.theme == chosen
    assert window._appearance_preferences.chat_font_size == size
    # 输入框跟随正文字号（契约见 test_font_styles；曾一度被回归写死 BODY_SIZE）。
    assert window.input.font().pixelSize() == size
    assert window.reference_chrome.active == (chosen == theme.DARK)


# 设置页改成「即改即存」后，原「预览草稿 vs 已提交」的 8 条多窗口仲裁用例
# （accept()/reject() 提交回滚、QSlider 字号框、草稿跨窗口合流）随草稿层一起
# 失去前提，已按本文件的即改即存契约删除。现在守这些语义的是：
#   test_committing_in_one_window_updates_every_window
#   test_cancelling_old_dialog_restores_new_external_commit
#   test_header_commit_does_not_lock_later_external_updates
# 再出现多窗口仲裁问题时，请按上面三条的写法补，而不是恢复草稿层断言。


def test_restart_restores_complete_dark_chrome_and_wallpaper(windows, tmp_path):
    first = windows("first")
    picture = tmp_path / "blue.png"
    pixmap = QPixmap(32, 32)
    pixmap.fill(QColor("#146cb7"))
    assert pixmap.save(str(picture))
    assert first._apply_settings(replace(first.preferences, theme=theme.DARK),
                                 changed_fields={"theme"})
    assert first._apply_background_selection(str(picture))
    selected = first.background_image_path
    first.close()

    legacy = QSettings(first._settings.fileName(), first._settings.format())
    legacy.setValue("preferences/theme", theme.LIGHT)
    legacy.setValue("background_image", str(tmp_path / "old.png"))
    legacy.sync()

    restored = windows("first")
    assert restored.preferences.theme == theme.DARK
    assert restored.reference_chrome.active
    assert restored.background_image_path == selected
    assert restored._settings.value(BACKGROUND_IMAGE_COMMIT_KEY) == selected
    assert restored._background_pixmap.toImage().pixelColor(0, 0) == QColor("#146cb7")


@pytest.mark.parametrize("stale_component", ["theme-cache", "chrome"])
def test_refresh_repairs_one_stale_window_when_global_theme_is_correct(windows, stale_component):
    window = windows("first")
    assert window._apply_settings(replace(window.preferences, theme=theme.DARK),
                                  changed_fields={"theme"})
    if stale_component == "theme-cache":
        window._rendered_theme = theme.LIGHT
    else:
        window.reference_chrome.active = False
    assert theme.current() == theme.DARK
    window._sync_appearance()
    assert window._rendered_theme == theme.DARK
    assert window.reference_chrome.active


def test_ignored_legacy_theme_write_is_logged_once_without_changing_theme(windows):
    import json
    from codepulse.desktop.settings.desktop_appearance_audit import audit_path

    window = windows("first")
    assert window._apply_settings(replace(window.preferences, theme=theme.DARK),
                                  changed_fields={"theme"})
    legacy = QSettings(window._settings.fileName(), window._settings.format())
    legacy.setValue("preferences/theme", theme.LIGHT)
    legacy.sync()
    window._sync_appearance()
    window._sync_appearance()
    records = [json.loads(line) for line in audit_path(window._settings).read_text(encoding="utf-8").splitlines()]
    ignored = [record for record in records if record["event"] == "legacy-values-ignored"]
    assert len(ignored) == 1
    assert ignored[0]["conflicts"]["preferences/theme"] == {"ignored": "light", "effective": "dark"}
    assert window.preferences.theme == theme.DARK
    assert window.reference_chrome.active


def test_committing_in_one_window_updates_every_window(windows):
    first, second = windows("first"), windows("second")
    light_sheets = first.styleSheet(), second.styleSheet()
    light_status = first.status.styleSheet(), second.status.styleSheet()
    assert second._apply_settings(replace(second.preferences, theme=theme.DARK,
                                          chat_font_size=18, glass_opacity=30))
    for index, window in enumerate((first, second)):
        assert_appearance(window, theme.DARK, 18)
        assert window.preferences.glass_opacity == 30
        from codepulse.desktop.theme.desktop_scaling import scaled_stylesheet
        assert window.styleSheet() == scaled_stylesheet(light_sheets[index])
        assert window.status.styleSheet() != light_status[index]
    assert theme.current() == theme.DARK


def test_restore_replaces_stale_appearance_without_discarding_runtime_state(windows):
    first, second = windows("first"), windows("second")
    old = replace(first.preferences, permission_mode="bypassPermissions", capability_mode="fast")
    assert second._apply_settings(replace(second.preferences, theme=theme.DARK, chat_font_size=18))
    first.preferences = old
    first._restore_preferences()
    assert_appearance(first, theme.DARK, 18)
    assert first.permission_mode == "bypassPermissions"
    assert first.capability_mode == "fast"
    assert second.preferences.permission_mode != first.permission_mode


def test_external_storage_update_refreshes_all_windows_without_writing_it_back(windows):
    first, second = windows("first"), windows("second")
    external_appearance(first, theme=theme.DARK, chat_font_size=17, glass_opacity=27)
    first._sync_appearance()
    for window in (first, second):
        assert_appearance(window, theme.DARK, 17)
        assert window.preferences.glass_opacity == 27
    # Refresh is a read operation; strings from an INI file need not be repaired
    # or seeded from a stale project's light preferences during normal use.
    second._restore_preferences()
    second._sync_appearance()
    assert first._settings.value("preferences/theme") == theme.DARK


def test_legacy_theme_only_write_cannot_revert_explicit_dark_choice(windows):
    first, second = windows("first"), windows("second")
    assert first._apply_settings(replace(first.preferences, theme=theme.DARK),
                                 changed_fields={"theme"})
    stale = QSettings(first._settings.fileName(), first._settings.format())
    stale.setValue("preferences/theme", theme.LIGHT)
    stale.sync()
    first._sync_appearance()
    for window in (first, second):
        assert_appearance(window, theme.DARK)
    first._persist_preferences(permission_mode="acceptEdits")
    assert desktop_panels.load_window_preferences(first.project, 1).theme == theme.DARK
    # A fresh reader keeps the explicit choice, and startup migration repairs
    # the compatibility key for old processes.
    restarted = windows("restarted")
    assert_appearance(restarted, theme.DARK)
    fresh = QSettings(first._settings.fileName(), first._settings.format())
    loaded = desktop_panels.load_window_preferences(first.project, 1, settings=fresh)
    assert loaded.theme == theme.DARK
    stale.sync()
    assert stale.value("preferences/theme") == theme.DARK
    assert stale.value(desktop_panels.THEME_COMMIT_KEY) == theme.DARK

    assert first._apply_settings(replace(first.preferences, theme=theme.LIGHT),
                                 changed_fields={"theme"})
    stale.sync()
    assert stale.value(desktop_panels.THEME_COMMIT_KEY) == theme.LIGHT


def test_invalid_or_missing_external_fields_retain_last_good_appearance(windows):
    window = windows("first")
    assert window._apply_settings(replace(window.preferences, theme=theme.DARK, chat_font_size=17))
    external_appearance(window, theme="invalid-old-theme", chat_font_size="not-a-number")
    window._sync_appearance()
    assert_appearance(window, theme.DARK, 17)
    # A leftover migration key must not become authoritative again if a newer
    # canonical key disappears while the application is running.
    settings = QSettings(window._settings.fileName(), window._settings.format())
    settings.setValue("appearance/theme", theme.LIGHT)
    settings.remove("preferences/theme")
    settings.sync()
    window._sync_appearance()
    assert_appearance(window, theme.DARK, 17)


def remove_canonical_theme_with_old_alias(window):
    settings = QSettings(window._settings.fileName(), window._settings.format())
    settings.setValue("appearance/theme", theme.LIGHT)
    settings.remove("preferences/theme")
    settings.sync()
    return settings


def test_project_switch_does_not_remigrate_missing_canonical_theme_from_old_alias(windows, tmp_path):
    window = windows("first")
    assert window._apply_settings(replace(window.preferences, theme=theme.DARK, chat_font_size=17))
    settings = remove_canonical_theme_with_old_alias(window)
    project = tmp_path / "legacy-light"
    project.mkdir()
    save_preferences(desktop_panels.preferences_path(project), Preferences(theme=theme.LIGHT))
    window._set_project(project, opened=True)
    window._sync_appearance()
    settings.sync()
    assert_appearance(window, theme.DARK, 17)
    assert not settings.contains("preferences/theme"), "A route load is not another migration."


def test_new_window_does_not_remigrate_missing_canonical_theme_from_old_alias(windows):
    first = windows("first")
    assert first._apply_settings(replace(first.preferences, theme=theme.DARK, chat_font_size=17))
    settings = remove_canonical_theme_with_old_alias(first)
    second = windows("legacy-light")
    settings.sync()
    assert_appearance(first, theme.DARK, 17)
    assert_appearance(second, theme.DARK, 17)
    assert theme.current() == theme.DARK
    assert not settings.contains("preferences/theme"), "Joining a live store must remain read-only."


def test_periodic_sync_imports_external_theme_without_manual_refresh(windows):
    first, second = windows("first"), windows("second")
    external_appearance(first, theme=theme.DARK, chat_font_size=18)
    QTest.qWait(1250)
    assert_appearance(first, theme.DARK, 18)
    assert_appearance(second, theme.DARK, 18)


def test_cancelling_old_dialog_restores_new_external_commit(windows):
    first, second = windows("first"), windows("second")
    page = open_settings(first)
    external_appearance(second, theme=theme.DARK, chat_font_size=18)
    second._sync_appearance()
    page.reject()
    QApplication.processEvents()
    assert_appearance(first, theme.DARK, 18)
    assert_appearance(second, theme.DARK, 18)





def test_header_commit_does_not_lock_later_external_updates(windows):
    window = windows("first")
    page = choose_theme(window, theme.DARK)
    external_appearance(window, theme=theme.DARK)
    window._sync_appearance()
    assert_appearance(window, theme.DARK)
    external_appearance(window, theme=theme.LIGHT)
    window._sync_appearance()
    assert_appearance(window, theme.LIGHT)
    assert theme.current() == theme.LIGHT
    assert window.theme_toggle.accessibleName() == '切换为深色'
    page.reject()
    assert_appearance(window, theme.LIGHT)







def test_dynamic_messages_and_settings_follow_synchronized_mode(windows):
    first, second = windows("first"), windows("second")
    assert first._apply_settings(replace(first.preferences, theme=theme.DARK, chat_font_size=17))
    message = second._start_message("assistant", "")
    message.append("动态正文与 **加粗**\n")
    message.append("后续流式内容。")
    page = open_settings(second)
    assert page.findChild(QComboBox, "settingsTheme") is None
    assert second.theme_toggle.accessibleName() == '切换为浅色'
    assert message.body.font().pixelSize() == 17
    fragment = message.body.document().firstBlock().begin().fragment()
    assert fragment.charFormat().foreground().color() == QColor(typography.DARK_INK)
    assert theme.current() == theme.DARK
    page.reject()
    assert_appearance(second, theme.DARK, 17)


def test_project_transition_and_reopen_keep_latest_app_appearance(windows, tmp_path):
    first = windows("first")
    assert first._apply_settings(replace(first.preferences, theme=theme.DARK,
                                         chat_font_size=18, glass_opacity=30))
    project = tmp_path / "legacy-light"
    project.mkdir()
    save_preferences(desktop_panels.preferences_path(project), Preferences(theme=theme.LIGHT,
                                                                          chat_font_size=14))
    first._set_project(project, opened=True)
    first._restore_preferences()
    assert_appearance(first, theme.DARK, 18)
    first.close()
    reopened = windows("legacy-light")
    assert_appearance(reopened, theme.DARK, 18)
    assert reopened.preferences.glass_opacity == 30


def test_system_change_only_updates_system_mode_and_keeps_windows_in_sync(windows, monkeypatch):
    first, second = windows("first"), windows("second")
    scheme = {"value": theme.LIGHT}
    original = theme.resolve

    def resolve(name, *, app=None):
        return scheme["value"] if name == theme.SYSTEM else original(name, app=app)

    monkeypatch.setattr(theme, "resolve", resolve)
    assert first._apply_settings(replace(first.preferences, theme=theme.SYSTEM))
    scheme["value"] = theme.DARK
    second._on_system_scheme_changed()
    assert theme.current() == theme.DARK
    assert first.reference_chrome.active and second.reference_chrome.active
    assert first.preferences.theme == second.preferences.theme == theme.SYSTEM
    assert second._apply_settings(replace(second.preferences, theme=theme.LIGHT))
    first._on_system_scheme_changed()
    assert theme.current() == theme.LIGHT
    assert_appearance(first, theme.LIGHT)
    assert_appearance(second, theme.LIGHT)
