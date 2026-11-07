"""诊断：发送第一条消息时被 show() 出来的顶层控件（带调用栈）。

两个探针同时跑：
1. Qt 事件过滤器：捕获所有 QWidget 的 Show 事件，只要 isWindow() 就记下来，
   附上前若干层调用栈——能抓到「显示后立刻隐藏」的闪现控件。
2. Win32 轮询：每 3ms 枚举可见顶层窗口，兜住非本进程的窗口（控制台黑框等）。

用户目录重定向到临时目录，provider 地址改成必然拒绝连接的本地端口，
所以走完整真实初始化，但不花钱。

    .venv/Scripts/python.exe scripts/diagnose_send_flash.py
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from pathlib import Path
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def isolated_home() -> Path:
    temp = Path(tempfile.mkdtemp(prefix="codepulse-diag-"))
    real = Path.home() / ".codepulse"
    for name in ("config.yaml", "config_trust.yaml", "mcp_trust.yaml"):
        source = real / name
        if source.exists():
            shutil.copy2(source, temp / name)
    config = temp / "config.yaml"
    if config.exists():
        try:
            import yaml

            data = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
            for provider in data.get("providers", []):
                provider["base_url"] = "http://127.0.0.1:9/v1"
                provider["api_key"] = "diag"
            config.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        except Exception as exc:
            print(f"[warn] 无法改写 provider 地址：{exc}", file=sys.stderr)
    os.environ["CODEPULSE_HOME"] = str(temp)
    return temp


user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def process_name(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name
    finally:
        kernel32.CloseHandle(handle)
    return ""


class WindowSampler:
    def __init__(self) -> None:
        self.records: dict[tuple, dict] = {}
        self._stop = threading.Event()
        self._t0 = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    def reset(self) -> None:
        self.records.clear()

    def baseline(self) -> set:
        return set(self.records)

    def _run(self) -> None:
        callback = EnumProc(self._collect)
        while not self._stop.is_set():
            user32.EnumWindows(callback, 0)
            time.sleep(0.003)

    def _collect(self, hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        title = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, title, 256)
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        key = (int(hwnd), cls.value, int(pid.value))
        now = time.monotonic() - self._t0
        record = self.records.get(key)
        if record is None:
            self.records[key] = {
                "proc": process_name(int(pid.value)), "cls": cls.value, "title": title.value,
                "size": (rect.right - rect.left, rect.bottom - rect.top),
                "first": now, "last": now,
            }
        else:
            record["last"] = now
        return True


def main() -> int:
    home = isolated_home()
    print(f"[info] 隔离用户目录：{home}")

    from PySide6.QtCore import QEvent, QObject, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QWidget

    import codepulse.desktop.desktop_glass as glass

    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)

    shows: list[dict] = []
    capturing = {"on": False}
    ignore: set[int] = set()

    class Spy(QObject):
        def eventFilter(self, obj, event):
            if capturing["on"] and event.type() == QEvent.Type.Show and isinstance(obj, QWidget):
                try:
                    if obj.isWindow() and id(obj) not in ignore:
                        stack = [line for line in traceback.format_stack(limit=14)[:-1]
                                 if "PySide6" not in line and "diagnose_send_flash" not in line]
                        shows.append({
                            "t": time.monotonic(),
                            "cls": type(obj).__name__,
                            "name": obj.objectName(),
                            "flags": int(obj.windowFlags()),
                            "size": (obj.width(), obj.height()),
                            "stack": stack[-6:],
                        })
                except RuntimeError:
                    pass
            return False

    spy = Spy()
    app.installEventFilter(spy)

    def pump(seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.005)

    window = glass.SilverDesktopApp(ROOT)
    window.resize(1280, 820)
    window.show()
    pump(2.0)

    sampler = WindowSampler()
    sampler.start()
    pump(1.0)
    baseline = sampler.baseline()
    sampler.reset()

    ignore.update(id(w) for w in app.topLevelWidgets())
    capturing["on"] = True
    started = time.monotonic()
    window.input.setPlainText("你好，帮我看一下这个项目")
    QTest.keyClick(window.input, Qt.Key.Key_Return)
    pump(8.0)
    capturing["on"] = False
    sampler.stop()

    print(f"\n=== 发送后 8s 内 show() 出来的顶层控件：{len(shows)} 个 ===")
    for item in shows:
        print(f"\nt={item['t'] - started:.2f}s  {item['cls']}({item['name']!r}) "
              f"flags=0x{item['flags']:x} size={item['size']}")
        for line in item["stack"]:
            print("    " + line.strip().replace("\n", " "))

    rows = [r for k, r in sampler.records.items() if k not in baseline]
    rows.sort(key=lambda r: r["first"])
    print(f"\n=== 同一时段新出现的可见顶层窗口（含其他进程）：{len(rows)} 个 ===")
    for r in rows:
        life = r["last"] - r["first"]
        tag = "一闪而过" if life < 3.0 else "常驻"
        print(f"[{tag}] t={r['first']:.2f}s 存活 {life:.2f}s  proc={r['proc']}  "
              f"class={r['cls']}  size={r['size']}  title={r['title']!r}")
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
