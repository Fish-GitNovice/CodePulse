"""「大肥鱼」伙伴动画验收：把关键姿态/主题/尺寸排成一张图。

Usage: python scripts/preview_mascot.py

产物落 `.codepulse/ui-preview/mascot/`：

* `sheet.png`：深色/浅色 × 睁眼/半闭/闭眼/腮红，一眼看完整套表情
* `motions.png`：每个动作取一帧（入场、浮、摆尾、跳、压扁、吐泡、歪头）
* `size.png`：64 / 96 / 128 / 192 四档，看缩放是否清晰

用 `os._exit(0)` 收尾：Qt 对象拆掉之后再正常退出偶发段错误。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.shell.desktop_mascot import ENTER_MS, MOTIONS, MascotView

OUT = Path(".codepulse/ui-preview/mascot").resolve()
PAD = 18


def _shot(widget: MascotView, background: str) -> QImage:
    """把伙伴画到指定底色上（真实界面里底色来自主题画布）。"""
    size = widget.width() + PAD * 2
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor(background))
    painter = QPainter(image)
    painter.drawPixmap(PAD, PAD, widget.grab())
    painter.end()
    return image


def _label(image: QImage, text: str) -> QImage:
    painter = QPainter(image)
    painter.setPen(QColor("#9aa0aa"))
    painter.setFont(QFont("Segoe UI", 9))
    painter.drawText(QRect(6, 2, image.width() - 12, 16), Qt.AlignmentFlag.AlignLeft, text)
    painter.end()
    return image


def _row(images: list[QImage]) -> QImage:
    width = sum(image.width() for image in images)
    height = max(image.height() for image in images)
    sheet = QImage(width, height, QImage.Format.Format_RGB32)
    sheet.fill(QColor("#0b0b0d"))
    painter = QPainter(sheet)
    x = 0
    for image in images:
        painter.drawImage(x, 0, image)
        x += image.width()
    painter.end()
    return sheet


def _stack(rows: list[QImage]) -> QImage:
    width = max(row.width() for row in rows)
    height = sum(row.height() for row in rows)
    sheet = QImage(width, height, QImage.Format.Format_RGB32)
    sheet.fill(QColor("#0b0b0d"))
    painter = QPainter(sheet)
    y = 0
    for row in rows:
        painter.drawImage(0, y, row)
        y += row.height()
    painter.end()
    return sheet


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])

    # ---- 表情表：深/浅主题 × 睁眼程度 ---------------------------------
    rows = []
    for mode in (theme.DARK, theme.LIGHT):
        theme.set_theme(mode)
        background = theme.token("canvas")
        images = []
        for openness, name in ((1.0, "睁眼"), (0.55, "半闭"), (0.0, "闭眼"), (1.0, "腮红")):
            mascot = MascotView(size=120)
            mascot._eye_open = openness
            if name == "腮红":
                mascot._pose = dict(mascot._pose, dy=-6)
            images.append(_label(_shot(mascot, background), f"{mode} · {name}"))
            mascot.close()
        rows.append(_row(images))
    _stack(rows).save(str(OUT / "sheet.png"))
    print(f"[ok] {OUT / 'sheet.png'}", flush=True)

    # ---- 动作表：每个动作取中间一帧 ------------------------------------
    theme.set_theme(theme.DARK)
    background = theme.token("canvas")
    frames = []
    for name, duration in (("enter", ENTER_MS), *MOTIONS.items()):
        mascot = MascotView(size=120, seed=7)
        t = 0.45 if name != "enter" else 0.6
        mascot._pose = mascot._pose_for(name, t)
        mascot._eye_open = 0.35 if name == "enter" else 1.0
        if name == "bubble":
            mascot._bubbles = [[0.25, 0.82], [0.40, 1.0], [0.55, 1.15]]
        frames.append(_label(_shot(mascot, background), f"{name} {duration}ms"))
        mascot.close()
    _row(frames).save(str(OUT / "motions.png"))
    print(f"[ok] {OUT / 'motions.png'}", flush=True)

    # ---- 尺寸表 --------------------------------------------------------
    sizes = []
    for side in (64, 96, 128, 192):
        mascot = MascotView(size=side)
        sizes.append(_label(_shot(mascot, background), f"{side}px"))
        mascot.close()
    _row(sizes).save(str(OUT / "size.png"))
    print(f"[ok] {OUT / 'size.png'}", flush=True)
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
