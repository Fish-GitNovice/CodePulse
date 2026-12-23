"""Exercise a real desktop window with an isolated profile in the release gate."""
from pathlib import Path
import os
import sys
import tempfile


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="codepulse-window-") as folder:
        root = Path(folder)
        os.environ["CODEPULSE_HOME"] = folder
        os.environ["CODEPULSE_CACHE_DIR"] = str(root / "cache")
        os.environ["CODEPULSE_AUTOMATION_HOME"] = str(root / "automation")
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        # Do not import a user's legacy profile on a release-test machine.
        (root / "desktop.ini").touch()
        from PySide6.QtCore import QEvent, QEventLoop, Qt, QTimer
        from PySide6.QtWidgets import QApplication
        from codepulse.desktop.desktop_glass import SilverDesktopApp

        app = QApplication.instance() or QApplication([sys.argv[0]])
        window = SilverDesktopApp(root)
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.show()
        app.processEvents()
        window._open_settings_now()
        dialog = window._settings_dialog
        state = dialog.web_bridge.build_initial_state()
        # Exercise the bundled WebEngine subprocess, assets and WebChannel end to end.
        loop = QEventLoop()
        connected = False

        def check_bridge():
            dialog.web_view.page().runJavaScript(
                "Boolean(typeof cpBridge !== 'undefined' && cpBridge)", on_result,
            )

        def on_result(value):
            nonlocal connected
            if value:
                connected = True
                loop.quit()
            elif loop.isRunning():
                QTimer.singleShot(80, check_bridge)

        watchdog = QTimer()
        watchdog.setSingleShot(True)
        watchdog.timeout.connect(loop.quit)
        watchdog.start(12000)
        QTimer.singleShot(0, check_bridge)
        loop.exec()
        watchdog.stop()
        ready = (connected and window.isVisible() and window.input is not None
                 and bool(state["toolsCatalog"]["dependencies"]))
        dialog.close()
        closed = window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        return 0 if ready and closed else 1


if __name__ == "__main__":
    raise SystemExit(main())
