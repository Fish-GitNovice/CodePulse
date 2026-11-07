"""Visual QA with a local provider and real read/command tool executions."""
import asyncio
import time
from pathlib import Path
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QLinearGradient, QPainter
from PySide6.QtWidgets import QApplication, QWidget
from codepulse.desktop.shell import desktop_loop
from codepulse.desktop.desktop_glass import SilverDesktopApp
from codepulse.llm import TextDelta, ToolCallStart, ToolCallComplete, StreamEnd
from _desktop_qa import isolate_desktop_settings

isolate_desktop_settings()

root = Path.cwd()/'.codepulse/ui-preview/activity-check/CodePulse'
(root/'.codepulse').mkdir(parents=True, exist_ok=True)
(root/'.codepulse/config.yaml').write_text('providers:\n  - name: ui-check\n    protocol: openai\n    api_key: test\n    model: 本地界面验证\n', encoding='utf-8')
(root/'README.md').write_text('CodePulse 本地工具验证\n读取文件与运行命令使用真实工具执行。\n验证处理过程、输出展示和会话保存。\n', encoding='utf-8')

class LocalProvider:
    name = 'ui-check'
    model = '本地界面验证'
    context_window = 32768
    def __init__(self): self.round = 0
    async def stream(self, request):
        self.round += 1
        if self.round == 1:
            await asyncio.sleep(1)
            yield TextDelta('我会先读取项目说明，再运行一条检查命令，确认工具能够正常执行。')
            for identifier, name, args in [('read', 'read', {'path':'README.md'}), ('shell', 'run', {'command':'echo UI_TOOL_CHECK_OK'})]:
                yield ToolCallStart(identifier, name)
                yield ToolCallComplete(identifier, name, args)
            yield StreamEnd('tool_calls')
        else:
            await asyncio.sleep(2)
            yield TextDelta('文件已读取，命令执行成功，退出码为 0。')
            yield StreamEnd('end_turn')

class Backdrop(QWidget):
    def paintEvent(self, event):
        with QPainter(self) as painter:
            fill=QLinearGradient(0,0,self.width(),self.height())
            fill.setColorAt(0,QColor('#c6d6e0'))
            fill.setColorAt(.6,QColor('#e3d5df'))
            fill.setColorAt(1,QColor('#c7d3de'))
            painter.fillRect(self.rect(),fill)

desktop_loop.new_provider = lambda _cfg: LocalProvider()
app=QApplication([]); app.setStyle('Fusion')
rear=Backdrop(); rear.setWindowFlags(Qt.WindowType.FramelessWindowHint)
rear.setGeometry(app.primaryScreen().geometry()); rear.show()
window=SilverDesktopApp(root); window.resize(1280,820); window.move(25,10)
window.show(); window.raise_(); window.activateWindow()
window.permission_menu.setCurrentIndex(2)
recorded=False
def capture(name):
    rect=window.frameGeometry()
    window.screen().grabWindow(0,rect.x(),rect.y(),rect.width(),rect.height()).save('.codepulse/ui-preview/'+name)
    print(name,flush=True)
def send():
    window.input.setPlainText('检查项目文件，并运行一条本地验证命令。')
    window.send()
    QTimer.singleShot(400,lambda:capture('thinking-waiting.png'))
    timer.start(100)
def check():
    global recorded
    activity=window.transcript.activity()
    if not recorded and activity and 'shell' in activity.records and activity.records['shell'].state=='end':
        recorded=True
        capture('thinking-tools.png')
    if not window.busy:
        timer.stop()
        capture('thinking-completed.png')
        print('LOCAL_TOOL_RESULT',window._last_error or 'passed',flush=True)
        window.close(); rear.close(); app.quit()
timer=QTimer(); timer.timeout.connect(check)
QTimer.singleShot(400,send)
app.exec()
