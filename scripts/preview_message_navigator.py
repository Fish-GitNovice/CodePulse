"""Capture the real hover-only conversation navigator using offline messages."""
import tempfile
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QEnterEvent, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass


sandbox = tempfile.TemporaryDirectory(prefix='codepulse-navigator-preview-')
project = Path(sandbox.name) / 'project'
project.mkdir()
isolate_desktop_settings(theme='light', copy_current=False, directory=Path(sandbox.name) / 'profile')
desktop_glass.load = lambda _: SimpleNamespace(providers=[SimpleNamespace(name='offline', model='preview')])
app = QApplication([])
app.setStyle('Fusion')
window = desktop_glass.SilverDesktopApp(project)
window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
window.resize(1180, 800)
window.show()
window._set_chat_mode(True)
for prompt in ('玉林明天的天气怎么样', '广西玉林', '玉林天气怎么样'):
    window._start_message('user', prompt)
    window._start_message('assistant', '这里是离线预览内容。\n\n' * 8)


def capture():
    nav = window.message_navigator
    nav.refresh()
    point = QPointF(nav.width() / 2, nav.height() / 2)
    global_point = QPointF(nav.mapToGlobal(point.toPoint()))
    QApplication.sendEvent(nav, QEnterEvent(point, point, global_point))
    QApplication.sendEvent(nav, QMouseEvent(QEvent.Type.MouseMove, point, global_point,
                          Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    QTimer.singleShot(120, save)


def save():
    nav = window.message_navigator
    region = nav.geometry().united(nav._card.geometry()).adjusted(-8, -8, 8, 8)
    output = Path('.codepulse/ui-preview/message-navigator').resolve()
    output.mkdir(parents=True, exist_ok=True)
    def save_frame(name):
        frame = window.stage.grab(region)
        solid = QPixmap(frame.size())
        solid.setDevicePixelRatio(frame.devicePixelRatioF())
        solid.fill(Qt.GlobalColor.white)
        with QPainter(solid) as painter:
            painter.drawPixmap(0, 0, frame)
        solid.save(str(output / name))
    save_frame('hover-preview.png')
    QApplication.sendEvent(nav, QEvent(QEvent.Type.Leave))
    assert not nav._card.isVisible()
    save_frame('off-rail.png')
    print(output)
    window.close()
    app.quit()


QTimer.singleShot(250, capture)
app.exec()
