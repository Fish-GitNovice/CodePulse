"""粘进输入框那一下的耗时与 GUI 卡顿（真实平台 + 真实剪贴板）。

用户报的现象：把一段长文本粘进 composer 时界面"一瞬间"卡一下。

口径：
* 走真实 windows 平台插件，Ctrl+V 是真的从系统剪贴板读（含 hasImage/hasUrls 探测）；
* 4 ms 心跳量 GUI 线程最长空档，比单看函数耗时更接近体感；
* 分三档文本长度，看是不是随文本变长而变慢，以及是否与"输入框高度跳变"同源；
* **逐帧几何**：粘一大段时把每帧画出来的 (输入框高度, 卡片高度) 都记下来。卡片比
  输入框矮的那一帧，就是文字溢出卡片、工具条被压掉的"闪一下"——2026-11-16 的
  修复就是让重排与高度同步提交，使第一帧即为最终几何（`_commit_compose_height`）。

    .venv/Scripts/python.exe scripts/diagnose_paste_stall.py
    QT_SCALE_FACTOR=1.5 CODEPULSE_DIAG_REAL_APPEARANCE=1 .venv/Scripts/python.exe scripts/diagnose_paste_stall.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def window():
    import shutil

    from PySide6.QtWidgets import QApplication
    from codepulse.desktop import desktop_glass

    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    home = Path(tempfile.mkdtemp(prefix="codepulse-paste-"))
    os.environ["CODEPULSE_HOME"] = str(home)
    if os.environ.get("CODEPULSE_DIAG_REAL_APPEARANCE"):
        # 用用户真实的 desktop.ini 复现观感（字体、玻璃透明度、壁纸、字号），
        # 只是把目录重定向到临时目录，不写回用户目录。
        real = Path.home() / ".codepulse" / "desktop.ini"
        if real.exists():
            shutil.copy2(real, home / "desktop.ini")
    project = Path(tempfile.mkdtemp(prefix="codepulse-paste-proj-"))
    desktop_glass.load = lambda _path, **_kwargs: SimpleNamespace(
        providers=[SimpleNamespace(name="local", model="bench-model")])
    w = desktop_glass.SilverDesktopApp(project)
    w.user_config_path = home / "config.yaml"
    w.show()
    app.processEvents()
    return app, w


class Beat:
    def __init__(self, app):
        from PySide6.QtCore import QTimer
        self.app = app
        self.timer = QTimer()
        self.timer.setInterval(4)
        self.timer.timeout.connect(self._tick)
        self.last = None
        self.worst = 0.0

    def _tick(self):
        now = time.perf_counter()
        if self.last is not None:
            self.worst = max(self.worst, (now - self.last) * 1000)
        self.last = now

    def run(self, action):
        self.worst = 0.0
        self.last = None
        self.app.processEvents()
        self.timer.start()
        self.last = time.perf_counter()
        started = time.perf_counter()
        action()
        spent = (time.perf_counter() - started) * 1000
        self.app.processEvents()
        self.timer.stop()
        return round(spent, 1), round(self.worst, 1)


def main() -> int:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    app, w = window()
    beat = Beat(app)
    rows = []

    # 造一个像样的历史：40 条消息，正文含列表与围栏块。
    t = w.transcript
    with t.restore_batch():
        for index in range(40):
            if index % 2 == 0:
                t.start_message("user", "")
                t.append_text(f"第 {index} 条提问：帮我看一下这一段实现。\n" + "正文。" * 20)
            else:
                t.start_message("assistant", "")
                t.append_text("\n\n".join([
                    f"### 第 {index} 条回复",
                    *[f"- 要点 {k}：`code_{k}` 与 **加粗** 混排的正文，编号 {k}。"
                      for k in range(1, 12)],
                    "```python",
                    "value = compute(1)",
                    "```",
                ]))
    app.processEvents()
    QTest.qWait(60)
    app.processEvents()

    composer = w.input
    cb = app.clipboard()

    def paste(text, label):
        cb.setText(text)
        app.processEvents()
        composer.setFocus()
        composer.selectAll()
        QTest.keyClick(composer, Qt.Key.Key_Delete)
        app.processEvents()
        spent, worst = beat.run(lambda: QTest.keyClick(
            composer, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier))
        rows.append(dict(path=label, call_ms=spent, stall_ms=worst,
                         lines=text.count("\n") + 1, height=composer.height()))
        return spent, worst

    def frames(text, label):
        """逐帧记录 (输入框高度, 卡片高度)：卡片更矮的那帧就是"闪一下"。"""
        from PySide6.QtCore import QEvent, QObject

        cb.setText(text)
        app.processEvents()
        composer.setFocus()
        composer.selectAll()
        QTest.keyClick(composer, Qt.Key.Key_Delete)
        app.processEvents()
        seen = []

        class Watch(QObject):
            def eventFilter(self, obj, event):
                if event.type() == QEvent.Type.Paint and obj is w.stage:
                    seen.append((composer.height(), w.composer.height()))
                return False

        watch = Watch()
        app.installEventFilter(watch)
        try:
            QTest.keyClick(composer, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
            for _ in range(30):
                app.processEvents()
        finally:
            app.removeEventFilter(watch)
        return dict(path=label, frames=seen,
                    overflow=[pair for pair in seen if pair[0] > pair[1]])

    paste("一行短文本", "粘贴 1 行")
    paste("\n".join(f"第 {i} 行：把输入框撑满的一行内容，大约五十个字符。" for i in range(1, 13)),
          "粘贴 12 行（撑满）")
    paste("\n".join(f"第 {i} 行：把输入框撑满的一行内容，大约五十个字符。" for i in range(1, 61)),
          "粘贴 60 行（转滚动）")
    paste("\n".join(f"第 {i} 行：把输入框撑满的一行内容，大约五十个字符。" for i in range(1, 401)),
          "粘贴 400 行")

    # 对照：同样的文本用 setPlainText 走（跳过剪贴板探测与真实按键）
    text = "\n".join(f"第 {i} 行：把输入框撑满的一行内容，大约五十个字符。" for i in range(1, 61))
    spent, worst = beat.run(lambda: composer.setPlainText(text))
    rows.append(dict(path="对照 setPlainText 60 行", call_ms=spent, stall_ms=worst,
                     lines=60, height=composer.height()))

    spent, worst = beat.run(lambda: w.grab())
    rows.append(dict(path="对照 整窗重绘 grab", call_ms=spent, stall_ms=worst,
                     lines=0, height=0))

    frame_rows = [frames("\n".join(f"第 {i} 行：把输入框撑满的一行内容，大约五十个字符。"
                                  for i in range(1, 13)), "粘贴 12 行（撑满）")]

    print(json.dumps(dict(timings=rows, frames=frame_rows),
                     ensure_ascii=False, indent=2))
    w.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
