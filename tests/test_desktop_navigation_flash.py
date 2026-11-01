"""侧栏刷新时不许把还没挂进布局的会话组 show 成独立顶层窗口。

用户反馈「首次对话会弹很多窗口一闪而过」：`_session_group` 在容器还没有
parent 的时候就 `setVisible(True)`，Qt 会把无父控件的 QWidget 变成真正的
顶层窗口——屏幕上就闪出几个带标题栏的空白小窗。这里用 Show 事件兜住，
任何顶层控件的出现都算回归。
"""
from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.sessions import list_sessions
from test_desktop_redesign import app, window  # noqa: F401 (fixtures)


def _top_level_shows(window, action):
    seen = []

    class Spy(QObject):
        def eventFilter(self, obj, event):
            if event.type() == QEvent.Type.Show and isinstance(obj, QWidget):
                if obj.isWindow() and obj is not window:
                    seen.append(obj)
            return False

    spy = Spy()
    application = QApplication.instance()
    application.installEventFilter(spy)
    try:
        action()
        application.processEvents()
    finally:
        application.removeEventFilter(spy)
    return seen


def test_refreshing_the_sidebar_shows_no_top_level_window(window):
    seen = _top_level_shows(window, window.sidebar_navigation.refresh_projects)
    assert seen == [], [type(widget).__name__ for widget in seen]


def test_session_group_is_hidden_until_it_joins_the_tree(window):
    navigation = window.sidebar_navigation
    sessions = list_sessions(str(window.project))
    group = navigation._session_group(window.project, sessions)
    try:
        assert group.parentWidget() is None
        assert not group.isVisible()
    finally:
        group.hide()
        group.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_session_groups_still_show_after_the_tree_is_built(window):
    """修复不能顺手把会话列表藏掉：挂进布局后必须真的可见且有高度。"""
    navigation = window.sidebar_navigation
    group = navigation._session_group(window.project, [])
    window.project_tree_layout.addWidget(group)
    group.show()
    QApplication.processEvents()
    assert group.parentWidget() is not None
    assert group.isVisible()
    assert group.maximumHeight() > 0
