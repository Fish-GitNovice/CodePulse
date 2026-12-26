"""OS notification bridge for automation runs; the durable inbox remains the source of truth."""
from __future__ import annotations

import importlib
import os
from pathlib import Path

from .spawn import detach, windowless_python, windows_hidden_process_kwargs


def notify(home, run_id):
    if os.environ.get('CODEPULSE_DISABLE_NOTIFICATIONS') == '1':
        return
    try:
        detach([windowless_python(), '-m', 'codepulse.automation', 'notify', '--home', str(home), '--run-id', run_id],
               **windows_hidden_process_kwargs(detached=True))
    except OSError:
        pass  # Delivery may be disabled by the OS; the completed run is persisted.


def show_notification(home, run_id):
    from .store import Store

    with Store(Path(home)).connect() as connection:
        row = connection.execute('SELECT name,status,result FROM runs WHERE id=?', (run_id,)).fetchone()
    if row is None:
        return
    try:
        backend = importlib.import_module('codepulse.desktop.automation.desktop_notifications')
    except ImportError:
        return
    backend.show_qt_notification(
        'CodePulse · ' + str(row['name']),
        f"{row['status']}\n{row['result']}",
    )
