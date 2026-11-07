"""Render real activity widgets from offline events in both themes."""
import json
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.preferences import Preferences
from codepulse.tool import Result


app = QApplication([])
app.setStyle('Fusion')
output = Path('.codepulse/ui-preview/activity-timeline').resolve()
output.mkdir(parents=True, exist_ok=True)


def settle():
    for _ in range(8):
        app.processEvents()


def capture(widget, row, name):
    frame = widget.grab()
    height = min(frame.height(), round((row.height()+48)*frame.devicePixelRatio()))
    width = min(frame.width(), round((row.width()+64)*frame.devicePixelRatio()))
    frame.copy(0, 0, width, height).save(str(output / name))


for mode in ('light', 'dark'):
    theme.set_theme(mode)
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.setStyleSheet(f'background:{theme.token("canvas")};')
    layout = QVBoxLayout(host)
    layout.setContentsMargins(32, 24, 32, 24)
    row = ChatMessage('assistant', '')
    row.apply_appearance(Preferences(theme=mode))
    layout.addWidget(row)
    layout.addStretch()
    host.resize(1100, 590)
    host.show()
    row.set_width(1036)
    row.stream.thinking('先定位过程区的渲染逻辑，再检查工具摘要与折叠状态。')
    row.stream.tool(ToolEvent('search', 'search', {'pattern': 'ActivityPanel|ToolRecord'}, ToolPhase.END, Result('src/codepulse/desktop/chat/desktop_chat.py', False)), immediate=True)
    row.stream.tool(ToolEvent('read', 'read', {'path': 'src/codepulse/desktop/chat/desktop_chat.py'}, ToolPhase.END, Result('class ActivityPanel(QWidget): ...', False)), immediate=True)
    row.stream.thinking('思考与工具操作按发生顺序排列，参数和原始结果放进单项详情。')
    row.stream.tool(ToolEvent('edit', 'edit', {'path': 'src/codepulse/desktop/chat/desktop_chat.py'}, ToolPhase.END, Result('文件已更新', False)), immediate=True)
    row.stream.tool(ToolEvent('test', 'run', {'command': 'python -m pytest tests/test_activity_timeline.py -q'}, ToolPhase.END, Result('checks passed', False)), immediate=True)
    row.append('执行过程现在可以按顺序展开查看。')
    row.activity.finish(elapsed_seconds=220)
    settle()
    capture(host, row, f'{mode}-collapsed.png')
    row.activity.summary_toggle.click()
    settle()
    capture(host, row, f'{mode}-reply.png')
    row.activity.activities_toggle.click()
    settle()
    capture(host, row, f'{mode}-expanded.png')
    row.set_width(396)
    host.resize(460, 590)
    settle()
    capture(host, row, f'{mode}-narrow.png')
    host.close()

    weather = QWidget()
    weather.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    weather.setStyleSheet(f'background:{theme.token("canvas")};')
    weather_layout = QVBoxLayout(weather)
    weather_layout.setContentsMargins(32, 24, 32, 24)
    row = ChatMessage('assistant', '')
    row.apply_appearance(Preferences(theme=mode))
    weather_layout.addWidget(row)
    weather_layout.addStretch()
    weather.resize(1100, 400)
    weather.show()
    row.set_width(1036)
    row.stream.tool(ToolEvent('weather', 'get_weather', {'city': '玉林', 'province': '广西'}, ToolPhase.END,
                            Result(json.dumps({'status': 'ok', '地点': '广西玉林', '未来7天': [
                                {'日期': '2026-10-20', '天气': '阴', '最低气温°C': 22.7, '最高气温°C': 31.3, '降水概率%': 6}
                            ]}, ensure_ascii=False), False)), immediate=True)
    row.append('玉林今天阴，气温约 23–31°C。')
    row.activity.finish(elapsed_seconds=29)
    settle()
    capture(weather, row, f'{mode}-weather-collapsed.png')
    row.activity.summary_toggle.click()
    settle()
    capture(weather, row, f'{mode}-weather-reply.png')
    row.activity.activities_toggle.click()
    settle()
    capture(weather, row, f'{mode}-weather-expanded.png')
    weather.close()

print(output)
