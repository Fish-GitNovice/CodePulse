"""Capture the real app and decoded reveal; --show leaves a preview window open."""
from __future__ import annotations

import os
import argparse
import json
import sys
import time
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import QTimer, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from _desktop_qa import isolate_desktop_settings  # noqa: E402
from codepulse.desktop import desktop_glass  # noqa: E402
from codepulse.config import ProviderConfig  # noqa: E402
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts  # noqa: E402
from codepulse.desktop.theme.desktop_wallpaper_reveal import WallpaperReveal  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--chat", action="store_true")
    parser.add_argument("--theme", choices=("light", "dark"), default="dark")
    parser.add_argument("--output", type=Path, default=ROOT / "output" / "startup-fixed")
    args = parser.parse_args()
    show = args.show
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    sandbox = isolate_desktop_settings(theme=args.theme, copy_current=False)
    project = sandbox / "preview-project"
    project.mkdir(exist_ok=True)
    desktop_glass.load = lambda *_a, **_k: SimpleNamespace(providers=[
        ProviderConfig(name="Preview", protocol="openai", api_key="", model="preview")])
    desktop_glass.SilverDesktopApp._restore_project_view = lambda _self: None
    app = QApplication.instance() or QApplication([])
    load_bundled_fonts()
    reveal = WallpaperReveal()
    reveal.resize(1280, 800)
    if not show:
        reveal.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    started = time.monotonic()
    frames = []

    def record(widget):
        # Keep actual elapsed times: the preparation phase blocks Qt, so a
        # fixed-frame-rate capture started after finish() would conceal it.
        shot = widget.grab().toImage().scaledToWidth(1280)
        frames.append((time.monotonic() - started, shot))

    reveal.show()
    app.processEvents()
    record(reveal)
    from codepulse.desktop.workspace.desktop_workspace_browser import prewarm_web_engine
    prewarm_web_engine()
    record(reveal)
    window = desktop_glass.SilverDesktopApp(project)
    window.setWindowTitle("CodePulse — 壁纸揭幕预览")
    window.resize(1280, 800)
    if not show:
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=True),
                           changed_fields={"wallpaper_effects_enabled"}, announce=False)
    if args.chat:
        # A local rendering fixture, never saved to chat history or sent online.
        window._apply_settings(replace(window.preferences, chat_font_size=12),
                               changed_fields={"chat_font_size"}, announce=False)
        window._set_chat_mode(True)
        window.transcript.start_message("assistant", "\n\n".join([
            "预览示例 · 透明聊天界面",
            "T pop(std::optional<T> value) {\n"
            "    const auto tail = tail_.load(std::memory_order_relaxed);\n"
            "    if (tail == head_.load(std::memory_order_acquire)) {\n"
            "        return std::nullopt;\n    }\n"
            "    value = data_[tail];\n"
            "    tail_.store((tail + 1) & mask, std::memory_order_release);\n"
            "    return value;\n}",
            "private:\n    static constexpr std::size_t mask = Capacity - 1;\n"
            "    std::array<T, Capacity> slots_{};\n"
            "    alignas(64) std::atomic<std::size_t> head_{0};\n"
            "    alignas(64) std::atomic<std::size_t> tail_{0};",
            "The release/acquire pairs make the payload writes visible before the index publish.",
        ]))
    window.file_workspace.warm_terminal()
    record(reveal)
    prepared = time.monotonic() - started
    print(f"Preparation (included in preview): {prepared:.2f}s", flush=True)
    playback_frames = []
    timeline = []
    reveal.finish(window)
    reveal._sink.videoFrameChanged.connect(
        lambda frame: playback_frames.append(frame.startTime() // 1000) if frame.isValid() else None)
    timer = QTimer(window)
    timer.setInterval(33)

    def capture():
        record(window)
        timeline.append({"elapsed": round(time.monotonic() - started - prepared, 3),
                         "video_ms": reveal._frame_position,
                         "line_entrance": round(reveal._entrance, 4),
                         "overlay_alpha": round(reveal._alpha, 4),
                         "done": reveal._done})
        if time.monotonic() - started - prepared >= 8.5:
            timer.stop()
            motion = window._wallpaper_motion
            print(f"Wallpaper playback: active={motion._active}, "
                  f"visible={motion._visible()}, position={motion._player.position()}, "
                  f"state={motion._player.playbackState().name}, "
                  f"status={motion._player.mediaStatus().name}", flush=True)
            print(f"Decoded timeline: first={playback_frames[:4]}, "
                  f"last={playback_frames[-4:]}", flush=True)
            (out / "timeline.json").write_text(json.dumps(
                {"preparation_seconds": prepared, "theme": args.theme, "frames": timeline},
                ensure_ascii=False, indent=2), encoding="utf-8")
            for index in sorted({0, 1, 2, *(round((len(frames) - 1) * part / 6)
                                           for part in range(1, 7))}):
                frames[index][1].save(str(out / f"frame-{index:02}.png"))
            # QA encoding only: app rendering is always through Qt, never cv2.
            import cv2
            import numpy as np
            frame = frames[-1][1]
            writer = cv2.VideoWriter(str(out / "preview.mp4"),
                                     cv2.VideoWriter_fourcc(*"mp4v"), 30,
                                     (frame.width(), frame.height()))
            index = 0
            for tick in range(round(frames[-1][0] * 30) + 1):
                while index + 1 < len(frames) and frames[index + 1][0] <= tick / 30:
                    index += 1
                shot = frames[index][1]
                image = shot.convertToFormat(shot.Format.Format_RGBA8888)
                data = np.frombuffer(image.constBits(), dtype=np.uint8).reshape(
                    image.height(), image.bytesPerLine())[:, :image.width() * 4]
                data = data.reshape(image.height(), image.width(), 4)
                writer.write(cv2.cvtColor(data, cv2.COLOR_RGBA2BGR))
            writer.release()
            print(f"Preview saved: {out}", flush=True)
            if not show:
                window.close()
                app.quit()

    timer.timeout.connect(capture)
    timer.start()
    app.exec()


if __name__ == "__main__":
    main()
    sys.stdout.flush()
    os._exit(0)
