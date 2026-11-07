"""Keep desktop QA writes in a disposable copy of the user's settings."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile

from PySide6.QtCore import QSettings


_sandboxes = []


def isolate_desktop_settings(*, theme=None, copy_current=True, directory=None):
    """Install the shadow factories before constructing any desktop window.

    Read the real profile only when requested. Theme overrides update both
    compatibility and committed keys so the appearance timer sees the same
    choice as startup. Wallpaper assets and compatibility YAML writes also
    stay inside the sandbox.
    """
    from codepulse.desktop import desktop_glass
    from codepulse.desktop.shell import desktop_panels

    if theme not in {None, "keep", "light", "dark", "system"}:
        raise ValueError(f"Unknown QA theme: {theme}")
    if directory is None:
        temporary = tempfile.TemporaryDirectory(prefix="codepulse-desktop-qa-")
        _sandboxes.append(temporary)
        directory = temporary.name
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    ini = root / "desktop.ini"
    shadow = QSettings(str(ini), QSettings.Format.IniFormat)
    shadow.setFallbacksEnabled(False)
    if copy_current:
        from codepulse.desktop.settings.desktop_settings import settings_path

        canonical = settings_path()
        # QA must never create or migrate the real profile as a side effect.
        # A pre-migration install can still be copied directly from legacy.
        real = (QSettings(str(canonical), QSettings.Format.IniFormat)
                if canonical.exists() else QSettings("CodePulse", "Desktop"))
        real.setFallbacksEnabled(False)
        real.sync()
        if real.status() != QSettings.Status.NoError:
            raise OSError("Unable to read the current desktop settings for QA")
        for key in real.allKeys():
            shadow.setValue(key, real.value(key))
    if theme not in {None, "keep"}:
        shadow.setValue("preferences/theme", theme)
        shadow.setValue(desktop_panels.THEME_COMMIT_KEY, theme)
    shadow.sync()
    if shadow.status() != QSettings.Status.NoError:
        raise OSError("Unable to create the desktop QA settings sandbox")

    desktop_glass.SilverDesktopApp._make_settings = staticmethod(
        lambda: QSettings(str(ini), QSettings.Format.IniFormat))
    desktop_glass.SilverDesktopApp._general_chat_project = staticmethod(
        lambda: root / "general-chats")
    desktop_glass.SilverDesktopApp._background_storage_dir = staticmethod(
        lambda: root / "desktop-backgrounds")

    source_path = getattr(desktop_panels.preferences_path, "_qa_source",
                          desktop_panels.preferences_path)

    def preferences_path(project):
        source = source_path(project)
        key = hashlib.sha256(str(source.resolve()).encode("utf-8")).hexdigest()
        target = root / "project-settings" / key / "settings.yaml"
        if not target.exists() and source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
        return target

    preferences_path._qa_source = source_path
    desktop_panels.preferences_path = preferences_path
    return root
