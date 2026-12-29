"""Read dropped office/PDF documents without blocking the composer."""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QObject, QThreadPool, Qt, Slot

from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob
from codepulse.documents.document_text import DOCUMENT_SIZE_LIMIT, TOTAL_TEXT_LIMIT, read_document


class ImportDraft(dict):
    """Own pending reads across a temporarily hidden composer or edit overlay."""

    def __init__(self, files):
        super().__init__(files)
        self.pending = set()
        self.notices = []


def snapshot_files(files):
    # A pending read is part of the draft. Keep its destination alive until it
    # settles, then return to independent snapshots as for ordinary attachments.
    return files if isinstance(files, ImportDraft) and (files.pending or files.notices) else dict(files)


class DocumentAttachments(QObject):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.jobs = {}

    @property
    def messages(self):
        return getattr(self.owner._attached_files, "notices", [])

    def pending_paths(self):
        return [str(path) for path, _, draft in self.jobs.values()
                if self.owner._attached_files is draft]

    def resumed(self):
        files = self.owner._attached_files
        if isinstance(files, ImportDraft) and files.notices:
            self.owner._set_status('；'.join(files.notices), timeout_ms=4200)
            files.notices.clear()
        elif self.pending_paths():
            self.owner._set_status(f'正在读取 {len(self.pending_paths())} 个文档…')
        elif self.owner.status.text().startswith('正在读取 '):
            self.owner._set_status('')

    def add(self, path):
        path = Path(path)
        if str(path) in self.pending_paths():
            return
        if len(self.owner._attached_files) + len(self.pending_paths()) >= 4:
            raise ValueError('最多添加 4 个文件')
        if path.stat().st_size > DOCUMENT_SIZE_LIMIT:
            raise ValueError('文档超过 32 MB，请拆分后添加')
        if not self.pending_paths():
            self.owner._attached_files = ImportDraft(self.owner._attached_files)
        draft = self.owner._attached_files
        ticket = uuid4().hex
        draft.pending.add(ticket)
        job = WorkspaceJob('attachment', ticket, lambda cancelled: read_document(path, cancelled))
        job.signals.completed.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self.jobs[ticket] = (path, job, draft)
        QThreadPool.globalInstance().start(job)

    def cancel(self, path):
        for ticket, entry in list(self.jobs.items()):
            if str(entry[0]) == str(path) and self.owner._attached_files is entry[2]:
                entry[2].pending.discard(ticket)
                entry[1].cancelled.set()
                self.jobs.pop(ticket)

    def cancel_all(self):
        for ticket, (_, job, draft) in self.jobs.items():
            draft.pending.discard(ticket)
            job.cancelled.set()
        self.jobs.clear()

    @Slot(object)
    def _finished(self, payload):
        _, ticket, result, error = payload
        entry = self.jobs.pop(ticket, None)
        if entry is None:
            return
        path, job, files = entry
        files.pending.discard(ticket)
        if job.cancelled.is_set():
            return
        if not error and result is not None:
            if sum(len(text.encode('utf-8')) for text in files.values()) + len(result.text.encode('utf-8')) > TOTAL_TEXT_LIMIT:
                error = '附件文字总量超过 192 KB，请移除部分附件后重试'
            elif len(files) >= 4 and str(path) not in files:
                error = '最多添加 4 个文件'
            else:
                from codepulse.desktop.chat.desktop_session_cache import check_draft_budget
                try:
                    check_draft_budget(self.owner, additional_bytes=len(result.text.encode('utf-8')))
                except ValueError as exc:
                    error = str(exc)
                else:
                    files[str(path)] = result.text
                    if result.truncated:
                        files.notices.append(f'{path.name}：内容较长，已截取部分内容')
        if error:
            files.notices.append(f'{path.name}：{error}')
        if files is not self.owner._attached_files:
            return
        self.owner._refresh_attachments()
        pending = len(self.pending_paths())
        message = f'正在读取 {pending} 个文档…' if pending else '文档已读取，可发送给 Agent'
        status_text = '；'.join(([message] if not error or pending else []) + files.notices)
        if not pending:
            files.notices.clear()
        self.owner._set_status(status_text, timeout_ms=0 if pending else 4200)
