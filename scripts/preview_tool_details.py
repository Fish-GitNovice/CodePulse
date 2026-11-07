"""Offline previews of readable tool failures, without model/network calls."""
from pathlib import Path
import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ToolRecord
from codepulse.tool import Result


app = QApplication([])
app.setStyle('Fusion')
output = Path('.codepulse/ui-preview/tool-details').resolve()
output.mkdir(parents=True, exist_ok=True)
error = "[hook <dispatch>] 拦截类 Hook 未能完成判定，已按拒绝处理: AttributeError: 'tuple' object has no attribute 'dispatch'"
for mode in ('light', 'dark'):
    theme.set_theme(mode)
    host = QWidget()
    host.setObjectName('detailPreview')
    host.setStyleSheet(f'QWidget#detailPreview {{ background:{theme.token("canvas")}; }}')
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    layout = QVBoxLayout(host)
    layout.setContentsMargins(24, 20, 24, 20)
    weather = ToolRecord(ToolEvent('weather', 'get_weather', {'city': '玉林'}, ToolPhase.END, Result(error, True)))
    search = ToolRecord(ToolEvent('search', 'web_search', {'query': '玉林明天天气 2026年10月21日 广西'},
                                  ToolPhase.END, Result(error, True)))
    layout.addWidget(weather)
    layout.addWidget(search)
    layout.addStretch()
    host.resize(850, 270)
    host.show()
    search.toggle.click()
    for _ in range(8):
        app.processEvents()
    host.grab().save(str(output / f'{mode}-failure.png'))
    host.close()

    host = QWidget()
    host.setObjectName('detailPreview')
    host.setStyleSheet(f'QWidget#detailPreview {{ background:{theme.token("canvas")}; }}')
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    layout = QVBoxLayout(host)
    layout.setContentsMargins(20, 16, 20, 16)
    source = Path('src/codepulse/desktop/chat/desktop_chat.py').read_text(encoding='utf-8').splitlines()
    start = max(0, next(index for index, line in enumerate(source) if 'def restore_batch(' in line) - 5)
    captured = '\n'.join(f'{index + 1:6d}\t{source[index]}' for index in range(start, min(start + 40, len(source))))
    record = ToolRecord(ToolEvent('file', 'read', {'path': r'src\codepulse\desktop/chat/desktop_chat.py'}, ToolPhase.END, Result(captured)))
    layout.addWidget(record)
    layout.addStretch()
    host.resize(920, 350)
    host.show()
    record.toggle.click()
    for _ in range(8):
        app.processEvents()
    host.grab().save(str(output / f'{mode}-file.png'))
    record._card.expand_button.click()
    for _ in range(4):
        app.processEvents()
    host.resize(920, 580)
    host.grab().save(str(output / f'{mode}-file-expanded.png'))
    host.close()

    host = QWidget()
    host.setObjectName('detailPreview')
    host.setStyleSheet(f'QWidget#detailPreview {{ background:{theme.token("canvas")}; }}')
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    layout = QVBoxLayout(host)
    layout.setContentsMargins(4, 4, 4, 4)
    command = 'rg --files -g AGENTS.md; rg -n "createMimeDataFromSelection|insertFromMimeData|def copy|clipboard|selectedText|mimeData" src/codepulse/desktop/chat/desktop_chat.py'
    matches = '\n'.join(f'src/codepulse/desktop/chat/desktop_chat.py:{index + 1}:  {line.strip()}'
                        for index, line in enumerate(Path('src/codepulse/desktop/chat/desktop_chat.py').read_text(encoding='utf-8').splitlines())
                        if any(word in line for word in ('clipboard', 'selectedText', 'mimeData')))
    shell = ToolRecord(ToolEvent('shell', 'run', {'command': command, 'expected_exit_codes': [0, 1]},
                                ToolPhase.END, Result(json.dumps({'stdout': matches, 'stderr': '', 'exit_code': 0,
                                                              'shell': 'powershell', 'output_complete': True}))))
    layout.addWidget(shell)
    layout.addStretch()
    host.resize(740, 1)
    host.show()
    shell.toggle.click()
    for _ in range(8):
        app.processEvents()
    host.grab().save(str(output / f'{mode}-shell.png'))
    shell_text = shell._card.findChild(QPlainTextEdit, 'shellToolOutput')
    shell_text.verticalScrollBar().setValue(shell_text.verticalScrollBar().maximum())
    for _ in range(4):
        app.processEvents()
    host.grab().save(str(output / f'{mode}-shell-bottom.png'))
    shell.update_event(ToolEvent('shell', 'run', {'command': 'node --version 2>nul || echo NO_NODE'},
                                ToolPhase.END, Result(json.dumps({'stdout': 'v24.15.0\r\n',
                                                             'stderr': '', 'exit_code': 0}))))
    host.resize(740, 1)
    for _ in range(8):
        app.processEvents()
    host.grab().save(str(output / f'{mode}-shell-short.png'))
    host.close()

    host = QWidget()
    host.setObjectName('detailPreview')
    host.setStyleSheet(f'QWidget#detailPreview {{ background:{theme.token("canvas")}; }}')
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    layout = QVBoxLayout(host)
    layout.setContentsMargins(16, 12, 16, 12)
    old = 'cursor.setPosition(following.position(), QTextCursor.MoveMode.KeepAnchor)\nfragment = cursor.selection()\nmime.setText(fragment.toPlainText())\nmime.setHtml(fragment.toHtml())'
    new = 'cursor.setPosition(following.position(), QTextCursor.MoveMode.KeepAnchor)\nfirst = self.document().findBlock(cursor.selectionStart())\nif cursor.hasSelection() and first.textList() is not None:\n    text = cursor.selectedText().replace("\\u2029", "\\n")\n    mime.setText(text)\nelse:\n    mime.setText(cursor.selectedText())'
    edit = ToolRecord(ToolEvent('edit', 'edit', {'path': 'src/codepulse/desktop/chat/desktop_chat.py', 'old_string': old,
                                              'new_string': new}, ToolPhase.END, Result('已编辑文件')))
    layout.addWidget(edit)
    layout.addStretch()
    host.resize(1140, 340)
    host.show()
    edit.toggle.click()
    for _ in range(8):
        app.processEvents()
    host.grab().save(str(output / f'{mode}-edit.png'))
    host.close()
print(output)
