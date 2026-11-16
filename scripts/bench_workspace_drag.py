"""Offline mouse-burst probe for the right workspace divider."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import statistics
import tempfile
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QEvent, QObject, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from bench_busy_chat import desktop_host
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--messages', type=int, default=40)
    parser.add_argument('--frames', type=int, default=20)
    parser.add_argument('--events-per-frame', type=int, default=8)
    parser.add_argument('--web-engine', action='store_true')
    parser.add_argument('--live', action='store_true',
                        help='每帧真的改宽度（request_resize），而不是只移动预告线')
    args = parser.parse_args()
    if args.messages < 0 or min(args.frames, args.events_per_frame) < 1:
        parser.error('messages must be nonnegative; frames and events-per-frame must be positive')
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    load_bundled_fonts()
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='codepulse-drag-bench-')))
        host = desktop_host(stack, root)
        host.resize(1600, 960)
        with host.transcript.restore_batch():
            for _ in range(args.messages):
                host._start_message('assistant', ('这是需要随面板宽度换行的项目分析与实现说明。' * 30 + '\n\n') * 2)
        host.file_workspace.set_open(True)
        host.file_workspace.open_in_browser()
        browser = host.file_workspace.browser_page
        if args.web_engine:
            assert browser._ensure_view()
            browser.pages.setCurrentWidget(browser.view)
            browser.view.setHtml('<body style="background:#ffffff">' + '<p>Workspace resize probe</p>' * 200 + '</body>')
        host.show()
        for _ in range(5):
            app.processEvents()
            QTest.qWait(20)
        layouts = 0
        original = host._layout_stage

        def layout():
            nonlocal layouts
            layouts += 1
            return original()

        host._layout_stage = layout

        class ResizeTrace(QObject):
            count = 0

            def eventFilter(self, watched, event):
                if event.type() == QEvent.Type.Resize:
                    self.count += 1
                return False

        trace = ResizeTrace(browser.pages)
        browser.pages.installEventFilter(trace)
        edge = host.file_workspace.divider
        origin = edge.mapToGlobal(edge.rect().center())
        QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
        costs = []
        live_costs = []
        initial_left = host.workspace_splitter.sizes()[0]
        started = time.perf_counter()
        for frame in range(args.frames):
            if args.live:
                # 一次按下 → 每帧真的改一次宽度：这才是"面板跟着指针走"的成本。
                # 计时包住 timer 触发 + 重排 + 绘制 + flush，只扣掉那 1ms 的等待。
                delta = 120 - (frame % 48) * 5
                tick = time.perf_counter()
                host.workspace_splitter.request_resize(initial_left + delta)
                # 强制每帧真的落位一次（request_resize 的 0-delay timer 会把
                # 连续几帧并成一次，那样量出来的"每帧成本"是假的）。
                host.workspace_splitter.flush_resize()
                app.processEvents()
                QTest.qWait(1)
                live_costs.append((time.perf_counter() - tick) * 1000 - 1)
                continue
            tick = time.process_time()
            for offset in range(args.events_per_frame):
                step = frame * args.events_per_frame + offset
                delta = 120 - (step % 48) * 5
                global_point = QPointF(origin.x() + delta, origin.y())
                local = QPointF(edge.mapFromGlobal(global_point.toPoint()))
                event = QMouseEvent(QEvent.Type.MouseMove, local, global_point,
                                    Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton,
                                    Qt.KeyboardModifier.NoModifier)
                QApplication.sendEvent(edge, event)
            app.processEvents()
            QTest.qWait(20)
            costs.append((time.process_time() - tick) * 1000)
        QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
        app.processEvents()
        result = {
            'messages': args.messages, 'pointer_events': args.frames * args.events_per_frame,
            'frames': args.frames, 'web_engine': args.web_engine, 'live': args.live,
            'stage_layouts': layouts, 'browser_viewport_resizes': trace.count,
            'cpu_ms_per_burst_median': round(statistics.median(costs), 3) if costs else None,
            'cpu_ms_per_burst_p95': round(sorted(costs)[min(len(costs) - 1, int(len(costs) * .95))], 3) if costs else None,
            'live_ms_median': round(statistics.median(live_costs), 3) if live_costs else None,
            'live_ms_p95': round(sorted(live_costs)[min(len(live_costs) - 1, int(len(live_costs) * .95))], 3) if live_costs else None,
            'wall_ms': round((time.perf_counter() - started) * 1000, 3),
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2), encoding='utf-8')
        print(json.dumps(result, indent=2))
        host.close()
        app.processEvents()


if __name__ == '__main__':
    main()
