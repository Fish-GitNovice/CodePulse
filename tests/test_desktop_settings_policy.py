"""Settings expose user choices while execution policy stays application-owned."""
from PySide6.QtWidgets import QWidget

from codepulse.desktop.settings.desktop_provider_editor import ProviderEditorPanel
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS
from test_desktop_model_settings import qapp, window  # noqa: F401


def test_general_settings_omit_internal_execution_and_sidebar_controls(qapp, window):
    window._open_settings_now()
    dialog = window._settings_dialog
    state = dialog.web_bridge.build_initial_state()
    for internal_key in ('max_iterations', 'maxIterations', 'auto_expand_artifacts', 'autoExpandArtifacts'):
        assert internal_key not in state
    for user_key in ('fontSize', 'perm', 'usage', 'thinking'):
        assert user_key in state
    assert window.max_iterations == MAX_AGENT_ITERATIONS
    dialog.reject()


def test_removed_execution_options_are_not_search_results(qapp, window):
    from codepulse.desktop.settings.desktop_settings_web import SETTINGS_HTML_PATH

    html = SETTINGS_HTML_PATH.read_text(encoding='utf-8')
    assert 'max_iterations' not in html
    assert '自动展开产物' not in html
    assert '权限' in html


def test_model_editor_keeps_connection_metadata_without_runtime_knobs(qapp, window):
    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    bridge._open_native_provider_editor(0)
    editor_dlg = bridge._provider_dialog
    assert editor_dlg is not None
    panel = editor_dlg.findChild(ProviderEditorPanel)
    assert panel is not None
    editor = panel.editor
    for name in ('modelMaxOutput', 'modelTimeout', 'modelThinkingMode', 'modelContextWindow'):
        assert editor.panel.findChild(QWidget, name) is None
    assert editor._api_key is not None and editor._base_url is not None
    editor_dlg.reject()
    dialog.reject()
