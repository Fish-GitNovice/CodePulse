"""Offline captures of navigation resizing and half-width pull gestures."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt, QThreadPool
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass


isolate_desktop_settings(theme='light', copy_current=False)
app = QApplication([])
app.setStyle('Fusion')
desktop_glass.load = lambda *args, **kwargs: SimpleNamespace(
    providers=[SimpleNamespace(name='local', model='界面预览')])
output = Path('.codepulse/ui-preview/sidebar-resize').resolve()
output.mkdir(parents=True, exist_ok=True)

with TemporaryDirectory(prefix='codepulse-navigation-qa-') as directory:
    project = Path(directory) / 'CodePulse'
    project.mkdir()
    window = desktop_glass.SilverDesktopApp(project)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(1420, 900)
    window.show()
    window._set_chat_mode(True)
    window.transcript.start_message('user', '调整左侧面板的宽度。')
    window.transcript.start_message('assistant', '可以拖动左侧面板右边缘调整宽度。\n\n'
                                    '先向左缩到默认宽度，再拖过默认宽度的一半，即刻收起；'
                                    '收起后，从窗口左边缘向右拖过一半，即刻恢复。')

    def capture(name):
        QTest.qWait(30)
        for _ in range(4):
            app.processEvents()
        window.grab().save(str(output / f'{name}.png'))
        if not window.navigation_sidebar.isHidden():
            window.navigation_sidebar.grab().save(str(output / f'{name}-sidebar.png'))
        print(name, 'hidden=', window.navigation_sidebar.isHidden(),
              'width=', window.navigation_sidebar.width())

    def press():
        handle = window.navigation_resize
        center = handle.rect().center()
        origin = handle.mapToGlobal(center)
        QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=center)
        return origin

    def move(origin, delta, *, release=False):
        handle = window.navigation_resize
        point = origin + QPoint(delta, 0)
        QApplication.sendEvent(handle, QMouseEvent(
            QEvent.Type.MouseButtonRelease if release else QEvent.Type.MouseMove,
            QPointF(handle.mapFromGlobal(point)), QPointF(point),
            Qt.MouseButton.LeftButton if release else Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton if release else Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier))

    capture('default')
    move(press(), 132, release=True)
    capture('maximum')
    origin = press()
    move(origin, -40)
    capture('shrinking')
    assert not window.navigation_sidebar.isHidden() and window.navigation_sidebar.width() == 360
    move(origin, -132)
    capture('back-to-default')
    assert not window.navigation_sidebar.isHidden() and window.navigation_sidebar.width() == 268
    move(origin, -265)
    capture('dragging')
    assert not window.navigation_sidebar.isHidden() and window.navigation_sidebar.width() == 268
    move(origin, -266)
    capture('exact-half-open')
    assert not window.navigation_sidebar.isHidden()
    move(origin, -267)
    capture('held-closed')
    assert window.navigation_sidebar.isHidden()
    move(origin, -267, release=True)
    capture('collapsed')
    move(press(), 133, release=True)
    capture('below-half-closed')
    move(press(), 134, release=True)
    capture('exact-half-closed')
    origin = press()
    move(origin, 133)
    capture('held-still-closed')
    assert window.navigation_sidebar.isHidden()
    move(origin, 135)
    capture('held-reopened')
    assert not window.navigation_sidebar.isHidden() and window.navigation_sidebar.width() == 268
    move(origin, 135, release=True)
    capture('reopened')
    window.close()
    QThreadPool.globalInstance().waitForDone(3000)

print(output)
