"""Measure offline sidebar click latency and event-loop gaps with isolated settings."""
from __future__ import annotations

import argparse
import cProfile
import json
import os
from pathlib import Path
import pstats
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QEvent, QObject, Qt, QThreadPool
from PySide6.QtWidgets import QApplication

from _desktop_qa import isolate_desktop_settings
from codepulse import sessions
from codepulse.desktop import desktop_glass
from codepulse.conversation import Conversation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--sessions', type=int, default=150)
    parser.add_argument('--profile', action='store_true')
    parser.add_argument('--visible', action='store_true')
    parser.add_argument('--theme', choices=('light', 'dark'), default='light')
    args = parser.parse_args()
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    app.setQuitOnLastWindowClosed(False)
    report = []

    class PaintTrace(QObject):
        def __init__(self):
            super().__init__()
            self.counts = {}
            self.names = {}
            self.regions = []

        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Paint:
                name = self.names[watched]
                self.counts[name] = self.counts.get(name, 0) + 1
                if name == 'window' and len(self.regions) < 6:
                    self.regions.append(event.rect().getRect())
            return False

    with tempfile.TemporaryDirectory(prefix='codepulse-sidebar-bench-') as directory:
        root = Path(directory)
        with patch.dict(os.environ, CODEPULSE_HOME=str(root / 'home'), CODEPULSE_CACHE_DIR=str(root / 'cache')):
            isolate_desktop_settings(theme=args.theme, copy_current=False, directory=root / 'profile')
            sessions.set_client(sessions.CLIENT_DESKTOP)
            projects = [root / 'books', root / 'lab-agent']
            for project in projects:
                project.mkdir()
                for index in range(args.sessions):
                    conversation = Conversation()
                    conversation.add_user(f'问题 {index}')
                    conversation.add_assistant(f'回答 {index}')
                    sessions.save_session(str(project), f'chat-{index:04}', conversation, title=f'会话 {index}')
            with patch.object(desktop_glass, 'load', lambda _: SimpleNamespace(
                    providers=[SimpleNamespace(name='offline', model='test')])):
                window = desktop_glass.SilverDesktopApp(projects[0])
            window.user_config_path = root / 'absent.yaml'
            window.project_registry.add(projects[1])
            window._refresh_sessions()
            window.resize(1500, 900)
            window._set_chat_mode(True)
            with window.transcript.restore_batch():
                for index in range(20):
                    window._start_message('user', f'第 {index + 1} 个问题')
                    window._start_message('assistant', '检查空间切换时的动画与聊天内容。' * 40)
            if not args.visible:
                window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
            window.show()
            profiler = cProfile.Profile()
            trace = PaintTrace()
            for name, widget in (('window', window), ('sidebar', window.navigation_sidebar),
                                 ('navigation', window.navigation_scroll.viewport()),
                                 ('transcript', window.transcript.viewport()), ('recent', window.recent_box.viewport())):
                trace.names[widget] = name
                widget.installEventFilter(trace)

            def settle(milliseconds=400):
                end = time.perf_counter() + milliseconds / 1000
                while time.perf_counter() < end:
                    app.processEvents()
                    time.sleep(.001)

            def measure(name, action, reveal):
                trace.counts.clear()
                trace.regions.clear()
                if args.profile:
                    profiler.enable()
                start = previous = time.perf_counter()
                action()
                returned = time.perf_counter()
                if callable(reveal):
                    reveal = reveal()
                gaps = []
                deadline = start + 2
                while time.perf_counter() < deadline:
                    app.processEvents()
                    now = time.perf_counter()
                    gaps.append((now - previous) * 1000)
                    previous = now
                    if reveal.animation.state() != reveal.animation.State.Running:
                        break
                    time.sleep(.001)
                if args.profile:
                    profiler.disable()
                row = dict(action=name, click_ms=round((returned-start)*1000, 2),
                           settled_ms=round((now-start)*1000, 2),
                           max_gap_ms=round(max(gaps), 2), gaps_over_25ms=sum(gap > 25 for gap in gaps),
                           paints=dict(trace.counts), window_regions=trace.regions[:], height=reveal.widget.height())
                report.append(row)
                print(json.dumps(row), flush=True)
                settle(60)

            try:
                settle(600)
                print(json.dumps({'opaque_viewport': window.navigation_scroll.viewport().testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent),
                                  'opaque_content': window.navigation_scroll.widget().testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)}), flush=True)
                nav = window.sidebar_navigation
                for cycle in range(3):
                    for project in projects:
                        if not window.projects_heading.isChecked():
                            window.projects_heading.click()
                            settle()
                        measure(f'project_{projects.index(project)}_{cycle}',
                                window.project_buttons[project].click,
                                lambda p=project: nav.project_groups[p].reveal)
                    measure(f'spaces_{cycle}', window.projects_heading.click, window.spaces_reveal)
                    measure(f'recent_{cycle}', window.recent_heading.click, window.recent_reveal)
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(dict(
                    theme=args.theme, profiled=args.profile, dpr=window.devicePixelRatioF(),
                    recent_sessions=window.recent_box.count(), measurements=report), indent=2), encoding='utf-8')
                if args.profile:
                    with args.output.with_suffix('.profile.txt').open('w', encoding='utf-8') as stream:
                        pstats.Stats(profiler, stream=stream).sort_stats('cumulative').print_stats(65)
            finally:
                window.close()
                QThreadPool.globalInstance().waitForDone(10_000)
                window.deleteLater()
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                app.processEvents()


if __name__ == '__main__':
    main()
