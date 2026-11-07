"""Offline scroll-only probe; includes paint work, long replies and wallpaper."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import cProfile
import json
import os
from pathlib import Path
import pstats
import statistics
import tempfile
import time
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QEvent, QObject, QPoint
from PySide6.QtGui import QColor, QImage, QPainter, QLinearGradient
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from bench_busy_chat import desktop_host
from codepulse.desktop.theme.desktop_background_state import apply_saved_background
from codepulse.desktop.chat.desktop_chat import ChatTextBrowser, TranscriptViewport
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts


def reply(kind, blocks):
    if kind == 'rich':
        return '\n\n'.join(
            f'### 模块 {index}\n\n这是包含代码和表格的项目实现说明。\n\n'
            '```python\n' + '\n'.join(f'item_{i} = "项目内容 {i}"' for i in range(12)) + '\n```\n\n'
            '| 项目 | 状态 |\n| --- | --- |\n| 页面 | 完成 |\n| 导航 | 完成 |'
            for index in range(blocks))
    return '\n\n'.join(f'第 {index} 段项目说明。' + '检查页面布局、任务状态与内容显示。' * 4
                         for index in range(blocks))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--messages', type=int, default=40)
    parser.add_argument('--blocks', type=int, default=16)
    parser.add_argument('--frames', type=int, default=60)
    parser.add_argument('--kind', choices=('plain', 'rich'), default='plain')
    parser.add_argument('--wallpaper', action='store_true')
    parser.add_argument('--wheel', action='store_true')
    parser.add_argument('--drag', action='store_true', help='Measure native thumb dragging with video interaction gating')
    parser.add_argument('--profile', action='store_true')
    parser.add_argument('--width', type=int, default=1350)
    parser.add_argument('--height', type=int, default=850)
    parser.add_argument('--effects', action='store_true')
    parser.add_argument('--legacy-render', action='store_true', help='Compare with the former full-viewport alpha mask')
    args = parser.parse_args()
    if args.wheel and args.drag:
        parser.error('--wheel and --drag are separate input probes')
    if min(args.messages, args.blocks, args.frames) < 1:
        parser.error('messages, blocks and frames must be positive')
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    load_bundled_fonts()
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='codepulse-scroll-bench-')))
        stack.enter_context(patch.dict(os.environ, CODEPULSE_HOME=str(root / 'home'),
                                      CODEPULSE_AUTOMATION_HOME=str(root / 'automation')))
        if args.legacy_render:
            stack.enter_context(patch.object(TranscriptViewport, 'supports_ground', lambda _: False))
        host = desktop_host(stack, root)
        host.resize(args.width, args.height)
        if args.wallpaper:
            picture = QImage(1350, 850, QImage.Format.Format_RGB32)
            with QPainter(picture) as painter:
                gradient = QLinearGradient(0, 0, 1350, 850)
                gradient.setColorAt(0, QColor('#154a62'))
                gradient.setColorAt(1, QColor('#ecb87c'))
                painter.fillRect(picture.rect(), gradient)
            path = root / 'wallpaper.png'
            assert picture.save(str(path))
            host._settings.setValue('background_image', str(path))
            apply_saved_background(host)
        if args.effects:
            from dataclasses import replace
            host._apply_settings(replace(host.preferences, theme='dark', wallpaper_effects_enabled=True),
                                 changed_fields={'theme', 'wallpaper_effects_enabled'}, announce=False)
        view = host.transcript
        text = reply(args.kind, args.blocks)
        with view.restore_batch():
            for index in range(args.messages):
                view.start_message('user', f'请检查项目的第 {index} 个模块。')
                view.start_message('assistant', text)
        host.show()
        for _ in range(3):
            app.processEvents()
            QTest.qWait(20)
        bar = view.verticalScrollBar()
        view._scroll_timer.stop()
        bar.setValue(bar.maximum() // 2)
        app.processEvents()
        if args.drag:
            bar.setSliderDown(True)

        class PaintProbe(QObject):
            def __init__(self, parent):
                super().__init__(parent)
                self.count = 0
                self.pixels = 0
                self.text_regions = []

            def eventFilter(self, watched, event):
                if event.type() == QEvent.Type.Paint:
                    self.count += 1
                    rect = event.rect()
                    self.pixels += rect.width() * rect.height()
                    if isinstance(watched.parent(), ChatTextBrowser) and len(self.text_regions) < 3:
                        self.text_regions.append({'event': rect.getRect(),
                                                  'visible': watched.visibleRegion().boundingRect().getRect()})
                return False

        trace = PaintProbe(host)
        app.installEventFilter(trace)
        profiler = cProfile.Profile()
        if args.profile:
            profiler.enable()
        samples = []
        steps = []
        wheel_targets = set()
        for index in range(args.frames):
            before = bar.value()
            start = time.perf_counter()
            direction = -1 if index % 40 < 20 else 1
            if args.wheel:
                point = view.viewport().rect().center()
                global_point = view.viewport().mapToGlobal(point)
                receiver = view.viewport().childAt(point) or view.viewport()
                wheel_targets.add(type(receiver).__name__)
                # Inject at QWindow so Qt performs hit testing and propagation
                # through nested text viewports, as for platform wheel input.
                QTest.wheelEvent(host.windowHandle(), host.mapFromGlobal(global_point),
                                 QPoint(0, direction * 120))
            else:
                bar.setValue(before + direction * 96)
            if args.wheel:
                # Advance one display interval: the new wheel path animates
                # asynchronously rather than jumping during event delivery.
                QTest.qWait(16)
            app.processEvents()
            QApplication.sendPostedEvents(None, QEvent.Type.UpdateRequest)
            samples.append((time.perf_counter() - start) * 1000)
            steps.append(abs(bar.value() - before))
        profiler.disable()
        app.removeEventFilter(trace)
        if not any(steps):
            raise RuntimeError('Scroll probe did not move the transcript; increase the history or check event delivery')
        ordered = sorted(samples)
        report = {'kind': args.kind, 'messages': args.messages * 2, 'blocks_per_reply': args.blocks,
                  'wallpaper': args.wallpaper, 'wheel': args.wheel, 'drag': args.drag, 'frames': args.frames,
                  'legacy_render': args.legacy_render, 'effects': args.effects,
                  'window': [args.width, args.height], 'dpr': host.devicePixelRatioF(),
                  'wheel_targets': sorted(wheel_targets),
                  'median_ms': round(statistics.median(samples), 3),
                  'p95_ms': round(ordered[max(0, int(len(ordered) * .95) - 1)], 3),
                  'max_ms': round(max(samples), 3), 'paint_events': trace.count,
                  'paint_bounding_pixels': trace.pixels, 'moved_pixels': sum(steps),
                  'text_paint_regions': trace.text_regions,
                  'viewport': [view.viewport().width(), view.viewport().height()]}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
        print(json.dumps(report, indent=2), flush=True)
        if args.profile:
            with args.output.with_suffix('.profile.txt').open('w', encoding='utf-8') as stream:
                pstats.Stats(profiler, stream=stream).sort_stats('cumulative').print_stats(55)
        bar.setSliderDown(False)
        host.close()
        app.processEvents()


if __name__ == '__main__':
    main()
