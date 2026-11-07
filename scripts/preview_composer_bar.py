"""输入框（composer）验收截图：宽/窄窗口 × 深/浅主题。

Usage: python scripts/preview_composer_bar.py [light|dark] [wide|narrow]

在临时目录里建工程再打开，`.codepulse` 落在临时目录，不碰工作区的设置与会话。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QRect, QTimer
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).parent))
from codepulse.desktop import desktop_glass
from _desktop_qa import isolate_desktop_settings

MODE = next((x for x in sys.argv if x in {'light', 'dark'}), 'dark')
SHAPE = 'narrow' if 'narrow' in sys.argv else 'wide'
OUT = Path('.codepulse/ui-preview/composer').resolve()
OUT.mkdir(parents=True, exist_ok=True)

sandbox = tempfile.TemporaryDirectory(prefix='codepulse-composer-preview-')
project = Path(sandbox.name) / 'CodePulse'
project.mkdir()
(project / 'README.md').write_text('# CodePulse\n', encoding='utf-8')

isolate_desktop_settings(theme=MODE, copy_current=False, directory=Path(sandbox.name) / 'profile')
app = QApplication([])
app.setStyle('Fusion')
app.setQuitOnLastWindowClosed(False)
desktop_glass.load = lambda _: SimpleNamespace(providers=[
    SimpleNamespace(name='deepseek', model='deepseek-chat')])
w = desktop_glass.SilverDesktopApp(project)
w.resize(940, 720) if SHAPE == 'narrow' else w.resize(1280, 860)
w.show()
w.activateWindow()


def capture():
    if SHAPE == 'narrow':
        # 打开右侧文件区把聊天列挤到最窄，触发工具条的收起逻辑。
        w.file_workspace.set_open(True)
        app.processEvents()
        w.workspace_splitter.moveSplitter(-100000, 1)
        app.processEvents()
    box = w.composer
    origin = box.mapTo(w, box.rect().topLeft())
    target = OUT / f'{MODE}-{SHAPE}.png'
    w.grab(QRect(origin.x() - 18, origin.y() - 18, box.width() + 36, box.height() + 36)).save(str(target))
    print(target, flush=True)
    w.close()
    app.quit()


QTimer.singleShot(500, capture)
app.exec()
