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
    assert contents.currentWidget().findChild(QWidget, 'settingsPermission') is not None
    dialog.reject()


def test_model_editor_keeps_connection_metadata_without_runtime_knobs(qapp, window):
    dialog, page = open_models_page(window)
    page._edit(0)
    editor = page._editor
    # 运行参数（输出预算 / 超时 / 思考）由程序管理；上下文窗口与能力改为自动
    # 识别（README「无需逐项选择」）。编辑器只保留连接信息表单。
    for name in ('modelMaxOutput', 'modelTimeout', 'modelThinkingMode', 'modelContextWindow'):
        assert editor.panel.findChild(QWidget, name) is None
    assert editor._api_key is not None and editor._base_url is not None
    dialog.reject()
