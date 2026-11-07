"""Capture our client over a controlled silver backdrop; no model request."""
import sys
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QFontInfo
from PySide6.QtWidgets import QApplication, QWidget
from codepulse.desktop import desktop_glass
from codepulse.desktop.theme.desktop_typography import text_font
from _desktop_qa import isolate_desktop_settings

isolate_desktop_settings()


class Backdrop(QWidget):
    def paintEvent(self, event):
        with QPainter(self) as painter:
            fill = QLinearGradient(0, 0, self.width(), self.height())
            fill.setColorAt(0, QColor('#f5f6f8'))
            fill.setColorAt(.5, QColor('#e7edf2'))
            fill.setColorAt(1, QColor('#e8e5ec'))
            painter.fillRect(self.rect(), fill)


app = QApplication([])
app.setStyle('Fusion')
app.setFont(text_font(14))
rear = Backdrop()
rear.setWindowFlags(Qt.WindowType.FramelessWindowHint)
rear.setGeometry(app.primaryScreen().geometry())
rear.show()
desktop_glass.load = lambda path: SimpleNamespace(providers=[SimpleNamespace(name='本地预览', model='本地字体预览')])
window = desktop_glass.SilverDesktopApp(Path.cwd())
window.resize(1280, 820)
window.move(25, 10)
window.show()
window.raise_()
window.activateWindow()
window._set_chat_mode(True)
window.chat_title.setText('字体与清晰度预览')
window._start_message('user', '现在客户端功能实现的怎么样', '你  ·  12:03')
window._start_message('assistant')
window._append('目前已经是核心功能可用的客户端，但还没有完整接齐终端版的功能。\n\n已经实现：\n\n• 真实模型对话、流式回复、停止生成、超时和错误提示。\n• 新建会话、自动保存、恢复历史对话。\n• 项目目录切换、文件树和文件预览。\n• Agent 读写文件、搜索文件、执行终端命令。\n• 三种权限模式，已实际接入工具执行。\n• 玻璃主题、消息左右排列、模型选择菜单。\n\n真实聊天已测试成功，权限和相关功能检查也已通过。')


def capture():
    path = Path('.codepulse/ui-preview')
    path.mkdir(parents=True, exist_ok=True)
    rect = window.frameGeometry()
    window.screen().grabWindow(0, rect.x(), rect.y(), rect.width(), rect.height()).save(str(path/'typography-clear.png'))
    body = window.transcript.current.body
    rect = body.mapToGlobal(body.rect().topLeft())
    window.screen().grabWindow(0, rect.x(), rect.y(), body.width(), body.height()).save(str(path/'typography-text.png'))
    info = QFontInfo(body.textCursor().charFormat().font())
    print('resolved', info.family(), info.styleName(), info.pixelSize(), info.weight(), 'DPI scale', window.devicePixelRatio(), flush=True)
    print('input pixels', window.input.font().pixelSize(), 'body pixels', body.font().pixelSize(), flush=True)
    window.close()
    rear.close()
    app.quit()


QTimer.singleShot(1000, capture)
app.exec()
