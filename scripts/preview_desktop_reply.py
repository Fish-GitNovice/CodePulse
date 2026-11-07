"""Native reply preview using the actual desktop event queue and isolated settings."""
from pathlib import Path
import sys
import argparse
import time
from types import SimpleNamespace

from PySide6.QtCore import QPoint, QRect, QThreadPool, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

root = Path.cwd()
sys.path.insert(0, str(root/'scripts'))
from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass
from codepulse.agent import Event, ToolPhase, ToolEvent
from codepulse.desktop.desktop_events import Finished, ModelEvent, TaskNotice
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts, text_font
from codepulse.tool import Result

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--theme', choices=['light', 'dark'], default='dark')
parser.add_argument('--width', type=int, default=1280)
args = parser.parse_args()
sandbox = isolate_desktop_settings(theme=args.theme, copy_current=True)
project = sandbox/'CodePulse'
project.mkdir()
desktop_glass.load = lambda _path: SimpleNamespace(providers=[
    SimpleNamespace(name='local', model='gpt-5.6-sol', protocol='openai', context_window=200_000)])
desktop_glass.SilverDesktopApp._restore_project_view = lambda self: None
app = QApplication([])
app.setStyle('Fusion')
load_bundled_fonts()
app.setFont(text_font(14))
window = desktop_glass.SilverDesktopApp(project)
window.user_config_path = sandbox/'unused-config.yaml'
window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
window.resize(args.width, 820)
window.show()
window.navigation_splitter.moveSplitter(round(window.width()*.195), 1)

class IdleThread:
    def __init__(self, **kwargs): pass
    def start(self): pass

desktop_glass.threading.Thread = IdleThread
window.input.setPlainText('帮我看一下这个项目。')
window.send()
window._set_chat_title('回复排版预览')
reply = window.transcript.current
activity = reply.activity
activity.started = window._turn_started = time.monotonic()-65
output = root/'.codepulse/ui-preview/reply-presentation'/args.theme
output.mkdir(parents=True, exist_ok=True)

def feed(event):
    window.messages.put(ModelEvent(event))

def drain():
    window._drain()
    deadline = time.monotonic()+3
    while (reply.stream.pending() or reply.stream.timer.isActive()) and time.monotonic() < deadline:
        QTest.qWait(5)
    for _ in range(3):
        app.processEvents()
        window._layout_stage()

def capture(name):
    QTest.qWait(80)
    frame = window.grab()
    scale = frame.devicePixelRatio()
    point = window.chat_panel.mapTo(window, QPoint())
    region = QRect(round(point.x()*scale), round(point.y()*scale),
                   round(window.chat_panel.width()*scale), round(window.chat_panel.height()*scale))
    frame.copy(region).save(str(output/f'{name}.png'))

feed(Event(thinking='**核对目录结构**，再检查入口和配置。'))
drain()
capture('thinking')
intro = '我先检查目录、说明文档和主要入口。'
feed(Event(text=intro))
feed(Event(tool=ToolEvent('team', 'TeamCreate', {'name': 'review', 'backend': 'in-process'}, ToolPhase.START)))
feed(Event(tool=ToolEvent('team', 'TeamCreate', {}, ToolPhase.END, Result('{"name":"review","members":[{"name":"lead","status":"idle"}]}', False))))
feed(Event(thinking='检查目录与关键配置，再整理需要关注的项目。'))
feed(Event(tool=ToolEvent('read', 'read', {'path': 'README.md'}, ToolPhase.END, Result('项目说明文档。', False))))
window.messages.put(TaskNotice('task-demo', 'team:review:inspector'))
drain()
window._turn_stage = '正在整理检查结果'
activity.begin_waiting(2)
activity.set_phase(window._turn_stage)
activity.tick()
capture('busy')
activity.records['team'].toggle.click()
activity.reasoning_label.setChecked(True)
app.processEvents()
capture('details')
activity.records['team'].toggle.click()
activity.reasoning_label.setChecked(False)
answer = ('\n\n已整理检查结果，下面是回复排版示例。\n\n### 项目结构\n\n'
          '- **服务端**：主要业务与接口入口。\n- **客户端**：页面、交互与请求逻辑。\n\n'
          '### 后续建议\n\n1. 先确认启动方式与配置项。\n2. 再逐项核对数据校验和异常处理。')
feed(Event(text=answer))
window.conversation.add_assistant(intro+answer)
window.messages.put(Finished())
drain()
QTest.qWait(300)
capture('complete')
activity.summary_toggle.click()
app.processEvents()
capture('history')
print('reply rows:', len(window.transcript.messages), 'literal:', reply.literal,
      'process hidden:', activity.process_content.isHidden(), 'waiting timer:', activity.phase_label._timer.isActive(), flush=True)
window.close()
QThreadPool.globalInstance().waitForDone(3000)
print(output, flush=True)
