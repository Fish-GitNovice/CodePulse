"""Layered model provider configuration: user + project + magpie merge and origin-aware saving."""

from __future__ import annotations

import json
import yaml
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

from codepulse.config import (
    ConfigError,
    config_version,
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


def _provider(name, model):
    return dict(name=name, model=model, protocol="openai-compat",
                base_url="https://example.invalid/v1", api_key="local")


@pytest.fixture
def edit_user_model(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication, QComboBox
    from codepulse.desktop.shell.desktop_model_runtime import ModelRuntimeController
    from codepulse.preferences import Preferences
    from codepulse.desktop.settings.desktop_models import ModelsPage
    from codepulse.media.image_generation import image_config_path

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv('CODEPULSE_HOME', str(tmp_path))
    user = tmp_path / 'config.yaml'
    project = tmp_path / "workspace"
    proj = project_config_path(project)
    proj.parent.mkdir(parents=True)
    project_data = dict(providers=[_provider("shared", "project-model")])
    proj.write_text(yaml.safe_dump(project_data), encoding="utf-8")

    def edit(*, shadow=False, image=False, concurrent=False, project_edit=False):
        data = dict(providers=[_provider("user-a", "old")])
        if shadow:
            data["providers"].append(_provider("shared", "global-model"))
        if image:
            data["image_generation"] = dict(provider="user-a", size="1024x1024")
        user.write_text(yaml.safe_dump(data), encoding="utf-8")
        status = []
        host = SimpleNamespace(
            project=project, user_config_path=user, model_scope="workspace",
            config_trust_path=tmp_path / "trust.yaml", _set_status=status.append,
            preferences=Preferences(), provider_menu=QComboBox(), _model_config_watch=None,
            provider_index=0,
        )
        runtime = ModelRuntimeController(host)
        runtime.rebuild_provider_menu = lambda: None
        runtime.sync_provider_runtime = lambda: None
        runtime.persist_preferences = lambda **_: None
        runtime.load_merged_config = lambda: load_effective(project, trust_path=host.config_trust_path)
        host.config = runtime.load_merged_config()
        original = host.providers = list(host.config.providers)
        page = ModelsPage(
            layout=None, card=lambda: None, setting_row=lambda: None, providers=original,
            project=project, config_path=proj, image_path=image_config_path(project, user_config=user),
        )
        # 冲突时不构建窗口，仅验证文件里保留了其他窗口的改动。
        page.replace_from_disk = lambda *a, **kw: None
        target = "shared" if project_edit else "user-a"
        page._draft = [replace(p, model="edited") if p.name == target else p for p in page._draft]
        if concurrent:
            data["providers"].append(_provider("other-window", "new"))
            user.write_text(yaml.safe_dump(data), encoding="utf-8")
        builder = SimpleNamespace(
            providers_changed=page.providers_changed, result_providers=lambda: list(page._draft), _models_page=page,
        )
        saved = runtime.persist_provider_changes(builder)
        if project_edit:
            assert saved == proj, status
            return yaml.safe_load(proj.read_text(encoding="utf-8"))
        if concurrent:
            assert saved is None and "其他窗口" in status[-1]
        else:
            assert saved == user
        return yaml.safe_load(user.read_text(encoding="utf-8"))

    yield edit
    app.processEvents()


def test_project_edit_with_user_model_first(edit_user_model):
    data = edit_user_model(project_edit=True)
    assert data["providers"][0]["model"] == "edited"
    assert "image_generation" not in data


def test_preserve_shadowed_user_provider(edit_user_model):
    rows = edit_user_model(shadow=True)["providers"]
    assert ("shared", "global-model") in [(p["name"], p["model"]) for p in rows]


def test_preserve_image_selection(edit_user_model):
    data = edit_user_model(image=True)
    assert data["image_generation"]["provider"] == "user-a"
    assert [row["name"] for row in data["providers"]] == ["user-a"]


def test_preserve_concurrent_addition_or_reject_save(edit_user_model):
    rows = edit_user_model(concurrent=True)["providers"]
    assert "other-window" in [p["name"] for p in rows]


def test_web_preserves_shadowed_rows_and_rejects_concurrent_changes(tmp_path, monkeypatch):
    from codepulse import config_secrets

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path))
    user = tmp_path / "config.yaml"
    user.write_text(_USER_YAML, encoding="utf-8")
    project = tmp_path / "project"
    proj = project_config_path(project)
    proj.parent.mkdir(parents=True)
    proj.write_text(_PROJECT_YAML, encoding="utf-8")
    window = desktop_glass.SilverDesktopApp(project)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        window._open_settings_now()
        bridge = window._settings_dialog.web_bridge
        bridge.build_initial_state()
        payload = {
            "index": -1, "name": "extra", "url": "https://example.invalid/v1",
            "apiKey": "local", "customModels": ["extra-model"],
        }
        result = json.loads(bridge.saveProvider(json.dumps(payload)))
        assert result["ok"], result
        after = yaml.safe_load(user.read_text(encoding="utf-8"))
        shadowed = after["providers"][1]
        assert config_secrets.sealed(shadowed["api_key"])
        assert config_secrets.open_provider(user, shadowed) == yaml.safe_load(_USER_YAML)["providers"][1]
        after["providers"][0]["model"] = "updated-by-another-window"
        user.write_text(yaml.safe_dump(after), encoding="utf-8")
        bridge._build_provider_groups()
        result = json.loads(bridge.saveProvider(json.dumps(dict(payload, name="another"))))
        assert not result["ok"] and "其他窗口" in result["error"]
        assert yaml.safe_load(user.read_text(encoding="utf-8")) == after
    finally:
        window._settings_dialog.reject()
        window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_merge_provider_configs_overrides_entire_connection_id_group():
    from codepulse.config import ProviderConfig, merge_provider_configs

    user = [
        ProviderConfig(name="deepseek", connection_id="deepseek", protocol="openai-compat",
                       api_key="sk-u", model="deepseek-chat", origin="user"),
        ProviderConfig(name="deepseek-2", connection_id="deepseek", protocol="openai-compat",
                       api_key="sk-u", model="deepseek-reasoner", origin="user"),
        ProviderConfig(name="other", connection_id="other", protocol="openai-compat",
                       api_key="sk-u", model="other-m", origin="user"),
    ]
    project = [
        ProviderConfig(name="deepseek", connection_id="deepseek", protocol="openai-compat",
                       api_key="sk-p", model="deepseek-v3", origin="project"),
    ]
    merged = merge_provider_configs(user, project)
    assert [(p.name, p.origin) for p in merged] == [("other", "user"), ("deepseek", "project")]


def test_review_ui_image_and_video_tools_read_layered_user_and_project_configs(tmp_path, monkeypatch):
    from codepulse.media.comfyui_video import load_video_config, video_config_path, video_config_paths
    from codepulse.media.image_generation import image_config_path, image_config_paths, load_image_config
    from codepulse.tool.ui_review import ReviewUI

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "config.yaml").write_text(
        "providers:\n"
        "  - name: user-vision\n"
        "    protocol: openai-compat\n"
        "    base_url: https://vision.example/v1\n"
        "    api_key: sk-user-vision-123456\n"
        "    model: vision-1\n"
        "    capabilities: [vision]\n"
        "  - name: user-img\n"
        "    protocol: openai-compat\n"
        "    purpose: image\n"
        "    base_url: https://img.example/v1\n"
        "    api_key: sk-user-img-123456\n"
        "    model: img-gen-1\n"
        "video_generation:\n"
        "  base_url: http://127.0.0.1:8188\n"
        "  prompt_node: '1'\n"
        "  output_node: '2'\n"
        "  workflow:\n"
        "    '1': {class_type: CLIPTextEncode, inputs: {text: ''}}\n"
        "    '2': {class_type: SaveVideo, inputs: {}}\n",
        encoding="utf-8",
    )
    project = tmp_path / "proj"
    proj_file = project_config_path(project)
    proj_file.parent.mkdir(parents=True)
    proj_file.write_text(
        "providers:\n"
        "  - name: proj-text\n"
        "    protocol: openai-compat\n"
        "    base_url: https://proj.example/v1\n"
        "    api_key: sk-proj-text-123456\n"
        "    model: text-only\n"
        "image_generation:\n"
        "  size: 1024x1024\n"
        "video_generation:\n"
        "  timeout: 300\n",
        encoding="utf-8",
    )

    # review_ui sees the user-level vision provider even though project has its own config.yaml.
    reviewer = ReviewUI(project)
    reviewer.trust_path = tmp_path / "trust.yaml"
    selected = reviewer._select("")
    assert selected.name == "user-vision"

    # image_generation merges user image provider under project image_generation overrides.
    img_candidates = image_config_paths(project)
    img_primary = image_config_path(project)
    img_cfg = load_image_config(
        img_primary, project_root=project, trust_path=tmp_path / "trust.yaml",
        fallbacks=[p for p in img_candidates if p != img_primary],
    )
    assert img_cfg.configured is True
    assert img_cfg.model == "img-gen-1"
    assert img_cfg.size == "1024x1024"

    # video_generation inherits user workflow + base_url under project timeout override.
    vid_candidates = video_config_paths(project)
    vid_primary = video_config_path(project)
    vid_cfg = load_video_config(
        vid_primary, project_root=project, trust_path=tmp_path / "trust.yaml",
        fallbacks=[p for p in vid_candidates if p != vid_primary],
    )
    assert vid_cfg["workflow"]
    assert vid_cfg["base_url"] == "http://127.0.0.1:8188"
    assert vid_cfg["timeout"] == 300


def test_native_persist_provider_changes_preserves_layers_and_skips_magpie(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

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
        "    model: p-model\n",
        encoding="utf-8",
    )

    window = desktop_glass.SilverDesktopApp(project)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        orig = list(window.config.providers)
        edited = [
            replace(p, model="u-model-v2") if p.name == "user-one" else p
            for p in orig
        ]
        fake_page = SimpleNamespace(
            _original=orig,
            _original_image_defaults={},
            image_defaults={},
            _original_image_provider=None,
            _image_provider=None,
            config_path=lambda: window._model_config_path(),
            source_version=lambda: config_version(proj_file),
            _user_version=config_version(user_file),
            image_provider=lambda: None,
            trusted_sections=lambda: ("providers",),
            mark_saved=lambda versions: None,
            replace_from_disk=lambda *a, **kw: None,
        )
        fake_builder = SimpleNamespace(
            providers_changed=lambda: True,
            result_providers=lambda: edited,
            _models_page=fake_page,
        )
        saved = window._model_runtime.persist_provider_changes(fake_builder)
        assert saved is not None
        user_raw = yaml.safe_load(user_file.read_text(encoding="utf-8"))
        proj_raw = yaml.safe_load(proj_file.read_text(encoding="utf-8"))
        assert [(r["name"], r["model"]) for r in user_raw["providers"]] == [("user-one", "u-model-v2")]
        assert [(r["name"], r["model"]) for r in proj_raw["providers"]] == [("proj-one", "p-model")]
        assert all(r["name"] != "magpie" for r in user_raw["providers"] + proj_raw["providers"])
    finally:
        window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
