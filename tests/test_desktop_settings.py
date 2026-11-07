"""One desktop profile must survive different Windows launch contexts."""
from __future__ import annotations

import json
import importlib
import os
from pathlib import Path
import subprocess
import sys

import pytest
from PySide6.QtCore import QByteArray, QSettings

from codepulse.desktop.settings import desktop_settings


def legacy_settings(path, *, theme="dark", wallpaper="blue.png"):
    settings = QSettings(str(path), QSettings.Format.IniFormat)
    settings.setFallbacksEnabled(False)
    settings.setValue("preferences/theme", theme)
    settings.setValue("preferences/theme_committed", theme)
    settings.setValue("background_image", wallpaper)
    settings.setValue("background_image_committed", wallpaper)
    settings.sync()
    assert settings.status() == QSettings.Status.NoError
    return settings


def test_migrates_the_complete_legacy_profile_once(tmp_path):
    legacy = legacy_settings(tmp_path / "legacy.ini")
    geometry = QByteArray(b"\x00\x01\xff\x00saved-window-geometry")
    projects = [str(tmp_path / "CodePulse"), str(tmp_path / "another project")]
    legacy.setValue("geometry", geometry)
    legacy.setValue("projects/paths", projects)
    legacy.setValue("preferences/chat_font_size", 14)
    legacy.setValue("background_zoom", 1.25)
    legacy.sync()
    expected = {key: legacy.value(key) for key in legacy.allKeys()}

    target = tmp_path / "profile" / "desktop.ini"
    migrated = desktop_settings.open_desktop_settings(target, legacy=legacy)
    assert Path(migrated.fileName()).resolve() == target.resolve()
    assert migrated.format() == QSettings.Format.IniFormat
    assert not migrated.fallbacksEnabled()
    assert set(expected).issubset(migrated.allKeys())
    for key, value in expected.items():
        # Numeric INI values reopen as strings unless a type is requested.
        actual = (migrated.value(key, type=type(value))
                  if isinstance(value, (int, float)) else migrated.value(key))
        assert actual == value, key
    assert migrated.value("geometry") == geometry
    assert migrated.value("projects/paths") == projects
    assert target.is_file()


def test_existing_profile_ignores_a_different_legacy_context(tmp_path):
    target = tmp_path / "profile" / "desktop.ini"
    first = desktop_settings.open_desktop_settings(
        target, legacy=legacy_settings(tmp_path / "original.ini"))
    first.setValue("preferences/chat_font_size", 14)
    first.sync()
    before = target.read_bytes()

    conflicting = legacy_settings(tmp_path / "other-context.ini", theme="light", wallpaper="purple.png")
    reopened = desktop_settings.open_desktop_settings(target, legacy=conflicting)
    assert reopened.value("preferences/theme_committed") == "dark"
    assert reopened.value("background_image_committed") == "blue.png"
    assert int(reopened.value("preferences/chat_font_size")) == 14
    assert not reopened.fallbacksEnabled()
    assert target.read_bytes() == before


def test_existing_profile_does_not_even_consult_legacy(tmp_path):
    target = tmp_path / "desktop.ini"
    desktop_settings.open_desktop_settings(
        target, legacy=legacy_settings(tmp_path / "initial.ini"))

    class UnavailableLegacy:
        def __getattr__(self, name):
            raise AssertionError(f"Existing profile consulted legacy: {name}")

    reopened = desktop_settings.open_desktop_settings(target, legacy=UnavailableLegacy())
    assert reopened.value("preferences/theme_committed") == "dark"


def test_unwritable_migration_does_not_return_legacy_or_create_target(tmp_path):
    blocked = tmp_path / "blocked-parent"
    blocked.write_text("a file blocks profile directory creation", encoding="utf-8")
    target = blocked / "desktop.ini"
    legacy = legacy_settings(tmp_path / "legacy.ini")
    with pytest.raises(OSError):
        desktop_settings.open_desktop_settings(target, legacy=legacy)
    assert not target.exists()
    assert legacy.value("preferences/theme_committed") == "dark"


def test_qsettings_sync_error_does_not_publish_partial_profile(tmp_path):
    target = tmp_path / "profile" / "desktop.ini"
    legacy = legacy_settings(tmp_path / "legacy.ini")

    class FailingSettings:
        def __init__(self, *args, **kwargs):
            self.inner = QSettings(*args, **kwargs)

        def status(self):
            return QSettings.Status.AccessError

        def __getattr__(self, name):
            return getattr(self.inner, name)

    with pytest.raises(OSError):
        desktop_settings.open_desktop_settings(
            target, legacy=legacy, settings_factory=FailingSettings)
    assert not target.exists()
    assert legacy.value("background_image_committed") == "blue.png"


def test_malformed_canonical_profile_raises_without_legacy_fallback(tmp_path):
    target = tmp_path / "desktop.ini"
    broken = b"[preferences\ntheme=light\n"
    target.write_bytes(broken)
    legacy = legacy_settings(tmp_path / "legacy.ini")
    with pytest.raises(OSError):
        desktop_settings.open_desktop_settings(target, legacy=legacy)
    assert target.read_bytes() == broken


def test_independent_process_with_other_legacy_values_reads_same_profile(tmp_path):
    target = tmp_path / "profile" / "desktop.ini"
    desktop_settings.open_desktop_settings(
        target, legacy=legacy_settings(tmp_path / "initial.ini"))
    conflicting_path = tmp_path / "other-launch-context.ini"
    legacy_settings(conflicting_path, theme="light", wallpaper="purple.png")
    script = """
import json
import sys
from PySide6.QtCore import QSettings
from codepulse.desktop.settings.desktop_settings import open_desktop_settings
legacy = QSettings(sys.argv[2], QSettings.Format.IniFormat)
settings = open_desktop_settings(sys.argv[1], legacy=legacy)
print(json.dumps({
    'theme': settings.value('preferences/theme_committed'),
    'wallpaper': settings.value('background_image_committed'),
    'file': settings.fileName(),
    'fallbacks': settings.fallbacksEnabled(),
}))
"""
    environment = dict(os.environ)
    source = str(Path(__file__).resolve().parents[1] / "src")
    environment["PYTHONPATH"] = source + os.pathsep + environment.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-c", script, str(target), str(conflicting_path)],
        capture_output=True, text=True, timeout=20, env=environment, check=True)
    actual = json.loads(result.stdout)
    assert actual["theme"] == "dark"
    assert actual["wallpaper"] == "blue.png"
    assert Path(actual["file"]).resolve() == target.resolve()
    assert actual["fallbacks"] is False


def prepare_qa_helper(monkeypatch, canonical):
    from codepulse.desktop import desktop_glass
    from codepulse.desktop.shell import desktop_panels

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    helper = importlib.import_module("_desktop_qa")
    # Track the factories that the script helper replaces, so the test cannot
    # leave its shadow profile installed for another test.
    for name in ("_make_settings", "_background_storage_dir", "_general_chat_project"):
        monkeypatch.setattr(desktop_glass.SilverDesktopApp, name,
                            staticmethod(getattr(desktop_glass.SilverDesktopApp, name)))
    monkeypatch.setattr(desktop_panels, "preferences_path", desktop_panels.preferences_path)
    monkeypatch.setattr(desktop_settings, "settings_path", lambda: canonical)
    return helper, desktop_glass.SilverDesktopApp


def test_qa_prefers_canonical_profile_and_only_overrides_shadow_theme(tmp_path, monkeypatch):
    canonical = tmp_path / "user" / "desktop.ini"
    canonical.parent.mkdir()
    legacy_settings(canonical)
    before = canonical.read_bytes()
    helper, window_class = prepare_qa_helper(monkeypatch, canonical)

    class NoRegistrySettings(QSettings):
        def __init__(self, *args):
            assert args != ("CodePulse", "Desktop"), "QA consulted legacy despite existing canonical profile"
            super().__init__(*args)

    monkeypatch.setattr(helper, "QSettings", NoRegistrySettings)
    helper.isolate_desktop_settings(theme="light", directory=tmp_path / "qa")
    shadow = window_class._make_settings()
    assert shadow.value("background_image_committed") == "blue.png"
    assert shadow.value("preferences/theme") == "light"
    assert shadow.value("preferences/theme_committed") == "light"
    assert canonical.read_bytes() == before


def test_qa_without_canonical_reads_legacy_without_creating_user_profile(tmp_path, monkeypatch):
    canonical = tmp_path / "user" / "desktop.ini"
    legacy = legacy_settings(tmp_path / "legacy.ini")
    helper, window_class = prepare_qa_helper(monkeypatch, canonical)

    def factory(*args):
        return legacy if args == ("CodePulse", "Desktop") else QSettings(*args)

    factory.Format = QSettings.Format
    factory.Status = QSettings.Status
    monkeypatch.setattr(helper, "QSettings", factory)
    helper.isolate_desktop_settings(directory=tmp_path / "qa")
    shadow = window_class._make_settings()
    assert shadow.value("preferences/theme_committed") == "dark"
    assert shadow.value("background_image_committed") == "blue.png"
    assert not canonical.exists()
