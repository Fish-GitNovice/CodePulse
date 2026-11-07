"""Measure a fresh desktop's first history paint using an isolated archive copy.

Usage: python scripts/bench_cold_session_open.py <conversation.jsonl> --output <dir>
The source archive, user preferences, and user cache are never modified.
Run the script in a separate process for every cold-open sample.
"""
from __future__ import annotations

import argparse
import cProfile
import json
import os
from pathlib import Path
import pstats
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import QEvent, QObject, QSettings, Qt, QTimer
from PySide6.QtWidgets import QApplication

from codepulse import sessions
from codepulse.desktop import desktop_glass
from codepulse.desktop.chat import desktop_conversations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--profile", action="store_true", help="Include cProfile overhead and save a GUI trace")
    parser.add_argument("--eager-history", action="store_true", help="A/B control: replay every hidden widget eagerly")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    source = args.archive.resolve()
    if args.eager_history:
        from codepulse.desktop.chat.desktop_stream import StreamRenderer
        StreamRenderer.begin_history = lambda self: None
    with tempfile.TemporaryDirectory(prefix="codepulse-cold-open-") as temporary:
        root = Path(temporary)
        project = root / "project"
        project.mkdir()
        os.environ["CODEPULSE_CACHE_DIR"] = str(root / "cache")
        sessions.set_client(sessions.CLIENT_DESKTOP)
        session_id = source.parent.name
        target = sessions.get_session_file_path(project, session_id)
        target.parent.mkdir(parents=True)
        shutil.copyfile(source, target)
        metadata = source.with_name("metadata.json")
        if metadata.is_file():
            shutil.copyfile(metadata, target.with_name("metadata.json"))
        app = QApplication.instance() or QApplication([])
        app.setStyle("Fusion")
        app.setQuitOnLastWindowClosed(False)
        desktop_glass.load = lambda _: SimpleNamespace(providers=[
            SimpleNamespace(name="offline", model="benchmark")])
        desktop_glass.SilverDesktopApp._make_settings = staticmethod(
            lambda: QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat))
        desktop_glass.SilverDesktopApp._general_chat_project = staticmethod(lambda: root / "general")
        desktop_glass.SilverDesktopApp._background_storage_dir = staticmethod(lambda: root / "backgrounds")
        window = desktop_glass.SilverDesktopApp(project)
        window.user_config_path = root / "missing.yaml"
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.resize(1560, 1000)
        window.show()
        for _ in range(5):
            app.processEvents()
        view = window.conversation_view
        metrics = {"archive_bytes": source.stat().st_size}
        load_session = desktop_conversations.load_session
        def timed_load(*a, **kw):
            start = time.perf_counter()
            result = load_session(*a, **kw)
            metrics["load_ms"] = (time.perf_counter() - start) * 1000
            return result
        desktop_conversations.load_session = timed_load
        build = view._iter_build_conversation
        metrics["build_passes"] = 0
        metrics["replayed_steps"] = 0
        def timed_build(*a, **kw):
            metrics["build_passes"] += 1
            for step in build(*a, **kw):
                metrics["replayed_steps"] += 1
                yield step
        view._iter_build_conversation = timed_build
        commit = view._commit_loaded_session
        def timed_commit(*a, **kw):
            start = time.perf_counter()
            result = commit(*a, **kw)
            metrics["commit_ms"] = (time.perf_counter() - start) * 1000
            return result
        view._commit_loaded_session = timed_commit
        started = time.perf_counter()
        class Probe(QObject):
            def eventFilter(self, watched, event):
                if (event.type() == QEvent.Type.Paint and window.session_id == session_id
                        and watched is window.transcript.viewport()):
                    metrics.setdefault("first_paint_ms", (time.perf_counter() - started) * 1000)
                return False
        probe = Probe(window)
        app.installEventFilter(probe)
        pulses = []
        timer = QTimer(window)
        timer.setInterval(16)
        timer.timeout.connect(lambda: pulses.append(time.perf_counter()))
        timer.start()
        item = next(window.sessions_box.item(i) for i in range(window.sessions_box.count())
                    if window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) == session_id)
        profile = cProfile.Profile()
        if args.profile:
            profile.enable()
        started = time.perf_counter()
        window._queue_selected_session(item)
        while time.perf_counter() - started < 60:
            app.processEvents()
            if window.session_id == session_id:
                window.transcript.viewport().repaint()
                if "first_paint_ms" in metrics:
                    break
            time.sleep(.001)
        if args.profile:
            profile.disable()
        timer.stop()
        points = [started, *pulses, time.perf_counter()]
        metrics["max_event_gap_ms"] = max(b - a for a, b in zip(points, points[1:])) * 1000
        metrics["rows"] = len(window.transcript.messages)
        metrics["history_records"] = len(window.conversation.history)
        metrics["history_start"] = view._history_start
        metrics["tool_widgets"] = sum(len(row.activity._records) for row in window.transcript.messages if row.activity)
        metrics["thought_widgets"] = sum(len(row.activity._thought_rows) for row in window.transcript.messages if row.activity)
        if args.profile:
            profile.dump_stats(str(args.output / "gui.prof"))
            with (args.output / "profile.txt").open("w", encoding="utf-8") as report:
                pstats.Stats(profile, stream=report).strip_dirs().sort_stats("cumulative").print_stats(55)
        (args.output / "metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
        print(json.dumps(metrics))
        app.removeEventFilter(probe)
        window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        if "first_paint_ms" not in metrics:
            raise RuntimeError("History never reached its first paint")


if __name__ == "__main__":
    main()
