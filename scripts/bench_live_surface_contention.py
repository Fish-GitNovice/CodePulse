"""Does a continuously animating surface keep its frame rate as history grows?

A child widget requests a paint every 16 ms (the same cadence as a rotating
Three.js canvas or a playing video). We count how many of those requests
actually reach paintEvent, with and without a wallpaper frame being published
at the cadence ``WallpaperMotion._composed`` uses (`window.update()`).
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, redirect_stdout
import json
import os
from pathlib import Path
import tempfile
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from bench_busy_chat import desktop_host
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts
from bench_long_chat_repaint import build, wallpaper_pixmap


class LiveSurface(QWidget):
    """Stands in for the embedded Chromium canvas: one update per frame."""

    def __init__(self, parent):
        super().__init__(parent)
        self.paints = 0
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)

    def paintEvent(self, event):
        self.paints += 1
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), QColor('#101820'))


def mark_wallpaper(host):
    pixmap = wallpaper_pixmap(host)
    host._background_pixmap = pixmap
    host._background_scaled = pixmap
    host._glass_background_scaled = pixmap
    host._background_motion_key = pixmap.cacheKey()
    host._background_cache_key = (host.width(), host.height(), host.devicePixelRatioF(), pixmap.cacheKey(),
                                  host.background_fit, host.background_position, host.background_zoom,
                                  host.background_focus_x, host.background_focus_y, None)


def run(app, host, surface, *, publish_hz, seconds):
    frames = {'requested': 0, 'painted': surface.paints}
    timers = []
    tick = QTimer()
    tick.setInterval(16)
    tick.timeout.connect(lambda: (surface.update(), frames.__setitem__('requested', frames['requested'] + 1)))
    timers.append(tick)
    if publish_hz:
        publish = QTimer()
        publish.setInterval(int(1000 / publish_hz))
        publish.timeout.connect(host.update)
        timers.append(publish)
    for timer in timers:
        timer.start()
    started = time.perf_counter()
    while time.perf_counter() - started < seconds:
        app.processEvents()
        QTest.qWait(4)
    for timer in timers:
        timer.stop()
    elapsed = time.perf_counter() - started
    painted = surface.paints - frames['painted']
    return {'requested': frames['requested'], 'painted': painted,
            'fps': round(painted / elapsed, 1), 'publish_hz': publish_hz}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--count', type=int, default=8)
    parser.add_argument('--wallpaper', action='store_true')
    parser.add_argument('--seconds', type=float, default=1.5)
    parser.add_argument('--width', type=int, default=1350)
    parser.add_argument('--height', type=int, default=850)
    args = parser.parse_args()

    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    load_bundled_fonts()
    report = {'messages': args.count, 'wallpaper': args.wallpaper, 'runs': []}

    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='codepulse-live-')))
        stack.enter_context(redirect_stdout(open(os.devnull, 'w')))
        host = desktop_host(stack, root)
        # 同 `bench_long_chat_repaint`：不关窗就让解释器退出，Qt 会在 C++ 析构
        # 阶段以 0xC0000005 结束，把真实回归埋掉。
        stack.callback(host.close)
        host.resize(args.width, args.height)
        host.show()
        build(host.transcript, args.count)
        QTest.qWait(80)
        if args.wallpaper:
            mark_wallpaper(host)
            host._refresh_background_surfaces()
            host.update()
            QTest.qWait(200)
        surface = LiveSurface(host.main_panel)
        surface.setGeometry(host.main_panel.width() // 2, 40,
                            max(120, host.main_panel.width() // 2 - 40), 300)
        surface.show()
        QTest.qWait(60)
        # warm up once so first-frame lazy work is not counted
        run(app, host, surface, publish_hz=0, seconds=0.4)
        for publish_hz in (0, 20, 30):
            report['runs'].append(run(app, host, surface, publish_hz=publish_hz, seconds=args.seconds))

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
