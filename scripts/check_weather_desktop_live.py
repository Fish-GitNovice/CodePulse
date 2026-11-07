"""Real Qt/model/weather QA; approvals and history are isolated from user state."""
import ctypes
import json
import tempfile
import time
from pathlib import Path

import yaml
from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop import desktop_glass
from codepulse.config import load
from codepulse.desktop.theme.desktop_typography import text_font
from codepulse.mcp import trust
from _desktop_qa import isolate_desktop_settings

isolate_desktop_settings()

root = Path.cwd()
out = root / ".codepulse" / "ui-preview"
out.mkdir(parents=True, exist_ok=True)
qa = tempfile.TemporaryDirectory(prefix="codepulse-weather-qa-")
project = Path(qa.name)
real_config = load(root / ".codepulse" / "config.yaml")
desktop_glass.load = lambda _: real_config
trust.DEFAULT_TRUST_PATH = project / "qa-trust.yaml"
(project / ".codepulse.yaml").write_text(yaml.safe_dump({"mcp_servers": {
    "weather": {"type": "stdio", "command": str(root / ".venv/Scripts/python.exe"),
                "args": [str(root / "mcp_servers/weather_server.py")]},
    "fetch": {"type": "stdio", "command": str(root / ".venv/Scripts/python.exe"),
              "args": ["-m", "mcp_server_fetch"]},
}}), encoding="utf-8")

class Backdrop(QWidget):
    def paintEvent(self, event):
        with QPainter(self) as painter:
            gradient = QLinearGradient(0, 0, self.width(), self.height())
            gradient.setColorAt(0, QColor("#aec7df"))
            gradient.setColorAt(.6, QColor("#d5dde8"))
            gradient.setColorAt(1, QColor("#b4c9e0"))
            painter.fillRect(self.rect(), gradient)

app = QApplication([])
app.setStyle("Fusion")
app.setFont(text_font(14))
rear = Backdrop()
rear.setWindowFlags(Qt.WindowType.FramelessWindowHint)
rear.setGeometry(app.primaryScreen().geometry())
rear.show()
window = desktop_glass.SilverDesktopApp(project)
window.resize(1280, 820)
window.move(80, 40)
window.show()
approvals = []

def qa_permission(request, future, loop):
    allowed = ((request.category == "mcp_server" and request.tool_name in {"weather", "fetch"})
               or request.tool_name == "mcp__weather__get_weather")
    approvals.append({"tool": request.tool_name, "category": request.category, "allowed": allowed})
    desktop_glass.SilverDesktopApp._show_permission(window, request, future, loop)
    if allowed:
        QTimer.singleShot(80, window.permission_dialog.accept)
    else:
        QTimer.singleShot(80, window.permission_dialog.reject)
window._show_permission = qa_permission
started = time.monotonic()
timer = QTimer()

def capture(widget, name):
    foreground = ctypes.windll.user32.GetForegroundWindow
    foreground.restype = ctypes.c_void_p
    if foreground() != int(window.winId()):
        print("SKIP_CAPTURE_NOT_FOREGROUND", flush=True)
        return
    origin = widget.mapToGlobal(QPoint(0, 0))
    window.screen().grabWindow(0, origin.x(), origin.y(), widget.width(), widget.height()).save(str(out / name))

def finish_preview():
    rear.raise_()
    window.raise_()
    window.activateWindow()
    ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(int(window.winId())))
    for index in range(12):
        window.transcript.start_message("assistant", f"滚动条显示检查 {index+1}\n这是用于检查上下箭头和聊天标题间距的预览文本。")
    QTest.qWait(200)
    bar = window.transcript.verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum() // 2)
    QTest.qWait(80)
    old = bar.value()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=QPoint(bar.width() // 2, 6))
    assert bar.value() < old, (old, bar.value(), bar.size())
    old = bar.value()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=QPoint(bar.width() // 2, bar.height()-6))
    assert bar.value() > old
    capture(window, "weather-scroll-header-preview.png")
    capture(bar, "scroll-arrows-preview.png")
    capture(window.chat_title.parentWidget(), "header-spacing-preview.png")
    print("PASS_SCROLL_ARROWS_CLICK_AND_HEADER", flush=True)
    window.close()
    rear.close()
    app.quit()

def check():
    if not window.busy:
        timer.stop()
        error = window._last_error
        answer = window.conversation.history[-1].content
        for cfg in real_config.providers:
            error = error.replace(cfg.api_key, "[REDACTED]")
            answer = answer.replace(cfg.api_key, "[REDACTED]")
        calls = [call.name for message in window.conversation.history for call in message.tool_uses]
        results = [json.loads(result.content) for message in window.conversation.history for result in message.tool_results]
        report = {"seconds": round(time.monotonic()-started, 1), "error": error,
                  "calls": calls, "results": results, "answer": answer, "approvals": approvals}
        (out / "weather-desktop-live.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("LIVE_RESULT", json.dumps({"seconds": report["seconds"], "error": error, "calls": calls,
              "successful_results": sum(not result.get("is_error") for result in results), "answer_chars": len(answer)}, ensure_ascii=True), flush=True)
        capture(window, "weather-desktop-live.png")
        QTimer.singleShot(100, finish_preview)
    elif time.monotonic()-started > 110:
        print("LIVE_WATCHDOG_STOP", flush=True)
        window.stop()

def send():
    window.input.setPlainText("玉林今天什么天气？")
    window.send()
    print("LIVE_REAL_DESKTOP_TURN_STARTED", flush=True)
    timer.start(300)

timer.timeout.connect(check)
QTimer.singleShot(400, send)
app.exec()
qa.cleanup()
