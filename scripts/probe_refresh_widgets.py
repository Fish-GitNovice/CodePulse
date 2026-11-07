"""Break refresh_widgets into walk / css / setStyleSheet / update costs."""
from pathlib import Path
import sys
from time import perf_counter
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme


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
    for index in range(60):
        window._start_message('user', f'问题 {index}')
        window._start_message('assistant', '正文 ' * 200)
    for _ in range(4):
        app.processEvents()

    # Warm up: two toggles settle one-shot caches so we measure steady state.
    for _ in range(2):
        window.theme_toggle.click()
        if window._theme_reveal is not None:
            window._theme_reveal.finish()
        app.processEvents()

    stats = {'walk': 0.0, 'css': 0.0, 'set': 0.0, 'update': 0.0,
             'walked': 0, 'css_calls': 0, 'set_calls': 0, 'update_calls': 0}

    def instrumented(root=None):
        from PySide6.QtWidgets import QApplication as QA
        started_total = perf_counter()
        if root is None:
            widgets = QA.allWidgets()
        else:
            started = perf_counter()
            widgets, pending = [], [root]
            while pending:
                widget = pending.pop()
                if widget is not root and widget.property('_codepulseDeferredTheme'):
                    continue
                widgets.append(widget)
                pending.extend(widget.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly))
            stats['walk'] += (perf_counter() - started) * 1000
            stats['walked'] += len(widgets)
            template = root.property('_codepulseWindowTemplate')
            if template:
                ancestors = {root}
                for widget in widgets:
                    if widget.parentWidget() in ancestors and widget is not root:
                        ancestors.add(widget)
                # (approximation of the scope bookkeeping; cost is included in walk)
        for widget in widgets:
            template = widget.property('_codepulseThemeStyle')
            scoped = widget.property('_codepulseScopeStyle') or ''
            if template or scoped:
                combined = scoped + (template or '')
                if widget.property('_codepulseLightSurface'):
                    rendered = theme._substitute_tokens(combined, theme.DESIGN_TOKENS[theme.LIGHT])
                else:
                    started = perf_counter()
                    rendered = theme.css(combined)
                    stats['css'] += (perf_counter() - started) * 1000
                    stats['css_calls'] += 1
                started = perf_counter()
                if widget.styleSheet() != rendered:
                    widget.setStyleSheet(rendered)
                    stats['set_calls'] += 1
                stats['set'] += (perf_counter() - started) * 1000
            started = perf_counter()
            widget.update()
            stats['update'] += (perf_counter() - started) * 1000
            stats['update_calls'] += 1
        from codepulse.desktop.settings.desktop_settings_style import ROOT_PROPERTY, refresh_surface
        for widget in widgets:
            if widget.property(ROOT_PROPERTY):
                refresh_surface(widget)
        return perf_counter() - started_total

    totals = []
    def instrumented_with_total(root=None):
        total = instrumented(root)
        totals.append(total * 1000)
        return total
    theme.refresh_widgets = instrumented_with_total
    window.apply_theme('dark' if not theme.is_dark() else 'light')
    print(f"refresh_widgets total {totals[0]:.1f} ms | walk {stats['walk']:.1f} ({stats['walked']} widgets) | "
          f"css {stats['css']:.1f} ({stats['css_calls']} calls) | setStyleSheet {stats['set']:.1f} ({stats['set_calls']} calls) | "
          f"update {stats['update']:.1f} ({stats['update_calls']} calls)", flush=True)
    window.close()


if __name__ == '__main__':
    main()
