"""Render native conversation components without invoking a model or tools."""
from pathlib import Path
import time

from PySide6.QtCore import Qt, QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts
from codepulse.preferences import Preferences


def preview(app, output, chosen):
    theme.set_theme(chosen)
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.setStyleSheet('background:#191e29;' if chosen == theme.DARK else 'background:#f6f8fc;')
    layout = QVBoxLayout(host)
    layout.setContentsMargins(28, 4, 28, 18)
    transcript = ChatTranscript()
    layout.addWidget(transcript)
    transcript.apply_appearance(Preferences(theme=chosen))
    transcript.start_message('user', '请检查流式对话界面，并汇报验收结果。', created_at=1)
    transcript.set_busy(True)
    row = transcript.start_message('assistant', created_at=1)
    transcript.start_activity(time.monotonic())
    row.stream.feed([
        {'t': 'thought.delta', 'text': '先核对协议字段，再检查增量合并、工具状态和滚动行为。', 'itemId': 'thought'},
        {'t': 'tool.start', 'id': 'read', 'title': 'read · ServerNotification.json', 'kind': 'read', 'status': 'in_progress'},
        {'t': 'tool.update', 'id': 'read', 'output': '84 notification variants; schema verified.', 'status': 'completed'},
        {'t': 'tool.start', 'id': 'test', 'title': 'pytest · stream acceptance', 'kind': 'execute', 'status': 'in_progress'},
        {'t': 'tool.update', 'id': 'test', 'output': 'Batching, first character, scroll, geometry and errors verified.', 'status': 'completed'},
        {'t': 'text.delta', 'itemId': 'answer', 'text': '已完成对话界面的流式展示改造。\n\n正文会根据积压量逐步追赶；工具调用保留独立卡片，思考结束后折叠并显示字数。\n\n```python\nshown += max(1, math.ceil(backlog / 8))\n```\n\n向上阅读时，新内容不会抢走滚动位置。'},
        {'t': 'plan.set', 'steps': [{'title': '按 schema 核对事件字段', 'status': 'completed'}, {'title': '验证展示与流式边界', 'status': 'completed'}]},
    ])
    row.stream.flush()
    row.activity.finish()
    transcript.set_busy(False)
    host.resize(1000, 850)
    host.show()
    QTest.qWait(320)
    app.processEvents()
    output.parent.mkdir(parents=True, exist_ok=True)
    host.grab().save(str(output))
    host.close()
    host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


if __name__ == '__main__':
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    load_bundled_fonts()
    root = Path(__file__).resolve().parents[1]/'docs'/'images'
    for chosen in (theme.LIGHT, theme.DARK):
        output = root/f'codex-stream-{chosen}.png'
        preview(app, output, chosen)
        print(output)
