"""Capture actual Qt paint states and timed frames for the workspace toggle."""
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace

from PySide6.QtCore import QObject, QEvent, QTimer
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).parent))
from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass


mode = 'dark' if 'dark' in sys.argv else 'light'
sandbox = tempfile.TemporaryDirectory(prefix='codepulse-transition-')
root = Path(sandbox.name)
project = root / 'CodePulse'
project.mkdir()
(project / 'example.py').write_text('value = 1\n', encoding='utf-8')
isolate_desktop_settings(theme=mode, copy_current=False, directory=root / 'profile')
app = QApplication([])
app.setStyle('Fusion')
desktop_glass.load = lambda _: SimpleNamespace(providers=[SimpleNamespace(name='离线预览', model='local-model')])
w = desktop_glass.SilverDesktopApp(project)
w.resize(1600, 960)
w.show()
w._set_chat_mode(True)
t = w.transcript
with t.restore_batch():
    for index in range(16):
        w._start_message('user', f'第 {index+1} 轮：请检查项目中的边界情况。')
        w._start_message('assistant', '保留现有功能与操作逻辑，逐项检查状态、数据和显示效果。' * 8)
w.file_workspace.explorer_enabled = True
w.file_workspace.toggle_button.setFocus()
w.workspace_splitter.preferred_width = 720
out = Path('.codepulse/ui-preview/workspace-transition') / f'{mode}-{w.devicePixelRatioF():g}x'
out.mkdir(parents=True, exist_ok=True)
frames = []


class Trace(QObject):
    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Paint:
            bar = t.verticalScrollBar()
            frames.append(dict(width=t.viewport().width(), scroll=bar.value(), maximum=bar.maximum(),
                               content=t.content.height(), expected=t.rows.minimumSize().height()))
        return False


trace = Trace(w)
t.viewport().installEventFilter(trace)
phase = {'opened': False}
timings = []


def sample(index=0):
    w.grab().save(str(out / f'{"open" if phase["opened"] else "closed"}-{index}.png'))
    if index < 4:
        QTimer.singleShot(16, lambda: sample(index+1))
    elif phase['opened']:
        phase['opened'] = False
        start = time.perf_counter()
        w.file_workspace.toggle_button.click()
        timings.append(round((time.perf_counter()-start)*1000, 1))
        QTimer.singleShot(0, sample)
    else:
        report = dict(theme=mode, dpr=w.devicePixelRatioF(), toggle_ms=timings, paints=frames,
                      all_paints_settled=all(f['scroll'] == f['maximum'] and f['content'] == f['expected'] for f in frames))
        (out / 'paint-states.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
        print(json.dumps({key: value for key, value in report.items() if key != 'paints'}), flush=True)
        print(out.resolve(), flush=True)
        w.close()
        app.quit()


def begin():
    t._scroll_bottom()
    w.grab().save(str(out / 'before.png'))
    frames.clear()
    phase['opened'] = True
    start = time.perf_counter()
    w.file_workspace.toggle_button.click()
    timings.append(round((time.perf_counter()-start)*1000, 1))
    QTimer.singleShot(0, sample)


QTimer.singleShot(500, begin)
app.exec()
