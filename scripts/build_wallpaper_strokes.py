"""Trace the bundled clean line art once; runtime needs only Qt and JSON."""
import json
from pathlib import Path

import cv2

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src" / "codepulse" / "assets" / "wallpapers"


def main():
    source = cv2.imread(str(ASSETS / "whale-fantasy-wireframe.png"))
    gray = cv2.cvtColor(source, cv2.COLOR_BGR2GRAY)
    contours, _ = cv2.findContours((gray > 40).astype("uint8") * 255,
                                    cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contours = sorted((c for c in contours if cv2.arcLength(c, False) > 40),
                      key=lambda c: cv2.arcLength(c, False), reverse=True)
    paths = [cv2.approxPolyDP(contour, .8, False).reshape(-1, 2).tolist()
             for contour in contours]
    target = ASSETS / "whale-fantasy-strokes.json"
    target.write_text(json.dumps({"size": [source.shape[1], source.shape[0]], "paths": paths},
                                 separators=(",", ":")), encoding="utf-8")
    print(target)


def build_atlas():
    """Bake contour clipping once instead of rasterizing it on every startup."""
    import sys
    import io
    from PIL import Image
    sys.path.insert(0, str(ROOT / "src"))
    from PySide6.QtCore import QBuffer, QIODevice, QRectF
    from PySide6.QtGui import QColor, QImage, QPainter
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.theme.desktop_wallpaper_reveal import WallpaperReveal, paint_wallpaper_shade

    _app = QApplication.instance() or QApplication([])
    reveal = WallpaperReveal()
    source = reveal._poster
    width, height = source.width(), source.height()
    frames, columns = 48, 2
    atlas = Image.new("RGB", (width * columns, height * (frames // columns)), "#030610")
    for index in range(frames):
        progress = index / (frames - 1)
        image = QImage(width, height, QImage.Format.Format_RGB32)
        image.fill(QColor("#030610"))
        painter = QPainter(image)
        if progress > 0:
            painter.save()
            painter.setClipPath(reveal._line_clip(progress))
            painter.drawImage(0, 0, source)
            paint_wallpaper_shade(painter, image.rect())
            painter.restore()
            tail = max(0, (progress - .85) / .15)
            if tail > 0:
                full = source.convertToFormat(QImage.Format.Format_RGB32)
                grade = QPainter(full)
                paint_wallpaper_shade(grade, full.rect())
                grade.end()
                painter.setOpacity(tail * tail * (3 - 2 * tail))
                painter.drawImage(QRectF(image.rect()), full)
        painter.end()
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        frame = Image.open(io.BytesIO(bytes(buffer.data()))).convert("RGB")
        atlas.paste(frame, (index % columns * width, index // columns * height))
    # Indexed color keeps 48 source-resolution frames at ~68MB decoded rather
    # than 270MB. The drawing uses a single blue glow palette.
    atlas = atlas.quantize(colors=256, dither=Image.Dither.NONE)
    for index in range(6):
        # Small sheets stay below Qt's image-reader allocation guard, which
        # estimates decoded memory at 32bpp even for an indexed PNG.
        atlas.crop((0, index * height * 4, width * 2, (index + 1) * height * 4)).save(
            ASSETS / f"whale-fantasy-draw-{index}.png", optimize=True)
    reveal.close()
    print("Wrote six eight-frame drawing sheets")


if __name__ == "__main__":
    main()
    build_atlas()
