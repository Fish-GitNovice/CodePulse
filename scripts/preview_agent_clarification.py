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
from codepulse.agent.decision import Clarification
from codepulse.desktop.chat.desktop_clarification import show_question
from codepulse.desktop.desktop_events import Finished, ModelEvent
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts, text_font
from codepulse.llm import ToolUseBlock

sandbox = isolate_desktop_settings(theme='dark', copy_current=True)
project = sandbox/'clarification-preview'
project.mkdir()
desktop_glass.load = lambda _path, **_kwargs: SimpleNamespace(providers=[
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

QUESTION = {
    'question': '用哪种方式把这个视频生成出来？',
    'missing_information': '生成方式',
    'reason': '三种方式需要的模型和依赖不同，选错了要重新跑一遍。',
    'options': [
        {'label': '本地 ComfyUI（推荐），用机器上现成的工作流', 'value': 'comfyui'},
        {'label': '调用云端接口，按次计费', 'value': 'cloud'},
    ],
}


def settle(row, outcome):
    window.messages.put(ModelEvent(Event(text=row[0], done=True, outcome=outcome,
                                        stop_reason='needs_input' if outcome == 'needs_input' else 'end_turn')))
    window.messages.put(Finished())
    deadline = time.monotonic()+3
    while window.busy and time.monotonic() < deadline:
        window._drain()
        QTest.qWait(10)
    window._drain()
    while (row[1].stream.pending() or row[1].stream.timer.isActive()) and time.monotonic() < deadline:
        QTest.qWait(5)
    for _ in range(5):
        app.processEvents()
        window._layout_stage()
    window.reference_chrome.sync()
    QTest.qWait(100)


def reply(prompt, text, outcome, name):
    window.input.setPlainText(prompt)
    window.send()
    row = (text, window.transcript.current)
    window.conversation.add_assistant(text, turn_status=outcome)
    settle(row, outcome)
    window.grab().save(str(output/f'{name}.png'))
    assert outcome != 'needs_input' or window._turn_outcome == 'needs_input'
    print(name, 'busy:', window.busy, 'input enabled:', window.input.isEnabled(), flush=True)


def ask(prompt, question, name):
    """A real `ask_user` turn: the card is built from the tool call in history.

    历史形状要和 Agent 写出来的完全一致——工具轮那条 assistant 带 `tool_uses`，
    紧跟一条 `needs_input` 的消息存问题正文；`pending_question` 靠这两条配对。
    """
    window.input.setPlainText(prompt)
    window.send()
    text = Clarification.parse(question).render()
    row = (text, window.transcript.current)
    window.conversation.add_assistant(text, tool_uses=[ToolUseBlock('preview-question', 'ask_user', question)],
                                      turn_status='needs_input')
    window.conversation.add_assistant(text, turn_status='needs_input')
    settle(row, 'needs_input')
    show_question(window)
    QTest.qWait(320)
    card = window._clarification_card
    assert card is not None and card.isVisible()
    window.grab().save(str(output/f'{name}.png'))
    print(name, 'card:', card.geometry().getRect(), 'composer:', window.composer.geometry().getRect(), flush=True)
    return card


ask('帮我用 ComfyUI 生成一个 5 秒的竖屏视频', QUESTION, 'waiting')
# 选一项再补一句话提交：卡片收起来，答案带着选项原文回到同一个任务。
card = window._clarification_card
card.option_buttons[0].click()
window.input.setPlainText('工作流用默认那套就行')
card.submit()
for _ in range(5):
    app.processEvents()
    window._layout_stage()
window.grab().save(str(output/'answered.png'))
print('answered history:', window.conversation.history[-1].content.splitlines(), flush=True)
window.close()
window.deleteLater()
QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
app.processEvents()
QThreadPool.globalInstance().waitForDone(3000)
print(output, flush=True)
