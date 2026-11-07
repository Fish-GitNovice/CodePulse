"""Offline frame-cost probe for streaming a long task while scrolling/resizing."""
from __future__ import annotations

import argparse
import cProfile
from contextlib import ExitStack
import json
import os
from pathlib import Path
import pstats
import statistics
import tempfile
import time
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QHBoxLayout, QWidget

from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts
from codepulse.tool import Result


def desktop_host(stack, root):
    from codepulse.desktop import desktop_glass
    from codepulse.desktop.workspace import desktop_workspace_terminal
    from codepulse.config import Config, ProviderConfig

    stack.enter_context(patch.dict(os.environ, CODEPULSE_CACHE_DIR=str(root / 'cache')))
    config = Config(providers=[ProviderConfig('offline', 'openai-compat', 'offline-key', 'offline')])
    stack.enter_context(patch.object(desktop_glass, 'load', lambda _: config))
    stack.enter_context(patch.object(desktop_glass.SilverDesktopApp, '_make_settings', staticmethod(
        lambda: QSettings(str(root / 'settings.ini'), QSettings.Format.IniFormat))))
    stack.enter_context(patch.object(desktop_glass.SilverDesktopApp, '_general_chat_project',
                                    staticmethod(lambda: root / 'general')))
    stack.enter_context(patch.object(desktop_glass.SilverDesktopApp, '_background_storage_dir',
                                    staticmethod(lambda: root / 'backgrounds')))
    stack.enter_context(patch.object(desktop_workspace_terminal.WorkspaceTerminal, 'start', lambda _: None))
    project = root / 'project'
    project.mkdir()
    host = desktop_glass.SilverDesktopApp(project)
    host.user_config_path = root / 'absent.yaml'
    host._set_chat_mode(True)
    return host


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--messages', type=int, default=40)
    parser.add_argument('--tools', type=int, default=40)
    parser.add_argument('--frames', type=int, default=80)
    parser.add_argument('--channel', choices=('thinking', 'text'), default='thinking')
    parser.add_argument('--width', type=int, default=1350)
    parser.add_argument('--height', type=int, default=850)
    parser.add_argument('--profile', action='store_true')
    parser.add_argument('--desktop', action='store_true', help='Use the full desktop window with isolated settings')
    args = parser.parse_args()
    if args.messages < 0 or args.tools < 0 or min(args.frames, args.width, args.height) < 1:
        parser.error('--messages and --tools must be nonnegative; --frames, --width and --height must be positive')
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    load_bundled_fonts()
    stack = ExitStack()
    root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='codepulse-busy-bench-')))
    if args.desktop:
        host = desktop_host(stack, root)
        transcript, side = host.transcript, host.navigation_sidebar
        layout = host.layout()
    else:
        host = QWidget()
        layout = QHBoxLayout(host)
        side = QWidget()
        side.setFixedWidth(268)
        transcript = ChatTranscript()
        layout.addWidget(side)
        layout.addWidget(transcript, 1)
    host.resize(args.width, args.height)
    host.show()
    with transcript.restore_batch():
        for index in range(args.messages):
            row = transcript.start_message('user' if index % 2 == 0 else 'assistant')
            row.append(('请帮我构建网站，检查导航和响应式布局。' if index % 2 == 0 else
                        '这是已经完成的项目步骤。\n\n' + '正文与说明文字。' * 70))
    transcript.set_busy(True)
    row = transcript.start_message('assistant')
    transcript.start_activity(time.monotonic())
    if args.desktop:
        host.busy = True
    for index in range(args.tools):
        row.stream.thinking('检查已有实现并完成下一步修改。' * 8)
        row.stream.tool(ToolEvent(str(index), 'write', {'path': f'src/page{index}.html',
                                                      'content': '<p>project content</p>\n' * 200}, ToolPhase.END,
                                  Result('saved')))
        row.stream.flush()
    app.processEvents()
    profiler = cProfile.Profile()
    report = {'desktop': args.desktop, 'messages': args.messages, 'tools': args.tools, 'frames': args.frames,
              'channel': args.channel, 'window': [args.width, args.height], 'modes': {}}
    append = row.stream.thinking if args.channel == 'thinking' else row.stream.text
    for mode in ('stream', 'scroll', 'resize'):
        samples = []
        if args.profile:
            profiler.enable()
        for index in range(args.frames):
            started = time.perf_counter()
            append('继续检查项目的布局与交互反馈。' * 8)
            row.stream.flush()
            if mode == 'scroll':
                bar = transcript.verticalScrollBar()
                bar.setValue(int(bar.maximum() * (0.25 + index % 20 / 40)))
            elif mode == 'resize':
                side.setFixedWidth(268 + index % 16 * 6)
                layout.activate()
                if args.desktop:
                    host._layout_stage()
            app.processEvents()
            samples.append((time.perf_counter() - started) * 1000)
        profiler.disable()
        ordered = sorted(samples)
        report['modes'][mode] = {'median_ms': round(statistics.median(samples), 3),
                                 'p95_ms': round(ordered[max(0, int(len(ordered) * .95) - 1)], 3),
                                 'max_ms': round(max(samples), 3)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2), flush=True)
    if args.profile:
        profile_path = args.output.with_suffix('.profile.txt')
        with profile_path.open('w', encoding='utf-8') as stream:
            pstats.Stats(profiler, stream=stream).sort_stats('cumulative').print_stats(35)
    if args.desktop:
        host.busy = False
    transcript.clear()
    host.close()
    app.processEvents()
    stack.close()


if __name__ == '__main__':
    main()
