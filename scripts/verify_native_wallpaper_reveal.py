"""Record a real native startup, including synchronous construction and exposure.

Uses a disposable profile and independent capture process; no live model calls.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--theme", choices=("light", "dark"), default="dark")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--saved-maximized", action="store_true")
    parser.add_argument("--build-delay", type=float, default=0)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    for name in ("recorder.ready", "recorder.stop"):
        (output / name).unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="codepulse-native-startup-") as isolated:
        os.environ["CODEPULSE_HOME"] = isolated
        os.environ["CODEPULSE_AUTOMATION_HOME"] = str(Path(isolated) / "automation")
        from PySide6.QtCore import QSettings, QTimer, Qt
        from PySide6.QtWidgets import QApplication, QWidget
        from _desktop_qa import isolate_desktop_settings
        from codepulse.desktop import desktop_glass
        from codepulse.config import ProviderConfig
        from codepulse.desktop.theme.desktop_typography import load_bundled_fonts
        from codepulse.desktop.shell.desktop_startup_process import IndependentWallpaperReveal
        from codepulse.desktop.workspace.desktop_workspace_browser import prewarm_web_engine
        from codepulse.desktop.shell.desktop_startup_geometry import prepare_startup_geometry

        sandbox = isolate_desktop_settings(theme=args.theme, copy_current=False)
        project = sandbox / "preview-project"
        project.mkdir()
        desktop_glass.load = lambda *_a, **_k: SimpleNamespace(providers=[
            ProviderConfig(name="Preview", protocol="openai", api_key="", model="preview")])
        desktop_glass.SilverDesktopApp._restore_project_view = lambda _self: None
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        load_bundled_fonts()
        settings = QSettings(str(sandbox / "desktop.ini"), QSettings.Format.IniFormat)
        if args.saved_maximized:
            previous = QWidget()
            previous.setGeometry(previous.screen().availableGeometry())
            previous.setWindowState(Qt.WindowState.WindowMaximized)
            settings.setValue("geometry", previous.saveGeometry())
            settings.sync()
            previous.close()
        reveal = IndependentWallpaperReveal(settings)
        geometry = reveal.geometry()
        ratio = reveal.devicePixelRatioF()
        target = output / "capture.json"
        target.write_text(json.dumps({"bbox": [round(geometry.left() * ratio),
            round(geometry.top() * ratio), round((geometry.left() + geometry.width()) * ratio),
            round((geometry.top() + geometry.height()) * ratio)]}), encoding="utf-8")
        recorder = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "desktop_reveal_recorder.py"),
                                     str(target), str(output)], creationflags=subprocess.CREATE_NO_WINDOW)
        deadline = time.monotonic() + 15
        while not (output / "recorder.ready").exists():
            if recorder.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("Screen recorder failed to start")
            time.sleep(.02)
        started = time.monotonic()
        timeline = []
        windows = []
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = ctypes.c_void_p

        def build():
            timeline.append({"event": "build-start", "elapsed": time.monotonic() - started})
            time.sleep(args.build_delay)
            prewarm_web_engine()
            app.processEvents()
            window = desktop_glass.SilverDesktopApp(project, start_on_home=True)
            windows.append(window)
            window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=True),
                                   changed_fields={"wallpaper_effects_enabled"}, announce=False)
            window.file_workspace.warm_terminal()
            prepare_startup_geometry(window, window._settings, screen=reveal.screen())
            assert not window.isMaximized() and not window.isFullScreen()
            assert window.geometry() == geometry
            app.processEvents()
            reveal.finish(window)
            timeline.append({"event": "build-finished", "elapsed": time.monotonic() - started})

        timer = QTimer()
        timer.setInterval(33)
        done_at = None

        def capture():
            nonlocal done_at
            elapsed = time.monotonic() - started
            timeline.append({"elapsed": round(elapsed, 3), "video_ms": reveal._frame_position,
                             "entrance": reveal._entrance, "alpha": reveal._alpha,
                             "guard": reveal.isVisible(), "exposed": reveal._guard_released,
                             "done": reveal._done,
                             "foreground_hwnd": user32.GetForegroundWindow(),
                             "main_hwnd": int(windows[0].winId()) if windows else None})
            if reveal._done and done_at is None:
                done_at = elapsed
            if (done_at is not None and elapsed - done_at > 1) or elapsed > 25:
                timer.stop()
                (output / "recorder.stop").touch()
                (output / "timeline.json").write_text(json.dumps(timeline, indent=2), encoding="utf-8")
                (output / "renderer.json").write_text(json.dumps(reveal.samples, indent=2), encoding="utf-8")
                (output / "renderer-errors.txt").write_bytes(reveal._diagnostic)
                if windows:
                    windows[0].grab().save(str(output / "main-window.png"))
                for window in windows:
                    window.close()
                reveal.close()
                app.quit()

        reveal.when_ready(build)
        reveal.show()
        timer.timeout.connect(capture)
        timer.start()
        app.exec()
        recorder.wait(timeout=10)
        print(f"Native recording: {output / 'desktop.mp4'}", flush=True)


if __name__ == "__main__":
    main()
    sys.stdout.flush()
    os._exit(0)
