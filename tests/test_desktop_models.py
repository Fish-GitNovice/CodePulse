"""「模型」设置页与添加/编辑表单的单测。

这一层是用户唯一直接接触的模型接入入口，所以钉住三件事：
- 目录预设要**预填**到"只差一个 Key"（协议 / 端点 / 模型候选 / 能力都带好）；
- 校验失败要在表单内提示，而不是把半成品写进配置；
- 完成的操作自动发布；不完整的输入保留在表单里。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QApplication, QDialog, QFrame, QLabel, QPushButton,
                               QVBoxLayout, QWidget)

from codepulse.desktop.settings import desktop_models
from codepulse.config import ConfigError, ProviderConfig, project_config_path
from codepulse.desktop.settings.desktop_models import ModelsPage
from codepulse.provider_catalog import CUSTOM_PROVIDER_KEY


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def _fake_card(parent, title):
    """`desktop_panels.card` 的最小等价物：一段标题 + 一个返回行容器的卡片。"""
    parent.addWidget(QLabel(title))
    frame = QFrame()
    rows = QVBoxLayout(frame)
    parent.addWidget(frame)
    return rows


def _fake_setting_row(parent, title, control, description=""):
    from PySide6.QtWidgets import QHBoxLayout

    row = QHBoxLayout()
    row.addWidget(QLabel(title))
    row.addWidget(control)
    parent.addLayout(row)


def build_page(tmp_path, providers) -> ModelsPage:
    host = QWidget()  # 撑住布局，测试里才能 findChildren 找到页面上的标签
    layout = QVBoxLayout(host)
    page = ModelsPage(
        layout=layout,
        card=_fake_card,
        setting_row=_fake_setting_row,
        providers=providers,
        config_path=project_config_path(tmp_path),
        project=tmp_path,
    )
    page.host = host
    page.build()
    return page


def provider(name="local", model="test-model", **overrides) -> ProviderConfig:
    base = dict(name=name, protocol="openai-compat", api_key="k", model=model,
                base_url="https://example.test/v1")
    base.update(overrides)
    return ProviderConfig(**base)  # type: ignore[arg-type]


# ── 列表与当前选择 ──────────────────────────────────────────

def test_page_lists_every_provider_in_the_active_combo(qapp, tmp_path):
    page = build_page(tmp_path, [provider(), provider("other", "other-model")])
    assert page.active_combo.count() == 2
    # 下拉只写模型名：provider 名（如 liwang）不上界面。
    assert page.active_combo.itemText(0) == "Test-Model"
    assert page.active_combo.itemText(1) == "Other-Model"
    assert page.active_index() == 0


def test_model_titles_are_consistent_without_changing_selected_ids(qapp, tmp_path):
    from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector

    entries = [provider('glm', 'glm5.2'), provider('mini', 'minimax2.5'),
               provider('dated', 'deepseek-v4.1-flash-1017'),
               provider('alias', 'qwen3-max', model_label='我的 qwen')]
    page = build_page(tmp_path, entries)
    selector = ModelReasoningSelector()
    expected = ['GLM5.2', 'MiniMax2.5', 'DeepSeek-V4.1-Flash-1017', '我的 qwen']
    for index, (entry, title) in enumerate(zip(entries, expected)):
        selector.add_provider(entry)
        assert selector.items[index][0] == title
        assert page.active_combo.itemText(index) == title
        assert page.image_combo.itemText(index) == title
        assert page.active_combo.itemData(index) == entry.name
        assert page.active_combo.itemData(index, Qt.ItemDataRole.ToolTipRole) == entry.model
    page.active_combo.setCurrentIndex(2)
    assert page.providers()[page.active_index()].model == 'deepseek-v4.1-flash-1017'
    assert page.providers() == entries
    selector.deleteLater()


def test_active_index_follows_the_combo_without_pressing_use(qapp, tmp_path):
    """用户在下拉里直接换选择也算数——`_collect` 读的就是这个下标。"""
    page = build_page(tmp_path, [provider(), provider("other", "other-model")])
    page.active_combo.setCurrentIndex(1)
    assert page.active_index() == 1


def test_use_button_switches_the_active_combo(qapp, tmp_path):
    page = build_page(tmp_path, [provider(), provider("other", "other-model")])
    page._use(1)
    assert page.active_index() == 1


def test_row_count_matches_the_draft(qapp, tmp_path):
    page = build_page(tmp_path, [provider(), provider("other", "other-model")])
    # Each connection is an independent card.
    assert page._list_layout.count() == 2


def test_empty_draft_shows_a_hint_instead_of_nothing(qapp, tmp_path):
    page = build_page(tmp_path, [])
    assert page._list_layout.count() == 1
    label = page._list_layout.itemAt(0).widget()
    assert isinstance(label, QLabel)
    assert "添加模型" in label.text()


def test_providers_returns_a_copy_not_the_draft(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    snapshot = page.providers()
    snapshot.append(provider("sneaky", "m"))
    assert len(page.providers()) == 1


def test_unchanged_page_reports_no_change(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    assert page.providers_changed() is False


def test_editing_the_draft_reports_a_change(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._draft[0] = provider(model="changed-model")
    assert page.providers_changed() is True


def test_equivalent_but_distinct_objects_are_not_a_change(qapp, tmp_path):
    """按"将要落盘的内容"比较，而不是对象身份——否则每次开设置页都算改过。"""
    page = build_page(tmp_path, [provider()])
    page._draft = [provider()]  # 值相同、对象不同
    assert page.providers_changed() is False


def test_page_does_not_offer_a_config_file_button(qapp, tmp_path):
    """「打开工作区配置」已去掉：普通用户不需要直接编辑 YAML。

    配置路径仍留在页面对象的 `config_path()` 上，命令行与测试还能拿到。
    """
    page = build_page(tmp_path, [provider()])
    texts = [button.text() for button in page.host.findChildren(QPushButton)]
    assert not any("打开" in text and "配置" in text for text in texts)
    assert page.config_path() == page._config_path


# ── 增删改（表单用替身，避开模态 exec） ─────────────────────

def test_delete_keeps_at_least_one_provider(qapp, tmp_path, monkeypatch):
    page = build_page(tmp_path, [provider()])
    hinted: list[str] = []
    monkeypatch.setattr(page, "_status_hint", hinted.append)
    page._delete(0)
    assert len(page.providers()) == 1
    assert hinted and "至少" in hinted[0]


def test_delete_removes_when_more_than_one(qapp, tmp_path):
    page = build_page(tmp_path, [provider(), provider("other", "other-model")])
    page._delete(0)
    assert [item.name for item in page.providers()] == ["other"]
    assert page.active_combo.count() == 1


def fill_custom_editor(page, name="added", model="added-model"):
    """把弹窗表单填成一条自定义连接并点「保存」。

    弹窗模式下改动不再自动落盘（「保存」按钮才发布），所以这里替用户按一下。
    """
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData(CUSTOM_PROVIDER_KEY))
    editor._id.setText(name)
    editor._base_url.setText("https://example.test/v1")
    editor._api_key.setText("offline-key")
    editor._model.setCurrentText(model)
    editor._add_model()
    editor.save()
    return editor


def test_add_opens_the_inline_panel_and_appends_the_new_provider(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    panel = page._editor_dialog
    assert panel is not None
    # 内联形态：表单挂在设置页里，不再开独立窗口。
    assert panel.isAncestorOf(page._editor.panel)
    assert page._editor.panel.window() is not panel
    editor = fill_custom_editor(page)
    assert [item.name for item in page.providers()] == ["local", "added"]
    assert page.active_index() == 1
    assert page.providers_changed() is True
    assert page._editor is editor


def test_cancel_discards_unsaved_changes(qapp, tmp_path):
    """弹窗里点了「取消」：草稿留在表单里，配置文件不动。"""
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData(CUSTOM_PROVIDER_KEY))
    editor._id.setText("half-done")
    editor._base_url.setText("https://example.test/v1")
    editor._api_key.setText("offline-key")
    editor._model.setCurrentText("half-model")
    editor._add_model()
    # 没点「保存」之前，失焦/切字段都不该把半张表单写进配置。
    editor._api_key.editingFinished.emit()
    assert page.providers_changed() is False
    editor._on_cancel()
    assert not page.providers_changed()
    assert page._editor is None
    assert page._editor_dialog is None


def test_save_button_writes_and_closes_the_panel(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._preset.setCurrentIndex(editor._preset.findData(CUSTOM_PROVIDER_KEY))
    editor._id.setText("saved-via-button")
    editor._base_url.setText("https://example.test/v1")
    editor._api_key.setText("offline-key")
    editor._model.setCurrentText("button-model")
    editor._add_model()
    panel = page._editor_dialog
    panel._save_button.click()
    assert not panel.isVisible()
    assert page._editor is None and page._editor_dialog is None
    assert [cfg.name for cfg in page.providers()] == ["local", "saved-via-button"]
    assert page.providers_changed() is True


def test_cancel_keeps_already_saved_changes(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = fill_custom_editor(page)
    editor._on_cancel()
    assert [item.name for item in page.providers()] == ["local", "added"]
    assert page._editor is None


def test_return_from_incomplete_new_connection_changes_nothing(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    editor = page._editor
    editor._api_key.setText('draft-key')
    editor._on_cancel()
    assert not page.providers_changed()
    assert page._editor is None


def test_edit_replaces_the_entry_in_place(qapp, tmp_path):
    page = build_page(tmp_path, [provider(), provider("other", "other-model")])
    page._edit(1)
    editor = page._editor
    editor._remove_model("other-model")
    editor._model.setCurrentText("renamed-model")
    editor._add_model()
    editor._accept()
    assert page.providers()[1].model == "renamed-model"
    assert page.providers()[0].model == "test-model"


def test_as_provider_config_normalises_a_duck_typed_stub(qapp):
    """测试里的轻量替身字段不全，也不能让设置页整窗打不开。"""
    stub = SimpleNamespace(name="stub", protocol="anthropic", api_key="k", model="m",
                           base_url=None)
    cfg = desktop_models._as_provider_config(stub)
    assert isinstance(cfg, ProviderConfig)
    assert cfg.protocol == "anthropic"
    assert cfg.capabilities == frozenset()


def test_as_provider_config_rejects_an_unknown_protocol(qapp):
    stub = SimpleNamespace(name="stub", protocol="made-up", api_key="k", model="m")
    assert desktop_models._as_provider_config(stub).protocol == "openai-compat"


# ── 卡片只做摘要：测试入口统一在编辑表单里 ──────────────────
#
# 卡片按连接聚合（一个百炼连接带多个模型）。连通性测试只在编辑表单做——
# 每个模型行都有自己的「测试」按钮；卡片这一层不再放测试入口。

def two_models():
    return [provider(connection_id="dashscope", model="qwen3.6-flash"),
            provider("dashscope-2", "qwen3.7-flash", connection_id="dashscope")]


def card(page):
    return page._list_layout.itemAt(0).widget()


def test_card_offers_edit_and_delete_buttons(qapp, tmp_path):
    """卡片右上角是「编辑 / 删除」两个按钮，不再挂一个「…」菜单。"""
    from PySide6.QtWidgets import QMenu, QPushButton
    page = build_page(tmp_path, [provider("one", "m-one"), provider("two", "m-two")])
    row = card(page)
    assert row.findChildren(QMenu) == []
    texts = [button.text() for button in row.findChildren(QPushButton)]
    assert texts == ["编辑", "删除"]
    assert row.findChild(QPushButton, "providerDelete").isEnabled()


def test_last_connection_cannot_be_deleted(qapp, tmp_path):
    """只剩一条连接时「删除」置灰：删光了设置页就没有模型可选。"""
    from PySide6.QtWidgets import QPushButton
    page = build_page(tmp_path, two_models())
    assert not card(page).findChild(QPushButton, "providerDelete").isEnabled()


def test_card_lists_every_model_of_the_connection(qapp, tmp_path):
    """多模型连接在卡片上只显示「N 个模型」，完整清单放进 tooltip——
    一长串省略号模型名是最显脏的地方。"""
    page = build_page(tmp_path, two_models())
    row = card(page)
    texts = [label.text() for label in row.findChildren(QLabel)]
    assert any("2 个模型" in text for text in texts)
    count = next(label for label in row.findChildren(QLabel) if "个模型" in label.text())
    assert "qwen3.6-flash" in count.toolTip() and "qwen3.7-flash" in count.toolTip()


def test_refresh_active_combo_preserves_exact_model_when_provider_names_repeat(qapp, tmp_path):
    entries = [
        provider("dashscope", "deepseek-v4-pro-0813", connection_id="dashscope"),
        provider("dashscope", "deepseek-v4.1-flash-1017", connection_id="dashscope"),
        provider("dashscope", "qwen3.7-flash", connection_id="dashscope"),
    ]
    page = build_page(tmp_path, entries)
    page.active_combo.setCurrentIndex(1)
    assert page.providers()[page.active_index()].model == "deepseek-v4.1-flash-1017"
    page._refresh_active_combo()
    assert page.active_index() == 1
    assert page.providers()[page.active_index()].model == "deepseek-v4.1-flash-1017"
    # 编辑同连接并重新保存后仍保持当前选中的模型，不弹回第一条 dashscope。
    page._editor = SimpleNamespace(existing=list(entries))
    assert page._save_editor([0, 1, 2], entries) is True
    assert page.active_index() == 1
    assert page.providers()[page.active_index()].model == "deepseek-v4.1-flash-1017"
