"""设置页「壁纸」分区与内置壁纸落位的验收。

Usage:
    .venv/Scripts/python scripts/preview_wallpaper_settings.py

产物落 `.codepulse/ui-preview/wallpaper/`：

* `window-<theme>.png`：整窗——内置壁纸真的压在底层，界面照常透出
* `settings-<theme>.png`：设置页「通用设置」上半屏，看壁纸那两行的排版
* `gallery.png`：内置壁纸缩略图的 1:1 裁切，看有没有被拉伸

只**读**用户设置，项目目录建在沙箱里，不碰真实会话。收尾 `os._exit(0)`：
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
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from _desktop_qa import isolate_desktop_settings  # noqa: E402
from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme  # noqa: E402
from codepulse.config import ProviderConfig  # noqa: E402
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts, text_font  # noqa: E402

OUT = ROOT / ".codepulse" / "ui-preview" / "wallpaper"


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
    parser.add_argument("--height", type=int, default=860)
    args = parser.parse_args()

    sandbox = isolate_desktop_settings(theme="dark", copy_current=False)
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

    page = None
    for mode in (theme.DARK, theme.LIGHT):
        # 设置页的配色在**建页时**定档（`finish_surface` 把浅色模板套一遍），
        # 开着页再切主题不会重排——所以每档都要关掉重开一次，否则两张图
        # 会一模一样，看起来像主题没生效。
        if page is not None:
            page.reject()
            page = None
        # 走窗口的偏好路径而不是 `theme.set_theme`：`_open_settings_now()` 会先
        # `_sync_appearance()` 把**存储里**的主题重新套一遍，直接 set_theme 会被它盖掉。
        from dataclasses import replace
        window._apply_settings(replace(window.preferences, theme=mode), changed_fields={"theme"})
        QTest.qWait(120)
        window._open_settings_now()
        page = window._settings_dialog
        if page is None:
            print(f"[fail] 设置页没建出来：{window.status.text()}", flush=True)
            return 1
        if page.isWindow():
            # 独立窗口档：设置页不嵌进右侧内容区，`window.grab()` 里根本看不到它。
            page.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
            page.resize(1040, 760)
            page.show()
        window._show_settings_category("general")
        QTest.qWait(160)
        gallery = page.findChild(QWidget, "wallpaperGallery")
        builtin = gallery.findChild(QWidget, "settingsWallpaperBuiltin") if gallery else None
        if builtin is not None and not window.background_image_path:
            builtin.click()
            QTest.qWait(600)  # 等交叉叠化走完
        _shot(window, OUT / f"window-{mode}.png")
        _shot(page, OUT / f"settings-{mode}.png")
        if gallery is not None:
            section = gallery.parentWidget()
            while section is not None and section.objectName() != "preferenceSection":
                section = section.parentWidget()
            if section is not None:
                _shot(section, OUT / f"wallpaper-section-{mode}.png")
        if gallery is not None and gallery.isVisible():
            point = gallery.mapTo(page, QPoint())
            _shot(page, OUT / f"gallery-{mode}.png",
                  QRect(max(0, point.x() - 300), max(0, point.y() - 90),
                        min(620, page.width() - max(0, point.x() - 300)),
                        min(190, page.height() - max(0, point.y() - 90))))
            print(f"    gallery at {point.x()},{point.y()} size {gallery.width()}x{gallery.height()}", flush=True)
        else:
            print(f"    gallery hidden in {mode}", flush=True)

    print(f"[info] wallpaper={window.background_image_path} fit={window.background_fit}", flush=True)
    window.close()
    QThreadPool.globalInstance().waitForDone(3000)
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
