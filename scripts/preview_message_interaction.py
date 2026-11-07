"""Exercise completed message disclosures and hover states in an isolated app."""
from pathlib import Path
from types import SimpleNamespace
import json
import sys
import tempfile
import time

from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).parent))
from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.tool import Result

mode = 'dark' if 'dark' in sys.argv else 'light'
narrow = 'narrow' in sys.argv
sandbox = tempfile.TemporaryDirectory(prefix='codepulse-message-interaction-')
root = Path(sandbox.name)
project = root / 'CodePulse'
project.mkdir()
isolate_desktop_settings(theme=mode, copy_current=False, directory=root / 'profile')
app = QApplication([])
app.setStyle('Fusion')
desktop_glass.load = lambda _: SimpleNamespace(providers=[SimpleNamespace(name='本地模型', model='test-model')])
window = desktop_glass.SilverDesktopApp(project)
window.resize(940, 780) if narrow else window.resize(1370, 930)
window.navigation_sidebar.hide()
window.show()
window._set_chat_mode(True)
window._set_chat_title('消息交互预览')
user = window._start_message('user', '请检查项目入口，并说明检查结果。', '你 · 19:11')
reply = window._start_message('assistant')
activity = reply.add_activity(time.monotonic())
activity.add_reasoning('先核对项目入口，再检查调用关系。\n\n需要确认配置读取与启动流程一致，检查结果保留在执行记录中。')
reply.append('我会先读取入口文件，检查配置加载与启动顺序。')
reply.stream.tool(ToolEvent('read', 'read', {'path': 'app.py'}, ToolPhase.END,
                           Result('配置加载后启动主窗口。', False)), immediate=True)
reply.append('接下来运行项目检查，确认启动流程没有回归。')
reply.stream.tool(ToolEvent('run', 'run', {'command': 'python -m pytest'}, ToolPhase.END,
                           Result('所有检查通过。', False)), immediate=True)
reply.append('检查已完成。入口与配置加载顺序正常，**项目检查通过**。\n\n可以点击上方“已完成”旁的小箭头查看思考和执行过程。')
activity.finish(elapsed_seconds=286)
reply.set_generating(False)

out = Path('.codepulse/ui-preview/message-interaction').resolve()
out.mkdir(parents=True, exist_ok=True)
name = f'{mode}-' + ('narrow' if narrow else 'desktop') + f'-{window.devicePixelRatioF():g}x'
metrics = {}


def settle():
    QTest.qWait(80)
    for _ in range(3):
        app.processEvents()


def capture(state):
    settle()
    window.grab().save(str(out / f'{name}-{state}.png'))
    metrics[state] = {
        'user_time': user.time_label.isVisible(), 'user_copy': user.copy_button.revealed,
        'assistant_time': reply.time_label.isVisible(), 'assistant_copy': reply.copy_button.revealed,
        'process': activity.process_content.isVisible(), 'answer': reply.body.isVisible(),
        'summary': activity.summary_toggle.text(),
        'message_height': reply.height(), 'user_height': user.height(),
    }


def run():
    window._layout_stage()
    window.input.setFocus()
    QTest.mouseMove(window, QPoint(8, 8))
    capture('idle')
    QTest.mouseMove(user.body.viewport(), user.body.viewport().rect().center())
    capture('user-hover')
    QTest.mouseClick(user.copy_button, Qt.MouseButton.LeftButton)
    QTest.mouseMove(window, QPoint(8, 8))
    capture('user-leave-after-copy')
    QTest.mouseMove(reply.body.viewport(), reply.body.viewport().rect().center())
    capture('assistant-hover')
    QTest.mouseClick(activity.summary_toggle, Qt.MouseButton.LeftButton)
    window.transcript.verticalScrollBar().setValue(0)
    QTest.mouseMove(window, QPoint(8, 8))
    capture('expanded')
    record = activity.records['run']
    record.toggle.click()
    capture('tool-expanded')
    activity.summary_toggle.click()
    capture('collapsed-again')
    (out / f'{name}.json').write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding='utf-8')
    print(out / name, flush=True)
    print(json.dumps(metrics, ensure_ascii=False), flush=True)
    window.close()
    app.quit()


QTimer.singleShot(600, run)
app.exec()
