"""Settings expose user choices while execution policy stays application-owned."""
from PySide6.QtWidgets import QLineEdit, QStackedWidget, QWidget

from codepulse.runtime_policy import MAX_AGENT_ITERATIONS
from test_desktop_model_settings import qapp, window, open_models_page  # noqa: F401


def test_general_settings_omit_internal_execution_and_sidebar_controls(qapp, window):
    dialog, _ = open_models_page(window)
    assert dialog.findChild(QWidget, 'settingsMaxIterations') is None
    assert dialog.findChild(QWidget, 'settingsAutoArtifacts') is None
    for name in ('appearance_chat_font_size', 'settingsPermission', 'settingsUsage',
                 'settingsElapsed', 'settingsThinking', 'settingsStreamAnimation'):
        assert dialog.findChild(QWidget, name) is not None
    assert window.max_iterations == MAX_AGENT_ITERATIONS
    dialog.reject()


def test_removed_execution_options_are_not_search_results(qapp, window):
    dialog, _ = open_models_page(window)
    search = dialog.findChild(QLineEdit, 'settingsSearch')
    contents = dialog.findChild(QStackedWidget, 'settingsContents')
    for query in ('自动执行', '轮次', 'max_iterations'):
        search.setText(query)
        qapp.processEvents()
        assert contents.currentIndex() == contents.count() - 1
    search.setText('权限')
    qapp.processEvents()
    assert contents.currentIndex() == 0
    dialog.reject()


def test_model_editor_keeps_connection_metadata_without_runtime_knobs(qapp, window):
    dialog, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    for name in ('modelMaxOutput', 'modelTimeout', 'modelThinkingMode'):
        assert editor.panel.findChild(QWidget, name) is None
    assert editor.panel.findChild(QWidget, 'modelContextWindow') is not None
    assert editor._api_key is not None and editor._base_url is not None
    dialog.reject()
