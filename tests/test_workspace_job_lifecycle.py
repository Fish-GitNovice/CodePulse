"""A finished worker may outlive its Qt signal source during shutdown."""
from PySide6.QtWidgets import QApplication
from shiboken6 import delete

from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob


def test_live_and_cancelled_jobs_still_deliver_completion():
    app = QApplication.instance() or QApplication([])
    received, called = [], []
    job = WorkspaceJob('preview', 1, lambda cancelled: called.append(True) or 'content')
    job.signals.completed.connect(received.append)
    job.run()
    assert received == [('preview', 1, 'content', '')] and called == [True]
    job.cancelled.set()
    job.run()
    assert received[-1] == ('preview', 1, None, '') and called == [True]
    app.processEvents()


def test_signal_source_deleted_during_work_does_not_raise():
    app = QApplication.instance() or QApplication([])
    def finish_after_close(cancelled):
        delete(job.signals)
        return 'late content'
    job = WorkspaceJob('preview', 2, finish_after_close)
    job.run()
    app.processEvents()


def test_live_job_keeps_real_function_errors_visible():
    app = QApplication.instance() or QApplication([])
    def fail(cancelled):
        raise ValueError('real preview failure')
    received = []
    job = WorkspaceJob('preview', 3, fail)
    job.signals.completed.connect(received.append)
    job.run()
    assert received == [('preview', 3, None, 'real preview failure')]
    app.processEvents()
