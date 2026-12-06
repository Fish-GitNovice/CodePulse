"""Render reversible animation-theme components with isolated local fixtures."""
from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from PySide6.QtCore import QRect, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from _desktop_qa import isolate_desktop_settings  # noqa: E402
from codepulse.desktop import desktop_glass  # noqa: E402
from codepulse.config import ProviderConfig  # noqa: E402
from codepulse.desktop.theme.desktop_popup import HoverCard  # noqa: E402
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts  # noqa: E402


def main():
    sandbox = isolate_desktop_settings(theme='dark', copy_current=False)
    desktop_glass.load = lambda *_a, **_k: SimpleNamespace(providers=[
        ProviderConfig(name='Preview', protocol='openai', api_key='', model='preview')])
    desktop_glass.SilverDesktopApp._restore_project_view = lambda _self: None
    _app = QApplication.instance() or QApplication([])
    load_bundled_fonts()
    window = desktop_glass.SilverDesktopApp(sandbox / 'preview-project')
    components = '--components' in sys.argv
    window.resize(1680 if components else 1280, 900 if components else 840)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    window._set_chat_mode(True)
    user = window.transcript.start_message('user', '问题 2：这些组件也要跟随动画主题')
    table = ('| 组件 | 动画主题 | 关闭后 |\n| --- | --- | --- |\n'
             '| 用户消息 | 蓝色玻璃气泡 | 原主题气泡 |\n'
             '| 表格与代码 | 半透明蓝色底 | 原黑白配色 |\n'
             '| 菜单与悬停卡 | 蓝色卡片 | 原主题卡片 |\n\n')
    if '--description' in sys.argv:
        table = ('| 阶段 | 文件状态 |\n| --- | --- |\n'
                 '| 你发消息前 | 目录里已有一份文件，先确认已有内容和来源 |\n'
                 '| 我接手后 | 读取并检查原文件，保留需要的功能与数据 |\n'
                 '| 我写入时 | 在原文件基础上修改，避免丢失已有内容 |\n'
                 '| 现在 | 透明底色保留，四周补上完整的圆角细边框 |\n\n')
    answer = window.transcript.start_message('assistant',
        '消息、表格、代码块和菜单使用同一套动画主题配色。\n\n'
        + table +
        '```python\n# 主题切换保留消息内容\nprint("CodePulse")\n```')
    user.stream.flush()
    answer.stream.flush()
    if components:
        fixture = sandbox / 'preview-project' / 'plane-war.html'
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_text('<!doctype html><title>Preview</title>', encoding='utf-8')
        answer.set_artifacts([(fixture, '')])
        window.file_workspace.set_open(True)
    QTest.qWait(300)
    card = HoverCard(window)
    card.show_for('对话 5', '2天前', 'CodePulse', QRect(15, 470, 220, 32), '回答 5')
    if '--empty' in sys.argv:
        window._set_chat_mode(False)
        window.file_workspace.set_open(False)
        card.hide()
    out = ROOT / 'output' / ('animation-empty' if '--empty' in sys.argv else
                            'animation-components' if components else
                            'animation-table-outline' if '--description' in sys.argv else 'animation-theme')
    out.mkdir(parents=True, exist_ok=True)
    for mode, enabled, name in (
        ('dark', False, 'original-dark'), ('dark', True, 'animation-dark'),
        ('light', True, 'animation-light'), ('light', False, 'restored-light'),
        ('dark', False, 'restored-dark'),
    ):
        window._apply_settings(replace(window.preferences, theme=mode, wallpaper_effects_enabled=enabled),
                               changed_fields={'theme', 'wallpaper_effects_enabled'}, announce=False)
        if enabled:
            window._wallpaper_motion._failed()
        QTest.qWait(900)
        window._layout_stage()
        card.raise_()
        window.grab().save(str(out / (name + '.png')))
    window.close()
    print(out, flush=True)


if __name__ == '__main__':
    main()
    sys.stdout.flush()
    os._exit(0)
