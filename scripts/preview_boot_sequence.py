"""启动序列逐帧验收：把六幕的关键帧按时间点抓成一张长图。

Usage:
    .venv/Scripts/python scripts/preview_boot_sequence.py
    .venv/Scripts/python scripts/preview_boot_sequence.py --theme dark
    .venv/Scripts/python scripts/preview_boot_sequence.py --sheet   # 一张长图

产物落 `.codepulse/ui-preview/boot/`：

* `frames/NN-<label>.png`：每个采样点一张原尺寸帧
* `sheet-<theme>.png`：缩到 640 宽后竖排的长图，一眼看完整条时间线

**不显示窗口**：`WA_DontShowOnScreen` + `grab()`，不抢用户屏幕。
收尾 `os._exit(0)`：Qt 对象拆掉之后再正常退出偶发段错误。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QImage, QPainter  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from codepulse.desktop.shell.desktop_boot_sequence import BootCopy, BootSequence  # noqa: E402

OUT = ROOT / ".codepulse" / "ui-preview" / "boot"
WIDTH, HEIGHT = 1440, 900

# (毫秒, 标签, 是否在这一帧前按下确认)。时间点按 1× 速度算；采样用 qWait 真跑
# 时间线，所以是真的逐帧渲染。第 1、2 步要等用户确认，这里用 `_action_done`
# 模拟按键——比把 require_interaction 关掉更接近真机。
SAMPLES = [
    (600, "01-black", False),
    (1500, "02-brand-in", False),
    (2600, "03-sweep", False),
    (3200, "04-wash", False),
    (3900, "05-plate-in", False),
    (4700, "06-step1-waiting", False),
    (5200, "07-step1-confirmed", True),
    (6000, "08-step2-waiting", False),
    (6600, "09-step3", True),
    (7900, "10-step4-hex", False),
    (9200, "11-step5-reticle", False),
    (10600, "12-welcome", False),
    (11300, "13-glitch", False),
    (12100, "14-bloom", False),
    (12900, "15-handoff", False),
]


def _label(image: QImage, text: str) -> QImage:
    out = QImage(image.width(), image.height() + 18, QImage.Format.Format_RGB32)
    out.fill(QColor("#101013"))
    painter = QPainter(out)
    painter.drawImage(0, 18, image)
    painter.setPen(QColor("#8b9099"))
    painter.setFont(QFont("Consolas", 9))
    painter.drawText(QRect(6, 1, out.width() - 12, 16), Qt.AlignmentFlag.AlignLeft, text)
    painter.end()
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--theme", choices=["light", "dark"], default="light")
    parser.add_argument("--sheet", action="store_true", help="额外拼一张竖排长图")
    args = parser.parse_args()

    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    frames_dir = OUT / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    splash = BootSequence(BootCopy(identity="OPERATOR"), speed=1.0, dark=args.theme == "dark")
    splash.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    splash.resize(WIDTH, HEIGHT)
    splash.show()

    elapsed = 0
    shots = []
    for at, label, press in SAMPLES:
        QTest.qWait(max(0, at - elapsed))
        elapsed = at
        if press:
            splash._action_done = True
            QTest.qWait(120)
            elapsed += 120
        frame = splash.grab().toImage()
        path = frames_dir / f"{label}.png"
        frame.save(str(path))
        print(f"[ok] {path}", flush=True)
        shots.append((at, label, frame))

    if args.sheet:
        scaled = [(at, label, frame.scaledToWidth(640, Qt.TransformationMode.SmoothTransformation))
                  for at, label, frame in shots]
        labelled = [_label(frame, f"{label}  t={at}ms") for at, label, frame in scaled]
        sheet = QImage(640, sum(item.height() for item in labelled), QImage.Format.Format_RGB32)
        sheet.fill(QColor("#101013"))
        painter = QPainter(sheet)
        y = 0
        for item in labelled:
            painter.drawImage(0, y, item)
            y += item.height()
        painter.end()
        target = OUT / f"sheet-{args.theme}.png"
        sheet.save(str(target))
        print(f"[ok] {target}", flush=True)

    splash.close()
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
