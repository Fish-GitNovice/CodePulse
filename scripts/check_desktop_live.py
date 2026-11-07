"""One real desktop turn, against an app-owned visual QA backdrop."""
import time
from pathlib import Path
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QColor, QPainter, QLinearGradient
from PySide6.QtWidgets import QApplication, QWidget
from codepulse.desktop.desktop_glass import SilverDesktopApp
from _desktop_qa import isolate_desktop_settings

isolate_desktop_settings()

class Backdrop(QWidget):
    def paintEvent(self, event):
        with QPainter(self) as painter:
            gradient = QLinearGradient(0, 0, self.width(), self.height())
            gradient.setColorAt(0, QColor('#c6d5e0'))
            gradient.setColorAt(.6, QColor('#e0d1db'))
            gradient.setColorAt(1, QColor('#c3cfda'))
            painter.fillRect(self.rect(), gradient)

app = QApplication([])
app.setQuitOnLastWindowClosed(False)
app.setStyle('Fusion')
rear = Backdrop()
rear.setWindowFlags(Qt.WindowType.FramelessWindowHint)
rear.setGeometry(app.primaryScreen().geometry())
window = SilverDesktopApp(Path.cwd())
window.move(130, 80)
started = time.monotonic()
def send():
    window.input.setPlainText('你好，请只回复：连接正常。')
    window.send()
    print('SENT_REAL_TURN', flush=True)
    timer.start(300)
def check():
    elapsed = time.monotonic()-started
    if not window.busy:
        timer.stop()
        detail = window._last_error
        for cfg in window.providers:
            detail = detail.replace(cfg.api_key, '[REDACTED]')
        print('FINISHED', round(elapsed, 1), 'error', detail, 'state', window.status.text(), flush=True)
        print('TRANSCRIPT', window.transcript.toPlainText()[-700:], flush=True)
        window.grab().save('.codepulse/ui-preview/silver-live-check.png')
        window.close(); rear.close(); app.quit()
    elif elapsed > 110:
        print('WATCHDOG_STOP', flush=True)
        window.stop()
timer = QTimer(); timer.timeout.connect(check)
QTimer.singleShot(500, send)
app.exec()
