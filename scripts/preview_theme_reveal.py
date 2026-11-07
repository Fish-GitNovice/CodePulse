"""Capture both directions of the native circular theme reveal offline."""
from dataclasses import replace
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication

from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass


def main():
    isolate_desktop_settings()
    app = QApplication([])
    app.setStyle('Fusion')
    desktop_glass.load = lambda _path: SimpleNamespace(providers=[SimpleNamespace(name='本地预览', model='布局预览')])
    window = desktop_glass.SilverDesktopApp(Path.cwd())
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(1280, 820)
    window.show()
    window._set_chat_mode(True)
    window._start_message('user', '切换主题时，从窗口右上角向外扩散。')
    window._start_message('assistant', '点击右上角的月亮或太阳即可切换。\n\n同一个按钮会随当前主题更新图案，字号和聊天内容会保持。')
    window._apply_settings(replace(window.preferences, theme='light'), changed_fields={'theme'}, announce=False)
    output = Path('.codepulse/ui-preview/theme-reveal').resolve()
    output.mkdir(parents=True, exist_ok=True)

    def settle():
        for _ in range(6):
            app.processEvents()

    def capture(name):
        settle()
        window.grab().save(str(output / (name + '.png')))

    settle()
    capture('light')
    for target in ('dark', 'light'):
        preparing = perf_counter()
        window.theme_toggle.click()
        preparation_ms = (perf_counter() - preparing) * 1000
        reveal = window._theme_reveal
        reveal.animation.pause()
        reveal.animation.setCurrentTime(reveal.animation.duration() // 2)
        capture('to-' + target)
        frame = QPixmap(reveal.snapshot.size())
        frame.setDevicePixelRatio(reveal.snapshot.devicePixelRatio())
        costs = []
        for index in range(60):
            reveal.set_radius(reveal.max_radius * index / 59)
            started = perf_counter()
            reveal.render(frame)
            costs.append((perf_counter() - started) * 1000)
        print(f'{target}: preparation={preparation_ms:.1f}ms, cached frame median={median(costs):.2f}ms, p95={sorted(costs)[56]:.2f}ms, '
              f'{frame.width()}x{frame.height()} device pixels')
        reveal.finish()
        capture(target)
    window.close()
    print(output)


if __name__ == '__main__':
    main()
