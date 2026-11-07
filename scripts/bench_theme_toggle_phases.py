"""ToolPhase-level timing for the theme toggle, without cProfile distortion."""
from pathlib import Path
import sys
from time import perf_counter
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_theme_transition import toggle_theme


def main():
    isolate_desktop_settings(theme='light', copy_current=False)
    app = QApplication([])
    app.setStyle('Fusion')
    # `load()` 现在带 project_root / trust_path，旧 lambda 只收一个位置参数，
    # 会在构造窗口时抛 TypeError，导致本脚本长期无法运行。
    desktop_glass.load = lambda _target, **_kwargs: SimpleNamespace(
        providers=[SimpleNamespace(name='offline', model='offline')])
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

        phases = []

        def wrap(owner, name):
            original = getattr(owner, name)

            def timed(*args, **kwargs):
                started = perf_counter()
                try:
                    return original(*args, **kwargs)
                finally:
                    phases.append((name, (perf_counter() - started) * 1000))
            setattr(owner, name, timed)
            return original

        originals = [
            (window, '_apply_settings'),
            (window, 'grab'),
            (window, 'apply_theme'),
            (window, '_apply_appearance'),
            (window, '_refresh_topbar_icons'),
            (window.file_workspace, 'apply_palette'),
            (window._appearance_controller, 'refresh'),
            (theme, 'refresh_widgets'),
            (desktop_panels, 'save_window_preferences'),
        ]
        restored = [(owner, name, getattr(owner, name)) for owner, name in originals]
        for owner, name in originals:
            wrap(owner, name)

        started = perf_counter()
        window.theme_toggle.click()
        total = (perf_counter() - started) * 1000

        for owner, name, original in restored:
            setattr(owner, name, original)
        parts = ', '.join(f'{name}={ms:.0f}' for name, ms in phases)
        print(f'{turns:3d} turns: total {total:6.1f} ms | {parts}', flush=True)
        if window._theme_reveal is not None:
            window._theme_reveal.finish()
        app.processEvents()
    window.close()


if __name__ == '__main__':
    main()
