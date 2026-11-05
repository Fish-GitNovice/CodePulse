"""Build the quieter wallpaper from the downloaded original (build tools only).

Requires opencv-python and imageio-ffmpeg. Run with the repository's Python.
Keep one continuous source section, framing and 24 fps motion. Internal cuts
change hair/head velocity even when optical flow aligns their positions. The
remaining blink is neither stretched nor blended. A twelve-frame tail dissolve
continues into source frame 168, making the normal 7-second seek seamless.
"""
from __future__ import annotations

import subprocess
from collections import deque
from pathlib import Path

import cv2
import imageio_ffmpeg
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src/codepulse/assets/wallpapers"
SOURCE = ASSETS / "whale-fantasy-loop.mp4"
TARGET = ASSETS / "whale-fantasy-continuous.mp4"
FPS = 24
FRAME_COUNT = 392
TAIL_FRAMES = 12
LOOP_FRAME = 168


def dissolve(first, second, alpha):
    """Align breathing/hair motion before blending, avoiding two eye outlines.

    A plain dissolve blends two different head positions. Optical flow aligns
    those positions at the intermediate time; frame rate and blink speed stay
    unchanged. This is build-time work, with no new runtime dependency/cost.
    """
    if alpha >= 1:
        return second
    height, width = first.shape[:2]
    size = (width // 2, height // 2)
    a = cv2.cvtColor(cv2.resize(first, size), cv2.COLOR_BGR2GRAY)
    b = cv2.cvtColor(cv2.resize(second, size), cv2.COLOR_BGR2GRAY)
    estimator = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    forward = cv2.resize(estimator.calc(a, b, None), (width, height)) * 2
    backward = cv2.resize(estimator.calc(b, a, None), (width, height)) * 2
    x, y = np.meshgrid(np.arange(width, dtype=np.float32), np.arange(height, dtype=np.float32))
    a = cv2.remap(first, x - alpha * forward[:, :, 0], y - alpha * forward[:, :, 1],
                  cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
    b = cv2.remap(second, x - (1 - alpha) * backward[:, :, 0], y - (1 - alpha) * backward[:, :, 1],
                  cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
    return cv2.addWeighted(a, 1 - alpha, b, alpha, 0)


def build():
    cv2.setNumThreads(4)
    capture = cv2.VideoCapture(str(SOURCE))
    if not capture.isOpened():
        raise RuntimeError(f"Cannot decode {SOURCE}")
    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if abs(capture.get(cv2.CAP_PROP_FPS) - FPS) > .001:
        raise ValueError("The cut list requires the original 24 fps source")
    temporary = TARGET.with_suffix(".building.mp4")
    command = [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
               "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}",
               "-r", str(FPS), "-i", "pipe:0", "-an", "-c:v", "libx264",
               "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
               "-g", str(FPS), "-movflags", "+faststart", str(temporary)]
    encoder = subprocess.Popen(command, stdin=subprocess.PIPE)
    tail = deque()
    wrap = []
    count = 0

    def read(index):
        capture.set(cv2.CAP_PROP_POS_FRAMES, index)
        ok, frame = capture.read()
        if not ok:
            raise RuntimeError(f"Missing source frame {index}")
        return frame

    def write(frame):
        nonlocal count
        encoder.stdin.write(frame.tobytes())
        count += 1

    try:
        wrap = [read(i) for i in range(LOOP_FRAME - TAIL_FRAMES, LOOP_FRAME)]
        capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
        for index in range(FRAME_COUNT):
            ok, frame = capture.read()
            if not ok:
                raise RuntimeError(f"Missing source frame {index}")
            tail.append(frame)
            if len(tail) > TAIL_FRAMES:
                write(tail.popleft())
        assert len(tail) == TAIL_FRAMES
        for index, frame in enumerate(tail):
            alpha = (index + 1) / TAIL_FRAMES
            alpha = alpha * alpha * (3 - 2 * alpha)
            write(dissolve(frame, wrap[index], alpha))
        encoder.stdin.close()
        if encoder.wait() != 0:
            raise RuntimeError("Wallpaper encoding failed")
        assert count == FRAME_COUNT
        temporary.replace(TARGET)
        print(f"{TARGET}: {count} frames, {count / FPS:.3f}s; one blink per {(count - LOOP_FRAME) / FPS:.3f}s")
    finally:
        capture.release()
        if encoder.poll() is None:
            encoder.stdin.close()
            encoder.terminate()
            encoder.wait()


if __name__ == "__main__":
    build()
