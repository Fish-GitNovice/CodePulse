"""Exercise the header action; system mode remains a legacy storage contract."""
from dataclasses import replace

from PySide6.QtWidgets import QApplication
from codepulse.desktop.theme import desktop_theme as theme


def choose_theme(window, mode):
    if mode == theme.SYSTEM:
        # No system-theme selector is exposed. Existing saved settings still
        # follow system notifications until the user chooses an explicit mode.
        assert window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'})
    else:
        for _ in range(2):
            if theme.current() == mode and window.preferences.theme == mode:
                break
            window.theme_toggle.click()
            reveal = getattr(window, '_theme_reveal', None)
            if reveal is not None:
                reveal.finish()
            QApplication.processEvents()
    assert window.preferences.theme == mode
