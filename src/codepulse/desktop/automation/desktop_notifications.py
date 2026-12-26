"""Desktop Qt system-tray notification helper for background automation runs."""
from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QStyle, QSystemTrayIcon


def show_qt_notification(title: str, body: str) -> None:
    """Display a short-lived Qt system-tray notification balloon."""
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("CodePulse")
    if not QSystemTrayIcon.isSystemTrayAvailable() or not QSystemTrayIcon.supportsMessages():
        return
    tray = QSystemTrayIcon(app.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxInformation))
    tray.setToolTip("CodePulse 定时任务")
    tray.show()
    QTimer.singleShot(
        300,
        lambda: tray.showMessage(
            title,
            body[:240],
            QSystemTrayIcon.MessageIcon.Information,
            8000,
        ),
    )
    QTimer.singleShot(10000, app.quit)
    app.exec()
    tray.hide()


__all__ = ["show_qt_notification"]
