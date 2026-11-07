"""侧栏底部（会话区 / 分隔线 / 账号胶囊）验收截图。

Usage: PREVIEW_THEME=dark|light python scripts/preview_sidebar_footer.py
产物落 `.codepulse/ui-preview/sidebar-footer/<theme>.png`。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QRect, QTimer
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).parent))
from codepulse.desktop import desktop_glass  # noqa: E402
from _desktop_qa import isolate_desktop_settings  # noqa: E402

MODE = next((x for x in sys.argv if x in {"light", "dark"}), "dark")
OUT = Path(".codepulse/ui-preview/sidebar-footer").resolve()
OUT.mkdir(parents=True, exist_ok=True)

sandbox = tempfile.TemporaryDirectory(prefix="codepulse-sidebar-preview-")
project = Path(sandbox.name) / "CodePulse"
project.mkdir()
(project / "README.md").write_text("# CodePulse\n", encoding="utf-8")

isolate_desktop_settings(theme=MODE, copy_current=False,
                         directory=Path(sandbox.name) / "profile")
app = QApplication([])
app.setStyle("Fusion")
app.setQuitOnLastWindowClosed(False)
desktop_glass.load = lambda _: SimpleNamespace(providers=[
    SimpleNamespace(name="deepseek", model="deepseek-chat")])
w = desktop_glass.SilverDesktopApp(project)
w.resize(1280, 860)
w.show()
w.activateWindow()


def capture():
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest

    side = w.navigation_sidebar
    height = 190
    top = side.height() - height
    origin = side.mapTo(w, side.rect().topLeft())

    def snap(name):
        target = OUT / f"{MODE}-{name}.png"
        w.grab(QRect(origin.x(), origin.y() + top, side.width(), height)).save(str(target))
        print(target, flush=True)

    snap("rest")
    # 悬停态：先试着真移指针；离屏/无焦点环境下 Enter 事件可能不派发，
    # 再直接顶掉 underMouse 判定，保证截到同一套 paint 路径。
    chip = w.sidebar_navigation.account_chip
    QTest.mouseMove(chip, QPoint(chip.width() // 2, chip.height() // 2))
    QTest.qWait(150)
    if not chip.underMouse():
        chip.underMouse = lambda: True
    chip.update()
    app.processEvents()
    snap("hover")
    w.close()
    app.quit()


QTimer.singleShot(600, capture)
app.exec()
