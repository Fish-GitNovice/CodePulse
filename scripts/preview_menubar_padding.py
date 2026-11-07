"""菜单栏「选中底色」左右留白的验收截图（深浅两档）。

产物落 `.codepulse/ui-preview/menubar/<theme>-help.png`，并打印量出来的左右缝
（物理像素）。选中项就是侧栏截图里那枚 帮助(H)。

Usage: python scripts/preview_menubar_padding.py
"""
from __future__ import annotations

import sys
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from PIL import Image
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass  # noqa: E402
from _desktop_qa import isolate_desktop_settings  # noqa: E402

OUT = Path(".codepulse/ui-preview/menubar").resolve()
OUT.mkdir(parents=True, exist_ok=True)

sandbox = tempfile.TemporaryDirectory(prefix="codepulse-menubar-preview-")
project = Path(sandbox.name) / "CodePulse"
project.mkdir()
(project / "README.md").write_text("# CodePulse\n", encoding="utf-8")

app = QApplication([])
app.setStyle("Fusion")
app.setQuitOnLastWindowClosed(False)


def luminance(color):
    red, green, blue = color
    return 0.299 * red + 0.587 * green + 0.114 * blue


def measure(path: Path):
    """胶囊底色的左右缝（物理像素）：(左, 右, 底色宽)。

    深浅两档都靠「跟底色差多少亮度」认文字：深色档文字更亮、浅色档文字更暗，
    用固定阈值会在浅色档把整块底色都算成文字。
    """
    image = Image.open(path).convert("RGB")
    pixels = image.load()
    width, height = image.size
    background = pixels[0, 0]
    counts = Counter(pixels[x, y] for y in range(height) for x in range(width))
    pill = max((count, color) for color, count in counts.items() if color != background)[1]
    points = [(x, y) for y in range(height) for x in range(width) if pixels[x, y] == pill]
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
    # 只扫中间的横带：圆角的抗锯齿像素是从背景到底色的过渡色，会被当成文字。
    rows = range(top + 5, bottom - 4)
    pill_luminance = luminance(pill)
    ink = [x for x in range(left, right + 1)
           if any(abs(luminance(pixels[x, y]) - pill_luminance) > 60 for y in rows)]
    return min(ink) - left, right - max(ink), right - left + 1


for mode in ("dark", "light"):
    isolate_desktop_settings(theme=mode, copy_current=False,
                             directory=Path(sandbox.name) / f"profile-{mode}")
    desktop_glass.load = lambda _: SimpleNamespace(providers=[
        SimpleNamespace(name="deepseek", model="deepseek-chat")])
    window = desktop_glass.SilverDesktopApp(project)
    window.resize(1280, 860)
    window.show()
    window.apply_theme(mode)
    for _ in range(8):
        app.processEvents()

    bar = window.window_bar.menus
    bar.setActiveAction(window.window_bar.help_menu.menuAction())
    for _ in range(6):
        app.processEvents()

    target = OUT / f"{mode}-help.png"
    # 抓不透明的命令栏再裁出菜单条：菜单条自己的背景是透明的，直接抓它
    # 存成 PNG 会带 alpha，量颜色时整条都会被当成「同一种底色」。
    pixmap = window.window_bar.grab()
    dpr = pixmap.devicePixelRatio()
    geometry = bar.geometry()
    pixmap.copy(int(geometry.x() * dpr), int(geometry.y() * dpr),
                int(geometry.width() * dpr), int(geometry.height() * dpr)).save(str(target))
    left, right, width = measure(target)
    pad_left, pad_right = window.window_bar._menu_item_padding()
    print(f"{mode}: padding=({pad_left},{pad_right}) 底色宽={width} 左缝={left} 右缝={right}"
          f" 差={left - right:+d}  -> {target}", flush=True)

    window.close()
    window.deleteLater()
    app.processEvents()
