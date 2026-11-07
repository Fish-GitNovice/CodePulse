"""一次性调试 9：reveal 后点击的完整链路。跑完即删。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from PySide6.QtCore import QObject, Qt, QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QScrollArea

from tests.test_settings_mcp import window, qapp, open_tools, settle  # noqa: F401
from codepulse.desktop.settings.desktop_mcp_settings import McpServerRow


class Snoop(QObject):
    def __init__(self):
        super().__init__()
        self.log = []

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.MouseButtonPress:
            self.log.append((obj.objectName() or obj.metaObject().className(), str(event.button())))
        return False


def test_debug_after_reveal(window):
    page = open_tools(window)
    echo = next(r for r in page.findChildren(McpServerRow) if r.data["name"] == "echo")
    parent = echo.parentWidget()
    while parent is not None and not isinstance(parent, QScrollArea):
        parent = parent.parentWidget()
    parent.ensureWidgetVisible(echo, 0, 0)
    QApplication.processEvents()
    QTest.qWait(50)
    QApplication.processEvents()
    print("row mapToGlobal center:", echo.mapToGlobal(echo.rect().center()))

    snoop = Snoop()
    QApplication.instance().installEventFilter(snoop)
    QTest.mouseClick(echo, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    QApplication.instance().removeEventFilter(snoop)
    print("press deliveries:", snoop.log)
    print("detail visible:", echo._detail.isVisible(), "hidden:", echo._detail.isHidden())
