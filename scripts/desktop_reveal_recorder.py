"""Independent screen capture: GUI-thread stalls remain visible in startup QA."""
import ctypes
import json
import sys
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import ImageGrab


def main():
    target, output = Path(sys.argv[1]), Path(sys.argv[2])
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    bounds = json.loads(target.read_text(encoding="utf-8"))
    bbox = tuple(bounds["bbox"])
    width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
    width, height = width // 2 * 2, height // 2 * 2
    writer = cv2.VideoWriter(str(output / "desktop.mp4"),
                             cv2.VideoWriter_fourcc(*"mp4v"), 30, (width, height))
    if not writer.isOpened():
        raise RuntimeError("Unable to record the desktop")
    (output / "recorder.ready").touch()
    started = time.monotonic()
    timestamps = []
    written = 0
    while not (output / "recorder.stop").exists() and time.monotonic() - started < 45:
        before = time.monotonic()
        rgb = np.asarray(ImageGrab.grab(bbox=bbox, all_screens=True))[:height, :width]
        elapsed = time.monotonic() - started
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        # Screen grabs can run below 30fps. Preserve real elapsed time instead
        # of silently speeding the startup up in the exported recording.
        target_count = max(written + 1, round(elapsed * 30))
        for _ in range(target_count - written):
            writer.write(bgr)
        timestamps.append({"elapsed": elapsed, "frame": target_count - 1})
        written = target_count
        time.sleep(max(0, 1 / 30 - (time.monotonic() - before)))
    writer.release()
    (output / "desktop-timestamps.json").write_text(json.dumps(timestamps), encoding="utf-8")


if __name__ == "__main__":
    main()
