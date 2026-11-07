"""离屏渲染「后台任务」胶囊与面板，验证显示效果（不进主窗口）。

用法：python scripts/preview_background_pill.py [输出目录]
产出 pill.png（收起态）与 panel.png（展开态）。
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__))

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_typography as typography

typography.configure_high_dpi()
app = QApplication.instance() or QApplication(sys.argv)
app.setStyle("Fusion")

from codepulse.desktop.theme import desktop_theme as theme

theme.set_theme("dark", app=app)

from codepulse.background import background_hub, scope_key

hub = background_hub()
hub.start("ping -n 600 127.0.0.1", description="npm run build",
          scope=scope_key("demo-project", "session-1"))


class DummyWindow(QObject):
    project = "demo-project"
    session_id = "session-1"

    def _set_status(self, *_a, **_k) -> None:
        pass

    def _schedule_compose_relayout(self) -> None:
        pass


from codepulse.desktop.shell.desktop_background_tasks import BackgroundTaskBoard, BackgroundTaskCapsule

board = BackgroundTaskBoard(DummyWindow())
capsule = BackgroundTaskCapsule(board)
board.refresh()

# 放进带边距的托板再抓，避免 Maximum 尺寸策略把胶囊缩成只有图标。
holder = QWidget()
holder.setStyleSheet("background:#161616;")
holder_layout = QVBoxLayout(holder)
holder_layout.setContentsMargins(24, 24, 24, 24)
holder_layout.addWidget(capsule)
holder_layout.addStretch(1)
holder.resize(360, 120)
app.processEvents()
holder.grab().save(os.path.join(OUT, "pill.png"))

capsule.toggle()  # 展开面板
holder.resize(360, 260)
app.processEvents()
holder.grab().save(os.path.join(OUT, "panel.png"))

hub.kill_all()
board.shutdown()
print("saved:", os.path.join(OUT, "pill.png"), os.path.join(OUT, "panel.png"))
