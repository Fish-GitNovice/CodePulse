"""Selected list text pastes into the composer without a phantom first line."""
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QTextCursor, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.glass import PromptEdit


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('boundary', [False, True])
@pytest.mark.parametrize('method', ['shortcut', 'context'])
@pytest.mark.parametrize('item', ['结构完整：<head>、<title>、<style>、<script> 的起止标签齐全；', '第二项'])
def test_list_boundary_copy_pastes_only_the_visible_row(app, reverse, boundary, method, item):
    row = ChatMessage('assistant', '')
    prompt = PromptEdit()
    row.append('检查结果：\n\n- 结构完整：`<head>`、`<title>`、`<style>`、`<script>` 的起止标签齐全；\n- 第二项')
    row.stream.finish()
    row.show()
    prompt.show()
    app.processEvents()
    cursor = row.body.document().find(item)
    assert not cursor.isNull()
    start, end = cursor.selectionStart() - int(boundary), cursor.selectionEnd()
    cursor.setPosition(end if reverse else start)
    cursor.setPosition(start if reverse else end, QTextCursor.MoveMode.KeepAnchor)
    row.body.setTextCursor(cursor)
    original = cursor.selectedText()
    assert original.startswith('\u2029') == boundary
    try:
        row.body.setFocus()
        if method == 'shortcut':
            QTest.keyClick(row.body, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        else:
            from codepulse.desktop.chat.desktop_chat import show_text_context_popup
            from PySide6.QtGui import QContextMenuEvent
            point = row.body.cursorRect().center()
            event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point,
                                      row.body.viewport().mapToGlobal(point))
            show_text_context_popup(row.body, event)
            action, = [button for button in row.body._text_context_popup.rows if button.title == '复制']
            action.click()
        assert app.clipboard().text() == item
        html = QTextDocument()
        html.setHtml(app.clipboard().mimeData().html())
        assert html.toPlainText() == item
        assert row.body.textCursor().selectedText() == original
        prompt.paste()
        assert prompt.toPlainText() == item
        assert prompt.document().blockCount() == 1
    finally:
        app.clipboard().clear()
        prompt.close()
        row.close()


@pytest.mark.parametrize('source', [
    '```text\n  indented\n\nlast\n```',
    '前段\n\n后段',
    '- 第一项\n- 第二项',
])
def test_copy_preserves_selected_whitespace_and_multiple_lines(app, source):
    row = ChatMessage('assistant', '')
    prompt = PromptEdit()
    row.append(source)
    row.stream.finish()
    cursor = QTextCursor(row.body.document())
    cursor.select(QTextCursor.SelectionType.Document)
    expected = cursor.selection().toPlainText()
    row.body.setTextCursor(cursor)
    try:
        row.body.copy()
        prompt.paste()
        assert prompt.toPlainText() == expected
    finally:
        app.clipboard().clear()
        prompt.close()
        row.close()


@pytest.mark.parametrize('prefix', ['', '检查结果：\n\n'])
@pytest.mark.parametrize('boundary', [False, True])
def test_list_and_table_copy_keeps_readable_cells_without_frame_markers(app, prefix, boundary):
    row = ChatMessage('assistant', '')
    prompt = PromptEdit()
    row.append(prefix + '- 列表项\n\n| 名称 | 说明 |\n|---|---|\n| A | B |')
    row.stream.finish()
    document = row.body.document()
    cursor = document.find('列表项')
    start = max(0, cursor.selectionStart() - int(boundary))
    cursor.movePosition(QTextCursor.MoveOperation.End)
    cursor.setPosition(start, QTextCursor.MoveMode.KeepAnchor)
    row.body.setTextCursor(cursor)
    expected = '列表项' + document.toPlainText().split('列表项', 1)[1]
    try:
        row.body.copy()
        assert app.clipboard().text() == expected
        rich = QTextDocument()
        rich.setHtml(app.clipboard().mimeData().html())
        assert rich.toPlainText() == expected
        prompt.paste()
        assert prompt.toPlainText() == expected
    finally:
        app.clipboard().clear()
        prompt.close()
        row.close()


def _commit_clipboard_mime(app, build_mime):
    """委托共享剪贴板重试写入，并泵事件保证 Qt 视图读取到最新剪贴板状态。"""
    from codepulse.glass.editors import set_clipboard_mime
    assert set_clipboard_mime(build_mime)
    app.processEvents()


@pytest.mark.parametrize('locked', [False, True])
@pytest.mark.parametrize('kind', ['image', 'file', 'text', 'empty'])
def test_context_paste_matches_shortcut_for_attachments_and_text(app, locked, kind):
    from PySide6.QtCore import QMimeData, QPoint, QUrl
    from PySide6.QtGui import QContextMenuEvent, QImage
    from codepulse.desktop.chat.desktop_chat import show_text_context_popup

    prompt = PromptEdit()
    prompt.setPlainText('已有草稿')
    prompt.attachments_enabled = lambda: not locked
    images, files = [], []
    prompt.imageAttached.connect(images.append)
    prompt.filesAttached.connect(files.append)

    def build_mime():
        mime = QMimeData()
        if kind == 'image':
            image = QImage(2, 2, QImage.Format.Format_RGB32)
            image.fill(Qt.GlobalColor.blue)
            mime.setImageData(image)
        elif kind == 'file':
            mime.setUrls([QUrl.fromLocalFile('C:/project/作业.docx')])
        elif kind == 'text':
            mime.setText('粘贴文字')
        return mime

    _commit_clipboard_mime(app, build_mime)
    prompt.show()
    point = QPoint(5, 5)
    event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, prompt.mapToGlobal(point))
    try:
        show_text_context_popup(prompt, event)
        popup = prompt._text_context_popup
        action, = [row for row in popup.rows if row.title == '粘贴']
        allowed = kind == 'text' or (kind in ('file', 'image') and not locked)
        assert action.isEnabled() == prompt.canPaste() == allowed
        if allowed:
            action.click()
            assert len(images) == int(kind == 'image')
            assert len(files) == int(kind == 'file')
            if kind == 'text':
                assert '粘贴文字' in prompt.toPlainText()
                prompt.undo()
            assert prompt.toPlainText() == '已有草稿'
        else:
            popup.close()
    finally:
        app.clipboard().clear()
        prompt.close()
