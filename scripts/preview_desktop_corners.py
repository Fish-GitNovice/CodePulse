"""Inspect our window's corners over an app-owned patterned backdrop."""
import sys
import ctypes
from pathlib import Path
from types import SimpleNamespace
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget
from codepulse import desktop_glass
from _desktop_qa import isolate_desktop_settings

isolate_desktop_settings()


class Backdrop(QWidget):
    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), QColor('#254775'))
            painter.setPen(QPen(QColor('#698bb3'), 12))
            for y in range(-self.width(), self.height()+self.width(), 32):
                painter.drawLine(0, y, self.width(), y+self.width())


app = QApplication([])
app.setStyle('Fusion')
rear = Backdrop()
rear.setWindowFlags(Qt.WindowType.FramelessWindowHint)
rear.setGeometry(app.primaryScreen().geometry())
rear.show()
desktop_glass.load = lambda path: SimpleNamespace(providers=[SimpleNamespace(name='local', model='UI preview')])
window = desktop_glass.SilverDesktopApp(Path.cwd())
window.resize(1100, 700)
window.move(100, 100)
window.show()
window.raise_()
window.activateWindow()
QTest.qWait(500)
mode = sys.argv[1] if len(sys.argv)>1 else 'after'
path = Path('.codepulse/ui-preview')
path.mkdir(parents=True, exist_ok=True)


def capture(suffix):
    rear.raise_()
    window.raise_()
    window.activateWindow()
    foreground = ctypes.windll.user32.GetForegroundWindow
    foreground.restype = ctypes.c_void_p
    ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(int(window.winId())))
    QTest.qWait(100)
    if foreground() != int(window.winId()):
        print('skipped capture: our preview is not foreground', flush=True)
        return
    origin = window.mapToGlobal(QPoint(0, 0))
    for name, dx, dy in [('tl', -8, -8), ('tr', window.width()-56, -8), ('bl', -8, window.height()-56), ('br', window.width()-56, window.height()-56)]:
        window.screen().grabWindow(0, origin.x()+dx, origin.y()+dy, 64, 64).save(str(path/f'corners-{mode}-{suffix}-{name}.png'))


capture('normal')
window._toggle_files()
QTest.qWait(200)
capture('files')
window.showMaximized()
QTest.qWait(150)
if mode == 'after':
    assert window._native_shape[-1] is True
window.showNormal()
QTest.qWait(150)
if mode == 'after':
    assert window._native_shape[-1] is False
window.resize(1000, 650)
QTest.qWait(150)
capture('resized')
print('captured', mode, 'normal, file panel, resized; maximize/restore checked', flush=True)
window.close()
rear.close()
