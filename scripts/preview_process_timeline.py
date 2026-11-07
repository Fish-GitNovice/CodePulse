"""Offline snapshots of prose, tool groups and expanded reasoning."""
import json
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ActivityThought, ChatMessage
from codepulse.preferences import Preferences
from codepulse.tool import Result


app = QApplication([])
app.setStyle('Fusion')
output = Path('.codepulse/ui-preview/process-timeline').resolve()
output.mkdir(parents=True, exist_ok=True)

for mode in ('light', 'dark'):
    theme.set_theme(mode)
    host = QWidget()
    host.setObjectName('processPreview')
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.setStyleSheet(f'QWidget#processPreview {{ background:{theme.token("canvas")}; }}')
    layout = QVBoxLayout(host)
    layout.setContentsMargins(16, 12, 16, 12)
    row = ChatMessage('assistant', '')
    row.apply_appearance(Preferences(theme=mode))
    layout.addWidget(row)
    layout.addStretch()
    host.resize(920, 1)
    host.show()
    row.set_width(888)

    def flush():
        row.stream.flush(animate=False)
        for _ in range(4):
            app.processEvents()

    def tool(key, name, args, failed=False):
        row.stream.tool(ToolEvent(key, name, args, ToolPhase.END,
                                 Result(json.dumps({'stdout': '检查完成', 'exit_code': 1 if failed else 0}), failed)))
        flush()

    row.add_activity(time.monotonic())
    row.stream.text('我先检查页面文件，确认 **样式和脚本** 是否完整，再核对浏览器预览与本地服务。')
    flush()
    tool('search', 'search', {'pattern': '<style>|<script>', 'path': 'plane-war.html'})
    tool('read', 'read', {'path': 'plane-war.html'})
    tool('shell', 'run', {'command': 'netstat -ano | findstr :8765'})
    row.stream.text('文件结构完整，样式和脚本的标签都在。接下来检查 **预览方式**，确认页面是否在正常浏览器中渲染。')
    flush()
    tool('browser', 'browser', {'description': '检查页面渲染结果'})
    row.stream.thinking('**核对结果**：文件内容没有缺失，本地服务也在运行。\n\n需要继续确认 `plane-war.html` 的打开方式，避免预览器过滤脚本。')
    flush()
    thought = next(iter(row.activity._thought_rows.values()))
    host.resize(920, 1)
    flush()
    host.grab().save(str(output / f'{mode}-streaming.png'))
    row.activity.finish(elapsed_seconds=12)
    flush()
    row.activity.summary_toggle.click()
    row.activity.activities_toggle.click()
    thought.toggle.click()
    host.resize(920, 1)
    flush()
    host.grab().save(str(output / f'{mode}-history.png'))
    host.close()

    host = QWidget()
    host.setObjectName('processPreview')
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.setStyleSheet(f'QWidget#processPreview {{ background:{theme.token("canvas")}; }}')
    layout = QVBoxLayout(host)
    layout.setContentsMargins(12, 4, 12, 4)
    thought = ActivityThought(host)
    layout.addWidget(thought)
    text = ('`tests/test_desktop_retry.py:46,57` — these are the failure card tests. '
            'Are those literal strings produced by the code, or test fixtures constructing a fake message? '
            'Let me look. If the test constructs the text itself, no change needed.\n\n'
            '`_retries_exhausted`, the count now comes from STREAM_MAX_RETRIES = 5. '
            'Check the call sites and preserve the existing behavior.\n\n'
            '`tests/test_tui_streaming.py` uses literal retry counts in UI rendering tests. '
            'Read the assertions before deciding which strings need to change.\n\n') * 20
    thought.append(text)
    thought.set_completed()
    thought.toggle.click()
    thought.show()
    host.resize(920, 1)
    host.show()
    for _ in range(8):
        app.processEvents()
    host.grab().save(str(output / f'{mode}-thought-scroll.png'))
    thought.browser.verticalScrollBar().setValue(thought.browser.verticalScrollBar().maximum())
    for _ in range(4):
        app.processEvents()
    host.grab().save(str(output / f'{mode}-thought-scroll-bottom.png'))
    bar = thought.browser.verticalScrollBar()
    bar.setValue(round(bar.maximum() * .75))
    QApplication.sendEvent(bar, QEvent(QEvent.Type.Leave))
    host.grab().save(str(output / f'{mode}-thought-scroll-middle.png'))
    center = bar.handle_rect().center()
    QApplication.sendEvent(bar, QMouseEvent(
        QEvent.Type.MouseMove, center, QPointF(bar.mapToGlobal(center.toPoint())),
        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    host.grab().save(str(output / f'{mode}-thought-scroll-hover.png'))
    host.close()

print(output)
