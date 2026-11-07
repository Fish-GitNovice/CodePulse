"""Capture native needs-input and resumed states, without invoking a model."""
from pathlib import Path
import os
import sys
import time
from types import SimpleNamespace

# Render real Qt widgets without attaching a hidden translucent window to DWM.
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtCore import QEvent, QThreadPool
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root/'scripts'))
from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass
from codepulse.agent import Event
from codepulse.desktop.desktop_events import Finished, ModelEvent
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts, text_font

sandbox = isolate_desktop_settings(theme='dark', copy_current=True)
project = sandbox/'clarification-preview'
project.mkdir()
desktop_glass.load = lambda _path: SimpleNamespace(providers=[
    SimpleNamespace(name='preview', model='offline-preview', protocol='openai', context_window=200_000)])
desktop_glass.SilverDesktopApp._restore_project_view = lambda self: None
app = QApplication([])
app.setStyle('Fusion')
load_bundled_fonts()
app.setFont(text_font(14))
window = desktop_glass.SilverDesktopApp(project)
window.user_config_path = sandbox/'unused-config.yaml'
window.resize(1280, 820)
window.show()
app.processEvents()
QTest.qWait(40)


class IdleThread:
    def __init__(self, **kwargs): pass
    def start(self): pass


desktop_glass.threading.Thread = IdleThread
output = root/'.codepulse/ui-preview/agent-clarification'
output.mkdir(parents=True, exist_ok=True)


def reply(prompt, text, outcome, name):
    window.input.setPlainText(prompt)
    window.send()
    row = window.transcript.current
    window.conversation.add_assistant(text, turn_status=outcome)
    window.messages.put(ModelEvent(Event(text=text, done=True, outcome=outcome,
                                        stop_reason='needs_input' if outcome == 'needs_input' else 'end_turn')))
    window.messages.put(Finished())
    window._drain()
    deadline = time.monotonic()+3
    while (row.stream.pending() or row.stream.timer.isActive()) and time.monotonic() < deadline:
        QTest.qWait(5)
    for _ in range(5):
        app.processEvents()
        window._layout_stage()
    window.reference_chrome.sync()
    QTest.qWait(100)
    window.grab().save(str(output/f'{name}.png'))
    assert outcome != 'needs_input' or window._turn_outcome == 'needs_input'
    print(name, 'busy:', window.busy, 'input enabled:', window.input.isEnabled(), flush=True)


reply('明天天气怎么样？', '请提供要查询的城市。', 'needs_input', 'waiting')
reply('广西玉林。', '已按“广西玉林”继续查询。这里是界面回放示例，未调用真实天气服务。', 'answered', 'resumed')
window.close()
window.deleteLater()
QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
app.processEvents()
QThreadPool.globalInstance().waitForDone(3000)
print(output, flush=True)
