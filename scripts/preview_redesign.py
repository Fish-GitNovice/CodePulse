"""Capture real Qt views in an isolated sample project, without network calls.

Usage: python scripts/preview_redesign.py [light|dark] [empty|chat|settings|workspace|menus] [narrow]
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from PySide6.QtCore import QTimer, Qt, QPoint, QRect
from PySide6.QtWidgets import QApplication, QListWidget, QComboBox

sys.path.insert(0, str(Path(__file__).parent))
from codepulse.desktop import desktop_glass
from codepulse.conversation import Conversation
from codepulse.sessions import save_session
from _desktop_qa import isolate_desktop_settings

MODE = next((x for x in sys.argv if x in {'light', 'dark'}), 'light')
VIEW = next((x for x in sys.argv if x in {'empty', 'chat', 'settings', 'workspace', 'menus', 'library', 'dialogs'}), 'chat')
NARROW = 'narrow' in sys.argv
OUT = Path('.codepulse/ui-preview/redesign').resolve()
OUT.mkdir(parents=True, exist_ok=True)
sandbox = tempfile.TemporaryDirectory(prefix='codepulse-redesign-preview-')
project = Path(sandbox.name) / 'CodePulse'
project.mkdir()
(project / 'README.md').write_text('# CodePulse\n\nDesktop workbench preview.\n', encoding='utf-8')
(project / 'validation.py').write_text('def validate_email(value: str) -> bool:\n    return bool(value.strip()) and "@" in value\n', encoding='utf-8')
isolate_desktop_settings(theme=MODE, copy_current=False, directory=Path(sandbox.name)/'profile')
app = QApplication([])
app.setStyle('Fusion')
app.setQuitOnLastWindowClosed(False)
desktop_glass.load = lambda _: SimpleNamespace(providers=[
    SimpleNamespace(name='本地模型', model='local-model'),
    SimpleNamespace(name='备用连接', model='secondary-model')])
w = desktop_glass.SilverDesktopApp(project)
w.resize(940, 640) if NARROW else w.resize(1440, 900)
w.show()
w.activateWindow()
for index, title in enumerate(('抽取表单校验逻辑', '检查项目依赖', '补齐错误边界测试')):
    conv = Conversation()
    conv.add_user(title)
    conv.add_assistant('已梳理相关模块，接下来逐项处理。')
    save_session(str(project), f'preview-{index}', conv, title=title, model='local-model')
w._refresh_sessions()
w._set_chat_title('抽取表单校验逻辑' if VIEW != 'empty' else '新会话')

if VIEW not in {'empty', 'settings', 'library'}:
    w._set_chat_mode(True)
    w._start_message('user', '把登录表单的校验抽成公共模块，并补齐边界测试。', '你 · 10:24')
    w._start_message('assistant')
    w._append('已检查登录与注册表单，可以共享一份校验逻辑。\n\n'
              '**本轮改动**\n\n'
              '- 将校验集中到 `validation.py`；\n'
              '- 覆盖空值、超长输入与无效邮箱；\n'
              '- 保留现有的中文错误提示。\n\n'
              '```python\ndef validate_email(value: str) -> bool:\n'
              '    return bool(value.strip()) and "@" in value\n```\n\n'
              '相关测试已通过。你可以在文件区检查变更。')


def shot(name, widget=None):
    widget = widget or w
    target = OUT / f'{MODE}-{VIEW}{"-narrow" if NARROW else ""}-{name}.png'
    widget.grab().save(str(target))
    if widget is w and name == 'main':
        widget.grab(QRect(0, 0, widget.width(), min(100, widget.height()))).save(
            str(target.with_stem(target.stem + '-header')))
    print(target, flush=True)


def finish():
    w.close()
    app.quit()


def capture_settings(index=0):
    page = w._settings_dialog
    if page is None:
        raise RuntimeError(w.status.text())
    tabs = page.findChild(QListWidget, 'settingsCategories')
    tabs.setCurrentRow(index)
    app.processEvents()
    if 'choices' in sys.argv:
        combo = page.findChild(QComboBox, 'settingsPermission')
        combo.showPopup()
        def capture_choices():
            from PySide6.QtCore import QEvent, QPointF
            from PySide6.QtGui import QMouseEvent
            popup = combo._choice_popup
            viewport = popup.view.viewport()
            point = popup.view.visualRect(popup.view.model().index(1, 0)).center()
            QApplication.sendEvent(viewport, QMouseEvent(QEvent.Type.MouseMove, QPointF(point),
                                  QPointF(viewport.mapToGlobal(point)), Qt.MouseButton.NoButton,
                                  Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
            app.processEvents()
            shot('permission-menu', popup)
            combo.hidePopup()
            page.reject()
            finish()
        QTimer.singleShot(180, capture_choices)
        return
    shot(('general', 'models', 'tools')[index])
    if index == 0:
        from PySide6.QtGui import QColor, QPixmap, QPainter
        from codepulse.desktop.theme import desktop_theme as theme
        from codepulse.desktop.settings.desktop_settings_widgets import FontSizeChoice
        def save_solid(frame, name):
            solid = QPixmap(frame.size())
            solid.setDevicePixelRatio(frame.devicePixelRatio())
            solid.fill(QColor(theme.token('canvas')))
            with QPainter(solid) as painter:
                painter.drawPixmap(0, 0, frame)
            solid.save(str(OUT / name))
        frame = tabs.grab()
        bottom = tabs.visualItemRect(tabs.item(tabs.count()-1)).bottom()+8
        save_solid(frame.copy(0, 0, frame.width(), round(bottom*frame.devicePixelRatio())), f'{MODE}-settings-navigation.png')
        save_solid(page.findChild(FontSizeChoice, 'appearance_chat_font_size').parentWidget().grab(), f'{MODE}-settings-font-row.png')
        save_solid(w.sidebar_navigation.settings_destination.grab(), f'{MODE}-settings-entry.png')
    if index < tabs.count()-1:
        QTimer.singleShot(180, lambda: capture_settings(index+1))
    else:
        page.reject()
        finish()


def capture():
    if VIEW == 'settings':
        w._open_settings_now()
        QTimer.singleShot(250, capture_settings)
    elif VIEW == 'dialogs':
        def capture_modal(name):
            dialog = app.activeModalWidget()
            if dialog is None:
                raise RuntimeError("No dialog opened")
            shot(name, dialog)
            dialog.reject()
        QTimer.singleShot(200, lambda: capture_modal('goal'))
        w._ask_text('长期任务目标', '梳理工程结构，逐步改进可维护性。', '描述任务目标', '保存')
        QTimer.singleShot(200, lambda: capture_modal('confirm'))
        w._confirm('移除项目', '这会从项目列表移除此项目，磁盘文件和会话记录仍会保留。', '移除')
        finish()
    elif VIEW == 'workspace':
        w.file_workspace.set_open(True)
        w.file_workspace.open_file(project / ('README.md' if 'document' in sys.argv else 'validation.py'))
        QTimer.singleShot(450, lambda: (shot('main'), finish()))
    elif VIEW == 'menus':
        w.permission_menu.showPopup()
        app.processEvents()
        shot('permission', w.permission_menu.popup)
        w.permission_menu.popup.close()
        w._show_add_menu()
        app.processEvents()
        shot('add', w._add_menu)
        w._add_menu.close()
        w.sidebar_navigation.project_actions.show(w.project, w.mapToGlobal(QPoint(400, 200)))
        app.processEvents()
        shot('project', w._project_menu)
        w._project_menu.close()
        finish()
    else:
        shot('main')
        finish()

QTimer.singleShot(500, capture)
app.exec()
