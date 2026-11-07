"""「大肥鱼」伙伴在真实窗口里的落位验收。

Usage:
    .venv/Scripts/python scripts/preview_mascot_in_window.py
    .venv/Scripts/python scripts/preview_mascot_in_window.py --width 1600 --height 900

产物落 `.codepulse/ui-preview/mascot/`：

* `window-<theme>.png`：整窗，深/浅各一张
* `corner-<theme>.png`：伙伴所在角落的 1:1 裁切，看细节有没有糊

只**读**用户设置，项目目录也建在沙箱里，不碰真实会话。收尾 `os._exit(0)`：
Qt 对象拆掉之后再正常退出偶发段错误。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from PySide6.QtCore import QPoint, QRect, Qt, QThreadPool  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from _desktop_qa import isolate_desktop_settings  # noqa: E402
from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme  # noqa: E402
from codepulse.config import ProviderConfig  # noqa: E402
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts, text_font  # noqa: E402

OUT = ROOT / ".codepulse" / "ui-preview" / "mascot"


def _stub_config(_path=None, **_kwargs):
    return SimpleNamespace(providers=[
        ProviderConfig(name="local", protocol="openai", api_key="", model="gpt-5.6-sol",
                       context_window=300_000)])


def _shot(window, path: Path, region: QRect | None = None) -> None:
    frame = window.grab()
    if region is not None:
        scale = frame.devicePixelRatio()
        frame = frame.copy(QRect(round(region.x() * scale), round(region.y() * scale),
                                 round(region.width() * scale), round(region.height() * scale)))
    frame.save(str(path))
    print(f"[ok] {path}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=820)
    args = parser.parse_args()

    sandbox = isolate_desktop_settings(theme="dark")
    project = sandbox / "CodePulse"
    project.mkdir(parents=True, exist_ok=True)
    desktop_glass.load = _stub_config
    desktop_glass.SilverDesktopApp._restore_project_view = lambda self: None
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    load_bundled_fonts()
    app.setFont(text_font(14))
    window = desktop_glass.SilverDesktopApp(project)
    window.user_config_path = sandbox / "unused-config.yaml"
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(args.width, args.height)
    window.show()
    window._layout_stage()
    QTest.qWait(150)
    window._layout_stage()

    OUT.mkdir(parents=True, exist_ok=True)
    mascot = getattr(window, "mascot", None)
    for mode in (theme.DARK, theme.LIGHT):
        theme.set_theme(mode)
        theme.refresh_widgets(window)
        if mascot is not None:
            mascot.enter()
        QTest.qWait(120)
        _shot(window, OUT / f"window-{mode}.png")
        if mascot is not None and mascot.isVisible():
            point = mascot.mapTo(window, QPoint())
            _shot(window, OUT / f"corner-{mode}.png",
                  QRect(point.x() - 24, point.y() - 24, mascot.width() + 48, mascot.height() + 48))
            print(f"    mascot at {point.x()},{point.y()} size {mascot.width()}x{mascot.height()} "
                  f"stage={window.stage.width()}x{window.stage.height()}", flush=True)
        else:
            print(f"    mascot hidden at {args.width}x{args.height}", flush=True)

    window.close()
    QThreadPool.globalInstance().waitForDone(3000)
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
