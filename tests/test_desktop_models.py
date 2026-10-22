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
from PySide6.QtWidgets import QApplication, QDialog, QFrame, QLabel, QVBoxLayout, QWidget

from codepulse import desktop_models
from codepulse.config import ConfigError, ProviderConfig, project_config_path
from codepulse.desktop_models import ModelsPage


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
    assert page.active_combo.itemText(0) == "test-model"
    assert page.active_combo.itemText(1) == "other-model"
    assert page.active_index() == 0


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
    assert "添加提供商" in label.text()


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


def test_note_exposes_the_config_file_in_its_tooltip(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    notes = page.host.findChildren(QWidget)
    assert any("config.yaml" in label.toolTip() for label in notes)
    assert any("MCP" in label.toolTip() for label in notes)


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
    editor = page._editor
    editor._mode.button(1).click()
    editor._id.setText(name)
    editor._base_url.setText("https://example.test/v1")
    editor._api_key.setText("offline-key")
    editor._model.setCurrentText(model)
    editor._add_model()
    return editor


def test_add_appends_and_selects_the_new_provider(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    page._add()
    assert page._editor.panel.window() is page.host
    editor = fill_custom_editor(page)
    assert [item.name for item in page.providers()] == ["local", "added"]
    assert page.active_index() == 1
    assert page.providers_changed() is True
    assert page._editor is editor


def test_return_from_editor_keeps_automatically_saved_changes(qapp, tmp_path):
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


def card_menu(page):
    from PySide6.QtWidgets import QMenu
    card = page._list_layout.itemAt(0).widget()
    return card, card.findChildren(QMenu)[0]


def test_card_menu_keeps_only_delete(qapp, tmp_path):
    """测试搬到编辑表单后，卡片菜单里不该再冒出测试入口。"""
    page = build_page(tmp_path, two_models())
    _, menu = card_menu(page)
    assert [action.text() for action in menu.actions()] == ["删除提供商"]


def test_card_lists_every_model_of_the_connection(qapp, tmp_path):
    page = build_page(tmp_path, two_models())
    card, _ = card_menu(page)
    texts = [label.text() for label in card.findChildren(QLabel)]
    assert any("qwen3.6-flash、qwen3.7-flash" in text for text in texts)
