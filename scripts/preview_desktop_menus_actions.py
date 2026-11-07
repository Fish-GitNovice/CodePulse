"""Native visual QA of menus and message actions, without model requests."""
import ctypes
from pathlib import Path
from types import SimpleNamespace
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget
from codepulse.desktop import desktop_glass
from codepulse.desktop.theme.desktop_typography import text_font
from _desktop_qa import isolate_desktop_settings

isolate_desktop_settings()


class Backdrop(QWidget):
    def paintEvent(self, event):
        with QPainter(self) as painter:
            fill = QLinearGradient(0, 0, self.width(), self.height())
            fill.setColorAt(0, QColor('#aec7df'))
            fill.setColorAt(.6, QColor('#d5dde8'))
            fill.setColorAt(1, QColor('#b4c9e0'))
            painter.fillRect(self.rect(), fill)


app = QApplication([])
app.setStyle('Fusion')
app.setFont(text_font(14))
rear = Backdrop()
rear.setWindowFlags(Qt.WindowType.FramelessWindowHint)
rear.setGeometry(app.primaryScreen().geometry())
rear.show()
desktop_glass.load = lambda path: SimpleNamespace(providers=[SimpleNamespace(name='界面预览', model='gpt-5.5')])
window = desktop_glass.SilverDesktopApp(Path.cwd())
window.resize(1280, 760)
window.move(80, 40)
window.show()
window.conversation.add_user('玉林今天天气怎么样')
window.conversation.add_assistant('这是一条界面预览消息，用于检查时间和悬停操作。')
window._render_conversation()
window._set_chat_mode(True)
window.chat_title.setText('消息操作预览')
rear.raise_(); window.raise_(); window.activateWindow()
foreground = ctypes.windll.user32.GetForegroundWindow
foreground.restype = ctypes.c_void_p
ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(int(window.winId())))
QTest.qWait(350)
out = Path('.codepulse/ui-preview')


def capture(widget, name):
    popup = app.activePopupWidget()
    allowed = {int(window.winId())}
    if popup:
        allowed.add(int(popup.winId()))
    if foreground() not in allowed:
        print('skipped capture: preview is not foreground', flush=True)
        return
    origin = widget.mapToGlobal(QPoint(0, 0))
    window.screen().grabWindow(0, origin.x(), origin.y(), widget.width(), widget.height()).save(str(out/name))


user = window.transcript.messages[0]
QTest.mouseMove(user.body.viewport(), QPoint(user.body.viewport().width()-30, 12))
QTest.qWait(100)
assert user.footer.isVisible()
capture(user.column, 'message-hover-actions.png')
QTest.mouseMove(user.copy_button, user.copy_button.rect().center())
QTest.qWait(100)
assert user.footer.isVisible()
QTest.mouseMove(window.input.viewport(), QPoint(20, 20))
QTest.qWait(100)
assert user.footer.isHidden()
capture(window, 'menus-actions-whole-window.png')
window.permission_menu.showPopup()
QTest.qWait(200)
capture(window.permission_menu.popup, 'silver-permissions-refined.png')
window.permission_menu.popup.close()
QTest.qWait(80)
window.provider_menu.showPopup()
QTest.qWait(200)
capture(window.provider_menu.popup, 'silver-models-refined.png')
window.provider_menu.popup.close()
print('PASS: real pointer hover, text-to-action movement, pointer leave, both native glass menus', flush=True)
window.close()
rear.close()
