"""The file viewer keeps source readable while tabs and actions change."""
import pytest
from PySide6.QtWidgets import QApplication

from codepulse.desktop_file_preview import FilePreviewDialog, PythonHighlighter, SourceEditor


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


def test_file_preview_tabs_and_copy_actions(qapp, tmp_path):
    first = tmp_path / "first.py"
    second = tmp_path / "second.txt"
    viewer = FilePreviewDialog(first, '"""hello\nworld"""\n')
    viewer.show()
    qapp.processEvents()
    assert viewer.editor.isReadOnly()
    assert viewer.editor.toPlainText().startswith('"""hello')
    assert viewer.title.text() == first.name

    viewer._copy_path()
    assert QApplication.clipboard().text() == str(first)
    viewer._copy_content()
    assert QApplication.clipboard().text() == viewer.editor.toPlainText()

    viewer._add_tab(second, "other content")
    assert viewer.tabs.count() == 2
    assert viewer.editor.toPlainText() == "other content"
    viewer.tabs.setCurrentIndex(0)
    assert viewer.editor.toPlainText().startswith('"""hello')
    viewer._toggle_minimap()
    assert not viewer.minimap.isVisible()
    viewer._close_tab(0)
    assert viewer.tabs.count() == 1
    assert viewer.title.text() == second.name
    viewer.close()


def test_python_docstring_highlight_stops_at_closing_quotes(qapp):
    editor = SourceEditor('"""hello\nworld"""\nfrom pathlib import Path\n')
    highlighter = PythonHighlighter(editor.document())
    highlighter.rehighlight()
    docstring = editor.document().findBlockByNumber(1).layout().formats()
    code = editor.document().findBlockByNumber(2).layout().formats()
    assert any(item.format.foreground().color().name() == "#c41d18" for item in docstring)
    assert any(item.format.foreground().color().name() == "#8246af" for item in code)
