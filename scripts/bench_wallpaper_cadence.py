"""Isolated live-video cadence probe, including pointer-hover throttling."""

from __future__ import annotations
import argparse
import cProfile
import json
import math
import os
import pstats
import statistics
import sys
import tempfile
import time
from pathlib import Path
from dataclasses import replace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--hover", action="store_true")
    parser.add_argument("--drag", action="store_true")
    parser.add_argument("--seconds", type=float, default=8)
    parser.add_argument("--native", action="store_true")
    parser.add_argument("--resize", action="store_true", help="Continuously resize the real desktop window")
    parser.add_argument("--messages", type=int, default=0, help="Populate synthetic chat history")
    args = parser.parse_args()
    if not args.native:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    with tempfile.TemporaryDirectory(prefix="codepulse-wallpaper-bench-") as home:
        os.environ["CODEPULSE_HOME"] = home
        os.environ["CODEPULSE_AUTOMATION_HOME"] = home + "/automation"
        from PySide6.QtCore import Qt, QTimer, QEvent, QPointF
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QApplication
        from codepulse.desktop import desktop_glass
        from codepulse.desktop.workspace import desktop_workspace_terminal
        from codepulse.config import Config, ProviderConfig
        from _desktop_qa import isolate_desktop_settings

        isolate_desktop_settings(theme="dark", copy_current=False)
        desktop_glass.load = lambda *a, **kw: Config(
            providers=[ProviderConfig("offline", "openai-compat", "", "offline")]
        )
        desktop_workspace_terminal.WorkspaceTerminal.start = lambda self: None
        app = QApplication.instance() or QApplication([])
        project = Path(home) / "project"
        project.mkdir()
        window = desktop_glass.SilverDesktopApp(project, start_on_home=True)
        window.setWindowTitle("CodePulse — Wallpaper cadence probe")
        window.resize(1600, 1000)
        window._apply_settings(
            replace(window.preferences, wallpaper_effects_enabled=True),
            changed_fields={"wallpaper_effects_enabled"},
            announce=False,
        )
        if args.messages:
            window._set_chat_mode(True)
            with window.transcript.restore_batch():
                for index in range(args.messages):
                    row = window.transcript.start_message("user" if index % 2 == 0 else "assistant")
                    row.append(f"消息 {index}\n\n" + "检查窗口缩放时正文换行与阅读位置。" * 25)
        motion = window._wallpaper_motion
        window.show()
        frames = []
        hover = QTimer(window)

        def pointer():
            event = QMouseEvent(
                QEvent.Type.MouseMove,
                QPointF(500, 300),
                QPointF(500, 300),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton if args.drag else Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            app.sendEvent(window, event)

        hover.timeout.connect(pointer)
        if args.hover or args.drag:
            hover.start(16)
        profiler = cProfile.Profile()
        resize = QTimer(window)
        resize_samples = []
        resize_started = 0.

        def resize_window():
            now = time.perf_counter()
            phase = (now - resize_started) * math.pi
            window.resize(round(1370 + 220 * math.sin(phase)),
                          round(850 + 120 * math.cos(phase)))
            resize_samples.append(now)

        resize.timeout.connect(resize_window)
        resize.setInterval(16)

        def presented(pos):
            frames.append((time.perf_counter(), pos))

        motion.framePresented.connect(presented)

        def start():
            nonlocal resize_started
            frames.clear()
            profiler.enable()
            if args.resize:
                resize_started = time.perf_counter()
                resize.start()
            QTimer.singleShot(round(args.seconds * 1000), app.quit)

        QTimer.singleShot(2000, start)
        app.exec()
        profiler.disable()
        intervals = [(b[0] - a[0]) * 1000 for a, b in zip(frames, frames[1:])]
        report = {
            "hover": args.hover,
            "drag": args.drag,
            "native": args.native,
            "resize": args.resize,
            "messages": args.messages,
            "frames": len(frames),
            "fps": round((len(frames) - 1) / (frames[-1][0] - frames[0][0]), 2) if len(frames) > 1 else 0,
            "median_ms": round(statistics.median(intervals), 2) if intervals else None,
            "p95_ms": round(sorted(intervals)[int((len(intervals) - 1) * 0.95)], 2) if intervals else None,
            "max_ms": round(max(intervals), 2) if intervals else None,
        }
        if args.resize:
            ticks = [(b - a) * 1000 for a, b in zip(resize_samples, resize_samples[1:])]
            report["resize_ticks"] = len(resize_samples)
            report["resize_p95_ms"] = round(sorted(ticks)[int((len(ticks) - 1) * .95)], 2) if ticks else None
            report["resize_max_ms"] = round(max(ticks), 2) if ticks else None
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
        with args.output.with_suffix(".profile.txt").open("w", encoding="utf-8") as f:
            pstats.Stats(profiler, stream=f).sort_stats("cumulative").print_stats(45)
        print(json.dumps(report), flush=True)
        window.close()
        app.processEvents()


if __name__ == "__main__":
    main()
