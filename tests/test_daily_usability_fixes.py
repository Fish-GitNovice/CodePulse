"""Regression tests for real-world desktop runtime bugs found in logs."""

from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QAbstractItemView, QComboBox

from codepulse import config as cfg
from codepulse.desktop.chat.desktop_model_picker import (
    ModelReasoningSelector,
    ModelSettingsPopup,
    ReasoningSubmenuPopup,
    _ModelChoiceList,
)
from codepulse.desktop.theme.desktop_combo_popup import ComboPopup
from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview
from codepulse.desktop.workspace.desktop_workspace_widgets import WorkspaceTree
from test_desktop_workspace import qapp  # noqa: F401


def test_reasoning_submenu_hover_and_row_hit_testing(qapp):
    selector = ModelReasoningSelector()
    selector.addItem("DeepSeek")
    popup = ModelSettingsPopup(selector)
    sub = ReasoningSubmenuPopup(popup, 0, (("低", "low"), ("中", "medium"), ("高", "high")), "high")
    sub.show()
    qapp.processEvents()
    try:
        assert sub.hovered_index is None
        sub.set_hovered(1)
        assert sub.hovered_index == 1
        assert sub.rows[1].hovered is True

        row2_center = sub.rows[2].mapToGlobal(sub.rows[2].rect().center())
        assert sub.row_index_at(row2_center) == 2
        sub.handle_hover(row2_center)
        assert sub.hovered_index == 2
        assert sub.rows[1].hovered is False
        assert sub.rows[2].hovered is True

        # Out-of-bounds or outside coordinates clear hover without raising.
        sub.handle_hover(QPoint(-9999, -9999))
        assert sub.hovered_index is None
        sub.set_hovered(99)
        assert sub.hovered_index is None
    finally:
        sub.close()
        popup.close()
        selector.close()


def test_html_preview_shows_csp_banner_for_blocked_cdn_and_resets(qapp, tmp_path):
    html = tmp_path / "scene.html"
    html.write_text("<h1>test</h1>", encoding="utf-8")
    preview = HtmlPreview()
    preview.resize(600, 400)
    preview.show()
    preview.path = html
    preview._unloaded = False
    try:
        assert not preview.csp_banner.isVisible()

        # Unrelated console warnings do not show the CSP banner.
        preview._on_console_message(1, "THREE.Material: flatShading warning", "")
        assert not preview.csp_banner.isVisible()

        # Chromium CSP refusal message shows the banner with external browser option.
        preview._on_console_message(
            2,
            "Refused to load the script 'https://unpkg.com/three@0.160.0/build/three.min.js' "
            "because it violates the following Content Security Policy directive: \"script-src 'self'\".",
            str(html),
        )
        assert preview.csp_banner.isVisible()

        # Dismissing hides it and suppresses repeat popups for the same load.
        preview._dismiss_csp_banner()
        assert not preview.csp_banner.isVisible()
        preview._on_console_message(2, "Refused to load the script 'https://cdn.jsdelivr.net/x.js'", "")
        assert not preview.csp_banner.isVisible()

        # Unload resets dismissal state cleanly.
        preview.unload()
        assert preview._csp_banner_dismissed is False
        assert not preview.csp_banner.isVisible()
    finally:
        preview.close()


def test_combo_popup_model_list_and_workspace_tree_disable_inline_editors(qapp):
    combo = QComboBox()
    combo.addItems(["Alpha", "Beta"])
    popup = ComboPopup(combo)
    try:
        assert popup.view.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    finally:
        popup.close()
        combo.close()

    tree = WorkspaceTree()
    try:
        assert tree.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    finally:
        tree.close()

    from PySide6.QtWidgets import QWidget

    dummy_choices = QWidget()
    dummy_choices.root = None
    model_list = _ModelChoiceList(dummy_choices)
    try:
        assert model_list.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    finally:
        model_list.close()
        dummy_choices.close()


def test_config_and_mcp_warnings_deduplicate_without_dropping_diagnostics(tmp_path, capsys):
    proj_cfg = tmp_path / ".codepulse" / "config.yaml"
    proj_cfg.parent.mkdir(parents=True)
    raw = {"image_generation": {"base_url": "http://127.0.0.1:8188"}}
    trust = tmp_path / "trust.yaml"

    dropped1: list[str] = []
    cfg.apply_config_trust(raw, path=proj_cfg, project_root=tmp_path, trust_path=trust, dropped=dropped1)
    dropped2: list[str] = []
    cfg.apply_config_trust(raw, path=proj_cfg, project_root=tmp_path, trust_path=trust, dropped=dropped2)

    assert dropped1 == ["image_generation.base_url"]
    assert dropped2 == ["image_generation.base_url"]
    err = capsys.readouterr().err
    assert err.count("image_generation.base_url 未受信任，已忽略") == 1

    # Unset MCP env var warning is also deduplicated.
    var_name = "CODEPULSE_TEST_MISSING_TOKEN_XYZ"
    cfg._expand_mcp_value(f"${{{var_name}}}", "github", "headers.Authorization")
    cfg._expand_mcp_value(f"${{{var_name}}}", "github", "headers.Authorization")
    err_mcp = capsys.readouterr().err
    assert err_mcp.count(f"references unset ${{{var_name}}}") == 1
