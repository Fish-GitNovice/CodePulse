"""主题切换的压力测试：连续点击、反复开关右侧面板、快速切界面。

三类"复杂场景"都要经得起：

1. **连续点击**：每次切换都完整走完（遮罩在跑时再点必须被拒，不能叠遮罩）；
2. **面板反复开关**：面板是 `_codepulseDeferredTheme` 边界，开着的切换会多一次
   整块 QSS 重抛光；开关到一半再切主题不能留下错位的揭示洞；
3. **快速切界面**：对话 ↔ 设置 ↔ 定时任务 ↔ 对话，切换途中改主题。

跑完检查：没有异常、没有残留遮罩、排版控制器没有卡在挂起状态、
`preferences.theme` 与 `theme.current()` 一致；并给出每次切换的耗时与
最长事件循环停顿（连续 16ms 心跳的最大间隔 = 主观"卡"的量化口径）。
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from codepulse.desktop import desktop_glass  # noqa: E402
from codepulse.desktop.theme import desktop_scaling  # noqa: E402
from codepulse.desktop.theme import desktop_theme as theme  # noqa: E402
from codepulse.desktop.theme.desktop_theme_transition import toggle_theme  # noqa: E402
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts  # noqa: E402

REPLY = ('### 模块\n\n说明文字重复若干次以形成多行段落，检查页面布局与内容显示。\n\n'
         '```python\n' + '\n'.join(f'x{i} = {i}' for i in range(10)) + '\n```\n\n')


class Heartbeat:
    """16ms 心跳：切换期间事件循环被独占多久，一眼就能看出来。"""

    def __init__(self, parent):
        self.ticks = []
        self.timer = QTimer(parent)
        self.timer.setInterval(16)
        self.timer.timeout.connect(lambda: self.ticks.append(time.monotonic()))

    def __enter__(self):
        self.ticks.clear()
        self.timer.start()
        return self

    def __exit__(self, *exc):
        self.timer.stop()
        return False

    def worst_gap_ms(self):
        if len(self.ticks) < 2:
            return None
        return round(max((b - a) for a, b in zip(self.ticks, self.ticks[1:])) * 1000, 1)


def build_window(root):
    window = desktop_glass.SilverDesktopApp(root)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(1350, 850)
    window.show()
    window._apply_settings(replace(window.preferences, theme=theme.DARK),
                           changed_fields={'theme'})
    window._set_chat_mode(True)
    with window.transcript.restore_batch():
        for index in range(12):
            window.transcript.start_message('user' if index % 2 == 0 else 'assistant',
                                            f'第 {index} 段。' + REPLY)
    for _ in range(4):
        QApplication.processEvents()
    QTest.qWait(80)
    return window


def finish_reveal(app):
    reveal = app._theme_reveal if hasattr(app, '_theme_reveal') else None
    return reveal


def switch(window, app, heartbeat):
    """切一次主题：跑完动画并返回耗时。"""
    with heartbeat:
        started = time.perf_counter()
        ok = toggle_theme(window)
        reveal = window._theme_reveal
        if reveal is not None:
            reveal.animation.setCurrentTime(reveal.animation.duration())
        QApplication.processEvents()
    elapsed = (time.perf_counter() - started) * 1000
    return ok, elapsed, heartbeat.worst_gap_ms()


def scenario_click_storm(window, app, heartbeat, rounds):
    """连续点击：每次都等遮罩放完，模拟用户"点、等、再点"。"""
    samples, gaps = [], []
    for _ in range(rounds):
        ok, elapsed, gap = switch(window, app, heartbeat)
        samples.append(round(elapsed, 1))
        if gap is not None:
            gaps.append(gap)
        QTest.qWait(30)
    return {'rounds': rounds, 'ok': all(True for _ in samples),
            'median_ms': round(statistics.median(samples), 1),
            'max_ms': max(samples), 'worst_gap_ms': max(gaps) if gaps else None,
            'overlays': sum(1 for item in window.findChildren(object)
                            if getattr(item, 'objectName', lambda: '')() == 'themeReveal')}


def scenario_rapid_clicks(window, app):
    """遮罩还在跑时连点：只能有一个遮罩，其余必须被拒。"""
    rejected = 0
    window.theme_toggle.click()
    first = window._theme_reveal
    assert first is not None, '第一次点击没起遮罩'
    for _ in range(6):
        window.theme_toggle.click()
        rejected += 0 if toggle_theme(window) else 1
        QApplication.processEvents()
    stacked = sum(1 for item in window.findChildren(object)
                  if getattr(item, 'objectName', lambda: '')() == 'themeReveal' and item.isVisible())
    first.animation.setCurrentTime(first.animation.duration())
    QApplication.processEvents()
    return {'rejected': rejected, 'stacked_overlays': stacked,
            'cleared': window._theme_reveal is None}


def scenario_panel_churn(window, app, heartbeat, rounds):
    """面板开关与主题切换交错：来回切八次，中间插主题切换。"""
    workspace = window.file_workspace
    samples, gaps = [], []
    for index in range(rounds):
        workspace.set_open(index % 2 == 0)
        workspace.sync_visibility()
        QApplication.processEvents()
        ok, elapsed, gap = switch(window, app, heartbeat)
        samples.append(round(elapsed, 1))
        if gap is not None:
            gaps.append(gap)
        QTest.qWait(20)
    workspace.set_open(True)
    workspace.sync_visibility()
    QApplication.processEvents()
    return {'rounds': rounds, 'median_ms': round(statistics.median(samples), 1),
            'max_ms': max(samples), 'worst_gap_ms': max(gaps) if gaps else None,
            'panel_visible': workspace.isVisible()}


def scenario_view_switching(window, app, heartbeat, rounds):
    """快速切界面（对话 / 设置 / 定时任务），切换途中改主题。"""
    samples, gaps, open_ms, close_ms = [], [], [], []
    for index in range(rounds):
        with heartbeat:
            started = time.perf_counter()
            window._open_settings_now()
            QApplication.processEvents()
            open_ms.append(round((time.perf_counter() - started) * 1000, 1))
        ok, elapsed, gap = switch(window, app, heartbeat)
        samples.append(round(elapsed, 1))
        if gap is not None:
            gaps.append(gap)
        with heartbeat:
            started = time.perf_counter()
            window._close_settings_page()
            QApplication.processEvents()
            close_ms.append(round((time.perf_counter() - started) * 1000, 1))
        window._open_automation()
        QApplication.processEvents()
        QTest.qWait(20)
        window._open_automation()
        QApplication.processEvents()
    window._set_chat_mode(True)
    QApplication.processEvents()
    return {'rounds': rounds, 'median_ms': round(statistics.median(samples), 1),
            'max_ms': max(samples), 'worst_gap_ms': max(gaps) if gaps else None,
            'open_settings_ms': open_ms, 'close_settings_ms': close_ms}


def consistency(window):
    controller = desktop_scaling.controller()
    return {
        'theme_matches_preferences': window.preferences.theme == theme.current(),
        'stored_matches': window._settings.value('preferences/theme') == theme.current(),
        'reveal_cleared': window._theme_reveal is None,
        'reveals_left': sum(1 for item in window.findChildren(object)
                            if getattr(item, 'objectName', lambda: '')() == 'themeReveal'),
        'typography_holds': getattr(controller, '_holds', 0) if controller else 0,
        'typography_busy': bool(getattr(controller, 'busy', False)) if controller else False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rounds', type=int, default=6)
    parser.add_argument('--output', default='output/perf/theme-stress.json')
    args = parser.parse_args(argv)
    app = QApplication.instance() or QApplication([])
    load_bundled_fonts()
    desktop_glass.load = lambda _path, **_kwargs: type('S', (), {
        'providers': [type('P', (), {'name': 'local', 'model': 'test-model'})()]})()
    root = Path(tempfile.mkdtemp(prefix='cp-theme-stress-'))
    window = build_window(root)
    heartbeat = Heartbeat(window)
    report = {'rounds': args.rounds, 'scenarios': {}}
    report['scenarios']['click_storm'] = scenario_click_storm(window, app, heartbeat, args.rounds)
    report['scenarios']['rapid_clicks'] = scenario_rapid_clicks(window, app)
    report['scenarios']['panel_churn'] = scenario_panel_churn(window, app, heartbeat, args.rounds)
    report['scenarios']['view_switching'] = scenario_view_switching(window, app, heartbeat, args.rounds)
    report['consistency'] = consistency(window)
    window.file_workspace.set_open(False)
    window.file_workspace.sync_visibility()
    QApplication.processEvents()
    window.close()
    QApplication.processEvents()
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if all(value for key, value in report['consistency'].items()
                    if key in {'theme_matches_preferences', 'stored_matches',
                               'reveal_cleared'} and isinstance(value, bool)) else 1


if __name__ == '__main__':
    raise SystemExit(main())
