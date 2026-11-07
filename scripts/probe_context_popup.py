"""探针：还原上下文圆环悬停气泡的位置、文案与材质（离屏，不碰真实数据）。

    .venv/Scripts/python.exe scripts/probe_context_popup.py
    PROBE_GLASS=1 .venv/Scripts/python.exe scripts/probe_context_popup.py   # 透明壁纸档

打印：圆环可见外沿、气泡边框矩形、三角尖端、间距，以及 used=0 / used>0 两种文案。
`PROBE_GLASS=1` 时切到动态壁纸主题（有图就铺图），用来肉眼比对气泡是不是玻璃底。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

GLASS = os.environ.get("PROBE_GLASS") == "1"
DARK = os.environ.get("PROBE_DARK") == "1"
# 透明档要身后有东西才看得出"是不是玻璃"，没有壁纸就退化成纯染色。
WALLPAPER = next((p for p in (ROOT / "output").rglob("*.jpg")), None)


def main() -> int:
    suffix = "-glass" if GLASS else ""
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "output/ctx-popup")
    out.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="codepulse-probe-"))
    os.environ["CODEPULSE_HOME"] = str(home)

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")

    from codepulse.desktop import desktop_glass
    from codepulse.desktop.theme import desktop_theme as theme

    desktop_glass.load = lambda _p: SimpleNamespace(
        providers=[SimpleNamespace(name="local", model="deepseek-v4.1-flash-1017")]
    )
    project = home / "project"
    project.mkdir(parents=True, exist_ok=True)
    window = desktop_glass.SilverDesktopApp(project)
    window.user_config_path = home / "config.yaml"
    window.resize(1080, 760)
    window.show()
    app.processEvents()
    if GLASS:
        # 必须排在 show() 之后：窗口显示时会按 preferences 重新应用主题，
        # 之前设的档位会被它冲掉。
        from PySide6.QtGui import QPixmap

        theme.set_theme("dark" if DARK else "light")
        theme.set_animation_theme(True)
        window._wallpaper_effects_active = True
        if WALLPAPER is not None:
            window.background_image_path = str(WALLPAPER)
            window._background_pixmap = QPixmap(str(WALLPAPER))
            window.update()
            print(f"壁纸: {WALLPAPER}")
        print(f"主题: {theme.current()} / 透明档 {theme.animation_enabled()}")
    app.processEvents()

    ring = window.context_ring
    for used in (0, 15_400):
        if used:
            window.conversation.update_usage(used)
        ring.show_popup()
        app.processEvents()
        popup = ring.popup
        popup.repaint()
        app.processEvents()
        origin = popup.mapTo(window, popup.rect().topLeft())
        tip_y = origin.y() + popup.height()
        ring_origin = ring.mapTo(window, ring.rect().topLeft())
        rect, stroke = ring._ring_geometry()
        circle_top = ring_origin.y() + rect.top() - stroke / 2
        print(f"used={used}")
        print(f"  文案: {popup.usage.text()!r}")
        print(f"  气泡几何: x={origin.x()} y={origin.y()} w={popup.width()} h={popup.height()}")
        print(f"  尖端 y={tip_y}  圆环可见上沿 y={circle_top:.1f}  空隙={circle_top - tip_y:.1f}")
        print(f"  圆环可见圆心 x={ring_origin.x() + rect.center().x():.1f}  尖端 x={origin.x() + popup._tip_x:.1f}")
        image = window.grab()
        left = max(0, min(origin.x(), ring_origin.x()) - 30)
        top = max(0, origin.y() - 12)
        right = min(image.width(), origin.x() + popup.width() + 30)
        bottom = min(image.height(), ring_origin.y() + ring.height() + 24)
        image.copy(left, top, right - left, bottom - top).save(str(out / f"popup{'-glass' if GLASS else ''}-{used}.png"))
        print(f"  截图: {out / f'popup{suffix}-{used}.png'}")
        ring.hide_popup()
    # 不显式收尾的话，解释器退出时 shell 的焦点回调会拿到已析构的窗口并抛
    # RuntimeError（libshiboken: Internal C++ object already deleted）。
    window.close()
    window.deleteLater()
    app.processEvents()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
