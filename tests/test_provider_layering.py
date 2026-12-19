"""Layered model provider configuration: user + project + magpie merge and origin-aware saving."""

from __future__ import annotations

import json
import yaml
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

from codepulse.config import (
    ConfigError,
    ProviderConfig,
    load_effective,
    load_merged,
    project_config_path,
    save_providers,
)
from codepulse.desktop import desktop_glass


_USER_YAML = """
providers:
  - name: user-a
    protocol: openai-compat
    base_url: https://user-a.example/v1
    api_key: sk-user-alpha-123456
    model: user-model-a
  - name: shared-name
    protocol: openai-compat
    base_url: https://user-shared.example/v1
    api_key: sk-user-shared-123456
    model: user-shared-model
"""

_PROJECT_YAML = """
providers:
  - name: proj-only
    protocol: openai-compat
    base_url: https://proj.example/v1
    api_key: sk-proj-only-123456
    model: proj-model
  - name: shared-name
    protocol: openai-compat
    base_url: https://proj-shared.example/v1
    api_key: sk-proj-shared-123456
    model: proj-shared-model
image_generation:
  size: 1024x1024
"""


def test_load_effective_merges_user_project_and_magpie(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "config.yaml").write_text(_USER_YAML, encoding="utf-8")
    (home / "magpie.yaml").write_text(
        "model: raccoon/test-model\nbase_url: http://127.0.0.1:3425/v1\napi_key: magpie-codepulse\n",
        encoding="utf-8",
    )
    project = tmp_path / "proj"
    proj_cfg = project_config_path(project)
    proj_cfg.parent.mkdir(parents=True)
    proj_cfg.write_text(_PROJECT_YAML, encoding="utf-8")

    cfg = load_effective(project, trust_path=tmp_path / "trust.yaml")

    by_name = {p.name: p for p in cfg.providers}
    assert list(by_name.keys()) == ["user-a", "proj-only", "shared-name", "magpie"]
    assert by_name["user-a"].origin == "user"
    assert by_name["user-a"].untrusted is False
    assert by_name["proj-only"].origin == "project"
    assert by_name["proj-only"].untrusted is True  # base_url dropped by config_trust
    assert by_name["shared-name"].origin == "project"
    assert by_name["shared-name"].model == "proj-shared-model"
    assert by_name["magpie"].origin == "magpie"


def test_load_merged_handles_empty_project_or_user_layer(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    project = tmp_path / "proj"
    proj_cfg = project_config_path(project)
    proj_cfg.parent.mkdir(parents=True)

    # User has providers, project only has image_generation
    (home / "config.yaml").write_text(_USER_YAML, encoding="utf-8")
    proj_cfg.write_text("image_generation:\n  size: 1024x1024\n", encoding="utf-8")
    cfg = load_merged(project, trust_path=tmp_path / "trust.yaml", include_magpie=False)
    assert [p.name for p in cfg.providers] == ["user-a", "shared-name"]
    assert all(p.origin == "user" for p in cfg.providers)

    # User is empty {}, project has providers
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    proj_cfg.write_text(_PROJECT_YAML, encoding="utf-8")
    cfg2 = load_merged(project, trust_path=tmp_path / "trust.yaml", include_magpie=False)
    assert [p.name for p in cfg2.providers] == ["proj-only", "shared-name"]
    assert all(p.origin == "project" for p in cfg2.providers)


def test_load_effective_does_not_duplicate_stale_magpie_in_user_yaml(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "config.yaml").write_text(
        _USER_YAML
        + "  - name: magpie\n    protocol: openai-compat\n    base_url: http://127.0.0.1:3425/v1\n    api_key: stale\n    model: old/model\n",
        encoding="utf-8",
    )
    (home / "magpie.yaml").write_text(
        "model: new/model\nbase_url: http://127.0.0.1:3425/v1\napi_key: magpie-codepulse\n",
        encoding="utf-8",
    )
    project = tmp_path / "proj"
    project.mkdir()

    cfg = load_effective(project)
    magpies = [p for p in cfg.providers if p.name == "magpie"]
    assert len(magpies) == 1
    assert magpies[0].model == "new/model"
    assert magpies[0].origin == "magpie"


def test_save_providers_allow_empty_preserves_other_sections(tmp_path):
    project = tmp_path / "proj"
    proj_cfg = project_config_path(project)
    proj_cfg.parent.mkdir(parents=True)
    proj_cfg.write_text(_PROJECT_YAML, encoding="utf-8")

    save_providers(
        project,
        [],
        config_path=proj_cfg,
        trust_path=tmp_path / "trust.yaml",
        allow_empty=True,
    )
    raw = yaml.safe_load(proj_cfg.read_text(encoding="utf-8"))
    assert "providers" not in raw
    assert raw["image_generation"] == {"size": "1024x1024"}

    with pytest.raises(ConfigError):
        save_providers(project, [], config_path=proj_cfg, trust_path=tmp_path / "trust.yaml", allow_empty=False)


def test_settings_bridge_saves_each_origin_and_protects_magpie(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    user_file = home / "config.yaml"
    user_file.write_text(
        "providers:\n"
        "  - name: user-one\n"
        "    protocol: openai-compat\n"
        "    base_url: https://user.example/v1\n"
        "    api_key: sk-user-12345678\n"
        "    model: u-model\n",
        encoding="utf-8",
    )
    (home / "magpie.yaml").write_text(
        "model: live/magpie-model\nbase_url: http://127.0.0.1:3425/v1\napi_key: magpie-codepulse\n",
        encoding="utf-8",
    )
    project = tmp_path / "proj"
    proj_file = project_config_path(project)
    proj_file.parent.mkdir(parents=True)
    proj_file.write_text(
        "providers:\n"
        "  - name: proj-one\n"
        "    protocol: openai-compat\n"
        "    base_url: https://proj.example/v1\n"
        "    api_key: sk-proj-12345678\n"
        "    model: p-model\n"
        "image_generation:\n"
        "  size: 1024x1024\n",
        encoding="utf-8",
    )

    window = desktop_glass.SilverDesktopApp(project)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        window._open_settings_now()
        QApplication.processEvents()
        bridge = window._settings_dialog.web_bridge
        state = bridge.build_initial_state()
        assert "modelScope" not in state
        assert "model_scope" not in state

        origins = {p["name"]: p["origin"] for p in state["providers"]}
        assert origins == {"user-one": "user", "proj-one": "project", "Magpie": "magpie"}
        magpie_idx = next(i for i, p in enumerate(state["providers"]) if p["origin"] == "magpie")
        assert state["providers"][magpie_idx]["managed"] is True

        # Cannot edit or delete magpie overlay
        del_magpie = json.loads(bridge.deleteProvider(magpie_idx))
        assert del_magpie["ok"] is False
        edit_magpie = json.loads(bridge.saveProvider(json.dumps({
            "index": magpie_idx,
            "name": "Hacked",
            "url": "http://127.0.0.1:3425/v1",
            "apiKey": "x",
            "customModels": ["m"],
        })))
        assert edit_magpie["ok"] is False

        # Adding a new provider writes ONLY to user config, never to project config, and never leaks magpie
        add_res = json.loads(bridge.saveProvider(json.dumps({
            "index": -1,
            "name": "NewGlobal",
            "url": "https://new-global.example/v1",
            "apiKey": "sk-new-global-9999",
            "customModels": ["ng-1"],
        })))
        assert add_res["ok"] is True
        user_raw = yaml.safe_load(user_file.read_text(encoding="utf-8"))
        proj_raw = yaml.safe_load(proj_file.read_text(encoding="utf-8"))
        assert [r["name"] for r in user_raw["providers"]] == ["user-one", "NewGlobal"]
        assert all(r["name"] != "magpie" for r in user_raw["providers"])
        assert [r["name"] for r in proj_raw["providers"]] == ["proj-one"]

        # Deleting the last project provider clears project providers key while keeping image_generation & user providers
        proj_idx = next(i for i, p in enumerate(add_res["providers"]) if p["origin"] == "project")
        del_proj = json.loads(bridge.deleteProvider(proj_idx))
        assert del_proj["ok"] is True
        proj_after = yaml.safe_load(proj_file.read_text(encoding="utf-8"))
        assert "providers" not in proj_after
        assert proj_after["image_generation"] == {"size": "1024x1024"}
        assert {p["name"] for p in del_proj["providers"]} == {"user-one", "NewGlobal", "Magpie"}

        # Deleting last user provider fails? No, Magpie remains; verify user config stays valid.
        window._settings_dialog.reject()
    finally:
        window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
