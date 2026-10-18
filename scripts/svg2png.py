# -*- coding: utf-8 -*-
"""预览专用：给 Textual 导出的 SVG 打两处补丁后用无头 Edge 截成 PNG。

1. font-family 换成含 CJK 的回退栈（Textual 只写 DejaVu，中文会变豆腐块）；
2. textLength 元素补 lengthAdjust="spacingAndGlyphs"（否则字距被拉伸错位）。
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PREVIEW = ROOT / ".codepulse" / "ui-preview"
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if not Path(EDGE).exists():
    EDGE = r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"

FONTS = "'Cascadia Code','JetBrains Mono',Consolas,'Microsoft YaHei UI',monospace"


def patch(svg_path: Path) -> Path:
    text = svg_path.read_text(encoding="utf-8")
    text = re.sub(r'font-family="[^"]*"', f'font-family="{FONTS}"', text)
    text = re.sub(r'textLength="(\d+)"(?! lengthAdjust)', r'textLength="\1" lengthAdjust="spacingAndGlyphs"', text)
    out = svg_path.with_suffix(".patched.svg")
    out.write_text(text, encoding="utf-8")
    return out


def convert(svg_path: Path) -> Path:
    src = patch(svg_path)
    m = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"', src.read_text(encoding="utf-8"))
    w, h = (int(float(m.group(1))), int(float(m.group(2)))) if m else (1360, 929)
    png = svg_path.with_suffix(".png")
    subprocess.run([EDGE, "--headless=new", "--disable-gpu", "--default-background-color=00000000",
                    f"--window-size={w},{h}", f"--screenshot={png}", src.as_uri()],
                   check=True, capture_output=True, timeout=60)
    _crop_titlebar(png)
    return png


def _crop_titlebar(png: Path) -> None:
    """裁掉 Textual 导出自带的 macOS 标题栏（红绿灯 + 奶油色横条）。"""
    from PIL import Image
    im = Image.open(png).convert("RGB")
    w, h = im.size
    last_pink = -1
    for y in range(h):
        row = [im.getpixel((x, y)) for x in range(0, w, 8)]
        pink = sum(1 for r, g, b in row if r > 220 and g > 180 and 180 < b < 245)
        if pink >= len(row) * 0.3:
            last_pink = y
    if last_pink >= 0:
        im.crop((0, last_pink + 1, w, h)).save(png)


if __name__ == "__main__":
    for name in sys.argv[1:]:
        path = PREVIEW / name
        print("->", convert(path))
