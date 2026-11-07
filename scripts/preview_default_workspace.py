"""Preview the default workspace and measure real sidebar click handlers offline."""
import cProfile
import json
import os
from pathlib import Path
import pstats
from statistics import median
import sys
import tempfile
from time import perf_counter
from types import SimpleNamespace

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).parent))
from _desktop_qa import isolate_desktop_settings
from codepulse import sessions
from codepulse.desktop import desktop_glass
from codepulse.conversation import Conversation


out = Path('.codepulse/ui-preview/default-workspace').resolve()
out.mkdir(parents=True, exist_ok=True)
app = QApplication([])
app.setStyle('Fusion')
with tempfile.TemporaryDirectory(prefix='codepulse-workspace-') as directory:
    root = Path(directory)
    os.environ['CODEPULSE_CACHE_DIR'] = str(root / 'cache')
    profile = isolate_desktop_settings(theme='light', copy_current=False, directory=root / 'profile')
    general = profile / 'general-chats'
    general.mkdir()
    project = root / 'ExampleProject'
    project.mkdir()
    sessions.set_client(sessions.CLIENT_DESKTOP)
    for index in range(11):
        conversation = Conversation()
        conversation.add_user(f'示例任务 {index+1}')
        conversation.add_assistant('该任务的内容已独立保存在默认工作区。')
        sessions.save_session(str(general), f'example-{index:02}', conversation, title=f'示例任务 {index+1}')
    desktop_glass.load = lambda _: SimpleNamespace(providers=[SimpleNamespace(name='本地模型', model='preview')])
    window = desktop_glass.SilverDesktopApp(project)
    window._settings.setValue(window._project_session_key(general), 'example-10')
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(1150, 800)
    window.show()
    app.processEvents()
    profile_click = cProfile.Profile()
    started = perf_counter()
    profile_click.runcall(window.project_buttons[general].click)
    switch_ms = (perf_counter()-started)*1000
    for _ in range(5):
        app.processEvents()
    button = window.project_buttons[general]
    samples = []
    for _ in range(20):
        started = perf_counter()
        button.click()
        samples.append((perf_counter()-started)*1000)
    window.project_buttons[general].grab().save(str(out / 'default-workspace-row.png'))
    window.navigation_sidebar.grab().save(str(out / 'default-workspace-sidebar.png'))
    result = {'switch_handler_ms': round(switch_ms, 2), 'toggle_median_ms': round(median(samples), 2),
              'toggle_max_ms': round(max(samples), 2)}
    (out / 'timings.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    with (out / 'switch-profile.txt').open('w', encoding='utf-8') as stream:
        pstats.Stats(profile_click, stream=stream).sort_stats('cumulative').print_stats(30)
    print(json.dumps(result), flush=True)
    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
