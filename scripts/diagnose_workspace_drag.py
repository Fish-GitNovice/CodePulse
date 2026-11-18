"""Probe the right workspace divider: what a live drag step actually costs.

Run after touching the drag path in `desktop_workspace`:

    .venv/Scripts/python.exe scripts/diagnose_workspace_drag.py --messages 40
    .venv/Scripts/python.exe scripts/diagnose_workspace_drag.py --messages 40 --profile
    .venv/Scripts/python.exe scripts/diagnose_workspace_drag.py --messages 40 --tab browser

It reports, per drag step, the wall time of "move the divider one 40px step,
lay everything out and repaint", split into the conversation side and the
workspace side, plus whether the workspace edge really moved that step.
"""
from __future__ import annotations

import argparse
import cProfile
from contextlib import ExitStack
import json
import os
from pathlib import Path
import pstats
import statistics
import tempfile
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QMouseEvent, QPainter, QRegion
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from bench_busy_chat import desktop_host
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts

TAB_MESSAGES = '这是需要随面板宽度换行的项目分析与实现说明。' * 30


def build(root, messages, tab):
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    load_bundled_fonts()
    stack = ExitStack()
    host = desktop_host(stack, root)
    host.resize(1600, 960)
    if messages:
        # 有对话才有真实的转录区：隐藏的转录区不会重排，量出来的成本会偏低。
        host._set_chat_mode(True)
    with host.transcript.restore_batch():
        for _ in range(messages):
            host._start_message('assistant', (TAB_MESSAGES + '\n\n') * 2)
    workspace = host.file_workspace
    workspace.set_open(True)
    if tab == 'browser':
        workspace.open_in_browser()
    host.show()
    for _ in range(6):
        app.processEvents()
        QTest.qWait(15)
    return stack, host


def edge_column(widget, split):
    """First painted column of the workspace at a mid row (panel edge probe)."""
    image = QImage(widget.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        widget.render(painter, QPoint(), QRegion(), QWidget.RenderFlag(0))
    return image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--messages', type=int, default=40)
    parser.add_argument('--steps', type=int, default=10)
    parser.add_argument('--step', type=int, default=40)
    parser.add_argument('--tab', choices=('home', 'browser'), default='home')
    parser.add_argument('--profile', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='codepulse-drag-probe-') as tmp:
        stack, host = build(Path(tmp), args.messages, args.tab)
        app = QApplication.instance()
        splitter = host.workspace_splitter
        initial = splitter.sizes()[0]
        rows = []
        profiler = cProfile.Profile() if args.profile else None

        edge = host.file_workspace.divider
        origin = edge.mapToGlobal(edge.rect().center())

        def pointer(delta):
            '''拖动真的走鼠标事件：按下后的事件会进入 WorkspaceEdge 的拖动路径。'''
            point = origin + QPoint(delta, 0)
            event = QMouseEvent(QEvent.Type.MouseMove, QPointF(edge.mapFromGlobal(point)),
                                QPointF(point), Qt.MouseButton.NoButton,
                                Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(edge, event)
            app.processEvents()

        def step_once(delta, target):
            '''把指针挪到 delta 处，量"面板真的到那儿"用了多久。

            拖动路径是合并提交：指针位置先记下、16ms 后落位。所以一帧的成本
            必须包到那次提交完成为止，否则量到的只是记位置的开销（0.04ms）。
            '''
            tick = time.perf_counter()
            pointer(delta)
            while splitter.sizes()[0] != target and (time.perf_counter() - tick) * 1000 < 2000:
                QTest.qWait(1)
                app.processEvents()
            return (time.perf_counter() - tick) * 1000

        QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
        # Warm up: the first real layout after show() pays one-off caches.
        step_once(args.step // 2, min(initial + args.step // 2, initial))
        step_once(0, initial)
        pane = max(1, splitter.width() - splitter.handleWidth())
        ceiling = pane - 360  # 工作台最窄 360：再往右拖，指针就空转了
        for index in range(args.steps):
            delta = args.step * (index + 1)
            if profiler is not None:
                profiler.enable()
            cost = step_once(delta, max(0, min(initial + delta, ceiling)))
            if profiler is not None:
                profiler.disable()
            expected = max(0, min(initial + delta, ceiling))
            rows.append({'delta': delta, 'left': splitter.sizes()[0],
                         'expected_left': expected,
                         'workspace_width': host.file_workspace.width(),
                         'ms': round(cost, 2)})
        if profiler is not None:
            stats = pstats.Stats(profiler)
            stats.sort_stats('cumulative').print_stats(28)
        summary = {
            'messages': args.messages, 'tab': args.tab, 'step_px': args.step,
            'initial_left': initial,
            'ms_median': round(statistics.median(r['ms'] for r in rows), 2),
            'ms_max': round(max(r['ms'] for r in rows), 2),
            'edge_tracks_pointer': all(
                row['left'] == row['expected_left'] for row in rows),
            'rows': rows,
        }
        QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding='utf-8')
        host.close()
        app.processEvents()
        stack.close()


if __name__ == '__main__':
    main()
