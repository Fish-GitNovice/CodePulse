"""Read dropped office/PDF documents without blocking the composer."""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QObject, QThreadPool, Qt, Slot

from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob
from codepulse.documents.document_text import DOCUMENT_SIZE_LIMIT, TOTAL_TEXT_LIMIT, read_document


class DocumentAttachments(QObject):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.jobs = {}
        self.messages = []

    def _current(self, entry):
        _, _, conversation, files = entry
        return self.owner.conversation is conversation and self.owner._attached_files is files

    def pending_paths(self):
        return [str(path) for path, job, conversation, files in self.jobs.values()
                if self.owner.conversation is conversation and self.owner._attached_files is files]

    def add(self, path):
        path = Path(path)
        if str(path) in self.pending_paths():
            return
        if len(self.owner._attached_files) + len(self.pending_paths()) >= 4:
            raise ValueError('最多添加 4 个文件')
        if path.stat().st_size > DOCUMENT_SIZE_LIMIT:
            raise ValueError('文档超过 32 MB，请拆分后添加')
        if not self.pending_paths():
            self.messages.clear()
        ticket = uuid4().hex
        job = WorkspaceJob('attachment', ticket, lambda cancelled: read_document(path, cancelled))
        job.signals.completed.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self.jobs[ticket] = (path, job, self.owner.conversation, self.owner._attached_files)
        QThreadPool.globalInstance().start(job)

    def cancel(self, path):
        for ticket, entry in list(self.jobs.items()):
            if str(entry[0]) == str(path) and self._current(entry):
                entry[1].cancelled.set()
                self.jobs.pop(ticket)

    def cancel_all(self):
        for _, job, _, _ in self.jobs.values():
            job.cancelled.set()
        self.jobs.clear()

    @Slot(object)
    def _finished(self, payload):
        _, ticket, result, error = payload
        entry = self.jobs.pop(ticket, None)
        if entry is None or not self._current(entry):
            return
        path, job, _, files = entry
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
                        self.messages.append(f'{path.name}：内容较长，已截取部分内容')
        if error:
            self.messages.append(f'{path.name}：{error}')
        self.owner._refresh_attachments()
        pending = len(self.pending_paths())
        message = f'正在读取 {pending} 个文档…' if pending else '文档已读取，可发送给 Agent'
        status_text = '；'.join(([message] if not error or pending else []) + self.messages)
        self.owner._set_status(status_text, timeout_ms=0 if pending else 4200)
