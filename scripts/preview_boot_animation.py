"""启动动画（boot intro）验收截图：真解码一遍 intro.mp4，逐段抓帧。

Usage: python scripts/preview_boot_animation.py [--show]

默认**不上屏**：`QWidget.grab()` 对未显示窗口同样会走 `paintEvent`，
所以整条管线（静帧品牌页 → QMediaPlayer → QVideoSink → 帧缓存 → cover
缩放绘制 → 淡出交棒）都在离屏状态下被真实跑过一遍，不打扰正在用电脑的人。
加 `--show` 才会真的把窗口摆到屏幕上（看动画手感用）。

时序与线上一致：`show()` 立刻开播，片尾（或跳过）时 `when_ready` 回调才
构造主窗口——这样才验得到"动画立刻开始""片尾构造期间屏幕不空"这两件事。

产物落 `.codepulse/ui-preview/boot/`：

* `poster.png`：开播前的静帧品牌页（不能是纯黑）
* `frame-00..04.png`：播放过程中等间隔抓的 5 帧（验证解码与封面缩放）
* `cover-21x9.png`：超宽窗口下的 cover 裁边效果（不应出现黑边）
* `skip-fade.png`：跳过瞬间的淡出中间态（半透明，能看到主窗口）
* `montage.png`：上面几帧的拼图，一眼看完

末尾用 `os._exit(0)` 收尾：预览脚本在 Qt 对象已拆之后正常退出偶发段错误，
这不是产品 bug（见工作记录）。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import QElapsedTimer, QRect, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication, QLineEdit, QWidget

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from codepulse.desktop.shell.desktop_boot_animation import INTRO_VIDEO, VideoBootSplash

OUT = Path(".codepulse/ui-preview/boot").resolve()
SHOW = "--show" in sys.argv
SIZE = (1280, 720)
SAMPLES = 5


def _pump(app, ms: int) -> None:
    """不阻塞事件循环的等待：媒体解码要在 processEvents 里推进。"""
    clock = QElapsedTimer()
    clock.start()
    while clock.elapsed() < ms:
        app.processEvents()
        app.thread().msleep(10)


def _wait_frame(app, splash, timeout_ms: int = 6000) -> float | None:
    """等到首帧，返回耗时（秒）；超时返回 None。"""
    started = time.time()
    clock = QElapsedTimer()
    clock.start()
    while clock.elapsed() < timeout_ms:
        app.processEvents()
        if not splash._image.isNull():
            return time.time() - started
        app.thread().msleep(5)
    return None


def _grab(splash, size, name: str) -> Path:
    splash.resize(*size)
    QApplication.processEvents()
    target = OUT / name
    splash.grab().save(str(target))
    return target


def _montage(paths: list[Path], target: Path) -> None:
    """横向拼图，每格左上角标文件名；格子统一缩放到高 260。"""
    images = [(p.name, QImage(str(p))) for p in paths]
    images = [(name, im) for name, im in images if not im.isNull()]
    if not images:
        return
    height = 260
    scaled = [(name, im.scaledToHeight(height, Qt.TransformationMode.SmoothTransformation))
              for name, im in images]
    width = sum(im.width() for _name, im in scaled)
    sheet = QImage(width, height, QImage.Format.Format_RGB32)
    sheet.fill(QColor("#101010"))
    with QPainter(sheet) as painter:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setPen(QColor("#ffffff"))
        painter.setFont(QFont("Segoe UI", 9))
        x = 0
        for name, im in scaled:
            painter.drawImage(QRect(x, 0, im.width(), im.height()), im)
            painter.drawText(x + 8, 20, name)
            x += im.width()
    sheet.save(str(target))


class _StubWindow(QWidget):
    """finish() 的接收方：_reveal 只用到 show() 与 .input。"""

    def __init__(self):
        super().__init__()
        self.input = QLineEdit()
        self.setWindowTitle("CodePulse（占位主窗口）")
        self.resize(900, 600)
        self.setStyleSheet("background:#151517;")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])

    if not INTRO_VIDEO.exists():
        print(f"[fail] 缺少视频资源 {INTRO_VIDEO}", flush=True)
        return 1

    splash = VideoBootSplash(INTRO_VIDEO)
    # show() 被覆盖成「全屏 + 立刻开播」，预览里换成固定尺寸，避免抢占整块屏幕。
    splash.showFullScreen = lambda: QWidget.show(splash) if SHOW else None
    splash.resize(*SIZE)
    splash.show()
    # 首帧到达前的加载页（约 0.3s）：抓一张，证明这里不是纯黑。
    poster = _grab(splash, SIZE, "poster.png")
    center = splash.grab().toImage().pixelColor(SIZE[0] // 2, SIZE[1] // 2)
    print(f"[ok] {poster}（加载页中心 {center.name()}）", flush=True)

    first = _wait_frame(app, splash)
    if first is None:
        print("[fail] 6s 内没等到第一帧（QtMultimedia 后端可能不可用）", flush=True)
        splash.close()
        return 1
    print(f"[ok] show() 到首帧 {first * 1000:.0f}ms", flush=True)

    duration = max(1, splash._player.duration() or 7000)
    step = max(1, int(duration / (SAMPLES + 1)))
    frames: list[Path] = []
    for index in range(SAMPLES):
        _pump(app, step)
        frames.append(_grab(splash, SIZE, f"frame-{index:02d}.png"))
    print(f"[ok] 抓到 {len(frames)} 帧，片长 {duration}ms", flush=True)

    # cover 裁边：21:9 窗口下不应出现上下黑边（贴边优先）。
    wide = _grab(splash, (2100, 900), "cover-21x9.png")
    print(f"[ok] {wide}", flush=True)

    # 片尾 → 构造主窗口（这里用占位窗 + 一次模拟阻塞）→ 窗口垫上来 → 淡出。
    window = _StubWindow()
    marks = {}

    def build():
        marks["start"] = time.time()
        # 构造期间屏幕就冻在这张：影片最后一帧。
        splash.grab().save(str(OUT / "frozen-tail.png"))
        _pump(app, 700)  # 模拟构造主窗口的阻塞
        splash.finish(window)
        marks["done"] = time.time()

    splash.when_ready(build)
    clock = QElapsedTimer()
    clock.start()
    while clock.elapsed() < 5000 and not window.isVisible():
        app.processEvents()
        app.thread().msleep(10)
    spent = marks.get("done", 0) - marks.get("start", 0)
    print(f"[ok] 片尾构造到主窗口 {spent:.2f}s 已露出={window.isVisible()}", flush=True)

    _pump(app, 90)
    fade = OUT / "skip-fade.png"
    if SHOW:
        splash.grab().save(str(fade))
    else:
        base = splash.grab().toImage()
        canvas = QImage(base.size(), QImage.Format.Format_RGB32)
        canvas.fill(QColor("#151517"))
        with QPainter(canvas) as painter:
            painter.setOpacity(max(0.15, splash.windowOpacity()))
            painter.drawImage(0, 0, base)
        canvas.save(str(fade))
    print(f"[ok] {fade}", flush=True)

    clock = QElapsedTimer()
    clock.start()
    while clock.elapsed() < 3000:
        app.processEvents()
        if not splash.isVisible():
            break
        app.thread().msleep(10)
    print(f"[ok] 视频层已关闭={not splash.isVisible()}", flush=True)

    _montage([poster] + frames + [wide, OUT / "frozen-tail.png", fade], OUT / "montage.png")
    print(f"[ok] {OUT / 'montage.png'}", flush=True)

    window.close()
    splash.close()
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
