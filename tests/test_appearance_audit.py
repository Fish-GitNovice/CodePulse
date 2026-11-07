"""Appearance diagnostics describe successful and failed persistence."""
import json

import pytest
from PySide6.QtCore import QSettings

from codepulse.desktop.settings import desktop_appearance_audit as audit
from codepulse.desktop.shell import desktop_panels as panels
from codepulse.preferences import Preferences


def test_success_and_failed_commit_are_recorded_with_actual_outcomes(tmp_path, monkeypatch):
    settings = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    panels.save_window_preferences(tmp_path, Preferences(theme="dark"), settings=settings,
                                   changed_fields={"theme"})

    def fail(_settings):
        raise OSError("disk unavailable")

    monkeypatch.setattr(panels, "_sync_settings", fail)
    with pytest.raises(OSError, match="disk unavailable"):
        panels.save_window_preferences(tmp_path, Preferences(theme="light"), settings=settings,
                                       changed_fields={"theme"})
    records = [json.loads(line) for line in audit.audit_path(settings).read_text(encoding="utf-8").splitlines()]
    assert [record["event"] for record in records] == ["preferences-saved", "preferences-save-failed"]
    assert records[0]["after"] == {"theme": "dark"}
    assert records[1]["requested"] == {"theme": "light"}
    assert records[1]["source"] == "preferences-save"
    assert records[1]["pid"] and records[1]["time"]
    assert settings.value(panels.THEME_COMMIT_KEY) == "dark"


def test_unwritable_diagnostics_do_not_prevent_saving_theme(tmp_path, monkeypatch):
    settings = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("occupied", encoding="utf-8")
    monkeypatch.setattr(audit, "audit_path", lambda _: blocked / "audit.jsonl")
    panels.save_window_preferences(tmp_path, Preferences(theme="dark"), settings=settings,
                                   changed_fields={"theme"})
    assert settings.value(panels.THEME_COMMIT_KEY) == "dark"
