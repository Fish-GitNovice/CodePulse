"""Settings → persisted configuration → image backend, with no GPU required."""
from copy import deepcopy
from dataclasses import replace

from PySide6.QtWidgets import QListWidget, QPushButton
import pytest
import yaml

from codepulse.config import load, project_config_path
from codepulse.desktop_preferences_ui import category_row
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
    dialog.findChild(QListWidget, "settingsCategories").setCurrentRow(category_row("models"))
    card = prepare_card(page, workflow)
    qapp.processEvents()
    assert card.isVisible() and card.details.isVisible()
    assert card.width() <= dialog.width()
    assert card.server.width() > 150


def test_media_cards_summarise_then_expand_in_place(qapp, window, workflow):
    """两张引擎卡片平时只有一行摘要，表单收在卡片自己的抽屉里。"""
    _, page = open_models_page(window)
    image = prepare_card(page, workflow)
    video = page.video_settings
    # 图片卡片默认展开（第一次进来就看得见该填哪儿），视频卡片默认收起。
    assert not image.details.isHidden() and video.details.isHidden()
    assert image.drawer_toggle.text() == "收起" and video.drawer_toggle.text() == "配置"
    video.drawer_toggle.click()
    assert not video.details.isHidden() and video.drawer_toggle.text() == "收起"
    video.drawer_toggle.click()
    assert video.details.isHidden() and video.drawer_toggle.text() == "配置"
    # 抽屉里只有字段本身：没有额外提示行，也没有第二个「收起」入口。
    assert [b for b in video.details.findChildren(QPushButton) if not b.isHidden()] == [video.auto_button]
    # 摘要行：方式徽标 + 状态 + 地址。
    assert image.badge.text() == "ComfyUI · 本机或局域网"
    assert image.endpoint.full_text().rstrip("/") == "http://192.168.1.50:8188"
    assert image.state.text() == "已配置" and image.state.property("mediaTone") == "ok"


def test_media_state_tracks_unsaved_address(qapp, window, workflow):
    _, page = open_models_page(window)
    card = page.comfyui_settings
    card.set_configuration({"backend": "comfyui", "comfyui": {}})
    assert card.state.text() == "未配置" and card.state.property("mediaTone") == "idle"
    card.server.setText("http://192.168.1.50:8188")
    assert card.state.text() == "待保存" and card.state.property("mediaTone") == "warn"
    prepare_card(page, workflow)
    assert card.state.text() == "已配置" and card.state.property("mediaTone") == "ok"


def test_video_address_follows_image_until_unlinked(qapp, window):
    """同一个 ComfyUI 不该让人填两遍；解除联动后两边可以各填各的。"""
    _, page = open_models_page(window)
    image, video = page.comfyui_settings, page.video_settings
    sync = page._media_section.sync
    assert sync.isChecked()
    assert not video.server.isEnabled() and not video.share_pill.isHidden()
    image.server.setText("http://10.0.0.7:8188")
    assert video.server.text() == "http://10.0.0.7:8188"
    sync.setChecked(False)
    assert video.server.isEnabled() and video.share_pill.isHidden()
    image.server.setText("http://10.0.0.8:8188")
    assert video.server.text() == "http://10.0.0.7:8188"
    sync.setChecked(True)
    assert video.server.text() == "http://10.0.0.8:8188"
    assert not page.providers_changed()
