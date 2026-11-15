"""Long-conversation repaint probe: does a full-window paint grow with history?

Offscreen, isolated settings, no model calls. Three measurements per message
count: a synchronous full-window render (the work a wallpaper frame forces via
``window.update()``), a native wheel scroll step, and a plain ``update()``
processed through the event loop.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import gc
import json
import os
from pathlib import Path
import statistics
import tempfile
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from bench_busy_chat import desktop_host
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts

BLOCKS = 10
CODE = '\n'.join(f'item_{i} = "项目内容 {i}"' for i in range(10))
TABLE = '| 项目 | 状态 |\n| --- | --- |\n| 页面 | 完成 |\n| 导航 | 完成 |'


def rich_reply():
    parts = []
    for index in range(BLOCKS):
        parts.append(f'### 模块 {index}\n\n这是包含代码和表格的项目实现说明，说明文字重复若干次以形成多行段落。'
                     '检查页面布局、任务状态与内容显示，确认滚动与绘制都正常。\n\n'
                     f'```python\n{CODE}\n```\n\n{TABLE}')
    return '\n\n'.join(parts)


def build(transcript, count: int):
    with transcript.restore_batch():
        for index in range(count):
            row = transcript.start_message('user' if index % 2 == 0 else 'assistant')
            row.append('请帮我构建网站，检查导航和响应式布局。' if index % 2 == 0 else rich_reply())
            if getattr(row, 'stream', None) is not None:
                row.stream.flush()


def stats(samples):
    samples = sorted(samples)
    return {
        'median_ms': round(statistics.median(samples), 3),
        'p95_ms': round(samples[max(0, int(len(samples) * 0.95) - 1)], 3),
        'max_ms': round(samples[-1], 3),
        'samples': len(samples),
    }


def wallpaper_pixmap(host):
    ratio = host.devicePixelRatioF()
    image = QImage(max(1, round(host.width() * ratio)), max(1, round(host.height() * ratio)),
                   QImage.Format.Format_RGB32)
    with QPainter(image) as painter:
        gradient = QLinearGradient(0, 0, image.width(), image.height())
        gradient.setColorAt(0, QColor('#0d2b3a'))
        gradient.setColorAt(1, QColor('#3a2a1d'))
        painter.fillRect(image.rect(), gradient)
    pixmap = QPixmap.fromImage(image)
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--counts', type=str, default='4,16,48')
    parser.add_argument('--frames', type=int, default=20)
    parser.add_argument('--width', type=int, default=1350)
    parser.add_argument('--height', type=int, default=850)
    parser.add_argument('--wallpaper', action='store_true')
    parser.add_argument('--solid', action='store_true',
                        help='纯色档：窗口没有壁纸（_background_pixmap 是空 QPixmap）')
    args = parser.parse_args()

    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    load_bundled_fonts()
    report = {'width': args.width, 'height': args.height, 'wallpaper': args.wallpaper, 'runs': []}

    for count in [int(part) for part in args.counts.split(',')]:
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='codepulse-repaint-')))
            stack.enter_context(open(os.devnull, 'w'))
            import contextlib
            stack.enter_context(contextlib.redirect_stdout(open(os.devnull, 'w')))
            host = desktop_host(stack, root)
            # 收尾必须真的关窗：`ExitStack` 只回收临时目录，窗口若活到解释器
            # 退出，Qt 会在 C++ 析构阶段以 0xC0000005 结账（见
            # `%TEMP%/cp-stab/teardown_probe.py` 的 A/D 对照）。CI 里那条
            # 退出码异常会掩盖真实回归，所以这里走产品同一条 closeEvent。
            stack.callback(host.close)
            host.resize(args.width, args.height)
            host.show()
            transcript = host.transcript
            build(transcript, count)
            QTest.qWait(60)
            if args.solid:
                # 真实窗口在没有壁纸时持有的是**空 QPixmap**（而不是没有该属性），
                # 这正是 `_update_edge_fade` 判定纯色档的条件。
                host._background_pixmap = QPixmap()
                host.update()
                QTest.qWait(60)
            if args.wallpaper:
                pixmap = wallpaper_pixmap(host)
                host._background_pixmap = pixmap
                host._background_scaled = pixmap
                host._glass_background_scaled = pixmap
                host._background_motion_key = pixmap.cacheKey()
                host._background_cache_key = (host.width(), host.height(), host.devicePixelRatioF(),
                                              pixmap.cacheKey(), host.background_fit,
                                              host.background_position, host.background_zoom,
                                              host.background_focus_x, host.background_focus_y, None)
                host.update()
                QTest.qWait(120)

            # 1) synchronous full-window render: the exact work one wallpaper
            #    frame (`window.update()`) asks for, minus event-loop overhead.
            renders = []
            canvas = QPixmap(max(1, host.width()), max(1, host.height()))
            for _ in range(args.frames):
                start = time.perf_counter()
                host.render(canvas)
                renders.append((time.perf_counter() - start) * 1000)

            # 2) full update() through the real event loop.
            updates = []
            for _ in range(args.frames):
                start = time.perf_counter()
                host.update()
                app.processEvents()
                updates.append((time.perf_counter() - start) * 1000)

            # 3) native wheel scroll.
            bar = transcript.verticalScrollBar()
            bar.setValue(0)
            QTest.qWait(30)
            window = host.windowHandle()
            target = transcript.viewport()
            origin = target.mapTo(host, QPoint(target.width() // 2, target.height() // 2))
            wheels = []
            for _ in range(args.frames):
                bar.setValue(max(0, bar.value() - 24))
                app.processEvents()
                start = time.perf_counter()
                QTest.wheelEvent(window, QPointF(origin), QPoint(0, -96))
                app.processEvents()
                wheels.append((time.perf_counter() - start) * 1000)

            # 4) a real scroll step: blit + exposed strip, not just dispatch.
            steps = []
            for _ in range(args.frames):
                value = bar.value()
                start = time.perf_counter()
                bar.setValue(value + 96 if value + 96 < bar.maximum() else 0)
                app.processEvents()
                steps.append((time.perf_counter() - start) * 1000)

            # 5) cyclic-GC cost with the live object graph the history created.
            gc.collect(2)
            gc_start = time.perf_counter()
            gc.collect(2)
            gc_ms = (time.perf_counter() - gc_start) * 1000
            tracked = len(gc.get_objects())

            # 6) one streaming frame: the row that just grew is re-measured.
            relayouts = []
            last_row = transcript.messages[-1]
            for _ in range(args.frames):
                start = time.perf_counter()
                transcript._relayout_rows(changed=[last_row])
                app.processEvents()
                relayouts.append((time.perf_counter() - start) * 1000)

            # 7) committing an older page: the pagination path. Time the commit
            # alone — `processEvents()` afterwards is a full window repaint, not
            # paging work.
            widgets = len(host.findChildren(object))
            visible = sum(1 for message in transcript.messages
                          if message.y() + message.height() > bar.value()
                          and message.y() < bar.value() + transcript.viewport().height())
            prepends = []
            for _ in range(3):
                page = type(transcript)(transcript.parentWidget())
                page.hide()
                page.setGeometry(transcript.geometry())
                page.apply_appearance(host._appearance_preferences)
                with page.restore_batch():
                    for index in range(4):
                        page.start_message('user' if index % 2 == 0 else 'assistant',
                                           f'更早的第 {index} 段。\n\n' * 4)
                start = time.perf_counter()
                transcript.prepend_history(page)
                prepends.append((time.perf_counter() - start) * 1000)
                app.processEvents()
                page.deleteLater()

            report['runs'].append({
                'messages': count,
                'visible_messages': visible,
                'widgets': widgets,
                'render_full': stats(renders),
                'update_loop': stats(updates),
                'wheel': stats(wheels),
                'scroll_step': stats(steps),
                'stream_frame': stats(relayouts),
                'prepend_page': stats(prepends),
                'local_backdrop': bool(transcript._local_backdrop),
                'gc_full_collect_ms': round(gc_ms, 3),
                'gc_tracked_objects': tracked,
                'scroll_maximum': bar.maximum(),
            })

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
