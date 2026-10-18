"""「模型」设置页与添加/编辑表单的单测。

这一层是用户唯一直接接触的模型接入入口，所以钉住三件事：
- 目录预设要**预填**到"只差一个 Key"（协议 / 端点 / 模型候选 / 能力都带好）；
- 校验失败要在表单内提示，而不是把半成品写进配置；
- 编辑全程落在**草稿**里，`providers_changed()` 按"将要落盘的内容"判断有无改动。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QFrame, QLabel, QVBoxLayout, QWidget

from codepulse import desktop_models
from codepulse.config import ConfigError, ProviderConfig, project_config_path
from codepulse.desktop_models import CUSTOM_KEY, ModelsPage, ProviderForm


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
    assert page.active_combo.itemText(0) == "local · test-model"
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


def test_note_exposes_the_config_file_in_its_tooltip(qapp, tmp_path):
    page = build_page(tmp_path, [provider()])
    notes = page.host.findChildren(QLabel)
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


def test_add_appends_and_selects_the_new_provider(qapp, tmp_path, monkeypatch):
    page = build_page(tmp_path, [provider()])
    created = provider("added", "added-model")

    class FakeForm:
        def __init__(self, *args, **kwargs):
            self.dialog = SimpleNamespace(exec=lambda: QDialog.DialogCode.Accepted)

        def result_provider(self):
            return created

    monkeypatch.setattr(desktop_models, "ProviderForm", FakeForm)
    page._add()
    assert [item.name for item in page.providers()] == ["local", "added"]
    assert page.active_index() == 1  # 新建的自动成为当前模型
    assert page.providers_changed() is True


def test_add_cancelled_changes_nothing(qapp, tmp_path, monkeypatch):
    page = build_page(tmp_path, [provider()])

    class FakeForm:
        def __init__(self, *args, **kwargs):
            self.dialog = SimpleNamespace(exec=lambda: QDialog.DialogCode.Rejected)

        def result_provider(self):  # pragma: no cover - 取消后不该被调用
            raise AssertionError("取消后不应取结果")

    monkeypatch.setattr(desktop_models, "ProviderForm", FakeForm)
    page._add()
    assert page.providers_changed() is False


def test_edit_replaces_the_entry_in_place(qapp, tmp_path, monkeypatch):
    page = build_page(tmp_path, [provider(), provider("other", "other-model")])
    updated = provider("other", "renamed-model")

    class FakeForm:
        def __init__(self, *args, **kwargs):
            self.dialog = SimpleNamespace(exec=lambda: QDialog.DialogCode.Accepted)

        def result_provider(self):
            return updated

    monkeypatch.setattr(desktop_models, "ProviderForm", FakeForm)
    page._edit(1)
    assert page.providers()[1].model == "renamed-model"
    assert page.providers()[0].model == "test-model"  # 未动的那条不受影响


def test_test_button_reports_probe_result(qapp, tmp_path, monkeypatch):
    page = build_page(tmp_path, [provider()])
    shown: list[str] = []
    monkeypatch.setattr(page, "_status_hint", shown.append)
    monkeypatch.setattr(desktop_models, "probe_provider", lambda cfg: (True, "连接正常"))
    page._test(0)
    assert shown[-1].startswith("✓")


# ── 表单：目录预设预填 ──────────────────────────────────────

def select_preset(form: ProviderForm, key: str) -> None:
    for row in range(form._picker.count()):
        if form._picker.item(row).data(Qt.ItemDataRole.UserRole) == key:
            form._picker.setCurrentRow(row)
            break
    else:  # pragma: no cover - 目录里没有这个 key
        raise AssertionError(f"目录里没有 {key!r}")
    form._go_form()


def make_form(qapp, *, editing=None, existing=None) -> ProviderForm:
    return ProviderForm(None, existing=existing or [], editing=editing)


def test_form_starts_on_the_provider_picker(qapp):
    form = make_form(qapp)
    assert form._pages.currentIndex() == 0
    assert form._picker.count() >= 2


def test_picker_offers_a_custom_entry_last(qapp):
    form = make_form(qapp)
    last = form._picker.item(form._picker.count() - 1)
    assert last.data(Qt.ItemDataRole.UserRole) == CUSTOM_KEY
    assert "自定义" in last.text()


def test_preset_fills_protocol_endpoint_and_model_candidates(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    assert form._protocol.currentData() == "openai-compat"
    assert form._base_url.text() == "https://api.deepseek.com"
    assert form._model.count() >= 1
    assert form._model.currentText() == "deepseek-chat"
    assert form._pages.currentIndex() == 1


def test_preset_hint_names_the_key_environment_variable(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    assert "DEEPSEEK_API_KEY" in form._form_hint.text()


def test_local_endpoint_says_no_key_is_needed(qapp):
    form = make_form(qapp)
    select_preset(form, "ollama")
    assert "无需 API Key" in form._form_hint.text()


def test_custom_entry_reveals_the_protocol_selector(qapp):
    form = make_form(qapp)
    select_preset(form, CUSTOM_KEY)
    assert form._protocol_row.isVisibleTo(form._pages.currentWidget()) is True
    assert form._base_url.text() == ""


def test_preset_hides_the_protocol_selector(qapp):
    form = make_form(qapp)
    select_preset(form, "anthropic")
    assert form._protocol_row.isVisibleTo(form._pages.currentWidget()) is False


def test_editing_opens_directly_on_the_form_with_existing_values(qapp):
    existing = provider("deepseek", "deepseek-reasoner", provider="deepseek", api_key="sk-live")
    form = make_form(qapp, editing=existing, existing=[existing])
    assert form._pages.currentIndex() == 1
    assert form._name.text() == "deepseek"
    assert form._api_key.text() == "sk-live"
    assert form._model.currentText() == "deepseek-reasoner"


# ── 表单：窗口不越出可视区域 ────────────────────────────────

def test_form_never_overflows_a_short_window_when_advanced_expands(qapp):
    """回归：展开「高级选项」后，表单窗必须完整落在可视区域内。

    此前表单页直接堆在对话框布局里，布局一变高，无边框顶层窗就按 sizeHint
    自动长高（实测 620 → 892px），且没有任何钳制——在可用高度不足 900px 的
    屏幕 / 高 DPI 缩放 / 窗口化运行时，底部的「保存」按钮会被屏幕或任务栏
    吞掉，点不到也算保存不了。
    """
    from PySide6.QtWidgets import QScrollArea

    host = QWidget()
    host.resize(760, 520)
    host.show()
    QApplication.processEvents()
    form = ProviderForm(host, existing=[provider()], editing=provider("deepseek", "m"))
    dialog = form.dialog
    dialog.show()
    QApplication.processEvents()
    try:
        form._toggle_advanced()
        QApplication.processEvents()

        area = dialog.screen().availableGeometry()
        window_rect = host.frameGeometry()
        assert area.contains(dialog.frameGeometry()), (dialog.frameGeometry(), area)
        # 主窗在屏幕内时，弹窗也得收在应用窗口边界里（"软件界面"的可视范围）
        if area.contains(window_rect):
            assert window_rect.contains(dialog.frameGeometry()), (dialog.frameGeometry(), window_rect)
        # 超出部分必须滚得到，而不是被裁掉：页脚留在滚动区外，底部按钮永远可见
        assert dialog.findChild(QScrollArea, "modelFormScroll") is form._scroll
        assert form._scroll.verticalScrollBar().maximum() > 0
        assert form._test.isVisible()
        assert form._scroll.widget() is form._pages
    finally:
        dialog.close()
        dialog.deleteLater()
        host.close()
        host.deleteLater()
        QApplication.processEvents()


def test_form_shrinks_back_when_advanced_collapses(qapp):
    """收起折叠区后窗口跟着回缩；高度永远不超过可视区域。"""
    form = make_form(qapp)
    dialog = form.dialog
    dialog.show()
    QApplication.processEvents()
    try:
        collapsed = dialog.height()
        form._toggle_advanced()
        QApplication.processEvents()
        area = dialog.screen().availableGeometry()
        assert dialog.height() >= collapsed
        assert dialog.height() <= area.height()
        form._toggle_advanced()
        QApplication.processEvents()
        assert dialog.height() == collapsed
    finally:
        dialog.close()
        dialog.deleteLater()
        QApplication.processEvents()


def test_form_content_never_clips_horizontally(qapp):
    """回归：表单内容不能比滚动视口更宽。

    窗口宽度以前是按 `dialog.sizeHint().width()` 算的，而滚动容器的 sizeHint 被
    Qt 用 `boundedTo(36*h, 24*h)` 封过，永远报不出内容的真实最小宽——窗口宽度
    于是恒等于 `minimumWidth`(560)，内容更宽时右侧被窗口边缘**直接裁掉**（横向
    滚动条当时是关的，滚也滚不到）。用户看到的是 API Key 的「显示」勾选框只剩
    半个、能力行最后一个 chip 被切。
    """
    host = QWidget()
    host.resize(1080, 744)
    host.show()
    QApplication.processEvents()
    form = ProviderForm(host, existing=[provider()], editing=provider("deepseek", "m"))
    dialog = form.dialog
    dialog.show()
    QApplication.processEvents()
    try:
        for expanded in (False, True):
            if expanded:
                form._toggle_advanced()
                QApplication.processEvents()
            viewport = form._scroll.viewport().width()
            assert form._pages.minimumSizeHint().width() <= viewport, (
                f"内容最小宽 {form._pages.minimumSizeHint().width()} > 视口 {viewport}"
                f"（expanded={expanded}）")
            if expanded:
                chips = form._capability_boxes["vision"].parentWidget()
                right = chips.mapTo(form._scroll.viewport(), chips.rect().topRight()).x()
                assert right <= viewport, "能力 chip 行越过了视口右边缘"
    finally:
        dialog.close()
        dialog.deleteLater()
        host.close()
        host.deleteLater()
        QApplication.processEvents()


def test_expanding_advanced_keeps_the_window_when_content_cannot_fit(qapp):
    """装不下时窗口不"被拉长"，改为滚动，并且新展开的块自动滚进视野。

    以前的 `_fit_to_content()` 无条件把窗口撑到可视区上限（620 → 752），剩下的
    内容落在视口之外；用户既看不到「模型能力」那一行，也看不出下面还有东西。
    """
    host = QWidget()
    host.resize(1080, 744)
    host.show()
    QApplication.processEvents()
    form = ProviderForm(host, existing=[provider()], editing=provider("deepseek", "m"))
    dialog = form.dialog
    dialog.show()
    QApplication.processEvents()
    try:
        collapsed = dialog.height()
        form._toggle_advanced()
        QApplication.processEvents()
        QApplication.processEvents()
        assert dialog.height() == collapsed, "内容装不下时不应改变窗口尺寸"
        bar = form._scroll.verticalScrollBar()
        assert bar.maximum() > 0
        top = bar.value()
        bottom = top + form._scroll.viewport().height()
        block = form._advanced
        assert block.y() >= top and block.y() + block.height() <= bottom, (
            "展开后的块应当自动滚进视口")
    finally:
        dialog.close()
        dialog.deleteLater()
        host.close()
        host.deleteLater()
        QApplication.processEvents()


# ── 表单：collect 校验 ──────────────────────────────────────

def test_collect_builds_a_preset_backed_provider(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    form._api_key.setText("sk-live")
    cfg = form.collect()
    assert cfg.name == "deepseek"
    assert cfg.provider == "deepseek"
    assert cfg.protocol == "openai-compat"
    assert cfg.base_url == "https://api.deepseek.com"
    assert cfg.model == "deepseek-chat"
    # 能力来自目录预设 + 协议默认
    assert "tool_use" in cfg.capabilities
    assert cfg.capabilities_explicit is False


def test_collect_rejects_missing_model(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    form._api_key.setText("sk-live")
    form._model.setCurrentText("")
    with pytest.raises(ConfigError, match="模型名"):
        form.collect()


def test_collect_rejects_missing_api_key(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    with pytest.raises(ConfigError, match="API Key"):
        form.collect()


def test_collect_allows_env_reference_as_the_key(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    form._api_key.setText("${DEEPSEEK_API_KEY}")
    assert form.collect().api_key == "${DEEPSEEK_API_KEY}"


def test_collect_fills_local_placeholder_for_keyless_endpoint(qapp):
    form = make_form(qapp)
    select_preset(form, "ollama")
    form._model.setCurrentText("llama3")
    assert form.collect().api_key == "local"


def test_collect_requires_base_url_for_custom_endpoint(qapp):
    form = make_form(qapp)
    select_preset(form, CUSTOM_KEY)
    form._api_key.setText("sk-live")
    form._model.setCurrentText("my-model")
    with pytest.raises(ConfigError, match="接口地址"):
        form.collect()


def test_collect_falls_back_to_the_model_name_as_display_name(qapp):
    form = make_form(qapp)
    select_preset(form, CUSTOM_KEY)
    form._base_url.setText("https://gw.test/v1")
    form._api_key.setText("sk-live")
    form._model.setCurrentText("my-model")
    assert form.collect().name == "my-model"


def test_collect_uses_the_typed_display_name(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    form._api_key.setText("sk-live")
    form._name.setText("公司中转")
    assert form.collect().name == "公司中转"


def test_advanced_values_are_collected(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    form._api_key.setText("sk-live")
    form._thinking.setChecked(True)
    form._context_window.setValue(32_000)
    form._max_output.setValue(8_192)
    form._timeout.setValue(45)
    form._temperature_on.setChecked(True)
    form._temperature.setValue(0.3)
    cfg = form.collect()
    assert cfg.thinking is True
    assert cfg.context_window == 32_000
    assert cfg.max_output_tokens == 8_192
    assert cfg.timeout == 45.0
    assert cfg.temperature == pytest.approx(0.3)


def test_temperature_is_none_unless_opted_in(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    form._api_key.setText("sk-live")
    assert form.collect().temperature is None


def test_auto_capabilities_show_the_inference_and_lock_the_boxes(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    assert form._auto_capabilities.isChecked() is True
    assert form._capability_boxes["tool_use"].isEnabled() is False
    assert form._capability_boxes["tool_use"].isChecked() is True  # 展示推断结果


def test_explicit_capabilities_replace_the_inference(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    form._api_key.setText("sk-live")
    form._auto_capabilities.setChecked(False)
    for box in form._capability_boxes.values():
        box.setChecked(False)
    form._capability_boxes["vision"].setChecked(True)
    cfg = form.collect()
    assert cfg.capabilities == frozenset({"vision"})
    assert cfg.capabilities_explicit is True


def test_duplicate_display_name_is_refused(qapp):
    existing = provider("taken", "m")
    form = make_form(qapp, existing=[existing])
    select_preset(form, "deepseek")
    form._api_key.setText("sk-live")
    form._name.setText("taken")
    form._accept()
    assert form.result_provider() is None
    assert "已被占用" in form._status.text()


def test_accept_stores_the_result(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    form._api_key.setText("sk-live")
    form._accept()
    result = form.result_provider()
    assert result is not None and result.name == "deepseek"


def test_editing_keeps_its_own_name_without_a_false_clash(qapp):
    """编辑自己时不该跟自己撞名。"""
    existing = provider("deepseek", "deepseek-chat", provider="deepseek")
    form = make_form(qapp, editing=existing, existing=[existing])
    form._api_key.setText("sk-live")
    form._accept()
    assert form.result_provider() is not None


def test_collect_error_is_shown_in_the_form_not_raised_to_the_caller(qapp):
    form = make_form(qapp)
    select_preset(form, "deepseek")
    form._accept()  # 没填 key
    assert form.result_provider() is None
    assert "API Key" in form._status.text()


def test_probe_runs_off_the_gui_thread_and_reports_back(qapp, monkeypatch):
    """探测是阻塞网络调用，必须走工作线程；这里用同步替身验证回调接线。"""
    form = make_form(qapp)
    select_preset(form, "deepseek")
    form._api_key.setText("sk-live")

    monkeypatch.setattr(desktop_models, "probe_provider", lambda cfg: (False, "认证失败"))

    class FakeSignal:
        def connect(self, slot):
            self.slot = slot

    class SyncThread:
        def __init__(self, cfg, parent=None):
            self.cfg = cfg
            self.finished_with = FakeSignal()

        def start(self):
            self.finished_with.slot(False, "认证失败")

    monkeypatch.setattr(desktop_models, "ProbeThread", SyncThread)
    form._run_probe()
    assert form._status.text().startswith("✗")
    assert form._test.isEnabled() is True


def test_probe_refuses_to_start_on_an_invalid_form(qapp, monkeypatch):
    form = make_form(qapp)
    select_preset(form, "deepseek")

    def explode(cfg):  # pragma: no cover - 校验没过就不该起线程
        raise AssertionError("表单不合法时不应发起探测")

    monkeypatch.setattr(desktop_models, "probe_provider", explode)
    form._run_probe()
    assert "API Key" in form._status.text()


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
