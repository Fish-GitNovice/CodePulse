"""Offline preview of public updates, tool rows and a separate final answer."""
import time
from pathlib import Path

from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.preferences import Preferences
from codepulse.tool import Result


app = QApplication([])
app.setStyle('Fusion')
output = Path('.codepulse/ui-preview/public-progress').resolve()
output.mkdir(parents=True, exist_ok=True)
for mode in ('light', 'dark'):
    theme.set_theme(mode)
    host = QWidget()
    host.setObjectName('progressPreview')
    host.setStyleSheet(f'QWidget#progressPreview {{ background:{theme.token("canvas")}; }}')
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    layout = QVBoxLayout(host)
    layout.setContentsMargins(24, 16, 24, 16)
    row = ChatMessage('assistant', '')
    row.apply_appearance(Preferences(theme=mode))
    row.set_generating(True)
    layout.addWidget(row)
    layout.addStretch()
    host.resize(1000, 530)
    host.show()
    row.set_width(952)
    activity = row.add_activity(time.monotonic() - 205)

    def capture(name):
        row.stream.flush()
        activity.tick()
        for _ in range(8):
            app.processEvents()
        host.grab(QRect(0, 0, host.width(), min(host.height(), row.height() + 32))).save(str(output / f'{mode}-{name}.png'))

    row.append('我会先检查回复区的状态切换，再把过程说明与最终答复分开显示。')
    capture('introduction')
    row.stream.tool(ToolEvent('read', 'read', {'path': 'src/codepulse/desktop/chat/desktop_chat.py'},
                              ToolPhase.END, Result('captured source code')), immediate=True)
    row.append('已定位到状态提示的入口。接下来调整生成正文时的显示，并验证回复内容始终可见。')
    row.stream.flush()
    row.stream.tool(ToolEvent('edit', 'edit', {'path': 'src/codepulse/desktop/chat/desktop_chat.py'},
                              ToolPhase.END, Result('updated')), immediate=True)
    row.append('修改已完成，正在核对等待、生成和结束三个阶段的行为。')
    capture('working')
    row.stream.tool(ToolEvent('checks', 'run', {'command': 'python -m pytest tests/test_public_progress_flow.py'},
                              ToolPhase.END, Result('checks passed')), immediate=True)
    row.append('现在会先说明行动、执行中更新进展，最后给出独立答复。生成正文时不再显示转圈提示。')
    activity.finish(elapsed_seconds=205)
    row.set_generating(False)
    capture('completed')
    host.close()
print(output)
