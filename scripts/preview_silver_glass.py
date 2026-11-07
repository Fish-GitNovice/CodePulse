"""Visual QA against an app-owned backdrop; no other app contents are captured."""
from pathlib import Path
import sys
from PySide6.QtCore import Qt, QTimer, QRectF
from PySide6.QtGui import QPainter, QColor, QLinearGradient
from PySide6.QtWidgets import QApplication, QWidget
from codepulse.desktop.desktop_glass import SilverDesktopApp
from _desktop_qa import isolate_desktop_settings

isolate_desktop_settings()

class Backdrop(QWidget):
    def paintEvent(self, event):
        painter=QPainter(self)
        gradient=QLinearGradient(0, 0, self.width(), self.height())
        gradient.setColorAt(0, QColor('#b5c4d2'))
        gradient.setColorAt(.42, QColor('#e2c7d1'))
        gradient.setColorAt(1, QColor('#c2d1dd'))
        painter.fillRect(self.rect(), gradient)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(235,245,252,150))
        painter.drawEllipse(QRectF(40,120,360,420))
        painter.setBrush(QColor(166,164,194,100))
        painter.drawEllipse(QRectF(self.width()*.65, self.height()*.3, 260,430))

app=QApplication([])
app.setStyle('Fusion')
rear=Backdrop()
rear.setWindowFlags(Qt.WindowType.FramelessWindowHint)
rear.setGeometry(app.primaryScreen().geometry())
rear.show()
window=SilverDesktopApp(Path.cwd())
window.resize(1280,740)
window.move(30,10)
window.show()
window.activateWindow(); window.raise_()

def capture(name):
    rect=window.frameGeometry()
    window.screen().grabWindow(0,rect.x(),rect.y(),rect.width(),rect.height()).save('.codepulse/ui-preview/'+name)
    print(name, 'acrylic',window.acrylic_enabled,'logical size',window.width(),window.height())

def first():
    capture('silver-whole-window.png')
    window._toggle_files()
    QTimer.singleShot(400,second)
def second():
    capture('silver-files.png')
    if len(sys.argv)>1:
        window._toggle_files()
        for index in range(window.sessions_box.count()):
            item=window.sessions_box.item(index)
            if item.data(Qt.ItemDataRole.UserRole)==sys.argv[1]:
                window._open_selected_session(item)
                QTimer.singleShot(400,third)
                return
    window.close(); rear.close(); app.quit()
def third():
    capture('silver-chat-layout.png')
    window.provider_menu.showPopup()
    QTimer.singleShot(350,fourth)
def fourth():
    capture('silver-model-menu.png')
    if window.provider_menu.popup is not None:
        window.provider_menu.popup.close()
    window.permission_menu.showPopup()
    QTimer.singleShot(350,fifth)
def fifth():
    capture('silver-permission-menu.png')
    if window.permission_menu.popup is not None:
        window.permission_menu.popup.close()
    window.close(); rear.close(); app.quit()
QTimer.singleShot(600,first)
app.exec()
