"""窗口控制按钮（− □ ×）字形上下留白的验收截图（深浅两档）。

产物落 `.codepulse/ui-preview/caption/<theme>-caption.png`（三枚按钮的拼条），
并打印每枚字形墨迹的上/下留白（物理像素）与三枚墨迹的中线。

2026-11-02 用户截图报「上下留白不一样」：样式表按 Qt 行盒居中排字，
−/□/× 的墨迹悬在数学中线附近、比行盒小一圈，字形整体偏下。

Usage: python scripts/preview_window_caption.py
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
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass  # noqa: E402
from _desktop_qa import isolate_desktop_settings  # noqa: E402

OUT = Path(".codepulse/ui-preview/caption").resolve()
OUT.mkdir(parents=True, exist_ok=True)

sandbox = tempfile.TemporaryDirectory(prefix="codepulse-caption-preview-")
project = Path(sandbox.name) / "CodePulse"
project.mkdir()
(project / "README.md").write_text("# CodePulse\n", encoding="utf-8")

app = QApplication([])
app.setStyle("Fusion")
app.setQuitOnLastWindowClosed(False)


def luminance(color):
    red, green, blue = color[:3]
    return 0.299 * red + 0.587 * green + 0.114 * blue


def measure_glyph(image):
    """量一枚按钮裁图（QImage）里字形墨迹的上下留白（物理像素）。

    底色取众数；墨迹 = 与底色亮度差 > 40 的像素。只扫中间 50% 列，
    避开按钮四角（贴窗角的按钮裁图会带进圆角抗锯齿）。返回
    (top_gap, bottom_gap, ink_h, ink_center)。±1 设备像素的 AA 边缘
    会进来，但对称、可容忍。
    """
    width, height = image.width(), image.height()
    x0, x1 = width // 4, (3 * width) // 4

    def rgb(x, y):
        return image.pixelColor(x, y).getRgb()[:3]

    counts = Counter(rgb(x, y) for y in range(height) for x in range(x0, x1 + 1))
    background = counts.most_common(1)[0][0]
    base = luminance(background)
    ys = [y for y in range(height)
          if any(abs(luminance(rgb(x, y)) - base) > 40 for x in range(x0, x1 + 1))]
    top, bottom = min(ys), max(ys)
    return top, height - 1 - bottom, bottom - top + 1, (top + bottom) / 2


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

    bar = window.window_bar
    strip = bar.grab()
    dpr = strip.devicePixelRatio()

    crops = []
    lines = [f"{mode}: dpr={dpr}"]
    centers = []
    for label, button in (("minus", window.min_button),
                          ("square", window.max_button),
                          ("cross", window.close_button)):
        pos = button.mapTo(bar, QPoint(0, 0))
        x = int(pos.x() * dpr)
        y = int(pos.y() * dpr)
        w = int(button.width() * dpr)
        h = int(button.height() * dpr)
        crop = strip.copy(x, y, w, h)
        crops.append(crop)
        top, bottom, ink_h, center = measure_glyph(crop.toImage())
        centers.append(center)
        lines.append(f"  {label:7s} btn={w}x{h} 上={top} 下={bottom} 差={top - bottom:+d}"
                     f" 墨迹高={ink_h} 中线={center}")
    spread = max(centers) - min(centers)
    lines.append(f"  三枚墨迹中线极差={spread:.1f} 物理像素")

    target = OUT / f"{mode}-caption.png"
    gap = 8
    width = sum(c.width() for c in crops) + gap * (len(crops) - 1)
    height = max(c.height() for c in crops)
    strip_out = Image.new("RGB", (width, height), (0, 0, 0))
    left = 0
    for crop in crops:
        tile = OUT / f"{mode}-tile.png"
        crop.save(str(tile))
        strip_out.paste(Image.open(tile).convert("RGB"), (left, 0))
        left += crop.width() + gap
    tile.unlink(missing_ok=True)
    strip_out.save(target)
    lines.append(f"  -> {target}")
    print("\n".join(lines), flush=True)

    window.close()
    window.deleteLater()
    app.processEvents()
