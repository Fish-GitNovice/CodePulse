"""Settings open cleanly, preserve unedited state, and observe external config changes."""
from __future__ import annotations

from dataclasses import replace
import json

import pytest
import yaml
from PySide6.QtWidgets import QApplication

from codepulse.config import ConfigError, project_config_path
from codepulse.media import image_generation as images
from test_desktop_model_settings import qapp, window  # noqa: F401


def test_unvisited_tool_state_is_preserved_across_general_edits(window):
    window._apply_settings(replace(window.preferences, enabled_tools=("read",)))
    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    ack = json.loads(bridge.savePreferencesWithAck(json.dumps({"usage": not window.preferences.show_usage})))
    assert ack["ok"] is True
    assert window.enabled_tools == {"read"}
    assert bridge.build_initial_state()["enabledTools"] == ["read"]
    ack2 = json.loads(bridge.savePreferencesWithAck(json.dumps({"enabledTools": ["read", "run"]})))
    assert ack2["ok"] is True
    assert window.enabled_tools == {"read", "run"}
    dialog.reject()


def test_reopen_reuses_cached_window_and_refreshes_external_model_and_video_changes(window):
    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    path = project_config_path(window.project)
    original = yaml.safe_load(path.read_text(encoding="utf-8"))

    for text, address in (("first", "http://video-a.invalid"), ("second", "http://video-b.invalid")):
        workflow = {"1": {"class_type": "ExampleNode", "inputs": {"text": text}}}
        raw = dict(original)
        raw["video_generation"] = {"workflow": workflow, "base_url": address}
        raw["providers"] = [*original["providers"], {
            "name": f"ext-{text}", "protocol": "openai-compat", "model": f"model-{text}",
            "api_key": "test-key",
        }]
        path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        window._reload_model_config()
        QApplication.processEvents()
        state = bridge.build_initial_state()
        assert state["comfyui"]["videoUrl"] == address
        assert any(f"model-{text}" in g["models"] for g in state["providers"])

    dialog.reject()


def test_new_snapshot_observes_external_file_changes_and_mapping_reads_are_safe(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("value: old\n", encoding="utf-8")
    snapshot = images.MappingSnapshot()
    assert snapshot(path) == {"value": "old"}
    path.write_text("value: new\n", encoding="utf-8")
    assert images.read_mapping(path) == images.MappingSnapshot()(path) == {"value": "new"}
    snapshot.clear()
    assert snapshot(path) == {"value": "new"}
    path.write_text("danger: !!python/object/apply:builtins.print [not allowed]\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        images.read_mapping(path)
    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    with pytest.raises(ConfigError):
        images.read_mapping(path)
