"""Dropped documents become real bounded model context without blocking Qt."""
import json
import struct
from threading import Event
import time

import pytest
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl, QTimer
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest

from codepulse.desktop.chat import desktop_document_attachments as imports
from codepulse.conversation import Conversation
from codepulse.documents.document_text import DOCUMENT_SIZE_LIMIT, DocumentText, TEXT_LIMIT, read_document
from codepulse.sessions import save_session, load_session
from test_desktop_glass import qapp, window  # noqa: F401


def pdf(path, content='PDF attachment requirement'):
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    writer = PdfWriter()
    page = writer.add_blank_page(width=240, height=160)
    page[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({NameObject('/F1'): DictionaryObject({
            NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'),
            NameObject('/BaseFont'): NameObject('/Helvetica')})})})
    stream = DecodedStreamObject()
    stream.set_data(f'BT /F1 12 Tf 20 100 Td ({content}) Tj ET'.encode('ascii'))
    page[NameObject('/Contents')] = writer._add_object(stream)
    writer.write(path)
    return path


def word(path):
    from docx import Document
    document = Document()
    document.add_paragraph('项目需求：图书管理系统')
    cells = document.add_table(rows=1, cols=2).rows[0].cells
    cells[0].text, cells[1].text = '借阅期限', '14 天'
    document.add_paragraph('请先实现登录功能')
    document.save(path)
    return path


def excel(path):
    from openpyxl import Workbook
    book = Workbook()
    sheet = book.active
    sheet.title = '销售'
    sheet.append(['产品', '数量', '价格'])
    sheet.append(['图书', 3, 20])
    sheet.append(['合计', None, '=B2*C2'])
    other = book.create_sheet('预算')
    other.append(['部门', '金额'])
    other.append(['研发', 800])
    book.save(path)
    book.close()
    return path


def legacy_excel(path):
    # A real BIFF2 stream accepted by xlrd, with no writer-only test dependency.
    record = lambda tag, data: struct.pack('<HH', tag, len(data)) + data
    content = record(9, struct.pack('<HH', 2, 16))
    content += record(4, struct.pack('<HH', 0, 0) + b'\0\0\0' + bytes([5]) + b'Hello')
    content += record(3, struct.pack('<HH', 1, 0) + b'\0\0\0' + struct.pack('<d', 42))
    path.write_bytes(content + record(10, b''))
    return path


def wait_until(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert predicate()


def drop(window, paths, *, area='editor'):
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
    target = window.input.viewport() if area == 'editor' else window.composer
    point = QPointF(target.rect().center())
    actions = Qt.DropAction.CopyAction | Qt.DropAction.MoveAction
    enter = QDragEnterEvent(point, actions, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    from PySide6.QtWidgets import QApplication
    QApplication.sendEvent(target, enter)
    assert enter.isAccepted()
    event = QDropEvent(point, actions, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(target, event)
    assert event.isAccepted() and event.dropAction() == Qt.DropAction.CopyAction


@pytest.mark.parametrize('make, suffix, expected', [
    (pdf, '.pdf', ['PDF attachment requirement']),
    (word, '.docx', ['项目需求', '借阅期限\t14 天', '请先实现登录功能']),
    (excel, '.xlsx', ['销售', '图书\t3\t20', '=B2*C2', '预算', '研发\t800']),
    (legacy_excel, '.xls', ['Hello', '42.0']),
])
def test_real_document_text_is_extracted(make, suffix, expected, tmp_path):
    path = make(tmp_path / ('附件' + suffix))
    before = path.read_bytes()
    result = read_document(path)
    assert all(item in result.text for item in expected)
    assert not result.truncated
    assert path.read_bytes() == before


@pytest.mark.parametrize('area', ['editor', 'composer'])
def test_dropped_documents_are_attached_sent_and_restored(window, tmp_path, monkeypatch, area):
    paths = [pdf(tmp_path / '需求.pdf'), word(tmp_path / '说明.docx'), excel(tmp_path / '预算.xlsx')]
    window.input.setPlainText('根据附件实现功能')
    drop(window, paths, area=area)
    assert window._document_imports.pending_paths()
    assert window.attachment_strip.isVisible() and not window.send_button.isEnabled()
    wait_until(lambda: not window._document_imports.pending_paths())
    assert set(window._attached_files) == {str(path.resolve()) for path in paths}
    assert all(window._attached_files[str(path.resolve())] for path in paths)
    assert window.input.toPlainText() == '根据附件实现功能'
    assert len(window.file_chip_buttons) == 3 and window.send_button.isEnabled()
    monkeypatch.setattr(window, '_launch_turn', lambda: None)
    window.send()
    assert not window._attached_files
    assert window._turn_attachment_context.startswith('用户添加的文件：\n')
    attachment_json = window._turn_attachment_context.split('用户添加的文件：\n', 1)[1]
    context = {item['path']: item['content'] for item in json.loads(attachment_json)}
    assert 'PDF attachment requirement' in context[str(paths[0].resolve())]
    assert '借阅期限\t14 天' in context[str(paths[1].resolve())]
    assert '研发\t800' in context[str(paths[2].resolve())]
    save_session(str(window.project), window.session_id, window.conversation)
    _, restored = load_session(str(window.project), window.session_id)
    user = next(message for message in restored.history if message.role == 'user')
    assert user.content == '根据附件实现功能'
    assert '借阅期限' in user.attachment_context and 'PDF attachment requirement' in user.attachment_context


@pytest.mark.env_sensitive
def test_document_import_is_background_cancellable_and_does_not_send_early(window, tmp_path, monkeypatch):
    started, released = Event(), Event()
    def slow(path, cancelled):
        started.set()
        released.wait(10)
        return DocumentText('file content')
    monkeypatch.setattr(imports, 'read_document', slow)
    path = tmp_path / 'large.pdf'
    path.write_bytes(b'file')
    window.input.setPlainText('保留这段草稿')
    ticks = []
    timer = QTimer(window)
    timer.setInterval(10)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    try:
        drop(window, [path, path])
        wait_until(started.is_set)
        wait_until(lambda: len(ticks) >= 3)
        assert len(window._document_imports.pending_paths()) == 1
        assert len(window.file_chip_buttons) == 1
        window.send()
        assert window.input.toPlainText() == '保留这段草稿'
        assert not window.conversation.history
        window._remove_file(str(path.resolve()))
        assert not window._document_imports.pending_paths()
        assert window.attachment_strip.isHidden()
        assert '正在读取' not in window.status.text()
        released.set()
        QTest.qWait(100)
        assert not window._attached_files and not window._attached_images
    finally:
        released.set()
        timer.stop()


def test_import_result_does_not_cross_conversations(window, tmp_path, monkeypatch):
    released = Event()
    def slow(path, cancelled):
        released.wait(10)
        return DocumentText('old conversation content')
    monkeypatch.setattr(imports, 'read_document', slow)
    path = tmp_path / 'old.docx'
    path.write_bytes(b'file')
    try:
        drop(window, [path])
        window.conversation = Conversation()
        window._attached_files = {}
        window.input.setPlainText('新对话草稿')
        window._refresh_attachments()
        released.set()
        wait_until(lambda: not window._document_imports.jobs)
        assert not window._attached_files
        assert window.input.toPlainText() == '新对话草稿'
        assert window.attachment_strip.isHidden()
    finally:
        released.set()


def test_mixed_valid_and_corrupt_document_keeps_success_and_explains_failure(window, tmp_path):
    good = word(tmp_path / 'good.docx')
    bad = tmp_path / 'broken.pdf'
    bad.write_bytes(b'not a pdf')
    drop(window, [good, bad])
    wait_until(lambda: not window._document_imports.pending_paths())
    assert list(window._attached_files) == [str(good.resolve())]
    assert 'broken.pdf' in window.status.text()
    assert window.send_button.isEnabled()


def test_encrypted_and_scanned_pdf_have_actionable_feedback(tmp_path):
    from pypdf import PdfWriter
    encrypted = tmp_path / 'encrypted.pdf'
    writer = PdfWriter()
    writer.add_blank_page(width=120, height=120)
    writer.encrypt('secret')
    writer.write(encrypted)
    with pytest.raises(ValueError, match='加密'):
        read_document(encrypted)
    blank = tmp_path / 'scan.pdf'
    writer = PdfWriter()
    writer.add_blank_page(width=120, height=120)
    writer.write(blank)
    with pytest.raises(ValueError, match='OCR'):
        read_document(blank)


def test_document_limits_and_truncation_are_visible(tmp_path):
    from docx import Document
    path = tmp_path / 'long.docx'
    doc = Document()
    doc.add_paragraph('中文需求' * 30000)
    doc.save(path)
    result = read_document(path)
    assert result.truncated and '已截取' in result.text
    assert len(result.text.encode('utf-8')) <= TEXT_LIMIT
    old = tmp_path / 'legacy.doc'
    old.write_bytes(b'legacy')
    with pytest.raises(ValueError, match='另存为 .docx'):
        read_document(old)


def test_loaded_text_and_pending_documents_share_file_limit(window, tmp_path, monkeypatch):
    released = Event()
    def slow(path, cancelled):
        released.wait(10)
        return DocumentText(path.name)
    monkeypatch.setattr(imports, 'read_document', slow)
    text = tmp_path / 'notes.txt'
    text.write_text('existing context', encoding='utf-8')
    window._add_files([text])
    paths = [tmp_path / f'document-{index}.pdf' for index in range(4)]
    for path in paths:
        path.write_bytes(b'file')
    try:
        drop(window, paths)
        assert len(window._document_imports.pending_paths()) == 3
        assert len(window.file_chip_buttons) == 4
        assert '最多添加 4 个文件' in window.status.text()
        released.set()
        wait_until(lambda: not window._document_imports.pending_paths())
        assert len(window._attached_files) == 4
        assert '最多添加 4 个文件' in window.status.text()
    finally:
        released.set()


def test_pending_document_rechecks_window_budget_when_read_finishes(window, tmp_path, monkeypatch):
    from codepulse.desktop.chat import desktop_session_cache as cache

    released = Event()

    def slow(path, cancelled):
        released.wait(10)
        return DocumentText("pending content")

    monkeypatch.setattr(imports, "read_document", slow)
    path = tmp_path / "pending.pdf"
    path.write_bytes(b"file")
    try:
        window._add_files([path])
        assert window._document_imports.pending_paths()
        monkeypatch.setattr(cache, "DRAFT_ATTACHMENT_BUDGET", 1)
        released.set()
        wait_until(lambda: not window._document_imports.pending_paths())
        assert not window._attached_files
        assert "草稿附件" in window.status.text()
    finally:
        released.set()


def test_concurrent_documents_share_total_context_budget(window, tmp_path, monkeypatch):
    monkeypatch.setattr(imports, 'read_document', lambda path, cancelled: DocumentText('x' * TEXT_LIMIT))
    paths = [tmp_path / f'document-{index}.pdf' for index in range(3)]
    for path in paths:
        path.write_bytes(b'file')
    drop(window, paths)
    wait_until(lambda: not window._document_imports.pending_paths())
    assert len(window._attached_files) == 2
    assert sum(len(text.encode('utf-8')) for text in window._attached_files.values()) == 192_000
    assert '总量超过 192 KB' in window.status.text()


def test_oversized_document_is_rejected_before_reading(window, tmp_path):
    path = tmp_path / 'huge.pdf'
    with path.open('wb') as stream:
        stream.truncate(DOCUMENT_SIZE_LIMIT + 1)
    drop(window, [path])
    assert not window._document_imports.jobs and not window._attached_files
    assert '32 MB' in window.status.text()
    with pytest.raises(ValueError, match='32 MB'):
        read_document(path)


def test_sent_and_restored_user_messages_render_attached_file_cards(window, tmp_path, monkeypatch):
    from codepulse.desktop.chat.desktop_attachments import extract_attached_file_paths
    from codepulse.desktop.theme import desktop_theme as theme

    doc_path = word(tmp_path / '实训报告.docx')
    pdf_path = pdf(tmp_path / '接口规范.pdf')

    # Parser handles prefixed context, raw JSON, and extra surrounding sections.
    raw = json.dumps([{'path': str(doc_path), 'content': 'a'}, {'path': str(pdf_path), 'content': 'b'}],
                     ensure_ascii=False)
    assert extract_attached_file_paths(raw) == [str(doc_path), str(pdf_path)]
    assert extract_attached_file_paths(f'前置说明\n\n用户添加的文件：\n{raw}\n\n补充说明') == [
        str(doc_path), str(pdf_path)
    ]
    assert extract_attached_file_paths('') == []
    assert extract_attached_file_paths('not json at all') == []

    # Live send renders file cards right above the user bubble without remove buttons.
    window.input.setPlainText('帮我完成一下，图片要本地截图，身份信息不用填写')
    drop(window, [doc_path, pdf_path])
    wait_until(lambda: not window._document_imports.pending_paths())
    monkeypatch.setattr(window, '_launch_turn', lambda: None)
    window.send()

    user_rows = [row for row in window.transcript.messages if row.role == 'user']
    assert len(user_rows) == 1
    sent_row = user_rows[0]
    expected_paths = {str(doc_path.resolve()), str(pdf_path.resolve())}
    assert sent_row.file_strip is not None
    assert {str(card._path) for card in sent_row.file_cards} == expected_paths
    assert all(card.remove_button is None for card in sent_row.file_cards)

    # Theme switch refreshes sent file card labels cleanly.
    theme.set_theme('light')
    sent_row.apply_appearance(window.preferences)
    assert theme.token('ink') in sent_row.file_cards[0].name_label.styleSheet()
    theme.set_theme('dark')
    sent_row.apply_appearance(window.preferences)
    assert theme.token('ink') in sent_row.file_cards[0].name_label.styleSheet()

    # Restoring the persisted session also renders the attached file cards.
    save_session(str(window.project), window.session_id, window.conversation)
    _, restored = load_session(str(window.project), window.session_id)
    window.conversation = restored
    window._render_conversation()
    restored_rows = [row for row in window.transcript.messages if row.role == 'user']
    assert len(restored_rows) == 1
    assert restored_rows[0].file_strip is not None
    assert {str(card._path) for card in restored_rows[0].file_cards} == expected_paths
