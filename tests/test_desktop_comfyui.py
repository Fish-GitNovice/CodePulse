"""Settings → persisted configuration → image backend, with no GPU required."""
from copy import deepcopy
from dataclasses import replace

from PySide6.QtWidgets import QListWidget
import pytest
import yaml

from codepulse.config import load, project_config_path
from codepulse.image_generation import load_image_config, read_mapping
from test_comfyui_image import workflow  # noqa: F401
from test_desktop_model_settings import qapp, window, open_models_page  # noqa: F401


def prepare_card(page, workflow):
    card = page.comfyui_settings
    card.set_configuration({"backend": "comfyui", "comfyui": {
        "base_url": "http://192.168.1.50:8188/", "workflow": workflow,
        "bindings": {"prompt": "6.text", "width": "5.width", "height": "5.height", "seed": "3.seed"},
        "output_node": "9", "timeout": 600,
    }})
    return card


def test_comfy_settings_save_reopen_and_enable_agent_tool(qapp, window, tmp_path, workflow):
    window._apply_settings(replace(window.preferences, enabled_tools=("read", "write")))
    dialog, page = open_models_page(window)
    before = read_mapping(page.config_path())
    card = prepare_card(page, workflow)
    assert card.save(), card.status.text()
    actual = load_image_config(page.config_path())
    assert actual.backend == "comfyui" and actual.configured
    assert actual.comfyui["workflow"] == workflow
    assert actual.comfyui["base_url"] == "http://192.168.1.50:8188"
    assert actual.comfyui["bindings"] == {"prompt": "6.text", "width": "5.width", "height": "5.height", "seed": "3.seed"}
    assert "generate_image" in window.preferences.enabled_tools
    assert load(page.config_path()).image_providers == load(page.config_path()).providers
    assert read_mapping(page.config_path())["mcp_servers"] == before["mcp_servers"]
    assert window.providers[0].model == "deepseek-chat"
    dialog.reject()
    reopened_dialog, reopened = open_models_page(window)
    reopened_card = reopened.comfyui_settings
    assert reopened_card.workflow == workflow
    assert reopened_card.backend.currentData() == "comfyui"
    assert reopened_card.configuration()["comfyui"] == actual.comfyui
    assert not reopened.providers_changed()
    # An unrelated chat edit also preserves the persisted workflow.
    reopened._draft[0] = replace(reopened._draft[0], model="deepseek-reasoner")
    reopened_dialog.accept()
    assert load_image_config(page.config_path()).comfyui == actual.comfyui


def test_browsing_and_invalid_drafts_do_not_write(qapp, window, tmp_path, workflow):
    path = project_config_path(window.project)
    before = path.read_bytes(), path.stat().st_mtime_ns
    dialog, page = open_models_page(window)
    card = prepare_card(page, workflow)
    card.server.setText("not-a-url")
    assert card.save() is False
    assert "服务地址" in card.status.text()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert not page.providers_changed()
    dialog.reject()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_editing_address_keeps_workflow_and_defaults(qapp, window, tmp_path, workflow):
    _, page = open_models_page(window)
    card = prepare_card(page, workflow)
    before = deepcopy(card.workflow)
    card.server.setText("http://localhost:8190")
    assert card.workflow == before
    assert card.configuration()["comfyui"]["bindings"]["prompt"] == "6.text"


def test_external_config_change_is_not_overwritten(qapp, window, tmp_path, workflow):
    _, page = open_models_page(window)
    card = prepare_card(page, workflow)
    path = page.config_path()
    data = read_mapping(path)
    data["external_change"] = "keep this"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert card.save() is False
    assert read_mapping(path) == data
    assert card.workflow == {}
    assert not page.providers_changed()


@pytest.mark.parametrize("settings", [
    {"workflow": ["bad"], "bindings": [], "timeout": "invalid"},
    {"workflow": {"bad": {}}, "base_url": [], "timeout": None},
])
def test_malformed_saved_config_can_still_open_settings(qapp, window, settings):
    path = project_config_path(window.project)
    data = read_mapping(path)
    data["image_generation"] = {"backend": "comfyui", "comfyui": settings}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    before = path.read_bytes()
    dialog, page = open_models_page(window)
    assert page.comfyui_settings.workflow == {}
    assert path.read_bytes() == before
    dialog.reject()


def test_comfy_form_can_be_reached_and_fits_settings_width(qapp, window, tmp_path, workflow):
    dialog, page = open_models_page(window)
    dialog.findChild(QListWidget, "settingsCategories").setCurrentRow(1)
    card = prepare_card(page, workflow)
    qapp.processEvents()
    assert card.isVisible() and card.details.isVisible()
    assert card.width() <= dialog.width()
    assert card.server.width() > 150
