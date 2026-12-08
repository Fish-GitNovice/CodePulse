"""Unified model settings route images without a second connection form."""
from dataclasses import replace
import json
import time

from PIL import Image
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit, QListWidget, QPushButton, QWidget
import yaml

from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.config import config_version, load, project_config_path
from codepulse.media.image_generation import ImageGenerationConfig, load_image_config, read_mapping, save_image_config
from codepulse.tool import Result
from test_desktop_model_settings import qapp, window, open_models_page  # noqa: F401


def add_image(page, model="offline-image-model"):
    page._edit(0)
    editor = page._editor
    editor._base_url.setText("https://gateway.example/v1")
    editor._model.setCurrentText(model)
    editor._add_model()
    editor.save()  # 弹窗模式下「保存」才落盘
    entry = next(cfg for cfg in page.providers() if cfg.model == model)
    page.image_combo.setCurrentIndex(page.image_combo.findData(entry.name))
    return editor


def test_browsing_unified_models_does_not_write_or_show_separate_image_form(qapp, window):
    path = project_config_path(window.project)
    before = path.read_bytes(), path.stat().st_mtime_ns
    dialog, page = open_models_page(window)
    assert dialog.findChild(QWidget, "imageServiceConnection") is None
    assert dialog.findChild(QWidget, "imageGenerationApiKey") is None
    dialog.findChild(QLineEdit, "settingsSearch").setText("生图")
    qapp.processEvents()
    assert dialog.findChild(QListWidget, "settingsCategories").currentRow() == category_row("models")
    assert page.image_combo.isHidden()
    dialog.reject()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_added_model_reuses_connection_and_is_available_to_chat_and_images(qapp, window):
    window._apply_settings(replace(window.preferences, enabled_tools=("read", "write")))
    dialog, page = open_models_page(window)
    before = read_mapping(page.config_path())
    add_image(page)
    actual = load_image_config(page.config_path())
    assert actual.configured and actual.model == "offline-image-model"
    assert actual.api_key == window.providers[0].api_key == "sk-test"
    assert actual.base_url == window.providers[0].base_url
    assert "generate_image" in window.preferences.enabled_tools
    assert window.provider_menu.count() == page.active_combo.count() == 2
    assert window.providers[0].model == "deepseek-chat"
    assert len(load(page.config_path()).image_providers) == 2
    data = read_mapping(page.config_path())
    assert data["mcp_servers"] == before["mcp_servers"]
    assert set(data["image_generation"]) == {"provider"}
    assert page.source_version() == config_version(page.config_path())
    dialog.reject()


def test_connection_changes_update_chat_and_image_together(qapp, window):
    _, page = open_models_page(window)
    editor = add_image(page)
    editor._api_key.setText("changed-shared-key")
    page._editor_dialog._save_button.click()  # 弹窗模式：点「保存」才落盘
    actual = load(page.config_path())
    assert actual.providers[0].api_key == actual.image_providers[0].api_key == "changed-shared-key"
    assert load_image_config(page.config_path()).api_key == "changed-shared-key"


def test_closing_settings_flushes_pending_shared_connection(qapp, window):
    dialog, page = open_models_page(window)
    editor = add_image(page)
    editor._api_key.setText("closing-key")
    dialog.reject()
    assert load_image_config(page.config_path()).api_key == "closing-key"


def test_invalid_draft_keeps_fields_and_working_configuration(qapp, window):
    dialog, page = open_models_page(window)
    editor = add_image(page)
    before = page.config_path().read_bytes()
    editor._base_url.setText("invalid-url")
    assert editor.flush_pending() is False
    assert page.config_path().read_bytes() == before
    assert editor._base_url.text() == "invalid-url"
    editor._base_url.setText("https://images.example/v1")
    assert editor.flush_pending() is True
    dialog.reject()


def test_legacy_connection_migrates_only_after_edit_and_preserves_defaults(qapp, window):
    path = project_config_path(window.project)
    save_image_config(path, ImageGenerationConfig(model="legacy-image", api_key="offline-key",
                                                size="1536x1024", quality="high", timeout=300))
    before = path.read_bytes()
    dialog, page = open_models_page(window)
    assert [cfg.model for cfg in page.providers()] == ["deepseek-chat", "legacy-image"]
    assert path.read_bytes() == before and not page.providers_changed()
    page._edit(1)
    page._editor._display_name.setText("我的图片模型")
    assert page.flush_pending()
    actual = load_image_config(path)
    assert (actual.model, actual.api_key, actual.size, actual.quality, actual.timeout) == (
        "legacy-image", "offline-key", "1536x1024", "high", 300)
    assert set(read_mapping(path)["image_generation"]) == {"provider", "size", "quality", "timeout"}
    dialog.reject()


def test_multiple_image_models_default_switch_survives_reopening(qapp, window):
    dialog, page = open_models_page(window)
    editor = add_image(page, "image-one")
    editor._model.setCurrentText("image-two")
    editor._add_model()
    editor.save()  # 弹窗模式下「保存」才落盘
    assert page.image_combo.count() == 3
    page.image_combo.setCurrentIndex(2)
    assert load_image_config(page.config_path()).model == "image-two"
    assert window.provider_index == 0
    dialog.reject()
    _, reopened = open_models_page(window)
    assert reopened.image_combo.currentText().endswith("Image-Two")
    assert reopened.active_combo.count() == 3


def test_inherited_legacy_defaults_are_copied_without_changing_global_file(qapp, window):
    path = window.user_config_path
    save_image_config(path, ImageGenerationConfig(model="inherited-image", api_key="inherited-key",
                                                size="1536x1024", quality="high", timeout=300))
    before = path.read_bytes()
    _, page = open_models_page(window)
    page._edit(1)
    page._editor._display_name.setText("继承的图片模型")
    assert page.flush_pending()
    actual = load_image_config(page.config_path())
    assert (actual.model, actual.size, actual.quality, actual.timeout) == (
        "inherited-image", "1536x1024", "high", 300)
    assert path.read_bytes() == before


def test_inherited_unified_image_model_keeps_environment_reference(qapp, window, monkeypatch):
    from codepulse.config import ProviderConfig, save_providers
    monkeypatch.setenv("CODEPULSE_INHERITED_IMAGE_KEY", "inherited-expanded-secret")
    chat = ProviderConfig("global-chat", "openai-compat", "offline", "global-chat")
    image = replace(chat, name="global-image", model="inherited-image", purpose="image",
                    api_key="${CODEPULSE_INHERITED_IMAGE_KEY}")
    save_providers(window.project, [chat, image], config_path=window.user_config_path,
                   image_provider=image.name)
    before = window.user_config_path.read_bytes()
    _, page = open_models_page(window)
    page._edit(1)
    page._editor._display_name.setText("继承模型")
    assert page.flush_pending()
    text = page.config_path().read_text(encoding="utf-8")
    assert "${CODEPULSE_INHERITED_IMAGE_KEY}" in text
    assert "inherited-expanded-secret" not in text
    assert window.user_config_path.read_bytes() == before


def test_inherited_name_collision_keeps_selected_model_and_connections_separate(qapp, window):
    from codepulse.config import ProviderConfig, save_providers
    chat = ProviderConfig("global-chat", "openai-compat", "offline", "global-chat")
    first = replace(chat, name="first-image", model="first-image", purpose="image")
    selected = replace(chat, name="deepseek", model="selected-image", purpose="image",
                       base_url="https://images.example/v1", connection_id="deepseek")
    save_providers(window.project, [chat, first, selected], config_path=window.user_config_path,
                   image_provider="deepseek")
    _, page = open_models_page(window)
    assert page.image_combo.currentText().endswith("Selected-Image")
    assert page.image_provider() == "deepseek-image"
    assert len({cfg.connection_id or cfg.name for cfg in page.providers()}) == 3
    page._edit(0)
    page._editor._display_name.setText("本地聊天")
    assert page.flush_pending()
    assert load_image_config(page.config_path()).base_url == "https://images.example/v1"
    assert load_image_config(page.config_path()).model == "selected-image"


def test_removing_image_default_keeps_remaining_model_usable_for_both(qapp, window):
    _, page = open_models_page(window)
    editor = add_image(page)
    editor._remove_model("offline-image-model")
    editor.save()  # 弹窗模式下移除模型也要按「保存」才落盘
    assert load_image_config(page.config_path()).model == "deepseek-chat"
    assert read_mapping(page.config_path())["image_generation"]["provider"] == "deepseek"
    assert len(window.providers) == 1 and page.image_combo.count() == 1


def test_editor_has_no_role_controls_and_existing_model_is_ready_for_both(qapp, window):
    _, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    before = page.config_path().read_bytes()
    assert editor.panel.findChild(QComboBox, "modelPurpose") is None
    assert editor.panel.findChild(QComboBox, "providerModelPurpose") is None
    assert not editor.panel.findChild(QPushButton, "providerModelTest").isHidden()
    assert load_image_config(page.config_path()).model == window.providers[0].model
    assert page.active_combo.count() == page.image_combo.count() == 1
    assert page.config_path().read_bytes() == before


def test_external_changes_are_kept_when_image_editor_is_stale(qapp, window):
    _, page = open_models_page(window)
    editor = add_image(page)
    data = read_mapping(page.config_path())
    data["providers"][0]["api_key"] = "external-chat-key"
    page.config_path().write_text(yaml.safe_dump(data), encoding="utf-8")
    editor._api_key.setText("stale-shared-key")
    assert editor.flush_pending() is False
    assert read_mapping(page.config_path())["providers"][0]["api_key"] == "external-chat-key"
    assert load_image_config(page.config_path()).model == "offline-image-model"


def test_success_opens_real_generated_image_in_right_workspace(qapp, window):
    window._apply_settings(replace(window.preferences, auto_expand_artifacts=True))
    path = window.project / "hero.png"
    Image.new("RGB", (32, 24), "blue").save(path)
    workspace = window.file_workspace
    assert workspace.isHidden()
    failed = ToolEvent("image", "generate_image", {"path": "hero.png"}, ToolPhase.END,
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
