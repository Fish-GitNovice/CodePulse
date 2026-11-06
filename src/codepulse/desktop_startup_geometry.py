"""Start in a centered normal window, even after closing while maximized."""
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QCursor, QGuiApplication


def prepare_startup_geometry(window, settings=None, *, screen=None):
    if settings is not None:
        saved = settings.value("geometry")
        if saved is not None:
            window.restoreGeometry(saved)
    # saveGeometry stores the maximized/fullscreen state as well as its size.
    # Restore useful smaller dimensions, but never reopen in those states.
    window.setWindowState(Qt.WindowState.WindowNoState)
    screen = (screen or QGuiApplication.screenAt(QCursor.pos()) or window.screen()
              or QGuiApplication.primaryScreen())
    if screen is None:
        window.resize(min(window.width(), 1280), min(window.height(), 820))
        return
    area = screen.availableGeometry()
    # The desktop's normal minimum is wider than a small/remote display.
    # Normalize that constraint before sizing every startup surface alike.
    window.setMinimumSize(min(window.minimumWidth(), round(area.width() * .84)),
                          min(window.minimumHeight(), round(area.height() * .84)))
    width = min(window.width(), 1280, round(area.width() * .84))
    height = min(window.height(), 820, round(area.height() * .84))
    window.resize(max(window.minimumWidth(), width), max(window.minimumHeight(), height))
    window.setGeometry(QRect(area.center() - window.rect().center(), window.size()))
