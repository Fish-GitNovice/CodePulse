import ctypes
from ctypes import wintypes
from PySide6.QtCore import Qt, QTimer, QRectF
from PySide6.QtGui import QPainter, QColor, QFont
from PySide6.QtWidgets import QApplication, QWidget

class Margins(ctypes.Structure):
    _fields_ = [(name, ctypes.c_int) for name in ('left', 'right', 'top', 'bottom')]

class Rear(QWidget):
    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(0,0,self.width()//2,self.height(),QColor('#d184ae'))
        p.fillRect(self.width()//2,0,self.width()//2,self.height(),QColor('#75b5ce'))
        p.setFont(QFont('Segoe UI', 60))
        p.setPen(QColor('#536775'))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, 'BACKGROUND')

class Front(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.resize(800, 500)
    def paintEvent(self, event):
        p=QPainter(self)
        p.fillRect(self.rect(), QColor(244, 246, 248, 125))
        p.setPen(QColor('#252d36'))
        p.setFont(QFont('Segoe UI', 25))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, 'Silver glass: opaque text')

app=QApplication([])
rear=Rear(); rear.setGeometry(250, 160, 1000, 700); rear.show()
front=Front(); front.move(350, 250); front.show()
dwm=ctypes.windll.dwmapi
dwm.DwmSetWindowAttribute.argtypes=[wintypes.HWND,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD]
dwm.DwmExtendFrameIntoClientArea.argtypes=[wintypes.HWND,ctypes.POINTER(Margins)]
for attr, value in ((20,0),(38,3),(33,2)):
    setting=ctypes.c_int(value)
    print(attr, dwm.DwmSetWindowAttribute(int(front.winId()),attr,ctypes.byref(setting),4))
print('extend',dwm.DwmExtendFrameIntoClientArea(int(front.winId()),ctypes.byref(Margins(-1,-1,-1,-1))))
class Accent(ctypes.Structure):
    _fields_=[('state',ctypes.c_int),('flags',ctypes.c_int),('color',ctypes.c_uint),('animation',ctypes.c_int)]
class Composition(ctypes.Structure):
    _fields_=[('attribute',ctypes.c_int),('data',ctypes.c_void_p),('size',ctypes.c_size_t)]
native=ctypes.windll.user32.SetWindowCompositionAttribute
native.argtypes=[wintypes.HWND,ctypes.POINTER(Composition)]
setting=ctypes.c_int(1)
dwm.DwmSetWindowAttribute(int(front.winId()),38,ctypes.byref(setting),4)
accent=Accent(4,0,0x99F4F4F4,0)
composition=Composition(19,ctypes.cast(ctypes.byref(accent),ctypes.c_void_p),ctypes.sizeof(accent))
print('acrylic',native(int(front.winId()),ctypes.byref(composition)))
front.activateWindow(); front.raise_()
def capture():
    rect=front.frameGeometry()
    front.screen().grabWindow(0,rect.x(),rect.y(),rect.width(),rect.height()).save('.codepulse/ui-preview/native-glass-probe.png')
    app.quit()
QTimer.singleShot(800,capture)
app.exec()
