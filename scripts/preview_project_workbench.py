"""Native, offline project workbench and bold text previews."""
from pathlib import Path
from dataclasses import replace
import tempfile
from time import monotonic
from types import SimpleNamespace

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass


def main():
    sandbox = tempfile.TemporaryDirectory(prefix='codepulse-workbench-')
    root = Path(sandbox.name) / 'sample-project'
    root.mkdir()
    (root / 'src').mkdir()
    readme = root / 'README.md'
    readme.write_text('# Sample Project\n\n项目说明和开发入口。\n', encoding='utf-8')
    source = root / 'src' / 'validation.py'
    source.write_text('from dataclasses import dataclass\n\n\n@dataclass\nclass LoginForm:\n    email: str\n    password: str\n\n\ndef validate(form: LoginForm) -> list[str]:\n    """Validate the fields before submitting a request."""\n    errors = []\n    if "@" not in form.email:\n        errors.append("请输入有效的邮箱地址")\n    if len(form.password) < 8:\n        errors.append("密码至少需要 8 位")\n    return errors\n', encoding='utf-8')
    isolate_desktop_settings(theme='light', copy_current=False, directory=Path(sandbox.name) / 'settings')
    app = QApplication([])
    app.setStyle('Fusion')
    desktop_glass.load = lambda _: SimpleNamespace(providers=[SimpleNamespace(name='本地模型', model='offline')])
    window = desktop_glass.SilverDesktopApp(root)
    window.user_config_path = root / 'user-config.yaml'
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(1560, 940)
    window.show()
    window.file_history.make_snapshot([], 'workbench-preview')
    window.file_history.track_edit('src/validation.py')
    source.write_text(source.read_text(encoding='utf-8').replace('< 8', '< 12').replace('至少需要 8 位', '至少需要 12 位'), encoding='utf-8')
    window._set_chat_mode(True)
    window._start_message('user', '帮我检查登录表单的校验逻辑。')
    window._start_message('assistant', '### 项目检查\n\n**优秀的项目作品**需要清晰的边界和一致的输入校验。\n\n可以在右侧查看实际代码，将相关选区加入当前对话。\n\n- 统一校验邮箱与密码；\n- 保留现有错误提示；\n- 用文件变更视图核对修改范围。')
    workspace = window.file_workspace
    workspace.explorer_enabled = True
    workspace.set_open(True)
    window.workspace_splitter.preferred_width = 720
    workspace._settle_panes()
    output = Path('.codepulse/ui-preview/project-workbench').resolve()
    output.mkdir(parents=True, exist_ok=True)

    def capture(name):
        for _ in range(5):
            app.processEvents()
            QTest.qWait(12)
        window.grab().save(str(output / (name + '.png')))
        workspace.grab().save(str(output / (name + '-panel.png')))

    capture('home-light')
    from PySide6.QtCore import QPoint, QRect
    corner = window.topbar.mapTo(window, QPoint())
    window.grab(QRect(corner.x(), corner.y(), window.width() - corner.x(), 82)).save(str(output / 'header-alignment.png'))
    workspace.reveal_workspace()
    capture('workspace-light')
    workspace.open_in_browser()
    capture('browser-light')
    workspace.open_terminal()
    deadline = monotonic() + 5
    while workspace.terminal_page.process is None and monotonic() < deadline:
        app.processEvents()
        QTest.qWait(10)
    workspace.terminal_page.write('echo workbench-ok\r')
    deadline = monotonic() + 5
    while (workspace.terminal_page.process is not None
           and '\nworkbench-ok' not in workspace.terminal_page.output.toPlainText()
           and monotonic() < deadline):
        app.processEvents()
        QTest.qWait(10)
    capture('terminal-light')
    workspace.open_file(source)
    deadline = monotonic() + 5
    while workspace._preview_kind != 'text' and monotonic() < deadline:
        app.processEvents()
        QTest.qWait(10)
    capture('code-light')
    workspace.show_changes()
    workspace.change_source.setCurrentIndex(0)
    deadline = monotonic() + 5
    while not workspace.change_rows and monotonic() < deadline:
        app.processEvents()
        QTest.qWait(10)
    capture('review-light')
    workspace.change_list.setCurrentRow(0)
    capture('review-detail-light')
    workspace.open_file(source)
    deadline = monotonic() + 5
    while workspace._preview_kind != 'text' and monotonic() < deadline:
        app.processEvents()
        QTest.qWait(10)
    window._apply_settings(replace(window.preferences, theme='dark'), changed_fields={'theme'}, announce=False)
    capture('code-dark')
    window.close()
    print(output)


if __name__ == '__main__':
    main()
