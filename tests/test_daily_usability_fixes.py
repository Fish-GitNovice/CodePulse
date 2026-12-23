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


def test_html_preview_request_blocked_matches_origin_and_allows_fake_ip_domains(qapp, tmp_path, monkeypatch):
    import socket
    from PySide6.QtCore import QUrl
    from codepulse.desktop.workspace.desktop_workspace_browser import _browser_host_kind

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.97", 0))],
    )
    assert _browser_host_kind("cdn.jsdelivr.net") == "public"
    assert _browser_host_kind("198.18.0.97") == "metadata"

    html = tmp_path / "scene.html"
    html.write_text("<h1>test</h1>", encoding="utf-8")
    preview = HtmlPreview()
    preview.resize(600, 400)
    preview.show()
    preview.path = html
    preview._unloaded = False
    preview._requested = QUrl("http://127.0.0.1:54321/scene.html")
    try:
        # Unrelated browser tab origin does not raise banner on HtmlPreview.
        preview._on_request_blocked("metadata_or_unresolvable", "https://bad.example/x.js", "https://other.example/")
        assert not preview.csp_banner.isVisible()

        # Matching preview origin shows banner.
        preview._on_request_blocked("metadata_or_unresolvable", "https://bad.example/x.js", "http://127.0.0.1:54321/scene.html")
        assert preview.csp_banner.isVisible()
    finally:
        preview.close()


def test_browser_host_kind_caches_dns_and_grants_local_pointer_lock(qapp, monkeypatch):
    import socket
    from PySide6.QtCore import QUrl
    from PySide6.QtWebEngineCore import QWebEnginePage
    from codepulse.desktop.workspace import desktop_workspace_browser as dwb

    dwb._clear_host_kind_cache()
    calls = []

    def fake_getaddrinfo(*args, **kwargs):
        calls.append(args[0])
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert dwb._browser_host_kind("example.com") == "public"
    assert dwb._browser_host_kind("example.com") == "public"
    assert calls == ["example.com"]
    assert dwb.PREVIEW_HTTP_CACHE_MAX_BYTES >= 128 * 1024 * 1024

    granted = []

    class FakePage:
        def setFeaturePermission(self, origin, feature, policy):
            granted.append((origin.host(), feature, policy))

    fake_page = FakePage()
    mouse_lock = QWebEnginePage.Feature.MouseLock
    audio_cap = QWebEnginePage.Feature.MediaAudioCapture
    dwb._handle_preview_feature_permission(fake_page, QUrl("http://127.0.0.1:8765"), mouse_lock)
    dwb._handle_preview_feature_permission(fake_page, QUrl("https://evil.example"), mouse_lock)
    dwb._handle_preview_feature_permission(fake_page, QUrl("http://127.0.0.1:8765"), audio_cap)
    assert granted == [
        ("127.0.0.1", mouse_lock, QWebEnginePage.PermissionPolicy.PermissionGrantedByUser),
        ("evil.example", mouse_lock, QWebEnginePage.PermissionPolicy.PermissionDeniedByUser),
        ("127.0.0.1", audio_cap, QWebEnginePage.PermissionPolicy.PermissionDeniedByUser),
    ]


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
