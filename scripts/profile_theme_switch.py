"""Offline long-transcript theme latency, with an isolated settings store."""
import cProfile
import io
from pathlib import Path
import pstats
from time import perf_counter
from types import SimpleNamespace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass


def main():
    isolate_desktop_settings(theme='light', copy_current=False)
    app = QApplication([])
    app.setStyle('Fusion')
    desktop_glass.load = lambda _: SimpleNamespace(providers=[SimpleNamespace(name='offline', model='offline')])
    window = desktop_glass.SilverDesktopApp(Path.cwd())
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(1280, 820)
    window.show()
    window._set_chat_mode(True)
    for turns in (0, 30, 90):
        while len(window.transcript.messages) < turns * 2:
            index = len(window.transcript.messages) // 2
            window._start_message('user', f'问题 {index}')
            window._start_message('assistant', '### 项目说明\n\n' + '这是一段用于检查长会话性能的正文，包含 **加粗** 与 `inline_code`。\n\n' * 18)
        for _ in range(4):
            app.processEvents()
        profile = cProfile.Profile()
        started = perf_counter()
        profile.enable()
        window.theme_toggle.click()
        profile.disable()
        elapsed = (perf_counter() - started) * 1000
        print(f'{turns} turns: click preparation {elapsed:.1f} ms', flush=True)
        stream = io.StringIO()
        pstats.Stats(profile, stream=stream).sort_stats('cumtime').print_stats(22)
        print(stream.getvalue(), flush=True)
        window._theme_reveal.finish()
        app.processEvents()
    window.close()


if __name__ == '__main__':
    main()
