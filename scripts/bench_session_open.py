"""A/B: time until the conversation is actually on screen, with and without
the two-phase first paint.

Run:  python scripts/ab_first_paint.py [project]
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat import desktop_conversations
from codepulse.desktop import desktop_glass
from codepulse import sessions as session_store
from codepulse.desktop.chat.desktop_session_cache import session_key

PROJECT = Path(sys.argv[1] if len(sys.argv) > 1 else "C:/Users/admin/Desktop/lab-agent")


def pump(app, predicate, seconds=60):
    started = time.perf_counter()
    while time.perf_counter() - started < seconds:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.002)
    return False


def run(app, window, target, other, label, *, two_phase):
    view = window.conversation_view
    window.conversation_view._request_session_open(PROJECT, other, title=other, from_sidebar=True)
    pump(app, lambda: window.session_id == other, 30)
    view.session_cache.clear()
    view.session_states.pop(session_key(PROJECT, target), None)

    saved = desktop_conversations.FIRST_PAINT_RECORDS
    saved_chars = desktop_conversations.FIRST_PAINT_CHARS
    if two_phase:
        desktop_conversations.FIRST_PAINT_RECORDS = saved
        desktop_conversations.FIRST_PAINT_CHARS = saved_chars
    else:
        # 关掉两步首屏：把"快速窗口"放大到和完整窗口一样，`quick > start` 不成立。
        desktop_conversations.FIRST_PAINT_RECORDS = 10 ** 6
        desktop_conversations.FIRST_PAINT_CHARS = 10 ** 9
    marks = []
    original = view._swap_restored_page

    def swap(*a, **k):
        try:
            return original(*a, **k)
        finally:
            marks.append(time.perf_counter())

    view._swap_restored_page = swap
    try:
        item = next(window.sessions_box.item(i) for i in range(window.sessions_box.count())
                    if window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) == target
                    and Path(window._session_project(window.sessions_box.item(i))) == PROJECT.resolve())
        started = time.perf_counter()
        window._queue_selected_session(item)
        first = None
        while time.perf_counter() - started < 60:
            app.processEvents()
            if first is None and window.session_id == target:
                first = time.perf_counter() - started
            if marks:
                break
            time.sleep(0.002)
        full = (marks[0] - started) if marks else float("nan")
        rows = len(window.transcript.messages)
        print(f"{label:<20} visible at {(first or 0)*1000:6.0f} ms   "
              f"complete page {full*1000:7.0f} ms   rows {rows}")
    finally:
        desktop_conversations.FIRST_PAINT_RECORDS = saved
        desktop_conversations.FIRST_PAINT_CHARS = saved_chars
        view._swap_restored_page = original


def main() -> int:
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    session_store.set_client(session_store.CLIENT_DESKTOP)
    window = desktop_glass.SilverDesktopApp(PROJECT)
    window.user_config_path = PROJECT / "absent.yaml"
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    app.processEvents()
    window._refresh_sessions()
    app.processEvents()

    ids = [window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole)
           for i in range(window.sessions_box.count())
           if Path(window._session_project(window.sessions_box.item(i))) == PROJECT.resolve()]
    if len(ids) < 2:
        print("need two sessions in this project")
        return 1
    other, target = ids[0], ids[1]
    for _ in range(3):
        run(app, window, target, other, "one-shot (before)", two_phase=False)
        run(app, window, target, other, "two-phase (after)", two_phase=True)
    window.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
