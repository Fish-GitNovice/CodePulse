"""Capture the real live processing timer with offline assistant messages."""
import time
from pathlib import Path

from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.preferences import Preferences


app = QApplication([])
app.setStyle('Fusion')
output = Path('.codepulse/ui-preview/live-processing').resolve()
output.mkdir(parents=True, exist_ok=True)
for mode in ('light', 'dark'):
    theme.set_theme(mode)
    host = QWidget()
    host.setObjectName('timerPreview')
    host.setStyleSheet(f'QWidget#timerPreview {{ background:{theme.token("canvas")}; }}')
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    layout = QVBoxLayout(host)
    layout.setContentsMargins(24, 16, 24, 16)
    row = ChatMessage('assistant', '')
    row.apply_appearance(Preferences(theme=mode))
    row.set_generating(True)
    layout.addWidget(row)
    layout.addStretch()
    host.resize(850, 240)
    host.show()
    row.set_width(802)
    activity = row.add_activity(time.monotonic() - 77)
    activity.begin_waiting(1)

    def capture(name):
        activity.tick()
        for _ in range(8):
            app.processEvents()
        host.grab(QRect(0, 0, host.width(), min(host.height(), row.height() + 32))).save(str(output / f'{mode}-{name}.png'))

    capture('waiting')
    row.append('我会先检查相关文件，再整理实现方案。')
    row.stream.flush()
    capture('streaming')
    host.close()
print(output)
