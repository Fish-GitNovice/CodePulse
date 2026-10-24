"""Qt's native OS notifications; the durable inbox remains the source of truth."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from .spawn import detach


def notify(home, run_id):
    if os.environ.get('CODEPULSE_DISABLE_NOTIFICATIONS') == '1':
        return
    executable = Path(sys.executable)
    if os.name == 'nt' and (executable.parent / 'pythonw.exe').exists():
        executable = executable.parent / 'pythonw.exe'
    try:
        detach([str(executable), '-m', 'codepulse.automation', 'notify', '--home', str(home), '--run-id', run_id],
               **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}))
    except OSError:
        pass  # Delivery may be disabled by the OS; the completed run is persisted.


def show_notification(home, run_id):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QStyle, QSystemTrayIcon
    from .store import Store
    with Store(Path(home)).connect() as connection:
        row = connection.execute('SELECT name,status,result FROM runs WHERE id=?', (run_id,)).fetchone()
    if row is None:
        return
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName('CodePulse')
    if not QSystemTrayIcon.isSystemTrayAvailable() or not QSystemTrayIcon.supportsMessages():
        return
    tray = QSystemTrayIcon(app.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxInformation))
    tray.setToolTip('CodePulse 定时任务')
    tray.show()
    QTimer.singleShot(300, lambda: tray.showMessage('CodePulse · ' + row['name'],
                          (row['status'] + '\n' + row['result'])[:240], QSystemTrayIcon.MessageIcon.Information, 8000))
    QTimer.singleShot(10000, app.quit)
    app.exec()
    tray.hide()
