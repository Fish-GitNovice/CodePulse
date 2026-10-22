"""Image settings, provider auto-save and workspace previews work together."""
from dataclasses import replace
import json
import time

from PIL import Image
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QListWidget, QWidget
import yaml

from codepulse.agent import Phase, ToolEvent
from codepulse.config import config_version, load, project_config_path
from codepulse.desktop_image_generation import ImageGenerationSettings
from codepulse.image_generation import ImageGenerationConfig, load_image_config, read_mapping, save_image_config
from codepulse.tool import Result
from test_desktop_model_settings import qapp, window, open_models_page  # noqa: F401


def fill(settings):
    if not settings.connection_button.isChecked():
        settings.connection_button.click()
    settings.base_url.setText("https://images.example/v1")
    settings.model.setText("offline-image-model")
    settings.api_key.setText("offline-image-key")


def test_image_settings_are_discoverable_and_browsing_does_not_write(qapp, window):
    path = project_config_path(window.project)
    before = path.read_bytes(), path.stat().st_mtime_ns
    dialog, _ = open_models_page(window)
    settings = window._settings_builder._image_generation_settings
    assert settings.controls.isHidden()
    assert settings.findChild(QWidget, "imageGenerationEnabled") is None
    assert settings.findChild(QWidget, "imageGenerationSize") is None
    assert settings.findChild(QWidget, "imageGenerationQuality") is None
    assert settings.findChild(QWidget, "imageGenerationTimeout") is None
    search = dialog.findChild(QLineEdit, "settingsSearch")
    search.setText("生图")
    qapp.processEvents()
    assert dialog.findChild(QListWidget, "settingsCategories").currentRow() == 1
    assert settings.isVisible()
    dialog.reject()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_image_settings_autosave_enable_tool_and_keep_chat_provider(qapp, window):
    window._apply_settings(replace(window.preferences, enabled_tools=("read_file", "write_file")))
    dialog, page = open_models_page(window)
    settings = window._settings_builder._image_generation_settings
    before = read_mapping(settings.path)
    fill(settings)
    QTest.qWait(650)
    actual = load_image_config(settings.path)
    assert actual.configured and actual.model == "offline-image-model"
    assert "enabled" not in read_mapping(settings.path)["image_generation"]
    assert "generate_image" in window.preferences.enabled_tools and "generate_image" in window.enabled_tools
    data = read_mapping(settings.path)
    assert data["providers"] == before["providers"] and data["mcp_servers"] == before["mcp_servers"]
    assert page.source_version() == config_version(settings.path)
    assert "已自动保存" in settings.status.text()
    assert window.providers[0].model == "deepseek-chat"
    dialog.reject()


def test_chat_and_image_autosave_can_alternate_without_conflict(qapp, window):
    _, page = open_models_page(window)
    settings = window._settings_builder._image_generation_settings
    fill(settings)
    assert settings.flush_pending()
    page._edit(0)
    page._editor._api_key.setText("changed-chat-key")
    page._editor._api_key.editingFinished.emit()
    assert load(settings.path).providers[0].api_key == "changed-chat-key"
    settings.model.setText("second-image-model")
    assert settings.flush_pending()
    page._editor._api_key.setText("second-chat-key")
    page._editor._api_key.editingFinished.emit()
    data = read_mapping(settings.path)
    assert data["providers"][0]["api_key"] == "second-chat-key"
    assert data["image_generation"]["model"] == "second-image-model"
    assert data["image_generation"]["api_key"] == "offline-image-key"


def test_closing_settings_flushes_pending_image_fields(qapp, window):
    dialog, _ = open_models_page(window)
    settings = window._settings_builder._image_generation_settings
    fill(settings)
    dialog.reject()
    assert load_image_config(settings.path).model == "offline-image-model"


def test_invalid_image_draft_keeps_inputs_and_disk(qapp, window):
    dialog, _ = open_models_page(window)
    settings = window._settings_builder._image_generation_settings
    before = settings.path.read_bytes()
    fill(settings)
    settings.base_url.setText("invalid-url")
    assert settings.flush_pending() is False
    assert settings.path.read_bytes() == before
    assert settings.model.text() == "offline-image-model"
    assert "尚未保存" in settings.status.text()
    settings.base_url.setText("https://images.example/v1")
    assert settings.flush_pending() is True
    dialog.reject()


def test_external_image_deletion_is_detected_and_preserved(qapp, tmp_path):
    path = tmp_path / "config.yaml"
    config = ImageGenerationConfig(model="image-model", api_key="offline-key")
    save_image_config(path, config)
    saved = []
    settings = ImageGenerationSettings(path, on_saved=lambda *args: saved.append(args))
    path.write_text(yaml.safe_dump({"providers": []}), encoding="utf-8")
    settings.model.setText("new-image-model")
    assert settings.flush_pending() is False
    assert "其他窗口" in settings.status.text() and not saved
    assert "image_generation" not in read_mapping(path)
    settings.deleteLater()


def test_connection_edits_preserve_existing_rendering_defaults(qapp, tmp_path):
    path = tmp_path / "config.yaml"
    config = ImageGenerationConfig(model="image-model", api_key="offline-key",
                                  size="1536x1024", quality="high", timeout=300)
    save_image_config(path, config)
    settings = ImageGenerationSettings(path, on_saved=lambda *args: None)
    settings.model.setText("new-image-model")
    assert settings.flush_pending()
    actual = load_image_config(path)
    assert (actual.size, actual.quality, actual.timeout) == ("1536x1024", "high", 300)
    settings.deleteLater()


def test_partial_connection_autosaves_without_enabling_or_contacting_service(qapp, tmp_path):
    path = tmp_path / "config.yaml"
    saved = []
    settings = ImageGenerationSettings(path, on_saved=lambda *args: saved.append(args))
    settings.model.setText("image-model")
    assert settings.flush_pending()
    assert not load_image_config(path).configured
    assert saved[-1][-1] is False
    settings.api_key.setText("offline-key")
    assert settings.flush_pending()
    assert load_image_config(path).configured and saved[-1][-1] is True
    settings.deleteLater()


def test_image_save_does_not_acknowledge_external_provider_changes(qapp, window):
    _, page = open_models_page(window)
    settings = window._settings_builder._image_generation_settings
    original_version = page.source_version()
    data = read_mapping(settings.path)
    data["providers"][0]["api_key"] = "external-chat-change"
    settings.path.write_text(yaml.safe_dump(data), encoding="utf-8")
    fill(settings)
    assert settings.flush_pending()
    assert page.source_version() == original_version
    assert read_mapping(settings.path)["providers"][0]["api_key"] == "external-chat-change"


def test_success_opens_real_generated_image_in_right_workspace(qapp, window):
    window._apply_settings(replace(window.preferences, auto_expand_artifacts=True))
    path = window.project / "hero.png"
    image = Image.new("RGB", (32, 24), "blue")
    image.save(path)
    workspace = window.file_workspace
    assert workspace.isHidden()
    failed = ToolEvent("image", "generate_image", {"path": "hero.png"}, Phase.END,
                       Result("failed", True, "image_generation_error"))
    workspace.present_tool_output(failed)
    assert workspace.isHidden()
    workspace.present_tool_output(replace(failed, arguments={"path": "worktree-relative-hero.png"},
                                         result=Result(json.dumps({"status": "ok", "path": str(path)}))))
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline and workspace.pages.currentWidget() is not workspace.image_scroll:
        QApplication.processEvents()
        QTest.qWait(10)
    assert workspace.isVisible() and workspace.active_path == path.resolve()
    assert workspace.pages.currentWidget() is workspace.image_scroll
