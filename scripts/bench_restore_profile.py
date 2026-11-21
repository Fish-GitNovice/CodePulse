"""restore_batch 路径的独立 cProfile：找出每条消息 ~23ms 花在哪。

复用 bench_desktop 的环境（离屏、隔离 home），只压 restore 段并打印热点，
与 scripts/bench_desktop.py 的口径保持一致。
"""
from __future__ import annotations

import cProfile
import os
import pstats
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

home = Path(tempfile.mkdtemp(prefix="codepulse-bench-"))
os.environ["CODEPULSE_HOME"] = str(home)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])
app.setStyle("Fusion")

from codepulse.desktop import desktop_glass

project = Path(tempfile.mkdtemp(prefix="codepulse-proj-"))
providers = [SimpleNamespace(name="local", model="bench-model")]
desktop_glass.load = lambda _path: SimpleNamespace(providers=providers)

build_t = time.perf_counter()
window = desktop_glass.SilverDesktopApp(project)
window.user_config_path = home / "config.yaml"
print(f"window_build_ms {round((time.perf_counter() - build_t) * 1000, 1)}")

transcript = window.transcript
profiler = cProfile.Profile()
profiler.enable()
restore_t = time.perf_counter()
with transcript.restore_batch():
    for i in range(300):
        transcript.start_message("user", f"第 {i} 条消息，用来压滚动区的行距与高度缓存。")
app.processEvents()
print(f"restore_300_ms {round((time.perf_counter() - restore_t) * 1000, 1)}")
profiler.disable()

stats = pstats.Stats(profiler)
print(f"restore_300 total (profiled, inflated): {stats.total_tt:.2f}s")
stats.sort_stats("cumulative").print_stats(22)
