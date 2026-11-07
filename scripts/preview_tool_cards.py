"""Render the tool-result cards (weather / search) and an expanded thought."""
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
output = Path('.codepulse/ui-preview/tool-cards').resolve()
output.mkdir(parents=True, exist_ok=True)


def settle():
    for _ in range(8):
        app.processEvents()


def capture(host, name):
    settle()
    frame = host.grab()
    frame.save(str(output / name))


WEATHER = json.dumps({
    'status': 'ok', '地点': '广西玉林',
    '未来7天': [
        {'日期': f'2026-10-{day}', '天气': '阴' if day < 26 else '多云',
         '最低气温°C': 22.2 + day % 3, '最高气温°C': 30.6 + day % 2, '降水概率%': 2 + day % 8}
        for day in range(22, 27)
    ],
    'sources': [{'url': 'https://api.open-meteo.com/v1/forecast?latitude=22.65541'}],
}, ensure_ascii=False)

SEARCH = json.dumps({
    'provider': 'bing', 'retrieved_at': '2026-10-20T11:20:00',
    'results': [
        {'title': '玉林10月天气_玉林10月21日天气 - 玉林天气', 'url': 'https://tianqi.moji.com/yulin/forecast'},
        {'title': '冷空气“发货”!本周玉林降雨降温!', 'url': 'https://www.gxylnews.com/a/123.html'},
        {'title': '明日(10/21),中雨,14~21°C,北风3~4级,空气质量优 - 玉林天气', 'url': 'https://www.weather.com.cn/yulin'},
        {'title': '玉林市福绵区天气预报_福绵天气_福绵2026年10月21日天气', 'url': 'https://www.dfweather.com/fumian'},
    ],
    'attempts': [{'provider': 'bing', 'query': '玉林 天气', 'status': 'matched'}],
}, ensure_ascii=False)


def build(mode, name, events, *, open_record=None, open_thought=False):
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
    host.resize(1000, 520)
    host.show()
    row.set_width(936)
    for event in events:
        row.stream.tool(event, immediate=True)
    row.stream.thinking('先确认玉林是广西还是陕西，再查未来几天的天气。用户问的是明天，重点是降水概率。')
    row.append('玉林明天多云，22–31°C。')
    row.activity.finish(elapsed_seconds=18)
    settle()
    row.activity.summary_toggle.click()
    settle()
    row.activity.activities_toggle.click()
    settle()
    if open_thought:
        thought = next(iter(row.activity._thought_rows.values()))
        thought.toggle.click()
        settle()
    if open_record is not None:
        row.activity.records[open_record].toggle.click()
        settle()
    capture(host, f'{mode}-{name}.png')
    host.close()


for mode in ('light', 'dark'):
    build(mode, 'weather', [ToolEvent('w', 'get_weather', {'city': '玉林', 'province': '广西'}, ToolPhase.END,
                                      Result(WEATHER, False))], open_record='w')
    build(mode, 'search', [ToolEvent('s', 'web_search', {'query': '玉林 天气预报 明天'}, ToolPhase.END,
                                     Result(SEARCH, False))], open_record='s', open_thought=True)
    build(mode, 'thought', [ToolEvent('w', 'get_weather', {'city': '玉林'}, ToolPhase.END,
                                      Result(WEATHER, False))], open_thought=True)
    build(mode, 'shell', [ToolEvent('b', 'run', {'command': 'python -m pytest tests/test_activity_timeline.py -q'},
                                    ToolPhase.END, Result(json.dumps({'stdout': '51 passed in 26.96s', 'stderr': '', 'exit_code': 0}), False))],
          open_record='b')

print(output)
