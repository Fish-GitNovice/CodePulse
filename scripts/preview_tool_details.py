"""Offline previews of readable tool failures, without model/network calls."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse import desktop_theme as theme
from codepulse.agent import Phase, ToolEvent
from codepulse.desktop_chat import ToolRecord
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
    weather = ToolRecord(ToolEvent('weather', 'get_weather', {'city': '玉林'}, Phase.END, Result(error, True)))
    search = ToolRecord(ToolEvent('search', 'web_search', {'query': '玉林明天天气 2026年10月21日 广西'},
                                  Phase.END, Result(error, True)))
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
    source = Path('src/codepulse/desktop_chat.py').read_text(encoding='utf-8').splitlines()
    start = max(0, next(index for index, line in enumerate(source) if 'def restore_batch(' in line) - 5)
    captured = '\n'.join(f'{index + 1:6d}\t{source[index]}' for index in range(start, min(start + 40, len(source))))
    record = ToolRecord(ToolEvent('file', 'read_file', {'path': r'src\codepulse\desktop_chat.py'}, Phase.END, Result(captured)))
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
print(output)
