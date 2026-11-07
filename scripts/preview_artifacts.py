"""Offline visual review of reply artifacts and the simplified file viewer."""
from dataclasses import replace
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.tool.base import Result


def main():
    with tempfile.TemporaryDirectory(prefix='codepulse-artifacts-') as temporary:
        root = Path(temporary) / 'example'
        root.mkdir()
        isolate_desktop_settings(theme='light', copy_current=False, directory=Path(temporary) / 'settings')
        app = QApplication([])
        app.setStyle('Fusion')
        desktop_glass.load = lambda _: SimpleNamespace(providers=[SimpleNamespace(name='本地模型', model='offline')])
        window = desktop_glass.SilverDesktopApp(root)
        window.user_config_path = root / 'user-config.yaml'
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.resize(1700, 1000)
        window.show()
        window._set_chat_mode(True)
        window.transcript.start_message('user', '生成图片，并把相关文件整理好。')
        row = window.transcript.start_message('assistant', '')
        source = next(Path('generated-images').glob('*.png'), None)
        paths = []
        if source:
            image = root / '西伯利亚哈士奇.png'
            shutil.copyfile(source, image)
            paths.append(image)
        for name in ('ui-component-audit.md', 'desktop/theme/desktop_popup.py', 'test_desktop_popups.py', 'test_combo_popup.py'):
            path = root / name
            path.write_text('# Generated file\n', encoding='utf-8')
            paths.append(path)
        for path in paths:
            row.stream.tool(ToolEvent(str(path), 'write_file', {'path': str(path)}, ToolPhase.END, Result('ok')), immediate=True)
        row.append('图片和文件已保存，点击下方卡片可以查看。')
        row.stream.flush()
        row.activity.finish()
        workspace = window.file_workspace
        output = Path('.codepulse/ui-preview/artifacts').resolve()
        output.mkdir(parents=True, exist_ok=True)

        def capture(name):
            for _ in range(15):
                app.processEvents()
                QTest.qWait(15)
            window.grab().save(str(output / f'{name}.png'))
            workspace.grab().save(str(output / f'{name}-panel.png'))

        workspace.show_artifacts(paths)
        capture('home-light')
        workspace.open_file(paths[0])
        capture('preview-light')
        window._apply_settings(replace(window.preferences, theme='dark'), changed_fields={'theme'}, announce=False)
        capture('preview-dark')
        window.resize(1000, 820)
        capture('preview-narrow')
        workspace.show_artifacts(paths)
        capture('home-narrow')
        window.close()
        QThreadPool.globalInstance().waitForDone(3000)
        print(output)


if __name__ == '__main__':
    main()
