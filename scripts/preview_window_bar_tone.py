"""窗口最上缘菜单条（window_bar）取色的对比截图（深色档）。

2026-11-03 用户截图报「顶部的这一层太黑了」：`window_bar` 当时是 #111113，
比画布 #141414 和侧栏 #1b1b1c 都暗一档，在窗口上缘压出一条近黑横带。

脚本把几个候选色各渲一遍，取「菜单条 + 下面 60 逻辑像素的内容区」拼成一张
竖排对比图，落到 `.codepulse/ui-preview/window-bar/<candidate>.png`。

Usage: python scripts/preview_window_bar_tone.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from PIL import Image, ImageDraw
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass  # noqa: E402
from codepulse.desktop.theme import desktop_theme as theme  # noqa: E402
from _desktop_qa import isolate_desktop_settings  # noqa: E402

OUT = Path(".codepulse/ui-preview/window-bar").resolve()
OUT.mkdir(parents=True, exist_ok=True)

# 候选：名字 -> window_bar 取色（None = 改前的原值）
CANDIDATES = (
    ("0-before-111113", "#111113"),
    ("1-canvas-141414", "#141414"),
    ("2-mid-18181a", "#18181a"),
    ("3-sidebar-1b1b1c", "#1b1b1c"),
)

sandbox = tempfile.TemporaryDirectory(prefix="codepulse-bar-tone-")
project = Path(sandbox.name) / "CodePulse"
project.mkdir()
(project / "README.md").write_text("# CodePulse\n", encoding="utf-8")

app = QApplication([])
app.setStyle("Fusion")
app.setQuitOnLastWindowClosed(False)

isolate_desktop_settings(theme="dark", copy_current=False,
                         directory=Path(sandbox.name) / "profile")
desktop_glass.load = lambda _: SimpleNamespace(providers=[
    SimpleNamespace(name="deepseek", model="deepseek-chat")])
window = desktop_glass.SilverDesktopApp(project)
window.resize(1280, 860)
window.show()
window.apply_theme("dark")
for _ in range(8):
    app.processEvents()

bar_h = window.window_bar.height()
strip_h = bar_h + 60
tiles = []
for name, color in CANDIDATES:
    theme.DESIGN_TOKENS[theme.DARK]["window_bar"] = color
    window.window_bar.update()
    window.update()
    for _ in range(4):
        app.processEvents()
    shot = window.grab(QRect(0, 0, window.width(), strip_h)).toImage()
    path = OUT / f"{name}.png"
    shot.save(str(path))
    tiles.append((name, color, Image.open(path).convert("RGB")))
    print(f"{name}: window_bar={color} -> {path}", flush=True)

# 竖排拼图：每档上面压一条 18px 的说明条（浅底黑字，避免被误读成界面）。
label_h = 20
gap = 10
width = max(tile.width for _, _, tile in tiles)
height = len(tiles) * (label_h + strip_h) + (len(tiles) - 1) * gap
sheet = Image.new("RGB", (width, height), (255, 255, 255))
draw = ImageDraw.Draw(sheet)
top = 0
for name, color, tile in tiles:
    draw.rectangle([0, top, width, top + label_h - 1], fill=(255, 255, 255))
    draw.text((8, top + 4), f"{name}   window_bar={color}", fill=(20, 20, 20))
    top += label_h
    sheet.paste(tile, (0, top))
    top += strip_h + gap

sheet_path = OUT / "compare.png"
sheet.save(str(sheet_path))
print(f"-> {sheet_path}", flush=True)

window.close()
window.deleteLater()
app.processEvents()
